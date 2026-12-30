"""`tilth init` and `tilth uninstall`: wire Tilth into a Codex home, or take it out.

Both print what they would change and change nothing, unless given --apply.
With --apply every file they touch is first copied to <file>.tilth-backup-<time>,
then replaced whole (os.replace), so an interrupted run leaves either the old
file or the new one.

Hooks are appended to the end of each event's list, never inserted: Codex keys
its trust of a hook by position and hash (config.toml [hooks.state]), so an
append leaves every existing hook's trust alone. Codex asks you to trust each
new hook on its next start; Tilth can't do that for you. Uninstall removes Tilth's own entries only, which shifts the positions of
any hooks after them in the same event: Codex will ask about those again.

Hook commands name the installed interpreter by absolute path
(`<python> -m tilth codex-hook <event>`), so no PATH lookup decides which
Python runs them.

Uninstall leaves tilth.toml, the memory file, the state and the archive, and prints
where they are.
"""

import json
import os
import re
import shlex
import shutil
import sys
import tempfile
import time
from pathlib import Path

from tilth import config as tc

PKG = Path(__file__).resolve().parent

# (event, matcher, hook event name, timeout, additionalContextLimit, statusMessage)
HOOKS = [
    ("SessionStart", "^compact$", "deliver", 10, 10000, "Tilth: restoring the agent's notes"),
    ("PreCompact", None, "precompact", 20, None, "Tilth: saving the agent's notes"),
    ("UserPromptSubmit", None, "confirm", 10, None, None),
    ("PostToolUse", None, "posttool", 10, 2000, None),
    ("Stop", None, "stop", 20, None, None),
    ("SessionStart", "^(startup|resume|clear)$", "entry", 10, 8000, None),
    ("SessionStart", "^compact$", "compact-review", 10, 2000, None),
]
TEMPLATE = '''# Tilth's settings. Every key is optional; the defaults are in tilth/config.py.
# `tilth doctor` shows what they come to.

[node]
name = "Agent"            # the agent's name in Tilth's messages
pronouns = "they/them/their"

[people]
operator = "the user"

# [models.writer]         # default: Luna on OPENAI_API_KEY from paths.key_file
# provider = "openai"
# model = "gpt-6-luna"
# effort = "medium"
# key = "OPENAI_API_KEY"

[memory]
recall = false            # true: with each message, look for memory entries that belong with it (uses your Codex sign-in)

[ripen]
enabled = false           # true: a model condenses old exchanges (needs [models.writer] and a key)

[paths]
# key_file = "~/.env"     # must be chmod 600
# entry = ""              # a page the agent reads at every start
'''


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def hook_command(event: str) -> str:
    launch = tc.launcher()
    if launch:
        return f"{shlex.quote(launch)} codex-hook {event}"
    # -P: the session's working directory never lands on sys.path inside a hook.
    return f"{shlex.quote(sys.executable)} -P -m tilth codex-hook {event}"


_EV = "|".join(h[2] for h in HOOKS)
# The commands Tilth writes, whole. A longer command that only contains one, such as
# 'foo && tilth codex-hook stop', is yours, and is left alone.
KNOWN = re.compile(
    r"^(?:"
    r"(?:'/[^']*python[^'/]*'|/[^\s'\"]*/python[^\s'\"/]*)(?: -P)? -m tilth"   # the default
    r"|(?:~|/home/[^/\s]+)/bin/tilth"                                        # a launcher in ~/bin
    r"|(?:'/[^']*/tilth-launch'|/[^\s'\"]*/tilth-launch)"                    # a configured launcher
    rf") codex-hook ({_EV})$")
# A command of yours that calls a Tilth hook. Never rewritten or removed; reported instead.
MENTIONS = re.compile(rf"(?:^|[\s;&|(])codex-hook ({_EV})(?=$|[\s;&|)])")
# Rules written by an earlier install of Tilth.
STALE_RULE = re.compile(r'^prefix_rule\(pattern=\[(?:"/[^"]*/tilth-launch", "memory", "write"'
                        r'|"emacs", "--batch", "--load", "/[^"]*/tilth/memory/memory-write\.el")\], decision="prompt"\)$')


