"""The Codex side of a crossing.

A crossing reads Codex's session file, renders the new window as Codex items, delivers
them through Codex's app server and reads the new session file back. Those are the
places where Codex's formats decide anything; this class is where a crossing reaches
them. The rest of loam/crossing.py (lock, snapshot, sandbox, double build, verdict,
prune, timing) does not depend on the host.

It is one concrete adapter. A shared interface waits until a second host gives it a
second use. Every method calls the code that did this before, unchanged.

Deferred, named so it is not lost: crossing.snapshot() still calls rotate.plan on its
frozen copy and records Codex's paths itself; that coupling is not behind this class yet.
"""
from pathlib import Path


class CodexCrossing:
    def __init__(self, lr):
        # lr is the rotate module as the caller has prepared it. In the sealed build that
        # is the module with the build's clock and recorded paths in place, so planning and
        # rendering here see exactly what they saw before.
        self.lr = lr

    def plan(self, rollout: Path) -> dict:
        return self.lr.plan(rollout)

    def render(self, p: dict, body: list, nonce: str, rotated: str, archive_name: str, rollout: Path) -> list:
        return self.lr.window(p, body, nonce, rotated, archive_name, rollout)

    @staticmethod
    def deliver(server, items: list, cwd: str, tm) -> tuple[str, str | None]:
        """Start a new thread and inject the items. Returns its id and the path Codex
        gave for its session file, if any. The server is always closed."""
        srv = server()
        tm.lap("server_start")
        try:
            t = srv.call("thread/start", {"cwd": cwd})["thread"]
            new, new_path = t["id"], t.get("path")
            tm.lap("thread_start")
            srv.call("thread/inject_items", {"threadId": new, "items": items}, timeout=120)
            tm.lap("inject")
        finally:
            srv.close()
            tm.lap("server_close")
        return new, new_path

    def rollout_of(self, new: str, new_path: str | None) -> Path | None:
        """The new thread's session file: the path Codex returned, else the one found on disk."""
        if new_path:
            return Path(new_path)
        return next(self.lr.CODEX_HOME.glob(f"sessions/**/rollout-*{new}.jsonl"), None)

    @staticmethod
    def verify(rollout: Path | None, items: list, nonce: str) -> str | None:
        """None if the new session file holds exactly these items from the header on;
        otherwise why not. No session file is a failure, never a pass."""
        if not rollout:
            return "the new rollout is not on disk"
        from tilth.loam.crossing import read_back
        return read_back(rollout, items, nonce)

    @staticmethod
    def header_text(items: list) -> str:
        """The text of the package's opening developer item, as Codex carries it. Only the
        wire form is decoded here; what the header must say is the audit's to judge."""
        return items[0]["content"][0]["text"] if items and items[0].get("role") == "developer" else ""
