"""Memory blocks: old exchanges condensed into short lines by a model. Off unless [ripen] is on.

Each line says which exchange it comes from, and the exchange itself stays on disk word for
word, so the agent can check. A line the auditor model can't support from the exchange is
repaired once or dropped.

The commands behind `tilth loam recall` and `tilth loam search`:

  recall <m-id>        a memory block
  recall <key>         one exchange, word for word
  search <term>        the blocks first, then the exchanges
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from tilth import models
from tilth.loam import rotate as loam

LINE = re.compile(r"^(said|decided|open|quote)\s+(.+?)\s+\[([0-9a-f]{8}(?:[ ,]+[0-9a-f]{8})*)\]\s*$")
CMD = loam.CLI


def keys_of(field: str) -> list[str]:
    return re.findall(r"[0-9a-f]{8}", field)


# ---------------------------------------------------------------- the record

def written() -> dict:
    return {k: r for k, r in loam.receipts().items() if r.get("stage") == "written"}


def record(r: dict) -> str:
    """One exchange, verbatim, from its receipt (without its chunk header line)."""
    a, b = r["lines"]
    text = "".join(Path(r["file"]).read_text().splitlines(True)[a - 1:b])
    head = r.get("head") or ""
    return text[len(head):] if head and text.startswith(head) else text


def records_for(keys: list[str]) -> tuple[dict, list[dict]]:
    have = written()
    rs = [have[k] for k in keys if k in have]
    if len(rs) != len(keys):
        raise RuntimeError("an aged exchange has no written receipt; nothing to compress from")
    return {r["key"][:8]: record(r) for r in rs}, rs


def recall(ref: str) -> str:
    if ref.startswith("m-"):
        hit = [b for b in loam.memory_blocks() if b["id"].startswith(ref)]
        if not hit:
            return f"No memory block {ref}."
        b = hit[-1]
        return b["block"] + f"\n\n(to read an exchange: {CMD} recall <key>; keys: {' '.join(k[:8] for k in b['keys'])})"
    hit = sorted((r for r in written().values() if r["key"].startswith(ref)),
                 key=lambda r: (r["file"], r["lines"][0]))
    if not hit:
        return f"No exchange {ref}. Only exchanges that have left the window can be recalled."
    return "".join(f"[{r['key'][:8]} · {r['file']} lines {r['lines'][0]}-{r['lines'][1]}]\n{record(r)}\n"
                   for r in hit)


def search(term: str, limit: int = 40) -> str:
    """Memory blocks first, then the exchanges themselves. Case-insensitive."""
    t = term.lower()
    out = []
    for b in loam.memory_blocks():
        for l in b["block"].splitlines():
            if t in l.lower():
                out.append(f"{b['id']} · {l}")
    for f in sorted(loam.WORDS.glob("*.md")):
        key = None
        for n, l in enumerate(f.open(), 1):
            if l.startswith("### exchange "):
                key = l.split()[2][:8]
            elif t in l.lower():
                out.append(f"{key or '?'} · {f.name}:{n} · {l.strip()[:160]}")
    if not out:
        return f"Nothing for {term!r}. This searches only exchanges that have left the window."
    more = len(out) - limit
    return "\n".join(out[:limit]) + (f"\n… {more} more; narrow the term" if more > 0 else "")


# ---------------------------------------------------------------- writing

# The names used in the prompts below, and in the record that lines are checked against.
P = loam.tc.people()


def _described(name: str, kind: str) -> str:
    return f"{name} ({kind})" if kind else name


def _partners() -> str:
    names = [_described(P["operator"], P["operator_kind"])]
    names += [_described(x["name"], x["kind"]) for x in P["peers"]]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _who_brief() -> str:
    out = f'Who is who: "#### {P["name"]}" is {P["name"]}. '
    for x in P["peers"]:
        out += f'A "#### user" message that begins with\n"{x["envelope"]}" is {x["name"]} writing to {P["name"]}. '
    out += 'Other "#### user" messages are\n' if P["peers"] else '"#### user" messages are\n'
    return out + f'{P["operator"]}, unless the text clearly shows otherwise; if you can\'t tell, write "user".'


def _who_repair() -> str:
    out = f'Keep speakers named: "#### {P["name"]}" is\n{P["name"]}; '
    for x in P["peers"]:
        out += f'a "#### user" message beginning "{x["envelope"]}" is {x["name"]}; '
    out += 'other "#### user"\nmessages are ' if P["peers"] else '"#### user"\nmessages are '
    return out + f'{P["operator"]}.'


def _who_audit() -> str:
    out = f'Who is who: "#### {P["name"]}" is {P["name"]}. '
    for x in P["peers"]:
        out += f'A "#### user" message beginning with\n"{x["envelope"]}" is {x["name"]}. '
    out += 'Other "#### user" messages are ' if P["peers"] else '"#### user" messages are '
    return out + f'{P["operator"]}.'


RELATIONSHIP = "\n   and the relationship." if P["keep_relationship"] else "."
BRIEF = f"""You are writing part of the working memory of {P["name"]}, {P["kind"]}, from a stretch
of {P["poss"]} own conversation with {_partners()}. {P["subj"].capitalize()}
will read what you write instead of the conversation itself. The verbatim
conversation is kept, and every line you write points to the exchange it came
from, so {P["subj"]} can go back and check.

