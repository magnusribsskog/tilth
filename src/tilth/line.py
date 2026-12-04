"""Which folder a session's notes live in.

A line of work is a first Codex thread and every thread it crosses into. Each has its own
folder, <state>/lines/<id>/, so one project never gets another's notes. `threads` in it
names its threads, the newest last, and is written only from outside the agent's sandbox.

`tilth run` picks the line before Codex starts and hands it down in TILTH_LINE, which
Codex, its hooks and the agent's commands inherit. Codex tells the first SessionStart hook
which thread it is. Any other thread opened in the same Codex is not on the line, and
Tilth stays out of it. Without `tilth run`, a thread's line is its own.

An install with one agent that messages are carried to ([house] box or say) is one line by
design, and keeps everything in <state> itself.
"""
from __future__ import annotations

import os
import re
import uuid
from pathlib import Path

from tilth import config as tc

ENV = "TILTH_LINE"
ID = re.compile(r"[0-9A-Za-z-]{8,64}")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def base() -> Path:
    """The install's own folder: its switches, its logs, and the lines."""
    return tc.path("state")


def shared() -> bool:
    return bool(tc.CONF["house"]["box"] or tc.CONF["house"]["say"])


def lines() -> Path:
    return base() / "lines"


def threads(folder: Path) -> list[str]:
    try:
        return (folder / "threads").read_text().split()
    except OSError:
        return []


def find(thread: str) -> Path | None:
    """The line this thread is on, if it has been on one."""
    return next((f.parent for f in lines().glob("*/threads") if thread in threads(f.parent)), None)


def new() -> Path:
    folder = lines() / str(uuid.uuid4())
    folder.mkdir(parents=True, mode=0o700)
    return folder


def of(thread: str) -> Path:
    """Where this thread's notes are, or will be."""
    return find(thread) or lines() / thread


def claim(folder: Path, thread: str) -> bool:
    """Make thread the first of an empty line. Once only, and never a thread that has a line already."""
    if not ID.fullmatch(thread) or find(thread):
        return False
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = folder / f".threads.{os.getpid()}"
    tmp.write_text(thread + "\n")
    try:
        os.link(tmp, folder / "threads")                # fails if it exists: the first one stays
        return True
    except FileExistsError:
        return False
    finally:
        tmp.unlink()


def follow(folder: Path, old: str, new_: str) -> None:
    """A crossing: the new thread is on the old one's line."""
    if shared() or new_ in threads(folder):
        return
    claim(folder, old)
    with (folder / "threads").open("a") as f:
        f.write(new_ + "\n")


def current() -> Path | None:
    """This process's line, or None: a thread Tilth does not follow, or no thread at all."""
    if os.environ.get("LOAM_STATE"):                    # a sealed build, and the tests
        return Path(os.environ["LOAM_STATE"])
    if shared():
        return base()
    launch, thread = os.environ.get(ENV) or "", os.environ.get("CODEX_THREAD_ID") or ""
    thread = thread if ID.fullmatch(thread) else ""
    if ID.fullmatch(launch):
        folder = lines() / launch
        return folder if not thread or thread in threads(folder) else None
    return of(thread) if thread else None


def for_person(args: list[str]) -> None:
    """A command typed by a person has no thread. Take the one it names; or the only line there is
    something to do on. With more than one, ask which. Nothing that runs under Codex is a person."""
    if os.environ.get("CODEX_THREAD_ID") or os.environ.get(ENV) or current() or not args or args[0] in ("help", "-h", "--help"):
        return
    for flag in ("--request", "--thread"):              # <thread>/<plan>; a thread, or its session file
        named = UUID.findall(args[args.index(flag) + 1]) if flag in args[:-1] else []
        if named:
            os.environ[ENV] = of(named[-1] if flag == "--thread" else named[0]).name
            return
    want = {"approve": "ask/*.json", "decline": "ask/*.json", "unrotate": "rotations.jsonl"}.get(args[0] if args else "", "threads")
    found = sorted({f.parent.parent if "/" in want else f.parent for f in lines().glob(f"*/{want}")})
    if len(found) > 1:
        raise ValueError("more than one session has something here, so say which, with --thread <id>:\n  "
                         + "\n  ".join((threads(f) or [f.name])[-1] for f in found))
    if found:
        os.environ[ENV] = found[0].name
