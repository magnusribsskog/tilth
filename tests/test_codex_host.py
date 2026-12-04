"""The checks of Codex (tilth/codex_host.py): is it the latest version, has Tilth been
tested with it, its background server, the folders its sandbox needs, and the user and
home it runs with; and the notice at session start.

The case these checks exist for: an agent was running Codex 0.157.1, 19 stable
releases behind 0.169.0, every way of updating it had stopped working, and nobody
had been told. Every Codex here is a fake: a temp install tree, a fake npm that logs
its calls, a fake /proc. No test reaches the network."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import suite_config  # noqa: F401  (before tilth: the suite never reads this machine's config)

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))

# Stable releases as npm lists them, with the prereleases and
# platform builds npm mixes in: only X.Y.Z counts as a stable release.
STABLE = ["0.155.0", "0.155.1", "0.156.0", "0.156.1", "0.157.0", "0.157.1", "0.158.0", "0.159.0", "0.159.1",
          "0.159.2", "0.159.3", "0.160.0", "0.160.1", "0.161.0", "0.162.0", "0.162.1", "0.163.0", "0.164.0",
          "0.165.0", "0.166.0", "0.167.0", "0.167.1", "0.167.2", "0.168.0", "0.169.0"]
NPM_VIEW = {"dist-tags": {"latest": "0.169.0", "alpha": "0.171.0-alpha.12", "linux-x64": "0.169.0-linux-x64"},
            "versions": STABLE + ["0.169.0-linux-x64", "0.170.0-alpha.4.1", "0.171.0-alpha.12", "0.1.2505172116"]}


def fake_install(root: Path, version: str, npm: dict | None = None, npm_exit: int = 0, npm_sleep: float = 0) -> Path:
    """An npm-style Codex install under root/node: the bin link, the package, the
    vendored binary, and an npm that logs every call to root/npm.log."""
    prefix = root / "node"
    pkg = prefix / "lib/node_modules/@openai/codex"
    (pkg / "bin").mkdir(parents=True)
    (pkg / "package.json").write_text(json.dumps({"name": "@openai/codex", "version": version}))
    js = pkg / "bin/codex.js"
    js.write_text(f'#!/bin/sh\necho "codex-cli {version}"\n'); js.chmod(0o755)
    vendor = pkg / "node_modules/@openai/codex-linux-x64/vendor/x86_64-unknown-linux-musl"
    (vendor / "bin").mkdir(parents=True)
    (vendor / "codex-package.json").write_text(json.dumps({"version": version, "entrypoint": "bin/codex"}))
    shutil.copy("/bin/sh", vendor / "bin/codex")          # a real executable whose name is codex
    b = prefix / "bin"; b.mkdir()
    (b / "codex").symlink_to(js)
    view = root / "npm-view.json"
    view.write_text(json.dumps(npm if npm is not None else NPM_VIEW))
    (b / "npm").write_text(f'#!/bin/sh\necho "$@" >> {root}/npm.log\nsleep {npm_sleep}\n'
                           f'[ {npm_exit} -eq 0 ] && cat {view}\n'
                           f'[ {npm_exit} -eq 0 ] || echo "npm error network ENOTFOUND" >&2\nexit {npm_exit}\n')
    (b / "npm").chmod(0o755)
    return b


def fake_proc(root: Path, procs: list[dict], btime: int = 1_000_000) -> Path:
    """A /proc: stat with btime, and per pid cmdline, status (uid), stat (start ticks), an exe link, environ."""
    tck = os.sysconf("SC_CLK_TCK")
    root.mkdir(parents=True, exist_ok=True)
    (root / "stat").write_text(f"cpu  1 2 3\nbtime {btime}\n")
    for p in procs:
        d = root / str(p["pid"]); d.mkdir()
        (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in p["argv"]) + b"\0")
        (d / "status").write_text(f"Name:\tcodex\nUid:\t{p['uid']}\t{p['uid']}\t{p['uid']}\t{p['uid']}\n")
        ticks = int((p["start"] - btime) * tck)
        rest = ["S", str(p.get("ppid", 1))] + ["0"] * 17 + [str(ticks)] + ["0"] * 10
        (d / "stat").write_text(f"{p['pid']} (codex) " + " ".join(rest) + "\n")
        if p.get("exe"):
            os.symlink(p["exe"], d / "exe")
        if p.get("environ") is not None:
            (d / "environ").write_bytes(b"".join(f"{k}={v}\0".encode() for k, v in p["environ"].items()))
    return root


def release_tree(home: Path, version: str) -> Path:
    rel = home / "packages/app-server-daemon/releases" / f"{version}-x86_64-unknown-linux-musl"
    (rel / "bin").mkdir(parents=True)
    (rel / "codex-package.json").write_text(json.dumps({"version": version}))
    shutil.copy("/bin/sh", rel / "bin/codex")
    return rel


def FEED_EXAMPLE_FRESH() -> dict:
    """The external feed's shape (OPERATOR.md, "The external release feed"), fresh."""
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return {"schema": 1, "channel": "npm", "package": "@openai/codex", "attempt_at": now, "attempt_ok": True,
            "error": None, "ok_at": now, "latest": "0.169.0", "stable": STABLE, "producer": "codex-release-check.py"}


def iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def cache(ok_age_h: float | None, attempt_ok: bool = True, latest: str = "0.169.0", error: str = "") -> dict:
    now = time.time()
    c = {"schema": 1, "channel": "npm", "package": "@openai/codex",
         "attempt_at": iso(now - 3600 * (ok_age_h or 0)), "attempt_ok": attempt_ok, "error": error or None,
         "ok_at": iso(now - 3600 * ok_age_h) if ok_age_h is not None else None,
         "latest": latest if ok_age_h is not None else None, "stable": STABLE if ok_age_h is not None else []}
    return c


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.r = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()


# ---------------------------------------------------------------- the table and the versions

