"""Tilth configuration: one file per install.

Lookup, first hit wins:
  $TILTH_CONFIG
  $CODEX_HOME/tilth.toml
  ~/.codex/tilth.toml

Every key is optional, and a missing file is a working install. DEFAULTS below has
every setting, with a comment for each.

Paths may start with ~. `show()` gives the ~ form back, so that messages name paths
the way a person would type them.
"""

import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

from tilth import BadSettings

HOME = Path.home()

DEFAULTS = {
    "node": {
        "name":      "Agent",                   # the agent's name in messages and prompts
        "kind":      "an AI",
        "pronouns":  "they/them/their",         # subject/object/possessive, for prompts
    },
    "people": {
        "operator":  "the user",                # your name in messages and prompts
        "operator_kind": "",                    # e.g. "a human"; "" = say nothing
        "peers":     [],                        # [{name, kind, envelope}]: other agents whose
                                                # messages arrive as user turns, marked by envelope
    },
    "memory": {
        "keep_relationship": False,             # memory blocks also keep what matters between people
        # true: `tilth init` adds Codex rules that ask you before every memory write.
        # false: it removes them, and the agent writes without asking. With no
        # paths.memory_org there is no memory file, and no rules either way.
        "gate": True,
        # With each message, a model chooses entries that belong with it, and the agent is
        # shown their titles (memory/recall.py). It sends the start of the message and the titles to
        # that model, and uses your Codex sign-in and its quota: [models.recall]. Off unless you switch it on.
        "recall": False,
    },
    "install": {
        # Absolute path of the command the hooks run, for an install that doesn't come
        # from pip. "" = '<python> -P -m tilth'. After changing it, run `tilth init
        # --apply` again, and the hooks are rewritten to use it.
        "launcher": "",
    },
    "house": {
        # For installs where another program carries messages to the agent.
        # Most installs need none of this.
        "box":       "",                        # folder for the files that name the current thread; "" = <state>/line
        "mailbox":   "node",                    # subdirectory of box for this agent
        "say":       "",                        # the command that delivers a message; "" = none
        "marks":     [],                        # a user turn that starts with one of these is a message from someone else
        "notify":    "",                        # who `say` should tell that a crossing is requested
        "approvers": "",                        # who approves a crossing, with plain `codex`; "" = people.operator
        "approve_with": "",                     # the command that approves one; {id} is the plan id; "" = `tilth loam approve`
        "reopen_with": "",                      # the command to reopen the current thread
        "popup":     False,                     # true: another program asks for the approval in a popup
        "doors":     [],                        # [path, what it describes]: files listed at the top of a new window
    },
    "loam": {
        # "full": recent turns whole, earlier ones as their words and a line per command,
        # the oldest as a date and first words. "lite": the whole conversation word for
        # word, and nothing about commands.
        "mode": "full",
    },
    "ripen": {
        # true: between crossings, the [models] writer condenses the oldest exchanges into
        # short lines, and the auditor checks them. false: no such calls are made, and the
        # oldest exchanges are listed by date and first words. Off unless you switch it on,
        # because it sends old conversation to the writer's provider.
        "enabled": False,
    },
    "cadence": {
        "cooldown_exchanges": 3,                # the agent can't ask again within this many exchanges of the last crossing ...
        "hard_mark": 0.8,                       # ... unless the window is past this share of its size
    },
    "models": {                                 # models.py: provider, model, effort, key per role.
        # The writer and the auditor are used only with [ripen] on. `key` names a variable in paths.key_file; its
        # value never appears here or in any log.
        "writer":  {"provider": "openai", "model": "gpt-6-luna", "effort": "medium",
                    "key": "OPENAI_API_KEY", "timeout": 900},                    # retries: openai only, 2
        "auditor": {"provider": "openai", "model": "gpt-6-luna", "effort": "low",
                    "key": "OPENAI_API_KEY", "timeout": 180},                    # ... and 0
        # Used while [memory] recall is on and the memory file has entries. Your own Codex sign-in, no key.
        "recall":  {"provider": "codex-cli", "model": "gpt-6-luna", "effort": "low", "key": "", "timeout": 60},
    },
    "paths": {
        "state":     "~/.tilth/state",          # carry.md, live.md, ledgers, switches
        "archive":   "~/.tilth/threads",        # redacted thread archive, append-only
        "secret_files": ["~/.env"],             # values in these are redacted from archives
        "key_file":  "~/.env",                  # where model API keys are read from
        "memory_org": "~/.tilth/memory/memory.org",  # the memory file; "" = none
        # Files whose text the agent is given when a session starts (start.py).
        "entry":     "",                        # injected on startup and /clear; "" = none
        "tools":     "",                        # injected on every start, resume included; "" = none
        "compact_review": "",                   # what it is told after a compaction; "" = see start.recap
    },
    "start": {
        "entry_cap": 6000,                      # characters of the entry file given
        "tools_cap": 1600,                      # characters of the tools file given
        "recap": False,                         # after a compaction, the agent stops until a person approves its recap
    },
    "doctor": {
        # true: at session start, you and the agent are told when Codex is out of date or
        # is a version Tilth hasn't been tested with. false: only `tilth doctor` says so.
        "notify":         True,
        "release_feed":   "",                   # a file with Codex's releases, kept up to date by something
                                                # else; "" = doctor asks npm and keeps the answer in <state>
        "lookup_timeout": 30,                   # seconds doctor waits for the release lookup
        "writable_roots": [],                   # the agent's sandbox writable roots, when neither its thread nor
                                                # its Codex config.toml can be read
        "agent_user":     "",                   # the agent's Linux user; "" = the owner of the Codex home
                                                # holding this tilth.toml
        "agent_codex_home": "",                 # its CODEX_HOME; "" = that Codex home, or ~agent_user/.codex
    },
}


