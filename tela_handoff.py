"""Internal Tela H3 acceleration bridge for Timeline Director sampling.

Provides ctypes bindings for the patched Tela shared library (``tela.dll`` /
``libtela.so``, with backward compatibility for legacy ``h3.dll`` / ``libh3.so``)
supporting stage boundary handoff and dynamic Drift-Control prefix masks,
eligibility checks for ComfyUI MiniMax H3 models, packed request construction,
and VRAM-safe single-stage / two-stage execution with transparent fallback.
"""

from __future__ import annotations

import ctypes as ct
import logging
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

import numpy as np
import torch
from safetensors.torch import save_file

from .drift_control_av import (
    DRIFT_CONTROL_TAPER_STEPS,
    matched_noise_ratio,
    temporal_prefix_weights,
)

_PLUGIN_ROOT = Path(__file__).resolve().parent
_RUNTIME_ROOT = _PLUGIN_ROOT / "tela_runtime"
_DRIFT_CONTROL_KEY = "minimax_h3_timeline_drift_control_av"
_TELA_LORAS_KEY = "minimax_h3_timeline_tela_loras"
_TELA_LORA_PATCH_UUID_KEY = "minimax_h3_timeline_tela_lora_patch_uuid"
# MiniMaxH3SigmaShift replaces only this object; model_shifts_and_scale()
# reads its shift/audio_shift/audio_scale and forwards them to the Tela request.
_TELA_ALLOWED_OBJECT_PATCHES = frozenset({"model_sampling"})
_TELA_MODEL_ENABLED_KEY = "minimax_h3_timeline_tela_enabled"
_VALID_LORA_MODES = ("auto", "branch", "fold", "ref")
_SEGMENT_KINDS = ("text", "cond", "cond_audio", "ref_img", "ref_audio", "audio", "video")
_DLL_DIR_HANDLES: list[Any] = []
_DLL_DIRS_REGISTERED: set[str] = set()
_RESOLVED_LIB_CACHE: tuple[str, Path | None] | None = None
_BUILTIN_LORA_TRACKER_INSTALLED = False

_Floats = ct.POINTER(ct.c_float)


class _Inputs(ct.Structure):
    _fields_ = [
        (name, kind)
        for kind, names in (
            (ct.c_void_p, "guide"),
            (ct.c_int, "guide_frames guide_width guide_height"),
            (ct.c_float, "guide_fps"),
            (ct.c_void_p, "sheet"),
            (ct.c_int, "sheet_width sheet_height"),
            (ct.c_char_p, "prompt"),
            (ct.c_void_p, "audio"),
            (ct.c_int, "samples rate channels width height frames"),
            (ct.c_uint64, "seed"),
            (ct.c_char_p, "request"),
            (ct.c_void_p, "sheets"),
            (ct.c_int, "sheet_count"),
            (ct.c_char_p, "negative"),
            (ct.c_float, "cfg"),
            (ct.c_void_p, "guides"),
            (ct.c_int, "guide_count"),
            (ct.c_void_p, "audio_refs"),
            (ct.c_int, "audio_ref_count"),
        )
        for name in names.split()
    ]


class _Outputs(ct.Structure):
    _fields_ = [
        (name, kind)
        for kind, names in (
            (ct.c_void_p, "frames"),
            (ct.c_int, "frame_count width height"),
            (ct.c_void_p, "audio"),
            (ct.c_int, "audio_samples audio_rate"),
            (_Floats, "video"),
            (ct.c_size_t, "video_size"),
            (ct.c_int, "cache_hit"),
            (ct.c_double, "encode pack sample decode restore"),
            (ct.c_void_p, "step_times"),
            (ct.c_int, "steps"),
            (ct.c_size_t, "peak"),
        )
        for name in names.split()
    ]


class _Handoff(ct.Structure):
    _fields_ = [
        ("audio", _Floats),
        ("state", _Floats),
        ("x0", _Floats),
        ("audio_size", ct.c_size_t),
        ("boundary_size", ct.c_size_t),
    ]


def _copy(ptr, count: int) -> np.ndarray:
    if not count:
        return np.empty(0, dtype=np.float32)
    if not ptr:
        raise RuntimeError("Tela returned an empty pointer for a nonempty latent")
    return np.ctypeslib.as_array(ptr, shape=(count,)).copy()


def _register_dll_dir(directory: Path) -> None:
    if os.name != "nt" or not hasattr(os, "add_dll_directory"):
        return
    try:
        resolved = str(directory.resolve())
    except OSError:
        return
    if resolved in _DLL_DIRS_REGISTERED or not os.path.isdir(resolved):
        return
    try:
        _DLL_DIR_HANDLES.append(os.add_dll_directory(resolved))
        _DLL_DIRS_REGISTERED.add(resolved)
    except OSError:
        pass


