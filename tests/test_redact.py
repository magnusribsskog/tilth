"""What is archived is the raw rollout: JSON, where a line break is the two characters \\n. A key at the start of a line
is therefore preceded by the letter n, and the filter has to see it all the same (found by Gemini, 2026-12-19)."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import suite_config  # noqa: F401
from tilth.loam import rotate

SK = "sk-proj-" + "Ab3dEf6hIj9kLm2nOp5qRs8t" * 2
KEYS = [SK, "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8", "AKIA" + "IOSFODNN7EXAMPLE",
        "glpat-" + "a1B2c3D4e5F6g7H8i9J0", "xoxb-" + "123456789012-abcdefghij"]


def row(text):
    return json.dumps({"type": "function_call_output", "output": text})


class Redact(unittest.TestCase):
    def gone(self, text, secrets, vals=()):
        body, hits = rotate.redact(row(text), list(vals))
        for s in secrets:
            self.assertNotIn(s, body)
            self.assertNotIn(json.dumps(s)[1:-1], body)
        self.assertGreaterEqual(hits, len(secrets))
        json.loads(body)   # still a row

    def test_keys_wherever_they_stand_on_a_line(self):
        for before in ("", "the key is ", "first\n", "x\t", "first\r\n", '"', "KEY=", "\x1b[32m", "\x1b[0m", "\x1b[1;32m", "\x00"):
            for key in KEYS:
                with self.subTest(before=before, key=key[:5]):
                    self.gone(before + key + "\nrest", [key])

    def test_ordinary_words_stay(self):
        for text in ("risk-assessment-of-the-whole-project", "a disk-usage-report-for-the-nightly-backup", "task-list-for-tomorrow-morning-first-thing"):
            self.assertEqual(rotate.redact(row("first\n" + text), [])[0], row("first\n" + text))

    def test_bearer_in_any_case(self):
        for word in ("Bearer", "bearer", "BEARER"):
            self.gone(f"authorization: {word} abcdefghijklmnopqrstuvwxyz0123", ["abcdefghijklmnopqrstuvwxyz0123"])

    def test_known_values_as_json_writes_them(self):
        for v in ('back\\slash-and-more-text', 'a"quote-in-the-middle-of-it', "blåbær-og-mer-til-hele-dagen"):
            self.gone(f"cat .env\n{v}\n", [v], [v])

    def test_known_values_are_read_without_the_comment_behind_them(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "keys.env"
            f.write_text("A=plainvalue-0123456789 # production\nexport B='quoted # value-0123456789' # old\nC=hash#inside-0123456789\n# D=commented-out-0123456789\n")
            with patch.object(rotate, "ENV_FILES", [f]):
                vals = rotate.known_values()
        for v in ("plainvalue-0123456789", "quoted # value-0123456789", "hash#inside-0123456789"):
            self.assertIn(v, vals)
        self.assertFalse([v for v in vals if "commented-out" in v])


if __name__ == "__main__":
    unittest.main()
