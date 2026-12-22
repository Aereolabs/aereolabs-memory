# Copyright (c) 2026 Aereo Labs Ltd
"""Several agents at once: processes running the real prompt hook at the same time
on one data folder, while another removes and pins notes. Every note the hook
reports as stored is in the store once, every other note was reported as not
saved, and no line of the store is broken.

Run from the repository root:  python -m unittest discover -s tests
To repeat a bigger run, set AEREOLABS_MEMORY_LOAD to "agents,notes", for example
AEREOLABS_MEMORY_LOAD=16,50; add ",0" (AEREOLABS_MEMORY_LOAD=16,50,0) to run the agents with no
process removing and pinning notes. The counts are printed at the end.
"""
import contextlib
import importlib.util
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from aereolabs_memory import cli, config, store_io  # noqa: E402

LOAD = [int(x) for x in (os.environ.get("AEREOLABS_MEMORY_LOAD") or "8,10").split(",")]


def unused_port():
    """A port nothing listens on, so recall falls back to keywords instead of
    reaching an embedding service that may be running on this machine."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return str(s.getsockname()[1])
AGENTS, NOTES = LOAD[:2]
VICTIMS = 40 if LOAD[2:] != [0] else 0

AGENT = r"""
import contextlib, io, json, os, sys
root, n = sys.argv[1], int(sys.argv[2])
sys.path.insert(0, os.path.join(root, "hooks"))
sys.path.insert(0, root)
import user_prompt_submit as hook
agent = os.environ["AEREOLABS_MEMORY_AGENT"]
said = {"stored": [], "not_saved": [], "other": []}
for i in range(n):
    fact = "%s keeps note %d about the build step for later" % (agent, i)
    sys.stdin = io.StringIO(json.dumps({"prompt": "remember that " + fact}))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        hook.run()
    if "[AMS] Stored:" in out.getvalue():
        said["stored"].append(fact)
    elif "[AMS] Not saved" in out.getvalue():
        said["not_saved"].append(fact)
    else:
        said["other"].append(fact)
print(json.dumps(said))
"""

REWRITER = r"""
import contextlib, io, json, sys
sys.path.insert(0, sys.argv[1])
from aereolabs_memory import cli
codes = []
for k, i in enumerate(json.loads(sys.argv[2])):
    with contextlib.redirect_stdout(io.StringIO()):
        if k % 2 == 0:
            codes.append(cli.main(["pin", i]))
        codes.append(cli.main(["remove", i]))
print(json.dumps(codes))
"""


class SeveralAgents(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        self.store = os.path.join(self.dir, config.STORE_FILE)

    def tearDown(self):
        self._tmp.cleanup()

    def test_agents_writing_at_once_lose_nothing_in_silence(self):
        victims = [store_io.append(store_io.new_entry("old note number %d to remove" % i,
                                                      tag="victim"), self.store)["id"]
                   for i in range(VICTIMS)]
        env = dict(os.environ, AEREOLABS_MEMORY_DIR=self.dir, AEREOLABS_MEMORY_EMBED_PORT=unused_port())
        env.pop("AEREOLABS_MEMORY_DISABLED", None)
        agents = [subprocess.Popen([sys.executable, "-c", AGENT, ROOT, str(NOTES)],
                                   env=dict(env, AEREOLABS_MEMORY_AGENT="agent%d" % a),
                                   stdout=subprocess.PIPE, text=True)
                  for a in range(AGENTS)]
        rewriters = [subprocess.Popen([sys.executable, "-c", REWRITER, ROOT, json.dumps(victims)],
                                      env=env, stdout=subprocess.PIPE, text=True)] if victims else []
        try:
            outs = [p.communicate(timeout=300)[0] for p in agents]
            codes = [c for r in rewriters for c in json.loads(r.communicate(timeout=300)[0])]
        finally:
            for p in agents + rewriters:
                if p.poll() is None:
                    p.kill()
                    p.wait()
        self.assertEqual([p.returncode for p in agents], [0] * AGENTS)

        said = [json.loads(o) for o in outs]
        stored = [f for s in said for f in s["stored"]]
        self.assertEqual([f for s in said for f in s["other"]], [])
        self.assertEqual(len(stored) + sum(len(s["not_saved"]) for s in said), AGENTS * NOTES)

        with open(self.store, "rb") as f:
            raw = [ln for ln in f.read().split(b"\n") if ln.strip()]
        entries = [json.loads(ln) for ln in raw]  # a broken line fails here
        hooked = [e for e in entries if e["tag"] == "user-explicit"]
        self.assertEqual(sorted(e["content"] for e in hooked), sorted(stored))
        for e in hooked:
            self.assertEqual(e["agent"], e["content"].split(" ", 1)[0])
        # a remove or pin that gives up exits with 1 and changes nothing; any other code is a crash
        self.assertEqual([c for c in codes if c not in (0, 1)], [])
        self.assertLessEqual(len([e for e in entries if e["tag"] == "victim"]), codes.count(1))
        sys.stderr.write("\n%d agents x %d notes: %d stored, %d not saved, %d lines; "
                         "%d removes or pins gave up\n"
                         % (AGENTS, NOTES, len(stored), AGENTS * NOTES - len(stored), len(raw),
                            codes.count(1)))


ONE_NOTE = r"""
import contextlib, io, json, os, sys, time
root, gate, n = sys.argv[1], sys.argv[2], sys.argv[3]
sys.path.insert(0, os.path.join(root, "hooks"))
sys.path.insert(0, root)
import user_prompt_submit as hook
open(os.path.join(gate, "ready-" + n), "w").close()
while not os.path.exists(os.path.join(gate, "go")):
    time.sleep(0.005)
