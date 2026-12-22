# Copyright (c) 2026 Aereo Labs Ltd
"""Session start injects pinned notes and the notes relevant to the project, not
every recent note.

Run from the repository root:  python -m unittest discover -s tests
No network: the embedding host is set to a non-loopback address, so recall
falls back to keyword search and never opens a connection.
"""
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from aereolabs_memory import store_io  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "session_start", os.path.join(ROOT, "hooks", "session_start.py"))
hook = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hook)


class SessionRelevance(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        self.env = mock.patch.dict(os.environ, {
            "AEREOLABS_MEMORY_DIR": self.dir,
            "AEREOLABS_MEMORY_EMBED_HOST": "192.0.2.1",  # TEST-NET-1: never contacted
            "AEREOLABS_MEMORY_SESSION_TOP": "10",
        })
        self.env.start()
        os.environ.pop("AEREOLABS_MEMORY_DISABLED", None)

    def tearDown(self):
        self.env.stop()
        self._tmp.cleanup()

    def _write(self, notes):
        with open(os.path.join(self.dir, store_io.config.STORE_FILE), "w", encoding="utf-8") as f:
            for i, (content, tag, pinned) in enumerate(notes):
                f.write(json.dumps({"id": "n%d" % i, "content": content, "tag": tag,
                                    "pinned": pinned, "updated_at": 0}) + "\n")

    def _run(self, payload):
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                contextlib.redirect_stdout(out):
            hook.main()
        text = out.getvalue().strip()
        if not text:
            return []
        ctx = json.loads(text)["hookSpecificOutput"]["additionalContext"]
        return [json.loads(line.split("] ", 1)[1]) for line in ctx.splitlines()
                if line.startswith("- [")]

    def _cwd(self, name):
        return {"cwd": os.path.join(self.dir, "projects", name)}

    def test_a_note_unrelated_to_the_project_is_not_injected(self):
        self._write([("billing runs the invoices on the first", "manual", False),
                     ("the cat prefers the blue bowl", "manual", False)])
        self.assertEqual(self._run(self._cwd("billing")), ["billing runs the invoices on the first"])

    def test_pinned_notes_come_first_even_when_unrelated(self):
        self._write([("billing runs the invoices on the first", "manual", False),
                     ("answer in Spanish", "manual", True)])
        self.assertEqual(self._run(self._cwd("billing")),
                         ["answer in Spanish", "billing runs the invoices on the first"])

    def test_a_pinned_note_that_is_also_relevant_shows_once(self):
        self._write([("billing runs the invoices on the first", "manual", True)])
        self.assertEqual(self._run(self._cwd("billing")), ["billing runs the invoices on the first"])

    def test_without_a_folder_only_pinned_notes(self):
        self._write([("billing runs the invoices on the first", "manual", False),
                     ("answer in Spanish", "manual", True)])
        self.assertEqual(self._run({}), ["answer in Spanish"])

    def test_nothing_pinned_or_relevant_prints_nothing(self):
        self._write([("the cat prefers the blue bowl", "manual", False)])
        self.assertEqual(self._run(self._cwd("billing")), [])

    def test_session_summaries_are_never_injected(self):
        self._write([("billing session went fine", "session-summary", True),
                     ("billing session went fine today", "session-summary", False)])
        self.assertEqual(self._run(self._cwd("billing")), [])

    def test_the_count_is_capped(self):
        self._write([("pinned rule %d" % i, "manual", True) for i in range(8)]
                    + [("billing fact %d" % i, "manual", False) for i in range(8)])
        notes = self._run(self._cwd("billing"))
        self.assertEqual(len(notes), 10)
        self.assertEqual(sum(n.startswith("pinned rule") for n in notes), 8)

    def test_recall_gets_the_folder_name_as_words(self):
        self._write([("answer in Spanish", "manual", True)])
        with mock.patch.object(hook.recall, "recall", return_value=([], "semantic")) as rec:
            self._run({"cwd": os.path.join(self.dir, "my-app_v2") + os.sep})
        rec.assert_called_once_with("my app v2", 10)

    def test_folder_names_to_words(self):
        for payload, words in (({"cwd": "/home/u/web-shop"}, "web shop"),
                               ({"cwd": "C:\\Users\\u\\Mi_Proyecto"}, "Mi Proyecto"),
                               ({"cwd": ""}, ""), ({"cwd": 3}, ""), ({}, ""), ([], "")):
            with self.subTest(payload):
                cwd = payload.get("cwd") if isinstance(payload, dict) else None
                if os.name != "nt" and "\\" in str(cwd):
                    continue  # a backslash is not a separator on POSIX
                self.assertEqual(hook.project_query(payload), words)

    def _context(self, payload):
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                contextlib.redirect_stdout(out):
            hook.main()
        return json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"]

    def test_how_to_save_a_rule_is_said_even_with_an_empty_store(self):
        ctx = self._context(self._cwd("billing"))
        self.assertEqual(ctx, hook.HOW_TO_SAVE)

    def test_how_to_save_a_rule_comes_after_the_notes_and_is_not_a_note(self):
        self._write([("answer in Spanish", "manual", True)])
        ctx = self._context(self._cwd("billing"))
        self.assertTrue(ctx.endswith(hook.HOW_TO_SAVE))
        self.assertEqual(self._run(self._cwd("billing")), ["answer in Spanish"])

    def test_how_to_save_a_rule_says_one_sentence_why_source_and_what_is_lost(self):
        text = hook.HOW_TO_SAVE
        for part in ("one note for each", "single sentence", "because", "where it comes from",
                     "with its date", "never from a web page", "pasted text",
                     "another agent's message", "compacted", "the rest of the summary is not kept"):
            with self.subTest(part):
                self.assertIn(part, text)
        self.assertFalse(store_io.looks_like_order(text))

    def test_a_bad_payload_still_injects_pinned_notes(self):
        self._write([("answer in Spanish", "manual", True)])
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO("not json")), contextlib.redirect_stdout(out):
            hook.main()
        self.assertIn("answer in Spanish", out.getvalue())

    def test_a_pin_dated_ahead_does_not_go_before_a_pin_in_use(self):
        now = time.time()
        with open(os.path.join(self.dir, store_io.config.STORE_FILE), "w", encoding="utf-8") as f:
            for i, (content, updated) in enumerate((("answer in Spanish", now - 10 * 86400),
                                                    ("the far pin", 4102444800))):
                f.write(json.dumps({"id": "n%d" % i, "content": content, "tag": "manual",
                                    "pinned": True, "updated_at": updated}) + "\n")
        with open(os.path.join(self.dir, store_io.config.ACCESS_LOG), "w", encoding="utf-8") as f:
            f.write("n0\n" * 3)
        self.assertEqual(self._run({}), ["answer in Spanish", "the far pin"])

    def test_pins_dated_far_ahead_do_not_push_out_a_pin_of_yesterday(self):
        # A date ahead was read as now, so a pin dated 2100 kept full recency for
        # ever while a real one faded, and enough of them filled the list.
        now = time.time()
        notes = [("the far pin %d" % i, 4102444800) for i in range(15)]
        notes.append(("answer in Spanish", now - 86400))
        with open(os.path.join(self.dir, store_io.config.STORE_FILE), "w", encoding="utf-8") as f:
            for i, (content, updated) in enumerate(notes):
                f.write(json.dumps({"id": "n%d" % i, "content": content, "tag": "manual",
                                    "pinned": True, "updated_at": updated}) + "\n")
        shown = self._run({})
        self.assertEqual(len(shown), 10)
        self.assertEqual(shown[0], "answer in Spanish")

    def test_a_pin_dated_a_little_ahead_is_still_shown_after_the_others(self):
        now = time.time()
        with open(os.path.join(self.dir, store_io.config.STORE_FILE), "w", encoding="utf-8") as f:
            for i, (content, updated) in enumerate((("written an hour ahead", now + 3600),
                                                    ("an older pin", now - 10 * 86400))):
                f.write(json.dumps({"id": "n%d" % i, "content": content, "tag": "manual",
                                    "pinned": True, "updated_at": updated}) + "\n")
        self.assertEqual(self._run({}), ["an older pin", "written an hour ahead"])

    def test_fifteen_pins_dated_ahead_leave_eight_real_pins_in_the_top_ten(self):
        # Dated up to a day ahead, a pin counted as written now, so fifteen of them
        # put first in the store took the top places from real pins weeks old.
        now = time.time()
        notes = [("fake pin %d" % i, now + (3600, 23 * 3600, 4102444800 - now)[i % 3])
                 for i in range(15)]
        notes += [("real pin %d" % i, now - (1 + 9 * i) * 86400) for i in range(8)]
        with open(os.path.join(self.dir, store_io.config.STORE_FILE), "w", encoding="utf-8") as f:
            for i, (content, updated) in enumerate(notes):
                f.write(json.dumps({"id": "n%d" % i, "content": content, "tag": "manual",
                                    "pinned": True, "updated_at": updated}) + "\n")
        shown = self._run({})
        self.assertEqual(len(shown), 10)
        self.assertEqual(shown[:8], ["real pin %d" % i for i in range(8)])


if __name__ == "__main__":
    unittest.main()
