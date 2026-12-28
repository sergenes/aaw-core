"""The supervisor's decisions, with the relay and tmux stubbed out."""

from __future__ import annotations

import base64
from pathlib import Path

import pytest

from aaw_core.config import Settings
from aaw_core.encryption import decrypt, encrypt, generate_key_b64
from aaw_core.host import fs, hooks_installer, sessions
from aaw_core.host.supervisor import STOPPED_STREAK, Supervisor

KEY = generate_key_b64()


class FakeTransport:
    computer_id = "c1"

    def __init__(self, projects=None):
        self.projects = projects or {}
        self.computer_updates: list[dict] = []
        self.project_writes: list[tuple[str, dict]] = []
        self.commands: dict[str, list] = {}
        self.command_updates: list[tuple[str, str, dict]] = []
        self.commands_asked: list[str] = []
        self.commands_failing: set[str] = set()
        self.notifications: list[tuple[str, str]] = []
        self.requests = None  # a queue.Queue when a test feeds phone requests
        self.responses: list[tuple[str, dict]] = []

    def update_computer(self, **fields):
        self.computer_updates.append(fields)

    def encrypt_field(self, value):
        return encrypt(value, KEY)

    def write_notification(self, message, level, set_running=False):
        self.notifications.append((message, level))

    def list_projects(self):
        return self.projects

    def list_commands(self, project_id, timeout=None):
        if project_id in self.commands_failing:
            raise TimeoutError("relay away")
        self.commands_asked.append(project_id)
        return self.commands.get(project_id, [])

    def set_project_fields(self, project_id, fields):
        self.project_writes.append((project_id, fields))

    def update_command_fields(self, project_id, command_id, fields):
        self.command_updates.append((project_id, command_id, fields))

    def mirror_projects(self, docs):
        self.mirrored = docs


    def respond(self, request, payload):  # phone requests, fed by a test through `requests`
        self.responses.append((request.get("req"), payload))

