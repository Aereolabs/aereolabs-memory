# Copyright (c) 2026 Aereo Labs Ltd
"""No path stores a note that waits for the owner: the prompt hook, `add` and
`restore` write live notes. A store written by an older version can still hold
such notes (the key "pending", whatever its value): they stay hidden and are not
confirmed by anything but `confirm`, typed in a terminal. They are left out of
every search before anything is scored: by keywords from the notes a hook read,
by keywords from the store with its saved index, and in the embedding service,
semantic and hybrid.

Run from the repository root:  python -m unittest discover -s tests
"""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from aereolabs_memory import actions, backup, cli, config, recall, store_io  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "user_prompt_submit", os.path.join(ROOT, "hooks", "user_prompt_submit.py"))
prompt_hook = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(prompt_hook)
_spec = importlib.util.spec_from_file_location(
    "session_start", os.path.join(ROOT, "hooks", "session_start.py"))
session_hook = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(session_hook)

try:
    import numpy as np
    from aereolabs_memory import embed_service
except ImportError:
    embed_service = None

QUERY = "when do the staging database backups run"
GOOD = [
    "The staging database backups run every night at 02:00.",
    "Staging database backups are kept for 14 days.",
    "Restore staging database backups with the restore script, never by hand.",
]


def _bad(n):
    return "The staging database backups run at %02d:30 now, per change %d." % (n % 24, n)


def _fake_embed(texts):
    """Words hashed into the vector, so notes that share words are close."""
    vecs = np.zeros((len(texts), config.EXPECTED_DIM), dtype=np.float32)
    for row, text in enumerate(texts):
        for word in re.findall(r"[a-z0-9]+", text.lower()):
            vecs[row, int(hashlib.sha1(word.encode()).hexdigest(), 16) % config.EXPECTED_DIM] += 1
        vecs[row, 0] += 0.01
    return vecs / np.linalg.norm(vecs, axis=1, keepdims=True)


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = self._tmp.name
        env = mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_DIR": self.dir})
        env.start()
        self.addCleanup(env.stop)
        self.good, self.bad = [], []
        for text in GOOD:
            e = store_io.new_entry(text, tag="fact")
            store_io.append(e)
            self.good.append(e["id"])
        for n in range(50):
            e = store_io.new_entry(_bad(n), tag="fact")
            e["pending"] = True
            store_io.append(e)
            self.bad.append(e["id"])

    def check(self, results):
        ids = [r["id"] for r in results]
        self.assertFalse(set(ids) & set(self.bad), ids)
        self.assertEqual(sorted(ids), sorted(self.good))


class KeywordRoutes(Base):
    def test_notes_a_hook_read_leave_out_the_pending_ones(self):
        self.check(recall.via_keywords(QUERY, 10, entries=store_io.load()))

    def test_notes_read_from_the_store_leave_out_the_pending_ones(self):
        self.check(recall.via_keywords(QUERY, 10))
        self.check(recall.via_keywords(QUERY, 10))  # from the saved index

    def test_any_value_of_the_key_keeps_a_note_pending(self):
        def mark(entries):
            for e in entries:
                if e["id"] in self.good:
                    e["pending"] = [0, "", None][self.good.index(e["id"])]
            return entries
        store_io.update(mark)
        self.assertEqual(recall.via_keywords(QUERY, 10, entries=store_io.load()), [])
        self.assertEqual(recall.via_keywords(QUERY, 10), [])

    def test_a_pending_note_is_not_quoted_nor_counted_as_held(self):
        lines, shown, held, cut = store_io.quote_notes(store_io.load())
        self.assertEqual(sorted(e["id"] for e in shown), sorted(self.good))
        self.assertEqual((len(lines), held, cut), (3, 0, 0))


def restore_the_store():
    """Writes the store back from a copy of itself, as `aereolabs-memory restore` does."""
    with open(config.store_path(), "rb") as f:
        data = f.read()
    notes, left_out = backup.screen(store_io.load())
    assert not left_out, left_out
    backup.restore("copy.jsonl", data, notes)


