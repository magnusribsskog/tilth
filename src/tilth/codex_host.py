"""Checks of the Codex this install runs on, for `tilth doctor` and the notice at session start.

  version     Is the installed Codex the latest stable release? Doctor asks npm, and keeps
              the answer. Without a good answer from the last 36 hours this is UNKNOWN.
  tested      Has Tilth been tested with this version? SUPPORT lists the versions. Another
              one is UNVERIFIED, which is a notice and stops nothing.
  the rest    Codex's background server (its "daemon"), the folders its sandbox needs, and
              whether Tilth and the agent use the same user and Codex home.

Inside Codex's own sandbox, the Codex processes outside can't be seen. The code calls that
"fenced", and what can't be seen is UNKNOWN: neither a problem nor a pass.

The session-start hook imports this module, so it must load fast.
"""

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from tilth import config as tc

# ---------------------------------------------------------------- the versions Tilth is tested with
#
# Per operation, the Codex versions it has been tested with. `enforced`: whether Tilth refuses
# other versions (BLOCKED) or only says so (UNVERIFIED). Crossings are not enforced, because
# every crossing reads the new window back and checks it, whatever the version.
SUPPORT = {
    "crossing": {
        "versions": ("0.169.0", "0.170.0", "0.173.0", "0.174.0"),
        "enforced": False,
        "what": "crossings",
    },
}
# The operations doctor reports on.
LIVE_OPERATIONS = ("crossing",)

STALE_AFTER = 36 * 3600          # a successful lookup older than this is UNKNOWN
REFRESH_AFTER = 12 * 3600        # doctor looks again (own cache only) once the last success is this old
FUTURE_SKEW = 300                # a timestamp more than this ahead of the clock is malformed
FEED_MAX = 256 * 1024            # bytes read from a cache or feed, at most
MASKS = (".aws", ".azure", ".ssh")   # what Codex's sandbox hides in every folder the agent can write to
PROC = Path("/proc")
CACHE_NAME = "codex-release.json"
PACKAGE = "@openai/codex"
HELPERS = ("codex-linux-sandbox", "codex-execve-wrapper", "codex-code-mode-host", "apply_patch", "applypatch")
STABLE = re.compile(r"\d+\.\d+\.\d+")
VERSION = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?")
RELEASE_DIR = re.compile(r"^(\d+\.\d+\.\d+(?:-(?:alpha|beta|rc)[0-9.]*)?)-[a-z0-9_]+-")
VERSION_IN = re.compile(r"\b(\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?)\b")


def _proc() -> Path:
    return PROC                                         # read at call time: tests point it at a fake


# ---------------------------------------------------------------- versions

def vkey(v: str) -> tuple:
    """Sort key: a prerelease sorts below its release, above the one before."""
    core, _, pre = v.partition("-")
    return tuple(int(x) for x in core.split(".")) + ((0,) if pre else (1,))


def is_stable(v) -> bool:
    return isinstance(v, str) and bool(STABLE.fullmatch(v))


def is_version(v) -> bool:
    return isinstance(v, str) and bool(VERSION.fullmatch(v))


def verified(operation: str, v: str | None) -> bool:
    return v in SUPPORT[operation]["versions"]


def label(operation: str) -> str:
    """What an unverified version is called for this operation: BLOCKED where
    its boundary refuses it, UNVERIFIED where nothing does."""
    return "BLOCKED" if SUPPORT[operation]["enforced"] else "UNVERIFIED"


def verdict(operation: str, v: str | None) -> tuple[bool, str]:
    """(ok, why): whether Tilth has been tested with this Codex version for this operation."""
    op = SUPPORT[operation]                              # an unknown operation is a KeyError, never a pass
    if v in op["versions"]:
        return True, f"Tilth has been tested with Codex {v}"
    have = f"(tested: {', '.join(op['versions']) or 'none'})"
    if not v:
        return False, f"the Codex version is unknown {have}"
    return False, f"Tilth has not been tested with Codex {v} {have}"


def package_version(path: str) -> dict:
    """The version an on-disk Codex binary or script belongs to, read from its
    package files, never by running it: {version, file, mtime}, version None
    when nothing says. A daemon release folder names its version too."""
    try:
        real = Path(os.path.realpath(path))
    except (OSError, ValueError):
        return {"version": None, "file": None, "mtime": None}
    for d in list(real.parents)[:6]:
        for name in ("codex-package.json", "package.json"):
            f = d / name
            try:
                doc = json.loads(f.read_text())
                st = f.stat()
            except (OSError, ValueError):
                continue
            if not isinstance(doc, dict) or (name == "package.json" and doc.get("name") != PACKAGE):
                continue
            v = doc.get("version")
            if is_version(v):
                return {"version": v, "file": str(f), "mtime": st.st_mtime}
        m = RELEASE_DIR.match(d.name)
        if m:
            return {"version": m.group(1), "file": str(d), "mtime": _mtime(d)}
    return {"version": None, "file": None, "mtime": None}


def _mtime(p) -> float | None:
    try:
        return os.stat(p).st_mtime
    except OSError:
        return None


