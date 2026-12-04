"""Building a crossing, checking it, and switching to it.

  snapshot  Copies everything the new window is built from into <dir>/in/: the session
            file up to its last complete line, the agent's notes, the records of old
            exchanges, the config, and Tilth's own code. A file that doesn't exist is
            recorded as absent. The clock and the nonce (a random id for this crossing)
            are read here and nowhere else. Then in/ is made read-only, and its hash is
            the manifest.
  build     Builds the new window from in/ under bubblewrap, with each file at its real
            path, no network, no inherited environment and an empty /tmp. Any attempt
            to open another file, start a program or open a socket fails the build.
            Returns the items of the new window (the package) and their hash (the
            digest). The same in/ gives the same bytes, whatever the clock says.
  audit     Checks the package against in/ and writes a verdict, pass or hold, that
            names the manifest, the digest and the Python runtime it judged. It also
            lists what it did not examine. No model takes part.
  fire      Refuses without a passing verdict for exactly this package, and builds it
            once more to be sure. Then it archives the old session, creates the new
            thread, and compares the persisted items with the package before switching.

  ripen     Optional ([ripen] in tilth.toml), between crossings: a model writes memory
            blocks from old exchanges, and another model checks each line. A block is
            "ripe" when it is written and not used yet.

The build sees the old session as it was, secrets included, because the new window is made
from it. It never sees the list of secrets. Everything written here is private from the
first byte: umask 077, and the crossing's directory is 0700.

/usr is mounted as it is and is not part of in/. So each build reports a hash of every
runtime file it touched, and build_twice compares that too.
"""
from __future__ import annotations

import datetime as dt
import gzip
import hashlib
import io
import json
import os
import re
import subprocess
import stat as stat_mod
import sys
import tempfile
import time
from pathlib import Path

from tilth.config import tracked, untracked  # noqa: F401  (doctor asks through here)

PKG = Path(__file__).resolve().parent.parent       # the tilth package this file belongs to
SEALED_CODE = "/crossing-code"                     # where the snapshot's copy of it appears inside the sandbox
SEALED_IN = "/crossing-in"                         # where in/ itself appears inside the sandbox
ENV_KEYS = ("HOME", "CODEX_HOME", "LOAM_STATE", "LOAM_ARCHIVE", "TILTH_LINE_DIR", "TILTH_CONFIG")


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def tree_hash(root: Path) -> str:
    """sha256 over every file under root: sorted relative paths, each length-prefixed."""
    h = hashlib.sha256()
    for p in sorted(x for x in root.rglob("*") if x.is_file() or x.is_symlink()):
        rel = p.relative_to(root).as_posix().encode()
        data = os.readlink(p).encode() if p.is_symlink() else p.read_bytes()
        h.update(b"%d\0%s\0%d\0" % (len(rel), rel, len(data)) + data)
    return h.hexdigest()


def iso(t: int) -> str:
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def words_dest(lr, as_of: int) -> Path:
    # the same expression rotate.horizon() uses, at as_of instead of now
    return lr.WORDS / f"{dt.datetime.fromtimestamp(as_of, dt.timezone.utc):%Y-%m-%d}.md"


CODE_SUFFIXES = (".py", ".el")                       # what the package ships; editor droppings are not code


def code_files() -> list[Path]:
    """The package's code. A symlink is refused, not followed: it could carry a file
    from anywhere (a secret) into the snapshot."""
    out = []
    for p in PKG.rglob("*"):
        if "__pycache__" in p.parts:
            continue
        if p.is_symlink():
            raise RuntimeError(f"symlink in the tilth package: {p}; a build names only real files")
        if p.is_file() and p.suffix in CODE_SUFFIXES:
            out.append(p)
    return sorted(out)


def code_identity(files: dict[str, bytes]) -> str:
    """A hash of the package's files, by relative path and content, so it names the exact
    code however Tilth was installed."""
    h = hashlib.sha256()
    for rel in sorted(files):
        h.update(f"{rel}\0{hashlib.sha256(files[rel]).hexdigest()}\n".encode())
    return h.hexdigest()


def git_note() -> dict | None:
    """Information only, for a dev checkout: nothing depends on it."""
    try:
        run = lambda *a: subprocess.run(["git", "-C", str(PKG), *a], check=True, capture_output=True, text=True).stdout
        return {"rev": run("rev-parse", "HEAD").strip(), "dirty": bool(run("status", "--porcelain", "--", ".").strip())}
    except (OSError, subprocess.CalledProcessError):
        return None


# ---------------------------------------------------------------- SNAPSHOT

def private(fn):
    """Run with umask 077: nothing a crossing writes is ever readable by others,
    not even for the moment between a write and a chmod."""
    def g(*a, **k):
        old = os.umask(0o077)
        try:
            return fn(*a, **k)
        finally:
            os.umask(old)
    return g


def write_private(path: Path, data: bytes) -> None:
    # a unique temp name: a crash before the replace must not block the retry
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")   # created 0600
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ---------------------------------------------------------------- memory blocks and pointers
#
# Each exchange has a key, a hash of its content. "Aged" exchanges are the ones that leave
# the window at this crossing. Memory blocks are written between crossings into the ripe
# store. The cache holds a block only once its exchanges have left the window.
#
# At a crossing, the eligible keys are the aged ones plus every earlier one that no block
# covers yet. Ripe blocks that cover eligible keys without overlapping are chosen, in the
# order they were written. Every key left over becomes a line in one list, the pointer item.
# A ripe block that doesn't fit stays unused, and its keys can go into a later block.
#
# Two locks: the state lock is held briefly, by snapshot and by the ripen job's reads and
# writes. The busy lock allows one ripen job at a time and is held during the model call;
# snapshot never waits for it. Take the crossing lock first, then the state lock.

def stores(lr) -> dict:
    return {"ripe": lr.MEMORY / "ripe.jsonl", "pointers": lr.MEMORY / "pointers.jsonl",
            "state_lock": lr.MEMORY / ".ripen.lock", "busy_lock": lr.MEMORY / ".ripen.busy"}


def jsonl(path: Path) -> list[dict]:
    try:
        return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]
    except FileNotFoundError:
        return []


def latest_by_id(rows: list[dict]) -> list[dict]:
    """First-seen order, latest content: how memory_blocks() reads the cache."""
    latest, order = {}, []
    for b in rows:
        if b["id"] not in latest:
            order.append(b["id"])
        latest[b["id"]] = b
    return [latest[i] for i in order]


def pointered(rows: list[dict], cache: list[dict]) -> list[str]:
    """The pointer set: the latest pointers row is the state after the last crossing;
    keys a cache block now covers drop out."""
    covered = {k for b in cache for k in b["keys"]}
    keys = [k for k, _ in rows[-1]["keys"]] if rows else []      # [[key, sha], ...]: canonical JSON sorts dicts
    return [k for k in keys if k not in covered]


def eligible(aged: list[str], pointer_keys: list[str]) -> list[str]:
    return pointer_keys + [k for k in aged if k not in set(pointer_keys)]


def select(keys: list[str], ripe: list[dict], verified: dict, cache_ids: set) -> tuple[list[dict], list[str], list[str]]:
    """A disjoint cover of `keys` by ripe blocks, in ripe-store order; a block is
    usable only if every key is eligible, none is already taken, and each key's
    receipt sha is the one the gate read. Returns (chosen, pointer keys in the
    order given, ids of ripe blocks touching these keys but not chosen)."""
    want, taken, chosen, stranded = set(keys), set(), [], []
    for b in latest_by_id(ripe):
        ks = set(b["keys"])
        if b["id"] in cache_ids or not ks & want:
            continue
        if ks <= want and not ks & taken and all(verified.get(k) == b.get("receipts", {}).get(k) for k in ks):
            chosen.append(b)
            taken |= ks
        else:
            stranded.append(b["id"])
    return chosen, [k for k in keys if k not in taken], stranded


def block_id(text: str) -> str:
    """The id in a block's opening fence, with or without a span after it."""
    return text.split(" · ")[1].split("⟧")[0].strip() if " · " in text else "?"


def choose(lr, keys: list[str], ripe: list[dict], verified: dict, cache: list[dict]) -> dict:
    """Which memory blocks go in the new window, for the build and the preview alike:
    select()'s choice, less any block the layout would not keep whole, oldest first. The
    keys of a block that is left out go back to being pointers, and it stays ripe."""
    chosen, _, stranded = select(keys, ripe, verified, {b["id"] for b in cache})
    demoted = []
    while True:
        memory, _ = lr.memory_layout(extra=chosen)
        whole = {block_id(lr.text_of(it.get("content"))) for it in memory
                 if lr.text_of(it.get("content")).startswith(lr.FENCE)}
        out_ = [b for b in chosen if b["id"] not in whole]
        if not out_:
            break
        demoted.append(out_[0]["id"])
        chosen = [b for b in chosen if b["id"] != out_[0]["id"]]
    taken = {k for b in chosen for k in b["keys"]}
    return {"chosen": chosen, "pointers": [k for k in keys if k not in taken], "stranded": stranded,
            "demoted": demoted, "memory": memory}


def pointer_item(keys: list[str], receipts: dict, marker: str) -> dict:
    """The pointer item of an old snapshot, with every key on its own line."""
    lines = [f"{marker} · {len(keys)} older exchange(s), no longer in this window⟧"]
    for k in keys:
        r = receipts[k]
        first = " / ".join(r.get("first") or [])
        lines.append(f"- {k} · {r.get('start') or 'undated'} · {first[:100]}")
    lines.append("⟦/loam pointer · to read one: tilth loam recall <key>; to search: tilth loam search <term>⟧")
    from tilth.loam.rotate import carried_data
    return carried_data("\n".join(lines))


# Without memory blocks the pointer list only grows, so the window shows the newest lines
# that fit POINTER_BUDGET (in estimated tokens) and counts the rest in one line: those are
# "folded". Every key stays in pointers.jsonl.
POINTER_LAYOUT, POINTER_BUDGET = 2, 1_500   # a snapshot without meta["pointer_layout"] lists every key


def start_of(s) -> dt.datetime | None:
    """A receipt's start as an aware UTC time, or None: missing or unparseable is undated."""
    try:
        t = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return (t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)).astimezone(dt.timezone.utc)


