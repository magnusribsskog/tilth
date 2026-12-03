"""tilth run: start Codex, and move it to a new window whenever one is full.

  tilth run [codex arguments …]

Starts Codex in this terminal and stays behind it. When the window fills, or the
agent asks with `tilth loam rotate --fire`, the crossing runs as soon as the turn
has ended, and Codex reopens on the new thread and carries on. Nobody has to
approve anything. Moving to a new window is called a crossing.

If a crossing fails, the old window is as it was. The agent is told to carry on, and
Codex compacts that thread itself from then on.

Plain `codex` compacts as it always does, and Tilth then gives the agent its notes
back.

What it did is in <state>/run.log. It never writes to the terminal while Codex
has it.
"""
from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import termios
import threading
import time
from pathlib import Path

ENV = "TILTH_RUN"                                  # "<pid>": set for Codex and everything under it
THREAD = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# One -c makes Codex run in this window instead of on its shared background
# server; this one also stops a reopen from waiting at "update now?".
FLAGS = ["-c", "check_for_update_on_startup=false"]
# Codex's sandbox lets the agent write only in its own folder; its notes and its requests live here.
CARRY_ON = "You've crossed into a new window. Carry on where you were."
CARRY_ON_CUT = ("You've crossed into a new window. Your last turn was stopped in the middle because the old one "
                "was full, so first check what it had and hadn't finished, then carry on.")


def _state() -> Path:
    from tilth.loam import rotate as lr
    return lr.STATE


def alive() -> bool:
    """True in a hook or command under a `tilth run` that is still there."""
    try:
        os.kill(int(os.environ.get(ENV, "")), 0)
        return True
    except (ValueError, ProcessLookupError):
        return False
    except PermissionError:
        return True


def _failed_file() -> Path:
    return _state() / "run-failed"


def failed(thread: str) -> bool:
    """A crossing of this thread did not go through: let Codex compact it."""
    try:
        return thread in _failed_file().read_text().split()
    except OSError:
        return False


MIN_GAP = 600                                       # seconds


def no_room(thread: str, window: int | None, report: dict) -> str | None:
    """Why a crossing now would not help, or None. A crossing that frees little, or a
    window that filled again minutes after the last one, must never become a loop:
    each crossing costs a real call. Codex compacts instead, and the work goes on."""
    from tilth.loam import rotate as lr
    if window and report["estimate"] > 0.7 * window:
        return f"a crossing would carry ~{report['estimate'] // 1000}k of {window // 1000}k"
    for r in reversed(lr.rotations()):
        if r.get("stage") == "switched" and r.get("new") == thread:
            import calendar
            ago = time.time() - calendar.timegm(time.strptime(r["t"], "%Y-%m-%dT%H:%M:%SZ"))
            if ago < MIN_GAP:
                return f"this window was opened by a crossing {int(ago)}s ago"
            break
    return None


def log(msg: str) -> None:
    try:
        with (_state() / "run.log").open("a") as f:
            f.write(time.strftime("%Y-%m-%dT%H:%M:%S ") + msg.replace("\n", " | ") + "\n")
    except OSError:
        pass


def descendants(pid: int) -> list[int]:
    kids, frontier = [], [pid]
    while frontier:
        p = frontier.pop()
        try:
            found = [int(k) for k in Path(f"/proc/{p}/task/{p}/children").read_text().split()]
        except OSError:
            found = []
        kids += found
        frontier += found
    return kids


def threads_of(pid: int) -> set[str]:
    """The Codex threads a process tree has open for writing (its rollouts and locks)."""
    out = set()
    for p in [pid, *descendants(pid)]:
        try:
            fds = list(Path(f"/proc/{p}/fd").iterdir())
        except OSError:
            continue
        for fd in fds:
            try:
                t = os.readlink(fd)
            except OSError:
                continue
            if "/sessions/" in t or "/thread-writer-locks/" in t:
                out |= set(THREAD.findall(os.path.basename(t))[-1:])
    return out


def reset_terminal(saved) -> None:
    """A Codex closed from outside can leave raw mode, the alternate screen, a scroll
    region, mouse reporting or an unread terminal reply behind. Put all of it back,
    or the next Codex draws over a half-configured screen."""
    if saved is not None:
        try:
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, saved)
        except termios.error:
            pass
    if sys.stdout.isatty():
        sys.stdout.write("\x1b[0m\x1b[?25h\x1b[?2004l\x1b[?1000l\x1b[?1002l\x1b[?1006l\x1b[<u"
                         "\x1b[r\x1b[?1049l\x1b[r\x1b[2J\x1b[3J\x1b[H\r\n")
        sys.stdout.flush()
    if sys.stdin.isatty():
        time.sleep(0.3)
        termios.tcflush(sys.stdin, termios.TCIFLUSH)


