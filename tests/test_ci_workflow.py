# Copyright (c) 2026 Aereo Labs Ltd
"""The CI workflows (.github/workflows), read as text: they have not run on this
release yet, so these tests keep them ready for the first run.

Run from the repository root:  python -m unittest discover -s tests
.github is left out of release archives, so these tests skip there.
"""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOWS = os.path.join(ROOT, ".github", "workflows")


def read(name):
    with open(os.path.join(WORKFLOWS, name), encoding="utf-8") as f:
        return f.read()


@unittest.skipUnless(os.path.isdir(WORKFLOWS), "not in a release archive")
class Workflows(unittest.TestCase):
    def test_every_action_is_pinned_to_a_full_commit(self):
        for name in ("tests.yml", "sha256sums.yml"):
            uses = re.findall(r"uses:\s*(\S+)", read(name))
            self.assertTrue(uses, name)
            for action in uses:
                with self.subTest(name=name, action=action):
                    self.assertRegex(action, r"^[\w.-]+/[\w.-]+@[0-9a-f]{40}$")

    def test_no_token_is_left_in_the_checkout_and_the_default_is_read_only(self):
        for name in ("tests.yml", "sha256sums.yml"):
            text = read(name)
            with self.subTest(name):
                self.assertEqual(text.count("actions/checkout@"),
                                 text.count("persist-credentials: false"))
                self.assertIn("\npermissions:\n  contents: read\n", text)
                self.assertNotIn("pull_request_target", text)

    def test_the_tests_run_on_linux_with_3_11_and_3_12_and_can_be_started_by_hand(self):
        text = read("tests.yml")
        jobs = set(re.findall(r"- os: (\S+)\s+python: \"([\d.]+)\"", text))
        self.assertIn(("ubuntu-24.04", "3.11"), jobs)
        self.assertIn(("ubuntu-24.04", "3.12"), jobs)
        trigger = text.split("\npermissions:", 1)[0]
        for event in ("push:", "pull_request:", "workflow_dispatch:"):
            self.assertIn("\n  " + event, trigger)
        self.assertIn("python -W error -X dev -m unittest discover -s tests", text)
        self.assertNotIn("secrets.", text)


if __name__ == "__main__":
    unittest.main()
