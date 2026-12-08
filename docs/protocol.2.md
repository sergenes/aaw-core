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

A session's key has an epoch, which goes up when a guest is removed (section 8).
`Ks(p)` above is the key of epoch 0; the key of epoch `e` from 1 on has `info = "session:" + project_id + LF + e`, `e` in decimal.
A session's id cannot hold a line feed, so no two sessions share a key.

A guest pairing does not carry the root.
It has `"kd": "guest"` and its `key` is the guest's own key, which opens only that guest's slip (section 8):

```
guest key     Kg(p, g)   info = "guest:" + project_id + LF + guest_id
```

The first protocol 2 phones (2.20) write `"kd": "session"` with `key` = `Ks(scope)` of epoch 0; a phone accepts that payload too, and such a guest reads the session until its key moves on.
A guest has no `Kc` and cannot derive another session's key.

A third key signs, and seals nothing: `Ko(p)`, `info = "owner:" + project_id`, with which an owner's phone proves a prompt or an answer is the owner's (section 9).
A guest signs with its `Kg`.

## 4. The sealed string

```
sealed = "s2." + base64url_no_padding( nonce(12 random bytes) || ciphertext || tag(16 bytes) )
```

A string sealed with a session key of epoch 1 or later names the epoch in front:

```
sealed = "s2." + epoch + "." + base64url_no_padding( ... )        epoch in decimal, no leading zero
```

The epoch only says which key to try: a changed one picks a key that does not open the string.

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
| `kind` | `event`, `push`, `command`, `answer`, `project`, `computer`, `request`, `response`, `key` |
| `id` | the event id or command id; the guest id for `key`; empty for the other kinds |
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
Who wrote a command is what the proof inside it says (`by`, section 9).
The relay's `from`, `from_label_enc` and `via` count only for a command without a proof, which a phone before 2.21 writes; `from_platform` is still the relay's.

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

These requests exist at level 2 only:

| kind | payload | response payload |
| --- | --- | --- |
| `set_auto_approve` | `project_id`, `value` (true or false) | `result`: `ok` \| `not_found` \| `error`; `auto_approve` |
| `share_add` | `project_id`, `guest_id`, `label`? (the name the owner gave the guest) | `result`: `ok` \| `not_found` \| `error`; `epoch` |
| `share_remove` | `project_id`, `guest_id` | `result`: `ok` \| `not_found` \| `error`; `epoch` |
| `delete_session` | `project_id` | `result`: `deleted` \| `not_found` \| `error`; `session_id` |

A guest may ask it for its own session; whatever `project_id` it names, its scope is used.

Two answers come in the clear, carry nothing and start nothing: the relay's `{"error": "offline"}`, and the computer's `{"error": "sealed_required"}` for a request that did not open, was of another time, or was seen before.
A phone at level 2 shows the second as a failure and may send the request again, sealed anew.

### Pairing payload

```
{"v": 1, "sec": 2, "computer_id", "name", "relay_url", "key", "token", "scope"?, "kd"?: "guest" | "session", "owner_plan"?}
```

`v` stays 1 so that a phone without protocol 2 still reads the payload and can say that the app needs an update.

## 6. What a phone needs before any engine speaks protocol 2

1. The key derivation of section 3 and the sealed string of section 4, with the test vectors in `tests/vectors/protocol2.json`.
2. Reading: whenever a document holds `sealed`, `push_s` or a `<name>_s` field, open it and use what is inside, at any level.
3. The pin of section 2, kept with the pairing.
4. At level 2: write commands, answers and requests in the sealed forms of section 5, switch auto-approve with `set_auto_approve`, ask for files in parts, and ignore the protocol 1 forms on reading.
5. `"sealed": 2` in the relay hello.
6. Guest pairings with `"kd": "session"`.
7. From 2.21: section 8 (key epochs, guest keys and slips, `share_add` and `share_remove`). A 2.20 phone works with every session whose key is still of epoch 0.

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

## 8. Guests, and a key that moves when one is removed

Decided 2026-12-08.
Removing a guest at the relay closes its sockets, and a relay that is not honest could keep serving it.
So the key moves too: after a removal the session speaks with a key the removed guest never held.

**Who is a guest.**
A guest's id is the first 16 hex characters of the SHA-256 of its relay token, which is also the relay's share id and the `from` it stamps on what the guest writes.
The owner's phone mints the token, so it knows the id before anything is sent.
The computer keeps, for every session, the list of its guests and the epoch of its key (`<state dir>/sessions/<project>.guests.json`), and changes them only on the owner's sealed request.

**Inviting.**
The owner's phone registers the guest's token at the relay (`share`, as in protocol 1), asks the computer `share_add`, and only then shows the code, which carries `Kg` and never a session key.
If the computer does not answer, the phone takes the share back and shows no code: a guest is invited while the computer is online.

**The slip.**
The project document has a field `guest_keys`, a map from guest id to a sealed string of kind `key`, key `Kg`, `id` the guest id:

```
{"e": <the epoch of now>, "keys": {"0": K, "1": K, ...}, "ts": <ms>}        K = base64url without padding
```