{_who_brief()}

Write one claim per line, in this exact form:
TYPE<TAB>statement<TAB>[key] or [key key]

TYPE is one of:
  said     who said or proposed what, in your own words
  decided  something that was agreed or settled, and by whom
  open     something left unfinished or unanswered by the end of this stretch
  quote    words worth keeping exactly: Speaker: "exact words"
           (copied character for character from the exchange; keep it short)

Rules:
1. Every line ends with the 8-character key of the exchange it comes from,
   taken from that exchange's EXCHANGE header, in square brackets. If the
   line draws on more than one exchange, give every key it draws on,
   separated by spaces: [key key]. Never state anything from an exchange
   whose key isn't on the line. Only EXCHANGE header keys are keys; other hex
   strings in the text are not.
2. Never add anything the exchange doesn't say. Omitting is fine; inventing,
   strengthening or merging two people's positions is not. A proposal stays a
   proposal; a plan stays a plan.
3. Keep negations, qualifiers ("about", "only", "if", "not yet", "alleged"),
   numbers, names and file paths exactly.
4. Leave out pleasantries, repetition and tool mechanics, and anything that
   later exchanges in this stretch made obsolete, unless the change itself
   matters (then say what changed).
5. Keep the order of the conversation. A blank line between topics is fine.
6. Be as short as keeps the meaning {P["name"]} would need to carry on the work{RELATIONSHIP}

After the last claim, add exactly one more line:
shelf<TAB>at most 12 words naming the main topics of this stretch
Output only the lines."""

REPAIR = f"""One line of {P["name"]}'s compressed memory failed an audit against the verbatim
exchange(s) it points to. Rewrite it so that everything it says is supported:
take out or correct what the audit names. Don't strengthen anything: a proposal
stays a proposal, a plan stays a plan. {_who_repair()} Keep the same TYPE and the same form:
TYPE<TAB>statement<TAB>[key ...]
If no supported version is worth keeping, answer exactly: DROP"""

AUDIT = f"""You are auditing one line of an AI's compressed memory against the verbatim
conversation it came from (one or more exchanges, in order). Omission is
expected and fine: judge only whether what the line says is supported.

{_who_audit()}

The line has a TYPE: said (who said or proposed what), decided (something
agreed or settled), open (left unfinished by the end of this exchange).

Answer:
  supported    the exchange says this, possibly in other words, with the right
               speaker
  partly       close, but the line adds, drops or strengthens something (a
               negation, qualifier, number, condition), or overstates a
               proposal as a decision
  unsupported  the exchange doesn't say this, says the opposite, or gives it to
               the wrong person
  unclear      you can't tell from these exchanges alone