class Table(Tmp):
    def test_support_is_claimed_per_operation_and_only_as_verified(self):
        # A version is listed for an operation only once that operation has been run on
        # it under supervision. 0.157.1 is where the file formats were first read from:
        # history, not support.
        from tilth import codex_host as H
        self.assertFalse(hasattr(H, "TESTED"))
        self.assertEqual(H.SUPPORT["crossing"]["versions"], ("0.169.0", "0.170.0", "0.173.0", "0.174.0"))
        self.assertEqual({op: s["enforced"] for op, s in H.SUPPORT.items()},
                         {"crossing": False})
        self.assertFalse(any("0.157.1" in op["versions"] for op in H.SUPPORT.values()))
        ok, why = H.verdict("crossing", "0.157.1")
        self.assertFalse(ok)
        self.assertIn("not been tested with Codex 0.157.1", why)
        self.assertEqual(H.verdict("crossing", "0.169.0")[0], True)
        self.assertEqual(H.LIVE_OPERATIONS, ("crossing",))
        with self.assertRaises(KeyError):
            H.verdict("no-such-operation", "0.169.0")
        src = (SRC / "tilth/codex_host.py").read_text()
        self.assertNotIn("re-derived", src)

    def test_versions_come_from_the_install_files_not_a_run(self):
        from tilth import codex_host as H
        b = fake_install(self.r, "0.169.0")
        inst = H.install(which=lambda name: str(b / name))
        self.assertEqual(inst["version"], "0.169.0")
        self.assertEqual(inst["channel"], "npm")
        self.assertEqual(Path(inst["npm"]), b / "npm")
        self.assertEqual(inst["owner"], os.getuid())
        vendor = next(self.r.rglob("vendor/*/bin/codex"))
        self.assertEqual(H.package_version(str(vendor))["version"], "0.169.0")
        rel = release_tree(self.r / "codex", "0.160.0")
        self.assertEqual(H.package_version(str(rel / "bin/codex"))["version"], "0.160.0")

    def test_no_codex_is_said(self):
        from tilth import codex_host as H
        self.assertIsNone(H.install(which=lambda name: None)["path"])


# ---------------------------------------------------------------- release freshness (advisory)

class Freshness(Tmp):
    def test_an_old_install_reads_nineteen_behind(self):
        from tilth import codex_host as H
        f = H.freshness("0.157.1", cache(2))
        self.assertEqual(f["state"], "BEHIND")
        self.assertEqual(f["behind"], 19)
        self.assertEqual(f["latest"], "0.169.0")

    def test_no_notice_where_the_latest_version_can_never_be_known(self):
        from unittest import mock
        from tilth import codex_host as H
        with mock.patch.object(H, "read_cache", lambda p: None):
            said = {c: H._freshness_part({"version": "0.169.0", "channel": c}, None, time.time()) for c in ("npm", None, "brew", "standalone")}
        self.assertIn("can't tell", said["npm"])
        self.assertIn("can't tell", said[None])
        self.assertEqual((said["brew"], said["standalone"]), (None, None))

    def test_current_is_said_only_from_a_fresh_successful_lookup(self):
        from tilth import codex_host as H
        self.assertEqual(H.freshness("0.169.0", cache(2))["state"], "CURRENT")
        for c, why in ((None, "no lookup"), (cache(40), "40 h"), (cache(2, attempt_ok=False, error="ENOTFOUND"), "ENOTFOUND"),
                       ({**cache(2), "channel": "brew"}, "brew")):
            f = H.freshness("0.169.0", c)
            self.assertEqual(f["state"], "UNKNOWN", c)
            self.assertIn(why, f["why"])

    def test_malformed_or_future_cache_is_unknown_never_a_crash_or_current(self):
        # What goes wrong without the checks: a list gives AttributeError, a fresh ok row
        # without `latest` a KeyError, and a future ok_at reads as CURRENT.
        from tilth import codex_host as H
        future = time.time() + 86400
        bad = [[], "x", 3, None.__class__.__name__,
               {k: v for k, v in cache(2).items() if k != "latest"},
               {**cache(2), "ok_at": iso(future), "attempt_at": iso(future)},
               {**cache(2), "attempt_ok": "yes"},
               {**cache(2), "latest": "0.169"},
               {**cache(2), "latest": 169},
               {**cache(2), "stable": ["0.158.0", None]},
               {**cache(2), "stable": "0.169.0"},
               {**cache(2), "schema": 2},
               {**cache(2), "ok_at": "yesterday"},
               {**cache(2), "attempt_at": iso(time.time() - 3 * 3600)},   # a success after the last attempt
               ]
        for c in bad:
            f = H.freshness("0.169.0", c)
            self.assertEqual(f["state"], "UNKNOWN", c)
            self.assertTrue(f["why"], c)
        self.assertIn("future", H.freshness("0.169.0", {**cache(2), "ok_at": iso(future), "attempt_at": iso(future)})["why"])
        self.assertEqual(H.freshness("garbage", cache(2))["state"], "UNKNOWN")

    def test_a_failed_lookup_after_a_good_one_is_unknown_and_keeps_the_last_good_answer(self):
        from tilth import codex_host as H
        b = fake_install(self.r, "0.157.1", npm_exit=1)
        path = self.r / "state/codex-release.json"; path.parent.mkdir()
        path.write_text(json.dumps(cache(20)))
        c, err = H.refresh(H.install(which=lambda n: str(b / n)), path, timeout=10)
        self.assertIsNone(err)
        self.assertFalse(c["attempt_ok"])
        self.assertIn("ENOTFOUND", c["error"])
        self.assertEqual(c["latest"], "0.169.0")              # the last success is kept, labelled as such
        f = H.freshness("0.157.1", json.loads(path.read_text()))
        self.assertEqual(f["state"], "UNKNOWN")
        self.assertIn("failed", f["why"])

    def test_refresh_asks_the_installs_own_npm_and_caches_in_tilths_state(self):
        from tilth import codex_host as H
        b = fake_install(self.r, "0.157.1")
        path = self.r / "state/codex-release.json"; path.parent.mkdir()
        c, err = H.refresh(H.install(which=lambda n: str(b / n)), path, timeout=10)
        self.assertIsNone(err)
        self.assertIn("view @openai/codex", (self.r / "npm.log").read_text())
        saved = json.loads(path.read_text())
        self.assertTrue(saved["attempt_ok"])
        self.assertEqual(saved["latest"], "0.169.0")
        self.assertNotIn("0.169.0-linux-x64", saved["stable"])
        self.assertNotIn("0.171.0-alpha.12", saved["stable"])
        self.assertEqual(H.freshness("0.157.1", saved)["behind"], 19)

    def test_the_lookup_is_bounded(self):
        from tilth import codex_host as H
        b = fake_install(self.r, "0.157.1", npm_sleep=5)
        path = self.r / "codex-release.json"
        t = time.monotonic()
        c, _ = H.refresh(H.install(which=lambda n: str(b / n)), path, timeout=1)
        self.assertLess(time.monotonic() - t, 4)
        self.assertFalse(c["attempt_ok"])
        self.assertIn("1 s", c["error"])

    def test_an_unwritable_cache_is_reported_not_raised(self):
        from tilth import codex_host as H
        b = fake_install(self.r, "0.157.1")
        c, err = H.refresh(H.install(which=lambda n: str(b / n)), self.r / "absent/dir/codex-release.json", timeout=10)
        self.assertTrue(c["attempt_ok"])
        self.assertTrue(err)


