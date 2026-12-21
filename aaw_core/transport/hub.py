"""One relay socket for the whole computer: the local side (0.1.41, off unless ``hub`` is set).

Every hook run used to open its own socket to the relay: imports, TLS, a WebSocket
handshake and a hello, a quarter of a second before its one event could leave, and a
hook on a computer that was dozing ran into the agent's hook time limit while it waited.
The supervisor already holds a socket that may write and read any session of the
computer (every frame names its ``project_id``; the relay scopes by computer, not by
socket). So a hook hands its frames to the supervisor on disk and is done:

    <state dir>/hub/alive                 the supervisor's heartbeat: {pid, port, waiting}
    <state dir>/hub/outbox/<ns>-<client>-<n>.json    one frame for the relay, oldest name first
    <state dir>/hub/clients/<client>/meta.json       {project_id, pid, port}: who waits for frames
    <state dir>/hub/clients/<client>/<ns>-<n>.json   one frame from the relay for that client

Files are the record, written under a hidden name and renamed, so a frame is either
whole or absent and survives a supervisor that restarts. A datagram on a loopback port
(the supervisor's in ``alive``, a client's in its ``meta.json``) only wakes the other
side to look now; when it is lost, the other side looks a moment later anyway.

``HubLink`` is the client half (a hook's or a session daemon's ``RelayTransport`` sends
and receives through it), ``Hub`` the supervisor's half. The relay closes a socket that
sends more than its frame budget in a minute, and now that budget is shared by the whole
computer, so the hub paces what it forwards; the rest waits on disk. A relay that knows
hubs gives such a socket a larger budget and says so in its welcome.

A client that lives long (a daemon, a hook that waits for an answer) watches the
heartbeat. When the supervisor has been gone for ``LOST_S`` it takes back what it wrote
and opens a socket of its own, as before; when the user turns the setting off the
heartbeat says ``closing`` and clients leave at once. A daemon comes back to the hub
when it is started again, which the supervisor does when it starts or the setting comes on.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import threading
import time
from collections.abc import Callable
from pathlib import Path

from aaw_core import compat

ALIVE_EVERY_S = 2.0      # the supervisor touches its heartbeat this often
ALIVE_FRESH_S = 6.0      # a heartbeat older than this is a supervisor that is not forwarding
ALIVE_WAIT_S = 1.5       # a computer just woken: its supervisor may need a moment to tick
LOST_S = 30.0            # a long-lived client without a heartbeat this long opens its own socket
WATCH_S = 2.0            # and looks at the heartbeat this often
POLL_S = 0.25            # the supervisor looks at the outbox this often when nothing wakes it
CLIENT_POLL_S = 1.0      # a client looks for its frames this often when nothing wakes it: the hub
                         # sends a datagram to the port in the client's meta with every frame, so
                         # an idle daemon wakes once a second, not thirty times
IDLE_S = 5.0             # with the setting off the supervisor only checks whether it came on
SETTING_EVERY_S = 2.0    # and with it on, this often whether it went off
REAP_EVERY_S = 30.0      # folders of clients that died without closing are removed this often
# The relay allows a socket 1200 frames a minute and closes one that sends more. The
# supervisor's own frames share the socket, so the hub stays well under it: three quarters
# of what the relay's welcome grants, or of 1200 when it names no budget (an older relay).
FORWARD_PER_MINUTE = 900
FORWARD_SHARE = 0.75
FORWARD_BURST = 200      # frames that may leave at once after a quiet spell
IN_FLIGHT_MAX = 500      # frames handed to the socket and not sent yet (the relay unreachable)
WAITING_MAX = 2000       # frames on disk past which a client goes back to its own socket
# The frames of a session the relay sends to every socket of the computer: a client gets
# those of its own project.
PROJECT_FRAMES = frozenset({"command", "command_update", "command_delete", "project_delete"})
SENT = "_hub_sent"       # a frame's private key: what to call once the socket has taken it


def hub_dir(state_dir: Path) -> Path:
    return Path(state_dir) / "hub"


def _write(path: Path, doc: dict) -> None:
    """Whole or absent: a reader never sees half a file. 0600, like the feeds beside it."""
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(3)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(doc))
    os.replace(tmp, path)


def _read(path: Path) -> dict | None:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _frames(folder: Path) -> list[Path]:
    """The frame files of a folder, oldest first (names start with the time they were written)."""
    try:
        names = sorted(e.name for e in os.scandir(folder) if e.name[0].isdigit() and e.name.endswith(".json"))
    except OSError:
        return []
    return [folder / n for n in names]


def _runs(doc: dict | None) -> bool:
    """True while the process a heartbeat or a client's meta names is running."""
    try:
        pid = int((doc or {}).get("pid") or 0)
    except (TypeError, ValueError):
        return False
    return pid > 0 and compat.pid_alive(pid)  # pid 0 would ask about our own process group


