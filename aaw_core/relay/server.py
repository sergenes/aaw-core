"""The relay server: routing, store-and-forward, and a push hook. Never plaintext.

One outbound WebSocket from each computer, one from each phone. Every payload is
ciphertext produced by the devices; the relay stores and forwards opaque documents
and reads only routing metadata (tokens, computer and project ids, sequence
numbers, timestamps).

Frames are JSON text messages with a ``type``:

  client -> relay
    hello            {role: computer|phone, token, computer_id, computer_name?, platform?, push_token?,
                      serves?, hub?}  serves: true from the computer socket that answers phone requests;
                      hub: true from the one that carries every session's frames (a larger frame budget)
    register_phone   {phone_token}                              (computer) allow a phone token
    event            {project_id, event}                        (computer) new feed item
    state            {project_id, fields}                       (either)   project doc merge; a phone may
                                                                           set only auto_approve, pending_message
    computer         {fields}                                   (computer) computer doc merge
    computer         {req}                                      (phone)    read the computer doc
    project_delete   {project_id}                               (either)   forget a session entirely
    forget_phone     {req}                                      (phone)    unlink: drop this token and its push token
    share            {req, project_id, guest_token, label_enc?} (phone)    mint a guest token scoped to one session
    shares           {req, project_id?}                         (phone)    the guests of a session, or of every session
    revoke_share     {req, project_id, share_id}                (phone)    drop a guest (its sockets close)
    notify_pause     {req, project_id?, paused?}                (phone)    set, or without `paused` read, this
                                                                           phone's pause for a shared session;
                                                                           without `project_id`, list them
    notify_mute      {req, project_id? | computer?, muted?}     (phone)    set, or without `muted` read, this
                                                                           phone's mute for one session or for
                                                                           the whole computer; alone, list them
    command          {project_id, command}                      (either)   new command / prompt / answer
    command_update   {project_id, command_id, fields}           (either)
    command_delete   {project_id, command_id}                   (either)
    subscribe        {project_id}                               (phone)    replay events after its cursor
    ack              {project_id, seq}                          (phone)    advance its cursor
    history          {req, project_id, limit?}                  (either)   retained events, oldest first
    commands         {req, project_id}                          (either)   unconsumed commands
    project          {req, project_id}                          (either)   the merged project doc
    projects         {req}                                      (either)   every project doc of the computer
    clear_events     {project_id}                               (computer) wipe a project's feed
    request          {req, kind, payload}                       (phone)    ask the computer (start a
                                                                           session, browse a folder, ...)
    response         {req, kind, payload}                       (computer) the answer to a request
    ping

  relay -> client
    welcome {computer_id}; event {project_id, seq, event}; state; computer; command;
    command_update; command_delete; history {req, project_id, events}; commands {req, project_id, commands};
    project {req, project_id, fields}; projects {req, projects}; computer {req, fields}; clear_events {project_id};
    project_delete {project_id}; forgotten {req}; notify_pause {req, project_id, paused}; notify_mute {req, project_id | computer, muted}; shares {req, project_id?, shares[{id, project_id, label_enc, platform, created, last_seen}]};
    request {req, kind, payload} (to the computer); response {req, kind, payload} (to the phones;
    the relay itself answers {error: "offline"} when no socket that answers requests is live);
    pong; error {message} (then the socket closes)

A request is live-only: the computer must be connected to answer it, and the
phone learns at once when it is not. Everything else is stored and forwarded.

Trust model: a computer token is registered on first use (trust on first use) and
is bound to its computer_id forever; a phone token must have been registered by
that computer (it rides in the QR code). Tokens are routing credentials only; the
encryption key never reaches the relay. A computer_id whose token is live or was
seen recently cannot be claimed by a new token; only an id idle beyond
``REBIND_IDLE_DAYS`` (a wiped reinstall) may rebind.

A phone token may be scoped to one session (``devices.scope``, a project_id): a guest
the owner's phone invited with ``share``. A scoped socket is accepted only for frames
that carry its project id, its ``projects`` listing holds that one project, and
``project_delete`` and every ``request`` that starts or stops a session are refused;
it is forwarded and pushed only that session's traffic (plus the computer document).
Only an unscoped phone may mint, list or revoke guests.

Since 0.1.16 a guest may make the file requests (``fs_browse``, ``fs_fetch``,
``fs_attach``). The relay cannot judge a path, they cross it encrypted, so the fence is
the computer's: the request reaches it as ``guest_<kind>`` with ``scope`` (the guest's
project id) and the engine serves only that session's folder. An older engine does
not know the kind and refuses it. The response returns to the guest that asked, alone.

Also since 0.1.16 the relay names the sender: a guest's ``command`` is stored and
forwarded with ``from`` (its share id), ``from_label_enc`` (the label its owner gave
it) and ``from_platform``; the owner's carry none, and whatever a phone puts in those
fields itself is dropped. A ``command_update`` that rewrites the prompt (``payload``)
moves the sender to whoever wrote it, and a ``pending_message`` set through ``state``
is stamped the same way with ``pending_from``, ``pending_from_label_enc`` and
``pending_from_platform``.

Since 0.1.18 a phone may pause the notifications of a shared session for the turns
somebody else started (``notify_pause``, kept per phone token and session). A turn
belongs to whoever sent the prompt that started it: a guest (its share id), else the
owner, whether the prompt came from an unscoped phone, was typed at the computer or
was sent by the computer's own tools (0.1.19: the owner at the keyboard is the owner;
0.1.18 counted that as nobody's turn and rang a paused guest for it). A scheduled prompt
is the turn of whoever scheduled it (0.1.35; before, it was nobody's and notified
everyone). The relay reads the turn from the feed: the
last user message that is not an answer, by its ``from`` and its ``command_id``. A
paused phone is not pushed an event of somebody else's turn, and its live sockets
receive that event with ``quiet: true`` so the app posts no banner of its own. The
sender of a prompt is always notified. Without ``project_id``, ``notify_pause`` lists
the sessions this phone has paused (``paused_projects``, 0.1.19).
Since 0.1.49 a phone may also mute a session, or the whole computer, for itself
(``notify_mute``, kept per phone token): two people linked to one computer as owners are
one owner to the pause, so it cannot spare one of them the other's sessions. A muted
phone is pushed nothing from that session, whoever started the turn, and its live
sockets receive the events with ``quiet: true``. The other phones are not affected.
A command a phone wrote is stored and forwarded with ``via: "phone"``, which, like the
sender fields, only the relay writes.

Abuse limits (the ``Abuse limits`` constants): incoming frames are capped in size
and per-connection rate, a socket must say hello within a deadline, history
responses are capped in rows and bytes, each computer has a stored-bytes quota
and a push budget, and registrations and sockets are budgeted per client address.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import sys
import time
import uuid
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import Protocol

import aiosqlite
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState

from aaw_core.transport.base import COMMAND_TTL_DAYS, EVENT_TTL_DAYS, PROTO_VERSION, RateLimiter

log = logging.getLogger("aaw_core.relay")


def _short(token: str) -> str:
    """The first characters of a stored token hash, enough to match rows in the store;
    the raw token itself is never logged."""
    return token[:8]


_SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
  token TEXT PRIMARY KEY, computer_id TEXT NOT NULL, role TEXT NOT NULL,
  computer_name TEXT DEFAULT '', platform TEXT DEFAULT '', push_token TEXT DEFAULT '',
  last_seen INTEGER DEFAULT 0, scope TEXT DEFAULT '', label_enc TEXT DEFAULT '', created INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS devices_computer ON devices(computer_id, role);
CREATE TABLE IF NOT EXISTS events (
  id TEXT NOT NULL, computer_id TEXT NOT NULL, project_id TEXT NOT NULL,
  seq INTEGER NOT NULL, ts INTEGER NOT NULL, type TEXT NOT NULL, payload TEXT NOT NULL,
  expires_at INTEGER NOT NULL,
  PRIMARY KEY (computer_id, id));
CREATE INDEX IF NOT EXISTS events_stream ON events(computer_id, project_id, seq);
CREATE TABLE IF NOT EXISTS seqs (
  computer_id TEXT NOT NULL, project_id TEXT NOT NULL, last_seq INTEGER NOT NULL,
  PRIMARY KEY (computer_id, project_id));
CREATE TABLE IF NOT EXISTS cursors (
  token TEXT NOT NULL, computer_id TEXT NOT NULL, project_id TEXT NOT NULL, last_ack_seq INTEGER NOT NULL,
  PRIMARY KEY (token, computer_id, project_id));
CREATE TABLE IF NOT EXISTS commands (
  id TEXT NOT NULL, computer_id TEXT NOT NULL, project_id TEXT NOT NULL, ts INTEGER NOT NULL,
  doc TEXT NOT NULL, consumed INTEGER NOT NULL DEFAULT 0, expires_at INTEGER NOT NULL,
  PRIMARY KEY (computer_id, id));
CREATE INDEX IF NOT EXISTS commands_open ON commands(computer_id, consumed);
CREATE TABLE IF NOT EXISTS projects (
  computer_id TEXT NOT NULL, project_id TEXT NOT NULL, doc TEXT NOT NULL,
  PRIMARY KEY (computer_id, project_id));
CREATE TABLE IF NOT EXISTS computers (computer_id TEXT PRIMARY KEY, doc TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pauses (
  token TEXT NOT NULL, computer_id TEXT NOT NULL, project_id TEXT NOT NULL,
  PRIMARY KEY (token, project_id));
CREATE TABLE IF NOT EXISTS mutes (
  token TEXT NOT NULL, computer_id TEXT NOT NULL, project_id TEXT NOT NULL,
  PRIMARY KEY (token, project_id));
"""

# The store's on-disk format. 2 hashes the device and cursor tokens at rest; a relay
# older than the store refuses to start (better a loud stop than every token silently
# rejected), and the migration leaves a snapshot next to the store for a clean rollback.
STORE_VERSION = 4  # 2: hashed tokens; 3: keys scoped by computer, plaintext purged; 4: guest scopes


SHARE_ID_LEN = 16  # the prefix of a guest token's hash that names it to the owner's phone