# ---------------------------------------------------------------- format support (per operation)

class Support(Tmp):
    def test_untested_or_unknown_is_unverified_and_verified_passes(self):
        """An untested or unknown version is UNVERIFIED, a notice, never `blocked`."""
        from tilth import codex_host as H
        tui = [{"pid": 7, "kind": "tui", "version": "0.169.0", "note": "", "uid": 1}]
        for v in ("0.169.0", "0.170.0"):
            s = H.support(v, [dict(tui[0], version=v)])
            self.assertFalse(s["blocked"] or s["unverified"], v)
            self.assertEqual(s["running"]["state"], "OK")
        for v in ("0.171.0", "0.157.1", None):                        # history is not current support
            s = H.support(v, tui)
            self.assertFalse(s["blocked"], v)
            self.assertTrue(s["unverified"], v)
        old = [{"pid": 7, "kind": "tui", "version": None, "note": "an older build", "uid": 1}]
        s = H.support("0.169.0", old)
        self.assertFalse(s["blocked"])
        self.assertTrue(s["unverified"])
        self.assertEqual(s["running"]["state"], "UNVERIFIED")
        self.assertTrue(s["next"]["ok"])                              # kept apart
        self.assertTrue(any("pid 7" in row[0] for row in s["running"]["rows"]))

    def test_fenced_or_invisible_running_is_unknown_never_ok_and_next_launch_stays_separate(self):
        from tilth import codex_host as H
        s = H.support("0.169.0", [], fenced="a private PID namespace whose pid 1 is codex-linux-sandbox")
        self.assertEqual(s["running"]["state"], "UNKNOWN")
        self.assertIn("codex-linux-sandbox", s["running"]["why"])
        self.assertTrue(s["next"]["ok"])
        self.assertFalse(s["blocked"])
        self.assertTrue(s["unknown"])
        s = H.support("0.169.0", [], as_agent=True)                 # run as the agent, and no host of its own visible
        self.assertEqual(s["running"]["state"], "UNKNOWN")
        s = H.support("0.169.0", [])                                 # another user's view, nothing hidden: none running
        self.assertEqual(s["running"]["state"], "NONE")
        self.assertFalse(s["unknown"])

    def test_a_tui_started_before_the_upgrade_runs_an_older_build(self):
        from tilth import codex_host as H
        b = fake_install(self.r, "0.169.0")
        vendor = str(next(self.r.rglob("vendor/*/bin/codex")))
        installed = os.stat(next(self.r.rglob("vendor/*/codex-package.json"))).st_mtime
        proc = fake_proc(self.r / "proc", [
            {"pid": 11, "uid": 4242, "argv": [vendor, "-c", "check_for_update_on_startup=false"], "start": installed - 600},
            {"pid": 12, "uid": 4242, "argv": [vendor, "exec", "resume", "--", "x"], "start": installed + 600},
            {"pid": 13, "uid": 4243, "argv": [vendor], "start": installed + 600},
        ])
        ps = {p["pid"]: p for p in H.processes(uid=4242, proc=proc)}
        self.assertEqual(set(ps), {11, 12})
        self.assertIsNone(ps[11]["version"])
        self.assertIn("older build", ps[11]["note"])
        self.assertEqual(ps[11]["kind"], "tui")
        self.assertEqual(ps[12]["version"], "0.169.0")
        self.assertEqual(ps[12]["kind"], "exec")
        self.assertTrue(H.support("0.169.0", list(ps.values()))["unverified"])

    def test_a_replaced_binary_is_an_older_build_and_a_daemon_says_its_release(self):
        from tilth import codex_host as H
        home = self.r / "codex"
        rel = release_tree(home, "0.160.0")
        b = fake_install(self.r, "0.169.0")
        vendor = str(next(self.r.rglob("vendor/*/bin/codex")))
        now = time.time()
        proc = fake_proc(self.r / "proc", [
            {"pid": 21, "uid": os.getuid(), "argv": [vendor], "start": now, "exe": vendor + " (deleted)",
             "environ": {"CODEX_HOME": str(home)}},
            {"pid": 22, "uid": os.getuid(), "argv": [str(rel / "bin/codex"), "app-server", "--listen", "unix://",
                                                     "--managed-daemon"], "start": now, "exe": str(rel / "bin/codex"),
             "environ": {"CODEX_HOME": str(home)}},
            {"pid": 23, "uid": os.getuid(), "argv": [vendor], "start": now, "exe": vendor,
             "environ": {"HOME": str(self.r / "elsewhere")}},          # another Codex home: not this agent's
        ])
        ps = {p["pid"]: p for p in H.processes(uid=os.getuid(), codex_home=home, proc=proc)}
        self.assertEqual(set(ps), {21, 22})
        self.assertIsNone(ps[21]["version"])
        self.assertIn("replaced", ps[21]["note"])
        self.assertEqual(ps[22]["kind"], "daemon")
        self.assertEqual(ps[22]["version"], "0.160.0")


