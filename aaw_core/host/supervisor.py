"""The supervisor: the always-on part of the host.

Runs as a user service (systemd on Linux, launchd on macOS) or in the foreground via
``aaw supervisor``:
  - keeps <state dir>/enabled present while running, removes it on shutdown
  - registers hooks for every installed agent on start
  - heartbeat to the computer document every 60 s (status, last seen, detected agents)
  - on start: restarts every daemon for a live tmux session (fresh code, no ghosts)
  - every 30 s: orphan restart, stopped-session reconcile, stuck-command restart, and an
    optional desktop "waiting for your answer" alert
  - answers the phone's requests: start a stopped session, start a new one at a browsed
    folder, list a folder, read a file (paths fenced to the browse roots; names, paths
    and contents encrypted with the session key)
"""

from __future__ import annotations

import json
import os
import queue
import signal
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from cryptography.exceptions import InvalidTag

from aaw_core import compat, encryption
from aaw_core.config import Settings, load_settings, make_private
from aaw_core.hooks.common import NO_KEY_MESSAGE, desktop_banner, read_key, set_mobile_mode
from aaw_core.host import fs, hooks_installer, mempressure, sessions
from aaw_core.host.identity import load_identity
from aaw_core.host.session_id import resolve
from aaw_core.host.state import safe_id
from aaw_core.transport.relay import RelayTransport

HEARTBEAT_EVERY = 60
WATCHDOG_EVERY = 30
STOPPED_STREAK = 4  # ~2 min at the watchdog cadence before a missing session is written stopped
STUCK_COMMAND_AGE = 90
SLOW_DUTY_S = 2.0  # a watchdog duty slower than this is logged, so a slow relay or tmux shows up
# Requests that start or stop a daemon share the session lock with the watchdog's duties;
# the file requests do not touch sessions and are answered at once, whatever the duties do.
SEALED_NOTICE = ("This computer now seals everything it exchanges with your phones (protocol 2): the relay "
                 "can carry it and cannot read it, change it or act on it. Your phones stay linked. They need "
                 "Agents At Work 2.20 or later; an older app shows nothing new until it is updated. Messages "
                 "from before this update stay on this computer (`aaw feed`) and are not shown on the phones.")
SESSION_REQUESTS = frozenset({"start_session", "stop_session", "new_session", "share_add", "share_remove",
                              "delete_session"})
# A guest of a shared session asks under these kinds (the relay renames its request and
# adds `scope`, the session): the files are fenced to that session's folder.
GUEST_PREFIX = "guest_"
GUEST_FILE_REQUESTS = frozenset({"fs_browse", "fs_fetch", "fs_attach"})
SUPERVISOR_PROJECT = "_supervisor"  # its own channel on the relay; never a session id
MEMORY_PRESSURE_NOTICE = ("{name} is critically low on memory: agent sessions may freeze "
                          "or be killed. Close heavy apps (emulators, simulators, browsers) "
                          "to recover.")


def platform_name() -> str:
    """What the phones read to pick the computer's icon and its hints: macos, windows or linux."""
    if sys.platform == "darwin":
        return "macos"
    return "windows" if compat.WINDOWS else "linux"


