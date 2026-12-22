# Copyright (c) 2026 Aereo Labs Ltd
"""The error log and the usage log stay bounded: past LOG_MAX_BYTES each one
becomes <log>.1 and a new one starts, and usage counts read both.

Run from the repository root:  python -m unittest discover -s tests
"""
import errno
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from aereolabs_memory import config, store_io  # noqa: E402


class Logs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        env = mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_DIR": self.dir})
        env.start()
        self.addCleanup(env.stop)
        small = mock.patch.object(store_io, "LOG_MAX_BYTES", 200)
        small.start()
        self.addCleanup(small.stop)

    def _path(self, name):
        return os.path.join(self.dir, name)

    def test_error_log_never_holds_much_more_than_twice_the_cap(self):
        for n in range(100):
            store_io.log_error("test", "error number %d" % n)
        log = self._path(config.ERROR_LOG)
        self.assertLess(os.path.getsize(log), 200 + 100)
        self.assertLess(os.path.getsize(log + ".1"), 200 + 100)
        with open(log, encoding="utf-8") as f:
            self.assertIn("error number 99", f.read())
        self.assertEqual(sorted(os.listdir(self.dir)), [config.ERROR_LOG, config.ERROR_LOG + ".1",
                                                       config.ERROR_LOG + ".lock"])

    def test_usage_log_is_bounded_and_counts_read_both_files(self):
        for _ in range(30):
            store_io.log_access(["111", "222"])
        log = self._path(config.ACCESS_LOG)
        self.assertTrue(os.path.exists(log + ".1"))
        self.assertLess(os.path.getsize(log), 200 + 20)
        hits = store_io.access_hits()
        with open(log, encoding="utf-8") as a, open(log + ".1", encoding="utf-8") as b:
            kept = (a.read() + b.read()).split()
        self.assertEqual(hits, {"111": kept.count("111"), "222": kept.count("222")})
        self.assertGreater(hits["111"], 10)

    def test_two_writers_that_both_saw_the_log_full_move_it_once(self):
        log = self._path(config.ERROR_LOG)
        with open(log + ".1", "w", encoding="utf-8") as f:
            f.write("the part before\n")
        with open(log, "w", encoding="utf-8") as f:
            f.write("x" * 300 + " the full log\n")
        store_io.log_error("test", "the first writer")
        getsize, calls = os.path.getsize, []

        def measured_before_the_first_writer_moved_it(path):
            calls.append(path)
            return 300 if len(calls) == 1 else getsize(path)
        with mock.patch.object(store_io.os.path, "getsize", measured_before_the_first_writer_moved_it):
            store_io.log_error("test", "the second writer")
        with open(log + ".1", encoding="utf-8") as f:
            self.assertIn("the full log", f.read())
        with open(log, encoding="utf-8") as f:
            self.assertEqual([line.split(" ", 1)[1] for line in f.read().splitlines()],
                             ["test: the first writer", "test: the second writer"])

    def test_an_error_with_line_breaks_is_written_as_one_line(self):
        with mock.patch.object(store_io, "LOG_MAX_BYTES", 10000):
            store_io.log_error("test", "first\n2026-01-01T00:00:00 forged: line\r\u2028end")
        with open(self._path(config.ERROR_LOG), "rb") as f:
            lines = f.read().decode("utf-8").rstrip("\r\n").split("\n")
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].endswith("test: first 2026-01-01T00:00:00 forged: line  end"), lines)

    def _lock_said_missing(self, lock, times):
        real, opens = config.open_ours, []

        def open_ours(path, *args):
            if path == lock:
                opens.append(path)
                if len(opens) <= times:
                    raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), path)
            return real(path, *args)
        return mock.patch.object(config, "open_ours", open_ours), opens

    def test_a_missing_lock_of_the_error_log_when_it_moves_writes_no_line_about_it(self):
        log = self._path(config.ERROR_LOG)
        with open(log, "w", encoding="utf-8") as f:
            f.write("x" * 300 + " the full log\n")
        patch, opens = self._lock_said_missing(log + ".lock", 2)
        with patch:
            store_io.log_error("test", "the line that moves it")
        self.assertEqual(len(opens), 3)
        with open(log + ".1", encoding="utf-8") as f:
            self.assertIn("the full log", f.read())
        with open(log, encoding="utf-8") as f:
            lines = f.read().splitlines()
        self.assertEqual([line.split(" ", 1)[1] for line in lines], ["test: the line that moves it"])
        for name in os.listdir(self.dir):
            if name.startswith(config.ERROR_LOG) and not name.endswith(".lock"):
                with open(self._path(name), encoding="utf-8") as f:
                    self.assertNotIn(".lock", f.read())

    def test_a_missing_lock_of_the_usage_log_when_it_moves_is_still_logged(self):
        log = self._path(config.ACCESS_LOG)
        with open(log, "w", encoding="utf-8") as f:
            f.write("111\n" * 100)
        patch, _ = self._lock_said_missing(log + ".lock", 2)
        with patch:
            store_io.log_access(["222"])
        self.assertTrue(os.path.exists(log + ".1"))
        with open(self._path(config.ERROR_LOG), encoding="utf-8") as f:
            lines = f.read().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(config.ACCESS_LOG + ".lock: said not to exist while created, 2 times; "
                      "then opened", lines[0])

    def test_a_log_below_the_cap_is_only_appended_to(self):
        store_io.log_error("test", "one")
        store_io.log_error("test", "two")
        self.assertFalse(os.path.exists(self._path(config.ERROR_LOG) + ".1"))


if __name__ == "__main__":
    unittest.main()
