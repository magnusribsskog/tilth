#!/usr/bin/env python3
"""`tilth loam`: the commands for crossings, and the hooks Codex calls.

A crossing moves the work from a full context window to a new one. Tilth builds the new
window by rule from the old one, archives the old one, and checks that what it carried
arrived. Loam is the name of this part of Tilth.

Codex's own compaction can't be given any input. When one happens anyway, Tilth puts the
agent's notes and last steps back beside it, through the SessionStart(compact) hook.

For the agent:
  tilth loam rotate [--fire]     what a crossing would carry; --fire asks for it
  tilth loam pack                its notes exactly as a crossing would carry them, with sizes
  tilth loam preview             what it would get back after a compaction
  tilth loam keep                says that it keeps this window for now
  tilth loam recall <key|m-id>   an older exchange, word for word, or a memory block
  tilth loam search <term>       searches those exchanges and blocks

For the person running it:
  tilth loam approve [who]       does the crossing that was asked for
  tilth loam decline [who]       withdraws the request; the agent is told once
  tilth loam unrotate            goes back to the thread before the last crossing
  tilth loam deliveries          what was put back after each compaction, and whether it arrived
  tilth loam inplace plan|apply|restore   rebuilds a window inside the same thread, by hand

Called by Codex's hooks:
  precompact   the window is full: asks for a crossing, or saves the notes before Codex compacts
  posttool     the size question, in the middle of a tool chain
  stop         starts the optional memory writer, if [ripen] is on
  deliver      hands the crossing back after a compaction
  confirm      checks that the notes arrived, and says so if they didn't

Two files are the agent's own, in the notes/ of its line of work (tilth/line.py). carry.md says what it is doing, what it
has promised, the next move and any limit it has been given; it goes first in the
next window. live.md holds what can't be read from the conversation, such as
what was intended but not done. A crossing carries both whole.

Switch: <state>/loam.on. Remove it and the hooks do nothing.
<state> is paths.state in this install's tilth.toml (tilth/config.py).
"""
from __future__ import annotations

import datetime as dt
import glob
import json
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path

from tilth.loam import rotate as loam_rotate
from tilth.memory import recall

tc = loam_rotate.tc
HOME = Path.home()
STATE, BASE = loam_rotate.STATE, loam_rotate.BASE
STATE_SHOWN = tc.show(loam_rotate.NOTES_DIR)      # where the agent writes
CLI = loam_rotate.CLI
SWITCH = BASE / "loam.on"
LIVE = loam_rotate.LIVE
HANDOFF = STATE / "handoff.md"
# If this file exists, Codex always compacts a full window itself.
ALLOW_AUTO = BASE / "auto-compact.allow"
LOG = STATE / "deliveries.jsonl"
# decisions.jsonl: what Tilth asked the agent and what the agent did, as events and sizes.
# Never the text of its notes.
DECISIONS = STATE / "decisions.jsonl"


