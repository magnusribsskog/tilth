"""tilth run: Codex kept going across crossings (tilth/run.py). A fake codex stands in."""
import suite_config                                         # noqa: F401  first: the suites' own config
import contextlib
import io
import itertools
import json
import os
import signal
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
                         ["-m", "x", "-c", "a=b", "--search", "--model=y"])
        self.assertEqual(run.kept(["resume", "--last", "-s", "workspace-write"]), ["-s", "workspace-write"])
        self.assertEqual(run.kept(["--cd", "/srv/x", "go"]), ["--cd", "/srv/x"])        # the folder it was started in
        self.assertEqual(run.kept(["--yolo", "-mgpt-x", "-C", "/srv"]), ["--yolo", "-mgpt-x", "-C", "/srv"])
        self.assertEqual(run.kept(["-C/srv", "-i", "a.png", "b.png", "--approve-for-me"]), ["-C/srv", "--approve-for-me"])

    def test_a_prompt_is_never_an_option(self):
        for args in (["--", "--yolo"], ["--", "-s", "danger-full-access"], ["--", "-C/srv"], ["go", "--", "--yolo"]):
            self.assertEqual(run.kept(args), [], args)
            self.assertEqual(run.values(args, "--sandbox"), [])
        self.assertEqual(run.kept(["-m", "--yolo"]), ["-m", "--yolo"])                # a value, not an option
        self.assertFalse(run.values(["-m", "--yolo"], "--dangerously-bypass-approvals-and-sandbox"))

    def test_every_launch_says_which_folder(self):
        here = ["-C", os.getcwd()]
        for args in ([], ["resume", OLD], ["resume", "--last"], ["--", "-C/srv"]):
            self.assertEqual(run.placed(args), here + args)
            self.assertEqual(run.kept(run.placed(args)), here)                      # and the reopening says the same
        for args in (["-C/srv", "resume", OLD], ["resume", OLD, "--cd=/srv"]):
            self.assertEqual(run.placed(args), args)

    def test_the_thread_is_the_one_resume_names(self):
        for args, want in ((["resume", OLD], OLD), (["-m", "x", "resume", "-C/srv", OLD, "go on"], OLD), (["resume", "--", OLD], OLD),
                           (["resume", "--last", OLD], None), (["resume", "a name", OLD], None), (["look at", OLD], None),
                           (["--", "resume", OLD], None), (["fork", OLD], None), (["resume", "-m", OLD], None)):
            self.assertEqual(run.resumed(args), want, args)

    def test_an_option_that_could_not_be_kept_is_refused_at_the_start(self):
        for args in (["--worktree"], ["--remote", "ws://x"], ["--yolo=1"], ["-m"], ["-x"]):
            with self.assertRaises(ValueError, msg=args):
                run.parse(args)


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
        for n, v in (("STATE", self.d), ("BASE", self.d), ("OWN", False), ("NOTES_DIR", self.d / "notes"), ("REQUESTS", self.d / "requests")):
            p = mock.patch.object(lr, n, v)
            p.start()
            self.addCleanup(p.stop)

    def cross(self, said, past=False, alone=True):
        req = {"id": "abc", "t": "now", "thread": OLD, **({"past_trigger": True} if past else {})}
        real = run.elsewhere
        with mock.patch.object(self.k, "approve", lambda *a: said), \
                mock.patch.object(run, "elsewhere", (lambda *a: None) if alone else real):
            self.k.cross(lr, self.k.child, req)

    def test_a_crossing_reopens_codex_on_the_new_thread(self):
        def watch():
            while not self.k.child or not self.log.exists():
                time.sleep(0.05)
            self.cross(f"Approving plan\nRotated. Your line is now thread {NEW} (42k measured)", past=True)
        with mock.patch.object(self.k, "watch", watch), mock.patch.object(run, "reset_terminal", lambda *a, **k: None), \
                mock.patch.object(run.signal, "signal", lambda *a: None):
            self.assertEqual(self.k.run(run.placed(["-m", "x", "first prompt"])), 0)
        first, second = self.log.read_text().splitlines()
        self.assertIn("first prompt", first)
        self.assertTrue(second.startswith("resume "))
        self.assertIn("--add-dir", second)
        self.assertIn(f"-C {os.getcwd()} -m x {NEW} {run.CARRY_ON_CUT}", second)
        self.assertNotIn("first prompt", second)

    def reopened(self, rc, old_rc=0, rollout=(), undone=(True, "back")):
        """A crossing to NEW, where the reopened Codex exits with rc, after the turns in rollout; the old thread, if reopened, with old_rc."""
        f = self.d / "home/sessions" / f"rollout-x-{NEW}.jsonl"
        f.parent.mkdir(parents=True, exist_ok=True)
        if rollout is not None:
            f.write_text("".join(json.dumps({"type": "event_msg", "payload": p}) + "\n" for p in rollout))
        fake = self.d / "codex"
        fake.write_text(f'#!/bin/sh\necho "$@" >> {self.log}\ncase "$*" in\n *{NEW}*) exit {rc};;\n *{OLD}*) exit {old_rc};;\nesac\nexec sleep 30\n')
        def watch():
            while not self.k.child or not self.log.exists():
                time.sleep(0.05)
            self.cross(f"Rotated. Your line is now thread {NEW}")
        with mock.patch.object(self.k, "watch", watch), mock.patch.object(run, "reset_terminal", lambda *a, **k: None), \
                mock.patch.object(run.signal, "signal", lambda *a: None), \
                mock.patch.object(lr, "CODEX_HOME", self.d / "home"), contextlib.redirect_stderr(io.StringIO()) as self.err, \
                mock.patch.object(lr, "undo", mock.Mock(side_effect=[undone] if isinstance(undone, tuple) else undone)) as un:
            code = self.k.run([])
        return code, self.log.read_text().splitlines(), un

    def test_a_new_window_that_will_not_open_sends_you_back_to_the_old_one(self):
        code, calls, un = self.reopened(7)
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 3)                         # the first launch, the new window, the old one
        self.assertIn(NEW, calls[1])
        self.assertIn(OLD, calls[2])
        self.assertIn("could not open it (exit 7)", calls[2])
        un.assert_called_once_with(expect=(OLD, NEW))
        self.assertTrue(run.failed(OLD))                        # or it would cross again at once

    def test_a_window_that_has_worked_is_never_taken_back(self):
        code, calls, un = self.reopened(7, rollout=[{"type": "task_started"}, {"type": "task_complete"}])
        self.assertEqual((code, len(calls)), (7, 2))
        un.assert_not_called()
        self.assertEqual(self.err.getvalue(), "")

    def test_a_refused_window_is_explained_and_the_old_one_offered(self):
        error = {"message": '{"error":{"type":"invalid_request_error","code":"invalid_encrypted_content"}}', "codex_error_info": "other"}
        code, calls, un = self.reopened(0, rollout=[{"type": "task_started"}, {"type": "task_complete", "error": error}])
        self.assertEqual((code, len(calls)), (0, 2))            # Codex stayed open, and the person closed it
        un.assert_not_called()
        self.assertIn("invalid_encrypted_content", self.err.getvalue())
        self.assertIn(f"codex resume {OLD}", self.err.getvalue())

    def test_if_the_old_window_cannot_be_made_current_nothing_is_reopened(self):
        for undone in ((False, "Not undone: another crossing came after"), OSError("lock")):
            with self.subTest(undone=undone):
                self.log.unlink(missing_ok=True)
                self.k.swap_to = self.k.came_from = self.k.child = None
                code, calls, un = self.reopened(7, undone=undone)
                self.assertEqual((code, len(calls)), (7, 2))
                self.assertFalse(run.failed(OLD))
                self.assertIn(f"codex resume {OLD}", self.err.getvalue())

    def test_a_missing_session_file_proves_nothing(self):
        code, calls, un = self.reopened(7, rollout=None)
        self.assertEqual((code, len(calls)), (7, 2))
        un.assert_not_called()
        self.assertIn(f"codex resume {OLD}", self.err.getvalue())

    def test_a_usage_limit_is_not_a_refused_window(self):
        code, calls, un = self.reopened(0, rollout=[{"type": "task_started"}, {"type": "task_complete", "error": {"message": "usage limit"}}])
        self.assertEqual(self.err.getvalue(), "")

    def test_once_the_pointer_is_written_it_is_undone_whatever_the_log_says(self):
        (self.d / "line").write_text(NEW + "\n")
        with mock.patch.object(lr, "LINE", self.d / "line"), mock.patch.object(lr, "locked", lambda m: open(self.d / "lock", "w")), \
                mock.patch.object(lr, "rotations", lambda: [{"stage": "switched", "old": OLD, "new": NEW}]), \
                mock.patch.object(lr, "log", mock.Mock(side_effect=OSError("disk full"))), \
                mock.patch.object(lr, "ROTATING", self.d / "rotating"):
            done, said = lr.undo(expect=(OLD, NEW))
        self.assertTrue(done)
        self.assertIn("disk full", said)
        self.assertEqual((self.d / "line").read_text().strip(), OLD)

    def test_another_crossing_is_never_undone(self):
        (self.d / "line").write_text("01a00000-0000-7000-8000-000000000009\n")
        with mock.patch.object(lr, "LINE", self.d / "line"), mock.patch.object(lr, "locked", lambda m: open(self.d / "lock", "w")), \
                mock.patch.object(lr, "rotations", lambda: [{"stage": "switched", "old": OLD, "new": NEW}]):
            done, said = lr.undo(expect=(OLD, NEW))
            self.assertFalse(done)
            self.assertIn("Not undone", said)
        self.assertIn("000000000009", (self.d / "line").read_text())

    def test_if_the_old_window_fails_too_it_stops(self):
        code, calls, _ = self.reopened(7, old_rc=9)
        self.assertEqual((code, len(calls)), (9, 3))

    def test_closing_the_new_window_is_not_a_failure(self):
        for rc in (0, 130, 143):
            with self.subTest(rc=rc):
                self.log.unlink(missing_ok=True)
                self.k.swap_to = self.k.came_from = self.k.child = None
                code, calls, un = self.reopened(rc)
                self.assertEqual((code, len(calls)), (rc, 2))
                un.assert_not_called()

    def closing(self, says, line=None):
        """A crossing that had Codex closed, and then said this; the pointer is at `line` afterwards."""
        self.k.child = subprocess.Popen(["sleep", "30"])
        (self.d / "LINE").write_text(OLD)
        def approve(*a):
            self.k.closing = True
            self.k.close(self.k.child)
            if line:
                (self.d / "LINE").write_text(line)
            if isinstance(says, Exception):
                raise says
            return says
        with mock.patch.object(self.k, "approve", approve), mock.patch.object(lr, "LINE", self.d / "LINE"):
            try:
                self.k.cross(lr, self.k.child, {"id": "abc", "t": "now", "thread": OLD})
            except OSError:
                pass
        self.assertFalse(self.k.closing)
        return self.k.swap_to, self.k.words

    def test_a_closed_window_is_always_opened_again(self):
        self.assertEqual(self.closing(f"Not switched: {lr.BUSY}. Your line is unchanged"), (OLD, run.STAYED))
        self.assertFalse(run.failed(OLD))                       # a message is no failure
        self.k.swap_to = None
        self.assertEqual(self.closing(OSError("gone"))[0], OLD)
        self.k.swap_to = None
        self.assertEqual(self.closing("no luck")[0], OLD)

    def test_a_switch_that_could_not_say_so_still_counts(self):
        self.assertEqual(self.closing("", line=NEW)[0], NEW)

    def test_codex_is_closed_only_when_nobody_types_and_no_turn_runs(self):
        f = self.d / "r.jsonl"
        f.write_text("")
        def clear(idle=(99,), turn=False, cmd=("sleep", "30")):
            self.k.closing = False
            self.k.child = subprocess.Popen(cmd); self.addCleanup(self.k.child.kill)
            time.sleep(0.1)                                     # a trap is set
            with mock.patch.object(lr, "rollout_of", lambda t: (f, (0, 0))), mock.patch.object(run.time, "sleep", lambda s: None), \
                    mock.patch.object(run, "PATIENCE", 0.3), \
                    mock.patch.object(lr, "turn_open", lambda p: turn), mock.patch.object(run, "idle", mock.Mock(side_effect=idle)):
                return self.k.clear(lr, self.k.child, OLD), self.k.closing
        self.assertEqual(clear([1, 2, 3, 99]), (None, True))    # waits for the typing to stop
        self.assertIsNotNone(self.k.child.poll())
        self.assertEqual(clear(turn=True), (lr.BUSY, False))
        self.assertIsNone(self.k.child.poll())
        why, closed = clear(cmd=("sh", "-c", "trap '' TERM; while :; do sleep 0.1; done"))             # had to be killed
        self.assertIn("did not close by itself", why)
        self.assertTrue(closed)                                 # so the old one is opened again

    def test_nobody_writes_the_session_at_the_switch(self):
        import fcntl
        from tilth.loam import crossing
        d = self.d / "thread-writer-locks"
        d.mkdir()
        lock = d / f"{OLD}.lock"
        def writer():                                           # another process, as far as flock is concerned
            f = lock.open("a+b")
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        def told(between=lambda f: f.close()):
            f, w = writer(), crossing.Writers(lr, OLD)
            self.assertIsNone(w.find())
            with mock.patch.object(crossing.time, "monotonic", mock.Mock(side_effect=itertools.count(0, 6))):     # no real waiting
                between(f)
                return w, w.stop(), f
        with mock.patch.object(lr, "CODEX_HOME", self.d):
            self.assertIn("can't be told", crossing.Writers(lr, OLD).find())                      # no lock at all
            lock.touch()
            w = crossing.Writers(lr, OLD)
            self.assertIn("no Codex", w.find())                                                   # nobody holds it
            w.release()
            w, why, _ = told()
            self.assertIsNone(why)
            with (d / ".coordination.lock").open("a+b") as c, self.assertRaises(BlockingIOError):  # nobody can begin now
                fcntl.flock(c, fcntl.LOCK_SH | fcntl.LOCK_NB)
            w.release()
            with (d / ".coordination.lock").open("a+b") as c:
                fcntl.flock(c, fcntl.LOCK_SH | fcntl.LOCK_NB)
            w, why, f = told(lambda f: lock.unlink())                                             # the name is gone, the writer isn't
            self.assertIn("still writes", why)
            w.release(); f.close()
            def replaced(f):                                                                      # the old one ended, another began
                f.close(); lock.unlink(); self.other = writer()
            lock.touch()
            w, why, _ = told(replaced)
            self.assertIn("still writes", why)
            w.release(); self.other.close()

    def test_the_crossing_asks_before_it_switches(self):
        fake = self.d / "python"
        fake.write_text(f"#!/bin/sh\necho before\necho '{run.READY}'\nread said\necho \"told: $said\"\n")
        fake.chmod(0o755)
        for answer, want in ((None, "closed"), (lr.BUSY, lr.BUSY)):
            with mock.patch.object(run.sys, "executable", str(fake)), mock.patch.object(self.k, "clear", lambda *a: answer):
                self.assertEqual(self.k.approve(lr, None, {"thread": OLD, "id": "abc"}), f"before\ntold: {want}")

    def test_what_came_in_after_the_copy_stops_the_switch(self):
        from tilth.loam import crossing
        f, copy = self.d / f"rollout-x-{OLD}.jsonl", self.d / "copy"
        row = lambda t, **p: json.dumps({"type": t, "payload": p}) + "\n"
        first = row("response_item", type="message", role="user")
        copy.write_text(first)
        with mock.patch.object(lr, "CODEX_HOME", self.d):
            for more, want in (("", None), (row("event_msg", type="token_count"), None), (first, lr.BUSY),
                               (row("event_msg", type="task_started"), lr.BUSY), ('{"type": "resp', lr.BUSY),
                               (row("event_msg", type="token_count").strip(), lr.BUSY)):
                f.write_text(first + more)
                self.assertEqual(crossing.late(lr, f, copy, None), want, more)
            self.assertIn("replaced", crossing.late(lr, f, copy, (0, 0)))
            for changed in ("", first[:20], first.replace("user", "tool") + first):
                f.write_text(changed)
                self.assertIn("no longer begins", crossing.late(lr, f, copy, None))

    def session(self, thread, source="user"):
        f = self.d / f"sessions/rollout-x-{thread}.jsonl"
        f.parent.mkdir(exist_ok=True)
        f.write_text(json.dumps({"type": "session_meta", "payload": {"id": thread, "thread_source": source}}) + "\n")
        return f

    def test_codex_stays_open_while_another_session_in_it_may_be_in_use(self):
        def asked(open_turn=None):
            with mock.patch.object(lr, "CODEX_HOME", self.d), mock.patch.object(run, "threads_of", lambda p: {OLD, NEW}), \
                    mock.patch.object(lr, "turn_open", lambda p: p == open_turn):
                return run.elsewhere(lr, 1, OLD)
        self.session(OLD)
        self.assertIn("another session", asked())               # its first turn: nothing on disk yet
        other = self.session(NEW)
        os.utime(other, (100, 100))                             # idle for long, and it may still be on the screen
        self.assertIn(f"tilth run resume {OLD}", asked())
        other = self.session(NEW, "subagent")
        self.assertIsNone(asked())
        self.assertEqual(asked(other), lr.BUSY)                 # a subagent at work
        self.session(OLD).unlink()
        self.assertIn("can't be found", asked())

    def test_a_failed_crossing_does_not_close_another_session(self):
        self.k.child = subprocess.Popen(["sleep", "30"]); self.addCleanup(self.k.child.kill)
        with mock.patch.object(lr, "CODEX_HOME", self.d):       # the session file can't be found either
            self.cross("Not switched: no luck", past=True, alone=False)
        self.assertIsNone(self.k.swap_to)
        self.assertIsNone(self.k.child.poll())
        self.assertTrue(run.failed(OLD))                        # so Codex compacts it when it is full
        with run._failed_file().open("a") as f:
            f.write(NEW + "\n")
        run.try_again(OLD)                                      # until it is started again
        self.assertEqual((run.failed(OLD), run.failed(NEW)), (False, True))

    def test_a_message_left_in_the_old_windows_queue_is_reported(self):
        with mock.patch.object(lr, "queued", lambda t: t == OLD):
            self.assertTrue(run.waiting(OLD))
            self.assertFalse(run.waiting(NEW))
        with mock.patch.object(lr, "queued", mock.Mock(side_effect=OSError)):
            self.assertFalse(run.waiting(OLD))

    def test_a_terminal_that_cant_be_read_may_be_in_use(self):
        with mock.patch.object(run.sys, "stdin", mock.Mock(isatty=lambda: True, fileno=lambda: 0)), \
                mock.patch.object(run.os, "ttyname", mock.Mock(side_effect=OSError)):
            self.assertEqual(run.idle(), 0)

    def test_what_is_on_the_screen_stays(self):
        out = io.StringIO()
        with mock.patch.object(out, "isatty", lambda: True), contextlib.redirect_stdout(out):
            run.reset_terminal(None, flush=False)
        self.assertNotRegex(out.getvalue(), r"\x1b\[[23]J")

    def test_ctrl_c_is_codexs_and_stops_no_crossing(self):
        self.k.codex = str(self.d / "codex")
        (self.d / "codex").write_text(f"#!/bin/sh\ngrep SigIgn /proc/self/status > {self.d}/ignored\n")
        with mock.patch.object(self.k, "watch", lambda: None), mock.patch.object(run, "reset_terminal", lambda *a, **k: None):
            old = signal.getsignal(signal.SIGINT)
            try:
                self.k.run([])
            finally:
                signal.signal(signal.SIGINT, old)
                for s in (signal.SIGTERM, signal.SIGHUP):
                    signal.signal(s, signal.SIG_DFL)
        self.assertFalse(int((self.d / "ignored").read_text().split()[1], 16) & 1 << signal.SIGINT - 1)
        with mock.patch.object(run.subprocess, "Popen", side_effect=OSError) as p, self.assertRaises(OSError):
            self.k.approve(lr, None, {"thread": OLD, "id": "abc"})
        self.assertTrue(p.call_args[1]["start_new_session"])

    def test_it_says_how_to_go_on(self):
        self.k.folder = self.d / "lines/one"
        self.k.folder.mkdir(parents=True)
        (self.d / "codex").write_text("#!/bin/sh\n")
        def ended():
            with mock.patch.object(self.k, "watch", lambda: None), mock.patch.object(run.signal, "signal", lambda *a: None), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.k.run([])
            return out.getvalue()
        self.assertEqual(ended(), "")                           # closed before the first message: there is nothing to go on with
        (self.k.folder / "threads").write_text(f"{OLD}\n")
        self.assertIn(f"tilth run resume {OLD}", ended())
        self.k.thread = NEW                                     # after a crossing
        self.assertIn(f"tilth run resume {NEW}", ended())

    def test_the_agent_never_gets_all_of_tilths_folder(self):
        self.assertEqual(self.k.grants(), [self.d / "notes", self.d / "requests"])
        with mock.patch.object(run.line, "shared", lambda: True), mock.patch.object(run, "alive", lambda: False), \
                mock.patch.object(run.shutil, "which", lambda n: "/bin/true"), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(run.main([]), 1)
        self.assertIn("shared", err.getvalue())

    def test_a_session_it_cannot_know_is_refused(self):
        with mock.patch.object(run, "alive", lambda: False), mock.patch.object(run.shutil, "which", lambda n: "/bin/true"), \
                mock.patch.object(run.line, "shared", lambda: False), contextlib.redirect_stderr(io.StringIO()) as err:
            for args in (["resume"], ["resume", "--last"], ["resume", "a name"], ["fork", OLD]):
                self.assertEqual(run.main(args), 2, args)
        self.assertIn("tilth run resume <session id>", err.getvalue())

    def test_a_full_window_is_not_declined_for_ever_because_someone_types(self):
        self.k.child = subprocess.Popen(["sleep", "30"]); self.addCleanup(self.k.child.kill)
        self.cross(f"Not switched: {lr.BUSY}.", past=True)
        self.assertFalse(run.failed(OLD))
        self.cross(f"Not switched: {lr.BUSY}.", past=True)
        self.assertTrue(run.failed(OLD))                        # then Codex compacts it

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
            lr.request_file(th).write_text(json.dumps({"thread": th, "id": "abcde" + th[-1]}))
        self.assertEqual(lr.pending_request(OLD)["id"], "abcde1")
        self.assertIn("that request is gone", lr.approve(None, "x", (OLD, "abcde2")))
        self.assertTrue(lr.request_file(NEW).exists())

    def test_it_watches_its_own_thread_and_not_the_newest_on_the_line(self):
        self.k.folder = self.d / "lines/one"
        self.k.folder.mkdir(parents=True)
        (self.k.folder / "threads").write_text(f"{OLD}\n{NEW}\n")
        with mock.patch.object(run.line, "shared", lambda: False):
            self.k.thread = OLD                                 # resumed on it, or back on it after an undo
            self.assertEqual(self.k.threads(None), [OLD])
            self.k.thread = None                                # a new line: the first, which Codex named
            self.assertEqual(self.k.threads(None), [OLD])

    def test_one_tilth_run_at_a_time_on_a_line(self):
        code = ("import sys\nfrom pathlib import Path\nfrom tilth import run\nprint(run.lease(Path(sys.argv[1])))")
        env = {**os.environ, "PYTHONPATH": str(Path(run.__file__).parents[1])}
        self.assertTrue(run.lease(self.d / "line"))
        second = lambda: subprocess.run([sys.executable, "-c", code, str(self.d / "line")], env=env, capture_output=True, text=True).stdout.strip()
        self.assertEqual(second(), "False")
        os.close(run._lease)
        self.assertEqual(second(), "True")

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
