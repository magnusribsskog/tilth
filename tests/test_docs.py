"""The manuals must not drift from the code.

- Every config section in DEFAULTS has a row in OPERATOR.md's table.
- Every `tilth loam <cmd>` and `tilth memory <cmd>` that NODE.md tells the
  agent to run is a command the CLI dispatches. The node acts on its manual,
  so a renamed command must fail here, not in the agent's window.
"""
import re
import unittest
from pathlib import Path

import suite_config  # noqa: F401  (before tilth: the suite never reads this machine's config)

ROOT = Path(__file__).resolve().parent.parent
DOCS, SRC = ROOT / "docs", ROOT / "src" / "tilth"


def dispatched(source: str) -> set[str]:
    """Command words a dispatcher compares against: cmd == "x", args[:1] == ["x"], cmd in ("x", "y")."""
    words = set(re.findall(r'cmd == "([a-z-]+)"', source))
    words |= set(re.findall(r'args\[:1\] == \["([a-z-]+)"\]', source))
    for group in re.findall(r'cmd in \(([^)]*)\)', source):
        words |= set(re.findall(r'"([a-z-]+)"', group))
    return words


class Docs(unittest.TestCase):
    def test_every_config_section_is_in_the_operator_table(self):
        import sys
        sys.path.insert(0, str(ROOT / "src"))
        from tilth import config
        table = (DOCS / "OPERATOR.md").read_text()
        missing = [s for s in config.DEFAULTS if f"| `[{s}]` |" not in table]
        self.assertEqual(missing, [], "add a row to OPERATOR.md's Configuration table")

    def test_every_command_the_node_manual_names_exists(self):
        node = (DOCS / "NODE.md").read_text()
        loam = dispatched((SRC / "loam" / "codex.py").read_text())
        memory = dispatched((SRC / "cli.py").read_text())
        named = re.findall(r"tilth (loam|memory) ([a-z-]+)", node)
        self.assertTrue(named, "NODE.md names no commands: the pattern is stale")
        wrong = sorted({f"tilth {g} {c}" for g, c in named if c not in (loam if g == "loam" else memory)})
        self.assertEqual(wrong, [], "NODE.md names commands the CLI does not dispatch")

    def test_the_node_manual_describes_pointer_only_crossings(self):
        node = (DOCS / "NODE.md").read_text()
        self.assertIn("⟦loam pointer⟧", node)                    # what an install gets with [ripen] off
        self.assertIn("`recall` it before you rely on it", node)


if __name__ == "__main__":
    unittest.main()