def pointer_layout(keys: list[str], receipts: dict, marker: str, budget: int, index: str) -> dict:
    """The pointer item, as the preview, the build and the audit all make it. Returns the
    item (None for no keys), the keys shown, the keys folded, and the item's toks().
    Raises if the budget is too small even for the shortest notice.

    The list can be thousands of keys long, so each way to split it is sized by
    arithmetic (toks() is the item's JSON length, which adds up line by line) and only the
    one that fits is built. Every split is tried, because a longer list can be smaller:
    the fold line loses its dates when no dated key is left in it."""
    from tilth.loam.rotate import carried_data, toks, CHARS_PER_TOKEN

    def line(k):
        r = receipts.get(k) or {}
        return f"- {k} · {r.get('start') or 'undated'} · {' / '.join(r.get('first') or [])[:100]}"

    def item(visible, fold):
        text = "\n".join([f"{marker} · {len(keys)} older exchange(s), no longer in this window⟧", *fold,
                          *map(line, visible),
                          "⟦/loam pointer · to read one: tilth loam recall <key>; to search: tilth loam search <term>⟧"])
        return carried_data(text)

    def fold(h, compact=False):                          # the oldest h keys, from running totals
        if not h:
            return []
        where = f"the last line of {index} has all the keys"
        if compact:
            return [f"+ {h} older exchange(s): {where}"]
        span = f", dated {iso(int(lo[h].timestamp()))} to {iso(int(hi[h].timestamp()))}" if lo[h] else ""
        return [f"+ {h} older exchange(s){span}" + (f", {und[h]} undated" if und[h] else "")
                + f": find them with tilth loam search <term>; {where}"]

    if not keys:
        return {"item": None, "visible": [], "folded": [], "toks": 0}
    n_ = len(keys)
    lo, hi, und = [None], [None], [0]                    # earliest, latest and undated over keys[:h]
    for k in keys:
        t = start_of((receipts.get(k) or {}).get("start"))
        lo.append(min(lo[-1], t) if lo[-1] and t else (lo[-1] or t))
        hi.append(max(hi[-1], t) if hi[-1] and t else (hi[-1] or t))
        und.append(und[-1] + (t is None))
    esc = lambda s: len(json.dumps(s, ensure_ascii=False)) - 2   # a part's length inside the JSON
    base, newest = len(json.dumps(item([], []), ensure_ascii=False)), [0]
    for k in reversed(keys):                             # each line adds itself and an escaped "\n"
        newest.append(newest[-1] + esc(line(k)) + 2)
    for n in range(n_, -1, -1):                          # the longest newest suffix that fits
        size = int((base + newest[n] + sum(esc(f) + 2 for f in fold(n_ - n))) / CHARS_PER_TOKEN)
        if size <= budget:
            it = item(keys[n_ - n:], fold(n_ - n))
            if toks(it) != size:
                raise RuntimeError(f"pointer layout: sized {size} by arithmetic, toks() says {toks(it)}")
            return {"item": it, "visible": keys[n_ - n:], "folded": keys[:n_ - n], "toks": size}
    it = item([], fold(n_, compact=True))
    if toks(it) > budget:
        raise ValueError(f"pointer budget {budget} is too small even for the compact fold notice ({toks(it)})")
    return {"item": it, "visible": [], "folded": list(keys), "toks": toks(it)}


def verify_receipts(lr, keys: list[str]) -> dict:
    """{key: sha} for each key whose words are on disk where its receipt says, and
    hash to the receipt's sha. A receipt is a row of the words index."""
    have, ok = lr.receipts(), {}
    for k in keys:
        r = have.get(k)
        if not r or r.get("stage") != "written":
            continue
        a, b = r["lines"]
        try:
            text = "".join(Path(r["file"]).read_text().splitlines(True)[a - 1:b])
        except OSError:
            continue
        if hashlib.sha256(text.encode()).hexdigest() == r.get("sha"):
            ok[k] = r["sha"]
    return ok


class flock_at:
    def __init__(self, path: Path, blocking=True, timeout=120):
        self.path, self.blocking, self.timeout = path, blocking, timeout

    def __enter__(self):
        import fcntl
        old = os.umask(0o077)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.f = self.path.open("a+")
        finally:
            os.umask(old)
        end = time.time() + self.timeout
        while True:
            try:
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                if not self.blocking:
                    self.f.close()
                    return False
                if time.time() > end:
                    self.f.close()
                    raise RuntimeError(f"{self.path.name} is held; try again shortly")
                time.sleep(0.2)

    def __exit__(self, *a):
        if not self.f.closed:
            import fcntl
            fcntl.flock(self.f, fcntl.LOCK_UN)
            self.f.close()


def ambiguous(lr, keys: list[str]) -> list[str]:
    """Keys that share their first 8 characters with another: memory blocks name
    exchanges by those 8, so these can't go into one."""
    allk = list(lr.receipts())
    return [k for k in keys if sum(1 for x in allk if x[:8] == k[:8]) > 1]


def ripen(rollout: Path) -> str:
    """Write a memory block for the eligible keys no block covers yet. Started by the
    Stop hook in the background; nothing waits for it."""
    from tilth.loam import rotate as lr
    from tilth import config as tc
    if not tc.ripen_enabled():               # snapshot() writes the old exchanges to disk instead
        return "ripen: off ([ripen] enabled = false); aged exchanges cross as pointers"
    try:                                     # before any words or model text is written
        private_dirs(lr)
    except RuntimeError as e:
        lr.log(stage="ripen-refused", why=str(e)[:300])
        return f"ripen: refused, {e}"
    st = stores(lr)
    with flock_at(st["busy_lock"], blocking=False) as got:
        if not got:
            return "ripen: another ripen job is running"
        with flock_at(st["state_lock"]):
            p = lr.plan(rollout)
            lr.age_words(p)                                     # the words on disk first
            cache = lr.memory_blocks()
            keys = eligible([e["key"] for e in p["aging"]], pointered(jsonl(st["pointers"]), cache))
            verified = verify_receipts(lr, keys)
            covered = {k for b in latest_by_id(jsonl(st["ripe"]))
                       if all(verified.get(x) == b.get("receipts", {}).get(x) for x in b["keys"]) for k in b["keys"]}
            covered |= {k for b in cache for k in b["keys"]}
            # Every turn's end comes here, and each try is paid for. An answer that can't be used is asked for twice at
            # most. Where there was no answer, the next try is an hour later.
            tried = jsonl(lr.MEMORY / "tried.jsonl")
            if tried and tried[-1].get("no_answer") and time.time() - tried[-1]["at"] < 3600:
                return "ripen: there was no answer from the model less than an hour ago"
            count = lambda k: sum(-1 if row.get("no_answer") else 1 for row in tried if k in row["keys"])
            target = [k for k in keys if k not in covered and k in verified and count(k) < 2]
        if not target:
            return "ripen: nothing to ripen"
        if amb := ambiguous(lr, target):
            lr.log(stage="ripen-refused", keys=len(target), why=f"ambiguous key prefixes {amb[:5]}")
            return f"ripen: refused, ambiguous key prefixes {amb[:5]}"
        from tilth.loam import blocks as loam_memory
        lr.log(stage="ripening", keys=len(target))
        t0 = time.time()

        def note(**more):
            old = os.umask(0o077)
            try:
                lr._append(lr.MEMORY / "tried.jsonl", json.dumps({"at": time.time(), "keys": target, **more}) + "\n")
            finally:
                os.umask(old)
        note()
        try:
            b = loam_memory.make_block(target)
        except Exception as e:                                  # no key, no network, a timeout
            b = {"rejected": repr(e)[:300], "no_answer": True}
        if b.get("no_answer"):
            note(no_answer=True)
        if "rejected" in b:
            lr.log(stage="ripen-rejected", keys=len(target), why=b["rejected"])
            return f"ripen: block rejected ({b['rejected']}); the keys stay pointers"
        with flock_at(st["state_lock"]):
            if verify_receipts(lr, target) != {k: verified[k] for k in target}:
                return "ripen: receipts changed while the block was written; not stored"
            old = os.umask(0o077)
            try:
                lr._append(st["ripe"], json.dumps({**b, "receipts": {k: verified[k] for k in target},
                                                   "t": lr.now()}, ensure_ascii=False) + "\n")
            finally:
                os.umask(old)
        lr.log(stage="ripened", id=b["id"], keys=len(target), minutes=round((time.time() - t0) / 60, 1))
        return f"ripen: {b['id']} for {len(target)} exchange(s)"


def ledger_path(lr) -> Path:
    # Under the private, git-ignored memory tree: rows carry
    # exchange keys, receipt shas and a timeline, no text, but a broad `git add` of
    # the state dir would still publish them. Durable: retention never prunes it.
    return lr.MEMORY / "ledger.jsonl"


def pending_path(lr) -> Path:
    # Holds the text of memory blocks, so it is in the private tree git ignores.
    return lr.MEMORY / "pending-commit.json"


def apply_commit(lr, rec: dict) -> None:
    """After the switch: put the chosen blocks in the cache and write the pointer set,
    unless that is already done."""
    # Under one lock, so that ripen and snapshot see all of it or none.
    st = stores(lr)
    old = os.umask(0o077)
    try:
        lr.MEMORY.mkdir(parents=True, exist_ok=True)
        with flock_at(st["state_lock"]):
            cache = {b["id"]: b.get("block") for b in lr.memory_blocks()}
            for b in rec["blocks"]:
                if cache.get(b["id"]) != b["block"]:
                    lr._append(lr.BLOCKS, json.dumps({**b, "thread": rec["old"], "t": rec["t"]},
                                                     ensure_ascii=False) + "\n")
            if not any(r.get("digest") == rec["digest"] for r in jsonl(st["pointers"])):
                lr._append(st["pointers"], json.dumps({"keys": rec["pointers"], "digest": rec["digest"],
                                                       "thread": rec["new"], "t": rec["t"]}) + "\n")
    finally:
        os.umask(old)


