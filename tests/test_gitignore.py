# Copyright (c) 2026 Aereo Labs Ltd
"""Nothing AMS writes next to notes can be committed by mistake from a copy
of the repository: the .gitignore covers the stores, the backup copies and
their anchors, and the temps a killed writer leaves behind.

Run from the repository root:  python -m unittest discover -s tests
"""
import os
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

WRITTEN_BY_AEREOLABS_MEMORY = [
    "store.jsonl", "store.jsonl.lock", "store.jsonl.tmp.4242.ab12cd34",
    "store.jsonl.before-restore", "store.jsonl.before-restore-20261207-033000",
    "store-20261207-033000.jsonl", "store-20261207-033000-1.jsonl",
    "store-20261207-033000.jsonl.tmp.4242.ab12cd34",
    "store-20261207-033000.jsonl.anchor",
    "store-20261207-033000.jsonl.anchor.tmp.4242.ab12cd34",
    "aereolabs-memory-backup.lock", "backup-state.json", "backup-state.json.lock",
    "backup-state.json.tmp.4242.ab12cd34", "vectors.npz", "vectors.npz.tmp.4242.ab12cd34",
    "keyword-index.json", "keyword-index.json.tmp.4242.ab12cd34",
    "compactions.json", "compactions.json.lock", "compactions.json.tmp.4242.ab12cd34",
    "actions.log", "actions.log.lock", "errors.log", "errors.log.1", "errors.log.lock",
    "access_log.txt", "access_log.txt.1", "access_log.txt.lock", "service_key",
]


def _git_checkout():
    if not shutil.which("git"):
        return False
    r = subprocess.run(["git", "-C", ROOT, "rev-parse", "--show-toplevel"],
                       capture_output=True, text=True, timeout=60)
    return r.returncode == 0 and os.path.samefile(r.stdout.strip(), ROOT)


# What building a release leaves in the repository: its files are not to be committed.
WRITTEN_BY_A_BUILD = [
    "build/lib/aereolabs_memory/cli.py", "dist/aereolabs_memory-0.1.0.tar.gz",
    "dist/aereolabs_memory-0.1.0-py3-none-any.whl", "aereolabs_memory.egg-info/PKG-INFO",
]


@unittest.skipUnless(_git_checkout(), "git is not installed, or this is not a git checkout")
class GitIgnore(unittest.TestCase):
    def not_ignored(self, paths):
        r = subprocess.run(["git", "-C", ROOT, "check-ignore", "--no-index", "--verbose",
                            "--non-matching", "--stdin"],
                           input=("\n".join(paths) + "\n").encode(),
                           capture_output=True, timeout=60)
        self.assertIn(r.returncode, (0, 1), r.stderr.decode(errors="replace"))
        return [line.split("\t", 1)[1] for line in r.stdout.decode().splitlines()
                if line.startswith("::\t")]

    def test_everything_aereolabs_memory_writes_is_ignored(self):
        self.assertEqual(self.not_ignored(WRITTEN_BY_AEREOLABS_MEMORY), [])

    def test_what_a_build_writes_is_ignored(self):
        self.assertEqual(self.not_ignored(WRITTEN_BY_A_BUILD), [])

    def test_nothing_in_the_repository_is_ignored(self):
        tracked = subprocess.run(["git", "-C", ROOT, "ls-files", "-ci", "--exclude-standard"],
                                 capture_output=True, text=True, timeout=60)
        self.assertEqual((tracked.returncode, tracked.stdout), (0, ""))


if __name__ == "__main__":
    unittest.main()
