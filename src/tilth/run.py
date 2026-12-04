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

import contextlib
import fcntl
import json
import os
import re
import shutil
import tempfile
import signal
import subprocess
import sys
import termios
import threading
import time
from pathlib import Path

from tilth import config as tc
from tilth import line

ENV = "TILTH_RUN"                                  # "<pid>": set for Codex and everything under it
THREAD = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# One -c makes Codex run in this window instead of on its shared background
# server; this one also stops a reopen from waiting at "update now?".
FLAGS = ["-c", "check_for_update_on_startup=false"]
READY = "Tilth: the new window is ready"                 # what a crossing says to `tilth run` when Codex has to close
PATIENCE = 10                                           # seconds for Codex to close by itself
QUIET = 15                                              # seconds without a key before it does (the kernel's clock is 8 s coarse)
CARRY_ON = "You've crossed into a new window. Carry on where you were."
CARRY_ON_CUT = ("You've crossed into a new window. Your last turn was stopped in the middle because the old one "
                "was full, so first check what it had and hadn't finished, then carry on.")


STAYED = ("Tilth was moving this session to a new window when something came in, so it stays in this one. If your last turn "
          "was stopped, first check what it had finished, then carry on. You can ask for the crossing again when you're done.")


def waiting(thread: str) -> bool:
    """A message was queued for a window that is no longer the current one, too late to go with it."""
    from tilth.loam import rotate as lr
    try:
        return bool(lr.queued(thread))
    except Exception:                                   # only a notice depends on it
        return False


def current(lr) -> str:
    """The thread the line is on now."""
    try:
        return lr.LINE.read_text().strip()
    except OSError:
        return ""


def _state() -> Path:
    from tilth.loam import rotate as lr
    return lr.BASE


# Codex's options for a session. One parser reads them for everything here: what Codex takes as a prompt must
# never be an option to Tilth, or the other way round.
SHORT = {"-C": "--cd", "-c": "--config", "-m": "--model", "-p": "--profile", "-s": "--sandbox", "-a": "--ask-for-approval",
         "-i": "--image", "--yolo": "--dangerously-bypass-approvals-and-sandbox"}
TAKES_VALUE = {"--cd", "--config", "--model", "--profile", "--sandbox", "--ask-for-approval", "--add-dir", "--enable", "--disable",
               "--local-provider", "--image"}
ALONE = {"--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust", "--approve-for-me", "--search", "--oss",
         "--no-alt-screen", "--no-daemon", "--strict-config", "--last", "--all", "--include-non-interactive"}
FIRST_ONLY = {"--image", "--last", "--all", "--include-non-interactive"}      # for the first launch, not for a reopening


def parse(args: list[str]) -> tuple[list[tuple[str, str | None, list[str]]], list[str], str | None]:
    """(options as (long name, value, as written), the other words, subcommand). ValueError for an option that
    isn't known: Tilth can't tell whether a word after it is its value, and could not keep it when the window reopens."""
    options, words, command, i = [], [], None, 0
    while i < len(args):
        a, n = args[i], 1
        if a == "--":                                   # only words from here
            return options, words + args[i + 1:], command
        if a == "-" or not a.startswith("-"):
            if not words and command is None and a in ("resume", "fork"):
                command = a
            else:
                words.append(a)
            i += 1
            continue
        name, eq, value = a.partition("=") if a.startswith("--") else (a[:2], a[2:], a[2:].removeprefix("="))
        name = SHORT.get(name, name)
        if name in TAKES_VALUE:
            if not eq:
                if i + 1 == len(args):
                    raise ValueError(f"{a} needs a value")
                value, n = args[i + 1], 2
                while name == "--image" and i + n < len(args) and not args[i + n].startswith("-"):     # takes every word up to the next option
                    n += 1
        elif name in ALONE and not eq:
            value = None
        else:
            raise ValueError(f"tilth run can't keep Codex's option {a} when the window is reopened")
        options.append((name, value, args[i:i + n]))
        i += n
    return options, words, command


def values(args: list[str], name: str) -> list[str | None]:
    """What this option was given, each time it was used."""
    return [v for n, v, _ in parse(args)[0] if n == name]


def resumed(args: list[str]) -> str | None:
    """The thread this launch names to go on with."""
    _, words, command = parse(args)
    return words[0] if command == "resume" and words and THREAD.fullmatch(words[0]) and not values(args, "--last") else None