def recover(lr) -> str | None:
    """Finish what an interrupted crossing left. If its switch happened (LINE names its
    thread), its state updates are applied now; if not, they are thrown away. Raises if
    they can't be applied, and then no new crossing starts."""
    path = pending_path(lr)
    try:
        rec = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    try:
        line = lr.LINE.read_text().strip()
    except FileNotFoundError:
        line = ""
    if line == rec["new"]:
        apply_commit(lr, rec)
        lr.log(stage="recovered", digest=rec["digest"], new=rec["new"], blocks=len(rec["blocks"]),
               pointers=len(rec["pointers"]))
        what = "applied"
    else:
        lr.log(stage="pending-discarded", digest=rec["digest"], new=rec["new"], why="the switch never happened")
        what = "discarded"
    path.unlink()
    return what


def spawn_ripen(rollout: Path) -> None:
    """From the Stop hook: start a ripen job and return at once. Ripen off: no job."""
    from tilth import config as tc
    if not tc.ripen_enabled():
        return
    # -P: a hook runs in the agent's project folder, and a `tilth` there must not be imported.
    subprocess.Popen([sys.executable, "-P", "-m", "tilth.loam.crossing", "ripen", str(rollout)],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)


# ---------------------------------------------------------------- what a crossing would do, and how often

def preview(path: Path, p: dict | None = None) -> dict:
    """Which exchanges a crossing now would take out of the window, chosen as the build
    would choose them. Pass the plan if you have one, so that the summary and the plan id
    agree. It writes nothing and runs no model."""
    from tilth.loam import rotate as lr
    p = p or lr.plan(path)
    aged = p["aging"]
    cache = lr.memory_blocks()
    keys = eligible([e["key"] for e in aged], pointered(jsonl(stores(lr)["pointers"]), cache))
    have = lr.receipts()
    verified = {k: have[k]["sha"] for k in keys if have.get(k, {}).get("stage") == "written"}
    c = choose(lr, keys, jsonl(stores(lr)["ripe"]), verified, cache)
    chosen, pointers = c["chosen"], c["pointers"]
    # The exchanges that leave at this crossing have no receipt yet, so their dates and
    # first words come from the plan.
    soon = {e["key"]: e for e in aged if e["key"] not in verified}
    pl = pointer_layout([k for k in pointers if k in verified or k in soon], {**have, **soon}, lr.POINTER,
                        POINTER_BUDGET, str(stores(lr)["pointers"]))
    starts = [e["start"] for e in aged if e.get("start")]
    return {"aged": len(aged), "carried_pointers": len(keys) - len(aged), "span": [starts[0], starts[-1]] if starts else None,
            "blocks": [[b["id"], len(b["keys"])] for b in chosen], "pointers": len(pointers), "id": p["report"]["id"],
            "visible": len(pl["visible"]), "folded": len(pl["folded"]), "pointer_toks": pl["toks"]}


def preview_line(pv: dict) -> str:
    if not pv["aged"] and not pv["carried_pointers"]:
        return "No exchange leaves the window."
    span = f" ({pv['span'][0][:16]} to {pv['span'][1][:16]})" if pv["span"] else ""
    ripe = sum(n for _, n in pv["blocks"])
    return (f"{pv['aged']} old exchange(s) leave the window{span}"
            + (f"; with the {pv['carried_pointers']} that left before" if pv["carried_pointers"] else "")
            + ": " + (f"{ripe} summarised in {', '.join(b for b, _ in pv['blocks'])}, " if ripe else "")
            + f"{pv['pointers']} listed by date and first words"
            + (f" ({pv['visible']} shown, {pv['folded']} only counted)." if pv.get("folded") else "."))


def shelf_question() -> str:
    return "Save anything to long-term memory first? Skip if not."


def cooldown(turns: int, tokens: int | None, window: int | None, conf: dict) -> str | None:
    """None if the agent may ask for a crossing now, otherwise why not. A full window is
    never held back by this."""
    c, h = conf["cooldown_exchanges"], conf["hard_mark"]
    if turns >= c:
        return None
    if tokens and window and tokens >= h * window:
        return None
    used = f"{tokens // 1000}k of {window // 1000}k" if tokens and window else "size unknown"
    return (f"too soon: {turns} exchange(s) since the last crossing, fewer than {c}, and the window "
            f"({used}) is less than {int(h * 100)}% full")


@private
def snapshot(rollout: Path, out: Path, as_of: int | None = None, nonce: str | None = None, file: tuple | None = None) -> str:
    """Copy everything the build may read into out/in/ and return its hash, the manifest.
    The caller holds the crossing lock. The state lock is taken here, so that all the copies
    are from one moment. The exchanges that leave the window are written to disk here, and
    every record a pointer will name is checked. file: (device, inode) the session file must still be."""
    from tilth.loam import rotate as lr
    from tilth import config as tc
    import tilth
    code = {rel.relative_to(PKG).as_posix(): rel.read_bytes() for rel in code_files()}   # read once
    as_of = int(time.time()) if as_of is None else int(as_of)
    nonce = os.urandom(6).hex() if nonce is None else nonce

    out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    out.mkdir(mode=0o700)                        # private before any copy; refuses an existing one
    out.chmod(0o700)
    write_private(out / OWNER, canonical({"crossing": out.name}))        # before anything that would have to be cleaned up
    inn = out / "in"
    fs = inn / "fs"
    fs.mkdir(parents=True)
    for rel, data in code.items():                   # the very bytes the identity names
        dest = inn / "code" / "tilth" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
    code_id = {"version": tilth.__version__, "sha256": code_identity(code), "files": len(code), "git": git_note()}

    def place(real: Path, data: bytes, mtime: int) -> dict:
        dest = fs / str(real).lstrip("/")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        os.utime(dest, (mtime, mtime))
        return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "mtime": mtime}

    with open(os.open(rollout, os.O_RDONLY | (os.O_NOFOLLOW | os.O_NONBLOCK if file else 0)), "rb") as f:
        st = os.fstat(f.fileno())
        if file and (st.st_dev, st.st_ino) != tuple(file):           # before a byte of it is read
            raise RuntimeError(f"{rollout} was replaced by another file")
        raw, st = f.read(), os.fstat(f.fileno())
    if file and not lr.opens_as(raw.split(b"\n", 1)[0], lr.thread_id(rollout)):
        raise RuntimeError(f"{rollout} no longer says it is this thread's")
    prefix = raw[:raw.rfind(b"\n") + 1]          # complete lines only: an append-only file's snapshot
    if not prefix:
        raise RuntimeError(f"{rollout}: no complete line to build from")
    files = {str(rollout): place(rollout, prefix, int(st.st_mtime))}
    copy = fs / str(rollout).lstrip("/")             # plan the prefix, never the still-growing file
    dest_words = words_dest(lr, as_of)
    st_ = stores(lr)
    recover(lr)                                      # finish an interrupted crossing first
    # The snapshot, the build and the archive must use the same archive name: stubs print
    # it, and an exchange's key is a hash that includes its stubs.
    archive_name = f"{rollout.name}.{hashlib.sha256(prefix).hexdigest()[:12]}.gz"   # content-addressed
    real_archive_name = lr.archive_name
    lr.archive_name = lambda path: archive_name
    try:
        with flock_at(st_["state_lock"]):
            p = lr.plan(copy)
            lr.age_words(p)
            aged = [e["key"] for e in p["aging"]]
            keys = eligible(aged, pointered(jsonl(st_["pointers"]), lr.memory_blocks()))
            verified = verify_receipts(lr, keys)
            for p_ in [lr.LIVE, lr.CARRY, lr.WORDS_OFF, lr.WORDS_INDEX, lr.BLOCKS, st_["ripe"],
                       st_["pointers"], dest_words, tc.SOURCE]:
                if p_ is None or str(p_) in files:
                    continue
                try:
                    st = p_.stat()
                    files[str(p_)] = place(p_, lr.plain(p_) if p_ in (lr.LIVE, lr.CARRY) else p_.read_bytes(), int(st.st_mtime))
                except (FileNotFoundError, NotADirectoryError):
                    files[str(p_)] = {"absent": True}
    finally:
        lr.archive_name = real_archive_name

    # Secrets are blanked out here, so that the archive's exact bytes are part of in/ and
    # covered by the manifest. mtime 0 and no name make the gzip file the same every time.
    body, redactions = lr.redact(prefix.decode(), lr.known_values())
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", fileobj=buf, mode="wb", compresslevel=9, mtime=0) as gz:
        gz.write(body.encode())
    (inn / "archive.gz").write_bytes(buf.getvalue())
    env = {"HOME": str(lr.HOME), "CODEX_HOME": str(lr.CODEX_HOME), "LOAM_STATE": str(lr.STATE),
           "LOAM_ARCHIVE": str(lr.ARCHIVE), "TILTH_LINE_DIR": str(lr.BOX),
           "TILTH_CONFIG": str(tc.SOURCE or "")}
    paths = {k: str(getattr(lr, k)) if getattr(lr, k) is not None else None
             for k in ("LIVE", "CARRY", "WORDS_OFF", "WORDS_INDEX", "BLOCKS")}
    meta = {"version": 2, "as_of": as_of, "nonce": nonce, "code": code_id, "code_root": SEALED_CODE, "env": env,
            "rollout": {"path": str(rollout), "bytes": len(prefix)}, "files": files, "paths": paths,
            "words_dest": str(dest_words), "archive_name": archive_name, "archive_redactions": redactions,
            "stores": {"ripe": str(st_["ripe"]), "pointers": str(st_["pointers"])}, "verified": verified,
            # What the audit checks the build's choice against, worked out outside the sandbox.
            "aged": aged, "eligible": keys, "pointer_layout": {"version": POINTER_LAYOUT, "budget": POINTER_BUDGET}}
    (inn / "meta.json").write_bytes(canonical(meta))

    for p in sorted(inn.rglob("*"), reverse=True):              # freeze: files, then their directories
        if not p.is_symlink():
            p.chmod(0o500 if p.is_dir() else 0o400)
    inn.chmod(0o500)
    manifest = tree_hash(inn)
    write_private(out / "manifest", (manifest + "\n").encode())
    return manifest


