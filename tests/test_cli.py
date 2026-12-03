"""The `tilth` command, run as a module against a temporary install."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import suite_config  # noqa: F401  (before tilth: the suite never reads this machine's config)

SRC = Path(__file__).resolve().parent.parent / "src"


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        r = Path(self.tmp.name)
        (r / "tilth.toml").write_text(f'[node]\nname = "Node"\n[paths]\nstate = "{r}/state"\nkey_file = "{r}/.env"\n')
        (r / ".env").write_text("OPENAI_API_KEY=sk-cli-test-secret\n"); (r / ".env").chmod(0o600)
        self.env = {"PATH": os.environ["PATH"], "HOME": str(r), "CODEX_HOME": str(r / "codex"),
                    "TILTH_CONFIG": str(r / "tilth.toml"), "TILTH_OFFLINE": "1",   # no release lookup
                    "PYTHONUSERBASE": __import__("site").getuserbase(),   # a temp HOME must not hide the user's packages
                    "PYTHONPATH": os.pathsep.join(filter(None, [os.environ.get("PYTHONPATH"), str(SRC)]))}

    def tearDown(self):
        self.tmp.cleanup()

    def tilth(self, *args):
        return subprocess.run([sys.executable, "-c", "from tilth.cli import entry; entry()", *args],
                              env=self.env, capture_output=True, text=True, timeout=60)

    def test_version_and_config(self):
        import tilth
        self.assertEqual(self.tilth("version").stdout.strip(), tilth.__version__)
        self.assertEqual(self.tilth("config", "get", "node.name").stdout.strip(), "Node")

    def test_unknown_hook_event_is_refused(self):
        r = self.tilth("codex-hook", "nonsense")
        self.assertEqual(r.returncode, 2)
        self.assertIn("deliver", r.stderr)

    def test_doctor_shows_the_flow_and_never_the_secret(self):
        with (Path(self.tmp.name) / "tilth.toml").open("a") as f:
            f.write("[ripen]\nenabled = true\n")                    # off, no text goes to either role
        r = self.tilth("doctor")
        self.assertIn("openai:gpt-6-luna", r.stdout)
        self.assertIn("OPENAI_API_KEY from", r.stdout)
        self.assertIn("(present)", r.stdout)
        self.assertIn("use the same provider", r.stdout)  # Luna writes and audits by default
        self.assertNotIn("sk-cli-test-secret", r.stdout + r.stderr)

    def test_selfcheck_covers_every_module_and_every_cli_route(self):
        # selfcheck imports a list of modules: the list must cover what the CLI can reach.
        import ast, sys
        sys.path.insert(0, str(SRC))
        from tilth import cli
        mods = set(cli.selfcheck_modules())
        on_disk = {"tilth." + str(p.relative_to(SRC / "tilth").with_suffix("")).replace("/", ".").replace(".__init__", "")
                   for p in (SRC / "tilth").rglob("*.py") if p.name not in ("__main__.py",)} - {"tilth.__init__"}
        on_disk = {m[:-len(".__init__")] if m.endswith(".__init__") else m for m in on_disk}
        self.assertEqual(on_disk - mods, set())
        routes = set()
        for node in ast.walk(ast.parse((SRC / "tilth/cli.py").read_text())):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("tilth"):
                routes |= {f"{node.module}.{a.name}" if node.module != "tilth" or a.name != "__version__" else node.module
                           for a in node.names}
        routes = {r for r in routes if r.count(".") >= 1 and not r.endswith(("entry", "main", "__version__"))}
        self.assertEqual({r for r in routes if r not in mods and r.rsplit(".", 1)[0] not in mods}, set(), routes)
        r = self.tilth("selfcheck")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "selfcheck ok"), r.stderr[-500:])

    def test_no_command_prints_the_usage(self):
        r = self.tilth()
        self.assertEqual(r.returncode, 2)
        self.assertIn("tilth codex-hook <event>", r.stdout)


if __name__ == "__main__":
    unittest.main()
