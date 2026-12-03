# Tilth

**Long Codex sessions that keep going when the context window fills, and keep what happened.**

> **Experimental.** An outside review of 0.1.0 found problems that are not fixed yet. Until
> they are, don't leave Tilth running unattended, and don't use it where the agent reads text
> you don't trust.
>
> - **Notes are shared between projects.** The agent's notes are kept in one place for the
>   whole machine, so notes from one project can be carried into another. Use Tilth for one
>   project at a time, and delete `carry.md` and `live.md` in `~/.tilth/state` before you
>   start on the next.
> - **Carried text gets too much authority.** The agent's notes and the first words of old
>   messages reach the new window as developer messages. Text the agent copied from somewhere
>   else can be taken for instructions.
> - **The check of a new window is not locked down.** It does not force a read-only sandbox
>   or repeat the session's own safety settings.
> - **Requests for a crossing are trusted too much.** They sit in a folder the agent can write
>   to, and Tilth acts on them outside the agent's sandbox.

A coding agent can only see so much text at once: its context window. One that
works for hours fills it many times. Codex then summarises the conversation and
starts again from the summary. You can't read that summary before it replaces
everything, and you can't check it against what happened.

Tilth moves the work to a new window instead, and builds that window from the old
one by fixed rules. It calls this move a **crossing**. What the agent gets in the
new window, from the top:

- its own notes, unchanged;
- recent turns as they were, with long output cut;
- earlier turns as what was said, plus one line per command;
- in long sessions, the oldest exchanges as a date and their first words, or only
  a count.

The old session is archived on your disk, and the agent can look things up in it.

For example, an earlier turn in which the agent ran a test:

```
before   You:    Why does the login test fail?
         Agent:  ran pytest tests/test_login.py, and read all of its output
         Agent:  The clock is mocked twice. I removed one of the mocks.

after    You:    Why does the login test fail?
         Tilth:  pytest tests/test_login.py → exit 1 · 11 KB · original: <archive file> line 812–813
         Agent:  The clock is mocked twice. I removed one of the mocks.
```

You use it by starting Codex like this:

```
tilth run
```

When the window is full, Tilth crosses to a new one, reopens Codex there, and the
agent carries on. Nobody has to approve anything or be at the keyboard. In a test
on Ubuntu 24.04 the switch took seven seconds.

## Install

You need Linux (or WSL 2) and [Codex](https://github.com/openai/codex), signed in.
`/usr/bin/python3` must be Python 3.11 or newer, because Tilth's sandbox uses that
one. On Ubuntu 24.04:

```sh
sudo apt install -y pipx git bubblewrap emacs-nox
pipx ensurepath && export PATH="$HOME/.local/bin:$PATH"
pipx install git+https://github.com/magnusribsskog/tilth

# Ubuntu 24.04 blocks the sandbox Tilth builds new windows in. This allows it, for bwrap only:
sudo tee /etc/apparmor.d/bwrap >/dev/null <<'PROFILE'
abi <abi/4.0>,
include <tunables/global>
profile bwrap /usr/bin/bwrap flags=(unconfined) {
  userns,
}
PROFILE
sudo apparmor_parser -r /etc/apparmor.d/bwrap

tilth init            # shows what it would change in ~/.codex, and changes nothing
tilth init --apply    # does it, and keeps backups
tilth doctor          # says what works and what is missing
```

You can also give Codex this page and ask it to install Tilth. A small model is
enough: GPT-6 Luna did it on a clean Ubuntu 24.04 machine in a couple of minutes.

Then run `tilth run` in your project. The first time, Codex asks whether you
trust Tilth's hooks. Say yes, or Tilth can't do anything.

`tilth run` passes its arguments to Codex, so `tilth run -m gpt-6-luna` works.

## Uninstall

```sh
tilth uninstall --apply      # takes Tilth's hooks and rules out of Codex
pipx uninstall tilth
rm -f ~/.codex/tilth.toml ~/.codex/*.tilth-backup-* ~/.codex/rules/*.tilth-backup-*

# The sandbox permission, if you added it and nothing else needs it:
sudo apparmor_parser -R /etc/apparmor.d/bwrap && sudo rm /etc/apparmor.d/bwrap
```

This leaves your data in `~/.tilth`. To delete that too, archive and all:
`chmod -R u+w ~/.tilth && rm -rf ~/.tilth`.

## What happens when the window is full

1. Codex is about to compact (summarise) the window, or the agent has asked for a
   crossing. If the window filled in the middle of a turn, that turn is stopped.
2. Tilth takes a fixed copy of everything the new window is built from. It builds
   the window twice, in a sandbox without network, and the two must match.
3. The old session is archived on your disk, with the API keys and other secrets
   Tilth recognises blanked out.
4. The new window is created, read back, and compared with what was built. One
   short extra call to the session's own model checks that it opens.
5. Codex closes and reopens in the new window, and the agent carries on. If its
   turn was stopped, it is told to check first what it had finished.

If a step before the switch fails, the old window is left as it was. Codex reopens
there with a message to carry on, and compacts that window as it normally would.
Tilth also leaves a window to Codex when a crossing would free too little room, or
when another crossing opened that window less than ten minutes ago.

Tilth calls no other model unless you switch that on, and needs no API key.
[OPERATOR.md](docs/OPERATOR.md) has the details.

## What is kept on your disk

When Tilth crosses, it keeps the old session in `~/.tilth/threads`, compressed, with the
secrets it recognises blanked out. There is no time limit. Tilth also keeps working copies
of recent crossings in `~/.tilth/state/words/crossings`, with nothing blanked out: the last
two that succeeded always, older ones for at least a week, and failed ones until you
delete them.

These files stay on your machine, outside your project repositories. Tilth never sets up a
remote and never pushes. Backup is up to you.

## The memory file

Tilth also keeps a plain text file of things worth remembering between sessions,
`~/.tilth/memory/memory.org`. The agent proposes entries, and Codex shows you
each one before it is written. The file as it was before each change is kept,
compressed, in `~/.tilth/state/memory-history`.

## Limits

- **`tilth run` is new.** It has been tested on Ubuntu 24.04 with Codex 0.173.0. The
  authors have used crossings in their own work since October 2026.
- **Work in progress can be interrupted.** A full window stops the turn it fills in.
  The agent is told to check what it had finished, and it can still miss a step.
- **A crossing closes Codex** and opens it again, which clears the terminal's
  scrollback. Any command Codex still has running is stopped too: Codex's own sandbox
  ends it when Codex closes. A dev server the agent started has to be started again.
- **Codex only**, on Linux or WSL 2.
- Tilth keeps the record and says where to look. It does not make the model
  remember everything in it.

## Licence

Free for noncommercial use, and for companies of up to ten people. Bigger
companies pay per person. The source is open to read, but it is not an open
source licence: see [LICENSE](LICENSE) and [COMMERCIAL.md](COMMERCIAL.md).

## Who made it

Made by Magnus Ribsskog with two AI agents: Florence, a Claude agent who engineers
it, and Sophie, a Codex agent who reviews it and was its first user.
