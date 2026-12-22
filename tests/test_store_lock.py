# Copyright (c) 2026 Aereo Labs Ltd
"""The store lock: nothing is written without it, the holder keeps it however long
it pauses, it is free as soon as the holder ends, killed included, no process ever
takes it from another, and a rewrite never loses a note that another process
appends at the same time.

Run from the repository root:  python -m unittest discover -s tests
"""
import contextlib
import errno
import io
import json
import os
import random
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from aereolabs_memory import actions, cli, config, store_io  # noqa: E402

APPENDER = """
import sys, time
sys.path.insert(0, sys.argv[1])
from aereolabs_memory import store_io
for i in range(int(sys.argv[2])):
    entry = store_io.new_entry("appended note number %d from the hook" % i, tag="hook")
    pause = 0.01
    while True:
        try:
            store_io.append(entry)
            break
        except store_io.StoreBusy:
            time.sleep(pause)
            pause = min(pause * 2, 0.2)
"""

REMOVER = """
import contextlib, io, json, sys
sys.path.insert(0, sys.argv[1])
from aereolabs_memory import cli
codes = []
for i in json.loads(sys.argv[2]):
    with contextlib.redirect_stdout(io.StringIO()):
        codes.append(cli.main(["remove", i]))
sys.exit(max(codes))
"""

# Holds the lock until a line comes in on stdin, or until it is killed.
HOLDER = """
import sys
sys.path.insert(0, sys.argv[1])
from aereolabs_memory import store_io
with store_io.store_lock(sys.argv[2], 5) as have:
    print("held" if have else "busy", flush=True)
    sys.stdin.readline()
"""

# A rewrite (as `aereolabs-memory remove` does) that stops inside the lock, after reading the
# store and before writing it back, until a line comes in on stdin.
SLOW_REWRITE = """
import sys
sys.path.insert(0, sys.argv[1])
from aereolabs_memory import store_io
def change(entries):
    print("inside", flush=True)
    sys.stdin.readline()
    return entries + [store_io.new_entry("the note the rewrite adds", tag="rewrite")]
store_io.update(change, sys.argv[2], timeout=5)
print("done", flush=True)
"""