# ---------------------------------------------------------------- the fence

# What pid 1 is inside Codex 0.169.0's Linux sandbox, as `codex sandbox -- sh -c ...`
# shows it: argv[0] codex-linux-sandbox, its exe the vendored codex.
SANDBOX_PID1 = ["codex-linux-sandbox", "--sandbox-policy-cwd", "/home/user", "--command-cwd", "/home/user",
                "--permission-profile", '{"type":"managed","file_system":{"type":"restricted","entries":[]},'
                '"network":"restricted"}', "--apply-seccomp-then-exec", "--", "python3", "-m", "tilth", "doctor", "--codex"]


class Fence(Tmp):
    def fenced_proc(self, home):
        fake_install(self.r, "0.169.0")
        vendor = str(next(self.r.rglob("vendor/*/bin/codex")))
        return fake_proc(self.r / "proc", [
            {"pid": 1, "uid": os.getuid(), "argv": SANDBOX_PID1, "start": time.time() - 60, "exe": vendor,
             "environ": {"CODEX_HOME": str(home), "CODEX_SANDBOX_NETWORK_DISABLED": "1"}},
            {"pid": 2, "uid": os.getuid(), "argv": ["python3", "-m", "tilth", "doctor"], "start": time.time(),
             "exe": "/usr/bin/python3", "environ": {"CODEX_HOME": str(home)}}])

    def test_the_sandbox_helper_is_not_a_codex_host(self):
        from tilth import codex_host as H
        home = self.r / "codex"; home.mkdir()
        self.assertEqual(H.processes(uid=os.getuid(), codex_home=home, proc=self.fenced_proc(home)), [])

    def test_the_fence_is_told_by_pid_1_or_the_sandbox_environment(self):
        from tilth import codex_host as H
        home = self.r / "codex"; home.mkdir()
        self.assertIn("codex-linux-sandbox", H.fence(proc=self.fenced_proc(home), env={}))
        host = fake_proc(self.r / "hostproc", [{"pid": 1, "uid": 0, "argv": ["/init"], "start": 1_000_100}])
        self.assertIsNone(H.fence(proc=host, env={}))                 # WSL: pid 1 is /init, not a fence
        self.assertIn("CODEX_SANDBOX_NETWORK_DISABLED", H.fence(proc=host, env={"CODEX_SANDBOX_NETWORK_DISABLED": "1"}))

    def test_a_fenced_daemon_is_unknown_never_none_and_never_a_fault(self):
        from tilth import codex_host as H
        home = self.r / "codex"
        (home / "app-server-daemon").mkdir(parents=True)
        (home / "app-server-daemon/daemon.pid").write_text(json.dumps({"pid": 999999, "processIdentity": {"bootId": "b"}}))
        d = H.daemon(home, [], boot_id="b", fenced="a private PID namespace")
        self.assertIn("UNKNOWN", d["mode"])
        self.assertIsNone(d["fault"])

    def test_doctor_inside_the_fence_says_unknown_from_here(self):
        home = self.r / "codex"; home.mkdir()
        proc = self.fenced_proc(home)
        (self.r / "tilth.toml").write_text(f'[paths]\nstate = "{self.r}/state"\n')
        code = ("import sys; from pathlib import Path; from tilth import codex_host as H\n"
                f"H.PROC = Path({str(proc)!r})\nfrom tilth import doctor\nsys.exit(doctor.main(['--codex', '--offline']))")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
                           env={"PATH": f"{self.r}/node/bin:/usr/bin:/bin", "HOME": str(self.r), "CODEX_HOME": str(home),
                                "TILTH_CONFIG": str(self.r / "tilth.toml"), "CODEX_SANDBOX_NETWORK_DISABLED": "1",
                                "PYTHONPATH": os.pathsep.join(filter(None, [os.environ.get("PYTHONPATH"), str(SRC)]))})
        out = r.stdout
        self.assertIn("running   UNKNOWN from here", out, r.stderr)
        self.assertIn("Some checks are not possible here", out)
        self.assertNotIn("running   pid 1", out)
        self.assertIn("next: OK", out)
        self.assertIn("running: UNKNOWN from here", out)
        self.assertNotIn("every Codex this agent runs", out)
        self.assertIn("server    UNKNOWN from here", out)
        self.assertNotIn("no Codex running", out)
        self.assertIn("Could not be checked from here:", out)


# ---------------------------------------------------------------- the daemon link

