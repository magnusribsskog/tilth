"""Tilth-lite: with [loam] mode =
"lite" the crossing carries the dialogue verbatim and in order, keeps hook
text where it was, keeps recall hints only for the last 20 prompts, and drops tool
calls, their output, stubs, reasoning and the host's controls. Same snapshot,
sealed build twice, audit and read-back as full. Full stays the default."""
import json
import unittest
from pathlib import Path

import suite_config  # noqa: F401  (before tilth: the suite never reads this machine's config)
import test_crossing                         # its harness methods, not its tests
from test_inplace import message, event, write_rollout, THREAD, SEGMENT
from test_loam2 import turn

from tilth import config as tc
from tilth.loam import rotate as lr


def words(items):
    """Acceptance: the ordered (speaker, verbatim text) of every message of either side."""
    items = lr.restore_provenance(items)
    return [(it["role"], lr.text_of(it.get("content"))) for it in items
            if it.get("type") == "message" and (lr.is_human(it) or lr.is_agent(it))]


def dev(text):
    return message("developer", text)


class LiteFilter(unittest.TestCase):
    def test_the_rule_item_by_item(self):
        keep = [message("user", "Ada asks"), message("assistant", "I'll check, then answer."),
                dev("=== hint ===\n[4] a cue"), dev("=== your tools (resume) ==="),
                dev("⟦loam memory · m-abc123 · undated · 2 exchanges⟧\n…"), {"type": "compaction", "encrypted_content": "z"}]
        drop = [{"type": "function_call", "name": "shell", "call_id": "c", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "c", "output": "x"},
                {"type": "custom_tool_call", "call_id": "d", "input": "x"},
                {"type": "custom_tool_call_output", "call_id": "d", "output": "x"},
                {"type": "reasoning", "summary": [], "encrypted_content": "r"},
                {"type": "additional_tools"},
                dev("[loam stub · turn 2026-11-18T03:13:30 · 2 tool call(s), outputs elided."),
                dev("=== loam === nonce cccaae5a55c6 · an earlier header"), dev(lr.SHELF + "\nold shelf"),
                dev(lr.POINTER + " · old pointers⟧"), dev("<permissions instructions>\n…"),
                dev("You are Codex, an agent based on GPT-6."), dev("This is an incremental tools update."),
                message("user", "<environment_context>…"), message("user", "# AGENTS.md instructions"),
                message("assistant", "  ")]
        for it in keep:
            self.assertTrue(lr.lite_keeps(it), it)
        for it in drop:
            self.assertFalse(lr.lite_keeps(it), it)

    def test_cues_only_for_the_last_20_prompts(self):
        items = []
        for k in range(25):
            items += [message("user", f"prompt {k}"), dev(f"=== hint ===\ncue {k}"),
                      message("assistant", f"answer {k}")]
        out = lr.lite_body(items)
        cues = [lr.text_of(it["content"]) for it in out if it["role"] == "developer"]
        self.assertEqual(cues, [f"=== hint ===\ncue {k}" for k in range(5, 25)])
        self.assertEqual(words(out), words(items))                       # every prompt and answer stays

    def test_the_mode_is_full_unless_said_and_nothing_else_is_accepted(self):
        self.assertEqual(tc.loam_mode(), "full")
        self.assertEqual(tc.DEFAULTS["loam"]["mode"], "full")
        for bad in ("Lite", "light", True, ""):
            with self.subTest(bad=bad):
                old = tc.CONF["loam"]["mode"]
                tc.CONF["loam"]["mode"] = bad
                try:
                    with self.assertRaises(ValueError):
                        tc.loam_mode()
                finally:
                    tc.CONF["loam"]["mode"] = old