def record_file() -> Path:
    """What init has written into this Codex home, so a hook or rule it wrote
    stays recognisably Tilth's after the launcher changes to any path at all."""
    return codex_home() / "tilth-managed.json"


def recorded() -> dict:
    try:
        d = json.loads(record_file().read_text())
        return {"hooks": list(d.get("hooks", [])), "rules": list(d.get("rules", []))}
    except (OSError, ValueError, AttributeError):
        return {"hooks": [], "rules": []}


def managed_event(command: str, record: dict | None = None) -> str | None:
    """The hook name if `command` is exactly one Tilth wrote, else None."""
    c = command.strip()
    m = KNOWN.match(c)
    if m:
        return m.group(1)
    rec = recorded() if record is None else record
    if c in rec["hooks"] or c in {hook_command(h[2]) for h in HOOKS}:
        return c.rsplit(" ", 1)[-1]
    return None


def foreign_event(command: str, record: dict | None = None) -> str | None:
    """The Tilth hook that a command of yours calls, if it does."""
    m = MENTIONS.search(command)
    return m.group(1) if m and managed_event(command, record) is None else None


def is_ours(command: str) -> bool:
    return managed_event(command) is not None


def rules(launch: str | None = None) -> list[str]:
    """Codex rules that ask you before every memory write, however it is started."""
    launch = tc.launcher() if launch is None else launch
    pats = ([[launch, "memory", "write"]] if launch else []) + [["tilth", "memory", "write"],
            [sys.executable, "-m", "tilth", "memory", "write"],
            [sys.executable, "-P", "-m", "tilth", "memory", "write"],
            ["python3", "-m", "tilth", "memory", "write"],
            ["python3", "-P", "-m", "tilth", "memory", "write"],
            ["emacs", "--batch", "--load", str(PKG / "memory" / "memory-write.el")]]
    return [f"prefix_rule(pattern={json.dumps(p)}, decision=\"prompt\")" for p in pats]


def _backup_and_write(path: Path, text: str, stamp: str) -> None:
    if path.exists():
        shutil.copy2(path, path.with_name(f"{path.name}.tilth-backup-{stamp}"))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tilth-tmp")
    tmp.write_text(text)
    if path.exists():
        shutil.copymode(path, tmp)
    os.replace(tmp, path)


def planned_hooks(doc: dict) -> tuple[dict, list[str], list[str]]:
    doc = json.loads(json.dumps(doc))                       # a copy
    if doc.get("hooks") is None:                            # {"hooks": null} is a file with no hooks
        doc["hooks"] = {}
    hooks = doc["hooks"]
    added, notes = [], []
    rec = recorded()
    migrate = bool(tc.launcher())    # only a configured launcher rewrites hooks that are there
    for event, matcher, name, timeout, limit, status in HOOKS:
        cmd = hook_command(name)
        groups = hooks[event] = [g for g in hooks.get(event) or [] if g]
        mine = [h for g in groups for h in g.get("hooks") or [] if managed_event(h.get("command", ""), rec) == name]
        theirs = [h for g in groups for h in g.get("hooks") or [] if foreign_event(h.get("command", ""), rec) == name]
        for h in theirs:
            notes.append(f"{event}: left {h['command']!r} as it is: it calls codex-hook {name} from"
                         " your own command, which init never rewrites")
        if theirs and not mine:
            continue                                # theirs already runs it; adding ours would run it twice
        if mine:
            for h in mine:
                if migrate and h["command"] != cmd:
                    added.append(f"{event}: migrate {h['command']} -> {cmd}")
                    h["command"] = cmd          # in place; Codex asks you to trust it again
            continue
        h = {"type": "command", "command": cmd, "timeout": timeout}
        if limit:
            h["additionalContextLimit"] = limit
        if status:
            h["statusMessage"] = status
        groups.append({**({"matcher": matcher} if matcher else {}), "hooks": [h]})
        added.append(f"{event}{f' [{matcher}]' if matcher else ''}: {cmd}")
    return doc, added, notes