def _start(script, *args):
    p = subprocess.Popen([sys.executable, "-c", script, ROOT] + list(args),
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    return p, p.stdout.readline().strip()


def _stop(p, kill=False):
    if p.poll() is None:
        if kill:
            p.kill()
        else:
            p.stdin.write("\n")
            p.stdin.flush()
    out = p.communicate(timeout=30)[0]
    return out


def _dead_pid():
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


class StoreLock(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        self.store = os.path.join(self.dir, config.STORE_FILE)
        self.lock = self.store + ".lock"
        self._env = mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_DIR": self.dir})
        self._env.start()
        # Cleanups run last-added first: a lock a test still holds is let go before
        # the folder is removed, which Windows refuses while the lock file is open.
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self._env.stop)
        self.note = store_io.append(store_io.new_entry("the first note in the store", tag="t"), self.store)

    def _held(self):
        """The lock taken by this test, as another process would hold it."""
        held = store_io.store_lock(self.store, 0.2)
        self.assertTrue(held.__enter__())
        self.addCleanup(held.__exit__, None, None, None)
        return held

    def _free(self):
        with store_io.store_lock(self.store, 0.2) as have:
            return have

    def _ids(self):
        return [e["id"] for e in store_io.load(self.store)]

    def test_update_stops_when_the_lock_is_held(self):
        self._held()
        called = []
        with self.assertRaises(store_io.StoreBusy):
            store_io.update(lambda es: called.append(1) or [], self.store, timeout=0.2)
        self.assertEqual(called, [])
        self.assertEqual(self._ids(), [self.note["id"]])

    def test_cli_says_busy_and_changes_nothing(self):
        self._held()
        err = io.StringIO()
        with mock.patch.object(store_io, "LOCK_TIMEOUT", 0.2), contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(["remove", self.note["id"]]), 1)
        self.assertIn("store busy", err.getvalue())
        self.assertEqual(self._ids(), [self.note["id"]])

    def test_the_lock_of_another_process_holds_and_is_free_once_it_ends(self):
        p, said = _start(HOLDER, self.store)
        self.assertEqual(said, "held")
        try:
            self.assertFalse(self._free())
        finally:
            _stop(p)
        self.assertTrue(self._free())

    def test_the_lock_of_a_killed_process_is_free_at_once(self):
        p, said = _start(HOLDER, self.store)
        self.assertEqual(said, "held")
        _stop(p, kill=True)
        start = time.monotonic()
        store_io.update(lambda es: [], self.store, timeout=2)
        self.assertLess(time.monotonic() - start, 1)
        self.assertEqual(self._ids(), [])

    def test_a_holder_paused_for_hours_keeps_the_lock(self):
        p, said = _start(HOLDER, self.store)
        self.assertEqual(said, "held")
        try:
            old = time.time() - 2 * 3600
            os.utime(self.lock, (old, old))
            for _ in range(3):
                self.assertFalse(self._free())
            with self.assertRaises(store_io.StoreBusy):
                store_io.append(store_io.new_entry("a note sent while the store was busy"),
                                self.store, timeout=0.2)
        finally:
            _stop(p)
        self.assertEqual(self._ids(), [self.note["id"]])

    def test_a_lock_file_left_by_an_old_version_does_not_block(self):
        with open(self.lock, "w", encoding="ascii") as f:
            f.write("%d 0123456789abcdef" % _dead_pid())
        store_io.update(lambda es: [], self.store, timeout=0.2)
        self.assertEqual(self._ids(), [])

    def test_a_note_appended_during_a_slow_rewrite_is_not_lost(self):
        # Both ways the old lock lost a note: the lock file names a finished process,
        # and the rewrite pauses past any age limit. The append must wait for the
        # rewrite, never write beside it.
        with open(self.lock, "w", encoding="ascii") as f:
            f.write("%d 0123456789abcdef" % _dead_pid())
        p, said = _start(SLOW_REWRITE, self.store)
        self.assertEqual(said, "inside")
        waiting = []
        try:
            old = time.time() - 2 * 3600
            os.utime(self.lock, (old, old))
            with self.assertRaises(store_io.StoreBusy):
                store_io.append(store_io.new_entry("a note refused while the store was busy"),
                                self.store, timeout=0.2)
            appender = threading.Thread(target=lambda: waiting.append(store_io.append(
                store_io.new_entry("a note that waits for the rewrite", tag="waits"),
                self.store, timeout=10)))
            appender.start()
            time.sleep(0.5)
            self.assertEqual(waiting, [])
        finally:
            self.assertEqual(_stop(p).strip(), "done")
        appender.join(15)
        self.assertEqual(len(waiting), 1)
        tags = sorted(e["tag"] for e in store_io.load(self.store))
        self.assertEqual(tags, ["rewrite", "t", "waits"])

    def test_letting_go_without_the_lock_leaves_the_holders_lock(self):
        self._held()
        for _ in range(3):
            with store_io.store_lock(self.store, 0.05) as have:
                self.assertFalse(have)
        self.assertFalse(self._free())
        self.assertTrue(os.path.exists(self.lock))

    def test_the_temp_of_a_live_writer_stays_however_old_and_a_dead_ones_goes(self):
        live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(live.wait)
        self.addCleanup(live.kill)
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        seven_hours_ago = time.time() - 7 * 3600
        names = {}
        for who, pid in (("live", live.pid), ("dead", dead.pid)):
            for base in (config.STORE_FILE, config.VECTOR_CACHE, config.KEYWORD_INDEX):
                name = "%s.tmp.%d.ab12" % (base, pid)
                with open(os.path.join(self.dir, name), "w") as f:
                    f.write("half written")
                os.utime(os.path.join(self.dir, name), (seven_hours_ago, seven_hours_ago))
                names.setdefault(who, []).append(name)
        self.assertEqual(store_io.sweep_orphan_temps(self.dir)[0], 3)
        left = os.listdir(self.dir)
        for name in names["live"]:
            self.assertIn(name, left)
        for name in names["dead"]:
            self.assertNotIn(name, left)

    def test_a_file_not_named_like_a_temp_of_ours_stays_however_old(self):
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        seven_hours_ago = time.time() - 7 * 3600
        kept = ["x" + config.ANCHOR_SUFFIX + ".tmp.old", config.BACKUP_STATE + ".tmp.bak",
                config.STORE_FILE + ".tmp.x", config.STORE_FILE + ".tmp.12.ab12.bak",
                config.STORE_FILE + ".tmp.mine.tmp.%d.ab12" % dead.pid]
        swept = config.STORE_FILE + ".tmp.%d.ab12" % dead.pid
        for name in kept + [swept]:
            with open(os.path.join(self.dir, name), "w") as f:
                f.write("kept by hand")
            os.utime(os.path.join(self.dir, name), (seven_hours_ago, seven_hours_ago))
        self.assertEqual(store_io.sweep_orphan_temps(self.dir), (1, len("kept by hand")))
        self.assertEqual(sorted(set(os.listdir(self.dir)) & set(kept + [swept])), sorted(kept))

    def test_the_lock_file_stays_after_release(self):
        with store_io.store_lock(self.store, 0.2) as have:
            self.assertTrue(have)
        self.assertTrue(os.path.exists(self.lock))
        self.assertTrue(self._free())

    def _lock_file_missing(self, times):
        """config.open_ours, with the system saying the lock file is missing on the first
        `times` opens of it, as macOS can say when many processes create it at once."""
        real, opens = config.open_ours, []

        def open_ours(path, *args):
            if path == self.lock:
                opens.append(path)
                if len(opens) <= times:
                    raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), path)
            return real(path, *args)
        return mock.patch.object(config, "open_ours", open_ours), opens

    def _log_lines(self):
        with open(os.path.join(self.dir, config.ERROR_LOG), encoding="utf-8") as f:
            return [line for line in f if self.lock in line]

    def test_a_lock_file_said_missing_when_created_is_opened_again_and_logged_once(self):
        patch, opens = self._lock_file_missing(2)
        with patch:
            self.assertTrue(self._free())
        self.assertEqual(len(opens), 3)
        lines = self._log_lines()
        self.assertEqual(len(lines), 1)
        self.assertIn("2 times; then opened", lines[0])

    def test_a_folder_that_is_gone_fails_at_once_and_is_not_waited_for(self):
        gone = os.path.join(self.dir, "gone", "store.jsonl")
        start = time.monotonic()
        with self.assertRaises(OSError):
            with store_io.store_lock(gone, timeout=2):
                pass
        self.assertLess(time.monotonic() - start, 1)

    def test_a_lock_file_always_said_missing_gives_store_busy_at_the_deadline(self):
        patch, opens = self._lock_file_missing(10 ** 9)
        start = time.monotonic()
        with patch, self.assertRaises(store_io.StoreBusy):
            store_io.append(store_io.new_entry("a second note", tag="t"), self.store, timeout=0.3)
        self.assertGreaterEqual(time.monotonic() - start, 0.3)
        self.assertGreater(len(opens), 1)
        self.assertEqual(self._ids(), [self.note["id"]])
        self.assertIn("still so at the deadline", self._log_lines()[0])

    def test_busy_message_names_the_lock_file(self):
        self._held()
        with self.assertRaises(store_io.StoreBusy) as cm:
            store_io.update(lambda es: [], self.store, timeout=0.2)
        self.assertEqual(cm.exception.lock_path, self.lock)
        self.assertIn(self.lock, str(cm.exception))
        self.assertIn("nothing was written", str(cm.exception))
        self.assertNotIn("delete", str(cm.exception))

    def _lock_free_at_each_fsync(self, lock_path, write):
        """Runs `write` and gives, for each fsync it made, whether another writer
        could have taken the lock of `lock_path` while that fsync waited."""
        seen, real_fsync = [], os.fsync

        def fsync(fd):
            with store_io.store_lock(lock_path, 0) as have:
                seen.append(have)
            real_fsync(fd)

        with mock.patch.object(os, "fsync", fsync):
            write()
        return seen

    def test_an_append_lets_other_writers_in_while_it_waits_for_the_disk(self):
        entry = store_io.new_entry("a note written while the disk is slow", tag="t")
        seen = self._lock_free_at_each_fsync(
            self.store, lambda: store_io.append(entry, self.store))
        self.assertEqual(seen, [True])
        self.assertIn(entry["id"], self._ids())

    def test_the_action_log_lets_other_writers_in_while_it_waits_for_the_disk(self):
        with mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_ACTIONS_LOG": "on"}):
            seen = self._lock_free_at_each_fsync(
                actions.log_path(), lambda: self.assertTrue(actions.record("note-stored", "test")))
            self.assertEqual([actions.parse(raw)["action"] for raw in actions.read_lines()],
                             ["note-stored"])
        self.assertEqual(seen, [True])

    def _append_unless_stored(self, text, between=lambda: None, notes=None):
        """append() of a note of `text` with its duplicate check, `between` run once
        where another process could write: after append read the store, before it
        took the lock. Gives what append returned and, for each parse() made while
        the lock was held, how many notes it found."""
        real_lock, real_parse, inside, parsed = store_io.store_lock, store_io.parse, [], []

        @contextlib.contextmanager
        def lock(path, timeout=None):
            if not inside:
                inside.append("between")
                between()
            with real_lock(path, timeout) as have:
                inside.append("held")
                try:
                    yield have
                finally:
                    inside.pop()

        def parse(*args, **kwargs):
            found = real_parse(*args, **kwargs)
            if inside[-1:] == ["held"]:
                parsed.append(len(found))
            return found

        with mock.patch.object(store_io, "store_lock", lock), \
                mock.patch.object(store_io, "parse", parse):
            done = store_io.append(store_io.new_entry(text, tag="t"), self.store,
                                   unless_stored=text, notes=notes)
        return done, parsed

    def _line(self, text):
        return (json.dumps(store_io.new_entry(text, tag="t")) + "\n").encode("utf-8")

    def _contents(self):
        return [e["content"] for e in store_io.load(self.store)]

    def test_the_duplicate_check_under_the_lock_parses_only_the_notes_added_since(self):
        for n in range(5):
            store_io.append(store_io.new_entry("an older note number %d" % n, tag="t"), self.store)
        done, parsed = self._append_unless_stored("a note not stored yet")
        self.assertTrue(done)
        self.assertEqual(parsed, [0])
        self.assertEqual(self._contents().count("a note not stored yet"), 1)

    def test_a_note_another_process_adds_before_the_lock_is_stored_once(self):
        text = "a note two agents store at once"

        def the_other_adds_it():
            with open(self.store, "ab") as f:
                f.write(self._line(text))

        done, parsed = self._append_unless_stored(text, the_other_adds_it)
        self.assertIsNone(done)
        self.assertEqual(parsed, [1])
        self.assertEqual(self._contents().count(text), 1)

    def test_a_store_rewritten_before_the_lock_is_read_again_whole(self):
        text = "a note a rewrite puts first in the store"

        def a_rewrite_puts_it_first():
            with open(self.store, "rb") as f:
                kept = f.read()
            with open(self.store + ".new", "wb") as f:
                f.write(self._line(text) + kept)
            os.replace(self.store + ".new", self.store)

        done, _ = self._append_unless_stored(text, a_rewrite_puts_it_first)
        self.assertIsNone(done)
        self.assertEqual(self._contents().count(text), 1)

    def test_a_store_swapped_for_a_rewrite_of_the_same_length_is_read_again_whole(self):
        text = "a note a rewrite puts in place of another"
        store_io.append(store_io.new_entry("an older note to be rewritten " + "x" * 200,
                                           tag="t"), self.store)
        store_io.append(store_io.new_entry("the last note in the store", tag="t"), self.store)

        def swap_in_a_rewrite_that_keeps_the_last_line_where_it_was():
            with open(self.store, "rb") as f:
                lines = f.read().split(b"\n")
            line = self._line(text).rstrip(b"\n")
            lines[1] = line + b" " * (len(lines[1]) - len(line))
            with open(self.store + ".new", "wb") as f:
                f.write(b"\n".join(lines))
            os.replace(self.store + ".new", self.store)

        done, _ = self._append_unless_stored(
            text, swap_in_a_rewrite_that_keeps_the_last_line_where_it_was)
        self.assertIsNone(done)
        self.assertEqual(self._contents().count(text), 1)

    def test_a_store_rewritten_in_place_before_the_lock_is_read_again_whole(self):
        text = "a note a rewrite in place puts first in the store"

        def rewrite_in_place():
            with open(self.store, "r+b") as f:
                kept = f.read()
                f.seek(0)
                f.write(self._line(text) + kept)

        done, _ = self._append_unless_stored(text, rewrite_in_place)
        self.assertIsNone(done)
        self.assertEqual(self._contents().count(text), 1)

    def test_a_store_truncated_before_the_lock_is_read_again_whole(self):
        text = "a note left alone in a truncated store"
        for n in range(5):
            store_io.append(store_io.new_entry("an older note number %d" % n, tag="t"), self.store)

        def truncate_to_it():
            with open(self.store, "r+b") as f:
                f.truncate(0)
                f.write(self._line(text))

        done, _ = self._append_unless_stored(text, truncate_to_it)
        self.assertIsNone(done)
        self.assertEqual(self._contents(), [text])

    def test_a_line_half_written_when_the_store_was_read_is_read_whole_under_the_lock(self):
        text = "a note another agent was writing when the store was read"
        line = self._line(text)
        with open(self.store, "ab") as f:
            f.write(line[:len(line) // 2])

        def the_other_ends_its_line():
            with open(self.store, "ab") as f:
                f.write(line[len(line) // 2:])

        done, _ = self._append_unless_stored(text, the_other_ends_its_line)
        self.assertIsNone(done)
        self.assertEqual(self._contents().count(text), 1)

    def test_the_notes_append_hands_back_are_the_store_as_load_reads_it_after(self):
        text = "a note the hook stores and then recalls from"
        other = self._line("a note another agent adds at the same time")

        def add(data):
            def write():
                with open(self.store, "ab") as f:
                    f.write(data)
            return write

        def rewrite():
            with open(self.store + ".new", "wb") as f:
                f.write(self._line("the one note left after a rewrite"))
            os.replace(self.store + ".new", self.store)

        def truncate():
            with open(self.store, "r+b") as f:
                f.truncate(0)

        cases = {"a new note": (b"", lambda: None),
                 "a note already stored": (self._line(text), lambda: None),
                 "another note added before the lock": (b"", add(other)),
                 "the same note added before the lock": (b"", add(self._line(text))),
                 "a store rewritten before the lock": (b"", rewrite),
                 "a store truncated before the lock": (b"", truncate),
                 "a last line cut short": (other[:20], lambda: None),
                 "a last line ended before the lock": (other[:20], add(other[20:]))}
        for name, (start, between) in cases.items():
            with self.subTest(name):
                with open(self.store, "wb") as f:
                    for n in range(3):
                        f.write(self._line("an older note number %d" % n))
                    f.write(start)
                notes = []
                self._append_unless_stored(text, between, notes)
                self.assertEqual(notes, store_io.load(self.store))
                self.assertIn(text, [e["content"] for e in notes])

    def _parsed_by(self, text):
        """append() of `text` with its duplicate check, and how many notes every
        parse() it made found, in all."""
        real_parse, parsed = store_io.parse, []

        def parse(*args, **kwargs):
            found = real_parse(*args, **kwargs)
            parsed.append(len(found))
            return found

        with mock.patch.object(store_io, "parse", parse):
            done = store_io.append(store_io.new_entry(text, tag="t"), self.store,
                                   unless_stored=text)
        return done, sum(parsed)

    def _store_of(self, *lines):
        with open(self.store, "wb") as f:
            for n in range(300):
                f.write(self._line("an older note number %d" % n))
            for line in lines:
                f.write(line)

    def test_a_new_append_writes_the_hash_as_the_duplicate_check_looks_for_it(self):
        with open(self.store, "rb") as f:
            raw = f.read()
        self.assertEqual(raw.count(b"\n"), 1)
        self.assertEqual(raw.count(store_io._text_hash_bytes(self.note["text_hash"])), 1)
        self.assertEqual(raw.count(store_io._text_hash_bytes("")[:-1]), 1)

    def test_the_duplicate_check_parses_only_the_lines_that_hold_the_hash_of_the_note(self):
        self._store_of(self._line("a note stored once already"))
        self.assertEqual(self._parsed_by("a note not stored yet")[1], 0)
        self.assertEqual(self._parsed_by("a note stored once already"), (None, 1))
        self.assertEqual(self._contents().count("a note not stored yet"), 1)
        self.assertEqual(self._contents().count("a note stored once already"), 1)

    def test_a_note_whose_text_holds_the_hash_of_another_is_not_taken_for_it(self):
        text = "the note that is only stored later"
        quoted = store_io._text_hash_bytes(store_io.content_hash(text)).decode("utf-8")
        self._store_of(self._line("as written in a line: " + quoted))
        self.assertTrue(self._parsed_by(text)[0])
        self.assertEqual(self._contents().count(text), 1)

    def test_a_restored_note_holding_the_hash_of_another_in_a_nested_field_is_not_it(self):
        text = "the note that is only stored later"
        restored = store_io.new_entry("a note restored with extra fields", tag="t")
        nested = json.dumps({"text_hash": store_io.content_hash(text)})
        lines = {"spaced": json.dumps(dict(restored, extra="NESTED")),
                 # the count of hashes matches the count of lines only here
                 "compact": json.dumps(dict(restored, extra="NESTED"), separators=(",", ":"))}
        for name, line in lines.items():
            with self.subTest(name):
                self._store_of((line.replace('"NESTED"', nested) + "\n").encode("utf-8"))
                self.assertTrue(self._parsed_by(text)[0])
                self.assertEqual(self._contents().count(text), 1)

    def _legacy(self, text, **extra):
        # Saved before text_hash existed: only the hash of the cut text is kept.
        e = store_io.new_entry(text, tag="t")
        del e["text_hash"]
        e.update(extra)
        return e

    def test_an_old_note_whose_text_holds_a_text_hash_field_is_still_found(self):
        text = 'a note that reads "text_hash": "x" in its text'
        self._store_of((json.dumps(self._legacy(text)) + "\n").encode("utf-8"))
        self.assertIsNone(self._parsed_by(text)[0])
        self.assertEqual(self._contents().count(text), 1)

    def test_an_old_note_with_a_text_hash_in_a_nested_field_is_still_found(self):
        text = "an old note restored with a nested field"
        nested = json.dumps(self._legacy(text, meta={"text_hash": "x"})) + "\n"
        # Two hashes on one line and none on the next: the totals match, the lines do not.
        twice = json.dumps(dict(store_io.new_entry("a newer note", tag="t"),
                                meta={"text_hash": store_io.content_hash("y")})) + "\n"
        plain = json.dumps(self._legacy(text)) + "\n"
        two = json.dumps(self._legacy(text, meta={"text_hash": store_io.content_hash("y")},
                                      more={"text_hash": store_io.content_hash("z")})) + "\n"
        hexed = self._legacy(text, meta={"text_hash": store_io.content_hash("y")})
        full = json.dumps(hexed) + "\n"
        nested_compact = json.dumps({"text_hash": store_io.content_hash("y")})
        compact = json.dumps(dict(hexed, meta="NESTED"), separators=(",", ":")).replace(
            '"NESTED"', nested_compact) + "\n"
        listed = json.dumps(self._legacy(text, meta=[{"text_hash": store_io.content_hash("y")}]))
        for name, lines in (("nested", [nested]), ("one line short", [twice, plain]),
                            ("two nested", [two]), ("nested whole hash", [full]),
                            ("nested whole hash, the rest compact", [compact]),
                            ("whole hash in a list", [listed + "\n"])):
            with self.subTest(name):
                self._store_of(*(line.encode("utf-8") for line in lines))
                self.assertIsNone(self._parsed_by(text)[0])
                self.assertEqual(self._contents().count(text), 1)

    def test_notes_with_brackets_and_quotes_in_their_text_are_still_not_parsed(self):
        texts = ['a note with {braces} and [brackets]', 'one } that closes', 'one ] too',
                 'a "quoted {" and a \\ backslash ["', '{"text_hash": "not a hash"}']
        closed_before = json.dumps(dict({"meta": {"a": [1, {"b": "}"}]}, "list": ["[{"]},
                                        **store_io.new_entry("a note with a closed object first",
                                                             tag="t")))
        texts.append("a note with a closed object first")
        self._store_of(*(self._line(t) for t in texts[:-1]), (closed_before + "\n").encode())
        for text in texts:
            with self.subTest(text):
                self.assertEqual(self._parsed_by(text), (None, 1))
        self.assertEqual(self._parsed_by("a note not stored yet")[1], 0)

    def test_the_quick_duplicate_check_agrees_with_parsing_every_line(self):
        rnd = random.Random(19)
        texts = ["the kiln box", 'a {x} ] "q" \\ note', "one } that closes", "[a list] note"]

        def line(text):
            e = store_io.new_entry(text, tag="t")
            if rnd.random() < 0.3:
                del e["text_hash"]
            if rnd.random() < 0.4:
                e["meta"] = {"text_hash": store_io.content_hash(rnd.choice(texts))}
            if rnd.random() < 0.2:
                e["more"] = [{"text_hash": store_io.content_hash(rnd.choice(texts))}]
            if rnd.random() < 0.3:
                e = dict({"first": "{["}, **e)
            return json.dumps(e, separators=rnd.choice([None, (",", ":")]))

        for _ in range(2000):
            data = "".join(line(rnd.choice(texts)) + "\n" for _ in range(rnd.randint(1, 4)))
            data, text = data.encode("utf-8"), rnd.choice(texts)
            self.assertEqual(store_io._stored_in(data, text, self.store),
                             store_io.is_duplicate(store_io.parse(data, self.store), text),
                             data)

    def test_a_line_the_hash_search_cannot_vouch_for_is_parsed_and_its_duplicate_found(self):
        def compact(e):
            return json.dumps(e, separators=(",", ":"))

        def without_hash(e):
            del e["text_hash"]
            return json.dumps(e)

        def empty_hash(e):
            e["text_hash"] = ""
            return json.dumps(e)

        for written in (compact, without_hash, empty_hash):
            with self.subTest(written.__name__):
                text = "a note written as " + written.__name__
                self._store_of((written(store_io.new_entry(text, tag="t")) + "\n").encode("utf-8"))
                done, parsed = self._parsed_by(text)
                self.assertIsNone(done)
                self.assertEqual(parsed, 301)
                self.assertEqual(self._contents().count(text), 1)

    def test_append_without_the_lock_writes_nothing_and_is_logged(self):
        self._held()
        with open(self.store, "rb") as f:
            before = f.read()
        with self.assertRaises(store_io.StoreBusy):
            store_io.append(store_io.new_entry("a note sent while the store was busy"),
                            self.store, timeout=0.2)
        with open(self.store, "rb") as f:
            self.assertEqual(f.read(), before)
        with open(os.path.join(self.dir, config.ERROR_LOG), encoding="utf-8") as f:
            self.assertIn("the note was not saved", f.read())

    def test_cli_add_says_busy_and_ends_with_an_error(self):
        self._held()
        out, err = io.StringIO(), io.StringIO()
        began = time.monotonic()
        with mock.patch.object(store_io, "APPEND_TIMEOUT", 0.2), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(["add", "a note sent while the store was busy"]), 1)
        self.assertLess(time.monotonic() - began, 2.0)
        self.assertIn("store busy", err.getvalue())
        self.assertNotIn("stored", out.getvalue())
        self.assertEqual(self._ids(), [self.note["id"]])

    def test_the_appender_waits_longer_each_time_the_store_is_busy(self):
        busy = [store_io.StoreBusy(self.store)] * 8
        with mock.patch.object(store_io, "append", side_effect=busy + [None]) as append, \
                mock.patch("time.sleep") as sleep, \
                mock.patch.object(sys, "argv", ["-c", ROOT, "1"]), \
                mock.patch.object(sys, "path", list(sys.path)):
            exec(APPENDER, {})
        self.assertEqual(append.call_count, 9)
        pauses = [c.args[0] for c in sleep.call_args_list]
        self.assertEqual(pauses, sorted(pauses))
        self.assertGreater(pauses[-1], pauses[0])
        self.assertLessEqual(max(pauses), 0.2)

    def test_appends_survive_removes_running_at_the_same_time(self):
        victims = [store_io.append(store_io.new_entry("victim note number %d to remove" % i,
                                                      tag="victim"), self.store)["id"]
                   for i in range(40)]
        added = 150
        env = dict(os.environ, AEREOLABS_MEMORY_DIR=self.dir)
        procs = [subprocess.Popen([sys.executable, "-c", APPENDER, ROOT, str(added)], env=env),
                 subprocess.Popen([sys.executable, "-c", REMOVER, ROOT, json.dumps(victims)], env=env)]
        try:
            self.assertEqual([p.wait(timeout=120) for p in procs], [0, 0])
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                    p.wait()
        entries = store_io.load(self.store)
        self.assertEqual(sum(e["tag"] == "hook" for e in entries), added)
        self.assertEqual(sum(e["tag"] == "victim" for e in entries), 0)
        self.assertIn(self.note["id"], [e["id"] for e in entries])


if __name__ == "__main__":
    unittest.main()