JSON only: {{"verdict": "...", "reason": "short, only if not supported"}}"""


QUOTED = re.compile(r'["“](.+)["”]')


def _loose(q: str) -> str:
    """A pattern for q that tolerates only typography: runs of whitespace, and
    straight versus curly quote marks and apostrophes."""
    out = []
    for ch in q:
        if ch.isspace():
            if not out or out[-1] != r"\s+":
                out.append(r"\s+")
        elif ch in '"“”':
            out.append('["“”]')
        elif ch in "'‘’":
            out.append("['‘’]")
        else:
            out.append(re.escape(ch))
    return "".join(out)


def exact_quotes(lines: list[str], records: dict[str, str]) -> list[str]:
    """Every quote line carries the record's own characters.
    A quote that matches its exchange only up to typography is rewritten with
    the exact source text; the strict check in validate() then applies."""
    out = []
    for l in lines:
        m = LINE.match(l)
        q = QUOTED.search(m.group(2)) if m and m.group(1) == "quote" else None
        if q:
            for k in keys_of(m.group(3)):
                hit = re.search(_loose(q.group(1)), records.get(k, ""))
                if hit and "\n" not in hit.group(0):
                    stmt = m.group(2)[:q.start(1)] + hit.group(0) + m.group(2)[q.end(1):]
                    l = f"quote\t{stmt}\t[{m.group(3)}]"
                    break
        out.append(l)
    return out


def validate(lines: list[str], records: dict[str, str]) -> tuple[bool, list[str]]:
    """Everything code can check. Any failure rejects the whole block."""
    problems = []
    for i, l in enumerate(lines, 1):
        if not l.strip():
            continue
        m = LINE.match(l)
        if not m:
            problems.append(f"line {i}: not in the form TYPE statement [key]: {l[:80]}")
            continue
        kind, stmt, field = m.groups()
        keys = keys_of(field)
        if missing := [k for k in keys if k not in records]:
            problems.append(f"line {i}: key(s) {' '.join(missing)} not an exchange in this chunk")
            continue
        if kind == "quote":                      # character for character, no normalising
            q = QUOTED.search(stmt)
            if not q or not any(q.group(1) in records[k] for k in keys):
                problems.append(f"line {i}: quote is not exact text of {field}: {stmt[:80]}")
    if not any(l.strip() for l in lines):
        problems.append("empty block")
    return not problems, problems


def compose(records: dict[str, str]) -> tuple[list[str], str]:
    source = "\n".join(f"=== EXCHANGE {k} ===\n{v}" for k, v in records.items())
    lines = [l.rstrip() for l in models.call("writer", BRIEF, source).text.strip().splitlines()]
    shelf = next((l.partition("\t")[2].strip() or l[5:].strip() for l in lines if l.startswith("shelf")), "")
    return [l for l in lines if not l.startswith("shelf")], shelf




def _audit(prompt: str) -> dict:
    """One line's verdict from the auditor model."""
    text = models.call("auditor", AUDIT, prompt).text
    m = re.search(r"\{.*\}", text, re.S)          # take the object
    if not m:
        raise RuntimeError(f"auditor gave no JSON: {text[:200]!r}")
    return json.loads(m.group(0))


def audit_lines(lines: list[str], records: dict[str, str]) -> list[dict]:
    """Two tries per line. A failure is recorded as ERROR."""
    def one(l):
        kind, stmt, field = LINE.match(l).groups()
        if kind == "quote":
            return {"line": l, "verdict": "exact (checked in code)"}
        source = "\n\n".join(f"EXCHANGE {k}:\n{records[k]}" for k in keys_of(field))
        prompt = f"LINE ({kind}): {stmt}\n\n{source}"
        err = ""
        for attempt in range(2):
            try:
                return {"line": l, "auditor": models.spec("auditor")["model"], **_audit(prompt)}
            except Exception as e:            # recorded, never skipped
                err = repr(e)
                if getattr(e, "config", False):     # a wrong setting: retrying cannot help
                    break
                time.sleep(5 * (attempt + 1))
        return {"line": l, "verdict": "ERROR", "reason": err[:500]}

    with ThreadPoolExecutor(4) as pool:
        return list(pool.map(one, [l for l in lines if LINE.match(l)]))


def _ok(verdict) -> bool:
    return str(verdict).startswith(("supported", "exact"))


