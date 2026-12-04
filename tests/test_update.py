"""tilth update: what it does with the checks' answers. No network and no Codex: both are replaced."""
import suite_config                                         # noqa: F401  first: the suites' own config
import contextlib
import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tilth import update
from tilth.loam import rotate as lr

LUNA, BOX = "gpt-6-luna answers in it", "its sandbox holds"


class Update(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.journal, self.version, self.put = self.d / "codex-update.json", "0.1.0", []
        self.root = self.d / "npm/lib/node_modules/@openai/codex"
        self.root.mkdir(parents=True)
        self.inst = {"path": "/x/codex", "real": "/x/codex", "channel": "npm", "npm": "/x/npm", "root": str(self.root), "owner": 0}

    def run_(self, before=(), after=(), args=("0.2.0",), installs=True, busy=(), unknown=None, interrupt=False):
        """Codex 0.1.0 updated to 0.2.0, where the checks fail as given. Returns (exit code, output)."""
        answers, busy = [(set(before), {}), (set(after), dict(unknown or {}))], list(busy)

        def checks(offline=False):
            if interrupt and self.version == "0.2.0":
                raise KeyboardInterrupt
            return answers.pop(0)

        def put(inst, v):
            self.put.append(v)
            if v == "0.2.0" and not installs:
                return False, "no such version"
            self.version = v
            return True, ""
        inst = lambda: {**self.inst, "version": self.version}
        out = io.StringIO()
        with mock.patch.object(update.H, "install", inst), mock.patch.object(update, "put", put), \
                mock.patch.object(update.H, "version_by_running", lambda p: (self.version, "")), \
                mock.patch.object(update, "checks", checks), mock.patch.object(update, "_journal", lambda: self.journal), \
                mock.patch.object(update, "in_use", lambda r: busy.pop(0) if busy else []), \
                mock.patch.object(update.time, "sleep", lambda s: None), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            return update.main(list(args)), out.getvalue()

    def test_an_update_that_passes_stays(self):
        code, out = self.run_()
        self.assertEqual((code, self.put, self.version), (0, ["0.2.0"], "0.2.0"))
        self.assertIn("Every check passed", out)
        self.assertFalse(self.journal.exists())

    def test_what_stops_working_puts_the_old_version_back(self):
        code, out = self.run_(after=[BOX])
        self.assertEqual((code, self.put), (1, ["0.2.0", "0.1.0"]))
        self.assertIn(f"this stopped working: {BOX}.", out)
        self.assertIn("You are back on Codex 0.1.0", out)

    def test_what_failed_before_too_is_not_the_updates_fault(self):
        code, out = self.run_(before=[BOX], after=[BOX])
        self.assertEqual((code, self.version), (1, "0.2.0"))
        self.assertIn("the update is not the cause", out)

    def test_what_could_not_be_found_out_undoes_nothing(self):
        code, out = self.run_(unknown={LUNA: "usage limit reached"})
        self.assertEqual((code, self.version), (0, "0.2.0"))
        self.assertIn(f"Not found out: {LUNA} (usage limit reached)", out)

    def test_a_failed_install_leaves_the_old_version_alone(self):
        code, out = self.run_(installs=False)
        self.assertEqual((code, self.put, self.version), (1, ["0.2.0"], "0.1.0"))

    def test_ctrl_c_during_the_checks_puts_the_old_version_back(self):
        code, out = self.run_(interrupt=True)
        self.assertEqual((code, self.put, self.version), (130, ["0.2.0", "0.1.0"], "0.1.0"))
        self.assertFalse(self.journal.exists())

    def test_an_update_whose_terminal_went_away_is_finished_by_the_next(self):
        self.version = "0.2.0"
        self.journal.write_text(json.dumps({"old": "0.1.0", "new": "0.2.0", "before": [], "inst": {**self.inst, "version": "0.1.0"}}))
        code, out = self.run_(before=[BOX], args=())                          # the first answer is the check it owed
        self.assertIn("stopped before Codex 0.2.0 was checked", out)
        self.assertEqual((code, self.put, self.version), (1, ["0.1.0"], "0.1.0"))

    def test_recovery_leaves_a_version_it_does_not_know(self):
        self.journal.write_text(json.dumps({"old": "0.1.0", "new": "0.2.0", "before": [], "inst": {**self.inst, "version": "0.1.0"}}))
        self.version = "0.3.0"                          # updated by hand since
        code, out = self.run_(args=())
        self.assertEqual((code, self.put, self.version), (1, [], "0.3.0"))
        self.assertIn(f"rm {self.journal}", out)
        self.assertTrue(self.journal.exists())

    def test_recovery_reinstalls_where_nothing_runs(self):
        self.journal.write_text(json.dumps({"old": "0.1.0", "new": "0.2.0", "before": [], "inst": {**self.inst, "version": "0.1.0"}}))
        self.version = None
        code, out = self.run_(args=())
        self.assertEqual((code, self.put, self.version), (0, ["0.1.0"], "0.1.0"))

    def test_recovery_never_touches_another_install(self):
        other = {**self.inst, "root": str(self.d / "other/lib/node_modules/@openai/codex"), "version": "0.1.0"}
        self.journal.write_text(json.dumps({"old": "0.1.0", "new": "0.2.0", "before": [], "inst": other}))
        code, out = self.run_(args=())
        self.assertEqual((code, self.put), (1, []))
        self.assertIn(f"--prefix {self.d}/other @openai/codex@0.1.0", out)
        self.assertTrue(self.journal.exists())

    def test_recovery_waits_for_open_windows_too(self):
        code, out = self.run_(after=[BOX], busy=[[], [{"pid": 1}], [{"pid": 1}]])
        self.assertEqual((code, self.put), (1, ["0.2.0", "0.1.0"]))
        self.assertLess(out.index("waiting for you to close Codex"), out.index("putting Codex 0.1.0 back"))

    def test_two_updates_never_run_in_one_install(self):
        for folder in (self.d, update.prefix_of(self.inst)):                  # this Tilth's own, and another Tilth's
            with self.subTest(folder=folder), update.alone(folder):
                code, out = self.run_()
                self.assertEqual((code, self.put), (1, []))
                self.assertIn("Another `tilth update` is running", out)

    def test_what_it_goes_back_to_is_read_under_the_lock(self):
        real = update.alone

        @contextlib.contextmanager
        def alone(folder):                              # another update finished just before the lock was free
            with real(folder):
                self.version = "0.2.0"
                yield
        with mock.patch.object(update, "alone", alone):
            code, out = self.run_(after=[BOX], args=("0.3.0",))
        self.assertEqual((code, self.put), (1, ["0.3.0", "0.2.0"]))

    def test_it_waits_for_open_windows_before_it_installs(self):
        code, out = self.run_(busy=[[{"pid": 1}], [{"pid": 1}], [{"pid": 1}]])
        self.assertEqual((code, self.put), (0, ["0.2.0"]))
        self.assertLess(out.index("waiting for you to close 1 open Codex window"), out.index("installing Codex 0.2.0"))

    def test_only_a_release_is_accepted(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(update.main(["0.2.0-alpha.1"]), 2)
            self.assertEqual(update.main(["--force"]), 2)


class Checks(unittest.TestCase):
    def test_the_sandbox_check_touches_nothing_it_did_not_make(self):
        home = Path(tempfile.mkdtemp())
        mine = home / ".tilth-check-1"
        mine.write_text("somebody's own file")
        fake = lambda cmd, cwd, **kw: (Path(cwd, "in.txt").write_text("in"), mock.Mock(stdout="REFUSED\n", stderr=""))[1]
        with mock.patch.object(update.Path, "home", lambda: home), mock.patch.object(update.subprocess, "run", fake):
            self.assertEqual(update.sandbox(), (True, ""))
        self.assertEqual([f.name for f in home.iterdir()], [mine.name])
        self.assertEqual(mine.read_text(), "somebody's own file")

    def test_an_app_server_that_never_answers_is_given_up_in_time(self):
        srv = lr.AppServer.__new__(lr.AppServer)
        srv.n, srv.notifications = 0, []
        srv.p = __import__("subprocess").Popen(["sleep", "30"], stdin=-1, stdout=-1, text=True)
        began = time.monotonic()
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            srv.call("thread/start", {}, timeout=1)
        self.assertLess(time.monotonic() - began, 5)
        srv.close()


if __name__ == "__main__":
    unittest.main()
