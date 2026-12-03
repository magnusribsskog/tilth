"""The opening after a crossing: only what the window can show, then the files the
operator lists as [house] doors, each with what it describes. No instructions, no ages."""
import unittest
from unittest import mock

import suite_config  # noqa: F401  (before tilth: the suite never reads this machine's config)
from tilth.loam import rotate as lr


def dev(text):
    return {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": text}]}


MEM = dev("⟦loam memory · m-1 · undated · 1 exchanges · A⟧\nsaid\tx\t[aaaaaaaa]\n⟦/loam memory⟧")
SHELF = dev(lr.SHELF + "\n- m-2 · undated · y")
POINT = dev("⟦loam pointer · 2 aged exchange(s), not yet summarised⟧")
STUB = dev("[loam stub · turn 7 · 2 tool call(s), outputs elided. Exact originals: zcat ~/a/x.gz | sed -n '<line>p']")
PLAIN = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hello"}]}


def opening(body, doors=(), carry=False, in_place=None):
    with mock.patch.dict(lr.HOUSE, {"doors": [list(d) for d in doors]}):
        return lr.opening("abc123def456", "2026-10-08T18:41:59Z", "01a-src", body,
                          carry=carry, in_place=in_place)


class Opening(unittest.TestCase):
    def test_first_line_names_the_crossing_and_its_nonce(self):
        first = opening([PLAIN]).splitlines()[0]
        self.assertTrue(first.startswith("=== loam === nonce abc123def456 · "))   # Loam finds a crossing by this prefix
        self.assertIn("Tilth built this window from your previous one", first)

    def test_doors_come_from_the_config_and_only_from_there(self):
        o = opening([PLAIN], doors=[("~/a.md", "your stance"), ("~/b.md", "the project")])
        self.assertIn("Where to read more:\n- ~/a.md: your stance\n- ~/b.md: the project\n", o)
        self.assertNotIn("read more", opening([PLAIN]))

    def test_malformed_doors_are_refused_plainly(self):
        for bad in ("~/a.md", "", {}, {"a": "b"}, 0, False, [["a", "b", "c"]], [["ab"]], [["", "x"]], [[1, "x"]]):
            with mock.patch.dict(lr.HOUSE, {"doors": bad}), self.assertRaises(ValueError) as e:
                lr.doors()
            self.assertIn("house.doors", str(e.exception))

    def test_no_instructions_and_no_ages(self):
        o = opening([MEM, SHELF, POINT, STUB, PLAIN], doors=[("~/a.md", "x")], carry=True)
        for banned in ("recall", "search", "Checking is cheap", "min old", " h old", "should", "must", "Estimated"):
            self.assertNotIn(banned, o)

    def test_it_claims_only_what_the_body_holds(self):
        bare = opening([PLAIN])
        for absent in ("loam memory", "pointer", "shelf", "stub", "carry note"):
            self.assertNotIn(absent, bare)
        full = opening([MEM, SHELF, POINT, STUB, PLAIN], carry=True)
        for present in ("⟦loam memory⟧ blocks are short summaries of older exchanges.",
                        "The ⟦loam pointer⟧ list names older exchanges that are no longer in the window.",
                        "The loam shelf lists older memory blocks, one line each.",
                        "A [loam stub] stands for the output of old commands, and names the archive file that has it.",
                        "Your carry note is below."):
            self.assertIn(present, full)
        self.assertIn("It may end with a turn that was not finished.", bare)
        self.assertNotIn("last item", bare)   # a claim that breaks when a new item arrives

    def test_a_mention_is_not_a_presence(self):
        talk = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "the ⟦loam memory blocks and the shelf"}]}
        self.assertNotIn("loam memory⟧", opening([talk]))

    def test_in_place_names_its_receipt_not_a_new_thread(self):
        o = opening([PLAIN], in_place="~/state/inplace-receipts/t-n.json")
        self.assertIn("Tilth rewrote this window", o.splitlines()[0])
        self.assertIn("Thread 01a-src, rewritten in place", o)
        self.assertIn("Recorded in ~/state/inplace-receipts/t-n.json", o)
        self.assertNotIn("rotations.jsonl", o)


if __name__ == "__main__":
    unittest.main()