class Daemon(Tmp):
    def setUp(self):
        super().setUp()
        self.home = self.r / "codex"
        self.pkg = self.home / "packages/app-server-daemon"

    def link(self, target):
        self.pkg.mkdir(parents=True, exist_ok=True)
        (self.pkg / "current").symlink_to(target)
        (self.pkg / "auto-update-version").write_text("0.160.0-x86_64-unknown-linux-musl\n")

    def test_a_link_inside_its_own_home_is_fine(self):
        from tilth import codex_host as H
        rel = release_tree(self.home, "0.169.0")
        self.link(rel)
        d = H.daemon(self.home, [], boot_id="b")
        self.assertIsNone(d["fault"])
        self.assertEqual(d["version"], "0.169.0")

    def test_a_link_into_another_home_is_a_fault(self):
        from tilth import codex_host as H
        other = release_tree(self.r / "other-codex", "0.160.0")
        self.link(other)
        d = H.daemon(self.home, [], boot_id="b")
        self.assertIn("outside", d["fault"])
        self.assertIn("0.160.0", d["auto"])

    def test_an_updater_behind_the_install_is_said(self):
        from tilth import codex_host as H
        self.link(self.r / "gone")
        note = H.daemon(self.home, [], boot_id="b", installed="0.169.0")["auto_note"]
        self.assertIn("older than the installed 0.169.0", note)
        self.assertIn("harmless", note)
        self.assertNotIn("not following", note)
        self.assertEqual(H.daemon(self.home, [], boot_id="b", installed="0.160.0")["auto_note"], "")

    def test_a_dangling_link_is_a_fault(self):
        from tilth import codex_host as H
        self.link(self.r / "gone/releases/0.160.0-x86_64-unknown-linux-musl")
        self.assertIn("doesn't exist", H.daemon(self.home, [], boot_id="b")["fault"])

    def test_unsearchable_daemon_target_is_unknown_even_with_a_running_daemon(self):
        from unittest import mock
        from tilth import codex_host as H
        target = release_tree(self.home, "0.169.0")
        self.link(target)
        original_stat = os.stat

        def restricted_stat(path, *args, **kwargs):
            if path == target:
                raise PermissionError(13, "Permission denied", str(path))
            return original_stat(path, *args, **kwargs)

        live = [{"pid": 5, "kind": "daemon", "version": "0.169.0"}]
        with mock.patch.object(os, "stat", restricted_stat):
            for fence in (None, "a Codex tool sandbox"):
                with self.subTest(fenced=fence):
                    d = H.daemon(self.home, live, boot_id="b", fenced=fence)
                    self.assertIn("UNVERIFIED", d["link"])
                    self.assertIn("Permission denied", d["link"])
                    self.assertIsNone(d["fault"])

    def test_missing_daemon_target_from_inside_the_fence_is_unverified(self):
        from tilth import codex_host as H
        self.link(self.pkg / "releases/0.169.0-x86_64-unknown-linux-musl")
        d = H.daemon(self.home, [], boot_id="b", fenced="a Codex tool sandbox")
        self.assertIn("UNVERIFIED", d["link"])
        self.assertIsNone(d["fault"])

    def test_no_link_is_only_a_finding_where_a_daemon_should_be_live(self):
        from tilth import codex_host as H
        tui = [{"pid": 5, "kind": "tui", "version": "0.169.0", "note": "", "uid": 1}]
        d = H.daemon(self.home, tui, boot_id="b")
        self.assertIsNone(d["fault"])
        self.assertIn("not used", d["mode"])
        (self.home / "app-server-daemon").mkdir(parents=True)
        (self.home / "app-server-daemon/daemon.pid").write_text(json.dumps(
            {"pid": 999999, "processIdentity": {"bootId": "b"}}))
        d = H.daemon(self.home, tui, boot_id="b")
        self.assertIn("not running", d["fault"])
        d = H.daemon(self.home, tui, boot_id="another-boot")   # a pid file from an earlier boot expects nothing
        self.assertIsNone(d["fault"])

    def test_a_running_daemon_is_told_apart(self):
        from tilth import codex_host as H
        rel = release_tree(self.home, "0.169.0")
        self.link(rel)
        d = H.daemon(self.home, [{"pid": 9, "kind": "daemon", "version": "0.169.0", "note": "", "uid": 1}], boot_id="b")
        self.assertIn("daemon", d["mode"])
        self.assertIn("pid 9", d["mode"])


# ---------------------------------------------------------------- sandbox mask points

