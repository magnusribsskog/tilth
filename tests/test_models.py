"""models.py, with no network and no real CLI: what each configured role sends (payload,
provider, model, effort), how failures are reported, and which settings are refused."""
import copy
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parent.parent / "src"), str(Path(__file__).resolve().parent)]
import suite_config  # noqa: F401  (before tilth: the suite never reads this machine's config)
from tilth import models
from tilth import config as tc

CONFIGURED = tomllib.loads('''
[models.writer]
provider = "openai"
model = "gpt-6-sol"
effort = "high"
key = "OPEN-AI"
timeout = 900
retries = 2

[models.auditor]
provider = "claude-cli"
model = "claude-haiku-4-5"
effort = ""
key = ""
timeout = 180

# not one of Tilth's roles: ignored
[models.extra]
provider = "claude-cli"
model = "claude-haiku-4-5-20251001"
effort = ""
key = ""
timeout = 12
''')

SECRET = "sk-test-not-a-real-key-7f3a"
CLAUDE_FLAGS = ["--settings", '{"alwaysThinkingEnabled":false}', "--setting-sources", "",
                "--strict-mcp-config", "--tools", "", "--no-session-persistence"]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.keys = Path(self.tmp.name) / ".env"
        self.keys.write_text(f'OPEN-AI="{SECRET}"\nOPENAI_API_KEY={SECRET}\nANTHROPIC_API_KEY=x\n')
        self.keys.chmod(0o600)
        conf = copy.deepcopy(tc.CONF)
        conf["models"] = copy.deepcopy(tc.DEFAULTS["models"])   # Tilth's defaults, whatever
        conf["paths"]["key_file"] = str(self.keys)              # the config in use says
        self.conf = mock.patch.object(tc, "CONF", conf)
        self.conf.start()

    def tearDown(self):
        self.conf.stop()
        self.tmp.cleanup()

    def configured(self):
        tc.CONF["models"] = tc._merge(tc.DEFAULTS["models"], CONFIGURED["models"])


class FakeRun:
    def __init__(self, out="ok", code=0, exc=None):
        self.calls, self.out, self.code, self.exc = [], out, code, exc

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        if self.exc:
            raise self.exc
        return subprocess.CompletedProcess(argv, self.code, self.out, "boom" if self.code else "")


class FakeOpenAI:
    made = []

    def __init__(self, **kw):
        FakeOpenAI.made.append(kw)
        self.responses = self
        self.kw = kw

    def create(self, **kw):
        FakeOpenAI.made[-1]["create"] = kw
        return mock.Mock(output_text="lines", usage=None)


class ExactCalls(Base):
    def test_claude_explicit_effort_reaches_cli(self):
        self.configured()
        tc.CONF["models"]["auditor"].update(provider="claude-cli", key="", model="claude-haiku-5-5", effort="low")
        run = FakeRun("[2] title → connection")
        with mock.patch.object(subprocess, "run", run):
            result = models.call("auditor", "system", "context")
        argv = run.calls[0][0]
        self.assertEqual(argv[-2:], ["--effort", "low"])
        self.assertEqual(result.effort, "low")

    def test_auditor_runs_exactly_this_claude_command(self):
        self.configured()
        run = FakeRun('{"verdict": "supported"}')
        with mock.patch.object(subprocess, "run", run), mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "k", "ANTHROPIC_AUTH_TOKEN": "t"}):
            r = models.call("auditor", "AUDIT PROMPT", "LINE (said): x")
        argv, kw = run.calls[0]
        self.assertEqual(argv, ["claude", "-p", "--model", "claude-haiku-4-5", *CLAUDE_FLAGS, "--system-prompt", "AUDIT PROMPT"])
        self.assertEqual((kw["input"], kw["timeout"]), ("LINE (said): x", 180))
        self.assertNotIn("ANTHROPIC_API_KEY", kw["env"]); self.assertNotIn("ANTHROPIC_AUTH_TOKEN", kw["env"])
        self.assertFalse(kw["cwd"].startswith(str(Path.home())))
        self.assertEqual((r.provider, r.model, r.effort, r.text), ("claude-cli", "claude-haiku-4-5", "", '{"verdict": "supported"}'))

    def test_writer_makes_exactly_this_responses_call(self):
        self.configured()
        FakeOpenAI.made = []
        with mock.patch("openai.OpenAI", FakeOpenAI):
            r = models.call("writer", "BRIEF", "=== EXCHANGE k ===\nv")
        made = FakeOpenAI.made[0]
        self.assertEqual((made["api_key"], made["timeout"], made["max_retries"]), (SECRET, 900, 2))
        self.assertEqual(made["create"], {"model": "gpt-6-sol", "reasoning": {"effort": "high"},
                                          "instructions": "BRIEF", "input": "=== EXCHANGE k ===\nv"})
        self.assertEqual((r.provider, r.model, r.effort), ("openai", "gpt-6-sol", "high"))


