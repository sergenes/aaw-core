# Architecture

Everything runs on your computer except the relay, which sees only ciphertext and routing metadata.

```mermaid
flowchart LR
  subgraph computer["your computer (aaw-core)"]
    direction TB
    agent["agent in tmux<br/>(claude, codex, gemini, grok, cursor, scoot, copilot, antigravity)"]
    hooks["hooks<br/>(Stop, PreToolUse, Notification, ...)"]
    daemon["daemon, one per session<br/>pane detection, commands, questions"]
    supervisor["supervisor<br/>watchdogs, heartbeat, phone requests"]
    cli["aaw command line"]
    log[("local feed<br/>~/.aaw/sessions/*.jsonl")]
    agent -- runs --> hooks
    daemon -- capture-pane / send-keys --> agent
    supervisor -- starts, restarts --> daemon
    cli -- starts, stops --> daemon
    daemon --> log
    hooks --> log
  end
  relay["relay<br/>SQLite store-and-forward<br/>ciphertext + routing only"]
  push["FCM / APNs<br/>content-free wake-up"]
  phone["phone app"]
  daemon <-- "wss (computer)" --> relay
  hooks -- "wss (short-lived)" --> relay
  supervisor <-- "wss (computer)" --> relay
  relay <-- "wss (phone)" --> phone
  relay -- when no phone socket --> push --> phone
```

## Pieces

| piece | module | runs as |
| --- | --- | --- |
| encryption | `aaw_core/encryption.py` | library |
| transport | `aaw_core/transport/` | library: the frame protocol client, one thread per connection |
| relay | `aaw_core/relay/` | `python -m aaw_core.relay` (Starlette + websockets + aiosqlite) |
| hooks | `aaw_core/hooks/` | `"<python>" -m aaw_core.hooks.<name>`, spawned by the agent |
| daemon | `aaw_core/daemon.py` | `python -m aaw_core.daemon --project-dir ... --project-id ... --agent ...` |
| host | `aaw_core/host/` | `aaw` (sessions, identity, supervisor, hooks installer, folder browser, services) |

## A prompt from the phone

```mermaid
sequenceDiagram
  participant P as phone
  participant R as relay
  participant D as daemon
  participant T as tmux pane
  participant H as hook
  P->>R: command {args_enc}
  R->>D: command (stored until consumed)
  D->>T: send-keys text, Enter
  D->>R: event message(role=user) [encrypted]
  R->>P: event (or a push if the phone sleeps)
  D->>R: command_update {consumed: true, status: done}
  T-->>H: Stop hook fires when the agent finishes
  H->>R: event message(role=assistant) [encrypted]
  R->>P: event
```

## A permission prompt

The daemon reads the pane twice a second.
When it recognizes a permission prompt (or an AskUserQuestion, a multi-select, Cursor's native prompt) it writes a `question` event, sets the project `waiting`, and polls for an `answer` command whose `question_id` matches; the answer becomes key presses in the pane.
With `auto_approve` set on the project document, a yes/no prompt is answered "yes" on the computer without a round trip.
Hooks cover the same ground for agents whose PreToolUse hook can block (Claude Code, Codex, Gemini, scoot, Antigravity): `on_pre_tool` asks the phone and returns the decision to the agent.
A tool the agent itself never auto-approves (scoot's `web_search`) is asked on every call: `auto_approve` does not cover it, the card offers "Yes" and "No" only and is sent as a `choice` so it is pushed, and no answer in five minutes means the call is not run.

## App sessions (experimental)

`aaw start <folder> --app` starts a session whose agent runs with no terminal and no tmux.
Claude Code only, for now.
The session's daemon (`aaw_core/appdaemon.py`) starts the agent as a child process on its JSON stream and writes prompts to it; nothing is typed and no screen is read.

- A tool the agent may not use without the user's word arrives as a request on that stream. The daemon turns it into the same question card a terminal session has, and returns the answer. A question the agent asks with options (AskUserQuestion) arrives the same way, with its options as data.
- The agent's hooks run as they do in a terminal and write the feed: the prompt, the answer, the model, the end of a turn. One hook stays out, the pre-tool hook, since the daemon is the one asking here.
- The session exists as a small record, `run/app.<id>.json`, where a terminal session exists as a tmux session. It holds the agent's conversation id, so a start after a stop, and a daemon restarted by the supervisor, continue the same conversation.
- `/interrupt` ends the turn in progress through the agent's own interrupt request; the session stays usable.
- A file the phone attaches is saved by the supervisor and named in the prompt by its path, as in a terminal session.
- The agent ends with its daemon; the conversation does not, and the next daemon continues it.
  So an engine update does not replace a daemon whose agent is working: the supervisor leaves a wish in the session's record, and the daemon goes when the turn is over and starts its successor itself.
  A daemon that has to end in the middle of a turn all the same (a wedged one, `aaw start`), or one that died there, costs that turn; the feed then says that the turn was cut off.

The phone needs nothing new: the feed, the cards and the commands are the same for both kinds of session.

## Identity and state

```
~/.aaw/
  host.json        computer id + relay routing token (0600)
  session.key      the AES key shared with the phone (0600)
  enabled          present while the supervisor runs; hooks and daemons are inert without it
  mobile_mode      "manual" or a timestamp: permission prompts go to the phone
  config.json      optional settings (relay_url, computer_name, browse_roots, ...)
  sessions/        the plaintext feed per session
  logs/            daemon.<id>.log, supervisor.log, hook logs
  run/             pid files
```

A session is identified by folder and agent (`aaw_core/host/session_id.py`): `proj` for the first agent on `~/proj`, `proj-codex` for a second one, `proj-<parent>` when another folder already owns the name.
The tmux session is `aaw-<id>`.
