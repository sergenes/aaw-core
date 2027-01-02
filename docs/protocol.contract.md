# The protocol contract

This is what the phone apps rely on.
The document shapes and the encryption envelope below are shared with the shipped apps and must not change without a version bump they understand.
The relay frames are ours to evolve, but the phone speaks them too, so treat them as an interface.

## 1. Encryption

Every sensitive string is AES-256-GCM, with a 32-byte key exchanged once by QR code and never sent to the relay.

```
key      : base64 of 32 random bytes                    (~/.aaw/session.key, mode 0600)
envelope : {"iv": base64(12 bytes), "ct": base64(ciphertext), "tag": base64(16 bytes)}
           serialized as compact JSON with the keys in that order
```

`aaw_core/encryption.py` is the reference: `encrypt`, `decrypt`, `is_encrypted`, `decrypt_if_encrypted` (fail-soft: a value that cannot be decrypted is returned as is).
A fixed-key vector lives in `tests/test_encryption.py`.

## 2. Events (computer to phone)

One document per feed item:

```
{"id": "<uuid>", "type": "<event type>", "ts": <epoch ms>, "payload": {...}}
```

| type | payload | encrypted fields |
| --- | --- | --- |
| `message` | `role` (`user` \| `assistant`), `content`, `agent`, and `command_id` on the echo of a prompt from the phone (the command it delivered, since 0.1.9), so the phone matches its own prompt by id. In a shared session, since 0.1.16, a guest's prompt or answer also carries `from` (the guest's share id), `from_label` (the name its owner gave it; absent when the share has none) and `from_platform`; a message without `from` is the owner's. The echo of an answer to a question, since 0.1.17, carries `question_id` (the question event it answers) and `question` (that question's text, cut at 2000 characters; absent when the computer no longer knows it and the phone did not quote it), so a feed shows the answer with its question even when the two are apart or the question event is gone; a user message without `question_id` is a prompt | `content`, `from_label`, `question` |
| `question` | `question`, `context`, `options_enc` (each option encrypted; since 0.1.9 the plaintext `options` list is not sent, every relay-era app reads `options_enc`), `kind` (`permission` \| `choice` \| `ask_user` \| `multiselect` \| ...; a pane menu the user opened, such as Claude Code's `/model`, is a `choice` titled by its own header since 0.1.10, and since 0.1.12 its options are one line each, the menu's padded columns joined with " · " ("Fable 5.1 · For your toughest challenges"), which is also the answer text echoed to the feed), `timeout_at`, `agent`, and kind-specific extras | `question`, `context`, each of `options_enc` |
| `notification` | `message`, `level` (`info` \| `success` \| `warning` \| `error`) | `message` |
| `reminder` | `reset_at` (epoch s), `reset_label`, agent details | none |
| `clipboard` | `content`, `agent`. Since 0.1.28: the text the agent put on the computer's clipboard (`pbcopy`, `wl-copy`, `xclip`, `xsel`), read by the post-tool hook right after that command and at no other time; at most 200,000 bytes, a larger text is not sent. The phone shows a card with a Copy button and never writes its own clipboard unasked. No push. A phone that does not know the type ignores it. | `content` |

`SENSITIVE_FIELDS` in `aaw_core/transport/base.py` is the authority.
Notifications at `success`, `warning`, and `error` are the ones that push; they are rate limited to 20 per minute per session, and the relay itself also caps pushes at 20 per minute per computer.
The plaintext copy of every event is appended to `<state dir>/sessions/<session id>.jsonl` on the computer; that file is what `aaw feed` renders and it never leaves the computer.

## 3. Commands (phone to computer, and the host's own queue)

```
{"id": "<hex>", "type": "command" | "answer", "ts": <epoch ms>, "consumed": false,
 "payload": {...}, "deliver_at"?: <epoch ms>, "status"?: "scheduled" | "canceled" | "done" | "failed" | "expired"}
```