def _token_hash(token: str) -> str:
    """What the store keeps instead of the token: its SHA-256 hex. Tokens are random
    256-bit values, so the hash is not brute-forceable and needs no salt; a stolen
    store or backup no longer contains usable credentials."""
    return hashlib.sha256(token.encode()).hexdigest()


def _is_token_hash(value: str) -> bool:
    return len(value) == 64 and all(c in "0123456789abcdef" for c in value)


# A mute of the whole computer is kept under this session id: no session can have it,
# since a session's id is never empty.
WHOLE_COMPUTER = ""

# The project fields a phone may set; everything else on the document is the computer's.
PHONE_STATE_FIELDS = {"auto_approve", "pending_message"}

# The frames a session-scoped guest may send, each checked against its project_id.
GUEST_SESSION_FRAMES = frozenset({"subscribe", "ack", "history", "commands", "command", "command_update",
                                  "command_delete", "project", "state", "notify_pause", "notify_mute"})

# The requests a guest may make (0.1.16). Each reaches the computer under its own kind,
# `guest_<kind>`, with `scope`, the guest's session: an engine older than 0.1.16 does not
# know the kind and answers `unknown_request`, so it can never serve a guest the whole
# computer by ignoring a field it has not heard of.
GUEST_REQUEST_KINDS = frozenset({"fs_browse", "fs_fetch", "fs_attach"})
GUEST_REQUEST_PREFIX = "guest_"
GUEST_REQUEST_TTL_S = 120.0          # how long a guest's request waits for its response frames
GUEST_REQUESTS_OPEN_MAX = 64         # per guest socket; the oldest is forgotten past that

# Who sent a command (0.1.16). The relay writes these, never a phone: a guest's command
# carries its share id, the label its owner gave it and its platform; the owner's carry none.
SENDER_FIELDS = ("from", "from_label_enc", "from_platform")
# The same for a message a guest queued behind an open dialog (the project document).
PENDING_SENDER_FIELDS = ("pending_from", "pending_from_label_enc", "pending_from_platform")
# What a phone may not say about a command: who sent it, and that a phone did (0.1.18).
RELAY_COMMAND_FIELDS = (*SENDER_FIELDS, "via")

# Whose turn it is (0.1.18), for a phone that paused a shared session's notifications:
# a guest's share id, OWNER_TURN for the owner (a phone of theirs, or the computer's
# keyboard and tools), EVERYONES_TURN for an empty feed.
OWNER_TURN = "owner"
EVERYONES_TURN = ""


def _turn_identity(token: str, scope: str) -> str:
    """Who a phone token is in a session's turns: its share id as a guest, else the owner."""
    return token[:SHARE_ID_LEN] if scope else OWNER_TURN

# ── Abuse limits ─────────────────────────────────────────────────────────────
# The relay is internet-facing and registration is trust on first use, so every limit
# here bounds what one client can cost: memory (frame size, history), disk (stored
# bytes), FCM quota (pushes), and sockets (per-address caps). Generous for real use.
WS_MAX_SIZE = 1024 * 1024            # largest incoming frame; passed to uvicorn by __main__
HELLO_TIMEOUT_S = 10.0               # a socket must say hello within this or is closed
SEND_TIMEOUT_S = 5.0                 # a peer that cannot take a frame in this long is dropped
WS_PING_INTERVAL_S = 20.0            # server pings; a socket that answers none in WS_PING_TIMEOUT_S
WS_PING_TIMEOUT_S = 60.0             # is closed by uvicorn: a dead one is reaped within ~80 s, a
                                     # starved-but-alive daemon on a loaded Mac is not (seen 2026-10-23)
HISTORY_MAX_EVENTS = 1000            # hard cap on one history response, whatever the client asks
HISTORY_MAX_BYTES = 8 * 1024 * 1024  # and on its payload bytes (newest events win)
FRAMES_PER_MINUTE = 1200             # per-connection budget for incoming frames
HUB_FRAMES_PER_MINUTE = 12000        # for the one socket that carries a whole computer (hello `hub`):
                                     # every session's daemon and every hook send through it
ACKS_PER_MINUTE = 12000              # acks have their own budget and never close the socket: the apps
                                     # up to 2.19 ack every event, so a catch-up alone passed 1200
REPLAY_MAX_EVENTS = 500              # a subscribe replays the newest this many; history holds the rest
STORED_BYTES_MAX = 64 * 1024 * 1024  # event payload plus command document bytes retained per computer
PROJECTS_MAX = 500                   # project documents per computer
DOC_MAX_BYTES = 512 * 1024           # one project or computer document, merged
COMMANDS_OPEN_MAX = 500              # unconsumed commands per computer; the rest is refused
PUSHES_PER_MINUTE = 20               # per computer, mirroring the client-side contract
PAIRING_CODE_TTL_S = 30 * 60         # an owner's pairing code nobody scanned stops working after this
REGISTRATIONS_PER_HOUR = 10          # new computer tokens per client address
CONNECTIONS_PER_ADDR = 100           # concurrent sockets per client address. Every session's daemon holds
                                     # one and every hook run opens one, so a home with two busy
                                     # computers stood at 35 of the former 40 (2026-12-20)
REBIND_IDLE_DAYS = 30                # a new token may claim a computer_id only this long after
                                     # its old token was last seen (a wiped reinstall), never live
MAX_FIELD_LEN = {"token": 128, "phone_token": 128, "computer_id": 64, "computer_name": 200,
                 "platform": 32, "push_token": 512, "project_id": 256, "event_id": 128,
                 "guest_token": 128, "share_id": 32, "label_enc": 512}


def _bad_str(value, kind: str, *, required: bool = True) -> bool:
    """True when a client-supplied identifier is missing, not a string, or too long."""
    if value is None or value == "":
        return required
    return not isinstance(value, str) or len(value) > MAX_FIELD_LEN[kind]


def _unsafe_project_id(value) -> bool:
    """A project id is a file name on the computer (its mirror document, its daemon's pid
    and log files): never one that names another folder. The engine mints ids from
    [A-Za-z0-9_-]; this refuses only what could leave the folder, so older ids pass."""
    if value is None or value == "":
        return False  # the handlers that need one check for it themselves
    return (not isinstance(value, str) or len(value) > MAX_FIELD_LEN["project_id"] or value.startswith(".")
            or any(c in value for c in "/\\") or any(ord(c) < 32 for c in value))

# How long a live phone socket gets to ack an event before the phone is pushed anyway. A
# socket whose app was killed from the switcher (no clean close) or whose network is gone
# still accepts a send at the OS level; only the ack proves the phone saw the event.
ACK_WAIT_S = 4.0


PUSHABLE_LEVELS = frozenset({"success", "error", "warning"})


def pushes(event: dict) -> bool:
    """Whether an event wakes a phone: questions always, notifications at success, error and
    warning, nothing else (messages and prompts only fill the feed)."""
    kind = event.get("type")
    if kind == "question":
        return True
    return kind == "notification" and (event.get("payload") or {}).get("level") in PUSHABLE_LEVELS


class StalePushToken(Exception):
    """The push service no longer knows this token; the relay forgets it."""

    def __init__(self, push_token: str):
        super().__init__(push_token)
        self.push_token = push_token


class PushSender(Protocol):
    """Wake a phone whose app is closed. Content-free: the relay hands over only an
    already-encrypted preview and routing ids. Raises ``StalePushToken`` for a token
    the push service rejects for good; ``aaw_core.relay.push_fcm`` is the FCM one."""

    async def notify(self, *, push_token: str, platform: str, computer_id: str, project_id: str,
                     event: dict) -> None: ...


class NullPushSender:
    async def notify(self, **kwargs) -> None:
        return None


@dataclass
class _AckWaiter:
    """One forwarded event, until every live phone acks it or the wait runs out."""

    seq: int
    expected: set[str]
    acked: set[str] = field(default_factory=set)
    done: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class Conn:
    ws: WebSocket
    token: str
    role: str
    computer_id: str
    scope: str = ""  # a guest phone: the one project_id it may see; "" for everything
    # A computer socket's `serves` from its hello: True answers phone requests (the
    # supervisor), False does not (a daemon, a hook), None never said (an engine before 0.1.35).
    serves: bool | None = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex)  # one token may hold several sockets
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    frames: RateLimiter = field(default_factory=lambda: RateLimiter(FRAMES_PER_MINUTE, 60))
    frames_per_minute: int = 0  # a hub socket's budget, said in its welcome so that it can pace itself under it
    acks: RateLimiter = field(default_factory=lambda: RateLimiter(ACKS_PER_MINUTE, 60))

    async def send(self, frame: dict) -> None:
        async with self.send_lock:
            await self.ws.send_text(json.dumps(frame))


def _now_s() -> int:
    return int(time.time())


LOOPBACK = ("127.0.0.1", "::1")


def _local_request(request) -> bool:
    """A request made on the relay's own machine, not passed on by a proxy."""
    host = request.client.host if request.client else ""
    return host in LOOPBACK and "x-forwarded-for" not in request.headers


def _sees(conn: Conn, frame: dict) -> bool:
    """Whether a frame may reach this socket: everything for a full peer; for a guest, its
    own session's frames and the computer document. A `response` to another phone's
    request never reaches a guest (a folder listing is encrypted, but the guest holds the
    key), nor does a `project_delete` or `clear_events` of another session."""
    scope = getattr(conn, "scope", "")
    if not scope:
        return True
    if frame.get("type") == "computer":
        return True
    return frame.get("project_id") == scope


