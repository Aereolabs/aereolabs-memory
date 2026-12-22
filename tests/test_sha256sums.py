# Copyright (c) 2026 Aereo Labs Ltd
"""The release SHA256SUMS generator (.github/write-sha256sums.py).

Run from the repository root:  python -m unittest discover -s tests
.github is left out of release archives, so these tests skip there.
"""
import hashlib
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, ".github", "write-sha256sums.py")
CHECK = os.path.join(ROOT, "check-release.py")
LABEL = "v1.2.3 commit " + "a" * 40


@unittest.skipUnless(os.path.isfile(SCRIPT), "not in a release archive")
class Sha256Sums(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        os.makedirs(os.path.join(self.dir, "sub"))
        for rel, data in (("b.txt", b"two\n"), ("a.txt", b"one\n"), ("sub/c.py", b"x = 1\n"),
                          ("SHA256SUMS.sig", b"old signature")):
            with open(os.path.join(self.dir, rel), "wb") as f:
                f.write(data)

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, label=LABEL):
        return subprocess.run([sys.executable, "-I", SCRIPT, self.dir, label],
                              capture_output=True, text=True)

    def test_writes_sorted_lf_lines_and_leaves_out_the_signature(self):
        self.assertEqual(self._run().returncode, 0)
        with open(os.path.join(self.dir, "SHA256SUMS"), "rb") as f:
            data = f.read()
        expected = "# %s\n" % LABEL + "".join(
            "%s  %s\n" % (hashlib.sha256(body).hexdigest(), rel)
            for rel, body in (("a.txt", b"one\n"), ("b.txt", b"two\n"), ("sub/c.py", b"x = 1\n")))
        self.assertEqual(data, expected.encode("utf-8"))

    def test_an_existing_sha256sums_is_never_overwritten(self):
        with open(os.path.join(self.dir, "SHA256SUMS"), "wb") as f:
            f.write(b"kept")
        self.assertNotEqual(self._run().returncode, 0)
        with open(os.path.join(self.dir, "SHA256SUMS"), "rb") as f:
            self.assertEqual(f.read(), b"kept")

    def test_a_bad_label_is_refused(self):
        for label in ("v1 commit " + "A" * 40, "v1 commit abc", "v1 commit %s\n" % ("a" * 40),
                      "v 1 commit " + "a" * 40):
            with self.subTest(label):
                self.assertNotEqual(self._run(label).returncode, 0)
                self.assertFalse(os.path.exists(os.path.join(self.dir, "SHA256SUMS")))

    def test_the_release_workflow_and_the_readme_name_this_script(self):
        for rel in (os.path.join(".github", "workflows", "sha256sums.yml"), "README.md"):
            with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
                self.assertIn(".github/" + os.path.basename(SCRIPT), f.read(), rel)

    def test_left_over_files_are_refused(self):
        for rel in ("sub/__pycache__/c.cpython-312.pyc", "a.txt~", "sub/Thumbs.db",
                    "aereolabs_memory.egg-info/PKG-INFO"):
            with self.subTest(rel):
                path = os.path.join(self.dir, *rel.split("/"))
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as f:
                    f.write(b"\x00")
                done = self._run()
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("left over", done.stderr)
                self.assertFalse(os.path.exists(os.path.join(self.dir, "SHA256SUMS")))
                os.remove(path)

    def test_the_writer_and_the_check_refuse_the_same_left_over_names(self):
        def load(path):
            spec = importlib.util.spec_from_file_location("m", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
        writer, check = load(SCRIPT), load(CHECK)
        self.assertEqual(writer.JUNK_NAMES, check.JUNK_NAMES)
        self.assertEqual(writer.JUNK_ENDINGS, check.JUNK_ENDINGS)

    def test_a_git_folder_inside_is_refused(self):
        os.makedirs(os.path.join(self.dir, "sub", ".git"))
        self.assertNotEqual(self._run().returncode, 0)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "SHA256SUMS")))


if __name__ == "__main__":
    unittest.main()
