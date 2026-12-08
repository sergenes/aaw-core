# Protocol 2: sealed documents

Status: draft, 2026-12-08. Nothing here is released.
`protocol.contract.md` describes protocol 1, which every released engine and phone speaks.
This document describes what changes at protocol 2, and what a phone must already know so that it works with both.

## 1. Why

In protocol 1 the key keeps the relay from reading, and nothing keeps it from acting.

- The engine accepts a prompt or an answer in plaintext.
- `auto_approve` is a plaintext field the engine obeys.
- A request to start or stop a session carries nothing encrypted.
- An envelope is not bound to where it belongs, so a ciphertext can be replayed, or moved to another field or another session.
- One key reads every session, so a guest who was revoked keeps the key to the whole computer.

Whoever controls the relay could type a prompt into a session or approve a tool.
Protocol 2 makes the relay a carrier only: it can delay or drop, and it cannot read, forge, replay, move or downgrade.

## 2. Levels

A computer is at level 1 or level 2.
At level 1 everything is as in `protocol.contract.md`.
At level 2 every document the computer and its phones exchange is sealed as described here, and both sides refuse the level 1 forms.

A phone learns that a computer is at level 2 from either of:

- the pairing payload, which carries `"sec": 2`;
- the field `sec_s` (section 5) in the computer document or in a project document, which only a holder of the key can write.

A phone that has seen level 2 for a computer remembers it for good (it "pins" the level) and never goes back, whatever the relay sends later.
Only removing the computer from the phone forgets the pin.
A pairing payload without `"sec": 2` for a computer whose level is pinned at 2 is refused.

A phone says that it knows protocol 2 with `"sealed": 2` in its relay hello.
This is advice for the owner (the apps can show which phones are ready), not a security decision.

When a computer moves to level 2 is the engine's choice (section 7) and is not part of what a phone has to know.

## 3. Keys

The paired key `K` (32 bytes, in the QR as today) is the root.
Two kinds of key are derived from it with HKDF-SHA256, salt the ASCII bytes of `agents-at-work/2`, output 32 bytes:

```
computer key  Kc      info = "computer"
session key   Ks(p)   info = "session:" + project_id      (UTF-8)
```

`Ks(p)` seals everything that belongs to one session: its events, its commands, its project document, a guest's file requests.
`Kc` seals everything else: the computer document and an owner's requests.

A guest pairing may carry a session key in place of the root: the payload then has `"kd": "session"`, and its `key` is `Ks(scope)`.
Such a phone has no `Kc` and cannot derive another session's key.
A phone must accept both kinds of guest payload.

## 4. The sealed string

```
sealed = "s2." + base64url_no_padding( nonce(12 random bytes) || ciphertext || tag(16 bytes) )
```

AES-256-GCM with a derived key.
The plaintext is one JSON value, compact, UTF-8.
The associated data binds the string to its place:

```
aad = "aaw2" LF dir LF computer_id LF project_id LF kind LF id LF field        (UTF-8, LF = 0x0A)
```

| part | value |
| --- | --- |
| `dir` | `c` written by the computer, `p` written by a phone |
| `computer_id` | as in the pairing payload |
| `project_id` | the session, or empty for the computer's own scope |
| `kind` | `event`, `push`, `command`, `answer`, `project`, `computer`, `request`, `response` |
| `id` | the event id or command id; empty for the other kinds |
| `field` | the field name for `project` and `computer`; the request kind for `request` and `response`; empty otherwise |

No part may hold a line feed; a writer refuses to seal one that does.
A reader builds the associated data from where it found the string, never from inside it.
A string that does not open is treated as absent: it is never shown as text and never acted on.

## 5. Documents at level 2

In every case the fields inside the sealed value are the ones that count.
A plaintext field next to it exists only because the relay needs it to route or to push, and a reader does not trust it.

### Events (computer to phone)

```
{"id", "type", "ts", "payload": {"sealed": S, "kind"?, "level"?, "agent"?, "push_s"?}}
```

