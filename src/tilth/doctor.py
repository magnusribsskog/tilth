"""`tilth doctor`: what is wrong with this install, and what is missing.

It prints every check and then a summary. --codex checks only Codex, and --offline
doesn't ask npm for the latest Codex version.

It changes nothing, except that it keeps npm's answer in Tilth's state directory. It never
prints a key, only its name and whether it is there.

Exit 0: no problems. 1: something is broken. 2: called wrongly. 3: something is not set up.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import tilth
from tilth import config as tc
from tilth import models

USAGE = "usage: tilth doctor [--codex] [--offline]"


def _hooks() -> tuple[set[str], str]:
    """Which Tilth hook events Codex's hooks.json calls, and where it looked."""
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    f = home / "hooks.json"
    try:
        text = f.read_text()
        json.loads(text)
    except (OSError, ValueError):
        return set(), tc.show(f)
    from tilth.cli import HOOKS
    return {e for e in HOOKS if f"codex-hook {e}" in text}, tc.show(f)


def main(argv: list[str] | None = None) -> int:
    argv = list(argv or [])
    if set(argv) - {"--codex", "--offline"}:
        print(USAGE)
        return 2
    offline = "--offline" in argv or os.environ.get("TILTH_OFFLINE") == "1"
    if "--codex" in argv:
        print(f"config: {tc.show(tc.SOURCE) if tc.SOURCE else 'none found: defaults'}")
        bad, advisory, unknown = codex_host_report(offline)
        _summary(bad, advisory, unknown)
        return 1 if bad else 0
    from tilth.loam import crossing
    bad, setup = [], []
    off = {} if tc.ripen_enabled() else dict.fromkeys(("writer", "auditor"), "[ripen] enabled = false")
    active = [role for role in models.ROLES if role not in off]
    rows = models.flow(active)
    code = {p.relative_to(crossing.PKG).as_posix(): p.read_bytes() for p in crossing.code_files()}
    print(f"tilth {tilth.__version__} · code {crossing.code_identity(code)[:12]} ({len(code)} files) · {tc.show(crossing.PKG)}")
    print(f"config: {tc.show(tc.SOURCE) if tc.SOURCE else 'none found: defaults (TILTH_CONFIG, $CODEX_HOME/tilth.toml, ~/.codex/tilth.toml)'}")
    print(f"agent: {tc.get('node.name')} · user: {tc.get('people.operator')}")

    print("\nModels Tilth calls itself, and what they are sent")
    for role, why in off.items():
        print(f"  {role:8s} off ({why})")
    for r in rows:
        if "provider" not in r:
            print(f"  {r['role']:8s} CONFIG ERROR: {r['error']}"); bad.append(r["role"]); continue
        print(f"  {r['role']:8s} {r['provider']}:{r['model']} effort {r['effort']} → {r['to']}")
        print(f"           is sent: {r['sends']}")
        state = {True: "present", False: "MISSING", None: ""}[r.get("present")]
        print(f"           uses {r['credential']}" + (f" ({state})" if state else ""))
        if r.get("status"):
            print(f"           {r['status']}")
        if r.get("fallback"):
            f = r["fallback"]
            tier = f", tier {f['tier']}" if f.get("tier") else ""
            print(f"           fallback: {f['provider']}:{f['model']} ({f['effort']}{tier}), {f['timeout']}s; {f['credential']}")
        if r.get("error"):
            print(f"           {r['error']}")
            (setup if r.get("setup") else bad).append(r["role"])
    print("  A key sends text and billing to the account that created it. Tilth can't tell whose that is.")
    fam = {r["role"]: r.get("provider") for r in rows}
    if fam.get("writer") and fam.get("writer") == fam.get("auditor"):
        print("  Writer and auditor use the same provider, so they may miss the same mistakes.")

    print("\nPaths")
    for k in ("state", "archive", "memory_org"):
        p = tc.path(k)
        print(f"  {k:10s} {tc.show(p)}{'' if p and p.exists() else '  (not yet created)'}")
    state = tc.path("state")
    if state:
        switch = state / "loam.on"
        if switch.exists():
            print(f"  switch     on  ({tc.show(switch)})")
        else:
            print(f"  Tilth is OFF: its hooks do nothing. Create {tc.show(switch)} to switch it on.")

    print("\nTools")
    need = {"bwrap": "the sandbox new windows are built in",
            "emacs": "writing to the memory file"}
    if any(r.get("provider") == "claude-cli" for r in rows):
        need["claude"] = "the claude-cli provider"
    if any(r.get("provider") == "codex-cli" or (r.get("fallback") or {}).get("provider") == "codex-cli"
           for r in rows):
        need["codex"] = "the codex-cli provider"
    for t, why in need.items():
        found = shutil.which(t)
        print(f"  {t:7s} {'ok' if found else 'MISSING'}  (for {why})")
        if not found:
            bad.append(t)

    if shutil.which("bwrap"):                       # installed doesn't mean it works
        try:
            b = subprocess.run(["bwrap", "--unshare-all", "--ro-bind", "/", "/", "true"],
                               capture_output=True, text=True, timeout=15)
            ok, why = b.returncode == 0, (b.stderr.strip().splitlines() or [""])[-1][:160]
        except (OSError, subprocess.TimeoutExpired) as e:
            ok, why = False, str(e)[:160]
        print(f"  sandbox {'ok' if ok else 'BLOCKED'}  (tried bwrap --unshare-all{'' if ok else ': ' + why})")
        if not ok:
            print("          On Ubuntu 24.04 the usual cause is kernel.apparmor_restrict_unprivileged_userns=1;"
                  " the README's Install section says how to allow bwrap.")
            bad.append("sandbox")

    codex_bad, advisory, unknown = codex_host_report(offline)
    bad += codex_bad

    private = _archive()
    if private:
        print("\nPrivate folders")
        bad += private

    print("\nLogins of the model commands (checked as this user)")
    used = {r.get("provider") for r in rows} | {(r.get("fallback") or {}).get("provider") for r in rows}
    clis = sorted(p for p in used if p in models.LOGIN_PROBES)
    for prov in clis:
        ok, detail = models.login_status(prov)
        print(f"  {prov:10s} {'ok' if ok else 'NOT LOGGED IN' if ok is False else 'unknown'}  ({detail})")
        if ok is False:
            setup.append(f"{prov} login")
    if not clis:
        print("  none needed here; Codex itself needs its own login")

    on, where = _hooks()
    from tilth.cli import HOOKS
    missing = [e for e in HOOKS if e not in on]
    print(f"\nCodex hooks in {where}: {', '.join(sorted(on)) or 'none of Tilth'}"
          + (f"; missing: {', '.join(missing)}" if missing else ""))
    if missing:
        setup.append("Codex hooks (run tilth init --apply)")

    print("\nWhen the window is full\n  with `tilth run`: Tilth moves the work to a new window; nobody has to approve it\n"
          "  with plain `codex`: Codex compacts as usual, and Tilth gives the agent its notes back")
    _summary(bad, advisory, unknown, setup)
    return 1 if bad else 3 if setup else 0