def _client_of(name: str) -> str:
    """The client that wrote an outbox file: ``<ns>-<pid>-<random>-<n>.json``."""
    parts = name.split("-")
    return "-".join(parts[1:3]) if len(parts) >= 4 else ""


def alive(state_dir: Path) -> dict | None:
    """The supervisor's heartbeat when it is forwarding right now, else None."""
    path = hub_dir(state_dir) / "alive"
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        return None
    doc = _read(path)
    if age > ALIVE_FRESH_S or not _runs(doc):
        return None
    return doc


def usable(state_dir: Path) -> dict | None:
    """The heartbeat a client may rely on, or None: then it opens its own socket as before.
    A heartbeat that is only stale gets a moment, since a computer that just woke runs the
    hook before its supervisor's next tick."""
    path = hub_dir(state_dir) / "alive"
    deadline = time.monotonic() + ALIVE_WAIT_S
    while True:
        doc = alive(state_dir)
        if doc is not None:
            return doc if int(doc.get("waiting") or 0) < WAITING_MAX and not doc.get("closing") else None
        if not _runs(_read(path)) or time.monotonic() >= deadline:
            return None
        time.sleep(0.1)


class HubLink:
    """A client's two folders: frames for the relay go to the outbox, its own come back."""

    def __init__(self, state_dir: Path, project_id: str, port: int = 0):
        self.id = f"{os.getpid()}-{secrets.token_hex(4)}"
        self.project_id = project_id
        self.state_dir = Path(state_dir)
        self._port = port
        self._n = 0
        self._lock = threading.Lock()
        root = hub_dir(state_dir)
        self._outbox = root / "outbox"
        self._dir = root / "clients" / self.id
        self._outbox.mkdir(parents=True, exist_ok=True)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._udp: socket.socket | None = None
        try:  # where the hub says "a frame for you"; also the socket the nudges leave from
            self._udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._udp.bind(("127.0.0.1", 0))
            mine = self._udp.getsockname()[1]
        except OSError:
            self._udp, mine = None, 0
        self._wake_port = mine
        _write(self._dir / "meta.json", {"project_id": project_id, "pid": os.getpid(), "port": mine})

    def new_req(self) -> str:
        """A request id the hub can route home by its prefix, with no table to keep."""
        return f"{self.id}.{secrets.token_hex(8)}"

    def send(self, frame: dict) -> None:
        with self._lock:
            self._n += 1
            name = f"{time.time_ns():020d}-{self.id}-{self._n:06d}.json"
        _write(self._outbox / name, frame)
        self._nudge()

    def _nudge(self) -> None:
        udp = self._udp
        if not self._port or udp is None:
            return
        try:
            udp.sendto(b"1", ("127.0.0.1", self._port))
        except OSError:
            pass  # the supervisor looks by itself a moment later

    def wait(self, seconds: float) -> None:
        """Until the hub says a frame arrived, somebody calls ``wake``, or the time is up."""
        udp = self._udp
        if udp is None:
            time.sleep(min(seconds, 0.05))
            return
        try:
            udp.settimeout(seconds)
            udp.recv(16)
        except OSError:  # the timeout, mostly; or closed under us
            pass

    def wake(self) -> None:
        """End a ``wait`` now (from another thread: the transport is stopping)."""
        udp = self._udp
        if udp is None or not self._wake_port:
            return
        try:
            udp.sendto(b"0", ("127.0.0.1", self._wake_port))
        except OSError:
            pass

    def receive(self) -> list[dict]:
        """The frames that arrived since the last call, oldest first; each is taken once."""
        got = []
        for path in _frames(self._dir):
            doc = _read(path)
            path.unlink(missing_ok=True)
            if doc is not None:
                got.append(doc)
        return got

    def forwarding(self) -> bool | None:
        """True while the supervisor forwards; None when it says it is closing (the setting
        went off: leave now, it sends what is written); False when there is no heartbeat."""
        beat = alive(self.state_dir)
        if beat is None:
            return False
        self._port = int(beat.get("port") or 0)  # a supervisor that started again listens elsewhere
        return None if beat.get("closing") else True

    def reclaim(self) -> list[dict]:
        """Take back what this client wrote and no supervisor sent, oldest first: the client
        sends it on its own socket, ahead of anything newer."""
        frames = []
        for path in _frames(self._outbox):
            if _client_of(path.name) != self.id:
                continue
            doc = _read(path)
            path.unlink(missing_ok=True)
            if doc is not None:
                frames.append(doc)
        return frames

    def close(self) -> None:
        shutil.rmtree(self._dir, ignore_errors=True)
        udp, self._udp = self._udp, None
        if udp is not None:
            udp.close()