`S` is kind `event`, key `Ks`, and opens to the whole event: `{"type", "ts", ...every payload field in the clear}`.
The reader checks that `type` and `ts` inside equal the ones outside, and uses the payload from inside; `options` is a plain list there.
`kind`, `level` and `agent` outside are for the relay's push decision.
`push_s` is on a question and a notification only, is kind `push` with the same key and id, and opens to `{"body": "<the first 300 characters of the question or the message>"}`.
The relay puts it in the push as `encrypted_body`, and the notification code on the phone opens it with the `computer_id`, `project_id` and `event_id` of the same push.

### Commands and answers (phone to computer, and the computer's own tools)

```
{"id", "type": "command" | "answer", "ts", "consumed", "deliver_at"?, "status"?, "payload": {"sealed": S}}
```

`S` is kind `command` or `answer`, key `Ks`, `dir` by who wrote it, and opens to:

```
prompt   {"command": "text", "args": "<text>", "source": "phone" | "cli", "ts": <ms>, "deliver_at"?: <ms>}
answer   {"question_id": "<event id>", "answer": "<text>", "question"?: "<text>", "ts": <ms>}
```

The id is 1 to 64 characters of `A-Za-z0-9_-`.
The computer takes `ts` and `deliver_at` from inside and ignores the ones outside.
It remembers the ids it has acted on and never acts on one twice, and it refuses a command whose `ts` and `deliver_at` are both more than 30 days old.
An edit of a scheduled prompt is a `command_update` whose `fields.payload` is sealed again under the same id; the computer takes it when its `ts` is not older than the one it holds.
Withdrawing a scheduled prompt is `command_delete`, or `status: "canceled"`, in the clear as in protocol 1: the relay could drop the command anyway.
Who sent a command (`from`, `from_label_enc`, `from_platform`, `via`) is still the relay's word, and a guest's label stays a protocol 1 envelope under the paired key, which the owner's phone and the computer read.

A phone at level 2 writes no `state` frame.
The auto-approve switch is the request `set_auto_approve` (below); the computer keeps the value itself and writes it to the project document.

### The project document and the computer document

These are merged field by field by several writers, so they are sealed field by field.
A sealed field `<name>_s` is kind `project` (key `Ks`) or `computer` (key `Kc`), `field` the name, and opens to `{"v": <value>, "ts": <ms>}`.
A reader that opens `<name>_s` uses its `v` as the field `<name>`, and ignores one whose `ts` is older than the newest it has seen for that field.

A protocol 1 field `<name>_enc` is `<name>_s` at level 2, holding the same text in the clear (`scoot_errors_enc` becomes `scoot_errors_s`).

The relay may read these, and they stay in the clear:

- project: `project_id`, `status`, `agent`, `model`, `app`, `background_agents`, `last_event_ts`, `pending_question_id`, `pending_command_id`, `pending_from`, `pending_from_label_enc`, `pending_from_platform`, `scheduled_count`, `next_scheduled_at`
- computer: `computer_id`, `status`, `last_seen`, `platform`, `detected_agents`, `scoot_models`, `daemon_version`, `session_pct`, `weekly_pct`, `extra_pct`

Every other field is sealed, so a field added later is private unless it is added to this list.
At level 2 a reader takes a field that is not on the list from its sealed form only, and ignores it in the clear or as a protocol 1 envelope: `project_path`, `last_event_summary`, `pending_message`, `auto_approve` and `sec` of a project; `name`, `scoot_errors`, `scoot_update`, `engine_update` and `sec` of a computer.
`auto_approve` is also written in the clear as a hint for the relay (it does not push a permission question the computer answers itself); nobody acts on the hint.
`sec_s` opens to `{"v": 2, "ts"}` and is what pins the level (section 2).
A project document carries its own `sec_s`, sealed with `Ks`, so a guest learns the level too.
The computer acts on its own record of `auto_approve` and of a queued message, never on what the relay holds.

### Requests and responses

```
request   {"req", "kind", "payload": {"sealed": S}}       S: kind "request",  field = the request kind
response  {"req", "kind", "payload": {"sealed": S}}       S: kind "response", field = the request kind
```

