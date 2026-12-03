"""tilth run: Codex kept going across crossings (tilth/run.py). A fake codex stands in."""
import suite_config                                         # noqa: F401  first: the suites' own config
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tilth import run
from tilth.loam import rotate as lr

OLD, NEW = "01a00000-0000-7000-8000-000000000001", "01a00000-0000-7000-8000-000000000002"


class Args(unittest.TestCase):
    def test_options_survive_a_reopening_and_the_first_prompt_does_not(self):
        self.assertEqual(run.kept(["-m", "x", "fix the bug", "-c", "a=b", "--search", "--model=y"]),
                         ["-m", "x", "-c", "a=b", "--search", "--model=y", "-C", os.getcwd()])
        self.assertEqual(run.kept(["resume", "--last", "-s", "workspace-write"]), ["-s", "workspace-write", "-C", os.getcwd()])
        self.assertEqual(run.kept(["--cd", "/srv/x", "go"]), ["--cd", "/srv/x"])        # the folder it was started in
        self.assertEqual(run.kept(["--yolo", "-mgpt-x", "-C", "/srv"]), ["--yolo", "-mgpt-x", "-C", "/srv"])


class Alive(unittest.TestCase):
    def test_only_a_living_keeper_counts(self):
        for v, want in ((str(os.getpid()), True), ("", False), ("nonsense", False), ("999999999", False)):
            with mock.patch.dict(os.environ, {run.ENV: v}):
                self.assertIs(run.alive(), want, v)


class NoLoop(unittest.TestCase):
    """A crossing that cannot help must never be asked for: each one costs a real call."""
    def why(self, rows, estimate=20_000, window=100_000):
        with mock.patch.object(lr, "rotations", lambda: rows):
            return run.no_room(NEW, window, {"estimate": estimate})

    def row(self, ago, new=NEW):
        return {"stage": "switched", "new": new, "t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago))}

    def test_it_must_free_room(self):
        self.assertIsNone(self.why([]))
        self.assertIn("would carry", self.why([], estimate=90_000))

    def test_a_window_a_crossing_just_opened_is_left_to_codex(self):
        self.assertIn("opened by a crossing", self.why([self.row(11)]))
        self.assertIsNone(self.why([self.row(run.MIN_GAP + 60)]))
        self.assertIsNone(self.why([self.row(11, new=OLD)]))


class Keeper(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.log = self.d / "calls"
        fake = self.d / "codex"
        fake.write_text(f"#!/bin/sh\necho \"$@\" >> {self.log}\ncase \"$1\" in resume) exit 0;; esac\nexec sleep 30\n")
        fake.chmod(0o755)
        self.k = run.Keeper(str(fake))
        for n, v in (("STATE", self.d), ("REQUESTS", self.d / "requests")):
            p = mock.patch.object(lr, n, v)
            p.start()
            self.addCleanup(p.stop)

    def cross(self, said, past=False):
        done = subprocess.CompletedProcess([], 0, said, "")
        real = subprocess.run
        req = {"id": "abc", "t": "now", "thread": OLD, **({"past_trigger": True} if past else {})}
        fake = lambda cmd, **kw: done if "approve" in cmd else real(cmd, **kw)
        with mock.patch.object(run.subprocess, "run", fake):
            self.k.cross(lr, self.k.child, req)

    def test_a_crossing_reopens_codex_on_the_new_thread(self):
        def watch():
            while not self.k.child or not self.log.exists():
                time.sleep(0.05)
            self.cross(f"Approving plan\nRotated. Your line is now thread {NEW} (42k measured)", past=True)
        with mock.patch.object(self.k, "watch", watch), mock.patch.object(run, "reset_terminal", lambda s: None), \
                mock.patch.object(run.signal, "signal", lambda *a: None):
            self.assertEqual(self.k.run(["-m", "x", "first prompt"]), 0)
        first, second = self.log.read_text().splitlines()
        self.assertIn("first prompt", first)
        self.assertTrue(second.startswith("resume "))
        self.assertIn("--add-dir", second)
        self.assertIn(f"-m x -C {os.getcwd()} {NEW} {run.CARRY_ON_CUT}", second)
        self.assertNotIn("first prompt", second)

    def test_a_failed_crossing_lets_codex_compact_and_starts_the_agent_again(self):
        self.k.child = subprocess.Popen(["sleep", "30"])
        self.cross("Not switched: no luck", past=True)
        self.assertTrue(run.failed(OLD))
        self.assertEqual(self.k.swap_to, OLD)                   # the same thread, with the message in it
        self.assertIn("Carry on", self.k.words)
        self.assertIsNotNone(self.k.child.poll())

    def test_a_full_window_is_declined_only_once(self):
        self.k.child = subprocess.Popen(["sleep", "30"])
        self.cross("Not fired: a crossing would carry ~31k of 31k. Nothing moved.", past=True)
        self.assertTrue(run.failed(OLD))                        # so the next full window is Codex's to compact
        self.assertEqual(self.k.swap_to, OLD)

    def test_an_agent_that_is_working_again_is_left_alone(self):
        self.k.child = subprocess.Popen(["sleep", "30"]); self.addCleanup(self.k.child.kill)
        f = self.d / "sessions" / f"rollout-x-{OLD}.jsonl"; f.parent.mkdir()
        f.write_text("")
        with mock.patch.object(lr, "CODEX_HOME", self.d), mock.patch.object(lr, "turn_open", lambda p: True):
            self.cross("Not switched: no luck", past=True)
        self.assertIsNone(self.k.swap_to)
        self.assertIsNone(self.k.child.poll())

    def test_a_queued_message_is_not_a_failure(self):
        self.cross("Not fired: 1 message(s) are queued for this thread. Let them arrive, then rotate.")
        self.assertFalse(run.failed(OLD))

    def test_two_windows_never_answer_for_each_other(self):
        lr.REQUESTS.mkdir()
        for th in (OLD, NEW):
            lr.request_file(th).write_text(json.dumps({"thread": th, "id": "p" + th[-1]}))
        self.assertEqual(lr.pending_request(OLD)["id"], "p1")
        self.assertIn("that request is gone", lr.approve(None, "x", (OLD, "p2")))
        self.assertTrue(lr.request_file(NEW).exists())

    def test_closing_codex_leaves_what_it_started_alone(self):
        other = self.d / "pid"
        fake = self.d / "launcher"
        fake.write_text(f"#!/bin/sh\nsetsid sleep 30 & echo $! > {other}\ntrap 'exit 0' TERM\nwhile :; do sleep 0.1; done\n")
        fake.chmod(0o755)
        child = subprocess.Popen([str(fake)])
        while not other.exists() or not other.read_text().strip():
            time.sleep(0.05)
        self.k.close(child)
        pid = int(other.read_text())
        os.kill(pid, 0)                                         # still running
        os.kill(pid, 15)


if __name__ == "__main__":
    unittest.main()