def verify_frozen(out: Path) -> str:
    inn = out / "in"
    want = (out / "manifest").read_text().strip()
    for p in [inn, *inn.rglob("*")]:
        if not p.is_symlink() and p.stat().st_mode & 0o222:
            raise RuntimeError(f"{p} is writable: in/ was not frozen, or was unfrozen")
    got = tree_hash(inn)
    if got != want:
        raise RuntimeError(f"in/ changed since its snapshot: manifest {want[:12]}, now {got[:12]}")
    return got


# ---------------------------------------------------------------- BUILD

def bwrap_argv(out: Path) -> list[str]:
    inn = out / "in"
    meta = json.loads((inn / "meta.json").read_text())
    argv = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
            "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
            "--symlink", "usr/bin", "/bin", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
            "--ro-bind", str(inn), SEALED_IN,
            "--ro-bind", str(inn / "code"), meta["code_root"]]
    if meta["version"] >= 2:                     # the package copy, run as a module from its own root
        argv += ["--chdir", meta["code_root"]]
    for real, rec in sorted(meta["files"].items()):
        if not rec.get("absent"):
            argv += ["--ro-bind", str(inn / "fs" / real.lstrip("/")), real]
    for k, v in meta["env"].items():
        argv += ["--setenv", k, v]
    argv += ["--setenv", "PATH", "/usr/bin", "--setenv", "LANG", "C.UTF-8", "--setenv", "PYTHONHASHSEED", "0",
             "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
             *(["--setenv", "PYTHONPATH", meta["code_root"], "/usr/bin/python3", "-s", "-B", "-m", "tilth.loam.crossing"]
               if meta["version"] >= 2 else      # a snapshot of an older layout, run by path
               ["/usr/bin/python3", "-s", "-B", f"{meta['code_root']}/loam/crossing.py"]),
             "_sealed", SEALED_IN]
    return argv


def build(out: Path) -> tuple[bytes, str, dict]:
    """The package bytes, their digest, and the plan's report. Re-verifies in/ first."""
    verify_frozen(out)
    r = subprocess.run(bwrap_argv(out), capture_output=True, timeout=300)
    if r.returncode != 0:
        raise RuntimeError("building the new window in the sandbox failed:\n" + r.stderr.decode(errors="replace")[-2000:])
    res = json.loads(r.stdout)
    package = canonical(res["items"])
    return package, hashlib.sha256(package).hexdigest(), {"report": res["report"], "runtime": res["runtime"],
                                                          "selection": res["selection"],
                                                          "selection_sha256": selection_sha(res["selection"])}


def selection_sha(sel: dict) -> str:
    """A hash of which exchanges became blocks and pointers. Some of that never reaches
    the window's text, so the package digest doesn't cover it."""
    return hashlib.sha256(canonical(sel)).hexdigest()


@private
def build_twice(out: Path) -> tuple[bytes, str, dict]:
    """Build the window twice and compare. A difference is a bug. The Python runtime
    must be the same both times too."""
    a, da, ia = build(out)
    b, db, ib = build(out)
    if da != db:
        raise RuntimeError(f"nondeterministic build: {da[:12]} then {db[:12]} from the same in/")
    if ia["runtime"] != ib["runtime"]:
        raise RuntimeError("the runtime changed between two builds of the same in/")
    if ia["selection_sha256"] != ib["selection_sha256"]:
        raise RuntimeError("nondeterministic selection: the same in/ selected two different sets")
    write_private(out / "package.json", a)
    write_private(out / "build.json", canonical({"manifest": verify_frozen(out), "digest": da, **ia}))
    return a, da, ia



# ---------------------------------------------------------------- audit and fire

CODEX_ADDS = ("id", "internal_chat_message_metadata_passthrough")
FENCE, PENDING = "⟦loam memory", "⟦loam memory · pending⟧"         # = loam_rotate's (a test holds them equal)
POINTER = "⟦loam pointer"
SHELF = "=== loam shelf ==="


def ledger(out: Path, manifest: str, digest: str, items: list) -> tuple[list, list, list]:
    """Three lists: a row per memory block in the package, with its hash; what this audit
    did not examine; and any reasons to hold the crossing. Reads only in/ and the build's
    own record."""
    meta = json.loads((out / "in/meta.json").read_text())
    sel = json.loads((out / "build.json").read_text())["selection"]
    rp = meta["stores"]["ripe"]
    ripe = {b["id"]: b for b in latest_by_id(jsonl(out / "in/fs" / rp.lstrip("/")))} \
        if not meta["files"].get(rp, {}).get("absent") else {}
    cache, order = {}, []
    rec = meta["files"].get(meta["paths"]["BLOCKS"], {})
    if not rec.get("absent"):
        for l in (out / "in/fs" / meta["paths"]["BLOCKS"].lstrip("/")).read_text().splitlines():
            if l.strip():
                b = json.loads(l)
                if b["id"] not in cache:
                    order.append(b["id"])               # first-seen order, latest wins: memory_blocks()
                cache[b["id"]] = b
    shelf_seen, pointer_texts, pointer_items = [], [], []
    rows, coverage, hold, seen = [], [], [], set()
    from tilth.loam.rotate import carried_data_text
    for it in items:
        text = carried_data_text(it)
        if text.startswith(SHELF):
            shelf_seen.append(text)
            continue
        if text.startswith(POINTER):
            pointer_texts.append(text)
            pointer_items.append(it)
            continue
        if not text.startswith(FENCE):
            continue
        if text.startswith(PENDING):
            hold.append("a pending memory slot is in the package")
            continue
        bid = block_id(text)
        seen.add(bid)
        row = {"kind": "block", "digest": digest, "manifest": manifest, "block": bid,
               "block_sha256": hashlib.sha256(text.encode()).hexdigest()}
        if bid in sel["blocks"]:
            b = ripe.get(bid, {})
            if text != b.get("block"):
                hold.append(f"block {bid} in the package is not the text the gate examined")
            g = b.get("gate") or {}
            row.update(examined="at ripening", ripened_at=b.get("t"), receipts=b.get("receipts"),
                       check="fidelity gate, per line, against the verbatim words",
                       result={k: g.get(k) for k in ("first_audit", "repaired", "dropped")})
        elif bid in cache:
            if text != cache[bid].get("block"):
                hold.append(f"block {bid} in the package differs from the cache")
            g = cache[bid].get("gate") or {}
            row.update(examined=False, gated_at=cache[bid].get("t"), thread=cache[bid].get("thread"),
                       result={k: g.get(k) for k in ("first_audit", "repaired", "dropped")} if g else None)
            coverage.append({"block": bid, "why": f"carried from the cache; gated at its own crossing"
                             f" ({cache[bid].get('t') or 'no time recorded'}), not re-examined here"})
        else:
            row.update(examined=False)
            hold.append(f"block {bid} is in the package but neither gated now nor in the cache")
        rows.append(row)
    for bid in sel["blocks"]:
        if bid not in seen:
            hold.append(f"the chosen block {bid} is missing from the package")
    if sel["unverified"]:
        hold.append(f"{len(sel['unverified'])} exchange(s) that leave the window have no verified record on disk "
                    f"({', '.join(sel['unverified'])})")
    shown = {}
    if meta.get("pointer_layout"):
        hold += pointer_checks(out, meta, sel, [cache[i] for i in order], ripe, pointer_items, shown)
    else:                                       # an older snapshot: every pointer line is shown
        listed = [l[2:].split(" · ")[0] for t in pointer_texts for l in t.splitlines() if l.startswith("- ")]
        if listed != [k for k, _ in sel["pointers"]]:
            hold.append("the pointer item does not list exactly the selection's pointer keys")
    if sel["pointers"]:
        rows.append({"digest": digest, "manifest": manifest, "kind": "pointer", "block": None,
                     "pointers": sel["pointers"], "examined": "mechanically: receipts verified at snapshot"})
        if meta.get("pointer_layout"):           # the row above holds every key and sha, in order
            coverage.append({"pointer_row": {"kind": "pointer", "digest": digest}, "total": len(sel["pointers"]),
                             "visible": len(shown["visible"]) if shown else None,
                             "folded": len(shown["folded"]) if shown else None,
                             "why": "aged but not summarised: the window carries a code-written pointer line for "
                                    "the newest `visible` keys of that row and a dated count for the oldest "
                                    "`folded`; the verbatim words are one recall away"})
        else:
            coverage.append({"pointers": [k for k, _ in sel["pointers"]],
                             "why": "aged but not summarised: the window carries only a code-written pointer; "
                                    "the verbatim words are one recall away"})
    # Every block in the cache is either whole in the package or on the shelf, a list of
    # older blocks that shows some and counts the rest. The shown plus the counted must
    # add up to the cache.
    shelved = [i for i in order if i not in seen]
    visible, folded = [], 0
    for text in shelf_seen:
        for l in text.splitlines():
            if l.startswith("- m-"):
                visible.append(l.split(" · ")[0][2:])
            elif l.startswith("- ") and " older block(s), " in l:
                folded += int(l[2:].split(" ", 1)[0])
    if shelved:
        coverage.append({"shelf": shelved, "visible": visible, "folded": shelved[:len(shelved) - len(visible)],
                         "why": "shelved: the window carries only a model-written line (or a folded count) for "
                                "these blocks; shelf lines are never audited"})
        if not shelf_seen:
            hold.append(f"{len(shelved)} cache block(s) are neither whole in the package nor on a shelf")
        elif visible != shelved[len(shelved) - len(visible):] or folded != len(shelved) - len(visible):
            hold.append(f"the shelf accounts for {len(visible)} visible + {folded} folded block(s), "
                        f"the cache for {len(shelved)} shelved")
    elif shelf_seen:
        hold.append("a shelf is in the package but every cache block is whole")
    return rows, coverage, hold


def frozen(out: Path, meta: dict, real: str) -> Path | None:
    """The snapshot's copy of a live path, or None if the snapshot recorded it absent."""
    return None if real is None or meta["files"].get(real, {}).get("absent", real not in meta["files"]) \
        else out / "in/fs" / real.lstrip("/")


