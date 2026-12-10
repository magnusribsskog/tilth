# Running Tilth for Codex

For the person who installs it. [NODE.md](NODE.md) is the page for the agent.

A **crossing** is Tilth moving the work from a full context window to a new one.
`tilth loam` is the group of commands for crossings; `tilth loam help` lists them.
Loam is the name of that part of Tilth, so you will also see it in file names and in
the text Tilth puts in a window.

## What it adds to your machine

| where | what |
|---|---|
| `~/.codex/hooks.json` | seven hooks, each `… -m tilth codex-hook <event>` |
| `~/.codex/rules/default.rules` | rules that make Codex ask you before the agent writes to its memory file |
| `~/.codex/tilth.toml` | your settings |
| `~/.codex/tilth-managed.json` | a list of the hooks and rules Tilth wrote, so that it can take them out again |
| `~/.tilth/` | Tilth's state, the archive of old sessions and the memory file |

`tilth init` prints every change before it makes any, and `--apply` keeps backups.
The README says how to uninstall.

To switch Tilth off without uninstalling it, remove `~/.tilth/state/loam.on`.
Its hooks then do nothing. Create the file again to switch it on.

## `tilth run`

`tilth run` starts Codex and keeps running behind it. When the window is full, or
when the agent asks (`tilth loam rotate --fire`), it waits for the turn to end
and builds a new window. Then it closes Codex, switches, and reopens it there, in the same
folder, with the same options. Any command Codex still has running is stopped too: Codex's
own sandbox ends it when Codex closes.

Nobody approves a crossing. The agent asks for it, and Tilth checks it. If you
want a person in between, start plain `codex` instead: a crossing the agent asks for
then waits until you run `tilth loam approve` or `tilth loam decline`. There, Codex's sandbox doesn't
let the agent write its notes or its request by itself, so Codex asks you first.

With plain `codex`, a full window is compacted by Codex as usual. Tilth puts the
agent's notes and last steps in a local file and points it there afterwards.

**You can keep typing.** Tilth closes the old window only when you haven't pressed a key for 15
seconds, and if a message comes in first, it doesn't switch. Something you typed and didn't send
is not carried over: Codex doesn't save it. It normally stays on the screen, above the new window.
A message a program sends with `codex queue` goes to the window it names, so after a crossing it
has to name the new one.

**Each piece of work has its own notes.** A new `tilth run` starts with none, in a folder of its
own: `~/.tilth/state/lines/<id>`. Every window it crosses into keeps that folder. To go on with
it later, run `tilth run resume <thread>` in the folder you want it to work in.

A thread you open with `/new` or `/fork`, and a subagent, are not on that line: Codex works there,
without Tilth. A crossing closes Codex, so Tilth doesn't cross while it finds another thread of
yours open there, or a subagent still running. For another thread, close Codex yourself and resume
the one you want.

Codex's sandbox normally lets the agent write only in your project. `tilth run` also lets it write
its own notes and its requests for a crossing, and nothing else of Tilth's. If your project folder
contains `~/.tilth`, or Tilth's folder is under `/tmp`, that can't be kept, and `tilth run` says so
and stops. It also stops when Codex's sandbox gives no answer.

`tilth run` passes Codex's options on, and uses them again after a crossing. It refuses the few it
can't use again, such as `--worktree`: start it in the worktree instead.

What `tilth run` did is in `~/.tilth/state/run.log`. Every step of every crossing is in
`rotations.jsonl` in its line's folder. `tilth loam` commands you run yourself ask which session
you mean when there is more than one: add `--thread <id>`.

**Going back.** A crossing leaves the old Codex thread as it was. To return to it, run
`tilth loam unrotate`, which makes it the current thread again and prints its id, and
then `codex resume <id>`.

## When a crossing doesn't happen

The old window is left as it was, and Codex compacts it instead. The reason is in
`run.log` or, if no crossing was started, in `decisions.jsonl` in its line's folder. The usual
ones:

- it would not have freed enough room;
- a crossing opened this window less than ten minutes ago;
- you were using the window, or had another session open in the same Codex;
- the sandbox could not start (`tilth doctor` says so, and the README has the fix
  for Ubuntu 24.04);
- the new window did not match what was built, or did not open.

Tilth then closes Codex and reopens the same thread with a message to carry on. If the
agent still stays stopped, open the thread with `tilth run resume <id>` and ask it to continue.

After that, Tilth leaves the thread to Codex, so that it can't stop the same window
twice. When you start it again with `tilth run resume <id>`, Tilth may try again.

## What is sent where

- **Checking a crossing is local.** Tilth compares the persisted items with what
  it built. The next ordinary Codex turn is the first time the model sees it.
