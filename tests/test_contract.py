"""The command-line and install contract of Tilth for Codex, tested from outside.

These tests pin what someone who has installed Tilth can observe and depend on: the verbs,
exit statuses and streams, the hooks `tilth init` writes, which hooks `tilth uninstall`
treats as Tilth's, where the configuration is looked up, and that an install from a built
package works outside this checkout. They do not pin implementation (no regex, no table
from tilth.install) or the English wording of diagnostics.

Every expected value below is written out by hand from the documented help text
(`tilth --help`) and the released behaviour; none is computed from Tilth's own tables, so a
change to those tables shows up here as a failure instead of moving the expectation with it.
Each test uses a disposable HOME and CODEX_HOME. Nothing here reads this machine's install.
"""
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import suite_config  # noqa: F401  (before tilth: the suite never reads this machine's config)

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"

# The hooks `tilth init` writes, in the order it writes them within each event:
# (Codex event, matcher, Tilth hook, timeout, additionalContextLimit, status message).
# From `tilth --help` and the released hooks.json; written out, never imported.
HOOK_ROWS = [
    ("SessionStart", "^compact$", "deliver", 10, 10000, "Tilth: restoring the agent's notes"),
    ("SessionStart", "^(startup|resume|clear)$", "entry", 10, 8000, None),
    ("SessionStart", "^compact$", "compact-review", 10, 2000, None),
    ("PreCompact", None, "precompact", 20, None, "Tilth: saving the agent's notes"),
    ("UserPromptSubmit", None, "confirm", 10, None, None),
    ("PostToolUse", None, "posttool", 10, 2000, None),
    ("Stop", None, "stop", 20, None, None),
]
VERBS = ["run", "loam", "codex-hook", "memory read", "memory write", "config get", "init",
         "uninstall", "doctor", "update", "selfcheck", "version"]

# A user's own Codex home before Tilth: hooks, rules and files that are not Tilth's.
# Two in one event and fields Tilth does not know, so a projection that drops them is caught.
FOREIGN_HOOKS = {
    "Stop": [{"hooks": [{"type": "command", "command": "python3 /opt/theirs.py", "timeout": 5},
                        {"type": "command", "command": "/opt/second --flag", "x-theirs": {"keep": [1, 2]}}]},
             {"matcher": "custom", "hooks": [{"type": "command", "command": "/opt/third"}]}],
    "SessionStart": [{"matcher": "^startup$", "x-group": "theirs",
                      "hooks": [{"type": "command", "command": "/opt/greet --loud", "timeout": 3}]}],
}
FOREIGN_RULES = ['prefix_rule(pattern=["rm"], decision="prompt")',
                 'prefix_rule(pattern=["git", "push"], decision="forbidden")']
FOREIGN_FILES = {"config.toml": 'model = "theirs"\n', "AGENTS.md": "# their agents file\n",
                 "sessions/2026/keep.jsonl": '{"theirs": true}\n'}


class Home(unittest.TestCase):
    """A disposable Codex home holding a user's own hooks, rules and files."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        r = self.r = Path(self.tmp.name)
        self.codex = r / "codex"
        (self.codex / "rules").mkdir(parents=True)
        self.hooks = self.codex / "hooks.json"
        self.hooks.write_text(json.dumps({"hooks": FOREIGN_HOOKS}, indent=2))
        self.rules = self.codex / "rules" / "default.rules"
        self.rules.write_text("".join(l + "\n" for l in FOREIGN_RULES))
        for name, text in FOREIGN_FILES.items():
            p = self.codex / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        self.env = {"PATH": os.environ["PATH"], "HOME": str(r / "home"), "CODEX_HOME": str(self.codex),
                    "TILTH_OFFLINE": "1",
                    "PYTHONPATH": os.pathsep.join(filter(None, [str(SRC), os.environ.get("PYTHONPATH")]))}

    def tearDown(self):
        self.tmp.cleanup()

    def run_tilth(self, *args, stdin="", env=None):
        return subprocess.run([sys.executable, "-m", "tilth", *args], env=env or self.env, input=stdin,
                              capture_output=True, text=True, timeout=120)

    def hook_rows(self):
        """(event, matcher, command, timeout, additionalContextLimit, statusMessage) per hook, in file order."""
        rows = []
        for event, groups in json.loads(self.hooks.read_text())["hooks"].items():
            for g in groups:
                for h in g.get("hooks", []):
                    rows.append((event, g.get("matcher"), h["command"], h.get("timeout"),
                                 h.get("additionalContextLimit"), h.get("statusMessage")))
        return rows

    @staticmethod
    def is_tilths(command):
        return " codex-hook " in command

    def foreign(self):
        """The user's own hooks as whole objects: per event, each group with only non-Tilth hooks."""
        out = {}
        for event, groups in json.loads(self.hooks.read_text())["hooks"].items():
            kept = []
            for g in groups:
                hs = [h for h in g.get("hooks", []) if not self.is_tilths(h.get("command", ""))]
                if hs:
                    kept.append({**g, "hooks": hs})
            if kept:
                out[event] = kept
        return out


