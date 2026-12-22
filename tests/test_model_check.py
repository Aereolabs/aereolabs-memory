# Copyright (c) 2026 Aereo Labs Ltd
"""The embedding model is loaded only when its files match the SHA-256
fingerprints in config.MODEL_SHA256.

Run from the repository root:  python -m unittest discover -s tests
Needs numpy (the embedding service's dependency); fastembed is replaced by a fake.
"""
import hashlib
import os
import re
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from aereolabs_memory import config  # noqa: E402

try:
    import numpy  # noqa: F401
    from aereolabs_memory import embed_service
except ImportError:
    embed_service = None

NAME = "test/fake-model"
FILES = {"model_optimized.onnx": b"weights", "tokenizer.json": b"{}", "sub/config.json": b"{\"a\": 1}"}
PINS = {rel: hashlib.sha256(data).hexdigest() for rel, data in FILES.items()}


@unittest.skipIf(embed_service is None, "numpy is not installed")
class ModelCheck(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.model_dir = os.path.join(self._tmp.name, "snapshot")
        for rel, data in FILES.items():
            self._write(rel, data)
        self.loaded = []
        self.calls = []
        self.on_download = None
        fake = types.ModuleType("fastembed")
        fake.TextEmbedding = self._fake_text_embedding
        self._patches = [
            mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_DIR": os.path.join(self._tmp.name, "data"),
                                         "AEREOLABS_MEMORY_MODEL": NAME}),
            mock.patch.dict(config.MODEL_SHA256, {NAME: PINS}),
            mock.patch.dict(sys.modules, {"fastembed": fake}),
            mock.patch.object(embed_service, "_model", None),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _write(self, rel, data):
        path = os.path.join(self.model_dir, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)

    def _fake_text_embedding(self, model_name, cache_dir, local_files_only, lazy_load):
        self.calls.append(local_files_only)
        self.assertTrue(lazy_load)
        if not local_files_only and self.on_download:
            self.on_download()
        loaded = self.loaded
        model = types.SimpleNamespace(_model_dir=self.model_dir,
                                      load_onnx_model=lambda: loaded.append(model_name))
        return types.SimpleNamespace(model=model)

    def test_matching_files_are_loaded(self):
        self.assertTrue(embed_service.check_model_files(NAME, self.model_dir))
        embed_service.get_model()
        self.assertEqual(self.loaded, [NAME])
        self.assertEqual(self.calls, [True])

    def test_a_changed_file_is_not_loaded(self):
        self._write("model_optimized.onnx", b"weightz")
        with self.assertRaisesRegex(embed_service.ModelMismatch, "model_optimized.onnx has sha256"):
            embed_service.check_model_files(NAME, self.model_dir)
        with self.assertRaisesRegex(embed_service.ModelUnavailable, "do not match the SHA-256") as cm:
            embed_service.get_model()
        self.assertIn("Delete the folder %s " % config.model_cache_dir(), str(cm.exception))
        self.assertEqual(self.loaded, [])
        self.assertEqual(self.calls, [True, False])
        self.assertIsNone(embed_service._model)
        self.assertTrue(os.path.isfile(os.path.join(self.model_dir, "model_optimized.onnx")),
                        "a folder outside the model cache was removed")

    def _copy_in_the_cache(self):
        repo = os.path.join(config.model_cache_dir(), "models--test--fake-model")
        self.model_dir = os.path.join(repo, "snapshots", "rev1")
        for rel, data in FILES.items():
            self._write(rel, data)
        self._write("model_optimized.onnx", b"damaged")
        return repo

    def _download_writes_good_files(self, seen, repo):
        def download():
            seen.append(os.path.exists(repo))
            for rel, data in FILES.items():
                self._write(rel, data)
        self.on_download = download

    def test_a_damaged_copy_in_the_cache_is_removed_before_the_download(self):
        repo = self._copy_in_the_cache()
        os.makedirs(os.path.join(repo, "blobs"))
        seen = []
        self._download_writes_good_files(seen, repo)
        embed_service.get_model()
        self.assertEqual(seen, [False])
        self.assertEqual(self.calls, [True, False])
        self.assertEqual(self.loaded, [NAME])
        self.assertFalse(os.path.exists(os.path.join(repo, "blobs")))
        self.assertTrue(os.path.isdir(config.model_cache_dir()))

    def test_a_copy_that_does_not_load_is_removed_before_the_download(self):
        repo = self._copy_in_the_cache()
        self._write("model_optimized.onnx", FILES["model_optimized.onnx"])
        seen = []
        self._download_writes_good_files(seen, repo)
        original = self._fake_text_embedding

        def fails_once_from_the_cache(model_name, cache_dir, local_files_only, lazy_load):
            te = original(model_name, cache_dir, local_files_only, lazy_load)
            if local_files_only:
                te.model.load_onnx_model = mock.Mock(side_effect=RuntimeError("bad onnx"))
            return te

        with mock.patch.object(sys.modules["fastembed"], "TextEmbedding", fails_once_from_the_cache):
            embed_service.get_model()
        self.assertEqual(seen, [False])
        self.assertEqual(self.loaded, [NAME])

    def test_a_link_in_the_cache_is_not_followed_when_cleaning(self):
        outside = os.path.join(self._tmp.name, "outside")
        os.makedirs(outside)
        link = os.path.join(config.model_cache_dir(), "models--test--fake-model")
        try:
            os.symlink(outside, link, target_is_directory=True)
        except (OSError, NotImplementedError) as ex:
            self.skipTest("cannot create links here: %s" % ex)
        self.model_dir = os.path.join(link, "snapshots", "rev1")
        for rel, data in FILES.items():
            self._write(rel, data)
        self._write("model_optimized.onnx", b"damaged")
        with self.assertRaises(embed_service.ModelUnavailable):
            embed_service.get_model()
        self.assertTrue(os.path.isfile(os.path.join(outside, "snapshots", "rev1", "model_optimized.onnx")))
        self.assertTrue(os.path.islink(link))

    def test_a_missing_file_is_not_loaded(self):
        os.remove(os.path.join(self.model_dir, "tokenizer.json"))
        with self.assertRaisesRegex(embed_service.ModelMismatch, "tokenizer.json missing"):
            embed_service.check_model_files(NAME, self.model_dir)

    def test_an_extra_file_is_not_loaded(self):
        self._write("extra.onnx", b"x")
        with self.assertRaisesRegex(embed_service.ModelMismatch, "extra.onnx not expected"):
            embed_service.check_model_files(NAME, self.model_dir)

    def _link_or_skip(self, target, rel):
        path = os.path.join(self.model_dir, *rel.split("/"))
        try:
            os.symlink(target, path)
        except (OSError, NotImplementedError) as ex:
            self.skipTest("cannot create links here: %s" % ex)

    def _check_in_thread(self):
        """Run the check in a daemon thread so a regression that opens a FIFO fails
        the test instead of hanging the run."""
        result = []

        def run():
            try:
                result.append(embed_service.check_model_files(NAME, self.model_dir))
            except Exception as ex:
                result.append(ex)

        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(10)
        self.assertFalse(t.is_alive(), "check_model_files hung")
        return result[0]

    def test_a_link_to_a_regular_file_is_loaded(self):
        blob = os.path.join(self._tmp.name, "blob")
        with open(blob, "wb") as f:
            f.write(FILES["model_optimized.onnx"])
        os.remove(os.path.join(self.model_dir, "model_optimized.onnx"))
        self._link_or_skip(blob, "model_optimized.onnx")
        self.assertTrue(embed_service.check_model_files(NAME, self.model_dir))

    def test_a_broken_link_is_not_loaded(self):
        os.remove(os.path.join(self.model_dir, "tokenizer.json"))
        self._link_or_skip(os.path.join(self._tmp.name, "nowhere"), "tokenizer.json")
        with self.assertRaisesRegex(embed_service.ModelMismatch,
                                    "tokenizer.json is not a regular file"):
            embed_service.check_model_files(NAME, self.model_dir)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFOs exist only on POSIX")
    def test_a_fifo_is_not_opened(self):
        os.mkfifo(os.path.join(self.model_dir, "extra.fifo"))
        res = self._check_in_thread()
        self.assertIsInstance(res, embed_service.ModelMismatch)
        self.assertIn("extra.fifo is not a regular file", str(res))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFOs exist only on POSIX")
    def test_a_link_to_a_fifo_is_not_opened(self):
        fifo = os.path.join(self._tmp.name, "blob.fifo")
        os.mkfifo(fifo)
        os.remove(os.path.join(self.model_dir, "tokenizer.json"))
        self._link_or_skip(fifo, "tokenizer.json")
        res = self._check_in_thread()
        self.assertIsInstance(res, embed_service.ModelMismatch)
        self.assertIn("tokenizer.json is not a regular file", str(res))

    def test_a_model_without_pins_is_not_checked(self):
        self.assertFalse(embed_service.check_model_files("other/model", self.model_dir))

    def test_the_default_model_is_pinned(self):
        pins = config.MODEL_SHA256[config.DEFAULT_MODEL]
        self.assertIn("model_optimized.onnx", pins)
        for digest in pins.values():
            self.assertRegex(digest, re.compile(r"^[0-9a-f]{64}$"))


if __name__ == "__main__":
    unittest.main()
