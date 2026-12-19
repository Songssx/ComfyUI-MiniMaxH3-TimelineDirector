"""Offline regression for Tela LoRA/object-patch accounting with official MiniMaxH3SigmaShift.

Run with ComfyUI's Python (no GPU or checkpoint loading):
    D:\\ComfyUI\\venv\\Scripts\\python.exe tests\\smoke_tela_patch_accounting.py
"""
from __future__ import annotations

import gc
import importlib
import os
import sys
import tempfile
import types
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMFY_ROOT = ROOT.parents[1]
sys.path.insert(0, str(COMFY_ROOT))

import torch  # noqa: E402
from comfy.model_patcher import ModelPatcher  # noqa: E402
from comfy.model_sampling import ModelSamplingAV  # noqa: E402
from comfy_extras.nodes_minimax_h3 import MiniMaxH3SigmaShift  # noqa: E402

pkg = types.ModuleType("m3td_patch_accounting_test")
pkg.__path__ = [str(ROOT)]
sys.modules[pkg.__name__] = pkg
tela = importlib.import_module("m3td_patch_accounting_test.tela_handoff")


class MiniMaxH3(torch.nn.Module):
    def __init__(self):
        super().__init__()
        self.dummy = torch.nn.Parameter(torch.zeros(1))
        self.model_type = types.SimpleNamespace(name="FLOW_AV")
        self.model_config = types.SimpleNamespace(
            sampling_settings={"shift": 1.0, "audio_shift": None, "multiplier": 1000}
        )
        self.model_sampling = ModelSamplingAV(self.model_config)


def sigma_shift(patcher, video=12.0, audio=3.0):
    out = MiniMaxH3SigmaShift.execute(patcher, video, audio)
    return out.result[0] if hasattr(out, "result") else out[0]


def tracked_lora(base, path):
    patched = base.clone()
    patched.patches["dummy"] = [(1.0, None, 1.0, None, None)]
    patched.patches_uuid = uuid.uuid4()
    tela.record_tela_lora(base, patched, path, 1.0, mode="auto")
    return patched


def main() -> None:
    os.environ.pop("TIMELINE_DIRECTOR_DISABLE_TELA", None)
    dev = torch.device("cpu")
    with tempfile.TemporaryDirectory() as tmp:
        lora_path = str(Path(tmp) / "test-lora.safetensors")
        Path(lora_path).write_bytes(b"stub")
        expected = ((lora_path, 1.0, "auto"),)
        base = ModelPatcher(MiniMaxH3(), dev, dev)
        assert tela.extract_tela_loras(base) == ()

        # LoRA -> MiniMaxH3SigmaShift (the node order used by the real workflow).
        shifted = sigma_shift(tracked_lora(base, lora_path))
        assert set(shifted.object_patches) == {"model_sampling"}
        assert tela.extract_tela_loras(shifted) == expected, "official SigmaShift object patch must be transparent"
        assert tela.model_shifts_and_scale(shifted, has_audio=True) == (12.0, 3.0, 4.0)

        # MiniMaxH3SigmaShift -> LoRA.
        shifted_base = sigma_shift(base, 9.0, 2.25)
        assert tela.extract_tela_loras(shifted_base) == ()
        shifted_then_lora = tracked_lora(shifted_base, lora_path)
        assert tela.extract_tela_loras(shifted_then_lora) == expected

        # Any other object patch is still untracked -> fallback.
        other_object = shifted.clone()
        other_object.add_object_patch("some_other_layer", torch.nn.Identity())
        assert tela.extract_tela_loras(other_object) is None

        # Extra weight patch after LoRA (UUID changes) -> fallback.
        extra_weights = shifted.clone()
        extra_weights.patches["other.weight"] = [(1.0, None, 1.0, None, None)]
        extra_weights.patches_uuid = uuid.uuid4()
        assert tela.extract_tela_loras(extra_weights) is None

        # Weight wrapper patch -> fallback.
        wrapped = shifted.clone()
        wrapped.add_weight_wrapper("dummy", lambda weight: weight)
        assert tela.extract_tela_loras(wrapped) is None

        # Untracked LoRA-style weight patches (SigmaShift only, no tracker data) -> fallback.
        untracked = sigma_shift(base)
        untracked.patches["dummy"] = [(1.0, None, 1.0, None, None)]
        untracked.patches_uuid = uuid.uuid4()
        assert tela.extract_tela_loras(untracked) is None

        # MiniMaxH3TelaSwitch: per-branch runtime switch; default enabled when absent.
        switch = tela.MiniMaxH3TelaSwitch()
        switched_off = switch.switch(base, False)[0]
        assert tela.tela_enabled_for_model(base) is True, "default must stay enabled when no switch is present"
        assert tela.tela_enabled_for_model(switched_off) is False
        assert tela._TELA_MODEL_ENABLED_KEY not in base.model_options, "switch must not mutate its input MODEL"
        switched_off_shifted = sigma_shift(switched_off)
        assert tela.tela_enabled_for_model(switched_off_shifted) is False
        switched_on = switch.switch(switched_off, True)[0]
        assert tela.tela_enabled_for_model(switched_on) is True

        original_find = tela.find_director_library
        tela.find_director_library = lambda: Path(lora_path)
        try:
            reason_off = tela.check_tela_eligibility(switched_off_shifted, None, None, cfg=2.0)[2]
            assert reason_off == "disabled by MiniMaxH3TelaSwitch", reason_off
            reason_on = tela.check_tela_eligibility(switched_on, None, None, cfg=2.0)[2]
            assert reason_on == "cfg=2.0 != 1.0", "enabled switch must pass the Tela switch gate, got: " + reason_on
            assert tela.can_use_tela_single_stage(switched_off_shifted, None, None) is False
        finally:
            tela.find_director_library = original_find

        # The flag survives tracked LoRA + SigmaShift in both positions.
        on_lora = sigma_shift(switch.switch(tracked_lora(base, lora_path), True)[0])
        assert tela.tela_enabled_for_model(on_lora) is True
        assert tela.extract_tela_loras(on_lora) == expected
        off_lora = sigma_shift(switch.switch(tracked_lora(base, lora_path), False)[0])
        assert tela.tela_enabled_for_model(off_lora) is False
        assert tela.extract_tela_loras(off_lora) == expected
        assert tela.tela_enabled_for_model(sigma_shift(tracked_lora(switched_off, lora_path))) is False

        del (
            other_object, extra_weights, wrapped, untracked, shifted, shifted_base, shifted_then_lora, base,
            switched_off, switched_off_shifted, switched_on, on_lora, off_lora,
        )
    gc.collect()
    print("tela patch accounting smoke test: PASS")


if __name__ == "__main__":
    main()