The key is `Kc` and `project_id` empty for an owner; for a guest the key is `Ks(scope)` and `project_id` the scope.
The relay rewrites a guest's `req` and `kind`, so neither is in the associated data as sent: `field` is the kind without the `guest_` prefix, and the request's own id travels inside.

The request opens to its protocol 1 payload plus `{"rid": "<the request's id, 1 to 64 of A-Za-z0-9_->", "ts": <ms>}`.
The response opens to its protocol 1 payload plus `{"rid": "<the same id>"}`, and the phone drops one whose `rid` is not a request it has open.
The field names are the protocol 1 names, and a field that was encrypted there (`path_enc`, `name_enc`, each of `chunks`) holds its value in the clear: the seal covers the whole payload.
The computer refuses a request whose `ts` is more than 10 minutes from its own clock, and a `rid` it has served.
A file travels in parts only (`parts: true`, or `download`): every frame is one sealed response with one chunk and its `part`.
An upload part is one sealed request with its one chunk.

One request exists at level 2 only:

| kind | payload | response payload |
| --- | --- | --- |
| `set_auto_approve` | `project_id`, `value` (true or false) | `result`: `ok` \| `not_found` \| `error`; `auto_approve` |

A guest may ask it for its own session; whatever `project_id` it names, its scope is used.

Two answers come in the clear, carry nothing and start nothing: the relay's `{"error": "offline"}`, and the computer's `{"error": "sealed_required"}` for a request that did not open, was of another time, or was seen before.
A phone at level 2 shows the second as a failure and may send the request again, sealed anew.

### Pairing payload

```
{"v": 1, "sec": 2, "computer_id", "name", "relay_url", "key", "token", "scope"?, "kd"?: "session", "owner_plan"?}
```

`v` stays 1 so that a phone without protocol 2 still reads the payload and can say that the app needs an update.

## 6. What a phone needs before any engine speaks protocol 2

1. The key derivation of section 3 and the sealed string of section 4, with the test vectors in `tests/vectors/protocol2.json`.
2. Reading: whenever a document holds `sealed`, `push_s` or a `<name>_s` field, open it and use what is inside, at any level.
3. The pin of section 2, kept with the pairing.
4. At level 2: write commands, answers and requests in the sealed forms of section 5, switch auto-approve with `set_auto_approve`, ask for files in parts, and ignore the protocol 1 forms on reading.
5. `"sealed": 2` in the relay hello.
6. Guest pairings with `"kd": "session"`.

A phone with these behaves exactly as before with a computer at level 1.

## 7. The move to level 2

Decided 2026-12-08.

- An engine with protocol 2 runs at level 2 from its first start after the update. `"protocol": 1` in `config.json` (or `AAW_PROTOCOL=1`) keeps level 1.
- Phones stay linked: the key is the same, and a phone of 2.20 or later pins the level from the computer's sealed `sec`. No code is scanned again.
- A phone with an older app reads nothing new from a computer at level 2 until the app is updated. For that reason the engine release that carries this default comes about a month after the 2.20 apps are public.
- At its first start at level 2 the supervisor writes `<state dir>/protocol2.since` and says once what changed, in its log; `aaw status` has a `Security:` line, and `aaw status --json` carries `protocol` and `protocol_since` for an app that shows the notice (the Mac app's popup).
- At every start the supervisor writes again, sealed, the path, summary and auto-approve of every session whose document an earlier engine wrote (`reseal_projects`).
- Events from before the move stay protocol 1 envelopes on the relay, and a phone at level 2 does not show them. They remain on the computer (`aaw feed`, the Mac app).
- Going back to level 1 is not supported for a phone that pinned level 2: it would have to remove the computer and pair again.

Not decided yet: the linked-phones list with revoke, and showing the owner which phones said `"sealed": 2`.

Known limits of protocol 2.
The relay still sees who talks to whom, when and how much, the session ids, the event types and the fields listed as readable.
It can drop or delay anything, so it can withhold the withdrawal or the edit of a scheduled prompt the computer already holds, and that prompt then runs as it was first written.
It can show a phone a stale status.
Who wrote a command in a shared session (`from`) is the relay's word, since owner and guest hold the same session key.
