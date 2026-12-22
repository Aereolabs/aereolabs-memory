# Copyright (c) 2026 Aereo Labs Ltd
"""A store with a line that is not a note: reading skips it, but nothing rewrites
the store and so deletes that line; only a last line cut by an append is let go.

Run from the repository root:  python -m unittest discover -s tests
"""
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from aereolabs_memory import cli, config, store_io  # noqa: E402


class CorruptStore(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        env = mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_DIR": self._tmp.name,
                                           "AEREOLABS_MEMORY_EMBED_HOST": "192.0.2.1"})
        env.start()
        self.addCleanup(env.stop)
        self.store = config.store_path()
        self.a = store_io.new_entry("the first note, about the staging server", tag="ops")
        self.b = store_io.new_entry("the second note, about the release checklist", tag="ops")

    def write(self, *lines):
        with open(self.store, "wb") as f:
            f.write(b"".join(lines))

    def line(self, entry):
        return json.dumps(entry).encode("utf-8") + b"\n"

    def raw(self):
        with open(self.store, "rb") as f:
            return f.read()

    def cli(self, *argv):
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, err.getvalue()

    def assert_refused(self, line, *argv):
        before = self.raw()
        code, err = self.cli(*argv)
        self.assertEqual(code, 1)
        self.assertIn("line %d of the store can not be read" % line, err)
        self.assertEqual(self.raw(), before)

    def test_a_broken_line_in_the_middle_is_not_deleted_by_a_remove(self):
        self.write(self.line(self.a), b'{"id": "1", "content": "half a no\n', self.line(self.b))
        self.assertEqual([e["id"] for e in store_io.load()], [self.a["id"], self.b["id"]])
        self.assert_refused(2, "remove", self.b["id"])

    def test_a_broken_first_line_is_not_deleted(self):
        self.write(b"not json at all\n", self.line(self.a), self.line(self.b))
        self.assert_refused(1, "remove", self.a["id"])

    def test_a_complete_last_line_that_is_broken_is_not_deleted(self):
        self.write(self.line(self.a), self.line(self.b), b'{"id": "2", "content": \n')
        self.assert_refused(3, "remove", self.a["id"])

    def test_a_line_of_bytes_that_are_not_utf8_is_not_deleted(self):
        bad = b'{"id": "5", "content": "caf\xe9 written in latin-1"}\n'
        self.write(self.line(self.a), bad, self.line(self.b))
        self.assertEqual([e["id"] for e in store_io.load()], [self.a["id"], self.b["id"]])
        self.assert_refused(2, "remove", self.b["id"])

    def test_a_line_without_id_or_text_is_not_deleted(self):
        for odd in ({"content": "no id"}, {"id": "3", "content": ["not", "text"]}, [1, 2]):
            with self.subTest(odd=odd):
                self.write(self.line(self.a), json.dumps(odd).encode() + b"\n", self.line(self.b))
                self.assert_refused(2, "remove", self.b["id"])

    def test_an_id_that_is_not_text_is_not_a_note(self):
        for odd in ({"id": ["a"], "content": "a list for an id"}, {"id": 777, "content": "a number"}):
            with self.subTest(odd=odd):
                self.write(self.line(self.a), json.dumps(odd).encode() + b"\n", self.line(self.b))
                self.assertEqual([e["id"] for e in store_io.load()], [self.a["id"], self.b["id"]])
                self.assertEqual(self.cli("list")[0], 0)
                self.assert_refused(2, "remove", self.b["id"])

    def test_pin_unpin_and_clear_refuse_too(self):
        self.write(self.line(self.a), b"{broken\n", self.line(self.b))
        for argv in (("pin", self.a["id"]), ("unpin", self.a["id"]), ("clear", "--tag", "ops")):
            with self.subTest(argv=argv):
                self.assert_refused(2, *argv)

    def test_a_last_line_cut_by_an_append_is_let_go(self):
        self.write(self.line(self.a), self.line(self.b), b'{"id": "4", "content": "cut sh')
        self.assertEqual(self.cli("remove", self.b["id"])[0], 0)
        self.assertEqual(store_io.load(strict=True), [self.a])
        self.assertEqual(self.raw().replace(b"\r\n", b"\n"), self.line(self.a))

    def test_an_add_after_a_cut_last_line_drops_it_and_the_store_stays_whole(self):
        self.write(self.line(self.a), self.line(self.b), b'{"id": "4", "content": "cut sh')
        self.assertEqual(self.cli("add", "a note added after the cut one")[0], 0)
        self.assertEqual(self.cli("add", "and one more")[0], 0)
        notes = store_io.load(strict=True)
        self.assertEqual([e["content"] for e in notes[2:]],
                         ["a note added after the cut one", "and one more"])
        self.assertEqual(self.raw(), self.line(self.a) + self.line(self.b)
                         + b"".join(self.line(e) for e in notes[2:]))
        self.assertEqual(self.cli("pin", self.a["id"])[0], 0)
        self.assertEqual(self.cli("remove", self.b["id"])[0], 0)

    def test_an_add_after_a_whole_last_note_without_a_line_break_keeps_it(self):
        self.write(self.line(self.a), self.line(self.b)[:-1])
        self.assertEqual(self.cli("add", "a note added after it")[0], 0)
        self.assertEqual([e["id"] for e in store_io.load(strict=True)[:2]],
                         [self.a["id"], self.b["id"]])

    def test_an_add_after_a_whole_last_note_and_a_form_feed_keeps_it(self):
        for tail in (b"\x0c", b"\x0b", b" \x0c\t"):
            with self.subTest(tail=tail):
                self.write(self.line(self.a), self.line(self.b)[:-1] + tail)
                self.assertEqual(self.cli("add", "a note added after it")[0], 0)
                self.assertEqual([e["id"] for e in store_io.load(strict=True)[:2]],
                                 [self.a["id"], self.b["id"]])

    def test_a_cut_last_line_that_is_dropped_is_kept_in_the_dropped_file(self):
        cut = b'{"id": "4", "content": "the deploy key moved to the vault'
        dropped = self.store + ".dropped"
        for argv in (("add", "a note added after the cut one"), ("remove", self.b["id"])):
            with self.subTest(argv=argv):
                self.write(self.line(self.a), self.line(self.b), cut)
                with contextlib.suppress(FileNotFoundError):
                    os.remove(dropped)
                self.assertEqual(self.cli(*argv)[0], 0)
                with open(dropped, "rb") as f:
                    self.assertEqual(f.read(), cut + b"\n")
                self.assertNotIn(b"vault", self.raw())

    def test_list_search_and_stats_name_the_broken_line_on_stderr(self):
        self.write(self.line(self.a), b"{broken\n", self.line(self.b))
        for argv in (("list",), ("search", "staging server"), ("stats",)):
            with self.subTest(argv=argv):
                code, err = self.cli(*argv)
                self.assertEqual(code, 0)
                self.assertIn("warning: line 2 of the store can not be read as a note", err)
                self.assertIn("left out", err)
        self.write(self.line(self.a), self.line(self.b), b'{"id": "4", "content": "cut sh')
        for argv in (("list",), ("search", "staging server"), ("stats",)):
            with self.subTest(cut=argv):
                code, err = self.cli(*argv)
                self.assertEqual(code, 0)
                self.assertIn("warning: line 3 of the store, the last one, was cut short", err)
        self.write(self.line(self.a), self.line(self.b))
        for argv in (("list",), ("search", "staging server"), ("stats",)):
            with self.subTest(clean=argv):
                self.assertEqual(self.cli(*argv), (0, ""))

    def test_the_session_is_told(self):
        self.write(self.line(self.a), b"{broken\n", self.line(self.b))
        spec = importlib.util.spec_from_file_location(
            "session_start_for_corrupt_store", os.path.join(ROOT, "hooks", "session_start.py"))
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO("{}")), contextlib.redirect_stdout(out):
            hook.run()
        ctx = json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"]
        self.assertIn("line 2 of the store can not be read", ctx)
        self.assertNotIn(self._tmp.name, ctx)


    def test_a_device_named_as_a_file_is_refused_not_read(self):
        # A copy, a model file or the store that is not a regular file was opened and
        # read: a device gives nothing or never ends, a FIFO blocks the open itself.
        with self.assertRaises(OSError):
            os.close(config.open_given(os.devnull, os.O_RDONLY))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs FIFOs")
    def test_a_fifo_in_place_of_the_store_is_refused_without_blocking(self):
        os.mkfifo(self.store, 0o600)
        failed = []

        def read():
            try:
                store_io.load()
            except OSError as ex:
                failed.append(ex)
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        reader.join(10)
        self.assertFalse(reader.is_alive(), "load() blocked on a FIFO")
        self.assertEqual(len(failed), 1)

if __name__ == "__main__":
    unittest.main()