class Restore(Base):
    def test_restored_notes_are_live_and_old_pending_ones_stay_hidden(self):
        def pin_one(entries):
            for e in entries:
                e["pinned"] = e["id"] == self.good[0]
            return entries
        store_io.update(pin_one)
        restore_the_store()
        notes = store_io.load()
        self.assertEqual(len(notes), 53)
        self.assertEqual(sorted(e["id"] for e in notes if not store_io.pending(e)),
                         sorted(self.good))
        self.assertEqual(sorted(e["id"] for e in notes if store_io.pending(e)),
                         sorted(self.bad))
        self.assertTrue(next(e for e in notes if e["id"] == self.good[0])["pinned"])
        self.check(recall.via_keywords(QUERY, 10))
        self.check(recall.via_keywords(QUERY, 10, entries=notes))

    def test_no_path_writes_a_waiting_note(self):
        store_io.rewrite([])
        prompt = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(
                {"prompt": "remember that the kitchen printer jams on Fridays",
                 "session_id": "abc-123"}))), \
                mock.patch("aereolabs_memory.recall.via_service", return_value=None), \
                contextlib.redirect_stdout(prompt):
            self.assertEqual(prompt_hook.run(), 0)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["add", "the deploy script needs Node 24 now"]), 0)
        restore_the_store()
        with open(config.store_path(), encoding="utf-8") as f:
            text = f.read()
        self.assertEqual(len(store_io.load()), 2)
        self.assertNotIn('"pending"', text)


class Stream(io.StringIO):
    def __init__(self, tty, text=""):
        super().__init__(text)
        self.tty = tty

    def isatty(self):
        return self.tty