def install(which=shutil.which) -> dict:
    """The `codex` a new launch on this PATH gets: its path, version (from the
    package files), install channel, the npm that manages it, and its owner."""
    p = which("codex")
    if not p:
        return {"path": None, "version": None, "channel": None}
    real = os.path.realpath(p)
    out = {"path": p, "real": real, **package_version(real), "channel": "unknown", "npm": None, "root": None}
    i = real.find("/node_modules/" + PACKAGE + "/")
    if i >= 0:
        out["channel"] = "npm"
        out["root"] = real[:i + len("/node_modules/" + PACKAGE)]
        lib = Path(real[:i])                                   # <prefix>/lib (or a local node_modules' parent)
        npm = lib.parent / "bin" / "npm" if lib.name == "lib" else None
        out["npm"] = str(npm) if npm and os.path.isfile(npm) else which("npm")
    elif "/Cellar/" in real:
        out["channel"] = "brew"
    elif "/packages/standalone/" in real:
        out["channel"] = "standalone"
    try:
        out["owner"] = os.stat(out["root"] or real).st_uid
    except OSError:
        out["owner"] = None
    return out


def version_by_running(path: str, timeout: float = 15) -> tuple[str | None, str]:
    """`codex --version`: what a new launch gets. Doctor only; never a hook."""
    try:
        r = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, f"`codex --version` failed: {type(e).__name__}"
    m = VERSION_IN.search(r.stdout + r.stderr)
    return (m.group(1), "`codex --version`") if m and r.returncode == 0 else (None, f"`codex --version` exit {r.returncode}")


# ---------------------------------------------------------------- what is visible from here

def fence(proc: Path | None = None, env=None) -> str | None:
    """Why this process cannot see the host, or None. Inside Codex 0.169.0's
    Linux sandbox pid 1 is the sandbox helper (argv[0] codex-linux-sandbox, its
    exe the codex binary) in a private PID namespace, and Codex sets
    CODEX_SANDBOX_NETWORK_DISABLED (or CODEX_SANDBOX) in the command's
    environment. A non-initial PID namespace alone is not a fence: WSL runs
    every distro in one, with /init as pid 1."""
    proc = proc or _proc()
    env = os.environ if env is None else env
    try:
        a0 = os.path.basename((proc / "1/cmdline").read_bytes().split(b"\0")[0].decode(errors="replace"))
    except (OSError, IndexError):
        a0 = ""
    if a0 in ("codex-linux-sandbox", "bwrap"):
        return f"this is inside Codex's sandbox (pid 1 is {a0})"
    for k in ("CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED"):
        if env.get(k):
            return f"this is inside Codex's sandbox ({k} is set)"
    return None


def hidden_uids(proc: Path | None = None) -> bool:
    """True if /proc is mounted with hidepid, so other users' processes are hidden."""
    proc = proc or _proc()
    try:
        for line in (proc / "self/mounts").read_text().splitlines():
            f = line.split()
            if len(f) > 3 and f[1] == "/proc" and f[2] == "proc":
                return any(o.startswith("hidepid=") and o not in ("hidepid=0", "hidepid=off") for o in f[3].split(","))
    except OSError:
        pass
    return False


# ---------------------------------------------------------------- processes

def _btime(proc: Path) -> float | None:
    try:
        for line in (proc / "stat").read_text().splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except (OSError, ValueError):
        pass
    return None


def _proc_row(d: Path, btime: float | None) -> dict | None:
    """One process, if it is a Codex host: argv[0] named codex. Never the node
    wrapper, and never a helper the codex binary runs under another name
    (codex-linux-sandbox is the codex binary with argv[0] changed)."""
    try:
        argv = [a.decode(errors="replace") for a in (d / "cmdline").read_bytes().split(b"\0")]
    except OSError:
        return None
    while argv and argv[-1] == "":
        argv.pop()
    if not argv or os.path.basename(argv[0]) != "codex":
        return None
    exe, replaced = None, False
    try:
        exe = os.readlink(d / "exe")
        if exe.endswith(" (deleted)"):
            exe, replaced = exe[: -len(" (deleted)")], True
    except OSError:
        pass
    path = exe if exe and os.path.basename(exe) == "codex" else argv[0]
    uid = start = ppid = None
    try:
        for line in (d / "status").read_text().splitlines():
            if line.startswith("Uid:"):
                uid = int(line.split()[2])                     # effective
        fields = (d / "stat").read_text().rsplit(")", 1)[1].split()
        ppid = int(fields[1])
        if btime is not None:
            start = btime + int(fields[19]) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        pass
    return {"pid": int(d.name), "uid": uid, "ppid": ppid, "argv": argv, "path": path, "exe_seen": exe is not None,
            "replaced": replaced, "start": start, "kind": kind_of(argv)}


def kind_of(argv: list[str]) -> str:
    if argv and os.path.basename(argv[0]) in HELPERS:
        return "helper"
    a = argv[1:]
    if "app-server" in a and "--managed-daemon" in a:
        return "daemon"
    if "pid-update-loop" in a:
        return "daemon-updater"
    skip = False
    for t in a:
        if skip:
            skip = False
            continue
        if t in ("-c", "--config", "-p", "--profile", "-m", "--model", "-C", "--cd", "-s", "--sandbox",
                 "-a", "--ask-for-approval", "-i", "--image"):
            skip = True
            continue
        if t.startswith("-"):
            continue
        return {"exec": "exec", "e": "exec", "resume": "tui", "fork": "tui", "app-server": "app-server"}.get(t, t)
    return "tui"