class Hub:
    """The supervisor's half: forwards the outbox through its socket and hands the relay's
    frames to the clients they are for. ``enabled()`` is asked again and again, so the
    setting takes effect without a restart; while it is off this thread only sleeps."""

    def __init__(self, state_dir: Path, transport, enabled: Callable[[], bool],
                 log: Callable[[str], None] = lambda msg: None):
        # Called with True when the setting came on after the start (the supervisor then
        # starts the daemons again, which brings them here) and with False when it went off.
        self.on_change: Callable[[bool], None] | None = None
        self.ready = threading.Event()  # the first look at the setting is done
        self._root = hub_dir(state_dir)
        self._outbox = self._root / "outbox"
        self._clients = self._root / "clients"
        self._transport = transport
        self._enabled = enabled
        self._log = log
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._udp: socket.socket | None = None
        self._port = 0
        self._lock = threading.Lock()
        self._in_flight: set[str] = set()
        self._tokens = float(FORWARD_BURST)
        self._refilled = time.monotonic()
        self._last_client = ""
        self._n = 0
        self.forwarded = 0

    # ── life cycle ────────────────────────────────────────────────────────────

    def start(self) -> Hub:
        if self._thread is None:
            self._transport.tap = self.route
            self._thread = threading.Thread(target=self._run, name="aaw-hub", daemon=True)
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
        self._close()

    def _open(self) -> None:
        self._outbox.mkdir(parents=True, exist_ok=True)
        self._clients.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self._root, 0o700)
        except OSError:
            pass
        try:
            self._udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._udp.bind(("127.0.0.1", 0))
            self._port = self._udp.getsockname()[1]
        except OSError as e:  # no wake-ups then, only the regular look
            self._log(f"hub: no loopback port ({e}); the outbox is read every {POLL_S} s")
            self._udp, self._port = None, 0

    def _close(self) -> None:
        (self._root / "alive").unlink(missing_ok=True)
        if self._udp is not None:
            self._udp.close()
        self._udp, self._port = None, 0

    def _wait(self, seconds: float) -> None:
        """Until a client says it wrote something, or the time is up."""
        if self._udp is None:
            self._stop.wait(seconds)
            return
        try:
            self._udp.settimeout(seconds)
            self._udp.recv(16)
        except OSError:  # the timeout, mostly
            pass

    def _run(self) -> None:
        on = want = wanted = False
        beat = reaped = asked = 0.0
        first = True
        while not self._stop.is_set():
            try:
                if not on or time.monotonic() - asked >= SETTING_EVERY_S:
                    want = bool(self._enabled())
                    asked = time.monotonic()
                if want and not on:
                    self._open()
                    self._log("hub: this connection now carries the hooks and the session daemons")
                    beat = 0.0
                elif on and not want and not _frames(self._outbox) and not self._living_clients():
                    self._close()  # what was written before the switch has gone out, and everyone left
                    self._log("hub: off")
                    on = False
                on = on or want
                if on:
                    now = time.monotonic()
                    waiting = self.forward()
                    if now - beat >= ALIVE_EVERY_S or want != wanted:
                        doc = {"pid": os.getpid(), "port": self._port, "waiting": waiting,
                               "forwarded": self.forwarded, "per_minute": self._per_minute()}
                        if not want:
                            doc["closing"] = True  # clients leave; this thread sends what they wrote
                        _write(self._root / "alive", doc)
                        beat = now
                if want != wanted and not first and self.on_change is not None:
                    self.on_change(want)
                wanted, first = want, False
                self.ready.set()
                if not on:
                    self._stop.wait(IDLE_S)
                    continue
                if now - reaped >= REAP_EVERY_S:
                    self.reap()
                    reaped = now
            except Exception as e:  # noqa: BLE001 - the hub must outlive one bad file or a full disk
                self._log(f"hub: {e}")
            self._wait(POLL_S)

    # ── to the relay ──────────────────────────────────────────────────────────

    def _per_minute(self) -> int:
        """What may leave in a minute: a share of the budget the relay granted this socket."""
        granted = int(getattr(self._transport, "frames_per_minute", 0) or 0)
        return int(granted * FORWARD_SHARE) if granted > 0 else FORWARD_PER_MINUTE

    def _living_clients(self) -> bool:
        try:
            entries = [e.path for e in os.scandir(self._clients) if e.is_dir()]
        except OSError:
            return False
        return any(_runs(_read(Path(p) / "meta.json")) for p in entries)

    def _allowance(self) -> int:
        now = time.monotonic()
        self._tokens = min(float(FORWARD_BURST), self._tokens + (now - self._refilled) * self._per_minute() / 60)
        self._refilled = now
        return int(self._tokens)

    def forward(self) -> int:
        """Hand the oldest waiting frames to the socket, as many as the budget allows.
        Returns how many are on disk still. A file goes only once its frame has left."""
        files = _frames(self._outbox)
        allowed = self._allowance()
        for path in files:
            with self._lock:
                if path.name in self._in_flight:
                    continue
                if allowed <= 0 or len(self._in_flight) >= IN_FLIGHT_MAX:
                    break
                self._in_flight.add(path.name)
            frame = _read(path)
            if frame is None or not isinstance(frame.get("type"), str):
                # Listed a moment ago and gone now: its frame left between the two (the
                # socket's callback removed it), or its client took it back. Seen on the
                # first night as a false "dropped" line.
                if path.exists():
                    self._log(f"hub: dropped an unreadable frame ({path.name})")
                self._sent(path)
                continue
            allowed -= 1
            self._tokens -= 1
            if frame["type"] in PROJECT_FRAMES:
                # The relay forwards a socket's frame to the computer's other sockets, never
                # back to the one it came from, and all clients share one socket here: what
                # one of them writes for a session, the others of that session get from us.
                sender = _client_of(path.name)
                for client in self._clients_of(frame.get("project_id")):
                    if client != sender:
                        self._deliver(client, frame)
            frame[SENT] = lambda p=path: self._sent(p, forwarded=True)
            self._transport._send(frame)
        return len(files)

    def _sent(self, path: Path, forwarded: bool = False) -> None:
        path.unlink(missing_ok=True)
        with self._lock:
            self._in_flight.discard(path.name)
            if forwarded:
                self.forwarded += 1
                self._last_client = _client_of(path.name)

    # ── from the relay ────────────────────────────────────────────────────────

    def route(self, frame: dict) -> None:
        """Called for every frame the supervisor's socket receives. A reply goes to the client
        that asked (its id starts the ``req``), a session's frame to the clients of that
        session, a refusal to the client whose frame went out last: the relay answers one
        socket's frames in order."""
        kind = frame.get("type")
        req = frame.get("req")
        if isinstance(req, str) and "." in req:
            self._deliver(req.split(".", 1)[0], frame)
        elif kind in PROJECT_FRAMES:
            project = frame.get("project_id")
            for client in self._clients_of(project):
                self._deliver(client, frame)
        elif kind == "error" and self._last_client:
            self._deliver(self._last_client, frame)

    def _clients_of(self, project_id) -> list[str]:
        try:
            names = [e.name for e in os.scandir(self._clients) if e.is_dir()]
        except OSError:
            return []
        return [n for n in names if (_read(self._clients / n / "meta.json") or {}).get("project_id") == project_id]

    def _deliver(self, client: str, frame: dict) -> None:
        folder = self._clients / client
        if not client or os.sep in client or not folder.is_dir():
            return
        with self._lock:
            self._n += 1
            name = f"{time.time_ns():020d}-{self._n:06d}.json"
        try:
            _write(folder / name, frame)
        except OSError:
            return  # the client closed in this instant
        port = (_read(folder / "meta.json") or {}).get("port")
        if isinstance(port, int) and port > 0 and self._udp is not None:
            try:
                self._udp.sendto(b"1", ("127.0.0.1", port))
            except OSError:
                pass  # it looks by itself within CLIENT_POLL_S

    def reap(self) -> None:
        """Remove the folders of clients that died without closing."""
        try:
            entries = [e for e in os.scandir(self._clients) if e.is_dir()]
        except OSError:
            return
        for entry in entries:
            meta = _read(Path(entry.path) / "meta.json")
            if meta is None:
                # No meta yet is a client being born; one that stays so is debris.
                try:
                    if time.time() - entry.stat().st_mtime < REAP_EVERY_S:
                        continue
                except OSError:
                    continue
            elif _runs(meta):
                continue
            shutil.rmtree(entry.path, ignore_errors=True)
