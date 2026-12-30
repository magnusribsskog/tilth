"""The settings file as people really leave it: written by init, added to by the README, and sometimes broken.

A stranger followed the README on 30 December 2026 and got two [paths] tables, which is not TOML. Then
nothing started, uninstall included."""
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

import suite_config  # noqa: F401  (before tilth: the suite never reads this machine's config)

ROOT = Path(__file__).resolve().parent.parent


class SettingsFile(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.codex = self.home / ".codex"
        self.codex.mkdir(parents=True)
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.home), "CODEX_HOME": str(self.codex), "TILTH_OFFLINE": "1",
                    "PYTHONPATH": os.pathsep.join(filter(None, [os.environ.get("PYTHONPATH"), str(ROOT / "src")]))}

    def tilth(self, *args, stdin=""):
        return subprocess.run([sys.executable, "-m", "tilth", *args], env=self.env, cwd=self.home, input=stdin,
                              capture_output=True, text=True, timeout=60)

    def test_what_the_readme_says_to_add_goes_into_the_file_init_wrote(self):
        self.assertEqual(self.tilth("init", "--apply").returncode, 0)
        conf = self.codex / "tilth.toml"
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        step = readme[readme.index("Then tell the agent what it has."):readme.index("You can also give Codex this page")]
        self.assertNotIn("[paths]\nentry", step)                    # a second table of the same name is not TOML
        command = re.search(r"^sed .*tilth\.toml$", step, re.M)
        self.assertIsNotNone(command, step)
        for _ in range(2):                                          # and doing it twice changes nothing more
            subprocess.run(["sh", "-c", command.group()], env=self.env, check=True)
            self.assertEqual(tomllib.loads(conf.read_text())["paths"]["entry"], "~/.tilth/NODE.md")
        self.assertEqual(self.tilth("config", "get", "paths.entry").stdout.strip(), str(self.home / ".tilth" / "NODE.md"))

    def test_a_broken_file_is_told_in_a_sentence(self):
        self.assertEqual(self.tilth("init", "--apply").returncode, 0)
        with (self.codex / "tilth.toml").open("a") as f:
            f.write('\n[paths]\nentry = "~/.tilth/NODE.md"\n')
        for args in (["doctor"], ["config", "get", "node.name"], ["init"], ["codex-hook", "stop"]):
            with self.subTest(args):
                r = self.tilth(*args, stdin="{}")
                self.assertEqual(r.returncode == 0, args[0] == "codex-hook")   # a hook tells, and never stops Codex
                self.assertNotIn("Traceback", r.stderr)
                self.assertIn("tilth.toml", r.stderr)
                self.assertIn("paths", r.stderr)

    def test_uninstall_works_whatever_the_file_looks_like(self):
        self.assertEqual(self.tilth("init", "--apply").returncode, 0)
        self.assertIn("codex-hook", (self.codex / "hooks.json").read_text())
        for broken in (b"[paths]\n[paths]\n", b"\xff\xfe not text"):
            with self.subTest(broken):
                self.tilth("init", "--apply")
                (self.codex / "tilth.toml").write_bytes(broken)
                r = self.tilth("uninstall", "--apply")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertNotIn("codex-hook", (self.codex / "hooks.json").read_text())
                self.assertEqual((self.codex / "tilth.toml").read_bytes(), broken)
                self.assertIn("tilth.toml", r.stderr)
                (self.codex / "tilth.toml").unlink()

    def test_uninstall_finishes_when_the_settings_have_the_wrong_shape(self):
        for text in ("install = false\n", "paths = false\n", 'install = "x"\npaths = 3\n', "[paths]\nstate = 5\n", "[install]\nlauncher = 7\n", "[[paths]]\n"):
            with self.subTest(text):
                self.assertEqual(self.tilth("init", "--apply").returncode, 0)
                conf = self.codex / "tilth.toml"
                conf.write_text(text)
                r = self.tilth("uninstall", "--apply")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertNotIn("codex-hook", (self.codex / "hooks.json").read_text())
                self.assertNotIn("memory", (self.codex / "rules" / "default.rules").read_text())
                self.assertFalse((self.codex / "tilth-managed.json").exists())
                self.assertIn("Left in place", r.stdout)
                self.assertEqual(conf.read_text(), text)
                conf.unlink()

    def test_a_table_that_is_not_a_table_is_told_in_a_sentence(self):
        for text in ("paths = false\n", "install = 1\n", "[paths]\nstate = 5\n"):
            with self.subTest(text):
                (self.codex / "tilth.toml").write_text(text)
                r = self.tilth("doctor")
                self.assertNotEqual(r.returncode, 0)
                self.assertNotIn("Traceback", r.stderr)
                self.assertIn(text.split()[0].strip("[]"), r.stderr)

    def test_uninstall_finishes_when_the_hooks_are_null(self):
        for hooks in ('{"hooks": null}', "{}", '{"hooks": {"Stop": null}}', '{"hooks": {"Stop": [{"hooks": null}]}}', '{"hooks": {"Stop": [null]}}'):
            for settings in (None, "[paths]\n[paths]\n"):
                with self.subTest((hooks, settings)):
                    self.assertEqual(self.tilth("init", "--apply").returncode, 0)
                    (self.codex / "hooks.json").write_text(hooks)
                    if settings:
                        (self.codex / "tilth.toml").write_text(settings)
                    r = self.tilth("uninstall", "--apply")
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertEqual((self.codex / "hooks.json").read_text(), hooks)      # nothing of ours in it, so not touched
                    self.assertNotIn("memory", (self.codex / "rules" / "default.rules").read_text())
                    self.assertFalse((self.codex / "tilth-managed.json").exists())
                    (self.codex / "tilth.toml").unlink(missing_ok=True)
                    (self.codex / "hooks.json").unlink()

    def test_hooks_that_are_null_are_no_hooks(self):
        for hooks in ('{"hooks": null}', '{"hooks": {"Stop": null}}', '{"hooks": {"Stop": [null]}}'):
            with self.subTest(hooks):
                (self.codex / "hooks.json").write_text(hooks)
                r = self.tilth("init", "--apply")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("codex-hook stop", json.dumps(json.loads((self.codex / "hooks.json").read_text())["hooks"]["Stop"]))

    def test_every_setting_there_is_may_be_written_as_it_stands_in_the_defaults(self):
        import ast
        tree = ast.parse((ROOT / "src/tilth/config.py").read_text())
        defaults = next(ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign) and n.targets[0].id == "DEFAULTS")

        def lines(table, where=""):
            flat = [f"{k} = {json.dumps(v)}" for k, v in table.items() if not isinstance(v, dict) and v is not None]
            yield from ([f"[{where}]"] if where else []) + flat
            for k, v in table.items():
                if isinstance(v, dict):
                    yield from lines(v, f"{where}.{k}" if where else k)
        (self.codex / "tilth.toml").write_text("\n".join(lines(defaults)) + "\n")
        r = self.tilth("config", "get", "paths.secret_files")
        self.assertEqual((r.returncode, r.stderr), (0, ""))


if __name__ == "__main__":
    unittest.main()