fact = sys.argv[4] if len(sys.argv) > 4 else "agent %s keeps one note about the release checklist" % n
sys.stdin = io.StringIO(json.dumps({"prompt": "remember that " + fact}))
out = io.StringIO()
start = time.monotonic()
with contextlib.redirect_stdout(out):
    hook.run()
print(json.dumps({"fact": fact, "stored": "[AMS] Stored:" in out.getvalue(),
                  "seconds": time.monotonic() - start, "out": out.getvalue()}))
"""


def hooks_at_once(data, count, fact=None):
    """Runs the prompt hook in `count` processes on the data folder `data`, all
    released at the same moment, each storing its own note or all `fact`. Gives what
    each said, as ONE_NOTE prints it."""
    with tempfile.TemporaryDirectory() as gate:
        env = dict(os.environ, AEREOLABS_MEMORY_DIR=data, AEREOLABS_MEMORY_EMBED_PORT=unused_port())
        env.pop("AEREOLABS_MEMORY_DISABLED", None)
        procs = [subprocess.Popen([sys.executable, "-c", ONE_NOTE, ROOT, gate, str(n)]
                                  + ([fact] if fact else []),
                                  env=dict(env, AEREOLABS_MEMORY_AGENT="agent%d" % n),
                                  stdout=subprocess.PIPE, text=True)
                 for n in range(count)]
        try:
            deadline = time.monotonic() + 120
            while (len([f for f in os.listdir(gate) if f.startswith("ready-")]) < count
                   and time.monotonic() < deadline and all(p.poll() is None for p in procs)):
                time.sleep(0.05)
            open(os.path.join(gate, "go"), "w").close()
            return [json.loads(p.communicate(timeout=120)[0]) for p in procs]
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                    p.wait()


class ThirtyThreeAtOnce(unittest.TestCase):
    """33 processes each run the prompt hook once to store a note, all released at
    the same moment. Every note must be stored, each hook within the hook time
    limit of the settings in the README (10 s)."""
    COUNT, HOOK_LIMIT = 33, 10.0

    def test_every_note_is_stored_and_no_hook_runs_past_its_time_limit(self):
        with tempfile.TemporaryDirectory() as data:
            said = hooks_at_once(data, self.COUNT)
            entries = store_io.load(os.path.join(data, config.STORE_FILE))
            log = os.path.join(data, config.ERROR_LOG)
            errors = "(no errors.log)"
            if os.path.exists(log):
                with open(log, encoding="utf-8") as f:
                    errors = f.read()
        not_stored = [s for s in said if not s["stored"]]
        self.assertEqual([s["fact"] for s in not_stored], [], "%d CPUs; each hook that did not "
                         "store its note, with its seconds and its whole output:\n%s\nerrors.log:\n%s\n"
                         "seconds of every hook: %s"
                         % (os.cpu_count(), "\n".join("%.2f s %s" % (s["seconds"], s["out"])
                                                      for s in not_stored), errors,
                            " ".join("%.2f" % s["seconds"] for s in said)))
        self.assertEqual(sorted(e["content"] for e in entries), sorted(s["fact"] for s in said))
        slowest = max(s["seconds"] for s in said)
        self.assertLess(slowest, self.HOOK_LIMIT)
        sys.stderr.write("\n%d hooks at once: all stored, slowest %.2f s\n" % (self.COUNT, slowest))


class SameNoteFromHooksAtOnceOnALargeStore(unittest.TestCase):
    """8 processes run the prompt hook at the same moment with the same note, on a
    store of 10,000 notes: the note is stored once."""
    NOTES, COUNT = 10000, 8
    FACT = "the release checklist is signed off by two people"

    def test_the_same_note_is_stored_once(self):
        with tempfile.TemporaryDirectory() as data:
            store = os.path.join(data, config.STORE_FILE)
            with open(store, "w", encoding="utf-8") as f:
                for n in range(self.NOTES):
                    e = store_io.new_entry("older note %d about step %d of the plan" % (n, n % 97))
                    e["id"] = "1%012d" % n
                    f.write(json.dumps(e) + "\n")
            said = hooks_at_once(data, self.COUNT, self.FACT)
            entries = store_io.load(store)
        self.assertEqual(len(said), self.COUNT)
        self.assertEqual([e["content"] for e in entries].count(self.FACT), 1)
        self.assertEqual(len(entries), self.NOTES + 1)


_spec = importlib.util.spec_from_file_location(
    "user_prompt_submit", os.path.join(ROOT, "hooks", "user_prompt_submit.py"))
hook = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hook)


SLOW_RECALL = r"""
import os, sys, time
root = sys.argv[1]
sys.path.insert(0, os.path.join(root, "hooks"))
sys.path.insert(0, root)
import user_prompt_submit as hook
from aereolabs_memory import recall