def gate(lines: list[str], records: dict[str, str]) -> tuple[list[str], dict]:
    """A line the auditor doesn't find supported gets one repair and a second audit, or is dropped."""
    first = audit_lines(lines, records)
    bad = {r["line"]: r for r in first if not _ok(r["verdict"])}
    fixes = {}
    for l, r in bad.items():
        kind, stmt, field = LINE.match(l).groups()
        source = "\n\n".join(f"EXCHANGE {k}:\n{records[k]}" for k in keys_of(field))
        fixes[l] = models.call("writer", REPAIR,
                               f"LINE: {l}\nAUDIT: {r['verdict']}: {r.get('reason', '')}\n\n{source}").text.strip()
    fixes = {l: exact_quotes([f], records)[0] for l, f in fixes.items()}
    candidates = [f for f in fixes.values() if f != "DROP" and LINE.match(f) and validate([f], records)[0]]
    second = {r["line"]: r for r in audit_lines(candidates, records)} if candidates else {}
    out, fate = [], []
    for l in lines:
        if l not in bad:
            out.append(l)
            continue
        f = fixes[l]
        passed = f in second and _ok(second[f]["verdict"])
        fate.append({"line": l, "audit": bad[l], "repair": f, "result": "repaired" if passed else "dropped"})
        if passed:
            out.append(f)
    counts = {}
    for r in first:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    return out, {"first_audit": counts, "repaired": sum(x["result"] == "repaired" for x in fate),
                 "dropped": sum(x["result"] == "dropped" for x in fate), "lines": fate}


def speakers(text: str) -> set[str]:
    who = set()
    for part in text.split("#### ")[1:]:
        head, _, body = part.partition("\n")
        if head.startswith(P["name"]):
            who.add(P["name"])
        elif head.startswith("user"):
            peer = next((x["name"] for x in P["peers"] if body.lstrip().startswith(x["envelope"])), None)
            who.add(peer or P["operator"])
    return who


def make_block(keys: list[str]) -> dict:
    """Have the writer model write a block, check its form (one retry), and have the auditor
    check every line. Returns the block, or {"rejected": why}."""
    from tilth import config as tc
    if not tc.ripen_enabled():               # no caller gets past this
        return {"rejected": "ripen off ([ripen] enabled = false): no writer call"}
    records, rs = records_for(keys)
    attempts = []
    for _ in range(2):
        claims, shelf = compose(records)
        claims = exact_quotes(claims, records)
        ok, problems = validate(claims, records)
        attempts.append(problems)
        if ok:
            break
    else:
        return {"rejected": "validation failed twice", "attempts": attempts}
    claims, gated = gate(claims, records)
    errors = gated["first_audit"].get("ERROR", 0)
    if errors * 2 > sum(gated["first_audit"].values()):
        # An error is not a verdict. Without an auditor, no block is made.
        return {"rejected": f"auditor unavailable ({errors} errors)", "gate": gated, "no_answer": True}
    if not any(LINE.match(l) for l in claims):
        return {"rejected": "the gate left no supported line", "gate": gated}
    starts = [r["start"] for r in rs if r.get("start")]
    span = f"{starts[0][:16]} to {starts[-1][:16]}" if starts else "undated"
    who = ", ".join(sorted({w for v in records.values() for w in speakers(v)}))
    mid = "m-" + loam.hashlib.sha256("".join(keys).encode()).hexdigest()[:6]
    block = "\n".join([f"{loam.FENCE} · {mid} · {span} · {len(rs)} exchanges · {who}⟧", *claims,
                       f"⟦/loam memory · to read an exchange: tilth loam recall <key>⟧"])
    return {"id": mid, "keys": keys, "span": span, "block": block, "shelf": shelf or "(no topics given)",
            "source_toks": loam.toks("".join(records.values())), "block_toks": loam.toks(block),
            "gate": gated, "attempts": attempts}


def register(b: dict, thread: str) -> None:
    """Add a block to the cache, which only grows."""
    loam.MEMORY.mkdir(parents=True, exist_ok=True)
    os.chmod(loam.MEMORY, 0o700)
    loam._append(loam.BLOCKS, json.dumps({**b, "thread": thread, "t": loam.now()}, ensure_ascii=False) + "\n")


def main(argv: list[str]) -> None:
    if len(argv) == 2 and argv[0] == "recall":
        print(recall(argv[1]))
    elif len(argv) >= 2 and argv[0] == "search":
        print(search(" ".join(argv[1:])))
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