def pointer_checks(out: Path, meta: dict, sel: dict, cache: list, ripe: dict, items: list, shown: dict) -> list:
    """Check the pointers against the snapshot alone, not against what the build says it
    did: a build could lose the same key from its record and from the window. The eligible
    keys are worked out again; each must be covered once, by a block or a pointer; and the
    pointer item must be exactly what pointer_layout makes of them."""
    hold = []
    rows = jsonl(f) if (f := frozen(out, meta, meta["stores"]["pointers"])) else []
    want = eligible(meta["aged"], pointered(rows, cache))
    if meta["eligible"] != want:
        hold.append("the snapshot's eligible set is not what its frozen pointer row, cache and aging give")
    if sel["eligible"] != want or sel["aged"] != meta["aged"]:
        hold.append("the build's eligible or aged keys differ from the frozen inputs'")
    missing = [k for k in want if k not in meta["verified"]]
    if missing:
        hold.append(f"{len(missing)} exchange(s) have no verified record on disk "
                    f"({', '.join(missing)})")
    taken = []
    for bid in sel["blocks"]:
        b = ripe.get(bid)
        if not b:
            hold.append(f"the chosen block {bid} is not in the frozen ripe store")
            continue
        if any(k in taken or k not in want or meta["verified"].get(k) != b.get("receipts", {}).get(k)
               for k in b["keys"]):
            hold.append(f"the chosen block {bid} is not a disjoint cover of eligible keys with verified receipts")
        taken += b["keys"]
    expect = [[k, meta["verified"][k]] for k in want if k not in taken and k in meta["verified"]]
    if sel["pointers"] != expect:
        hold.append("the selection's pointer set is not the eligible keys less the chosen blocks' "
                    "(keys, order or receipt shas)")
    receipts = {}
    if f := frozen(out, meta, meta["paths"]["WORDS_INDEX"]):
        for l in f.read_text().splitlines():
            if l.strip():
                r = json.loads(l)
                receipts[r["key"]] = r                  # latest wins: rotate.receipts()
    lay = meta["pointer_layout"]
    try:
        pl = pointer_layout([k for k, _ in expect], receipts, POINTER, lay["budget"], meta["stores"]["pointers"])
    except ValueError as e:
        return hold + [str(e)]
    if [canonical(i) for i in items] != ([canonical(pl["item"])] if pl["item"] else []):
        hold.append("the pointer item is not the layout of the full pointer set (lines, fold, count or span)")
    if (sel.get("layout"), sel.get("visible"), sel.get("folded")) != (lay["version"], pl["visible"], pl["folded"]):
        hold.append("the selection's visible/folded split is not the layout's")
    shown.update(visible=pl["visible"], folded=pl["folded"])
    return hold


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


LITE_SELECTION = {"mode": "lite", "aged": [], "eligible": [], "blocks": [], "pointers": [],
                  "unverified": [], "stranded": [], "demoted": []}


def lite_checks(out: Path, meta: dict, sel: dict, body: list) -> list:
    """Check a "lite" package against the snapshot's session file alone: no blocks or
    pointers, every item allowed by the lite rule, nothing added or moved, and every
    message from either side there."""
    from tilth.loam import rotate as lr
    hold = []
    if sel != LITE_SELECTION:
        hold.append("a lite build selected something: blocks, pointers or aged keys")
    bad = [k for k, it in enumerate(body) if it.get("role") != "user" and not lr.lite_keeps(it)]
    if bad:
        hold.append(f"{len(bad)} item(s) in the lite body break the lite rule (first at {bad[0]})")
    src = frozen(out, meta, meta["rollout"]["path"])
    if src is None:
        return hold + ["the frozen rollout is not in the snapshot"]
    # Read again from the session file: the last compaction's replacement_history, then
    # every response item after it, in order, less what the lite rule drops. The body must
    # be exactly that.
    seen, sent = [], {"item_completed": [], "user_message": []}
    for raw in src.read_bytes().split(b"\n"):
        try:
            e = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        p = e.get("payload") or {}
        if e.get("type") == "compacted":
            seen, sent = list(p.get("replacement_history") or []), {k: [] for k in sent}
        elif e.get("type") == "response_item":
            seen.append(p)
        elif p.get("type") == "user_message":
            sent["user_message"].append([{"type": "text", "text": p.get("message") or ""}])
        elif p.get("type") == "item_completed" and (p.get("item") or {}).get("type") == "UserMessage":
            sent["item_completed"].append(p["item"].get("content") or [])
    seen = lr.restore_provenance(seen)
    kept = [lr.carry_item(it) for it in seen if lr.lite_keeps(it)]
    asks = [k for k, it in enumerate(kept) if lr.is_human(it)]
    first = asks[-lr.LITE_CUE_PROMPTS] if len(asks) >= lr.LITE_CUE_PROMPTS else 0
    want = [it for k, it in enumerate(kept) if k >= first or not (
        it.get("role") == "developer" and lr.text_of(it.get("content")).lstrip().startswith(lr.CUE))]
    if [canonical(i) for i in body] != [canonical(i) for i in want]:
        n = next((k for k, (a, b) in enumerate(zip(body, want)) if canonical(a) != canonical(b)),
                 min(len(body), len(want)))
        hold.append(f"the lite body is not the frozen window's lite sequence: {len(body)} item(s) against "
                    f"{len(want)}, first difference at {n} (an item added, left out, moved or a stale cue)")

    def said(xs, person):
        return [(it["role"], lr.text_of(it.get("content"))) for it in xs
                if it.get("type") == "message" and (person(it) or lr.is_agent(it))]
    if said(body, lambda it: it.get("role") == "user") != said(seen, lr.is_human):
        hold.append("the lite body's dialogue is not the frozen window's, in order and verbatim")
    # A witness that shares no rule with the build: Codex's own log of what a person sent. All of it has to be there.
    def same(sent_, part):
        """One part of a message as Codex logged it, and as it stored it. A picture from a file is logged by its
        path, so of that one only that a picture is there can be checked, or Codex's note that it couldn't read it."""
        text, kind = (part.get("text") or "").strip(), sent_.get("type")
        if kind == "text":
            return part.get("type") == "input_text" and text == sent_["text"].strip()
        return (part.get("type") == "input_image" and (kind == "local_image" or part.get("image_url") == (sent_.get("url") or sent_.get("image_url")))
                or kind == "local_image" and text.startswith("Codex could not read the local image"))

    def holds(item, log):                               # every part, each after the one before
        left = iter(item)
        return all(any(same(want, part) for part in left) for want in log)
    carried = iter([it.get("content") or [] for it in body if it.get("role") == "user"])
    for log in sent["item_completed"] or sent["user_message"]:
        log = [c for c in log if c.get("type") in ("image", "local_image") or c.get("type") == "text" and (c.get("text") or "").strip()]
        if log and not any(holds(item, log) for item in carried):
            hold.append(f"a message a person sent is not in the new window: {next((c['text'] for c in log if c.get('text')), 'a picture')[:60]!r}")
            break
    return hold


@private
def audit(out: Path) -> dict:
    """The verdict: pass, or hold with every reason found. It names the manifest, the
    digest and the runtime it judged, so that fire can refuse anything else."""
    manifest = verify_frozen(out)
    meta = json.loads((out / "in/meta.json").read_text())
    b = json.loads((out / "build.json").read_text())
    reasons = []
    if b.get("manifest") != manifest:
        reasons.append("build.json names a different manifest")
    if sha(out / "package.json") != b.get("digest"):
        reasons.append("package.json does not hash to the built digest")
    items = json.loads((out / "package.json").read_text())
    head = items[0]["content"][0]["text"] if items and items[0].get("role") == "developer" else ""
    if not head.startswith(f"=== loam === nonce {meta['nonce']} "):
        reasons.append("the package does not open with this crossing's loam header")
    if not b.get("report", {}).get("fits"):
        reasons.append("the plan does not fit: " + str(b.get("report", {}).get("why")))
    from tilth.loam import rotate as lr
    try:
        items = [items[0], *lr.marked_body(items[0], items[1:])]
    except (IndexError, ValueError) as exc:
        reasons.append(f"could not verify carried item provenance: {exc}")
    if len(items) < 2 or not lr.carried_data_text(items[1]).startswith(lr.NOTES):
        reasons.append("carried notes must follow the header as assistant output")
    if any(it.get("role") == "developer" and lr.carried_data_text(it, legacy=True) for it in items):
        reasons.append("carried data has developer authority")
    if (b.get("selection") or {}).get("mode") == "lite":
        rows, coverage = [], []
        reasons += lite_checks(out, meta, b.get("selection"), items[2:])
    else:
        rows, coverage, hold = ledger(out, manifest, b.get("digest"), items)
        reasons += hold
    if b.get("selection_sha256") != selection_sha(b.get("selection")):
        reasons.append("build.json's selection does not hash to its recorded selection_sha256")
    v = {"manifest": manifest, "digest": b.get("digest"), "runtime_sha256": b.get("runtime", {}).get("runtime_sha256"),
         "selection_sha256": selection_sha(b.get("selection")),
         "result": "hold" if reasons else "pass", "reasons": reasons, "ledger": rows, "coverage": coverage,
         "t": iso(int(time.time()))}
    write_private(out / "verdict.json", canonical(v))
    return v


def check_fire(out: Path) -> tuple[dict, list, dict]:
    """Everything that must hold before anything is touched. Returns (meta, items, built):
    built is the report and selection of one last build, checked against the verdict."""
    v = json.loads((out / "verdict.json").read_text())
    if v.get("result") != "pass":
        raise RuntimeError(f"no passing verdict: {v.get('result')} {v.get('reasons')}")
    if verify_frozen(out) != v["manifest"]:
        raise RuntimeError("in/ is not the snapshot the verdict judged")
    if sha(out / "package.json") != v["digest"]:
        raise RuntimeError("package.json is not the package the verdict judged")
    _, digest, info = build(out)                 # and in/ still builds to exactly that package
    if digest != v["digest"]:
        raise RuntimeError(f"in/ now builds to {digest[:12]}, the verdict passed {v['digest'][:12]}")
    if info["runtime"]["runtime_sha256"] != v["runtime_sha256"]:
        raise RuntimeError("the runtime changed since the verdict")
    if not v.get("selection_sha256"):
        raise RuntimeError("the verdict binds no selection; cross again")
    if info["selection_sha256"] != v["selection_sha256"]:
        raise RuntimeError("in/ now selects a different set than the verdict passed")
    return (json.loads((out / "in/meta.json").read_text()), json.loads((out / "package.json").read_text()),
            {"report": info["report"], "selection": info["selection"]})


