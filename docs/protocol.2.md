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
- the field `sec_s` (section 6) in the computer document or in a project document, which only a holder of the key can write.

A phone that has seen level 2 for a computer remembers it for good (it "pins" the level) and never goes back, whatever the relay sends later.
Only removing the computer from the phone forgets the pin.
A pairing payload without `"sec": 2` for a computer whose level is pinned at 2 is refused.

A phone says that it knows protocol 2 with `"sealed": 2` in its relay hello.
This is advice for the owner (the apps can show which phones are ready), not a security decision.

When a computer moves to level 2 is the engine's choice and is not part of what a phone has to know.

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
`push_s` is kind `push`, same key and id, and opens to `{"body": "<at most 600 characters>"}`: the relay puts it in the push as `encrypted_body`, and the notification code on the phone opens it.

### Commands and answers (phone to computer, and the computer's own tools)

```
{"id", "type": "command" | "answer", "ts", "consumed", "deliver_at"?, "status"?, "payload": {"sealed": S}}
```

`S` is kind `command` or `answer`, key `Ks`, `dir` by who wrote it, and opens to:

```
prompt   {"command": "text", "args": "<text>", "source": "phone" | "cli", "ts": <ms>, "deliver_at"?: <ms>}
answer   {"question_id": "<event id>", "answer": "<text>", "question"?: "<text>", "ts": <ms>}
setting  {"command": "set", "key": "auto_approve", "value": true | false, "ts": <ms>}
cancel   {"command": "cancel", "ts": <ms>}
```

The computer uses `ts` and `deliver_at` from inside, remembers the ids it has acted on, and refuses an id twice and a prompt whose `ts` is too old to be new.
An edit of a scheduled prompt is a `command_update` whose `payload` is sealed again under the same id with a later `ts`; the later one wins.
Withdrawing a scheduled prompt is a `command_update` with the `cancel` value sealed under the same id, next to the plaintext `status: "canceled"` the relay acts on.
A phone at level 2 writes no `state` frame: the auto-approve switch is the `setting` command, and the computer writes the result to the project document.

### The project document and the computer document

These are merged field by field by several writers, so they are sealed field by field.
A sealed field `<name>_s` is kind `project` (key `Ks`) or `computer` (key `Kc`), `field` the name, and opens to `{"v": <value>, "ts": <ms>}`.
A reader that opens `<name>_s` uses its `v` as the field `<name>`, and ignores one whose `ts` is older than the newest it has seen for that field.

At level 2 these fields count only when sealed, and their plaintext or protocol 1 forms are ignored:

- project: `project_path`, `last_event_summary`, `pending_message`, `auto_approve`, `sec`
- computer: `name`, `scoot_errors`, `scoot_update`, `engine_update`, `sec`

Any other field may be sealed too, and then the sealed one wins.
`sec_s` opens to `{"v": 2, "ts"}` and is what pins the level (section 2).
A project document carries its own `sec_s`, sealed with `Ks`, so a guest learns the level too.

### Requests and responses

```
request   {"req", "kind", "payload": {"sealed": S}}       S: kind "request",  field = the request kind
response  {"req", "kind", "payload": {"sealed": S}}       S: kind "response", field = the request kind
```

The key is `Kc` and `project_id` empty for an owner; for a guest the key is `Ks(scope)` and `project_id` the scope.
The relay rewrites a guest's `req` and `kind`, so neither is in the associated data as sent: `field` is the kind without the `guest_` prefix, and the request's own id travels inside.

The request opens to its protocol 1 payload in the clear (`path` in place of `path_enc`, and so on) plus `{"rid": "<the phone's request id>", "ts": <ms>}`.
The response opens to its protocol 1 payload in the clear plus `{"rid": "<the same id>"}`, and the phone drops one whose `rid` is not a request it has open.
A file travels in parts only: every frame is one sealed response holding one chunk as plain base64 and its `part`.
An upload part is one sealed request holding its chunk the same way.
The errors the relay itself answers (`offline`) stay in the clear; they carry nothing and start nothing.

### Pairing payload

```
{"v": 1, "sec": 2, "computer_id", "name", "relay_url", "key", "token", "scope"?, "kd"?: "session", "owner_plan"?}
```

`v` stays 1 so that a phone without protocol 2 still reads the payload and can say that the app needs an update.

## 6. What a phone needs before any engine speaks protocol 2

1. The key derivation of section 3 and the sealed string of section 4, with the test vectors in `tests/vectors/protocol2.json`.
2. Reading: whenever a document holds `sealed`, `push_s` or a `<name>_s` field, open it and use what is inside, at any level.
3. The pin of section 2, kept with the pairing.
4. At level 2: write commands, answers, the auto-approve setting and requests in the sealed forms of section 5, and ignore the protocol 1 forms on reading.
5. `"sealed": 2` in the relay hello.
6. Guest pairings with `"kd": "session"`.

A phone with these behaves exactly as before with a computer at level 1.

## 7. What is not decided here

When an engine turns level 2 on, how it treats phones that cannot do it, the linked-phones list and revoking, invitations that carry a session key, and the relay's own limits and storage.
None of these changes what a phone has to know.

Known limits of protocol 2: the relay still sees who talks to whom, when, how much, the session ids and the event types; it can drop or delay anything; and who wrote a command in a shared session (`from`) is the relay's word, since owner and guest hold the same session key.
