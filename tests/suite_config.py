"""The suites' own configuration: tilth.config reads tests/suite-config.toml, never
this machine's install. Import this before anything from tilth.

Why: tilth.config reads its file when it is imported (~/.codex/tilth.toml by
default), so without this the settings of whoever runs the tests would reach every
suite and decide what passes.

The live-install guard (liveguard.py) still has to know what is live. live_roots()
is that one deliberate read, done by whoever installs the outermost guard; it is
handed to children in TILTH_LIVE_ROOTS, so a nested guard never opens the config an
outer one refuses.
"""
import os
import sys
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "suite-config.toml"


def _lookup():
    """tilth.config's own lookup, run on the environment as it was before this file."""
    for cand in (os.environ.get("TILTH_CONFIG"),
                 os.environ.get("CODEX_HOME") and Path(os.environ["CODEX_HOME"]) / "tilth.toml",
                 Path.home() / ".codex" / "tilth.toml"):
        if cand and Path(cand).is_file() and Path(cand).resolve() != CONFIG:
            return str(Path(cand).resolve())
    return ""


loaded = sys.modules.get("tilth.config")
if loaded is not None and Path(loaded.SOURCE or "").resolve() != CONFIG:
    raise RuntimeError(f"tilth.config was imported before suite_config, from {loaded.SOURCE or 'defaults'}: "
                       "import suite_config first")

if "TILTH_LIVE_CONFIG" not in os.environ:               # noted, not read, and looked up once: a child inherits it
    os.environ["TILTH_LIVE_CONFIG"] = _lookup()          # (setdefault would stat the config again in every child)
os.environ["TILTH_CONFIG"] = str(CONFIG)


def live_config() -> Path | None:
    v = os.environ.get("TILTH_LIVE_CONFIG")
    return Path(v) if v else None


def live_roots() -> list[str]:
    """What the guard refuses: this machine's config file, the state it names, and any LOAM_STATE override.
    Reads the live config once, here, and never again down the process tree."""
    if os.environ.get("TILTH_LIVE_ROOTS"):
        return os.environ["TILTH_LIVE_ROOTS"].split(os.pathsep)
    from tilth import config as tc
    live = live_config()
    conf = tc._merge(tc.DEFAULTS, tomllib.loads(live.read_text()) if live else {})
    # the configured state AND any LOAM_STATE override: a child may run without the variable and
    # reach the configured path, so neither stands in for the other
    states = [os.path.expanduser(conf["paths"]["state"])] + ([os.environ["LOAM_STATE"]] if os.environ.get("LOAM_STATE") else [])
    roots = list(dict.fromkeys(os.path.realpath(s) for s in states)) + ([os.path.realpath(live)] if live else [])
    os.environ["TILTH_LIVE_ROOTS"] = os.pathsep.join(roots)
    return roots
