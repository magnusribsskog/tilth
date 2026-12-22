"""The model calls Tilth makes itself. The first two are for [ripen], which is off unless you
switch it on. The third is on while the memory file has entries.

Three roles, each a table under [models] in tilth.toml:
  writer   writes memory blocks and repairs lines the audit rejected
  auditor  checks each memory-block line against the verbatim record
  recall   chooses the memory entries that belong with a message (memory/recall.py)

Each role names {provider, model, effort, key, timeout}. Providers:
  openai      the Responses API. `key` is the NAME of the variable in the
              install's key_file; the value is read there, by exact name, and
              never logged. key_file must not be readable by group or others.
  claude-cli  `claude -p`, isolated: no settings, hooks, MCP, tools or saved
              session, a throwaway cwd, and no Anthropic API key in its
              environment, so it runs on your own Claude login. `key` must be empty.
  codex-cli   `codex exec --ephemeral` in a read-only throwaway cwd, with user
              config, rules and hooks disabled. It uses your own Codex
              login; API key environment variables are removed. `key` is empty.

Text and billing go to the account that created the key. `tilth doctor` shows
which key each role uses, never its value.

A call that fails raises ModelError; nothing falls back to another model. A setting that
a provider can't honour is an error.
"""

import json
import os
import stat
import subprocess
import tempfile
from dataclasses import dataclass

from tilth import config as tc

ROLES = ("writer", "auditor", "recall")
# The reasoning efforts each provider accepts, and in MODEL_EFFORTS those of models known
# to accept more. Add a model there to use more. For the Claude CLI, effort is optional.
EFFORTS = {"openai": {"low", "medium", "high"}, "claude-cli": {"", "low", "medium", "high", "xhigh", "max"},
           "codex-cli": {"low", "medium", "high"}}
MODEL_EFFORTS = {
    ("openai", "gpt-6-luna"): {"none", "low", "medium", "high", "xhigh", "max"},
    ("codex-cli", "gpt-6-luna"): {"none", "low", "medium", "high", "xhigh", "max"},
}
# Service tier, for codex-cli only: passed to `codex exec` as -c service_tier=...
TIERS = {"codex-cli": {"fast", "flex"}}
ROLE_TEXT = {   # what each role sends, for doctor
    "writer":  "old exchanges that leave the window, word for word",
    "auditor": "one line of a memory block at a time, with the exchanges it names",
    "recall":  "the start of each message you send, with the titles and tags in the memory file",
}


@dataclass(frozen=True)
class Result:
    text: str
    usage: dict | None
    provider: str
    model: str
    effort: str


class ModelError(RuntimeError):
    """kind: config | auth | timeout | provider. Never carries a key value."""
    def __init__(self, role: str, provider: str, model: str, kind: str, detail: str, *, setup: bool = False):
        self.role, self.provider, self.model, self.kind, self.detail = role, provider, model, kind, detail
        self.setup = setup
        super().__init__(f"{role} ({provider}:{model}) {kind}: {detail}")

    @property
    def config(self) -> bool:
        """A setting is wrong: retrying will not help, and it should be reported."""
        return self.kind == "config"


RETRIES = {"writer": 2, "auditor": 0, "recall": 0}                        # of the openai provider, unless set


def validate(role: str, s: dict) -> dict:
    """One role's settings, checked."""
    if role not in ROLES:
        raise ModelError(role, "?", "?", "config", f"unknown role; roles are {', '.join(ROLES)}")
    s = dict(s)
    p, m, e, k = s.get("provider", ""), s.get("model", ""), s.get("effort", ""), s.get("key", "")
    bad = lambda why: ModelError(role, p or "?", m or "?", "config", why)
    if p not in EFFORTS:
        raise bad(f"provider {p!r} is not one of {', '.join(sorted(EFFORTS))}")
    if not m:
        raise bad("no model named")
    allowed = MODEL_EFFORTS.get((p, m), EFFORTS[p])
    if e not in allowed:
        raise bad(f"effort {e!r} is not supported by {p}:{m} (allowed: {', '.join(repr(x) for x in sorted(allowed))})")
    if p == "openai" and not k:
        raise bad("openai needs `key`: the name of the variable in key_file")
    if p in ("claude-cli", "codex-cli") and k:
        raise bad(f"{p} uses your own login; `key` must be empty")
    tier = s.get("tier", "")
    if tier and tier not in TIERS.get(p, ()):
        raise bad(f"tier {tier!r} is not supported by {p}"
                  + (f" (allowed: {', '.join(sorted(TIERS[p]))})" if p in TIERS else "; only codex-cli takes a tier"))
    t, r = s.get("timeout"), s.get("retries", 0)                # a default is openai's alone: RETRIES
    if isinstance(t, bool) or not isinstance(t, (int, float)) or t <= 0:
        raise bad("timeout must be a positive number of seconds")
    if isinstance(r, bool) or not isinstance(r, int) or r < 0:
        raise bad("retries must be a whole number, 0 or more (retries are to the same provider, never another)")
    if r and p != "openai":
        raise bad(f"{p} can't retry: remove `retries`")
    s.setdefault("effort", "")
    return s


