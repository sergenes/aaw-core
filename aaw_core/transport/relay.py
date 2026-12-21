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
from typing import TYPE_CHECKING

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
from aaw_core.transport.hub import SENT as _HUB_SENT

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


if TYPE_CHECKING:
    # Bound for real by _load_socket_stack(), before any code that names them runs.
    import asyncio  # noqa: TC004

    import websockets  # noqa: TC004

    from aaw_core.transport.hub import HubLink

_SOCKET_STACK = ("asyncio", "websockets")


def _load_socket_stack() -> None:
    """asyncio and websockets take 90 ms to import, and a hook whose frames go through the
    supervisor (``hub``) needs neither: they are loaded when a socket is about to be opened."""
    import asyncio

    import websockets
    globals().update(asyncio=asyncio, websockets=websockets)


def __getattr__(name: str):
    if name in _SOCKET_STACK:
        _load_socket_stack()
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class RelayTransport:
    def __init__(self, *, relay_url: str, token: str, computer_id: str, project_id: str,
                 sessions_dir: Path, computer_name: str = "", enc_key: str | None = None,
                 announces_name: bool = True, serves_requests: bool = False,
                 hub: HubLink | None = None, carries_hub: bool = False):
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
        # With a hub link this transport opens no socket: its frames go to the supervisor's
        # outbox and its own come back from there (aaw_core.transport.hub).
        self._hub = hub
        self._link_lock = threading.Lock()  # its own: _send is called with and without _lock held
        self._inbox_req = ""  # through the hub: the request that fetched what already waited
        # The supervisor's socket carries the frames of the whole computer when the hub is
        # on. It says so in its hello, and a relay that knows hubs grants it a larger frame
        # budget and names it in the welcome (0 from an older relay: the hub then assumes 1200).
        self.carries_hub = carries_hub
        self.frames_per_minute = 0
        # The supervisor's hub sees every frame this socket receives, to hand it on.
        self.tap = None

    # ── lifecycle ─────────────────────────────────────────────────────────────

    def start(self) -> RelayTransport:
        if self._thread is None and self._hub is not None:
            self.connected.set()  # the supervisor holds the socket; a frame written is a frame kept
            self._thread = threading.Thread(target=self._hub_main, name="aaw-hub-link", daemon=True)
            self._thread.start()
        elif self._thread is None:
            _load_socket_stack()
            self._thread = threading.Thread(target=self._thread_main, name="aaw-relay", daemon=True)
            self._thread.start()
        return self

    def flush(self, timeout: float = 10.0) -> bool:
        """Block until every queued outbound frame has been sent. Best effort: False on timeout
        or when there is no live loop. Hooks call this before exiting so a single event is not
        lost to process exit. Through the hub a frame is on disk the moment it is written."""
        if self._hub is not None:
            return True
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
        hub = self._hub
        if hub is not None:
            self._stop.set()
            hub.wake()
            if self._thread is not None:
                self._thread.join(timeout=2)
            if self._hub is not None:  # still through the hub (it did not leave in that instant)
                hub.close()
                self.connected.clear()
                return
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

    def _hub_main(self) -> None:
        """Read what the hub hands over, and watch that it is still there. A hook lives a
        second; a daemon lives for days and a hook may wait minutes for an answer, and a
        supervisor that went away must not cost them the relay."""
        from aaw_core.transport.hub import CLIENT_POLL_S, LOST_S, WATCH_S
        hub = self._hub
        looked = time.monotonic()
        lost_since = None
        while not self._stop.is_set():
            for frame in hub.receive():
                self._on_frame(frame)
            now = time.monotonic()
            if now - looked >= WATCH_S:
                looked = now
                state = hub.forwarding()
                if state:
                    lost_since = None
                elif state is None or now - (lost_since := lost_since or now) >= LOST_S:
                    self._leave_hub(reclaim=state is False)
                    return
            hub.wait(min(CLIENT_POLL_S, WATCH_S))  # the hub wakes it for a frame, stop() for the end

    def _leave_hub(self, reclaim: bool) -> None:
        """Go on with a socket of this transport's own, in this thread. ``reclaim``: no
        supervisor is forwarding, so what this client wrote and nobody sent goes out first
        on the new socket; a hub that is only closing still sends what it holds."""
        hub = self._hub
        with self._link_lock:
            taken = hub.reclaim() if reclaim else []
            with self._lock:
                self._buffer.extend(taken)
            self._hub = None  # from here _send queues for the socket
        hub.close()
        self.connected.clear()
        print(f"[relay] {time.strftime('%Y-%m-%d %H:%M:%S')} the supervisor "
              f"{'is not forwarding' if reclaim else 'stopped forwarding'}: opening a connection of this session's own",
              file=sys.stderr, flush=True)
        _load_socket_stack()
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
                        "proto": PROTO_VERSION, "serves": self.serves_requests, "hub": self.carries_hub,
                    }))
                    welcome = json.loads(await asyncio.wait_for(ws.recv(), _REQUEST_TIMEOUT))
                    if welcome.get("type") != "welcome":
                        raise ConnectionError(welcome.get("message", "relay refused the hello"))
                    self.frames_per_minute = int(welcome.get("frames_per_minute") or 0)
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
                sent = frame.get(_HUB_SENT)  # a hook's frame the hub forwards: its file goes once it left
                await ws.send(json.dumps(frame if sent is None else {k: v for k, v in frame.items() if k != _HUB_SENT}))
                self._unsent = None
                self._queue.task_done()
                if sent is not None:
                    sent()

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
        with self._link_lock:  # against _leave_hub: a frame goes to the outbox or to the socket, never astray
            if self._hub is not None:
                self._hub.send(frame)
                return
        loop, queue = self._loop, self._queue
        if loop is not None and queue is not None:
            loop.call_soon_threadsafe(queue.put_nowait, frame)
        else:
            with self._lock:
                self._buffer.append(frame)

    def _request(self, frame: dict, timeout: float = _REQUEST_TIMEOUT) -> dict:
        hub = self._hub
        req = uuid.uuid4().hex if hub is None else hub.new_req()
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
        if self.tap is not None:
            try:
                self.tap(frame)
            except Exception as e:  # noqa: BLE001 - the hub's trouble must not cost this socket its frame
                print(f"[relay] hub: {e}", file=sys.stderr, flush=True)
        kind = frame.get("type")
        if kind == "command" and frame.get("project_id") == self.project_id:
            doc = frame.get("command") or {}
            if doc.get("id"):
                with self._lock:
                    if doc.get("consumed"):
                        self._inbox.pop(doc["id"], None)
                    else:
                        self._inbox[doc["id"]] = doc
        elif kind == "command_update" and frame.get("project_id") == self.project_id:
            with self._lock:
                doc = self._inbox.get(frame.get("command_id", ""))
                if doc is not None:
                    doc.update(frame.get("fields") or {})
                    if doc.get("consumed"):
                        self._inbox.pop(doc["id"], None)
        elif kind == "command_delete" and frame.get("project_id") == self.project_id:
            with self._lock:
                self._inbox.pop(frame.get("command_id", ""), None)
        elif kind == "commands" and frame.get("req") == self._inbox_req and self._inbox_req:
            with self._lock:
                for doc in frame.get("commands") or []:
                    if doc.get("id") and not doc.get("consumed") and frame.get("project_id") == self.project_id:
                        self._inbox.setdefault(doc["id"], doc)
        elif kind in ("history", "commands", "project", "projects") and frame.get("req"):
            with self._lock:
                fut = self._pending.get(frame["req"])
            if fut is not None and not fut.done():
                fut.set_result(frame)
        elif kind == "project_delete" and frame.get("project_id") == self.project_id:
            # The phone removed this session: the relay already wiped its rows and is
            # forwarding the frame. The daemon polls this and stops the session for real.
            self.delete_requested.set()
        elif kind == "request" and frame.get("req"):
            if self.serves_requests:  # an older relay still sends every request to every socket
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
        return encrypt_field(value, self._enc_key)

    def decrypt_field(self, value: str) -> str:
        return decrypt_field(value, self._enc_key)

    def sender_of(self, doc: dict, prefix: str = "from") -> dict:
        """The feed fields for the guest who sent a command (``sender_of`` in base)."""
        return sender_of(doc or {}, self._enc_key, prefix)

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
        self._send({"type": "state", "project_id": self.project_id, "fields": fields})
        state.merge_project(self._mirror_dir, self.project_id, fields, self.decrypt_field)

    def set_project_fields(self, project_id: str, fields: dict) -> None:
        """Merge fields into any project's document (the supervisor's reconcile writes)."""
        self._send({"type": "state", "project_id": project_id, "fields": fields})
        state.merge_project(self._mirror_dir, project_id, fields, self.decrypt_field)

    def get_project(self) -> dict:
        """The project document as the relay holds it (status, auto_approve, pending_question_id, ...)."""
        reply = self._request({"type": "project", "project_id": self.project_id})
        fields = reply.get("fields") or {}
        if fields:
            state.merge_project(self._mirror_dir, self.project_id, fields, self.decrypt_field)
        return fields

    def mirror_projects(self, docs: dict[str, dict]) -> None:
        """Rewrite the local mirror from a full read (``list_projects``)."""
        state.replace_projects(self._mirror_dir, {p: d for p, d in docs.items() if not p.startswith("_")},
                               self.decrypt_field)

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
        return reply.get("projects") or {}

    def update_command_fields(self, project_id: str, command_id: str, fields: dict) -> None:
        """Merge fields into any project's command (the supervisor's writes, such as an
        expired scheduled prompt); the phones get them as a ``command_update``."""
        self._send({"type": "command_update", "project_id": project_id, "command_id": command_id,
                    "fields": fields})

    def list_commands(self, project_id: str, timeout: float = _REQUEST_TIMEOUT) -> list:
        """The unconsumed command documents of any project on this computer (raw, undecrypted)."""
        reply = self._request({"type": "commands", "project_id": project_id}, timeout)
        return reply.get("commands") or []

    # ── phone requests (answered by the supervisor) ───────────────────────────

    def respond(self, request: dict, payload: dict) -> None:
        """Answer one frame taken from ``requests``."""
        self._send({"type": "response", "req": request.get("req"), "kind": request.get("kind"), "payload": payload})

    # ── events ────────────────────────────────────────────────────────────────

    def write_event(self, event_type: str, payload: dict, via: str | None = None, typed: str | None = None,
                    source: str | None = None) -> str:
        """Record an event in the local log and send it to the relay. ``via`` names the
        writer of a user message (``daemon`` or ``hook``) so a prompt both report lands in
        the feed once; see ``LocalLog.claim_typed`` and ``append_user_message_once``. ``typed`` is the text
        that went into the pane when it is not the content (a guest's prompt goes in
        behind a note of who wrote it); a writer that does not pass it, the hook, gets
        the entry the daemon noted for that text (``expect_typed``), so the feed entry is
        the same whichever of them is first."""
        if (event_type == "notification" and payload.get("level") in PUSHABLE_NOTIFICATION_LEVELS
                and not self._notif_limiter.allow()):
            print(f"[relay] rate limit: notification dropped (level={payload.get('level')})", flush=True)
            return ""
        echo = bool(via) and event_type == "message" and payload.get("role") == "user"
        claim = None
        if echo:
            claim = self._log.claim_typed(typed if typed is not None else payload.get("content", ""), via)
            if claim is not None and typed is None and claim[0]:
                typed, payload = payload.get("content", ""), claim[0]
        stored, entry = make_event(event_type, payload, self._enc_key)
        if event_type == "question":
            self._remember_question(stored["id"], payload.get("question", ""))
        if echo:
            if typed and typed != entry.get("content"):
                entry["typed"] = typed  # local only: what the two writers are matched on
            if claim is not None:
                # A prompt the daemon typed: its note says which writer reported it first.
                if not claim[1]:
                    return ""  # the other writer already recorded this prompt
                self._log.append({**entry, "via": via})
            elif not self._log.append_user_message_once(entry, via):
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

    def _want_inbox(self) -> None:
        """A socket of its own is sent every waiting command when it connects. Through the
        hub nothing arrives unasked, so the first look at the inbox asks for them, once;
        most hooks never look and cost the relay no frame for it."""
        hub = self._hub
        if hub is not None and not self._inbox_req:
            self._inbox_req = hub.new_req()
            self._send({"type": "commands", "project_id": self.project_id, "req": self._inbox_req})

    def _take_answer(self, question_id: str | None) -> str | None:
        if not question_id:
            return None
        self._want_inbox()
        with self._lock:
            for doc in list(self._inbox.values()):
                p = doc.get("payload") or {}
                if doc.get("type") == "answer" and p.get("question_id") == question_id:
                    self._inbox.pop(doc["id"], None)
                    break
            else:
                return None
        self._send({"type": "command_update", "project_id": self.project_id, "command_id": doc["id"],
                    "fields": {"consumed": True}})
        self.set_project_status("running", pending_question_id="")
        # Who answered: {} for the owner, the guest's feed fields in a shared session.
        self.last_answer_from = self.sender_of(doc)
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
        if not question and answer_payload.get("question_enc"):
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
        self._want_inbox()
        with self._lock:
            snapshot = [dict(d) for d in self._inbox.values()]
        deliverable, canceled, scheduled, next_at = select_deliverable(snapshot, self._enc_key)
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
        self._send({"type": "command_update", "project_id": self.project_id, "command_id": command_id,
                    "fields": {"consumed": True, "status": "done" if ok else "failed"}})

    # ── host-side command writes (aaw send / schedule / scheduled) ────────────

    def write_command(self, args: str, *, deliver_at: int | None = None,
                      status: str | None = None, source: str = "cli") -> str:
        doc = make_command(args, self._enc_key, deliver_at=deliver_at, status=status, source=source)
        with self._lock:
            self._inbox[doc["id"]] = doc
            self._written[doc["id"]] = self._refusals
        self._send({"type": "command", "project_id": self.project_id, "command": doc})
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
        self._send({"type": "command", "project_id": self.project_id, "command": doc})
        return doc["id"]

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
        fresh = make_command(args, self._enc_key, deliver_at=deliver_at)
        fields = {"deliver_at": int(deliver_at), "ts": fresh["ts"], "payload": fresh["payload"]}
        with self._lock:
            doc = self._inbox.get(command_id)
            if doc is not None:
                doc.update(fields)
        self._send({"type": "command_update", "project_id": self.project_id, "command_id": command_id,
                    "fields": fields})