class Verbs(Home):
    def test_help_forms_list_every_verb_on_stdout(self):
        for form in (["--help"], ["-h"], ["help"]):
            r = self.run_tilth(*form)
            self.assertEqual(r.returncode, 0, form)
            self.assertEqual(r.stderr, "", form)
            for verb in VERBS:
                self.assertIn(f"tilth {verb}", r.stdout, (form, verb))

    def test_memory_review_is_dispatched(self):
        # Top-level help need not list it; the verb has to reach its own command.
        r = self.run_tilth("memory", "review")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotEqual(r.stdout, "")

    def test_version_is_one_line_on_stdout(self):
        r = self.run_tilth("version")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertRegex(r.stdout, r"^\d+\.\d+\.\d+\n$")

    def test_no_verb_and_an_unknown_verb_are_usage_errors(self):
        self.assertEqual(self.run_tilth().returncode, 2)
        self.assertEqual(self.run_tilth("frobnicate").returncode, 2)

    def test_an_unknown_hook_event_is_a_usage_error_with_nothing_on_stdout(self):
        r = self.run_tilth("codex-hook", "nonsense", stdin="{}")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(r.stdout, "")
        self.assertNotEqual(r.stderr, "")

    def test_config_get_prints_the_value_and_fails_on_an_unknown_key(self):
        r = self.run_tilth("config", "get", "paths.state")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertEqual(r.stdout.strip(), str(self.r / "home" / ".tilth" / "state"))
        bad = self.run_tilth("config", "get", "nope.nope")
        self.assertEqual(bad.returncode, 1)
        self.assertEqual(bad.stdout, "")
        self.assertNotEqual(bad.stderr, "")


