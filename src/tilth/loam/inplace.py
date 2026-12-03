"""`tilth loam inplace`: rebuild a thread's window inside the same thread.

Only by hand, through the socket of Codex's app-server. The caller names the exact
session file (rollout) and socket; no running thread is chosen automatically.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import shutil
import time
from pathlib import Path

from websockets.sync.client import unix_connect

from tilth.loam import rotate as loam


class Server:
    def __init__(self, socket: Path):
        self.ws = unix_connect(path=str(socket), uri="ws://localhost/", open_timeout=8)
        self.n = 0
        self.call("initialize", {
            "clientInfo": {"name": "codex_cli_rs", "version": "1"},
            "capabilities": {"experimentalApi": True},
        }, timeout=8)
        self.ws.send(json.dumps({"jsonrpc": "2.0", "method": "initialized"}))

    def call(self, method: str, params: dict, timeout: float = 30) -> dict:
        self.n += 1
        rid = self.n
        self.ws.send(json.dumps({"jsonrpc": "2.0", "id": rid,
                                 "method": method, "params": params}))
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"{method}: timed out")
            message = json.loads(self.ws.recv(timeout=remaining))
            if message.get("id") != rid:
                continue
            if "error" in message:
                raise RuntimeError(f"{method}: {message['error']}")
            return message["result"]

    def close(self) -> None:
        self.ws.close()


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def safe_socket(socket: Path) -> Path:
    expected = loam.CODEX_HOME / "app-server-control" / "app-server-control.sock"
    if socket.resolve() != expected.resolve() or not expected.is_socket():
        raise RuntimeError(f"socket must be the control socket under {loam.CODEX_HOME}")
    return expected


def safe_rollout(path: Path) -> Path:
    path = path.resolve(strict=True)
    if not path.is_relative_to((loam.CODEX_HOME / "sessions").resolve()):
        raise RuntimeError("rollout must be inside the selected CODEX_HOME/sessions")
    return path


def active(server: Server, thread: str) -> Path:
    data = server.call("thread/read", {"threadId": thread})["thread"]
    if data["id"] != thread or data.get("historyMode") != "paginated":
        raise RuntimeError("thread identity or paginated history mode changed")
    return safe_rollout(Path(data["path"]))


def boundaries(server: Server, thread: str) -> tuple[str, str]:
    def one(direction: str) -> dict:
        page = server.call("thread/turns/list", {
            "threadId": thread, "limit": 1, "sortDirection": direction,
        })
        if not page["data"]:
            raise RuntimeError("thread has no turns to revert before")
        return page["data"][0]
    first, last = one("asc"), one("desc")
    if last["status"] == "inProgress":
        raise RuntimeError("thread has a turn in progress")
    return first["id"], last["id"]


def response_items(path: Path) -> list[dict]:
    raw = []
    with path.open() as stream:
        for line in stream:
            event = json.loads(line)
            if event.get("type") == "response_item":
                raw.append((0, event["payload"]))
    paired = loam.paired(raw)
    non_reasoning = [it for _, it in raw if it.get("type") != "reasoning"]
    safe = [loam.clean(it) for _, it in paired if it.get("type") != "reasoning"]
    if len(safe) != len(non_reasoning):
        raise RuntimeError("original rollout has unpaired tool items; automatic restore would be incomplete")
    return safe


def save(receipt: Path, data: dict) -> None:
    receipt.parent.mkdir(parents=True, exist_ok=True)
    tmp = receipt.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(data, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, receipt)


def load(receipt: Path) -> dict:
    return json.loads(receipt.read_text())


def private_copy(path: Path, name: str) -> Path:
    root = loam.CODEX_HOME / "tmp" / "loam-recovery"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
    target = root / name
    if target.exists():
        raise RuntimeError(f"recovery artifact already exists: {target}")
    with path.open("rb") as source, target.open("xb") as dest:
        shutil.copyfileobj(source, dest)
        dest.flush()
        os.fsync(dest.fileno())
    target.chmod(0o600)
    return target


def complete_on_disk(server: Server, thread: str, turn: str, timeout: int = 120) -> tuple[str, int]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            path = active(server, thread)
        except RuntimeError as exc:
            if "is empty" in str(exc) or "not materialized" in str(exc):
                time.sleep(0.5)
                continue
            raise
        current = False
        answer = ""
        tokens = 0
        with path.open() as stream:
            for line in stream:
                event = json.loads(line)
                payload = event.get("payload") or {}
                kind = payload.get("type")
                if kind == "task_started":
                    current = payload.get("turn_id") == turn
                if current and event.get("type") == "response_item" and kind == "message" and payload.get("role") == "assistant":
                    answer = loam.text_of(payload.get("content")).strip()
                if current and kind == "token_count":
                    usage = (payload.get("info") or {}).get("last_token_usage") or {}
                    tokens = usage.get("input_tokens") or tokens
                if current and kind == "turn_aborted" and payload.get("turn_id") == turn:
                    raise RuntimeError(f"verification turn aborted: {payload.get('reason')}")
                if current and kind == "task_complete" and payload.get("turn_id") == turn:
                    return answer, tokens
        time.sleep(0.5)
    raise TimeoutError("verification turn did not complete in the persisted rollout")


def original_words(items: list[dict]) -> list[tuple[str, str]]:
    return [(it.get("role", ""), loam.text_of(it.get("content")))
            for it in items if loam.is_human(it) or loam.is_agent(it)]


def restore(server: Server, receipt_path: Path) -> dict:
    data = load(receipt_path)
    thread = data["thread"]
    if data["stage"] == "restored":
        return data
    turn = data.get("verification_turn")
    if not turn:
        raise RuntimeError("no verification turn boundary; retain receipt and recover manually")
    ids = [t["id"] for t in server.call("thread/turns/list", {
        "threadId": thread, "limit": 20, "sortDirection": "asc",
    })["data"]]
    if ids != [turn]:
        raise RuntimeError(f"later or missing turns prevent blind restore: {ids}")
    data["stage"] = "restore_started"
    save(receipt_path, data)
    server.call("thread/revert", {"threadId": thread, "beforeTurnId": turn})
    if data["nonce"] in active(server, thread).read_text():
        raise RuntimeError("nonce survived restoring revert")
    items = json.loads(Path(data["items_file"]).read_text())
    server.call("thread/inject_items", {"threadId": thread, "items": items}, timeout=120)
    final_path = active(server, thread)
    final_items = response_items(final_path)
    if data["nonce"] in final_path.read_text() or final_items != items:
        raise RuntimeError("restored response items did not match original dialogue")
    data.update(stage="restored", restored_path=str(final_path))
    save(receipt_path, data)
    return data


def apply(path: Path, socket: Path, want: str) -> dict:
    from tilth import config as tc
    if not tc.ripen_enabled():          # before prepare, the lock, inject or revert
        raise RuntimeError(loam.POINTER_ONLY_SEALED)
    path, socket = safe_rollout(path), safe_socket(socket)
    first = loam.plan(path)
    if not first["report"]["fits"] or first["report"]["id"] != want:
        raise RuntimeError("plan no longer fits or plan ID changed")
    prep = loam.prepare(first, loam.thread_id(path))   # can take minutes, so before the lock
    lock = loam.locked(fcntl.LOCK_EX)
    server = None
    receipt_path = None
    try:
        thread = loam.thread_id(path)
        if loam.LINE.exists() and loam.CODEX_HOME == loam.HOME / ".codex":
            if loam.LINE.read_text().strip() != thread:
                raise RuntimeError("this is not the current thread")
        if loam.turn_open(path) or loam.queued(thread):
            raise RuntimeError("turn in progress or queued delivery")
        server = Server(socket)
        if active(server, thread) != path:
            raise RuntimeError("rollout is not the daemon's active path")
        first, last = boundaries(server, thread)
        p = loam.plan(path)
        r = p["report"]
        if not r["fits"] or r["id"] != want:
            raise RuntimeError("plan no longer fits or plan ID changed")
        original_hash = digest(path)
        original = response_items(path)
        nonce = "LOAM-INPLACE-" + os.urandom(8).hex().upper()
        receipt_path = loam.STATE / "inplace-receipts" / f"{thread}-{nonce}.json"
        loam.tc.untracked(loam.STATE, "it holds a copy of your session")
        raw = private_copy(path, f"{thread}-{nonce}.jsonl")
        item_source = raw.with_suffix(".items.json")
        item_source.write_text(json.dumps(original))
        item_source.chmod(0o600)
        if digest(path) != original_hash or loam.turn_open(path):
            raise RuntimeError("source changed during backup")
        archived, redactions = loam.archive(path)
        data = {"stage": "archived", "thread": thread, "nonce": nonce,
                "source_path": str(path), "source_sha256": original_hash,
                "first_turn": first, "last_turn": last,
                "raw_file": str(raw), "items_file": str(item_source),
                "archive": str(archived), "redactions": redactions,
                "plan_id": want, "estimate": r["estimate"]}
        save(receipt_path, data)
        body = loam.assemble(p, prep)
        data.update(stage="assembled", memory=prep["what"])
        save(receipt_path, data)
        if active(server, thread) != path or digest(path) != original_hash or loam.queued(thread):
            raise RuntimeError("source changed before revert")
        c = loam.carry_note()   # read once, so the header and the note agree
        head = (loam.opening(nonce, loam.now(), thread, body, carry=bool(c),
                             in_place=loam.tc.show(receipt_path)) + "\n"
                + (f"## Your carry note\n{c[0]}\n\n" if c else "")
                + f"## live.md\n{p['live']}")
        items = [{"type": "message", "role": "developer",
                  "content": [{"type": "input_text", "text": head}]}] + body
        server.call("thread/revert", {"threadId": thread, "beforeTurnId": first})
        data["stage"] = "reverted"; save(receipt_path, data)
        server.call("thread/inject_items", {"threadId": thread, "items": items}, timeout=120)
        replaced = active(server, thread)
        if replaced == path or nonce not in replaced.read_text():
            raise RuntimeError("replacement window not found in new segment")
        data.update(stage="injected", replaced_path=str(replaced),
                    replaced_bytes=replaced.stat().st_size)
        save(receipt_path, data)
        prompt = "What is the in-place verification token in your context? Reply with only that token."
        turn = server.call("turn/start", {"threadId": thread,
                                         "input": [{"type": "text", "text": prompt}]})["turn"]["id"]
        data.update(stage="verification_started", verification_turn=turn)
        save(receipt_path, data)
        answer, tokens = complete_on_disk(server, thread, turn)
        if answer != nonce or not tokens or tokens > r["estimate"] * 1.5 + 10_000:
            raise RuntimeError(f"verification failed: exact={answer == nonce}, input_tokens={tokens}")
        data.update(stage="verified", measured_input_tokens=tokens)
        save(receipt_path, data)
        loam.commit(prep, thread)               # only once the window is verified
        return {"thread": thread, "stage": "verified", "receipt": str(receipt_path),
                "archive": str(archived), "estimate": r["estimate"],
                "measured_input_tokens": tokens, "same_id": True}
    except Exception as exc:
        if receipt_path and receipt_path.exists():
            data = load(receipt_path)
            data.update(stage="failed", error=repr(exc))
            save(receipt_path, data)
            if server and data.get("verification_turn"):
                try:
                    restore(server, receipt_path)
                except Exception as recovery_error:
                    data = load(receipt_path)
                    data.update(stage="recovery_failed", recovery_error=repr(recovery_error))
                    save(receipt_path, data)
        raise
    finally:
        if server:
            server.close()
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def show_inplace(path: Path) -> str:
    report = loam.plan(safe_rollout(path))["report"]
    lines = loam.show(report).splitlines()
    lines = [line for line in lines if "To ask for this crossing:" not in line]
    lines.append("  This is for `tilth loam inplace apply`, which needs the exact active session file,")
    lines.append("  the socket of Codex's app-server, and this plan id.")
    lines.append(f"  plan id: {report['id']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    show = sub.add_parser("plan")
    show.add_argument("--rollout", required=True, type=Path)
    fire = sub.add_parser("apply")
    fire.add_argument("--rollout", required=True, type=Path)
    fire.add_argument("--socket", required=True, type=Path)
    fire.add_argument("--plan-id", required=True)
    undo = sub.add_parser("restore")
    undo.add_argument("--receipt", required=True, type=Path)
    undo.add_argument("--socket", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.command == "plan":
        print(show_inplace(args.rollout))
    elif args.command == "apply":
        print(json.dumps(apply(args.rollout, args.socket, args.plan_id), indent=2))
    else:
        socket = safe_socket(args.socket)
        server = Server(socket)
        try:
            print(json.dumps(restore(server, args.receipt), indent=2))
        finally:
            server.close()


if __name__ == "__main__":
    main()
