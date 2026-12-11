"""The crossing (tilth/loam/crossing.py): snapshot the window, build the new one from
the snapshot alone, audit it, switch. The same snapshot must always give the same bytes.
Every step runs as its own process against a temporary install (its own
tilth.toml, HOME and CODEX_HOME), never the live one."""
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import suite_config  # noqa: F401  (before tilth: the suite never reads this machine's config)
from test_inplace import THREAD, SEGMENT, event, message, write_rollout
from test_loam2 import turn

HERE = Path(__file__).resolve().parent
SRC = HERE.parent / "src"


class Crossing(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        r = self.root
        for d in ("home", "codex/sessions", "state", "archive", "box"):
            (r / d).mkdir(parents=True)
        (r / "tilth.toml").write_text(
            '[paths]\n'
            f'state = "{r}/state"\narchive = "{r}/archive"\n'
            'secret_files = []\n'
            f'[house]\nbox = "{r}/box"\n')
        (r / "state/live.md").write_text("live state")
        carry = r / "state/carry.md"
        carry.write_text("hold the floorboard")
        self.t0 = int(time.time()) - 59            # carry is 59 s old at as_of: "0 min"; any wall
        os.utime(carry, (self.t0, self.t0))        # clock read after the sleep would say "1 min"
        rows = []
        for i in range(4):
            rows += turn(f"t{i}", f"Ada asks {i}", f"Node answers {i}", tools=2)
        self.rollout = r / f"codex/sessions/rollout-2026-10-07T09-00-00-{THREAD}_{SEGMENT}.jsonl"
        write_rollout(self.rollout, rows)
        with self.rollout.open("a") as f:
            f.write('{"type": "event_msg", "payload": {"type": "task_sta')   # a line still being written
        self.env = {"PATH": os.environ["PATH"], "HOME": str(r / "home"), "CODEX_HOME": str(r / "codex"),
                    "TILTH_CONFIG": str(r / "tilth.toml"),
                    "PYTHONPATH": os.pathsep.join(filter(None, [os.environ.get("PYTHONPATH"), str(SRC)]))}

    def tearDown(self):
        for p in self.root.rglob("*"):
            if not p.is_symlink():
                p.chmod(0o700)
        self.tmp.cleanup()

    def run_(self, *args, ok=True):
        r = subprocess.run(["python3", "-m", "tilth.loam.crossing", *map(str, args)], env=self.env,
                           capture_output=True, text=True, timeout=300)
        if ok:
            self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def ripen(self, value):
        conf = self.root / "tilth.toml"
        conf.write_text(conf.read_text().split("[ripen]")[0] + f"[ripen]\nenabled = {value}\n")

    def snap(self, name="c1", **kw):
        out = self.root / "crossing" / name
        extra = [x for k, v in kw.items() for x in (f"--{k.replace('_', '-')}", v)]
        m = self.run_("snapshot", self.rollout, out, "--nonce", "a1b2c3d4e5f6", *extra).stdout.strip()
        return out, m

    def build(self, out, ok=True):
        r = self.run_("build", out, ok=ok)
        return r.stdout.strip() if ok else r

    def window(self, out):
        return json.loads((out / "package.json").read_text())

    def test_same_in_same_bytes_whatever_the_clock(self):
        out, _ = self.snap(as_of=self.t0 + 59)
        time.sleep(2)                               # past the minute boundary on the wall clock
        d1 = self.build(out)
        header, notes, *_ = self.window(out)
        self.assertEqual(header["role"], "developer")
        self.assertIn("nonce a1b2c3d4e5f6", header["content"][0]["text"])
        self.assertNotIn("live state", header["content"][0]["text"])
        self.assertEqual(notes["role"], "assistant")
        self.assertEqual(notes["content"][0]["type"], "output_text")
        text = notes["content"][0]["text"]
        self.assertIn("## Your carry note\n", text)
        self.assertNotIn("min old)\n", text.split("## live.md")[0])
        self.assertEqual(self.build(out), d1)
        self.assertEqual(hashlib.sha256((out / "package.json").read_bytes()).hexdigest(), d1)

    def test_marker_replies_survive_two_crossings_in_each_mode(self):
        from tilth.loam import rotate as lr

        config = self.root / "tilth.toml"
        original_config = config.read_text()
        replies = [marker + " is what I found." for marker in
                   (lr.FENCE + " · m-ghost9 · 2026 · 2 exchanges⟧", lr.POINTER,
                    lr.SHELF, lr.STUB_MARK, lr.NOTES)]
        for mode in ("full", "lite"):
            with self.subTest(mode=mode):
                config.write_text(original_config + f'\n[loam]\nmode = "{mode}"\n')
                rows = [row for i, reply in enumerate(replies)
                        for row in turn(f"t{i}", f"Ada asks {i}", reply, tools=2)]
                write_rollout(self.rollout, rows)
                for generation in range(2):
                    out, _ = self.snap(f"{mode}-{generation}")
                    self.build(out)
                    items = self.window(out)
                    verdict = json.loads(self.helper(f"print(json.dumps(crossing.audit(Path({str(out)!r}))))"))
                    self.assertEqual(verdict["result"], "pass", verdict["reasons"])
                    remembered = [lr.text_of(it.get("content")) for it in items if it["type"] == "message"]
                    self.assertEqual([text for text in remembered if text in replies], replies)
                    persisted = [event("response_item", dict(it, id=f"i{i}")) for i, it in enumerate(items)]
                    write_rollout(self.rollout, persisted + turn("next", "Another question", "Another reply"))

    def test_identical_reply_is_not_a_generated_item(self):
        from tilth.loam import rotate as lr

        notes = lr.carried_data(lr.NOTES + "\nMy handoff")
        same_words = message("assistant", lr.text_of(notes["content"]))
        header = lr.with_provenance("=== loam === nonce abc · test", [notes, same_words])
        items = json.loads(json.dumps([header, notes, same_words]))
        restored = lr.restore_provenance(items)
        self.assertEqual([lr.is_agent(it) for it in restored], [False, False, True])
        self.assertEqual(lr.lite_body(restored), [same_words])
        # An incomplete replacement history can't reassign the generated item's slot.
        self.assertEqual(lr.lite_body(lr.restore_provenance([header, same_words])), [same_words])

    def test_live_state_gone_build_unchanged(self):
        out, _ = self.snap()
        d1 = self.build(out)
        shutil.rmtree(self.root / "state")         # the install vanishes: in/ alone must suffice
        self.rollout.unlink()
        (self.root / "tilth.toml").unlink()
        self.assertEqual(self.build(out), d1)

    def test_the_prefix_stops_at_the_last_complete_line(self):
        out, _ = self.snap()
        meta = json.loads((out / "in/meta.json").read_text())
        self.assertEqual(meta["rollout"]["bytes"], self.rollout.read_bytes().rfind(b"\n") + 1)

    def test_the_clock_is_an_input(self):
        a, _ = self.snap("a", as_of=self.t0 + 59)
        b, _ = self.snap("b", as_of=self.t0 + 3600)
        self.assertNotEqual(self.build(a), self.build(b))
        head = self.window(b)[0]["content"][0]["text"]
        self.assertIn(time.strftime("· crossed %Y-%m-%dT%H:%M:%SZ", time.gmtime(self.t0 + 3600)), head)   # the clock, as a stamp
        self.assertNotIn(" old)", head)                                                                   # never as an age

    def test_tampered_in_is_refused(self):
        out, _ = self.snap()
        live = out / "in/fs" / str(self.root / "state/live.md").lstrip("/")
        live.chmod(0o600)
        live.write_text("edited after the snapshot")
        live.chmod(0o400)
        r = self.build(out, ok=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("in/ changed since its snapshot", r.stderr)

    def test_a_read_the_snapshot_forgot_trips_the_wire(self):
        out, _ = self.snap()
        inn = out / "in"
        meta = json.loads((inn / "meta.json").read_text())
        del meta["files"][str(self.root / "state/live.md")]          # as if SNAPSHOT had forgotten it
        inn.chmod(0o700)
        (inn / "meta.json").chmod(0o600)
        (inn / "meta.json").write_text(json.dumps(meta))
        (inn / "meta.json").chmod(0o400)
        inn.chmod(0o500)
        from tilth.loam import crossing
        (out / "manifest").write_text(crossing.tree_hash(inn) + "\n")
        r = self.build(out, ok=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("is not in the snapshot", r.stderr)

    def test_the_code_is_named_by_its_bytes(self):
        """The code is identified by its content, not by a git revision. A file added to the
        package changes the identity, and the snapshot holds the bytes it names."""
        from tilth.loam import crossing
        def code_of(out):
            self.run_("snapshot", self.rollout, out)
            return json.loads((out / "in" / "meta.json").read_text())["code"]
        a = code_of(self.root / "a")
        stray = SRC / "tilth" / "stray_untracked_module.py"
        stray.write_text("x")
        (SRC / "tilth" / "editor-dropping.py~").write_text("not code")       # not a code suffix: ignored
        try:
            b = code_of(self.root / "b")
        finally:
            stray.unlink()
            (SRC / "tilth" / "editor-dropping.py~").unlink()
        self.assertNotEqual(a["sha256"], b["sha256"])
        self.assertEqual(b["files"], a["files"] + 1)
        self.assertEqual((self.root / "b" / "in" / "code" / "tilth" / "stray_untracked_module.py").read_text(), "x")
        self.assertFalse((self.root / "b" / "in" / "code" / "tilth" / "editor-dropping.py~").exists())
        files = {p.relative_to(self.root / "a" / "in" / "code" / "tilth").as_posix(): p.read_bytes()
                 for p in (self.root / "a" / "in" / "code" / "tilth").rglob("*") if p.is_file()}
        self.assertEqual(crossing.code_identity(files), a["sha256"])

    def test_a_symlink_in_the_package_is_refused_not_followed(self):
        secret = self.root / "secret.txt"
        secret.write_text("sk-not-for-the-snapshot")
        link = SRC / "tilth" / "linked.py"
        link.symlink_to(secret)
        try:
            r = self.run_("snapshot", self.rollout, self.root / "c", ok=False)
        finally:
            link.unlink()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("symlink in the tilth package", r.stderr)
        self.assertFalse(any("sk-not-for" in p.read_text(errors="ignore")
                             for p in (self.root / "c").rglob("*") if p.is_file()) if (self.root / "c").exists() else False)


    def long_history(self):
        rows = []
        for i in range(12):                         # ~37k tokens of words: past WORDS_HIGH (30k)
            rows += turn(f"t{i}", f"Ada asks {i} " + "w" * 6000, f"Node answers {i} " + "v" * 6000)
        write_rollout(self.rollout, rows)

    def helper(self, body):
        code = (f"import json, os, sys; sys.path[:0] = [{str(SRC)!r}, {str(HERE)!r}]\n"
                "from tilth.loam import rotate as lr, crossing\nfrom pathlib import Path\n" + body)
        r = subprocess.run(["python3", "-c", code], env=self.env, capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def ripe_for_aged(self, bid="m-ripe01"):
        """What a ripen job leaves, minus the model: the aged words written, one gated block."""
        self.helper(f"""
p = lr.plan(Path({str(self.rollout)!r})); lr.age_words(p)
keys = [e['key'] for e in p['aging']]; have = lr.receipts()
b = {{'id': {bid!r}, 'keys': keys, 'span': 'a to b', 'shelf': 'early questions', 'source_toks': 1, 'block_toks': 1,
     'block': lr.FENCE + ' · {bid} · a to b⟧' + chr(10) + 'said Ada asked.' + chr(10) + '⟦/loam memory⟧',
     'gate': {{'first_audit': {{'supported': 2}}, 'repaired': 0, 'dropped': 0}},
     'receipts': {{k: have[k]['sha'] for k in keys}}, 't': '2026-10-07T10:00:00Z'}}
lr.MEMORY.mkdir(parents=True, exist_ok=True)
open(crossing.stores(lr)['ripe'], 'a').write(json.dumps(b) + chr(10))
print(len(keys))""")

    def test_unripe_aged_words_cross_as_pointers(self):
        from tilth.loam import crossing
        self.long_history()
        out, _ = self.snap()                        # snapshot writes the aged words itself
        d1 = self.build(out)
        meta = json.loads((out / "in/meta.json").read_text())
        b = json.loads((out / "build.json").read_text())
        sel = b["selection"]
        self.assertTrue(sel["aged"])
        self.assertEqual([k for k, _ in sel["pointers"]], sel["aged"])        # in order, oldest first
        self.assertEqual(set(meta["verified"]), set(sel["aged"]))       # every receipt read back
        w = self.window(out)
        ptr = [it for it in w if it.get("role") == "assistant" and it["content"][0]["text"].startswith(crossing.POINTER)]
        self.assertEqual(len(ptr), 1)
        for k in sel["aged"]:
            self.assertIn(f"- {k} · ", ptr[0]["content"][0]["text"])   # full keys
        self.assertFalse(any(crossing.PENDING in it["content"][0]["text"] for it in w if it.get("content")))
        v = crossing.audit(out)
        self.assertEqual(v["result"], "pass", v["reasons"])
        cov = next(c for c in v["coverage"] if "pointer_row" in c)             # the split, against the row
        self.assertEqual((cov["pointer_row"], cov["total"]), ({"kind": "pointer", "digest": v["digest"]}, len(sel["aged"])))
        self.assertEqual([k for k, _ in next(r for r in v["ledger"] if r["kind"] == "pointer")["pointers"]], sel["aged"])
        self.assertEqual([r["kind"] for r in v["ledger"]], ["pointer"])
        self.assertEqual(self.build(out), d1)

    def test_a_ripe_block_is_used_and_examined_at_ripening(self):
        from tilth.loam import crossing
        self.long_history()
        self.ripe_for_aged()
        out, _ = self.snap()
        self.build(out)
        sel = json.loads((out / "build.json").read_text())["selection"]
        self.assertEqual((sel["blocks"], sel["pointers"]), (["m-ripe01"], []))
        v = crossing.audit(out)
        self.assertEqual(v["result"], "pass", v["reasons"])
        self.assertEqual([(r["block"], r["examined"]) for r in v["ledger"]], [("m-ripe01", "at ripening")])
        self.assertEqual(v["ledger"][0]["result"]["first_audit"], {"supported": 2})
        self.assertEqual(v["coverage"], [])

    def test_select_is_live_disjoint_and_checks_provenance(self):
        from tilth.loam import crossing
        B = {"id": "m-B", "keys": ["k1", "k2"], "receipts": {"k1": "s1", "k2": "s2"}}
        ver = {"k1": "s1", "k2": "s2", "k3": "s3"}
        chosen, ptrs, stranded = crossing.select(["k1"], [B], ver, set())           # crossing 1 ages k1 only
        self.assertEqual((chosen, ptrs, stranded), ([], ["k1"], ["m-B"]))
        keys = crossing.eligible(["k2"], crossing.pointered([{"keys": [["k1", "s1"]]}], []))   # crossing 2
        self.assertEqual(keys, ["k1", "k2"])
        chosen, ptrs, _ = crossing.select(keys, [B], ver, set())
        self.assertEqual(([b["id"] for b in chosen], ptrs), (["m-B"], []))        # not stranded for ever
        C = {"id": "m-C", "keys": ["k2", "k3"], "receipts": {"k2": "s2", "k3": "s3"}}
        chosen, ptrs, stranded = crossing.select(["k1", "k2", "k3"], [B, C], ver, set())
        self.assertEqual(([b["id"] for b in chosen], ptrs, stranded), (["m-B"], ["k3"], ["m-C"]))   # disjoint
        chosen, ptrs, _ = crossing.select(["k1", "k2"], [B], {**ver, "k2": "other"}, set())
        self.assertEqual((chosen, ptrs), ([], ["k1", "k2"]))                       # receipts changed
        chosen, _, _ = crossing.select(["k1", "k2"], [B], ver, {"m-B"})
        self.assertEqual(chosen, [])                                                # already in the cache
        self.assertEqual(crossing.pointered([{"keys": [["k1", "s"]]}, {"keys": [["k1", "s"], ["k4", "s"]]}],
                                            [{"keys": ["k1"]}]), ["k4"])           # latest row, cache-covered out

    def test_pointer_items_are_never_carried_as_words(self):
        from tilth.loam import crossing
        from tilth.loam import rotate as lr
        item = crossing.pointer_item(["0123456789abcdef"], {"0123456789abcdef": {"start": "s", "first": ["x"]}},
                                     lr.POINTER)
        self.assertTrue(lr.is_memory(item))         # plan() drops is_memory items from what it carries

    def test_a_failing_writer_is_not_asked_at_every_turn(self):
        self.ripen("true")
        self.long_history()
        tried = self.root / "state/words/memory/tried.jsonl"

        def ask(how):
            return self.helper(f"""
from tilth.loam import blocks as loam_memory
def make_block(keys):
    print('asked')
    {how}
loam_memory.make_block = make_block
print(crossing.ripen(Path({str(self.rollout)!r})))
""")
        bad = "return {'rejected': 'validation failed twice'}"
        self.assertEqual([ask(bad).count("asked") for _ in range(3)], [1, 1, 0])       # an answer it can't use: twice, ever
        for silent in ("raise OSError('no network')", "return {'rejected': 'auditor unavailable', 'no_answer': True}"):
            tried.unlink()
            for _ in range(3):                                                         # no answer: once an hour, for as long as it takes
                self.assertEqual([ask(silent).count("asked") for _ in range(2)], [1, 0], silent)
                tried.write_text("".join(json.dumps({**json.loads(l), "at": 0}) + "\n" for l in tried.read_text().splitlines()))

    def test_the_ripen_job_never_imports_from_the_project_folder(self):
        from tilth.loam import crossing
        with mock.patch.object(crossing.subprocess, "Popen") as p, mock.patch("tilth.config.ripen_enabled", lambda: True):
            crossing.spawn_ripen(Path("r"))
        self.assertEqual(p.call_args[0][0][1:3], ["-P", "-m"])

    def test_ripen_writes_the_ripe_store_and_runs_alone(self):
        self.ripen("true")
        self.long_history()
        stub = """
from tilth.loam import blocks as loam_memory
def make_block(keys):
    return {'id': 'm-stub01', 'keys': keys, 'span': 'a to b', 'shelf': 's', 'block': lr.FENCE + ' · m-stub01⟧',
            'source_toks': 1, 'block_toks': 1, 'gate': {'first_audit': {'supported': 1}, 'repaired': 0, 'dropped': 0}}
loam_memory.make_block = make_block
"""
        out1 = self.helper(stub + f"print(crossing.ripen(Path({str(self.rollout)!r})))")
        self.assertIn("ripen: m-stub01", out1)
        rows = [json.loads(l) for l in (self.root / "state/words/memory/ripe.jsonl").read_text().splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(set(rows[0]["receipts"]), set(rows[0]["keys"]))
        self.assertFalse((self.root / "state/words/memory/blocks.jsonl").exists(), "never the cache")
        self.assertIn("nothing to ripen", self.helper(stub + f"print(crossing.ripen(Path({str(self.rollout)!r})))"))
        busy = f"""
import fcntl
f = open(crossing.stores(lr)['busy_lock'], 'a+'); fcntl.flock(f, fcntl.LOCK_EX)
print(crossing.ripen(Path({str(self.rollout)!r})))"""
        self.assertIn("another ripen job", self.helper(stub + busy))
        out2 = self.helper(f"""
import fcntl
f = open(crossing.stores(lr)['busy_lock'], 'a+'); fcntl.flock(f, fcntl.LOCK_EX)   # a ripen mid-model
import subprocess, time
t = time.time()
r = subprocess.run(['python3', crossing.__file__, 'snapshot', {str(self.rollout)!r}, {str(self.root / 'cbusy')!r}],
                   capture_output=True, text=True)
print(r.returncode, round(time.time() - t, 1))""")
        code, secs = out2.split()
        self.assertEqual(code, "0")
        self.assertLess(float(secs), 30)            # SNAPSHOT never waits on the model

    def test_ambiguous_prefixes_are_refused(self):
        from tilth.loam import crossing
        class LR:
            @staticmethod
            def receipts():
                return {"abcdef0011112222": {}, "abcdef0033334444": {}, "1234567800000000": {}}
        self.assertEqual(crossing.ambiguous(LR, ["abcdef0011112222", "1234567800000000"]), ["abcdef0011112222"])

    def test_unverified_keys_and_a_wrong_pointer_list_hold(self):
        from tilth.loam import crossing
        self.long_history()
        out, _ = self.snap()
        self.build(out)
        from tilth.loam import rotate as lr
        items = lr.restore_provenance(self.window(out))
        m = crossing.verify_frozen(out)
        b = json.loads((out / "build.json").read_text())
        k = b["selection"]["pointers"][0][0]
        b["selection"]["unverified"] = [k]
        crossing.write_private(out / "build.json", crossing.canonical(b))
        _, _, hold = crossing.ledger(out, m, "d", items)
        self.assertTrue(any("no verified record" in h for h in hold), hold)
        b["selection"]["unverified"] = []
        b["selection"]["pointers"] = b["selection"]["pointers"][1:]
        crossing.write_private(out / "build.json", crossing.canonical(b))
        _, _, hold = crossing.ledger(out, m, "d", items)
        self.assertTrue(any("not the eligible keys less" in h for h in hold), hold)   # recomputed from the frozen inputs

    # ---- the bounded pointer display

    def snap_budget(self, budget, name="cb"):
        """A snapshot whose frozen layout budget is small enough to fold the test history."""
        out = self.root / "crossing" / name
        self.helper(f"crossing.POINTER_BUDGET = {budget}\n"
                    f"print(crossing.snapshot(Path({str(self.rollout)!r}), Path({str(out)!r}), nonce='a1b2c3d4e5f6'))")
        return out

    def test_pointer_layout_is_a_bounded_newest_suffix(self):
        from tilth.loam import crossing
        from tilth.loam.rotate import toks
        keys = [f"{i:016x}" for i in range(30)]
        rec = {k: {"start": f"2026-10-{1 + i % 9:02d}T10:00:00Z", "first": [f"words {i} " * 8]} for i, k in enumerate(keys)}
        rec[keys[0]]["start"] = "2026-10-20T12:00:00+02:00"          # an offset, normalized to UTC
        rec[keys[1]]["start"] = None                                    # undated
        rec[keys[2]]["start"] = "not a date"                            # unparseable is undated too
        lay = lambda ks, b: crossing.pointer_layout(ks, rec, crossing.POINTER, b, "/w/memory/pointers.jsonl")
        self.assertEqual(lay([], 1500), {"item": None, "visible": [], "folded": [], "toks": 0})
        whole = lay(keys[:3], 1500)
        self.assertEqual((whole["visible"], whole["folded"]), (keys[:3], []))
        self.assertEqual(lay(keys, 1500)["folded"], [])                     # 30 short lines fit whole
        for budget in (700, 400, 250):
            pl = lay(keys, budget)
            self.assertLessEqual(pl["toks"], budget)
            self.assertEqual(pl["toks"], toks(pl["item"]))                # the whole item, measured once
            self.assertEqual(pl["folded"] + pl["visible"], keys)           # a prefix folds, a suffix shows
            self.assertTrue(pl["folded"] and pl["visible"])
            self.assertGreater(len(lay(keys, budget + 60)["visible"]), len(pl["visible"]))   # the longest that fits
            text = pl["item"]["content"][0]["text"]
            fold = [l for l in text.splitlines() if l.startswith("+ ")]
            self.assertEqual(len(fold), 1)
            self.assertIn(f"+ {len(pl['folded'])} older exchange(s)", fold[0])
            self.assertIn("the last line of /w/memory/pointers.jsonl has all the keys", fold[0])
            self.assertFalse(any(k in text for k in pl["folded"]))         # hidden keys never shown
        pl = lay(keys, 400)
        self.assertIn("dated 2026-10-01T10:00:00Z to 2026-10-20T10:00:00Z, 2 undated", pl["item"]["content"][0]["text"])
        compact = lay(keys, 140)
        self.assertEqual((compact["visible"], compact["folded"]), ([], keys))
        self.assertLessEqual(compact["toks"], 140)
        with self.assertRaisesRegex(ValueError, "too small even for the compact"):
            lay(keys, 50)

    def test_pointer_layout_matches_building_every_candidate(self):
        """The arithmetic sizing chooses what building and measuring every split would.
        The size is not monotone in the split: when the last dated key turns visible, the
        fold line drops its whole "dated A to B" span, which can outweigh a short line.
        A shortcut that assumed monotone (count up, stop at the first misfit) failed
        there, and this test fails it: the swept case is built to sit on that step."""
        import random
        from tilth.loam import crossing
        from tilth.loam.rotate import toks

        def brute(keys, receipts, budget):               # the first, quadratic layout, kept as reference
            def line(k):
                r = receipts.get(k) or {}
                return f"- {k} · {r.get('start') or 'undated'} · {' / '.join(r.get('first') or [])[:100]}"

            def item(visible, fold):
                text = "\n".join([f"{crossing.POINTER} · {len(keys)} older exchange(s), no longer in this window⟧", *fold,
                                  *map(line, visible),
                                  "⟦/loam pointer · to read one: tilth loam recall <key>; to search: tilth loam search <term>⟧"])
                return {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}

            def fold(hidden):
                if not hidden:
                    return []
                dated = sorted(t for t in (crossing.start_of((receipts.get(k) or {}).get("start")) for k in hidden) if t)
                span = (f", dated {crossing.iso(int(dated[0].timestamp()))} to "
                        f"{crossing.iso(int(dated[-1].timestamp()))}" if dated else "")
                undated = len(hidden) - len(dated)
                return [f"+ {len(hidden)} older exchange(s){span}"
                        + (f", {undated} undated" if undated else "")
                        + ": find them with tilth loam search <term>; the last line of /p has all the keys"]

            items = {n: item(keys[len(keys) - n:], fold(keys[:len(keys) - n])) for n in range(len(keys) + 1)}
            sizes = {n: toks(it) for n, it in items.items()}
            fits = [n for n in sizes if sizes[n] <= budget]
            if not fits:
                return None, sizes                           # the compact notice: not what this test is about
            n = max(fits)
            return {"item": items[n], "visible": keys[len(keys) - n:], "folded": keys[:len(keys) - n],
                    "toks": sizes[n]}, sizes

        def same(keys, rec, budget):
            got = crossing.pointer_layout(keys, rec, crossing.POINTER, budget, "/p")
            want, sizes = brute(keys, rec, budget)
            if want is None:
                self.assertEqual(got["visible"], [])
            else:
                self.assertEqual(got, want)
                self.assertEqual(got["toks"], toks(got["item"]))
            return want, sizes

        # On the step: six long undated lines (so showing them all never wins), one dated
        # line with no words, then two long dated lines.
        keys = [f"u{i}" for i in range(6)] + ["k1", "k2", "k3"]
        rec = {**{f"u{i}": {"start": None, "first": ["u" * 90]} for i in range(6)},
               "k1": {"start": "2026-04-20T10:00:00Z", "first": []},
               "k2": {"start": "2026-05-01T10:00:00Z", "first": ["w" * 90]},
               "k3": {"start": "2026-06-01T10:00:00Z", "first": ["w" * 90]}}
        stepped = 0
        for budget in range(100, 600):
            want, sizes = same(keys, rec, budget)
            if want and len(want["visible"]) < len(keys) \
                    and any(sizes[m] > budget for m in range(len(want["visible"]))):
                stepped += 1                             # a shorter split misfits; counting up would stop there
        self.assertGreater(stepped, 0)

        rng = random.Random(21)
        for _ in range(3000):
            keys = [f"{rng.getrandbits(24):06x}"[: rng.choice([4, 6])] + str(i) for i in range(rng.choice([1, 2, 5, 13, 40]))]
            rec = {}
            for k in keys:
                r = rng.random()
                if r < 0.15:
                    continue                                    # no receipt at all
                rec[k] = {"start": None if r < 0.35 else f"2026-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}T10:00:00Z",
                          "first": ["é" * rng.randint(0, 2) + "w" * rng.randint(0, 120) for _ in range(rng.randint(0, 2))]}
            same(keys, rec, rng.choice([150, 170, 200, 400, 1500]))

    def test_folded_pointers_build_and_audit(self):
        from tilth.loam import crossing
        self.long_history()
        before = json.loads(self.helper(f"crossing.POINTER_BUDGET = 250\n"      # before any words are written
                                        f"print(json.dumps(crossing.preview(Path({str(self.rollout)!r}))))"))
        out = self.snap_budget(250)
        d1 = self.build(out)
        b = json.loads((out / "build.json").read_text())
        sel = b["selection"]
        keys = [k for k, _ in sel["pointers"]]
        self.assertEqual((sel["layout"], sel["folded"] + sel["visible"]), (2, keys))
        self.assertTrue(sel["folded"] and sel["visible"], sel)
        self.assertEqual(b["report"]["pointers"], {"total": len(keys), "visible": len(sel["visible"]),
                                                   "folded": len(sel["folded"]), "toks": b["report"]["pointers"]["toks"]})
        self.assertLessEqual(b["report"]["pointers"]["toks"], 250)
        ptr = [it["content"][0]["text"] for it in self.window(out)
               if it.get("role") == "assistant" and it["content"][0]["text"].startswith(crossing.POINTER)]
        self.assertEqual(len(ptr), 1)
        self.assertFalse(any(f"- {k} · " in ptr[0] for k in sel["folded"]))
        self.assertTrue(all(f"- {k} · " in ptr[0] for k in sel["visible"]))
        v = crossing.audit(out)
        self.assertEqual(v["result"], "pass", v["reasons"])
        cov = next(c for c in v["coverage"] if "pointer_row" in c)             # counts, not the keys again
        self.assertEqual((cov["total"], cov["visible"], cov["folded"]), (len(keys), len(sel["visible"]), len(sel["folded"])))
        self.assertNotIn("pointers", cov)
        self.assertEqual([k for k, _ in next(r for r in v["ledger"] if r["kind"] == "pointer")["pointers"]], keys)
        self.assertEqual(v["selection_sha256"], crossing.selection_sha(sel))
        self.assertEqual(self.build(out), d1)
        pv = json.loads(self.helper(f"crossing.POINTER_BUDGET = 250\n"           # the preview lays out the same
                                    f"print(json.dumps(crossing.preview(Path({str(self.rollout)!r}))))"))
        for p in (before, pv):
            self.assertEqual((p["visible"], p["folded"], p["pointer_toks"]),
                             (len(sel["visible"]), len(sel["folded"]), b["report"]["pointers"]["toks"]))

    def test_the_auditor_rejects_a_pointer_set_the_build_could_forge(self):
        """Drop a hidden key from the selection AND the display, consistently, and the
        audit must still refuse (a "hold" verdict); likewise a swapped sha, a reorder,
        a wrong fold count, a changed eligible set."""
        from tilth.loam import crossing
        from tilth.loam import rotate as lr
        self.long_history()
        out = self.snap_budget(250)
        self.build(out)
        meta = json.loads((out / "in/meta.json").read_text())
        b0 = json.loads((out / "build.json").read_text())
        items0 = self.window(out)
        m = crossing.verify_frozen(out)
        rec = {}
        for l in (out / "in/fs" / meta["paths"]["WORDS_INDEX"].lstrip("/")).read_text().splitlines():
            rec[json.loads(l)["key"]] = json.loads(l)

        def forged(change_sel, keys=None, text=None):
            b = json.loads(json.dumps(b0))
            change_sel(b["selection"])
            items = lr.restore_provenance(json.loads(json.dumps(items0)))
            for it in items:
                t = it.get("content") and it["content"][0].get("text", "")
                if it.get("role") == "assistant" and t.startswith(crossing.POINTER):
                    if keys is not None:                              # a consistent re-render of the forgery
                        it.update(crossing.pointer_layout(keys, rec, crossing.POINTER, 250,
                                                          meta["stores"]["pointers"])["item"])
                    if text:
                        it["content"][0]["text"] = text(t)
            crossing.write_private(out / "build.json", crossing.canonical(b))
            return crossing.ledger(out, m, "d", items)[2]

        self.assertEqual(forged(lambda s: None), [])
        hidden = b0["selection"]["folded"][0]
        rest = [k for k, _ in b0["selection"]["pointers"] if k != hidden]

        def drop(s):
            s["pointers"] = [p for p in s["pointers"] if p[0] != hidden]
            s["folded"].remove(hidden)
        hold = forged(drop, keys=rest)
        self.assertTrue(any("not the eligible keys less" in h for h in hold), hold)
        def drop_everywhere(s):
            drop(s)
            s["eligible"].remove(hidden)
            s["aged"].remove(hidden)
        hold = forged(drop_everywhere, keys=rest)
        self.assertTrue(any("differ from the frozen inputs" in h for h in hold), hold)
        self.assertTrue(any("not the eligible keys less" in h for h in hold), hold)
        def swap_sha(s):
            s["pointers"][0][1] = "0" * 64
        self.assertTrue(any("receipt shas" in h for h in forged(swap_sha)))
        def reorder(s):
            s["pointers"][:2] = s["pointers"][1::-1]
        self.assertTrue(any("keys, order" in h for h in forged(reorder)))
        hold = forged(lambda s: None, text=lambda t: t.replace(f"+ {len(b0['selection']['folded'])} older",
                                                             f"+ {len(b0['selection']['folded']) + 1} older"))
        self.assertTrue(any("not the layout of the full pointer set" in h for h in hold), hold)
        def resplit(s):
            s["visible"].insert(0, s["folded"].pop())
        self.assertTrue(any("visible/folded split" in h for h in forged(resplit)))
        crossing.write_private(out / "build.json", crossing.canonical(b0))
        b = dict(b0, selection_sha256="0" * 64)                            # the recorded hash must match too
        crossing.write_private(out / "build.json", crossing.canonical(b))
        v = crossing.audit(out)
        self.assertIn("build.json's selection does not hash to its recorded selection_sha256", v["reasons"])
        crossing.write_private(out / "build.json", crossing.canonical(b0))

    def test_cooldown_rule(self):
        from tilth.loam import crossing
        conf = {"cooldown_exchanges": 20, "hard_mark": 0.8}
        self.assertIn("too soon: 5 exchange(s)", crossing.cooldown(5, 100_000, 258_400, conf))
        self.assertIsNone(crossing.cooldown(20, 10_000, 258_400, conf))           # enough exchanges
        self.assertIsNone(crossing.cooldown(3, 210_000, 258_400, conf))           # past the hard mark
        self.assertIn("size unknown", crossing.cooldown(3, None, None, conf))     # no count: exchanges decide
        # The default must allow a crossing after 11 exchanges in a window of 265k tokens.
        from tilth import config
        self.assertIsNone(crossing.cooldown(11, 265_000, 1_000_000, config.DEFAULTS["cadence"]))
        self.assertIsNotNone(crossing.cooldown(1, 90_000, 258_400, config.DEFAULTS["cadence"]))  # a double request

    def test_preview_counts_ripe_and_pointers(self):
        self.long_history()
        self.helper(f"""
p = lr.plan(Path({str(self.rollout)!r})); lr.age_words(p)
keys = [e['key'] for e in p['aging']]; have = lr.receipts(); ks = keys[:3]
b = {{'id': 'm-prev01', 'keys': ks, 'span': 'a', 'shelf': 's', 'block': lr.FENCE + ' · m-prev01⟧', 'gate': {{}},
     'receipts': {{k: have[k]['sha'] for k in ks}}, 't': 't'}}
lr.MEMORY.mkdir(parents=True, exist_ok=True)
open(crossing.stores(lr)['ripe'], 'a').write(json.dumps(b) + chr(10))""")
        line = self.helper(f"print(crossing.preview_line(crossing.preview(Path({str(self.rollout)!r}))))").strip()
        n = int(line.split(" old exchange(s)")[0])
        self.assertIn(f": 3 summarised in m-prev01, {n - 3} listed by date and first words.", line)

    def codex(self, *args, status=0):
        r = subprocess.run(["python3", "-m", "tilth.loam.codex", *args], env=self.env, capture_output=True,
                           text=True, timeout=120)
        self.assertEqual(r.returncode, status, r.stderr)
        return r.stdout

    def test_rotate_asks_for_the_shelf_first_and_shows_the_compression(self):
        self.long_history()
        out = self.codex("rotate", "--thread", str(self.rollout))
        first, second = out.splitlines()[:2]
        self.assertTrue(first.startswith("Save anything to long-term memory first?"))
        self.assertIn("old exchange(s) leave the window", second)
        self.assertIn("kept word for word in", out)

    def test_the_plan_view_and_the_request_count_the_pointer_item(self):
        """plan() never sees the pointer item, so both its readers add its cost from the same
        pass. The request records the split the approver is shown."""
        rows = []
        for i in range(60):                          # ~60k words, many small exchanges: a folded item
            rows += turn(f"t{i}", f"Ada asks {i} " + "w" * 1800, f"Node answers {i} " + "v" * 1800)
        write_rollout(self.rollout, rows)
        at = f"Path({str(self.rollout)!r})"
        pv = json.loads(self.helper(f"print(json.dumps(crossing.preview({at})))"))
        est, plan_id = json.loads(self.helper(f"r = lr.plan({at})['report']; print(json.dumps([r['estimate'], r['id']]))"))
        self.assertGreaterEqual(pv["pointer_toks"], 1000)                    # so the rounded ~Nk can tell
        self.assertTrue(pv["folded"])
        self.assertIn(f"new window: ~{(est + pv['pointer_toks']) // 1000}k tokens",
                      self.codex("rotate", "--thread", str(self.rollout)))
        self.assertIn("Requested", self.helper(f"print(lr.request({at}, {plan_id!r}))"))
        req = json.loads(next((self.root / "state/requests").glob("*.json")).read_text())
        self.assertEqual(req["estimate"], est + pv["pointer_toks"])
        self.assertEqual(req["pointers"], {"total": pv["visible"] + pv["folded"], "visible": pv["visible"],
                                           "folded": pv["folded"]})
        self.assertNotIn("pointer_layout", req)

    def test_a_young_window_is_refused_and_forced_paths_are_not(self):
        # Two exchanges: under the 3-exchange default.
        write_rollout(self.rollout, turn("t0", "Ada asks", "Node answers") + turn("t1", "Ada asks again", "Node answers again"))
        plan_id = self.helper(f"print(lr.plan(Path({str(self.rollout)!r}))['report']['id'])").strip()
        out = self.codex("rotate", "--thread", str(self.rollout), "--fire", plan_id, status=1)
        self.assertIn("Not requested: too soon: 2 exchange(s)", out)
        self.assertEqual(list((self.root / "state/requests").glob("*.json")), [])
        out = self.helper(f"print(lr.request(Path({str(self.rollout)!r}), {plan_id!r}))")   # the image path's call
        self.assertIn("Requested", out)
        req = json.loads(next((self.root / "state/requests").glob("*.json")).read_text())
        self.assertEqual(req["summary"], "No exchange leaves the window.")

    def two_large_ripe_halves(self):
        self.helper(f"""
p = lr.plan(Path({str(self.rollout)!r})); lr.age_words(p)
keys = [e['key'] for e in p['aging']]; have = lr.receipts()
lr.MEMORY.mkdir(parents=True, exist_ok=True)
for bid, ks in (('m-half01', keys[:len(keys)//2]), ('m-half02', keys[len(keys)//2:])):
    b = {{'id': bid, 'keys': ks, 'span': 'a to b', 'shelf': 's', 'source_toks': 1, 'block_toks': 1,
         'block': lr.FENCE + ' · ' + bid + ' · a to b⟧' + chr(10) + 'said ' + 'q' * 22000 + chr(10) + '⟦/loam memory⟧',
         'gate': {{'first_audit': {{'supported': 1}}, 'repaired': 0, 'dropped': 0}},
         'receipts': {{k: have[k]['sha'] for k in ks}}, 't': 't'}}
    open(crossing.stores(lr)['ripe'], 'a').write(json.dumps(b) + chr(10))""")

    def test_the_preview_matches_the_build_after_demotion(self):
        self.long_history()
        self.two_large_ripe_halves()
        pv = json.loads(self.helper(f"print(json.dumps(crossing.preview(Path({str(self.rollout)!r}))))"))
        out, _ = self.snap()
        self.build(out)
        sel = json.loads((out / "build.json").read_text())["selection"]
        self.assertEqual([b for b, _ in pv["blocks"]], sel["blocks"])          # ["m-half02"], as built
        self.assertEqual(pv["pointers"], len(sel["pointers"]))

    def test_a_summary_for_another_plan_is_refused(self):
        plan_id = self.helper(f"print(lr.plan(Path({str(self.rollout)!r}))['report']['id'])").strip()
        out = self.helper(f"""
real = crossing.preview
crossing.preview = lambda path, p=None: dict(real(path, p), id="0000000000")   # as if replanned meanwhile
print(lr.request(Path({str(self.rollout)!r}), {plan_id!r}))""")
        self.assertIn("Not requested: the summary was for plan 0000000000", out)
        self.assertEqual(list((self.root / "state/requests").glob("*.json")), [])

    def test_the_guard_refuses_before_the_open(self):
        import liveguard
        fake_live = self.root / "fake-live"          # a stand-in: proving the guard never risks the real one
        fake_live.mkdir()
        g = self.root / "guard"
        path = liveguard.install(g, [str(fake_live)])
        target = fake_live / "words" / "INDEX.jsonl"
        code = (f"import subprocess, sys\n"
                f"try:\n    open({str(target)!r}, 'w').write('x')\nexcept PermissionError: print('refused here')\n"
                f"subprocess.run([sys.executable, '-c', \"open({str(fake_live / 'child.txt')!r}, 'w')\"], env={{}})\n")
        r = subprocess.run(["python3", "-c", code], env={**os.environ, "PYTHONPATH": path}, capture_output=True, text=True)
        self.assertIn("refused here", r.stdout)
        self.assertIn("PermissionError", r.stderr)             # the child, which got a fresh env, refused too
        self.assertEqual(sorted(p.name for p in fake_live.rglob("*")), [], "nothing was created")
        self.assertEqual(len(liveguard.refused(g)), 2)
        (fake_live / "record").write_text("live bytes")           # symlinks into the root are refused too
        (self.root / "alias").symlink_to(fake_live)
        (self.root / "alias-file").symlink_to(fake_live / "record")
        code = (f"from pathlib import Path\n"
                f"for p in ({str(self.root / 'alias' / 'record')!r}, {str(self.root / 'alias-file')!r}, "
                f"{str(self.root / 'alias' / 'new.txt')!r}):\n"
                f"    try: Path(p).read_text() if 'new' not in p else open(p, 'w')\n"
                f"    except PermissionError: print('refused', p)\n")
        r = subprocess.run(["python3", "-c", code], env={**os.environ, "PYTHONPATH": path}, capture_output=True, text=True)
        self.assertEqual(r.stdout.count("refused"), 3, r.stdout + r.stderr)
        self.assertFalse((fake_live / "new.txt").exists())

    def test_no_other_suite_touches_the_live_install(self):
        """The other loam suites, every child followed, refused any open under this
        machine's real state (a background job one of them started once opened it).
        run.py does the same around every suite, this one included."""
        import liveguard
        g = self.root / "guard"
        path = liveguard.install(g, suite_config.live_roots())     # the live config too, not only its state
        r = subprocess.run(["python3", "-m", "unittest", "test_loam2", "test_inplace", "test_ledger"], cwd=HERE,
                           env={**os.environ, "PYTHONPATH": path + os.pathsep + str(SRC)}, capture_output=True, text=True, timeout=600)
        time.sleep(2)                                   # a detached child would still be starting
        self.assertEqual(liveguard.refused(g), [], "a suite tried to open the live install")
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])

    def test_the_suite_never_reads_this_machines_config(self):
        """tilth.config reads its file at import: without suite_config, a setting like this
        machine's own `ripen = false` would decide which tests pass."""
        from tilth import config as tc
        self.assertEqual(Path(tc.SOURCE).resolve(), suite_config.CONFIG)
        other = self.root / "other.toml"; other.write_text("")
        r = subprocess.run(["python3", "-c", "import tilth.config, suite_config"], cwd=HERE,
                           env={**os.environ, "PYTHONPATH": str(SRC), "TILTH_CONFIG": str(other)}, capture_output=True, text=True)
        self.assertIn("import suite_config first", r.stderr)          # the wrong order fails loudly, never quietly

    def test_every_suite_imports_suite_config_first(self):
        """Under run.py the suites' config also arrives by environment, so the guard
        never sees a suite that forgot the import; a bare `unittest test_x` would. Checked
        here, where it can't be forgotten."""
        import ast

        def names(node):
            return [a.name for a in node.names] if isinstance(node, ast.Import) else \
                   [node.module or ""] if isinstance(node, ast.ImportFrom) else []

        def tilth(node):
            return any(n == "tilth" or n.startswith("tilth.") for n in names(node))

        late = []
        for f in sorted(HERE.glob("test_*.py")):
            tree = ast.parse(f.read_text())                  # every suite, not only those that import tilth today:
            seen = False                                      # test methods hid two; strings are never walked
            for node in tree.body:
                seen = seen or "suite_config" in names(node)
                if tilth(node) and not seen:
                    break
            if not seen:
                late.append(f.name)
        self.assertEqual(late, [], "these do not import suite_config at module level, before any tilth import")

    def test_the_guard_roots_keep_the_configured_state_beside_an_override(self):
        """LOAM_STATE adds a root; it never hides the state the live config names."""
        conf = self.root / "live.toml"
        conf.write_text(f'[paths]\nstate = "{self.root}/configured"\n')
        env = {k: v for k, v in os.environ.items() if k != "TILTH_LIVE_ROOTS"}
        env.update(TILTH_LIVE_CONFIG=str(conf), LOAM_STATE=str(self.root / "override"), PYTHONPATH=os.pathsep.join([str(HERE), str(SRC)]))
        r = subprocess.run(["python3", "-c", "import suite_config; print('\\n'.join(suite_config.live_roots()))"],
                           cwd=HERE, env=env, capture_output=True, text=True)
        self.assertEqual(r.stdout.split(), [os.path.realpath(self.root / "configured"),
                                            os.path.realpath(self.root / "override"), os.path.realpath(conf)], r.stderr)

    def test_the_guard_refuses_the_live_config(self):
        """A canary: a guarded child opens this machine's config, and is refused before it reads a byte."""
        live = suite_config.live_config()
        if live is None:
            self.skipTest("no live tilth config on this machine")
        import liveguard
        g = self.root / "canary"
        path = liveguard.install(g, suite_config.live_roots())
        r = subprocess.run(["python3", "-c", f"open({str(live)!r}).read()"], cwd=HERE,
                           env={**os.environ, "PYTHONPATH": path, "LIVEGUARD_CANARY": "1"}, capture_output=True, text=True)
        # whichever guard refuses first (under run.py the outer one does), the child never got the file
        self.assertIn(f"PermissionError: liveguard: {live.resolve()} is the live install", r.stderr)
        self.assertEqual(liveguard.refused(g), [])                  # a canary is not a leak

    def test_everything_written_is_private(self):
        out, _ = self.snap()
        self.build(out)
        self.assertEqual(out.stat().st_mode & 0o777, 0o700)
        loose = [str(p) for p in [out, *out.rglob("*")] if not p.is_symlink() and p.stat().st_mode & 0o077]
        self.assertEqual(loose, [], "readable by group or others")
        b = json.loads((out / "build.json").read_text())
        self.assertEqual(b["digest"], hashlib.sha256((out / "package.json").read_bytes()).hexdigest())
        rt = b["runtime"]
        self.assertEqual(len(rt["runtime_sha256"]), 64)
        self.assertGreater(rt["files"], 10)
        self.assertTrue(any(x.endswith("/json/__init__.py") for x in rt["paths"]))   # loaded, so hashed

    def test_write_private_survives_a_stale_temp(self):
        from tilth.loam import crossing
        target = self.root / "out.json"
        (self.root / ".out.json.tmp").write_text("left by a crash")
        crossing.write_private(target, b"one")
        crossing.write_private(target, b"two")
        self.assertEqual(target.read_bytes(), b"two")
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)

    def test_runtime_identity_sees_listings_and_metadata(self):
        from tilth.loam import crossing
        d = self.root / "rt"
        d.mkdir()
        (d / "a.py").write_text("x = 1")
        paths = [str(d), str(d / "a.py")]
        base = crossing.runtime_identity(paths)
        self.assertEqual(crossing.runtime_identity(paths), base)
        (d / "b.py").write_text("")                         # a changed member, contents untouched
        self.assertNotEqual(crossing.runtime_identity(paths), base)
        (d / "b.py").unlink()
        st = (d / "a.py").stat()
        before = crossing.runtime_identity(paths)
        os.utime(d / "a.py", ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))   # an mtime branch's input
        self.assertNotEqual(crossing.runtime_identity(paths), before)
        (d / "a.py").chmod(0o600)
        self.assertNotEqual(crossing.runtime_identity(paths), before)

    def test_runtime_identity_follows_aliases(self):
        from tilth.loam import crossing
        d = self.root / "rt"
        (d / "real").mkdir(parents=True)
        target = d / "real" / "target.txt"
        target.write_text("first")
        (d / "link.txt").symlink_to(target)                 # a symlinked file
        (d / "dirlink").symlink_to(d / "real")              # a symlinked parent directory
        (d / "chain").symlink_to(d / "link.txt")            # a chain
        (d / "loop1").symlink_to(d / "loop2")
        (d / "loop2").symlink_to(d / "loop1")               # a cycle must terminate
        for p in ["link.txt", "dirlink/target.txt", "chain", "loop1"]:
            path = [str(d / p)]
            before = crossing.runtime_identity(path)
            if p != "loop1":
                target.write_text("later")
                self.assertNotEqual(crossing.runtime_identity(path), before, p)
                target.write_text("first")

    def cache(self, *blocks, shelf_size=0):
        m = self.root / "state/words/memory"
        m.mkdir(parents=True, exist_ok=True)
        with (m / "blocks.jsonl").open("a") as f:
            for bid, size in blocks:
                f.write(json.dumps({"id": bid, "span": "2026-10-01 to 2026-10-02", "shelf": f"topics of {bid}" + "z" * shelf_size,
                                    "keys": [f"{bid}-key"],
                                    "block": f"⟦loam memory · {bid} · 2026-10-01 to 2026-10-02⟧\nsaid\t" + "y" * size
                                             + "\n⟦/loam memory⟧",
                                    "gate": {"first_audit": {"supported": 3}, "repaired": 0, "dropped": 0},
                                    "t": "2026-10-02T09:00:00Z", "thread": "old-thread"}) + "\n")

    def test_constants_match_loam_rotate(self):
        from tilth.loam import crossing
        from tilth.loam import rotate as lr
        self.assertEqual((crossing.FENCE, crossing.PENDING, crossing.SHELF), (lr.FENCE, lr.PENDING, lr.SHELF))

    def test_ledger_rows_and_coverage(self):
        from tilth.loam import crossing
        self.cache(("m-old001", 40000), ("m-new002", 40))   # m-old001 is too big to stay whole: shelved
        out, _ = self.snap()
        self.build(out)
        v = crossing.audit(out)
        self.assertEqual(v["result"], "pass", v["reasons"])
        rows = {r["block"]: r for r in v["ledger"]}
        self.assertEqual(set(rows), {"m-new002"})
        self.assertIs(rows["m-new002"]["examined"], False)
        self.assertEqual(rows["m-new002"]["digest"], v["digest"])
        self.assertEqual(rows["m-new002"]["gated_at"], "2026-10-02T09:00:00Z")
        why = {c.get("block") or "shelf": c for c in v["coverage"]}
        self.assertIn("m-new002", why)
        self.assertEqual(why["shelf"]["shelf"], ["m-old001"])
        self.assertIn("never audited", why["shelf"]["why"])

    def test_a_folded_shelf_still_lists_every_unexamined_block(self):
        from tilth.loam import crossing
        ids = [f"m-fold{k:02d}" for k in range(5)]
        self.cache(*[(i, 30000) for i in ids], shelf_size=2000)   # one stays whole; four shelved, some folded
        out, _ = self.snap()
        self.build(out)
        items = json.loads((out / "package.json").read_text())
        txt = lambda it: (it.get("content") or [{}])[0].get("text", "")
        shelf = next(txt(it) for it in items if txt(it).startswith(crossing.SHELF))
        self.assertIn("older block(s)", shelf)                    # a fold is really there
        v = crossing.audit(out)
        self.assertEqual(v["result"], "pass", v["reasons"])
        cov = next(c for c in v["coverage"] if "shelf" in c)
        self.assertEqual(cov["shelf"], ids[:4])                    # all four, folded ones included
        self.assertTrue(cov["folded"])
        self.assertEqual(cov["folded"] + cov["visible"], ids[:4])
        self.assertEqual([r["block"] for r in v["ledger"]], [ids[4]])
        from tilth.loam import rotate as lr
        dropped = [lr.carried_data("\n".join(
                    line for line in txt(it).splitlines() if not line.startswith(f"- {cov['visible'][0]} ")))
                   if txt(it).startswith(crossing.SHELF) else it for it in lr.restore_provenance(items)]
        _, _, hold = crossing.ledger(out, v["manifest"], v["digest"], dropped)
        self.assertTrue(any("the shelf accounts for" in h for h in hold), hold)

    def test_ledger_holds(self):
        from tilth.loam import crossing
        self.cache(("m-new002", 40))
        out, _ = self.snap()
        self.build(out)
        items = json.loads((out / "package.json").read_text())
        from tilth.loam import rotate as lr
        items = lr.restore_provenance(items)
        m = crossing.verify_frozen(out)
        changed = [it if "m-new002" not in json.dumps(it, ensure_ascii=False)
                   else lr.carried_data("⟦loam memory · m-new002 · altered⟧") for it in items]
        for case, want in [(changed, "differs from the cache"),
                           (items + [lr.carried_data(crossing.PENDING)], "pending memory slot"),
                           (items + [lr.carried_data("⟦loam memory · m-ghost9 · x⟧")], "neither gated now nor in the cache")]:
            _, _, hold = crossing.ledger(out, m, "d", case)
            self.assertTrue(any(want in h for h in hold), (want, hold))


SECRET = "sk-test-0123456789abcdefSECRET"
FAKE = """
import json, os, sys
from pathlib import Path
sys.path[:0] = [{code!r}, {here!r}]
from tilth.loam import rotate as lr, crossing
if os.environ.get("POINTER_BUDGET"): crossing.POINTER_BUDGET = int(os.environ["POINTER_BUDGET"])
NEW = "01a2b3c4-0000-7000-8000-00000000c0de"
class Fake:
    def __init__(self): pass
    def call(self, method, params, timeout=60):
        path = Path(os.environ["CODEX_HOME"]) / "sessions" / f"rollout-2026-10-07T10-00-00-{{NEW}}.jsonl"
        if method == "thread/start":
            if os.environ.get("TAMPER_BUILD"):     # after check_fire passed: the record changes, not in/
                for b in (Path(os.environ["HOME"]).parent / "state/words/crossings").glob("*/build.json"):
                    d = json.loads(b.read_text()); sel = d["selection"]
                    sel["pointers"] = [[k, "0" * 64] for k, _ in sel["pointers"][1:]]
                    sel["folded"] = sel.get("folded", [])[1:]
                    b.write_text(json.dumps(d))
            if os.environ.get("NO_ROLLOUT"):          # Codex names no file, and none is written
                return {{"thread": {{"id": NEW}}}}
            return {{"thread": {{"id": NEW, "path": str(path)}}}}
        assert method == "thread/inject_items", method
        rows = [{{"type": "session_meta", "payload": {{"id": NEW}}}},
                {{"type": "response_item", "payload": {{"type": "message", "role": "developer",
                  "content": [{{"type": "input_text", "text": "codex's own instructions"}}], "id": "x0"}}}}]
        for k, it in enumerate(params["items"]):
            it = dict(it, id=f"i{{k}}", internal_chat_message_metadata_passthrough={{"turn_id": "auto-compact-0"}})
            if os.environ.get("LATE") and k == 2:           # someone goes on in the old window meanwhile
                with open({rollout!r}, "a") as f:
                    f.write(os.environ["LATE"])
            if os.environ.get("TAMPER") and k == 2:
                it["output" if "output" in it else "content"] = "changed in transit"
            rows.append({{"type": "response_item", "payload": it}})
        if not os.environ.get("NO_ROLLOUT"):
            path.write_text("".join(json.dumps(r) + "\\n" for r in rows))
        return {{}}
    def close(self): pass
real_append, real_write = lr._append, lr.write_atomic
def held():
    import fcntl
    f = open(crossing.stores(lr)["state_lock"], "a+")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB); fcntl.flock(f, fcntl.LOCK_UN); return "free"
    except BlockingIOError:
        return "held"
    finally:
        f.close()
def append(path, text):
    if os.environ.get("LOCKPROBE") and (path == lr.BLOCKS or path.name == "pointers.jsonl"):
        import subprocess
        probe = "import fcntl,sys; f=open(sys.argv[1],'a+')\\ntry: fcntl.flock(f, fcntl.LOCK_EX|fcntl.LOCK_NB); print('free')\\nexcept BlockingIOError: print('held')"
        r = subprocess.run([sys.executable, "-c", probe, str(crossing.stores(lr)["state_lock"])], capture_output=True, text=True)
        open(os.environ["LOCKPROBE"], "a").write(path.name + " " + r.stdout.strip() + "\\n")
    if os.environ.get("REGISTER_FAIL") and path == lr.BLOCKS: raise OSError("cannot register")
    if os.environ.get("POINTERS_FAIL") and path.name == "pointers.jsonl": raise OSError("cannot record pointers")
    return real_append(path, text)
lr._append = append
def write_atomic(path, text):
    real_write(path, text)
    if os.environ.get("RM_BUILD") and path == lr.LINE:
        for b in (Path(os.environ["HOME"]).parent / "state/words/crossings").glob("*/build.json"): b.unlink()
lr.write_atomic = write_atomic
from tilth.loam import durable as _C                  # LINE is written through durable_write
_real_durable = _C.durable_write
def durable_write(path, data, mode=0o600):
    _real_durable(path, data, mode)
    if os.environ.get("RM_BUILD") and Path(path) == lr.LINE:
        for b in (Path(os.environ["HOME"]).parent / "state/words/crossings").glob("*/build.json"): b.unlink()
_C.durable_write = durable_write
if os.environ.get("PRUNE_FAIL"):
    def boom(*a, **k): raise OSError("disk full while pruning")
    crossing.prune = boom
if os.environ.get("MARK_FAIL"):
    real = crossing.write_private
    def mark(path, data):
        if path.name == "fired.json": raise OSError("cannot mark")
        return real(path, data)
    crossing.write_private = mark
print(crossing.fire(Path({rollout!r}), lambda *a, **k: None, server=Fake, edit=os.environ.get("EDIT"),
                    requested=json.loads(os.environ["REQUESTED"]) if os.environ.get("REQUESTED") else None))
print('loam_memory imported:', 'loam_memory' in sys.modules)
"""


class Fire(Crossing):
    def setUp(self):
        super().setUp()
        r = self.root
        (r / "secret.env").write_text(f"API_KEY={SECRET}\n")
        (r / "gitbin").mkdir()                # git, except where a flag file says to fail
        (r / "gitbin/git").write_text(
            "#!/bin/sh\n"
            f'echo "$@" >> "{r}/git-calls"\n'
            f'[ "$1" = check-ignore ] && [ -f "{r}/fail-check" ] && exit 128\n'
            f'exec {shutil.which("git")} "$@"\n')
        (r / "gitbin/git").chmod(0o755)
        (r / "tilth.toml").write_text(
            '[paths]\n'
            f'state = "{r}/state"\narchive = "{r}/arch/threads"\n'
            f'secret_files = ["{r}/secret.env"]\n'
            f'[house]\nbox = "{r}/box"\n')
        rows = []
        for i in range(4):
            rows += turn(f"t{i}", f"Ada asks {i}", f"Node answers {i}, key {SECRET}", tools=2)
        write_rollout(self.rollout, rows)
        self.env["PATH"] = f"{r}/gitbin:" + self.env.get("PATH", os.environ["PATH"])

    def py(self, code, ok=True, env=None):
        r = subprocess.run(["python3", "-c", code], env={**self.env, **(env or {})}, capture_output=True,
                           text=True, timeout=300)
        if ok:
            self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def fire(self, **env):
        code = FAKE.format(code=str(SRC), here=str(HERE), rollout=str(self.rollout))
        return self.py(code, env=env).stdout

    def built(self, name="c1", **kw):
        out, _ = self.snap(name, **kw)
        self.build(out)
        from tilth.loam import crossing
        return out, crossing.audit(out)

    def archive(self, out):
        code = (f"import sys,json; sys.path[:0]=[{str(SRC)!r},{str(HERE)!r}]\n"
                f"from tilth.loam import crossing; from pathlib import Path; o=Path({str(out)!r})\n"
                f"d,h,new=crossing.archive_prefix(o, json.loads((o/'in/meta.json').read_text())); print(d, h, new)")
        return self.py(code, ok=False)

    def test_fire_switches_on_exactly_the_audited_bytes(self):
        out = self.fire()
        self.assertIn("Rotated.", out)
        self.assertIn("01a2b3c4-0000-7000-8000-00000000c0de", (self.root / "box/node/LINE").read_text())
        import gzip
        arch = next((self.root / "arch/threads").glob("*.gz"))
        body = gzip.open(arch, "rt").read()
        prefix = self.rollout.read_text()
        self.assertEqual(body, prefix[:prefix.rfind("\n") + 1].replace(SECRET, "[loam:redacted]"))
        self.assertNotIn(SECRET, body)                       # the archive is redacted
        self.assertFalse(body.endswith('"task_sta'))           # the prefix, not the live file
        self.assertLess(len(body), len(self.rollout.read_text()))
        crossing_dir = next((self.root / "state/words/crossings").iterdir())
        v = json.loads((crossing_dir / "verdict.json").read_text())
        self.assertEqual(v["result"], "pass")

    def test_fire_refuses_a_window_that_differs_on_read_back(self):
        out = self.fire(TAMPER="1")
        self.assertIn("Not switched: item 2", out)
        self.assertFalse((self.root / "box/node/LINE").exists())

    def test_fire_refuses_when_the_new_rollout_is_nowhere(self):
        out = self.fire(NO_ROLLOUT="1")
        self.assertIn("Not switched: the new rollout is not on disk", out)
        self.assertFalse((self.root / "box/node/LINE").exists())

    def test_hold_verdict_refuses(self):
        from tilth.loam import crossing
        out, v = self.built()
        self.assertEqual(v["result"], "pass")
        v["result"] = "hold"
        crossing.write_private(out / "verdict.json", crossing.canonical(v))
        with self.assertRaisesRegex(RuntimeError, "no passing verdict"):
            crossing.check_fire(out)

    def test_one_changed_byte_is_refused(self):
        from tilth.loam import crossing
        out, _ = self.built()
        crossing.check_fire(out)                             # passes untouched
        pkg = bytearray((out / "package.json").read_bytes())
        pkg[-3] ^= 1
        crossing.write_private(out / "package.json", bytes(pkg))
        with self.assertRaisesRegex(RuntimeError, "not the package the verdict judged"):
            crossing.check_fire(out)

    def test_a_pass_for_a_different_crossing_is_refused(self):
        from tilth.loam import crossing
        a, va = self.built("a", as_of=self.t0 + 59)
        b, vb = self.built("b", as_of=self.t0 + 3600)
        self.assertNotEqual(va["digest"], vb["digest"])
        crossing.write_private(a / "verdict.json", crossing.canonical(vb))   # b's pass on a
        with self.assertRaisesRegex(RuntimeError, "not the snapshot the verdict judged"):
            crossing.check_fire(a)
        forged = dict(vb, manifest=va["manifest"])                           # a's manifest, b's digest
        crossing.write_private(a / "verdict.json", crossing.canonical(forged))
        with self.assertRaisesRegex(RuntimeError, "not the package the verdict judged"):
            crossing.check_fire(a)
        crossing.write_private(a / "package.json", (b / "package.json").read_bytes())   # and b's package
        with self.assertRaisesRegex(RuntimeError, "now builds to"):
            crossing.check_fire(a)                           # caught by the rebuild

    def test_archive_bytes_are_bound_at_snapshot(self):
        out, _ = self.built()
        r1 = self.archive(out)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertTrue(r1.stdout.strip().endswith("True"))
        (self.root / "secret.env").write_text("API_KEY=a-different-secret-entirely\n")   # after the verdict
        r2 = self.archive(out)                               # a retry: the same bytes, reused
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertTrue(r2.stdout.strip().endswith("False"))
        import gzip
        arch = next((self.root / "arch/threads").glob("*.gz"))
        self.assertEqual(arch.read_bytes(), (out / "in/archive.gz").read_bytes())
        self.assertNotIn(SECRET, gzip.decompress(arch.read_bytes()).decode())
        arch.write_bytes(gzip.compress(b"someone else's bytes"))
        r3 = self.archive(out)
        self.assertNotEqual(r3.returncode, 0)
        self.assertIn("refusing a collision", r3.stderr)

    def test_read_back_counts_exactly(self):
        from tilth.loam import crossing
        items = [{"type": "message", "role": "developer", "content": [{"type": "input_text",
                  "text": "=== loam === nonce n0 · rotated x"}]}]
        extra = {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "extra"}]}
        f = self.root / "back.jsonl"
        def rollout(payloads):
            f.write_text("".join(json.dumps({"type": "response_item", "payload": dict(p, id="i")}) + "\n"
                                 for p in payloads))
            return crossing.read_back(f, items, "n0")
        self.assertIsNone(rollout(items))
        self.assertIn("holds 2 items", rollout(items + [extra]))   # one item too many
        self.assertIn("header is not in", rollout([]))

    def test_read_back_rejects_role_changes_even_when_text_matches(self):
        from tilth.loam import crossing, rotate
        nonce = "example"
        header = rotate.dev(f"=== loam === nonce {nonce} · check")
        notes = rotate.carried_data(rotate.NOTES + "\nSynthetic carry note")
        path = self.root / "changed-role.jsonl"
        write_rollout(path, [event("response_item", header),
                             event("response_item", {**notes, "role": "developer"})])
        self.assertIn("item 1", crossing.read_back(path, [header, notes], nonce))

    def test_a_git_error_inside_a_repo_is_refused(self):
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / ".gitignore").write_text("state/words/\n")
        (self.root / "fail-check").touch()                   # ignored, but git can't say so
        out = self.fire()
        self.assertIn("Not fired", out)
        self.assertIn("check-ignore 128", out)

    def test_git_is_only_ever_asked_questions(self):
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / ".gitignore").write_text("state/\n")
        self.assertIn("Rotated.", self.fire())
        self.helper(f"lr.archive(Path({str(self.rollout)!r}))")
        words = set((self.root / "git-calls").read_text().split())
        self.assertIn("check-ignore", words)
        self.assertEqual(words & {"init", "add", "commit", "push", "remote"}, set())

    def test_a_repository_around_the_archive_never_gets_it(self):
        git = lambda *a: subprocess.run(["git", "-C", str(self.root), *a], capture_output=True, text=True, check=True).stdout
        git("init", "-q")                                         # as a home folder kept in git
        (self.root / ".gitignore").write_text("state/\n")
        self.assertIn("Rotated.", self.fire())
        self.assertTrue(list((self.root / "arch/threads").glob("*.gz")))
        git("add", "-A")                                          # its owner's own habit
        self.assertNotIn("arch/", git("ls-files"))
        shutil.rmtree(self.root / "arch")
        (self.root / "arch/threads").mkdir(parents=True)          # a folder of theirs, which git tracks
        self.assertIn("is not ignored by git", self.fire())
        self.assertEqual(list((self.root / "arch/threads").iterdir()), [])

    def test_an_ignore_rule_with_exceptions_is_not_enough(self):
        git = lambda *a: subprocess.run(["git", "-C", str(self.root), *a], capture_output=True, text=True, check=True).stdout
        git("init", "-q")
        (self.root / ".gitignore").write_text("state/\n")
        d = self.root / "arch/threads"; d.mkdir(parents=True)
        (d / ".gitignore").write_text("*\n!*.gz\n")                # ignores a probe, tracks the archive
        self.assertIn("is not ignored by git", self.fire())
        (self.root / "rules").write_text("*\n")
        (d / ".gitignore").unlink()
        (d / ".gitignore").symlink_to(self.root / "rules")         # git doesn't follow it
        self.assertIn("is not ignored by git", self.fire())
        (d / ".gitignore").unlink()
        (d / ".gitignore").write_text("*\n")
        (d / "old.gz").write_bytes(b"x")
        git("add", "-f", "arch/threads/old.gz")                    # tracked already, so ignoring doesn't help
        self.assertIn("holds files git tracks", self.fire())

    def test_an_inherited_git_dir_is_not_followed(self):
        other = self.root / "other"
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        self.assertIn("Rotated.", self.fire(GIT_DIR=str(other / ".git")))

    def test_retention_keeps_holds_and_recent_successes(self):
        from tilth.loam import crossing
        root = self.root / "crossings"
        root.mkdir()
        now = int(time.time())
        named = lambda age: f"{now - age * 86400}-{age:012x}"                                     # as fire() names them
        a, b, c, d1, hold = (named(x) for x in (10, 9, 8, 1, 30))
        for name, age, fired in [(a, 10, True), (b, 9, True), (c, 8, True), (d1, 1, True), (hold, 30, False)]:
            d = root / name
            (d / "in").mkdir(parents=True)
            (d / "in/meta.json").write_text(json.dumps({"as_of": int(name[:10]), "nonce": name[11:]}))      # from before owner.json
            (d / "in").chmod(0o500)
            if fired:
                (d / "fired.json").write_text(json.dumps({"as_of": now - age * 86400}))
        logged = []
        crossing.prune(root, lambda **k: logged.append(k))
        self.assertEqual({p.name for p in root.iterdir()}, {c, d1, hold})
        self.assertEqual({k["crossing"] for k in logged}, {a, b})
        self.assertTrue(all(k["stage"] == "pruned" and k["bytes"] > 0 for k in logged))
        stopped = [named(x) for x in range(25, 20, -1)]                                           # before the switch, again and again
        sign = lambda d: (d / crossing.OWNER).write_text(json.dumps({"crossing": d.name}))
        for name in stopped:                                                                      # one didn't get as far as its copy
            (root / name).mkdir()
            sign(root / name)
        during = root / named(40)                                                                 # stopped during it: recovery may need it
        during.mkdir()
        sign(during)
        (during / crossing.AFTERMATH).write_text("{}")
        saved = root / "hand-saved-audit"                                                         # not Tilth's
        saved.mkdir()
        (saved / "notes").write_text("mine")
        (root / named(41)).symlink_to(saved)
        (root / named(42) / "in").mkdir(parents=True)                                             # the right name, and nothing that says so
        (root / named(42) / "notes.txt").write_text("mine")
        (root / named(43)).mkdir()                                                                # says so through a link
        (saved / "meta.json").write_text(json.dumps({"as_of": int(named(43)[:10]), "nonce": named(43)[11:]}))
        (root / named(43) / "in").symlink_to(saved)
        (root / named(44)).mkdir()                                                                # another's
        (root / named(44) / crossing.OWNER).write_text(json.dumps({"crossing": named(45)}))
        crossing.prune(root, lambda **k: None)
        self.assertEqual({p.name for p in root.iterdir()},
                         {c, d1, *stopped[-3:], during.name, saved.name, *(named(x) for x in (41, 42, 43, 44))})
        self.assertEqual((saved / "notes").read_text(), "mine")

    def test_a_folder_that_was_there_already_is_made_private(self):
        arch = self.root / "arch/threads"
        arch.mkdir(parents=True)
        arch.chmod(0o755)
        self.assertIn("Rotated.", self.fire())
        self.assertEqual(arch.stat().st_mode & 0o777, 0o700)

    def test_a_crossing_a_person_approved_leaves_no_message_behind_either(self):
        for late in (json.dumps(event("response_item", message("user", "wait, one more thing"))) + "\n", '{"type": "event_msg", "payl'):
            before = self.rollout.read_bytes()
            self.assertIn("someone is using this window", self.fire(LATE=late))
            self.assertFalse((self.root / "box/node/LINE").exists())
            self.rollout.write_bytes(before)
        self.assertIn("Rotated.", self.fire())

    def test_a_changed_conversation_stopped_again_and_again_fills_no_disk(self):
        for _ in range(5):
            self.assertIn("changed after you asked", self.fire(EDIT="another"))
        self.assertEqual(len(list((self.root / "state/words/crossings").iterdir())), 3)

    def test_a_failure_after_the_switch_still_reports_the_switch(self):
        for flag, said in [("PRUNE_FAIL", "pruning old crossings failed"), ("MARK_FAIL", "marking the crossing fired failed")]:
            with self.subTest(flag):
                line = self.root / "box/node/LINE"
                if line.exists():
                    line.unlink()
                out = self.fire(**{flag: "1"})
                self.assertTrue(out.startswith("Rotated."), out)
                self.assertIn(said, out)
                self.assertIn("01a2b3c4-0000-7000-8000-00000000c0de", line.read_text())
                rows = [json.loads(l) for l in (self.root / "state/rotations.jsonl").read_text().splitlines()]
                self.assertTrue(any(r.get("stage") == "post-switch-warning" for r in rows))

    def test_fire_appends_ledger_rows(self):
        self.cache(("m-new002", 40))
        out = self.fire()
        self.assertIn("Rotated.", out)
        rows = [json.loads(l) for l in (self.root / "state/words/memory/ledger.jsonl").read_text().splitlines()]
        v = json.loads(next((self.root / "state/words/crossings").iterdir()).joinpath("verdict.json").read_text())
        self.assertEqual([(r["kind"], r.get("block"), r["digest"], r["result_of_verdict"]) for r in rows],
                         [("block", "m-new002", v["digest"], "pass"), ("coverage", None, v["digest"], "pass")])
        self.assertEqual(rows[1]["manifest"], v["manifest"])

    def test_coverage_survives_pruning(self):
        from tilth.loam import crossing
        ids = [f"m-fold{k:02d}" for k in range(5)]
        self.cache(*[(i, 30000) for i in ids], shelf_size=2000)
        self.assertIn("Rotated.", self.fire())
        root = self.root / "state/words/crossings"
        fired = next(root.iterdir())
        old = int(time.time()) - 30 * 86400
        for d, age in [(fired, old)] + [(root / f"{int(time.time()) - k}-{k:012x}", int(time.time()) - k) for k in range(2)]:
            d.mkdir(exist_ok=True)
            (d / crossing.OWNER).write_text(json.dumps({"crossing": d.name}))
            d.chmod(0o700)
            (d / "fired.json").unlink(missing_ok=True)
            (d / "fired.json").write_text(json.dumps({"as_of": age}))
        crossing.prune(root, lambda **k: None)
        self.assertFalse(fired.exists(), "the fired crossing was pruned")
        rows = [json.loads(l) for l in (self.root / "state/words/memory/ledger.jsonl").read_text().splitlines()]
        cov = next(r for r in rows if r["kind"] == "coverage")["coverage"]
        shelf = next(c for c in cov if "shelf" in c)
        self.assertEqual(shelf["shelf"], ids[:4])
        self.assertTrue(shelf["folded"])

    def test_fire_uses_a_ripe_block_and_registers_it_only_after_the_switch(self):
        self.long_history()
        self.ripe_for_aged("m-ripe02")
        blocks = self.root / "state/words/memory/blocks.jsonl"
        self.assertFalse(blocks.exists())
        out = self.fire()
        self.assertIn("Rotated.", out)
        self.assertIn("loam_memory imported: False", out)      # no model anywhere in the crossing
        self.assertEqual([json.loads(l)["id"] for l in blocks.read_text().splitlines()], ["m-ripe02"])
        ptr = [json.loads(l) for l in (self.root / "state/words/memory/pointers.jsonl").read_text().splitlines()]
        self.assertEqual(ptr[-1]["keys"], [])

    def test_fire_records_the_pointer_set(self):
        self.long_history()
        out = self.fire()
        self.assertIn("Rotated.", out)
        ptr = [json.loads(l) for l in (self.root / "state/words/memory/pointers.jsonl").read_text().splitlines()]
        self.assertTrue(ptr[-1]["keys"])
        self.assertFalse((self.root / "state/words/memory/blocks.jsonl").exists())
        self.assertIn(f"Old exchanges listed: {len(ptr[-1]['keys'])} (", out)
        self.assertNotIn("the request showed", out)                           # a direct fire has no request

    def test_fire_reports_the_requested_split_beside_its_own(self):
        """What the approver was shown may differ from what fires: FIRE plans the window after
        the agent's request turn, and a carried key hashes this snapshot's archive name. So the
        request's split is said and logged beside the fired one, never compared as a gate."""
        self.long_history()
        shown = {"total": 1, "visible": 1, "folded": 0}
        out = self.fire(REQUESTED=json.dumps(shown))
        self.assertIn("Rotated.", out)
        self.assertIn("the request said 1, and the window grew after it", out)
        log = [json.loads(l) for l in (self.root / "state/rotations.jsonl").read_text().splitlines()]
        built = next(r for r in log if r.get("stage") == "built")
        self.assertEqual(built["requested_pointers"], shown)
        self.assertEqual(built["pointers"]["total"], built["pointers"]["visible"] + built["pointers"]["folded"])
        self.assertNotEqual(built["pointers"], shown)

    def test_nothing_read_after_the_switch_can_misreport_it(self):
        self.long_history()
        out = self.fire(RM_BUILD="1")                  # build.json vanishes the moment LINE moves
        self.assertTrue(out.startswith("Rotated."), out)

    def test_a_failed_registration_is_repaired_by_the_next_crossing(self):
        self.long_history()
        self.ripe_for_aged("m-ripe03")
        out = self.fire(REGISTER_FAIL="1")
        self.assertTrue(out.startswith("Rotated."), out)
        self.assertIn("the next crossing will repair it", out)
        self.assertTrue((self.root / "state/words/memory/pending-commit.json").exists())
        blocks = self.root / "state/words/memory/blocks.jsonl"
        self.assertFalse(blocks.exists())
        self.assertIn("Rotated.", self.fire())          # the next crossing
        self.assertEqual([json.loads(l)["id"] for l in blocks.read_text().splitlines()], ["m-ripe03"])
        self.assertFalse((self.root / "state/words/memory/pending-commit.json").exists())
        log = [json.loads(l) for l in (self.root / "state/rotations.jsonl").read_text().splitlines()]
        self.assertTrue(any(r.get("stage") == "recovered" for r in log))
        second = sorted((self.root / "state/words/crossings").iterdir())[-1]
        v = json.loads((second / "verdict.json").read_text())
        self.assertIn("m-ripe03", json.dumps(v["ledger"]) + json.dumps(v["coverage"]))   # still in the window

    def test_a_failed_pointer_record_is_repaired_by_the_next_crossing(self):
        self.long_history()
        out = self.fire(POINTERS_FAIL="1")
        self.assertTrue(out.startswith("Rotated."), out)
        first = sorted((self.root / "state/words/crossings").iterdir())[-1]
        keys = [k for k, _ in json.loads((first / "build.json").read_text())["selection"]["pointers"]]
        self.assertTrue(keys)
        self.assertIn("Rotated.", self.fire())
        rows = [json.loads(l) for l in (self.root / "state/words/memory/pointers.jsonl").read_text().splitlines()]
        v1 = json.loads((first / "verdict.json").read_text())
        self.assertEqual(rows[0]["digest"], v1["digest"])               # the first crossing's set, recovered
        second = sorted((self.root / "state/words/crossings").iterdir())[-1]
        sel2 = json.loads((second / "build.json").read_text())["selection"]
        self.assertTrue(set(keys) <= set(sel2["eligible"]))             # carried, not dropped

    # ---- the bounded pointer display, end to end

    def history(self, n):
        rows = []
        for i in range(n):                          # long_history's turns, then more: earlier keys stay the same
            rows += turn(f"t{i}", f"Ada asks {i} " + "w" * 6000, f"Node answers {i} " + "v" * 6000)
        write_rollout(self.rollout, rows)

    def rows(self):
        return [json.loads(l) for l in (self.root / "state/words/memory/pointers.jsonl").read_text().splitlines()]

    def last(self):
        return sorted((self.root / "state/words/crossings").iterdir())[-1]

    def test_fire_commits_the_checked_selection_not_the_record(self):
        self.long_history()
        out = self.fire(POINTER_BUDGET="250", TAMPER_BUILD="1")      # build.json altered after check_fire
        self.assertTrue(out.startswith("Rotated."), out)
        v = json.loads((self.last() / "verdict.json").read_text())
        judged = [r for r in v["ledger"] if r["kind"] == "pointer"][0]["pointers"]
        self.assertTrue(judged)
        self.assertEqual(self.rows()[-1]["keys"], judged)              # the record could not steer the commit
        tampered = json.loads((self.last() / "build.json").read_text())["selection"]["pointers"]
        self.assertNotEqual(tampered, judged)

    def test_a_rebuilt_selection_unlike_the_verdict_is_refused(self):
        from tilth.loam import crossing
        self.long_history()
        out, v = self.built()
        self.assertEqual(v["result"], "pass", v["reasons"])
        crossing.check_fire(out)
        crossing.write_private(out / "verdict.json", crossing.canonical(dict(v, selection_sha256="0" * 64)))
        with self.assertRaisesRegex(RuntimeError, "selects a different set"):
            crossing.check_fire(out)
        crossing.write_private(out / "verdict.json", crossing.canonical(
            {k: x for k, x in v.items() if k != "selection_sha256"}))
        with self.assertRaisesRegex(RuntimeError, "binds no selection"):
            crossing.check_fire(out)

    def test_pointers_fold_across_crossings_and_stay_reachable(self):
        self.ripen_off()
        self.history(12)
        self.assertIn("Rotated.", self.fire(POINTER_BUDGET="250"))
        first = self.rows()[-1]["keys"]
        self.history(18)                                               # more words: more exchanges age
        self.assertIn("Rotated.", self.fire(POINTER_BUDGET="250"))
        second = self.rows()[-1]["keys"]
        self.assertEqual(second[:len(first)], first)                   # carried whole, in order
        self.assertGreater(len(second), len(first))
        sel = json.loads((self.last() / "build.json").read_text())["selection"]
        self.assertEqual(sel["folded"] + sel["visible"], [k for k, _ in second])
        self.assertTrue(set(k for k, _ in first) & set(sel["folded"]))   # old keys folded, not lost
        old = next(k for k, _ in first if k in sel["folded"])
        out = self.helper(f"""
from tilth.loam import blocks
import shutil
print(blocks.search('Ada asks 0 '))
shutil.rmtree(lr.WORDS / 'crossings', ignore_errors=True)        # what prune() can remove, and more
print(blocks.recall({old!r}))""")
        self.assertIn(old[:8], out)                                    # found by search
        self.assertIn(f"[{old[:8]} · ", out)                           # opened by recall, crossings gone
        self.assertNotIn("nothing recorded", out)

    def test_a_folded_key_with_a_broken_record_holds_then_recovers(self):
        self.ripen_off()
        self.history(12)
        self.assertIn("Rotated.", self.fire(POINTER_BUDGET="250"))
        sel = json.loads((self.last() / "build.json").read_text())["selection"]
        k = sel["folded"][0]
        r = json.loads(self.helper(f"print(json.dumps(lr.receipts()[{k!r}]))"))
        words = Path(r["file"])
        good = words.read_bytes()
        lines = good.decode().splitlines(True)
        a, b = r["lines"]
        lines[a - 1] = lines[a - 1].rstrip("\n") + " (altered)\n"         # its record no longer hashes
        words.write_text("".join(lines))
        rows_before = self.rows()
        out = self.fire(POINTER_BUDGET="250")
        self.assertTrue(out.startswith("HOLD"), out)
        self.assertIn(k, out)                                          # the reason names the key
        stopped = lambda: [d for d in (self.root / "state/words/crossings").iterdir() if not (d / "fired.json").exists()]
        for _ in range(4):                                             # however often it is asked for
            self.assertTrue(self.fire(POINTER_BUDGET="250").startswith("HOLD"))
        self.assertEqual(len(stopped()), 3)
        self.assertEqual(self.rows(), rows_before)                     # the pointer set is untouched
        self.assertFalse((self.root / "state/words/memory/pending-commit.json").exists())
        words.write_bytes(good)                                        # repaired
        self.assertIn("Rotated.", self.fire(POINTER_BUDGET="250"))
        self.assertIn(k, [x for x, _ in self.rows()[-1]["keys"]])

    def test_recovery_commits_the_full_folded_set(self):
        self.long_history()
        out = self.fire(POINTER_BUDGET="250", POINTERS_FAIL="1")
        self.assertTrue(out.startswith("Rotated."), out)
        first = self.last()
        sel = json.loads((first / "build.json").read_text())["selection"]
        self.assertTrue(sel["folded"])
        pending = json.loads((self.root / "state/words/memory/pending-commit.json").read_text())
        self.assertEqual(pending["pointers"], sel["pointers"])           # the full set, not the visible suffix
        self.assertIn("Rotated.", self.fire(POINTER_BUDGET="250"))
        self.assertEqual(self.rows()[0]["keys"], sel["pointers"])

    def test_a_later_block_covers_a_folded_key(self):
        from tilth.loam import crossing
        self.long_history()
        self.assertIn("Rotated.", self.fire(POINTER_BUDGET="250"))
        sel = json.loads((self.last() / "build.json").read_text())["selection"]
        k = sel["folded"][0]
        self.helper(f"""
have = lr.receipts()
b = {{'id': 'm-late01', 'keys': [{k!r}], 'span': 'a to b', 'shelf': 'one old exchange', 'source_toks': 1,
     'block_toks': 1, 'block': lr.FENCE + ' · m-late01 · a to b⟧' + chr(10) + 'said it.' + chr(10) + '⟦/loam memory⟧',
     'gate': {{'first_audit': {{'supported': 1}}, 'repaired': 0, 'dropped': 0}},
     'receipts': {{{k!r}: have[{k!r}]['sha']}}, 't': '2026-10-21T10:00:00Z'}}
open(crossing.stores(lr)['ripe'], 'a').write(json.dumps(b) + chr(10))""")
        self.assertIn("Rotated.", self.fire(POINTER_BUDGET="250"))
        sel2 = json.loads((self.last() / "build.json").read_text())["selection"]
        self.assertEqual(sel2["blocks"], ["m-late01"])
        self.assertNotIn(k, [x for x, _ in sel2["pointers"]])
        self.assertNotIn(k, [x for x, _ in self.rows()[-1]["keys"]])
        v = json.loads((self.last() / "verdict.json").read_text())
        self.assertEqual(v["result"], "pass", v["reasons"])

    def test_a_pending_commit_without_its_switch_is_discarded(self):
        self.helper("""
lr.MEMORY.mkdir(parents=True, exist_ok=True)
crossing.write_private(crossing.pending_path(lr), crossing.canonical(
    {"digest": "d", "old": "o", "new": "never-switched", "t": "t", "blocks": [], "pointers": []}))
print(crossing.recover(lr))
assert not crossing.pending_path(lr).exists()""")

    def test_chosen_blocks_that_cannot_stay_whole_are_demoted(self):
        self.long_history()
        self.helper(f"""
p = lr.plan(Path({str(self.rollout)!r})); lr.age_words(p)
keys = [e['key'] for e in p['aging']]; have = lr.receipts()
lr.MEMORY.mkdir(parents=True, exist_ok=True)
for bid, ks in (('m-half01', keys[:len(keys)//2]), ('m-half02', keys[len(keys)//2:])):
    b = {{'id': bid, 'keys': ks, 'span': 'a to b', 'shelf': 's', 'source_toks': 1, 'block_toks': 1,
         'block': lr.FENCE + ' · ' + bid + ' · a to b⟧' + chr(10) + 'said ' + 'q' * 22000 + chr(10) + '⟦/loam memory⟧',
         'gate': {{'first_audit': {{'supported': 1}}, 'repaired': 0, 'dropped': 0}},
         'receipts': {{k: have[k]['sha'] for k in ks}}, 't': 't'}}
    open(crossing.stores(lr)['ripe'], 'a').write(json.dumps(b) + chr(10))""")
        out, _ = self.snap()
        self.build(out)
        sel = json.loads((out / "build.json").read_text())["selection"]
        self.assertEqual((sel["blocks"], sel["demoted"]), (["m-half02"], ["m-half01"]))
        aged = sel["aged"]
        self.assertEqual([k for k, _ in sel["pointers"]], aged[:len(aged) // 2])
        from tilth.loam import crossing
        v = crossing.audit(out)
        self.assertEqual(v["result"], "pass", v["reasons"])

    def test_a_concurrent_reader_is_locked_out_of_the_commit(self):
        self.long_history()
        self.ripe_for_aged("m-ripe04")
        probe = self.root / "probe.txt"
        self.assertIn("Rotated.", self.fire(LOCKPROBE=str(probe)))
        self.assertEqual(probe.read_text().split("\n")[:2], ["blocks.jsonl held", "pointers.jsonl held"])

    def test_the_pending_commit_is_refused_where_git_would_track_it(self):
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / ".gitignore").write_text("state/words/*\n!state/words/memory/\n")   # git would track memory
        out = self.fire()
        self.assertIn("Not fired", out)
        self.assertIn("is not ignored by git", out)

    def test_ripen_refuses_where_git_would_track_memory(self):
        self.ripen("true")
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / ".gitignore").write_text("state/words/*\n!state/words/memory/\n")
        self.long_history()
        out = self.helper(f"print(crossing.ripen(Path({str(self.rollout)!r})))")
        self.assertIn("ripen: refused", out)
        self.assertFalse((self.root / "state/words/memory/ripe.jsonl").exists())
        self.assertFalse((self.root / "state/words/INDEX.jsonl").exists(), "no words written either")

    # ---- [ripen] enabled = false: pointer-only

    def ripen_off(self, value="false"):
        self.ripen(value)

    NO_WRITER = """
from tilth import models
def refuse(*a, **k): raise AssertionError("a writer call was made with ripen off")
models.call = refuse
"""

    def test_ripen_off_makes_no_writer_call_and_writes_nothing(self):
        self.long_history()
        self.ripen_off()
        out = self.helper(self.NO_WRITER + f"print(crossing.ripen(Path({str(self.rollout)!r})))")
        self.assertIn("ripen: off", out)
        self.assertFalse((self.root / "state/words/memory/ripe.jsonl").exists())

    def test_ripen_off_spawns_no_job_from_the_stop_hook(self):
        self.ripen_off()
        out = self.helper("""
import subprocess
def refuse(*a, **k): raise AssertionError("a ripen job was spawned with ripen off")
subprocess.Popen = refuse
crossing.spawn_ripen(Path('unused.jsonl')); print('no job')""")
        self.assertIn("no job", out)

    def test_make_block_is_the_last_gate(self):
        self.ripen_off()
        out = self.helper(self.NO_WRITER + "from tilth.loam import blocks\nprint(blocks.make_block(['0123456789abcdef']))")
        self.assertIn("'rejected'", out)
        self.assertIn("no writer call", out)

    def test_ripen_off_prepare_defers_without_a_writer_call(self):
        self.long_history()
        self.ripen_off()
        out = self.helper(self.NO_WRITER + f"""
p = lr.plan(Path({str(self.rollout)!r})); prep = lr.prepare(p, 'thread')
print(prep['deferred'], prep['what'])""")
        self.assertIn("True ripen off", out)

    def test_ripen_off_reserves_no_block(self):
        self.ripen("true")
        self.long_history()
        show = f"print(lr.plan(Path({str(self.rollout)!r}))['report']['memory']['pending'])"
        on = int(self.helper(show).strip())
        self.ripen_off()
        off = int(self.helper(show).strip())
        self.assertGreater(on, 0)
        self.assertEqual(off, 0)

    def test_ripen_off_still_crosses_with_pointers(self):
        from tilth.loam import crossing
        self.long_history()
        self.ripen_off()
        out, _ = self.snap()                        # the snapshot ages the words, writer or no writer
        self.build(out)
        sel = json.loads((out / "build.json").read_text())["selection"]
        self.assertTrue(sel["aged"])
        self.assertEqual([k for k, _ in sel["pointers"]], sel["aged"])
        w = self.window(out)
        self.assertFalse(any(crossing.PENDING in it["content"][0]["text"] for it in w if it.get("content")))
        self.assertEqual(crossing.audit(out)["result"], "pass")

    def test_ripen_off_the_direct_paths_refuse_before_anything_moves(self):
        self.long_history()
        self.ripen_off()
        out = self.helper(self.NO_WRITER + f"""
import types                                    # the helper's HOME is fake, so user site-packages are absent
ws = types.ModuleType("websockets.sync.client"); ws.unix_connect = None
sys.modules.update({{"websockets": types.ModuleType("websockets"),
                    "websockets.sync": types.ModuleType("websockets.sync"), "websockets.sync.client": ws}})
from tilth.loam import inplace
def refuse(*a, **k): raise AssertionError("got past the refusal")
lr.prepare = lr.archive = refuse
print(lr.fire(Path({str(self.rollout)!r}), None, None))
try: inplace.apply(Path({str(self.rollout)!r}), Path('sock'), 'x')
except RuntimeError as e: print('inplace:', e)""")
        self.assertIn("Not fired: [ripen] is off", out)
        self.assertIn("inplace: [ripen] is off", out)
        self.assertIn("tilth loam rotate --fire`, then `tilth loam approve", out)

    def test_ripen_enabled_must_be_a_boolean(self):
        self.ripen_off('"false"')                   # a string, the easy mistake
        out = self.helper("""
from tilth import config as tc
try: tc.ripen_enabled(); print('accepted')
except ValueError as e: print('refused:', e)""")
        self.assertIn("refused: tilth.toml: [ripen] enabled must be true or false", out)

    def test_a_failed_archive_is_reported_not_raised(self):
        (self.root / "arch").write_text("")                       # a file where a folder must go
        out = self.fire()
        self.assertIn("Not fired: the archive could not be written", out)
        self.assertFalse((self.root / "box/node/LINE").exists())

if __name__ == "__main__":
    unittest.main()