class Errors(Base):
    def setUp(self):
        super().setUp(); self.configured()

    def kind(self, run, role="auditor"):
        with mock.patch.object(subprocess, "run", run), self.assertRaises(models.ModelError) as c:
            models.call(role, "S", "I")
        return c.exception.kind

    def test_cli_failures_are_normalised(self):
        self.assertEqual(self.kind(FakeRun(code=1)), "provider")
        self.assertEqual(self.kind(FakeRun(exc=FileNotFoundError())), "config")
        self.assertEqual(self.kind(FakeRun(exc=subprocess.TimeoutExpired("claude", 180))), "timeout")

    def test_openai_failures_are_normalised(self):
        import openai
        try:
            import httpx
        except ModuleNotFoundError:             # newer openai brings httpx2 in its place
            import httpx2 as httpx
        req = httpx.Request("POST", "https://api.openai.com/v1/responses")
        resp = lambda code: httpx.Response(code, request=req)
        for exc, kind in ((openai.APITimeoutError(request=req), "timeout"),
                          (openai.AuthenticationError("no", response=resp(401), body=None), "auth"),
                          (openai.InternalServerError("down", response=resp(500), body=None), "provider")):
            class Raising(FakeOpenAI):
                def create(self, **kw):
                    raise exc
            with mock.patch("openai.OpenAI", Raising), self.assertRaises(models.ModelError) as c:
                models.call("writer", "S", "I")
            self.assertEqual(c.exception.kind, kind)
            self.assertNotIn(SECRET, str(c.exception))

    def test_no_fallback(self):
        run = FakeRun(code=1)
        with mock.patch.object(subprocess, "run", run), self.assertRaises(models.ModelError):
            models.call("auditor", "S", "I")
        self.assertEqual(len(run.calls), 1)

    def test_codex_cli_is_ephemeral_and_uses_the_subscription(self):
        tc.CONF["models"]["auditor"] = {"provider": "codex-cli", "model": "gpt-6-luna",
                                        "effort": "low", "key": "", "timeout": 30, "retries": 0}
        run = FakeRun('{"verdict":"supported"}')
        with mock.patch.object(subprocess, "run", run), mock.patch.dict(os.environ,
                {"CODEX_API_KEY": "api-secret", "CODEX_ACCESS_TOKEN": "access-secret",
                 "OPENAI_API_KEY": "other-secret", "OPENAI_BASE_URL": "https://elsewhere.invalid"}):
            result = models.call("auditor", "Check sources", "quoted source")
        argv, kw = run.calls[0]
        self.assertEqual(argv[:3], ["codex", "exec", "--ephemeral"])
        for flag in ("--ignore-user-config", "--ignore-rules", "--disable", "hooks",
                     "read-only", "--skip-git-repo-check", "gpt-6-luna"):
            self.assertIn(flag, argv)
        self.assertTrue(any(a.startswith('developer_instructions="Answer only from the supplied input.')
                            and 'Check sources' in a for a in argv))
        self.assertIn('model_reasoning_effort="low"', argv)
        self.assertIn('web_search="disabled"', argv)
        self.assertEqual((argv[-1], kw["input"], kw["timeout"]), ("-", "quoted source", 30))
        self.assertNotIn("CODEX_API_KEY", kw["env"])
        self.assertNotIn("CODEX_ACCESS_TOKEN", kw["env"])
        self.assertNotIn("OPENAI_API_KEY", kw["env"])
        self.assertNotIn("OPENAI_BASE_URL", kw["env"])
        self.assertFalse(kw["cwd"].startswith(str(Path.home())))
        self.assertEqual((result.provider, result.model, result.text),
                         ("codex-cli", "gpt-6-luna", '{"verdict":"supported"}'))

    def test_codex_cli_tier_is_passed_and_validated(self):
        base = {"provider": "codex-cli", "model": "gpt-6-luna", "effort": "low", "key": "", "timeout": 10}
        tc.CONF["models"]["auditor"] = dict(base, tier="fast")
        run = FakeRun("ok")
        with mock.patch.object(subprocess, "run", run):
            models.call("auditor", "S", "I")
        argv, _ = run.calls[0]
        self.assertIn('service_tier="fast"', argv)
        self.assertEqual(argv[-1], "-")
        tc.CONF["models"]["auditor"] = dict(base)
        run = FakeRun("ok")
        with mock.patch.object(subprocess, "run", run):
            models.call("auditor", "S", "I")
        self.assertFalse(any(a.startswith("service_tier") for a in run.calls[0][0]))
        for bad in (dict(base, tier="warp"),
                    {"provider": "claude-cli", "model": "m", "effort": "", "key": "", "timeout": 5, "tier": "fast"}):
            with self.assertRaises(models.ModelError) as cm:
                models.validate("auditor", bad)
            self.assertTrue(cm.exception.config)

    def test_login_status_reads_the_cli_not_the_path(self):
        with mock.patch.object(subprocess, "run", FakeRun("Not logged in", code=1)):
            self.assertEqual(models.login_status("claude-cli")[0], False)
        with mock.patch.object(subprocess, "run", FakeRun("Not logged in")):
            self.assertEqual(models.login_status("claude-cli")[0], False)
        with mock.patch.object(subprocess, "run", FakeRun('{"loggedIn": false, "authMethod": "none"}')):
            self.assertEqual(models.login_status("claude-cli"), (False, "not logged in (none)"))
        with mock.patch.object(subprocess, "run", FakeRun('{"loggedIn": true, "authMethod": "claude.ai", "email": "a@b.c"}')):
            ok, detail = models.login_status("claude-cli")
            self.assertTrue(ok); self.assertNotIn("a@b.c", detail)
        with mock.patch.object(subprocess, "run", FakeRun("Logged in using ChatGPT")):
            self.assertEqual(models.login_status("codex-cli"), (True, "Logged in using ChatGPT"))
        with mock.patch.object(subprocess, "run", FakeRun(exc=subprocess.TimeoutExpired("claude", 15))):
            self.assertIsNone(models.login_status("claude-cli")[0])
        self.assertIsNone(models.login_status("openai")[0])

    def test_codex_cli_failures_are_normalised(self):
        tc.CONF["models"]["auditor"] = {"provider": "codex-cli", "model": "gpt-6-luna",
                                        "effort": "low", "key": "", "timeout": 30, "retries": 0}
        self.assertEqual(self.kind(FakeRun(code=1)), "provider")
        self.assertEqual(self.kind(FakeRun(exc=FileNotFoundError())), "config")
        self.assertEqual(self.kind(FakeRun(exc=subprocess.TimeoutExpired("codex", 30))), "timeout")