def _merge(base, over):
    out = dict(base)
    for k, v in over.items():
        out[k] = _merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def _find():
    for cand in (os.environ.get("TILTH_CONFIG"),
                 os.environ.get("CODEX_HOME") and Path(os.environ["CODEX_HOME"]) / "tilth.toml",
                 HOME / ".codex" / "tilth.toml"):
        if cand and Path(cand).is_file():
            return Path(cand)
    return None


SOURCE = _find()


def _shape(base: dict, conf: dict, where: str = "") -> None:
    """A table must be a table, and a path a string: everything else in Tilth counts on it."""
    for k, v in conf.items():
        if isinstance(base.get(k), dict):
            if not isinstance(v, dict):
                raise ValueError(f"{where}{k} must be a table, written [{where}{k}], not {v!r}")
            _shape(base[k], v, f"{where}{k}.")
        elif where == "paths.":
            many = isinstance(base.get(k), list)            # secret_files is a list of paths
            if not (isinstance(v, list) and all(isinstance(x, str) for x in v) if many else isinstance(v, str)):
                raise ValueError(f"[paths] {k} must be a {'list of strings' if many else 'string'}, not {v!r}")


def _read(source: Path | None) -> dict:
    if not source:
        return {}
    try:
        conf = tomllib.loads(source.read_text(encoding="utf-8"))
        _shape(DEFAULTS, conf)
        return conf
    except (OSError, ValueError) as err:            # not TOML, or not UTF-8
        why = f"{source} can't be read: {err}. (Each [table] may stand there only once.)"
        if os.environ.get("TILTH_UNINSTALL"):       # taking Tilth out must work whatever the file looks like
            print(f"Note: {why} Going by the defaults.", file=sys.stderr)
            return {}
        raise BadSettings(why) from None


CONF = _merge(DEFAULTS, _read(SOURCE))


def path(key: str) -> Path | None:
    """A configured path, expanded. An empty string means the feature is off: None."""
    v = CONF["paths"][key]
    return Path(os.path.expanduser(v)) if v else None


def paths(key: str) -> list[Path]:
    return [Path(os.path.expanduser(v)) for v in CONF["paths"][key]]


def show(p) -> str:
    """The ~ form of a path, for text someone reads."""
    s = str(p)
    h = str(HOME)
    return "~" + s[len(h):] if s == h or s.startswith(h + "/") else s


def people():
    """The names used in prompts and in the record of old exchanges."""
    subj, obj, poss = CONF["node"]["pronouns"].split("/")
    return {"name": CONF["node"]["name"], "kind": CONF["node"]["kind"],
            "subj": subj, "obj": obj, "poss": poss,
            "operator": CONF["people"]["operator"],
            "operator_kind": CONF["people"]["operator_kind"],
            "peers": [dict(p) for p in CONF["people"]["peers"]],
            "keep_relationship": CONF["memory"]["keep_relationship"]}


def loam_mode() -> str:
    """[loam] mode: "full" or "lite". Anything else is a config error, not a guess."""
    v = CONF["loam"]["mode"]
    if v not in ("full", "lite"):
        raise ValueError(f"tilth.toml: [loam] mode must be \"full\" or \"lite\", not {v!r}")
    return v


