"""tilth update: update Codex, and show that Tilth still works with it.

  tilth update             update Codex to its latest release
  tilth update 0.173.0     to this one
  tilth update --check     change nothing; only run the checks
  --offline                leave out the check that asks a model

Every step is a line in your terminal. Codex has to be closed while it is replaced, so the
command waits for open windows. The checks run before and after. If one that passed before
fails afterwards, the old version is put back. Ctrl-C puts it back too, and if the terminal
itself goes away, the next `tilth update` finishes what this one began.

The checks use a small test window, which is deleted again. One of them asks a small model
(gpt-6-luna, on your own Codex login) for one word, because only a real turn shows that Codex
accepts a window Tilth has built. It runs without your settings, hooks, plugins, MCP servers
and tools. If it can't be asked (no login, no quota, no network), that is said, and changes nothing.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from tilth import codex_host as H

MODEL = "gpt-6-luna"
MARKS = {True: "ok ", False: "NO ", None: "?? "}         # None: it could not be found out


def step(name: str, work):
    """Run work() -> (True, False or None, what it found), and show it: running, with the seconds
    counting, then done. Returns the answer and what was found."""
    tty, began, over = sys.stdout.isatty(), time.monotonic(), threading.Event()

    def tick():
        while not over.wait(1):
            print(f"\r\x1b[K  ...  {name}  {time.monotonic() - began:.0f} s", end="", flush=True)
    print(f"  ...  {name}", end="" if tty else "\n", flush=True)
    t = threading.Thread(target=tick, daemon=True)
    if tty:
        t.start()
    try:
        ok, found = work()
    except Exception as e:
        ok, found = False, str(e)[:200] or type(e).__name__
    finally:
        over.set()
        if tty:
            t.join()
            print("\r\x1b[K", end="")
    print(f"  {MARKS[ok]}  {name}" + (f": {found}" if found else "") + f"  ({time.monotonic() - began:.0f} s)", flush=True)
    return ok, found


# ---------------------------------------------------------------- the checks

def starts():
    v, how = H.version_by_running("codex")
    return bool(v), v or how


def sandbox():
    """Codex's sandbox starts, lets a command write in its folder, and refuses it outside."""
    with tempfile.TemporaryDirectory(prefix="tilth-check-") as d, \
            tempfile.TemporaryDirectory(prefix=".tilth-check-", dir=Path.home()) as outside:    # ours, and nobody else's
        r = subprocess.run(["codex", "sandbox", "-c", 'sandbox_mode="workspace-write"',
                            "-c", "sandbox_workspace_write.writable_roots=[]",
                            "sh", "-c", 'echo in > in.txt; if echo out > "$0/out.txt"; then echo WROTE; else echo REFUSED; fi', outside],
                           cwd=d, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        if not (Path(d) / "in.txt").exists():
            return False, "it did not start: " + ((r.stderr or r.stdout).strip().splitlines() or ["no output"])[-1][:200]
        if "REFUSED" not in r.stdout or (Path(outside) / "out.txt").exists():
            return False, "a command could write outside its folder"
        return True, ""


def imports():
    """Every part of Tilth loads, here in this process: however this Tilth was started, a new one might not be."""
    import importlib
    from tilth.cli import selfcheck_modules
    for m in selfcheck_modules():
        importlib.import_module(m)
    return True, ""


OFF = [x for f in ("hooks", "plugins", "apps") for x in ("--disable", f)]


def mcp_off() -> list[str]:
    """The user's MCP servers, each switched off by name: an empty table does not clear them."""
    import tomllib
    from tilth.loam import rotate as lr
    try:
        names = tomllib.loads((lr.CODEX_HOME / "config.toml").read_text()).get("mcp_servers", {})
    except FileNotFoundError:
        names = {}
    return [x for n in names for x in ("-c", f"mcp_servers.{n}.enabled=false")]      # the names are plain: Codex accepts no others


class TestWindow:
    """A small window built the way a crossing builds one, without the user's settings, and deleted afterwards."""

    def __init__(self):
        self.id = self.path = None
        self.word = secrets.token_hex(4)
        self.cwd = tempfile.mkdtemp(prefix="tilth-check-")

    def build(self):
        from tilth.loam import crossing, rotate as lr
        nonce = os.urandom(6).hex()
        items = [lr.dev(f"=== loam === nonce {nonce} · A test window, made by `tilth update`."),
                 {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"The word is {self.word}."}]},
                 {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Noted."}]}]
        srv = lr.AppServer(argv=["codex", "app-server", *OFF, *mcp_off()])
        try:
            t = srv.call("thread/start", {"cwd": self.cwd})["thread"]
            self.id = t["id"]
            srv.call("thread/inject_items", {"threadId": self.id, "items": items}, timeout=60)
        finally:
            srv.close()
        self.path = Path(t["path"]) if t.get("path") else next(lr.CODEX_HOME.glob(f"sessions/**/rollout-*{self.id}.jsonl"))
        why = crossing.read_back(self.path, items, nonce)
        return why is None, why or ""

    def turn(self):
        """One real turn: the model must give back the word, and Tilth must be able to read the turn."""
        from tilth.loam import rotate as lr
        if not self.path:
            return None, "there is no test window to ask in"
        last = Path(self.cwd) / "last.txt"
        try:
            r = subprocess.run(["codex", "exec", "resume", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules", *OFF,
                                "--disable", "shell_tool", "--disable", "unified_exec", "-c", 'approval_policy="never"',
                                "-c", 'web_search="disabled"', "-c", 'sandbox_mode="read-only"', "-c", 'model_reasoning_effort="low"',
                                "-m", MODEL, "-o", str(last), self.id, "What is the word? Reply with just that word."],
                               cwd=self.cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired:
            return None, "no answer in three minutes"
        error = None
        for line in self.path.read_text().splitlines():
            p = json.loads(line).get("payload") or {}
            if p.get("type") == "task_complete" and p.get("error"):
                error = str(p["error"].get("message"))
        if error:
            # The API refusing the window itself is Tilth's business. A quota, a login or a busy server is not.
            return (False if "invalid_request_error" in error else None), error[:240]
        if r.returncode:                                # 2: this Codex does not know one of the options
            return (False if r.returncode == 2 else None), (r.stderr.strip().splitlines() or [f"exit {r.returncode}"])[-1][:240]
        said = last.read_text().strip() if last.exists() else ""
        if said != self.word:
            return False, f"it answered {said[:60]!r}, not the word in the window"
        turns = lr.Window(self.path).turns
        if not turns or not turns[-1]["done"]:
            return False, "the turn ran, but Tilth can't read it in Codex's session file"
        return True, ""

    def delete(self):
        shutil.rmtree(self.cwd, ignore_errors=True)
        if self.id:
            subprocess.run(["codex", "delete", "--force", self.id], stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
            if self.path and self.path.exists():
                return False, f"still on disk: {self.path}"
        return True, ""


def checks(offline: bool = False) -> tuple[set[str], dict[str, str]]:
    """Run them all. Returns the names of those that failed, and those that could not be found out, with why."""
    w, failed, unknown = TestWindow(), set(), {}
    todo = [("Codex starts", starts), ("its sandbox holds", sandbox), ("Tilth itself loads", imports),
            ("a new window reads back as built", w.build)]
    if not offline:
        todo.append((f"{MODEL} answers in it", w.turn))
    try:
        for name, work in todo:
            ok, found = step(name, work)
            if ok is False:
                failed.add(name)
            elif ok is None:
                unknown[name] = found
    finally:
        step("the test window is deleted", w.delete)    # untidy if it fails, not a reason to go back
    return failed, unknown


# ---------------------------------------------------------------- the update

def in_use(root: str) -> list[dict]:
    """Every Codex that runs from this install, whoever started it."""
    return [p for p in H.processes() if os.path.realpath(p["path"]).startswith(root + "/")]


def closed(root: str):
    while in_use(root):
        time.sleep(1)
    return True, ""


def npm_line(inst: dict, version: str) -> list[str]:
    """The install's own npm and its own folder (<prefix>/lib/node_modules/@openai/codex), not npm's default."""
    return [inst["npm"], "install", "-g", "--prefix", prefix_of(inst), f"{H.PACKAGE}@{version}"]


def put(inst: dict, version: str):
    env = {**os.environ, "PATH": os.path.dirname(inst["npm"]) + os.pathsep + os.environ.get("PATH", "")}
    r = subprocess.run(npm_line(inst, version), env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=1200)
    got, how = H.version_by_running(inst["path"])       # what runs, not what the package says
    if r.returncode or got != version:
        said = [l for l in r.stderr.splitlines() if l.startswith("npm error") and "log of this run" not in l and " code " not in l]
        return False, (said or [f"npm exit {r.returncode}, and Codex is {got or how}"])[0].removeprefix("npm error").strip()[:240]
    return True, ""


def _journal() -> Path:
    from tilth import line
    return line.base() / "codex-update.json"


def prefix_of(inst: dict) -> str:
    return str(Path(inst["root"]).parents[3])


def go_back(inst: dict, old: str) -> bool:
    """Put the old version back into this install. Ctrl-C can end the wait for open windows, not the rest."""
    ok = H.version_by_running(inst["path"])[0] == old
    try:
        if not ok and in_use(inst["root"]):             # npm must not replace a Codex that runs
            step("waiting for you to close Codex (/exit)", lambda: closed(inst["root"]))
        had = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            ok = ok or step(f"putting Codex {old} back", lambda: put(inst, old))[0]
        finally:
            signal.signal(signal.SIGINT, had)
    except KeyboardInterrupt:
        print()
    if ok:
        _journal().unlink(missing_ok=True)
        print(f"You are back on Codex {old} and can open it again.")
    else:
        print(f"Codex {old} is not back yet. Close Codex, and run `tilth update` again, or:\n  " + " ".join(npm_line(inst, old)))
    return bool(ok)


@contextlib.contextmanager
def alone(folder):
    """One update or recovery at a time, by a lock on the folder itself."""
    Path(folder).mkdir(parents=True, exist_ok=True)
    fd = os.open(folder, os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("another `tilth update` is running")
        yield
    finally:
        os.close(fd)


def settle(inst: dict, old: str, new: str, before: set[str], offline: bool) -> int:
    """The new version is installed: check it, and keep it or go back."""
    print(f"\nAfter, on {new}:")
    failed, unknown = checks(offline)
    print()
    if failed - before:
        print(f"With Codex {new}, this stopped working: " + "; ".join(sorted(failed - before)) + ".")
        go_back(inst, old)
        return 1
    _journal().unlink(missing_ok=True)
    print(f"Codex is now {new}. You can open it again.")
    if failed:
        print(f"This failed on {old} too, so the update is not the cause: " + "; ".join(sorted(failed)) + ".")
    for name, why in unknown.items():
        print(f"Not found out: {name} ({why}). `tilth update --check` tries again.")
    if not failed and not unknown:
        print("Every check passed.")
    return 1 if failed else 0


def main(args: list[str]) -> int:
    if any(a in ("-h", "--help") for a in args):
        print(__doc__.strip())
        return 0
    offline = "--offline" in args
    want = [a for a in args if a not in ("--check", "--offline")]
    if len(want) > 1 or any(not H.is_stable(a) for a in want):
        print("usage: tilth update [--check] [--offline] [version]", file=sys.stderr)
        return 2
    if "--check" in args:
        v = H.install().get("version")
        if not v:
            print("There is no `codex` on PATH.", file=sys.stderr)
            return 1
        print(f"Checking Codex {v} with Tilth. Nothing is changed.")
        failed, unknown = checks(offline)
        print("\nA check failed. Tilth may not work with this Codex." if failed else
              "\nNothing failed, but not everything could be found out." if unknown else "\nEvery check passed.")
        return 1 if failed else 0
    try:
        with alone(_journal().parent):                  # nothing below is read before this: another update may be finishing
            return locked_main(want[0] if want else None, offline)
    except RuntimeError as e:
        print(f"{str(e)[0].upper()}{str(e)[1:]}.", file=sys.stderr)
        return 1


def locked_main(new: str | None, offline: bool) -> int:
    try:
        left = json.loads(_journal().read_text())       # an update whose terminal went away
    except (OSError, ValueError):
        left = None
    inst = H.install()
    if left:
        if inst["path"] and inst["root"] != left["inst"]["root"]:
            print(f"An update of the Codex in {prefix_of(left['inst'])} did not finish, and this `codex` is another one. Put that one "
                  f"first on PATH and run this again, or:\n  " + " ".join(npm_line(left["inst"], left["old"])), file=sys.stderr)
            return 1
        inst = left["inst"]                             # it stopped halfway through npm: there may be no codex now
    if not inst["path"]:
        print("There is no `codex` on PATH.", file=sys.stderr)
        return 1
    if inst["channel"] != "npm" or not inst["npm"]:
        print(f"This Codex was not installed with npm ({inst['channel']}). Update it with `codex update`, then run "
              "`tilth update --check`.", file=sys.stderr)
        return 1
    if not os.access(Path(inst["root"]).parents[1], os.W_OK):      # node_modules: npm may have taken the package itself away
        print(f"Codex belongs to {H._user(inst['owner'])}, who has to run this.", file=sys.stderr)
        return 1
    with alone(prefix_of(inst)):                        # another Tilth's update, of the same Codex
        old = left["old"] if left else H.install()["version"]
        return update(inst, old, left, new, offline)


def update(inst: dict, old: str, left: dict | None, new: str | None, offline: bool) -> int:
    try:
        if left:
            running = H.version_by_running(inst["path"])[0]
            if running == left["new"]:
                print(f"The last update stopped before Codex {left['new']} was checked. Checking it now.")
                return settle(inst, left["old"], left["new"], set(left["before"]), offline)
            if running is None:                         # npm was stopped halfway: there is nothing here that runs
                print("The last update stopped halfway.")
                return 0 if go_back(inst, left["old"]) else 1
            if running != left["old"]:                  # somebody has changed it since: theirs, and it works
                print(f"An update from {left['old']} to {left['new']} did not finish, but this Codex is now {running}, so it was changed "
                      f"since. It is left as it is. If that is right, forget the old update and run this again:\n  rm {_journal()}")
                return 1
            _journal().unlink(missing_ok=True)
            left = None
        if not new:
            got = H.lookup(inst, 30)
            if not got["ok"]:
                print(f"Can't ask npm for the latest Codex: {got['error']}", file=sys.stderr)
                return 1
            new = got["latest"]
        if new == old:
            print(f"Codex is already {old}. `tilth update --check` checks that Tilth works with it.")
            return 0
        print(f"Codex {old} → {new}\n\nBefore, on {old}:")
        before, _ = checks(offline)                     # a check that fails now is not the new version's fault
        print()
        n = len(in_use(inst["root"]))
        if n:
            step(f"waiting for you to close {n} open Codex window{'s' if n > 1 else ''} (/exit)", lambda: closed(inst["root"]))
        _journal().parent.mkdir(parents=True, exist_ok=True)
        _journal().write_text(json.dumps({"old": old, "new": new, "before": sorted(before), "inst": inst}))
        left = {"old": old}
        ok, _ = step(f"installing Codex {new}", lambda: put(inst, new))
        if not ok:
            print(f"\nCodex {new} could not be installed.")
            go_back(inst, old)
            return 1
        return settle(inst, old, new, before, offline)
    except KeyboardInterrupt:
        print("\nStopped." if left else "\nStopped. Nothing was changed.")
        if left:
            go_back(inst, left["old"])
        return 130