- A prompt: `payload = {"command": "text", "args": "", "args_enc": <encrypted>, "source": "phone" | "cli"}`.
  `source` says who wrote it: a phone writes `phone`, the desktop apps `desktop`, and `aaw send`, a scheduled prompt and a message from another session `cli`. Only a command that is neither `desktop` nor `cli` counts as phone activity and renews mobile mode (since 0.1.44; before, `cli` did too).
  The daemon reads `args_enc` when present, else `args`. A writer with a key sends `args_enc` only (since 0.1.9; `args` stays empty), so the relay and its backups never hold the prompt.
  Slash commands (`/restart`, `/stop`, `/usage`, `/approve` ...) travel the same way.
  `/interrupt` (0.1.29) ends the turn in progress and leaves the session usable: for Claude Code only in a terminal session (Escape), and for every app session. Where it is not supported it reaches the agent as a prompt, as before.
  `/trim` (0.1.50) trims the session's conversation file: the part the agent still reads (for Claude Code, from its last compaction on) becomes a new conversation, the agent is started on it, and the whole old file is compressed into `<state dir>/archive/<session>/`. It runs when the agent is idle, with no card open and nothing in the background; asked for earlier, it waits and says so once. A terminal session is restarted as `/restart` does it; an app session's agent is started again. The old file is put away only after the agent opened the new conversation, and an agent that did not is started again on the old file. Each outcome is a notification. An app offers it only to a session whose `transcript_trim` is true: an older engine would type the text into the agent.
- An answer to a question: `type: "answer"`, `payload = {"question_id": "<event id>", "answer_enc": <encrypted>}` (`answer` in plaintext is accepted for old clients; a writer with a key sends `answer_enc` only).
  Since 0.1.17 a phone may add `question_enc`, the question's text as it showed it, encrypted like the answer: the computer quotes it in the answer's echo when it no longer holds the question itself (the daemon restarted in between). The relay stores it untouched.
- A scheduled prompt carries `deliver_at`; the daemon leaves it queued until then and reports `scheduled_count` and `next_scheduled_at` on the project document.
  `status: "canceled"` withdraws it.
  `status: "expired"` (0.1.35) is written by the supervisor when the prompt's time passed while its session was stopped, once a restart could no longer deliver it (30 minutes after `deliver_at`). The command stays unconsumed, so the phones still list it, marked as expired, until the user deletes it; the daemon neither runs nor consumes it.
- Consuming a command sets `consumed: true` and `status: done | failed` through a `command_update`; the relay stops replaying it.
- Who sent it, since 0.1.16: the relay stores and forwards a guest's command with `from` (the share id, the `id` of its row in `shares`), `from_label_enc` (the label its owner set with `share`, still encrypted; absent when there is none) and `from_platform`.
  The relay writes these and a phone cannot: whatever a phone puts in them is dropped, and the owner's commands carry none.
  A `command_update` whose `fields` rewrite `payload` moves the sender to whoever wrote it (a guest's fields are stamped, the owner's are set to `""`); a change of `deliver_at` or `status` leaves the sender alone.
  The share id is the first 16 hex characters of the SHA-256 of the guest's token, so a guest app can tell its own messages from another guest's.
- Sent from a phone, since 0.1.18: the relay stores and forwards every command a phone wrote with `via: "phone"`; a command from the computer's own tools (`aaw send`, the Mac's Session Feed) carries none.
  Like the sender fields, only the relay writes it.
  It is informational since 0.1.19 (0.1.18 used it to tell the owner's phone from the computer's keyboard).
