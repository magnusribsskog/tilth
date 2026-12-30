"""`tilth`: the one command an install needs.

  tilth run [codex arguments …]   start Codex, and move it to a new window whenever one is full
  tilth loam <command> …          the commands for crossings to a new window (rotate, pack, recall, …)
  tilth codex-hook <event>        what Codex's hooks.json calls; events below
  tilth memory read <command> …   read the memory file (get, query, list, snapshot, …)
  tilth memory write <command> …  write to it; Codex asks you first
  tilth config get <section.key>  one value from this install's tilth.toml
  tilth init [--apply]            add Tilth to Codex (without --apply: only show what would change)
  tilth uninstall [--apply]       take Tilth's hooks and rules out; leaves your data
  tilth doctor [--codex] [--offline]
                                  check the install, and say what is wrong or missing;
                                  --codex: only the checks of Codex; --offline: don't ask npm for its latest version
  tilth update [version]          update Codex, check that Tilth works with it, and go back if it doesn't;
                                  --check: only the checks
  tilth selfcheck                 check that every part of Tilth loads with your settings
  tilth version

Hook events: deliver (SessionStart, matcher ^compact$), precompact (PreCompact),
confirm (UserPromptSubmit), posttool (PostToolUse), stop (Stop), entry (SessionStart, ^(startup|resume|clear)$),
compact-review (SessionStart, ^compact$).
"""

import importlib
import os
import shutil
import sys
from pathlib import Path

LOAM_HOOKS = ("deliver", "precompact", "confirm", "posttool", "stop")
START_HOOKS = {"entry": "entry", "compact-review": "compact_review"}
HOOKS = (*LOAM_HOOKS, *START_HOOKS)
PKG = Path(__file__).resolve().parent


def _event() -> dict:
    """What Codex tells a hook. Read here once, because the thread decides the folder, before anything
    from Tilth that uses it is imported; put back for the hook itself."""
    import io
    import json
    text = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()
    sys.stdin = io.StringIO(text)
    try:
        ev = json.loads(text)
    except ValueError:
        return {}
    if isinstance(ev, dict) and isinstance(ev.get("session_id"), str):
        os.environ["CODEX_THREAD_ID"] = ev["session_id"]
        return ev
    return {}


def _loam(args: list[str], *, hook: bool = False) -> int:
    try:
        from tilth import line
        if hook:
            _event()
        else:
            line.for_person(args)
        from tilth.loam import codex
    except Exception as exc:
        print(f"tilth loam: {exc}", file=sys.stderr)
        return 0 if hook else 1
    sys.argv = ["tilth loam", *args]
    return codex.entry(hook=hook)


def _memory(args: list[str]) -> int:
    if args[:1] == ["read"]:
        from tilth.memory import ops
        ops.main(args[1:])
        return 0
    if args[:1] == ["review"]:  # read-only: prints the --review text that update and tag need
        emacs = shutil.which("emacs")
        if not emacs:
            print("tilth memory review needs Emacs.", file=sys.stderr)
            return 1
        env = {**os.environ, "TILTH_PYTHON": sys.executable}
        os.execve(emacs, [emacs, "--batch", "--load", str(PKG / "memory" / "memory-review.el"),
                          "--eval", "(memory-review-cli)", "--", *args[1:]], env)
    if args[:1] == ["write"]:
        emacs = shutil.which("emacs")
        if not emacs:
            print("tilth memory write needs Emacs.", file=sys.stderr)
            return 1
        env = {**os.environ, "TILTH_PYTHON": sys.executable}
        os.execve(emacs, [emacs, "--batch", "--load", str(PKG / "memory" / "memory-write.el"),
                          "--eval", "(memory-write-cli)", "--", *args[1:]], env)
    print("usage: tilth memory read|review|write <command> …", file=sys.stderr)
    return 2


def selfcheck_modules() -> list[str]:
    """Every module in the package, except __main__, which runs the command."""
    import pkgutil
    import tilth
    return sorted(m.name for m in pkgutil.walk_packages(tilth.__path__, "tilth.") if m.name != "tilth.__main__")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    cmd, rest = (argv[0], argv[1:]) if argv else ("", [])
    if cmd == "loam":
        return _loam(rest)
    if cmd == "run":
        from tilth import run
        return run.main(rest)
    if cmd == "codex-hook":
        if rest[:1] and rest[0] in START_HOOKS:
            from tilth import start
            start.bind(_event())
            getattr(start, START_HOOKS[rest[0]])()
            return 0
        if rest[:1] and rest[0] in LOAM_HOOKS:
            return _loam(rest[:1], hook=True)
        print(f"tilth codex-hook: one of {', '.join(HOOKS)}", file=sys.stderr)
        return 2
    if cmd == "memory":
        return _memory(rest)
    if cmd == "config" and rest[:1] == ["get"] and len(rest) == 2:
        from tilth import config
        print(config.get(rest[1]))
        return 0
    if cmd in ("init", "uninstall") and set(rest) <= {"--apply"}:
        if cmd == "uninstall":
            os.environ["TILTH_UNINSTALL"] = "1"
        from tilth import install
        return getattr(install, cmd)("--apply" in rest)
    if cmd == "doctor":
        from tilth import doctor
        return doctor.main(rest)
    if cmd == "update":
        from tilth import update
        return update.main(rest)
    if cmd == "selfcheck":
        # A hook that can't load says nothing, so this is how to find out.
        for m in selfcheck_modules():
            importlib.import_module(m)
        print("selfcheck ok")
        return 0
    if cmd == "version":
        import tilth
        print(tilth.__version__)
        return 0
    print(__doc__)
    return 0 if cmd in ("-h", "--help", "help") else 2


def entry() -> None:
    import tilth
    try:
        sys.exit(main())
    except tilth.BadSettings as err:
        sys.exit(f"tilth: {err}")