class ConfigErrorsAreNotRetriedOrHidden(Base):
    def test_the_auditor_does_not_retry_a_config_error(self):
        from tilth.loam import blocks as loam_memory
        calls = []
        def boom(role, system, input):
            calls.append(role)
            raise models.ModelError(role, "openai", "m", "config", "no key")
        with mock.patch.object(models, "call", boom), mock.patch("time.sleep") as slept:
            rows = loam_memory.audit_lines(["said Ada asked for X [0123abcd]"], {"0123abcd": "x"})
        self.assertEqual((len(calls), rows[0]["verdict"]), (1, "ERROR"))
        slept.assert_not_called()


class Config(Base):
    def bad(self, role, **over):
        tc.CONF["models"][role] = {**tc.DEFAULTS["models"][role], **over}
        with self.assertRaises(models.ModelError) as c:
            models.spec(role)
        self.assertEqual(c.exception.kind, "config")
        return c.exception.detail

    def test_default_is_luna_on_the_installs_own_key(self):
        for role in models.ROLES:
            s = models.spec(role)
            self.assertEqual((s["provider"], s["model"], s["key"]),
                             ("codex-cli", "gpt-6-luna", "") if role == "recall" else ("openai", "gpt-6-luna", "OPENAI_API_KEY"))

    def test_unsupported_settings_are_config_errors(self):
        self.assertIn("effort", self.bad("auditor", provider="claude-cli", key="", effort="none"))
        self.assertIn("effort", self.bad("writer", effort="ultra"))
        self.assertIn("provider", self.bad("writer", provider="gemini"))
        self.assertIn("key", self.bad("writer", key=""))
        self.assertIn("timeout", self.bad("writer", timeout=0))

    def test_efforts_are_checked_per_model(self):
        for e in ("none", "low", "medium", "high", "xhigh", "max"):          # Luna's own range
            tc.CONF["models"]["writer"] = {**tc.DEFAULTS["models"]["writer"], "effort": e}
            self.assertEqual(models.spec("writer")["effort"], e)
        self.assertIn("gpt-6-sol", self.bad("writer", model="gpt-6-sol", effort="max"))   # unlisted: conservative
        tc.CONF["models"]["writer"] = {**tc.DEFAULTS["models"]["writer"], "model": "gpt-6-sol", "effort": "high"}
        self.assertEqual(models.spec("writer")["model"], "gpt-6-sol")

    def test_retries_must_be_a_whole_number(self):
        for bad_value in (-1, 1.5, True, "2"):
            self.assertIn("retries", self.bad("writer", retries=bad_value))
        tc.CONF["models"]["writer"] = {**tc.DEFAULTS["models"]["writer"], "retries": 0}
        models.spec("writer")

    def test_only_openai_takes_retries_and_changing_provider_needs_no_other_change(self):
        cli = {"provider": "claude-cli", "model": "claude-haiku-5-5", "effort": "", "key": ""}
        self.assertIn("retries", self.bad("writer", **cli, retries=1))
        tc.CONF["models"]["writer"] = {**tc.DEFAULTS["models"]["writer"], **cli}
        self.assertEqual(models.spec("writer")["provider"], "claude-cli")

    def test_key_file_must_be_private_and_name_exact(self):
        s = models.spec("writer")
        self.assertEqual(models.key_value("writer", s), SECRET)
        self.keys.chmod(0o644)
        with self.assertRaises(models.ModelError) as c:
            models.key_value("writer", s)
        self.assertIn("chmod 600", c.exception.detail)
        self.keys.chmod(0o600)
        with self.assertRaises(models.ModelError):
            models.key_value("writer", {**s, "key": "OPENAI"})      # a prefix is not the name

    def test_the_flow_map_never_shows_a_secret(self):
        rows = models.flow()
        self.assertEqual([r["role"] for r in rows], list(models.ROLES))
        self.assertTrue(all(r["present"] for r in rows if r["provider"] == "openai"))
        self.assertNotIn(SECRET, json.dumps(rows))
        self.configured()
        cli = [r for r in models.flow() if r["provider"] == "claude-cli"]
        self.assertEqual(len(cli), 1)
        self.assertTrue(all("login" in r["credential"] for r in cli))
        self.assertTrue(all(r["present"] is None for r in cli))           # unknown, not implied
        with mock.patch("shutil.which", lambda _: "/usr/bin/claude"):
            self.assertIn("checked below", [r for r in models.flow() if r["role"] == "auditor"][0]["status"])


if __name__ == "__main__":
    unittest.main()