def slow(*args, **kwargs):
    time.sleep(6)
    return [], "keyword"

recall.recall = slow
hook.RECALL_WITHIN = 0.5
sys.exit(hook.run(hook.STARTED))
"""


class SlowRecallInARealProcess(unittest.TestCase):
    """The hook as its own process, as Claude Code runs it: a recall still running
    at its time must not hold the process open until it ends."""

    def test_the_process_ends_without_waiting_for_a_dropped_recall(self):
        with tempfile.TemporaryDirectory() as data:
            env = dict(os.environ, AEREOLABS_MEMORY_DIR=data, AEREOLABS_MEMORY_EMBED_PORT=unused_port())
            env.pop("AEREOLABS_MEMORY_DISABLED", None)
            began = time.monotonic()
            done = subprocess.run([sys.executable, "-c", SLOW_RECALL, ROOT], env=env,
                                  input=json.dumps({"prompt": "remember that the staging "
                                                              "server restarts every night"}),
                                  capture_output=True, text=True, timeout=60)
            seconds = time.monotonic() - began
            entries = store_io.load(os.path.join(data, config.STORE_FILE))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Stored:", done.stdout)
        self.assertIn("No recall for this prompt", done.stdout)
        self.assertEqual(len(entries), 1)
        self.assertLess(seconds, 4.0, "the process waited for the recall")


def refused(times, real):
    """Raises "Permission denied" the first `times` calls, as Windows does for a
    moment while a remove or pin swaps the new store in, then calls `real`."""
    calls = []

    def call(*args, **kwargs):
        calls.append(args)
        if len(calls) <= times:
            raise PermissionError(13, "Permission denied", args[0])
        return real(*args, **kwargs)
    return call


class BriefRefusals(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        self.store = os.path.join(self.dir, config.STORE_FILE)
        self._env = mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_DIR": self.dir,
                                                "AEREOLABS_MEMORY_EMBED_PORT": unused_port()})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def _run(self, prompt):
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"prompt": prompt}))), \
                contextlib.redirect_stdout(out):
            self.assertEqual(hook.run(), 0)
        return json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"]

    def test_a_store_read_refused_for_a_moment_is_tried_again(self):
        store_io.append(store_io.new_entry("the build runs on Fridays"), self.store)
        with mock.patch.object(store_io, "open", create=True, side_effect=refused(3, open)):
            self.assertEqual([e["content"] for e in store_io.load(self.store)],
                             ["the build runs on Fridays"])

    def test_the_hook_says_not_saved_when_the_store_cannot_be_read(self):
        with mock.patch("aereolabs_memory.recall.recall", return_value=([], "keyword")), \
                mock.patch.object(hook.store_io, "_open_store",
                                  side_effect=PermissionError(13, "Permission denied")):
            said = self._run("remember that the build runs on Fridays")
        self.assertIn("Not saved, try again", said)
        self.assertNotIn("Stored:", said)

    def test_the_hook_says_stored_when_recall_fails_after_the_write(self):
        with mock.patch("aereolabs_memory.recall.recall",
                               side_effect=PermissionError(13, "Permission denied")):
            said = self._run("remember that the build runs on Fridays")
        self.assertIn("Stored:", said)
        self.assertEqual([e["content"] for e in store_io.load(self.store)],
                         ["the build runs on Fridays"])

    def test_a_remove_that_cannot_swap_the_store_in_says_busy_and_changes_nothing(self):
        kept = store_io.append(store_io.new_entry("the build runs on Fridays"), self.store)
        with mock.patch.object(store_io.os, "replace",
                               side_effect=PermissionError(5, "Access is denied")):
            with self.assertRaises(store_io.StoreBusy):
                store_io.update(lambda es: [], self.store)
        self.assertEqual([e["id"] for e in store_io.load(self.store)], [kept["id"]])
        self.assertEqual(sorted(os.listdir(self.dir)), sorted(
            n for n in os.listdir(self.dir) if ".tmp." not in n))


    def test_a_store_another_program_has_open_is_not_blamed_on_the_lock(self):
        store_io.append(store_io.new_entry("the build runs on Fridays"), self.store)
        with mock.patch.object(store_io.os, "replace",
                               side_effect=PermissionError(5, "Access is denied")):
            with self.assertRaises(store_io.StoreBusy) as swap:
                store_io.update(lambda es: [], self.store)
        with mock.patch.object(store_io, "_open_store",
                               side_effect=PermissionError(13, "Permission denied")):
            with self.assertRaises(store_io.StoreBusy) as add:
                store_io.append(store_io.new_entry("the deploy runs on Mondays"), self.store)
        for busy in (swap.exception, add.exception):
            self.assertIn("nothing was written", str(busy))
            self.assertIn("Another program has %s open" % self.store, str(busy))
            self.assertNotIn("holds the lock", str(busy))


class SameNoteAtOnce(unittest.TestCase):
    """Another agent stores the same note between this one's duplicate check and its
    write. The check is made under the store lock, so the note is stored once."""
    NOTE = "the build runs on Fridays"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = os.path.join(self._tmp.name, config.STORE_FILE)
        self._env = mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_DIR": self._tmp.name,
                                                "AEREOLABS_MEMORY_EMBED_PORT": unused_port()})
        self._env.start()
        real_lock, done = store_io.store_lock, []

        @contextlib.contextmanager
        def the_other_agent_writes_first(path, timeout=None):
            if not done:
                done.append(path)
                store_io.append(store_io.new_entry(self.NOTE, source="other agent"), self.store)
            with real_lock(path, timeout) as have:
                yield have

        self._lock = mock.patch.object(store_io, "store_lock", the_other_agent_writes_first)
        self._lock.start()

    def tearDown(self):
        self._lock.stop()
        self._env.stop()
        self._tmp.cleanup()

    def _stored(self):
        return [e["content"] for e in store_io.load(self.store)]

    def test_the_hook_stores_a_note_another_agent_just_stored_once(self):
        out = io.StringIO()
        with mock.patch("aereolabs_memory.recall.recall", return_value=([], "keyword")), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps(
                    {"prompt": "remember that " + self.NOTE}))), \
                contextlib.redirect_stdout(out):
            self.assertEqual(hook.run(), 0)
        self.assertEqual(self._stored(), [self.NOTE])
        self.assertIn("Already remembered", out.getvalue())

    def test_cli_add_stores_a_note_another_agent_just_stored_once(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["add", self.NOTE]), 0)
        self.assertEqual(self._stored(), [self.NOTE])
        self.assertIn("already stored (skipped)", out.getvalue())


if __name__ == "__main__":
    unittest.main()