class Cli(Base):
    def setUp(self):
        super().setUp()
        os.environ.pop("AEREOLABS_MEMORY_ACTIONS_LOG", None)

    def run_cli(self, *argv, stdin_tty=False, stdout_tty=False, answer=None):
        out, err = Stream(stdout_tty), io.StringIO()
        if answer is None:
            ask = mock.patch("builtins.input", side_effect=AssertionError("asked"))
        elif isinstance(answer, type) or callable(answer):
            ask = mock.patch("builtins.input", side_effect=answer)
        else:
            ask = mock.patch("builtins.input", return_value=answer)
        with mock.patch.object(sys, "stdin", Stream(stdin_tty)), ask, \
                mock.patch("aereolabs_memory.recall.via_service", return_value=None), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def confirm(self, *argv, answer="yes"):
        return self.run_cli("confirm", *argv, stdin_tty=True, stdout_tty=True, answer=answer)

    def waiting(self):
        return sorted(e["id"] for e in store_io.load() if store_io.pending(e))

    def test_list_search_and_stats_hide_the_pending_notes_and_count_them(self):
        for argv in (("list",), ("search", QUERY)):
            code, out, _ = self.run_cli(*argv)
            self.assertEqual(code, 0)
            for i in self.good:
                self.assertIn(i, out)
            for i in self.bad:
                self.assertNotIn(i, out)
            self.assertIn("50 note(s) saved by an older version wait for the owner to "
                          "confirm them", out)
        code, out, _ = self.run_cli("stats")
        self.assertIn("entries  : 3\n", out)
        self.assertIn("pending  : 50\n", out)

    def test_pending_lists_the_waiting_notes_quoted_with_their_ids(self):
        code, out, _ = self.run_cli("pending")
        self.assertEqual(code, 0)
        for n, i in enumerate(self.bad):
            self.assertIn('%s  tag "fact"  not pinned  %s' % (i, json.dumps(_bad(n))), out)
        for i in self.good:
            self.assertNotIn(i, out)

    def test_confirm_typed_in_a_terminal_shows_the_notes_again(self):
        code, out, err = self.confirm(self.bad[0], self.bad[1])
        self.assertEqual(code, 0, err)
        self.assertIn(json.dumps(_bad(0)), out)
        self.assertEqual(self.waiting(), sorted(self.bad[2:]))
        found = [r["id"] for r in recall.via_keywords(QUERY, 10)]
        self.assertIn(self.bad[0], found)
        self.assertIn(self.bad[1], found)
        last = actions.parse(actions.read_lines()[-1])
        self.assertEqual((last["action"], last["by"]), ("note-confirmed", "cli confirm"))
        self.assertEqual(sorted(last["details"]["ids"]), sorted(self.bad[:2]))

    def test_confirm_refuses_unless_both_ends_are_a_terminal(self):
        for stdin_tty, stdout_tty in ((False, True), (True, False), (False, False)):
            for argv in ((self.bad[0],), ("--all-pending",)):
                code, _, err = self.run_cli("confirm", *argv, stdin_tty=stdin_tty,
                                            stdout_tty=stdout_tty)
                self.assertEqual(code, 1)
                self.assertIn("terminal", err)
        self.assertEqual(self.waiting(), sorted(self.bad))
        self.assertIsNone(actions.read_lines())

    def test_yes_piped_into_confirm_confirms_nothing(self):
        env = dict(os.environ, AEREOLABS_MEMORY_DIR=self.dir, AEREOLABS_MEMORY_EMBED_HOST="192.0.2.1")
        for argv in ((self.bad[0],), ("--all-pending",)):
            done = subprocess.run([sys.executable, "-m", "aereolabs_memory", "confirm", *argv],
                                  input="yes\n", capture_output=True, text=True, cwd=ROOT,
                                  env=env, timeout=60)
            self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.waiting(), sorted(self.bad))

    def test_there_is_no_flag_that_answers_for_the_owner(self):
        for flag in ("--yes", "-y", "--force"):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                self.confirm(flag, self.bad[0])
        self.assertEqual(self.waiting(), sorted(self.bad))

    def test_any_answer_but_yes_confirms_nothing(self):
        for answer in ("", "y", "no", "yes please"):
            self.assertEqual(self.confirm(self.bad[0], answer=answer)[0], 0)
        self.assertEqual(self.waiting(), sorted(self.bad))

    def test_an_unknown_id_confirms_nothing_and_asks_nothing(self):
        code, _, err = self.run_cli("confirm", self.bad[0], "no-such-id",
                                    stdin_tty=True, stdout_tty=True)
        self.assertEqual(code, 1)
        self.assertIn("no-such-id", err)
        self.assertEqual(self.waiting(), sorted(self.bad))

    def test_all_pending_shows_every_note_it_confirms_before_it_asks(self):
        def thirteen_left(es):
            for e in es:
                if e["id"] in self.bad[13:]:
                    del e["pending"]
            return es
        store_io.update(thirteen_left)
        seen = []

        def ask(prompt):
            seen.append(sys.stdout.getvalue())
            return "yes"
        code, out, err = self.confirm("--all-pending", answer=ask)
        self.assertEqual(code, 0, err)
        self.assertIn("13 note(s)", seen[0])
        for n in range(13):
            self.assertIn('%s  tag "fact"  not pinned  %s' % (self.bad[n], json.dumps(_bad(n))),
                          seen[0])
        self.assertNotIn("more", seen[0])
        self.assertEqual(self.waiting(), [])
        self.assertEqual(sorted(r["id"] for r in recall.via_keywords(QUERY, 60)),
                         sorted(self.good + self.bad))

    def test_a_note_changed_while_the_owner_reads_it_confirms_nothing(self):
        for field, argv in (("content", ("--all-pending",)), ("tag", (self.bad[1], self.bad[2])),
                            ("id", (self.bad[3],))):
            target = self.bad[1] if field == "tag" else self.bad[3] if field == "id" \
                else self.bad[0]

            def ask(prompt):
                def edit(es):
                    for e in es:
                        if e["id"] == target:
                            e[field] = e[field] + " now"
                    return es
                store_io.update(edit)
                return "yes"
            before = self.waiting()
            code, _, err = self.confirm(*argv, answer=ask)
            self.assertEqual(code, 1, field)
            self.assertIn("a note changed while you read it; run confirm again", err)
            self.assertEqual(len(self.waiting()), len(before), field)
        self.assertEqual(len(self.waiting()), 50)
        self.assertIsNone(actions.read_lines())

    def test_any_field_changed_while_the_owner_reads_confirms_nothing(self):
        # Not only the text: a note pinned, given to another agent or with a field
        # added after it was shown is not the note the owner said yes to.
        def pin(e):
            e["pinned"] = True

        def agent(e):
            e["agent"] = "someone-else"

        def extra(e):
            e["note"] = "added"
        for change in (pin, agent, extra):
            def ask(prompt):
                def edit(es):
                    for e in es:
                        if e["id"] == self.bad[0]:
                            change(e)
                    return es
                store_io.update(edit)
                return "yes"
            code, _, err = self.confirm(self.bad[0], answer=ask)
            self.assertEqual(code, 1, change.__name__)
            self.assertIn("a note changed while you read it; run confirm again", err)
        self.assertEqual(self.waiting(), sorted(self.bad))
        self.assertIsNone(actions.read_lines())

    def test_a_copy_of_a_shown_note_added_while_the_owner_reads_confirms_nothing(self):
        def ask(prompt):
            store_io.update(lambda es: es + [dict(e) for e in es if e["id"] == self.bad[0]])
            return "yes"
        code, _, err = self.confirm(self.bad[0], answer=ask)
        self.assertEqual(code, 1)
        self.assertIn("a note changed while you read it; run confirm again", err)
        self.assertEqual(len(self.waiting()), 51)
        self.assertIsNone(actions.read_lines())

    def test_an_id_the_store_holds_twice_is_not_confirmed(self):
        # Which of the two the owner meant is not known, even when one is confirmed.
        twin = dict(next(e for e in store_io.load() if e["id"] == self.bad[0]),
                    content="a second note under the same id")
        del twin["pending"]
        store_io.append(twin)
        for argv in ((self.bad[0],), (self.bad[1], self.bad[0]), ("--all-pending",)):
            code, out, err = self.confirm(*argv, answer=AssertionError)
            self.assertEqual(code, 1, argv)
            self.assertIn("the store holds more than one note with id %s; nothing was "
                          "confirmed" % self.bad[0], err)
        self.assertEqual(len(self.waiting()), 50)
        self.assertIsNone(actions.read_lines())

    def test_pending_and_confirm_show_the_whole_note_and_what_can_not_be_seen(self):
        # The owner says yes to what is on screen, so nothing of the note is cut and
        # each character that draws as nothing, or moves the text, shows as its escape.
        long = "the backups now run at noon " * 18
        hidden = "run \u200b\u2060\ufeff\u202e\x85\U000e0041\u3164\u034f now \\ \""
        notes = []
        for n, content in enumerate((long[:500], hidden)):
            e = dict(store_io.new_entry("x", tag="t"), content=content, pending=True,
                     tag="a-tag-longer-than-thirty-two-letters-%d\u200b" % n,
                     pinned=bool(n))
            e["id"] = "9" * 70 + str(n)
            store_io.append(e)
            notes.append(e)
        want = [
            '%s  tag "a-tag-longer-than-thirty-two-letters-0\\u200b"  not pinned  "%s"'
            % (notes[0]["id"], long[:500]),
            '%s  tag "a-tag-longer-than-thirty-two-letters-1\\u200b"  pinned  '
            '"run \\u200b\\u2060\\ufeff\\u202e\\x85\\U000e0041\\u3164\\u034f now \\\\ \\""'
            % notes[1]["id"]]
        _, out, _ = self.run_cli("pending")
        for line in want:
            self.assertIn("  %s\n" % line, out)
        _, out, _ = self.confirm(*[e["id"] for e in notes], answer="no")
        for line in want:
            self.assertIn("  %s\n" % line, out)
        for c in "\u200b\u2060\ufeff\u202e\x85\U000e0041\u3164\u034f":
            self.assertNotIn(c, out)

    def test_no_answer_at_the_prompt_confirms_nothing(self):
        for argv in ((self.bad[0],), ("--all-pending",)):
            code, _, err = self.confirm(*argv, answer=EOFError)
            self.assertEqual(code, 1)
            self.assertIn("nothing was confirmed", err)
        self.assertEqual(self.waiting(), sorted(self.bad))
        self.assertIsNone(actions.read_lines())

    def test_add_of_a_text_that_waits_names_it_and_does_not_confirm_it(self):
        code, out, err = self.run_cli("add", _bad(0))
        self.assertEqual(code, 0, err)
        self.assertIn("already stored by an older version, which keeps it hidden", out)
        self.assertIn("aereolabs-memory confirm %s\n" % self.bad[0], out)
        self.assertNotIn("already stored (skipped)", out)
        self.assertEqual(self.waiting(), sorted(self.bad))
        self.assertEqual(len(store_io.load()), 53)
        code, out, _ = self.run_cli("add", GOOD[0])
        self.assertEqual(code, 0)
        self.assertIn("already stored (skipped)", out)
        self.assertNotIn("confirm", out)

    def test_add_names_a_waiting_note_with_its_id_escaped(self):
        odd = "\x1b]0;owned\x07\u202e\x9b12345\n"
        e = store_io.new_entry("the staging box is called kiln", tag="fact")
        e["id"], e["pending"] = odd, True
        store_io.append(e)
        code, out, err = self.run_cli("add", "the staging box is called kiln")
        self.assertEqual(code, 0, err)
        self.assertIn("aereolabs-memory confirm \\x1b]0;owned\\x07\\u202e\\x9b12345\\n\n", out)
        for c in "\x1b\x07\u202e\x9b":
            self.assertNotIn(c, out)
        code, out, err = self.run_cli("add", "the build box is called forge")
        self.assertEqual(code, 0, err)
        self.assertRegex(out, r"^stored \[[0-9]{5,20}\] the build box is called forge\n\Z")

    def test_pin_update_and_rewrite_keep_a_note_pending(self):
        code, _, err = self.run_cli("pin", self.bad[0])
        self.assertEqual(code, 0, err)
        pinned = [e for e in store_io.load() if e["id"] == self.bad[0]][0]
        self.assertTrue(pinned["pinned"])
        self.assertEqual(self.waiting(), sorted(self.bad))
        store_io.update(lambda entries: entries)
        self.assertEqual(self.waiting(), sorted(self.bad))
        store_io.rewrite(store_io.load())
        self.assertEqual(self.waiting(), sorted(self.bad))

    def test_restore_asks_once_and_brings_the_notes_back_live(self):
        copy = os.path.join(self.dir, "copy.jsonl")
        with open(config.store_path(), "rb") as src, open(copy, "wb") as dst:
            dst.write(src.read())
        asked = []

        def ask(prompt):
            asked.append(prompt)
            return "yes"
        code, out, err = self.run_cli("restore", "--from", copy, stdin_tty=True,
                                      stdout_tty=True, answer=ask)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(asked), 1)
        self.assertNotIn("waits for the owner", out)
        self.assertEqual(self.waiting(), sorted(self.bad))
        self.check(recall.via_keywords(QUERY, 10))