- A guest's prompt is typed into the agent behind a short note of who wrote it, `[from guest Anna] ` (or `[from a guest] ` when the share has no label), so the agent can tell the owner from a guest. The feed shows the text as written, with the sender in `from` and `from_label`. A slash command is typed bare, and an answer to a question is not prefixed (the agent sees only the choice); both are attributed in the feed all the same.
- Since 0.1.23 one agent session can message another on the same computer (`aaw tell`, off until `aaw peers on`). Nothing new crosses the wire: the approval is an ordinary `choice` question in the sending session ("Claude in agent-bridge wants to message Scoot in scootcli", the whole message as `context`, options `Send` and `Don't send`), and only the owner's answer counts; a guest's answer puts the question again. The approved message is an ordinary command in the receiving session whose text starts with `[from Claude in agent-bridge, approved by the user] `. A message that went out with no card starts with `[from Claude in agent-bridge] ` (since 0.1.45; before, `[from Claude in agent-bridge, not reviewed by the user] `). When that turn ends, its answer is an ordinary command in the sending session whose text starts with `[answer from Scoot in scootcli] `, with no second question. The engine's own word about a proposal starts with `[aaw] `. A proposed shared note (`aaw know add`) is the same kind of question, with options `Save` and `Don't save` (`Remove` and `Keep` for a removal)
- Since 0.1.23 the computer can answer a pending question itself (`aaw answer`, the Mac app's card): it sends the same `answer` document a phone sends, as a `command` frame, and the relay hands it to the process that waits

## 4. The project document (one per session)

Merged field by field (`state` frames); the phone renders the session card from it.

| field | meaning |
| --- | --- |
| `project_id` | the session id (folder basename, or `<basename>-<agent>` for a second agent on one folder) |
| `status` | `running` \| `waiting` (a question is pending) \| `idle` (the agent finished its turn) \| `stopped` |
| `background_agents` | Claude only: opaque ids of subagents still running, written by the SubagentStart/SubagentStop hooks and cleared on session start, `/restart` and `/stop`. A phone showing an `idle` session with a non-empty list says "Waiting for N background agents to finish". |
| `transcript_mb` | since 0.1.50: the size of the agent's conversation file in whole megabytes, for every agent whose end-of-turn hook names the file, written at the end of a turn when it changed. Absent from older engines and from agents that name no file; an app that does not know the field ignores it. Not encrypted: it is a number about a file, not its content. |
| `transcript_trim` | since 0.1.50, written with `transcript_mb`: true when `/trim` can trim this agent's conversation file (Claude Code today). Absent or false: the app shows the size and offers no trim. |
| `agent` | `claude` \| `codex` \| `gemini` \| `grok` \| `cursor` \| `scoot` \| `copilot` (since 0.1.36) \| `antigravity` (since 0.1.39) |
| `model` | the model the session answers with, when known: scoot's provider/model, or Claude's and Codex's model id. Since 0.1.11 it comes from the hook input first (Codex names it on every prompt, so it shows as a turn starts and a `/model` switch shows at the next prompt; Claude names it at session start), else from the transcript after each turn. Since 0.1.27 Gemini, Grok and Cursor have one too, each from the agent's own record of the session, as their hook input names none: Gemini's from the newest answer in its transcript after each turn (the real model, also when the CLI is on Auto), Grok's from `current_model_id` in the session's `summary.json` at start, at each prompt and after each turn, Cursor's from `lastUsedModel` in the session's store, read by the daemon at the idle prompt (`Auto` when Cursor picks). Absent or `""` means unknown; it is never guessed from the agent's config |
| `project_path` | the folder, encrypted |
| `last_event_ts`, `last_event_summary` | the card's subtitle and its "last touched" order; the summary is encrypted. `last_event_ts` moves with activity only (a message, a question, a tool-call summary, a notice, a session start or stop), never with a plain status change such as a restart or an idle check |
| `pending_question_id` | the event id of the open question, or `""` |
| `auto_approve` | phone-set: yes/no permission prompts are answered "yes" by the daemon |
| `app` | `true` for an app session: the agent runs with no terminal, driven by `aaw_core.appdaemon` through its machine interface (Claude Code only, for now). Absent for a terminal session. A phone need not read it: the feed, the cards and the commands are the same. |
| `agent_variant` | 0.1.35: what the session's agent really is when `agent` says less. `"grok-build"` when a session started as `grok` or `cursor` runs Grok Build (xAI's CLI that replaces both; the command resolves to its `agent-host` program); `""` otherwise. Plaintext metadata, written as the daemon starts. The phones and the Mac app show Grok Build's own badge for it; an older phone ignores it and keeps the badge of `agent`. |
| `pending_message` | a prompt queued while a dialog was open (encrypted by the writer; the daemon wrote its own in the clear until 0.1.16) |
| `pending_command_id` | since 0.1.18, the id of the command that carried `pending_message`, so its echo names its command like any other prompt's |
| `pending_from`, `pending_from_label_enc`, `pending_from_platform` | since 0.1.16, who queued `pending_message`: the relay stamps them when a guest sets it through `state` and empties them when the owner's phone does; the daemon writes them itself when it queues a command, and clears them once the message is typed |
| `scheduled_count`, `next_scheduled_at` | the scheduled-prompt badge |

## 5. The computer document

| field | meaning |
| --- | --- |
| `computer_id`, `name` | identity, as in the QR. `name` is written by the supervisor's heartbeat only; a session daemon's heartbeat carries `last_seen` and `status`, never `name` (since 0.1.9, so ten daemons resolving the name on their own cannot make it flip) |
| `status` | `online` (supervisor) \| `running` (a daemon) \| `offline` |
| `last_seen` | epoch s |
| `platform` | `linux` \| `macos` |
| `detected_agents` | which agent CLIs are installed |
| `scoot_models` | model ids scoot can serve |
| `scoot_errors_enc` | since 0.1.18, why scoot has no models from a provider: an encrypted JSON object `{provider: message}` (Ollama not running, a rejected API key), `""` when every provider answered. `aaw status --json --agents` gives the same map in the clear as `scoot_errors` (`null` when scoot is not installed) |
| `scoot_update_enc` | since 0.1.22, a newer scoot on PyPI than the one installed: an encrypted JSON object `{"installed", "latest", "command"}` (the command updates scoot the way it was installed, and is run on the computer), `""` when scoot is current, absent, a dev build, or the check is switched off (`AAW_NO_UPDATE_CHECK=1`). `aaw status --json --agents` gives the same object in the clear as `scoot_update` |
| `engine_update_enc` | since 0.1.28, a newer aaw-core on PyPI than the engine running: an encrypted JSON object `{"installed", "latest", "command"}` (the command updates the engine the way it was installed, and is run on the computer), `""` when the engine is current, a dev build, the latest is not known, or the engine is the one inside the Mac app, which offers its own update. A phone shows it on the computer's row. |
| `daemon_version` | the aaw-core version |
| `session_pct`, `weekly_pct`, `extra_pct` | Claude usage after `/usage` |

## 6. Pairing: the QR payload

```
{"v": 1, "computer_id": "<hex>", "name": "<computer name>", "relay_url": "wss://.../v1/ws",
 "key": "<base64 session key>", "token": "<phone routing token>"}
