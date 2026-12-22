# Copyright (c) 2026 Aereo Labs Ltd
"""huggingface_hub's telemetry is off when the model is loaded, unless the user
set HF_HUB_DISABLE_TELEMETRY. The library reads it when it is imported, so the
check is made at the moment fastembed is imported. onnxruntime's telemetry events
(Windows) are turned off before the model is loaded.

Run from the repository root:  python -m unittest discover -s tests
Needs numpy (the embedding service's dependency); fastembed and onnxruntime are
replaced by fakes.
"""
import importlib.abc
import importlib.machinery
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

try:
    import numpy  # noqa: F401
    from aereolabs_memory import embed_service
except ImportError:
    embed_service = None


class _FakeFastembed(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Imports a fake fastembed and records the variable at import time."""

    def __init__(self):
        self.seen = []

    def find_spec(self, name, path=None, target=None):
        if name == "fastembed":
            return importlib.machinery.ModuleSpec(name, self)
        return None

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        self.seen.append(os.environ.get("HF_HUB_DISABLE_TELEMETRY"))

        class TextEmbedding:
            pass

        module.TextEmbedding = TextEmbedding


class _OwnDataFolder(unittest.TestCase):
    """The model folder is made under the data folder: each test gets its own, so the
    user's real one, or an AEREOLABS_MEMORY_DIR set where the suite runs, is never touched."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_DIR": os.path.join(tmp.name, "data")})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("AEREOLABS_MEMORY_MODEL_CACHE", None)


@unittest.skipIf(embed_service is None, "numpy is not installed")
class HfTelemetry(_OwnDataFolder):
    def _load(self, env):
        finder = _FakeFastembed()
        saved = sys.modules.pop("fastembed", None)
        sys.meta_path.insert(0, finder)
        try:
            with mock.patch.dict(os.environ, env, clear=False), \
                    mock.patch.dict(sys.modules, {"onnxruntime": types.ModuleType("onnxruntime")}), \
                    mock.patch.object(embed_service, "_model", None), \
                    mock.patch.object(embed_service.store_io, "log_error"), \
                    mock.patch.object(embed_service, "_load_checked", lambda *a: object()):
                if "HF_HUB_DISABLE_TELEMETRY" not in env:
                    os.environ.pop("HF_HUB_DISABLE_TELEMETRY", None)
                embed_service.get_model()
        finally:
            sys.meta_path.remove(finder)
            sys.modules.pop("fastembed", None)
            if saved is not None:
                sys.modules["fastembed"] = saved
        return finder.seen

    def test_off_by_default(self):
        self.assertEqual(self._load({}), ["1"])

    def test_user_choice_is_kept(self):
        self.assertEqual(self._load({"HF_HUB_DISABLE_TELEMETRY": "0"}), ["0"])


@unittest.skipIf(embed_service is None, "numpy is not installed")
class OnnxTelemetry(_OwnDataFolder):
    def _load(self, onnx):
        steps = []
        fastembed = types.ModuleType("fastembed")
        fastembed.TextEmbedding = object
        with mock.patch.dict(sys.modules, {"onnxruntime": onnx, "fastembed": fastembed}), \
                mock.patch.object(embed_service, "_model", None), \
                mock.patch.object(embed_service.store_io, "log_error",
                                  lambda what, err, *a: steps.append(what)), \
                mock.patch.object(embed_service, "_load_checked",
                                  lambda *a: steps.append("load") or object()):
            embed_service.get_model()
        return steps

    def test_telemetry_events_are_off_before_the_model_is_loaded(self):
        onnx = types.ModuleType("onnxruntime")
        steps = []
        onnx.disable_telemetry_events = lambda: steps.append("off")
        steps += self._load(onnx)
        self.assertEqual(steps, ["off", "load"])

    def test_an_onnxruntime_without_the_switch_says_so_and_still_loads_the_model(self):
        self.assertEqual(self._load(types.ModuleType("onnxruntime")), ["telemetry", "load"])


if __name__ == "__main__":
    unittest.main()