class Hooks(Home):
    def setUp(self):
        super().setUp()
        r = self.run_tilth("init", "--apply")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_init_writes_exactly_the_documented_hooks_after_the_users_own(self):
        rows = self.hook_rows()
        ours = [(e, m, c.rsplit(" ", 1)[-1], t, lim, s) for e, m, c, t, lim, s in rows if self.is_tilths(c)]
        for event in {e for e, *_ in HOOK_ROWS}:
            self.assertEqual([r for r in ours if r[0] == event], [r for r in HOOK_ROWS if r[0] == event], event)
        self.assertEqual(len(ours), len(HOOK_ROWS))
        for e, _, c, _, lim, _ in rows:
            if self.is_tilths(c) and lim is not None:
                self.assertIs(type(lim), int, c)
        installed = [h for gs in json.loads(self.hooks.read_text())["hooks"].values() for g in gs
                     for h in g.get("hooks", []) if self.is_tilths(h.get("command", ""))]
        self.assertEqual(len(installed), len(HOOK_ROWS))
        for h in installed:
            self.assertEqual(h.get("type"), "command", h["command"])      # Codex's hook discriminator
        self.assertEqual(self.foreign(), FOREIGN_HOOKS, "the user's hooks, whole, in order")
        for event, groups in FOREIGN_HOOKS.items():
            theirs = [h["command"] for g in groups for h in g["hooks"]]
            in_file = [c for e, _, c, *_ in rows if e == event]
            self.assertEqual(in_file[:len(theirs)], theirs, f"the user's {event} hooks still come first")

    def test_hook_commands_run_this_python_with_P_and_name_the_hook_last(self):
        seen = []
        for _, _, c, *_ in self.hook_rows():
            if self.is_tilths(c):
                argv = shlex.split(c)
                self.assertEqual(argv[:-1], [sys.executable, "-P", "-m", "tilth", "codex-hook"], c)
                seen.append(argv[-1])
        self.assertEqual(sorted(seen), sorted(h for _, _, h, *_ in HOOK_ROWS))

    def test_hooks_print_nothing_or_one_json_object_for_codex(self):
        # A seeded entry file: the entry hook must deliver it, so silence from every handler fails.
        seed = "SEEDED ENTRY TEXT 7f3a"
        (self.r / "entry.md").write_text(seed + "\n")
        cfg = self.r / "seeded.toml"
        cfg.write_text(f'[paths]\nentry = "{self.r / "entry.md"}"\n')
        env = {**self.env, "TILTH_CONFIG": str(cfg)}
        event = {"session_id": "s", "cwd": str(self.r), "source": "startup", "prompt": "hi"}
        delivered = {}
        for codex_event, _, hook, *_ in HOOK_ROWS:
            r = self.run_tilth("codex-hook", hook, env=env,
                               stdin=json.dumps({**event, "hook_event_name": codex_event}))
            self.assertEqual(r.returncode, 0, (hook, r.stderr))
            if r.stdout.strip():
                out = json.loads(r.stdout)
                self.assertEqual(out["hookSpecificOutput"]["hookEventName"], codex_event, hook)
                ctx = out["hookSpecificOutput"].get("additionalContext", "")
                self.assertIsInstance(ctx, str, hook)
                delivered[hook] = ctx
        self.assertIn(seed, delivered.get("entry", ""), "the entry hook delivers the seeded file")

    def test_the_same_loam_fault_fails_the_command_and_fails_open_in_the_hook(self):
        marker = self.r / "fault-ran"

        def run(argv):
            marker.unlink(missing_ok=True)
            probe = ("from unittest.mock import patch\nfrom tilth.cli import main\nimport sys, pathlib\n"
                     "def boom(*a, **k):\n"
                     f"    pathlib.Path({str(marker)!r}).write_text('ran')\n"
                     "    raise RuntimeError('injected fault')\n"
                     "with patch('tilth.loam.codex.main', side_effect=boom):\n"
                     f"    sys.exit(main({argv!r}))\n")
            r = subprocess.run([sys.executable, "-c", probe], env=self.env, input="{}",
                               capture_output=True, text=True, timeout=120)
            self.assertTrue(marker.exists(), f"the injected fault ran for {argv}")
            return r

        interactive = run(["loam", "rotate"])
        self.assertEqual(interactive.returncode, 1)
        self.assertEqual(interactive.stdout, "")
        self.assertNotEqual(interactive.stderr, "")
        hook = run(["codex-hook", "stop"])
        self.assertEqual((hook.returncode, hook.stdout), (0, ""))