def _versioned(row: dict) -> dict:
    """What this process actually runs. A binary replaced since it started is an
    older build. Without its exe (another user's process) a start before the
    install's files changed means the same; either way the version is unknown."""
    pkg = package_version(row["path"]) if os.path.isabs(row["path"]) else {"version": None, "mtime": None}
    row = {**row, "version": pkg["version"], "note": ""}
    if not os.path.isabs(row["path"]):
        row["note"] = "its binary path is not visible; version unknown"
    elif row["replaced"]:
        row["version"] = None
        row["note"] = (f"its binary was replaced on disk after it started (now {pkg['version'] or '?'} there):"
                       " an older build, version unknown")
    elif not row["exe_seen"] and row["start"] and pkg["mtime"] and row["start"] < pkg["mtime"] - 2:
        row["note"] = (f"started {stamp(row['start'])}, before the install there changed to {pkg['version']}"
                       f" ({stamp(pkg['mtime'])}): an older build, version unknown")
        row["version"] = None
    return row


def _home_of(d: Path) -> str | None:
    """The Codex home a process uses, from its environment, or None if unreadable."""
    try:
        env = dict(kv.split("=", 1) for kv in (d / "environ").read_bytes().decode(errors="replace").split("\0") if "=" in kv)
    except OSError:
        return None
    h = env.get("CODEX_HOME") or (env["HOME"] + "/.codex" if env.get("HOME") else "")
    return os.path.realpath(h) if h else ""


def processes(uid: int | None = None, codex_home=None, proc: Path | None = None) -> list[dict]:
    """Codex host processes of uid (all, if None). Where a process's environment
    is readable (the same uid), only those using codex_home; otherwise all of the
    uid's, said in the note."""
    proc = proc or _proc()
    bt = _btime(proc)
    want = os.path.realpath(codex_home) if codex_home else None
    out = []
    try:
        entries = [d for d in proc.iterdir() if d.name.isdigit()]
    except OSError:
        return []
    for d in entries:
        row = _proc_row(d, bt)
        if not row or row["kind"] == "helper" or (uid is not None and row["uid"] != uid):
            continue
        if want:
            h = _home_of(d)
            if h is not None and h != want:
                continue
            row["home_seen"] = h is not None
        out.append(_versioned(row))
    return sorted(out, key=lambda r: r["pid"])


