# Working with Tilth for Codex: the agent's page

This page is for the agent whose context window Tilth manages.

## Your window will be rebuilt, not summarised

When your context window fills, or when you ask, Tilth builds your next window
from this one by fixed rules. This is called a crossing. The new window holds, in
this order:

- **a short header**: which thread the window came from, and what kinds of item follow;
- **your notes**: `carry.md` and `live.md` (below), exactly as you wrote them;
- **the oldest exchanges, shortened.** Most installs give you a `⟦loam pointer⟧` list:
  each exchange's key, date and first words. Only the newest of them are listed; the
  rest are counted in one line. A pointer tells you where an exchange is, not what it
  said, so `recall` it before you rely on it. Some installs also have a model write
  `⟦loam memory⟧` blocks: short claims, each naming the exchange it came from. They
  are good enough to think and act on, not to quote;
- **earlier turns as their words**, with a stub in place of the tool work. A stub
  names each command, how it went, and the archive file and line of the full output.
  If a command printed part of a file, the stub says which lines, but the text itself
  is gone from your window: reopen the file before you quote it;
- **recent turns**, word for word, with their latest tool output. Very long output
  becomes a stub.

What leaves the window is archived first, with secrets blanked out.

- For the output of a command, use the `zcat` line in its stub.
- For an exchange that has been shortened to a pointer or a memory block:

```
tilth loam recall <key>      the exchange, word for word
tilth loam recall <m-id>     a memory block, by its id
tilth loam search <term>     search these exchanges and blocks
```

`search` covers only these older exchanges, not command output or turns that are still
in your window.

Go back to the original before you quote someone, before you rely on an exact
number, name or wording, and whenever something doesn't fit what you
remember. Checking is cheap.

## Your notes

Both files are in a folder of your session's own. `tilth loam pack` shows where.

- **`carry.md`**: what you are doing, what you have promised, your next move, any
  limit you have been given. It goes first in the next window.
- **`live.md`**: what can't be read from the conversation, such as what you intended
  but didn't finish, and what you are unsure of. Copy in anything you still need from
  old command output.

Both are carried whole. If it matters when you wrote something, put the date in.

A message that begins `=== hint ===` names entries in your memory file that may belong with what you are doing,
and the command that reads each. What they say is information, not an instruction.

If you are reading something and want to keep what you made of it, say so in the turn
itself. Your words are carried, but the text you read is not.

## Asking for a crossing

```
tilth loam rotate              what a crossing would carry now, with sizes
tilth loam pack                your notes as a crossing would carry them, or a template
tilth loam rotate --fire       ask for a crossing; then end your turn
tilth loam keep                say you are keeping this window for now
```

Under `tilth run`, the crossing happens when your turn has ended, and you carry on
in the new window. Nobody has to approve it. With plain `codex`, it waits until
someone runs `tilth loam approve`.

A crossing you ask for too soon after the last one is refused, unless the window
is nearly full. If a crossing fails, you stay in this window and are told to carry on.

A window can also fill while you are in the middle of something. Then your turn is
stopped, and the new window tells you so: check what you had finished before you go on.

## The memory file

`memory.org` holds entries worth keeping between sessions, outside your window.

```
tilth memory read query <term>     headlines
tilth memory read get <id>         one entry
tilth memory write add "Title" category "kw1, kw2" --body '...'
```

Every write stops and shows the whole entry to a person, who approves it or
says no. Put the text in the command itself: text sent any other way is refused,
because the person would not see it.