def _summary(bad: list, advisory: list, unknown: list | None = None, setup: list | None = None) -> None:
    print()
    if bad:
        print("Needs attention: " + ", ".join(bad))
    if setup:
        print("Not set up yet: " + ", ".join(setup))
    if not bad and not setup:
        print("No problems found.")
    if advisory:
        print("Good to know: " + "; ".join(advisory) + ".")
    if unknown:
        print("Could not be checked from here: " + ", ".join(dict.fromkeys(unknown)))


def codex_host_report(offline: bool = False) -> tuple[list, list, list]:
    """The checks of Codex itself: its version, whether Tilth has been tested with it, and
    how it runs. Returns (bad, advisory, unknown). An old or untested version is advisory.
    What can't be seen from here, as inside Codex's own sandbox, is unknown: neither a
    problem nor a pass."""
    import time
    from tilth import codex_host as H
    bad, advisory, unknown = [], [], []
    now = time.time()
    launch, agent = H.launch(), H.agent()
    uid = agent["uid"] if agent["uid"] is not None else launch["uid"]
    home = agent["codex_home"] or launch["codex_home"]
    fenced = H.fence()
    hidden = uid != launch["uid"] and H.hidden_uids()
    inst = H.install()
    procs = [] if fenced else H.processes(uid=uid, codex_home=home)
    if fenced:
        print(f"Some checks are not possible here: {fenced}. Run `tilth doctor` outside the sandbox for the rest.")

    print("\nCodex version")
    if not inst["path"]:
        print("  install   MISSING: no `codex` on PATH")
    else:
        own = inst.get("owner")
        print(f"  install   {tc.show(inst['path'])}" + (f" → {tc.show(inst['real'])}" if inst["real"] != inst["path"] else ""))
        print(f"  version   {inst['version'] or 'unknown'}"
              + (f" (from {tc.show(inst['file'])}, written {H.stamp(inst['mtime'])})" if inst.get("file") else ""))
        print(f"  source    {inst['channel']}" + (f"; npm {tc.show(inst['npm'])}" if inst.get("npm") else ""))
        if own is not None:
            root = inst.get("root") or inst["real"]
            up = H.can_create_in(os.path.dirname(root), uid, H.groups_of(uid))
            who = f"the agent (uid {uid})" if agent["uid"] is not None else f"you (uid {uid})"
            print(f"  owner     uid {own} ({H._user(own)}); {who} "
                  + {True: "can update it", False: "can't update it, so its owner must",
                     None: "may or may not be able to update it"}[up])
    src = H.release_source()
    path = src["path"]
    channel = inst.get("channel") or "npm"
    raw = H.read_cache(path)
    if src["external"]:
        try:
            st = path.stat()
            who = f"owner uid {st.st_uid} ({H._user(st.st_uid)}), mode {st.st_mode & 0o777:o}, written {H.stamp(st.st_mtime)}"
        except OSError as e:
            who = f"absent ({e.strerror})"
        print(f"  releases  from {tc.show(path)} ([doctor] release_feed; {who})")
        looked = "not asked: release_feed is used instead"
    else:
        print(f"  releases  npm's answer is kept in {tc.show(path) if path else 'nothing (no state directory)'}"
              + ("" if path and path.exists() else " (absent)"))
        if not inst["path"]:
            looked = "not asked: Codex is not installed"
        elif offline:
            looked = "not asked: --offline (or TILTH_OFFLINE=1)"
        elif H.needs_refresh(raw, channel, now):
            t = time.monotonic()
            raw, err = H.refresh(inst, path, now=now)
            looked = (f"asked just now, in {time.monotonic() - t:.1f} s: " + ("ok" if raw["attempt_ok"] else f"FAILED ({raw['error']})")
                      + (f"; the answer could not be kept ({err})" if err else ""))
        else:
            looked = f"not asked: the last answer is under {H.REFRESH_AFTER // 3600} h old"
    print(f"  npm       {looked}")
    c, problem = H.validated(raw, now) if raw is not None else (None, "")
    if problem:
        print(f"  record    MALFORMED: {problem}")
    elif c:
        ok_at, at = H.parse_iso(c.get("ok_at")), H.parse_iso(c["attempt_at"])
        print(f"  last try  {H.stamp(at)} ({H.age(max(0, now - at))} ago): "
              + ("ok" if c["attempt_ok"] else f"failed: {c.get('error')}"))
        print("  last ok   " + (f"{H.stamp(ok_at)} ({H.age(max(0, now - ok_at))} ago): latest stable {c['latest']}"
                                if ok_at else "never"))
    f = H.freshness(inst.get("version"), raw, now, channel=channel)
    if f["state"] == "BEHIND":
        nxt = f["latest"]
        behind = f"{f['behind']} stable release{'s' if f['behind'] != 1 else ''} behind {nxt}"
        untested = any(not H.verified(op, nxt) for op in H.LIVE_OPERATIONS)
        print(f"  result    BEHIND: {behind}" + (f"; Tilth has not been tested with {nxt} yet" if untested else ""))
        advisory.append(f"Codex {inst['version']} is {behind}" + (", which Tilth has not been tested with yet" if untested else ""))
    elif f["state"] in ("CURRENT", "AHEAD"):
        print(f"  result    {f['state']}: {inst['version']} "
              + ("is the latest stable release" if f["state"] == "CURRENT" else f"is newer than the latest stable {f['latest']}"))
    else:
        print(f"  result    UNKNOWN: {f['why']}")
        advisory.append(f"whether Codex is up to date is not known ({f['why']})")

    print("\nCodex versions Tilth has been tested with")
    for op, s in H.SUPPORT.items():
        print(f"  {s['what']}: " + (", ".join(s["versions"]) or "none"))
    nxt, how = (H.version_by_running(inst["path"]) if inst["path"] else (None, "no `codex` on PATH"))
    if inst["path"] and not nxt:
        nxt, how = inst.get("version"), how + "; from the package files instead"
    print(f"  next      {nxt or 'unknown'}: what starts when you run `codex` ({how})")
    if fenced:
        print(f"  running   UNKNOWN from here: {fenced}")
    for p in procs:
        print(f"  running   pid {p['pid']} {p['kind']}, uid {p['uid']}, started "
              f"{H.stamp(p['start']) if p['start'] else '?'}: {p['version'] or 'UNKNOWN'}"
              + (f" ({p['note']})" if p["note"] else "") + ("" if p.get("home_seen", True) else
                                                            " (its CODEX_HOME can't be read from here)"))
    if not procs and not fenced:
        print(f"  running   none visible for uid {uid} with {tc.show(home)}")
    for op in H.LIVE_OPERATIONS:
        s = H.support(nxt, procs, fenced=fenced, as_agent=uid == launch["uid"], hidden=hidden, operation=op)
        n, r = s["next"], s["running"]
        lab = H.label(op)
        print("  result    next: " + ("OK: " if n["ok"] else lab + ": ") + n["why"])
        print("            running: " + {
              "OK": "OK: every Codex that is running here is a tested version",
              "BLOCKED": "BLOCKED: " + r["why"],
              "UNVERIFIED": "UNVERIFIED: " + r["why"],
              "UNKNOWN": "UNKNOWN from here: " + r["why"],
              "NONE": "none"}[r["state"]])
        # A problem only if Tilth refuses to work with an untested version.
        short = bad if H.SUPPORT[op]["enforced"] else advisory
        if not n["ok"]:
            short.append(n["why"])
        if r["state"] == lab and r["why"] != n["why"]:
            short.append(f"running now: {r['why']}")
        if r["state"] == "UNKNOWN":
            unknown.append("which Codex is running")

    print("\nHow Codex runs")
    print(f"  here      uid {launch['uid']} ({launch['user']}), HOME {tc.show(launch['home'])}, CODEX_HOME "
          f"{tc.show(launch['codex_home'])}: what a Codex started by Tilth gets")
    print("  agent     " + (f"uid {agent['uid']} ({agent['user']}), " if agent["uid"] is not None else "")
          + (f"CODEX_HOME {tc.show(agent['codex_home'])} " if agent["codex_home"] else "") + f"({agent['source']})")
    ok, text = H.identity(agent, launch)
    print(f"  same?     {text}")
    if ok is False:
        bad.append("Tilth and the agent use different users or Codex homes")
    elif ok is None:
        unknown.append("whether Tilth and the agent use the same Codex home")
    unseen = None if fenced else ("/proc hides other users' processes (hidepid)" if hidden else
                                  ("no running Codex is visible from here"
                                   if uid == launch["uid"] and not procs else None))
    d = H.daemon(home, procs, installed=nxt or inst.get("version"), fenced=fenced, unseen=unseen)
    print(f"  server    {d['mode']}")
    print(f"            link {d['link']}")
    print(f"            auto-update-version {d['auto'] or 'absent'}" + (f" ({d['auto_note']})" if d["auto_note"] else ""))
    for o in d["others"]:
        print(f"            also {o}")
    if d["fault"]:
        print(f"  Codex's background server: {d['fault']}")
        bad.append("Codex's background server")
    if fenced or unseen:
        unknown.append("Codex's background server")
    if d["link_state"] == "unknown":
        unknown.append("Codex's background server")
    roots, src_roots, notes = H.writable_roots(home)
    if roots is None:
        print(f"  folders   UNKNOWN: which folders the agent can write to is {src_roots}")
        unknown.append("the folders the agent can write to")
    elif not roots:
        print(f"  folders   nothing to check: no sandbox, or nothing writable in it ({src_roots})")
    else:
        rows = H.mask_points(roots, uid, H.groups_of(uid), fenced=fenced)
        fault = any(r["fault"] for r in rows)
        print(f"  folders   Codex's sandbox hides {', '.join(H.MASKS)} in each folder the agent can write to. It can't"
              f" start if one is missing and the agent (uid {uid}) can't create it. Folders from {src_roots}:")
        for r in rows:
            label = tc.show(r["root"]) + (f" ({notes[r['root']]})" if r["root"] in notes else "")
            missing = ", ".join(r["missing"])
            print("            " + label + ": " + {
                  "absent": "does not exist",
                  "limited": "can't be checked from inside the sandbox",
                  "ok": "ok",
                  "unknown": f"UNKNOWN: {missing} missing, and whether the agent can create them can't be seen from here",
                  "fault": f"MISSING {missing}, and the agent can't create them"}[r["status"]])
        if fault:
            bad.append("folders Codex's sandbox needs")
        if any(r["status"] in ("unknown", "limited") for r in rows):
            unknown.append("the folders the agent can write to")
    on = H.notify_on()
    v = H.doctor_conf().get("notify", True)
    print(f"  notice    {'on' if on else 'off'}: at session start you and the agent are "
          + ("told if Codex is out of date or untested" if on else "not told if Codex is out of date")
          + f" ([doctor] notify = {json.dumps(v)})" + ("" if isinstance(v, bool) else ": not true or false, so on"))
    return bad, advisory, unknown