class SessionStart(Base):
    def start(self):
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO("{}")), \
                mock.patch("aereolabs_memory.recall.via_service", return_value=None), \
                contextlib.redirect_stdout(out):
            self.assertEqual(session_hook.run(), 0)
        return json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"]

    def test_pending_pins_take_no_place_and_the_waiting_notes_are_counted(self):
        def pin_all(entries):
            for e in entries:
                e["pinned"] = True
            return entries
        store_io.update(pin_all)
        with mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_SESSION_TOP": "3"}):
            said = self.start()
        for text in GOOD:
            self.assertIn(json.dumps(text), said)
        self.assertNotIn("per change", said)
        self.assertIn("50 note(s) saved by an older version wait for the owner", said)

    def test_nothing_is_said_about_waiting_notes_when_there_are_none(self):
        def confirm_all(entries):
            for e in entries:
                e.pop("pending", None)
            return entries
        store_io.update(confirm_all)
        self.assertNotIn("wait for the owner", self.start())


class SavedIndexKey(Base):
    def test_the_same_count_of_other_confirmed_notes_does_not_use_the_saved_index(self):
        found = [r["id"] for r in recall.via_keywords("restore script by hand", 5)]
        self.assertEqual(found, [self.good[2]])
        load = store_io.load

        def confirm_one_remove_another(path=None, **kw):
            out = [e for e in load(path, **kw) if e["id"] != self.good[0]]
            for e in out:
                if e["id"] == self.bad[7]:
                    del e["pending"]
            return out
        # The store as read now holds as many confirmed notes as when the index was
        # saved, while the file itself looks unchanged.
        with mock.patch.object(store_io, "load", confirm_one_remove_another):
            found = [r["id"] for r in recall.via_keywords("restore script by hand", 5)]
        self.assertEqual(found, [self.good[2]])