def exposed(args: list[str]) -> str | None:
    """A folder Codex's sandbox lets the agent write in, that has Tilth's own in it or is part of it. There the
    agent could change what Tilth trusts: which thread is whose, and the off switch. RuntimeError if it can't be known."""
    import tomllib
    if unrestricted(args):
        return None
    try:
        conf = tomllib.loads((Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml").read_text())
    except (OSError, ValueError):
        conf = {}
    roots = [*(values(args, "--cd")[-1:] or [os.getcwd()]), *values(args, "--add-dir"), "/tmp", os.environ.get("TMPDIR") or "/tmp",
             *((conf.get("sandbox_workspace_write") or {}).get("writable_roots") or [])]
    state = line.base().resolve()
    for r in roots:
        there = Path(r).expanduser().resolve()
        if there in (state, *state.parents) or state in there.parents:
            return str(r)
    found = writable(args)
    return f"{found} (its sandbox settings allow it)" if found else None


# Run inside the sandbox, with the names of all Tilth's files and folders on stdin: try to write in each, and count them.
# In a folder that is a new file, and only that one is removed; a listed file is opened, never made or changed.
# Any error but a refusal stops it, so that the count is missing.
PROBE = """
import errno, os, sys
names = sys.stdin.buffer.read().split(b"\\0")[:-1]
for x in names:
    new = os.path.join(x, os.fsencode(sys.argv[1])) if os.path.isdir(x) else None
    try:
        os.close(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600) if new else os.open(x, os.O_WRONLY | os.O_NONBLOCK))
    except OSError as e:
        if e.errno not in (errno.EACCES, errno.EPERM, errno.EROFS, errno.ENOENT):       # the last: hidden from it, or gone
            raise
        continue
    os.write(1, b"OPEN " + x + b"\\n")
    if new:
        os.unlink(new)
os.write(1, b"DONE %d\\n" % len(names))
"""


def parts(folder: Path) -> list[str]:
    """The folder and everything in it. OSError if any of it can't be listed."""
    def failed(e):
        if not isinstance(e, FileNotFoundError):        # gone since: another session's temporary file
            raise e
    inside = [os.path.join(d, x) for d, dirs, files in os.walk(folder, onerror=failed) for x in dirs + files]
    return [str(folder), *(x for x in inside if os.path.isdir(x) or os.path.isfile(x))]


FULL = "danger-full-access"


def unrestricted(args: list[str]) -> bool:
    """Whether this launch says to run without a sandbox. Then the agent can write everywhere, and there is nothing to protect."""
    return values(args, "--sandbox")[-1:] == [FULL] or bool(values(args, "--dangerously-bypass-approvals-and-sandbox"))


def settings(args: list[str]) -> dict:
    """Codex's settings as it reads them itself for this folder, a project's own file included."""
    from tilth.appserver import AppServer
    srv = AppServer(argv=[shutil.which("codex") or "codex", "app-server", *(x for c in values(args, "--config") for x in ("-c", c))])
    try:
        return srv.call("config/read", {"cwd": os.path.abspath((values(args, "--cd") or ["."])[-1])})["config"]
    finally:
        srv.close()


def writable(args: list[str]) -> str | None:
    """Ask Codex's own sandbox, with these options, whether a command can write anywhere Tilth keeps its files.
    None too when it was told to run without a sandbox: it can write everywhere, and there is nothing to protect.
    No clear answer is not a no: RuntimeError."""
    import tomllib
    asked, profile = values(args, "--sandbox")[-1:], values(args, "--profile")[-1:]
    if unrestricted(args):
        return None
    full = False
    if not asked:                                       # `codex sandbox` does not read the mode from the settings
        try:
            conf = settings(args)
        except (OSError, ValueError, KeyError) as e:
            raise RuntimeError(str(e)) from None
        full = conf.get("sandbox_mode") == FULL
        if full and not profile and not conf.get("default_permissions"):
            return None
        for name in profile:                            # codex app-server takes no profile
            try:
                full |= tomllib.loads((Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / f"{name}.config.toml").read_text()).get("sandbox_mode") == FULL
            except (OSError, ValueError):
                pass                                    # then the sandbox won't start with it either
    given = [x for c in values(args, "--config") for x in ("-c", c)]
    given += [x for p in profile for x in ("-p", p)]
    given += [x for m in asked for x in ("-c", f'sandbox_mode="{m}"')]
    state = line.base().resolve()
    try:
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        names = parts(state)
        # With a permission profile, and with a mode, which hides it. A trusted project gets workspace-write.
        for mode in ([], ["-c", f'sandbox_mode="{FULL if full else "workspace-write"}"']):
            r = subprocess.run([shutil.which("codex") or "codex", "sandbox", *given, *mode, sys.executable, "-I", "-c", PROBE,
                                f".tilth-{os.urandom(8).hex()}"],
                               cwd=(values(args, "--cd") or [None])[-1],      # `codex sandbox` takes no -C of its own
                               input="".join(n + "\0" for n in names), capture_output=True, text=True,
                               errors="surrogateescape", timeout=60)
            said = r.stdout.splitlines()
            if found := next((x[5:] for x in said if x.startswith("OPEN ")), None):
                return found
            if r.returncode or f"DONE {len(names)}" not in said:
                raise RuntimeError(((r.stderr or r.stdout).strip().splitlines() or ["it said nothing"])[-1][:200])
    except subprocess.TimeoutExpired:
        raise RuntimeError("it took more than a minute") from None
    except OSError as e:
        raise RuntimeError(str(e)) from None
    return None


def take_line(args: list[str]) -> Path:
    """The line this Codex works on, in the environment before anything reads it: the resumed
    thread's, or a new one. A thread picked inside Codex can't be known here."""
    thread = resumed(args)
    folder = line.of(thread) if thread else line.new()
    if thread:
        line.claim(folder, thread)
    os.environ[line.ENV] = folder.name
    return folder


_lease = None                                           # held for as long as this process lives


def lease(folder: Path) -> bool:
    """One `tilth run` at a time on a line: two would answer each other's requests."""
    global _lease
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    _lease = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(_lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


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


def try_again(thread: str) -> None:
    """A session that is started again may cross again, whatever stopped it the last time."""
    if failed(thread):
        _failed_file().write_text("".join(t + "\n" for t in _failed_file().read_text().split() if t != thread))


MIN_GAP = 600                                       # seconds
OPENS = 30                                          # a Codex that fails within this many seconds may not have opened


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


def elsewhere(lr, pid: int, thread: str) -> str | None:
    """Why this Codex can't be closed for this session's sake: another one in it may be on the screen, or at work.
    Which one is on the screen can't be seen, so any other that isn't a subagent counts."""
    why = None if lr.rollout_of(thread) else "its session file can't be found, so it can't be told what Codex is doing"
    for t in threads_of(pid) - {thread}:
        found = lr.rollout_of(t)                        # none yet in its first turn
        try:
            with found[0].open() as f:
                agent = json.loads(f.readline())["payload"].get("thread_source") == "subagent"
        except (TypeError, OSError, ValueError, KeyError, AttributeError):
            agent = False
        if not agent:
            return (f"another session is open in this Codex, and Tilth doesn't close that. To cross, close Codex and "
                    f"run `tilth run resume {thread}`")
        if lr.turn_open(found[0]):
            why = why or lr.BUSY
    return why


def first_turns(thread: str) -> tuple[bool | None, str | None]:
    """(whether a turn has started in this thread, the API's refusal if every turn was refused).
    None: its session file is missing or can't be read, which proves nothing. A refused window is
    recorded as a finished turn with an error: the API's own message, an invalid_request_error."""
    from tilth.loam import rotate as lr
    try:
        lines = next((lr.CODEX_HOME / "sessions").rglob(f"*{thread}.jsonl")).read_text(errors="replace").splitlines()
    except (OSError, StopIteration):
        return None, None
    started, worked, refused = False, False, None
    for line in lines:
        if '"task_' not in line:
            continue
        try:
            p = json.loads(line).get("payload") or {}
        except ValueError:
            continue
        if p.get("type") == "task_started":
            started = True
        elif p.get("type") == "task_complete":
            said = str((p.get("error") or {}).get("message") or "")
            refused = said if "invalid_request_error" in said else refused
            worked = worked or not p.get("error")
    return started, None if worked else refused


def is_codex(pid: int) -> bool:
    try:
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    return any(os.path.basename(a) in (b"codex", b"codex.js") for a in cmd[:2])


def idle() -> float:
    """Seconds since a key was pressed in this terminal. If that can't be known, someone may be typing."""
    if not sys.stdin.isatty():
        return float("inf")
    try:
        return time.time() - os.stat(os.ttyname(sys.stdin.fileno())).st_atime
    except OSError:
        return 0.0


def reset_terminal(saved, flush=True) -> None:
    """A Codex closed from outside can leave raw mode, a scroll region, mouse reporting or an
    unread terminal reply behind. Put all of it back, or the next Codex draws over a
    half-configured screen. What is on the screen stays: it can have an unsent message in it.
    flush: throw away what was typed or replied since, when Codex was closed in the middle of something."""
    if saved is not None:
        try:
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, saved)
        except termios.error:
            pass
    if sys.stdout.isatty():
        sys.stdout.write("\x1b[0m\x1b[?25h\x1b[?2004l\x1b[?1000l\x1b[?1002l\x1b[?1006l\x1b[<u"
                         "\x1b[r\x1b[?1049l\x1b[r\x1b[999;1H\r\n")
        sys.stdout.flush()
    if flush and sys.stdin.isatty():
        time.sleep(0.3)
        termios.tcflush(sys.stdin, termios.TCIFLUSH)


class Keeper:
    def __init__(self, codex: str = "codex"):
        self.codex, self.child, self.swap_to, self.words = codex, None, None, CARRY_ON
        self.came_from = None                           # the old thread, while a crossing's new one is being opened
        self.seen: set = set()
        self.folder: Path | None = None                 # this line's, once main() has taken one
        self.thread: str | None = None                  # the one thread this Codex was started on, or crossed to
        self.stop = threading.Event()
        self.interrupted: set = set()                   # full windows that could not cross because someone was there
        self.closing = False                            # Codex was closed for a crossing that isn't over: wait for it

    def watch(self) -> None:
        from tilth.loam import rotate as lr
        while not self.stop.wait(1):
            child = self.child
            if not child or child.poll() is not None or self.swap_to:
                continue
            for thread in self.threads(child):          # only this Codex's: another window's request is not ours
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

    def threads(self, child) -> list[str]:
        """The thread this Codex was started on or crossed to. For a new line that is its first, which Codex
        itself named to Tilth. Not the newest: that can be another Codex's, or one that was undone."""
        if not self.folder:
            return sorted(threads_of(child.pid))
        self.thread = self.thread or next(iter(line.threads(self.folder)), None)
        return [self.thread] if self.thread else []

    def grants(self) -> list[Path]:
        """What the agent's sandbox lets it write besides the project: its notes and its requests, and nothing Tilth trusts."""
        from tilth.loam import rotate as lr
        for d in (lr.NOTES_DIR, lr.REQUESTS):
            d.mkdir(parents=True, exist_ok=True, mode=0o700)
        return [lr.NOTES_DIR, lr.REQUESTS]

    def cross(self, lr, child, req: dict) -> None:
        log(f"request {req['id']} for {req['thread']}: crossing when the turn ends")
        was = current(lr)
        try:
            self.crossed(lr, child, req, self.approve(lr, child, req), was)
        finally:
            if self.closing and not self.swap_to:       # whatever went wrong, a closed window is opened again
                self.words, self.swap_to = STAYED, req["thread"]
            self.closing = False

    def approve(self, lr, child, req: dict) -> str:
        """Run the crossing and return what it said. When its new window is ready it asks for this one to be
        closed, and switches only if nothing was said in it since."""
        p = subprocess.Popen([sys.executable, "-P", "-m", "tilth", "loam", "approve", "tilth-run", "--brakes", "--ask-close",
                              "--request", f"{req['thread']}/{req['id']}"],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
                             start_new_session=True)    # a Ctrl-C while Codex is closed must not stop it half way
        timer, said = threading.Timer(1800, p.kill), []
        timer.daemon = True
        timer.start()
        try:
            for out in p.stdout:
                if out.strip() == READY:
                    print(self.clear(lr, child, req["thread"]) or "closed", file=p.stdin, flush=True)
                else:
                    said.append(out)
            p.wait()
        finally:
            timer.cancel()
            p.kill()
            p.stdout.close()
            with contextlib.suppress(OSError):
                p.stdin.close()
        return "".join(said).strip()

    def clear(self, lr, child, thread: str) -> str | None:
        """Close Codex when nobody has typed for a while. None, or why it stays open."""
        found, until = lr.rollout_of(thread), time.monotonic() + 600
        while True:
            if child.poll() is not None:
                return "Codex was closed"
            if why := elsewhere(lr, child.pid, thread):
                return why
            if lr.turn_open(found[0]) or time.monotonic() > until:
                return lr.BUSY
            if idle() >= QUIET:
                break
            time.sleep(1)
        self.closing = True
        return None if self.close(child) else "Codex did not close by itself, so the last of this window may be missing"

    def crossed(self, lr, child, req: dict, out: str, was: str) -> None:
        log(f"{req['id']}: {out}")
        if re.search(r"^Not yet:", out, re.M):          # a long tool call: ask again
            self.seen.discard((req["thread"], req.get("id"), req.get("t")))
            return
        done = re.search(r"^Rotated\. Your line is now thread (\S+)", out, re.M)
        new = done[1] if done else None                 # this crossing's own answer, never a shared file
        if not new and self.closing and current(lr) not in ("", was):
            new = current(lr)                           # it switched, and stopped before it could say so
        if not new or not THREAD.fullmatch(new):
            self.give_up(child, req, out.splitlines()[-1] if out else "no answer")
            return
        self.words = CARRY_ON_CUT if req.get("past_trigger") else CARRY_ON
        self.came_from = req["thread"]
        self.swap_to = new
        self.close(child)

    def give_up(self, child, req: dict, why: str) -> None:
        """The crossing didn't happen and nothing moved. Reopen the same thread and tell the
        agent to carry on: a Codex whose turn was stopped does not read its message queue."""
        from tilth.loam import rotate as lr
        th, cut = req.get("thread") or "", req.get("past_trigger")
        if lr.BUSY in why:                              # no failure: the message runs, and the agent can ask again
            if cut and th in self.interrupted and not failed(th):        # but a full window only once: then Codex compacts it
                with _failed_file().open("a") as f:
                    f.write(th + "\n")
            if cut:
                self.interrupted.add(th)
            if self.closing:
                self.words, self.swap_to = STAYED, th
            return
        if "queued for this thread" in why and not cut:  # a message got there first; it runs, and the agent can ask again
            return
        declined = any(w in why for w in ("Not fired: a crossing would", "Not fired: this window was", "changed after you asked"))
        if not failed(th) and (cut or not declined):    # a full window must not be declined twice: Codex compacts it
            with _failed_file().open("a") as f:
                f.write(th + "\n")
        rollout = next((lr.CODEX_HOME / "sessions").rglob(f"*{th}.jsonl"), None) if th else None
        if rollout and lr.turn_open(rollout):
            log(f"{th} is already working again")
            return
        if not self.closing and child.poll() is None and (busy := elsewhere(lr, child.pid, th)):
            log(f"{th}: Codex stays open: {busy}")
            return
        self.words = (f"Tilth could not cross this window ({why[:300]}). Nothing moved, and Codex may compact "
                      "this thread from now on. Carry on where you were.")
        self.swap_to = th
        self.close(child)

    def go_back(self, old: str, new: str, rc: int) -> bool:
        """Codex could not open the new window, and nothing ran in it. Make the old one current again,
        leave it to Codex to compact (or it would cross again at once), and reopen there. If the old
        one can't be made current, nothing is reopened."""
        from tilth.loam import rotate as lr
        log(f"{new} did not open (exit {rc}): going back to {old}")
        try:
            done, said = lr.undo(expect=(old, new))     # never another window's crossing
        except Exception as e:
            done, said = False, repr(e)
        log(said)
        if not done:
            return False
        if not failed(old):
            with _failed_file().open("a") as f:
                f.write(old + "\n")
        self.words = (f"Tilth built a new window, but Codex could not open it (exit {rc}), so you are back in the old one, "
                      "as it was. Codex may compact it from now on. If your last turn was stopped, first check what it "
                      "had finished, then carry on.")
        self.swap_to = old
        return True

    def close(self, child) -> bool:
        """Close Codex, and the Codex under its launcher, but never what it started. True if it all ended by itself."""
        kids, clean = [k for k in descendants(child.pid) if is_codex(k)], True
        child.terminate()
        try:
            child.wait(PATIENCE)
        except subprocess.TimeoutExpired:
            clean = False
            child.kill()
            child.wait()
        for k in kids:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                until = time.monotonic() + PATIENCE / 2
                while is_codex(k) and time.monotonic() < until:
                    time.sleep(0.05)
                if not is_codex(k):
                    break
                clean = clean and sig == signal.SIGTERM
                with contextlib.suppress(OSError):
                    os.kill(k, sig)
        return clean

    def run(self, args: list[str]) -> int:
        saved = None
        if sys.stdin.isatty():
            saved = termios.tcgetattr(sys.stdin)
        signal.signal(signal.SIGINT, lambda *_: None)   # Ctrl-C belongs to Codex, which starts with the default again
        for s in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(s, lambda *_: self.child and self.child.terminate())
        env = {**os.environ, ENV: str(os.getpid())}
        threading.Thread(target=self.watch, daemon=True).start()
        # Inline, so that what was on the screen, an unsent message too, is still there after a crossing.
        flags = [*FLAGS, *([] if values(args, "--no-alt-screen") else ["--no-alt-screen"]), *(x for d in self.grants() for x in ("--add-dir", str(d)))]
        cmd = [self.codex, *flags, *args]
        opening = None                                  # (old, new) while a crossing's new window is being opened
        while True:
            began = time.monotonic()
            self.child = subprocess.Popen(cmd, env=env)
            rc = self.child.wait()
            calm = self.closing                         # closed when nobody was typing
            while self.closing:
                time.sleep(0.05)
            if opening and not self.swap_to:
                old, new = opening
                started, refused = first_turns(new)
                crashed = rc > 0 and rc not in (130, 143) and time.monotonic() - began < OPENS      # 130, 143: closed by hand
                if not (crashed and started is False and self.go_back(old, new, rc)):
                    why = (f"The new window was refused: {refused[:300]}" if refused else
                           f"Codex stopped while it opened the new window (exit {rc})." if crashed and not started else None)
                    if why:                             # yours to decide
                        print(f"\n{why}\nYour old window is as it was. To open it: codex resume {old}", file=sys.stderr)
            opening = None
            if not self.swap_to:
                self.stop.set()
                last = self.threads(self.child) if self.folder else []
                if last:
                    print(f"To go on with this session under Tilth: tilth run resume {last[0]}", flush=True)
                return rc
            new, self.swap_to = self.swap_to, None
            self.thread = new                           # a switch that was made, or the old one after it was undone
            if self.came_from and self.came_from != new:
                opening = (self.came_from, new)
            self.came_from = None
            reset_terminal(saved, flush=not calm)
            if calm:
                print("Tilth moved this session to a new window. Anything you had typed and not sent is above."
                      if opening else "Tilth left this session in its window.", flush=True)
            if opening and waiting(opening[0]):
                print(f"A message queued for the old window is still there. To read it: codex resume {opening[0]}", flush=True)
            log(f"reopening on {new}")
            cmd = [self.codex, "resume", *flags, *kept(args), new, self.words]


def placed(args: list[str]) -> list[str]:
    """With the folder said outright. Left to itself, Codex may resume a session in the folder it was in before:
    not the one that was checked, nor the one a crossing would reopen in."""
    return args if values(args, "--cd") else ["-C", os.getcwd(), *args]


def kept(args: list[str]) -> list[str]:
    """The options to reopen with. A first prompt, a subcommand or an image belongs to the first launch only."""
    return [x for name, _, written in parse(args)[0] if name not in FIRST_ONLY for x in written]


def main(args: list[str]) -> int:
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
    if line.shared():
        print("This install has one shared set of notes ([house] in tilth.toml), and `tilth run` gives each session its own. "
              "Start `codex` instead.", file=sys.stderr)
        return 1
    try:
        args = placed(args)
    except ValueError as e:
        print(f"{e}. `codex` takes it, without Tilth.", file=sys.stderr)
        return 2
    if parse(args)[2] and not resumed(args):            # resume --last, the picker, a name, fork
        print("Tilth has to know which session it is before Codex starts, so name it: tilth run resume <session id>\n"
              "In Codex, /status shows the id.", file=sys.stderr)
        return 2
    try:
        open_to = exposed(args)
    except RuntimeError as e:
        print(f"Tilth can't tell whether the agent could change Tilth's own files, because Codex's sandbox gave no answer:\n  {e}\n"
              "`tilth doctor` checks the sandbox. Until it works, `codex` runs without Tilth.", file=sys.stderr)
        return 1
    if open_to:
        print(f"The agent can write in {open_to}, and Tilth keeps its own files inside it ({tc.show(line.base())}).\n"
              "Start in a project folder that does not contain them, or set paths.state in tilth.toml to another place.\n"
              "If you mean the agent to run without a sandbox, say so here: tilth run -s danger-full-access", file=sys.stderr)
        return 1
    keeper = Keeper(codex)
    keeper.folder = take_line(args)                     # before rotate is imported: its paths come from it
    keeper.thread = resumed(args)
    if not lease(keeper.folder):
        print("Another `tilth run` is already working on this session.", file=sys.stderr)
        return 1
    _state().mkdir(parents=True, exist_ok=True)
    if keeper.thread:
        try_again(keeper.thread)
    return keeper.run(args)