class Masks(Tmp):
    def rollout(self, home: Path, roots: list[str], cwd: str):
        f = home / "sessions/2026/11/17/rollout-2026-11-17T19-58-00-01a1eadf-8735-73f3-8aaa-9538d4614c4d.jsonl"
        f.parent.mkdir(parents=True)
        tc = {"type": "turn_context", "payload": {"cwd": cwd, "sandbox_policy": {
            "type": "workspace-write", "writable_roots": roots, "exclude_slash_tmp": True}}}
        f.write_text(json.dumps({"type": "session_meta", "payload": {}}) + "\n" + json.dumps(tc) + "\n")

    def test_roots_come_from_the_thread_then_codex_config_then_tilth_config(self):
        from tilth import codex_host as H
        home = self.r / "codex"; home.mkdir()
        roots, src, notes = H.writable_roots(home, declared=["/declared"])
        self.assertEqual((roots, src.split(" ")[0]), (["/declared"], "tilth.toml"))
        (home / "config.toml").write_text('[sandbox_workspace_write]\nwritable_roots = ["/from-config"]\n')
        roots, src, notes = H.writable_roots(home, declared=["/declared"])
        self.assertIn("/from-config", roots)
        self.assertIn("config.toml", src)
        self.rollout(home, ["/a", "/b"], "/cwd")
        roots, src, notes = H.writable_roots(home, declared=["/declared"])
        self.assertEqual(roots, ["/a", "/b", "/cwd"])
        self.assertIn("session", src)
        self.assertIn("works in", notes["/cwd"])

    def test_nothing_readable_is_said(self):
        from tilth import codex_host as H
        roots, src, notes = H.writable_roots(self.r / "nowhere", declared=[])
        self.assertIsNone(roots)
        self.assertIn("unknown", src)

    def test_a_root_the_agent_cannot_write_needs_every_mask_point(self):
        from tilth import codex_host as H
        theirs, open_, fixed = self.r / "theirs", self.r / "open", self.r / "fixed"
        for d in (theirs, open_, fixed):
            d.mkdir()
        for m in H.MASKS:
            (fixed / m).mkdir()
        theirs.chmod(0o755); fixed.chmod(0o755); open_.chmod(0o777)
        rows = {Path(r["root"]).name: r for r in H.mask_points([str(theirs), str(open_), str(fixed)], 4242, set())}
        self.assertEqual(rows["theirs"]["missing"], [".aws", ".azure", ".ssh"])
        self.assertIs(rows["theirs"]["can_create"], False)
        self.assertTrue(rows["theirs"]["fault"])
        self.assertFalse(rows["open"]["fault"])                 # bwrap can make them itself
        self.assertFalse(rows["fixed"]["fault"])                # the fix: the folders made in advance
        self.assertEqual(rows["fixed"]["missing"], [])

    def test_host_permissions_decide_never_a_fenced_access_probe(self):
        # Inside the sandbox os.access said no on a folder its owner can write
        # (`codex sandbox`: os.access("/home/user", W_OK) was False, mode 0o40755).
        from unittest import mock
        from tilth import codex_host as H
        mine = self.r / "home"; mine.mkdir(); mine.chmod(0o750)
        with mock.patch("os.access", return_value=False):
            row = H.mask_points([str(mine)], os.getuid(), {os.getgid()})[0]
        self.assertIs(row["can_create"], True)
        self.assertEqual(row["status"], "ok")

    def test_inside_a_fence_the_probe_is_limited_never_a_fault_or_a_pass(self):
        from tilth import codex_host as H
        theirs = self.r / "theirs"; theirs.mkdir(); theirs.chmod(0o755)
        fixed = self.r / "fixed"; fixed.mkdir()
        for m in H.MASKS:
            (fixed / m).mkdir()
        rows = H.mask_points([str(theirs), str(fixed)], 4242, set(), fenced="a Codex tool sandbox")
        self.assertEqual([r["status"] for r in rows], ["limited", "limited"])
        self.assertFalse(any(r["fault"] for r in rows))

    @unittest.skipUnless(shutil.which("setfacl"), "setfacl not installed")
    def test_an_acl_grant_counts(self):
        from tilth import codex_host as H
        d = self.r / "acl"; d.mkdir(); d.chmod(0o755)
        if subprocess.run(["setfacl", "-m", "u:4242:rwx", str(d)], capture_output=True).returncode:
            self.skipTest("this filesystem takes no ACL")
        self.assertIs(H.mask_points([str(d)], 4242, set())[0]["can_create"], True)
        self.assertIs(H.mask_points([str(d)], 4243, set())[0]["can_create"], False)


# ---------------------------------------------------------------- the launch's uid and home

class Identity(Tmp):
    def test_a_launch_as_another_user_is_flagged(self):
        from tilth import codex_host as H
        agent = {"uid": 4242, "user": "node", "codex_home": "/home/node/.codex", "source": "declared"}
        launch = {"uid": os.getuid(), "user": "me", "codex_home": "/home/me/.codex", "home": "/home/me"}
        ok, text = H.identity(agent, launch)
        self.assertIs(ok, False)
        self.assertIn("uid 4242", text)
        self.assertIn("/home/me/.codex", text)
        ok, _ = H.identity(agent, {**launch, "uid": 4242, "codex_home": "/home/node/.codex"})
        self.assertIs(ok, True)
        ok, text = H.identity(agent, {**launch, "uid": 4242})
        self.assertIs(ok, False)
        self.assertIn("CODEX_HOME", text)

    def test_an_owner_that_reads_as_the_overflow_uid_is_not_the_agent(self):
        # Inside `codex sandbox`, another user's Codex home is owned by uid 65534
        # (unmapped in the sandbox's user namespace): that is the fence, not the agent.
        from unittest import mock
        from tilth import codex_host as H
        home = self.r / "codex"; home.mkdir()
        with mock.patch.object(H, "doctor_conf", return_value={"agent_codex_home": str(home)}), \
                mock.patch.object(H, "_overflow_uid", return_value=os.getuid()):
            a = H.agent()
        self.assertIsNone(a["uid"])
        self.assertIn("owner can't be seen", a["source"])
        ok, text = H.identity(a, {"uid": os.getuid(), "user": "me", "codex_home": str(home), "home": str(self.r)})
        self.assertIsNone(ok)
        self.assertIn("CODEX_HOME matches", text)
        self.assertIn("agent's uid is unknown", text)
        ok, text = H.identity(a, {"uid": os.getuid(), "user": "me", "codex_home": str(self.r / "other")})
        self.assertIs(ok, False)
        self.assertIn("CODEX_HOME", text)

    def test_a_matching_uid_with_an_unknown_home_is_unverified(self):
        from tilth import codex_host as H
        launch = {"uid": 4242, "user": "node", "codex_home": "/home/node/.codex"}
        agent = {"uid": 4242, "codex_home": None, "source": "no known home"}
        ok, text = H.identity(agent, launch)
        self.assertIsNone(ok)
        self.assertIn("uid 4242 matches", text)
        self.assertIn("agent's CODEX_HOME is unknown", text)
        ok, _ = H.identity({**agent, "uid": 4243}, launch)
        self.assertIs(ok, False)

    def test_the_agent_is_derived_from_the_codex_home_holding_tilth_toml(self):
        home = self.r / "codex"; (home / "sessions").mkdir(parents=True)
        (home / "tilth.toml").write_text("")
        code = ("import json; from tilth import codex_host as H; print(json.dumps(H.agent()))")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                           env={"PATH": os.environ["PATH"], "HOME": str(self.r), "TILTH_CONFIG": str(home / "tilth.toml"),
                                "PYTHONPATH": os.pathsep.join(filter(None, [os.environ.get("PYTHONPATH"), str(SRC)]))})
        a = json.loads(r.stdout)
        self.assertEqual(a["codex_home"], str(home))
        self.assertEqual(a["uid"], os.getuid())


# ---------------------------------------------------------------- doctor, end to end