class Relay:
    def __init__(self, db_path: str, push: PushSender | None = None):
        self.db_path = db_path
        # A guest's request in flight: the id the relay forwarded it under -> (the guest's
        # socket id, the guest's own req, the kind it asked for, when it lapses).
        self._guest_requests: dict[str, tuple[str, str, str, float]] = {}
        self.push: PushSender = push or NullPushSender()
        self.db: aiosqlite.Connection | None = None
        self.write_lock = asyncio.Lock()
        # Held across a document's read, merge and write (0.1.32). Without it two merges
        # of one document (the daemon's status and a phone's auto_approve, in the same
        # moment) each read the old document and the second write lost the first's field.
        self.merge_lock = asyncio.Lock()
        self.live: dict[str, dict[str, Conn]] = {}  # computer_id -> connection id -> Conn
        # An owner's request in flight: (computer, req) -> (the asking socket's id, when it lapses).
        self._owner_requests: dict[tuple[str, str], tuple[str, float]] = {}
        self._ack_waiters: dict[tuple[str, str], list[_AckWaiter]] = {}  # (computer, project) -> events in flight
        self._tasks: set[asyncio.Task] = set()
        self._push_tail: dict[str, asyncio.Task] = {}  # the last push queued per computer
        self._conns_per_addr: dict[str, int] = {}
        self._reg_limiters: dict[str, RateLimiter] = {}    # client address -> new-computer budget
        self._push_limiters: dict[str, RateLimiter] = {}   # computer_id -> push budget
        self._stored_bytes: dict[str, int] = {}            # computer_id -> cached SUM(payload)

    # ── lifecycle ─────────────────────────────────────────────────────────────

    def stats(self) -> dict:
        """The live connections, counted (``GET /stats`` on the relay's own machine).
        ``computers`` have a socket open (``supervisor`` sockets: one per running engine;
        the rest are session daemons and hooks). ``phones`` counts phone links: a phone
        linked to two computers holds two tokens and counts twice; ``guests`` the same for
        shared-session guests."""
        computers, phones, guests = set(), set(), set()
        sockets = {"computer": 0, "supervisor": 0, "phone": 0, "guest": 0}
        for computer_id, conns in self.live.items():
            for conn in conns.values():
                if conn.role == "computer":
                    computers.add(computer_id)
                    sockets["computer"] += 1
                    sockets["supervisor"] += 1 if conn.serves else 0
                elif conn.scope:
                    guests.add(conn.token)
                    sockets["guest"] += 1
                else:
                    phones.add(conn.token)
                    sockets["phone"] += 1
        return {"computers": len(computers), "phones": len(phones), "guests": len(guests), "sockets": sockets,
                "at": _now_s()}

    async def startup(self) -> None:
        self.db = await aiosqlite.connect(self.db_path)
        self.db.row_factory = aiosqlite.Row
        await self.db.execute("PRAGMA journal_mode=WAL")
        await self.db.executescript(_SCHEMA)
        await self.db.commit()
        await self._migrate_store()

    async def _migrate_store(self) -> None:
        """Bring the store to STORE_VERSION, or refuse to serve a newer store.

        Each step runs once, after a snapshot copy (``<db>.pre-v<N>``) so a rollback to
        the previous relay restores the snapshot instead of locking every client out:
        version 2 hashes the plaintext device and cursor tokens; version 3 scopes event
        and command keys by computer and purges the plaintext that used to ride next
        to encrypted fields."""
        row = await self._fetchone("SELECT value FROM meta WHERE key='store_version'")
        found = int(row["value"]) if row is not None else 1
        if found > STORE_VERSION:
            raise RuntimeError(
                f"the store {self.db_path} is version {found}, newer than this relay"
                f" (version {STORE_VERSION}); run the newer relay, or restore the"
                f" snapshot it left next to the store")
        if found == STORE_VERSION:
            return
        self._snapshot_store()
        if found < 2:
            await self._migrate_hash_tokens()
        if found < 3:
            await self._migrate_scope_keys_and_purge_plaintext()
        if found < 4:
            await self._migrate_guest_columns()
        await self.db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('store_version', ?)",
                              (str(STORE_VERSION),))
        await self.db.commit()

    async def _migrate_hash_tokens(self) -> None:
        rows = await self._fetchall("SELECT token FROM devices")
        legacy = [r["token"] for r in rows if not _is_token_hash(r["token"])]
        for table in ("devices", "cursors"):
            for r in await self._fetchall(f"SELECT DISTINCT token FROM {table}"):
                if not _is_token_hash(r["token"]):
                    await self.db.execute(f"UPDATE {table} SET token=? WHERE token=?",
                                          (_token_hash(r["token"]), r["token"]))
        log.info("store migration: %d device tokens hashed", len(legacy))

    async def _migrate_scope_keys_and_purge_plaintext(self) -> None:
        """Review of 2026-10-23, R01 and R03. Event and command ids were the whole primary
        key, so a computer writing another computer's id replaced that row; the keys are
        now (computer_id, id). And documents were stored as sent, with the plaintext
        prompt, answer, or option list next to its encrypted copy; those copies go."""
        for table, columns in (
            ("events", "id, computer_id, project_id, seq, ts, type, payload, expires_at"),
            ("commands", "id, computer_id, project_id, ts, doc, consumed, expires_at"),
        ):
            await self.db.execute(f"ALTER TABLE {table} RENAME TO {table}_v2")
            await self.db.executescript(_SCHEMA)  # the scoped tables, fresh
            await self.db.execute(f"INSERT OR REPLACE INTO {table}({columns}) SELECT {columns} FROM {table}_v2")
            await self.db.execute(f"DROP TABLE {table}_v2")
        purged = 0
        for r in await self._fetchall("SELECT computer_id, id, doc FROM commands"):
            doc = json.loads(r["doc"])
            payload = doc.get("payload") or {}
            changed = False
            if payload.get("args_enc") and payload.get("args"):
                payload["args"] = ""
                changed = True
            if payload.get("answer_enc") and payload.get("answer"):
                payload["answer"] = ""
                changed = True
            if changed:
                purged += 1
                await self.db.execute("UPDATE commands SET doc=? WHERE computer_id=? AND id=?",
                                      (json.dumps(doc), r["computer_id"], r["id"]))
        for r in await self._fetchall("SELECT computer_id, id, payload FROM events WHERE type='question'"):
            payload = json.loads(r["payload"])
            if payload.get("options_enc") and payload.get("options"):
                del payload["options"]
                purged += 1
                await self.db.execute("UPDATE events SET payload=? WHERE computer_id=? AND id=?",
                                      (json.dumps(payload), r["computer_id"], r["id"]))
        log.info("store migration: keys scoped by computer; plaintext purged from %d documents", purged)

    async def _migrate_guest_columns(self) -> None:
        """Version 4 (0.1.13): the device columns for a guest token scoped to one session.
        ``executescript(_SCHEMA)`` leaves an existing table alone, so they are added here."""
        for column, decl in (("scope", "TEXT DEFAULT ''"), ("label_enc", "TEXT DEFAULT ''"),
                             ("created", "INTEGER DEFAULT 0")):
            with suppress(Exception):  # already there on a store created by this version's schema
                await self.db.execute(f"ALTER TABLE devices ADD COLUMN {column} {decl}")
        log.info("store migration: guest scope columns added to devices")

    def _snapshot_store(self) -> None:
        """A consistent copy of the store next to it, taken once before a migration."""
        if self.db_path == ":memory:" or not os.path.exists(self.db_path):
            return
        target = f"{self.db_path}.pre-v{STORE_VERSION}"
        src = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        try:
            dst = sqlite3.connect(target)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        os.chmod(target, 0o600)
        log.info("store snapshot for rollback: %s", target)

    async def shutdown(self) -> None:
        if self.db is not None:
            await self.db.close()
            self.db = None

    # ── helpers ───────────────────────────────────────────────────────────────

    async def _fetchone(self, sql: str, params: tuple = ()):
        async with self.db.execute(sql, params) as cur:
            return await cur.fetchone()

    async def _fetchall(self, sql: str, params: tuple = ()):
        async with self.db.execute(sql, params) as cur:
            return await cur.fetchall()

    async def _exec(self, sql: str, params: tuple = ()) -> None:
        async with self.write_lock:
            await self.db.execute(sql, params)
            await self.db.commit()

    def _peers(self, computer_id: str, *, exclude: str | None = None, role: str | None = None,
               frame: dict | None = None) -> list[Conn]:
        return [c for t, c in self.live.get(computer_id, {}).items()
                if t != exclude and (role is None or c.role == role) and (frame is None or _sees(c, frame))]

    async def _forward(self, computer_id: str, frame: dict, *, exclude: str | None = None,
                       role: str | None = None) -> int:
        """Send a frame to every live peer of a computer at once; the count that took it.

        Peers are sent to concurrently and each send has a deadline. A computer socket
        that died without a close (the Mac app killed its supervisor; the kernel buffer
        filled and nothing drained it) used to block the loop, and every phone request to
        that computer waited for minutes until the socket timed out on its own (seen
        2026-10-20). Now the dead peer costs one SEND_TIMEOUT_S, once, and is dropped."""
        peers = self._peers(computer_id, exclude=exclude, role=role, frame=frame)
        if not peers:
            return 0
        results = await asyncio.gather(*(self._send_to(conn, frame) for conn in peers))
        return sum(results)

    async def _send_to(self, conn: Conn, frame: dict) -> int:
        try:
            await asyncio.wait_for(conn.send(frame), SEND_TIMEOUT_S)
            return 1
        except TimeoutError:
            log.warning("dropping a %s socket for %s: no progress in %.0fs", conn.role, conn.computer_id,
                        SEND_TIMEOUT_S)
            self.live.get(conn.computer_id, {}).pop(conn.id, None)
            with suppress(Exception):  # the socket is dead; closing it is best effort
                await asyncio.wait_for(conn.ws.close(), 1.0)
            return 0
        except (WebSocketDisconnect, RuntimeError, OSError):
            return 0

    @staticmethod
    def _pairing_code_lapsed(row) -> bool:
        """An owner's phone token that no phone ever connected with, PAIRING_CODE_TTL_S after
        it was shown. A guest's invitation travels by message and may wait; a token from
        before 0.1.35 has no `created` and is left alone."""
        return (not row["scope"] and not row["last_seen"] and bool(row["created"])
                and _now_s() - row["created"] > PAIRING_CODE_TTL_S)

    async def _cleanup(self) -> None:
        now = _now_s()
        await self._exec(
            "DELETE FROM devices WHERE role='phone' AND scope='' AND last_seen=0 AND created>0 AND created<?",
            (now - PAIRING_CODE_TTL_S,))
        await self._exec("DELETE FROM events WHERE expires_at < ?", (now,))
        await self._exec("DELETE FROM commands WHERE expires_at < ?", (now,))
        self._stored_bytes.clear()

    @staticmethod
    def _client_addr(ws: WebSocket) -> str:
        """The client address as nginx saw it (X-Forwarded-For), else the socket peer."""
        forwarded = ws.headers.get("x-forwarded-for", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
        return ws.client.host if ws.client else "?"

    async def _stored_for(self, computer_id: str) -> int:
        """Bytes this computer keeps on the relay: event payloads, command and project documents."""
        cached = self._stored_bytes.get(computer_id)
        if cached is None:
            events = await self._fetchone(
                "SELECT COALESCE(SUM(LENGTH(payload)), 0) AS n FROM events WHERE computer_id=?", (computer_id,))
            commands = await self._fetchone(
                "SELECT COALESCE(SUM(LENGTH(doc)), 0) AS n FROM commands WHERE computer_id=?", (computer_id,))
            projects = await self._fetchone(
                "SELECT COALESCE(SUM(LENGTH(doc)), 0) AS n FROM projects WHERE computer_id=?", (computer_id,))
            cached = int(events["n"]) + int(commands["n"]) + int(projects["n"])
            self._stored_bytes[computer_id] = cached
        return cached

    async def _over_quota(self, computer_id: str, more: int) -> bool:
        """True when `more` bytes would take the computer past STORED_BYTES_MAX; the cache
        only grows between cleanups, so a recount happens before an actual refusal."""
        stored = await self._stored_for(computer_id)
        if stored + more > STORED_BYTES_MAX:
            self._stored_bytes.pop(computer_id, None)
            stored = await self._stored_for(computer_id)
            if stored + more > STORED_BYTES_MAX:
                return True
        self._stored_bytes[computer_id] = stored + more
        return False

    # ── connection handling ───────────────────────────────────────────────────

    async def handle(self, ws: WebSocket) -> None:
        await ws.accept()
        addr = self._client_addr(ws)
        if self._conns_per_addr.get(addr, 0) >= CONNECTIONS_PER_ADDR:
            log.warning("connection refused: %s holds too many sockets", addr)
            await self._error(ws, "too many connections")
            return
        self._conns_per_addr[addr] = self._conns_per_addr.get(addr, 0) + 1
        conn: Conn | None = None
        try:
            hello = json.loads(await asyncio.wait_for(ws.receive_text(), HELLO_TIMEOUT_S))
            conn = await self._hello(ws, hello, addr)
            if conn is None:
                return
            self.live.setdefault(conn.computer_id, {})[conn.id] = conn
            welcome = {"type": "welcome", "computer_id": conn.computer_id, "proto": PROTO_VERSION}
            if conn.frames_per_minute:  # only to the socket that asked as a hub: every other welcome is as it was
                welcome["frames_per_minute"] = conn.frames_per_minute
            if conn.scope:
                welcome["scope"] = conn.scope
            await conn.send(welcome)
            if conn.role == "computer":
                await self._cleanup()
                await self._replay_commands(conn)
            while True:
                frame = json.loads(await ws.receive_text())
                if isinstance(frame, dict) and frame.get("type") == "ack":
                    if conn.acks.allow():
                        await self._dispatch(conn, frame)
                    continue
                if not conn.frames.allow():
                    log.warning("connection closed: %s %s over the frame budget", conn.role, conn.computer_id)
                    await self._error(ws, "rate limited")
                    return
                await self._dispatch(conn, frame)
        except TimeoutError:
            await self._error(ws, "hello timeout")
        except WebSocketDisconnect:
            pass
        except RuntimeError:
            # Another task's send (a fan-out to the phones) failed on this socket and
            # Starlette marked it closed; the next read or send here raises RuntimeError
            # (WebSocketDisconnected in newer Starlette), not WebSocketDisconnect. The
            # client is gone either way. Any other RuntimeError is a bug and goes on.
            if ws.application_state != WebSocketState.DISCONNECTED:
                raise
        except (ValueError, KeyError, TypeError) as e:
            log.warning("bad frame from %s: %r", addr, e)
            await self._error(ws, "bad frame")
        finally:
            count = self._conns_per_addr.get(addr, 1) - 1
            if count > 0:
                self._conns_per_addr[addr] = count
            else:
                self._conns_per_addr.pop(addr, None)
            if conn is not None:
                self.live.get(conn.computer_id, {}).pop(conn.id, None)
                await self._exec("UPDATE devices SET last_seen=? WHERE token=?", (_now_s(), conn.token))

    async def _error(self, ws: WebSocket, message: str) -> None:
        try:
            await ws.send_text(json.dumps({"type": "error", "message": message}))
            await ws.close(code=4000)
        except (WebSocketDisconnect, RuntimeError, OSError):
            pass

    async def _hello(self, ws: WebSocket, hello: dict, addr: str) -> Conn | None:
        if hello.get("type") != "hello":
            await self._error(ws, "expected hello")
            return None
        role, token = hello.get("role"), hello.get("token")
        if role not in ("computer", "phone") or _bad_str(token, "token"):
            await self._error(ws, "hello needs role and token")
            return None
        if (_bad_str(hello.get("computer_name"), "computer_name", required=False)
                or _bad_str(hello.get("platform"), "platform", required=False)
                or _bad_str(hello.get("push_token"), "push_token", required=False)):
            await self._error(ws, "invalid hello")
            return None
        token = _token_hash(token)  # the raw token never touches the store or the logs
        row = await self._fetchone(
            "SELECT computer_id, role, scope, created, last_seen FROM devices WHERE token=?", (token,))
        if role == "computer":
            computer_id = hello.get("computer_id")
            if _bad_str(computer_id, "computer_id"):
                await self._error(ws, "computer hello needs computer_id")
                return None
            if row is None:
                refused = await self._refuse_registration(computer_id, addr)
                if refused:
                    log.warning("computer hello refused (%s): %s from %s", refused, computer_id, addr)
                    await self._error(ws, "unauthorized")
                    return None
                # Trust on first use: the token binds to this computer_id from now on.
                await self._exec(
                    "INSERT INTO devices(token, computer_id, role, computer_name, last_seen) VALUES(?,?,?,?,?)",
                    (token, computer_id, "computer", hello.get("computer_name", ""), _now_s()))
                log.info("computer %s (%s) registered, token %s", computer_id, hello.get("computer_name", ""),
                         _short(token))
            elif row["computer_id"] != computer_id or row["role"] != "computer":
                log.warning("computer hello refused: token %s is bound elsewhere", _short(token))
                await self._error(ws, "unauthorized")
                return None
            else:
                await self._exec("UPDATE devices SET computer_name=?, last_seen=? WHERE token=?",
                                 (hello.get("computer_name", ""), _now_s(), token))
                log.info("computer %s (%s) connected", computer_id, hello.get("computer_name", ""))
            serves = hello.get("serves") if isinstance(hello.get("serves"), bool) else None
            conn = Conn(ws=ws, token=token, role="computer", computer_id=computer_id, serves=serves)
            if hello.get("hub") is True:
                conn.frames = RateLimiter(HUB_FRAMES_PER_MINUTE, 60)
                conn.frames_per_minute = HUB_FRAMES_PER_MINUTE
            return conn
        if row is None or row["role"] != "phone":
            log.warning("phone hello refused: unknown token %s", _short(token))
            await self._error(ws, "unknown phone token; pair with the computer's QR code")
            return None
        if self._pairing_code_lapsed(row):
            # A code on a screen share, in a photo or in terminal scrollback used to work
            # for good. One that paired a phone keeps working; one nobody used does not.
            await self._exec("DELETE FROM devices WHERE token=?", (token,))
            log.warning("phone hello refused: pairing code %s was never used and has lapsed", _short(token))
            await self._error(ws, "this pairing code has expired; show a new one on the computer")
            return None
        # A hello without a push token keeps the stored one: an app often connects before its
        # push token is ready, and wiping it would leave the phone unreachable once it goes to
        # the background. A push token is dropped only on unlink (forget_phone) or when the
        # push service reports it dead.
        push_token = hello.get("push_token") or ""
        if push_token:
            await self._exec("UPDATE devices SET platform=?, push_token=?, last_seen=? WHERE token=?",
                             (hello.get("platform", ""), push_token, _now_s(), token))
            push_state = "yes"
        else:
            await self._exec("UPDATE devices SET platform=?, last_seen=? WHERE token=?",
                             (hello.get("platform", ""), _now_s(), token))
            kept = await self._fetchone("SELECT push_token FROM devices WHERE token=?", (token,))
            push_state = "kept" if kept and kept["push_token"] else "no"
        scope = row["scope"] or ""
        log.info("phone %s (%s, push %s) connected to computer %s%s", _short(token), hello.get("platform") or "?",
                 push_state, row["computer_id"], f" as a guest of {scope}" if scope else "")
        return Conn(ws=ws, token=token, role="phone", computer_id=row["computer_id"], scope=scope)

    async def _refuse_registration(self, computer_id: str, addr: str) -> str:
        """Why a fresh token may not register this computer_id, or "" when it may.

        A computer_id that is live or was recently seen belongs to its current token: a new
        token for it would be a takeover, since the id travels in the QR code and in push
        payloads. A reinstall wipes token and id together, so the only honest rebind is an
        id whose old token has been idle for a long time. New registrations are also
        budgeted per client address, so registration spam cannot grow the store."""
        limiter = self._reg_limiters.setdefault(addr, RateLimiter(REGISTRATIONS_PER_HOUR, 3600))
        if len(self._reg_limiters) > 10_000:  # a bounded map, not a leak
            self._reg_limiters.clear()
        if not limiter.allow():
            return "registration budget"
        holder = await self._fetchone(
            "SELECT token, last_seen FROM devices WHERE computer_id=? AND role='computer'", (computer_id,))
        if holder is None:
            return ""
        if any(c.role == "computer" for c in self.live.get(computer_id, {}).values()):
            return "computer_id is live under another token"
        if holder["last_seen"] > _now_s() - REBIND_IDLE_DAYS * 86400:
            return "computer_id recently seen under another token"
        await self._exec("DELETE FROM devices WHERE token=?", (holder["token"],))
        log.info("computer %s rebound: old token %s idle beyond %d days",
                 computer_id, _short(holder["token"]), REBIND_IDLE_DAYS)
        return ""

    async def _replay_commands(self, conn: Conn) -> None:
        rows = await self._fetchall(
            "SELECT project_id, doc FROM commands WHERE computer_id=? AND consumed=0 ORDER BY ts",
            (conn.computer_id,))
        for r in rows:
            await conn.send({"type": "command", "project_id": r["project_id"], "command": json.loads(r["doc"])})

    # ── dispatch ──────────────────────────────────────────────────────────────

    async def _dispatch(self, conn: Conn, frame: dict) -> None:
        kind = frame.get("type")
        handler = {
            "ping": self._on_ping, "register_phone": self._on_register_phone, "event": self._on_event,
            "state": self._on_state, "computer": self._on_computer, "command": self._on_command,
            "command_update": self._on_command_update, "command_delete": self._on_command_delete,
            "subscribe": self._on_subscribe, "ack": self._on_ack, "history": self._on_history,
            "commands": self._on_commands, "project": self._on_project, "clear_events": self._on_clear_events,
            "projects": self._on_projects, "request": self._on_request, "response": self._on_response,
            "project_delete": self._on_project_delete, "forget_phone": self._on_forget_phone,
            "share": self._on_share, "shares": self._on_shares, "revoke_share": self._on_revoke_share,
            "notify_pause": self._on_notify_pause,
            "notify_mute": self._on_notify_mute,
        }.get(kind)
        if handler is None:
            # With its `req`, so a client asking a relay older than itself learns at once.
            await conn.send({"type": "error", "message": f"unknown frame type {kind!r}", "req": frame.get("req")})
            return
        if _unsafe_project_id(frame.get("project_id")):
            await conn.send({"type": "error", "message": "invalid project id", "req": frame.get("req")})
            return
        if conn.scope and not self._guest_may(conn, kind, frame):
            await conn.send({"type": "error", "message": "not allowed for a shared session", "req": frame.get("req")})
            return
        await handler(conn, frame)

    @staticmethod
    def _guest_may(conn: Conn, kind: str, frame: dict) -> bool:
        """What a session-scoped guest may send: its own session's frames, the computer
        document, pings, its own unlink, and the file requests the computer fences to the
        shared folder (GUEST_REQUEST_KINDS). Never a request that starts or stops a
        session, a `project_delete`, or the sharing frames."""
        if kind in ("ping", "forget_phone", "computer", "projects"):
            return True
        if kind == "request":
            return isinstance(frame.get("kind"), str) and frame["kind"] in GUEST_REQUEST_KINDS
        if kind == "notify_pause" and frame.get("project_id") is None:
            return True  # its own list of paused sessions: at most its one session
        if kind == "notify_mute" and frame.get("project_id") is None:
            # Its own list, at most its one session; the whole computer is not a guest's to mute.
            return frame.get("computer") is None and frame.get("muted") is None
        if kind in GUEST_SESSION_FRAMES:
            return frame.get("project_id") == conn.scope
        return False

    async def _on_ping(self, conn: Conn, frame: dict) -> None:
        # A pong says that everything this socket sent before the ping is done, and that
        # includes the pushes it caused: they are sent beside the frame loop now, so the
        # ping waits for them. No client of ours sends this frame (they keep a socket alive
        # with WebSocket pings); it is the barrier of a test or of a careful third party.
        tail = self._push_tail.get(conn.computer_id)
        if tail is not None:
            await asyncio.wait({tail})
        await conn.send({"type": "pong"})

    async def _on_register_phone(self, conn: Conn, frame: dict) -> None:
        if conn.role != "computer":
            return
        token = frame["phone_token"]
        if _bad_str(token, "phone_token"):
            await conn.send({"type": "error", "message": "invalid phone token"})
            return
        token = _token_hash(token)
        await self._exec(
            "INSERT OR REPLACE INTO devices(token, computer_id, role, last_seen, created) VALUES(?,?,?,?,?)",
            (token, conn.computer_id, "phone", 0, _now_s()))
        log.info("computer %s registered phone token %s (QR shown)", conn.computer_id, _short(token))

    async def _on_event(self, conn: Conn, frame: dict) -> None:
        if conn.role != "computer":
            return
        project_id, event = frame["project_id"], frame["event"]
        if _bad_str(project_id, "project_id") or _bad_str(event.get("id"), "event_id"):
            await conn.send({"type": "error", "message": "invalid event"})
            return
        payload_json = json.dumps(event.get("payload") or {})
        if await self._over_quota(conn.computer_id, len(payload_json)):
            log.warning("event refused: computer %s is over its storage quota", conn.computer_id)
            await conn.send({"type": "error", "message": "storage quota exceeded"})
            return
        async with self.write_lock:
            row = await self._fetchone("SELECT last_seq FROM seqs WHERE computer_id=? AND project_id=?",
                                       (conn.computer_id, project_id))
            seq = (row["last_seq"] if row else 0) + 1
            await self.db.execute(
                "INSERT OR REPLACE INTO seqs(computer_id, project_id, last_seq) VALUES(?,?,?)",
                (conn.computer_id, project_id, seq))
            await self.db.execute(
                "INSERT OR REPLACE INTO events(id, computer_id, project_id, seq, ts, type, payload, expires_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (event["id"], conn.computer_id, project_id, seq, int(event.get("ts", 0)), event.get("type", ""),
                 payload_json, _now_s() + EVENT_TTL_DAYS * 86400))
            await self.db.commit()
        out = {"type": "event", "project_id": project_id, "seq": seq, "event": event}
        if not pushes(event):
            await self._forward(conn.computer_id, out, role="phone")
            return
        # A phone that paused this session is not told about somebody else's turn: no
        # push, and its live sockets get the event marked quiet (no banner from the app).
        quiet = await self._quiet_tokens(conn.computer_id, project_id)
        peers = self._peers(conn.computer_id, role="phone", frame=out)
        await asyncio.gather(*(self._send_to(c, {**out, "quiet": True} if c.token in quiet else out)
                               for c in peers))
        live_tokens = {c.token for c in peers if c.token not in quiet}
        if not live_tokens:
            self._push_in_order(conn.computer_id, self._push(conn.computer_id, project_id, event, quiet=quiet))
            return
        task = asyncio.create_task(
            self._push_unless_acked(conn.computer_id, project_id, seq, event, live_tokens, quiet))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _push_in_order(self, computer_id: str, push) -> None:
        """Send a push without holding up the socket it came in on. A push is an HTTPS call
        per device, half a second measured, and it was awaited inside the frame loop: the
        frames behind it waited, which was one hook's own state write while every hook had
        its socket, and is every session of the computer now that one socket carries them
        all (a hub). The pushes of one computer still go out one after another, in order."""
        before = self._push_tail.get(computer_id)

        async def run() -> None:
            if before is not None:
                await asyncio.wait({before})
            try:
                await push
            except Exception:  # nobody awaits this task: a failed push must leave a trace
                log.exception("push failed for computer %s", computer_id)

        task = asyncio.create_task(run())
        self._push_tail[computer_id] = task
        self._tasks.add(task)

        def done(finished: asyncio.Task) -> None:
            self._tasks.discard(finished)
            if self._push_tail.get(computer_id) is finished:
                del self._push_tail[computer_id]

        task.add_done_callback(done)

    async def _turn_starter(self, computer_id: str, project_id: str, before_seq: int | None = None) -> str:
        """Whose turn the session is in: who sent the last prompt in its feed (an answer
        to a question starts no turn). ``before_seq`` asks about an older event."""
        row = await self._fetchone(
            "SELECT payload FROM events WHERE computer_id=? AND project_id=? AND type='message'"
            " AND seq<? AND json_extract(payload,'$.role')='user'"
            " AND json_extract(payload,'$.question_id') IS NULL ORDER BY seq DESC LIMIT 1",
            (computer_id, project_id, before_seq if before_seq is not None else 1 << 62))
        if row is None:
            return EVERYONES_TURN
        prompt = json.loads(row["payload"])
        command_id = prompt.get("command_id")
        command = None
        if isinstance(command_id, str) and command_id:
            found = await self._fetchone("SELECT doc FROM commands WHERE id=? AND computer_id=?",
                                         (command_id, computer_id))
            command = json.loads(found["doc"]) if found else None
        # A scheduled prompt is the turn of whoever scheduled it, like any prompt (0.1.35:
        # until then it was nobody's and rang every phone, paused or not).
        sender = prompt.get("from") or (command or {}).get("from")
        if isinstance(sender, str) and sender:
            return sender
        # Not a guest's: the owner's, from a phone of theirs or at the computer itself
        # (typed into the terminal, `aaw send`, the Mac's Session Feed).
        return OWNER_TURN

    async def _quiet_tokens(self, computer_id: str, project_id: str, before_seq: int | None = None) -> set[str]:
        """The phone tokens that are not to be notified of this session's current turn:
        those that muted the session or the computer, whoever's turn it is, and those that
        paused the session, minus whoever started the turn (none of the paused for a turn
        that is nobody's, an empty feed)."""
        muted = {r["token"] for r in await self._fetchall(
            "SELECT token FROM mutes WHERE computer_id=? AND project_id IN (?, ?)",
            (computer_id, project_id, WHOLE_COMPUTER))}
        rows = await self._fetchall(
            "SELECT p.token, d.scope FROM pauses p JOIN devices d ON d.token=p.token"
            " WHERE p.computer_id=? AND p.project_id=?", (computer_id, project_id))
        if not rows:
            return muted
        starter = await self._turn_starter(computer_id, project_id, before_seq)
        if starter == EVERYONES_TURN:
            return muted
        return muted | {r["token"] for r in rows if _turn_identity(r["token"], r["scope"]) != starter}

    async def _push_unless_acked(self, computer_id: str, project_id: str, seq: int, event: dict,
                                 live_tokens: set[str], quiet: set[str] = frozenset()) -> None:
        """Wait for the live phones to ack the event; push everyone who did not."""
        waiter = _AckWaiter(seq=seq, expected=live_tokens)
        key = (computer_id, project_id)
        self._ack_waiters.setdefault(key, []).append(waiter)
        try:
            await asyncio.wait_for(waiter.done.wait(), ACK_WAIT_S)
        except TimeoutError:
            pass
        finally:
            waiters = self._ack_waiters.get(key, [])
            if waiter in waiters:
                waiters.remove(waiter)
            if not waiters:
                self._ack_waiters.pop(key, None)
        await self._push(computer_id, project_id, event, skip_tokens=waiter.acked, quiet=quiet)

    async def _push(self, computer_id: str, project_id: str, event: dict,
                    skip_tokens: set[str] = frozenset(), quiet: set[str] = frozenset()) -> None:
        # A permission question under auto_approve is answered on the computer within a
        # second; waking the phone for it would only ring for nothing. A "choice" question
        # (custom options) always needs a person, so it pushes regardless.
        payload = event.get("payload") or {}
        if event.get("type") == "question" and (payload.get("kind") or "permission") != "choice":
            row = await self._fetchone("SELECT doc FROM projects WHERE computer_id=? AND project_id=?",
                                       (computer_id, project_id))
            if row is not None and json.loads(row["doc"]).get("auto_approve") is True:
                return
        limiter = self._push_limiters.setdefault(computer_id, RateLimiter(PUSHES_PER_MINUTE, 60))
        if not limiter.allow():
            log.warning("push suppressed for computer %s: over the push budget", computer_id)
            return
        rows = await self._fetchall(
            "SELECT token, push_token, platform FROM devices WHERE computer_id=? AND role='phone'"
            " AND push_token<>'' AND (scope='' OR scope=?)",
            (computer_id, project_id))
        # One phone may hold several tokens (one per scan), all with its one push token: one
        # push per phone, and none at all when any of its tokens acked the event on screen.
        on_screen = {r["push_token"] for r in rows if r["token"] in skip_tokens}
        # The same for a pause: it is the phone's, whichever of its tokens set it.
        paused = {r["push_token"] for r in rows if r["token"] in quiet}
        pushed: set[str] = set()
        what = f"{event.get('type', '')} {payload.get('level') or payload.get('kind') or ''}".strip()
        for r in rows:
            if r["push_token"] in paused:
                log.info("push skipped for phone %s (paused, somebody else's turn): %s in %s", _short(r["token"]),
                         what, project_id)
                continue
            if r["token"] in skip_tokens or r["push_token"] in on_screen:
                # this phone acked the event: it is on screen
                log.info("push skipped for phone %s (acked on screen): %s in %s", _short(r["token"]), what, project_id)
                continue
            if r["push_token"] in pushed:
                continue
            pushed.add(r["push_token"])
            try:
                await self.push.notify(push_token=r["push_token"], platform=r["platform"],
                                       computer_id=computer_id, project_id=project_id, event=event)
                log.info("push sent to phone %s (%s): %s in %s", _short(r["token"]), r["platform"] or "?",
                         what, project_id)
            except StalePushToken as stale:
                await self._exec("UPDATE devices SET push_token='' WHERE push_token=?", (stale.push_token,))
                print("[relay] push token no longer registered; forgotten", file=sys.stderr, flush=True)
            except Exception as e:  # noqa: BLE001 - a push failure must never break routing
                print(f"[relay] push failed: {e}", file=sys.stderr, flush=True)

    async def _merge_doc(self, table: str, key_sql: str, key: tuple, fields: dict, insert_sql: str) -> dict | None:
        """Merge `fields` into a stored document; None when the result may not be stored.

        Documents used to sit outside every limit: a registered computer could add project
        rows of a megabyte each without end. One document is capped, a computer's project
        documents are counted, and their bytes count toward its storage quota."""
        async with self.merge_lock:
            row = await self._fetchone(f"SELECT doc FROM {table} WHERE {key_sql}", key)
            doc = json.loads(row["doc"]) if row else {}
            doc.update(fields)
            doc_json = json.dumps(doc)
            growth = len(doc_json) - (len(row["doc"]) if row else 0)
            if growth > 0:
                if len(doc_json) > DOC_MAX_BYTES:
                    return None
                if table == "projects":
                    if row is None:
                        count = await self._fetchone("SELECT COUNT(*) AS n FROM projects WHERE computer_id=?",
                                                     (key[0],))
                        if int(count["n"]) >= PROJECTS_MAX:
                            return None
                    if await self._over_quota(key[0], growth):
                        return None
            await self._exec(insert_sql, (*key, doc_json))
            return doc

    async def _on_state(self, conn: Conn, frame: dict) -> None:
        """A project document merge. The computer writes anything; a phone only the fields
        that are its own to set (the daemon reads them back with `project`)."""
        project_id, fields = frame["project_id"], frame.get("fields") or {}
        if conn.role == "phone":
            fields = {k: v for k, v in fields.items() if k in PHONE_STATE_FIELDS}
            if not fields:
                return
            if "pending_message" in fields:  # who queued it, for the echo once it is typed
                fields.update(await self._sender(conn, PENDING_SENDER_FIELDS))
        if await self._merge_doc(
                "projects", "computer_id=? AND project_id=?", (conn.computer_id, project_id), fields,
                "INSERT OR REPLACE INTO projects(computer_id, project_id, doc) VALUES(?,?,?)") is None:
            await conn.send({"type": "error", "message": "storage quota exceeded"})
            return
        await self._forward(conn.computer_id, {"type": "state", "project_id": project_id, "fields": fields},
                            exclude=conn.id, role="phone")

    async def _on_computer(self, conn: Conn, frame: dict) -> None:
        """From the computer: a merge into its document. From a phone (with `req`): a read."""
        if conn.role == "phone":
            row = await self._fetchone("SELECT doc FROM computers WHERE computer_id=?", (conn.computer_id,))
            await conn.send({"type": "computer", "req": frame.get("req"),
                             "fields": json.loads(row["doc"]) if row else {}})
            return
        fields = frame.get("fields") or {}
        if await self._merge_doc("computers", "computer_id=?", (conn.computer_id,), fields,
                                 "INSERT OR REPLACE INTO computers(computer_id, doc) VALUES(?,?)") is None:
            await conn.send({"type": "error", "message": "storage quota exceeded"})
            return
        await self._forward(conn.computer_id, {"type": "computer", "fields": fields}, role="phone")

    async def _on_forget_phone(self, conn: Conn, frame: dict) -> None:
        """The phone unlinked (or removed this computer): forget its token and push token, so
        no push reaches it again and the token cannot reconnect."""
        if conn.role != "phone":
            return
        async with self.write_lock:
            for table in ("devices", "cursors", "pauses", "mutes"):
                await self.db.execute(f"DELETE FROM {table} WHERE token=?", (conn.token,))
            await self.db.commit()
        log.info("phone %s forgotten by its own request (unlink), computer %s", _short(conn.token), conn.computer_id)
        await conn.send({"type": "forgotten", "req": frame.get("req")})

    async def _on_share(self, conn: Conn, frame: dict) -> None:
        """The owner's phone invites a guest to one session: it minted the token (and put it,
        with the key and this session's id, in a QR for the guest) and registers it here,
        scoped. The computer is not involved; an unscoped phone already holds everything."""
        if conn.role != "phone":
            return
        project_id, token, label = frame["project_id"], frame["guest_token"], frame.get("label_enc") or ""
        if _bad_str(project_id, "project_id") or _bad_str(token, "guest_token") or _bad_str(label, "label_enc",
                                                                                               required=False):
            await conn.send({"type": "error", "message": "invalid share", "req": frame.get("req")})
            return
        token = _token_hash(token)
        taken = await self._fetchone("SELECT 1 FROM devices WHERE token=?", (token,))
        if taken is not None:
            await conn.send({"type": "error", "message": "invalid share", "req": frame.get("req")})
            return
        await self._exec(
            "INSERT INTO devices(token, computer_id, role, scope, label_enc, created, last_seen) VALUES(?,?,?,?,?,?,?)",
            (token, conn.computer_id, "phone", project_id, label, _now_s(), 0))
        log.info("phone %s shared session %s of computer %s with guest token %s", _short(conn.token), project_id,
                 conn.computer_id, _short(token))
        await self._send_shares(conn, frame.get("req"), project_id)

    async def _on_shares(self, conn: Conn, frame: dict) -> None:
        """One session's guests, or every guest on the computer when `project_id` is absent
        (the owner's overview of what is shared)."""
        if conn.role != "phone":
            return
        await self._send_shares(conn, frame.get("req"), frame.get("project_id"))

    async def _on_revoke_share(self, conn: Conn, frame: dict) -> None:
        """Drop a guest: its token, its cursors and its live sockets. The guest keeps the key
        for whatever it already fetched; rotation is a later feature."""
        if conn.role != "phone":
            return
        project_id, share_id = frame["project_id"], frame["share_id"]
        if _bad_str(project_id, "project_id") or _bad_str(share_id, "share_id"):
            await conn.send({"type": "error", "message": "invalid share", "req": frame.get("req")})
            return
        rows = await self._fetchall(
            "SELECT token FROM devices WHERE computer_id=? AND role='phone' AND scope=? AND substr(token,1,?)=?",
            (conn.computer_id, project_id, len(share_id), share_id))
        for r in rows:
            async with self.write_lock:
                for table in ("devices", "cursors", "pauses", "mutes"):
                    await self.db.execute(f"DELETE FROM {table} WHERE token=?", (r["token"],))
                await self.db.commit()
            for peer in [c for c in self.live.get(conn.computer_id, {}).values() if c.token == r["token"]]:
                self.live.get(conn.computer_id, {}).pop(peer.id, None)
                await self._error(peer.ws, "access revoked")
            log.info("guest %s of session %s revoked by phone %s", _short(r["token"]), project_id, _short(conn.token))
        await self._send_shares(conn, frame.get("req"), project_id)

    async def _send_shares(self, conn: Conn, req, project_id: str | None) -> None:
        if project_id is None:
            rows = await self._fetchall(
                "SELECT token, scope, label_enc, platform, created, last_seen FROM devices"
                " WHERE computer_id=? AND role='phone' AND scope<>'' ORDER BY scope, created",
                (conn.computer_id,))
        else:
            rows = await self._fetchall(
                "SELECT token, scope, label_enc, platform, created, last_seen FROM devices"
                " WHERE computer_id=? AND role='phone' AND scope=? ORDER BY created",
                (conn.computer_id, project_id))
        reply = {"type": "shares", "req": req,
                 "shares": [{"id": r["token"][:SHARE_ID_LEN], "project_id": r["scope"],
                             "label_enc": r["label_enc"] or "", "platform": r["platform"] or "",
                             "created": r["created"] or 0, "last_seen": r["last_seen"] or 0} for r in rows]}
        if project_id is not None:
            reply["project_id"] = project_id
        await conn.send(reply)

    async def _on_notify_mute(self, conn: Conn, frame: dict) -> None:
        """A phone mutes, unmutes or reads its own mute for one session or for the whole
        computer: while muted it is notified of nothing from there, its own turns included.
        Kept per token, so it is this phone's alone and lasts until it unmutes."""
        if conn.role != "phone":
            return
        project_id, computer, muted = frame.get("project_id"), frame.get("computer"), frame.get("muted")
        req = frame.get("req")
        if project_id is None and computer is None and muted is None:
            rows = await self._fetchall("SELECT project_id FROM mutes WHERE token=? AND computer_id=?"
                                        " ORDER BY project_id", (conn.token, conn.computer_id))
            ids = [r["project_id"] for r in rows]
            await conn.send({"type": "notify_mute", "req": req, "computer": WHOLE_COMPUTER in ids,
                             "muted_projects": [i for i in ids if i != WHOLE_COMPUTER]})
            return
        whole = computer is True
        if ((computer is not None and (not whole or project_id is not None))
                or (not whole and _bad_str(project_id, "project_id"))
                or not (muted is None or isinstance(muted, bool))):
            await conn.send({"type": "error", "message": "invalid mute", "req": req})
            return
        key = (conn.token, conn.computer_id, WHOLE_COMPUTER if whole else project_id)
        if muted is True:
            await self._exec("INSERT OR REPLACE INTO mutes(token, computer_id, project_id) VALUES(?,?,?)", key)
        elif muted is False:
            await self._exec("DELETE FROM mutes WHERE token=? AND computer_id=? AND project_id=?", key)
        if muted is not None:
            log.info("phone %s %s %s", _short(conn.token), "muted" if muted else "unmuted",
                     "the computer" if whole else f"session {project_id}")
        row = await self._fetchone("SELECT 1 FROM mutes WHERE token=? AND computer_id=? AND project_id=?", key)
        reply = {"type": "notify_mute", "req": req, "muted": row is not None}
        if whole:
            reply["computer"] = True
        else:
            reply["project_id"] = project_id
        await conn.send(reply)

    async def _on_notify_pause(self, conn: Conn, frame: dict) -> None:
        """A phone pauses, resumes or reads its own pause for one session: while paused it
        is notified only of the turns it started itself (and of those nobody on a phone
        started). Kept per token, so it is this phone's alone and lasts until it resumes."""
        if conn.role != "phone":
            return
        project_id, paused = frame.get("project_id"), frame.get("paused")
        if project_id is None and paused is None:
            # Every session this phone has paused, for the marks in its list of sessions.
            rows = await self._fetchall("SELECT project_id FROM pauses WHERE token=? AND computer_id=?"
                                        " ORDER BY project_id", (conn.token, conn.computer_id))
            await conn.send({"type": "notify_pause", "req": frame.get("req"),
                             "paused_projects": [r["project_id"] for r in rows]})
            return
        if _bad_str(project_id, "project_id") or not (paused is None or isinstance(paused, bool)):
            await conn.send({"type": "error", "message": "invalid pause", "req": frame.get("req")})
            return
        key = (conn.token, conn.computer_id, project_id)
        if paused is True:
            await self._exec("INSERT OR REPLACE INTO pauses(token, computer_id, project_id) VALUES(?,?,?)", key)
        elif paused is False:
            await self._exec("DELETE FROM pauses WHERE token=? AND computer_id=? AND project_id=?", key)
        if paused is not None:
            log.info("phone %s %s the notifications of session %s", _short(conn.token),
                     "paused" if paused else "resumed", project_id)
        row = await self._fetchone("SELECT 1 FROM pauses WHERE token=? AND computer_id=? AND project_id=?", key)
        await conn.send({"type": "notify_pause", "req": frame.get("req"), "project_id": project_id,
                         "paused": row is not None})

    async def _on_project_delete(self, conn: Conn, frame: dict) -> None:
        """Forget a session: its document, feed, commands and cursors (the phone's "remove")."""
        project_id = frame["project_id"]
        async with self.write_lock:
            for table in ("projects", "events", "commands", "cursors", "seqs", "pauses", "mutes"):
                await self.db.execute(f"DELETE FROM {table} WHERE computer_id=? AND project_id=?",
                                      (conn.computer_id, project_id))
            await self.db.commit()
        self._stored_bytes.pop(conn.computer_id, None)
        await self._forward(conn.computer_id, {"type": "project_delete", "project_id": project_id}, exclude=conn.id)

    async def _sender(self, conn: Conn, names: tuple[str, str, str] = SENDER_FIELDS) -> dict:
        """The sender fields for something this socket wrote: a guest's share id, label
        and platform; for the owner's phone the same fields emptied, so a merge clears
        whatever a guest left there. The relay knows the token behind the socket, so a
        guest cannot pose as the owner or as another guest."""
        who, label, platform = names
        if not conn.scope:
            return {who: "", label: "", platform: ""}
        row = await self._fetchone("SELECT label_enc, platform FROM devices WHERE token=?", (conn.token,))
        return {who: conn.token[:SHARE_ID_LEN], label: (row["label_enc"] or "") if row else "",
                platform: (row["platform"] or "") if row else ""}

    async def _on_command(self, conn: Conn, frame: dict) -> None:
        project_id, doc = frame["project_id"], frame["command"]
        if _bad_str(project_id, "project_id") or _bad_str(doc.get("id"), "event_id"):
            await conn.send({"type": "error", "message": "invalid command"})
            return
        if conn.role == "phone":
            # What a phone claims about the sender is dropped; a guest's command is stamped,
            # and every phone's is marked as a phone's (whose turn it starts, 0.1.18).
            doc = {k: v for k, v in doc.items() if k not in RELAY_COMMAND_FIELDS}
            doc["via"] = "phone"
            if conn.scope:
                doc.update({k: v for k, v in (await self._sender(conn)).items() if v})
        doc_json = json.dumps(doc)
        # Commands share the computer's storage budget (review R02: they had none, and a
        # registered computer could fill the relay's disk with them), and only so many
        # may wait unconsumed.
        open_row = await self._fetchone("SELECT COUNT(*) AS n FROM commands WHERE computer_id=? AND consumed=0",
                                        (conn.computer_id,))
        if int(open_row["n"]) >= COMMANDS_OPEN_MAX or await self._over_quota(conn.computer_id, len(doc_json)):
            log.warning("command refused: computer %s is over its storage quota", conn.computer_id)
            await conn.send({"type": "error", "message": "storage quota exceeded"})
            return
        await self._exec(
            "INSERT OR REPLACE INTO commands(id, computer_id, project_id, ts, doc, consumed, expires_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (doc["id"], conn.computer_id, project_id, int(doc.get("ts", 0)), doc_json,
             1 if doc.get("consumed") else 0, _now_s() + COMMAND_TTL_DAYS * 86400))
        await self._forward(conn.computer_id, {"type": "command", "project_id": project_id, "command": doc},
                            exclude=conn.id)

    async def _on_command_update(self, conn: Conn, frame: dict) -> None:
        project_id, command_id, fields = frame["project_id"], frame["command_id"], frame.get("fields") or {}
        row = await self._fetchone("SELECT doc, project_id FROM commands WHERE id=? AND computer_id=?",
                                   (command_id, conn.computer_id))
        if row is None or (conn.scope and row["project_id"] != conn.scope):
            return
        if conn.role == "phone":
            # The sender follows whoever last wrote the prompt itself: a guest who edits a
            # queued prompt becomes its sender, the owner editing a guest's takes it back,
            # and a change of time or status leaves the sender alone.
            fields = {k: v for k, v in fields.items() if k not in RELAY_COMMAND_FIELDS}
            if "payload" in fields:
                fields.update(await self._sender(conn))
        doc = json.loads(row["doc"])
        doc.update(fields)
        doc_json = json.dumps(doc)
        growth = len(doc_json) - len(row["doc"])
        if growth > 0 and await self._over_quota(conn.computer_id, growth):
            await conn.send({"type": "error", "message": "storage quota exceeded"})
            return
        await self._exec("UPDATE commands SET doc=?, consumed=? WHERE id=? AND computer_id=?",
                         (doc_json, 1 if doc.get("consumed") else 0, command_id, conn.computer_id))
        await self._forward(conn.computer_id, {"type": "command_update", "project_id": project_id,
                                               "command_id": command_id, "fields": fields}, exclude=conn.id)

    async def _on_command_delete(self, conn: Conn, frame: dict) -> None:
        project_id, command_id = frame["project_id"], frame["command_id"]
        if conn.scope:
            await self._exec("DELETE FROM commands WHERE id=? AND computer_id=? AND project_id=?",
                             (command_id, conn.computer_id, conn.scope))
        else:
            await self._exec("DELETE FROM commands WHERE id=? AND computer_id=?", (command_id, conn.computer_id))
        await self._forward(conn.computer_id, {"type": "command_delete", "project_id": project_id,
                                               "command_id": command_id}, exclude=conn.id)

    async def _on_subscribe(self, conn: Conn, frame: dict) -> None:
        if conn.role != "phone":
            return
        project_id = frame["project_id"]
        cur = await self._fetchone(
            "SELECT last_ack_seq FROM cursors WHERE token=? AND computer_id=? AND project_id=?",
            (conn.token, conn.computer_id, project_id))
        after = cur["last_ack_seq"] if cur else 0
        # The newest REPLAY_MAX_EVENTS only. A phone linked a minute ago has no cursor, and
        # was sent the whole retained feed (3,505 events, 2026-12-08); the apps load older
        # events through `history` anyway.
        rows = await self._fetchall(
            "SELECT id, seq, ts, type, payload FROM events WHERE computer_id=? AND project_id=? AND seq>?"
            " ORDER BY seq DESC LIMIT ?",
            (conn.computer_id, project_id, after, REPLAY_MAX_EVENTS))
        for r in reversed(rows):
            out = {"type": "event", "project_id": project_id, "seq": r["seq"],
                   "event": {"id": r["id"], "type": r["type"], "ts": r["ts"], "payload": json.loads(r["payload"])}}
            # An event this phone missed is replayed as quietly as it would have arrived.
            if pushes(out["event"]) and conn.token in await self._quiet_tokens(conn.computer_id, project_id,
                                                                              before_seq=r["seq"]):
                out["quiet"] = True
            await conn.send(out)

    async def _on_ack(self, conn: Conn, frame: dict) -> None:
        if conn.role != "phone":
            return
        project_id, seq = frame["project_id"], int(frame["seq"])
        # The cursor only moves forward: acks sent one task each can arrive out of order,
        # and a lower one used to bring back events the phone already had.
        await self._exec(
            "INSERT INTO cursors(token, computer_id, project_id, last_ack_seq) VALUES(?,?,?,?)"
            " ON CONFLICT(token, computer_id, project_id)"
            " DO UPDATE SET last_ack_seq = MAX(last_ack_seq, excluded.last_ack_seq)",
            (conn.token, conn.computer_id, project_id, seq))
        for waiter in self._ack_waiters.get((conn.computer_id, project_id), []):
            if waiter.seq <= seq:
                waiter.acked.add(conn.token)
                if waiter.expected <= waiter.acked:
                    waiter.done.set()

    async def _on_history(self, conn: Conn, frame: dict) -> None:
        project_id, limit = frame["project_id"], int(frame.get("limit") or 0)
        limit = HISTORY_MAX_EVENTS if limit <= 0 else min(limit, HISTORY_MAX_EVENTS)
        rows = await self._fetchall(
            "SELECT id, ts, type, payload FROM events WHERE computer_id=? AND project_id=?"
            " ORDER BY seq DESC LIMIT ?",
            (conn.computer_id, project_id, limit))
        picked, budget = [], HISTORY_MAX_BYTES
        for r in rows:  # newest first; the byte budget drops the oldest when it bites
            budget -= len(r["payload"])
            if budget < 0 and picked:
                break
            picked.append(r)
        picked.reverse()
        await conn.send({"type": "history", "req": frame.get("req"), "project_id": project_id,
                         "events": [{"id": r["id"], "type": r["type"], "ts": r["ts"],
                                     "payload": json.loads(r["payload"])} for r in picked]})

    async def _on_commands(self, conn: Conn, frame: dict) -> None:
        project_id = frame["project_id"]
        rows = await self._fetchall(
            "SELECT doc FROM commands WHERE computer_id=? AND project_id=? AND consumed=0 ORDER BY ts",
            (conn.computer_id, project_id))
        await conn.send({"type": "commands", "req": frame.get("req"), "project_id": project_id,
                         "commands": [json.loads(r["doc"]) for r in rows]})

    async def _on_project(self, conn: Conn, frame: dict) -> None:
        """The merged project document (status, auto_approve, pending_question_id, ...)."""
        project_id = frame["project_id"]
        row = await self._fetchone("SELECT doc FROM projects WHERE computer_id=? AND project_id=?",
                                   (conn.computer_id, project_id))
        await conn.send({"type": "project", "req": frame.get("req"), "project_id": project_id,
                         "fields": json.loads(row["doc"]) if row else {}})

    async def _on_projects(self, conn: Conn, frame: dict) -> None:
        """Every project document of this computer, keyed by project id (the supervisor's
        registry of sessions, live and stopped)."""
        if conn.scope:
            rows = await self._fetchall("SELECT project_id, doc FROM projects WHERE computer_id=? AND project_id=?",
                                        (conn.computer_id, conn.scope))
        else:
            rows = await self._fetchall("SELECT project_id, doc FROM projects WHERE computer_id=?",
                                        (conn.computer_id,))
        await conn.send({"type": "projects", "req": frame.get("req"),
                         "projects": {r["project_id"]: json.loads(r["doc"]) for r in rows}})

    async def _on_request(self, conn: Conn, frame: dict) -> None:
        """A phone asks the computer for something only the computer can do. Live-only:
        with no socket that answers requests (see `_forward_request`) the relay answers on
        its behalf, so the phone does not wait on a request nobody will see. A supervisor
        that is connected but does not answer still costs the phone its own timeout.

        A guest's request (a file request; `_guest_may` refused the rest) is forwarded as
        `guest_<kind>` with `scope` and under an id of the relay's own, so its response
        returns to that guest alone and a guest cannot aim at another phone's request id."""
        if conn.role != "phone":
            return
        req, kind = frame.get("req"), frame.get("kind")
        out = {"type": "request", "req": req, "kind": kind, "payload": frame.get("payload") or {}}
        if conn.scope:
            out["req"] = self._track_guest_request(conn, req, kind)
            out["kind"], out["scope"] = GUEST_REQUEST_PREFIX + kind, conn.scope
        elif isinstance(req, str) and req:
            self._track_owner_request(conn, req)
        if await self._forward_request(conn.computer_id, out) == 0:
            self._guest_requests.pop(out["req"], None)
            self._owner_requests.pop((conn.computer_id, req) if isinstance(req, str) else None, None)
            await conn.send({"type": "response", "req": req, "kind": kind, "payload": {"error": "offline"}})

    async def _forward_request(self, computer_id: str, frame: dict) -> int:
        """Hand a phone request to the sockets that answer it; the count that took it.

        Every session daemon and every hook of a computer holds a computer socket too, and
        none of them answers. A request used to go to all of them, so while the supervisor's
        own socket was down (a Mac swapping hard, 2026-12-08) the request still "reached"
        the computer, nobody answered, and the phone waited out its timeout. A computer
        whose supervisor says `serves` gets its requests on that socket alone, and `offline`
        at once when it is not connected. One that never said it (an engine before 0.1.35)
        gets every computer socket, as before.

        What the live sockets said in their own hellos decides, nothing remembered: an
        engine put back to an older version is served the old way from its next connect.
        Two supervisors (a reconnect overlapping the socket it replaces) would both
        answer, so the newest one alone is asked."""
        peers = self._peers(computer_id, role="computer")
        serving = [c for c in peers if c.serves is True]
        for conn in reversed(serving):
            if await self._send_to(conn, frame):
                return 1
        if any(c.serves is None for c in peers):
            return await self._forward(computer_id, frame, role="computer")
        return 0

    def _track_owner_request(self, conn: Conn, req: str) -> None:
        """Remember which phone asked, so the answer (a file part can be 0.7 MB) goes to
        that phone and not to every phone of the owner."""
        now = time.monotonic()
        if len(self._owner_requests) > 4096:
            for key in [k for k, v in self._owner_requests.items() if v[1] < now]:
                del self._owner_requests[key]
        self._owner_requests[(conn.computer_id, req)] = (conn.id, now + GUEST_REQUEST_TTL_S)

    def _track_guest_request(self, conn: Conn, req, kind: str) -> str:
        now = time.monotonic()
        for key in [k for k, v in self._guest_requests.items() if v[3] < now]:
            del self._guest_requests[key]
        mine = [k for k, v in self._guest_requests.items() if v[0] == conn.id]
        for key in mine[:max(0, len(mine) + 1 - GUEST_REQUESTS_OPEN_MAX)]:
            del self._guest_requests[key]
        relay_req = "g-" + uuid.uuid4().hex
        self._guest_requests[relay_req] = (conn.id, req, kind, now + GUEST_REQUEST_TTL_S)
        return relay_req

    async def _on_response(self, conn: Conn, frame: dict) -> None:
        if conn.role != "computer":
            return
        payload = frame.get("payload") or {}
        tracked = self._guest_requests.get(frame.get("req") or "")
        if tracked is not None:
            # A guest's answer goes to the socket that asked, under the id and kind it
            # used. A file may arrive as several frames, so the entry stays until it lapses.
            conn_id, req, kind, _ = tracked
            self._guest_requests[frame["req"]] = (conn_id, req, kind, time.monotonic() + GUEST_REQUEST_TTL_S)
            guest = self.live.get(conn.computer_id, {}).get(conn_id)
            if guest is not None:
                await self._send_to(guest, {"type": "response", "req": req, "kind": kind, "payload": payload})
            return
        out = {"type": "response", "req": frame.get("req"), "kind": frame.get("kind"), "payload": payload}
        asked = self._owner_requests.get((conn.computer_id, frame.get("req") or ""))
        if asked is not None and asked[1] >= time.monotonic():
            self._owner_requests[(conn.computer_id, frame["req"])] = (asked[0], time.monotonic() + GUEST_REQUEST_TTL_S)
            phone = self.live.get(conn.computer_id, {}).get(asked[0])
            if phone is not None:
                await self._send_to(phone, out)
            return
        await self._forward(conn.computer_id, out, role="phone")

    async def _on_clear_events(self, conn: Conn, frame: dict) -> None:
        """Wipe a project's retained feed (the user ran /clear); sequence numbers start over."""
        if conn.role != "computer":
            return
        project_id = frame["project_id"]
        async with self.write_lock:
            for table in ("events", "cursors", "seqs"):
                await self.db.execute(f"DELETE FROM {table} WHERE computer_id=? AND project_id=?",
                                      (conn.computer_id, project_id))
            await self.db.commit()
        self._stored_bytes.pop(conn.computer_id, None)
        await self._forward(conn.computer_id, {"type": "clear_events", "project_id": project_id}, role="phone")


def create_app(db_path: str, push: PushSender | None = None) -> Starlette:
    relay = Relay(db_path, push)

    async def healthz(request):
        return JSONResponse({"ok": True})

    async def stats(request):
        # Who is connected right now, for the operator on the relay's own machine. The
        # public site proxies only /v1/ws and /healthz; a request that came through a proxy
        # (it names the client in X-Forwarded-For) or from another machine gets a 404.
        if not _local_request(request):
            return JSONResponse({"error": "not found"}, status_code=404)
        return JSONResponse(relay.stats())

    @asynccontextmanager
    async def lifespan(app: Starlette):
        await relay.startup()
        try:
            yield
        finally:
            await relay.shutdown()

    app = Starlette(
        routes=[Route("/healthz", healthz), Route("/stats", stats), WebSocketRoute("/v1/ws", relay.handle)],
        lifespan=lifespan,
    )
    app.state.relay = relay
    return app