def _archive() -> list:
    """Whether git could pick up the folders that hold session text."""
    from tilth.loam import crossing
    bad = []
    for key in ("archive", "state"):
        p = tc.path(key)
        why = crossing.tracked(p) if p and p.is_dir() else None
        if why:
            print(f"  {key:7s} NOT PRIVATE  ({why}; Tilth refuses to write there)")
            bad.append(f"{key} not private")
    return bad


def _node_uid() -> int:
    return rotate_codex_home().lstat().st_uid          # the node is whoever runs Codex


def rotate_codex_home() -> Path:
    from tilth.loam import rotate as lr
    return lr.CODEX_HOME


def _groups(uid: int) -> set[int] | None:
    """The node's groups, or None if they cannot be known: a uid with no
    passwd entry can still run with supplementary groups."""
    import pwd
    try:
        pw = pwd.getpwuid(uid)
        return set(os.getgrouplist(pw.pw_name, pw.pw_gid))
    except (KeyError, OSError):
        return None


def _has_acl(q: Path) -> bool:
    """True if q carries a POSIX ACL, or if that cannot be read: an inspection
    error is unknown, and unknown fails closed. Only a
    filesystem that cannot hold extended attributes at all means no ACL."""
    import errno
    try:
        names = os.listxattr(q, follow_symlinks=False)
    except OSError as e:
        return e.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP)
    return any(n in ("system.posix_acl_access", "system.posix_acl_default") for n in names)


def _writable_by(path: Path, uid: int, groups: set[int] | None) -> tuple[Path, str] | None:
    """Where uid can write path or replace its entry, and how: owner, group,
    world, or an ACL this check cannot evaluate. The path
    itself counts with any write bit. A sticky folder above stops replacing an
    entry someone else owns, but not creating a missing one, so it
    guards only when the entry below it exists."""
    import stat
    below_exists = True                               # path itself has no "below"
    for q in [path, *path.parents]:
        try:
            st = q.lstat()
        except FileNotFoundError:
            below_exists = False
            continue
        if st.st_uid == uid:
            return q, "owner"
        if _has_acl(q):
            return q, "an ACL (not evaluated, or unreadable: treated as writable)"
        guarded = q != path and q.is_dir() and st.st_mode & stat.S_ISVTX and below_exists
        below_exists = True
        if guarded:
            continue
        if st.st_mode & stat.S_IWGRP and groups is None:
            return q, "group (the node's groups are unknown: treated as writable)"
        if st.st_mode & stat.S_IWGRP and st.st_gid in groups:
            return q, "group"
        if st.st_mode & stat.S_IWOTH:
            return q, "world"
    return None