def _register_runtime_dll_dirs(library: Path) -> None:
    if os.name != "nt":
        return
    _register_dll_dir(library.parent)
    _register_dll_dir(_RUNTIME_ROOT / "bin")
    # PyTorch CUDA builds bundle cublasLt64_*.dll under torch/lib.
    try:
        _register_dll_dir(Path(torch.__file__).resolve().parent / "lib")
    except Exception:
        pass
    # Search CUDA Toolkit directories (newest first) for cudart64_13 / cublasLt64_13 etc.
    cuda_candidates: list[Path] = []
    for env_key in ("CUDA_PATH", "CUDA_HOME"):
        val = os.environ.get(env_key)
        if val:
            base = Path(val)
            cuda_candidates.extend([base / "bin" / "x64", base / "bin"])
    for env_key, val in sorted(os.environ.items(), reverse=True):
        if env_key.startswith("CUDA_PATH_V") and val:
            base = Path(val)
            cuda_candidates.extend([base / "bin" / "x64", base / "bin"])
    toolkit_root = Path(r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA")
    if toolkit_root.is_dir():
        versions = sorted(toolkit_root.iterdir(), reverse=True)
        for ver in versions:
            if ver.is_dir():
                cuda_candidates.extend([ver / "bin" / "x64", ver / "bin"])
    for cand in cuda_candidates:
        _register_dll_dir(cand)


def _encode_native_path(path: str | Path) -> bytes:
    """Encode a filesystem path for Tela's C++ std::filesystem::path(const char*)."""
    text = str(path)
    if os.name != "nt":
        return os.fsencode(text)
    try:
        return text.encode("mbcs")
    except UnicodeEncodeError:
        pass
    try:
        rel = os.path.relpath(text)
        return rel.encode("mbcs")
    except (ValueError, UnicodeEncodeError):
        pass
    buf = ct.create_unicode_buffer(32768)
    n = ct.windll.kernel32.GetShortPathNameW(text, buf, len(buf))
    if n:
        return buf.value.encode("mbcs")
    raise RuntimeError(f"Path cannot be represented in Windows ANSI code page for Tela: {text}")


def _encode_path(path: str | Path, *, utf8: bool = True) -> bytes:
    """Encode a filesystem path for Tela (UTF-8 for tela_* v0.5.20+, MBCS for legacy h3_*)."""
    text = str(path)
    if utf8:
        return text.encode("utf-8")
    return _encode_native_path(text)


def _encode_option(key: str, value: Any, *, utf8_paths: bool = True) -> bytes:
    if key == "lora":
        if isinstance(value, tuple) and len(value) == 3:
            lora_path, strength, mode = value
            return b"lora=" + _encode_path(lora_path, utf8=utf8_paths) + f":{float(strength):g}:{mode}".encode("ascii")
        if str(value) == "none":
            return b"lora=none"
        return b"lora=" + _encode_path(value, utf8=utf8_paths)
    if key in ("checkpoint", "dwd_adapter", "text_encoder", "video_vae", "audio_vae"):
        return key.encode("ascii") + b"=" + _encode_path(value, utf8=utf8_paths)
    return f"{key}={value}".encode("utf-8")


def build_engine_options(
    checkpoint: str | Path,
    sampler_name: str,
    loras: tuple[tuple[str, float, str], ...] = (),
) -> list[tuple[str, Any]]:
    options: list[tuple[str, Any]] = [
        ("checkpoint", checkpoint),
        ("preview", "off"),
        ("sampler", sampler_name),
        ("lora", "none"),
    ]
    for lora_path, strength, mode in loras:
        resolved_mode = "branch" if str(mode) == "auto" else str(mode)
        options.append(("lora", (lora_path, float(strength), resolved_mode)))
    return options


def open_director_engine(
    library: str | Path,
    checkpoint: str | Path,
    sampler_name: str,
    loras: tuple[tuple[str, float, str], ...] = (),
) -> DirectorEngine:
    """Open a Tela DirectorEngine, auto-promoting ``auto`` LoRAs from ``branch`` to ``fold`` if Tela requires it."""
    auto_indices = {i for i, (_, _, mode) in enumerate(loras) if mode == "auto"}
    resolved: list[tuple[str, float, str]] = [
        (p, float(s), "branch" if m == "auto" else str(m)) for p, s, m in loras
    ]
    while True:
        try:
            return DirectorEngine(library, build_engine_options(checkpoint, sampler_name, tuple(resolved)))
        except RuntimeError as exc:
            err = str(exc)
            if "requires :fold" not in err or not auto_indices:
                raise
            candidates = [i for i in sorted(auto_indices) if resolved[i][2] != "fold"]
            if not candidates:
                raise
            matched = [i for i in candidates if Path(resolved[i][0]).name in err]
            to_promote = matched if matched else candidates
            for idx in to_promote:
                p, s, _ = resolved[idx]
                resolved[idx] = (p, s, "fold")
                logging.info(
                    "[TimelineDirector Tela] auto-switched LoRA %s from branch to fold (DiT adapter override)",
                    Path(p).name,
                )


def _is_minimax_h3_model(model: Any) -> bool:
    inner = getattr(model, "model", None)
    model_type = str(getattr(getattr(inner, "model_type", None), "name", ""))
    return inner is not None and (inner.__class__.__name__ == "MiniMaxH3" or model_type == "FLOW_AV")


def extract_tela_loras(model: Any) -> tuple[tuple[str, float, str], ...] | None:
    """Return accounted Tela LoRA entries, ``()`` if unpatched, or ``None`` if untracked patches exist."""
    object_patches = getattr(model, "object_patches", None) or {}
    if any(name not in _TELA_ALLOWED_OBJECT_PATCHES for name in object_patches):
        return None
    if getattr(model, "weight_wrapper_patches", None):
        return None
    patches = getattr(model, "patches", None)
    options = getattr(model, "model_options", None) or {}
    tracked = options.get(_TELA_LORAS_KEY)
    tracked_uuid = options.get(_TELA_LORA_PATCH_UUID_KEY)
    if not patches:
        # No weight patches attached; if any ref-only or zero-patch LoRAs were explicitly
        # tracked on this exact patch state, pass them through, otherwise empty.
        if tracked and tracked_uuid == str(getattr(model, "patches_uuid", "")):
            result = []
            for item in tracked:
                path_str = str(item.get("path", ""))
                mode = str(item.get("mode", "branch"))
                strength = float(item.get("strength", 0.0))
                if not os.path.isfile(path_str) or mode not in _VALID_LORA_MODES:
                    return None
                if strength != 0.0:
                    result.append((path_str, strength, mode))
            return tuple(result)
        return ()
    if not tracked or tracked_uuid != str(getattr(model, "patches_uuid", "")):
        return None
    result = []
    for item in tracked:
        path_str = str(item.get("path", ""))
        mode = str(item.get("mode", "branch"))
        strength = float(item.get("strength", 0.0))
        if not os.path.isfile(path_str) or not path_str.lower().endswith(".safetensors"):
            return None
        if mode not in _VALID_LORA_MODES:
            return None
        if strength != 0.0:
            result.append((path_str, strength, mode))
    return tuple(result)


def record_tela_lora(
    base_model: Any,
    patched_model: Any,
    lora_path: str | Path,
    strength: float,
    mode: str = "auto",
) -> None:
    """Record a LoRA applied to ``patched_model`` if all prior patches on ``base_model`` are accounted for."""
    if patched_model is None or not _is_minimax_h3_model(patched_model):
        return
    prior = extract_tela_loras(base_model)
    if prior is None:
        # Base model already had untracked patches; invalidate tracking so Tela falls back safely.
        opts = getattr(patched_model, "model_options", None)
        if isinstance(opts, dict):
            opts.pop(_TELA_LORAS_KEY, None)
            opts.pop(_TELA_LORA_PATCH_UUID_KEY, None)
        return
    path_str = str(Path(lora_path).resolve())
    if mode not in _VALID_LORA_MODES:
        mode = "auto"
    entries = [{"path": p, "strength": s, "mode": m} for p, s, m in prior]
    if float(strength) != 0.0:
        entries.append({"path": path_str, "strength": float(strength), "mode": mode})
    opts = getattr(patched_model, "model_options", None)
    if isinstance(opts, dict):
        opts[_TELA_LORAS_KEY] = entries
        opts[_TELA_LORA_PATCH_UUID_KEY] = str(getattr(patched_model, "patches_uuid", ""))


def install_builtin_lora_tracker() -> None:
    """Non-invasively tag MiniMax H3 models loaded via ComfyUI's built-in LoraLoader / LoraLoaderModelOnly."""
    global _BUILTIN_LORA_TRACKER_INSTALLED
    if _BUILTIN_LORA_TRACKER_INSTALLED:
        return
    try:
        import folder_paths
        import nodes as comfy_nodes

        orig_load_lora = getattr(comfy_nodes.LoraLoader, "load_lora", None)
        if orig_load_lora is None or getattr(orig_load_lora, "_timeline_director_tela_wrapped", False):
            _BUILTIN_LORA_TRACKER_INSTALLED = True
            return

        def _tracked_load_lora(self, model, clip, lora_name, strength_model, strength_clip):
            result = orig_load_lora(self, model, clip, lora_name, strength_model, strength_clip)
            try:
                if (
                    isinstance(result, tuple)
                    and result
                    and result[0] is not None
                    and float(strength_model) != 0.0
                    and _is_minimax_h3_model(result[0])
                ):
                    lora_path = folder_paths.get_full_path("loras", lora_name)
                    if lora_path and os.path.isfile(lora_path):
                        record_tela_lora(model, result[0], lora_path, float(strength_model), mode="auto")
            except Exception as exc:
                logging.debug("[TimelineDirector Tela] built-in LoRA tracking skipped: %s", exc)
            return result

        _tracked_load_lora._timeline_director_tela_wrapped = True  # type: ignore[attr-defined]
        comfy_nodes.LoraLoader.load_lora = _tracked_load_lora
        _BUILTIN_LORA_TRACKER_INSTALLED = True
    except Exception as exc:
        logging.debug("[TimelineDirector Tela] could not attach built-in LoRA tracker: %s", exc)


def tela_disabled() -> bool:
    return os.environ.get("TIMELINE_DIRECTOR_DISABLE_TELA", "0").strip().lower() in ("1", "true", "yes", "on")


def tela_enabled_for_model(model: Any) -> bool:
    """Per-branch switch from MiniMaxH3TelaSwitch; default is enabled when absent."""
    options = getattr(model, "model_options", None)
    if not isinstance(options, dict):
        return True
    value = options.get(_TELA_MODEL_ENABLED_KEY, True)
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "no", "off")
    return bool(value)