- If you set `[ripen] enabled = true`, a writer model condenses the oldest exchanges
  into short lines that say where they come from, and an auditor model checks each
  line against the original. Both use the providers
  and keys in `[models]`, and `tilth doctor` prints what each one sends and
  to whom.
- **Recall** sends the start of each message you send (1500 characters at most), and the ids, titles, tags
  and relations in the memory file, to the model in `[models.recall]`: GPT-6 Luna through your own Codex
  sign-in. It is off unless you set `[memory] recall = true`, and sends nothing while the file has no entries.
- `tilth doctor` asks npm for the latest Codex version. `--offline` skips that.

## The archive, and your secrets

When Tilth crosses, it keeps the old session in `~/.tilth/threads`, compressed, with the
secrets it recognises blanked out. There is no time limit. Tilth also keeps working copies
of recent crossings in `~/.tilth/state/lines/<id>/words/crossings`, with nothing blanked out: the last
two that succeeded, older ones for at least a week, the last three that were stopped before the
switch, and any that was interrupted during it.

Old working copies are deleted when a later crossing starts or succeeds. An index beside them
keeps the first words of your older messages as you wrote them. Codex keeps its own copy
of each session in `~/.codex/sessions`.

Before an old session is archived, Tilth blanks out the values of 16 characters or more
in `~/.env` (and any other file you list in `paths.secret_files`), and strings that look
like common API keys. It cannot recognise every secret, and leaves short ones. Treat the
archive as private.

These files stay on your machine, outside your project repositories. Tilth's folders tell
git to ignore them. If you move `paths.archive` or `paths.state` into a repository, Tilth
refuses to cross unless git ignores the whole folder and tracks nothing in it. The memory
file is yours: if you put `paths.memory_org` in a repository, git can track it. Tilth never
makes a repository, sets up a remote or pushes. Backup is up to you.

The files are not sent anywhere. What Codex sends to its model is the window it is working
in, as always.

## What to keep in mind

Whatever crosses shapes what the agent does next. Tilth places the agent's notes,
summaries, and historical excerpts in assistant messages. It preserves the original
roles of the messages it replays. `tilth loam pack` shows the notes as they will
cross. They may include text the agent read elsewhere.

Tilth checks that a crossing is complete and unchanged. It does not judge what the
agent wrote.

## Updating Codex

`tilth update` updates Codex and shows each step in your terminal. Codex has to be closed while it is
replaced, so it waits for open windows. It checks that Codex starts, that its sandbox holds, that Tilth
loads, and that Codex accepts a window Tilth has built. The same checks run before and after. If something
that worked has stopped working, it puts the old version back. Ctrl-C does that too. If the terminal itself
goes away, the next `tilth update` finishes what that one began.

One check asks gpt-6-luna for one word, on your own Codex login. It runs without your settings, hooks,
plugins, MCP servers and tools, in a test window that is deleted afterwards. If it can't be asked, because
of a login, a quota or the network, that is said, and the update stays. `--offline` leaves it out.

`tilth update --check` runs the checks and changes nothing. If Codex was not installed with npm, update it
your usual way and run that.

## Doctor

`tilth doctor` prints every check, and then a summary.

It exits 0 when everything it could check is fine, 1 when something is broken, 2 when
it was called wrongly and 3 when something is not set up yet.

Tilth reads Codex's own session files, so the Codex version matters. Crossings
have been tested on 0.169.0, 0.170.0, 0.173.0 and 0.174.0. On another version doctor says
UNVERIFIED, and Tilth works as usual: every crossing checks the result it produced.

## Settings

Everything in `~/.codex/tilth.toml` is optional. The defaults, with a comment for
each, are in `src/tilth/config.py`.

| section | what it sets |
|---|---|
| `[node]` | the agent's name and pronouns in Tilth's messages |
| `[people]` | your name there, and other agents who write to this one |
| `[memory]` | whether Codex asks you before a memory write (`gate`, on) |
| `[loam]` | `mode = "full"`, or `"lite"`: only the conversation crosses, no tool work |
| `[ripen]` | summaries of the oldest exchanges, written by a model (`enabled`, off) |
| `[cadence]` | how soon the agent may ask for another crossing |
| `[models]` | provider, model and key for the writer and the auditor |
| `[paths]` | where things are kept, and which files hold secrets |
| `[start]` | what the agent is given at session start; `recap = true` makes it stop for your approval after a compaction |
| `[doctor]` | the notice about your Codex version at session start |
| `[install]` | the command the hooks run |
| `[house]` | for installs where another program carries messages to the agent |

To give the agent its manual at every start, copy [NODE.md](NODE.md) somewhere and
set `entry` under `[paths]` to it. Only the first 6,000 characters are given; `entry_cap`
under `[start]` changes that.