def parent_codex(proc: Path | None = None, depth: int = 8) -> dict | None:
    """The Codex host process this one runs under (a hook's), walking up the parents."""
    proc = proc or _proc()
    bt = _btime(proc)
    pid = os.getppid()
    for _ in range(depth):
        if pid <= 1:
            return None
        row = _proc_row(proc / str(pid), bt)
        if row and row["kind"] != "helper":
            return _versioned(row)
        try:
            pid = int((proc / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            return None
    return None


# ---------------------------------------------------------------- is this version tested?

def support(next_version: str | None, procs: list[dict], fenced: str | None = None, as_agent: bool = False,
            hidden: bool = False, operation: str = "crossing") -> dict:
    """Whether one operation is tested with the Codex that starts next, and with those that
    are running. Running is UNKNOWN when it can't be seen from here. `blocked` and
    `unverified` say the same thing, for an enforced operation and for one that isn't."""
    ok, why = verdict(operation, next_version)
    nxt = {"version": next_version, "ok": ok, "why": why if next_version else
           "no `codex` was found, or its version is unknown"}
    rows = [(f"pid {p['pid']} {p['kind']}", p["version"], verified(operation, p["version"]), p.get("note", ""))
            for p in procs if p["kind"] not in ("daemon-updater", "helper")]
    if fenced:
        running = {"state": "UNKNOWN", "rows": [], "why": fenced}
    elif rows:
        bad = [r for r in rows if not r[2]]
        running = {"state": label(operation) if bad else "OK", "rows": rows,
                   "why": "; ".join(f"{w}: {verdict(operation, v)[1]}" + (f" ({n})" if n else "") for w, v, _, n in bad)}
    elif hidden:
        running = {"state": "UNKNOWN", "rows": [], "why": "/proc hides other users' processes (hidepid)"}
    elif as_agent:
        running = {"state": "UNKNOWN", "rows": [],
                   "why": "no running Codex is visible from here"}
    else:
        running = {"state": "NONE", "rows": [], "why": "no Codex is running"}
    short = (not nxt["ok"]) or running["state"] in ("BLOCKED", "UNVERIFIED")
    enforced = SUPPORT[operation]["enforced"]
    return {"operation": operation, "next": nxt, "running": running,
            "blocked": short and enforced, "unverified": short and not enforced,
            "unknown": running["state"] == "UNKNOWN"}


# ---------------------------------------------------------------- is this version the latest?

def doctor_conf() -> dict:
    d = tc.CONF.get("doctor")
    return d if isinstance(d, dict) else {}


def release_source() -> dict:
    """Where release metadata is read from. external: [doctor] release_feed, a
    file someone else produces; doctor reads it and never runs npm for it or
    writes it. Otherwise Tilth's own cache in <state>, which doctor refreshes."""
    feed = doctor_conf().get("release_feed") or ""
    if isinstance(feed, str) and feed:
        return {"path": Path(os.path.expanduser(feed)), "external": True}
    state = tc.path("state")
    return {"path": state / CACHE_NAME if state else None, "external": False}


def read_cache(path: Path | None):
    """The raw document, or None if absent. Anything else, including garbage,
    comes back as a document for validated() to judge: never an exception."""
    if not path:
        return None
    try:
        with open(path, "rb") as f:
            raw = f.read(FEED_MAX + 1)
    except FileNotFoundError:
        return None
    except OSError as e:
        return {"__unreadable__": f"{type(e).__name__}: {e.strerror or e}"}
    if len(raw) > FEED_MAX:
        return {"__unreadable__": f"larger than {FEED_MAX} bytes"}
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        return {"__unreadable__": f"not JSON ({type(e).__name__})"}


def iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def parse_iso(s) -> float | None:
    import calendar
    if not isinstance(s, str):
        return None
    try:
        return float(calendar.timegm(time.strptime(s, "%Y-%m-%dT%H:%M:%SZ")))
    except (TypeError, ValueError, OverflowError):
        return None


def stamp(t: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t))


def age(seconds: float) -> str:
    if seconds < 90:
        return f"{int(seconds)} s"
    if seconds < 5400:
        return f"{int(seconds // 60)} min"
    if seconds < 48 * 3600:
        return f"{seconds / 3600:.0f} h"
    return f"{seconds / 86400:.0f} d"


def validated(doc, now: float | None = None) -> tuple[dict | None, str]:
    """(record, "") if doc has the shape below, else (None, what is wrong).

    {"schema": 1, "channel": "npm", "package": "@openai/codex",
     "attempt_at": "<UTC, %Y-%m-%dT%H:%M:%SZ>", "attempt_ok": true|false,
     "error": null|"<why the attempt failed>",
     "ok_at": null|"<UTC>", "latest": null|"X.Y.Z", "stable": ["X.Y.Z", ...]}

    attempt_ok true needs ok_at; ok_at needs latest; stable lists only X.Y.Z,
    none above latest; no timestamp may be in the future or ok_at after
    attempt_at. Other keys (e.g. "producer") are ignored."""
    now = time.time() if now is None else now
    if not isinstance(doc, dict):
        return None, f"not a JSON object (a {type(doc).__name__})"
    if "__unreadable__" in doc:
        return None, f"unreadable: {doc['__unreadable__']}"
    if doc.get("schema") != 1:
        return None, f"schema is {doc.get('schema')!r}, not 1"
    if not isinstance(doc.get("channel"), str) or not doc["channel"]:
        return None, "channel is missing or not a string"
    if not isinstance(doc.get("attempt_ok"), bool):
        return None, f"attempt_ok is {doc.get('attempt_ok')!r}, not true or false"
    at = parse_iso(doc.get("attempt_at"))
    if at is None:
        return None, f"attempt_at {doc.get('attempt_at')!r} is not a UTC timestamp like 2026-11-17T21:30:00Z"
    if doc.get("error") is not None and not isinstance(doc.get("error"), str):
        return None, "error is neither null nor a string"
    ok_at = None
    if doc.get("ok_at") is not None:
        ok_at = parse_iso(doc["ok_at"])
        if ok_at is None:
            return None, f"ok_at {doc['ok_at']!r} is not a UTC timestamp like 2026-11-17T21:30:00Z"
    for name, t in (("attempt_at", at), ("ok_at", ok_at)):
        if t is not None and t > now + FUTURE_SKEW:
            return None, f"{name} is {age(t - now)} in the future"
    if ok_at is not None and ok_at > at + 1:
        return None, "ok_at is after attempt_at"
    if doc["attempt_ok"] and ok_at is None:
        return None, "attempt_ok is true but ok_at is missing"
    if ok_at is not None:
        if not is_stable(doc.get("latest")):
            return None, f"latest is {doc.get('latest')!r}, not a stable X.Y.Z version"
        st = doc.get("stable")
        if not isinstance(st, list) or not all(is_stable(v) for v in st):
            return None, "stable is not a list of X.Y.Z versions"
        if any(vkey(v) > vkey(doc["latest"]) for v in st):
            return None, "stable lists a version above latest"
    return doc, ""


def lookup(inst: dict, timeout: float) -> dict:
    """Ask the install's own npm for the channel's releases. {ok, latest, stable, error}."""
    if inst.get("channel") != "npm":
        return {"ok": False, "error": f"no lookup for the {inst.get('channel') or 'unknown'} channel"}
    npm = inst.get("npm")
    if not npm:
        return {"ok": False, "error": "no npm found beside the install or on PATH"}
    try:
        r = subprocess.run([npm, "view", PACKAGE, "dist-tags", "versions", "--json"], capture_output=True,
                           text=True, timeout=timeout, stdin=subprocess.DEVNULL, cwd="/")
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"npm view did not answer in {timeout:g} s"}
    except OSError as e:
        return {"ok": False, "error": f"npm could not run: {e}"[:200]}
    if r.returncode:
        tail = (r.stderr or r.stdout).strip().splitlines()[-1:] or [""]
        return {"ok": False, "error": f"npm view exit {r.returncode}: {tail[0][:160]}"}
    try:
        doc = json.loads(r.stdout)
        latest = doc["dist-tags"]["latest"]
        stable = sorted({v for v in doc["versions"] if is_stable(v)}, key=vkey)
    except (ValueError, KeyError, TypeError) as e:
        return {"ok": False, "error": f"npm view answered something unreadable ({type(e).__name__})"}
    if not is_stable(latest):
        return {"ok": False, "error": f"npm's latest tag is {latest!r}, not a stable release"}
    return {"ok": True, "latest": latest, "stable": [v for v in stable if vkey(v) <= vkey(latest)][-300:]}


