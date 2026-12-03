"""Run every loam suite under the live-install guard (liveguard.py), the crossing
suite included: any test that opens the real install's state is refused there
and then, and this exits non-zero naming it."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SUITES = sorted(p.stem for p in HERE.glob("test_*.py"))

if __name__ == "__main__":
    sys.path[:0] = [str(HERE.parent / "src"), str(HERE)]
    import liveguard
    import suite_config                                    # the suites' own config, never this machine's
    roots = suite_config.live_roots()                      # the one deliberate read: what is live here
    with tempfile.TemporaryDirectory() as d:
        g = Path(d)
        path = liveguard.install(g, roots)
        env = {**os.environ, "PYTHONPATH": os.pathsep.join([path, str(HERE.parent / "src")] + ([os.environ["PYTHONPATH"]] if os.environ.get("PYTHONPATH") else []))}
        r = subprocess.run([sys.executable, "-m", "unittest", *(sys.argv[1:] or SUITES)], cwd=HERE, env=env)
        bad = liveguard.refused(g)
    if bad:
        print(f"liveguard refused {len(bad)} open(s) of the live install:\n  " + "\n  ".join(sorted(set(bad))))
    sys.exit(r.returncode or (1 if bad else 0))