```

Compact JSON, keys sorted.
The token is registered with the relay before the QR is shown; the key never reaches the relay.
Each `aaw link` mints a new token; earlier ones keep working.

A guest QR (session sharing, phones 2.13 with a 0.1.13 relay) is the same payload with one more field, `"scope": "<project_id>"`, shown by the owner's phone, which holds the key and the relay URL already.
The owner's phone generates the token and registers it with `share` before showing the QR.
The guest app treats the computer as a shared session: that one session, no folder browsing, no new sessions.
Since phones 2.20 the guest QR also carries `"owner_plan"`: `"free"`, `"personal"` or `"pro"`, the owner's plan when the QR was shown. The guest's phone applies that plan's attachment limit to the shared session instead of its own; a guest QR without it (an older owner phone) leaves the guest's own plan in force. The relay never sees it.

## 7. Relay frames

Documented in the module docstring of `aaw_core/relay/server.py` and summarized in `relay/README.md`.
The hello frame may carry `proto`, the client's wire protocol version (`PROTO_VERSION` in `aaw_core/transport/base.py`, currently 1), and the welcome echoes the relay's; a client that sends none counts as version 1.
Additive changes never bump it; a breaking change raises the relay's minimum, and the relay then refuses an outdated client with an actionable error instead of failing strangely.
The relay stores only the SHA-256 of device tokens (clients keep sending the raw token); a store or backup therefore contains no usable credentials.
The phone connects with `hello {role: "phone", token, platform?, push_token?}`, `subscribe`s to a session, `ack`s sequence numbers, sends `command` frames, and reads `history`, `commands`, `project`, `projects`, `computer`.
It may set `auto_approve` and `pending_message` on a project with `state` (other fields are dropped), and forget a session with `project_delete`.
It never writes events: the computer echoes a delivered prompt and a consumed answer into the feed as `message` events with `role: user`.
On unlink, or when the user removes the computer, it sends `forget_phone {req}` (answered by `forgotten`): the relay drops that token and its push token, so no push reaches the phone again.

Session sharing (relay store version 4, 0.1.13).
An unscoped phone mints a guest with `share {req, project_id, guest_token, label_enc?}` (the token is its own random value; `label_enc` is the owner's name for the guest, encrypted), lists them with `shares {req, project_id}` (without `project_id`: every guest on the computer, the owner's overview), and drops one with `revoke_share {req, project_id, share_id}`; each is answered with `shares {req, project_id?, shares[{id, project_id, label_enc, platform, created, last_seen}]}`, and a revoked guest's sockets are closed with `error {message: "access revoked"}`.
A guest's `welcome` carries `scope`, its project id.
The relay accepts from a guest only `ping`, `forget_phone`, `computer`, `projects` (filtered to its session), `subscribe`, `ack`, `history`, `commands`, `command`, `command_update`, `command_delete`, `project`, `state`, (0.1.18) `notify_pause` and (0.1.49) `notify_mute` carrying its project id, and since 0.1.16 the file requests below; anything else, the session requests and `project_delete` included, is answered with `error {message: "not allowed for a shared session", req}`.
Pausing a shared session's notifications, since 0.1.18.
A phone, the owner's or a guest's, sets its own pause for one session with `notify_pause {req, project_id, paused: true | false}` and reads it by leaving `paused` out; both are answered with `notify_pause {req, project_id, paused}`.
The pause belongs to that phone token and that session, lasts until the phone resumes it, and goes when the token is unlinked or revoked or the session is deleted.
A relay before 0.1.18 answers `error {message: "unknown frame type 'notify_pause'"}` (with `req` only since 0.1.18, so a client should also treat a timeout as "the relay is too old").
While paused, the phone is notified only of the turns it started itself.
A turn belongs to whoever sent the prompt that started it, and the relay reads that from the feed: the last `message` with `role: user` and no `question_id` (an answer starts no turn).
With a `from` it is that guest's turn; otherwise it is the owner's, whether the prompt came from an unscoped phone (every unscoped phone is the owner), was typed at the computer or was sent by the computer's own tools.
A feed with no prompt yet is nobody's, and everyone is notified whatever they paused.
A scheduled prompt (`deliver_at`) is the turn of whoever scheduled it, like any prompt (0.1.35; from 0.1.18 to 0.1.34 it was nobody's and notified everyone).
0.1.18 also counted a prompt typed at the computer as nobody's, so a guest who paused was still rung for everything the owner typed at the keyboard; fixed in 0.1.19.
Without `project_id` (and without `paused`), since 0.1.19, `notify_pause {req}` is answered with `notify_pause {req, paused_projects: [project ids]}`, the sessions this phone has paused, for the marks in its list of sessions; 0.1.18 answers `error {message: "invalid pause", req}`.
For an event of somebody else's turn that would wake a phone (a `question`, a `notification` at `success`, `error` or `warning`), a paused phone gets no push, and its live sockets receive the `event` frame with `quiet: true`: the app shows it in the feed and posts no banner.
The same holds for a missed event replayed after `subscribe`.
Muting a session or the whole computer on one phone, since 0.1.49.
A phone sets its own mute for one session with `notify_mute {req, project_id, muted: true | false}` and reads it by leaving `muted` out; both are answered with `notify_mute {req, project_id, muted}`.
For the whole computer the frame carries `computer: true` in place of `project_id`, and so does the answer: `notify_mute {req, computer: true, muted}`.
`notify_mute {req}` alone is answered with `notify_mute {req, computer: true | false, muted_projects: [project ids]}`, everything this phone has muted on this computer.
The mute belongs to that phone token, lasts until the phone unmutes, and goes when the token is unlinked or revoked; a session's mute also goes when the session is deleted.
While muted, the phone gets no push from that session (from any session, for the whole computer), whoever started the turn, its own turns included, and its live sockets receive the `event` frames that would have notified it with `quiet: true`, as for a pause.
Every other phone is notified as before: this is what lets one of two people linked to a computer as owners stop hearing the other's sessions, which the pause cannot do, since every unscoped phone is the owner to it.
A guest may mute its own session and read its own list; `computer: true` from a guest is answered with `error {message: "not allowed for a shared session", req}`.
A relay before 0.1.49 answers `error {message: "unknown frame type 'notify_mute'", req}`: a client shows no mute for that computer.
The rule is the relay's alone; a phone only sets the pause and honors `quiet`.
A guest's files, since 0.1.16: a guest may send `request` with kind `fs_browse`, `fs_fetch` or `fs_attach`, written exactly as an owner's phone writes them.
The relay cannot judge a path (it crosses the relay encrypted), so the fence is the computer's: the relay forwards the request as kind `guest_<kind>` with one more field, `scope` (the guest's project id), under a request id of its own, and the supervisor serves `fs_browse` and `fs_fetch` with that session's folder as the only root.
The root listing is the folder itself (`at_root`, no parent), a path outside it or a link that leaves it answers `outside_roots`, and a scope with no known session or folder answers `denied`.
An engine older than 0.1.16 does not know the `guest_` kinds and answers `unknown_request`, so it never serves a guest the whole computer; the guest app should read that as "the computer needs an update".
The response returns to the guest that asked and to nobody else, under the id and kind the guest used; `start_session`, `stop_session` and `new_session` stay refused.
A file a phone attached lives in the computer's attachments folder, outside the session's folder, so a guest cannot open another phone's attachment from the feed.
It forwards a guest only its session's frames and the computer document, and pushes it only for its session.
Sharing is free on every plan and a guest keeps full control of the session (prompts, answers, stop and restart through commands); the owner cannot approve a guest's prompts before they run, but since 0.1.16 every one of them is named in the feed and to the agent (section 3).
A revoked guest keeps the key, so history it already fetched stays readable; key rotation is not part of this version.

Since 0.1.35 every computer socket's hello carries `serves`: `true` from the supervisor, the one socket that answers phone requests, and `false` from the session daemons and hooks, which hold a computer socket too and answer nothing.
The relay (0.1.35 or later) sends a phone's `request` to the newest live socket that said `serves: true`.
With none live, it sends the request to every computer socket if one of them never said `serves` (an engine before 0.1.35), as before, and otherwise answers `offline` at once instead of letting the phone wait out its timeout.
Only live sockets count, so an engine put back to an older version is served the old way from its next connect.
A supervisor that is connected but does not answer (a computer out of memory) still costs the phone its own timeout; the apps ask for a folder listing twice.
An older relay ignores `serves` and sends every request to every socket.
Since 0.1.35 the relay also returns an owner's `response` to the phone that asked, not to every phone of the owner.

Since 0.1.35 an owner's pairing code that no phone connected with stops working 30 minutes after `register_phone`; the relay answers its hello with an error that says it has expired.
A code that paired a phone keeps working, and a guest's invitation does not lapse.
Since 0.1.35 the relay refuses a `project_id` that starts with a dot or holds a slash, a backslash or a control character (`invalid project id`), caps one project or computer document at 512 KiB and a computer at 500 project documents, and counts project documents toward the storage quota.

Since 0.1.35 a `subscribe` replays at most the newest 500 events after the phone's cursor; older ones are read through `history`.
An `ack` never moves a cursor back, and acks have a frame budget of their own (12,000 a minute), past which they are dropped, not answered with `rate limited`.

The phone's `request` frames the supervisor answers (`response {req, kind, payload}`):

| kind | payload | response payload |
| --- | --- | --- |
| `start_session` | `project_id` | `result`: `started` \| `not_found` \| `error`; `session_id` |
| `stop_session` | `project_id` | `result`: `stopped` \| `not_found` |
| `new_session` | `path_enc`, `agent`, `model?`, `intent?` (`parallel`) | `result`: `started` \| `conflict` (+ `conflict_agents`, `conflict_session_id`) \| `outside_roots` \| `not_found` \| `not_a_dir` \| `agent_unavailable` \| `error`; `session_id` |
| `fs_browse` | `path_enc?` (absent = the first root) | `resolved_path_enc`, `parent_enc`, `at_root`, `entries[{name_enc, kind, is_repo, size?}]`, `truncated`, `error` |
| `fs_fetch` | `path_enc`, `parts?` (true: one response frame per chunk), `max_px?` (an image to look at: a JPEG rendition at most this wide or tall, when the original is over 300 KB and the computer can render one; `size` and `mime` describe the rendition) | `mime`, `size`, `total_chunks`, `chunks[<encrypted base64>]`, `error`; with `parts`, each frame carries one chunk and its 0-based `part`, and the phone joins them up to `total_chunks` (the relay caps a frame at 1 MiB; without `parts` the file cap is 4 MiB, with it 12 MiB). Text (`.md`, `.txt`, `.csv`) and images (`.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`, `.heic`) |
| `fs_attach` | A file for a prompt, written under the computer's attachments folder (swept after 24 h). In one frame: `suffix`, `chunks[<encrypted base64>]` (the phones up to 2.11 send a downscaled photo this way; the relay's 1 MiB frame cap limits it). In parts, since 0.1.12: `upload_id` (8 to 64 of `A-Za-z0-9_-`, the phone's own), `part` (0-based), `total_parts`, `suffix`, and exactly one chunk, a slice of at most 384 KiB before encoding; the phone sends the parts one request at a time and may resend one whose reply it lost, and `total_parts` and `suffix` must stay the same in every part. Allowed: images (`.jpg`, `.jpeg`, `.png`, `.webp`, `.gif`, `.heic`), `.pdf`, video (`.mov`, `.mp4`, `.m4v`), and text and source files (`.txt`, `.md`, `.csv`, `.json`, `.log`, `.py`, `.swift`, `.kt`, and the like; `aaw_core.host.fs.ATTACH_SUFFIXES`); no archives, executables or `.svg` | In one frame: `path_enc`, `size`, `error`. In parts: `received` (the part's index, or -1 on an error), `size` (bytes staged so far), `error`, and on the reply that completes the file `path_enc`. The file cap is 12 MiB in one frame and 50 MiB in parts; an upload left incomplete for an hour is removed. `error`: `unsupported_type` \| `too_large` \| `not_a_file` \| `denied` |
| `start_ollama` | none | since 0.1.22, `result`: `running` (it already answered) \| `started` \| `not_installed` \| `failed`. Starts Ollama on the computer when it is installed and not running; on `running` or `started` a computer update follows with the `scoot_models` scoot can serve now. A guest cannot ask. An older engine answers `unknown_request` |

Downloading any file, since 0.1.28: `fs_fetch` with `download: true` and `part` (0-based, default 0) returns one slice of the file, whatever its type and size.
The reply carries `download: true`, `mime` (guessed, else `application/octet-stream`), `size`, `mtime` (whole seconds), `total_chunks`, and `chunks` with that one slice (each slice is at most 384 KiB of the file; an empty file is one empty slice).
The phone asks for part after part and writes them to disk, so neither side holds the file in memory; the computer keeps nothing between requests.
`size` and `mtime` are the same in every reply for an unchanged file: a phone that sees either change during a download starts over.
A `part` past the end answers `not_found`.
The reply does not repeat `part`: with `total_chunks` it would read as one frame of a reply sent in parts.
The viewer's type list does not apply to a download; the browse roots do.
A guest of a shared session cannot download: `guest_fs_fetch` with `download: true` answers `denied`, so a guest keeps the viewer's types and cannot take a `.env` from the shared folder.
An engine older than 0.1.28 ignores the flag and answers the old way, without `download` in the reply; the phone reads that as "the computer needs an update".
A size limit by plan is the phone's, as the attachment limit is.

When no computer socket is live the relay itself answers `{"error": "offline"}`.

The relay enforces limits on every client (the `Abuse limits` constants in `aaw_core/relay/server.py`).
Incoming frames are capped at 1 MiB and budgeted per connection; a socket must say hello within 10 s. Each computer keeps at most 64 MiB on the relay, event payloads and command documents together, and at most 500 unconsumed commands; past that a write is answered with `error: storage quota exceeded`. The store (version 3 since 0.1.9, version 4 since 0.1.13 with the guest columns) keys events and commands by computer and id, so two computers may use the same ids, and a migration from version 2 purges the plaintext `args`, `answer` and `options` that older writers stored next to their encrypted copies, after a rollback snapshot `<db>.pre-v3`.
A `history` response returns at most 1000 events and 8 MiB of payload, newest first, whatever `limit` asks.
Each computer may retain at most 64 MiB of event payload; an `event` beyond that is answered with `error {message: "storage quota exceeded"}` and not stored.
A fresh token cannot register a `computer_id` that is live or was seen in the last 30 days under another token; only a long-idle id (a wiped reinstall) rebinds.
Clients that hit a limit should back off, not retry in a loop.

## 8. Push

The relay forwards every event to the live phone sockets, then waits up to 4 s for each phone's `ack`; every registered phone token that did not ack (no socket, a socket left behind by a killed app, a dead network) is handed to the `PushSender`.
So a phone with the app on screen is never pushed, and a phone that only looks connected is.
The hosted relay uses `aaw_core/relay/push_fcm.py` (FCM HTTP v1, a service account given as configuration), which sends the same message the hosted product's Cloud Function sends today, so the apps and the iOS Notification Service Extension need no change:

- pushed: every `question`; a `notification` at `success`, `warning`, or `error`; nothing else.
  A permission question is not pushed while the project has `auto_approve` (a `choice` question always is).
- data: `computer_id`, `project_id`, `event_id`, `type`, `kind` (`permission` | `choice`), `agent`, `encrypted_body` (the encrypted question or message, or `""` when it would exceed FCM's payload cap; never truncated).
  There is no `uid`: a relay computer has none.
- iOS: a `notification` block with a generic title and body, `apns.payload.aps` with `sound`, `mutable-content: 1`, and `category: PERMISSION_PROMPT` for permission questions.
- Android: data only (`title` inside `data`), `android.priority: high`.
- A token FCM reports as unregistered is forgotten by the relay.