class Doctor(Tmp):
    def setUp(self):
        super().setUp()
        self.home = self.r / "codex"; self.home.mkdir()
        self.state = self.r / "state"; self.state.mkdir()

    def env(self, version="0.157.1", conf="", **npm):
        b = fake_install(self.r, version, **npm)
        (self.r / "tilth.toml").write_text(f'[paths]\nstate = "{self.state}"\n{conf}')
        return {"PATH": f"{b}:/usr/bin:/bin", "HOME": str(self.r), "CODEX_HOME": str(self.home),
                "TILTH_CONFIG": str(self.r / "tilth.toml"), "PYTHONUSERBASE": __import__("site").getuserbase(),
                "PYTHONPATH": os.pathsep.join(filter(None, [os.environ.get("PYTHONPATH"), str(SRC)]))}

    def doctor(self, env, *args):
        return subprocess.run([sys.executable, "-m", "tilth", "doctor", *args], env=env, capture_output=True,
                              text=True, timeout=120)

    def test_doctor_prints_every_check_and_keeps_the_two_results_apart(self):
        env = self.env("0.157.1")
        (self.state / "codex-release.json").write_text(json.dumps(cache(2)))
        out = self.doctor(env, "--codex").stdout
        fresh, support = out.split("\nCodex version\n")[1].split("Codex versions Tilth has been tested with")
        self.assertIn("0.157.1", fresh)
        self.assertIn("BEHIND: 19 stable releases behind 0.169.0", fresh)
        self.assertRegex(fresh, r"last ok   \S+ \S+ \(2 h ago\): latest stable 0.169.0")
        self.assertIn("npm", fresh)
        self.assertIn("crossings: 0.169.0", support)
        self.assertIn("next: UNVERIFIED", support)
        for line in ("here", "agent", "same\\?", "server", "folders", "notice"):
            self.assertRegex(out, rf"\n  {line}\s", line)
        self.assertNotIn("npm.log", os.listdir(self.r))         # a fresh cache: no lookup

    def test_an_old_or_untested_codex_is_not_a_problem(self):
        env = self.env("0.171.0")
        (self.state / "codex-release.json").write_text(json.dumps(cache(2, latest="0.171.0")))
        r = self.doctor(env, "--codex")
        self.assertIn("next: UNVERIFIED", r.stdout)
        self.assertNotIn("Needs attention", r.stdout)
        self.assertIn("not been tested with Codex 0.171.0", r.stdout.split("Good to know:")[-1])
        self.assertEqual(r.returncode, 0)
        env = self.env_again("0.169.0")
        (self.state / "codex-release.json").write_text(json.dumps(cache(2, latest="0.170.0")))
        r = self.doctor(env, "--codex")
        self.assertIn("BEHIND", r.stdout)
        self.assertNotIn("Needs attention", r.stdout)
        self.assertIn("Good to know: Codex 0.169.0 is", r.stdout)
        self.assertEqual(r.returncode, 0)

    def test_supported_current_with_an_unverified_latest_says_what_upgrading_means(self):
        """Installed 0.170.0 (tested), and a fresh feed naming 0.171.0 (not yet
        tested). Exit 0, and the BEHIND line must not say that upgrading blocks anything."""
        env = self.env("0.170.0")
        feed = dict(cache(2, latest="0.171.0"))
        feed["stable"] = STABLE + ["0.170.0", "0.171.0"]              # so the count is exercised
        (self.state / "codex-release.json").write_text(json.dumps(feed))
        r = self.doctor(env, "--codex", "--offline")
        fresh = [l for l in r.stdout.splitlines() if "result    BEHIND" in l]
        self.assertEqual(len(fresh), 1, r.stdout)
        self.assertIn("BEHIND: 1 stable release behind 0.171.0", fresh[0])
        self.assertIn("Tilth has not been tested with 0.171.0 yet", fresh[0])
        self.assertNotIn("block", fresh[0].lower())
        self.assertIn("next: OK", r.stdout)
        self.assertNotIn("Needs attention", r.stdout)
        self.assertEqual(r.returncode, 0)

    def env_again(self, version):
        shutil.rmtree(self.r / "node")
        return self.env(version)

    def test_a_stale_cache_is_refreshed_by_doctor_and_offline_says_unknown(self):
        env = self.env("0.157.1")
        (self.state / "codex-release.json").write_text(json.dumps(cache(40)))
        out = self.doctor(env, "--codex", "--offline").stdout
        self.assertIn("result    UNKNOWN", out)
        self.assertFalse((self.r / "npm.log").exists())
        out = self.doctor(env, "--codex").stdout
        self.assertTrue((self.r / "npm.log").exists())
        self.assertIn("BEHIND: 19", out)
        self.assertTrue(json.loads((self.state / "codex-release.json").read_text())["attempt_ok"])

    def test_a_failed_lookup_is_unknown_never_current(self):
        env = self.env("0.169.0", npm_exit=1)
        out = self.doctor(env, "--codex").stdout
        self.assertIn("result    UNKNOWN", out)
        self.assertIn("ENOTFOUND", out)
        self.assertNotIn("CURRENT", out)

    def test_malformed_cache_does_not_break_doctor(self):
        env = self.env("0.169.0")
        for doc in ([], {k: v for k, v in cache(2).items() if k != "latest"},
                    {**cache(2), "ok_at": iso(time.time() + 86400), "attempt_at": iso(time.time() + 86400)}):
            (self.state / "codex-release.json").write_text(json.dumps(doc))
            r = self.doctor(env, "--codex", "--offline")
            self.assertNotIn("Traceback", r.stderr)
            self.assertIn("result    UNKNOWN", r.stdout)
            self.assertNotIn("CURRENT", r.stdout)
        (self.state / "codex-release.json").write_text("{not json")
        r = self.doctor(env, "--codex", "--offline")
        self.assertIn("result    UNKNOWN", r.stdout)

    def test_an_external_feed_is_read_only_never_looked_up_or_written(self):
        feed = self.r / "feed/codex-release.json"; feed.parent.mkdir()
        env = self.env("0.169.0", conf=f'[doctor]\nrelease_feed = "{feed}"\n')
        out = self.doctor(env, "--codex").stdout                      # missing: UNKNOWN, not created
        self.assertIn("result    UNKNOWN", out)
        self.assertIn("release_feed", out)
        self.assertFalse(feed.exists())
        feed.write_text(json.dumps(cache(40))); feed.chmod(0o444)
        before = feed.read_bytes(), feed.stat().st_mtime
        out = self.doctor(env, "--codex").stdout                      # stale: UNKNOWN, with its age, still untouched
        self.assertIn("result    UNKNOWN", out)
        self.assertIn("40 h", out)
        self.assertEqual((feed.read_bytes(), feed.stat().st_mtime), before)
        self.assertFalse((self.r / "npm.log").exists())
        self.assertFalse((self.state / "codex-release.json").exists())
        feed.chmod(0o644); feed.write_text(json.dumps(FEED_EXAMPLE_FRESH()))
        out = self.doctor(env, "--codex").stdout                      # the documented shape reads
        self.assertIn("CURRENT", out)
        self.assertFalse((self.r / "npm.log").exists())

    def test_the_full_doctor_has_the_codex_sections_too(self):
        env = self.env("0.169.0")
        (self.state / "codex-release.json").write_text(json.dumps(cache(2)))
        out = self.doctor(env).stdout
        self.assertIn("Codex versions Tilth has been tested with", out)
        self.assertIn("with `tilth run`: Tilth moves the work to a new window", out)