class Ownership(Home):
    """Which hooks uninstall treats as Tilth's: outcomes, not the patterns that decide them."""
    # Whole commands earlier releases have written. Each is Tilth's and goes on uninstall.
    HISTORICAL = ["'/opt/py env/bin/python3' -P -m tilth codex-hook stop",
                  "/usr/bin/python3 -P -m tilth codex-hook stop",
                  "/usr/bin/python3 -m tilth codex-hook stop",
                  "~/bin/tilth codex-hook stop",
                  "/home/someone/bin/tilth codex-hook stop",
                  "/opt/tilth/tilth-launch codex-hook stop"]
    COMPOUND = "cd /srv && tilth codex-hook stop"

    def with_stop_hooks(self, commands):
        doc = json.loads(self.hooks.read_text())
        doc["hooks"]["Stop"] = FOREIGN_HOOKS["Stop"] + [{"hooks": [{"type": "command", "command": c}]}
                                                         for c in commands]
        self.hooks.write_text(json.dumps(doc, indent=2))

    def stop_commands(self):
        return [c for e, _, c, *_ in self.hook_rows() if e == "Stop"]

    THEIRS = [h["command"] for g in FOREIGN_HOOKS["Stop"] for h in g["hooks"]]

    def test_every_historical_whole_command_is_tilths(self):
        for c in self.HISTORICAL:
            with self.subTest(c):
                self.with_stop_hooks([c])
                r = self.run_tilth("uninstall", "--apply")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(self.stop_commands(), self.THEIRS)

    def test_a_users_compound_command_is_reported_and_kept(self):
        self.with_stop_hooks([self.COMPOUND])
        r = self.run_tilth("uninstall", "--apply")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(self.COMPOUND, self.stop_commands())
        self.assertIn(self.COMPOUND, r.stdout + r.stderr, "the user is told about it")

    def test_a_recorded_launcher_stays_tilths_after_the_launcher_changes(self):
        old = "/opt/old place/launch-it codex-hook stop"          # a custom launcher an earlier init used
        (self.codex / "tilth-managed.json").write_text(json.dumps({"hooks": [old], "rules": []}))
        self.with_stop_hooks([old])
        r = self.run_tilth("uninstall", "--apply")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.stop_commands(), self.THEIRS)


class Config(Home):
    def write(self, path, state):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'[paths]\nstate = "{state}"\n')

    def state(self, env):
        r = self.run_tilth("config", "get", "paths.state", env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_the_first_existing_file_wins(self):
        explicit = self.r / "elsewhere.toml"
        self.write(explicit, "/from/TILTH_CONFIG")
        self.write(self.codex / "tilth.toml", "/from/CODEX_HOME")
        self.write(self.r / "home" / ".codex" / "tilth.toml", "/from/home")
        self.assertEqual(self.state({**self.env, "TILTH_CONFIG": str(explicit)}), "/from/TILTH_CONFIG")
        self.assertEqual(self.state(self.env), "/from/CODEX_HOME")
        no_codex_home = {k: v for k, v in self.env.items() if k != "CODEX_HOME"}
        self.assertEqual(self.state(no_codex_home), "/from/home")

    def test_a_tilth_config_naming_no_file_falls_through(self):
        self.write(self.codex / "tilth.toml", "/from/CODEX_HOME")
        env = {**self.env, "TILTH_CONFIG": str(self.r / "not-there.toml")}
        self.assertEqual(self.state(env), "/from/CODEX_HOME")

    def test_an_unknown_key_changes_nothing(self):
        plain = self.state(self.env)
        (self.codex / "tilth.toml").write_text('[future]\nsomething_new = true\n')
        self.assertEqual(self.state(self.env), plain)


class Lifecycle(Home):
    def test_uninstall_removes_tilths_parts_and_keeps_everything_else(self):
        self.assertEqual(self.foreign(), FOREIGN_HOOKS)
        self.assertEqual(self.run_tilth("init", "--apply").returncode, 0)
        state = self.r / "home" / ".tilth" / "state"
        self.assertTrue((state / "loam.on").exists(), "a fresh install comes up switched on")
        (state / "carry.md").write_text("the agent's note\n")
        config = (self.codex / "tilth.toml").read_text()

        r = self.run_tilth("uninstall", "--apply")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.foreign(), FOREIGN_HOOKS, "the user's hooks, whole: contents, matchers, order")
        self.assertFalse(any(self.is_tilths(c) for _, _, c, *_ in self.hook_rows()), "no Tilth hook remains")
        self.assertEqual([l for l in self.rules.read_text().splitlines() if l], FOREIGN_RULES)
        for name, text in FOREIGN_FILES.items():
            self.assertEqual((self.codex / name).read_text(), text, name)
        self.assertFalse((self.codex / "tilth-managed.json").exists(), "the managed record goes")
        self.assertEqual((self.codex / "tilth.toml").read_text(), config, "configuration is kept")
        self.assertEqual((state / "carry.md").read_text(), "the agent's note\n", "state is kept")