class LiteCrossing(unittest.TestCase):
    """The whole sealed pipeline in lite mode, on a window with tools, reasoning,
    cues, an earlier crossing's header and stub, and a host control. Borrows the
    Crossing harness's methods, not its tests."""
    _C = test_crossing.Crossing
    tearDown, run_, snap, build, window, helper = _C.tearDown, _C.run_, _C.snap, _C.build, _C.window, _C.helper

    def setUp(self):
        self._C.setUp(self)
        with (self.root / "tilth.toml").open("a") as f:
            f.write('[loam]\nmode = "lite"\n')
        rows = [event("response_item", dev("=== loam === nonce 000000000000 · an earlier crossing")),
                event("response_item", dev("[loam stub · turn carried · 1 tool call(s), outputs elided.")),
                event("response_item", message("user", "carried words from before")),
                event("response_item", message("assistant", "carried answer"))]
        for i in range(4):
            t = turn(f"t{i}", f"Ada asks {i}", f"Node answers {i}", tools=2)
            t.insert(2, event("response_item", dev(f"=== hint ===\ncue {i}")))
            t.insert(3, event("response_item", dev("<permissions instructions>\nhost")))
            t.insert(-1, event("response_item", {"type": "reasoning", "summary": [], "encrypted_content": "r"}))
            rows += t
        write_rollout(self.rollout, rows)

    def package(self, name="c1"):
        out, _ = self.snap(name)
        self.build(out)                                   # build_twice: same bytes or it fails
        return out, self.window(out)

    def test_the_dialogue_crosses_verbatim_and_nothing_else_of_the_work(self):
        out, items = self.package()
        b = json.loads((out / "build.json").read_text())
        self.assertEqual((b["report"]["mode"], b["selection"]["mode"]), ("lite", "lite"))
        src = [json.loads(l)["payload"] for l in self.rollout.read_text().splitlines()
               if l.strip() and json.loads(l).get("type") == "response_item"]
        self.assertEqual(words(items), words(src))
        body = items[2:]
        self.assertTrue(lr.text_of(items[0]["content"]).startswith("=== loam ==="))   # this crossing's own header
        texts = [lr.text_of(it.get("content")).lstrip() for it in body if it.get("type") == "message"]
        self.assertFalse(any(t.startswith(("=== loam ===", "[loam stub", "<permissions")) for t in texts))
        self.assertFalse(any(it.get("type") != "message" for it in body))   # no calls, outputs or reasoning
        self.assertEqual([t for t in texts if t.startswith("=== hint")],
                         [f"=== hint ===\ncue {i}" for i in range(4)])   # in place, all within 20
        v = json.loads(self.helper(f"print(json.dumps(crossing.audit(Path({str(out)!r}))))"))
        self.assertEqual((v["result"], v["reasons"]), ("pass", []))

    def test_a_second_crossing_adds_only_the_new_turns(self):
        out, first = self.package()
        new = self.root / f"codex/sessions/rollout-2026-10-07T10-00-00-{THREAD}_{SEGMENT}-2.jsonl"
        rows = [event("response_item", it) for it in first]
        rows += turn("v", "loam: verifying this window before the switch. Reply with just: ok", "ok")
        rows += turn("n", "And one more.", "Here.", tools=1)
        write_rollout(new, rows)
        self.rollout = new
        _, second = self.package("c2")
        self.assertEqual(words(second), words(first) + [
            ("user", "loam: verifying this window before the switch. Reply with just: ok"), ("assistant", "ok"),
            ("user", "And one more."), ("assistant", "Here.")])
        heads = [it for it in second if lr.text_of(it.get("content", "")).lstrip().startswith("=== loam ===")]
        self.assertEqual(len(heads), 1)                   # the earlier header is replaced, never stacked
        self.assertFalse(any(lr.text_of(it.get("content", "")).lstrip().startswith("[loam stub") for it in second))
        hooks = lambda xs: [it for it in lr.restore_provenance(xs)[2:] if not (lr.is_human(it) or lr.is_agent(it))]
        self.assertEqual(hooks(second), hooks(first))     # hook items carried once, unchanged



