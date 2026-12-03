"""A guard for the tests: refuse, from inside Python, any open under the live
install's state, in this process and every child it starts; and any spawn of
an npm that is not a test's own fake under the temp directory (the network).

Why it exists: a test once started a detached background job that inherited the
real environment and opened the live install's files. A guard that merely logged
would let a write happen first, so this one records the attempt and then raises
PermissionError before the open completes. Scope: Python processes only. Native
children (git, the Codex app-server) are not instrumented; what keeps them off
the live install is their cwd and CODEX_HOME, not this guard.

    install(directory, live_roots) -> PYTHONPATH entry
writes directory/liveguard_hook.py and a sitecustomize loader; put it on PYTHONPATH. Children get it
prepended to theirs, so guards nest. Refusals land in directory/refused.log.
"""
from __future__ import annotations

import os
from pathlib import Path

HOOK = r'''
import os, sys, subprocess
LIVE = tuple({live!r})
HERE = {here!r}
# a deliberate canary (LIVEGUARD_CANARY) is refused all the same, but logged apart from leaks
LOG = os.path.join(HERE, "canary.log" if os.environ.get("LIVEGUARD_CANARY") else "refused.log")
def _guard(ev, args):
    if ev == "open" and args and isinstance(args[0], (str, bytes, os.PathLike)):
        # resolved, not merely absolute: a symlinked file or parent must not alias its
        # way past the roots; realpath also resolves the existing
        # part of a target that doesn't exist yet
        p = os.path.realpath(os.fsdecode(args[0]))
        if any(p == r or p.startswith(r + "/") for r in LIVE):
            with open(LOG, "a") as f:
                f.write(f"{{os.getpid()}} {{p}}\n")
            raise PermissionError(f"liveguard: {{p}} is the live install")
# No test reaches the network through npm (the Codex release lookup):
# an npm that is not a test's own fake under the temp directory is refused.
import tempfile as _tf
_TMP = os.path.realpath(_tf.gettempdir())
def _no_npm(ev, args):
    if ev == "subprocess.Popen" and args:
        exe = args[1][0] if isinstance(args[1], (list, tuple)) and args[1] else args[0]
        if isinstance(exe, (str, bytes, os.PathLike)) and os.path.basename(os.fsdecode(exe)) == "npm":
            exe = os.fsdecode(exe)
            if os.sep not in exe:
                import shutil as _sh
                exe = _sh.which(exe, path=(args[3] or os.environ).get("PATH") if isinstance(args[3], dict) else None) or exe
            real = os.path.realpath(exe)
            if not real.startswith(_TMP + "/"):
                with open(os.path.join(HERE, "refused.log"), "a") as f:
                    f.write(f"{{os.getpid()}} npm {{real}} (a real npm: the network)\n")
                raise PermissionError(f"liveguard: {{real}} is a real npm")
sys.addaudithook(_guard)
sys.addaudithook(_no_npm)
_init = subprocess.Popen.__init__
def _child(self, args, *a, **k):
    if k.get("env") is not None:
        env = dict(k["env"])
        env["PYTHONPATH"] = HERE + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        k["env"] = env
    return _init(self, args, *a, **k)
subprocess.Popen.__init__ = _child
'''


# Python imports only the FIRST sitecustomize on the path, so nested guards would
# silently drop all but one (run.py's guard around a test's own, say). Each
# guard's hook therefore has its own file, and every sitecustomize is a loader
# that runs every guard hook on the path.
LOADER = r'''
import os, sys
_seen = set()
for _d in os.environ.get("PYTHONPATH", "").split(os.pathsep):
    _h = os.path.join(_d, "liveguard_hook.py")
    if _d and _d not in _seen and os.path.isfile(_h):
        _seen.add(_d)
        exec(compile(open(_h).read(), _h, "exec"), {"__name__": "liveguard_hook"})
'''


def install(directory: Path, live_roots: list[str]) -> str:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "liveguard_hook.py").write_text(HOOK.format(live=[os.path.realpath(r) for r in live_roots],
                                                             here=str(directory)))
    (directory / "sitecustomize.py").write_text(LOADER)
    return str(directory)


def refused(directory: Path) -> list[str]:
    f = directory / "refused.log"
    return f.read_text().splitlines() if f.exists() else []


def canaries(directory: Path) -> list[str]:
    f = directory / "canary.log"
    return f.read_text().splitlines() if f.exists() else []
