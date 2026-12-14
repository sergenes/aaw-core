"""The relay transport: one outbound WebSocket from the computer to a relay.

The daemon is single-threaded and synchronous, so this transport runs the socket on
a background thread with its own asyncio loop and exposes the same synchronous
method names as the original Firestore transport (``write_event``,
``poll_commands``, ``mark_command_done``, ``set_project_status``, ...), so the
daemon and hooks port with minimal change.

Outbound documents are queued and survive a disconnect (they flush after the
reconnect). Inbound commands are kept in an in-memory inbox; the relay re-sends
every unconsumed command on each connect, so nothing is lost across restarts.
Everything sensitive is encrypted before it leaves this process (see
``transport.base``); the relay only ever sees ciphertext and routing metadata.
"""

from __future__ import annotations

import asyncio
import json
import queue
import secrets
import shutil
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import Future
from pathlib import Path

import websockets

from aaw_core.encryption import is_encrypted
from aaw_core.host import state
from aaw_core.transport.base import (
    PROTO_VERSION,
    PUSHABLE_NOTIFICATION_LEVELS,
    LocalLog,
    RateLimiter,
    command_text,
    decrypt_event_entry,
    decrypt_field,
    encrypt_field,
    make_command,
    make_event,
    now_ms,
    select_deliverable,
    sender_of,
)
from aaw_core.transport.level2 import (
    OWNER,
    PLAIN_PROJECT_FIELDS,
    TRUSTED_PROJECT_FIELDS,
    Guests,
    Level2,
    Trust,
)

_REQUEST_TIMEOUT = 15.0
# Questions whose text is kept so the answer's echo can quote it, and how much of it.
QUESTIONS_REMEMBERED = 32
QUESTION_QUOTE_MAX = 2000
_RECONNECT_MIN = 1.0
_RECONNECT_MAX = 30.0
# A loaded Mac (load average over 80 was measured with an IDE indexing) starves these
# daemons for seconds at a time. The library's defaults, a 10 s handshake and a 20 s ping
# answer, then churn: 1,725 "timed out during opening handshake" lines in one Mac's logs,
# and twenty minutes to reconnect after a wake. These give a slow host room; the relay
# side reaps a truly dead socket on its own schedule (WS_PING_TIMEOUT_S there).
_OPEN_TIMEOUT = 30.0
_PING_INTERVAL = 20.0
_PING_TIMEOUT = 60.0
# A request the relay did not answer may mean the socket is dead while the system still
# calls it open (2026-11-21: every socket of one Mac died at once, the Mac awake, and the
# phones saw no heartbeat for 80 s, the ping interval plus its timeout). So an unanswered
# request asks at once with a ping of its own and drops the socket when that gets no pong.
# A slow host or a slow relay still answers a ping, so this does not bring back the churn
# the wide limits above ended.
_PROBE_TIMEOUT = 10.0
_CLOSE_TIMEOUT = 3.0  # a dead socket answers no close frame either


class NotDelivered(Exception):
    """A command written to the relay is not there: the reason, for the user."""


def new_token() -> str:
    """An opaque routing token (not an encryption key)."""
    return secrets.token_urlsafe(32)