class LiteOrderAndAudit(unittest.TestCase):
    """Items keep the order the rollout has them in, not the one Window groups them into,
    and the audit refuses any added, missing, moved or stale item. 22 prompts, each with a
    cue, a carried memory block and a hook note, and a user item written outside a turn."""
    _C = test_crossing.Crossing
    tearDown, run_, snap, build, window, helper = _C.tearDown, _C.run_, _C.snap, _C.build, _C.window, _C.helper

    def setUp(self):
        self._C.setUp(self)
        with (self.root / "tilth.toml").open("a") as f:
            f.write('[loam]\nmode = "lite"\n')
        rows = [event("response_item", dev("⟦loam memory · m-aaaaaa · undated · 2 exchanges⟧\nold block")),
                event("response_item", dev("loam: your window is a hook note"))]
        for i in range(22):
            t = turn(f"t{i}", f"Ada asks {i}", f"Node answers {i}", tools=1)
            t.insert(2, event("response_item", dev(f"=== hint ===\ncue {i}")))
            rows += t
            if i == 3:                                   # written outside a turn, after a completed one
                rows.append(event("response_item", message("user", "an aside after turn 3")))
        write_rollout(self.rollout, rows)
        self.out, _ = self.snap()
        self.build(self.out)

    def chronological(self):
        return [json.loads(l)["payload"] for l in self.rollout.read_text().splitlines()
                if l.strip() and json.loads(l).get("type") == "response_item"]

    def check(self, body_expr):
        code = (f"out = Path({str(self.out)!r}); meta = json.loads((out / 'in/meta.json').read_text())\n"
                "b = json.loads((out / 'build.json').read_text()); items = json.loads((out / 'package.json').read_text())\n"
                "body = lr.marked_body(items[0], items[1:])[1:]\n"
                f"body = {body_expr}\n"
                "print(json.dumps(crossing.lite_checks(out, meta, b['selection'], body)))")
        return json.loads(self.helper(code))

    def test_an_item_outside_a_turn_keeps_its_place(self):
        items = self.window(self.out)
        self.assertEqual(words(items), words(self.chronological()))
        said = [t for _, t in words(items)]
        self.assertLess(said.index("Node answers 3"), said.index("an aside after turn 3"))
        self.assertLess(said.index("an aside after turn 3"), said.index("Ada asks 4"))

    def test_the_cue_boundary_is_the_last_20_prompts(self):
        texts = [lr.text_of(it["content"]) for it in self.window(self.out)[2:] if it.get("role") == "developer"]
        cues = [t for t in texts if t.startswith("=== hint")]
        self.assertEqual(cues, [f"=== hint ===\ncue {i}" for i in range(3, 22)])   # 23 prompts: the aside counts
        block = "⟦loam memory · m-aaaaaa · undated · 2 exchanges⟧\nold block"
        self.assertIn(lr.carried_data(block), self.window(self.out)[2:])
        self.assertNotIn(block, texts)
        self.assertIn("loam: your window is a hook note", texts)

    def test_the_true_body_passes(self):
        self.assertEqual(self.check("body"), [])

    def test_the_audit_holds_on_anything_left_out_moved_or_stale(self):
        cases = {
            "a carried memory block left out": "[i for i in body if not lr.text_of(i.get('content')).startswith('⟦loam memory')]",
            "a hook note left out": "[i for i in body if not lr.text_of(i.get('content')).startswith('loam: your window')]",
            "two items swapped": "body[:2][::-1] + body[2:]",
            "a stale cue let back in": "[lr.lite_body.__globals__['clean']({'type': 'message', 'role': 'developer', "
                                       "'content': [{'type': 'input_text', 'text': '=== hint ===\\ncue 0'}]})] + body",
        }
        for what, expr in cases.items():
            with self.subTest(what):
                reasons = self.check(expr)
                self.assertTrue(any("not the frozen window's lite sequence" in r for r in reasons), reasons)


if __name__ == "__main__":
    unittest.main()