def refresh(inst: dict, path: Path | None, timeout: float | None = None, now: float | None = None) -> tuple[dict, str | None]:
    """One bounded lookup into Tilth's own cache, the last success kept and
    labelled as such. Returns (record, error writing it or None). Doctor only,
    and never for an external feed."""
    now = time.time() if now is None else now
    t = doctor_conf().get("lookup_timeout", 30)
    timeout = timeout if timeout is not None else (float(t) if isinstance(t, (int, float)) and not isinstance(t, bool) and t > 0 else 30.0)
    old, _ = validated(read_cache(path), now)
    if not old or old.get("channel") != inst.get("channel"):
        old = {}
    got = lookup(inst, timeout)
    c = {"schema": 1, "channel": inst.get("channel") or "unknown", "package": PACKAGE if inst.get("channel") == "npm" else None,
         "attempt_at": iso(now), "attempt_ok": got["ok"], "error": got.get("error"),
         "ok_at": iso(now) if got["ok"] else old.get("ok_at"),
         "latest": got["latest"] if got["ok"] else old.get("latest"),
         "stable": got["stable"] if got["ok"] else old.get("stable", [])}
    if not path:
        return c, "no state directory configured, so nothing caches it"
    try:
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(c) + "\n")
        os.replace(tmp, path)
    except OSError as e:
        return c, f"{type(e).__name__}: {e.strerror or e}"
    return c, None


