# Copyright (c) 2026 Aereo Labs Ltd
"""Outside Windows, other users of the machine can not read the data folder, and
a folder that is not ours is refused.

Run from the repository root:  python -m unittest discover -s tests
These tests check POSIX owner and mode bits, which Windows does not have.
"""
import importlib.util
import contextlib
import errno
import io
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from aereolabs_memory import cli, config, store_io  # noqa: E402


def _hook(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "hooks", name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# The lock file stays after a write: the operating system lets go of the lock, not the file.
STORE_AND_LOCK = sorted([config.STORE_FILE, config.STORE_FILE + ".lock"])


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


@unittest.skipIf(os.name == "nt", "checks POSIX owner and mode bits (uid, chmod); Windows has neither")
class Permissions(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.join(self._tmp.name, "data")
        self._umask = os.umask(0o022)
        self._env = mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_DIR": self.dir})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        os.umask(self._umask)
        self._tmp.cleanup()

    def test_new_folder_and_files_are_owner_only(self):
        store_io.append(store_io.new_entry("a note to check file permissions"))
        store_io.log_access(["x"])
        store_io.log_error("test", "x")
        self.assertEqual(_mode(self.dir), 0o700)
        for name in (config.STORE_FILE, config.STORE_FILE + ".lock", config.ACCESS_LOG,
                     config.ERROR_LOG):
            self.assertEqual(_mode(os.path.join(self.dir, name)), 0o600, name)
        store_io.update(lambda es: es)  # a rewrite replaces the store with a new file
        self.assertEqual(_mode(config.store_path()), 0o600)

    def test_open_folder_we_own_is_closed(self):
        os.mkdir(self.dir, 0o755)
        os.chmod(self.dir, 0o755)
        config.data_dir()
        self.assertEqual(_mode(self.dir), 0o700)
        with open(os.path.join(self.dir, config.ERROR_LOG), encoding="utf-8") as f:
            self.assertIn("set to 0700", f.read())

    def _as_another_user(self):
        # config.os is the os module itself: patching getuid there would change it for
        # the whole process, so only config's owner check is told it runs as another user.
        return mock.patch.object(config, "_mine", lambda st: st.st_uid == os.getuid() + 1)

    def test_folder_of_another_user_is_refused_open_or_closed(self):
        for mode in (0o755, 0o700):
            with self.subTest(oct(mode)):
                os.mkdir(self.dir, mode)
                os.chmod(self.dir, mode)
                with self._as_another_user(), self.assertRaises(config.UnsafeDataDir):
                    config.data_dir()
                self.assertEqual(_mode(self.dir), mode)
                self.assertEqual(os.listdir(self.dir), [])
                os.rmdir(self.dir)

    def test_refusal_is_not_remembered_as_checked(self):
        os.mkdir(self.dir, 0o700)
        for _ in range(2):
            with self._as_another_user(), self.assertRaises(config.UnsafeDataDir):
                config.data_dir()

    def _link_to(self, mode):
        target = os.path.join(self._tmp.name, "target")
        os.mkdir(target, mode)
        os.chmod(target, mode)
        os.symlink(target, self.dir)
        return target

    def test_link_to_an_open_folder_is_refused_and_nothing_is_changed(self):
        target = self._link_to(0o755)
        with self.assertRaises(config.UnsafeDataDir):
            config.data_dir()
        self.assertEqual(_mode(target), 0o755)
        self.assertEqual(os.listdir(target), [])

    def test_link_written_with_a_trailing_slash_is_refused_too(self):
        target = self._link_to(0o755)
        with mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_DIR": self.dir + os.sep}):
            with self.assertRaises(config.UnsafeDataDir):
                config.data_dir()
        self.assertEqual(_mode(target), 0o755)

    def test_link_to_a_closed_folder_of_ours_is_accepted(self):
        target = self._link_to(0o700)
        store_io.append(store_io.new_entry("a note stored through a link"))
        self.assertEqual(sorted(os.listdir(target)), STORE_AND_LOCK)

    def _behind_a_parent_link(self, mode):
        real = os.path.join(self._tmp.name, "real")
        os.mkdir(real)
        data = os.path.join(real, "data")
        os.mkdir(data, mode)
        os.chmod(data, mode)
        os.symlink(real, os.path.join(self._tmp.name, "parent-link"))
        through = os.path.join(self._tmp.name, "parent-link", "data")
        return data, through

    def test_a_link_in_a_folder_above_is_refused_and_nothing_is_changed(self):
        data, through = self._behind_a_parent_link(0o755)
        with mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_DIR": through}):
            with self.assertRaises(config.UnsafeDataDir) as cm:
                config.data_dir()
        self.assertIn("parent-link", str(cm.exception))
        self.assertEqual(_mode(data), 0o755)
        self.assertEqual(os.listdir(data), [])

    def test_a_closed_folder_of_ours_behind_a_link_above_is_accepted(self):
        data, through = self._behind_a_parent_link(0o700)
        with mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_DIR": through}):
            store_io.append(store_io.new_entry("a note stored through a link above"))
        self.assertEqual(sorted(os.listdir(data)), STORE_AND_LOCK)

    def test_a_folder_made_behind_a_link_above_an_open_folder_is_refused(self):
        real = os.path.join(self._tmp.name, "real")
        os.mkdir(real, 0o755)
        os.chmod(real, 0o755)
        os.symlink(real, os.path.join(self._tmp.name, "parent-link"))
        through = os.path.join(self._tmp.name, "parent-link", "data")
        with mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_DIR": through}):
            with self.assertRaises(config.UnsafeDataDir) as cm:
                config.data_dir()
        self.assertIn("parent-link", str(cm.exception))
        self.assertEqual(os.listdir(real), [])
        self.assertEqual(_mode(real), 0o755)

    def test_a_folder_made_behind_a_link_above_a_closed_folder_of_ours_is_accepted(self):
        real = os.path.join(self._tmp.name, "real")
        os.mkdir(real, 0o700)
        os.chmod(real, 0o700)
        os.symlink(real, os.path.join(self._tmp.name, "parent-link"))
        through = os.path.join(self._tmp.name, "parent-link", "data")
        with mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_DIR": through}):
            store_io.append(store_io.new_entry("a note stored in a folder made through a link"))
        self.assertEqual(sorted(os.listdir(os.path.join(real, "data"))), STORE_AND_LOCK)

    def _swap_for_a_link_to_an_open_folder(self, d):
        os.rename(d, d + "-moved")
        other = os.path.join(self._tmp.name, "open")
        os.mkdir(other, 0o755)
        os.chmod(other, 0o755)
        os.symlink(other, d)
        return other

    def test_a_checked_folder_swapped_for_a_link_is_refused_on_the_next_call(self):
        os.mkdir(self.dir, 0o700)
        self.assertEqual(config.data_dir(), self.dir)
        other = self._swap_for_a_link_to_an_open_folder(self.dir)
        with self.assertRaises(config.UnsafeDataDir):
            config.data_dir()
        with self.assertRaises(config.UnsafeDataDir):
            store_io.append(store_io.new_entry("a note that must not reach the open folder"))
        self.assertEqual(os.listdir(other), [])
        self.assertEqual(_mode(other), 0o755)

    def test_a_checked_model_folder_swapped_for_a_link_is_refused_on_the_next_call(self):
        cache = self._model_cache(0o700)
        with mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_MODEL_CACHE": cache}):
            self.assertEqual(config.model_cache_dir(), cache)
            other = self._swap_for_a_link_to_an_open_folder(cache)
            with self.assertRaises(config.UnsafeDataDir):
                config.model_cache_dir()
        self.assertEqual(os.listdir(other), [])
        self.assertEqual(_mode(other), 0o755)

    def test_a_folder_swapped_while_checked_is_left_alone(self):
        os.mkdir(self.dir, 0o755)
        os.chmod(self.dir, 0o755)
        other = os.path.join(self._tmp.name, "other")
        os.mkdir(other, 0o755)
        os.chmod(other, 0o755)
        real_open = config._open_without_links
        with mock.patch.object(config, "_open_without_links",
                               lambda real, d: real_open(os.path.realpath(other), d)):
            with self.assertRaisesRegex(config.UnsafeDataDir, "changed while it was being checked"):
                config.data_dir()
        self.assertEqual(_mode(other), 0o755)
        self.assertEqual(_mode(self.dir), 0o755)

    def test_a_closed_folder_swapped_while_checked_is_refused_too(self):
        os.mkdir(self.dir, 0o700)
        other = self._folder("other", mode=0o700)
        real_open = config._open_without_links
        with mock.patch.object(config, "_open_without_links",
                               lambda real, d: real_open(os.path.realpath(other), d)):
            with self.assertRaisesRegex(config.UnsafeDataDir, "changed while it was being checked"):
                config.data_dir()
        self.assertEqual(os.listdir(other), [])

    def test_a_closed_folder_that_can_not_be_reached_without_a_link_is_refused(self):
        os.mkdir(self.dir, 0o700)
        real_open = os.open

        def a_link_on_the_way(path, flags, *args, dir_fd=None, **kw):
            if dir_fd is not None:
                raise OSError(errno.ELOOP, os.strerror(errno.ELOOP))
            return real_open(path, flags, *args, **kw)

        with mock.patch.object(config.os, "open", a_link_on_the_way):
            with self.assertRaisesRegex(config.UnsafeDataDir, "without following a link"):
                config.data_dir()

    def _folder(self, *names, mode):
        d = os.path.join(self._tmp.name, *names)
        os.mkdir(d, mode)
        os.chmod(d, mode)
        return d

    def test_a_checked_link_pointed_elsewhere_is_refused_on_the_next_call(self):
        target = self._link_to(0o700)
        self.assertEqual(config.data_dir(), self.dir)
        open_one = self._folder("open-one", mode=0o777)
        shared = self._folder("shared", mode=0o777)
        in_shared = self._folder("shared", "closed", mode=0o700)
        for elsewhere in (open_one, in_shared):
            with self.subTest(elsewhere=elsewhere):
                os.remove(self.dir)
                os.symlink(elsewhere, self.dir)
                with self.assertRaises(config.UnsafeDataDir):
                    config.data_dir()
                with self.assertRaises(config.UnsafeDataDir):
                    store_io.append(store_io.new_entry("a note that must not reach that folder"))
                self.assertEqual(os.listdir(elsewhere), [])
        self.assertEqual(_mode(open_one), 0o777)
        self.assertEqual(_mode(shared), 0o777)
        self.assertEqual(os.listdir(target), [])

    def test_a_link_kept_in_a_folder_others_can_write_is_refused(self):
        target = self._folder("target", mode=0o700)
        for mode in (0o775, 0o757):
            with self.subTest(oct(mode)):
                shared = self._folder("shared", mode=mode)
                link = os.path.join(shared, "data")
                os.symlink(target, link)
                with mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_DIR": link}):
                    with self.assertRaises(config.UnsafeDataDir) as cm:
                        config.data_dir()
                self.assertIn("can be written by other users", str(cm.exception))
                self.assertEqual(os.listdir(target), [])
                os.remove(link)
                os.rmdir(shared)

    def test_a_folder_is_not_made_in_a_folder_others_can_write(self):
        shared = self._folder("shared", mode=0o777)
        with mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_DIR": os.path.join(shared, "data")}):
            with self.assertRaises(config.UnsafeDataDir):
                config.data_dir()
        self.assertEqual(os.listdir(shared), [])

    def test_a_closed_folder_in_a_sticky_folder_like_tmp_is_accepted(self):
        sticky = self._folder("sticky", mode=0o1777)
        with mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_DIR": os.path.join(sticky, "data")}):
            store_io.append(store_io.new_entry("a note stored in a folder inside a sticky one"))
        self.assertEqual(sorted(os.listdir(os.path.join(sticky, "data"))), STORE_AND_LOCK)

    def test_a_closed_folder_inside_a_folder_of_another_user_is_refused(self):
        os.mkdir(self.dir, 0o700)
        above = os.path.realpath(self._tmp.name)
        real_stat = os.stat

        def as_if_another_user_owned_above(p, *args, **kwargs):
            st = real_stat(p, *args, **kwargs)
            if os.path.realpath(p) == above:
                return os.stat_result(st[:4] + (os.getuid() + 1,) + st[5:10])
            return st
        with mock.patch.object(config.os, "stat", as_if_another_user_owned_above):
            with self.assertRaises(config.UnsafeDataDir) as cm:
                config.data_dir()
        self.assertIn("belongs to another user", str(cm.exception))
        self.assertEqual(os.listdir(self.dir), [])

    def _model_cache(self, mode):
        cache = os.path.join(self._tmp.name, "models")
        os.mkdir(cache, mode)
        os.chmod(cache, mode)
        return cache

    def test_model_folder_we_own_that_is_open_is_closed(self):
        cache = self._model_cache(0o755)
        with mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_MODEL_CACHE": cache}):
            self.assertEqual(config.model_cache_dir(), cache)
        self.assertEqual(_mode(cache), 0o700)
        with open(os.path.join(self.dir, config.ERROR_LOG), encoding="utf-8") as f:
            self.assertIn("model folder was open to other users; set to 0700", f.read())

    def test_model_folder_of_another_user_is_refused(self):
        cache = self._model_cache(0o700)
        with mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_MODEL_CACHE": cache}), \
                self._as_another_user(), self.assertRaises(config.UnsafeDataDir):
            config.model_cache_dir()

    def test_link_to_an_open_model_folder_is_refused_and_nothing_is_changed(self):
        target = self._model_cache(0o755)
        link = os.path.join(self._tmp.name, "models-link")
        os.symlink(target, link)
        with mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_MODEL_CACHE": link}), \
                self.assertRaises(config.UnsafeDataDir):
            config.model_cache_dir()
        self.assertEqual(_mode(target), 0o755)

    def test_default_model_folder_is_owner_only(self):
        cache = config.model_cache_dir()
        self.assertEqual(cache, os.path.join(self.dir, "models"))
        self.assertEqual(_mode(cache), 0o700)

    def test_cli_ends_with_an_error_on_a_folder_that_is_not_ours(self):
        os.mkdir(self.dir, 0o700)
        out, err = io.StringIO(), io.StringIO()
        with self._as_another_user(), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(["add", "a note for a folder that is not ours"]), 1)
        self.assertIn("belongs to another user", err.getvalue())
        self.assertEqual(os.listdir(self.dir), [])

    def test_hooks_do_nothing_and_warn_on_a_folder_that_is_not_ours(self):
        os.mkdir(self.dir, 0o700)
        prompt = '{"prompt": "remember that the staging server restarts every night"}'
        for name in ("user_prompt_submit", "session_start"):
            with self.subTest(name):
                out, err = io.StringIO(), io.StringIO()
                with self._as_another_user(), mock.patch.object(sys, "stdin", io.StringIO(prompt)), \
                        contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    self.assertEqual(_hook(name).run(), 0)
                self.assertEqual(out.getvalue(), "")
                self.assertIn("belongs to another user", err.getvalue())
                self.assertEqual(os.listdir(self.dir), [])



@unittest.skipIf(os.name == "nt", "swaps links while files are opened; runs in the Linux and macOS CI")
class LinkSwappedWhileUsed(unittest.TestCase):
    """Someone who swaps a link on the way, in a loop, while notes are added and
    read, never gets a note written to a file of theirs or read from one. One user
    plays both parts here: a thread does the swapping."""

    ROUNDS = 300
    SECRET = "the other user's note, never to be read or written"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = self._tmp.name
        self.real = os.path.join(self.base, "real", "data")
        self.evil = os.path.join(self.base, "evil", "data")
        os.makedirs(self.real)
        os.chmod(self.real, 0o700)
        os.makedirs(self.evil)
        os.chmod(self.evil, 0o777)
        self.secret = os.path.join(self.evil, config.STORE_FILE)
        with open(self.secret, "w", encoding="utf-8") as f:
            f.write(json.dumps(store_io.new_entry(self.SECRET)) + "\n")
        self.before = self._evil_now()

    def tearDown(self):
        self._tmp.cleanup()

    def _evil_now(self):
        found = {}
        for name in sorted(os.listdir(self.evil)):
            with open(os.path.join(self.evil, name), "rb") as f:
                found[name] = f.read()
        return found

    def _work_while(self, swap, data_dir):
        stop, seen = threading.Event(), []

        def swapping():
            while not stop.is_set():
                swap()

        t = threading.Thread(target=swapping)
        t.start()
        try:
            with mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_DIR": data_dir}):
                for i in range(self.ROUNDS):
                    with contextlib.suppress(OSError, config.UnsafeDataDir, store_io.StoreBusy):
                        store_io.append(store_io.new_entry("note %d of the owner" % i))
                    with contextlib.suppress(OSError, config.UnsafeDataDir, store_io.StoreBusy):
                        seen += [e.get("content") for e in store_io.load()]
        finally:
            stop.set()
            t.join()
        self.assertNotIn(self.SECRET, seen)
        self.assertEqual(self._evil_now(), self.before)

    def test_a_link_swapped_in_for_the_store_is_never_followed(self):
        store = os.path.join(self.real, config.STORE_FILE)
        new = os.path.join(self.real, "new-link")

        def swap():
            with contextlib.suppress(OSError):
                os.unlink(new)
            with contextlib.suppress(OSError):
                os.symlink(self.secret, new)
                os.replace(new, store)
            with contextlib.suppress(OSError):
                os.unlink(store)

        self._work_while(swap, self.real)

    def test_a_link_on_the_way_swapped_to_another_folder_is_never_followed(self):
        via = os.path.join(self.base, "via")
        new = os.path.join(self.base, "new-link")
        os.symlink(os.path.dirname(self.real), via)

        def swap():
            for target in (os.path.dirname(self.evil), os.path.dirname(self.real)):
                with contextlib.suppress(OSError):
                    os.unlink(new)
                with contextlib.suppress(OSError):
                    os.symlink(target, new)
                    os.replace(new, via)

        self._work_while(swap, os.path.join(via, "data"))


if __name__ == "__main__":
    unittest.main()