def archive_prefix(out: Path, meta: dict) -> tuple[Path, int, bool]:
    """Archive exactly in/archive.gz (redacted in SNAPSHOT) under its content-addressed
    name. A file already there with the same bytes is a retry; different bytes are
    refused. It is read back before a crossing points at it. Returns (dest, redactions, new)."""
    from tilth.loam import rotate as lr
    data = (out / "in/archive.gz").read_bytes()
    lr.archive_dir()
    dest = lr.ARCHIVE / meta["archive_name"]
    new = not dest.exists()
    if new:
        fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.")
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, dest)
    elif dest.read_bytes() != data:
        raise RuntimeError(f"archive {dest.name} exists with different content: refusing a collision")
    if dest.read_bytes() != data:
        raise RuntimeError(f"archive {dest.name} does not read back as these bytes")
    return dest, meta["archive_redactions"], new


def archive_tail(lr, name: str, data: bytes) -> Path:
    """The checked tail's own archive: `data`, the
    redacted tail bytes, gzipped deterministically under a content-addressed
    name, and read back. Raises RuntimeError if it doesn't match; nothing has
    moved yet."""
    import gzip
    gz = gzip.compress(data, mtime=0)
    lr.archive_dir()
    dest = lr.ARCHIVE / name
    if not dest.exists():
        fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.")
        with os.fdopen(fd, "wb") as f:
            f.write(gz)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, dest)
    elif dest.read_bytes() != gz:
        raise RuntimeError(f"tail archive {dest.name} exists with different content: refusing a collision")
    if dest.read_bytes() != gz or gzip.decompress(gz) != data:
        raise RuntimeError(f"tail archive {dest.name} does not read back as these bytes")
    return dest


def _is_header(r, mark: str) -> bool:
    if not isinstance(r, dict) or r.get("type") != "response_item":
        return False
    p = r.get("payload")
    if not isinstance(p, dict) or p.get("role") != "developer":
        return False
    return any(isinstance(c, dict) and isinstance(c.get("text"), str) and c["text"].startswith(mark)
               for c in p.get("content") or [])


def header_index(rows: list, nonce: str) -> int | None:
    """Where the injected Loam header for this nonce is: a developer response_item
    whose content STARTS with the mark. A user or tool message that merely quotes
    the nonce is not a header."""
    mark = f"=== loam === nonce {nonce} "
    return next((i for i, r in enumerate(rows) if _is_header(r, mark)), None)


def has_header(rollout: Path, nonce: str) -> bool:
    """header_index over a rollout on disk, tolerating malformed lines."""
    mark = f"=== loam === nonce {nonce} "
    try:
        with rollout.open() as f:
            for l in f:
                if mark not in l:
                    continue
                try:
                    if _is_header(json.loads(l), mark):
                        return True
                except ValueError:
                    continue
    except OSError:
        pass
    return False


# Which of the steps after the switch have finished. First written before the switch.
AFTERMATH = "aftermath.json"
STEPS = ("log", "commit", "delivery", "fired", "prune")


def aftermath(out: Path) -> dict | None:
    try:
        a = json.loads((out / AFTERMATH).read_text())
    except (OSError, ValueError):
        return None
    return a if isinstance(a, dict) and isinstance(a.get("done"), list) else None


def _aftermath_write(out: Path, a: dict) -> None:
    from tilth.loam import durable as C
    C.durable_write(out / AFTERMATH, canonical(a), mode=0o600)


def aftermath_done(out: Path, step: str) -> None:
    a = aftermath(out) or {"done": []}
    if step not in a["done"]:
        a["done"].append(step)
        _aftermath_write(out, a)


def read_back(rollout: Path, items: list, nonce: str) -> str | None:
    """None if the new rollout holds exactly the package from its header on;
    otherwise what differs. Only Codex's own two fields are dropped."""
    with rollout.open() as f:
        rows = [json.loads(l) for l in f if l.strip()]
    start = header_index(rows, nonce)
    if start is None:
        return "the loam header is not in the new rollout"
    got = [r["payload"] for r in rows[start:] if r.get("type") == "response_item"]
    if len(got) != len(items):           # read before any turn: nothing may follow, nothing be missing
        return f"the new rollout holds {len(got)} items from the header on, the package {len(items)}"
    for k, (a, g) in enumerate(zip(items, got)):
        # a field Codex adds is ignored only where the package doesn't carry it: an
        # encrypted item keeps its id in the package, and that id must land unchanged
        g = {f: v for f, v in g.items() if f not in CODEX_ADDS or f in a}
        if canonical(a) != canonical(g):
            return f"item {k} ({a.get('type')}) differs from the package"
    return None


def crossings_root() -> Path:
    """Where crossings live: beside the aged words, private and, like them, never
    in git. A crossing holds a raw rollout; a tracked one would publish it. So
    before anything is written, git itself is asked: a path git would track is
    refused. Outside any repository, git says so, and that is
    fine."""
    from tilth.loam import rotate as lr
    root = lr.WORDS / "crossings"
    private_dirs(lr)
    untracked(root, "a crossing holds a raw rollout")
    return root


def private_dirs(lr) -> None:
    """The words and memory trees: verbatim words, ripe and cached blocks, the
    pending commit. Checked before ripen or a crossing writes anything there."""
    untracked(lr.WORDS, "aged words are kept verbatim")
    untracked(lr.MEMORY, "memory holds model-written blocks and the pending commit")



KEEP_SUCCESSES, KEEP_DAYS, KEEP_STOPPED = 2, 7, 3


OWNER = "owner.json"


def made_here(d: Path) -> bool:
    """Whether Tilth made this folder for a crossing: it says so itself, or, from before it did, its frozen copy does."""
    if not re.fullmatch(r"\d{10}-[0-9a-f]{12}", d.name):
        return False
    for f, name in ((d / OWNER, lambda m: m["crossing"]), (d / "in/meta.json", lambda m: f"{m['as_of']}-{m['nonce']}")):
        try:
            if not any(p.is_symlink() for p in (d, f.parent, f)) and name(json.loads(f.read_text())) == d.name:
                return True
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return False


def prune(root: Path, log, stopped: int = KEEP_STOPPED) -> None:
    """A fired crossing (fired.json, written after the switch is verified) is pruned only if it is neither among
    the newest KEEP_SUCCESSES nor younger than KEEP_DAYS. Of those that stopped before the switch, the newest
    `stopped` stay, to be looked at; one that stopped during it (aftermath.json) always does. Anything else in
    the folder is not Tilth's to delete. Each prune is logged with its bytes."""
    ours = sorted(d for d in root.iterdir() if made_here(d))
    fired = sorted((json.loads((d / "fired.json").read_text())["as_of"], d) for d in ours if (d / "fired.json").is_file())
    now = time.time()
    gone = [d for as_of, d in fired[:-KEEP_SUCCESSES] if now - as_of >= KEEP_DAYS * 86400]
    early = [d for d in ours if not (d / "fired.json").exists() and not (d / AFTERMATH).exists()]
    for d in gone + early[:max(0, len(early) - stopped)]:
        size = sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
        for f in [d, *d.rglob("*")]:
            if not f.is_symlink():
                f.chmod(0o700)
        import shutil
        shutil.rmtree(d)
        log(stage="pruned", crossing=d.name, bytes=size)


def record_verdict(lr, old: str, out: Path, manifest: str, digest: str, v: dict) -> None:
    """Write down the audit where it outlives the crossing's own files."""
    lr.log(stage="audited", old=old, crossing=str(out), manifest=manifest, digest=digest, result=v["result"],
           coverage=len(v["coverage"]))
    # Durable: crossings get pruned, the ledger doesn't. The coverage row is
    # written even when empty, so "nothing unexamined" is recorded, not inferred
    # (verdict.json alone held the list, and prune deletes it).
    for row in [*v["ledger"],
                {"kind": "coverage", "digest": v["digest"], "manifest": v["manifest"], "coverage": v["coverage"]}]:
        lr._append(ledger_path(lr), json.dumps({**row, "result_of_verdict": v["result"],
                                                           "t": v["t"]}, ensure_ascii=False) + "\n")


class Writers:
    """Codex's own locks on who may write a session, used as Codex does when it publishes one (codex-rs/rollout/src/
    writer_lock.rs): whoever writes holds the thread's lock, and takes the coordination lock first to get it. With the
    coordination lock held, and the thread's lock free, nobody is writing and nobody can begin."""

    def __init__(self, lr, thread: str):
        self.dir, self.open = lr.CODEX_HOME / "thread-writer-locks", []
        self.path = self.dir / f"{thread}.lock"

    def _free(self, f, seconds: float) -> bool:
        import fcntl
        until = time.monotonic() + seconds
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                if time.monotonic() >= until:
                    return False
                time.sleep(0.05)

    def find(self) -> str | None:
        """The lock of the Codex that writes now, before it is closed: later, its name may be gone or another file's."""
        try:
            self.open.append(self.path.open("r+b"))
        except OSError:
            return "it can't be told which Codex writes this session"
        return "no Codex writes this session" if self._free(self.open[0], 0) else None

    def stop(self) -> str | None:
        """Nobody writes it any more, and nobody can until release()."""
        if not self._free(self.open[0], 10):
            return "a Codex still writes this session"
        self.open.append((self.dir / ".coordination.lock").open("a+b"))
        if not self._free(self.open[-1], 30):
            return "another Codex was busy for half a minute"
        try:
            now = self.path.open("r+b")
        except FileNotFoundError:
            return None                                          # its writer tidied up
        self.open.append(now)
        same = os.path.sameopenfile(now.fileno(), self.open[0].fileno())
        return None if same or self._free(now, 0) else "a Codex still writes this session"

    def release(self) -> None:
        for f in self.open:
            f.close()