def _detect_api_prefix(dll: Any) -> str | None:
    if hasattr(dll, "tela_director_get_handoff") and hasattr(dll, "tela_open"):
        return "tela"
    if hasattr(dll, "h3_director_get_handoff") and hasattr(dll, "h3_open"):
        return "h3"
    return None


def find_director_library() -> Path | None:
    """Locate a Tela shared library exporting ``tela_director_get_handoff`` (or legacy ``h3_director_get_handoff``)."""
    global _RESOLVED_LIB_CACHE
    if tela_disabled():
        return None
    env_override = os.environ.get("TIMELINE_DIRECTOR_TELA_LIB", "").strip()
    if _RESOLVED_LIB_CACHE is not None and _RESOLVED_LIB_CACHE[0] == env_override:
        cached = _RESOLVED_LIB_CACHE[1]
        if cached is None or cached.is_file():
            return cached

    lib_names = ("tela.dll", "h3.dll") if os.name == "nt" else ("libtela.so", "libh3.so")
    candidates: list[Path] = []
    if env_override:
        candidates.append(Path(env_override))
    for sub in ("director", "build-local", "bin"):
        for lib_name in lib_names:
            candidates.append(_RUNTIME_ROOT / sub / lib_name)
    found: Path | None = None
    for cand in candidates:
        if not cand.is_file():
            continue
        _register_runtime_dll_dirs(cand)
        try:
            dll = ct.CDLL(str(cand.resolve()))
            if _detect_api_prefix(dll) is not None:
                found = cand.resolve()
                break
        except OSError as exc:
            logging.debug("[TimelineDirector Tela] failed to probe %s: %s", cand, exc)
            continue
    _RESOLVED_LIB_CACHE = (env_override, found)
    return found


