#!/usr/bin/env python3
"""Read the memory file.

  python3 -m tilth.memory.ops get 42
  python3 -m tilth.memory.ops query "term"
  python3 -m tilth.memory.ops list [--category <cat>]
  python3 -m tilth.memory.ops snapshot
  python3 -m tilth.memory.ops search-keywords kw1 kw2 ...

The file read is paths.memory_org in this install's tilth.toml.

Writing is in memory-write.el, and Codex asks a person before it.
"""

import re
import sys
from pathlib import Path
from tilth import config as tc

MEMORY_ORG = tc.path("memory_org")                       # None: no memory file

HEADING  = re.compile(r"^\* (.*)$")
ID_RE    = re.compile(r"^\[(\d+)\]")
TITLE_RE = re.compile(r"^\[\d+\] (.*)")
PROP_RE  = re.compile(r"^[ \t]*:([^:]+):[ \t]*(.*)$")
REL_HEAD = re.compile(r"^[ \t]*Relations:[ \t]*$")
REL_ITEM = re.compile(r"^[ \t]*-[ \t]*\[(\d+)\][^(]*\(([a-zA-Z_]+)")


def _split_entries(text):
    """Yield (heading, [body lines]) per top-level (level-1) org entry."""
    heading, body = None, []
    for line in text.splitlines():
        m = HEADING.match(line)
        if m:
            if heading is not None:
                yield heading, body
            heading, body = m.group(1), []
        elif heading is not None:
            body.append(line)
    if heading is not None:
        yield heading, body


def _drawer(body):
    """Split a properties drawer off the body.

    Mirrors org-end-of-meta-data with SKIP-BLANKS: the drawer AND the blank
    lines after it are consumed, so :content starts at real text.
    Returns (props dict, remaining body lines).
    """
    props, i = {}, 0
    if i < len(body) and body[i].strip().upper() == ":PROPERTIES:":
        i += 1
        while i < len(body) and body[i].strip().upper() != ":END:":
            m = PROP_RE.match(body[i])
            if m:
                props[m.group(1).upper()] = m.group(2)
            i += 1
        i += 1
    while i < len(body) and not body[i].strip():
        i += 1
    return props, body[i:]


def _relations(body_lines):
    """(target_id, type) pairs from a Relations: block.

    The block ends at the first non-blank line that is not a list item.
    """
    rels, in_block = [], False
    for line in body_lines:
        if REL_HEAD.match(line):
            in_block = True
        elif in_block:
            m = REL_ITEM.match(line)
            if m:
                rels.append((int(m.group(1)), m.group(2)))
            elif line.strip() and not re.match(r"^[ \t]*-", line):
                in_block = False
    return rels


def entries():
    """Parse memory.org once. Returns a list of entry dicts."""
    if not MEMORY_ORG:
        sys.exit("There is no memory file: paths.memory_org is empty in tilth.toml")
    if not MEMORY_ORG.exists():
        sys.exit(f"memory.org not found at {MEMORY_ORG}")
    out = []
    for heading, body in _split_entries(MEMORY_ORG.read_text()):
        m = ID_RE.match(heading)
        if not m:
            continue
        props, rest = _drawer(body)
        tm = TITLE_RE.match(heading)
        kw = props.get("KEYWORDS", "")
        out.append({
            "id": int(m.group(1)),
            "title": (tm.group(1) if tm else heading).strip(),
            "category": props.get("CATEGORY"),
            "tags": [t.strip() for t in kw.split(",") if t.strip()],
            "content": "\n".join(rest).strip(),
            "rels": _relations(rest),
        })
    return out


def _summary(e):
    return "[%d]  %-12s  %s" % (e["id"], e["category"] or "", e["title"])


def _full(e):
    return "[%d] %s\nCategory: %s\nTags: %s\n\n%s" % (
        e["id"], e["title"], e["category"] or "", ", ".join(e["tags"]), e["content"])


def _snapshot_line(e):
    line = f"[{e['id']}] {e['title']}"
    if e["tags"]:
        line += " [" + ", ".join(e["tags"]) + "]"
    if e["rels"]:
        line += " | " + "; ".join(f"→[{i}] {t}" for i, t in e["rels"])
    return line


def _haystack(e):
    """Lowercased title+tags+body — what query and search-keywords match on.
    The id is included, so that a bare number finds its own entry."""
    return (f"[{e['id']}] {e['title']} " + " ".join(e["tags"]) + " " + e["content"]).lower()


def main(argv):
    cmd = argv[0] if argv else None
    all_entries = entries()

    if cmd == "get":
        if len(argv) < 2 or not argv[1].lstrip("-").isdigit() or int(argv[1]) == 0:
            print("usage: get <id>")
            return
        eid = int(argv[1])
        hit = next((e for e in all_entries if e["id"] == eid), None)
        print(_full(hit) if hit else f"Entry {eid} not found.")

    elif cmd == "list":
        category = argv[2] if len(argv) > 2 and argv[1] == "--category" else None
        hits = [e for e in all_entries if category is None or e["category"] == category]
        for e in hits:
            print(_summary(e))
        print(f"\n{len(hits)} entries")

    elif cmd == "query":
        if len(argv) < 2:
            print("usage: query <term>")
            return
        term = argv[1].lower()
        hits = [e for e in all_entries if term in _haystack(e)]
        for e in hits:
            print(_summary(e))
        print(f"\n{len(hits)} matches")

    elif cmd == "snapshot":
        for e in all_entries:
            print(_snapshot_line(e))

    elif cmd == "search-keywords":
        keywords = argv[1:]
        if not keywords:
            print("usage: search-keywords kw1 kw2 ...")
            return
        seen, results = set(), []
        for kw in keywords:                      # in the order of the keywords
            for e in all_entries:
                if e["id"] in seen or kw.lower() not in _haystack(e):
                    continue
                seen.add(e["id"])
                results.append(f"[{e['id']}] matched: {kw}")
                if len(results) >= 2:
                    print("\n".join(results))
                    return
        print("\n".join(results)) if results else None

    else:
        print(f"tilth.memory.ops — reads the memory file")
        print("Commands: get <id> | list [--category <cat>] | query <term> | "
              "snapshot | search-keywords kw1 kw2 ...")


if __name__ == "__main__":
    main(sys.argv[1:])
