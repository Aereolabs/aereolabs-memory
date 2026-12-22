# Copyright (c) 2026 Aereo Labs Ltd
"""A removed note leaves no vector behind in vectors.npz, and a damaged
vectors.npz is not used.

Run from the repository root:  python -m unittest discover -s tests
Needs numpy (the embedding service's dependency); the model is replaced by a fake.
"""
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from aereolabs_memory import config, store_io  # noqa: E402

try:
    import numpy as np
    from aereolabs_memory import embed_service
except ImportError:
    embed_service = None


def _fake_embed(texts):
    vecs = np.zeros((len(texts), config.EXPECTED_DIM), dtype=np.float32)
    vecs[:, 0] = [len(t) for t in texts]
    vecs[:, 1:3] = (1.0, 2.0)
    return vecs / np.linalg.norm(vecs, axis=1, keepdims=True)


@unittest.skipIf(embed_service is None, "numpy is not installed")
class VectorCache(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        self.store = os.path.join(self.dir, config.STORE_FILE)
        self.npz = os.path.join(self.dir, config.VECTOR_CACHE)
        self._patches = [mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_DIR": self.dir}),
                         mock.patch.object(embed_service, "embed", _fake_embed)]
        for p in self._patches:
            p.start()
        embed_service._vec_cache.clear()
        embed_service._state.update(sig=None, entries=[], vecs=None, bm25=None)

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        embed_service._vec_cache.clear()
        embed_service._state.update(sig=None, entries=[], vecs=None, bm25=None)
        self._tmp.cleanup()

    def _refresh(self):
        embed_service.refresh()

    def _write_cache(self, hashes, vecs, model=None):
        np.savez(self.npz, hashes=np.array(hashes), vecs=vecs,
                 model=np.array(model or config.model_name()))

    def _errors(self):
        with open(os.path.join(self.dir, config.ERROR_LOG), encoding="utf-8") as f:
            return f.read()

    def test_store_changed_within_the_same_clock_tick_is_read_again(self):
        store_io.append(store_io.new_entry("the first note to embed", tag="t"), self.store)
        self._refresh()
        st = os.stat(self.store)
        store_io.append(store_io.new_entry("the second note to embed", tag="t"), self.store)
        os.utime(self.store, ns=(st.st_atime_ns, st.st_mtime_ns))
        self._refresh()
        self.assertEqual(len(embed_service._state["entries"]), 2)

    def test_store_rewritten_with_the_same_size_and_time_is_read_again(self):
        store_io.append(store_io.new_entry("the first note to embed", tag="t"), self.store)
        self._refresh()
        st = os.stat(self.store)
        with open(self.store, "rb") as f:
            raw = f.read().replace(b"the first note", b"the other note")
        tmp = self.store + ".new"
        with open(tmp, "wb") as f:
            f.write(raw)
        os.replace(tmp, self.store)  # a new file in place of the old one, as every rewrite does
        os.utime(self.store, ns=(st.st_atime_ns, st.st_mtime_ns))
        now = os.stat(self.store)
        self.assertEqual((now.st_size, now.st_mtime_ns), (st.st_size, st.st_mtime_ns))
        self._refresh()
        self.assertEqual([e["content"] for e in embed_service._state["entries"]],
                         ["the other note to embed"])

    def test_vectors_of_another_length_are_computed_again_for_any_model(self):
        e = store_io.append(store_io.new_entry("a note for another model", tag="t"), self.store)
        embed_service._vec_cache[self._hash(e)] = np.ones(3, dtype=np.float32)
        with mock.patch.object(config, "model_name", return_value="someone/other-model"):
            self._refresh()
        self.assertEqual(embed_service._state["vecs"].shape, (1, config.EXPECTED_DIM))
        embed_service._state.pop("width", None)

    def test_damaged_cache_is_not_loaded(self):
        good = _fake_embed(["one", "three"])
        nan = good.copy()
        nan[0, 0] = np.nan
        for name, hashes, vecs in (
                ("wrong width", ["a", "b"], good[:, :3]),
                ("more hashes than vectors", ["a", "b", "c"], good),
                ("not a table", ["a", "b"], good[0]),
                ("not numbers", ["a", "b"], np.array(["x", "y"])),
                ("not finite", ["a", "b"], nan)):
            with self.subTest(name):
                self._write_cache(hashes, vecs)
                embed_service._load_vector_cache()
                self.assertEqual(embed_service._vec_cache, {})
                self.assertIn("vector cache load", self._errors())
                os.remove(os.path.join(self.dir, config.ERROR_LOG))

    def test_good_cache_is_loaded(self):
        self._write_cache(["a", "b"], _fake_embed(["one", "three"]))
        embed_service._load_vector_cache()
        self.assertEqual(set(embed_service._vec_cache), {"a", "b"})

    def _cached_hashes(self):
        with np.load(self.npz, allow_pickle=False) as data:
            return {str(h) for h in data["hashes"]}

    def _hash(self, e):
        return embed_service._sha1(embed_service._text_of(e))

    def test_remove_and_clear_leave_no_vectors(self):
        a = store_io.append(store_io.new_entry("the first note to embed", tag="t"), self.store)
        b = store_io.append(store_io.new_entry("the second note to embed", tag="t"), self.store)
        self._refresh()
        self.assertEqual(self._cached_hashes(), {self._hash(a), self._hash(b)})

        store_io.update(lambda es: [e for e in es if e["id"] != a["id"]], self.store)
        self._refresh()
        self.assertEqual(self._cached_hashes(), {self._hash(b)})

        store_io.update(lambda es: [], self.store)
        self._refresh()
        self.assertFalse(os.path.exists(self.npz))
        self.assertEqual(embed_service._vec_cache, {})

    def test_stale_vectors_on_disk_are_dropped_at_start(self):
        a = store_io.append(store_io.new_entry("a note that will be removed", tag="t"), self.store)
        b = store_io.append(store_io.new_entry("a note that stays in the store", tag="t"), self.store)
        self._refresh()
        store_io.update(lambda es: [e for e in es if e["id"] != a["id"]], self.store)
        embed_service._vec_cache.clear()
        embed_service._load_vector_cache()  # what the service does when it starts
        self._refresh()
        self.assertEqual(self._cached_hashes(), {self._hash(b)})


if __name__ == "__main__":
    unittest.main()