def spec(role: str) -> dict:
    """The configured role's settings, validated."""
    return validate(role, tc.CONF["models"][role])


def key_value(role: str, s: dict) -> str:
    f = tc.path("key_file")
    def fail(why, *, setup=False):
        return ModelError(role, s["provider"], s["model"], "config", why, setup=setup)
    if not f or not f.is_file():
        raise fail(f"key_file {tc.show(f) if f else '(unset)'} does not exist", setup=True)
    if f.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise fail(f"key_file {tc.show(f)} is readable by others: chmod 600 {tc.show(f)}")
    for line in f.read_text().splitlines():
        name, _, v = line.partition("=")
        if name.strip().removeprefix("export ").strip() == s["key"]:
            v = v.strip().strip('"').strip("'")
            if v:
                return v
    raise fail(f"{s['key']} is not set in {tc.show(f)}", setup=True)


def call(role: str, system: str, input: str) -> Result:
    return _dispatch(role, spec(role), system, input)


def _dispatch(role: str, settings: dict, system: str, input: str) -> Result:
    s = validate(role, settings)
    fn = {"openai": _openai, "claude-cli": _claude_cli, "codex-cli": _codex_cli}[s["provider"]]
    return fn(role, s, system, input)


def _openai(role, s, system, input) -> Result:
    from openai import OpenAI, APITimeoutError, AuthenticationError, PermissionDeniedError, OpenAIError
    client = OpenAI(api_key=key_value(role, s), timeout=s["timeout"], max_retries=s.get("retries", RETRIES[role]))
    try:
        r = client.responses.create(model=s["model"], reasoning={"effort": s["effort"]},
                                    instructions=system, input=input)
    except APITimeoutError as e:
        raise ModelError(role, "openai", s["model"], "timeout", str(e)[:300]) from None
    except (AuthenticationError, PermissionDeniedError) as e:
        raise ModelError(role, "openai", s["model"], "auth", str(e)[:300]) from None
    except OpenAIError as e:
        raise ModelError(role, "openai", s["model"], "provider", str(e)[:300]) from None
    usage = r.usage.model_dump() if getattr(r, "usage", None) is not None else None
    return Result(r.output_text, usage, "openai", s["model"], s["effort"])


# alwaysThinkingEnabled=false turns thinking off only for models that honour it. For the
# others, set an effort.
CLI_FLAGS = ["--settings", '{"alwaysThinkingEnabled":false}', "--setting-sources", "",
             "--strict-mcp-config", "--tools", "", "--no-session-persistence"]


def _claude_cli(role, s, system, input) -> Result:
    # An API key outranks the subscription login in the CLI's auth chain, so with
    # one present the child would bill that account instead: strip both.
    env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
    argv = ["claude", "-p", "--model", s["model"], *CLI_FLAGS, "--system-prompt", system]
    if s["effort"]:
        argv += ["--effort", s["effort"]]
    try:
        with tempfile.TemporaryDirectory() as cwd:   # outside any project: no hooks, no injected context
            r = subprocess.run(argv, input=input, capture_output=True, text=True,
                               cwd=cwd, env=env, timeout=s["timeout"])
    except FileNotFoundError:
        raise ModelError(role, "claude-cli", s["model"], "config", "the `claude` command is not installed") from None
    except subprocess.TimeoutExpired:
        raise ModelError(role, "claude-cli", s["model"], "timeout", f"no answer in {s['timeout']}s") from None
    if r.returncode:
        raise ModelError(role, "claude-cli", s["model"], "provider",
                         f"exit {r.returncode}: {(r.stderr or r.stdout).strip()[:300]}")
    return Result(r.stdout.strip(), None, "claude-cli", s["model"], s["effort"])


