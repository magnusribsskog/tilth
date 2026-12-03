"""Session-start hooks (start.py): the entrypoint, the tools card, the compaction review."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import suite_config  # noqa: F401  (before tilth: the suite never reads this machine's config)

SRC = Path(__file__).resolve().parent.parent / "src"


class Start(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.r = Path(self.tmp.name)
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.r), "TILTH_CONFIG": str(self.r / "tilth.toml"),
                    "PYTHONUSERBASE": __import__("site").getuserbase(),
                    "PYTHONPATH": os.pathsep.join(filter(None, [os.environ.get("PYTHONPATH"), str(SRC)]))}

    def tearDown(self):
        self.tmp.cleanup()

    def config(self, paths: str = ""):
        # The Codex host notice is its own suite's (test_codex_host); these are about entry and tools.
        (self.r / "tilth.toml").write_text(f'[node]\nname = "Node"\n[people]\noperator = "Ada"\n'
                                           f'[doctor]\nnotify = false\n[paths]\n{paths}')

    def hook(self, event, source):
        r = subprocess.run([sys.executable, "-c", "from tilth.cli import entry; entry()", "codex-hook", event],
                           input=json.dumps({"source": source}), env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout.strip() else ""

    def test_a_path_setting_tilth_does_not_know_says_nothing(self):
        st = self.r / "extra" / "state"; st.mkdir(parents=True)
        self.config(f'extra = "{self.r / "extra"}"\n')
        (st / "alarm.md").write_text("old alarm")   # and what lies under it is not read
        self.assertEqual(self.hook("entry", "startup"), "")

    def test_nothing_configured_says_nothing(self):
        self.config()
        self.assertEqual(self.hook("entry", "startup"), "")

    def test_entry_on_startup_tools_on_every_start(self):
        (self.r / "ENTRY.md").write_text("You are Node.")
        (self.r / "TOOLS.md").write_text("say.py, room.py")
        self.config(f'entry = "{self.r}/ENTRY.md"\ntools = "{self.r}/TOOLS.md"\n')
        start = self.hook("entry", "startup")
        self.assertIn("=== from your operator (startup) ===\nYou are Node.", start)
        self.assertIn("=== your tools (startup) ===\nsay.py, room.py", start)
        resume = self.hook("entry", "resume")              # a crossing drops the tools' shape, not the name
        self.assertNotIn("from your operator", resume)
        self.assertIn("=== your tools (resume) ===", resume)
        self.assertEqual(self.hook("entry", "compact"), "")

    def test_a_missing_entry_file_is_said(self):
        self.config(f'entry = "{self.r}/gone.md"\n')
        self.assertIn("gone.md, is missing or can't be read. Check the path in tilth.toml.", self.hook("entry", "clear"))

    def test_compact_review_default_and_override(self):
        self.config()
        self.assertEqual(self.hook("compact-review", "compact"), "")             # off: nobody to wait for
        self.config('\n[start]\nrecap = true\n')
        self.assertEqual(self.hook("compact-review", "startup"), "")
        self.assertIn("Present Ada with a concise recap", self.hook("compact-review", "compact"))
        (self.r / "review.md").write_text("House rule: recap for Ada, and skip the essay.")
        self.config(f'compact_review = "{self.r}/review.md"\n')
        self.assertEqual(self.hook("compact-review", "compact"), "House rule: recap for Ada, and skip the essay.")


if __name__ == "__main__":
    unittest.main()