def late(lr, path: Path, frozen: Path, file: tuple | None) -> str | None:
    """Why the window can't be left: something was said in it after it was copied, or may have been."""
    with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        st = os.fstat(f.fileno())
        if file and (st.st_dev, st.st_ino) != tuple(file):
            return f"{path} was replaced by another file"
        now, copied = f.read(), frozen.read_bytes()
    if not now.startswith(copied):
        return f"{path} no longer begins with what was copied"
    if not now.endswith(b"\n"):                                  # half a line, even if it reads as a whole one
        return lr.BUSY
    for raw in now[len(copied):].splitlines():
        try:
            row = json.loads(raw)
            said = row["type"] == "response_item" or row["payload"].get("type") in ("task_started", "user_message")
        except (ValueError, KeyError, TypeError, AttributeError):
            said = True
        if said:
            return lr.BUSY
    return lr.BUSY if lr.queued(lr.thread_id(path)) else None


def fire(path: Path, deliveries_log, server=None, requested: dict | None = None, edit: str | None = None,
         file: tuple | None = None, close=None) -> str:
    """The whole crossing, under the crossing lock: snapshot, build twice, audit, and then
    switch to the audited window or stop.

    requested: how many pointers the request mentioned ({total, visible, folded}). It is only
    reported. The window has usually grown since the request, so more may leave it now, and
    the plan id usually differs from the requested one.
    edit: the fingerprint of what the agent agreed to when it asked (rotate.plan). The built window must have the
    same one, or nothing happens. file: the session file's (device, inode) when it was approved.
    close: closes the Codex that has the window, or says why not. Only with it closed is it certain that
    nothing more is said there, so the switch comes after it."""
    import fcntl
    from tilth.loam import rotate as lr
    server = server or lr.AppServer
    try:
        root = crossings_root()                                  # before anything is written
    except RuntimeError as e:
        return f"Not fired: {e}. Nothing moved."
    lock = lr.locked(fcntl.LOCK_EX)                 # one crossing at a time
    try:
        old = lr.thread_id(path)
        if not lr.mine(old):
            return f"Not fired: thread {old} is not on this line of work. Nothing moved."
        if lr.queued(old):
            return f"Not fired: {lr.queued(old)} message(s) are queued for this thread. Let them arrive, then rotate."
        try:
            prune(root, lr.log, KEEP_STOPPED - 1)       # room for this one: if it is stopped, it never gets to the prune at the end
        except Exception as e:
            lr.log(stage="prune-failed", why=repr(e)[:300])
        as_of, nonce = int(time.time()), os.urandom(6).hex()
        out = root / f"{as_of}-{nonce}"
        manifest = snapshot(path, out, as_of=as_of, nonce=nonce, file=file)                # 1. one moment, frozen
        _, digest, _ = build_twice(out)                                          # 2. the bytes, twice
        v = audit(out)                                                           # 3. judged by hash
        record_verdict(lr, old, out, manifest, digest, v)
        if v["result"] != "pass":
            return f"HOLD: {'; '.join(v['reasons'])}. Nothing moved; the crossing is kept at {out}."
        report = json.loads((out / "build.json").read_text())["report"]
        if edit is not None and report.get("mode") != "lite" and report.get("edit") != edit:
            return ("Not fired: the conversation or your notes changed after you asked, so what would move is not what you saw. "
                    f"Nothing moved. Look again with `{lr.CLI} rotate`, and ask again.")
        frozen = out / "in/fs" / str(path).lstrip("/")
        writers = Writers(lr, old)
        # Without close() (a person approved it), Codex stays open: what was said since the copy still stops the switch.
        last = (lambda: late(lr, path, frozen, file) or writers.find() or close() or writers.stop()
                or late(lr, path, frozen, file)) if close else (lambda: late(lr, path, frozen, file))
        try:
            return fire_frozen(lr, old, out, nonce, digest, deliveries_log, server, requested, before_line=last)
        finally:
            writers.release()
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


class Timer:
    """Time taken per step, for one `timing` row in rotations.jsonl. Nothing depends on it."""
    def __init__(self):
        self.ms, self.counts, self._t = {}, {}, time.monotonic()

    def lap(self, name: str) -> None:
        t = time.monotonic()
        self.ms[name] = self.ms.get(name, 0) + round((t - self._t) * 1000)   # a step repeated is summed
        self._t = t


def log_timing(lr, phase: str, tm: Timer, **kw) -> None:
    """A timing row that can't be written is dropped: the switch may already have happened."""
    try:
        lr.log(stage="timing", phase=phase, ms=tm.ms, total_ms=sum(tm.ms.values()),
               **({"counts": tm.counts} if tm.counts else {}), **kw)
    except Exception:
        pass


def fire_frozen(lr, old: str, out: Path, nonce: str, digest: str, deliveries_log, server,
                requested: dict | None = None, before_line=None, tail: dict | None = None) -> str:
    """From the passed audit to the switch and the steps after it. The caller holds the
    crossing lock.

    before_line, if given, runs right before the switch and returns a reason to stop, or None.
    tail, if given, is one more item to carry after the package, as {item, toks, data, name,
    sha256}: `data` is archived under `name` first. The audit does not cover it, and the log
    says so."""
    tm = Timer()
    try:
        return _fire_frozen(lr, old, out, nonce, digest, deliveries_log, server, requested, before_line, tail, tm)
    finally:
        log_timing(lr, "fire", tm, old=old, nonce=nonce)


def _fire_frozen(lr, old, out, nonce, digest, deliveries_log, server, requested, before_line, tail, tm) -> str:
    meta, items, built = check_fire(out)                                     # 4. exactly what passed
    tm.lap("check_fire")
    as_of, root = int(meta["as_of"]), out.parent                             # as snapshot() named them
    try:
        dest, hits, new_archive = archive_prefix(out, meta)                  # 5. nothing is lost
    except (subprocess.CalledProcessError, RuntimeError, OSError) as e:               # before the switch: say so
        err = (getattr(e, "stderr", b"") or b"").decode(errors="replace").strip()[-300:] or str(e)[:300]
        lr.log(stage="failed", old=old, nonce=nonce, why=f"archive: {err}")
        return f"Not fired: the archive could not be written ({err}). Nothing moved; the crossing is kept at {out}."
    tm.lap("archive")
    lr.log(stage="archived", old=old, archive=str(dest), redactions=hits, reused=not new_archive)
    package_items, extra = items, 0
    if tail:
        try:
            tdest = archive_tail(lr, tail["name"], tail["data"])
        except (subprocess.CalledProcessError, RuntimeError, OSError) as e:
            err = (getattr(e, "stderr", b"") or b"").decode(errors="replace").strip()[-300:] or str(e)[:300]
            lr.log(stage="failed", old=old, nonce=nonce, why=f"tail archive: {err}")
            return f"Not fired: the tail's archive could not be written ({err}). Nothing moved."
        lr.log(stage="archived-tail", old=old, archive=str(tdest), sha256=tail["sha256"])
        items, extra = items + [tail["item"]], tail["toks"]
        tm.lap("tail_archive")
    was = lr.thread_context(old)
    srv = server()                                                           # 6. the new window
    tm.lap("server_start")
    try:
        t = srv.call("thread/start", {"cwd": was["cwd"]})["thread"]
        new, new_path = t["id"], t.get("path")
        tm.lap("thread_start")
        srv.call("thread/inject_items", {"threadId": new, "items": items}, timeout=120)
        tm.lap("inject")
    finally:
        srv.close()
        tm.lap("server_close")
    np_ = Path(new_path) if new_path else next(lr.CODEX_HOME.glob(f"sessions/**/rollout-*{new}.jsonl"), None)
    why = read_back(np_, items, nonce) if np_ else "the new rollout is not on disk"
    tm.lap("read_back")
    if why:                                                                  # 7. those bytes, verified
        lr.log(stage="failed", old=old, new=new, nonce=nonce, why=why)
        return f"Not switched: {why}. Your current thread is unchanged; thread {new} stays on disk for inspection."
    r, sel = built["report"], built["selection"]                            # checked, never reread
    split = {k: r["pointers"][k] for k in ("total", "visible", "folded")} if r.get("pointers") else None
    lr.log(stage="built", old=old, new=new, nonce=nonce, items=len(items), digest=digest,
           **({"pointers": split} if split else {}), **({"requested_pointers": requested} if requested else {}),
           **({"tail": {"sha256": tail["sha256"], "toks": extra, "items": len(package_items)},
               "audit": "the audit verdict covers the package only"} if tail else {}))
    if not r.get("fits"):
        return "Not fired. " + lr.show(r)
    lr.log(stage="verified", old=old, new=new, items=len(items))
    # Everything needed after the switch is written down before it, so that nothing after it depends on a read.
    ripe = {b["id"]: b for b in latest_by_id(jsonl(out / "in/fs" / meta["stores"]["ripe"].lstrip("/")))}
    rec = {"digest": digest, "old": old, "new": new, "t": lr.now(), "crossing": str(out),
           "blocks": [ripe[bid] for bid in sel["blocks"]], "pointers": sel["pointers"]}
    write_private(pending_path(lr), canonical(rec))
    tm.lap("pending")
    if before_line:                                                          # the caller's last check
        why = before_line()
        tm.lap("pre_line")
        if why:
            pending_path(lr).unlink(missing_ok=True)
            return f"Not switched: {why}. Your line is unchanged; thread {new} stays on disk, unused."
    _aftermath_write(out, {"archive": str(dest), "done": []})   # before the switch
    from tilth.loam import durable as C                                
    C.durable_write(lr.ROTATING, json.dumps({"old": old, "new": new, "nonce": nonce, "t": lr.now()}).encode(),
                    mode=0o644)
    lr.line.follow(lr.STATE, old, new)                                       # the same line of work
    C.durable_write(lr.LINE, (new + "\n").encode(), mode=0o644)            # 9. the switch
    tm.lap("switch")
    # From here the new thread is the current one. A later step that fails is logged and named
    # in the message, but the crossing has happened.
    warnings = []

    def after(what, step, fn):
        try:
            fn()
        except Exception as e:
            warnings.append(f"{what} failed after the switch: {e}")
            try:
                lr.log(stage="post-switch-warning", old=old, new=new, what=what, why=str(e)[:300])
            except Exception:
                pass
            return
        try:
            aftermath_done(out, step)
        except Exception as e:
            warnings.append(f"recording that {what} finished failed: {e}")

    after("logging the switch", "log", lambda: lr.log(stage="switched", old=old, new=new, nonce=nonce,
                                                      archive=str(dest), digest=digest))
    def commit_state():                                                      # 10. blocks and pointers
        apply_commit(lr, rec)
        pending_path(lr).unlink()

    after("committing the memory blocks and pointer set (the next crossing will repair it)", "commit",
          commit_state)
    after("recording the delivery", "delivery",
          lambda: deliveries_log("sent", nonce=nonce, via="rotate", old=old, new=new))
    after("marking the crossing fired", "fired", lambda: write_private(
        out / "fired.json", canonical({"as_of": as_of, "new": new, "digest": digest})))
    if (out / "fired.json").exists():
        after("pruning old crossings", "prune", lambda: prune(root, lr.log))
    tm.lap("aftermath")
    warn = "".join(f"\nWarning: {w}." for w in warnings)
    said = ""
    if split:
        said = f" Old exchanges listed: {split['total']} ({split['visible']} shown, {split['folded']} only counted)"
        if requested and requested != split:
            said += f"; the request said {requested.get('total')}, and the window grew after it"
        said += "."
    return (f"Rotated. Your line is now thread {new} (~{(r['estimate'] + extra) // 1000}k estimated).{said} The old thread {old} is archived at {dest}. "
            f"End your turn now. Your next turn opens there. "
            f"{lr.OP}: if Codex is open, /resume {new}.\n"
            f"To go back if anything is wrong: {lr.CLI} unrotate" + warn)


