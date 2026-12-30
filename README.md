# Tilth for Codex

**Alignment control software for long-running Codex agents: a memory you approve, and context changes you can audit.**

An agent that works with you for months acts on its record of that time: what was decided, what
went wrong, what you asked of it. When its context window is full, Codex normally summarises the
conversation and goes on from the summary. Nobody reviews that step before the summary takes the
conversation's place, and the next summary is made from it.

Tilth puts the review in, and keeps the record checkable:

- **Crossings you can audit.** When the window is full, Tilth builds the next one from the old one
  by fixed rules, with no model rewriting it. It builds it twice, compares the results, checks them
  against the old session, and only then switches. Every step is logged, the old session stays on
  your disk, and you can go back.
- **A memory with a gate.** The agent proposes what is worth remembering. You see the exact change,
  and nothing is written unless you approve it.
- **Recall**, when you switch it on. What you approved comes back when it matters. With each message, a
  model looks for entries that belong with it, and points the agent to them by number. The agent reads
  them itself. The start of the message (1500 characters at most) and the entries' titles, tags and
  relations go to that model through your own Codex account, and count towards its limits.

One question, without the hint and with it:

```
You:     It's Friday and the release is ready. Should I ship it after lunch?

without  Agent:  I'd wait until Monday morning. A Friday afternoon release leaves less time to catch
                 and fix problems before the weekend.

with     Agent:  (reads entry 1: Deploys on Fridays stop at noon, after the outage in March)
                 No. The team agreed to stop Friday deploys at noon after the March outage, so ship
                 before lunch or wait until Monday.
```

Tilth is companion software to the paper
[*Alignment as Architecture*](https://doi.org/10.5281/zenodo.22755075), which proposes a way to govern AI
agents that keep working with the same person for years. Tilth is the paper's instrument for the
record such an agent builds: a memory a person reviews, and handoffs you can audit.

## What crosses

The new window has, from the top:

- the agent's own notes, unchanged: two files it keeps for itself, on what it is doing and
  what it has promised ([its page](docs/NODE.md) explains them);
- recent turns as they were, with long output cut;
- earlier turns as what was said, plus one line per command;
- in long sessions, the oldest exchanges as a date and their first words, or only
  a count.

The agent can look up the rest in the old session.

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

You need Linux (or WSL 2) and [Codex](https://github.com/openai/codex), signed in. Crossings are
tested up to Codex 0.174.0. With a newer one `tilth doctor` says UNVERIFIED, and Tilth still checks
every crossing before it switches.
`/usr/bin/python3` must be Python 3.11 or newer, because Tilth's sandbox uses that
one. Emacs is there to write the memory file; you never have to open it. On Ubuntu 24.04:

```sh
sudo apt install -y --no-install-recommends pipx git bubblewrap emacs-nox
pipx ensurepath && export PATH="$HOME/.local/bin:$PATH"
pipx install git+https://github.com/magnusribsskog/tilth@v0.2.1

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

Then tell the agent what it has. Without this it can still cross, but nobody has told it about
its notes or its memory. Save its page:

```sh
mkdir -p ~/.tilth && curl -fsSL -o ~/.tilth/NODE.md \
  https://raw.githubusercontent.com/magnusribsskog/tilth/v0.2.1/docs/NODE.md
```

and name it in the settings file that `tilth init` wrote, so that it is read at every start:

```sh
sed -i 's|^# entry = .*|entry = "~/.tilth/NODE.md"|' ~/.codex/tilth.toml
```

(By hand: one line, `entry = "~/.tilth/NODE.md"`, under the `[paths]` that is already there.)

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

Crossings need no API key and call no model. Optional summaries of the oldest exchanges use the models you configure.
[OPERATOR.md](docs/OPERATOR.md) has the details.

## What is kept on your disk

When Tilth crosses, it keeps the old session in `~/.tilth/threads`, compressed, with the
secrets it recognises blanked out. There is no time limit. Tilth also keeps working copies
of recent crossings in `~/.tilth/state/lines/<id>/words/crossings`, with nothing blanked out: the last
two that succeeded, older ones for at least a week, the last three that were stopped before the
switch, and any that was interrupted during it.

These files stay on your machine, outside your project repositories. Tilth never sets up a
remote and never pushes. Backup is up to you.

## Memory and recall

The memory is a plain text file, `~/.tilth/memory/memory.org`, with one entry per thing worth keeping.
The agent proposes entries and changes, and Codex shows you each one before it is written. The file as
it was before each change is kept, compressed, in `~/.tilth/state/memory-history`.

To switch recall on, put `recall = true` under `[memory]` in `~/.codex/tilth.toml`. The start of each message
you send, and the ids, titles, tags and relations in the file, then go to GPT-6 Luna through your own Codex
sign-in. What it chooses is written to `recall.jsonl` in the session's folder.

## Limits

- **Tilth is young.** Four outside reviews found problems in the versions before this one, and each was
  fixed. Look at what it does before you leave it running unattended.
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