class DirectorEngine:
    """One synchronous engine per execution. The caller owns its returned tensors."""

    def __init__(self, library: str | Path, options: dict[str, Any] | list[tuple[str, Any]]):
        lib_path = Path(library).resolve()
        _register_runtime_dll_dirs(lib_path)
        dll = ct.CDLL(str(lib_path))
        prefix = _detect_api_prefix(dll)
        if prefix is None:
            raise RuntimeError(f"Tela library does not export director handoff API: {lib_path}")
        self.api_prefix = prefix
        self.utf8_paths = prefix == "tela"
        signatures = {
            f"{prefix}_open": (ct.c_void_p, [ct.POINTER(ct.c_char_p), ct.c_int]),
            f"{prefix}_close": (None, [ct.c_void_p]),
            f"{prefix}_error": (ct.c_char_p, [ct.c_void_p]),
            f"{prefix}_render": (ct.c_int, [ct.c_void_p, ct.POINTER(_Inputs), ct.POINTER(_Outputs)]),
            f"{prefix}_director_get_handoff": (ct.c_int, [ct.c_void_p, ct.POINTER(_Handoff)]),
            f"{prefix}_inputs_bytes": (ct.c_size_t, []),
            f"{prefix}_outputs_bytes": (ct.c_size_t, []),
        }
        for name, (result, args) in signatures.items():
            function = getattr(dll, name)
            function.restype, function.argtypes = result, args
        self._fn_open = getattr(dll, f"{prefix}_open")
        self._fn_close = getattr(dll, f"{prefix}_close")
        self._fn_error = getattr(dll, f"{prefix}_error")
        self._fn_render = getattr(dll, f"{prefix}_render")
        self._fn_handoff = getattr(dll, f"{prefix}_director_get_handoff")
        self._fn_inputs_bytes = getattr(dll, f"{prefix}_inputs_bytes")
        self._fn_outputs_bytes = getattr(dll, f"{prefix}_outputs_bytes")
        self._fn_free_vram = getattr(dll, f"{prefix}_free_vram", None)
        if self._fn_free_vram is not None:
            self._fn_free_vram.restype = ct.c_int
            self._fn_free_vram.argtypes = [ct.c_void_p]
        if self._fn_inputs_bytes() != ct.sizeof(_Inputs) or self._fn_outputs_bytes() != ct.sizeof(_Outputs):
            raise RuntimeError("Incompatible Tela ABI")
        items = options.items() if isinstance(options, dict) else options
        encoded = [_encode_option(k, v, utf8_paths=self.utf8_paths) for k, v in items]
        self.dll = dll
        self.handle = self._fn_open((ct.c_char_p * len(encoded))(*encoded), len(encoded))
        if not self.handle:
            err = self._fn_error(None)
            raise RuntimeError(err.decode("utf-8", "replace") if err else f"Tela {prefix}_open failed")

    def __enter__(self) -> DirectorEngine:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def free_vram(self) -> None:
        if self.handle and self._fn_free_vram is not None:
            self._fn_free_vram(self.handle)

    def close(self) -> None:
        if self.handle:
            self._fn_close(self.handle)
            self.handle = None

    def render(self, request: str | Path) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        if not self.handle:
            raise RuntimeError("Tela engine has been closed")
        inputs = _Inputs(request=_encode_path(request, utf8=self.utf8_paths))
        outputs = _Outputs()
        handoff = _Handoff()
        if self._fn_render(self.handle, ct.byref(inputs), ct.byref(outputs)):
            err = self._fn_error(self.handle)
            raise RuntimeError(err.decode("utf-8", "replace") if err else f"Tela {self.api_prefix}_render failed")
        if self._fn_handoff(self.handle, ct.byref(handoff)):
            raise RuntimeError("Tela could not read the stage boundary")
        return (
            _copy(outputs.video, outputs.video_size),
            _copy(handoff.audio, handoff.audio_size),
            _copy(handoff.state, handoff.boundary_size),
            _copy(handoff.x0, handoff.boundary_size),
        )


def _resolve_sampler_name(sampler: Any) -> str | None:
    """Map a ComfyUI KSAMPLER to Tela's sampler name if identically supported."""
    import comfy.k_diffusion.sampling
    import comfy.samplers

    if not isinstance(sampler, comfy.samplers.KSAMPLER):
        return None
    fn = sampler.sampler_function
    extra = getattr(sampler, "extra_options", {}) or {}
    if fn is comfy.k_diffusion.sampling.sample_euler:
        if float(extra.get("s_churn", 0.0)) != 0.0:
            return None
        return "euler"
    if fn is comfy.k_diffusion.sampling.sample_dpmpp_2m:
        return "dpmpp_2m"
    if fn is comfy.k_diffusion.sampling.sample_res_multistep:
        if float(extra.get("eta", 0.0)) != 0.0:
            return None
        return "res_multistep"
    sample_res_2s = getattr(comfy.k_diffusion.sampling, "sample_res_2s", None)
    if (sample_res_2s is not None and fn is sample_res_2s) or getattr(fn, "__name__", "") == "sample_res_2s":
        if float(extra.get("eta", 0.0)) != 0.0:
            return None
        return "res_2s"
    return None


def _extract_checkpoint_path(model: Any) -> str | None:
    cached = getattr(model, "cached_patcher_init", None)
    if not isinstance(cached, tuple) or len(cached) < 2:
        return None
    args = cached[1]
    if not isinstance(args, tuple) or not args:
        return None
    path = args[0]
    if not isinstance(path, (str, os.PathLike)):
        return None
    path_str = str(path)
    if not os.path.isfile(path_str) or not path_str.lower().endswith(".safetensors"):
        return None
    return path_str


