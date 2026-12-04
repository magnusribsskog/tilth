"""Loam memory: words horizon, memory blocks, shelf, fading stubs, whole-turn budget.
No network: the writer model and the audit are replaced where a test needs them."""
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import suite_config  # noqa: F401  (before tilth: the suite never reads this machine's config)
from tilth.loam import blocks as mem
from tilth.loam import rotate as loam
from test_inplace import THREAD, SEGMENT, event, message, write_rollout


def turn(tid, user, reply, tools=0, out_size=10):
    rows = [event("event_msg", {"type": "task_started", "turn_id": tid}),
            event("response_item", message("user", user))]
    for k in range(tools):
        rows += [event("response_item", {"type": "function_call", "name": "shell", "call_id": f"{tid}-{k}",
                                         "arguments": json.dumps({"cmd": f"echo {k}"})}),
                 event("response_item", {"type": "function_call_output", "call_id": f"{tid}-{k}",
                                         "output": "x" * out_size})]
    rows += [event("response_item", message("assistant", reply)),
             event("event_msg", {"type": "task_complete", "turn_id": tid})]
    return rows


def injected(items):
    header = loam.with_provenance("=== loam === nonce previous · test", items)
    return [event("response_item", it) for it in [header, *items]]


class Loam2(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.root = root
        (root / "live.md").write_text("live state")
        words = root / "words"
        # These fixtures exercise the block-writing mode, so it is switched on here
        # whatever the configuration says.
        self.patches = [patch.dict(loam.tc.CONF["ripen"], {"enabled": True}),
                        patch.object(loam, "LIVE", root / "live.md"),
                        patch.object(loam, "CARRY", root / "absent"),
                        patch.object(loam, "WORDS", words),
                        patch.object(loam, "WORDS_INDEX", words / "INDEX.jsonl"),
                        patch.object(loam, "WORDS_OFF", root / "words-horizon.off"),
                        patch.object(loam, "MEMORY", words / "memory"),
                        patch.object(loam, "BLOCKS", words / "memory" / "blocks.jsonl"),
                        patch.object(loam, "WORDS_HIGH", 300),
                        patch.object(loam, "WORDS_LOW", 150),
                        patch.object(loam, "ROTATIONS", root / "rotations.jsonl"),  # never the live log
                        patch.object(loam, "known_values", lambda: [])]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def rollout(self, rows, name=None):
        path = self.root / (name or f"rollout-2026-09-29T07-03-26-{THREAD}_{SEGMENT}.jsonl")
        write_rollout(path, rows)
        return path

    def history(self, n=12):
        rows = []
        for i in range(n):
            rows += turn(f"t{i}", f"Ada asks thing {i} " + "w" * 120, f"Node answers {i} " + "v" * 120)
        return self.rollout(rows)

    def fake_block(self, keys):
        records, rs = mem.records_for(keys)
        k = next(iter(records))
        return {"id": "m-abc123", "keys": keys, "span": "a to b",
                "block": f"⟦loam memory · m-abc123 · a to b · {len(keys)} exchanges · Ada⟧\n"
                         f"said\tAda asked things.\t[{k}]\n⟦/loam memory · verbatim: loam recall <key>⟧",
                "shelf": "things asked", "source_toks": 100, "block_toks": 30,
                "gate": {"first_audit": {}, "repaired": 0, "dropped": 0}}

    def test_plan_ages_oldest_writes_nothing(self):
        p = loam.plan(self.history())
        self.assertTrue(p["aging"])
        self.assertIn("fallback", p)
        self.assertEqual(loam.text_of(p["items"][0]["content"]), loam.PENDING)
        self.assertFalse(loam.WORDS.exists())                      # planning never writes

    def test_finalize_writes_record_then_block_then_layout(self):
        path = self.history()
        p = loam.plan(path)
        with patch.object(mem, "make_block", self.fake_block):
            prep = loam.prepare(p, THREAD)
        self.assertFalse(loam.memory_blocks())                    # not in the cache before the switch
        items = loam.assemble(p, prep)
        loam.commit(prep, THREAD)
        self.assertIn("m-abc123", prep["what"])
        self.assertTrue(loam.text_of(items[0]["content"]).startswith(loam.FENCE))
        self.assertNotIn(loam.PENDING, [loam.text_of(it.get("content")) for it in items])
        self.assertEqual(len(loam.memory_blocks()), 1)
        self.assertEqual(stat.S_IMODE(os.stat(loam.BLOCKS).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(loam.WORDS).st_mode), 0o700)
        # the record behind the block is there, verbatim
        key = p["aging"][0]["key"]
        self.assertIn("Ada asks thing 0", mem.recall(key[:8]))
        self.assertIn("said\tAda asked things.", mem.recall("m-abc123"))

    def test_rejected_block_defers_aging(self):
        p = loam.plan(self.history())
        with patch.object(mem, "make_block", lambda keys: {"rejected": "validation failed twice"}):
            prep = loam.prepare(p, THREAD)
        items = loam.assemble(p, prep)
        loam.commit(prep, THREAD)
        self.assertIn("deferred", prep["what"])
        texts = [loam.text_of(it.get("content")) for it in items]
        self.assertIn("Ada asks thing 0 " + "w" * 120, texts)     # still verbatim
        self.assertFalse(loam.memory_blocks())

    def test_assemble_refuses_a_block_for_other_exchanges(self):
        p = loam.plan(self.history())
        with self.assertRaises(RuntimeError):
            loam.assemble(p, {"keys": ["nope"], "block": {}})

    def test_retry_is_idempotent_on_the_record(self):
        path = self.history()
        p = loam.plan(path)
        loam.age_words(p)
        n = loam.lines_in(Path(p["aging"][0]["file"]))
        again = loam.plan(path)
        self.assertEqual(loam.age_words(again), 0)
        self.assertEqual(loam.lines_in(Path(p["aging"][0]["file"])), n)

    def test_off_switch_never_ages(self):
        loam.WORDS_OFF.write_text("")
        p = loam.plan(self.history())
        self.assertFalse(p["aging"])
        self.assertIn("off", p["report"]["aging_note"])

    def test_layout_shelves_and_folds(self):
        loam.MEMORY.mkdir(parents=True)
        for i in range(6):
            mem.register({"id": f"m-{i:06d}", "keys": [], "span": f"day{i} to day{i}",
                          "block": f"{loam.FENCE} · m-{i:06d}⟧\n" + "said\tx\t[aaaaaaaa]\n" * 20,
                          "shelf": f"topic {i}"}, THREAD)
        size = loam.toks(loam.memory_blocks()[0]["block"])
        with patch.object(loam, "BLOCK_BUDGET", size * 2), patch.object(loam, "SHELF_BUDGET", 30):
            items, info = loam.memory_layout()
        self.assertEqual(info["blocks"], 2)
        self.assertEqual(info["shelved"], 4)
        self.assertGreater(info["folded"], 0)
        shelf = loam.text_of(items[0]["content"])
        self.assertTrue(shelf.startswith(loam.SHELF))
        self.assertIn("found by search", shelf)
        self.assertIn("m-000005", loam.text_of(items[-1]["content"]))   # newest block last

    def test_carried_memory_is_replaced_not_duplicated(self):
        loam.MEMORY.mkdir(parents=True)
        mem.register({"id": "m-000001", "keys": [], "span": "a to b",
                      "block": f"{loam.FENCE} · m-000001⟧\nsaid\tx\t[aaaaaaaa]", "shelf": "t"}, THREAD)
        carried, _ = loam.memory_layout()
        rows = injected(carried)
        rows += turn("t1", "hello", "hi")
        p = loam.plan(self.rollout(rows))
        fenced = [it for it in p["items"] if loam.text_of(it.get("content")).startswith(loam.FENCE)]
        self.assertEqual(len(fenced), 1)

    @patch.object(loam, "TARGET", 0)            # only the newest turn whole, so t0 is stubbed
    def test_stub_fades_after_one_rotation(self):
        rows = turn("t0", "run these", "done", tools=3)
        p1 = loam.plan(self.rollout(rows + turn("t1", "next", "ok")))
        stubs = [it for it in p1["items"] if loam.text_of(it.get("content")).startswith("[loam stub")]
        self.assertTrue(stubs and "outputs elided" in loam.text_of(stubs[0]["content"]))
        rows2 = injected(p1["items"]) + turn("t2", "later", "fine")
        p2 = loam.plan(self.rollout(rows2, "rollout-2026-09-29T08-00-00-" + THREAD + ".jsonl"))
        faded = [loam.text_of(it["content"]) for it in p2["items"]
                 if loam.text_of(it.get("content")).startswith("[loam stub")]
        self.assertTrue(any("faded" in f and "sed -n '" in f and "<line>" not in f for f in faded))
        self.assertEqual(len(faded[0].splitlines()), 1)

    @patch.object(loam, "TARGET", 0)            # only the newest turn whole, so older ones are stubbed
    def test_a_carried_exchange_takes_its_date_from_its_own_stub(self):
        """An exchange that has crossed once comes back with no timestamp, and its pointer
        line would read "undated". Its stub still names the turn, and the turn's time."""
        def at(rows, stamp):
            return [{**r, "timestamp": stamp} for r in rows]
        rows = at(turn("t0", "run these " + "w" * 400, "done " + "v" * 400, tools=2), "2026-11-04T06:23:44Z")
        rows += at(turn("t1", "just words " + "w" * 400, "no tools here " + "v" * 400), "2026-11-05T09:00:00Z")
        rows += at(turn("t2", "newest", "ok"), "2026-11-06T10:00:00Z")
        with patch.object(loam, "WORDS_HIGH", 10 ** 9):                       # nothing ages at the first crossing
            p1 = loam.plan(self.rollout(rows))
        self.assertFalse(p1["aging"])
        rows2 = injected(p1["items"])
        for i in range(3):
            rows2 += at(turn(f"n{i}", f"later {i} " + "w" * 400, f"reply {i} " + "v" * 400), "2026-11-07T08:00:00Z")
        p2 = loam.plan(self.rollout(rows2, "rollout-2026-11-07T08-00-00-" + THREAD + ".jsonl"))
        aged = {e["first"][0][:9]: e for e in p2["aging"]}
        self.assertEqual(aged["run these"]["source"], "injected")
        self.assertEqual(aged["run these"]["start"], "2026-11-04T06:23:44", "dated by the stub it carries")
        self.assertIsNone(aged["just word"]["start"], "no stub, no date: never a guessed one")
        self.assertIn("### exchange " + aged["run these"]["key"] + " · 2026-11-04T06:23:44", aged["run these"]["text"])

    def carried_then_aged(self):
        """A second-window rollout whose oldest carried exchange holds a dated stub."""
        def at(rows, stamp):
            return [{**r, "timestamp": stamp} for r in rows]
        rows = at(turn("t0", "run these " + "w" * 400, "done " + "v" * 400, tools=2), "2026-11-04T06:23:44Z")
        rows += at(turn("t1", "newest", "ok"), "2026-11-06T10:00:00Z")
        with patch.object(loam, "TARGET", 0), patch.object(loam, "WORDS_HIGH", 10 ** 9):
            p1 = loam.plan(self.rollout(rows))
        rows2 = injected(p1["items"])
        for i in range(3):
            rows2 += at(turn(f"n{i}", f"later {i} " + "w" * 400, f"reply {i} " + "v" * 400), "2026-11-07T08:00:00Z")
        return self.rollout(rows2, "rollout-2026-11-07T08-00-00-" + THREAD + ".jsonl")

    def old_entry(self, path):
        """The oldest aged entry as the code before stub dating planned it."""
        with patch.object(loam, "stub_start", lambda items: None):
            e = loam.plan(path)["aging"][0]
        self.assertIsNone(e["start"])
        self.assertIn("undated, carried by an earlier rotation", e["text"])
        return e

    def intent(self, e):
        import hashlib
        sha = hashlib.sha256(e["text"].encode()).hexdigest()
        loam.WORDS.mkdir(parents=True, exist_ok=True)
        loam._append(loam.WORDS_INDEX, json.dumps({**{x: e[x] for x in loam.RECEIPT}, "sha": sha,
                                                   "stage": "writing", "t": loam.now()}) + "\n")
        return sha

    def check_recovered(self, path, e, sha):
        import hashlib
        p = loam.plan(path)                                   # the new code, stub dating on
        again = p["aging"][0]
        self.assertEqual((again["key"], again["start"], again["text"]), (e["key"], None, e["text"]),
                         "an existing receipt is rebuilt as it was promised")
        loam.age_words(p)                                     # must complete, not refuse
        r = loam.receipts()[e["key"]]
        self.assertEqual((r["stage"], r["sha"], r["start"]), ("written", sha, None))
        a, b = r["lines"]
        text = "".join(Path(r["file"]).read_text().splitlines(True)[a - 1:b])
        self.assertEqual(hashlib.sha256(text.encode()).hexdigest(), sha, "the words on disk are the promised bytes")
        self.assertIn("run these", mem.recall(e["key"][:8]))

    def test_an_unfinished_write_from_before_stub_dating_completes_no_body(self):
        path = self.carried_then_aged()
        e = self.old_entry(path)
        sha = self.intent(e)                                  # crashed after the intent, before any text
        self.check_recovered(path, e, sha)

    def test_an_unfinished_write_from_before_stub_dating_completes_body_written(self):
        path = self.carried_then_aged()
        e = self.old_entry(path)
        sha = self.intent(e)
        loam._append(Path(e["file"]), e["text"])              # crashed after the text, before the final receipt
        self.check_recovered(path, e, sha)

    def test_a_completed_receipt_from_before_stub_dating_keeps_its_bytes(self):
        import hashlib
        path = self.carried_then_aged()
        with patch.object(loam, "stub_start", lambda items: None):
            loam.age_words(loam.plan(path))
        before = {k: (r["sha"], r["start"], r["lines"]) for k, r in loam.receipts().items()}
        files = {f: f.read_bytes() for f in loam.WORDS.glob("*.md")}
        p = loam.plan(path)
        self.assertTrue(all(x["done"] for x in p["aging"]))
        self.assertEqual(loam.age_words(p), 0)
        self.assertEqual({k: (r["sha"], r["start"], r["lines"]) for k, r in loam.receipts().items()}, before)
        self.assertEqual({f: f.read_bytes() for f in loam.WORDS.glob("*.md")}, files)
        for e in p["aging"]:
            self.assertEqual(hashlib.sha256(e["text"].encode()).hexdigest(), before[e["key"]][0])

    def test_a_stub_made_from_carried_tool_pairs_gives_no_date(self):
        self.assertIsNone(loam.stub_start([loam.dev("[loam stub · turn carried · 2 tool call(s), outputs elided. x]")]))
        self.assertIsNone(loam.stub_start([message("user", "[loam stub · turn 2026-11-04T06:23:44 · quoted by a person]")]))
        self.assertEqual(loam.stub_start([message("user", "hi"),
                                          loam.dev("[loam stub · turn 2026-11-04T06:23:44 · 1 tool call(s), faded. x]")]),
                         "2026-11-04T06:23:44")

    def test_whole_turn_keeps_latest_pairs_within_budget(self):
        t = {"start": "2026-09-29T00:00:00", "done": True,
             "items": [(n, ev["payload"]) for n, ev in enumerate(turn("t0", "go", "done", tools=10, out_size=4000), 1)
                       if ev["type"] == "response_item"]}
        with patch.object(loam, "WHOLE_BUDGET", 5000):
            out = loam.whole_budgeted(t, "a.gz")
        outs = [it for it in out if it.get("type") == "function_call_output"]
        self.assertTrue(0 < len(outs) < 10)
        self.assertEqual(outs[-1]["call_id"], "t0-9")                  # the latest stays
        self.assertLessEqual(loam.toks(out), 5000 + 400)
        self.assertTrue(any(loam.text_of(it.get("content")).startswith("[loam stub") for it in out))
        calls = {it["call_id"] for it in out if it.get("type") == "function_call"}
        self.assertEqual(calls, {it["call_id"] for it in outs})         # still paired

    def test_quotes_carry_the_records_exact_characters(self):
        records = {"aaaaaaaa": "#### user\nAda said \"it's our money\" and   meant it,\nthen left.\n"}
        curly = "quote\tAda: “it’s our money”\t[aaaaaaaa]"
        self.assertFalse(mem.validate([curly], records)[0])              # strict: typography differs
        fixed = mem.exact_quotes([curly], records)[0]
        self.assertIn("it's our money", fixed)
        self.assertTrue(mem.validate([fixed], records)[0])
        spaced = 'quote\tAda: "and meant it"\t[aaaaaaaa]'
        self.assertIn("and   meant it", mem.exact_quotes([spaced], records)[0])     # the record's spacing
        across = 'quote\tAda: "meant it, then left"\t[aaaaaaaa]'
        self.assertFalse(mem.validate(mem.exact_quotes([across], records), records)[0])  # spans a line break
        wrong = 'quote\tAda: "it is our money"\t[aaaaaaaa]'
        self.assertFalse(mem.validate(mem.exact_quotes([wrong], records), records)[0])   # the words differ

    def test_stance_says_secrets_are_redacted(self):
        self.assertIn("verbatim (secrets redacted)", loam.STANCE)

    def test_validator(self):
        records = {"aaaaaaaa": "#### user\nAda said the sky is green today.\n"}
        ok, _ = mem.validate(['quote\tAda: "the sky is green"\t[aaaaaaaa]'], records)
        self.assertTrue(ok)
        for bad in ['quote\tAda: "the sky is blue"\t[aaaaaaaa]',
                    'said\tAda spoke.\t[bbbbbbbb]',
                    'said Ada spoke without a key']:
            self.assertFalse(mem.validate([bad], records)[0], bad)
        self.assertTrue(mem.validate(['said\tx\t[aaaaaaaa aaaaaaaa]'], records)[0])


if __name__ == "__main__":
    unittest.main()