def owner_only(path, flags) -> int:
    """For open(..., opener=owner_only): a new file that only its owner can read, from its first byte."""
    return os.open(path, flags, 0o600)


def private_dir(d: Path) -> Path:
    """Make a folder for session text: only its owner can read it, and its .gitignore tells
    git to ignore all of it, so a repository around it (a home folder kept in git) never
    picks it up. A folder that already exists is left as it is."""
    if not d.exists():
        d.mkdir(parents=True, mode=0o700)
        (d / ".gitignore").write_text("*\n")
    return d


def tracked(d: Path) -> str | None:
    """Why git could pick up what is written in d, or None. Outside any repository is fine.
    Inside one, the folder itself must be ignored (git can't re-include a file under an
    ignored folder) or hold exactly the .gitignore Tilth writes, and nothing in it may be
    tracked already. GIT_DIR and its kind, left over from whatever started Tilth, would make
    git answer for another repository."""
    if not shutil.which("git"):
        return None
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k.startswith("GIT_CONFIG")}
    ask = lambda *a: subprocess.run(["git", *a], cwd=d, env=env, capture_output=True, text=True)
    inside = ask("rev-parse", "--is-inside-work-tree")
    if inside.returncode != 0 and "not a git repository" in inside.stderr:
        return None
    if inside.stdout.strip() != "true":
        return f"git cannot say whether {d} is tracked ({inside.stderr.strip()[:200]})"
    held = ask("ls-files", "--", str(d))
    if held.returncode != 0 or held.stdout.strip():
        return f"{d} holds files git tracks"
    own = d / ".gitignore"
    if own.is_file() and not own.is_symlink() and own.read_text() == "*\n":
        return None
    r = ask("check-ignore", "-q", "--", str(d))
    return None if r.returncode == 0 else f"{d} is not ignored by git (check-ignore {r.returncode})"


def untracked(d: Path, why: str) -> None:
    """Every folder Tilth writes session text in goes through here: make it private, and
    refuse it if git could pick it up."""
    old = os.umask(0o077)
    try:
        d.mkdir(parents=True, exist_ok=True)
        if d.stat().st_mode & 0o077:                    # it was there already, for others to read
            d.chmod(0o700)
    finally:
        os.umask(old)
    problem = tracked(d)
    if problem:
        raise RuntimeError(f"{problem}: {why}; refusing")


def memory_history() -> Path:
    """Where earlier versions of the memory file are kept: checked like every other private
    folder, before anything is copied there."""
    d = private_dir(path("state") / "memory-history")
    untracked(d, "it holds earlier versions of the memory file")
    return d


def ripen_enabled() -> bool:
    """[ripen] enabled. Anything but a TOML boolean is a config error, not a guess."""
    v = CONF["ripen"]["enabled"]
    if not isinstance(v, bool):
        raise ValueError(f"tilth.toml: [ripen] enabled must be true or false, not {v!r}")
    return v


def memory_gate() -> bool:
    """[memory] gate. Anything but a TOML boolean is a config error, not a guess."""
    v = CONF["memory"]["gate"]
    if not isinstance(v, bool):
        raise ValueError(f"tilth.toml: [memory] gate must be true or false, not {v!r}")
    return v


def launcher() -> str:
    """[install] launcher: "" or an absolute path to an executable file."""
    v = CONF["install"]["launcher"]
    if not isinstance(v, str):
        raise ValueError(f"tilth.toml: [install] launcher must be a string, not {v!r}")
    if v and not (os.path.isabs(v) and os.path.isfile(v) and os.access(v, os.X_OK)):
        raise ValueError(f"tilth.toml: [install] launcher {v!r} is not an absolute path to an executable file")
    return v


def get(dotted: str):
    """A value by dotted key, e.g. get("paths.state"). Paths come back expanded."""
    section, key = dotted.split(".", 1)
    v = CONF[section][key]
    return os.path.expanduser(v) if section == "paths" and isinstance(v, str) and v else v


if __name__ == "__main__":
    # For callers that are not Python (the Emacs Lisp in memory/):
    #   python3 -m tilth.config get paths.memory_org
    import sys
    if sys.argv[1:] == ["get", "memory_history"]:
        try:
            print(memory_history())
        except RuntimeError as e:
            sys.exit(str(e))
    elif len(sys.argv) == 3 and sys.argv[1] == "get":
        print(get(sys.argv[2]))
    else:
        print(f"usage: python3 -m tilth.config get <section.key>   (config: {SOURCE or 'defaults'})")