# ---------------------------------------------------------------- inside the sandbox

def runtime_identity(paths) -> str:
    """A hash of everything a build could see of each runtime path it touched: type, mode,
    size, mtime, a directory's listing, a symlink's target, a file's content. Symlinks are
    followed, and what they lead to is hashed too."""
    todo, seen = sorted(paths), set()
    while todo:
        f = todo.pop()
        if f in seen:
            continue
        seen.add(f)
        r = os.path.realpath(f)
        if r != f:
            todo.append(r)
    h = hashlib.sha256()
    for f in sorted(seen):
        try:
            st = os.lstat(f)
        except FileNotFoundError:
            h.update(f.encode() + b"\0absent\0")
            continue
        h.update(b"%s\0%o\0%d\0%d\0" % (f.encode(), st.st_mode, st.st_size, st.st_mtime_ns))
        if stat_mod.S_ISDIR(st.st_mode):
            h.update(b"\0".join(n.encode() for n in sorted(os.listdir(f))))
        elif stat_mod.S_ISLNK(st.st_mode):
            h.update(os.readlink(f).encode())
        elif stat_mod.S_ISREG(st.st_mode):
            h.update(hashlib.sha256(Path(f).read_bytes()).digest())
        h.update(b"\1")
    return h.hexdigest()


def _sealed(inn: str) -> None:
    meta = json.loads(Path(inn, "meta.json").read_text())
    root = meta["code_root"]
    allowed = {meta["rollout"]["path"], *meta["files"]}
    stdlib = os.path.dirname(os.__file__)                       # e.g. /usr/lib/python3.12
    trees = (stdlib + "/", root + "/", inn + "/")
    exe = {sys.executable, os.path.realpath(sys.executable)}
    touched = set()
    refused = []

    # A refusal is recorded as well as raised: code that catches OSError and treats
    # the file as absent must still fail the build, at the end, not drift quietly.
    # Directories bwrap creates to hold the binds hold no state of their own: a stat
    # (resolve() walks them) may see them; an open or a listing may not.
    ancestors = {str(a) for x in [*allowed, root, inn] for a in Path(x).parents}

    def check(p, stat=False) -> None:
        p = os.path.abspath(os.fsdecode(p))
        if p.startswith(stdlib + "/") or p in exe:
            touched.add(p)                       # runtime, outside in/: hashed into the identity
            return
        if p in allowed or p in (root, inn) or p.startswith(trees) or p == "/dev/null":
            return
        if stat and p in ancestors:
            return
        refused.append(p)
        raise PermissionError(f"sealed build: {p} is not in the snapshot")

    def hook(event, args):
        if event == "open":
            if not isinstance(args[0], int):
                check(args[0])
        elif event in ("os.listdir", "os.scandir"):
            check(args[0] if args and args[0] is not None else ".")
        elif event.startswith(("subprocess.", "os.exec", "os.posix_spawn", "os.spawn", "os.fork", "os.system",
                               "socket.connect", "socket.getaddrinfo", "urllib.")):
            refused.append(event)
            raise PermissionError(f"sealed build: {event} is not allowed")

    # stat is not an audit event, and live_md(), carry_note() and WORDS_OFF.exists()
    # all stat before (or instead of) opening. Path.stat/exists/is_file go through
    # os.stat; the import system uses posix.stat directly and is unaffected.
    def guarded(fn):
        def g(path, *a, **k):
            if not isinstance(path, int):
                check(path, stat=True)
            return fn(path, *a, **k)
        return g
    os.stat, os.lstat = guarded(os.stat), guarded(os.lstat)
    sys.addaudithook(hook)
    as_of = meta["as_of"]
    time.time = lambda: float(as_of)              # the only clock the build has
    from tilth.loam import rotate as lr

    class _DT(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return dt.datetime.fromtimestamp(as_of, tz)
    shim = type(sys)("datetime_at_as_of")
    shim.__dict__.update(dt.__dict__)
    shim.datetime = _DT
    lr.dt = shim
    lr.now = lambda: iso(as_of)
    lr.archive_name = lambda path: meta["archive_name"]
    # Aged words are written before the snapshot (checked below), so the rendered
    # text that redaction protects is never used here; secrets never enter the sandbox.
    lr.known_values = lambda: []

    for k, v in meta["paths"].items():
        got = getattr(lr, k)
        if (str(got) if got is not None else None) != v:
            raise SystemExit(f"sealed build: {k} resolves to {got}, the snapshot recorded {v}")
    for real, rec in meta["files"].items():
        if not rec.get("absent") and int(os.stat(real).st_mtime) != rec["mtime"]:
            raise SystemExit(f"sealed build: {real} mtime differs from the snapshot")

    rollout = Path(meta["rollout"]["path"])
    p = lr.plan(rollout)
    if not p["report"]["fits"]:
        raise SystemExit("sealed build: " + lr.show(p["report"]))
    if any(not e["done"] for e in p["aging"]):
        raise SystemExit("sealed build: aged words were not written before the snapshot")   # snapshot() writes them
    if p["report"].get("mode") == "lite":          # no selection: the plan's items are the body
        selection, body = dict(LITE_SELECTION), p["items"]
    else:
        # Memory blocks that are ready, and pointers for the rest. No model runs here.
        aged = [e["key"] for e in p["aging"]]
        cache = lr.memory_blocks()
        keys = eligible(aged, pointered(jsonl(Path(meta["stores"]["pointers"])), cache))
        c = choose(lr, keys, jsonl(Path(meta["stores"]["ripe"])), meta["verified"], cache)
        chosen, pointers, stranded, demoted, memory = c["chosen"], c["pointers"], c["stranded"], c["demoted"], c["memory"]
        unverified = [k for k in pointers if k not in meta["verified"]]
        named = [k for k in pointers if k in meta["verified"]]
        selection = {"aged": aged, "eligible": keys, "blocks": [b["id"] for b in chosen],
                     "pointers": [[k, meta["verified"][k]] for k in named],   # ordered
                     "unverified": unverified, "stranded": stranded, "demoted": demoted}
        if lay := meta.get("pointer_layout"):
            pl = pointer_layout(named, lr.receipts(), lr.POINTER, lay["budget"], meta["stores"]["pointers"])
            ptr = [pl["item"]] if pl["item"] else []
            selection.update(layout=lay["version"], visible=pl["visible"], folded=pl["folded"])
            p["report"]["estimate"] += pl["toks"]       # plan() never saw the pointer item; the report now does
            p["report"]["pointers"] = {"total": len(named), "visible": len(pl["visible"]),
                                       "folded": len(pl["folded"]), "toks": pl["toks"]}
        else:                                           # an older snapshot: every pointer line
            ptr = [pointer_item(named, lr.receipts(), lr.POINTER)] if named else []
        body = memory + ptr + p["items"][p["memory_n"]:]
    items = lr.window(p, body, meta["nonce"], iso(as_of), meta["archive_name"], rollout)
    header = lr.text_of(items[0]["content"])
    p["report"]["estimate"] += lr.toks(header) - lr.toks(header.rpartition(lr.PROVENANCE)[0])
    if refused:
        raise SystemExit(f"sealed build: refused {sorted(set(refused))}: is not in the snapshot")
    # Every runtime path this build touched, plus every loaded module, including those
    # imported before the hook was installed.
    mods = {m.__file__ for m in list(sys.modules.values())
            if getattr(m, "__file__", None) and m.__file__.startswith(stdlib + "/")}
    files = sorted(touched | mods | {os.path.realpath(sys.executable)})
    runtime = {"python": sys.version, "executable": os.path.realpath(sys.executable),
               "files": len(files), "runtime_sha256": runtime_identity(files), "paths": files}
    sys.stdout.buffer.write(canonical({"items": items, "report": p["report"], "runtime": runtime,
                                       "selection": selection}))


def main(argv: list[str]) -> int:
    if argv[:1] == ["_sealed"]:
        _sealed(argv[1])
        return 0
    if argv[:1] == ["snapshot"] and len(argv) >= 3:
        import fcntl
        from tilth.loam import rotate as lr
        opts = dict(zip(argv[3::2], argv[4::2]))
        lock = lr.locked(fcntl.LOCK_EX)
        try:
            m = snapshot(Path(argv[1]), Path(argv[2]), as_of=opts.get("--as-of"), nonce=opts.get("--nonce"))
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()
        print(m)
        return 0
    if argv[:1] == ["ripen"] and len(argv) == 2:
        print(ripen(Path(argv[1])))
        return 0
    if argv[:1] == ["build"] and len(argv) == 2:
        _, digest, _ = build_twice(Path(argv[1]))
        print(digest)
        return 0
    print("usage: crossing.py snapshot ROLLOUT DIR [--as-of T] [--nonce N] | build DIR | ripen ROLLOUT",
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