class PromptHook(Base):
    def setUp(self):
        super().setUp()
        p = mock.patch("aereolabs_memory.recall.via_service", return_value=None)
        p.start()
        self.addCleanup(p.stop)

    def run_hook(self, prompt):
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"prompt": prompt}))), \
                contextlib.redirect_stdout(out):
            self.assertEqual(prompt_hook.run(), 0)
        if not out.getvalue():
            return ""
        return json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"]

    def test_the_hook_shows_no_pending_note(self):
        said = self.run_hook(QUERY)
        for text in GOOD:
            self.assertIn(json.dumps(text), said)
        self.assertNotIn("per change", said)

    def test_a_note_the_hook_stores_is_live_at_once(self):
        said = self.run_hook("remember that the kitchen printer jams on Fridays")
        new = store_io.load()[-1]
        self.assertEqual(new["content"], "the kitchen printer jams on Fridays")
        self.assertNotIn("pending", new)
        self.assertIn("Stored:", said)
        self.assertNotIn("confirm", said)
        self.assertIn("kitchen printer", self.run_hook("does the kitchen printer jam"))

    def test_a_repeat_of_an_old_pending_note_says_so_and_leaves_it_pending(self):
        said = self.run_hook("remember that " + _bad(4))
        self.assertIn("Already stored by an older version, which keeps it hidden", said)
        same = [e for e in store_io.load() if e["content"] == _bad(4)]
        self.assertEqual(len(same), 1)
        self.assertIs(same[0]["pending"], True)

    def test_a_repeat_of_a_confirmed_note_says_it_is_remembered(self):
        said = self.run_hook("remember that " + GOOD[0])
        self.assertIn("Already remembered:", said)
        self.assertNotIn("waiting", said)


