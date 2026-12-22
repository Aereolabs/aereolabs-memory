# Copyright (c) 2026 Aereo Labs Ltd
import contextlib
import io
import os
import sys
import tempfile
import unittest
from importlib import metadata

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import check_pins  # noqa: E402
import test_backup  # noqa: E402


class CheckPins(unittest.TestCase):
    def run_on(self, text):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "requirements.txt")
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = check_pins.main(path)
        return code, out.getvalue()

    def test_installed_pin_passes(self):
        pip = metadata.version("pip")
        code, out = self.run_on("# comment\n\npip==%s  # trailing\n" % pip)
        self.assertEqual(code, 0, out)

    def test_other_version_fails(self):
        code, out = self.run_on("pip==0.0.1\n")
        self.assertEqual(code, 1)
        self.assertIn("FAIL pip", out)

    def test_missing_package_fails(self):
        code, out = self.run_on("no-such-package-aereolabs-memory==1.0\n")
        self.assertEqual(code, 1)
        self.assertIn("installed None", out)

    def test_unpinned_line_fails(self):
        code, out = self.run_on("pip>=1\n")
        self.assertEqual(code, 1)
        self.assertIn("not pinned", out)


class PushTestsRunInCI(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("CI"), "only checked in CI")
    def test_push_tests_are_not_skipped_in_ci(self):
        self.assertFalse(getattr(test_backup.Push, "__unittest_skip__", False))


if __name__ == "__main__":
    unittest.main()
