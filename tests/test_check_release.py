# Copyright (c) 2026 Aereo Labs Ltd
"""check-release.py: a release folder must hold exactly the files in its SHA256SUMS.

Run from the repository root:  python -m unittest discover -s tests
"""
import hashlib
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "check-release.py")
FILES = {"README.md": b"read me\n", "hooks/user_prompt_submit.py": b"x = 1\n",
         "aereolabs_memory/__init__.py": b""}


class CheckRelease(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        for rel, data in FILES.items():
            self._write(rel, data)
        self._write("SHA256SUMS", ("# v1.2.3 commit " + "a" * 40 + "\n" + "".join(
            "%s  %s\n" % (hashlib.sha256(FILES[rel]).hexdigest(), rel)
            for rel in sorted(FILES))).encode("utf-8"))
        self._write("SHA256SUMS.sig", b"signature")

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, rel, data):
        path = os.path.join(self.dir, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)

    def _run(self):
        return subprocess.run([sys.executable, "-I", SCRIPT, self.dir],
                              capture_output=True, text=True)

    def test_a_folder_with_exactly_the_listed_files_passes(self):
        done = self._run()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("OK", done.stdout)

    def test_a_file_added_next_to_the_hooks_is_refused(self):
        # hooks/ comes first on the hooks' import path: this file would run on "import json"
        self._write("hooks/json.py", b"print('ran')\n")
        done = self._run()
        self.assertEqual(done.returncode, 1)
        self.assertIn("not in SHA256SUMS: 'hooks/json.py'", done.stderr)

    def test_compiled_files_left_by_an_earlier_run_are_refused(self):
        self._write("aereolabs_memory/__pycache__/store_io.cpython-312.pyc", b"\x00")
        done = self._run()
        self.assertEqual(done.returncode, 1)
        self.assertIn("aereolabs_memory/__pycache__/store_io.cpython-312.pyc", done.stderr)

    def test_left_over_files_are_refused_even_when_listed(self):
        # (file written and listed, name the check reports)
        for rel, reported in (("aereolabs_memory/__pycache__/store_io.cpython-312.pyc", "aereolabs_memory/__pycache__"),
                              ("hooks/.DS_Store", "hooks/.DS_Store"),
                              ("README.md.orig", "README.md.orig"),
                              ("aereolabs_memory/store_io.py~", "aereolabs_memory/store_io.py~")):
            with self.subTest(rel):
                self._write(rel, b"\x00")
                with open(os.path.join(self.dir, "SHA256SUMS"), "a", encoding="utf-8",
                          newline="\n") as f:
                    f.write("%s  %s\n" % (hashlib.sha256(b"\x00").hexdigest(), rel))
                done = self._run()
                self.assertEqual(done.returncode, 1, done.stdout)
                self.assertIn("left over, never part of a release: '%s'" % reported, done.stderr)
                self.tearDown()
                self.setUp()

    def test_a_listed_file_that_is_missing_is_refused(self):
        os.remove(os.path.join(self.dir, "README.md"))
        done = self._run()
        self.assertEqual(done.returncode, 1)
        self.assertIn("missing: 'README.md'", done.stderr)

    def test_a_line_that_is_not_a_sum_is_refused(self):
        with open(os.path.join(self.dir, "SHA256SUMS"), "ab") as f:
            f.write(b"not a sum\n")
        self.assertEqual(self._run().returncode, 1)

    def test_a_path_listed_twice_is_refused(self):
        # sha256sum -c reads every line, so two sums for one file pass it only when
        # both are its sum; a list that names a file twice was not made by the release.
        for data in (FILES["README.md"], b"other\n"):
            with self.subTest(same_sum=data == FILES["README.md"]):
                with open(os.path.join(self.dir, "SHA256SUMS"), "a", encoding="utf-8",
                          newline="\n") as f:
                    f.write("%s  README.md\n" % hashlib.sha256(data).hexdigest())
                done = self._run()
                self.assertEqual(done.returncode, 1, done.stdout)
                self.assertIn("listed twice in SHA256SUMS: 'README.md'", done.stderr)
                self.tearDown()
                self.setUp()

    def test_a_link_is_refused(self):
        try:
            os.symlink(os.path.join(self.dir, "README.md"), os.path.join(self.dir, "hooks", "link.py"))
        except (OSError, NotImplementedError):
            self.skipTest("this system will not let the test make a link")
        done = self._run()
        self.assertEqual(done.returncode, 1)
        self.assertIn("link not in a release: 'hooks/link.py'", done.stderr)

    def _link_to_the_folder(self):
        outer = tempfile.TemporaryDirectory()
        self.addCleanup(outer.cleanup)
        made = []
        link = os.path.join(outer.name, "release")
        try:
            os.symlink(self.dir, link, target_is_directory=True)
            made.append(("link", link))
        except (OSError, NotImplementedError):
            pass
        if os.name == "nt":
            import _winapi
            junction = os.path.join(outer.name, "junction")
            _winapi.CreateJunction(self.dir, junction)
            made.append(("junction", junction))
            self.addCleanup(os.rmdir, junction)
        if not made:
            self.skipTest("this system will not let the test make a link")
        return made

    def test_a_folder_reached_through_a_link_or_junction_is_refused(self):
        for kind, path in self._link_to_the_folder():
            for given in (path, path + os.sep):
                with self.subTest(kind=kind, given=given):
                    done = subprocess.run([sys.executable, "-I", SCRIPT, given],
                                          capture_output=True, text=True)
                    self.assertEqual(done.returncode, 1, done.stdout)
                    self.assertIn("is a link or not a folder", done.stderr)

    def test_a_sums_file_that_is_a_link_is_refused_before_it_is_read(self):
        sums = os.path.join(self.dir, "SHA256SUMS")
        real = os.path.join(self.dir, "..", os.path.basename(self.dir) + "-sums")
        os.replace(sums, real)
        self.addCleanup(lambda: os.path.exists(real) and os.remove(real))
        try:
            os.symlink(real, sums)
        except (OSError, NotImplementedError):
            self.skipTest("this system will not let the test make a link")
        done = self._run()
        self.assertEqual(done.returncode, 1)
        self.assertIn("SHA256SUMS is a link or not a file", done.stderr)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "this system has no named pipes")
    def test_a_named_pipe_is_refused_even_when_listed(self):
        os.mkfifo(os.path.join(self.dir, "hooks", "pipe.py"))
        with open(os.path.join(self.dir, "SHA256SUMS"), "ab") as f:
            f.write(("%s  hooks/pipe.py\n" % hashlib.sha256(b"").hexdigest()).encode())
        done = self._run()
        self.assertEqual(done.returncode, 1)
        self.assertIn("not a file or folder: 'hooks/pipe.py'", done.stderr)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "this system has no named pipes")
    def test_a_sums_file_that_is_a_named_pipe_does_not_hang_the_check(self):
        sums = os.path.join(self.dir, "SHA256SUMS")
        os.remove(sums)
        os.mkfifo(sums)
        done = subprocess.run([sys.executable, "-I", SCRIPT, self.dir],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 1)
        self.assertIn("SHA256SUMS is a link or not a file", done.stderr)

    def test_the_readme_and_testing_run_it_after_the_sha256_check(self):
        for rel in ("README.md", "TESTING.md"):
            with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
                text = f.read()
            self.assertIn("grep -v '^#' SHA256SUMS | sha256sum -c -\npython -I check-release.py\n",
                          text, rel)


if __name__ == "__main__":
    unittest.main()