# ---------------------------------------------------------------- the session-start notice

class Notice(Tmp):
    def setUp(self):
        super().setUp()
        self.state = self.r / "state"; self.state.mkdir()

    def hook(self, version="0.157.1", conf="", cache_doc=None, via=None):
        b = fake_install(self.r, version)
        (self.r / "tilth.toml").write_text(f'[paths]\nstate = "{self.state}"\n{conf}')
        if cache_doc is not None:
            (self.state / "codex-release.json").write_text(json.dumps(cache_doc))
        env = {"PATH": f"{b}:/usr/bin:/bin", "HOME": str(self.r), "CODEX_HOME": str(self.r / "codex"),
               "TILTH_CONFIG": str(self.r / "tilth.toml"), "PYTHONUSERBASE": __import__("site").getuserbase(),
               "PYTHONPATH": os.pathsep.join(filter(None, [os.environ.get("PYTHONPATH"), str(SRC)]))}
        cmd = [sys.executable, "-m", "tilth", "codex-hook", "entry"]
        if via:                                   # run the hook as a child of a process named codex
            cmd = [via, "-c", " ".join(cmd) + "; true"]
        t = time.monotonic()
        r = subprocess.run(cmd, input=json.dumps({"source": "startup"}), env=env, capture_output=True,
                           text=True, timeout=60)
        self.elapsed = time.monotonic() - t
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout) if r.stdout.strip() else {}

    def test_being_behind_is_shown_to_the_human_and_the_agent(self):
        out = self.hook("0.157.1", cache_doc=cache(2))
        human = out["systemMessage"]
        self.assertIn("19 stable releases behind 0.169.0", human)
        self.assertIn("tilth doctor", human)
        self.assertIn("19 stable releases behind", out["hookSpecificOutput"]["additionalContext"])
        self.assertFalse((self.r / "npm.log").exists())          # a hook never looks anything up
        self.assertLess(self.elapsed, 3.0)

    def test_the_agents_copy_comes_after_its_entry_so_a_context_limit_cuts_the_notice_first(self):
        (self.r / "ENTRY.md").write_text("You are Node.")
        out = self.hook("0.157.1", conf=f'entry = "{self.r}/ENTRY.md"\n', cache_doc=cache(2))
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertLess(ctx.index("You are Node."), ctx.index("=== Codex version ==="))

    def test_unknown_is_said_and_never_looked_up_from_the_hook(self):
        out = self.hook("0.169.0", cache_doc=cache(40))
        self.assertIn("can't tell whether", out["systemMessage"])
        self.assertFalse((self.r / "npm.log").exists())
        out = self.hook_again("0.169.0", cache_doc=None)
        self.assertIn("can't tell whether", out["systemMessage"])

    def hook_again(self, version, **kw):
        shutil.rmtree(self.r / "node")
        (self.state / "codex-release.json").unlink(missing_ok=True)
        return self.hook(version, **kw)

    def test_current_and_tested_says_nothing(self):
        self.assertEqual(self.hook("0.169.0", cache_doc=cache(2)), {})

    def test_the_running_codex_is_the_one_checked(self):
        b = fake_install(self.r / "other", "0.171.0")
        running = next((self.r / "other").rglob("vendor/*/bin/codex"))
        out = self.hook("0.169.0", cache_doc=cache(2, latest="0.171.0"), via=str(running))
        self.assertIn("It should still work", out["systemMessage"])
        self.assertIn("0.171.0", out["systemMessage"])

    def test_a_malformed_cache_still_says_unknown_and_never_silences_support(self):
        out = self.hook("0.169.0", cache_doc=[])
        self.assertIn("can't tell whether", out["systemMessage"])
        shutil.rmtree(self.r / "node")
        b = fake_install(self.r / "other", "0.171.0")
        running = next((self.r / "other").rglob("vendor/*/bin/codex"))
        out = self.hook("0.169.0", cache_doc={k: v for k, v in cache(2).items() if k != "latest"}, via=str(running))
        self.assertIn("not been tested with Codex 0.171.0", out["systemMessage"])
        self.assertIn("can't tell whether", out["systemMessage"])

    def test_notify_false_silences_it(self):
        self.assertEqual(self.hook("0.157.1", conf="[doctor]\nnotify = false\n", cache_doc=cache(2)), {})


if __name__ == "__main__":
    unittest.main()