def check_tela_eligibility(
    model: Any,
    positive: Any,
    sampler: Any,
    cfg: float = 1.0,
    *,
    highres_tiling: bool = False,
) -> tuple[str | None, str | None, str]:
    """Return ``(checkpoint_path, sampler_name, reason)`` for Tela eligibility.

    If ``checkpoint_path`` is ``None``, ``reason`` explains why sampling should
    fall back to ComfyUI's native PyTorch path.
    """
    if tela_disabled():
        return None, None, "disabled by TIMELINE_DIRECTOR_DISABLE_TELA"
    if not tela_enabled_for_model(model):
        return None, None, "disabled by MiniMaxH3TelaSwitch"
    if find_director_library() is None:
        return None, None, "patched Tela library not found"
    if highres_tiling:
        return None, None, "highres_tiling is enabled"
    if abs(float(cfg) - 1.0) > 1e-6:
        return None, None, f"cfg={cfg} != 1.0"

    if not _is_minimax_h3_model(model):
        return None, None, "model is not MiniMaxH3"

    checkpoint = _extract_checkpoint_path(model)
    if checkpoint is None:
        return None, None, "model has no local .safetensors checkpoint path"

    if extract_tela_loras(model) is None:
        return None, None, "model has untracked weight or object patches"

    options = getattr(model, "model_options", None) or {}
    for unsupported in (
        "model_function_wrapper",
        "sampler_cfg_function",
        "sampler_post_cfg_function",
        "sampler_pre_cfg_function",
    ):
        if options.get(unsupported):
            return None, None, f"model_options has {unsupported}"

    drift_state = options.get(_DRIFT_CONTROL_KEY)
    denoise_fn = options.get("denoise_mask_function")
    if denoise_fn is not None and getattr(denoise_fn, "__self__", None) is not drift_state:
        return None, None, "model has custom denoise_mask_function"

    wrappers = options.get("wrappers") or {}
    from comfy.patcher_extension import WrappersMP

    for group_key, group_map in wrappers.items():
        if not group_map:
            continue
        if group_key == WrappersMP.APPLY_MODEL and isinstance(group_map, dict):
            extra_keys = [k for k in group_map.keys() if k != _DRIFT_CONTROL_KEY]
            if not extra_keys:
                continue
        return None, None, f"model has unsupported wrappers ({group_key})"

    t_opts = options.get("transformer_options") or {}
    if t_opts.get("patches_replace") or t_opts.get("patches"):
        return None, None, "model has transformer_options patches"

    sampler_name = _resolve_sampler_name(sampler)
    if sampler_name is None:
        return None, None, "sampler is not supported by Tela bridge"

    if not isinstance(positive, (list, tuple)) or len(positive) != 1:
        return None, None, "positive conditioning must have exactly 1 entry"
    text, metadata = positive[0]
    if not torch.is_tensor(text) or text.ndim != 3 or text.shape[0] != 1 or text.shape[-1] != 5120 or text.shape[1] < 1:
        return None, None, "positive conditioning is not MiniMax H3 text embeddings"
    if isinstance(metadata, dict):
        for key in ("mask", "area", "timestep_start", "timestep_end", "hooks"):
            if metadata.get(key) is not None:
                return None, None, f"conditioning metadata has unsupported key {key}"

    return checkpoint, sampler_name, "ok"


def can_use_tela_single_stage(model: Any, sampler: Any, sigmas: Any) -> bool:
    """Fast pre-check during graph expansion (before conditioning is encoded)."""
    if tela_disabled() or not tela_enabled_for_model(model) or find_director_library() is None:
        return False
    if not _is_minimax_h3_model(model):
        return False
    if _extract_checkpoint_path(model) is None:
        return False
    if extract_tela_loras(model) is None:
        return False
    if _resolve_sampler_name(sampler) is None:
        return False
    if torch.is_tensor(sigmas) and (sigmas.numel() < 2 or float(sigmas.reshape(-1)[-1].item()) != 0.0):
        return False
    return True


def _condition_rows(latents: list[torch.Tensor], pack_fn, width: int, strength: float, seed: int) -> torch.Tensor:
    """Match ComfyUI MiniMaxH3Model._cond_video_rows / _cond_audio_rows."""
    rows = []
    for item in latents:
        tensor = item.detach().to(device="cpu", dtype=torch.float32)
        if pack_fn.__name__ == "patchify_video" and tensor.ndim == 4:
            tensor = tensor.unsqueeze(2)
        row = pack_fn(tensor)
        if strength < 1.0:
            rng = torch.Generator("cpu").manual_seed(int(seed))
            noise = torch.randn(row.shape, generator=rng, dtype=torch.float32)
            row = strength * row + (1.0 - strength) * noise
        rows.append(row)
    return torch.cat(rows, dim=0) if rows else torch.empty((0, width), dtype=torch.float32)


def _expand_mask(mask: torch.Tensor | None, target_shape: tuple[int, ...]) -> torch.Tensor:
    if mask is None:
        return torch.empty(0, dtype=torch.float32)
    m = mask.detach().to(device="cpu", dtype=torch.float32).clamp(0.0, 1.0)
    if m.ndim == len(target_shape) + 1 and m.shape[0] == 1:
        m = m[0]
    m = m.expand(target_shape).contiguous()
    return m