class Keeper:
    def __init__(self, codex: str = "codex"):
        self.codex, self.child, self.swap_to, self.words = codex, None, None, CARRY_ON
        self.seen: set = set()
        self.stop = threading.Event()

    def watch(self) -> None:
        from tilth.loam import rotate as lr
        while not self.stop.wait(1):
            child = self.child
            if not child or child.poll() is not None or self.swap_to:
                continue
            for thread in threads_of(child.pid):        # only what this Codex has open: another window's request is not ours
                req = lr.pending_request(thread)
                key = (thread, req.get("id"), req.get("t")) if isinstance(req, dict) else None
                if not key or key in self.seen:
                    continue
                self.seen.add(key)
                try:
                    self.cross(lr, child, req)
                except Exception as e:                  # the watcher outlives any one crossing
                    log(f"crossing {req.get('id')}: {e!r}")
                    try:
                        self.give_up(child, req, repr(e))
                    except Exception as e2:
                        log(f"and telling the agent failed too: {e2!r}")

    def cross(self, lr, child, req: dict) -> None:
        log(f"request {req['id']} for {req['thread']}: crossing when the turn ends")
        r = subprocess.run([sys.executable, "-P", "-m", "tilth", "loam", "approve", "tilth-run", "--brakes",
                            "--request", f"{req['thread']}/{req['id']}"],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=1800)
        out = (r.stdout + r.stderr).strip()
        log(f"{req['id']}: {out}")
        if re.search(r"^Not yet:", out, re.M):          # a long tool call: ask again
            self.seen.discard((req["thread"], req.get("id"), req.get("t")))
            return
        done = re.search(r"^Rotated\. Your line is now thread (\S+)", out, re.M)
        if not done or not THREAD.fullmatch(done[1]):
            self.give_up(child, req, out.splitlines()[-1] if out else "no answer")
            return
        new = done[1]                                   # this crossing's own answer, never a shared file
        self.words = CARRY_ON_CUT if req.get("past_trigger") else CARRY_ON
        self.swap_to = new
        self.close(child)

    def give_up(self, child, req: dict, why: str) -> None:
        """The crossing didn't happen and nothing moved. Reopen the same thread and tell the
        agent to carry on: a Codex whose turn was stopped does not read its message queue."""
        from tilth.loam import rotate as lr
        th, cut = req.get("thread") or "", req.get("past_trigger")
        if "queued for this thread" in why and not cut:  # a message got there first; it runs, and the agent can ask again
            return
        declined = "Not fired: a crossing would" in why or "Not fired: this window was" in why
        if not failed(th) and (cut or not declined):    # a full window must not be declined twice: Codex compacts it
            with _failed_file().open("a") as f:
                f.write(th + "\n")
        rollout = next((lr.CODEX_HOME / "sessions").rglob(f"*{th}.jsonl"), None) if th else None
        if rollout and lr.turn_open(rollout):
            log(f"{th} is already working again")
            return
        self.words = (f"Tilth could not cross this window ({why[:300]}). Nothing moved, and Codex may compact "
                      "this thread from now on. Carry on where you were.")
        self.swap_to = th
        self.close(child)

    def close(self, child) -> None:
        kids = descendants(child.pid)
        try:
            child.terminate()
            child.wait(10)
        except subprocess.TimeoutExpired:
            child.kill()
        except ProcessLookupError:
            return
        for k in kids:                                  # Codex under its launcher, if it outlived it; never what it started
            try:
                cmd = Path(f"/proc/{k}/cmdline").read_bytes().split(b"\0")
                if not any(os.path.basename(a) in (b"codex", b"codex.js") for a in cmd[:2]):
                    continue
                os.kill(k, signal.SIGKILL)
            except OSError:
                pass

    def run(self, args: list[str]) -> int:
        saved = None
        if sys.stdin.isatty():
            saved = termios.tcgetattr(sys.stdin)
        signal.signal(signal.SIGINT, signal.SIG_IGN)    # Ctrl-C belongs to Codex
        for s in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(s, lambda *_: self.child and self.child.terminate())
        env = {**os.environ, ENV: str(os.getpid())}
        threading.Thread(target=self.watch, daemon=True).start()
        flags = [*FLAGS, "--add-dir", str(_state())]
        cmd = [self.codex, *flags, *args]
        while True:
            self.child = subprocess.Popen(cmd, env=env, preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
            rc = self.child.wait()
            if not self.swap_to:
                self.stop.set()
                return rc
            new, self.swap_to = self.swap_to, None
            reset_terminal(saved)
            log(f"reopening on {new}")
            cmd = [self.codex, "resume", *flags, *kept(args), new, self.words]


# Codex options worth keeping when the window reopens. A first prompt, a subcommand
# or an image belongs to the first launch only.
TAKES_VALUE = {"-C", "--cd", "-c", "--config", "-m", "--model", "-p", "--profile", "-s", "--sandbox", "-a", "--ask-for-approval",
               "--add-dir", "--enable", "--disable", "--local-provider"}
ALONE = {"--yolo", "--search", "--oss", "--full-auto", "--no-alt-screen", "--dangerously-bypass-approvals-and-sandbox"}


def kept(args: list[str]) -> list[str]:
    """The options to reopen with; where no folder was given, this one."""
    out, i = [], 0
    while i < len(args):
        a = args[i]
        if a in TAKES_VALUE and i + 1 < len(args):
            out += args[i:i + 2]
            i += 2
            continue
        if a in ALONE or (a[:2] in TAKES_VALUE and a[2:] and not a.startswith("--")) or (a.startswith("--") and a.split("=")[0] in TAKES_VALUE and "=" in a):
            out.append(a)
        i += 1
    return out if any(a in ("-C", "--cd") or a.startswith("--cd=") for a in out) else [*out, "-C", os.getcwd()]


def main(args: list[str]) -> int:
    import shutil
    if args[:1] in (["-h"], ["--help"]):
        print(__doc__.strip())
        return 0
    if alive():
        print("tilth run is already keeping this Codex.", file=sys.stderr)
        return 2
    codex = shutil.which("codex")
    if not codex:
        print("tilth run needs `codex` on PATH.", file=sys.stderr)
        return 1
    _state().mkdir(parents=True, exist_ok=True)
    return Keeper(codex).run(args)
