"""A client for `codex app-server`. Imports nothing of Tilth's: `tilth run` needs it before the line is chosen."""
from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path


class AppServer:
    def __init__(self, experimental=False, argv=None):
        command = argv or ["codex", "app-server"]
        self.p = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True, bufsize=1, cwd=Path.home())
        self.n = 0
        self.notifications = []
        # Codex's own default client name, so the new thread looks like any other.
        params = {"clientInfo": {"name": "codex_cli_rs", "version": "1"}}
        if experimental:
            params["capabilities"] = {"experimentalApi": True}
        self.call("initialize", params)
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "initialized"}) + "\n")
        self.p.stdin.flush()

    def call(self, method, params, timeout=60):
        self.n += 1
        rid = self.n
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n")
        self.p.stdin.flush()
        late = threading.Event()
        def stop():                                     # readline() has no deadline of its own: this ends it
            late.set()
            self.p.kill()
        timer = threading.Timer(timeout, stop)
        timer.daemon = True
        timer.start()
        try:
            while True:
                line = self.p.stdout.readline()
                if not line:
                    raise RuntimeError(f"{method}: timed out" if late.is_set() else f"app-server closed during {method}")
                m = json.loads(line)
                if m.get("id") == rid:
                    if "error" in m:
                        raise RuntimeError(f"{method}: {m['error']}")
                    return m["result"]
                if "method" in m:
                    self.notifications.append(m)
        finally:
            timer.cancel()

    def close(self):
        try:
            self.p.stdin.close()
            self.p.wait(timeout=20)
        except Exception:
            self.p.kill()
        finally:
            self.p.stdout.close()
