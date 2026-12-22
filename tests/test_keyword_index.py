# Copyright (c) 2026 Aereo Labs Ltd
"""Keyword recall saves its index next to the store and uses it while the store
has not changed; a changed store or a damaged index is built again, and a note
that is removed leaves none of its words in the saved index.

Run from the repository root:  python -m unittest discover -s tests
"""
import hashlib
import json
import os
import tempfile
import unittest
from unittest import mock

from aereolabs_memory import backup, config, ranking, recall, store_io

NOTES = [
    "The deploy script needs Node 22; it fails on Node 20 with a fetch error.",
    "Prefer tabs over spaces in makefiles.",
    "The staging database is Postgres 16 and its backups run every night at 02:00.",
    "The zebracorn feature flag stays off in production until the audit ends.",
]
PROMPT = "when do the staging database backups run"


def ids_hash(ids):
    return hashlib.sha256("\n".join(sorted(ids)).encode("utf-8")).hexdigest()


class KeywordIndex(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = self._tmp.name
        env = mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_DIR": self.dir})
        env.start()
        self.addCleanup(env.stop)
        self.index = os.path.join(self.dir, "keyword-index.json")
        self.ids = []
        for text in NOTES:
            e = store_io.new_entry(text, tag="fact")
            store_io.append(e)
            self.ids.append(e["id"])

    def found(self, prompt=PROMPT):
        return [r["content"] for r in recall.via_keywords(prompt, 5)]

    def saved(self):
        with open(self.index, encoding="utf-8") as f:
            return json.load(f)

    def test_keyword_recall_saves_its_index_next_to_the_store(self):
        self.assertEqual(self.found(), [NOTES[2]])
        self.assertTrue(os.path.isfile(self.index))
        self.assertEqual(self.saved()["key"][4], ids_hash(self.ids))
        self.assertEqual(self.saved()["v"], 3)

    def test_the_saved_index_is_used_while_the_store_is_unchanged(self):
        self.found()
        with mock.patch.object(ranking.BM25, "__init__", side_effect=AssertionError("built")):
            self.assertEqual(self.found(), [NOTES[2]])
            self.assertEqual(self.found("which node version does the deploy script need"),
                             [NOTES[0]])

    def test_a_note_added_since_is_found_and_the_index_saved_again(self):
        self.found()
        e = store_io.new_entry("Kitchen deliveries arrive on Tuesday mornings.", tag="fact")
        store_io.append(e)
        self.assertEqual(self.found("when do kitchen deliveries arrive"),
                         ["Kitchen deliveries arrive on Tuesday mornings."])
        self.assertEqual(self.saved()["key"][4], ids_hash(self.ids + [e["id"]]))

    def test_a_damaged_index_is_not_used_and_is_built_again(self):
        self.found()
        good = self.saved()
        broken_word = dict(good, postings=dict(good["postings"], backups=[99, 1]))
        wrong_count = dict(good, postings=dict(good["postings"], backups=[2, 500]))
        for damage in (b"{not json", b"[]", json.dumps(dict(good, lens="x")).encode(),
                       json.dumps(broken_word).encode(), json.dumps(wrong_count).encode(),
                       b"[" * 100000):
            with self.subTest(damage=damage[:40]):
                with open(self.index, "wb") as f:
                    f.write(damage)
                self.assertEqual(self.found(), [NOTES[2]])
                self.assertEqual(self.saved(), good)

    def test_an_index_saved_with_older_word_lists_is_built_again(self):
        self.found()
        for v in (1, 2):
            with self.subTest(v=v):
                old = dict(self.saved(), v=v)
                with open(self.index, "w", encoding="utf-8") as f:
                    json.dump(old, f)
                self.assertEqual(self.found(), [NOTES[2]])
                self.assertEqual(self.saved()["v"], 3)

    def test_an_index_saved_for_another_store_is_not_used(self):
        self.found()
        other = self.saved()
        other["postings"]["backups"] = [0, 1]
        other["key"][1] -= 1
        with open(self.index, "w", encoding="utf-8") as f:
            json.dump(other, f)
        self.assertEqual(self.found(), [NOTES[2]])

    def test_a_removed_note_leaves_none_of_its_words_in_the_index(self):
        self.found("is the zebracorn feature flag on in production")
        self.assertIn("zebracorn", self.saved()["postings"])
        store_io.update(lambda es: [e for e in es if e["id"] != self.ids[3]])
        self.assertFalse(os.path.exists(self.index))
        self.assertEqual(self.found("is the zebracorn feature flag on in production"), [])
        self.assertNotIn("zebracorn", self.saved()["postings"])

    def test_a_restore_deletes_the_index(self):
        self.found()
        with tempfile.TemporaryDirectory() as copies:
            copy = os.path.join(copies, "store-20261212-000000.jsonl")
            with open(config.store_path(), "rb") as src, open(copy, "wb") as dst:
                dst.write(b"".join(line for line in src if b"zebracorn" not in line))
            backup.restore(*backup.read_copy(copy)[:3])
        self.assertFalse(os.path.exists(self.index))

    def test_no_index_is_saved_while_another_process_holds_the_store(self):
        with store_io.store_lock(config.store_path(), 0.2) as have:
            self.assertTrue(have)
            self.assertEqual(self.found(), [NOTES[2]])
        self.assertFalse(os.path.exists(self.index))

    def test_no_index_is_saved_from_a_store_that_changed_while_it_was_read(self):
        real = store_io.load

        def read_then_add(path=None, *args, **kwargs):
            entries = real(path, *args, **kwargs)
            store_io.append(store_io.new_entry("Added while the store was read.", tag="fact"))
            return entries

        with mock.patch.object(store_io, "load", read_then_add):
            self.assertEqual(self.found(), [NOTES[2]])
        self.assertFalse(os.path.exists(self.index))


if __name__ == "__main__":
    unittest.main()