def needs_refresh(c, channel: str | None, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    c, _ = validated(c, now)
    if not c or c.get("channel") != channel or not c.get("attempt_ok"):
        return True
    ok = parse_iso(c.get("ok_at"))
    return ok is None or now - ok > REFRESH_AFTER


def freshness(installed, c, now: float | None = None, channel: str = "npm") -> dict:
    """CURRENT, BEHIND (n stable releases), AHEAD, or UNKNOWN with why. Only a
    well-formed, successful lookup at most 36 h old ever says anything but UNKNOWN."""
    now = time.time() if now is None else now
    out = {"state": "UNKNOWN", "behind": None, "latest": None, "why": ""}
    if c is None:
        out["why"] = "no lookup recorded yet"
        return out
    c, bad = validated(c, now)
    if not c:
        out["why"] = f"the release record is malformed: {bad}"
        return out
    out["latest"] = c.get("latest")
    if c["channel"] != channel:
        out["why"] = f"the release record is for the {c['channel']} channel, not {channel}"
        return out
    ok_at = parse_iso(c.get("ok_at"))
    last_good = (f"; last good lookup {age(now - ok_at)} ago said {c.get('latest')}" if ok_at else "; no lookup has ever succeeded")
    if not c["attempt_ok"]:
        at = parse_iso(c["attempt_at"])
        out["why"] = f"the last lookup ({age(max(0, now - at))} ago) failed: {c.get('error')}{last_good}"
        return out
    if now - ok_at > STALE_AFTER:
        out["why"] = f"the last successful lookup is {age(now - ok_at)} old, more than {STALE_AFTER // 3600} h"
        return out
    if not is_version(installed):
        out["why"] = "the installed version is unknown"
        return out
    latest, stable = c["latest"], c["stable"]
    if vkey(installed) >= vkey(latest):
        out.update(state="CURRENT" if vkey(installed) == vkey(latest) else "AHEAD", behind=0)
        return out
    out.update(state="BEHIND", behind=sum(1 for v in stable if vkey(installed) < vkey(v) <= vkey(latest)))
    return out


# ---------------------------------------------------------------- the daemon

def _boot_id() -> str | None:
    try:
        return (_proc() / "sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return None


def _alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except (OSError, ValueError, TypeError):
        return False


def _daemon_target(path: Path, fenced: str | None) -> tuple[str, str]:
    """Check a link target without mistaking a failed probe for absence."""
    try:
        path.stat()
    except FileNotFoundError:
        if fenced:
            return "unknown", "can't be seen from inside the sandbox"
        return "missing", "target does not exist"
    except OSError as e:
        return "unknown", f"can't read the target: {e.strerror or type(e).__name__}"
    return "present", ""


def daemon(codex_home, procs: list[dict], boot_id: str | None = None, installed: str | None = None,
           fenced: str | None = None, unseen: str | None = None) -> dict:
    """Codex's background server: whether it runs, and whether its `current` link, which says
    which version to start, is in order. A missing link is a fault only when the server is
    running. What can't be seen from here is unknown."""
    home = Path(codex_home)
    pkg = home / "packages/app-server-daemon"
    cur = pkg / "current"
    boot_id = boot_id if boot_id is not None else _boot_id()
    out = {"link": "", "link_state": "unknown", "version": None, "auto": "", "auto_note": "",
           "mode": "", "fault": None, "others": []}
    try:
        out["auto"] = (pkg / "auto-update-version").read_text().strip()[:200]
    except OSError:
        out["auto"] = ""
    m = RELEASE_DIR.match(out["auto"] + "-")
    if m and is_version(installed) and vkey(m.group(1)) < vkey(installed):
        out["auto_note"] = (f"older than the installed {installed}; harmless")
    try:
        target = os.readlink(cur)
    except FileNotFoundError:
        if fenced:
            out["link"] = f"UNVERIFIED: {tc.show(cur)} can't be seen from inside the sandbox"
        else:
            out["link_state"] = "missing"
            out["link"] = f"none: {tc.show(cur)} does not exist"
    except OSError as e:
        out["link"] = f"UNVERIFIED: cannot read {tc.show(cur)} as a symlink ({e.strerror or type(e).__name__})"
    else:
        full = pkg / target
        state, reason = _daemon_target(full, fenced)
        out["link_state"] = state
        if state == "unknown":
            out["link"] = f"UNVERIFIED: {tc.show(cur)} → {target} ({reason})"
        elif state == "missing":
            out["link"] = f"DANGLING: {tc.show(cur)} → {target}, which does not exist"
            out["fault"] = "its `current` link points to something that doesn't exist"
        elif not os.path.realpath(full).startswith(os.path.realpath(home) + os.sep):
            out["link"] = f"OUTSIDE: {tc.show(cur)} → {target}, outside {tc.show(home)}"
            out["fault"] = "its `current` link points outside its own CODEX_HOME"
        else:
            out["version"] = package_version(str(full / "bin/codex"))["version"]
            out["link"] = f"ok: {tc.show(cur)} → {target} ({out['version'] or 'version unknown'})"
    try:
        for p in sorted(pkg.iterdir()):
            if p.name.startswith("current") and p.name != "current" and p.is_symlink():
                t = os.readlink(p)
                state, why = _daemon_target(pkg / t, fenced)
                suffix = {"present": "", "missing": " (dangling)", "unknown": f" (unverified: {why})"}[state]
                out["others"].append(f"{p.name} → {t}{suffix}")
    except OSError:
        pass
    if fenced or unseen:
        out["mode"] = f"UNKNOWN from here: {fenced or unseen}"
        return out
    live = [p for p in procs if p["kind"] == "daemon"]
    tuis = [p for p in procs if p["kind"] in ("tui", "exec", "app-server")]
    expected = None
    try:
        pidf = json.loads((home / "app-server-daemon/daemon.pid").read_text())
        if boot_id and isinstance(pidf, dict) and (pidf.get("processIdentity") or {}).get("bootId") == boot_id:
            expected = pidf.get("pid")
    except (OSError, ValueError, AttributeError):
        pass
    if live:
        out["mode"] = "daemon: " + ", ".join(f"pid {p['pid']} ({p['version'] or 'version unknown'})" for p in live)
        if out["link_state"] == "missing" and not out["fault"]:
            out["fault"] = "it is running but its `current` link is missing"
    elif expected and _alive(expected):
        out["mode"] = f"daemon: pid {expected} (from daemon.pid; the process itself can't be seen from here)"
    elif expected:
        out["mode"] = f"not running: daemon.pid names pid {expected}"
        out["fault"] = "it was started since the last boot and is not running"
    elif tuis:
        out["mode"] = ("not used: " + ", ".join(f"pid {p['pid']} {p['kind']}" for p in tuis) + " runs without it")
    else:
        out["mode"] = "no Codex is running"
    return out


# ---------------------------------------------------------------- folders the sandbox needs

def newest_rollout(codex_home) -> Path | None:
    best, t = None, -1.0
    for f in Path(codex_home).glob("sessions/*/*/*/rollout-*.jsonl"):
        try:
            m = f.stat().st_mtime
        except OSError:
            continue
        if m > t:
            best, t = f, m
    return best


def roots_of_thread(rollout: Path) -> tuple[list[str], dict] | None:
    """Writable roots from the thread's last turn_context, which is what Codex
    applied, flags and profiles included, with notes on the implicit ones.
    None if the thread says nothing."""
    last = None
    with rollout.open(errors="replace") as fh:
        for line in fh:
            if '"turn_context"' in line:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("type") == "turn_context":
                    last = row.get("payload") or {}
    if not isinstance(last, dict):
        return None
    sp = last.get("sandbox_policy") or {}
    kind = sp.get("type", "") if isinstance(sp, dict) else ""
    if kind == "danger-full-access":
        return [], {}
    if kind != "workspace-write":
        return ([], {}) if kind else None
    roots = [r for r in (sp.get("writable_roots") or []) if isinstance(r, str)]
    notes = {}
    if isinstance(last.get("cwd"), str) and last["cwd"] not in roots:
        roots.append(last["cwd"])
        notes[last["cwd"]] = "the folder it works in"
    if not sp.get("exclude_slash_tmp") and "/tmp" not in roots:
        roots.append("/tmp")
        notes["/tmp"] = "always writable unless exclude_slash_tmp is set"
    return roots, notes


def writable_roots(codex_home, declared: list | None = None) -> tuple[list[str] | None, str, dict]:
    """(roots, where they came from, notes per implicit root). Thread first, then
    Codex's config.toml, then tilth.toml [doctor] writable_roots; None if
    nothing could be read."""
    home = Path(codex_home)
    tried = []
    f = newest_rollout(home)
    if f:
        try:
            got = roots_of_thread(f)
            if got is not None:
                return got[0], f"the latest session ({tc.show(f)})", got[1]
            tried.append(f"{tc.show(f)} doesn't say")
        except OSError as e:
            tried.append(f"{tc.show(f)}: {e.strerror}")
    else:
        tried.append(f"no session in {tc.show(home / 'sessions')} yet")
    cfg = home / "config.toml"
    try:
        import tomllib
        doc = tomllib.loads(cfg.read_text())
        roots = (doc.get("sandbox_workspace_write") or {}).get("writable_roots")
        if isinstance(roots, list):
            return ([r for r in roots if isinstance(r, str)],
                    f"{tc.show(cfg)} [sandbox_workspace_write]", {})
        tried.append(f"{tc.show(cfg)} sets no writable_roots")
    except FileNotFoundError:
        tried.append(f"no {tc.show(cfg)}")
    except OSError as e:
        tried.append(f"{tc.show(cfg)}: {e.strerror}")
    except ValueError:
        tried.append(f"{tc.show(cfg)} does not parse")
    declared = doctor_conf().get("writable_roots", []) if declared is None else declared
    if isinstance(declared, list) and declared:
        return ([os.path.expanduser(r) for r in declared if isinstance(r, str)],
                "tilth.toml [doctor] writable_roots", {})
    return None, "unknown: " + "; ".join(tried) + "", {}


def groups_of(uid: int) -> set[int] | None:
    import pwd
    try:
        pw = pwd.getpwuid(uid)
        return set(os.getgrouplist(pw.pw_name, pw.pw_gid))
    except (KeyError, OSError):
        return None


def _acl(path: str) -> list[tuple[int, int, int]] | None:
    """POSIX access ACL entries (tag, perm, id), [] if there is none, None if unreadable."""
    import errno
    import struct
    try:
        raw = os.getxattr(path, "system.posix_acl_access", follow_symlinks=True)
    except OSError as e:
        return [] if e.errno in (errno.ENODATA, errno.ENOTSUP, errno.EOPNOTSUPP) else None
    if len(raw) < 4 or (len(raw) - 4) % 8:
        return None
    return [struct.unpack_from("<HHI", raw, 4 + 8 * i) for i in range((len(raw) - 4) // 8)]


def can_create_in(root: str, uid: int, groups: set[int] | None) -> bool | None:
    """Whether uid can make a folder directly in root, from its mode bits and POSIX ACL.
    Not os.access, which inside Codex's sandbox answers for the sandbox. None: it can't be
    known. A read-only mount is not noticed."""
    if uid == 0:
        return True
    try:
        st = os.stat(root)
    except OSError:
        return None
    want = 3                                                   # w and x
    acl = _acl(root)
    if acl is None:
        return None
    if not acl:
        if st.st_uid == uid:
            return (st.st_mode >> 6) & want == want
        if groups is None and (st.st_mode >> 3) & want == want:
            return None
        if groups and st.st_gid in groups:
            return (st.st_mode >> 3) & want == want
        return st.st_mode & want == want
    mask = next((p for t, p, _ in acl if t == 0x10), 7)
    if st.st_uid == uid:
        return next((p for t, p, _ in acl if t == 0x01), 0) & want == want
    named = [p for t, p, i in acl if t == 0x02 and i == uid]
    if named:
        return named[0] & mask & want == want
    gperms = [p for t, p, i in acl if (t == 0x04 and groups is not None and st.st_gid in groups)
              or (t == 0x08 and groups is not None and i in groups)]
    if groups is None and any(t in (0x04, 0x08) for t, _, _ in acl):
        return None
    if gperms:
        return any(p & mask & want == want for p in gperms)
    return next((p for t, p, _ in acl if t == 0x20), 0) & want == want


def mask_points(roots: list[str], uid: int, groups: set[int] | None, fenced: str | None = None) -> list[dict]:
    """Codex's sandbox hides the MASKS folders in every folder the agent can write to, and
    creates them where they are missing. If it can't, Codex doesn't start: that is a
    "fault". "limited" means that this runs inside the sandbox, where it can't be checked."""
    rows = []
    for r in roots:
        row = {"root": r, "missing": [], "can_create": None, "fault": False, "status": "ok"}
        if not os.path.isdir(r):
            row["status"] = "limited" if fenced else "absent"
            rows.append(row)
            continue
        row["missing"] = [m for m in MASKS if not os.path.lexists(os.path.join(r, m))]
        if row["missing"]:
            row["can_create"] = can_create_in(r, uid, groups)
            row["status"] = {True: "ok", False: "fault", None: "unknown"}[row["can_create"]]
        if fenced:
            row["status"] = "limited"
        row["fault"] = row["status"] == "fault"
        rows.append(row)
    return rows


# ---------------------------------------------------------------- the same user and Codex home?

def _user(uid) -> str:
    import pwd
    try:
        return pwd.getpwuid(uid).pw_name
    except (KeyError, TypeError):
        return "?"


def launch() -> dict:
    """The uid, HOME and CODEX_HOME that a codex started by Tilth gets: this process's own."""
    home = os.environ.get("HOME") or str(Path.home())
    ch = os.environ.get("CODEX_HOME") or os.path.join(home, ".codex")
    return {"uid": os.geteuid(), "user": _user(os.geteuid()), "home": home, "codex_home": ch}


def agent() -> dict:
    """Who the configured agent is: [doctor] agent_user / agent_codex_home when
    declared; else the Codex home holding this tilth.toml, and its owner."""
    import pwd
    d = doctor_conf()
    user, ch = d.get("agent_user") or "", d.get("agent_codex_home") or ""
    out = {"uid": None, "user": None, "codex_home": None, "source": ""}
    if user:
        try:
            pw = pwd.getpwnam(user)
            out.update(uid=pw.pw_uid, user=user, codex_home=ch and os.path.expanduser(ch) or os.path.join(pw.pw_dir, ".codex"),
                       source="declared in tilth.toml [doctor]")
        except KeyError:
            out.update(user=user, source=f"declared in tilth.toml [doctor], but there is no user {user!r}")
        return out
    if ch:
        ch = os.path.expanduser(ch)
        out.update(codex_home=ch, source="declared in tilth.toml [doctor] agent_codex_home")
    elif tc.SOURCE and tc.SOURCE.name == "tilth.toml" and any(
            (tc.SOURCE.parent / n).exists() for n in ("sessions", "config.toml", "auth.json", "hooks.json")):
        out.update(codex_home=str(tc.SOURCE.parent), source="the Codex home holding tilth.toml")
    else:
        out["source"] = "not known, so taken to be the same as here: tilth.toml is not in a Codex home, and [doctor] agent_user is not set"
        return out
    try:
        owner = os.stat(out["codex_home"]).st_uid
    except OSError:
        return out
    if owner == _overflow_uid():
        out["source"] += "; its owner can't be seen from inside a sandbox"
        return out
    out["uid"], out["user"] = owner, _user(owner)
    return out


def _overflow_uid() -> int:
    """The uid the kernel shows for an owner unmapped in this user namespace."""
    try:
        return int((_proc() / "sys/kernel/overflowuid").read_text())
    except (OSError, ValueError):
        return 65534


def identity(a: dict, l: dict) -> tuple[bool | None, str]:
    """Check the effective UID and Codex home independently."""
    agent_uid, agent_home = a.get("uid"), a.get("codex_home")
    launch_uid, launch_home = l["uid"], l["codex_home"]
    wrong, parts = [], []
    if agent_uid is None:
        parts.append("the agent's uid is unknown")
    elif agent_uid != launch_uid:
        wrong.append(f"runs as uid {launch_uid} ({l['user']}), not the agent's uid {agent_uid} ({a.get('user')})")
    else:
        parts.append(f"uid {launch_uid} matches")
    if not agent_home:
        parts.append("the agent's CODEX_HOME is unknown")
    elif os.path.realpath(agent_home) != os.path.realpath(launch_home):
        wrong.append(f"uses CODEX_HOME {tc.show(launch_home)}, not the agent's {tc.show(agent_home)}")
    else:
        parts.append(f"CODEX_HOME matches ({tc.show(launch_home)})")
    if wrong:
        return False, "DIFFERENT: a Codex started by Tilth from here " + ", and ".join(wrong) + (
            ". " + ", ".join(parts) if parts else "")
    if agent_uid is None or not agent_home:
        return None, "not known: " + ", ".join(parts) + f" ({a.get('source') or 'agent not configured'})"
    return True, f"ok: uid {launch_uid} ({l['user']}) with CODEX_HOME {tc.show(launch_home)} is the agent's"


# ---------------------------------------------------------------- the session-start notice

def notify_on() -> bool:
    """[doctor] notify: default on. Anything but false keeps it on."""
    return doctor_conf().get("notify", True) is not False


def _support_part(inst: dict, run: dict | None, op: str) -> str | None:
    checks = ([(f"the Codex running this session (pid {run['pid']})", run["version"], run["note"])] if run else []) + \
        ([("the Codex that starts next", inst.get("version"), "")] if inst.get("path") or not run else [])
    for who, v, note in checks:
        ok, why = verdict(op, v)
        if not ok:
            return (f"{why[0].upper()}{why[1:]}. This is about {who}" + (f"; {note}" if note else "") + "."
                    + ("" if SUPPORT[op]["enforced"] else " It should still work."))
    return None


def _freshness_part(inst: dict, run: dict | None, now: float) -> str | None:
    src = release_source()
    raw = read_cache(src["path"])
    installed = inst.get("version") or (run or {}).get("version")
    f = freshness(installed, raw, now, channel=inst.get("channel") or "npm")
    if f["state"] == "BEHIND":
        ok_at = parse_iso(raw.get("ok_at")) if isinstance(raw, dict) else None
        seen = f" ({inst.get('channel')}, looked up {age(now - ok_at)} ago)" if ok_at else ""
        nxt = f["latest"]
        return (f"Codex {installed} is {f['behind']} stable release{'s' if f['behind'] != 1 else ''} behind {nxt}{seen}"
                + ("" if verified(LIVE_OPERATIONS[0], nxt) else f"; Tilth has not been tested with {nxt} yet") + "."
                + (" `tilth update` installs it, checks that Tilth works with it, and goes back if it doesn't."
                   if inst.get("channel") == "npm" else ""))
    if f["state"] == "UNKNOWN" and (inst.get("channel") or "npm") == "npm":      # elsewhere it can never be told
        return f"Tilth can't tell whether Codex is up to date: {f['why']}."
    return None


def notice(now: float | None = None, proc: Path | None = None) -> tuple[str, str] | None:
    """(for the user, for the agent), or None when there is nothing to say. Reads local files
    only: no network, no subprocess. If one part fails, the other is still said."""
    now = time.time() if now is None else now
    parts = []
    try:
        inst = install()
    except Exception:
        inst = {"path": None, "version": None, "channel": None}
    try:
        run = parent_codex(proc)
    except Exception:
        run = None
    for compute, what in ((lambda: _support_part(inst, run, LIVE_OPERATIONS[0]), "tested versions"),
                          (lambda: _freshness_part(inst, run, now), "latest version")):
        try:
            p = compute()
        except Exception as e:
            p = f"The check of Codex's {what} failed ({type(e).__name__})."
        if p:
            parts.append(p)
    if not parts:
        return None
    text = " ".join(parts) + " Run `tilth doctor`."
    return text + " (To turn this message off, set notify = false under [doctor] in tilth.toml.)", text
