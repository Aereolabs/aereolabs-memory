# Copyright (c) 2026 Aereo Labs Ltd
"""Arguments the CLI refuses, the port fallback and the cleaning of recalled notes.

Run from the repository root:  python -m unittest discover -s tests
"""
import contextlib
import io
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from aereolabs_memory import cli, config, ranking, recall, store_io  # noqa: E402


class CliArguments(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_DIR": self._tmp.name})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def _run(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = cli.main(list(argv))
            except SystemExit as ex:
                code = ex.code
        return code, out.getvalue(), err.getvalue()

    def test_top_below_one_is_refused(self):
        for argv in (("list", "--top", "0"), ("search", "staging", "--top", "0"),
                     ("list", "--top", "-3")):
            with self.subTest(argv):
                self.assertEqual(self._run(*argv)[0], 2)

    def test_clear_needs_exactly_one_of_tag_and_all(self):
        store_io.append(store_io.new_entry("a note that must survive a refused clear", tag="t"))
        for argv in (("clear",), ("clear", "--all", "--tag", "t")):
            with self.subTest(argv):
                self.assertEqual(self._run(*argv)[0], 2)
        self.assertEqual(len(store_io.load(config.store_path())), 1)

    def test_remove_pin_and_unpin_of_a_missing_id_fail(self):
        store_io.append(store_io.new_entry("a note that stays as it is", tag="t"))
        before = store_io.load(config.store_path())
        for command in ("remove", "pin", "unpin"):
            with self.subTest(command):
                code, out, err = self._run(command, "no-such-id")
                self.assertEqual(code, 1)
                self.assertIn("no entry with id no-such-id", err)
                self.assertEqual(out, "")
        self.assertEqual(store_io.load(config.store_path()), before)

    def test_a_missing_id_is_named_without_its_terminal_codes(self):
        # An id pasted from elsewhere could clear the screen or retitle the terminal.
        for command in ("remove", "pin", "unpin"):
            with self.subTest(command):
                code, _, err = self._run(command, "x\x1b[2J\x1b]0;owned\x07\u202ey")
                self.assertEqual(code, 1)
                self.assertNotRegex(err.rstrip("\n"), store_io.CONTROL)
                self.assertIn("no entry with id x\\x1b[2J\\x1b]0;owned\\x07\\u202ey", err)

    def test_a_store_that_is_a_folder_a_link_or_a_socket_fails_in_one_line(self):
        store = config.store_path()
        other = os.path.join(self._tmp.name, "elsewhere")

        def folder():
            os.mkdir(store)

        def link_to_a_file():
            with open(other, "w", encoding="utf-8") as f:
                f.write("")
            os.symlink(other, store)

        def socket_file():
            if not hasattr(socket, "AF_UNIX"):
                raise OSError("no Unix sockets")
            sock = socket.socket(socket.AF_UNIX)
            self.addCleanup(sock.close)
            sock.bind(store)

        def link_to_a_folder():
            os.mkdir(other)
            os.symlink(other, store, target_is_directory=True)

        def link_loop():
            os.symlink(other, store)
            os.symlink(store, other)

        def link_to_nothing():
            os.symlink(other, store)

        add = ("add", "a note written next to a hostile store")
        for make, argvs in ((folder, (("list",), add)), (link_to_a_file, (("list",), add)),
                            (socket_file, (("list",), add)),
                            (link_to_a_folder, (("list",), add)), (link_loop, (("list",), add)),
                            (link_to_nothing, (("list",), ("pin", "x"), add))):
            for argv in argvs:
                with self.subTest(make.__name__, argv=argv[0]):
                    try:
                        make()
                    except OSError as ex:  # a link needs a right Windows may not give
                        self.skipTest("can not make it here: %s" % ex)
                    try:
                        code, _, err = self._run(*argv)
                    finally:
                        for path in (store, other):
                            if os.path.isdir(path) and not os.path.islink(path):
                                os.rmdir(path)
                            elif os.path.lexists(path):
                                os.remove(path)
                    self.assertEqual(code, 1)
                    self.assertEqual(err.count("\n"), 1, err)
                    self.assertTrue(err.startswith("error: "), err)

    def test_long_note_is_cut_with_a_notice(self):
        code, _, err = self._run("add", "abcdefgh " * 60)
        self.assertEqual(code, 0)
        self.assertIn("only the first %d were stored" % store_io.MAX_CONTENT, err)
        self.assertEqual(len(store_io.load(config.store_path())[0]["content"]), store_io.MAX_CONTENT)

    def _contents(self):
        return [e["content"] for e in store_io.load(config.store_path())]

    def test_the_same_long_note_twice_is_stored_once(self):
        long = "abcdefgh " * 60
        self.assertEqual(self._run("add", long)[0], 0)
        code, out, _ = self._run("add", long)
        self.assertEqual(code, 0)
        self.assertIn("already stored", out)
        self.assertEqual(len(self._contents()), 1)

    def test_long_notes_that_differ_after_the_cut_are_both_stored(self):
        long = "abcdefgh " * 60
        self.assertEqual(self._run("add", long + "first ending")[0], 0)
        code, out, err = self._run("add", long + "second ending")
        self.assertEqual(code, 0)
        self.assertIn("stored [", out)
        self.assertIn("only the first %d were stored" % store_io.MAX_CONTENT, err)
        self.assertEqual(len(self._contents()), 2)

    def test_an_old_note_without_the_whole_text_hash_is_compared_as_before(self):
        long = "abcdefgh " * 60
        old = store_io.new_entry(long)
        del old["text_hash"]
        store_io.append(old)
        code, out, _ = self._run("add", long + "an ending the old note never kept")
        self.assertEqual(code, 0)
        self.assertIn("already stored", out)
        self.assertEqual(len(self._contents()), 1)
        self.assertEqual(self._run("add", "a short note that is new")[0], 0)
        self.assertEqual(len(self._contents()), 2)

    def test_list_and_add_print_no_terminal_escapes(self):
        # A note can reach the store with escapes from the hook or an old version;
        # ESC ]0; retitles the terminal and ESC [2J clears it.
        trap = "the build \x1b]0;owned\x07runs on \x1b[2JFridays"
        store_io.append(dict(store_io.new_entry("plain note"), content=trap, tag="t\x1b[2J"))
        code, out, _ = self._run("list")
        self.assertEqual(code, 0)
        self.assertIn("the build ]0;ownedruns on [2JFridays", out)
        code, said, _ = self._run("add", "the deploy \x1b]0;owned\x07waits \x1b[2Jfor review")
        self.assertEqual(code, 0)
        self.assertIn("the deploy ]0;ownedwaits [2Jfor review", said)
        for text in (out, said):
            self.assertNotRegex(text, r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")


    def test_a_note_dated_ahead_or_with_no_time_does_not_list_before_a_pin(self):
        # recency counted from a date decades ahead outweighed the pin; NaN made
        # the sort order arbitrary.
        pin = dict(store_io.new_entry("the real pin"), pinned=True,
                   updated_at=time.time() - 10 * 86400)
        store_io.append(pin)
        for i, updated in enumerate((4102444800, float("nan"))):
            store_io.append(dict(store_io.new_entry("note %d" % i), updated_at=updated))
        code, out, _ = self._run("list")
        self.assertEqual(code, 0)
        self.assertIn("the real pin", out.splitlines()[1])

    def test_a_note_dated_ahead_or_with_no_time_gets_no_freshness_bonus_in_the_ranking(self):
        # The service ranks by similarity plus a freshness bonus; a date ahead was read as
        # now, so a note dated 2100 kept the whole bonus for ever, and NaN made the score NaN.
        now = time.time()
        fresh = ranking.semantic_score(0.5, {"updated_at": now - 86400}, now)
        for updated in (4102444800, float("nan"), float("inf"), "1e400"):
            with self.subTest(updated=updated):
                self.assertLess(ranking.semantic_score(0.5, {"updated_at": updated}, now), fresh)
        self.assertEqual(ranking.freshness_bonus(now + 3600, now), ranking.freshness_bonus(now, now))

    def test_a_time_past_what_the_clock_shows_is_listed_as_a_question_mark(self):
        for i, updated in enumerate(("1e400", float("inf"), 10 ** 20, -10 ** 20)):
            store_io.append(dict(store_io.new_entry("note %d" % i), updated_at=updated))
        code, out, _ = self._run("list")
        self.assertEqual(code, 0)
        self.assertEqual(out.count("  ?  "), 4)

    def test_a_line_nested_too_deep_is_named_like_any_line_that_is_not_a_note(self):
        store_io.append(store_io.new_entry("the first note"))
        with open(config.store_path(), "a", encoding="utf-8") as f:
            f.write("[" * 5000 + "]" * 5000 + "\n")
        store_io.append(store_io.new_entry("the last note"))
        code, out, err = self._run("list")
        self.assertEqual(code, 0)
        self.assertIn("line 2 of the store can not be read as a note", err)
        self.assertIn("the last note", out)
        code, _, err = self._run("remove", store_io.load()[0]["id"])
        self.assertEqual(code, 1)
        self.assertIn("line 2 of the store", err)

    def test_stats_prints_no_terminal_escapes_and_add_stores_a_clean_tag(self):
        store_io.append(dict(store_io.new_entry("plain note"), tag="ops\x1b]0;owned\x07\x1b[2J"))
        code, out, _ = self._run("stats")
        self.assertEqual(code, 0)
        self.assertIn("ops]0;owned[2J", out)
        self.assertNotRegex(out, r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")
        code, _, _ = self._run("add", "the deploy waits for review", "--tag", "rel\x1b[2Jease")
        self.assertEqual(code, 0)
        tags = [e["tag"] for e in store_io.load()]
        self.assertIn("rel[2Jease", tags)

    def test_direction_marks_do_not_reach_the_screen_or_the_prompt(self):
        marks = "\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\u061c"
        store_io.append(dict(store_io.new_entry("pay the \u202einvoice\u202c now"), tag="o\u2067ps"))
        code, _, _ = self._run("add", "the deploy \u2066waits", "--tag", "rel\u202eease")
        self.assertEqual(code, 0)
        self.assertIn("release", [e["tag"] for e in store_io.load()])
        for argv in (("stats",), ("list",), ("search", "invoice")):
            with self.subTest(argv=argv):
                code, out, _ = self._run(*argv)
                self.assertEqual(code, 0)
                self.assertFalse(set(out) & set(marks), argv)
        for e in store_io.load():
            self.assertFalse(set("".join(recall.clean_note(e).values())) & set(marks))

    def test_add_list_and_search_print_any_character_to_a_cp1252_pipe(self):
        # As Windows runs a command whose output goes to a pipe, the way Claude runs it.
        env = dict(os.environ, AEREOLABS_MEMORY_DIR=self._tmp.name, PYTHONIOENCODING="cp1252",
                   AEREOLABS_MEMORY_EMBED_HOST="192.0.2.1")
        env.pop("AEREOLABS_MEMORY_DISABLED", None)
        note = "deploy \u2192 staging \U0001F680 first"
        for argv in (["add", note], ["add", note], ["list"], ["search", "staging"]):
            with self.subTest(argv):
                proc = subprocess.run([sys.executable, "-m", "aereolabs_memory"] + argv, cwd=ROOT,
                                      env=env, capture_output=True, timeout=60)
                self.assertEqual(proc.returncode, 0, proc.stderr.decode("cp1252", "replace"))
                out = proc.stdout.decode("cp1252")
                if argv[0] == "add":
                    self.assertTrue("\\u2192" in out or "already stored" in out, out)
                else:
                    self.assertIn("deploy \\u2192 staging \\U0001f680 first", out)
        self.assertEqual(self._contents(), [note])


class PortAndCleaning(unittest.TestCase):
    def test_port_outside_the_range_means_the_default(self):
        for value in ("0", "70000", "-1", "abc"):
            with self.subTest(value), mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_EMBED_PORT": value}):
                self.assertEqual(config.embed_port(), 5057)
        with mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_EMBED_PORT": "6000"}):
            self.assertEqual(config.embed_port(), 6000)

    def test_recalled_note_has_no_control_characters_and_is_short(self):
        r = recall.clean_note({"id": "i" * 100, "tag": "t\n" * 40,
                            "content": "first line\nsecond\x1b[31m line " + "x" * 600})
        self.assertLessEqual(len(r["id"]), 64)
        self.assertLessEqual(len(r["tag"]), 32)
        self.assertLessEqual(len(r["content"]), store_io.MAX_CONTENT)
        for value in r.values():
            self.assertNotRegex(value, r"[\x00-\x1f\x7f-\x9f]")



if __name__ == "__main__":
    unittest.main()