It holds the session's key of every epoch so far, so a guest reads the session's history like the owner does.
The computer writes the map again whenever a guest is added or removed, and at its start.
A guest's phone opens its own slip, keeps the keys with the pairing, and never takes a slip whose `e` is lower than one it has seen.

**Removing.**
The owner's phone sends `revoke_share` to the relay and `share_remove` to the computer.
If the computer is offline the phone keeps the request and sends it when the computer is back; until then the guest is cut off by the relay alone, as in protocol 1.
On `share_remove` the computer, in this order:

1. reads the prompts that wait and the session's document, with the key of now;
2. moves to the next epoch and takes the guest off its list;
3. withdraws the waiting prompts the removed guest wrote (by their proof, or by the relay's `from` for one without), and seals the others again with the new key (a `command_update` of `payload` under the same id);
4. seals the document's fields again and writes `guest_keys` without the removed guest.

Asking twice does not move the key twice, and an id that was removed cannot be added again.
Removing an id the computer never added moves the key as well, which is how a guest invited by a 2.20 phone (who holds the key of epoch 0) is removed.

**Which key is used.**
The computer seals with the key of now.
What it wrote itself (events, document fields) opens at any epoch it has been through.
What a phone wrote (a prompt, an answer, a guest's request) opens only at the epoch of now.
A phone seals with the highest epoch it has opened something of the computer's with, for that session, and never a lower one again; the owner's phones derive any epoch from the root.
A prompt a phone sealed just before the move, and that reached the computer after it, is dropped: the phone shows it as not delivered, and sending it again seals it with the new key.

**What this does not do.**
A phone paired with the root key (every owner's phone, and a guest invited before the computer was at level 2) derives every key: such a guest is removed for good only by pairing the computer anew.
Until the computer has served `share_remove`, the removed guest's key is still the session's.
What the removed guest read before, it has read.

## 9. Who wrote it, and deleting a session

Decided 2026-12-08, for the phone builds after 2.20 (iOS 79, Android 49).

### The proof inside a command or an answer

The owner and a guest hold the same session key, so the seal says "somebody of this session" and no more.
Who of them it was, the relay used to say (`from`), and a relay that is not honest, working with a guest, could pass the guest's answer off as the owner's.
So the writer signs.

```
Ko(p) = HKDF-SHA256(root, info "owner:" + p)          the owner's phones and the computer; never a guest

prompt   {..., "ts", "deliver_at"?, "by": {"m": M}}                 an owner's phone, or the computer's own tools
prompt   {..., "ts", "deliver_at"?, "by": {"m": M, "g": "<guest id>"}}      a guest's phone
```

`M` is HMAC-SHA256, base64url without padding, with `Ko(p)` for the owner and `Kg(p, g)` for a guest, over these nine lines joined by LF:

```
"aaw2-by"
computer_id
project_id
kind                    "command" or "answer"
id                      the command's id
ts                      decimal
deliver_at              decimal, 0 without one
H(first)                a prompt: args            an answer: question_id
H(second)               a prompt: ""              an answer: answer
```

`H` is the SHA-256 of the UTF-8 text, in lowercase hex.
An edit of a scheduled prompt is signed again, with its new `ts`, `deliver_at` and text.

The computer:

- takes a command whose proof holds, and names its writer from it: the owner, or the guest `g`, who must be a guest of the session now;
- drops a command whose `by` is there and does not hold;
- takes a command without `by` as before, named by the relay's `from`, but never as the owner's where only the owner may answer.

Only the owner may approve a message from one agent to another.
At level 2 that answer needs the owner's proof; one without a proof is asked again with a note to update the phone.
A guest's name in the feed is the `label` the owner's phone gave with `share_add`, which the computer keeps with its list of guests.
When the key moves (section 8), a prompt that waits is sealed again with its `by` as it was.

Test vectors: `tests/vectors/protocol2_proof.json`.

### Deleting a session

In protocol 1 a phone sends the relay `project_delete`; the relay drops its rows and forwards the frame, and the computer ends the session and deletes its local log.
Anybody at the relay can send that frame, so at level 2 the computer does not act on it.

The owner's phone asks the computer, sealed: `delete_session {project_id}`.
The computer ends the session if it runs, deletes its local log, and sends the relay `project_delete` itself, which every phone then sees as before.
It keeps the epoch of the session's key, its guests and the ids it has acted on: a session started again in the same folder has the same id, and does not go back to a key a removed guest holds.
A guest cannot ask it.
If the computer is offline, the phone sends the relay `project_delete` as before: the relay's copy goes, the computer's stays, and a session that still runs shows again when the computer is back.
A 2.20 phone that deletes a session of a computer at level 2 gets that same result.

Known limits of protocol 2.
The relay still sees who talks to whom, when and how much, the session ids, the event types and the fields listed as readable.
It can drop or delay anything, so it can withhold the withdrawal or the edit of a scheduled prompt the computer already holds, and that prompt then runs as it was first written.
It can show a phone a stale status.
The relay can still delete its own copy of a session (its document, feed and waiting prompts); the session on the computer runs on and writes its document again.
