"""Focused smoke test for Tela LoRA passthrough tracking and MiniMaxH3LoraLoader."""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import sys
import tempfile
import types
import uuid
from pathlib import Path

from aiohttp import web
from server import PromptServer


class _FlowAV:
    name = "FLOW_AV"


class _MiniMaxModel:
    model_type = _FlowAV()


class _FakeModelPatcher:
    def __init__(self):
        self.model = _MiniMaxModel()
        self.model_options: dict = {}
        self.patches: dict = {}
        self.object_patches: dict = {}
        self.weight_wrapper_patches: dict = {}
        self.patches_uuid = uuid.uuid4()

    def clone(self) -> _FakeModelPatcher:
        cloned = _FakeModelPatcher()
        cloned.model = self.model
        cloned.model_options = copy.deepcopy(self.model_options)
        cloned.patches = dict(self.patches)
        cloned.object_patches = dict(self.object_patches)
        cloned.weight_wrapper_patches = dict(self.weight_wrapper_patches)
        cloned.patches_uuid = self.patches_uuid
        return cloned

    def simulate_lora_patch(self, key: str) -> _FakeModelPatcher:
        patched = self.clone()
        patched.patches[key] = [("lora", 1.0)]
        patched.patches_uuid = uuid.uuid4()
        return patched


def _load_plugin(plugin_dir: Path):
    if not hasattr(PromptServer, "instance"):
        PromptServer.instance = types.SimpleNamespace(routes=web.RouteTableDef())
    package_name = "minimax_h3_tela_lora_smoke"
    spec = importlib.util.spec_from_file_location(
        package_name,
        plugin_dir / "__init__.py",
        submodule_search_locations=[str(plugin_dir)],
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[package_name] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module, sys.modules[f"{package_name}.tela_handoff"]


def main() -> None:
    plugin_dir = Path(__file__).resolve().parents[1]
    plugin, th = _load_plugin(plugin_dir)

    # 1. Node registration and locales.
    assert "MiniMaxH3LoraLoader" in plugin.NODE_CLASS_MAPPINGS
    assert plugin.NODE_CLASS_MAPPINGS["MiniMaxH3LoraLoader"] is th.MiniMaxH3LoraLoader
    assert plugin.NODE_DISPLAY_NAME_MAPPINGS["MiniMaxH3LoraLoader"] == "MiniMax H3 Load LoRA"
    for locale in ("en", "zh"):
        defs = json.loads((plugin_dir / "locales" / locale / "nodeDefs.json").read_text(encoding="utf-8"))
        assert "MiniMaxH3LoraLoader" in defs, f"Missing MiniMaxH3LoraLoader in locales/{locale}/nodeDefs.json"

    # 2. Bypass behavior for "none" and strength 0.
    base = _FakeModelPatcher()
    assert th.extract_tela_loras(base) == ()
    loader = th.MiniMaxH3LoraLoader()
    assert loader.load_lora(base, "none", 1.0, "branch")[0] is base
    assert loader.load_lora(base, "any.safetensors", 0.0, "branch")[0] is base

    with tempfile.TemporaryDirectory(prefix="tela_lora_smoke_") as tmp:
        lora_a = Path(tmp) / "acc_8step.safetensors"
        lora_b = Path(tmp) / "style_fold.safetensors"
        lora_a.write_bytes(b"")
        lora_b.write_bytes(b"")

        # 3. Single LoRA + chained second LoRA.
        m1 = base.simulate_lora_patch("block.0.weight")
        th.record_tela_lora(base, m1, lora_a, 0.8, mode="branch")
        assert th.extract_tela_loras(m1) == ((str(lora_a.resolve()), 0.8, "branch"),)

        # Cloned model preserves LoRA metadata and UUID.
        m1_clone = m1.clone()
        assert th.extract_tela_loras(m1_clone) == ((str(lora_a.resolve()), 0.8, "branch"),)

        m2 = m1.simulate_lora_patch("block.1.weight")
        th.record_tela_lora(m1, m2, lora_b, 0.5, mode="fold")
        expected = (
            (str(lora_a.resolve()), 0.8, "branch"),
            (str(lora_b.resolve()), 0.5, "fold"),
        )
        assert th.extract_tela_loras(m2) == expected

        # 4. Engine options ordering and encoding.
        opts = th.build_engine_options("C:/models/h3.safetensors", "euler", expected)
        assert opts[3] == ("lora", "none")
        assert opts[4] == ("lora", (str(lora_a.resolve()), 0.8, "branch"))
        assert opts[5] == ("lora", (str(lora_b.resolve()), 0.5, "fold"))
        auto_opts = th.build_engine_options(
            "C:/models/h3.safetensors", "euler", ((str(lora_a.resolve()), 1.0, "auto"),)
        )
        assert auto_opts[4] == ("lora", (str(lora_a.resolve()), 1.0, "branch"))
        encoded_opt = th._encode_option("lora", (lora_a, 0.75, "ref"))
        assert encoded_opt.startswith(b"lora=")
        assert encoded_opt.endswith(b":0.75:ref")

        # 4b. Auto branch -> fold promotion in open_director_engine.
        seen_calls: list[list] = []
        orig_cls = th.DirectorEngine
        try:
            class _FakeEngine:
                def __init__(self, library, options):
                    seen_calls.append(list(options))
                    for k, v in options:
                        if k == "lora" and isinstance(v, tuple) and Path(v[0]).name == "acc_8step.safetensors" and v[2] == "branch":
                            raise RuntimeError("acc_8step.safetensors: contains DiT adapter weight overrides and requires :fold on an INT8/BF16 base checkpoint")

            th.DirectorEngine = _FakeEngine
            th.open_director_engine(
                "h3.dll",
                "C:/models/h3.safetensors",
                "euler",
                (
                    (str(lora_a.resolve()), 1.0, "auto"),
                    (str(lora_b.resolve()), 0.5, "auto"),
                ),
            )
            assert len(seen_calls) == 2
            assert seen_calls[0][4] == ("lora", (str(lora_a.resolve()), 1.0, "branch"))
            assert seen_calls[0][5] == ("lora", (str(lora_b.resolve()), 0.5, "branch"))
            # Only acc_8step.safetensors is promoted; style_fold.safetensors stays branch!
            assert seen_calls[1][4] == ("lora", (str(lora_a.resolve()), 1.0, "fold"))
            assert seen_calls[1][5] == ("lora", (str(lora_b.resolve()), 0.5, "branch"))
        finally:
            th.DirectorEngine = orig_cls

        # 5. Untracked patch invalidates tracking so Tela safely falls back.
        untracked = m2.simulate_lora_patch("unknown.patch")
        assert th.extract_tela_loras(untracked) is None

        # Adding a tracked LoRA after an untracked patch must still stay invalidated.
        after_untracked = untracked.simulate_lora_patch("block.2.weight")
        th.record_tela_lora(untracked, after_untracked, lora_a, 1.0, mode="branch")
        assert th.extract_tela_loras(after_untracked) is None

        # Object patches or weight_wrapper_patches invalidate Tela eligibility.
        obj_patched = m1.clone()
        obj_patched.object_patches["diffusion_model.foo"] = object()
        assert th.extract_tela_loras(obj_patched) is None

        wrap_patched = m1.clone()
        wrap_patched.weight_wrapper_patches["k"] = [object()]
        assert th.extract_tela_loras(wrap_patched) is None

    print("smoke_tela_lora.py: OK")


if __name__ == "__main__":
    main()
