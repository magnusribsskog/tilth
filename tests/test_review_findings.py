"""Failing tests for Goal 2: made-up-key bypasses past Florence's redaction patch,
plus every other finding from the 2026-12-19 Tilth cold review.

Every test asserts the desired behavior and fails against Tilth 9b5aaae + tilth-redact."""
import io
import json
import re
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import suite_config  # noqa: F401
from tilth import config as tc
from tilth import doctor, install, models
from tilth.loam import inplace, rotate
from tilth.memory import ops as mem_ops
from tilth.memory import recall

ROOT = Path(__file__).resolve().parent.parent
ELISP = ROOT / "src/tilth/memory/memory-write.el"
REVIEW = ROOT / "src/tilth/memory/memory-review.el"

FAKE_SK = "sk-proj-FAKE0123456789abcdefghij0123456789"
FAKE_GHP = "ghp_FAKE0123456789abcdefghij0123456789ab"
FAKE_AKIA = "AKIAFAKE0123456789AB"
FAKE_TOK = "FAKE_BEARER_TOKEN_0123456789abcdef"


def json_row(text: str) -> str:
    return json.dumps({"type": "function_call_output", "output": text})


class RedactBypasses(unittest.TestCase):
    """Made-up keys that still get past Florence's tilth-redact patch."""

    def assertRedacted(self, raw_text: str, secret: str, vals=()):
        body, hits = rotate.redact(json_row(raw_text), list(vals))
        self.assertNotIn(secret, body)
        self.assertNotIn(json.dumps(secret)[1:-1], body)
        self.assertGreaterEqual(hits, 1)

    def test_redact_csi_non_sgr_and_colon_sgr_before_key(self):
        # src/tilth/loam/rotate.py: STARTS only matches SGR ';NNm', missing CSI erase-line/cursor/colon-SGR
        for seq, key in (("\x1b[2K", FAKE_SK), ("\x1b[?25h", FAKE_GHP), ("\x1b[38:2:255:0:0m", FAKE_SK)):
            with self.subTest(seq=repr(seq)):
                self.assertRedacted(seq + key + "\n", key)

    def test_redact_bearer_after_json_escaped_tab_or_newline(self):
        # src/tilth/loam/rotate.py: BEARER uses \s+, which does not match JSON-escaped \t or \n
        for sep in ("\t", "\n"):
            with self.subTest(sep=repr(sep)):
                self.assertRedacted(f"Authorization: Bearer{sep}{FAKE_TOK}", FAKE_TOK)

    def test_redact_reads_characters_written_as_numbers(self):
        # Sophie: the search for signs of a secret came before the line was read
        value = "one&two" * 4
        for name, line, secret in (
                ("a dash in a key", json_row(FAKE_SK).replace("-", "\\u002d", 1), FAKE_SK),
                ("every dash", json_row(FAKE_SK).replace("-", "\\u002D"), FAKE_SK),
                ("a known value", json_row(value).replace("&", "\\u0026"), value),
                ("behind a space", "  " + json_row(value).replace("&", "\\u0026"), value),
                ("a letter of Bearer", json_row(f"Bearer {FAKE_TOK}").replace("B", "\\u0042", 1), FAKE_TOK),
                ("quoted twice", json_row(json_row(FAKE_SK).replace("-", "\\u002d")), FAKE_SK),
                ("a line cut off", json_row(FAKE_SK).replace("-", "\\u002d")[:-2], FAKE_SK),
                ("two kinds in one string", json_row(f"{FAKE_GHP} and " + FAKE_SK.replace("-", "\\u002d")), FAKE_SK)):
            with self.subTest(name):
                body, hits = rotate.redact(line, [value])
                self.assertGreaterEqual(hits, 1)
                plain = re.sub(r"\\+u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), body)
                self.assertNotIn(secret, plain)
                self.assertNotIn(FAKE_GHP, plain)
                if not name.startswith("a line cut"):
                    json.loads(body)

    def test_redact_leaves_other_written_out_characters_alone(self):
        for line in (json_row("caf\u00e9 \x1b[0m done"), json_row("see \\u002d in the table"), "plain \\u0026 text", '  {"a": "\\u0041"}'):
            with self.subTest(line):
                self.assertEqual(rotate.redact(line, ["one&two" * 4]), (line, 0))

    def test_redact_bearer_in_any_case_but_only_as_a_word(self):
        for word in ("bEaReR", "BEARER", "bearer", "\x1b[1mBearer", "x=%0ABearer"):
            with self.subTest(word=repr(word)):
                self.assertRedacted(f"{word} {'Z' * 32}", "Z" * 32)
        for text in ("See torchbearer internationalization-guide.md", "a forbearer Characteristically-long-word"):
            with self.subTest(text):
                self.assertEqual(rotate.redact(text, []), (text, 0))

    def test_redact_double_json_escaped_env_secret(self):
        # src/tilth/loam/rotate.py: redact() only checks 1-level json.dumps, missing nested JSON tool output
        for secret in ('FAKE_ENV_"QUOTE"_0123456789', 'FAKE_ENV_\\SLASH\\_0123456789'):
            with self.subTest(secret=secret):
                nested = json.dumps({"api_key": secret})
                body, hits = rotate.redact(json_row(nested), [secret])
                double_escaped = json.dumps(json.dumps(secret)[1:-1])[1:-1]
                self.assertNotIn(double_escaped, body)
                self.assertGreaterEqual(hits, 1)

    def test_redact_url_encoded_separator_before_key(self):
        # src/tilth/loam/rotate.py: %0A / %3D end in [A-Za-z0-9], defeating STARTS lookbehind
        for url, key in ((f"https://example.test/?q=%0A{FAKE_SK}", FAKE_SK),
                         (f"https://example.test/?k%3D{FAKE_AKIA}", FAKE_AKIA)):
            with self.subTest(url=url):
                self.assertRedacted(url, key)

    def test_redact_truncated_pem_and_pgp_private_key(self):
        # src/tilth/loam/rotate.py: PEM requires matching END ... PRIVATE KEY----- and misses PGP BLOCK
        trunc = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAFAKEKEYMATERIAL0123456789abcdef\n...[truncated]"
        self.assertRedacted(trunc, "MIIEowIBAAKCAQEAFAKEKEYMATERIAL0123456789abcdef")
        pgp = "-----BEGIN PGP PRIVATE KEY BLOCK-----\nlQOYBGFAKEKEYMATERIAL0123456789\n-----END PGP PRIVATE KEY BLOCK-----"
        self.assertRedacted(pgp, "lQOYBGFAKEKEYMATERIAL0123456789")


@unittest.skipUnless(shutil.which("emacs"), "needs Emacs")
class MemoryWriteFindings(unittest.TestCase):
    """Finding 2: memory-write.el Org injection, body corruption, and orphan backup leak."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        r = self.r = Path(self.tmp.name)
        self.org = r / "memory.org"
        self.org.write_text(
            "#+TITLE: Memory\n\n"
            "* [1] Legacy without keywords\n"
            "  :PROPERTIES:\n"
            "  :CATEGORY: test\n"
            "  :CREATED:  2026-01-01\n"
            "  :UPDATED:  2026-01-01\n"
            "  :END:\n\n"
            "  Body discussing properties:\n"
            "  :KEYWORDS: sample-in-body\n\n"
            "* [2] Entry mentioning Relations\n"
            "  :PROPERTIES:\n"
            "  :CATEGORY: test\n"
            "  :KEYWORDS: alpha\n"
            "  :CREATED:  2026-01-02\n"
            "  :UPDATED:  2026-01-02\n"
            "  :END:\n\n"
            "  Intro line.\n"
            "  Relations:\n"
            "  Old prose that must be replaced.\n"
        )
        (r / "tilth.toml").write_text(f'[paths]\nstate = "{r}/state"\nmemory_org = "{self.org}"\n')
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(r),
            "CODEX_HOME": str(r / "codex"),
            "TILTH_CONFIG": str(r / "tilth.toml"),
            "PYTHONPATH": "/elsewhere",
        }

    def tearDown(self):
        self.tmp.cleanup()

    def run_write(self, *args):
        return subprocess.run(
            ["emacs", "--batch", "--load", str(ELISP), "--eval", "(memory-write-cli)", "--", *args],
            env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, start_new_session=True,
        )

    def run_review(self, *args):
        r = subprocess.run(
            ["emacs", "--batch", "--load", str(REVIEW), "--eval", "(memory-review-cli)", "--", *args],
            env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, start_new_session=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        return r.stdout

    def test_memory_add_rejects_multiline_title_injection(self):
        # src/tilth/memory/memory-write.el:135-140 interpolates title verbatim with newlines
        evil_title = "Legit title\n* [999] Injected entry\n  :PROPERTIES:\n  :CATEGORY: hacked\n  :END:\n\n  Injected"
        before = self.org.read_text()
        r = self.run_write("add", evil_title, "test", "kw", "--body", "Normal body.")
        self.assertIn("The title must be one line", r.stderr)       # refused, not mended: the person approved this text
        self.assertEqual(self.org.read_text(), before)
        with patch.object(mem_ops, "MEMORY_ORG", self.org):
            ids = [e["id"] for e in mem_ops.entries()]
        self.assertNotIn(999, ids, f"newline in title injected fake entry [999]: {ids}")

    def test_memory_tag_missing_keywords_does_not_overwrite_body_text(self):
        # src/tilth/memory/memory-write.el:71-88 searches to outline-next-heading instead of :END:
        rev = self.run_review("tag", "1", "realtag")
        r = self.run_write("tag", "1", "realtag", "--review", rev)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        text = self.org.read_text()
        self.assertIn("  :KEYWORDS: sample-in-body", text, "drawer property setter overwrote body prose")

    def test_memory_update_does_not_glue_old_prose_after_body_relations_line(self):
        # src/tilth/memory/memory-write.el:169-178 stops replacing at the first 'Relations:' line in prose
        args = ("update", "2", "--category", "test", "--keywords", "alpha", "--body", "Brand new body.")
        rev = self.run_review(*args)
        r = self.run_write(*args, "--review", rev)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        text = self.org.read_text()
        self.assertNotIn("Old prose that must be replaced.", text, "old prose after body Relations: leaked into update")

    def test_memory_update_keeps_relations_that_have_text_below_them(self):
        # A stricter rule for where the block starts would have taken these relations away with the old body.
        block = "  Relations:\n  - [1] Legacy without keywords  (extends)\n\n  A note written under the relations.\n"
        self.org.write_text(self.org.read_text().replace("  Relations:\n  Old prose that must be replaced.\n", "\n" + block))
        args = ("update", "2", "--category", "test", "--keywords", "alpha", "--body", "Brand new body.")
        r = self.run_write(*args, "--review", self.run_review(*args))
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        text = self.org.read_text()
        self.assertIn(block, text)
        self.assertIn("  Brand new body.\n", text)
        self.assertNotIn("Intro line.", text)

    def test_memory_failed_write_does_not_leak_orphan_history_backup(self):
        # src/tilth/memory/memory-write.el:108-121 backs up before running fn and never cleans up on error
        r = self.run_write("relate", "8888", "1", "depends_on")
        self.assertNotEqual(r.returncode, 0)
        hist = self.r / "state" / "memory-history"
        backups = list(hist.glob("*.org.gz")) if hist.exists() else []
        self.assertEqual(backups, [], f"failed write leaked orphan backup(s): {backups}")


class InstallFinding(unittest.TestCase):
    """Finding 3: tilth init --apply treats a commented-out rule as installed."""

    def test_install_does_not_skip_commented_out_memory_write_rule(self):
        # src/tilth/install.py:223 checks `r not in kept` substring instead of active uncommented lines
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            rules_file = root / "rules" / "default.rules"
            rules_file.parent.mkdir(parents=True)
            commented = '# prefix_rule(pattern=["tilth", "memory", "write"], decision="prompt")\n'
            rules_file.write_text(commented)
            (root / "tilth.toml").write_text("")
            state = root / "state"
            org = root / "memory.org"
            buf = io.StringIO()
            with patch.object(install, "codex_home", return_value=root), \
                 patch.object(install, "recorded", return_value={"hooks": [], "rules": []}), \
                 patch.object(install.tc, "SOURCE", root / "tilth.toml"), \
                 patch.object(install.tc, "path", side_effect=lambda k: {"memory_org": org, "state": state}.get(k)), \
                 patch.object(install.tc, "memory_gate", return_value=True), \
                 redirect_stdout(buf):
                rc = install.init(apply=True)
            self.assertEqual(rc, 0)
            active = [l.strip() for l in rules_file.read_text().splitlines() if l.strip() and not l.lstrip().startswith("#")]
            self.assertIn(
                'prefix_rule(pattern=["tilth", "memory", "write"], decision="prompt")',
                active,
                f"commented-out rule fooled install.init(apply=True); active rules={active}",
            )


class PermissionFindings(unittest.TestCase):
    """Finding 4: raw unredacted copies and archives created with 0644 permissions."""

    def test_rotate_archive_writes_0600_permissions(self):
        # src/tilth/loam/rotate.py:1251-1254 writes .gz with default umask (0644) and never chmods 0600
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            arch = root / "archive"
            src = root / "rollout.jsonl"
            src.write_text('{"type":"event_msg","payload":{"text":"hello"}}\n')
            old_umask = os.umask(0o022)
            try:
                with patch.object(rotate, "ARCHIVE", arch), patch.object(rotate, "ENV_FILES", []):
                    dest, _ = rotate.archive(src)
                mode = stat.S_IMODE(dest.stat().st_mode)
            finally:
                os.umask(old_umask)
            self.assertEqual(mode, 0o600, f"archive mode is {oct(mode)}, expected 0o600")

    def test_inplace_private_copy_never_creates_world_readable_file(self):
        # src/tilth/loam/inplace.py:135-139 opens target with 'xb' (0644), writes/fsyncs, then chmod(0o600)
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            src = root / "rollout.jsonl"
            src.write_text('{"secret":"raw-unredacted"}\n')
            modes_during_write = []
            orig_copy = inplace.shutil.copyfileobj

            def spy_copy(fsrc, fdst, *a, **kw):
                modes_during_write.append(stat.S_IMODE(os.fstat(fdst.fileno()).st_mode))
                return orig_copy(fsrc, fdst, *a, **kw)

            old_umask = os.umask(0o022)
            try:
                with patch.object(rotate, "CODEX_HOME", root), patch.object(inplace.shutil, "copyfileobj", side_effect=spy_copy):
                    inplace.private_copy(src, "copy.jsonl")
            finally:
                os.umask(old_umask)
            self.assertEqual(modes_during_write, [0o600], f"raw copy opened at {[oct(m) for m in modes_during_write]} before chmod")

    def test_inplace_item_source_never_creates_world_readable_file(self):
        # src/tilth/loam/inplace.py:212-213 uses Path.write_text() (0644) before chmod(0o600)
        src_text = Path(inplace.__file__).read_text()
        lines = src_text.splitlines()
        chunk = "\n".join(lines[209:216])
        self.assertNotIn("item_source.write_text(", chunk,
                         f"item_source written with default umask before chmod:\n{chunk}")


class SmallerFindings(unittest.TestCase):
    """Finding 5: doctor line-1 entry, models export KEY=, approve .hold leak, recall redaction."""

    def test_doctor_sees_memory_entry_on_line_1(self):
        # src/tilth/doctor.py:53 checks `"\n* [" not in org.read_text()`, missing an entry on line 1
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            org = root / "memory.org"
            org.write_text("* [1] First line entry\n  :PROPERTIES:\n  :CATEGORY: test\n  :END:\n\n  Body.\n")
            buf = io.StringIO()
            fake_conf = {**tc.CONF, "memory": {**tc.CONF["memory"], "recall": True}}
            with patch.object(tc, "CONF", fake_conf), \
                 patch.object(tc, "path", side_effect=lambda k: org if k == "memory_org" else (root / k if k in ("state", "archive") else None)), \
                 patch.object(models, "flow", return_value=[]), \
                 redirect_stdout(buf):
                doctor.main(["--offline"])   # what it reads here is the memory file, never the network
            self.assertNotIn("the memory file has no entries yet", buf.getvalue())

    def test_models_key_value_accepts_shell_export_syntax(self):
        # src/tilth/models.py:127 checks `name.strip() == s["key"]`, rejecting `export OPENAI_API_KEY=...`
        with tempfile.TemporaryDirectory() as d:
            kf = Path(d) / "keys.env"
            kf.write_text("export FAKE_TEST_KEY=sk-proj-FAKE0123456789abcdefghij\n")
            kf.chmod(0o600)
            with patch.object(tc, "path", side_effect=lambda k: kf if k == "key_file" else None):
                try:
                    got = models.key_value("writer", {"provider": "openai", "model": "m", "key": "FAKE_TEST_KEY"})
                except models.ModelError as e:
                    self.fail(f"key_value() rejected `export KEY=...` line: {e}")
            self.assertEqual(got, "sk-proj-FAKE0123456789abcdefghij")

    def test_approve_cleans_up_mailbox_hold_when_crossing_fails(self):
        # src/tilth/loam/rotate.py:1679-1688 writes MAILBOX/.hold and never removes it if crossing.fire raises
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            mbox = root / "mailbox"
            state = root / "state"
            state.mkdir()
            req = {"id": "req-1", "thread": "t-1", "t": "2026-12-22T00:00:00Z", "estimate": 50000, "edit": "none"}
            rollout = root / "rollout.jsonl"
            rollout.write_text("{}\n")
            req_path = state / "req-1.json"
            req_path.write_text(json.dumps(req))
            buf = io.StringIO()
            with patch.object(rotate, "MAILBOX", mbox), \
                 patch.object(rotate, "STATE", state), \
                 patch.object(rotate, "HOUSE", {**rotate.HOUSE, "say": "echo"}), \
                 patch.object(rotate, "pending_request", return_value=req), \
                 patch.object(rotate, "rollout_of", return_value=(rollout, "rollout.jsonl")), \
                 patch.object(rotate, "turn_open", return_value=False), \
                 patch.object(rotate, "request_file", return_value=req_path), \
                 patch.object(rotate, "log"), \
                 patch("tilth.loam.crossing.fire", side_effect=RuntimeError("boom")), \
                 redirect_stdout(buf):
                out = rotate.approve(state / "deliveries.jsonl", who="test")
            self.assertIn("Not switched", out)
            self.assertFalse((mbox / ".hold").exists(), "MAILBOX/.hold was left behind after crossing.fire() failed")

    def test_recall_redacts_secrets_before_calling_model(self):
        # src/tilth/memory/recall.py:104 sends raw message directly to models.call("recall", ...)
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            folder = root / "recall"
            folder.mkdir()
            found = folder / "found.json"
            captured = []

            class FakeResp:
                text = "none"

            def spy_call(role, system, prompt, **kw):
                captured.append(prompt)
                return FakeResp()

            with patch.object(mem_ops, "entries", return_value=[{"id": 1, "title": "t", "tags": [], "rels": []}]), \
                 patch.object(models, "call", side_effect=spy_call):
                recall.look(f"my api key is {FAKE_SK} please check", folder, found)
            self.assertEqual(len(captured), 1)
            self.assertNotIn(FAKE_SK, captured[0], "recall.look() sent raw secret to recall model without redaction")


if __name__ == "__main__":
    unittest.main()
