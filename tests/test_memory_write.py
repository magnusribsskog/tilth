"""The gated write layer (memory-write.el): entries and arguments that are easy to get
wrong (an empty property, a missing keyword or type), and the review every change to an
existing entry must carry."""
import gzip
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import suite_config  # noqa: F401  (before tilth: the suite never reads this machine's config)

ROOT = Path(__file__).resolve().parent.parent
ELISP = ROOT / "src/tilth/memory/memory-write.el"
REVIEW = ROOT / "src/tilth/memory/memory-review.el"
SHELF = """#+TITLE: Memory

* [1] Empty keywords
  :PROPERTIES:
  :CATEGORY: test
  :KEYWORDS:
  :CREATED:  2026-01-01
  :UPDATED:  2026-01-01
  :END:

  Body one.

* [2] Second
  :PROPERTIES:
  :CATEGORY: test
  :KEYWORDS: b
  :CREATED:  2026-01-02
  :UPDATED:  2026-01-02
  :END:

  Body two.
"""


@unittest.skipUnless(shutil.which("emacs"), "needs Emacs")
class ShelfCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        r = self.r = Path(self.tmp.name)
        self.org = r / "memory.org"
        self.org.write_text(SHELF)
        (r / "tilth.toml").write_text(f'[paths]\nstate = "{r}/state"\nmemory_org = "{self.org}"\n')
        self.env = {"PATH": os.environ["PATH"], "HOME": str(r), "CODEX_HOME": str(r / "codex"),
                    "TILTH_CONFIG": str(r / "tilth.toml"), "PYTHONPATH": "/elsewhere"}

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, *args):
        # Detached from any terminal: Emacs stops on SIGTTOU otherwise.
        return subprocess.run(["emacs", "--batch", "--load", str(ELISP), "--eval", "(memory-write-cli)", "--", *args],
                              env=self.env, capture_output=True, text=True, timeout=60,
                              stdin=subprocess.DEVNULL, start_new_session=True)

    def review(self, *args):
        r = subprocess.run(["emacs", "--batch", "--load", str(REVIEW), "--eval", "(memory-review-cli)", "--", *args],
                           env=self.env, capture_output=True, text=True, timeout=60,
                           stdin=subprocess.DEVNULL, start_new_session=True)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        return r.stdout

    def tag(self, id_, kw):
        return self.write("tag", id_, kw, "--review", self.review("tag", id_, kw))



class MemoryWrite(ShelfCase):
    def test_an_empty_property_keeps_the_next_line(self):
        r = self.tag("1", "alpha")
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        text = self.org.read_text()
        self.assertIn("  :KEYWORDS: alpha\n  :CREATED:  2026-01-01\n", text)

    def test_add_without_keywords_has_none(self):
        r = self.write("add", "No keywords", "test", "--body", "Just a body.")
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        self.assertIn("Added [3] No keywords", r.stdout)
        self.assertIn("  :KEYWORDS: \n", self.org.read_text())
        self.assertNotIn("--body", self.org.read_text())

    def test_a_write_keeps_the_previous_file_compressed(self):
        r = self.write("add", "Kept", "test", "kw", "--body", "Body.")
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        self.assertIn("Kept", self.org.read_text())
        (copy,) = self.r.rglob("memory-history/*.gz")
        self.assertEqual((copy.parent / ".gitignore").read_text(), "*\n")
        self.assertEqual(gzip.decompress(copy.read_bytes()).decode(), SHELF)
        self.assertEqual(copy.stat().st_mode & 0o777, 0o600)

    def test_nothing_is_written_where_git_could_pick_up_the_history(self):
        git = lambda *a: subprocess.run(["git", "-C", str(self.r), *a], capture_output=True, text=True, check=True).stdout
        git("init", "-q")
        d = self.r / "state/memory-history"; d.mkdir(parents=True)          # there already, without a .gitignore
        r = self.write("add", "Kept", "test", "kw", "--body", "Body.")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("is not ignored by git", r.stderr)
        self.assertEqual((self.org.read_text(), list(d.iterdir())), (SHELF, []))
        (d / ".gitignore").write_text("*\n"); (d / "old.gz").write_bytes(b"x")
        git("add", "-f", "state/memory-history/old.gz")                     # ignored, but tracked already
        r = self.write("add", "Kept", "test", "kw", "--body", "Body.")
        self.assertIn("holds files git tracks", r.stderr)
        self.assertEqual(self.org.read_text(), SHELF)

    def test_relate_without_a_type_writes_nothing(self):
        r = self.write("relate", "1", "2")
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        self.assertIn("usage: relate", r.stdout)
        self.assertEqual(self.org.read_text(), SHELF)

    def test_relate_with_a_type_still_writes(self):
        r = self.write("relate", "1", "2", "supports")
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        self.assertIn("  Relations:\n  - [2] Second  (supports)\n", self.org.read_text())

    def test_an_existing_pythonpath_does_not_hide_the_package(self):
        # tilth-conf prepends its own src to PYTHONPATH with path-separator; a
        # wrong separator would leave tilth unimportable and the write would fail.
        r = self.tag("2", "c")
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        self.assertIn(":KEYWORDS: b, c", self.org.read_text())



