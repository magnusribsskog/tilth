"""tilth init / uninstall on a temporary Codex home that already has a hook of
its own: dry run by default, append-only, idempotent, backed up, and an
uninstall that removes Tilth's entries and nothing else."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import suite_config  # noqa: F401  (before tilth: the suite never reads this machine's config)

SRC = Path(__file__).resolve().parent.parent / "src"
FOREIGN = {"type": "command", "command": "python3 /opt/theirs.py", "timeout": 5}


class Install(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        r = self.r = Path(self.tmp.name)
        self.codex = r / "codex"; (self.codex / "rules").mkdir(parents=True)
        self.hooks = self.codex / "hooks.json"
        self.hooks.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [FOREIGN]}]}}))
        (self.codex / "rules" / "default.rules").write_text('prefix_rule(pattern=["rm"], decision="prompt")\n')
        self.env = {"PATH": os.environ["PATH"], "HOME": str(r / "home"), "CODEX_HOME": str(self.codex),
                    "TILTH_OFFLINE": "1",                 # doctor's release lookup is npm: the network
                    "PYTHONPATH": os.pathsep.join(filter(None, [os.environ.get("PYTHONPATH"), str(SRC)]))}

    def tearDown(self):
        self.tmp.cleanup()

    def tilth(self, *args):
        r = subprocess.run([sys.executable, "-m", "tilth", *args], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def doctor(self):
        # This temp home has no key; only the report matters for the boundary tests.
        return subprocess.run([sys.executable, "-m", "tilth", "doctor"], env=self.env, capture_output=True,
                              text=True, timeout=60).stdout

    def test_explicit_loam_reports_failure_but_hooks_still_fail_open(self):
        explicit = subprocess.run([sys.executable, "-m", "tilth", "loam", "rotate"], env=self.env,
                                  capture_output=True, text=True, timeout=60)
        self.assertEqual(explicit.returncode, 1)
        self.assertIn("no Codex session found", explicit.stderr)
        simulated = (
            "from unittest.mock import patch\n"
            "from tilth.cli import main\n"
            "import sys\n"
            "with patch('tilth.loam.codex.main', side_effect=RuntimeError('hook probe')):\n"
            "    sys.exit(main(['codex-hook', 'stop']))\n"
        )
        hook = subprocess.run([sys.executable, "-c", simulated], env=self.env, capture_output=True,
                              text=True, timeout=60, input="{}")       # as Codex does: something, and then the end
        self.assertEqual(hook.returncode, 0, hook.stderr)
        self.assertEqual(hook.stdout, "")

    def test_dry_run_changes_nothing(self):
        before = {p: p.read_bytes() for p in self.codex.rglob("*") if p.is_file()}
        out = self.tilth("init")
        self.assertIn("Would change", out)
        self.assertEqual(before, {p: p.read_bytes() for p in self.codex.rglob("*") if p.is_file()})
        self.assertFalse((self.r / "home" / ".tilth").exists())

    def test_apply_appends_keeps_theirs_first_and_is_idempotent(self):
        self.tilth("init", "--apply")
        doc = json.loads(self.hooks.read_text())
        self.assertEqual(doc["hooks"]["Stop"][0]["hooks"][0], FOREIGN)          # position 0:0 untouched
        self.assertIn("-m tilth codex-hook stop", doc["hooks"]["Stop"][1]["hooks"][0]["command"])
        self.assertTrue(doc["hooks"]["Stop"][1]["hooks"][0]["command"].startswith(sys.executable))
        cmds = [h["command"] for gs in doc["hooks"].values() for g in gs for h in g["hooks"]]
        self.assertEqual(sum(" -m tilth codex-hook " in c for c in cmds), 7)   # loam 5, entry, compact-review
        rules = (self.codex / "rules" / "default.rules").read_text()
        self.assertTrue(rules.startswith('prefix_rule(pattern=["rm"]'))
        self.assertIn('["tilth", "memory", "write"]', rules)
        self.assertTrue((self.codex / "tilth.toml").exists())
        self.assertTrue((self.r / "home" / ".tilth" / "memory" / "memory.org").exists())
        self.assertTrue(list(self.codex.glob("hooks.json.tilth-backup-*")))
        self.assertIn("Nothing to do", self.tilth("init", "--apply"))
        self.assertEqual(json.loads(self.hooks.read_text()), doc)

    def test_a_home_folder_in_git_never_gets_tilths_files(self):
        home = self.r / "home"; root = home / ".tilth"; home.mkdir(exist_ok=True)
        git = lambda *a: subprocess.run(["git", "-C", str(home), *a], env=self.env, capture_output=True, text=True).stdout
        git("init", "-q")
        self.tilth("init", "--apply")
        self.assertFalse((root / ".git").exists())
        for d in ("threads", "state", "memory"):
            (root / d / "x.gz").write_bytes(b"x")
        git("add", "-A")                                          # its owner's own habit
        self.assertNotIn(".tilth", git("ls-files"))
        self.assertNotIn("NOT PRIVATE", self.doctor())
        self.assertIn("Nothing to do", self.tilth("init", "--apply"))

    def test_a_fresh_install_comes_up_with_loam_on(self):
        # Tilth's hooks do nothing until this switch exists, so init must create it.
        switch = self.r / "home" / ".tilth" / "state" / "loam.on"
        self.assertIn("with Tilth switched on", self.tilth("init"))
        self.assertFalse(switch.exists())                                       # dry run
        self.tilth("init", "--apply")
        self.assertTrue(switch.exists())
        self.assertIn("switch     on", self.doctor())

    def test_a_half_done_init_never_reads_as_switched_off(self):
        # If init made the state directory and died before the switch, the next init would
        # take the missing switch for a deliberate off. So the state directory and its
        # switch appear together or not at all.
        home = self.r / "home" / ".tilth"
        home.mkdir(parents=True); (home / "memory").write_text("")          # a file where a folder must go
        r = subprocess.run([sys.executable, "-m", "tilth", "init", "--apply"], env=self.env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 1)                                  # stopped part way
        (home / "memory").unlink()
        state = home / "state"
        self.assertTrue(not state.exists() or (state / "loam.on").exists())
        self.assertFalse([p for p in home.glob(".state.new-*")] if home.exists() else [])
        out = self.tilth("init", "--apply")
        self.assertNotIn("switched off", out)
        self.assertTrue((state / "loam.on").exists())

    def test_an_operator_who_switched_loam_off_is_not_overruled(self):
        self.tilth("init", "--apply")
        switch = self.r / "home" / ".tilth" / "state" / "loam.on"
        switch.unlink()
        out = self.tilth("init", "--apply")
        self.assertIn("Tilth is switched off", out)
        self.assertFalse(switch.exists())
        self.assertIn("Tilth is OFF: its hooks do nothing", self.doctor())

    def test_uninstall_removes_only_ours_and_leaves_the_data(self):
        self.tilth("init", "--apply")
        out = self.tilth("uninstall", "--apply")
        doc = json.loads(self.hooks.read_text())
        self.assertEqual(doc["hooks"]["Stop"], [{"hooks": [FOREIGN]}])
        self.assertFalse(any(doc["hooks"][e] for e in doc["hooks"] if e != "Stop"))
        self.assertEqual((self.codex / "rules" / "default.rules").read_text(), 'prefix_rule(pattern=["rm"], decision="prompt")\n')
        self.assertTrue((self.r / "home" / ".tilth" / "memory" / "memory.org").exists())
        self.assertIn("Left in place", out)

    def test_hooks_that_run_a_tilth_wrapper_are_recognised(self):
        # Otherwise init appends duplicates beside '~/bin/tilth codex-hook X'.
        events = {"SessionStart": "deliver", "PreCompact": "precompact", "UserPromptSubmit": "confirm",
                  "PostToolUse": "posttool", "Stop": "stop"}
        doc = {"hooks": {e: [{"hooks": [{"type": "command", "command": f"/home/x/bin/tilth codex-hook {n}"}]}]
                         for e, n in events.items()}}
        for n in ("entry", "compact-review"):
            doc["hooks"]["SessionStart"].append({"hooks": [{"type": "command", "command": f"/home/x/bin/tilth codex-hook {n}"}]})
        self.hooks.write_text(json.dumps(doc))
        self.tilth("init", "--apply")
        cmds = [h["command"] for gs in json.loads(self.hooks.read_text())["hooks"].values() for g in gs for h in g["hooks"]]
        self.assertEqual(len(cmds), 7, cmds)                                  # nothing appended
        self.tilth("uninstall", "--apply")
        cmds = [h["command"] for gs in json.loads(self.hooks.read_text())["hooks"].values() for g in gs for h in g["hooks"]]
        self.assertEqual(cmds, [])                                            # and uninstall knows them

    @unittest.skipUnless(shutil.which("codex"), "needs the codex CLI")
    def test_every_write_spelling_is_gated_after_init(self):
        # However a memory write is started, Codex must ask the operator first.
        self.tilth("init", "--apply")
        rules = str(self.codex / "rules" / "default.rules")
        decide = lambda *cmd: json.loads(subprocess.run(["codex", "execpolicy", "check", "--rules", rules, *cmd],
                                                        capture_output=True, text=True, check=True).stdout).get("decision")
        for cmd in (["tilth"], [sys.executable, "-m", "tilth"], [sys.executable, "-P", "-m", "tilth"],
                    ["python3", "-m", "tilth"], ["python3", "-P", "-m", "tilth"]):
            self.assertEqual(decide(*cmd, "memory", "write", "add", "T"), "prompt", cmd)
        self.assertIsNone(decide("tilth", "memory", "read", "list"))

    def test_hooks_never_put_the_cwd_on_sys_path(self):
        self.tilth("init", "--apply")
        cmds = [h["command"] for gs in json.loads(self.hooks.read_text())["hooks"].values() for g in gs for h in g["hooks"]
                if "codex-hook" in h["command"]]
        self.assertTrue(cmds and all(" -P -m tilth codex-hook " in c for c in cmds), cmds)

    def test_a_broken_hooks_file_stops_everything(self):
        self.hooks.write_text("{not json")
        r = subprocess.run([sys.executable, "-m", "tilth", "init", "--apply"], env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.hooks.read_text(), "{not json")
        self.assertFalse((self.codex / "tilth.toml").exists())


if __name__ == "__main__":
    unittest.main()


class Launcher(unittest.TestCase):
    """[install] launcher (the command the hooks run) and [memory] gate (whether a memory
    write asks the operator first)."""
    setUp, tearDown, tilth = Install.setUp, Install.tearDown, Install.tilth

    def _launch(self, sha):
        p = self.r / "opt" / "tilth" / sha / "tilth-launch"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("#!/bin/sh\nexit 0\n"); p.chmod(0o755)
        return p

    def _conf(self, text):
        (self.codex / "tilth.toml").write_text(text)

    def _cmds(self):
        return [h["command"] for gs in json.loads(self.hooks.read_text())["hooks"].values() for g in gs for h in g["hooks"]]

    def _rules(self):
        return (self.codex / "rules" / "default.rules").read_text()

    def test_hooks_name_the_launcher_and_its_memory_write_is_gated(self):
        a = self._launch("aaa")
        self._conf(f'[install]\nlauncher = "{a}"\n')
        self.tilth("init", "--apply")
        ours = [c for c in self._cmds() if "codex-hook" in c]
        self.assertEqual(len(ours), 7)
        self.assertTrue(all(c.startswith(f"{a} codex-hook ") for c in ours), ours)
        self.assertIn(json.dumps([str(a), "memory", "write"]), self._rules())
        self.assertIn("Nothing to do", self.tilth("init", "--apply"))

    def test_uninstall_works_after_the_launcher_is_gone(self):
        for record in (True, False):
            a = self._launch("aaa").rename(self.r / "opt/mine")             # a name nothing else would recognise
            self._conf(f'[install]\nlauncher = "{a}"\n')
            self.tilth("init", "--apply")
            a.unlink()
            if not record:
                (self.codex / "tilth-managed.json").unlink()
            self.tilth("uninstall", "--apply")
            self.assertEqual(self._cmds(), [FOREIGN["command"]], record)
            self.assertNotIn("memory", self._rules())

    def test_uninstall_says_when_the_hooks_cannot_be_read(self):
        self.hooks.write_text("{not json")
        r = subprocess.run([sys.executable, "-m", "tilth", "uninstall", "--apply"], env=self.env, capture_output=True, text=True)
        self.assertEqual((r.returncode, self.hooks.read_text()), (1, "{not json"))
        self.assertIn("not valid JSON", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_a_pip_install_migrates_in_place_and_keeps_positions(self):
        self.tilth("init", "--apply")                          # pip default first
        before = json.loads(self.hooks.read_text())
        a = self._launch("aaa")
        self._conf(f'[install]\nlauncher = "{a}"\n')
        self.tilth("init", "--apply")
        after = json.loads(self.hooks.read_text())
        self.assertEqual(after["hooks"]["Stop"][0]["hooks"][0], FOREIGN)  # theirs untouched, still first
        shape = lambda d: {e: [len(g["hooks"]) for g in gs] for e, gs in d["hooks"].items()}
        self.assertEqual(shape(before), shape(after))                       # nothing appended, nothing moved
        self.assertFalse([c for c in self._cmds() if " -m tilth codex-hook " in c])
        self.assertIn("Nothing to do", self.tilth("init", "--apply"))

    def test_a_repin_moves_hooks_and_the_gate_rule_to_the_new_revision(self):
        a, b = self._launch("aaa"), self._launch("bbb")
        self._conf(f'[install]\nlauncher = "{a}"\n'); self.tilth("init", "--apply")
        self._conf(f'[install]\nlauncher = "{b}"\n'); self.tilth("init", "--apply")
        self.assertFalse([c for c in self._cmds() if str(a) in c])
        self.assertEqual(sum(c.startswith(f"{b} codex-hook ") for c in self._cmds()), 7)
        self.assertNotIn(str(a), self._rules())
        self.assertIn(json.dumps([str(b), "memory", "write"]), self._rules())

    def test_without_a_launcher_wrapper_hooks_are_left_exactly_as_they_are(self):
        doc = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "/home/x/bin/tilth codex-hook stop"}]}]}}
        self.hooks.write_text(json.dumps(doc))
        self.tilth("init", "--apply")
        self.assertIn("/home/x/bin/tilth codex-hook stop", self._cmds())

    def test_gate_off_removes_tilths_rules_and_keeps_theirs(self):
        self.tilth("init", "--apply")
        self.assertIn('"memory", "write"', self._rules())
        self._conf('[memory]\ngate = false\n')
        self.tilth("init", "--apply")
        self.assertNotIn('"memory", "write"', self._rules())
        self.assertTrue(self._rules().startswith('prefix_rule(pattern=["rm"]'))
        self.assertIn("Nothing to do", self.tilth("init", "--apply"))

    def test_no_memory_means_no_gate_rules(self):
        self._conf('[paths]\nmemory_org = ""\n')
        self.tilth("init", "--apply")
        self.assertNotIn('"memory", "write"', self._rules())
        self.assertFalse((self.r / "home" / ".tilth" / "memory" / "memory.org").exists())

    def test_a_custom_launcher_is_recognised_on_repeat_and_after_a_change(self):
        # Any executable may be the launcher, so init must know its own hooks whatever it is called.
        c1 = self.r / "srv" / "my-runner"; c2 = self.r / "srv" / "other-runner"
        for c in (c1, c2):
            c.parent.mkdir(parents=True, exist_ok=True); c.write_text("#!/bin/sh\nexit 0\n"); c.chmod(0o755)
        self._conf(f'[install]\nlauncher = "{c1}"\n'); self.tilth("init", "--apply")
        self.assertIn("Nothing to do", self.tilth("init", "--apply"))
        self._conf(f'[install]\nlauncher = "{c2}"\n'); self.tilth("init", "--apply")
        ours = [c for c in self._cmds() if "codex-hook" in c]
        self.assertEqual(len(ours), 7, ours)                                # moved, not duplicated
        self.assertTrue(all(c.startswith(f"{c2} codex-hook ") for c in ours), ours)
        self.assertNotIn(str(c1), self._rules())

    def test_a_foreign_wrapper_is_never_rewritten_duplicated_or_removed(self):
        wrap = "cd /srv && /home/x/bin/tilth codex-hook stop; logger done"
        doc = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": wrap}]}]}}
        self.hooks.write_text(json.dumps(doc))
        a = self._launch("aaa")
        self._conf(f'[install]\nlauncher = "{a}"\n')
        out = self.tilth("init", "--apply")
        cmds = self._cmds()
        self.assertIn(wrap, cmds)                                            # untouched
        self.assertFalse([c for c in cmds if c.endswith("codex-hook stop") and c != wrap])  # not run twice
        self.assertIn("your own command", out)
        self.tilth("uninstall", "--apply")
        self.assertEqual(self._cmds(), [wrap])                                # and uninstall leaves it

    def test_a_previous_revisions_emacs_gate_rule_goes_on_repin_and_gate_off(self):
        old = ('prefix_rule(pattern=["emacs", "--batch", "--load", "/opt/tilth/0123456789ab/src/tilth/memory/'
               'memory-write.el"], decision="prompt")')
        a = self._launch("aaa")
        self._conf(f'[install]\nlauncher = "{a}"\n'); self.tilth("init", "--apply")
        rf = self.codex / "rules" / "default.rules"
        rf.write_text(rf.read_text() + old + "\n")
        self.tilth("init", "--apply")
        self.assertNotIn(old, self._rules())
        self.assertIn('"memory", "write"', self._rules())                     # the current gate stays
        rf.write_text(rf.read_text() + old + "\n")
        self._conf(f'[install]\nlauncher = "{a}"\n[memory]\ngate = false\n'); self.tilth("init", "--apply")
        self.assertNotIn("memory-write.el", self._rules())
        self.assertTrue(self._rules().startswith('prefix_rule(pattern=["rm"]'))

    def test_a_relative_or_missing_launcher_is_a_config_error(self):
        for bad in ("tilth-launch", str(self.r / "nope" / "tilth-launch")):
            self._conf(f'[install]\nlauncher = "{bad}"\n')
            r = subprocess.run([sys.executable, "-m", "tilth", "init"], env=self.env, capture_output=True, text=True, timeout=60)
            self.assertNotEqual(r.returncode, 0, bad)
            self.assertIn("launcher", r.stderr + r.stdout)