def _missing_packaging_prerequisite():
    """What this machine lacks to build and install a wheel, or "" if nothing.
    Only prerequisites are checked here; a failing build is a test failure, never a skip."""
    if subprocess.run([sys.executable, "-m", "pip", "--version"], capture_output=True).returncode:
        return "pip is not available"
    if subprocess.run([sys.executable, "-c", "import venv, ensurepip"], capture_output=True).returncode:
        return "venv/ensurepip is not available"
    return ""


class BuiltPackage(unittest.TestCase):
    """The root install spec: a wheel built from the candidate tree at the repository root
    installs into a fresh environment and runs away from this checkout.

    Missing prerequisites (pip, venv, a reachable package index) skip, unless
    TILTH_REQUIRE_PACKAGING=1, which makes them fail: set it where the release is checked.
    A build or install that fails with its prerequisites present is a failure."""

    def prerequisite(self, missing):
        if os.environ.get("TILTH_REQUIRE_PACKAGING") == "1":
            self.fail("packaging prerequisite missing: " + missing)
        self.skipTest(missing)

    def test_a_built_wheel_installs_and_runs_outside_the_checkout(self):
        # As a stranger's pip runs: none of this suite's PYTHONPATH (the runner's guard, src), which
        # would put this machine's own setuptools in front of the isolated build's.
        clean = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")}
        missing = _missing_packaging_prerequisite()
        if missing:
            self.prerequisite(missing)
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            # The candidate tree as it is on disk, edits included; never a committed snapshot.
            tree = t / "tree"
            shutil.copytree(ROOT, tree, ignore=shutil.ignore_patterns(
                ".git", "__pycache__", "*.egg-info", "build", "dist", ".pytest_cache"))
            # An ordinary isolated build, so pip installs exactly what the candidate's
            # build-system.requires declares. pip runs from a venv of its own with -I, which
            # ignores PYTHONPATH: this suite's live-install guard reaches children through a
            # sitecustomize on PYTHONPATH, and inside pip it would displace the sitecustomize
            # pip's isolation depends on.
            benv = t / "build-env"
            subprocess.run([sys.executable, "-m", "venv", str(benv)], check=True, timeout=300, env=clean)
            bpip = [str(benv / "bin" / "python"), "-I", "-m", "pip"]
            index = subprocess.run([*bpip, "download", "--no-deps", "-q", "-d", str(t / "probe"), "setuptools"],
                                   capture_output=True, text=True, timeout=300, env=clean)
            if index.returncode:                    # the prerequisite, checked on its own
                self.prerequisite("the package index is not reachable for the build requirements: "
                                  + (index.stderr.strip().splitlines() or ["?"])[-1])
            b = subprocess.run([*bpip, "wheel", "--no-deps", "-w", str(t / "wheels"), str(tree)],
                               capture_output=True, text=True, timeout=900, env=clean)
            self.assertEqual(b.returncode, 0, "building the wheel failed:\n" + b.stderr[-2000:])
            venv = t / "venv"
            subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True, timeout=300, env=clean)
            py = venv / "bin" / "python"
            wheel = next((t / "wheels").glob("tilth-*.whl"))
            i = subprocess.run([str(py), "-m", "pip", "install", "--no-deps", "--no-index", str(wheel)],
                               capture_output=True, text=True, timeout=600, env=clean)
            self.assertEqual(i.returncode, 0, "installing the wheel failed:\n" + i.stderr[-2000:])
            env = {"PATH": f"{venv / 'bin'}{os.pathsep}{os.environ['PATH']}", "HOME": str(t / "home"),
                   "CODEX_HOME": str(t / "codex"), "TILTH_OFFLINE": "1"}
            for cmd in (["tilth", "version"], [str(py), "-m", "tilth", "version"]):
                r = subprocess.run(cmd, cwd=t, env=env, capture_output=True, text=True, timeout=120)
                self.assertEqual(r.returncode, 0, (cmd, r.stderr))
                self.assertRegex(r.stdout, r"^\d+\.\d+\.\d+\n$")
            where = subprocess.run([str(py), "-c", "import tilth; print(tilth.__file__)"], cwd=t, env=env,
                                   capture_output=True, text=True, check=True).stdout
            self.assertTrue(where.startswith(str(venv)), where)


if __name__ == "__main__":
    unittest.main()