def init(apply: bool) -> int:
    home = codex_home()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    changes = []

    conf = tc.SOURCE or home / "tilth.toml"
    if not conf.exists():
        changes.append((f"write {tc.show(conf)} (a commented template)", lambda: _backup_and_write(conf, TEMPLATE, stamp)))

    hooks_file = home / "hooks.json"
    try:
        doc = json.loads(hooks_file.read_text()) if hooks_file.exists() else {}
    except ValueError:
        print(f"{tc.show(hooks_file)} is not valid JSON: fix it first; nothing changed.", file=sys.stderr)
        return 1
    new_doc, added, notes = planned_hooks(doc)
    for n in notes:
        print("Note: " + n)
    if added:
        changes.append((f"change {len(added)} hook(s) in {tc.show(hooks_file)}:\n      " + "\n      ".join(added),
                        lambda: _backup_and_write(hooks_file, json.dumps(new_doc, indent=2) + "\n", stamp)))

    rules_file = home / "rules" / "default.rules"
    have = rules_file.read_text() if rules_file.exists() else ""
    gated = bool(tc.path("memory_org")) and tc.memory_gate()
    current, rec = set(rules()), recorded()
    stale = lambda l: bool(STALE_RULE.match(l)) or l in rec["rules"]
    # Not asking before memory writes: all of Tilth's rules go. Asking: only outdated ones go.
    ours = [l for l in have.splitlines()
            if (not gated and (l in current or stale(l))) or (gated and stale(l) and l not in current)]
    kept = "".join(l + "\n" for l in have.splitlines() if l not in ours) if ours else have
    active = {l.strip() for l in kept.splitlines()}                # a rule behind a # is not a rule
    missing = [r for r in rules() if r not in active] if gated else []
    if ours or missing:
        text = kept + ("" if not kept or kept.endswith("\n") else "\n") + "".join(m + "\n" for m in missing)
        what = []
        if ours:
            what.append(f"remove {len(ours)} Tilth rule(s) from {tc.show(rules_file)}:\n      " + "\n      ".join(ours))
        if missing:
            what.append(f"ask before memory writes, in {tc.show(rules_file)}:\n      " + "\n      ".join(missing))
        changes.append(("\n  - ".join(what), lambda: _backup_and_write(rules_file, text, stamp)))

    # Tilth's hooks do nothing without <state>/loam.on, which is the off switch. A new
    # install is switched on. A state directory without that file was switched off by
    # someone, and stays off. So the directory and the file are made together, under a
    # temporary name: an init that dies half way never looks like "switched off".
    # The state directory goes first, because the archive may be inside it.
    state = tc.path("state")
    later = []
    p = tc.path("archive")
    if p and not p.exists():
        later.append((f"create {tc.show(p)}/ (0700)", lambda p=p: tc.private_dir(p)))
    if state and not state.exists():
        def make_state(state=state):
            state.parent.mkdir(parents=True, exist_ok=True)
            tmp = Path(tempfile.mkdtemp(dir=state.parent, prefix=f".{state.name}.new-"))
            try:
                os.chmod(tmp, 0o700)
                (tmp / ".gitignore").write_text("*\n")      # as tc.private_dir does
                (tmp / "loam.on").touch(mode=0o600)
                os.rename(tmp, state)                 # atomic; fails if state appeared meanwhile
            except BaseException:
                shutil.rmtree(tmp, ignore_errors=True)
                raise
        changes.append((f"create {tc.show(state)}/ (0700) with Tilth switched on:"
                        f" {tc.show(state / 'loam.on')} (remove it to switch Tilth off)", make_state))
    elif state and not (state / "loam.on").exists():
        print(f"Note: Tilth is switched off ({tc.show(state / 'loam.on')} is absent); init leaves it off."
              f" Create that file to switch it on.")
    changes += later
    mem = tc.path("memory_org")
    if mem and not mem.exists():
        changes.append((f"create {tc.show(mem)} (the memory file, empty)",
                        lambda: (tc.private_dir(mem.parent),
                                 mem.write_text("#+TITLE: Memory\n"), mem.chmod(0o600))))

    if not changes:
        print("Nothing to do: Tilth is already wired into " + tc.show(home) + ".")
        return 0
    def record(gated=gated):
        rec = recorded()
        rec["hooks"] = sorted(set(rec["hooks"]) | {hook_command(h[2]) for h in HOOKS})
        rec["rules"] = sorted(set(rec["rules"]) | (set(rules()) if gated else set()))
        _backup_and_write(record_file(), json.dumps(rec, indent=2) + "\n", stamp)
    changes.append((f"record what Tilth wrote in {tc.show(record_file())}", record))
    print(("Applying:" if apply else "Would change (run again with --apply):"))
    for what, _ in changes:
        print("  - " + what)
    if apply:
        for what, do in changes:
            try:
                do()
            except (RuntimeError, OSError) as e:
                print(f"\nStopped at: {what.splitlines()[0]}\n  {e}\nSteps before it are done (backups end in"
                      f" .tilth-backup-{stamp}); fix this and run `tilth init --apply` again.", file=sys.stderr)
                return 1
        print(f"\nDone. Backups end in .tilth-backup-{stamp}. Codex will ask you to trust each new hook"
              " on its next start. Then: tilth doctor.")
    return 0


