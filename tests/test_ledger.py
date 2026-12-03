"""When the agent is asked whether to cross, and what a full window leads to."""
import datetime as dt
import io
import json
import tempfile
import unittest
from pathlib import Path
from contextlib import redirect_stdout
from unittest.mock import patch

import suite_config  # noqa: F401  (before tilth: the suite never reads this machine's config)
from tilth.loam import crossing
from tilth.loam import codex as L

TID = "01a0e0f6-9708-7d63-af64-15748e034c6c"


class Ledger(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.rollout = root / f"rollout-2026-09-29T00-00-00-{TID}.jsonl"
        self.asked = root / "asked.json"
        self.patches = [patch.object(L, "STATE", root),
                        patch.object(L, "DECISIONS", root / "decisions.jsonl"),
                        patch.object(L, "hammer", lambda *_: 219_640)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def window(self, n, context_window=258_400):
        t = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        self.rollout.write_text(json.dumps({"timestamp": t, "type": "event_msg", "payload": {
            "type": "token_count", "info": {"last_token_usage": {"input_tokens": n},
                                           "model_context_window": context_window}}}) + "\n")

    def ledger(self):
        return json.loads(self.asked.read_text()).get(TID)

    def test_asks_once_per_mark(self):
        self.window(125_000)
        self.assertIsNotNone(L.question(self.rollout))
        self.assertIsNone(L.question(self.rollout))

    def test_reads_current_model_window_and_asks_before_200k(self):
        self.window(186_000, context_window=220_000)
        self.assertEqual(L.window_size(self.rollout)[2], 220_000)
        self.assertIn("window is ~186k", L.question(self.rollout))
        self.assertEqual(self.ledger(), 180_000)

    def test_rotated_thread_asks_again(self):
        self.asked.write_text(json.dumps({TID: 220_000}))   # last asked at 220k, before the rotation
        self.window(57_000)                                  # after the rotation
        self.assertIsNone(L.question(self.rollout))
        self.assertEqual(self.ledger(), 0)
        self.window(121_000)                                 # grown back past the first mark
        self.assertIn("window is ~121k", L.question(self.rollout))
        self.assertEqual(self.ledger(), 120_000)

    def test_large_window_warns_again_after_180k(self):
        self.asked.write_text(json.dumps({TID: 180_000}))
        self.window(580_000, context_window=828_400)
        with patch.object(L, "hammer", lambda *_: 704_140):
            warning = L.question(self.rollout)
            self.assertIn("window is ~580k", warning)
            self.assertIn("reads the whole window again", warning)
            self.assertEqual(self.ledger(), 560_000)
            self.assertIsNone(L.question(self.rollout))

    def test_late_warning_uses_recent_meter_on_current_model(self):
        self.asked.write_text(json.dumps({TID: 180_000}))
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        def count(n, percent):
            return {"timestamp": now, "type": "event_msg", "payload": {
                "type": "token_count", "info": {"last_token_usage": {"input_tokens": n},
                "model_context_window": 828_400}, "rate_limits": {
                    "primary": {"used_percent": percent, "resets_at": 12345}}}}
        rows = [{"type": "turn_context", "payload": {"model": "gpt-6-astra", "effort": "high"}},
                count(240_000, 20), count(240_000, 22.6), count(580_000, 28.9)]
        self.rollout.write_text("".join(json.dumps(row) + "\n" for row in rows))
        with patch.object(L, "hammer", lambda *_: 704_140):
            warning = L.question(self.rollout)
        self.assertIn("five-hour usage limit", warning)
        self.assertIn("roughly 63%", warning)
        self.assertEqual(self.ledger(), 560_000)

    def test_without_recent_usage_no_cost_is_claimed(self):
        self.asked.write_text(json.dumps({TID: 180_000}))
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        rows = [{"type": "turn_context", "payload": {"model": "gpt-6-luna", "effort": "medium"}}]
        for n in (570_000, 580_000):
            rows.append({"timestamp": now, "type": "event_msg", "payload": {
                "type": "token_count", "info": {"last_token_usage": {"input_tokens": n},
                "model_context_window": 828_400}, "rate_limits": {
                    "primary": {"used_percent": 1, "resets_at": 12345}}}})
        self.rollout.write_text("".join(json.dumps(row) + "\n" for row in rows))
        with patch.object(L, "hammer", lambda *_: 704_140):
            warning = L.question(self.rollout)
        self.assertNotIn("%", warning)

    def test_meter_discards_previous_model_and_reset(self):
        rows = [{"type": "turn_context", "payload": {"model": "astra", "effort": "high"}}]
        def count(percent, reset):
            return {"type": "event_msg", "payload": {"type": "token_count",
                    "info": {"last_token_usage": {"input_tokens": 240_000}},
                    "rate_limits": {"primary": {"used_percent": percent,
                                                "resets_at": reset}}}}
        rows.extend([count(20, 1), count(23, 1),
                     {"type": "turn_context", "payload": {"model": "sol", "effort": "medium"}},
                     count(23.4, 1), count(23.8, 1)])
        self.rollout.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.assertIsNone(L.recent_meter_rate(self.rollout))
        rows.append(count(1, 2))
        self.rollout.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.assertIsNone(L.recent_meter_rate(self.rollout))

    def test_partial_shrink_keeps_lower_marks(self):
        self.asked.write_text(json.dumps({TID: 220_000}))
        self.window(165_000)                                 # shrank below 200k, still past 165k
        self.assertIsNone(L.question(self.rollout))
        self.assertEqual(self.ledger(), 165_000)
        self.window(201_000)
        self.assertIsNotNone(L.question(self.rollout))

    def test_jitter_under_a_mark_does_not_reask(self):
        self.window(122_000)
        L.question(self.rollout)
        self.window(118_000)                                 # a few k under: not a rotation
        self.assertIsNone(L.question(self.rollout))
        self.window(123_000)
        self.assertIsNone(L.question(self.rollout))
        self.assertEqual(self.ledger(), 120_000)


class CompactionWarning(unittest.TestCase):
    def test_large_configured_limit_does_not_claim_auto_compaction_is_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.toml").write_text("model_auto_compact_token_limit = 1000000\n")
            with patch.object(L, "SESSIONS", root / "sessions"):
                self.assertEqual(L.hammer(258_400), 219_640)
                self.assertEqual(L.hammer(128_000), 108_800)
                self.assertEqual(L.marks_for(258_400), [120_000, 150_000, 165_000, 180_000])
                self.assertLess(L.marks_for(128_000)[-1], L.hammer(128_000))
                self.assertGreaterEqual(L.hammer(258_400) - L.marks_for(258_400)[-1], 35_000)
                warning = L.hammer_words(258_400)
        self.assertIn("Somewhere past ~219k this window is full", warning)

    def test_the_agent_is_told_what_will_really_happen(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(L, "ALLOW_AUTO", Path(tmp) / "auto-compact.allow"), \
             patch.object(L, "SESSIONS", Path(tmp) / "sessions"), patch("tilth.run.failed", lambda t: t == "gave-up"):
            with patch.dict("os.environ", {"TILTH_RUN": ""}):          # plain codex
                self.assertIn("Codex then compacts it", L.hammer_words(258_400))
                with patch.dict(L.HOUSE, {"popup": True}):
                    self.assertIn("can approve", L.hammer_words(258_400))
            with patch.dict("os.environ", {"TILTH_RUN": "1"}):
                self.assertIn("Tilth moves the work to a new window", L.hammer_words(258_400, "t"))
                self.assertNotIn("approve", L.hammer_words(258_400, "t"))
                self.assertIn("Codex then compacts it", L.hammer_words(258_400, "gave-up"))

    def test_raised_window_keeps_cost_marks_and_speaks_cost(self):
        """With the window raised to a model's large maximum, compaction is far off. The
        marks stay where cost puts them, and the words say why to move early."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.toml").write_text("model_auto_compact_token_limit = 1000000\n")
            with patch.object(L, "SESSIONS", root / "sessions"):
                self.assertEqual(L.marks_for(828_400),
                                 [120_000, 150_000, 165_000, 180_000,
                                  280_000, 380_000, 480_000, 560_000])
                self.assertEqual(L.marks_for(400_000),
                                 [120_000, 150_000, 165_000, 180_000, 280_000])
                self.assertTrue(L.far_from_compaction(828_400))
                self.assertFalse(L.far_from_compaction(258_400))
                words = L.hammer_words(828_400)
        self.assertIn("far off", words)


class DeclineAutoCompaction(unittest.TestCase):
    """Codex's automatic compaction is declined at PreCompact and a crossing requested
    instead, when someone is there to approve it."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "loam.on").write_text("")
        self.root, self.requested = root, []
        rollout = root / f"rollout-2026-09-29T00-00-00-{TID}.jsonl"
        rollout.write_text("")
        self.patches = [patch.object(L, "STATE", root), patch.object(L, "SWITCH", root / "loam.on"),
                        patch.object(L, "LOG", root / "deliveries.jsonl"),
                        patch.object(L, "HANDOFF", root / "handoff.md"),
                        patch.object(L, "ALLOW_AUTO", root / "auto-compact.allow"),
                        patch.object(L, "find_rollout", lambda ev: rollout),
                        patch.object(L, "window_size", lambda p: (226_000, 0.1, 258_400)),
                        patch.object(L, "residue", lambda p, n: f"handoff {n}"),
                        patch.object(L.loam_rotate, "pending_request", lambda *a: None),
                        patch.object(L.loam_rotate, "plan", lambda p: {"report": {"id": "abc"}}),
                        patch.object(L.loam_rotate, "request",
                                     lambda p, want, past_trigger=False: self.requested.append((want, past_trigger))
                                     or f"Requested (plan {want}, ~60k).\nmore"),
                        patch.dict(L.HOUSE, {"popup": True})]      # someone is there to approve
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def run_hook(self, trigger):
        out = io.StringIO()
        with patch.object(L, "hook_input", lambda: {"trigger": trigger, "session_id": TID}), redirect_stdout(out):
            L.precompact()
        return out.getvalue()

    def stages(self):
        f = self.root / "deliveries.jsonl"
        return [json.loads(l)["stage"] for l in f.read_text().splitlines()] if f.exists() else []

    def test_auto_is_declined_and_a_rotation_requested(self):
        out = json.loads(self.run_hook("auto"))
        self.assertIs(out["continue"], False)
        self.assertIn("declined at ~226k", out["stopReason"])
        self.assertIn("Requested (plan abc", out["stopReason"])
        self.assertEqual(self.requested, [("abc", True)])  # True: the window is past its compaction trigger
        self.assertEqual(self.stages(), ["compaction-declined"])
        self.assertFalse((self.root / "handoff.md").exists())

    def test_with_nobody_there_codex_compacts_and_the_work_goes_on(self):
        with patch.dict(L.HOUSE, {"popup": False}), patch.dict("os.environ", {"TILTH_RUN": ""}):
            self.assertEqual(self.run_hook("auto"), "")
        self.assertEqual(self.requested, [])
        self.assertEqual(self.stages(), ["prepared"])

    def test_waiting_request_is_not_filed_twice(self):
        with patch.object(L.loam_rotate, "pending_request", lambda *a: {"id": "abc"}):
            out = json.loads(self.run_hook("auto"))
        self.assertIs(out["continue"], False)
        self.assertEqual(self.requested, [])

    def test_manual_compact_still_goes_through(self):
        self.assertEqual(self.run_hook("manual"), "")
        self.assertEqual(self.stages(), ["prepared"])

    def test_the_allow_file_lets_codex_compact(self):
        (self.root / "auto-compact.allow").write_text("")
        self.assertEqual(self.run_hook("auto"), "")
        self.assertEqual(self.stages(), ["prepared"])


if __name__ == "__main__":
    unittest.main()
