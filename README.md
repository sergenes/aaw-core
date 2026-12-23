# Agents At Work Core

[![PyPI](https://img.shields.io/pypi/v/aaw-core.svg?label=PyPI)](https://pypi.org/project/aaw-core/)
[![tests](https://github.com/sergenes/aaw-core/actions/workflows/ci.yml/badge.svg)](https://github.com/sergenes/aaw-core/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![Platform](https://img.shields.io/badge/platform-macOS%20%7C%20Linux-lightgrey.svg)](https://github.com/sergenes/aaw-core#install)
[![Agents](https://img.shields.io/badge/agents-Claude%20Code%20%7C%20Codex%20%7C%20Gemini%20%7C%20Grok%20%7C%20Cursor%20%7C%20scoot%20%7C%20Copilot%20%7C%20Antigravity-orange.svg)](https://github.com/sergenes/aaw-core#supported-agents)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://github.com/sergenes/aaw-core/blob/main/LICENSE)

What changed in each version: [GitHub Releases](https://github.com/sergenes/aaw-core/releases).

**The open-source engine behind [Agents At Work](https://agentsatwork.app).**
Run Claude Code, Codex, Gemini CLI, Grok, Cursor, scoot, GitHub Copilot CLI and Antigravity CLI on your own Mac or Linux box, and follow them from your phone: approve tool calls, answer questions, and send and schedule prompts, end-to-end encrypted.

> **Status: beta.**
> This is the engine behind the shipping Agents At Work apps: the Mac app bundles it, and the hosted relay runs it.
> The wire protocol with the phone apps is stable ([the contract](https://github.com/sergenes/aaw-core/blob/main/docs/protocol.contract.md)); the CLI flags and config keys can still change between 0.x releases.

## What is open and what is not

`aaw-core` is everything that runs on *your* computer: the daemon that watches your agents in `tmux`, the hooks that report what they do, and the `aaw` command line.
It also contains the relay server that connects your computer to your phone.
All of it is MIT licensed.

The phone apps (iPhone, iPad, Android) and the Mac menu-bar app are not in this repository.
The Mac app is a free download that runs this same engine.
The phone apps are free for one computer on our hosted relay; the Personal and Pro plans raise that to 3 and 15 computers.
Computers on a relay you host yourself never count toward a plan.

## How it works

```
your computer                                          your phone
  agent in tmux  <->  aaw daemon  <->  local store        store app
                          |                                  ^
                          | one outbound WebSocket           |
                          v                                  |
                     the relay (tiny; ciphertext + routing only) -> push (FCM/APNs)
```

- Your **local store** on the computer is the source of truth for the conversation history.
- The daemon keeps **one outbound WebSocket** to a relay, so it works behind any home router or cellular NAT with **no ports, no tunnel, no VPN, no Firebase project**.
- The relay buffers what is in flight while the phone is asleep and triggers a wake-up push. It only ever sees **ciphertext and routing metadata**: prompts, answers, and content are AES-256-GCM encrypted with a key that only your computer and your phone hold, exchanged once by QR.
- We host a relay for free users; self-hosters run the same server with `docker compose`.

## Docs

- [Architecture](https://github.com/sergenes/aaw-core/blob/main/docs/architecture.md): the daemon, the hooks, the store, and the relay, and how a message travels.
- [The protocol contract](https://github.com/sergenes/aaw-core/blob/main/docs/protocol.contract.md): encryption, events, commands, relay frames, push, and the limits the relay enforces.
- [Hosting the relay yourself](https://github.com/sergenes/aaw-core/blob/main/relay/README.md): docker compose, TLS, and backups.
- [Contributing](https://github.com/sergenes/aaw-core/blob/main/CONTRIBUTING.md): DCO sign-off, the PR flow, and how releases are cut.

## Install

On Linux, one command installs or updates everything: its own virtualenv, the `aaw` command, the shell integration, the link with your phone (a QR code), and the always-on service.
It also removes the earlier Agents At Work Linux host if it finds one.

```bash
curl -fsSL https://agentsatwork.app/install-linux.sh | bash    # the same script as scripts/install.sh
```

Or by hand, on Linux or macOS (on a Mac, the free Agents At Work app does all of this for you):

```bash
pipx install aaw-core                      # Python 3.11+, and tmux
aaw link                                   # asks which relay (ours, or your own), prints a QR code to scan
aaw service install                        # the always-on part: runs in the background and starts at every login
aaw shell-integration on                   # typing claude, codex, ... in a folder starts a bridged session
```

Then start an agent the way you always do (`cd ~/my-project && claude`), or start one from the phone.

Coming from the earlier Agents At Work Linux tool by hand: its `aaw uninstall` leaves its `~/.local/bin/aaw` launcher behind, and pipx will not replace a file it does not own, so `aaw` keeps running the old launcher ("run_python.sh: No such file or directory").
Remove it first with `rm ~/.local/bin/aaw`, then `pipx install --force aaw-core`.
The one-line installer handles this for you.

## Everyday commands

```bash
aaw status                          # the computer, the relay, and every session
aaw start ~/my-project              # start a session (--agent codex, gemini, grok, cursor, scoot, copilot, antigravity)
aaw stop my-project                 # stop one session
aaw remove my-project               # forget an ended session, here and on the phones
aaw feed my-project                 # the conversation, paged; -f follows it live
aaw send my-project "run the tests" # send a prompt
aaw schedule my-project --at 2am "continue with the refactor"   # a prompt for later
aaw mobile-mode on                  # permission prompts go to the phone
aaw quit                            # stop everything; the next login (or aaw service start) brings it back
aaw uninstall                       # remove the service, the hooks, the shell line, and ~/.aaw
```

`aaw --help` lists every command, and `aaw <command> --help` its options.

## Agents that know about each other

Sessions on one computer can share notes and send each other a message, with your approval each time.
It is off until you turn it on with `aaw peers on`.

- `aaw know` lists the shared notes, small files in `~/.aaw/knowledge` that every session can read. You can edit them by hand.
- An agent proposes a note with `aaw know add`. You get a card with the whole note: Save or Don't save. A text that looks like a credential is refused.
- `aaw peers` lists the running sessions. An agent proposes a message with `aaw tell <session> "<text>"`. You get one card with the sender, the receiver and the whole text: Send or Don't send.
- An approved message arrives as a prompt that starts with `[from Claude in my-project, approved by the user]`. The answer returns to the sender on its own, as a prompt that starts with `[answer from ...]`. One card covers one message and its one answer.
- `aaw peers --cards off` lets a message go out with no card (`--cards on` brings the card back). You then see a line in the sender's conversation, and the message's mark is the short one, `[from Claude in my-project]`, with no "approved by the user". While the receiving session answers it, each of its commands, file changes and fetches asks you on a card, also with auto-approve on or with mobile mode off. After three such messages from one session the card returns until you give that session a prompt yourself. A receiver that cannot be held to asking (Copilot, Cursor, a session with no terminal) always keeps the card.
- Commands that only read get no such extra card: `ls`, `cat`, `grep`, `git status` and the like, alone or joined with `|` and `&&`. A line with anything else on it (a redirection, a variable, a program that is not on the list) is asked about as before. The list is yours: `aaw peers --quiet "ls, cat, git status"` sets it, `--quiet default` brings the built-in list back, and `--quiet none` asks before every command.
- `aaw peers log` prints what the sessions said to each other: every message, sent after a card, sent with none or not sent, and every answer, whole. It is one file on this computer, `~/.aaw/peer/conversations.jsonl`, and `aaw peers log --clear` empties it. The switches (`on`, `off`, `--cards`, `--clear`) are yours: inside a session they are refused.
- Several sessions can write to one session before it answers: each message is a prompt of its own, and each sender gets the answer of that prompt's turn. Two agents on one folder are two sessions (`my-app` and `my-app-codex`); `aaw peers` says which share a folder, and a message to one of them names the other, since the answer comes from one agent and the files hold the work of both.
- Answer a card on the phone, or on the computer with `aaw answer <session> <option>`.
- Turn a session's auto-approve on or off on the computer with `aaw auto-approve <session> on|off`.
- `aaw send --desktop <session> <text>` sends a prompt typed at the computer: unlike a plain `aaw send`, it does not turn mobile mode on.
- `aaw send` and `aaw schedule` say "Sent" or "Scheduled" only once the relay holds the prompt. If the relay refuses it or does not answer, they end with status 1 and say why.
- In an app session (Claude Code with no terminal), `/model` asks which model on a card, and `/model <name>` changes to it.

Every agent learns the commands by itself. Claude Code, Codex, scoot and Copilot are told by a hook when a session starts.
Gemini, Antigravity, Grok and Cursor have no hook that can, so `aaw peers on` writes the same words where each reads its global instructions, and `aaw peers off` removes them: a file of its own in `~/.grok/rules` and `~/.cursor/rules`, and a marked block in `~/.gemini/GEMINI.md`, which Gemini CLI and Antigravity CLI both read (the rest of that file is yours and is not touched).
The card is not a security wall: an agent with a shell could type into another session's terminal. It is the agreed road for agents that follow instructions, and your view of what crosses between sessions.

## One connection per computer (experimental)

Every session's daemon holds its own connection to the relay, and every hook run opens one more, sends what it has and closes it.
`aaw hub on` gives the computer one connection: the supervisor's.
Sessions and hooks write what they send to a folder on this computer (`~/.aaw/hub`), the supervisor sends it, and it hands them what the relay sends back.
A hook is then done in the time it takes to write a file, also on a computer that is dozing or has a slow network.
`aaw hub` says whether it is on and how much went through it, `aaw hub off` goes back.
It is off by default.
When the supervisor is not running, or stops, a session opens its own connection as before, so nothing is lost by turning it on.

## When the terminal window is gone

A session runs inside tmux, not inside the terminal window that shows it.
If the window freezes, is closed, or its SSH connection drops, the agent keeps working and the phone keeps following it.

To look at the session again, from any terminal:

```bash
aaw status                          # the names of the running sessions
tmux attach -t =aaw-my-project      # join one (the session's name with aaw- in front)
```

With the shell integration, typing the agent's name (`claude`, `codex`, ...) in the project folder does the same: it joins the session that already runs there instead of starting a second one.
A window that stopped responding can simply be closed; that does not stop the session.
`aaw stop my-project` is what stops one.

## Running on a laptop

A sleeping computer cannot run agents or reach the phone.
While a session runs, the engine holds the computer awake (`caffeinate -d -i -m -s` on macOS, `systemd-inhibit` on Linux).
On a MacBook connected to power that covers a closed lid too: the screen goes dark and the Mac stays awake underneath, so agents keep working and the phone keeps getting updates, with no external display attached.
On battery the lid wins: a MacBook on battery always sleeps when the lid closes, and most Linux laptops suspend on lid close whatever inhibitors are held.
While it sleeps, the phone shows the computer as offline, and a message sent during one of its short background wakes may not reach the agent: the phone says so, and you can send it again once the computer is awake.

To keep agents working while you are away from the laptop:

- Leave the lid open. Turn the brightness down if you like: the computer keeps running.
- On a MacBook, connect power and close the lid. No external display is needed (checked on Apple silicon; on an Intel Mac, try it once before you rely on it).
- On a Mac that must run with the lid closed on battery, `sudo pmset -a disablesleep 1` turns sleep off completely, and `sudo pmset -a disablesleep 0` turns it back on. Remember to turn it back on: a Mac that cannot sleep drains its battery and gets hot in a bag.
- On a Linux laptop, set `HandleLidSwitch=ignore` and `HandleLidSwitchExternalPower=ignore` in `/etc/systemd/logind.conf` and reboot. Some desktops (GNOME, KDE) have their own lid setting that also has to allow it.

## Hosting the relay yourself

The relay is a small server in this repository (`aaw_core/relay/`): run it with `docker compose` from `relay/`, or with `pip install "aaw-core[relay]"` and `python -m aaw_core.relay`, behind a TLS proxy.
Point your computer at it with `aaw link --relay wss://your.host/v1/ws`.
It sees only ciphertext and routing metadata, the same as ours, and it enforces per-client limits (frame size and rate, storage and push budgets; see the protocol contract).
One difference: waking the phone with a push notification needs the app's own push credentials, so on your own relay the phone gets updates while the app is open, not in the background.
`relay/README.md` has the details.

## Desktop notifications

The phone is the primary channel, and the computer itself also gets a banner when a turn finishes, an error happens, or the agent waits for input: `osascript` on macOS, `notify-send` on a Linux desktop (GNOME, KDE, and the rest). A server or a box without a desktop simply has no `notify-send` and shows nothing. On macOS, while any Focus is on (Do Not Disturb included), banners from scripts go to Notification Center silently unless Agents At Work is allowed under System Settings > Focus > Allowed Apps; `aaw status` reminds you. Two keys in `~/.aaw/config.json`: `local_notifications` (default `true`; a GUI that shows its own banners turns it off) and `waiting_alert_seconds` (default `0`, off; the seconds a question may sit unanswered before a "waiting for your answer" banner, for when the push is muted while you are at the desk).

## Supported agents

Claude Code, Codex CLI, Gemini CLI, Grok CLI, Cursor, [Scoot](https://github.com/sergenes/scootcli) (local models with Ollama, plus cloud models), GitHub Copilot CLI, and Google's Antigravity CLI (`agy`). Not affiliated with Anthropic, OpenAI, Google, xAI, Anysphere, or Ollama.

`aaw status` says when PyPI has a newer aaw-core, and a newer scoot (scoot ships often), and prints the command that updates each the way it was installed.
It asks PyPI at most once a day and sends nothing but the package name; set `AAW_NO_UPDATE_CHECK=1` to switch the check off.
The engine inside the Mac app is never offered an update here: the app replaces it when the app itself is updated.

A scoot session on an `ollama/...` model needs Ollama running, so `aaw start` starts Ollama when it is installed and stopped, and says so when it is not installed or the model is not pulled.
`aaw start-ollama` does the same on its own.

## Contributing

See [CONTRIBUTING.md](https://github.com/sergenes/aaw-core/blob/main/CONTRIBUTING.md). Contributions use the DCO (`git commit -s`). Security reports: see [SECURITY.md](https://github.com/sergenes/aaw-core/blob/main/SECURITY.md).

## License

MIT. See [LICENSE](https://github.com/sergenes/aaw-core/blob/main/LICENSE).
