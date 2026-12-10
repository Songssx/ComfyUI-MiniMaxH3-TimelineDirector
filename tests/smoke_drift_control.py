"""Focused smoke test for experimental Drift-Control AV mask math."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import torch
from aiohttp import web
from server import PromptServer


class _FlowAV:
    name = "FLOW_AV"


class _MiniMaxModel:
    model_type = _FlowAV()


class _FakeModelPatcher:
    def __init__(self):
        self.model = _MiniMaxModel()
        self.model_options = {}
        self.mask_function = None
        self.wrappers = {}

    def clone(self):
        return _FakeModelPatcher()

    def set_model_denoise_mask_function(self, function):
        self.mask_function = function
        self.model_options["denoise_mask_function"] = function

    def add_wrapper_with_key(self, wrapper_type, key, wrapper):
        self.wrappers[(wrapper_type, key)] = wrapper


def _load_module(plugin_dir: Path):
    if not hasattr(PromptServer, "instance"):
        PromptServer.instance = types.SimpleNamespace(routes=web.RouteTableDef())
    package_name = "minimax_h3_drift_control_smoke"
    spec = importlib.util.spec_from_file_location(
        package_name, plugin_dir / "__init__.py",
        submodule_search_locations=[str(plugin_dir)],
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[package_name] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return sys.modules[f"{package_name}.drift_control_av"]


def main():
    drift = _load_module(Path(__file__).resolve().parents[1])
    schedule = torch.tensor([1.0, 0.8, 0.5, 0.2, 0.0])
    assert drift.drift_control_step_count(schedule) == 4
    assert abs(drift.next_schedule_sigma(0.8, schedule) - 0.5) < 1e-6
    assert abs(drift.matched_noise_ratio(0.8, schedule) - 0.625) < 1e-6
    assert drift.temporal_prefix_weights() == (
        1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0,
        0.75, 0.5, 0.25, 0.0,
    )

    # The packed tail represents audio. It must remain exactly unchanged.
    video_shape = (1, 2, 15, 2, 2)
    video_elements = 1 * 2 * 15 * 2 * 2
    packed = torch.ones((1, 1, video_elements + 17), dtype=torch.float32)
    output, h3_mask = drift.apply_dynamic_prefix_mask(
        packed, video_shape, ratio=0.5,
    )
    video = output[..., :video_elements].reshape(video_shape)
    expected = torch.tensor(
        [0.5] * 8 + [0.375, 0.25, 0.125, 0.0], dtype=torch.float32
    )
    assert torch.allclose(video[0, 0, :12, 0, 0], expected)
    assert torch.all(video[:, :, 12:] == 1)
    assert torch.equal(output[..., video_elements:], packed[..., video_elements:])
    assert h3_mask.shape == (1, 1, 15, 2, 2)
    assert torch.equal(h3_mask, torch.ceil(video[:, :1] * 256.0) / 256.0)

    short_output, _ = drift.apply_dynamic_prefix_mask(
        packed, video_shape, ratio=0.5, prefix_steps=7, taper_steps=4,
    )
    short_video = short_output[..., :video_elements].reshape(video_shape)
    short_expected = torch.tensor(
        [0.5] * 3 + [0.375, 0.25, 0.125, 0.0], dtype=torch.float32
    )
    assert torch.allclose(short_video[0, 0, :7, 0, 0], short_expected)
    assert torch.all(short_video[:, :, 7:] == 1)

    latent = {
        "samples": (
            torch.zeros(video_shape, dtype=torch.float32),
            torch.zeros((1, 2, 2, 8), dtype=torch.float32),
        )
    }
    patched = drift.install_drift_control_av_model(
        _FakeModelPatcher(), latent, schedule, prefix_steps=7,
    )
    assert patched.mask_function is not None
    state = patched.model_options["minimax_h3_timeline_drift_control_av"]
    state_packed = torch.ones(
        (1, 1, video_elements + latent["samples"][1].numel()),
        dtype=torch.float32,
    )
    live = patched.mask_function(
        torch.tensor([0.8]), state_packed, {"sigmas": schedule}
    )
    live_video = live[..., :video_elements].reshape(video_shape)
    assert abs(live_video[0, 0, 0, 0, 0].item() - 0.625) < 1e-6
    captured = {}

    def executor(*args, **kwargs):
        captured.update(kwargs)
        return "ok"

    assert state.apply_model_wrapper(executor, input="x") == "ok"
    assert torch.equal(captured["denoise_mask"], state.current_video_mask)

    # SelfLift changes only the video spatial grid. Drift-Control must rebuild
    # its packed mask for that stage while preserving the audio mask exactly.
    low_video_mask = torch.ones((1, 1, 15, 1, 1), dtype=torch.float32)
    locked_audio_mask = torch.zeros((1, 1, 1, 8), dtype=torch.float32)
    state.configure_selflift_stage(
        (1, 2, 15, 1, 1), low_video_mask, locked_audio_mask,
    )
    assert state.apply_model_wrapper(
        executor, torch.zeros((1, 1, 1)), torch.tensor([0.8])
    ) == "ok"
    assert state.current_video_mask.shape == (1, 1, 15, 1, 1)
    # SelfLift must retain the ordinary sigma-driven Drift-Control release for
    # video instead of turning the whole continuation prefix into a hard lock.
    assert abs(state.current_video_mask[0, 0, 0, 0, 0].item() - 0.625) < 1e-6
    assert torch.unique(state.current_video_mask[0, 0, :7, 0, 0]).numel() > 1
    # Audio has an independent mask: locked source audio remains untouched
    # even while the video prefix is dynamically released.
    assert torch.count_nonzero(state.current_audio_mask) == 0

    # Regression: ModelPatcher.clone() shares the same _DriftControlMaskState
    # reference between low_model and high_model. progressive_sample() must NOT
    # configure the high-resolution stage before low-resolution sampling runs.
    import os
    import comfy.k_diffusion.sampling
    import comfy.model_sampling
    import comfy.nested_tensor
    import comfy.samplers
    import comfy.sample
    import latent_preview
    selflift_nodes = sys.modules["minimax_h3_drift_control_smoke.selflift_runtime.nodes"]

    class _IdentityFormat:
        spacial_downscale_ratio = 16
        def process_in(self, x): return x
        def process_out(self, x): return x

    class _StubInner:
        model_type = _FlowAV()
        def process_latent_in(self, x): return x
        def process_latent_out(self, x): return x

    class _RectFlow(comfy.model_sampling.ModelSamplingDiscreteFlow, comfy.model_sampling.CONST):
        pass

    class _SharedStatePatcher:
        def __init__(self, options=None):
            self.model = _StubInner()
            self.load_device = torch.device("cpu")
            self.model_options = dict(options) if options is not None else {}
            self._ms = _RectFlow()
            self._ms.set_parameters(shift=12.0)
            self._fmt = _IdentityFormat()
        def clone(self):
            # Matches comfy.utils.deepcopy_list_dict: shallow-copies dict while
            # sharing the _DriftControlMaskState instance by reference.
            return _SharedStatePatcher(self.model_options)
        def get_model_object(self, name):
            if name == "model_sampling":
                return self._ms
            if name == "latent_format":
                return self._fmt
            return None
        def set_model_denoise_mask_function(self, fn):
            self.model_options["denoise_mask_function"] = fn
        def add_wrapper_with_key(self, wrapper_type, key, wrapper):
            self.model_options.setdefault("wrappers", {}).setdefault(wrapper_type, {})[key] = wrapper

    full_v = torch.zeros((1, 24, 7, 8, 12), dtype=torch.float32)
    full_a = torch.zeros((1, 32, 2, 16), dtype=torch.float32)
    full_vmask = torch.ones((1, 1, 7, 8, 12), dtype=torch.float32)
    full_vmask[:, :, :2] = 0.0
    full_amask = torch.zeros((1, 1, 1, 16), dtype=torch.float32)
    reg_latent = {
        "samples": comfy.nested_tensor.NestedTensor((full_v, full_a)),
        "noise_mask": comfy.nested_tensor.NestedTensor((full_vmask, full_amask)),
    }
    reg_sigmas = torch.tensor([1.0, 0.85, 0.65, 0.35, 0.0], dtype=torch.float32)
    reg_model = drift.install_drift_control_av_model(
        _SharedStatePatcher(), reg_latent, reg_sigmas, prefix_steps=2,
    )
    stage_shapes = []
    orig_sample = comfy.samplers.sample
    orig_fix = comfy.sample.fix_empty_latent_channels
    orig_cb = latent_preview.prepare_callback
    prev_disable = os.environ.get("TIMELINE_DIRECTOR_DISABLE_TELA")
    try:
        os.environ["TIMELINE_DIRECTOR_DISABLE_TELA"] = "1"
        comfy.sample.fix_empty_latent_channels = lambda m, s, *a, **k: s
        latent_preview.prepare_callback = lambda m, steps: (lambda *a, **k: None)

        def _fake_sample(m, noise, pos, neg, cfg, dev, sampler, sigmas, model_options,
                         latent_image=None, denoise_mask=None, callback=None, **kw):
            st = model_options["minimax_h3_timeline_drift_control_av"]
            stage_shapes.append(st.video_shape)
            v_s, a_s = latent_image.unbind()
            vm, am = denoise_mask.unbind()
            packed_m = torch.cat((
                vm.expand_as(v_s).reshape(1, 1, -1),
                am.expand_as(a_s).reshape(1, 1, -1),
            ), dim=-1)
            # This call crashed before the fix when high_drift_state overwrote
            # the shared video_shape before Stage 1 executed.
            model_options["denoise_mask_function"](sigmas[0:1], packed_m, {"sigmas": sigmas})
            steps = int(sigmas.numel()) - 1
            for step in range(steps):
                callback(step, latent_image, latent_image, steps)
            return latent_image

        comfy.samplers.sample = _fake_sample
        euler = comfy.samplers.KSAMPLER(comfy.k_diffusion.sampling.sample_euler)
        selflift_nodes.progressive_sample(
            reg_model, [(torch.zeros((1, 4, 5120)), {})], [(torch.zeros((1, 4, 5120)), {})],
            None, reg_latent, euler, reg_sigmas, seed=7, cfg=1.0,
            transition_step=2, lowres_scale=0.5, rho=0.0, w_min=0.5, w_max=1.0,
            latent_upsample="nearest",
        )
    finally:
        comfy.samplers.sample = orig_sample
        comfy.sample.fix_empty_latent_channels = orig_fix
        latent_preview.prepare_callback = orig_cb
        if prev_disable is None:
            os.environ.pop("TIMELINE_DIRECTOR_DISABLE_TELA", None)
        else:
            os.environ["TIMELINE_DIRECTOR_DISABLE_TELA"] = prev_disable

    assert stage_shapes == [(1, 24, 7, 4, 6), (1, 24, 7, 8, 12)], f"Unexpected stage shapes: {stage_shapes}"
    print("drift control AV smoke test: PASS")


if __name__ == "__main__":
    main()