def uninstall(apply: bool) -> int:
    home = codex_home()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    changes, rec = [], recorded()
    try:
        tc.launcher()
    except ValueError:                                  # it may be gone already: what it wrote is still Tilth's
        was = str(tc.CONF["install"]["launcher"])
        tc.CONF["install"]["launcher"] = ""
        rec["hooks"] += [f"{shlex.quote(was)} codex-hook {h[2]}" for h in HOOKS]
        rec["rules"] += rules(was)
    hooks_file = home / "hooks.json"
    if hooks_file.exists():
        try:
            doc = json.loads(hooks_file.read_text())
        except ValueError:
            print(f"{tc.show(hooks_file)} is not valid JSON: fix it first; nothing changed.", file=sys.stderr)
            return 1
        gone = 0
        for event, groups in list((doc.get("hooks") or {}).items()):
            kept = []
            for g in groups or []:
                if not g:                               # null where a group should be: not ours, not in the way
                    kept.append(g)
                    continue
                for h in (g.get("hooks") or []):
                    if foreign_event(h.get("command", ""), rec):
                        print(f"Note: {event}: left {h['command']!r}: it is your own command")
                hs = [h for h in (g.get("hooks") or []) if managed_event(h.get("command", ""), rec) is None]
                gone += len((g.get("hooks") or [])) - len(hs)
                if hs:
                    kept.append({**g, "hooks": hs})
            doc["hooks"][event] = kept
        if gone:
            changes.append((f"remove {gone} Tilth hook(s) from {tc.show(hooks_file)} (Codex will ask again whether you"
                            " trust any hook after them in the same event)",
                            lambda: _backup_and_write(hooks_file, json.dumps(doc, indent=2) + "\n", stamp)))
    rules_file = home / "rules" / "default.rules"
    if rules_file.exists():
        lines = rules_file.read_text().splitlines(keepends=True)
        ours = set(rules())
        kept = [l for l in lines if not (l.strip() in ours or l.strip() in rec["rules"] or STALE_RULE.match(l.strip()))]
        if len(kept) != len(lines):
            changes.append((f"remove Tilth's rules from {tc.show(rules_file)}",
                            lambda: _backup_and_write(rules_file, "".join(kept), stamp)))
    if record_file().exists():
        changes.append((f"remove {tc.show(record_file())}", record_file().unlink))
    print(("Applying:" if apply else "Would change (run again with --apply):") if changes else "No Tilth hooks or rules found.")
    for what, _ in changes:
        print("  - " + what)
    if apply:
        for _, do in changes:
            do()
    print("\nLeft in place. They are yours; delete them by hand if you want to:")
    for what in (tc.SOURCE, tc.path("state"), tc.path("archive"), tc.path("memory_org")):
        if what:
            print("  " + tc.show(what))
    return 0