def build_director_request(
    *,
    video_start: torch.Tensor,
    video_clean: torch.Tensor,
    video_noise: torch.Tensor,
    audio_start: torch.Tensor | None,
    audio_clean: torch.Tensor | None,
    audio_noise: torch.Tensor | None,
    positive: list[tuple[torch.Tensor, dict[str, Any]]],
    sigmas: torch.Tensor,
    seed: int,
    sampler_name: str,
    video_shift: float,
    audio_shift: float,
    audio_scale: float,
    video_mask: torch.Tensor | None = None,
    audio_mask: torch.Tensor | None = None,
    drift_state: Any = None,
) -> dict[str, torch.Tensor]:
    """Pack a ComfyUI H3 sampling stage into Tela's safetensors request format."""
    from comfy.ldm.minimax.model import (
        AUDIO_COND_TIMESTEP,
        VISUAL_COND_TIMESTEP,
        PackedLayout,
        pack_audio,
        patchify_video,
    )

    text, metadata = positive[0]
    metadata = metadata or {}

    v_start = video_start[0].detach().to(device="cpu", dtype=torch.float32)
    v_clean = video_clean[0].detach().to(device="cpu", dtype=torch.float32)
    v_noise = video_noise[0].detach().to(device="cpu", dtype=torch.float32)
    t, h, w = v_clean.shape[1:]
    if h % 2 != 0 or w % 2 != 0:
        raise ValueError(f"Tela H3 requires even latent spatial dims, got {h}x{w}")

    if audio_clean is not None and audio_clean.numel() > 0:
        a_start = audio_start[0].detach().to(device="cpu", dtype=torch.float32)
        a_clean = audio_clean[0].detach().to(device="cpu", dtype=torch.float32)
        a_noise = (
            audio_noise[0].detach().to(device="cpu", dtype=torch.float32)
            if audio_noise is not None
            else torch.zeros_like(a_clean)
        )
    else:
        a_start = torch.empty((32, 2, 0), dtype=torch.float32)
        a_clean = torch.empty((32, 2, 0), dtype=torch.float32)
        a_noise = torch.empty((32, 2, 0), dtype=torch.float32)
        audio_scale = 1.0

    refs = metadata.get("minimax_refs") or []
    keyframes = metadata.get("minimax_keyframes") or []
    text_rows = int(text.shape[1])
    layout = PackedLayout(text_rows, t, h, w, int(a_clean.shape[-1]), keyframes=keyframes, refs=refs)

    visual_iters = {
        "cond": iter(item["latent"] for item in keyframes if item.get("latent") is not None),
        "ref_img": iter(item["latent"] for item in refs if item.get("latent") is not None),
    }
    audio_iters = {
        "cond_audio": iter(item["audio_latent"] for item in keyframes if item.get("audio_latent") is not None),
        "ref_audio": iter(item["audio_latent"] for item in refs if item.get("audio_latent") is not None),
    }
    visual_latents = [next(visual_iters[kind]) for _, _, kind in layout.segments if kind in visual_iters]
    audio_latents = [next(audio_iters[kind]) for _, _, kind in layout.segments if kind in audio_iters]

    grids = {
        "cond": iter(
            (item["latent"].shape[2] if item["latent"].ndim == 5 else 1, h // 2, w // 2)
            for item in keyframes
            if item.get("latent") is not None
        ),
        "ref_img": iter(
            (item.get("latent_t", 1), item["latent_h"] // 2, item["latent_w"] // 2)
            for item in refs
            if item["kind"] in ("image", "video", "video_audio")
        ),
        "video": iter(((t, h // 2, w // 2),)),
    }
    segments = [
        [start, end, _SEGMENT_KINDS.index(kind), *(next(grids[kind]) if kind in grids else (0, 0, 0))]
        for start, end, kind in layout.segments
        if kind != "audio" or start < end
    ]

    tags = metadata.get("minimax_token_tags")
    if tags is not None:
        tags_tensor = tags.detach().reshape(-1).to(device="cpu", dtype=torch.uint8)
    else:
        tags_tensor = torch.ones(text_rows, dtype=torch.uint8)

    visual_aug = float(metadata.get("minimax_visual_cond_noise_aug", VISUAL_COND_TIMESTEP))
    audio_aug = float(metadata.get("minimax_audio_cond_noise_aug", AUDIO_COND_TIMESTEP))

    sigmas_cpu = sigmas.detach().to(device="cpu", dtype=torch.float32).contiguous()
    steps = int(sigmas_cpu.numel()) - 1

    use_dynamic_drift = (
        drift_state is not None
        and not bool(getattr(drift_state, "selflift_hard_lock", False))
        and int(getattr(drift_state, "prefix_steps", 0)) > 0
    )

    if use_dynamic_drift:
        mask_v = _expand_mask(video_mask, tuple(v_clean.shape))
        if mask_v.numel() == 0:
            mask_v = torch.ones_like(v_clean)
    elif video_mask is not None and bool((video_mask < 1.0 - 1e-6).any()):
        mask_v = _expand_mask(video_mask, tuple(v_clean.shape))
    else:
        mask_v = torch.empty(0, dtype=torch.float32)

    if a_clean.numel() > 0 and audio_mask is not None and bool((audio_mask < 1.0 - 1e-6).any()):
        mask_a = _expand_mask(audio_mask, tuple(a_clean.shape))
    else:
        mask_a = torch.empty(0, dtype=torch.float32)

    request: dict[str, torch.Tensor] = {
        "segments": torch.tensor(segments, dtype=torch.int32),
        "positions": layout.position_ids.detach().to(device="cpu", dtype=torch.float64),
        "tags": tags_tensor,
        "text": text[0].detach().to(device="cpu", dtype=torch.bfloat16),
        "cond_video": _condition_rows(visual_latents, patchify_video, 96, visual_aug, int(seed)),
        "cond_audio": _condition_rows(audio_latents, pack_audio, 32, audio_aug, int(seed) + 1),
        "visual_aug": torch.tensor(visual_aug, dtype=torch.float32),
        "audio_aug": torch.tensor(audio_aug, dtype=torch.float32),
        "video": v_start,
        "clean_video": v_clean,
        "noise_video": v_noise,
        "mask_video": mask_v,
        "video_t": torch.tensor(t, dtype=torch.int32),
        "video_h": torch.tensor(h, dtype=torch.int32),
        "video_w": torch.tensor(w, dtype=torch.int32),
        "audio": a_start,
        "clean_audio": a_clean,
        "noise_audio": a_noise,
        "mask_audio": mask_a,
        "audio_t": torch.tensor(int(a_clean.shape[-1]), dtype=torch.int32),
        "audio_scale": torch.tensor(float(audio_scale), dtype=torch.float32),
        "step_noise_video": torch.empty((0, *v_clean.shape), dtype=torch.float32),
        "step_noise_audio": torch.empty((0, *a_clean.shape), dtype=torch.float32),
        "sigmas": sigmas_cpu,
        "sampler": torch.tensor(list(sampler_name.encode("ascii")), dtype=torch.uint8),
        "shift_video": torch.tensor(float(video_shift), dtype=torch.float32),
        "shift_audio": torch.tensor(float(audio_shift), dtype=torch.float32),
    }

    if use_dynamic_drift:
        prefix_steps = int(drift_state.prefix_steps)
        taper_steps = min(DRIFT_CONTROL_TAPER_STEPS, prefix_steps)
        base_weights = temporal_prefix_weights(prefix_steps, taper_steps)
        schedule = getattr(drift_state, "sigmas", None) or sigmas_cpu
        weight_rows = []
        for step in range(steps):
            ratio = matched_noise_ratio(float(sigmas_cpu[step].item()), schedule)
            weight_rows.append([float(w_val) * float(ratio) for w_val in base_weights])
        request["director_prefix"] = torch.tensor(prefix_steps, dtype=torch.int32)
        request["director_weights"] = torch.tensor(weight_rows, dtype=torch.float32)

    return {key: value.contiguous() for key, value in request.items()}


def unload_comfy_vram() -> None:
    import comfy.model_management

    comfy.model_management.unload_all_models()
    comfy.model_management.soft_empty_cache()


def run_packed_request(
    engine: DirectorEngine,
    request_tensors: dict[str, torch.Tensor],
    tag: str = "stage",
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Serialize ``request_tensors`` to a temporary safetensors file and run Tela."""
    import comfy.model_management
    import folder_paths

    comfy.model_management.throw_exception_if_processing_interrupted()
    temp_root = Path(folder_paths.get_temp_directory())
    temp_root.mkdir(parents=True, exist_ok=True)
    work_dir = Path(tempfile.mkdtemp(prefix=f"timeline-tela-{tag}-", dir=temp_root))
    try:
        req_path = work_dir / "request.safetensors"
        save_file(request_tensors, str(req_path))
        return engine.render(req_path)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def model_shifts_and_scale(model: Any, has_audio: bool) -> tuple[float, float, float]:
    ms = model.get_model_object("model_sampling")
    video_shift = float(getattr(ms, "shift", 12.0))
    audio_shift = getattr(ms, "audio_shift", None)
    if audio_shift is None:
        audio_shift_val = 3.0
        audio_scale = 1.0
    else:
        audio_shift_val = float(audio_shift)
        audio_scale = float(getattr(ms, "audio_scale", video_shift / audio_shift_val)) if has_audio else 1.0
    return video_shift, audio_shift_val, audio_scale


def sample_single_stage_tela(
    *,
    model: Any,
    positive: Any,
    latent_image: dict[str, Any],
    sampler: Any,
    sigmas: torch.Tensor,
    seed: int,
    cfg: float = 1.0,
) -> dict[str, Any] | None:
    """Run one-stage MiniMax H3 sampling via Tela if eligible; return None to fall back."""
    import comfy.model_management
    import comfy.nested_tensor
    import comfy.sample
    import latent_preview

    checkpoint, sampler_name, reason = check_tela_eligibility(model, positive, sampler, cfg=cfg)
    if checkpoint is None or sampler_name is None:
        logging.info("[TimelineDirector Tela] single-stage fallback to ComfyUI (%s)", reason)
        return None

    sigmas_cpu = sigmas.detach().to(device="cpu", dtype=torch.float32).contiguous()
    if sigmas_cpu.numel() < 2 or float(sigmas_cpu[-1].item()) != 0.0:
        return None

    samples = comfy.sample.fix_empty_latent_channels(
        model,
        latent_image["samples"],
        latent_image.get("downscale_ratio_spacial", None),
        latent_image.get("downscale_ratio_temporal", None),
    )
    nested = getattr(samples, "is_nested", False)
    streams = list(samples.unbind()) if nested else [samples]
    video_raw = streams[0]
    audio_raw = streams[1] if len(streams) > 1 else None
    if video_raw.ndim != 5 or video_raw.shape[0] != 1 or video_raw.shape[1] != 24:
        return None
    if video_raw.shape[-2] % 2 != 0 or video_raw.shape[-1] % 2 != 0:
        return None

    raw_mask = latent_image.get("noise_mask")
    video_mask = None
    audio_mask = None
    if raw_mask is not None:
        if getattr(raw_mask, "is_nested", False):
            masks = list(raw_mask.unbind())
            video_mask = masks[0] if len(masks) > 0 else None
            audio_mask = masks[1] if len(masks) > 1 else None
        else:
            video_mask = raw_mask
        if video_mask is not None:
            if video_mask.ndim == 3:
                video_mask = video_mask[:, None, None]
            elif video_mask.ndim == 4:
                video_mask = video_mask[:, :, None]
            if tuple(video_mask.shape[-2:]) not in ((1, 1), tuple(video_raw.shape[-2:])):
                b_m, c_m, t_m = video_mask.shape[:3]
                video_mask = torch.nn.functional.interpolate(
                    video_mask.reshape(b_m * t_m, c_m, *video_mask.shape[-2:]).float(),
                    size=tuple(video_raw.shape[-2:]),
                    mode="bilinear",
                    align_corners=False,
                ).reshape(b_m, c_m, t_m, *video_raw.shape[-2:])

    latent_format = model.get_model_object("latent_format")
    video_shift, audio_shift, audio_scale = model_shifts_and_scale(model, has_audio=audio_raw is not None)
    video_clean = latent_format.process_in(video_raw.float())
    audio_clean = (
        latent_format.process_in(audio_raw.float()) * audio_scale
        if audio_raw is not None
        else None
    )

    packed_for_noise = (
        comfy.nested_tensor.NestedTensor([video_raw, audio_raw])
        if nested and audio_raw is not None
        else video_raw
    )
    noise = comfy.sample.prepare_noise(packed_for_noise, seed, latent_image.get("batch_index", None))
    noise_streams = list(noise.unbind()) if getattr(noise, "is_nested", False) else [noise]
    video_noise = noise_streams[0].float()
    audio_noise = noise_streams[1].float() if len(noise_streams) > 1 else None

    sigma0 = float(sigmas_cpu[0].item())
    video_start = torch.lerp(video_clean, video_noise, sigma0)
    audio_start = torch.lerp(audio_clean, audio_noise, sigma0) if audio_clean is not None else None

    drift_state = (getattr(model, "model_options", None) or {}).get(_DRIFT_CONTROL_KEY)
    request = build_director_request(
        video_start=video_start,
        video_clean=video_clean,
        video_noise=video_noise,
        audio_start=audio_start,
        audio_clean=audio_clean,
        audio_noise=audio_noise,
        positive=positive,
        sigmas=sigmas_cpu,
        seed=seed,
        sampler_name=sampler_name,
        video_shift=video_shift,
        audio_shift=audio_shift,
        audio_scale=audio_scale,
        video_mask=video_mask,
        audio_mask=audio_mask,
        drift_state=drift_state,
    )

    library = find_director_library()
    assert library is not None
    loras = extract_tela_loras(model)
    if loras is None:
        return None
    total_steps = int(sigmas_cpu.numel()) - 1
    callback = latent_preview.prepare_callback(model, total_steps)
    logging.info(
        "[TimelineDirector Tela] single-stage start: steps=%d latent=%s sampler=%s drift=%s loras=%d checkpoint=%s",
        total_steps,
        tuple(video_raw.shape),
        sampler_name,
        bool(drift_state is not None),
        len(loras),
        Path(checkpoint).name,
    )

    unload_comfy_vram()
    try:
        with open_director_engine(library, checkpoint, sampler_name, loras) as engine:
            video_np, audio_np, _, _ = run_packed_request(engine, request, tag="single")
    except comfy.model_management.InterruptProcessingException:
        raise
    except Exception as exc:
        logging.warning("[TimelineDirector Tela] single-stage runtime fallback to ComfyUI: %s", exc)
        return None

    video_out = latent_format.process_out(torch.from_numpy(video_np).reshape(video_raw.shape))
    out_streams = [video_out]
    if audio_raw is not None:
        audio_tensor = torch.from_numpy(audio_np).reshape(audio_raw.shape)
        if audio_scale != 1.0:
            audio_tensor = audio_tensor / audio_scale
        out_streams.append(latent_format.process_out(audio_tensor))
    out_packed = comfy.nested_tensor.NestedTensor(out_streams) if nested else out_streams[0]
    try:
        callback(total_steps - 1, out_packed, out_packed, total_steps)
    except Exception:
        pass

    result = latent_image.copy()
    result["samples"] = out_packed.to(
        device=comfy.model_management.intermediate_device(),
        dtype=comfy.model_management.intermediate_dtype(),
    )
    logging.info("[TimelineDirector Tela] single-stage complete")
    return result


class MiniMaxH3LoraLoader:
    """Load a MiniMax H3 LoRA onto a MODEL with transparent Tela passthrough and native fallback."""

    def __init__(self) -> None:
        self._loaded_lora: tuple[str, dict[str, Any]] | None = None

    @classmethod
    def INPUT_TYPES(cls):
        import folder_paths

        return {
            "required": {
                "model": ("MODEL",),
                "lora_name": (["none", *folder_paths.get_filename_list("loras")], {"default": "none"}),
                "strength_model": ("FLOAT", {"default": 1.0, "min": -10.0, "max": 10.0, "step": 0.05}),
                "apply_mode": (
                    list(_VALID_LORA_MODES),
                    {
                        "default": "auto",
                        "tooltip": "Tela LoRA mode: auto (branch, or fold when required by adapter overrides like Acc-8Step/pi-H3), branch (fast online adapter), fold (merge into weights), or ref (reference tokens only).",
                    },
                ),
            }
        }

    RETURN_TYPES = ("MODEL",)
    RETURN_NAMES = ("model",)
    FUNCTION = "load_lora"
    CATEGORY = "MiniMax H3"
    DESCRIPTION = "Load a MiniMax H3 LoRA onto a MODEL with native Tela acceleration passthrough and ComfyUI fallback. Chain multiple nodes to stack LoRAs."
    SEARCH_ALIASES = ["minimax h3 lora", "h3 lora", "tela lora", "load lora"]

    def load_lora(self, model, lora_name, strength_model, apply_mode="auto"):
        if lora_name == "none" or float(strength_model) == 0.0:
            return (model,)

        import comfy.sd
        import comfy.utils
        import folder_paths

        lora_path = folder_paths.get_full_path_or_raise("loras", lora_name)
        lora = None
        if self._loaded_lora is not None:
            if self._loaded_lora[0] == lora_path:
                lora = self._loaded_lora[1]
            else:
                self._loaded_lora = None
        if lora is None:
            lora = comfy.utils.load_torch_file(lora_path, safe_load=True)
            self._loaded_lora = (lora_path, lora)

        patched_model, _ = comfy.sd.load_lora_for_models(model, None, lora, float(strength_model), 0.0)
        record_tela_lora(model, patched_model, lora_path, float(strength_model), mode=str(apply_mode))
        return (patched_model,)


class MiniMaxH3TelaSwitch:
    """Turn internal Tela acceleration on or off for the connected H3 MODEL branch."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "model": ("MODEL",),
                "enabled": ("BOOLEAN", {
                    "default": True,
                    "label_on": "Tela ON",
                    "label_off": "Tela OFF",
                    "tooltip": "On: allow Tela acceleration when eligible. Off: force the native ComfyUI sampler path for this MODEL branch.",
                }),
            }
        }

    RETURN_TYPES = ("MODEL",)
    RETURN_NAMES = ("model",)
    FUNCTION = "switch"
    CATEGORY = "MiniMax H3"
    DESCRIPTION = "Switch internal Tela runtime acceleration on or off for the connected H3 MODEL branch without restarting ComfyUI. Place it after the LoRA or SigmaShift node (or anywhere on the MODEL wire before the sampler); changes apply to the next run."
    SEARCH_ALIASES = ["tela switch", "tela on off", "tela toggle", "disable tela", "tela acceleration"]

    def switch(self, model, enabled=True):
        if model is None:
            raise ValueError("MiniMaxH3TelaSwitch requires a MiniMax H3 MODEL input")
        switched = model.clone()
        switched.model_options[_TELA_MODEL_ENABLED_KEY] = bool(enabled)
        return (switched,)
