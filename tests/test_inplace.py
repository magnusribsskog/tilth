"""Focused checks for same-ID planning and recovery guards."""
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import suite_config  # noqa: F401  (before tilth: the suite never reads this machine's config)
from tilth.loam import inplace as inplace
from tilth.loam import rotate as loam


THREAD = "01a0eb8b-ce74-7101-a369-fcd2fe194dd4"
SEGMENT = "01a0eb8b-dcf7-7cf1-9628-b35f80029d1a"


def message(role, text):
    return {"type": "message", "role": role,
            "content": [{"type": "input_text" if role != "assistant" else "output_text",
                         "text": text}]}


def event(kind, payload):
    return {"type": kind, "timestamp": "2026-09-29T00:00:00Z", "payload": payload}


def write_rollout(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def isolated(root, live):
    """Every path plan() reads, inside root. One left out would be read from this
    machine's live install: its words, receipts or block cache."""
    from contextlib import ExitStack
    stack = ExitStack()
    words = root / "words"
    for name, value in [("LIVE", live), ("CARRY", root / "absent"), ("WORDS", words),
                        ("WORDS_INDEX", words / "INDEX.jsonl"), ("WORDS_OFF", root / "words-horizon.off"),
                        ("MEMORY", words / "memory"), ("BLOCKS", words / "memory" / "blocks.jsonl")]:
        stack.enter_context(patch.object(loam, name, value))
    return stack


class InplaceTests(unittest.TestCase):
    def test_thread_id_uses_first_uuid_in_segmented_rollout(self):
        path = Path(f"rollout-2026-09-29T07-03-26-{THREAD}_{SEGMENT}.jsonl")
        self.assertEqual(loam.thread_id(path), THREAD)

    def test_repeated_plan_preserves_injected_dialogue_and_restubs_carried_tools(self):
        # A tool call and its output, once carried, become a stub at the next crossing;
        # the stub names their exact lines in that rollout's archive.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            live = root / "live.md"
            live.write_text("live state")
            first = root / f"rollout-2026-09-29T07-03-26-{THREAD}_{SEGMENT}.jsonl"
            injected = [message("developer", "=== loam === old header"),
                        message("user", "Ada said blue."),
                        message("assistant", "Node said amber."),
                        {"type": "function_call", "name": "example", "call_id": "x", "arguments": "{}"},
                        {"type": "function_call_output", "call_id": "x", "output": "evidence"}]
            rows = [event("response_item", item) for item in injected]
            rows += [event("event_msg", {"type": "task_started", "turn_id": "turn-1"}),
                     event("response_item", message("user", "new turn")),
                     event("response_item", message("assistant", "new answer")),
                     event("event_msg", {"type": "task_complete", "turn_id": "turn-1"})]
            write_rollout(first, rows)
            with isolated(root, live):
                one = loam.plan(first)
                texts = [loam.text_of(item.get("content")) for item in one["items"]]
                self.assertIn("Ada said blue.", texts)
                self.assertIn("Node said amber.", texts)
                self.assertNotIn("=== loam === old header", texts)
                self.assertEqual(sum(it.get("type", "").endswith(("call", "call_output")) for it in one["items"]), 0)
                carried = [t for t in texts if t.startswith("[loam stub · turn carried")]
                self.assertEqual(len(carried), 1)
                self.assertIn("example: {}", carried[0])
                self.assertIn("evidence", carried[0])                     # the outcome, inline
                self.assertIn("line 4–5", carried[0])                      # and where the originals are
                second = root / f"rollout-2026-09-29T07-04-00-{THREAD}_{SEGMENT}.jsonl"
                header = loam.with_provenance("=== loam === nonce first · test", one["items"])
                rows2 = [event("response_item", item) for item in [header, *one["items"]]]
                rows2 += [event("event_msg", {"type": "task_started", "turn_id": "turn-2"}),
                          event("response_item", message("user", "later turn")),
                          event("response_item", message("assistant", "later answer")),
                          event("event_msg", {"type": "task_complete", "turn_id": "turn-2"})]
                write_rollout(second, rows2)
                two = loam.plan(second)
                texts2 = [loam.text_of(item.get("content")) for item in two["items"]]
                self.assertIn("Ada said blue.", texts2)
                self.assertIn("Node said amber.", texts2)
                self.assertIn("new turn", texts2)
                self.assertIn("new answer", texts2)
                self.assertTrue(any(t.startswith("[loam stub · turn carried") and "faded" in t for t in texts2))

    def test_recovery_refuses_unpaired_tool_item(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rollout.jsonl"
            write_rollout(path, [event("response_item", {"type": "function_call",
                                                         "name": "example", "call_id": "orphan",
                                                         "arguments": "{}"})])
            with self.assertRaisesRegex(RuntimeError, "unpaired"):
                inplace.response_items(path)

    def test_plan_id_changes_when_injected_prefix_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            live = root / "live.md"
            live.write_text("live state")
            paths = []
            for i, word in enumerate(("first", "second")):
                path = root / f"rollout-2026-09-29T07-0{i}-00-{THREAD}_{SEGMENT}.jsonl"
                write_rollout(path, [
                    event("response_item", message("user", word)),
                    event("event_msg", {"type": "task_started", "turn_id": "turn"}),
                    event("response_item", message("assistant", "answer")),
                    event("event_msg", {"type": "task_complete", "turn_id": "turn"}),
                ])
                paths.append(path)
            with isolated(root, live):
                ids = [loam.plan(path)["report"]["id"] for path in paths]
            self.assertNotEqual(*ids)

    def test_mid_turn_compaction_clears_old_injection_and_keeps_continuation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / f"rollout-2026-09-29T07-00-00-{THREAD}.jsonl"
            write_rollout(path, [
                event("response_item", message("user", "stale before compaction")),
                event("event_msg", {"type": "task_started", "turn_id": "turn"}),
                event("response_item", message("assistant", "stale turn text")),
                event("compacted", {"replacement_history": [
                    {"type": "compaction", "summary": "carried summary"}]}),
                event("response_item", message("user", "continuation words")),
                event("response_item", message("assistant", "continuation answer")),
                event("event_msg", {"type": "task_complete", "turn_id": "turn"}),
            ])
            window = loam.Window(path)
            self.assertEqual(window.injected, [])
            self.assertEqual(len(window.turns), 1)
            self.assertTrue(window.turns[0]["done"])
            texts = [loam.text_of(item.get("content")) for _, item in window.turns[0]["items"]]
            self.assertEqual(texts, ["continuation words", "continuation answer"])

    def test_restore_refuses_new_turns(self):
        class FakeServer:
            def call(self, method, params, timeout=30):
                assert method == "thread/turns/list"
                return {"data": [{"id": "verification"}, {"id": "new-human-turn"}]}
        with tempfile.TemporaryDirectory() as tmp:
            receipt = Path(tmp) / "receipt.json"
            receipt.write_text(json.dumps({"stage": "verified", "thread": THREAD,
                                           "verification_turn": "verification"}))
            with self.assertRaisesRegex(RuntimeError, "later or missing turns"):
                inplace.restore(FakeServer(), receipt)


def dev(text):
    return {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": text}]}


HARNESS_ITEMS = ["<skills_instructions>\n## Skills old", "<multi_agent_role>\nworker", "<multi_agent_mode>x",
                 "<permissions instructions>\nold sandbox", "<model_switch>\nThe user was previously using",
                 "<collaboration_mode>plan</collaboration_mode>"]
HOOK_ITEMS = ["=== hint ===\n[3] a fragment", "=== note from Ben === hello",
               "loam: your window is ~182k", "<skills are not a tag here, prose"]


class HarnessFilter(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.live = self.root / "live.md"
        self.live.write_text("live")

    def tearDown(self):
        self.tmp.cleanup()

    def rollout(self, name, prefix, turn_dev):
        rows = [event("response_item", dev(t)) for t in prefix]
        rows += [event("event_msg", {"type": "task_started", "turn_id": "t1"}),
                 *[event("response_item", dev(t)) for t in turn_dev],
                 event("response_item", message("user", "Ada asks")),
                 event("response_item", message("assistant", "Node answers")),
                 event("event_msg", {"type": "task_complete", "turn_id": "t1"})]
        path = self.root / name
        write_rollout(path, rows)
        return path

    def carried(self, path):
        with isolated(self.root, self.live):
            return [loam.text_of(it.get("content")) for it in loam.plan(path)["items"] if it.get("role") == "developer"]

    def test_old_crossing_metadata_cannot_reappear_as_developer_text(self):
        legacy_header = "=== loam === nonce abc · previous crossing\n## Your carry note\nold note"
        legacy_block = loam.FENCE + " · m-old · archived summary⟧"
        legacy_stub = "[loam stub · turn carried · 1 tool call(s), faded. historical command]"
        path = self.rollout(f"rollout-{THREAD}.jsonl", [legacy_header, legacy_block, legacy_stub],
                            [legacy_header, legacy_stub, "Original developer context"])
        with isolated(self.root, self.live):
            full = loam.plan(path)["items"]
            with patch.dict(loam.tc.CONF["loam"], {"mode": "lite"}):
                lite = loam.plan(path)["items"]
        for items in (full, lite):
            self.assertNotIn(legacy_header, [loam.text_of(it["content"]) for it in items])
            self.assertIn(dev("Original developer context"), items)
            self.assertFalse(any(it["role"] == "developer" and
                                 loam.carried_data_text(it, legacy=True) for it in items))
        self.assertIn(loam.carried_data(legacy_block), lite)
        self.assertIn(loam.carried_data(legacy_stub), full)

    def test_harness_items_are_never_carried_hook_items_are(self):
        for t in HARNESS_ITEMS:
            self.assertTrue(loam.is_harness(dev(t)), t)
        for t in HOOK_ITEMS:
            self.assertFalse(loam.is_harness(dev(t)), t)
        path = self.rollout(f"rollout-2026-10-07T20-00-00-{THREAD}.jsonl", HARNESS_ITEMS + HOOK_ITEMS[:2],
                            HARNESS_ITEMS[3:] + HOOK_ITEMS[2:])
        got = self.carried(path)
        self.assertFalse([t for t in got if any(t.startswith(h[:12]) for h in HARNESS_ITEMS)], got)
        for t in HOOK_ITEMS:                       # both from the carried prefix and from a whole turn
            self.assertIn(t, got)

    def test_a_mode_change_across_two_crossings_carries_no_mode(self):
        one = self.rollout(f"rollout-2026-10-07T20-00-00-{THREAD}.jsonl",
                           ["<collaboration_mode>plan</collaboration_mode>"], [])
        first = self.carried(one)
        self.assertFalse([t for t in first if "collaboration_mode" in t])
        # the next thread: what crossing one carried, then a turn in which the mode changed
        two = self.rollout(f"rollout-2026-10-07T21-00-00-{THREAD}.jsonl", first,
                           ["<collaboration_mode>default</collaboration_mode>"])
        second = self.carried(two)
        self.assertFalse([t for t in second if "collaboration_mode" in t], second)   # neither the old nor the new


class Restub(HarnessFilter):
    """Carried tool pairs become a stub at the next crossing."""

    def plan_of(self, name, prefix_items, turns):
        rows = [event("response_item", it) for it in prefix_items]
        for tid, items, done in turns:
            rows.append(event("event_msg", {"type": "task_started", "turn_id": tid}))
            rows += [event("response_item", it) for it in items]
            if done:
                rows.append(event("event_msg", {"type": "task_complete", "turn_id": tid}))
        path = self.root / name
        write_rollout(path, rows)
        with isolated(self.root, self.live):
            return path, loam.plan(path)["items"]

    def lines(self, path, spec):
        a, b = spec
        return [json.loads(l)["payload"] for l in path.read_text().splitlines()[a - 1:b]]

    def test_two_crossings_then_a_third(self):
        big = "x" * 20000
        call = {"type": "function_call", "name": "shell", "call_id": "c1", "arguments": json.dumps({"cmd": "echo big"})}
        out = {"type": "function_call_output", "call_id": "c1", "output": big}
        # crossing 1: the newest turn is whole, its tool output with it
        _, one = self.plan_of(f"rollout-2026-10-07T20-00-00-{THREAD}.jsonl", [],
                              [("t1", [message("user", "run it"), call, out, message("assistant", "done")], True)])
        self.assertTrue(any(it.get("output") == big for it in one))
        # crossing 2: those items are carried; plus a hook item, a finished turn, and one still in progress
        hook = dev("=== hint ===\n[3] a fragment")
        call2 = {"type": "function_call", "name": "shell", "call_id": "c2", "arguments": json.dumps({"cmd": "ls live"})}
        out2 = {"type": "function_call_output", "call_id": "c2", "output": "file-a\nfile-b"}
        path2, two = self.plan_of(f"rollout-2026-10-07T21-00-00-{THREAD}.jsonl", [hook] + one,
                                  [("t2", [message("user", "next"), message("assistant", "ok")], True),
                                   ("t3", [message("user", "now"), call2, out2], False)])
        self.assertFalse(any(it.get("output") == big for it in two), "the carried output is gone")
        self.assertIn(loam.text_of(hook["content"]), [loam.text_of(it.get("content")) for it in two])
        stubs = [loam.text_of(it.get("content")) for it in two if loam.text_of(it.get("content")).startswith("[loam stub")]
        carried = next(t for t in stubs if "turn carried" in t)
        self.assertIn("echo big", carried)                      # the command survives
        self.assertIn("19 KB", carried)                         # and its outcome, by size (20000 B)
        n = [int(x) for x in re.search(r"line (\d+)–(\d+)", carried).groups()]
        self.assertEqual(self.lines(path2, (n[0], n[0]))[0], call)            # exact recall: the call
        self.assertEqual(self.lines(path2, (n[1], n[1]))[0]["output"], big)   # and its output
        live = next(t for t in stubs if "ls live" in t)                     # the in-progress task's evidence
        m = [int(x) for x in re.search(r"line (\d+)–(\d+)", live).groups()]
        self.assertEqual(self.lines(path2, (m[1], m[1]))[0]["output"], "file-a\nfile-b")
        # crossing 3: the carried stub fades to one line, and its range still resolves
        header = loam.with_provenance("=== loam === nonce second · test", two)
        path3, three = self.plan_of(f"rollout-2026-10-07T22-00-00-{THREAD}.jsonl", [header, *two],
                                    [("t4", [message("user", "again"), message("assistant", "ok")], True)])
        faded = [loam.text_of(it.get("content")) for it in three if "turn carried" in loam.text_of(it.get("content"))]
        self.assertEqual(len(faded), 1)
        self.assertIn("faded", faded[0])
        self.assertIn(f"sed -n '{n[0]},{n[1]}p'", faded[0])

if __name__ == "__main__":
    unittest.main()