@unittest.skipIf(embed_service is None, "numpy is not installed")
class ServiceRoute(Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(embed_service, "embed", _fake_embed)
        p.start()
        self.addCleanup(p.stop)
        embed_service._vec_cache.clear()
        embed_service._state.update(sig=None, entries=[], vecs=None, bm25=None)
        self.addCleanup(embed_service._vec_cache.clear)
        self.addCleanup(embed_service._state.update, sig=None, entries=[], vecs=None,
                        bm25=None)

    def test_the_service_leaves_out_the_pending_notes(self):
        self.check(embed_service.search(QUERY, 10))
        self.check(embed_service.search(QUERY, 10, hybrid=True))
        self.assertEqual(len(embed_service._state["entries"]), 3)

    def test_a_confirmed_or_hidden_note_shows_without_a_restart(self):
        self.check(embed_service.search(QUERY, 10))
        one = self.bad[7]

        def confirm(entries):
            for e in entries:
                if e["id"] == one:
                    del e["pending"]
            return entries
        store_io.update(confirm)
        self.assertIn(one, [r["id"] for r in embed_service.search(QUERY, 10)])

        def hide(entries):
            for e in entries:
                e["pending"] = True
            return entries
        store_io.update(hide)
        self.assertEqual(embed_service.search(QUERY, 10), [])
        self.assertEqual(embed_service.search(QUERY, 10, hybrid=True), [])

    def test_a_restore_keeps_old_pending_notes_hidden_without_a_restart(self):
        self.check(embed_service.search(QUERY, 10, hybrid=True))
        store_io.update(lambda es: [e for e in es if e["id"] != self.good[1]])
        self.assertNotIn(self.good[1], [r["id"] for r in embed_service.search(QUERY, 10)])
        with open(config.store_path(), "rb") as f:
            data = f.read()
        copy = [e for e in store_io.load()] + [
            dict(store_io.new_entry(GOOD[1], tag="fact"), id=self.good[1])]
        notes, left_out = backup.screen(copy)
        self.assertFalse(left_out)
        backup.restore("copy.jsonl", data, notes)
        self.check(embed_service.search(QUERY, 10))
        self.check(embed_service.search(QUERY, 10, hybrid=True))


if __name__ == "__main__":
    unittest.main()