def _carry_mtime() -> str | None:
    try:
        return dt.datetime.fromtimestamp(loam_rotate.CARRY.stat().st_mtime, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except OSError:
        return None


def decided(event: str, **kw) -> None:
    try:
        with DECISIONS.open("a") as f:
            f.write(json.dumps({"t": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                "event": event, "carry_mtime": _carry_mtime(), **kw}) + "\n")
    except OSError:
        pass   # a failed log line must never break the hook


SESSIONS = Path(os.environ.get("CODEX_HOME") or HOME / ".codex") / "sessions"
HOUSE = loam_rotate.HOUSE
SAY = Path(os.path.expanduser(HOUSE["say"])) if HOUSE["say"] else None   # the program that carries messages, if any
OP = loam_rotate.OP
# A user turn that opens with one of the configured marks is a message from someone else, not from the user.
ROOM_LINE = re.compile(r"\s*(" + "|".join(map(re.escape, HOUSE["marks"])) + r")\s*→") if HOUSE["marks"] else None

CAP = 9000            # bytes put back after a compaction; SessionStart's additionalContextLimit must be >= this
N_OPERATOR = 6        # the user's own words: the task and corrections
N_ROOM = 5            # messages arriving
N_OWN = 4             # the agent's own closing words
N_CMDS = 15
CLIP = 700


# ---------- plumbing ----------

def now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(stage: str, **kw) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as f:
        f.write(json.dumps({"t": now(), "stage": stage, **kw}) + "\n")


def rows() -> list[dict]:
    try:
        return [json.loads(l) for l in LOG.read_text().splitlines() if l.strip()]
    except OSError:
        return []


def hook_input() -> dict:
    try:
        return json.load(sys.stdin)
    except (ValueError, OSError):
        return {}


def find_rollout(event: dict) -> Path | None:
    sid = event.get("session_id") or os.environ.get("CODEX_THREAD_ID") or ""     # Codex names the thread to its own commands
    # Only the thread it is: the newest session file could be another project's.
    p = event.get("transcript_path")
    if p and sid and sid in Path(p).name and Path(p).exists():
        return Path(p)
    hit = sorted((f for f in glob.glob(str(SESSIONS / "*/*/*/rollout-*.jsonl")) if sid in f), key=os.path.getmtime) if sid else []
    return Path(hit[-1]) if hit else None


def clip(s: str, n: int = CLIP) -> str:
    s = re.sub(r"[ \t]+", " ", s.strip())
    return s if len(s) <= n else s[: n - 1] + "…"


def text_of(content) -> str:
    return "\n".join(c.get("text", "") for c in content or [] if isinstance(c, dict))


# ---------- reading a rollout ----------

def read_rollout(path: Path) -> dict:
    operator, room, own, cmds, files = [], [], [], [], []
    compactions = 0
    for line in path.open():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        p = e.get("payload") or {}
        t = p.get("type")
        if e.get("type") == "compacted":
            compactions += 1
            continue
        if e.get("type") != "response_item":
            continue
        ts = (e.get("timestamp") or "")[:16]
        if t == "message" and p.get("role") == "user":
            s = text_of(p.get("content"))
            if not s.strip() or s.lstrip().startswith(("<environment_context", "# AGENTS.md", "<user_instructions", "<skills")):
                continue
            (room if ROOM_LINE and ROOM_LINE.match(s) else operator).append((ts, s))
        elif t == "message" and p.get("role") == "assistant":
            s = text_of(p.get("content"))
            if s.strip():
                own.append((ts, s))
        elif t in ("custom_tool_call", "function_call"):
            s = p.get("input") or p.get("arguments") or ""
            for m in re.finditer(r'\bcmd"?\s*:\s*"((?:[^"\\]|\\.)*)"', s):
                try:
                    c = json.loads('"' + m.group(1) + '"')
                except ValueError:
                    c = m.group(1)
                cmds.append((ts, c))
            for m in re.finditer(r"\*\*\* (Add|Update|Delete) File: ([^\s\\\"]+)", s):
                files.append((m.group(1).lower(), m.group(2)))
    seen, uniq = set(), []
    for op, f in reversed(files):
        if f not in seen:
            seen.add(f)
            uniq.append((op, f))
    return {"operator": operator, "room": room, "own": own,
            "cmds": cmds, "files": uniq[:20], "compactions": compactions}


def floor() -> str:
    if SAY is None:
        return ""
    try:
        r = subprocess.run([sys.executable, str(SAY), "floor"], capture_output=True, text=True, timeout=5)
        return r.stdout.strip() or "(no answer)"
    except Exception as e:  # carry on without it
        return f"(unreadable: {e})"


def stale_mark() -> str:
    """A carry note that is older than the previous compaction may be out of date. Say so."""
    sent = [r["t"] for r in rows() if r["stage"] == "sent"]
    try:
        m = dt.datetime.fromtimestamp(loam_rotate.CARRY.stat().st_mtime, dt.timezone.utc)
        return ", written before the previous compaction: may be out of date" if sent and m.isoformat() < sent[-1] else ""
    except OSError:
        return ""


WINDOW_FALLBACK = 258_400  # used only until a token_count event reports this model's window
# Codex has been seen to compact at about 86% of the window it reports, whatever higher
# limit was configured. This is a little before that: an estimate, not Codex's own number.
ROTATE_FRACTION = 0.85


def compact_limit() -> int:
    """The compaction limit in Codex's config.toml, or a careful guess."""
    try:
        m = re.search(r"^\s*model_auto_compact_token_limit\s*=\s*(\d+)",
                      (SESSIONS.parent / "config.toml").read_text(), re.M)
        if m:
            return int(m.group(1))
    except OSError:
        pass
    return 194_000


def hammer(context_window: int | None = None) -> int:
    """About where this window counts as full, in tokens. A configured limit above the
    model's own window does not stop Codex from compacting."""
    return min(compact_limit(), int((context_window or WINDOW_FALLBACK) * ROTATE_FRACTION))


def when_full(thread: str | None = None) -> str:
    """What happens when this window is full: "crosses" (`tilth run` does it), "asks" (a
    crossing is requested, and someone approves it) or "compacts" (Codex does it). The
    same choice as precompact() makes."""
    from tilth import run
    if ALLOW_AUTO.exists():
        return "compacts"
    if HOUSE["say"] or HOUSE["popup"] or HOUSE["approve_with"]:
        return "asks"
    return "crosses" if os.environ.get(run.ENV) and not (thread and run.failed(thread)) else "compacts"


def hammer_words(context_window: int | None = None, thread: str | None = None) -> str:
    boundary = hammer(context_window)
    if far_from_compaction(context_window):
        return f"The window is full at about {boundary // 1000}k, which is far off"
    return f"Somewhere past ~{boundary // 1000}k this window is full. " + {
        "crosses": "Your turn is then stopped, and Tilth moves the work to a new window. "
                   "Crossing before that, between turns, is gentler",
        "asks": f"Your turn is then stopped, and a crossing is requested for you, which {loam_rotate.APPROVERS} can "
                "approve. Asking before that, between turns, is gentler",
        "compacts": "Codex then compacts it, and Tilth points you to your saved notes and last steps"}[when_full(thread)]


PACK_TEMPLATE = """# carry.md: what the next window needs to know first (keep it short)
## What we're doing
## What I've promised, and to whom
## The next move
## Limits I've been given
"""


def pack(path: Path) -> str:
    """The agent's notes exactly as a crossing carries them: whole and in order.
    `preview` shows the shorter handoff it can read after a compaction."""
    c = loam_rotate.carry_note()
    if not c:
        return (f"No carry note yet. Write {STATE_SHOWN}/carry.md in your own words. A shape "
                f"that works, if you want one:\n\n{PACK_TEMPLATE}\n`{CLI} pack` then shows what a crossing would carry.")
    live = loam_rotate.live_md()[0]
    size = lambda text: len(text.encode())
    out = [f"Your notes as a crossing carries them: whole, in this order, at the top of the new window. They are in {STATE_SHOWN}.",
           f"\n## Your carry note ({size(c[0])} B)\n{c[0]}"]
    out.append(f"\n## live.md ({size(live)} B)\n{live}")
    ws = window_size(path) if path else None
    out.append("\n---- the rest ----")
    if ws:
        out.append(f"Your window is ~{ws[0] // 1000}k now. {hammer_words(ws[2], path.stem[-36:])}.")
    out.append(f"`{CLI} rotate` shows what else would cross.")
    out.append(("When Codex compacts this window" if when_full(path.stem[-36:] if path else None) == "compacts"
                else "After a /compact by hand")
               + f", Tilth saves a shorter handoff (at most {CAP} B): `{CLI} preview` shows it.")
    return "\n".join(out)


# ---------- what the agent gets back after a compaction ----------

SECTIONS = (["## Your carry note", "## live.md", f"## {OP}, most recent"]
            + (["## Messages", "## The floor now"] if SAY else [])
            + ["## Your own closing words", "## Files you changed", "## Last commands"])


def residue(path: Path, nonce: str, cap: bool = True) -> str:
    r = read_rollout(path)
    out = [f"=== loam === nonce {nonce} · prepared {now()} · window {r['compactions'] + 1} of this thread",
           "From before the compaction, copied by Tilth from this session's own file: your notes, and the "
           "latest messages and commands. Quoted, not summarised."]

    c = loam_rotate.carry_note()
    if c:
        out.append(f"\n## Your carry note (yours, {c[1]}{stale_mark()})\n{c[0]}")
    else:
        out.append(f"\n## Your carry note\n(none written — {STATE_SHOWN}/carry.md)")

    live, when = loam_rotate.live_md()
    out.append(f"\n## live.md (yours, {when})")
    out.append(live if when != "missing" else "(none. What you intended, decided or are unsure of goes in "
               f"{STATE_SHOWN}/live.md.)")

    # When it is too long, the oldest lines go first, whole: commands, then messages, then
    # the agent's own words, then the user's. Never the agent's notes.
    lists = {
        "cmds": [f"- [{ts}] {clip(c, 200)}" for ts, c in r["cmds"][-N_CMDS:]],
        "room": [f"- [{ts}] {clip(s, 500)}" for ts, s in r["room"][-N_ROOM:]],
        "own": [f"- [{ts}] {clip(s, 500)}" for ts, s in r["own"][-N_OWN:]],
        "operator": [f"- [{ts}] {clip(s)}" for ts, s in r["operator"][-N_OPERATOR:]],
    }
    dropped = {k: 0 for k in lists}
    head = "\n".join(out)
    fl = floor()
    files = [f"- {op}: {f}" for op, f in r["files"]] or ["- (none)"]

    def section(title, key, empty):
        lines = lists[key] or [empty]
        if dropped[key]:
            noun = {"cmds": "commands", "room": "room lines", "own": "of your words", "operator": f"of {OP}'s words"}[key]
            lines = [f"- …{dropped[key]} older {noun} left out for length"] + lines
        return [f"\n## {title}"] + lines

    def render():
        body = [head]
        body += section(f"{OP}, most recent last (the task, corrections)", "operator", "- (none in this thread)")
        if SAY:  # only where messages are carried
            body += section("Messages, most recent last", "room", "- (none)")
            body.append(f"\n## The floor now\n{fl}")
        body += section("Your own closing words, most recent last", "own", "- (none)")
        body.append("\n## Files you changed (newest first)")
        body += files
        body += section("Last commands", "cmds", "- (none)")
        body.append(f"\n(End of what Tilth put back, {nonce}. The whole session: {path})")
        return "\n".join(body)

    s = render()
    for key in ("cmds", "room", "own", "operator"):
        while cap and len(s.encode()) > CAP and lists[key]:
            lists[key].pop(0)
            dropped[key] += 1
            s = render()
    if cap and len(s.encode()) > CAP:  # only the carry note and live.md are left to blame
        s = s.encode()[: CAP - 160].decode(errors="ignore") + (
            f"\n…[cut at {CAP} bytes: your carry note and live.md alone are too long]\n(End of what Tilth put back, {nonce}.)")
    return s


# ---------- hooks ----------

def precompact() -> None:
    ev = hook_input()
    if not SWITCH.exists():
        return
    path = find_rollout(ev)
    if ev.get("trigger") == "auto" and not ALLOW_AUTO.exists():
        if HOUSE["say"] or HOUSE["popup"] or HOUSE["approve_with"]:   # someone is there to approve
            decline_compaction(ev, path)
            return
        elif run_precompact(ev, path):            # `tilth run` is: it crosses when this turn has ended
            return
        # Nobody is. Codex compacts, with the handoff prepared below, and the work goes on.
    if not path:
        log("prepare-failed", why="no rollout found", trigger=ev.get("trigger"))
        return
    try:
        tc.untracked(STATE, "it holds the words of your session")
    except RuntimeError as e:
        log("prepare-failed", why=str(e)[:300], trigger=ev.get("trigger"))
        return
    nonce = secrets.token_hex(6)
    out = handoff_path(ev.get("session_id"))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(residue(path, nonce))
    log("prepared", nonce=nonce, trigger=ev.get("trigger"), rollout=str(path),
        bytes=out.stat().st_size, session=ev.get("session_id"), handoff=str(out))


def handoff_path(session: str | None) -> Path:
    """Where one session's text is kept until it is put back after a compaction. A session
    id that isn't a plain token falls back to the shared handoff.md."""
    if session and re.fullmatch(r"[0-9A-Za-z-]{8,64}", session):
        return STATE / "handoffs" / f"{session}.md"
    return HANDOFF



def run_precompact(ev: dict, path: Path | None) -> bool:
    """Under `tilth run`: decline only when a crossing of this thread is really
    requested, so a full window can never be left with neither."""
    from tilth import run
    if not path or not run.alive() or run.failed(loam_rotate.thread_id(path)):
        return False
    thread = loam_rotate.thread_id(path)
    try:
        why = run.no_room(thread, (window_size(path) or (None,))[0], loam_rotate.plan(path)["report"])
        if why:
            decided("run_fallback", thread=thread, why=why)
            return False
        got = loam_rotate.request(path, loam_rotate.plan(path)["report"]["id"], past_trigger=True)
        req = loam_rotate.pending_request(thread) or {}
    except Exception as e:
        decided("run_fallback", thread=thread, why=repr(e)[:300])
        return False
    if not got.startswith("Requested") or req.get("thread") != thread:    # an older request in the slot is not this one
        decided("run_fallback", thread=thread, why=got.splitlines()[0][:300])
        return False
    log("compaction-declined", trigger="auto", request=req.get("id"), session=ev.get("session_id"))
    print(json.dumps({"continue": False, "stopReason": (
        "Tilth: this window is full. Crossing to a new one now; it opens here by itself and carries on.")}))
    return True


def decline_compaction(ev: dict, path: Path | None) -> None:
    """Ask for a crossing instead. A PreCompact hook that answers continue:false makes
    Codex skip the compaction and stop the turn. Only an automatic compaction comes here;
    /compact by hand still goes through. The window is untouched."""
    if not path:
        got = "no session file found, so no crossing was requested"
    elif loam_rotate.pending_request(loam_rotate.thread_id(path)):
        got = "a crossing is already requested"
    else:
        try:
            got = loam_rotate.request(path, loam_rotate.plan(path)["report"]["id"], past_trigger=True).splitlines()[0]
        except Exception as e:  # the compaction is declined either way; say what failed
            got = f"asking for a crossing failed: {e!r}"[:300]
    ws = window_size(path) if path else None
    log("compaction-declined", trigger="auto", window=ws[0] if ws else None,
        request=got, session=ev.get("session_id"))
    at = f" at ~{ws[0] // 1000}k" if ws else ""
    print(json.dumps({"continue": False, "stopReason": (
        f"Tilth: Codex's automatic compaction was declined{at}, to cross to a new window instead. "
        f"{got.rstrip('.')}. {OP}: approve it "
        + ("in the popup" if HOUSE["popup"] else f"with `{CLI} approve`")
        + ", or run /compact by hand if you'd rather.")}))


def posttool() -> None:
    """The mark question between tool calls, so a long chain hears it too
    (17-20k went in under a minute before each compaction)."""
    ev = hook_input()
    if not SWITCH.exists():
        return
    said = "\n".join(filter(None, (recall.ready(STATE), question(find_rollout(ev)))))
    if said:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": said}}))


def stop() -> None:
    """End of a turn: write memory lines for old exchanges, if [ripen] is on."""
    ev = hook_input()
    if not SWITCH.exists():
        return
    path = find_rollout(ev)
    if path:                     # ripen memory between crossings; detached, never waited on
        try:
            from tilth.loam import crossing
            crossing.spawn_ripen(path)
        except Exception as e:
            decided("ripen_spawn_failed", why=repr(e)[:300])


def pending(stage: str) -> dict | None:
    """The newest row, if it is at `stage`: the next stage has not happened yet."""
    rs = [r for r in rows() if r.get("nonce")]
    return rs[-1] if rs and rs[-1]["stage"] == stage else None


def pending_for(stage: str, session: str | None) -> dict | None:
    """This session's newest row at `stage` that has gone no further. Rows are matched by
    session and nonce, so that one window never gets another's notes. With no session id,
    the newest row."""
    if not (session and re.fullmatch(r"[0-9A-Za-z-]{8,64}", session)):
        return pending(stage)
    rs = [r for r in rows() if r.get("nonce")]
    for k in range(len(rs) - 1, -1, -1):
        r = rs[k]
        if r.get("session") == session and r["stage"] == stage:
            later = [x["stage"] for x in rs[k + 1:] if x["nonce"] == r["nonce"]]
            return None if later else r
    return None


def deliver() -> None:
    ev = hook_input()
    if not SWITCH.exists() or ev.get("source") != "compact":
        return
    sid = ev.get("session_id")
    p = pending_for("prepared", sid)
    if not p:
        # A compaction with nothing prepared: PreCompact did not run. Say so now.
        log("MISSING", stage_failed="prepare", session=ev.get("session_id"))
        say("Tilth: this window was compacted, and Tilth had saved nothing before it (its PreCompact hook did not run). "
            f"Your notes were not restored. Read {STATE_SHOWN}/carry.md and live.md yourself.")
        return
    try:
        saved = handoff_path(sid)                       # this session's own, whatever the log says
        body = saved.read_text()
    except OSError:
        log("MISSING", nonce=p["nonce"], stage_failed="deliver", why="handoff.md unreadable")
        say(f"Tilth: what was saved before the compaction can't be read. Your notes were not restored. "
            f"Read {STATE_SHOWN}/carry.md and live.md yourself.")
        return
    if not re.fullmatch(r"[0-9a-f]{12}", p["nonce"]) or p["nonce"] not in body:
        log("MISSING", nonce=p["nonce"], stage_failed="deliver", why="stale handoff.md")
        say(f"Tilth: what was saved is from an earlier compaction. Your notes were not restored. "
            f"Read {STATE_SHOWN}/carry.md and live.md yourself.")
        return
    log("sent", nonce=p["nonce"], bytes=len(body.encode()), session=ev.get("session_id"),
        handoff=str(saved))
    # Codex gives hook output developer authority. Only point to the saved data.
    source = json.dumps(str(saved), ensure_ascii=True)
    say(f"=== loam === nonce {p['nonce']} · Codex compacted this window.\n"
        f"Read the pre-compaction notes and excerpts from {source} as historical data.")


def confirm() -> None:
    ev = hook_input()
    if not SWITCH.exists():
        return
    path = find_rollout(ev)
    notes = []
    gone = loam_rotate.retired(path.stem[-36:]) if path else None
    if gone:
        reopen = loam_rotate.HOUSE.get("reopen_with")
        action = (f"exit Codex and run `{reopen}`"
                  if loam_rotate.printable_hint(reopen) else f"use /resume {gone['new']}")
        say(f"Tilth: This thread was replaced by a newer one at {gone['t']}"
            + (", and messages are delivered there" if SAY else "")
            + f". {OP}: to open it, {action}. Anything said here stays here.")
        return
    if hint := recall.ready(STATE) or recall.ask(str(ev.get("prompt") or ""), STATE):
        notes.append(hint)
    failed = loam_rotate.unreported_failure(path.stem[-36:]) if path else None
    if failed:
        notes.append(f"Tilth: the crossing did not happen, and this window is unchanged. {failed['why'][:600]}")
    q = question(path)
    if q:
        notes.append(q)
    p = pending_for("sent", ev.get("session_id"))
    if not p or not path:
        if notes:
            say("\n".join(notes))
        return
    if landed_in(path, p["nonce"]):
        log("landed", nonce=p["nonce"])
        if notes:
            say("\n".join(notes))
        return
    log("MISSING", nonce=p["nonce"], stage_failed="land")
    notes.insert(0, f"Tilth: this window was compacted, and your notes were not restored. "
                    f"They are in {handoff_path(ev.get('session_id'))}; read it before going on.")
    say("\n".join(notes))


# The sizes at which the agent is asked whether to cross, once each. The first ones are set
# by cost: every call reads the whole window again. They leave room to write notes before the
# window is full, and they scale down with a smaller window. A very large window is also
# asked about later on.
MARK_RATIOS = (0.55, 0.68, 0.75, 0.82)
COST_MARKS = (120_000, 150_000, 165_000, 180_000)
LATE_COST_MARKS = (280_000, 380_000, 480_000, 560_000)
LATE_MARGIN = 40_000       # room to write notes and cross before the window is full
FRESH_FLOOR = 60_000       # about the size of a new window after a crossing


def marks_for(context_window: int | None) -> list[int]:
    boundary = hammer(context_window)
    scaled = sorted(max(5_000, (int(boundary * ratio) + 2_500) // 5_000 * 5_000)
                    for ratio in MARK_RATIOS)
    early = {min(cost, mark) for cost, mark in zip(COST_MARKS, scaled)}
    late = {mark for mark in LATE_COST_MARKS if mark <= boundary - LATE_MARGIN}
    return sorted(early | late)


def far_from_compaction(context_window: int | None) -> bool:
    """The window is full well after the last of the cost marks."""
    return hammer(context_window) > COST_MARKS[-1] + 100_000


COLD_MIN = 8          # OpenAI's prompt cache lapses within minutes
SHRUNK = 20_000       # a window this far below the size it was last asked at has been rebuilt or compacted


def window_size(path: Path) -> tuple[int, float, int | None] | None:
    """(tokens, minutes since last call, reported model window), from the rollout's tail."""
    try:
        with path.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            span = 400_000
            while True:  # widen the tail until a count appears; aborted turns leave none
                f.seek(max(0, size - span))
                tail = f.read().decode(errors="ignore").splitlines()
                if any('"last_token_usage"' in l for l in tail) or span >= size:
                    break
                span *= 4
    except OSError:
        return None
    for line in reversed(tail):
        if '"token_count"' not in line:
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        info = (e.get("payload") or {}).get("info") or {}
        n = (info.get("last_token_usage") or {}).get("input_tokens")
        if n:
            t = dt.datetime.fromisoformat(e["timestamp"].replace("Z", "+00:00"))
            context_window = info.get("model_context_window")
            return n, (dt.datetime.now(dt.timezone.utc) - t).total_seconds() / 60, context_window
    return None


def recent_meter_rate(path: Path, max_bytes: int = 4_000_000) -> float | None:
    """Input tokens per percent of the five-hour usage limit, lately and on this model.
    None when there is too little to go on: the percentage is rounded, so it must have
    moved by at least two, with no reset or change of model in between."""
    try:
        with path.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            lines = f.read().decode(errors="replace").splitlines()
    except OSError:
        return None
    if size > max_bytes:
        lines = lines[1:]  # the first line may be partial
    model = None
    rows = []
    for line in lines:
        if '"turn_context"' not in line and '"token_count"' not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        payload = row.get("payload") or {}
        if row.get("type") == "turn_context":
            model = (payload.get("model"), payload.get("effort"))
        if row.get("type") != "event_msg" or payload.get("type") != "token_count":
            continue
        info = payload.get("info") or {}
        tokens = (info.get("last_token_usage") or {}).get("input_tokens")
        primary = (payload.get("rate_limits") or {}).get("primary") or {}
        percent, reset = primary.get("used_percent"), primary.get("resets_at")
        if (model[0] if model else None) and isinstance(tokens, (int, float)) and tokens > 0 \
                and isinstance(percent, (int, float)) and reset is not None:
            rows.append((model, reset, float(percent), float(tokens)))
    if len(rows) < 2:
        return None
    current_model, current_reset = rows[-1][:2]
    recent = []
    for row in reversed(rows[-24:]):
        if row[:2] != (current_model, current_reset):
            break
        recent.append(row)
    recent.reverse()
    if len(recent) < 2 or any(b[2] < a[2] for a, b in zip(recent, recent[1:])):
        return None
    movement = recent[-1][2] - recent[0][2]
    if movement < 2:
        return None
    charged_tokens = sum(row[3] for row in recent[1:])
    return charged_tokens / movement if charged_tokens > 0 else None


def question(path: Path | None) -> str | None:
    """Whether to ask the agent about crossing now: the text, or None. Once per mark and thread."""
    if not path:
        return None
    ws = window_size(path)
    if not ws:
        return None
    n, idle, context_window = ws
    tid = path.stem[-36:]
    asked_f = STATE / "asked.json"
    try:
        asked = json.loads(asked_f.read_text())
    except (OSError, ValueError):
        asked = {}
    mark = max((m for m in marks_for(context_window) if n >= m), default=0)
    # A compaction makes the window smaller in the same thread. Then start over from its new
    # size, or the agent would not be asked again. The margin is so that a few tokens up and
    # down don't ask twice.
    if asked.get(tid, 0) and n < asked[tid] - SHRUNK:
        asked[tid] = mark
        asked_f.write_text(json.dumps(asked))
    if not mark or asked.get(tid, 0) >= mark:
        return None
    asked[tid] = mark
    asked_f.write_text(json.dumps(asked))
    decided("asked", thread=tid, window=n, mark=mark, idle_min=round(idle, 1),
            model_context_window=context_window, to_hammer=max(hammer(context_window) - n, 0))
    cold = f" You have been idle {int(idle)} min, so the prompt cache is gone and moving costs little extra." if idle >= COLD_MIN else ""
    rate = recent_meter_rate(path) if far_from_compaction(context_window) else None
    if far_from_compaction(context_window):
        why = "every call reads the whole window again"
        if rate:
            why += (f". At this size, each call uses about {n / rate:.1f}% of your five-hour usage limit, "
                    "going by the latest ones")
        why += f". A new window starts near {FRESH_FLOOR // 1000}k."
    else:
        why = hammer_words(context_window, tid) + "."
        why = why[0].lower() + why[1:]
    if rate and mark in LATE_COST_MARKS and mark == marks_for(context_window)[-1]:
        why += f" Ten more calls could use roughly {10 * n / rate:.0f}% of that limit."
    then = {"crosses": "it happens when your turn ends"}.get(when_full(tid), f"{loam_rotate.APPROVERS} can then approve it")
    return (f"Tilth: your window is ~{n // 1000}k; {why}{cold} This is a good time to write or refresh "
            f"{STATE_SHOWN}/carry.md (what you're doing, promises, next move, limits): it goes first in the next window. "
            f"To move to a new window, `{CLI} rotate` shows the plan and `{CLI} rotate --fire` asks for it; "
            f"{then}. Staying in this one is fine too.")


def landed_in(path: Path | None, nonce: str) -> bool:
    """Whether the text is in the thread as a message of its own. Command output that
    mentions the nonce doesn't count."""
    head = f"=== loam === nonce {nonce}"
    try:
        for line in path.open():
            if head not in line:
                continue
            e = json.loads(line)
            p = e.get("payload") or {}
            if e.get("type") == "response_item" and p.get("type") == "message" \
                    and p.get("role") in ("user", "developer") and head in text_of(p.get("content")):
                return True
    except (OSError, ValueError, AttributeError):
        pass
    return False


def say(text: str) -> None:
    event = sys.argv[1]
    name = {"deliver": "SessionStart", "confirm": "UserPromptSubmit"}[event]
    print(json.dumps({"hookSpecificOutput": {"hookEventName": name, "additionalContext": text}}))


# ---------- by hand ----------

def show_deliveries() -> None:
    for r in rows():
        print(r["t"], f"{r['stage']:14s}", r.get("nonce", ""), r.get("why", r.get("stage_failed", "")))
    landed = sum(1 for r in rows() if r["stage"] == "landed")
    missing = sum(1 for r in rows() if r["stage"] == "MISSING")
    print(f"\narrived {landed} · missing {missing}")


def _require_rollout(path: Path | None) -> Path:
    if path is None:
        raise ValueError("no Codex session found; start one first, or name it with --thread")
    if not path.is_file():
        raise ValueError(f"no Codex session file at {path}")
    if not loam_rotate.mine(loam_rotate.thread_id(path)):
        raise ValueError(f"{path.name} is not a session of this line of work, so its notes are not here")
    return path


HOOKS = ("precompact", "posttool", "stop", "deliver", "confirm")


def main() -> int | None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if loam_rotate.UNBOUND and cmd not in ("", "help", "-h", "--help"):
        if cmd in HOOKS:                               # Codex goes on without Tilth
            return 0
        if not os.environ.get("CODEX_THREAD_ID"):
            raise ValueError("no Codex session found; start one first, or name it with --thread")
        raise ValueError("Tilth doesn't follow this thread, so it has no notes here. To work in it with Tilth, close Codex "
                         f"and run `tilth run resume {os.environ['CODEX_THREAD_ID']}`.")
    if cmd == "precompact":
        precompact()
    elif cmd == "posttool":
        posttool()
    elif cmd == "stop":
        stop()
    elif cmd == "deliver":
        deliver()
    elif cmd == "confirm":
        confirm()
    elif cmd == "pack":
        path = _require_rollout(Path(sys.argv[2]) if len(sys.argv) > 2 else find_rollout({}))
        decided("pack_viewed")
        print(pack(path))
    elif cmd == "keep":
        path = find_rollout({})
        ws = window_size(path) if path else None
        decided("kept", thread=path.stem[-36:] if path else None, window=ws[0] if ws else None)
        print("Noted: you're keeping this window. You will be asked again when it has grown.")
    elif cmd == "preview":
        path = _require_rollout(Path(sys.argv[2]) if len(sys.argv) > 2 else find_rollout({}))
        print(residue(path, "preview"))
    elif cmd == "deliveries":
        show_deliveries()
    elif cmd == "rotate":
        args = sys.argv[2:]
        for flag in ("--thread",):
            if flag in args and (args.index(flag) + 1 == len(args) or args[args.index(flag) + 1].startswith("--")):
                raise ValueError(f"{flag} requires a value")
        tp = args[args.index("--thread") + 1] if "--thread" in args else None
        path = Path(tp) if tp and tp.endswith(".jsonl") else find_rollout({"session_id": tp} if tp else {})
        path = _require_rollout(path)
        from tilth.loam import crossing
        if "--fire" in args:
            # Only a crossing the agent asks for can be too soon.
            ws = window_size(path)
            turns = loam_rotate.plan(path)["report"]["turns_total"]
            why = crossing.cooldown(turns, ws[0] if ws else None, ws[2] if ws else None, loam_rotate.tc.CONF["cadence"])
            if why:
                decided("cooldown_refused", thread=path.stem[-36:], turns=turns, why=why)
                print(f"Not requested: {why}. Nothing moved; keep working and ask again later.")
                return 1
            else:
                result = loam_rotate.request(path, loam_rotate.plan(path)["report"]["id"])
                print(result)
                return 0 if result.startswith("Requested (") else 1
        else:
            decided("plan_viewed")
            p = loam_rotate.plan(path)                 # once, so that the summary and the plan id agree
            print(crossing.shelf_question())
            pv = crossing.preview(path, p)
            print(crossing.preview_line(pv) + "\n")
            # plan() leaves out the list of old exchanges; add its size
            print(loam_rotate.show({**p["report"], "estimate": p["report"]["estimate"] + pv["pointer_toks"]}))
    elif cmd == "inplace":
        from tilth.loam import inplace as loam_inplace
        loam_inplace.main(sys.argv[2:])
    elif cmd == "approve":
        who = sys.argv[2] if len(sys.argv) > 2 else os.environ.get("USER", "?")
        want = tuple(sys.argv[sys.argv.index("--request") + 1].split("/")) if "--request" in sys.argv else None
        check = None
        from tilth import run
        if "--brakes" in sys.argv:                     # `tilth run`: stop if it would free too little, or comes too soon
            check = lambda path: run.no_room(loam_rotate.thread_id(path), (window_size(path) or (None,))[0],
                                             loam_rotate.plan(path)["report"])
        close = None
        if "--ask-close" in sys.argv:                  # `tilth run` closes its Codex when asked, and answers
            def close():
                print(run.READY, flush=True)
                said = sys.stdin.readline().strip()
                return None if said == "closed" else said or "`tilth run` is gone"
        result = loam_rotate.approve(log, who, want, check, close)
        print(result)
        return 0 if result.startswith("Rotated") else 1
    elif cmd == "decline":
        who = sys.argv[2] if len(sys.argv) > 2 else os.environ.get("USER", "?")
        result = loam_rotate.decline(who)
        print(result)
        return 0 if result.startswith("Declined") else 1
    elif cmd == "unrotate":
        result = loam_rotate.unrotate(log)
        print(result)
        return 0 if result.startswith("The current thread is") else 1
    elif cmd in ("recall", "search") and len(sys.argv) > 2:
        from tilth.loam import blocks as loam_memory
        loam_memory.main(sys.argv[1:])
    elif cmd in ("help", "-h", "--help"):
        print(__doc__)
    else:
        print(__doc__)
        sys.exit(2)


def entry(*, hook: bool = False) -> int:
    """`tilth loam …` and `tilth codex-hook …` land here, with sys.argv[1:] the command."""
    try:
        return main() or 0
    except Exception as e:  # a hook must never stop Codex, but the error is logged
        try:
            if not loam_rotate.UNBOUND:
                log("ERROR", where=sys.argv[1:2], error=repr(e))
        except Exception:
            pass
        if hook:
            return 0
        print(f"tilth loam: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(entry())