@pytest.fixture
def sup(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    settings = Settings(state_dir=tmp_path / "state", relay_url="ws://x", computer_name="box", keep_awake=False,
                        browse_roots=(str(home),))
    settings.state_dir.mkdir()
    settings.session_key_file.write_text(KEY, encoding="utf-8")
    s = Supervisor(settings, transport=FakeTransport())
    s.home = home
    monkeypatch.setattr(sessions, "list_sessions", list)
    monkeypatch.setattr(sessions, "session_agent", lambda p: None)
    monkeypatch.setattr(sessions, "scoot_status", lambda: None)
    monkeypatch.setattr(hooks_installer, "detected_agents", lambda: ["claude", "codex"])
    return s


def test_fs_browse_answers_encrypted_and_fenced(sup):
    (sup.home / "proj").mkdir()
    reply = sup.handle_request("fs_browse", {})
    assert reply["error"] == "" and reply["at_root"] and reply["parent_enc"] is None
    assert decrypt(reply["resolved_path_enc"], KEY) == fs.canon(str(sup.home))
    assert decrypt(reply["entries"][0]["name_enc"], KEY) == "proj"
    outside = sup.handle_request("fs_browse", {"path_enc": encrypt("/", KEY)})
    assert outside["error"] == fs.ERR_OUTSIDE_ROOTS
    foreign = sup.handle_request("fs_browse", {"path_enc": encrypt("/x", generate_key_b64())})
    assert foreign["error"] == fs.ERR_DENIED  # undecryptable is never treated as "home"


def test_fs_fetch_round_trip(sup):
    (sup.home / "a.md").write_text("hello", encoding="utf-8")
    reply = sup.handle_request("fs_fetch", {"path_enc": encrypt(str(sup.home / "a.md"), KEY)})
    assert reply["error"] == "" and reply["mime"] == "text/markdown" and reply["total_chunks"] == 1
    assert base64.b64decode(decrypt(reply["chunks"][0], KEY)) == b"hello"
    assert sup.handle_request("fs_fetch", {})["error"] == fs.ERR_DENIED


def test_any_file_downloads_part_by_part(sup, monkeypatch):
    """0.1.28: a video, a zip, a build. The phone pulls part after part and writes them
    to disk; the engine reads one slice per request and keeps nothing in between."""
    monkeypatch.setattr(fs, "RAW_CHUNK", 4)
    movie = sup.home / "demo.mp4"
    movie.write_bytes(b"0123456789")  # 3 parts
    got = b""
    for part in range(3):
        reply = sup.handle_request("fs_fetch", {"path_enc": encrypt(str(movie), KEY), "download": True, "part": part})
        assert reply["error"] == "" and reply["download"] is True
        assert (reply["size"], reply["total_chunks"], reply["mime"]) == (10, 3, "video/mp4")
        # A phone takes `part` with `total_chunks` over 1 for one frame of a reply sent in
        # parts and waits for the others (seen 2026-12-01: the first download sat at
        # "0 bytes" for good). Each download reply is a whole answer.
        assert "part" not in reply
        assert sup.response_parts(reply) == [reply]
        assert reply["mtime"] == int(movie.stat().st_mtime)
        assert len(reply["chunks"]) == 1
        got += base64.b64decode(decrypt(reply["chunks"][0], KEY))
    assert got == b"0123456789"
    past = sup.handle_request("fs_fetch", {"path_enc": encrypt(str(movie), KEY), "download": True, "part": 3})
    assert past == {"error": fs.ERR_NOT_FOUND, "total_chunks": 0, "download": True}
    # without the flag the viewer's allowlist still holds
    assert sup.handle_request("fs_fetch", {"path_enc": encrypt(str(movie), KEY)})["error"] == fs.ERR_UNSUPPORTED
    # an unknown type, and an empty file: one empty part
    blob = sup.home / "build.xyz123"
    blob.write_bytes(b"")
    reply = sup.handle_request("fs_fetch", {"path_enc": encrypt(str(blob), KEY), "download": True})
    assert (reply["mime"], reply["size"], reply["total_chunks"]) == ("application/octet-stream", 0, 1)
    assert reply["chunks"] == [""]  # nothing to encrypt, as for an empty file in the viewer


def test_a_download_stays_inside_the_browse_roots(sup):
    reply = sup.handle_request("fs_fetch", {"path_enc": encrypt("/etc/hosts", KEY), "download": True})
    assert reply == {"error": fs.ERR_OUTSIDE_ROOTS, "total_chunks": 0, "download": True}
    reply = sup.handle_request("fs_fetch", {"path_enc": encrypt(str(sup.home), KEY), "download": True})
    assert reply["error"] == fs.ERR_NOT_A_FILE


def test_serve_requests_drains_the_queue_and_splits_parts(sup, monkeypatch):
    import queue as q
    import time

    monkeypatch.setattr(fs, "RAW_CHUNK", 4)
    (sup.home / "a.md").write_text("hello world!", encoding="utf-8")  # 3 chunks
    sup.transport.requests = q.Queue()
    sup.transport.responses = []
    sup.transport.requests.put({"req": "r1", "kind": "fs_browse", "payload": {}})
    sup.transport.requests.put({"req": "r2", "kind": "fs_fetch",
                                "payload": {"path_enc": encrypt(str(sup.home / "a.md"), KEY), "parts": True}})
    sup.transport.requests.put({"req": "r3", "kind": "nope", "payload": {}})
    sup.serve_requests()  # no wait: answers all three and returns
    answered = [r for r, _ in sup.transport.responses]
    assert answered == ["r1", "r2", "r2", "r2", "r3"]
    assert [p.get("part") for r, p in sup.transport.responses if r == "r2"] == [0, 1, 2]
    assert sup.transport.responses[-1][1] == {"error": "unknown_request"}
    # an empty queue returns at once without waiting, and waits at most `wait` otherwise
    t0 = time.time()
    sup.serve_requests()
    sup.serve_requests(wait=0.2)
    assert 0.15 < time.time() - t0 < 1.0


def test_file_requests_do_not_wait_for_the_session_lock_but_session_requests_do(sup, monkeypatch):
    import queue as q
    import threading
    import time

    sup.transport.requests = q.Queue()
    sup.transport.responses = []
    monkeypatch.setattr(sup, "req_start_session", lambda payload: {"result": "started"})
    with sup.session_lock:  # a watchdog duty is running
        sup.transport.requests.put({"req": "browse", "kind": "fs_browse", "payload": {}})
        sup.serve_requests()
        assert [r for r, _ in sup.transport.responses] == ["browse"]
        sup.transport.requests.put({"req": "start", "kind": "start_session", "payload": {"project_id": "p"}})
        worker = threading.Thread(target=sup.serve_requests, daemon=True)
        worker.start()
        time.sleep(0.3)
        assert [r for r, _ in sup.transport.responses] == ["browse"]  # still waiting for the duty
    worker.join(timeout=2)
    assert [r for r, _ in sup.transport.responses] == ["browse", "start"]


def test_fs_fetch_in_parts_splits_a_chunked_reply_into_one_frame_per_chunk(sup, monkeypatch):
    from aaw_core.host import supervisor as sv

    monkeypatch.setattr(fs, "RAW_CHUNK", 4)
    (sup.home / "big.png").write_bytes(b"0123456789ab")  # 3 chunks of 4
    payload = {"path_enc": encrypt(str(sup.home / "big.png"), KEY), "parts": True}
    reply = sup.handle_request("fs_fetch", payload)
    assert reply["total_chunks"] == 3 and reply["mime"] == "image/png"
    parts = sv.Supervisor.response_parts(reply)
    assert [p["part"] for p in parts] == [0, 1, 2]
    assert all(p["total_chunks"] == 3 and p["size"] == 12 and p["error"] == "" and len(p["chunks"]) == 1 for p in parts)
    joined = b"".join(base64.b64decode(decrypt(p["chunks"][0], KEY)) for p in parts)
    assert joined == b"0123456789ab"
    # one chunk, or an error: a single frame, unchanged
    assert sv.Supervisor.response_parts({"error": "too_large", "total_chunks": 0}) == [{"error": "too_large", "total_chunks": 0}]
    small = sup.handle_request("fs_fetch", {"path_enc": encrypt(str(sup.home / "big.png"), KEY)})
    monkeypatch.setattr(fs, "RAW_CHUNK", 1 << 20)
    one = sup.handle_request("fs_fetch", {"path_enc": encrypt(str(sup.home / "big.png"), KEY), "parts": True})
    assert sv.Supervisor.response_parts(one) == [one]
    # without parts the single-frame cap holds; with parts the larger one
    monkeypatch.setattr(fs, "MAX_FETCH_BYTES", 4)
    assert sup.handle_request("fs_fetch", {"path_enc": encrypt(str(sup.home / "big.png"), KEY)})["error"] == fs.ERR_TOO_LARGE
    assert sup.handle_request("fs_fetch", payload)["error"] == ""
    assert small["total_chunks"] == 3


def test_fs_attach_saves_the_image_and_returns_its_path(sup):
    img = b"\xff\xd8\xff" + b"photo" * 50
    chunks = [encrypt(base64.b64encode(img[i:i + 16]).decode(), KEY) for i in range(0, len(img), 16)]
    reply = sup.handle_request("fs_attach", {"chunks": chunks, "suffix": "jpg"})
    assert reply["error"] == "" and reply["size"] == len(img)
    path = decrypt(reply["path_enc"], KEY)
    assert path.startswith(str(sup.settings.attachments_dir)) and path.endswith(".jpg")
    with open(path, "rb") as f:
        assert f.read() == img
    # an undecryptable chunk (wrong key) is a denied request, never a crash
    bad = sup.handle_request("fs_attach", {"chunks": [encrypt("x", generate_key_b64())], "suffix": "jpg"})
    assert bad["error"] == fs.ERR_DENIED


def test_unknown_request_and_no_key(sup):
    assert sup.handle_request("bogus", {}) == {"error": "unknown_request"}
    sup.enc_key = None
    assert sup.handle_request("fs_browse", {})["error"] == fs.ERR_DENIED


def test_new_session_resolves_conflicts_and_launches(sup, monkeypatch):
    proj = sup.home / "proj"
    proj.mkdir()
    launched = []
    monkeypatch.setattr(sessions, "start_session",
                        lambda settings, path, pid, agent, model=None: launched.append((str(path), pid, agent, model))
                        or ["ok"])
    enc = encrypt(str(proj), KEY)
    assert sup.handle_request("new_session", {"path_enc": encrypt("/nope", KEY)})["result"] == "outside_roots"
    assert sup.handle_request("new_session", {"path_enc": encrypt(str(sup.home / "zz"), KEY)})["result"] == "not_found"
    assert sup.handle_request("new_session", {"path_enc": enc, "agent": "grok"})["result"] == "agent_unavailable"
    assert sup.handle_request("new_session", {"path_enc": enc, "agent": "codex"}) == {
        "result": "started", "session_id": "proj"}
    assert launched == [(fs.canon(str(proj)), "proj", "codex", None)]

    # another agent live on the folder: conflict unless the phone said "parallel"
    monkeypatch.setattr(sessions, "list_sessions",
                        lambda: [sessions.Session("aaw-proj", "proj", fs.canon(str(proj)), False)])
    monkeypatch.setattr(sessions, "session_agent", lambda p: "codex")
    reply = sup.handle_request("new_session", {"path_enc": enc, "agent": "claude"})
    assert reply == {"result": "conflict", "conflict_agents": ["codex"], "conflict_session_id": "proj"}
    reply = sup.handle_request("new_session", {"path_enc": enc, "agent": "claude", "intent": "parallel"})
    assert reply == {"result": "started", "session_id": "proj-claude"}
    # the same agent live on the folder simply attaches
    assert sup.handle_request("new_session", {"path_enc": enc, "agent": "codex"}) == {
        "result": "started", "session_id": "proj"}


def test_start_session_request_uses_the_stopped_doc(sup, monkeypatch):
    proj = sup.home / "proj"
    proj.mkdir()
    sup.transport.projects = {"proj": {"status": "stopped", "agent": "claude", "project_path": encrypt(str(proj), KEY)},
                              "gone": {"status": "stopped", "agent": "claude",
                                       "project_path": encrypt(str(sup.home / "gone"), KEY)}}
    launched = []
    monkeypatch.setattr(sessions, "start_session",
                        lambda settings, path, pid, agent, model=None: launched.append((pid, agent)) or [])
    monkeypatch.setattr(sessions, "session_alive", lambda p: False)
    assert sup.handle_request("start_session", {"project_id": "proj"}) == {"result": "started", "session_id": "proj"}
    assert launched == [("proj", "claude")]
    assert sup.handle_request("start_session", {"project_id": "gone"})["result"] == "not_found"
    pid, fields = sup.transport.project_writes[-1]
    assert pid == "gone" and fields["status"] == "stopped" and "Folder not found" in decrypt(
        fields["last_event_summary"], KEY)
    assert sup.handle_request("start_session", {"project_id": "nope"})["result"] == "not_found"
    # a failed launch is an error result, never an exception
    monkeypatch.setattr(sessions, "start_session",
                        lambda *a, **k: (_ for _ in ()).throw(sessions.SessionError("tmux missing")))
    assert sup.handle_request("start_session", {"project_id": "proj"}) == {"result": "error"}


def test_reconcile_writes_stopped_after_a_streak(sup):
    sup.transport.projects = {"proj": {"status": "running", "agent": "claude"},
                              "done": {"status": "stopped"}, "_supervisor": {}}
    sup.refresh_cache()
    assert set(sup.cache) == {"proj", "done"}
    for _ in range(STOPPED_STREAK - 1):
        sup.reconcile_stopped()
    assert sup.transport.project_writes == []
    sup.reconcile_stopped()
    assert sup.transport.project_writes == [("proj", {"status": "stopped", "last_event_ts":
                                                       sup.transport.project_writes[0][1]["last_event_ts"],
                                                       "pending_question_id": ""})]
    assert sup.cache["proj"]["status"] == "stopped"


def test_restart_stuck_only_for_old_unconsumed_prompts(sup, monkeypatch):
    import time
    monkeypatch.setattr(sessions, "list_sessions", lambda: [sessions.Session("aaw-p", "p", "/tmp", False)])
    restarted = []
    monkeypatch.setattr(sessions, "start_daemon", lambda s, d, pid, agent: restarted.append(pid) or [])
    now_ms = int(time.time() * 1000)
    sup.transport.commands = {"p": [{"type": "command", "ts": now_ms - 10_000},
                                    {"type": "command", "ts": now_ms - 600_000, "deliver_at": now_ms + 1}]}
    sup.restart_stuck()
    assert restarted == []  # a fresh prompt and a scheduled one are not "stuck"
    sup.transport.commands = {"p": [{"type": "command", "ts": now_ms - 120_000}]}
    sup.restart_stuck()
    assert restarted == ["p"]


def _drive_pressure(sup, levels):
    """Feed the monitor a fixed sequence of samples on a controllable clock."""
    from aaw_core.host import mempressure
    seq = iter(levels)
    clock = [0.0]
    sup.pressure = mempressure.PressureMonitor(sampler=lambda: next(seq), now=lambda: clock[0])
    return clock


def test_memory_pressure_warns_once_badges_and_clears(sup):
    # two critical samples (SUSTAIN=2) warn once and badge; a later normal clears.
    clock = _drive_pressure(sup, ["critical", "critical", "critical", "normal"])
    sup.check_memory_pressure()
    assert sup.memory_critical is True
    assert sup.transport.notifications == []  # one critical sample: not sustained yet
    sup.check_memory_pressure()
    assert len(sup.transport.notifications) == 1
    msg, level = sup.transport.notifications[0]
    assert "box" in msg and "memory" in msg and level == "warning"
    assert {"memory_pressure": "critical"} in sup.transport.computer_updates
    sup.check_memory_pressure()  # still critical, inside REPEAT_EVERY: no second push
    assert len(sup.transport.notifications) == 1
    clock[0] += 10
    sup.check_memory_pressure()  # normal now: badge cleared, flag down
    assert sup.memory_critical is False
    assert {"memory_pressure": ""} in sup.transport.computer_updates


def test_restart_stuck_stands_down_under_memory_pressure(sup, monkeypatch):
    import time
    monkeypatch.setattr(sessions, "list_sessions", lambda: [sessions.Session("aaw-p", "p", "/tmp", False)])
    restarted = []
    monkeypatch.setattr(sessions, "start_daemon", lambda s, d, pid, agent: restarted.append(pid) or [])
    now_ms = int(time.time() * 1000)
    sup.transport.commands = {"p": [{"type": "command", "ts": now_ms - 120_000}]}
    sup.memory_critical = True
    sup.restart_stuck()
    assert restarted == []  # an old command under pressure is thrashing, not wedged
    sup.memory_critical = False
    sup.restart_stuck()
    assert restarted == ["p"]  # once pressure clears, the real stuck check runs


def test_heartbeat_reports_platform_and_agents(sup):
    sup.heartbeat()
    hb = sup.transport.computer_updates[-1]
    assert hb["status"] == "online" and hb["platform"] in ("macos", "linux", "windows")
    assert hb["detected_agents"] == ["claude", "codex"]


def test_waiting_alert_fires_once_per_question(sup, monkeypatch):
    banners = []
    monkeypatch.setattr("aaw_core.host.supervisor.desktop_banner", lambda t, b: banners.append(t))
    sup.settings = Settings(state_dir=sup.settings.state_dir, relay_url="ws://x", computer_name="box",
                            keep_awake=False, waiting_alert_seconds=1)
    sup.cache = {"proj": {"pending_question_id": "q1", "agent": "claude"}}
    sup.check_waiting_alerts()
    assert banners == []
    sup.pending_since["proj"] -= 5
    sup.check_waiting_alerts()
    sup.check_waiting_alerts()
    assert banners == ["proj is waiting for your answer"]
    assert Path(sup.settings.state_dir).exists()


def test_refresh_cache_mirrors_the_documents_for_a_local_gui(sup):
    sup.transport.projects = {"proj": {"status": "running", "agent": "codex"}, "_supervisor": {}}
    sup.refresh_cache()
    assert sup.transport.mirrored == sup.transport.projects
    assert sup.cache["proj"]["agent"] == "codex" and "_supervisor" not in sup.cache


def test_stop_request_writes_stopped_right_away(sup, monkeypatch):
    monkeypatch.setattr(sessions, "session_alive", lambda p: True)
    monkeypatch.setattr(sessions, "stop_session", lambda settings, p: ["stopped it"])
    assert sup.handle_request("stop_session", {"project_id": "proj"}) == {"result": "stopped", "session_id": "proj"}
    pid, fields = sup.transport.project_writes[-1]
    assert pid == "proj" and fields["status"] == "stopped" and fields["pending_question_id"] == ""


# ── 0.1.16: a guest's file requests are fenced to the shared session's folder ──


@pytest.fixture
def shared(sup):
    """A session at home/proj shared with a guest; home/secret.md is the owner's."""
    proj = sup.home / "proj"
    (proj / "docs").mkdir(parents=True)
    (proj / "readme.md").write_text("shared", encoding="utf-8")
    (proj / "docs" / "plan.md").write_text("plan", encoding="utf-8")
    (sup.home / "secret.md").write_text("private", encoding="utf-8")
    (proj / "way-out").symlink_to(sup.home)
    (proj / "leak.md").symlink_to(sup.home / "secret.md")
    sup.transport.projects = {"proj": {"status": "running", "agent": "claude",
                                       "project_path": encrypt(str(proj), KEY)}}
    sup.proj = proj
    return sup


def enc(path) -> dict:
    return {"path_enc": encrypt(str(path), KEY)}


def test_a_guest_browses_the_shared_folder_and_nothing_above_it(shared):
    root = shared.handle_guest_request("fs_browse", {}, "proj")
    assert root["error"] == "" and root["at_root"] and root["parent_enc"] is None
    assert decrypt(root["resolved_path_enc"], KEY) == fs.canon(str(shared.proj))
    assert "docs" in [decrypt(e["name_enc"], KEY) for e in root["entries"]]
    inside = shared.handle_guest_request("fs_browse", enc(shared.proj / "docs"), "proj")
    assert inside["error"] == "" and not inside["at_root"]
    assert decrypt(inside["parent_enc"], KEY) == fs.canon(str(shared.proj))
    # the owner's home, the parent, and a link that leaves the folder are all outside
    for path in (shared.home, shared.proj.parent, shared.proj / "way-out", "/"):
        assert shared.handle_guest_request("fs_browse", enc(path), "proj")["error"] == fs.ERR_OUTSIDE_ROOTS
    # the owner still browses from home
    assert decrypt(shared.handle_request("fs_browse", {})["resolved_path_enc"], KEY) == fs.canon(str(shared.home))


def test_a_guest_fetches_files_inside_the_shared_folder_only(shared):
    reply = shared.handle_guest_request("fs_fetch", enc(shared.proj / "docs" / "plan.md"), "proj")
    assert reply["error"] == "" and base64.b64decode(decrypt(reply["chunks"][0], KEY)) == b"plan"
    for path in (shared.home / "secret.md", shared.proj / "leak.md", shared.proj / "way-out" / "secret.md"):
        reply = shared.handle_guest_request("fs_fetch", enc(path), "proj")
        assert reply == {"error": fs.ERR_OUTSIDE_ROOTS, "total_chunks": 0}
    assert shared.handle_request("fs_fetch", enc(shared.home / "secret.md"))["error"] == ""  # the owner may


def test_a_guest_cannot_download_files_of_any_type(shared):
    """A guest keeps the viewer's types: the folder's .env must not be one tap away."""
    (shared.proj / ".env").write_text("TOKEN=1", encoding="utf-8")
    reply = shared.handle_guest_request("fs_fetch", {**enc(shared.proj / ".env"), "download": True}, "proj")
    assert reply == {"error": fs.ERR_DENIED, "total_chunks": 0, "download": True}
    reply = shared.handle_guest_request("fs_fetch", {**enc(shared.proj / "docs" / "plan.md"), "download": True}, "proj")
    assert reply["error"] == fs.ERR_DENIED
    assert shared.handle_request("fs_fetch", {**enc(shared.proj / ".env"), "download": True})["error"] == ""  # the owner may


def test_a_guest_of_no_known_session_is_denied(shared):
    for scope in ("ghost", "", None, ["proj"]):
        assert shared.handle_guest_request("fs_browse", {}, scope) == {"error": fs.ERR_DENIED}
        assert shared.handle_guest_request("fs_fetch", enc(shared.proj / "readme.md"), scope) == {
            "error": fs.ERR_DENIED, "total_chunks": 0}
    # a session whose folder is gone, or whose path this key cannot read
    shared.transport.projects["gone"] = {"project_path": encrypt(str(shared.home / "nope"), KEY)}
    shared.transport.projects["foreign"] = {"project_path": encrypt(str(shared.proj), generate_key_b64())}
    for scope in ("gone", "foreign"):
        assert shared.handle_guest_request("fs_browse", {}, scope) == {"error": fs.ERR_DENIED}


def test_a_guest_cannot_reach_session_requests_through_the_guest_door(shared, monkeypatch):
    launched = []
    monkeypatch.setattr(shared, "_launch", lambda *a, **k: launched.append(a) or {"result": "started"})
    for kind in ("new_session", "start_session", "stop_session", "nope"):
        assert shared.handle_guest_request(kind, enc(shared.proj), "proj") == {"error": "unknown_request"}
    assert launched == []


def test_serve_requests_routes_a_guest_request_by_its_scope(shared, monkeypatch):
    import queue as q

    monkeypatch.setattr(fs, "RAW_CHUNK", 2)
    shared.transport.requests = q.Queue()
    shared.transport.responses = []
    shared.transport.requests.put({"req": "g1", "kind": "guest_fs_browse", "scope": "proj", "payload": {}})
    shared.transport.requests.put({"req": "g2", "kind": "guest_fs_browse", "payload": {}})  # no scope: no folder
    shared.transport.requests.put({"req": "g3", "kind": "guest_fs_fetch", "scope": "proj",
                                   "payload": {**enc(shared.proj / "docs" / "plan.md"), "parts": True}})
    shared.transport.requests.put({"req": "g4", "kind": "guest_new_session", "scope": "proj", "payload": {}})
    shared.serve_requests()
    by_req: dict[str, list] = {}
    for req, payload in shared.transport.responses:
        by_req.setdefault(req, []).append(payload)
    assert decrypt(by_req["g1"][0]["resolved_path_enc"], KEY) == fs.canon(str(shared.proj))
    assert by_req["g2"] == [{"error": fs.ERR_DENIED}]
    assert [p["part"] for p in by_req["g3"]] == [0, 1]
    assert by_req["g4"] == [{"error": "unknown_request"}]


def test_a_guests_attachment_is_saved_like_any_phones(shared):
    data = base64.b64encode(b"\x89PNG fake").decode()
    reply = shared.handle_guest_request("fs_attach", {"suffix": ".png", "chunks": [encrypt(data, KEY)]}, "proj")
    assert reply["error"] == "" and Path(decrypt(reply["path_enc"], KEY)).read_bytes() == b"\x89PNG fake"


def test_heartbeat_says_why_scoot_has_no_models_encrypted(sup, monkeypatch):
    """0.1.18: the phone's agent picker shows scoot with the reason instead of hiding it."""
    import json
    why = {"ollama": "could not connect to http://localhost:11434", "openai": "Incorrect API key provided: sk-x***"}
    monkeypatch.setattr(sessions, "scoot_status", lambda: ([], why))
    sup.heartbeat()
    sent = sup.transport.computer_updates[-1]
    assert sent["scoot_models"] == [] and "sk-x" not in sent["scoot_errors_enc"]
    assert json.loads(decrypt(sent["scoot_errors_enc"], KEY)) == why
    monkeypatch.setattr(sessions, "scoot_status", lambda: (["ollama/qwen"], {}))
    sup.heartbeat()
    sent = sup.transport.computer_updates[-1]
    assert (sent["scoot_models"], sent["scoot_errors_enc"]) == (["ollama/qwen"], "")  # the reason is withdrawn


def test_heartbeat_offers_a_newer_engine_encrypted(sup, monkeypatch):
    """0.1.28: `aaw status` says when PyPI has a newer aaw-core, but nobody reads it on a
    headless machine. The heartbeat carries the same offer, for the phone's computer row."""
    import json
    offer = {"installed": "0.1.17", "latest": "0.1.28", "command": "/home/me/.aaw/venv/bin/python -m pip install --upgrade aaw-core"}
    monkeypatch.setattr(sessions, "scoot_status", lambda: None)
    monkeypatch.setattr(sessions, "engine_update", lambda settings: offer)
    sup.heartbeat()
    sent = sup.transport.computer_updates[-1]
    assert "/home/me" not in sent["engine_update_enc"]
    assert json.loads(decrypt(sent["engine_update_enc"], KEY)) == offer
    monkeypatch.setattr(sessions, "engine_update", lambda settings: None)  # current, or inside the Mac app
    sup.heartbeat()
    assert sup.transport.computer_updates[-1]["engine_update_enc"] == ""


def test_heartbeat_offers_a_newer_scoot_encrypted(sup, monkeypatch):
    """0.1.22: the phone's agent picker says a newer scoot exists and how to update it."""
    import json
    offer = {"installed": "0.14.0", "latest": "0.16.0", "command": "/Users/me/venv/bin/python -m pip install --upgrade scootcli"}
    monkeypatch.setattr(sessions, "scoot_status", lambda: (["ollama/qwen"], {}))
    monkeypatch.setattr(sessions, "scoot_update", lambda settings: offer)
    sup.heartbeat()
    sent = sup.transport.computer_updates[-1]
    assert "/Users/me" not in sent["scoot_update_enc"]
    assert json.loads(decrypt(sent["scoot_update_enc"], KEY)) == offer
    monkeypatch.setattr(sessions, "scoot_update", lambda settings: None)
    sup.heartbeat()
    assert sup.transport.computer_updates[-1]["scoot_update_enc"] == ""  # withdrawn once scoot is current
    monkeypatch.setattr(sessions, "scoot_status", lambda: None)  # scoot is gone: nothing is asked
    monkeypatch.setattr(sessions, "scoot_update", lambda settings: 1 / 0)
    sup.heartbeat()
    assert sup.transport.computer_updates[-1]["scoot_update_enc"] == ""


def test_the_phone_can_start_ollama_and_gets_fresh_models(sup, monkeypatch):
    """0.1.22: "Start Ollama" on the phone; a guest of a shared session cannot ask."""
    from aaw_core.host import ollama
    monkeypatch.setattr(sessions, "scoot_status", lambda: (["ollama/qwen"], {}))
    monkeypatch.setattr(sessions, "scoot_update", lambda settings: None)
    monkeypatch.setattr(ollama, "start", lambda log: "started")
    before = len(sup.transport.computer_updates)
    assert sup.handle_request("start_ollama", {}) == {"result": "started"}
    assert sup.transport.computer_updates[-1]["scoot_models"] == ["ollama/qwen"]
    assert len(sup.transport.computer_updates) == before + 1
    monkeypatch.setattr(ollama, "start", lambda log: "not_installed")
    assert sup.handle_request("start_ollama", {}) == {"result": "not_installed"}
    assert len(sup.transport.computer_updates) == before + 1  # nothing new to tell
    assert sup.handle_guest_request("start_ollama", {}, "proj") == {"error": "unknown_request"}



def test_platform_name_per_os(monkeypatch):
    from aaw_core import compat
    from aaw_core.host import supervisor
    for plat, windows, want in (("darwin", False, "macos"), ("linux", False, "linux"), ("win32", True, "windows")):
        monkeypatch.setattr(supervisor.sys, "platform", plat)
        monkeypatch.setattr(compat, "WINDOWS", windows)
        assert supervisor.platform_name() == want


def test_a_scheduled_prompt_of_a_stopped_session_expires_after_its_time(sup, monkeypatch):
    """2026-12-07: a prompt scheduled for a session that was then stopped sat on the phones
    as waiting forever. Once a restart could no longer deliver it, it is marked expired."""
    from aaw_core.host import supervisor as sv
    now = 1_000_000.0
    def due(s):  # due s seconds ago
        return int((now - s) * 1000)

    sup.cache = {"stopped": {"status": "stopped"}, "live": {"status": "idle"}, "idle": {"status": "idle"}}
    sup.transport.commands = {
        "stopped": [{"id": "late", "type": "command", "deliver_at": due(sv.SCHEDULED_EXPIRE_AFTER_S + 1)},
                    {"id": "recent", "type": "command", "deliver_at": due(60)},  # a restart still delivers it
                    {"id": "future", "type": "command", "deliver_at": due(-3600)},
                    {"id": "plain", "type": "command", "ts": due(9999)},  # not scheduled
                    {"id": "gone", "type": "command", "deliver_at": due(9999), "status": "canceled"},
                    {"id": "done", "type": "command", "deliver_at": due(9999), "status": "expired"}],
        "live": [{"id": "running", "type": "command", "deliver_at": due(9999)}]}
    monkeypatch.setattr(sessions, "list_sessions", lambda: [sessions.Session("aaw-live", "live", "/tmp", False)])
    sup.expire_scheduled(now)
    assert sup.transport.command_updates == [("stopped", "late", {"status": "expired"})]
    sup.expire_scheduled(now + 10)  # not again before EXPIRE_CHECK_EVERY
    assert len(sup.transport.command_updates) == 1


def test_the_expire_check_keeps_to_its_time_budget_and_goes_on_next_round(sup, monkeypatch):
    """It runs under the session lock that a phone's "start session" waits for: a round with
    many stopped sessions stops at its budget, and the next round starts where it stopped."""
    from aaw_core.host import supervisor as sv
    monkeypatch.setattr(sv, "EXPIRE_BUDGET_S", 0.0)  # one relay request per round
    monkeypatch.setattr(sessions, "list_sessions", list)
    sup.cache = {p: {"status": "stopped"} for p in ("a", "b", "c")}
    now = 1_000_000.0
    for i in range(4):
        sup.expire_scheduled(now + i * sv.EXPIRE_CHECK_EVERY)
    assert sup.transport.commands_asked == ["a", "b", "c", "a"]


def test_the_expire_check_stops_its_round_when_the_relay_is_away(sup, monkeypatch):
    from aaw_core.host import supervisor as sv
    monkeypatch.setattr(sessions, "list_sessions", list)
    sup.cache = {p: {"status": "stopped"} for p in ("a", "b", "c")}
    sup.transport.commands_failing = {"b"}
    sup.expire_scheduled(1_000_000.0)
    assert sup.transport.commands_asked == ["a"]  # c waits; b is asked first next round
    sup.transport.commands_failing = set()
    sup.expire_scheduled(1_000_000.0 + sv.EXPIRE_CHECK_EVERY)
    assert sup.transport.commands_asked == ["a", "b", "c"]
