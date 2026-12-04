"""`tilth loam pack` and the pointer lines' first words."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import suite_config  # noqa: F401  (before tilth: the suite never reads this machine's config)
from tilth.loam import codex, rotate as lr


def human(text):
    return {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}


class Pack(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.carry, self.live = d / "carry.md", d / "live.md"
        self.allow = d / "auto-compact.allow"
        self.patches = [mock.patch.object(lr, "CARRY", self.carry), mock.patch.object(lr, "LIVE", self.live),
                        mock.patch.object(codex, "ALLOW_AUTO", self.allow),
                        mock.patch.object(codex, "window_size", lambda path: None)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def test_without_a_carry_note_it_offers_the_template(self):
        out = codex.pack(None)
        self.assertIn("No carry note yet", out)
        self.assertIn("## The next move", out)

    def test_notes_cross_whole_however_long(self):
        long_note = "# Carry\n" + "\n".join(f"promise {i}: keep the whole of this line" for i in range(600))
        self.assertGreater(len(long_note.encode()), 2 * codex.CAP)
        self.carry.write_text(long_note)
        self.live.write_text("unsure whether the viewer was launched")
        out = codex.pack(None)
        self.assertIn(long_note, out, "a crossing has no cap: the note is shown as it will cross")
        self.assertIn("promise 599: keep the whole of this line", out)
        self.assertIn(f"## Your carry note ({len(long_note.encode())} B)", out)
        self.assertIn("unsure whether the viewer was launched", out)
        for banned in ("dropped for the cap", "OVER THE CAP", "CLIPPED", "TRIMMED", "before the compaction",
                       "min old", " h old", "may be stale", "loam_codex.py"):
            self.assertNotIn(banned, out)

    def test_it_matches_the_notes_carried_after_the_header(self):
        self.carry.write_text("carry text\nsecond line")
        self.live.write_text("live text")
        header, notes = lr.window({"report": {"thread": "t"}, "live": lr.live_md()[0]}, [],
                                  "n0", "2026-11-10T00:00:00Z", "a.gz", Path("x"))
        head = lr.text_of(header["content"])
        self.assertEqual(notes["role"], "assistant")
        out = codex.pack(None)
        for piece in ("carry text\nsecond line", "live text"):
            self.assertNotIn(piece, head)
            self.assertIn(piece, lr.text_of(notes["content"]))
            self.assertIn(piece, out)

    def test_it_says_what_comes_back_after_a_compaction(self):
        self.carry.write_text("carry text")
        out = codex.pack(None)
        self.assertIn("When Codex compacts this window, Tilth saves a shorter handoff", out)
        self.assertIn("tilth loam preview", out)
        with mock.patch.dict("os.environ", {"TILTH_RUN": "1"}):
            self.assertIn("After a /compact by hand, Tilth saves", codex.pack(None))
            self.allow.write_text("")                      # Codex always compacts here
            self.assertIn("When Codex compacts this window", codex.pack(None))


class FirstWords(unittest.TestCase):
    """Where another program carries messages to the agent, each starts with an envelope
    line: who → whom, and perhaps an id. A pointer line should quote the message, not its
    envelope. With [house] marks configured, only a line that starts with one of them and
    follows that grammar is an envelope (envelope_pattern in loam/rotate.py)."""

    def setUp(self):
        self.patch = mock.patch.object(lr, "ENVELOPE", lr.envelope_pattern(["✏️", "🎩"]))
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    def first(self, text):
        return lr.first_lines({"items": [human(text)]})

    def test_every_marked_envelope_gives_way_to_the_words(self):
        for env in ("✏️ → 🗝️",
                    "✏️ → 🗝️ · 🎩 reads along",
                    "✏️ → 🗝️ · 🎩 reads along · id 7a1a29c64c",
                    "✏️ → 🗝️ · 🎩 reads along · id 7a1a29c64c · re 02754ddb2d",
                    "✏️ → 🗝️ · id 7a1a29c64c · re 02754ddb2d",
                    "🎩 → room (🎩 🗝️ ✏️)",
                    "✏️ → room (🎩 🗝️ ✏️) · id 0a60b39111"):
            with self.subTest(env=env):
                self.assertEqual(self.first(env + "\nNode, first: the messenger is fixed."),
                                 [env.split()[0] + " Node, first: the messenger is fixed."])

    def test_prose_with_an_arrow_stays_the_first_words(self):
        for line in ("A → B (C D)",
                     "A → B",
                     "plan → build · then test",
                     "✏️ → B (C D)",                                  # an audience belongs to the room only
                     "✏️ → 🗝️ · a note that is not a field",
                     "✏️ → 🗝️ · id not-hex",
                     "✏️ → 🗝️ · id 7a1a29c64c · re 02754ddb2d · id 7a1a29c64c · re 02754ddb2d",
                     "the plan → the build · and then a long sentence that is plainly words"):
            with self.subTest(line=line):
                self.assertEqual(self.first(line + "\nThis is the second line."), [line])

    def test_a_lone_envelope_is_all_there_is(self):
        env = "✏️ → 🗝️ · 🎩 reads along · id 7a1a29c64c · re 02754ddb2d"
        self.assertEqual(self.first(env), [env])

    def test_without_marks_the_old_expression_stands(self):
        self.assertIs(lr.envelope_pattern([]), lr.ENVELOPE_LOOSE)
        self.assertEqual(lr.ENVELOPE_LOOSE.pattern, r"^(\S+)\s*→\s*\S+(?: · .{0,40})?$")
        with mock.patch.object(lr, "ENVELOPE", lr.ENVELOPE_LOOSE):
            self.assertEqual(self.first("✏️ → 🗝️ · 🎩 reads along\nhello"), ["✏️ hello"])
            self.assertEqual(self.first("A → B (C D)\nsecond"), ["A → B (C D)"])


if __name__ == "__main__":
    unittest.main()
