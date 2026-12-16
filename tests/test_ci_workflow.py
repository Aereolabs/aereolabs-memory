# Copyright (c) 2026 Aereo Labs Ltd
"""The CI workflows (.github/workflows), read as text: they have not run on this
release yet, so these tests keep them ready for the first run.

Run from the repository root:  python -m unittest discover -s tests
.github is left out of release archives, so these tests skip there.
"""
import os
import re
import tomllib
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOWS = os.path.join(ROOT, ".github", "workflows")


def read(name):
    with open(os.path.join(WORKFLOWS, name), encoding="utf-8") as f:
        return f.read()


@unittest.skipUnless(os.path.isdir(WORKFLOWS), "not in a release archive")
class Workflows(unittest.TestCase):
    def test_every_action_is_pinned_to_a_full_commit(self):
        for name in ("tests.yml", "sha256sums.yml", "publish.yml"):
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

    def test_publish_runs_only_on_the_tag_of_this_version(self):
        text = read("publish.yml")
        with open(os.path.join(ROOT, "pyproject.toml"), "rb") as f:
            version = tomllib.load(f)["project"]["version"]
        trigger = text.split("\npermissions:", 1)[0].split("\non:\n", 1)[1]
        self.assertEqual(trigger, '  push:\n    tags:\n      - "v%s"\n' % version)
        self.assertIn('test "$GITHUB_REF" = "refs/tags/v%s"\n' % version, text)
        self.assertIn("test \"$(git rev-parse 'HEAD^{commit}')\" = \"$GITHUB_SHA\"\n", text)
        self.assertIn("grep -qx 'version = \"%s\"' pyproject.toml\n" % version, text)

    def test_publish_gets_the_upload_right_only_in_its_last_job(self):
        text = read("publish.yml")
        top, jobs = text.split("\njobs:\n", 1)
        build, publish = jobs.split("\n  publish:\n", 1)
        self.assertIn("\npermissions: {}\n", top)
        self.assertIn("\n    permissions:\n      contents: read\n    steps:", build)
        self.assertTrue(publish.startswith("    needs: build\n"))
        self.assertIn("\n    environment: pypi\n", publish)
        self.assertIn("\n    permissions:\n      id-token: write\n    steps:", publish)
        self.assertEqual(text.count("id-token"), 1)
        self.assertEqual(text.count("actions/checkout@"),
                         text.count("persist-credentials: false"))
        self.assertNotIn("actions/checkout@", publish)
        self.assertNotIn("secrets.", text)
        self.assertNotIn("pull_request", text)

    def test_publish_checks_the_wheel_before_it_is_handed_on(self):
        build = read("publish.yml").split("\n  publish:\n", 1)[0]
        steps = ["--require-hashes --only-binary :all: --no-deps -r .github/build-requirements.txt",
                 "chmod 644", 'touch -h -d "@$SOURCE_DATE_EPOCH"',
                 "python -m build --wheel --no-isolation",
                 'sha256sum --strict -c "$sums"', "actions/upload-artifact@"]
        where = [build.find(s) for s in steps]
        self.assertNotIn(-1, where, steps)
        self.assertEqual(where, sorted(where))
        self.assertRegex(build, r'\n          SOURCE_DATE_EPOCH: "\d{10}"\n')
        self.assertNotIn("--sdist", build)

    def test_the_build_tools_are_pinned_with_their_sha256(self):
        with open(os.path.join(ROOT, ".github", "build-requirements.txt"), encoding="ascii") as f:
            lines = [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
        names = [ln.split("==", 1)[0] for ln in lines]
        self.assertEqual(names, ["build", "packaging", "pyproject-hooks", "setuptools"])
        for line in lines:
            with self.subTest(line):
                self.assertRegex(line, r"^[a-z-]+==[\d.]+ --hash=sha256:[0-9a-f]{64}$")


if __name__ == "__main__":
    unittest.main()