GATED = """#+TITLE: Memory

* [1] Kept
  :PROPERTIES:
  :CATEGORY: insight
  :KEYWORDS: a, b
  :CREATED:  2026-01-01
  :UPDATED:  2026-01-01
  :END:

  Node's first line.
  Second line.

  Relations:
  - [2] Other  (supports)

* [2] Other
  :PROPERTIES:
  :CATEGORY: test
  :KEYWORDS: b
  :CREATED:  2026-01-02
  :UPDATED:  2026-01-02
  :END:

  Body two.
"""


@unittest.skipUnless(shutil.which("emacs"), "needs Emacs")
class ReviewGate(ShelfCase):
    """update and tag must carry the exact diff the operator is asked to approve."""
    UPD = ["--category", "insight", "--keywords", "a, b, c", "--body", "A new body."]

    def setUp(self):
        super().setUp()
        self.org.write_text(GATED)

    def test_update_without_review_writes_nothing(self):
        r = self.write("update", "1", *self.UPD)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("requires --review", r.stderr)
        self.assertEqual(self.org.read_text(), GATED)

    def test_update_without_labels_writes_nothing(self):
        rev = self.review("update", "1", "--body", "A new body.")
        r = self.write("update", "1", "--body", "A new body.", "--review", rev)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--category and --keywords", r.stderr)
        self.assertEqual(self.org.read_text(), GATED)

    def test_the_review_shows_labels_and_keeps_relations(self):
        rev = self.review("update", "1", *self.UPD)
        self.assertIn("-Keywords: a, b\n+Keywords: a, b, c\n", rev)
        self.assertIn(" Category: insight\n", rev)
        self.assertIn("-Node’s first line.\n", rev)           # ' shown as ’, pasteable
        self.assertIn(" Relations:\n - [2] Other  (supports)", rev)  # context, not deleted
        self.assertNotIn("-Relations:", rev)
        self.assertNotIn("'", rev)

    def test_an_exact_review_writes_and_relations_survive(self):
        r = self.write("update", "1", *self.UPD, "--review", self.review("update", "1", *self.UPD))
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        text = self.org.read_text()
        self.assertIn(":KEYWORDS: a, b, c", text)
        self.assertIn("  A new body.\n\n  Relations:\n  - [2] Other  (supports)\n", text)

    def test_what_is_written_is_what_the_review_shows(self):
        self.org.write_text(GATED.replace("Relations:\n", "Relations: these are words\n\n  Relations:\n", 1))
        rev = self.review("update", "1", *self.UPD)
        self.assertIn("-Relations: these are words\n", rev)
        r = self.write("update", "1", *self.UPD, "--review", rev)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        self.assertNotIn("these are words", self.org.read_text())
        self.assertIn("  A new body.\n\n  Relations:\n  - [2] Other  (supports)\n", self.org.read_text())

    def test_no_memory_file_is_said_plainly(self):
        (self.r / "tilth.toml").write_text(f'[paths]\nstate = "{self.r}/state"\nmemory_org = ""\n')
        env = {**self.env, "PYTHONPATH": str(ROOT / "src")}
        for cmd in (["python3", "-m", "tilth.memory.ops", "list"],
                    ["emacs", "--batch", "--load", str(ELISP), "--eval", "(memory-write-cli)", "--", "tag", "1", "x"]):
            r = subprocess.run(cmd, env=env, cwd=self.r, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL, start_new_session=True)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("There is no memory file", r.stderr)

    def test_an_altered_review_writes_nothing(self):
        rev = self.review("update", "1", *self.UPD).replace("a, b, c", "a, b, c, d")
        r = self.write("update", "1", *self.UPD, "--review", rev)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.org.read_text(), GATED)

    def test_a_review_for_different_arguments_writes_nothing(self):
        rev = self.review("update", "1", *self.UPD)
        other = ["--category", "insight", "--keywords", "a, b, c", "--body", "Something else."]
        r = self.write("update", "1", *other, "--review", rev)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.org.read_text(), GATED)

    def test_a_stale_review_writes_nothing(self):
        rev = self.review("update", "1", *self.UPD)
        self.assertEqual(self.tag("1", "z").returncode, 0)         # the entry moves on
        after_tag = self.org.read_text()
        r = self.write("update", "1", *self.UPD, "--review", rev)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("changed since", r.stderr)
        self.assertEqual(self.org.read_text(), after_tag)

    def test_tag_without_review_writes_nothing(self):
        r = self.write("tag", "1", "zzz")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.org.read_text(), GATED)

    def test_tag_review_shows_the_keyword_change(self):
        rev = self.review("tag", "1", "zzz")
        self.assertIn("-Keywords: a, b\n+Keywords: a, b, zzz\n", rev)
        self.assertEqual(self.tag("1", "zzz").returncode, 0)
        self.assertIn(":KEYWORDS: a, b, zzz", self.org.read_text())

    def test_a_change_to_nothing_has_no_review(self):
        r = subprocess.run(["emacs", "--batch", "--load", str(REVIEW), "--eval", "(memory-review-cli)", "--",
                            "tag", "1", "a"], env=self.env, capture_output=True, text=True, timeout=60,
                           stdin=subprocess.DEVNULL, start_new_session=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Nothing would change", r.stderr)

    def shell(self, script):
        return subprocess.run(["bash", "-c", script], env=self.env, capture_output=True, text=True,
                              timeout=120, stdin=subprocess.DEVNULL, start_new_session=True)

    def test_shell_round_trip_by_substitution(self):
        # $ drops the diff's trailing newline; the writer must not care.
        r = self.shell(f"""rev=$(emacs --batch --load {REVIEW} --eval '(memory-review-cli)' -- tag 1 zzz)
emacs --batch --load {ELISP} --eval '(memory-write-cli)' -- tag 1 zzz --review "$rev" </dev/null""")
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        self.assertIn(":KEYWORDS: a, b, zzz", self.org.read_text())

    def test_round_trip_without_a_utf8_locale(self):
        self.env = {**self.env, "LANG": "C", "LC_ALL": "C"}
        self.assertEqual(self.tag("1", "zzz").returncode, 0)
        self.assertIn(":KEYWORDS: a, b, zzz", self.org.read_text())

    def test_shell_round_trip_pasted_in_single_quotes(self):
        # What the agent actually sends: the review pasted as one single-quoted word.
        rev = self.review("update", "1", *self.UPD)
        cmd = (f"emacs --batch --load {ELISP} --eval '(memory-write-cli)' -- update 1 "
               f"--category insight --keywords 'a, b, c' --body 'A new body.' --review '{rev}' </dev/null")
        r = self.shell(cmd)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        self.assertIn("  A new body.\n\n  Relations:", self.org.read_text())


if __name__ == "__main__":
    unittest.main()
