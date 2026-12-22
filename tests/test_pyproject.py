# Copyright (c) 2026 Aereo Labs Ltd
"""pyproject.toml says the same as the code and requirements.txt: one version, one
licence, the same pinned versions, and the command points at a real function."""
import os
import sys
import tomllib
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import aereolabs_memory  # noqa: E402
from aereolabs_memory import cli  # noqa: E402


def _pins(path):
    with open(path, encoding="utf-8") as f:
        return sorted(ln.split("#", 1)[0].strip() for ln in f if ln.split("#", 1)[0].strip())


class Pyproject(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(ROOT, "pyproject.toml"), "rb") as f:
            self.project = tomllib.load(f)["project"]

    def test_version_is_the_one_in_the_code(self):
        self.assertEqual(self.project["version"], aereolabs_memory.__version__)

    def test_service_pins_are_those_of_requirements_txt(self):
        self.assertEqual(sorted(self.project["optional-dependencies"]["service"]),
                         _pins(os.path.join(ROOT, "requirements.txt")))

    def test_nothing_else_is_installed_for_the_cli_and_hooks(self):
        self.assertEqual(self.project["dependencies"], [])

    def test_licence_is_polyform_noncommercial(self):
        self.assertIn("PolyForm-Noncommercial-1.0.0", self.project["license"])
        self.assertEqual(self.project["license-files"], ["LICENSE"])
        with open(os.path.join(ROOT, "LICENSE"), encoding="utf-8") as f:
            self.assertIn("PolyForm Noncommercial License 1.0.0", f.read())

    def test_the_command_runs_the_cli(self):
        module, _, func = self.project["scripts"]["aereolabs-memory"].partition(":")
        self.assertEqual((module, func), ("aereolabs_memory.cli", "main"))
        self.assertTrue(callable(getattr(cli, func)))

    def test_pypi_sha256sums_names_only_the_wheel_of_this_version(self):
        with open(os.path.join(ROOT, "PYPI-SHA256SUMS"), encoding="ascii", newline="") as f:
            text = f.read()
        wheel = "aereolabs_memory-%s-py3-none-any.whl" % self.project["version"]
        self.assertRegex(text, r"\A[0-9a-f]{64}  %s\n\Z" % wheel.replace(".", r"\."))


if __name__ == "__main__":
    unittest.main()
