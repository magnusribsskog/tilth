"""When a turn has really ended (rotate.turn_open), and what a stopped one leaves behind."""
import suite_config                                         # noqa: F401  first: the suites' own config
import fcntl
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tilth.loam import rotate as lr

T = "01a00000-0000-7000-8000-000000000001"


def ev(kind, **kw):
    return {"type": "event_msg", "payload": {"type": kind, "turn_id": "t1", **kw}}


def item(role, text):
    return {"type": "response_item", "payload": {"type": "message", "role": role,
            "content": [{"type": "output_text" if role == "assistant" else "input_text", "text": text}]}}


class Turns(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.path = self.d / f"rollout-2026-12-03T10-00-00-{T}.jsonl"
        p = mock.patch.object(lr, "CODEX_HOME", self.d)
        p.start()
        self.addCleanup(p.stop)

    def write(self, *rows, age=0):
        self.path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        os.utime(self.path, (time.time() - age,) * 2)

    def test_a_long_result_does_not_hide_an_open_turn(self):
        self.write(ev("task_started"), item("assistant", "x" * 3_000_000))
        self.assertTrue(lr.turn_open(self.path))
        self.write(ev("task_started"), item("assistant", "x" * 3_000_000), ev("task_complete"))
        self.assertFalse(lr.turn_open(self.path))

    def test_words_about_a_turn_are_not_a_turn(self):
        self.write(ev("task_started"), item("assistant", 'the log says "task_complete"'))
        self.assertTrue(lr.turn_open(self.path))

    def test_a_quiet_turn_is_open_while_codex_has_it_and_over_once_codex_is_gone(self):
        self.write(ev("task_started"), item("assistant", "a long build"), age=3600)
        self.assertFalse(lr.turn_open(self.path))
        (self.d / "thread-writer-locks").mkdir()
        with (self.d / "thread-writer-locks" / f"{T}.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertTrue(lr.turn_open(self.path))
        self.assertFalse(lr.turn_open(self.path))

    def test_a_cancelled_turn_that_codex_compacted_is_still_over(self):
        self.write(ev("task_started"), item("user", "go"), {"type": "compacted", "payload": {"replacement_history": []}},
                   item("assistant", "halfway"), ev("turn_aborted"))
        turns = lr.Window(self.path).turns
        self.assertEqual([t["done"] for t in turns], [True])
        self.assertEqual(len(turns[0]["items"]), 1)


if __name__ == "__main__":
    unittest.main()