class Supervisor:
    def __init__(self, settings: Settings, *, transport: RelayTransport | None = None):
        self.settings = settings
        self.running = True
        self.session_lock = threading.Lock()  # daemons are started by duties and by requests
        # Session requests wait here for the session lock on a thread of their own
        # (_session_loop), once run() has started it; before that they are answered inline.
        self.session_requests: queue.Queue | None = None
        self.transport = transport
        if transport is not None and getattr(transport, "serves_requests", True) is False:
            # A transport that does not say `serves` is handed no requests by the relay.
            transport.serves_requests = True
        self.enc_key = read_key(settings)
        self.cache: dict[str, dict] = {}  # project id -> {status, agent, path, pending_question_id}
        self.missing_streak: dict[str, int] = {}
        self.pending_since: dict[str, float] = {}
        self.alerted_questions: set[str] = set()
        self.computer_name = settings.computer_name
        self.pressure = mempressure.PressureMonitor()
        self.memory_critical = False  # set by check_memory_pressure, read by restart_stuck

    # ── logging ───────────────────────────────────────────────────────────────

    def log(self, msg: str) -> None:
        line = f"[{datetime.now().astimezone():%Y-%m-%d %H:%M:%S}] {msg}"
        print(line, flush=True)
        try:
            self.settings.logs_dir.mkdir(parents=True, exist_ok=True)
            with self.settings.supervisor_log_file.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    # ── setup ─────────────────────────────────────────────────────────────────

    def connect(self) -> bool:
        """The supervisor's own relay connection. Waits (with a periodic hint) until the host
        is linked; returns False only when asked to stop meanwhile."""
        warned = 0.0
        while self.running:
            ident = load_identity(self.settings)
            if self.settings.relay_url and ident is not None and read_key(self.settings) is None:
                if time.time() - warned > 60:
                    self.log(NO_KEY_MESSAGE.format(path=self.settings.session_key_file))
                    warned = time.time()
            elif self.settings.relay_url and ident is not None:
                self.computer_name = ident.computer_name
                self.enc_key = read_key(self.settings)
                self.transport = RelayTransport(
                    relay_url=self.settings.relay_url, token=ident.token, computer_id=ident.computer_id,
                    project_id=SUPERVISOR_PROJECT, sessions_dir=self.settings.sessions_dir,
                    computer_name=ident.computer_name, enc_key=self.enc_key, serves_requests=True,
                    level=self.settings.protocol,
                ).start()
                return True
            if time.time() - warned > 60:
                self.log("waiting: set AAW_RELAY_URL and run `aaw link` on this machine")
                warned = time.time()
            time.sleep(5)
        return False

    def decrypt(self, value) -> str:
        """Plaintext, or "" when the value is encrypted and cannot be read here (no key, or a
        re-paired key). Ciphertext is never returned as if it were a path."""
        if self.settings.protocol == 2:
            return value if isinstance(value, str) else ""  # the request was opened whole
        if isinstance(value, str) and encryption.is_encrypted(value):
            if not self.enc_key:
                return ""
            try:
                return encryption.decrypt(value, self.enc_key)
            except (InvalidTag, ValueError, KeyError):
                return ""
        return value or ""

    def encrypt(self, value: str | None) -> str | None:
        if not value or self.settings.protocol == 2:
            return value  # at level 2 the response is sealed whole
        return encryption.encrypt(value, self.enc_key) if self.enc_key else value

    # ── duties ────────────────────────────────────────────────────────────────

    def enter_protocol_2(self) -> None:
        """At level 2: seal the documents an earlier engine wrote, and the first time, say
        what changed. Phones stay linked (the key is the same); only the app must be 2.20."""
        if self.settings.protocol != 2:
            return
        try:
            moved = self.transport.reseal_projects()
            if moved:
                self.log(f"protocol 2: sealed the documents of {moved} sessions")
        except Exception as e:  # noqa: BLE001 - the next start tries again
            self.log(f"protocol 2: could not seal the older documents yet: {e}")
        try:  # a document the relay lost, or one made anew, has no slips for its guests
            for pid in self.transport.sessions_with_guests():
                self.transport.publish_guest_keys(pid)
        except Exception as e:  # noqa: BLE001
            self.log(f"protocol 2: could not write the guests' keys: {e}")
        marker = self.settings.sealed_since_file
        if not marker.exists():
            marker.write_text(str(int(time.time())), encoding="utf-8")
            self.log(SEALED_NOTICE)

    def heartbeat(self) -> None:
        try:
            scoot = sessions.scoot_status()
            # Why scoot has no models from a provider (0.1.18), for the phone's agent picker.
            # Encrypted: a provider's error can quote part of a key or an account.
            errors = scoot[1] if scoot is not None else {}
            # A newer scoot on PyPI (0.1.22), for the same picker. Encrypted: the update
            # command can name the path of the Python that holds scoot.
            update = sessions.scoot_update(self.settings) if scoot is not None else None
            # A newer aaw-core on PyPI than this engine (0.1.28): `aaw status` says so, but
            # nobody reads it on a headless machine. None inside the Mac app, which offers
            # its own update. Encrypted for the same reason as scoot's.
            engine = sessions.engine_update(self.settings)
            self.transport.update_computer(
                status="online", platform=platform_name(), detected_agents=hooks_installer.detected_agents(),
                scoot_models=scoot[0] if scoot is not None else [],
                scoot_errors_enc=self.transport.encrypt_field(json.dumps(errors, sort_keys=True)) if errors else "",
                scoot_update_enc=self.transport.encrypt_field(json.dumps(update, sort_keys=True)) if update else "",
                engine_update_enc=self.transport.encrypt_field(json.dumps(engine, sort_keys=True)) if engine else "")
        except Exception as e:  # noqa: BLE001 - a heartbeat must never stop the loop
            self.log(f"heartbeat failed: {e}")

    def refresh_cache(self) -> None:
        try:
            docs = self.transport.list_projects()
        except Exception as e:  # noqa: BLE001
            self.log(f"project read failed: {e}")
            return
        self.cache = {
            pid: {"status": d.get("status") or "running", "agent": d.get("agent"),
                  "path": self.decrypt(d.get("project_path")),
                  "pending_question_id": d.get("pending_question_id") or ""}
            for pid, d in docs.items() if not pid.startswith("_") and safe_id(pid)
        }
        try:
            self.transport.mirror_projects(docs)
        except Exception as e:  # noqa: BLE001 - the mirror is for a local GUI; never the loop's problem
            self.log(f"project mirror failed: {e}")

    def agent_for(self, project: str) -> str:
        """The live tmux session's own AAW_AGENT is authoritative for what runs in the pane
        now; the previous daemon's --agent and the cache go stale once a folder that ran
        Claude is reused by another agent."""
        return (sessions.session_agent(project) or sessions.running_daemon_agent(self.settings, project)
                or (self.cache.get(project) or {}).get("agent") or "claude")

    def restart_all_daemons(self) -> None:
        live = sessions.list_sessions()
        if not live:
            return
        self.log(f"start: restarting {len(live)} daemon(s) for live session(s)")
        for s in live:
            for line in sessions.refresh_daemon(self.settings, Path(s.path), s.project, self.agent_for(s.project)):
                if "is working" in line:
                    self.log(f"start: {line}")

    def restart_orphans(self) -> None:
        for s in sessions.list_sessions():
            if not sessions.daemon_pid(self.settings, s.project):
                self.log(f"orphan: {s.project} has no daemon, restarting")
                sessions.start_daemon(self.settings, Path(s.path), s.project, self.agent_for(s.project))

    def reconcile_stopped(self) -> None:
        live = {s.project for s in sessions.list_sessions()}
        tracked = set()
        for pid, data in list(self.cache.items()):
            if data.get("status") == "stopped" or pid in live:
                continue
            tracked.add(pid)
            streak = self.missing_streak.get(pid, 0) + 1
            self.missing_streak[pid] = streak
            if streak < STOPPED_STREAK:
                continue
            self.log(f"reconcile: {pid} has no live tmux session after {streak} checks, writing stopped")
            self.transport.set_project_fields(
                pid, {"status": "stopped", "last_event_ts": int(time.time()), "pending_question_id": ""})
            data["status"] = "stopped"
        self.missing_streak = {k: v for k, v in self.missing_streak.items() if k in tracked}

    def restart_stuck(self) -> None:
        """A live session whose oldest unconsumed command is old has a wedged daemon."""
        if self.memory_critical:
            # Under critical memory pressure a slow daemon is the machine thrashing, not a
            # wedge; restarting it would pile more load on and the command is not really
            # stuck. Stand down until pressure clears (seen live 2026-10-01).
            return
        for s in sessions.list_sessions():
            try:
                docs = self.transport.list_commands(s.project)
            except Exception as e:  # noqa: BLE001 - the relay may be away; try the next session
                self.log(f"stuck check skipped for {s.project}: {e}")
                continue
            oldest = min((d.get("ts") or 0 for d in docs if d.get("type") == "command"
                          and not d.get("deliver_at")), default=None)
            if not oldest:
                continue
            age = time.time() - oldest / 1000.0
            if age >= STUCK_COMMAND_AGE:
                self.log(f"stuck: {s.project} has an unconsumed command for {int(age)} s, restarting daemon")
                sessions.start_daemon(self.settings, Path(s.path), s.project, self.agent_for(s.project))

    def check_waiting_alerts(self) -> None:
        """A desktop "waiting for your answer" banner when a phone question sits unanswered
        past waiting_alert_seconds (0 = off), for when you are at the desk and the push is
        muted."""
        threshold = self.settings.waiting_alert_seconds
        if threshold <= 0 or not self.settings.local_notifications:
            self.pending_since.clear()
            return
        now = time.time()
        still_waiting: set[str] = set()
        for pid, c in self.cache.items():
            qid = c.get("pending_question_id") or ""
            if not qid:
                continue
            still_waiting.add(pid)
            since = self.pending_since.setdefault(pid, now)
            if qid in self.alerted_questions or (now - since) < threshold:
                continue
            self.alerted_questions.add(qid)
            desktop_banner(f"{pid} is waiting for your answer", (c.get("agent") or "agent").capitalize())
        self.pending_since = {p: t for p, t in self.pending_since.items() if p in still_waiting}
        if len(self.alerted_questions) > 500:
            self.alerted_questions.clear()

    # ── phone requests ────────────────────────────────────────────────────────

    def check_memory_pressure(self) -> None:
        """Sample pressure; warn the phone once on sustained critical, badge the computer
        document, and clear both on recovery. Also flips self.memory_critical so the stuck
        watchdog stands down during an episode."""
        should_warn, is_critical, should_clear = self.pressure.tick()
        self.memory_critical = is_critical
        if should_warn:
            self.log("memory pressure critical: warning the phone and badging the computer")
            try:
                self.transport.write_notification(
                    MEMORY_PRESSURE_NOTICE.format(name=self.computer_name), level="warning")
            except Exception as e:  # noqa: BLE001
                self.log(f"could not send the memory-pressure notice: {e}")
            try:
                self.transport.update_computer(memory_pressure="critical")
            except Exception as e:  # noqa: BLE001
                self.log(f"could not badge the computer: {e}")
        elif should_clear:
            self.log("memory pressure back to normal; clearing the badge")
            try:
                self.transport.update_computer(memory_pressure="")
            except Exception as e:  # noqa: BLE001
                self.log(f"could not clear the computer badge: {e}")

    def serve_requests(self, wait: float = 0.0) -> None:
        """Answer every phone request waiting in the transport's queue (the first may be
        waited for up to ``wait`` seconds). Runs on its own thread (_serve_loop): the
        watchdog's duties make relay round trips and tmux calls for every session, and a
        folder listing or a file the phone asked for used to wait behind all of them (6 to
        20 s measured on 2026-10-20 with nine sessions). A request that starts or stops a
        daemon takes the session lock the duties hold, so the two never race."""
        requests = getattr(self.transport, "requests", None)
        if requests is None:
            return
        block = wait > 0
        while True:
            try:
                frame = requests.get(timeout=wait) if block else requests.get_nowait()
            except queue.Empty:
                return
            block = False  # only the first get waits; the rest drain what is there
            if (frame.get("kind") or "") in SESSION_REQUESTS and self.session_requests is not None:
                # The duties hold the session lock for as long as they run (170 s once,
                # 2026-12-08, on a Mac out of memory), and a folder listing queued behind
                # one session request waited with it.
                self.session_requests.put(frame)
                continue
            self.answer(frame)

    def answer(self, frame: dict) -> None:
        payload = frame.get("payload") or {}
        kind = frame.get("kind") or ""
        if kind.startswith(GUEST_PREFIX):
            reply = self.handle_guest_request(kind[len(GUEST_PREFIX):], payload, frame.get("scope"))
        elif kind in SESSION_REQUESTS:
            with self.session_lock:
                reply = self.handle_request(kind, payload)
        else:
            reply = self.handle_request(kind, payload)
        for part in (self.response_parts(reply) if payload.get("parts") else [reply]):
            self.transport.respond(frame, part)

    def _serve_loop(self) -> None:
        while self.running:
            try:
                self.serve_requests(wait=1)
            except Exception as e:  # noqa: BLE001 - one bad request must not end the thread
                self.log(f"request thread: {e}")

    def _session_loop(self) -> None:
        while self.running:
            try:
                self.answer(self.session_requests.get(timeout=1))
            except queue.Empty:
                continue
            except Exception as e:  # noqa: BLE001 - one bad request must not end the thread
                self.log(f"session request thread: {e}")

    def handle_request(self, kind: str, payload: dict) -> dict:
        """Answer one request. Every error is a result code the phone renders; nothing
        here raises to the loop."""
        handler = {
            "start_session": self.req_start_session, "stop_session": self.req_stop_session,
            "new_session": self.req_new_session, "fs_browse": self.req_fs_browse, "fs_fetch": self.req_fs_fetch,
            "fs_attach": self.req_fs_attach, "start_ollama": self.req_start_ollama,
            "set_auto_approve": self.req_set_auto_approve,
            "share_add": self.req_share_add, "share_remove": self.req_share_remove,
            "delete_session": self.req_delete_session,
        }.get(kind)
        if handler is None:
            return {"error": "unknown_request"}
        try:
            return handler(payload or {})
        except Exception as e:  # noqa: BLE001 - one bad request must not take the supervisor down
            self.log(f"request {kind} failed: {e}")
            return {"error": "error"}

    def guest_folder(self, scope) -> str | None:
        """The folder of the session a guest was invited to, or None when there is no such
        session here or its folder cannot be read or is gone."""
        if not scope or not isinstance(scope, str):
            return None
        if scope not in self.cache:
            self.refresh_cache()
        path = (self.cache.get(scope) or {}).get("path")
        return path if path and Path(path).is_dir() else None

    def handle_guest_request(self, kind: str, payload: dict, scope) -> dict:
        """A file request from a guest of one session: browsing and fetching see that
        session's folder and nothing above or beside it (a link that leaves it is outside
        too, the fence compares real paths). An attachment is written where every phone's
        goes; the guest already holds the session it is for."""
        if kind == "set_auto_approve":  # a guest's switch is its own session's, whatever it names
            return self.handle_request(kind, {**(payload or {}), "project_id": scope})
        if kind not in GUEST_FILE_REQUESTS:
            return {"error": "unknown_request"}
        if kind == "fs_attach":
            return self.handle_request(kind, payload)
        folder = self.guest_folder(scope)
        if folder is None:
            self.log(f"guest {kind} refused: no folder for session {scope!r}")
            return {"error": fs.ERR_DENIED, "total_chunks": 0} if kind == "fs_fetch" else {"error": fs.ERR_DENIED}
        try:
            return (self.req_fs_browse if kind == "fs_browse" else self.req_fs_fetch)(payload or {}, [folder])
        except Exception as e:  # noqa: BLE001 - one bad request must not take the supervisor down
            self.log(f"guest request {kind} failed: {e}")
            return {"error": "error"}

    def req_start_session(self, payload: dict) -> dict:
        """Restart a stopped session under its own id (the phone's "Start" on a stopped card)."""
        pid = str(payload.get("project_id") or "")
        self.refresh_cache()
        doc = self.cache.get(pid)
        if not pid or doc is None:
            return {"result": "not_found"}
        if sessions.session_alive(pid):
            return {"result": "started", "session_id": pid}
        path, agent = doc["path"], doc.get("agent") or "claude"
        if not path:
            return {"result": "error"}  # a path this key cannot read
        if not Path(path).is_dir():
            self.log(f"remote start refused for {pid}: folder not found: {path}")
            self.transport.set_project_fields(pid, {
                "status": "stopped",
                "last_event_summary": self.encrypt(f"Folder not found on {self.computer_name}: {path}")})
            return {"result": "not_found"}
        return self._launch(pid, Path(path), agent, payload.get("model"))

    def req_stop_session(self, payload: dict) -> dict:
        pid = str(payload.get("project_id") or "")
        if not pid or not sessions.session_alive(pid):
            return {"result": "not_found"}
        for line in sessions.stop_session(self.settings, pid):
            self.log(line)
        # Right away, not when the dying daemon gets to it (a stop may kill it first).
        self.transport.set_project_fields(pid, {"status": "stopped", "last_event_ts": int(time.time()),
                                                "pending_question_id": ""})
        return {"result": "stopped", "session_id": pid}

    def req_set_auto_approve(self, payload: dict) -> dict:
        """The phone's auto-approve switch at level 2 (at level 1 it writes the field of
        the document itself). The computer keeps the value and says so on the document."""
        pid, value = payload.get("project_id"), payload.get("value")
        if self.settings.protocol != 2:
            return {"error": "unknown_request"}
        if not safe_id(pid) or not isinstance(value, bool):
            return {"result": "error"}
        if pid not in self.cache:
            self.refresh_cache()
        if pid not in self.cache:
            return {"result": "not_found"}
        self.transport.set_project_fields(pid, {"auto_approve": value})
        return {"result": "ok", "auto_approve": value}

    def req_delete_session(self, payload: dict) -> dict:
        """The phone's "delete session" at level 2, where the relay's `project_delete` frame
        is nobody's order: end the session if it runs, forget it here, and have the relay
        drop its rows. An owner's request only (it is sealed with the computer's key)."""
        pid = payload.get("project_id")
        if self.settings.protocol != 2 or self.transport is None:
            return {"error": "unknown_request"}
        if not safe_id(pid):
            return {"result": "error"}
        if pid not in self.cache:
            self.refresh_cache()
        if pid not in self.cache and not sessions.session_alive(pid):
            return {"result": "not_found"}
        # The session's daemon ends it the way it always has for a deletion: without writing
        # a last status, which would put the document back. It learns from this marker.
        marker = self.settings.delete_marker(pid)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        try:
            for line in sessions.stop_daemon(self.settings, pid):
                self.log(line)
            if sessions.session_alive(pid):  # no daemon was there to end it
                for line in sessions.stop_session(self.settings, pid):
                    self.log(line)
            self.transport.forget_project(pid)
        finally:
            marker.unlink(missing_ok=True)
        self.cache.pop(pid, None)
        self.log(f"session {pid} deleted on the owner's request")
        return {"result": "deleted", "session_id": pid}

    def req_share_add(self, payload: dict) -> dict:
        """The owner's phone invited a guest to a session (level 2): the guest's slip, with
        the session's keys, is written from now on. Never a guest's to ask: it is sealed
        with the computer's key, which a guest does not hold, and has no guest form."""
        label = payload.get("label") if isinstance(payload.get("label"), str) else ""
        add = (lambda pid, gid: self.transport.guest_add(pid, gid, label)) if self.transport else None
        return self._guest_change(payload, add)

    def req_share_remove(self, payload: dict) -> dict:
        """The owner's phone removed a guest: the session moves to a key that guest never
        gets (`RelayTransport.guest_remove`)."""
        return self._guest_change(payload, self.transport.guest_remove if self.transport else None)

    def _guest_change(self, payload: dict, change) -> dict:
        pid, guest_id = payload.get("project_id"), payload.get("guest_id")
        if self.settings.protocol != 2 or change is None:
            return {"error": "unknown_request"}
        if not safe_id(pid) or not isinstance(guest_id, str):
            return {"result": "error"}
        if pid not in self.cache:
            self.refresh_cache()
        if pid not in self.cache:
            return {"result": "not_found"}
        epoch = change(pid, guest_id)
        if epoch is None:
            return {"result": "error"}
        self.log(f"session {pid}: guests changed, its key is of epoch {epoch}")
        return {"result": "ok", "epoch": epoch}

    def req_start_ollama(self, payload: dict) -> dict:
        """The phone's "Start Ollama" next to a scoot whose Ollama models are missing
        (0.1.22). The heartbeat that follows carries the models scoot can serve now."""
        from aaw_core.host import ollama
        result = ollama.start(self.settings.state_dir / "ollama.log")
        self.log(f"remote start of Ollama: {result}")
        if result in ("running", "started"):
            self.heartbeat()
        return {"result": result}

    def req_new_session(self, payload: dict) -> dict:
        """Launch a brand-new session at a browsed folder. The id comes from the same
        resolver `aaw start` uses; the path is fenced to the browse roots even though the
        browser only offers paths this computer returned."""
        path = self.decrypt(payload.get("path_enc") or "")
        agent = payload.get("agent") or "claude"
        model = payload.get("model") or None
        intent = payload.get("intent")  # "parallel" waives the conflict check
        if not path:
            return {"result": "error"}
        if not fs.within_roots(path, self.settings.browse_roots):
            return {"result": "outside_roots"}
        if not os.path.exists(path):
            return {"result": "not_found"}
        if not os.path.isdir(path):
            return {"result": "not_a_dir"}
        if agent not in hooks_installer.detected_agents():
            return {"result": "agent_unavailable"}
        self.refresh_cache()
        known = sessions.known_sessions(
            {pid: {"project_path": c["path"], "agent": c.get("agent"), "status": c.get("status")}
             for pid, c in self.cache.items() if c.get("path")}, lambda v: v)
        res = resolve(fs.canon(path), agent, known)
        if res.action == "attach":
            return {"result": "started", "session_id": res.id}
        if res.alongside and intent != "parallel":
            out = {"result": "conflict", "conflict_agents": [k.agent for k in res.alongside if k.agent]}
            if len(res.alongside) == 1:
                out["conflict_session_id"] = res.alongside[0].id
            return out
        return self._launch(res.id, Path(fs.canon(path)), agent, model)

    def _launch(self, pid: str, path: Path, agent: str, model) -> dict:
        self.log(f"remote start: {pid} ({agent}) at {path}")
        set_mobile_mode(self.settings)  # phone activity: the session's first prompts go to the phone
        try:
            for line in sessions.start_session(self.settings, path, pid, agent, model=model):
                self.log(line)
        except sessions.SessionError as e:
            self.log(f"remote start failed for {pid}: {e}")
            if pid in self.cache:  # a restart: the stopped card says why (Ollama missing, no such model)
                self.transport.set_project_fields(pid, {"status": "stopped",
                                                        "last_event_summary": self.encrypt(str(e))})
            return {"result": "error"}
        return {"result": "started", "session_id": pid}

    def req_fs_browse(self, payload: dict, roots: list[str] | None = None) -> dict:
        if not self.enc_key:
            return {"error": fs.ERR_DENIED}  # names cannot leave the computer unencrypted
        path_enc = payload.get("path_enc")
        path = self.decrypt(path_enc) if path_enc else None
        if path_enc and not path:
            return {"error": fs.ERR_DENIED}  # ciphertext this key cannot read: not "home"
        res = fs.list_dir(path, roots or self.settings.browse_roots)
        entries = []
        for e in res["entries"]:
            row = {"name_enc": self.encrypt(e["name"]), "kind": e["kind"], "is_repo": e["is_repo"]}
            if "size" in e:
                row["size"] = e["size"]
            entries.append(row)
        return {
            "resolved_path_enc": self.encrypt(res["resolved_path"]),
            "parent_enc": self.encrypt(res["parent"]),
            "at_root": res["at_root"], "entries": entries, "truncated": res["truncated"], "error": res["error"],
        }

    def req_fs_fetch(self, payload: dict, roots: list[str] | None = None) -> dict:
        if not self.enc_key:
            return {"error": fs.ERR_DENIED, "total_chunks": 0}
        path = self.decrypt(payload.get("path_enc") or "")
        if not path:
            return {"error": fs.ERR_DENIED, "total_chunks": 0}
        if payload.get("download"):
            return self._fs_download_part(path, payload, roots)
        # A phone that can take the file in parts (one response frame per chunk, see
        # response_parts) may have a larger file; an older phone gets one frame and the
        # single-frame cap.
        in_parts = bool(payload.get("parts"))
        try:
            max_px = int(payload.get("max_px") or 0)  # a rendition to look at, not the original
        except (TypeError, ValueError):
            max_px = 0
        res = fs.fetch_file(path, roots or self.settings.browse_roots,
                            max_bytes=fs.MAX_FETCH_PARTS_BYTES if in_parts else None, max_px=max_px)
        if res["error"]:
            return {"error": res["error"], "total_chunks": 0}
        return {"mime": res["mime"], "size": res["size"], "total_chunks": len(res["chunks"]),
                "chunks": [self.encrypt(c) for c in res["chunks"]], "error": ""}

    def _fs_download_part(self, path: str, payload: dict, roots: list[str] | None) -> dict:
        """One part of a download of any file (0.1.28): the phone pulls part after part
        and writes them to disk, so a video does not have to fit in memory or in one
        reply. ``download: true`` comes back in the reply; an older engine does not know
        the flag and answers the old way, which is how the phone tells.

        The owner's phones only. A guest of a shared session keeps the viewer's types:
        a guest could otherwise take the folder's `.env` in one tap."""
        if roots is not None:
            return {"error": fs.ERR_DENIED, "total_chunks": 0, "download": True}
        try:
            part = int(payload.get("part") or 0)
        except (TypeError, ValueError):
            part = -1
        res = fs.fetch_part(path, self.settings.browse_roots, part)
        if res["error"]:
            return {"error": res["error"], "total_chunks": 0, "download": True}
        # No `part` in the reply: a phone reads `part` with `total_chunks` over 1 as one
        # frame of a reply sent in parts (response_parts) and waits for the rest, which
        # never comes. The phone knows which part it asked for.
        return {"mime": res["mime"], "size": res["size"], "mtime": res["mtime"],
                "total_chunks": res["total_chunks"], "download": True,
                "chunks": [self.encrypt(res["chunk"])], "error": ""}

    @staticmethod
    def response_parts(reply: dict) -> list[dict]:
        """A chunked reply as the response frames to send: one per chunk, each carrying
        the reply's other fields plus ``part`` (0-based). The relay caps a frame at 1 MiB,
        so a multi-chunk file cannot travel as one frame; the phone that asked with
        ``parts: true`` joins them by ``part`` up to ``total_chunks``. A reply with at most
        one chunk (or an error) goes as it is."""
        chunks = reply.get("chunks") or []
        if len(chunks) <= 1:
            return [reply]
        head = {k: v for k, v in reply.items() if k != "chunks"}
        return [{**head, "part": i, "chunks": [c]} for i, c in enumerate(chunks)]

    def req_fs_attach(self, payload: dict) -> dict:
        """Save a file the phone attached to a prompt and return its local path. This is
        the file-download channel in reverse: the phone sends encrypted base64 chunks (a
        downscaled photo in one request, or any allowed file one part per request, see
        _fs_attach_part), we decrypt each, write the file under the attachments dir, and
        hand back the path (encrypted) for the phone to reference in the prompt it then
        sends. Nothing is stored on the relay: the request is routed live, not persisted."""
        if not self.enc_key:
            return {"error": fs.ERR_DENIED}
        chunks_enc = payload.get("chunks") or []
        suffix = payload.get("suffix") or ".jpg"
        if payload.get("upload_id"):
            return self._fs_attach_part(payload, chunks_enc, suffix)
        chunks = [self.decrypt(c) for c in chunks_enc]
        # decrypt() returns "" for a chunk it cannot read (a wrong/re-paired key). If we were
        # given chunks but none decrypted, the upload is undecryptable here: deny it rather
        # than silently write an empty file.
        if chunks_enc and not any(chunks):
            return {"error": fs.ERR_DENIED}
        res = fs.save_attachment(chunks, suffix, str(self.settings.attachments_dir))
        if res["error"]:
            return {"error": res["error"]}
        return {"path_enc": self.encrypt(res["path"]), "size": res["size"], "error": ""}

    def _fs_attach_part(self, payload: dict, chunks_enc: list, suffix: str) -> dict:
        """One part of a file sent in parts (``upload_id``, 0-based ``part``,
        ``total_parts``, one encrypted chunk), for a file past the relay's 1 MiB frame cap.
        Each reply names the part it ``received``; the reply to the part that completes the
        file also carries ``path_enc``."""
        if len(chunks_enc) != 1:
            return {"error": fs.ERR_DENIED, "received": -1}
        chunk = self.decrypt(chunks_enc[0])
        if not chunk:
            return {"error": fs.ERR_DENIED, "received": -1}  # a key this computer cannot read
        res = fs.save_attachment_part(str(payload.get("upload_id")), payload.get("part"),
                                      payload.get("total_parts"), chunk, suffix,
                                      str(self.settings.attachments_dir))
        if res["error"]:
            return {"error": res["error"], "received": -1}
        out = {"received": res["received"], "size": res["size"], "error": ""}
        if res["path"]:
            out["path_enc"] = self.encrypt(res["path"])
            self.log(f"attachment received in {payload.get('total_parts')} parts ({res['size']} bytes)")
        return out

    # ── main loop ─────────────────────────────────────────────────────────────

    def run(self) -> None:
        def stop(signum, frame):
            self.running = False

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)

        make_private(self.settings.state_dir)
        hooks_installer.extend_path()  # a service's PATH lacks ~/.local/bin and friends
        self.settings.enabled_flag.write_text(str(int(time.time())), encoding="utf-8")
        self.log(f"supervisor starting (state dir {self.settings.state_dir})")
        try:
            hooks_installer.install_all(self.log)
        except OSError as e:
            self.log(f"hook install failed: {e}")
        if self.transport is None and not self.connect():
            return
        if not self.transport.wait_connected(15):
            self.log("relay not reachable yet; continuing, the transport reconnects on its own")
        self.log(f"computer {self.computer_name} ({self.transport.computer_id[:8]}...)")
        self.heartbeat()
        self.enter_protocol_2()
        self.refresh_cache()
        self.restart_all_daemons()

        self.session_requests = queue.Queue()
        threading.Thread(target=self._session_loop, name="aaw-session-requests", daemon=True).start()
        threading.Thread(target=self._serve_loop, name="aaw-requests", daemon=True).start()
        last_hb = time.time()
        last_wd = time.time()
        while self.running:
            time.sleep(1)
            now = time.time()
            if now - last_hb >= HEARTBEAT_EVERY:
                self.settings.enabled_flag.write_text(str(int(now)), encoding="utf-8")
                self.heartbeat()
                last_hb = now
            if now - last_wd >= WATCHDOG_EVERY:
                last_wd = now
                self.refresh_cache()
                # Pressure first, so memory_critical is current before restart_stuck reads it.
                for duty in (self.check_memory_pressure, self.restart_orphans, self.reconcile_stopped,
                             self.restart_stuck, self.check_waiting_alerts):
                    # A clock that stops while the computer sleeps: with the lid closed a
                    # duty that began before the nap was logged as taking two hours.
                    started = time.monotonic()
                    try:
                        with self.session_lock:
                            duty()
                    except Exception as e:  # noqa: BLE001 - one failed duty must not stop the others
                        self.log(f"{duty.__name__} failed: {e}")
                    if time.monotonic() - started > SLOW_DUTY_S:
                        self.log(f"{duty.__name__} took {time.monotonic() - started:.1f} s")

        self.log("supervisor stopping")
        try:
            self.transport.update_computer(status="offline")
            self.transport.stop()
        except Exception as e:  # noqa: BLE001
            self.log(f"could not record offline: {e}")
        self.settings.enabled_flag.unlink(missing_ok=True)


def main() -> int:
    Supervisor(load_settings()).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