def _codex_cli(role, s, system, input) -> Result:
    # Force the signed-in Codex subscription. An API key in the parent's
    # environment would silently change the billing and data boundary.
    auth_overrides = {"CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_API_KEY",
                      "OPENAI_FEDERATION_RULE_ID", "OPENAI_IDENTITY_TOKEN_FILE",
                      "OPENAI_WORKLOAD_IDENTITY_CONTEXT", "OPENAI_BASE_URL",
                      "OPENAI_ORG_ID", "OPENAI_PROJECT_ID", "OPENAI_ORGANIZATION"}
    env = {k: v for k, v in os.environ.items() if k not in auth_overrides}
    text_only = ("Answer only from the supplied input. Do not use tools, read files, "
                 "browse, or execute commands.\n\n" + system)
    argv = ["codex", "exec", "--ephemeral", "--ignore-user-config",
            "--ignore-rules", "--disable", "hooks", "--disable", "shell_tool",
            "--disable", "apps", "--disable", "plugins", "--sandbox", "read-only",
            "-c", 'approval_policy="never"',
            "--skip-git-repo-check", "--model", s["model"],
            "-c", f"model_reasoning_effort={json.dumps(s['effort'])}",
            "-c", 'web_search="disabled"',
            "-c", f"developer_instructions={json.dumps(text_only)}"]
    if s.get("tier"):
        argv += ["-c", f"service_tier={json.dumps(s['tier'])}"]
    argv.append("-")
    try:
        with tempfile.TemporaryDirectory() as cwd:
            r = subprocess.run(argv, input=input, capture_output=True, text=True,
                               cwd=cwd, env=env, timeout=s["timeout"])
    except FileNotFoundError:
        raise ModelError(role, "codex-cli", s["model"], "config", "the `codex` command is not installed") from None
    except subprocess.TimeoutExpired:
        raise ModelError(role, "codex-cli", s["model"], "timeout", f"no answer in {s['timeout']}s") from None
    if r.returncode:
        raise ModelError(role, "codex-cli", s["model"], "provider",
                         f"exit {r.returncode}: {(r.stderr or r.stdout).strip()[:300]}")
    return Result(r.stdout.strip(), None, "codex-cli", s["model"], s["effort"])


# A CLI provider uses the login of whoever runs Tilth. These commands ask the CLI whether
# there is one. They never print a credential.
LOGIN_PROBES = {"claude-cli": ["claude", "auth", "status"],
                "codex-cli": ["codex", "login", "status"]}


def login_status(provider: str) -> tuple[bool | None, str]:
    """(True, detail) logged in; (False, detail) not; (None, why) unknown."""
    argv = LOGIN_PROBES.get(provider)
    if not argv:
        return None, "no login to check"
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=15, cwd=tempfile.gettempdir())
    except FileNotFoundError:
        return False, f"`{argv[0]}` is not installed"
    except subprocess.TimeoutExpired:
        return None, f"`{' '.join(argv)}` did not answer in 15s"
    out = (r.stdout + r.stderr).strip()
    try:   # `claude auth status` answers in JSON; read the field, never echo the rest (email, org)
        d = json.loads(r.stdout)
        if isinstance(d, dict) and "loggedIn" in d:
            how = ", ".join(str(d[k]) for k in ("authMethod", "subscriptionType") if d.get(k))
            return bool(d["loggedIn"]), ("logged in" if d["loggedIn"] else "not logged in") + (f" ({how})" if how else "")
    except ValueError:
        pass
    first = out.splitlines()[0][:120] if out else ""
    if r.returncode or "not logged in" in out.lower():
        return False, first or f"exit {r.returncode}"
    return True, first or "logged in"


def flow(roles=ROLES) -> list[dict]:
    """Per role: what text goes where, and on whose credential. Never a secret."""
    rows = []
    for role in roles:
        row = {"role": role, "sends": ROLE_TEXT[role]}
        try:
            s = spec(role)
        except ModelError as e:
            rows.append({**row, "error": e.detail}); continue
        row.update(provider=s["provider"], model=s["model"], effort=s["effort"] or "-")
        if s["provider"] == "openai":
            row["to"] = "OpenAI, Responses API"
            row["credential"] = f"{s['key']} from {tc.show(tc.path('key_file'))}"
            try:
                key_value(role, s); row["present"] = True
            except ModelError as e:
                row.update(present=False, error=e.detail, setup=e.setup)
        elif s["provider"] == "claude-cli":
            import shutil
            row["to"] = "Anthropic, through the local `claude` CLI"
            row["credential"] = "your own Claude login (no API key)"
            row["present"] = None                     # not checked here
            row["status"] = ("`claude` is installed; its login is checked below" if shutil.which("claude")
                             else "`claude` is not installed")
            if not shutil.which("claude"):
                row["error"] = "the `claude` command is not installed"
        else:
            import shutil
            row["to"] = "OpenAI, through isolated `codex exec`"
            row["credential"] = "your own Codex login (no API key)"
            row["present"] = None
            row["status"] = ("`codex` is installed; its login is checked below" if shutil.which("codex")
                             else "`codex` is not installed")
            if not shutil.which("codex"):
                row["error"] = "the `codex` command is not installed"
        rows.append(row)
    return rows


if __name__ == "__main__":
    print(json.dumps(flow(), indent=1, ensure_ascii=False))
