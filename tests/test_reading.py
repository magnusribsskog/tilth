"""The reading map in a stub: which lines of which
files a stubbed turn printed, said plainly not to have crossed, and kept when the
stub fades. Built from the calls alone, so the same items give the same bytes."""
import json
import sys
import unittest
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent.parent / "src"), str(Path(__file__).resolve().parent)]
import suite_config  # noqa: F401  (before tilth: the suite never reads this machine's config)
from tilth.loam import rotate as lr


def call(n, cmd):
    return (n, {"type": "function_call", "call_id": f"c{n}", "name": "exec_command",
                "arguments": json.dumps({"cmd": cmd})})


def out(n, text="Script completed\nOutput:\n..."):
    return (n + 1, {"type": "function_call_output", "call_id": f"c{n}", "output": text})


def turn(*cmds):
    items = []
    for i, c in enumerate(cmds):
        items += [call(10 * i, c), out(10 * i)]
    return {"start": "2026-10-08T10:20:10", "items": items}


BOOK = "/home/user/library/gogol-the-mantle-and-other-stories.txt"
GOGOL = turn(f"sed -n '1,120p' {BOOK}", f"sed -n '116,145p' {BOOK}; rg -n '^CHAPTER' {BOOK}",
             f"sed -n '365,600p' {BOOK}", f"sed -n '600,850p' {BOOK}", f"wc -l {BOOK}")


def text(item):
    return lr.text_of(item["content"])


class ReadingMap(unittest.TestCase):
    def test_ranges_of_one_file_are_merged(self):
        s = text(lr.stub(GOGOL, "a.jsonl.gz"))
        self.assertIn(lr.READ_LINE + f"{BOOK} lines 1–145, 365–850", s)
        self.assertTrue(s.startswith("[loam stub · turn 2026-10-08T10:20:10 · 5 tool call(s), outputs elided."))

    def test_no_map_when_nothing_was_read(self):
        s = text(lr.stub(turn("git status", "python3 -m unittest", "cat a | grep x", "cat > f <<EOF"), "a.jsonl.gz"))
        self.assertNotIn(lr.READ_LINE, s)

    def test_only_output_that_reached_the_window(self):
        rm = lr.reading_map([(call(0, c)[1], out(0)[1]) for c in (
            "head -n 40 a.py | wc -l", f"sed -n '1,5p' {BOOK} | grep q", "cat README.md",
            "cd x && sed -n '3,9p' y.md && head -20 q")])
        self.assertEqual(rm, lr.READ_LINE + "README.md whole · q lines 1–20 · y.md lines 3–9")

    def test_a_call_with_no_output_read_nothing(self):
        t = {"start": "x", "items": [call(0, f"sed -n '1,9p' {BOOK}")]}
        self.assertNotIn(lr.READ_LINE, text(lr.stub(t, "a.jsonl.gz")))

    def test_a_failed_call_read_nothing(self):
        # A requested range is not a read one.
        failed = [(call(0, f"sed -n '1,9p' {BOOK}")[1], out(0, "Script failed\nWall time 0.1 seconds\nOutput:\nboom")[1]),
                  (call(1, "cat README.md")[1], out(1, "Process exited with code 1\n")[1]),
                  (call(2, "head -n 5 a.py")[1], out(2, "aborted by user after 3s")[1])]
        self.assertIsNone(lr.reading_map(failed))

    def test_a_file_the_output_says_it_could_not_read_is_dropped(self):
        both = (call(0, f"sed -n '1,9p' /no/such.txt; sed -n '3,4p' {BOOK}")[1],
                out(0, "Script completed\nOutput:\nsed: can't read /no/such.txt: No such file or directory\nline3\nline4\n")[1])
        self.assertEqual(lr.reading_map([both]), lr.READ_LINE + f"{BOOK} lines 3–4")

    def test_codex_list_shaped_output_is_read_too(self):
        listed = json.dumps([{"type": "input_text", "text": "Script failed\nWall time 0.2 seconds\nOutput:\n"}])
        self.assertIsNone(lr.reading_map([(call(0, f"sed -n '1,9p' {BOOK}")[1], {"output": listed})]))
        ok = json.dumps([{"type": "input_text", "text": "Script completed\nWall time 0.2 seconds\nOutput:\nx"}])
        self.assertIsNotNone(lr.reading_map([(call(0, f"sed -n '1,9p' {BOOK}")[1], {"output": ok})]))

    def test_the_map_survives_the_fade(self):
        faded = text(lr.fade(lr.stub(GOGOL, "a.jsonl.gz")))
        self.assertIn("faded.", faded)
        self.assertTrue(faded.endswith(lr.READ_LINE + f"{BOOK} lines 1–145, 365–850"))
        self.assertIn("sed -n '0,41p'", faded)       # the span still comes from the call lines only

    def test_same_items_same_bytes(self):
        self.assertEqual(json.dumps(lr.stub(GOGOL, "a.jsonl.gz")), json.dumps(lr.stub(GOGOL, "a.jsonl.gz")))


if __name__ == "__main__":
    unittest.main()