class RelayTransport:
    def __init__(self, *, relay_url: str, token: str, computer_id: str, project_id: str,
                 sessions_dir: Path, computer_name: str = "", enc_key: str | None = None,
                 announces_name: bool = True, serves_requests: bool = False, level: int = 1):
        self.relay_url = relay_url
        self.token = token
        self.computer_id = computer_id
        self.computer_name = computer_name
        # Only one process may write the computer's name into its document: the supervisor.
        # Session daemons heartbeat too, and ten of them each resolving the name on their own
        # (one under load fell back to the hostname) had the phones flip between
        # "Serge's m1 MacBook Pro" and "Serges-m1-MacBook-Pro" with every heartbeat.
        self.announces_name = announces_name
        # Only the supervisor answers phone requests (a folder listing, a file, a start). It
        # says so in its hello, and the relay sends requests to its socket alone; the other
        # sockets of this computer (session daemons, hooks) never see them.
        self.serves_requests = serves_requests
        self.project_id = project_id
        self._enc_key = enc_key
        # Protocol 2 (docs/protocol.2.md): every document is sealed at this edge, and what
        # the relay hands over is accepted only when it opens. None at level 1.
        self._l2 = Level2(enc_key, computer_id, sessions_dir) if level == 2 and enc_key else None
        self._sessions_dir = sessions_dir
        self._trust = Trust(sessions_dir, project_id) if self._l2 else None
        self._republished: object = None  # the auto-approve last written back this connection
        self._log = LocalLog(sessions_dir, project_id)
        self._mirror_dir = state.mirror_dir(sessions_dir.parent)  # <state dir>/projects, for a local GUI
        self._question_id: str | None = None
        self._questions: dict[str, str] = {}  # question event id -> its text, for the answer's echo
        self._notif_limiter = RateLimiter(max_events=20, window_seconds=60)
        self._sched_last: tuple | None = None
        self._sched_list_last: list | None = None

        self._lock = threading.Lock()
        self._inbox: dict[str, dict] = {}  # unconsumed commands for this project, by id
        self._refusals = 0  # error frames the relay has answered with
        self._last_refusal = ""
        self._written: dict[str, int] = {}  # command id -> the refusals counted before it was written
        self._pending: dict[str, Future] = {}  # request id -> reply future
        self.requests: queue.Queue[dict] = queue.Queue()  # phone requests for the supervisor to answer
        # Set when a phone deleted this session (a forwarded project_delete frame).
        self.last_answer_by = ""  # level 2: who the last answer's proof named ("owner", a guest id, "")
        self.delete_requested = threading.Event()
        self._buffer: list[dict] = []  # outbound frames queued before/without a loop
        self._queue: asyncio.Queue | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._unsent: dict | None = None  # a frame taken off the queue that the socket refused
        self._ws = None  # the live socket, for stop() to close from another thread
        self._dead: asyncio.Event | None = None  # set when a probe of the live socket got no pong
        self._probing = False
        self.connected = threading.Event()

    # ── lifecycle ─────────────────────────────────────────────────────────────

    def start(self) -> RelayTransport:
        if self._thread is None:
            self._thread = threading.Thread(target=self._thread_main, name="aaw-relay", daemon=True)
            self._thread.start()
        return self

    def flush(self, timeout: float = 10.0) -> bool:
        """Block until every queued outbound frame has been sent. Best effort: False on timeout
        or when there is no live loop. Hooks call this before exiting so a single event is not
        lost to process exit."""
        loop, queue = self._loop, self._queue
        if loop is None or queue is None:
            return False
        try:
            asyncio.run_coroutine_threadsafe(queue.join(), loop).result(timeout)
            return True
        except (TimeoutError, RuntimeError):
            return False

    def stop(self, flush_timeout: float = 10.0) -> None:
        """Flush what is queued, then close the socket and stop the background thread."""
        if self.connected.is_set():
            self.flush(flush_timeout)
        self._stop.set()
        loop, ws = self._loop, self._ws
        if loop is not None and ws is not None:
            try:
                asyncio.run_coroutine_threadsafe(ws.close(), loop).result(5)
            except (TimeoutError, RuntimeError, OSError, websockets.WebSocketException):
                pass
        if self._thread is not None:
            self._thread.join(timeout=5)

    def wait_connected(self, timeout: float = 10.0) -> bool:
        return self.connected.wait(timeout)

    def _thread_main(self) -> None:
        asyncio.run(self._run())

    async def _run(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._queue = asyncio.Queue()
        with self._lock:
            for frame in self._buffer:
                self._queue.put_nowait(frame)
            self._buffer.clear()
        backoff = _RECONNECT_MIN
        while not self._stop.is_set():
            try:
                async with websockets.connect(self.relay_url, max_size=8 * 1024 * 1024, open_timeout=_OPEN_TIMEOUT,
                                              ping_interval=_PING_INTERVAL, ping_timeout=_PING_TIMEOUT,
                                              close_timeout=_CLOSE_TIMEOUT) as ws:
                    await ws.send(json.dumps({
                        "type": "hello", "role": "computer", "token": self.token,
                        "computer_id": self.computer_id, "computer_name": self.computer_name,
                        "proto": PROTO_VERSION, "serves": self.serves_requests,
                    }))
                    welcome = json.loads(await asyncio.wait_for(ws.recv(), _REQUEST_TIMEOUT))
                    if welcome.get("type") != "welcome":
                        raise ConnectionError(welcome.get("message", "relay refused the hello"))
                    self._republished = None
                    self.connected.set()
                    backoff = _RECONNECT_MIN
                    await self._session(ws)
            except (TimeoutError, OSError, websockets.WebSocketException, ConnectionError) as e:
                stamp = time.strftime("%Y-%m-%d %H:%M:%S")
                print(f"[relay] {stamp} disconnected: {e}", file=sys.stderr, flush=True)
            finally:
                self.connected.clear()
            if self._stop.is_set():
                break
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, _RECONNECT_MAX)

    async def _session(self, ws) -> None:
        async def sender():
            # A frame the socket refused is kept and goes out first on the next socket. It
            # used to be dropped (task_done ran in a finally), so an event could vanish from
            # the feed and a consumed-mark could fail to reach the relay, which then replayed
            # the command. task_done() runs only once the frame has really gone out, so
            # flush() keeps meaning "handed to the relay".
            while True:
                frame = self._unsent if self._unsent is not None else await self._queue.get()
                self._unsent = frame
                await ws.send(json.dumps(frame))
                self._unsent = None
                self._queue.task_done()

        async def receiver():
            async for raw in ws:
                self._on_frame(json.loads(raw))

        self._ws = ws
        self._dead = asyncio.Event()
        send_task = asyncio.create_task(sender())
        recv_task = asyncio.create_task(receiver())
        dead_task = asyncio.create_task(self._dead.wait())
        try:
            # Whichever side fails ends the session and the loop reconnects: a failed
            # sender used to sit unnoticed while the receiver kept waiting.
            done, _ = await asyncio.wait({send_task, recv_task, dead_task}, return_when=asyncio.FIRST_COMPLETED)
            if dead_task in done:
                raise ConnectionError(f"no pong from the relay in {_PROBE_TIMEOUT:.0f} s after an unanswered request")
            for task in done:
                task.result()
        finally:
            self._ws = None
            self._dead = None
            send_task.cancel()
            recv_task.cancel()
            dead_task.cancel()

    def _suspect(self) -> None:
        """A request went unanswered: check the socket now instead of waiting for the
        keepalive to notice. Called from the caller's thread; the probe runs on the loop."""
        loop = self._loop
        if loop is None or not self.connected.is_set():
            return
        try:
            asyncio.run_coroutine_threadsafe(self._probe(), loop)
        except RuntimeError:  # the loop is closing
            pass

    async def _probe(self) -> None:
        ws, dead = self._ws, self._dead
        if ws is None or dead is None or self._probing:
            return
        self._probing = True
        try:
            pong = await ws.ping()
            await asyncio.wait_for(pong, _PROBE_TIMEOUT)
        except TimeoutError:
            dead.set()  # ends this socket's session; a newer socket has its own event
        except (OSError, websockets.WebSocketException):
            pass  # the socket is closing already and the session will end by itself
        finally:
            self._probing = False

    # ── frames ────────────────────────────────────────────────────────────────

    def _send(self, frame: dict) -> None:
        loop, queue = self._loop, self._queue
        if loop is not None and queue is not None:
            loop.call_soon_threadsafe(queue.put_nowait, frame)
        else:
            with self._lock:
                self._buffer.append(frame)

    def _request(self, frame: dict, timeout: float = _REQUEST_TIMEOUT) -> dict:
        req = uuid.uuid4().hex
        fut: Future = Future()
        with self._lock:
            self._pending[req] = fut
        self._send(dict(frame, req=req))
        try:
            return fut.result(timeout)
        except TimeoutError:
            # A timeout carries no text of its own, and "project read failed: " in a log
            # reads like a fault. It is usually the computer waking for a moment in its sleep.
            self._suspect()
            raise TimeoutError(f"no reply from the relay in {timeout:.0f} s") from None
        finally:
            with self._lock:
                self._pending.pop(req, None)

    def _on_frame(self, frame: dict) -> None:
        kind = frame.get("type")
        if kind == "command" and frame.get("project_id") == self.project_id:
            doc = self._accept(frame.get("command") or {})
            if doc is not None and doc.get("id"):
                with self._lock:
                    if doc.get("consumed"):
                        self._inbox.pop(doc["id"], None)
                    else:
                        self._inbox[doc["id"]] = doc
        elif kind == "command_update" and frame.get("project_id") == self.project_id:
            with self._lock:
                doc = self._inbox.get(frame.get("command_id", ""))
                if doc is not None:
                    doc.update(self._accept_update(doc, frame.get("fields") or {}))
                    if doc.get("consumed"):
                        self._inbox.pop(doc["id"], None)
        elif kind == "command_delete" and frame.get("project_id") == self.project_id:
            with self._lock:
                self._inbox.pop(frame.get("command_id", ""), None)
        elif kind in ("history", "commands", "project", "projects") and frame.get("req"):
            with self._lock:
                fut = self._pending.get(frame["req"])
            if fut is not None and not fut.done():
                fut.set_result(frame)
        elif kind == "project_delete" and frame.get("project_id") == self.project_id:
            # The phone removed this session: the relay already wiped its rows and is
            # forwarding the frame. The daemon polls this and stops the session for real.
            # At level 2 the frame is nobody's order: anybody at the relay could send it. A
            # phone asks the computer with a sealed `delete_session`, and the supervisor ends
            # the session itself.
            if self._l2 is None:
                self.delete_requested.set()
        elif kind == "request" and frame.get("req"):
            if self.serves_requests:  # an older relay still sends every request to every socket
                if self._l2 is not None:
                    opened = self._l2.open_request(frame)
                    if opened is None:  # in the clear, replayed, or not of now: answered, not served
                        self._send({"type": "response", "req": frame.get("req"), "kind": frame.get("kind"),
                                    "payload": {"error": "sealed_required"}})
                        return
                    frame = opened
                self.requests.put(frame)
        elif kind == "error":
            with self._lock:
                self._refusals += 1
                self._last_refusal = str(frame.get("message") or "error")
            print(f"[relay] error: {frame.get('message')}", file=sys.stderr, flush=True)

    # ── pairing ───────────────────────────────────────────────────────────────

    def register_phone_token(self) -> str:
        """Mint a phone routing token, tell the relay about it, and return it for the QR."""
        token = new_token()
        self._send({"type": "register_phone", "phone_token": token})
        return token

    # ── field encryption + local log (same names as before) ───────────────────

    def encrypt_field(self, value: str) -> str:
        if self._l2 is not None:
            return value  # sealed where it leaves: a document field, a response, an event
        return encrypt_field(value, self._enc_key)

    def _accept(self, doc: dict) -> dict | None:
        """A command as the relay handed it over: itself at level 1; at level 2 the plain
        document inside its seal, or None when it does not open or was acted on before."""
        if self._l2 is None:
            return doc
        opened = self._l2.open_command(self.project_id, doc)
        if opened is None:
            if doc.get("id") and not doc.get("consumed"):
                print(f"[relay] a command that is not sealed for this session was dropped ({doc.get('id')})",
                      file=sys.stderr, flush=True)
            return None
        if self._trust.was_done(opened["id"]):
            return None  # the relay sent again what this computer already ran
        return opened

    def _accept_update(self, doc: dict, fields: dict) -> dict:
        """The fields of a command_update to merge. At level 2 a new text or time counts
        only sealed under the same id and not older than what is held."""
        if self._l2 is None:
            return fields
        out = {k: v for k, v in fields.items() if k in ("consumed", "status")}
        if "payload" in fields:
            opened = self._l2.open_command(self.project_id, {**doc, "payload": fields["payload"]})
            if opened is None or opened["ts"] < doc.get("ts", 0):
                return {}
            out.update(ts=opened["ts"], payload=opened["payload"], deliver_at=opened.get("deliver_at"),
                       _by=opened["_by"], _proof=opened["_proof"])
        return out

    def decrypt_field(self, value: str) -> str:
        return decrypt_field(value, self._enc_key)

    def sender_of(self, doc: dict, prefix: str = "from") -> dict:
        """The feed fields for the guest who sent a command (``sender_of`` in base). At
        level 2 a command says itself who wrote it (`_by`, from its proof), and a guest's
        name is the one the owner's phone told this computer; the relay's stamp counts only
        for a command without a proof, which a phone before 2.21 writes."""
        doc = doc or {}
        by = doc.get("_by") if self._l2 is not None and prefix == "from" else None
        if by == OWNER:
            return {}
        if by:
            out = {"from": by}
            label = Guests(self._sessions_dir, self.project_id).label(by)
            if label:
                out["from_label"] = label
            if isinstance(doc.get("from_platform"), str) and doc["from_platform"]:
                out["from_platform"] = doc["from_platform"]
            return out
        return sender_of(doc, self._enc_key, prefix)

    def answer_was_owners(self) -> bool | None:
        """Whether the answer last taken was the owner's: at level 1 the relay's word, at
        level 2 only a proof made with the owner's key. None at level 2 for an answer with
        no proof at all, which is what a phone before 2.21 sends."""
        if self._l2 is None:
            return not self.last_answer_from
        return True if self.last_answer_by == OWNER else (None if self.last_answer_by == "" else False)

    def expect_typed(self, typed: str, payload: dict | None) -> None:
        self._log.expect_typed(typed, payload)

    def has_local_log(self) -> bool:
        return self._log.exists()

    def local_events(self) -> list[dict]:
        """This computer's copy of the feed, oldest first (what every writer recorded)."""
        return self._log.read()

    def init_local_log(self, is_reconnect: bool = False) -> None:
        self._log.init(is_reconnect)

    def delete_local_log(self) -> None:
        self._log.delete()

    def forget_project(self, project_id: str) -> None:
        """A session was deleted on the owner's sealed request: its copies here go, and the
        relay is told to drop its own (its document, feed, prompts and cursors)."""
        LocalLog(self._sessions_dir, project_id).delete()
        state.remove_project(self._mirror_dir, project_id)
        # Its key's epoch, its guests and the ids it has acted on stay: a session started
        # again in the same folder has the same id, and must not go back to a key a removed
        # guest holds, nor run a prompt of the old one again.
        self._send({"type": "project_delete", "project_id": project_id})

    def delete_local_mirror(self) -> None:
        """Forget this session's mirror document (shown by the desktop GUI)."""
        state.remove_project(self._mirror_dir, self.project_id)

    # ── computer + project docs ───────────────────────────────────────────────

    def update_computer(self, status: str | None = None, **extra) -> None:
        fields = {"last_seen": int(time.time()), "computer_id": self.computer_id}
        if self.announces_name and self.computer_name:
            fields["name"] = self.computer_name
        if status:
            fields["status"] = status
        fields.update(extra)
        if self._l2 is not None:
            fields = self._l2.seal_computer_fields({**fields, **self._l2.level_field()})
        self._send({"type": "computer", "fields": fields})

    def set_project_status(self, status: str, last_event_summary: str = "", pending_question_id=None) -> None:
        """A status change alone does not count as activity: last_event_ts moves only with
        a summary (a tool call, a question, a notice), and write_event moves it for messages
        and questions. Before 2026-10-20 every status write stamped it, so a daemon restart
        or an idle check made every untouched session look freshly used and the "last
        touched to the top" order on the phone meant nothing after a restart."""
        fields = {"status": status, "project_id": self.project_id}
        if last_event_summary:
            fields["last_event_summary"] = self.encrypt_field(last_event_summary)
            fields["last_event_ts"] = int(time.time())
        if pending_question_id is not None:
            fields["pending_question_id"] = pending_question_id
        self.update_project(**fields)

    def update_project(self, **fields) -> None:
        self.set_project_fields(self.project_id, fields)

    def set_project_fields(self, project_id: str, fields: dict) -> None:
        """Merge fields into any project's document (the supervisor's reconcile writes)."""
        wire = fields
        if self._l2 is not None:
            trust = self._trust if project_id == self.project_id else Trust(self._sessions_dir, project_id)
            trust.remember(fields)
            if "status" in fields or "project_path" in fields:
                wire = {**fields, **self._l2.level_field()}
            wire = self._l2.seal_project_fields(project_id, wire)
        self._send({"type": "state", "project_id": project_id, "fields": wire})
        state.merge_project(self._mirror_dir, project_id, fields, self.decrypt_field)

    def get_project(self) -> dict:
        """The project document as the relay holds it (status, auto_approve, pending_question_id, ...).
        At level 2 the fields this computer acts on come from its own record, not the relay."""
        reply = self._request({"type": "project", "project_id": self.project_id})
        fields = reply.get("fields") or {}
        if self._l2 is not None:
            fields = self._l2.open_project(self.project_id, fields)
            self._republish_auto_approve(fields.get("auto_approve"))
            fields = {k: v for k, v in fields.items() if k not in TRUSTED_PROJECT_FIELDS}
            fields.update(self._trust.fields())
        if fields:
            state.merge_project(self._mirror_dir, self.project_id, fields, self.decrypt_field)
        return fields

    def _republish_auto_approve(self, at_relay: object) -> None:
        """At level 2 auto-approve is the computer's own record, and the phone shows the
        relay's sealed copy of it. That copy is written only when the value changes, so a
        relay that lost it (a move to another relay, a store restored from a backup) showed
        the phone "off" while this computer approved every tool. Put it back, sealed."""
        mine = bool(self._trust.fields().get("auto_approve"))
        if at_relay is None and not mine:
            return  # nothing to show: a phone reads a missing field as off
        if at_relay == mine or self._republished == mine:
            return
        self._republished = mine
        self.set_project_fields(self.project_id, {"auto_approve": mine})

    def mirror_projects(self, docs: dict[str, dict]) -> None:
        """Rewrite the local mirror from a full read (``list_projects``)."""
        state.replace_projects(self._mirror_dir, {p: d for p, d in docs.items() if not p.startswith("_")},
                               self.decrypt_field)

    def reseal_projects(self) -> int:
        """After the move to level 2: the sessions' documents still hold their path and
        summary as protocol 1 envelopes, which a phone at level 2 does not read. Write
        them again, sealed, and take over auto-approve as it stood. A document that is
        sealed already is left alone, so this may run at every start."""
        if self._l2 is None:
            return 0
        docs = (self._request({"type": "projects"}).get("projects") or {})
        done = 0
        for pid, doc in docs.items():
            if pid.startswith("_") or not state.safe_id(pid) or not isinstance(doc, dict) or "sec_s" in doc:
                continue
            # An envelope of protocol 1 is not bound to its session, so the relay could have
            # put another session's path here: this computer's own copy counts where it has one.
            own = state.read_project(self._mirror_dir, pid)
            fields: dict = {}
            for name in state.ENCRYPTED_FIELDS:
                value = doc.get(name)
                if isinstance(own.get(name), str) and own[name] and not is_encrypted(own[name]):
                    fields[name] = own[name]
                elif isinstance(value, str) and value and f"{name}_s" not in doc:
                    plain = decrypt_field(value, self._enc_key)
                    if not is_encrypted(plain):
                        fields[name] = plain
            # Auto-approve was a field anybody at the relay could set. It starts off here,
            # and is switched on again by a sealed request.
            fields["auto_approve"] = False
            self.set_project_fields(pid, {**fields, "status": doc.get("status") or "stopped"})
            done += 1
        return done

    # ── guests and the session key's epoch (docs/protocol.2.md, section 8) ─────

    def sessions_with_guests(self) -> list[str]:
        try:
            names = [p.name.removesuffix(".guests.json") for p in self._sessions_dir.glob("*.guests.json")]
        except OSError:
            return []
        return [pid for pid in names if state.safe_id(pid) and Guests(self._sessions_dir, pid).guests()]

    def publish_guest_keys(self, project_id: str) -> None:
        """Write `guest_keys` of a session's document: every guest's slip, for the epoch of now."""
        if self._l2 is None:
            return
        slips = self._l2.guest_slips(project_id, Guests(self._sessions_dir, project_id).guests())
        self._send({"type": "state", "project_id": project_id, "fields": {"guest_keys": slips}})

    def guest_add(self, project_id: str, guest_id: str, label: str = "") -> int | None:
        """The owner invited a guest: from now it gets a slip. The epoch, or None when the
        id cannot be a guest (it was removed before, or is not an id)."""
        guests = Guests(self._sessions_dir, project_id)
        if self._l2 is None or not guests.add(guest_id, label):
            return None
        self.publish_guest_keys(project_id)
        return guests.epoch()

    def guest_remove(self, project_id: str, guest_id: str) -> int | None:
        """The owner removed a guest: the session moves to its next key, which that guest
        never gets. What is still to be read or done is sealed again with it: the
        document's fields and the prompts that wait, except the removed guest's own,
        which are withdrawn. The epoch after, or None when the id is not one."""
        if self._l2 is None:
            return None
        guests = Guests(self._sessions_dir, project_id)
        if guest_id in guests.revoked():
            return guests.epoch()
        waiting = [(raw, self._l2.open_command(project_id, raw))
                   for raw in self._request({"type": "commands", "project_id": project_id}).get("commands") or []]
        doc = self._l2.open_project(
            project_id, self._request({"type": "project", "project_id": project_id}).get("fields") or {})
        epoch = guests.remove(guest_id)
        if epoch is None:
            return None
        for raw, opened in waiting:
            if raw.get("consumed") or not raw.get("id"):
                continue
            if opened is None or guest_id in (opened.get("_by"), raw.get("from")):
                self._send({"type": "command_delete", "project_id": project_id, "command_id": raw["id"]})
            else:
                self._send({"type": "command_update", "project_id": project_id, "command_id": raw["id"],
                            "fields": {"payload": self._l2.seal_command(project_id, opened)["payload"]}})
        kept = {k: v for k, v in doc.items() if k not in PLAIN_PROJECT_FIELDS}
        kept.update({k: v for k, v in Trust(self._sessions_dir, project_id).fields().items()
                     if k not in PLAIN_PROJECT_FIELDS})
        self.set_project_fields(project_id, {**kept, **self._l2.level_field()})
        self.publish_guest_keys(project_id)
        return epoch

    def clear_events(self) -> None:
        """Wipe this project's retained feed on the relay (the user ran /clear in the agent)."""
        self._send({"type": "clear_events", "project_id": self.project_id})

    def delete_project(self) -> None:
        """Forget this session on the relay: its document, feed, commands and cursors. The
        relay tells the phones, which drop it from their lists (`aaw remove`)."""
        self._send({"type": "project_delete", "project_id": self.project_id})

    def list_projects(self) -> dict[str, dict]:
        """Every project document of this computer, by project id (live and stopped sessions)."""
        reply = self._request({"type": "projects"})
        docs = reply.get("projects") or {}
        if self._l2 is not None:
            docs = {pid: self._l2.open_project(pid, doc) for pid, doc in docs.items() if isinstance(doc, dict)}
        return docs

    def list_commands(self, project_id: str, timeout: float = _REQUEST_TIMEOUT) -> list:
        """The unconsumed command documents of any project on this computer (raw, undecrypted)."""
        reply = self._request({"type": "commands", "project_id": project_id}, timeout)
        docs = reply.get("commands") or []
        if self._l2 is not None:
            docs = [d for d in (self._l2.open_command(project_id, raw) for raw in docs) if d is not None]
        return docs

    # ── phone requests (answered by the supervisor) ───────────────────────────

    def respond(self, request: dict, payload: dict) -> None:
        """Answer one frame taken from ``requests``."""
        if self._l2 is not None and request.get("_seal"):
            payload = self._l2.seal_response(request, payload)
        self._send({"type": "response", "req": request.get("req"), "kind": request.get("kind"), "payload": payload})

    # ── events ────────────────────────────────────────────────────────────────

    def write_event(self, event_type: str, payload: dict, via: str | None = None, typed: str | None = None,
                    source: str | None = None) -> str:
        """Record an event in the local log and send it to the relay. ``via`` names the
        writer of a user message (``daemon`` or ``hook``) so a prompt both report lands in
        the feed once; see ``LocalLog.append_user_message_once``. ``typed`` is the text
        that went into the pane when it is not the content (a guest's prompt goes in
        behind a note of who wrote it); a writer that does not pass it, the hook, gets
        the entry the daemon noted for that text (``expect_typed``), so the feed entry is
        the same whichever of them is first."""
        if (event_type == "notification" and payload.get("level") in PUSHABLE_NOTIFICATION_LEVELS
                and not self._notif_limiter.allow()):
            print(f"[relay] rate limit: notification dropped (level={payload.get('level')})", flush=True)
            return ""
        echo = bool(via) and event_type == "message" and payload.get("role") == "user"
        if echo and typed is None:
            noted = self._log.expected(payload.get("content", ""), via)
            if noted:
                typed, payload = payload.get("content", ""), noted
        stored, entry = make_event(event_type, payload, None if self._l2 is not None else self._enc_key)
        if self._l2 is not None:
            stored["payload"] = self._l2.seal_event(self.project_id, stored["id"], event_type, stored["ts"], payload)
        if event_type == "question":
            self._remember_question(stored["id"], payload.get("question", ""))
        if echo:
            if typed and typed != entry.get("content"):
                entry["typed"] = typed  # local only: what the two writers are matched on
            if not self._log.append_user_message_once(entry, via):
                return ""  # the other writer already recorded this prompt
        else:
            if source:
                entry["source"] = source  # local only: which writer an answer came from
            self._log.append(entry)  # local log first: the feed must work even if the relay is down
        self._send({"type": "event", "project_id": self.project_id, "event": stored})
        if event_type in ("message", "question"):
            # Real activity: a prompt, a reply, a question. The card's "last touched" time.
            self.update_project(last_event_ts=int(time.time()))
        if event_type == "notification" and payload.get("level") in PUSHABLE_NOTIFICATION_LEVELS:
            # The same alerts the phone is pushed, for a desktop GUI that polls the mirror:
            # the summary alone is not enough, "waiting for your input" overwrites it a
            # second later and reads the same after every turn.
            state.merge_project(self._mirror_dir, self.project_id, {"last_alert": {
                "id": stored["id"], "ts": stored.get("ts", 0), "level": payload.get("level"),
                "message": payload.get("message", "")}})
        return stored["id"]

    def read_events(self, limit: int | None = 2000) -> list:
        """The retained history from the relay, oldest first, decrypted, flattened like the local log."""
        reply = self._request({"type": "history", "project_id": self.project_id, "limit": limit or 0})
        out = []
        for doc in reply.get("events", []):
            if self._l2 is not None:
                opened = self._l2.open_event(self.project_id, doc)
                if opened is not None:
                    out.append(opened)
                continue
            entry = {"id": doc.get("id"), "type": doc.get("type"), "ts": doc.get("ts", 0)}
            entry.update(doc.get("payload") or {})
            out.append(decrypt_event_entry(entry, self._enc_key))
        return out

    def write_notification(self, message: str, level: str, set_running: bool = False) -> None:
        self.write_event("notification", {"message": message, "level": level})
        if set_running:
            self.set_project_status("running", last_event_summary=message[:80])
        else:
            self.update_project(last_event_summary=self.encrypt_field(message[:80]), last_event_ts=int(time.time()))

    # ── questions and answers ─────────────────────────────────────────────────

    def send_question(self, project: str, agent: str, question: str, context: str = "",
                      options: list | None = None, kind: str = "permission",
                      timeout_s: int = 600) -> None:
        payload = {
            "question": question, "context": context, "options": options or [],
            "kind": kind, "timeout_at": int(time.time()) + timeout_s, "agent": agent,
        }
        self._question_id = self.write_event("question", payload)
        self.set_project_status("waiting", last_event_summary=question[:80], pending_question_id=self._question_id)

    def send_notification(self, project: str, agent: str, message: str) -> None:
        """A desktop notification on the computer itself (macOS or Linux), best effort."""
        title = f"[{project}/{agent}] {agent.capitalize()} needs input"
        body = message[:120] + "…" if len(message) > 120 else message
        try:
            if sys.platform == "darwin":
                script = (f'display notification "{body.replace(chr(34), chr(92) + chr(34))}" '
                          f'with title "{title.replace(chr(34), chr(92) + chr(34))}" sound name "Glass"')
                subprocess.run(["osascript", "-e", script], timeout=5, check=False, capture_output=True)
            elif shutil.which("notify-send"):
                subprocess.run(["notify-send", title, body], timeout=5, check=False, capture_output=True)
        except (OSError, subprocess.SubprocessError):
            pass

    def _take_answer(self, question_id: str | None) -> str | None:
        if not question_id:
            return None
        with self._lock:
            for doc in list(self._inbox.values()):
                p = doc.get("payload") or {}
                if doc.get("type") == "answer" and p.get("question_id") == question_id:
                    self._inbox.pop(doc["id"], None)
                    break
            else:
                return None
        if self._trust is not None and not self._trust.claim(doc["id"]):
            return None  # another process of this session took it
        self._send({"type": "command_update", "project_id": self.project_id, "command_id": doc["id"],
                    "fields": {"consumed": True}})
        self.set_project_status("running", pending_question_id="")
        # Who answered: {} for the owner, the guest's feed fields in a shared session.
        self.last_answer_from = self.sender_of(doc)
        self.last_answer_by = doc.get("_by", "")
        answer = self.decrypt_field(p["answer_enc"]) if p.get("answer_enc") else p.get("answer", "")
        # The answer's trace in the feed, once the question card is gone. The phone cannot
        # write events on the relay, so the computer does it. It carries its question (0.1.17):
        # a prompt can land between the two, and "Yes" alone says nothing.
        if answer:
            # via="daemon": a free-text answer is typed into the pane, so the agent's
            # prompt hook reports it too, and the two must land as one feed entry.
            self.write_event("message", {"role": "user", "content": answer, **self.sender_of(doc),
                                         **self._question_of(question_id, p)}, via="daemon")
        return answer

    def _remember_question(self, question_id: str, question: str) -> None:
        if not question_id or not question:
            return
        with self._lock:
            self._questions[question_id] = question
            while len(self._questions) > QUESTIONS_REMEMBERED:
                self._questions.pop(next(iter(self._questions)))

    def _question_of(self, question_id: str, answer_payload: dict) -> dict:
        """What an answer's echo says about its question: the id, and the text as this
        process asked it, else as the answering phone quoted it (`question_enc`)."""
        with self._lock:
            question = self._questions.get(question_id, "")
        if not question and self._l2 is not None:
            question = answer_payload.get("question") if isinstance(answer_payload.get("question"), str) else ""
        elif not question and answer_payload.get("question_enc"):
            question = self.decrypt_field(answer_payload["question_enc"]) or ""
            if is_encrypted(question):
                question = ""  # a quote this key cannot read
        out = {"question_id": question_id}
        if question:
            out["question"] = question[:QUESTION_QUOTE_MAX]
        return out

    def poll_answer(self, deadline: float) -> str | None:
        while time.time() < deadline:
            answer = self._take_answer(self._question_id)
            if answer is not None:
                return answer
            time.sleep(0.5)
        return None

    def poll_perm_answer_once(self, question_id: str) -> str | None:
        return self._take_answer(question_id)

    # ── daemon command polling ────────────────────────────────────────────────

    def poll_commands(self) -> list:
        with self._lock:
            snapshot = [dict(d) for d in self._inbox.values()]
        deliverable, canceled, scheduled, next_at = select_deliverable(snapshot, self._enc_key)
        if self._trust is not None:
            deliverable = [d for d in deliverable if not self._trust.was_done(d["id"])]
        for doc in canceled:
            self.mark_command_done(doc["id"], ok=True)
        sched = (scheduled, next_at)
        if sched != self._sched_last:
            self.update_project(scheduled_count=scheduled, next_scheduled_at=next_at or 0)
            self._sched_last = sched
        # The list itself goes to the local mirror only (never to the relay, which holds the
        # commands already): a GUI on this machine lists the queue without a socket.
        listing = self.list_scheduled()
        if listing != self._sched_list_last:
            state.merge_project(self._mirror_dir, self.project_id, {"scheduled_prompts": listing})
            self._sched_list_last = listing
        return deliverable

    def mark_command_done(self, command_id: str, ok: bool = True) -> None:
        if not command_id:
            return
        with self._lock:
            self._inbox.pop(command_id, None)
        if self._trust is not None:
            self._trust.claim(command_id)
        self._send({"type": "command_update", "project_id": self.project_id, "command_id": command_id,
                    "fields": {"consumed": True, "status": "done" if ok else "failed"}})

    # ── host-side command writes (aaw send / schedule / scheduled) ────────────

    def write_command(self, args: str, *, deliver_at: int | None = None,
                      status: str | None = None, source: str = "cli") -> str:
        doc = make_command(args, None if self._l2 is not None else self._enc_key,
                           deliver_at=deliver_at, status=status, source=source)
        with self._lock:
            self._inbox[doc["id"]] = doc
            self._written[doc["id"]] = self._refusals
        self._send({"type": "command", "project_id": self.project_id, "command": self._wire_command(doc)})
        return doc["id"]

    def confirm_command(self, command_id: str, timeout: float = _REQUEST_TIMEOUT) -> None:
        """Make sure the relay holds a command written with `write_command`, or raise
        `NotDelivered` with the reason (0.1.37). A frame handed to the socket proves
        nothing: the relay may refuse it, or the connection may be gone already. The relay
        handles one socket's frames in order, so its answer to a request sent after the
        command says what became of the command. It works with every relay: `commands`
        is as old as the protocol."""
        try:
            waiting = self.list_commands(self.project_id, timeout=timeout)
        except TimeoutError as e:
            raise NotDelivered(f"the relay did not confirm it ({e})") from None
        with self._lock:
            refused = self._refusals > self._written.pop(command_id, 0)
            reason = self._last_refusal
        if any(doc.get("id") == command_id for doc in waiting):
            return
        if refused:
            raise NotDelivered(f"the relay refused it ({reason})")
        # Not waiting and not refused: the session took it in the time it took to ask.

    def write_answer(self, question_id: str, answer: str) -> str:
        """Answer a pending question from this computer, as a phone would (0.1.23: `aaw
        answer`, the Mac app's card). The relay hands it to the process that is waiting."""
        payload = {"question_id": question_id, "answer": ""}
        enc = self.encrypt_field(answer)
        if enc and enc != answer:
            payload["answer_enc"] = enc
        else:
            payload["answer"] = answer
        doc = {"id": uuid.uuid4().hex, "type": "answer", "ts": now_ms(), "consumed": False, "payload": payload}
        self._send({"type": "command", "project_id": self.project_id, "command": self._wire_command(doc)})
        return doc["id"]

    def _wire_command(self, doc: dict) -> dict:
        """A command of this computer's own tools as it goes to the relay."""
        return self._l2.seal_command(self.project_id, doc) if self._l2 is not None else doc

    def list_scheduled(self) -> list:
        at = now_ms()
        with self._lock:
            docs = [dict(d) for d in self._inbox.values()]
        out = [
            {"id": d["id"], "deliver_at": d["deliver_at"], "text": command_text(d, self._enc_key)}
            for d in docs
            if d.get("type") == "command" and d.get("status") != "canceled" and (d.get("deliver_at") or 0) > at
        ]
        out.sort(key=lambda x: x["deliver_at"])
        return out

    def cancel_command(self, command_id: str) -> None:
        with self._lock:
            self._inbox.pop(command_id, None)
        self._send({"type": "command_delete", "project_id": self.project_id, "command_id": command_id})

    def update_command(self, command_id: str, args: str, deliver_at: int) -> None:
        fresh = make_command(args, None if self._l2 is not None else self._enc_key, deliver_at=deliver_at)
        fields = {"deliver_at": int(deliver_at), "ts": fresh["ts"], "payload": fresh["payload"]}
        with self._lock:
            doc = self._inbox.get(command_id)
            if doc is not None:
                doc.update(fields)
        if self._l2 is not None:
            fields = {**fields, "payload": self._wire_command({**fresh, "id": command_id})["payload"]}
        self._send({"type": "command_update", "project_id": self.project_id, "command_id": command_id,
                    "fields": fields})
