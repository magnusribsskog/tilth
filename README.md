# Tilth

**Long Codex sessions that keep going when the context window fills, and keep what happened.**

> **Experimental.** An outside review of 0.1.0 found four problems: notes shared between
> projects, carried text with too much authority, an unlocked check of the new window, and
> requests that were trusted too much. Two later reviews of the code found twenty more. All of
> them are fixed. Tilth is still young, so look at what it does before you leave it running
> unattended.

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

If you are typing, it waits. If you go on working, or have another session open in the same
Codex, it doesn't cross, and Codex may summarise that window as usual.

When you close Codex, Tilth prints the line that takes you back to the session:
`tilth run resume <id>`.

## Install

You need Linux (or WSL 2) and [Codex](https://github.com/openai/codex), signed in.
`/usr/bin/python3` must be Python 3.11 or newer, because Tilth's sandbox uses that
one. On Ubuntu 24.04:

```sh
sudo apt install -y --no-install-recommends pipx git bubblewrap emacs-nox
pipx ensurepath && export PATH="$HOME/.local/bin:$PATH"
pipx install git+https://github.com/magnusribsskog/tilth@v0.2.0

# Ubuntu 24.04 blocks the sandbox Tilth builds new windows in. If it does here, and there is
# no profile for bwrap already, this allows it, for bwrap only:
if ! bwrap --unshare-all --ro-bind / / true 2>/dev/null; then
sudo dd of=/etc/apparmor.d/bwrap conv=excl status=none <<'PROFILE' &&
# made for Tilth
abi <abi/4.0>,
include <tunables/global>
profile bwrap /usr/bin/bwrap flags=(unconfined) {
  userns,
}
PROFILE
  sudo apparmor_parser -r /etc/apparmor.d/bwrap
fi

tilth init            # shows what it would change in ~/.codex, and changes nothing
tilth init --apply    # does it, and keeps backups
tilth doctor          # says what works and what is missing
```

You can also give Codex this page and ask it to install Tilth. A small model is
enough: GPT-6 Luna did it on a clean Ubuntu 24.04 machine in a couple of minutes.

Then run `tilth run` in your project. The first time, Codex asks whether you
trust Tilth's hooks. Say yes, or Tilth can't do anything.

`tilth run` passes its arguments to Codex, so `tilth run -m gpt-6-luna` works.

If you installed Codex with npm, `tilth update` updates it. It checks before and after that Tilth
works with it, and goes back if something that worked before no longer does. One of the checks asks
a model for one word, with your Codex sign-in; `tilth update --offline` leaves that out. To update
Tilth itself, run the `pipx install` line of the new version with `--force`.

## Uninstall

```sh
tilth uninstall --apply      # takes Tilth's hooks and rules out of Codex
pipx uninstall tilth
rm -f ~/.codex/tilth.toml ~/.codex/*.tilth-backup-* ~/.codex/rules/*.tilth-backup-*

# The sandbox permission, if it was made for Tilth and nothing else needs it now:
[ ! -L /etc/apparmor.d/bwrap ] && grep -qx "# made for Tilth" /etc/apparmor.d/bwrap 2>/dev/null &&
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
4. Tilth creates the new window and compares its saved items, including their
   message roles, with the package it built. This check runs without a model turn.
5. Codex closes and reopens in the new window, and the agent carries on. If its
   turn was stopped, it is told to check first what it had finished.

If a step before the switch fails, the old window is left as it was. Codex reopens
there with a message to carry on, and compacts that window as it normally would.
Tilth also leaves a window to Codex when a crossing would free too little room, or
when another crossing opened that window less than ten minutes ago.

Standard crossings need no Tilth API key. Optional summaries use the models you configure.
[OPERATOR.md](docs/OPERATOR.md) has the details.

## What is kept on your disk

When Tilth crosses, it keeps the old session in `~/.tilth/threads`, compressed, with the
secrets it recognises blanked out. There is no time limit. Tilth also keeps working copies
of recent crossings in `~/.tilth/state/lines/<id>/words/crossings`, with nothing blanked out: the last
two that succeeded, older ones for at least a week, the last three that were stopped before the
switch, and any that was interrupted during it.

These files stay on your machine, outside your project repositories. Tilth never sets up a
remote and never pushes. Backup is up to you.

## The memory file

Tilth also keeps a plain text file of things worth remembering between sessions,
`~/.tilth/memory/memory.org`. The agent proposes entries, and Codex shows you
each one before it is written. The file as it was before each change is kept,
compressed, in `~/.tilth/state/memory-history`.

## Limits

- **`tilth run` is new.** It has been tested on Ubuntu 24.04 with Codex 0.174.0. The
  authors have used crossings in their own work since October 2026.
- **Work in progress can be interrupted.** A full window stops the turn it fills in.
  The agent is told to check what it had finished, and it can still miss a step.
- **A crossing closes Codex** and opens it again. Tilth waits until you have stopped typing,
  but a message you had typed and not sent is not carried over. Any command Codex still has
  running is stopped too: Codex's own sandbox ends it when Codex closes. A dev server the
  agent started has to be started again.
- **Separate notes are not secret notes.** Each piece of work has its own notes, and Codex
  is only given its own. Another session of yours can still read the files. Without Codex's
  sandbox (`--yolo`, or full access), nothing stops the agent from changing them either.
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
