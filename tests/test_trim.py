"""A trim of the conversation file, as the two daemons run it: a terminal session is
restarted on the new conversation, an app session's agent is started on it."""

from __future__ import annotations

import json
import threading
from collections import deque
from pathlib import Path

import pytest

from aaw_core import appdaemon, daemon, transcript
from aaw_core.config import Settings
from aaw_core.host import appsessions

OLD_ID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(state_dir=tmp_path / "state", relay_url=None, computer_name="box", keep_awake=False)


class _Transport:
    def __init__(self, status="idle"):
        self.doc = {"status": status}
        self.notes: list[tuple[str, str]] = []
        self.fields: list[dict] = []
        self.status: list[str] = []

    def get_project(self):
        return self.doc

    def update_project(self, **fields):
        self.fields.append(fields)

    def set_project_status(self, status, **kw):
        self.status.append(status)

    def write_notification(self, message, level="info"):
        self.notes.append((level, message))


def _line(**entry) -> bytes:
    return json.dumps({"sessionId": OLD_ID, **entry}, separators=(",", ":")).encode() + b"\n"


def _conversation(tmp_path, settings, compacted=True) -> Path:
    """A conversation file the session's last turn named."""
    path = tmp_path / f"{OLD_ID}.jsonl"
    boundary = [_line(parentUuid=None, type="system", subtype="compact_boundary", uuid="b1")] if compacted else []
    path.write_bytes(_line(type="user", uuid="u1") + b"".join(boundary) + _line(type="user", uuid="u2"))
    transcript.publish(settings, _Transport(), "proj", {"transcript_path": str(path)}, "claude")
    return path


# ── a terminal session ──────────────────────────────────────────────────────

@pytest.fixture
def terminal(settings, monkeypatch):
    """The daemon's trim with tmux replaced: what was restarted, and whether the agent lives."""
    state = {"restarts": [], "gone": False}
    daemon._trim.clear()
    monkeypatch.setattr(daemon, "TRIM_CHECK_S", 0.0)
    monkeypatch.setattr(daemon.tmux, "has_session", lambda session, timeout=None: True)
    monkeypatch.setattr(daemon.tmux, "dialog_pane", lambda session: "")
    monkeypatch.setattr(daemon.detect, "dialog_is_open", lambda pane, agent: False)
    monkeypatch.setattr(daemon.tmux, "agent_gone", lambda session, pane_text=None: state["gone"])
    monkeypatch.setattr(daemon.tmux, "restart_agent",
                        lambda session, project_dir, agent, project_id, conversation=None:
                        state["restarts"].append(conversation) or True)

    def step(transport):
        daemon.trim_step(settings, transport, session="aaw-proj", agent="claude", project_dir=Path("/p"),
                         project_id="proj")
    state["step"] = step
    yield state
    daemon._trim.clear()


def test_a_terminal_session_is_restarted_on_the_trimmed_conversation(settings, tmp_path, terminal):
    path, t = _conversation(tmp_path, settings), _Transport()
    whole = path.read_bytes()
    terminal["step"](t)
    assert terminal["restarts"] == []                       # nobody asked
    daemon.trim_wanted(t)
    terminal["step"](t)
    cut = daemon._trim["cut"]
    assert terminal["restarts"] == [cut.conversation] and cut.path.exists()
    assert path.read_bytes() == whole and t.notes == []     # nothing is put away before the agent says so
    terminal["step"](t)
    assert path.exists() and daemon._trim                   # still waiting for it
    transcript.started(settings, "proj", {"transcript_path": str(cut.path)})   # the session-start hook
    terminal["step"](t)
    assert not daemon._trim and t.status[-1] == "idle"
    assert t.notes[-1][0] == "info" and "trimmed" in t.notes[-1][1]
    for thread in threading.enumerate():
        if thread.name == "aaw-trim-archive":
            thread.join(30)
    assert not path.exists() and transcript.archive_path(settings, "proj", cut).exists()


@pytest.mark.parametrize("doc", [{"status": "running"}, {"status": "waiting"},
                                 {"status": "idle", "background_agents": ["a1"]},
                                 {"status": "idle", "pending_question_id": "q1"}])
def test_a_trim_waits_for_the_agent_to_be_idle_and_says_so_once(settings, tmp_path, terminal, doc):
    _conversation(tmp_path, settings)
    t = _Transport()
    t.doc = doc
    daemon.trim_wanted(t)
    terminal["step"](t)
    terminal["step"](t)
    assert terminal["restarts"] == [] and t.notes == [("info", transcript.QUEUED_NOTICE)]
    t.doc = {"status": "idle"}
    terminal["step"](t)
    assert len(terminal["restarts"]) == 1                   # the turn ended: now


def test_a_trim_does_not_start_under_an_open_dialog(settings, tmp_path, terminal, monkeypatch):
    _conversation(tmp_path, settings)
    t = _Transport()
    monkeypatch.setattr(daemon.detect, "dialog_is_open", lambda pane, agent: True)
    daemon.trim_wanted(t)
    terminal["step"](t)
    assert terminal["restarts"] == []


def test_an_agent_that_ends_on_the_trimmed_conversation_goes_back_to_the_old_file(settings, tmp_path, terminal):
    path, t = _conversation(tmp_path, settings), _Transport()
    whole = path.read_bytes()
    daemon.trim_wanted(t)
    terminal["step"](t)
    cut = daemon._trim["cut"]
    terminal["gone"] = True
    terminal["step"](t)
    assert terminal["restarts"] == [cut.conversation, OLD_ID]
    assert not cut.path.exists() and path.read_bytes() == whole
    assert t.notes == [("error", transcript.FAILED_NOTICE)] and not daemon._trim


def test_an_agent_that_never_confirms_keeps_both_files(settings, tmp_path, terminal, monkeypatch):
    path, t = _conversation(tmp_path, settings), _Transport()
    daemon.trim_wanted(t)
    terminal["step"](t)
    cut = daemon._trim["cut"]
    monkeypatch.setattr(transcript, "CONFIRM_S", 0.0)
    terminal["step"](t)
    assert path.exists() and cut.path.exists() and not daemon._trim
    assert t.notes == [("warning", transcript.UNCONFIRMED_NOTICE)] and len(terminal["restarts"]) == 1


def test_a_conversation_that_was_never_compacted_is_not_restarted(settings, tmp_path, terminal):
    _conversation(tmp_path, settings, compacted=False)
    t = _Transport()
    daemon.trim_wanted(t)
    terminal["step"](t)
    assert terminal["restarts"] == [] and t.notes == [("info", transcript.NOTHING_TO_CUT_NOTICE)] and not daemon._trim


def test_a_second_request_while_one_runs_says_so(settings, tmp_path, terminal):
    t = _Transport(status="running")
    daemon.trim_wanted(t)
    daemon.trim_wanted(t)
    assert t.notes == [("info", "The conversation file is already being trimmed.")]


def test_trim_is_a_command_of_the_session_not_a_prompt(settings, terminal, monkeypatch):
    typed = []
    monkeypatch.setattr(daemon, "forward_text", lambda *a, **k: typed.append(a) or True)
    t = _Transport()
    daemon.handle_command({"payload": {"command": "text", "args": "/trim"}}, t, settings, session="aaw-proj",
                          agent="claude", project_dir=Path("/p"), project_id="proj")
    assert typed == [] and daemon._trim


# ── an app session ──────────────────────────────────────────────────────────

class _Agent:
    def __init__(self):
        self.ended = False
        self.ready, self.resumed, self.alive = False, True, True
        self.stderr_tail: list[str] = []

        class _Proc:
            pid = 1

            @staticmethod
            def wait():
                return 1
        self.proc = _Proc()

    def end(self):
        self.ended = True

    def drain(self):
        return []


def _app_session(settings, monkeypatch, opens=True):
    s = appdaemon.AppSession.__new__(appdaemon.AppSession)
    s.settings, s.agent, s.project_id, s.project_dir = settings, "claude", "proj", Path("/p")
    s.transport, s.agent_proc = _Transport(), _Agent()
    s.requests, s.current, s.finished, s.retried_fresh = deque(), None, False, False
    s.models, s.model_card, s.model_asked, s.local_command = [], None, {}, None
    s.prompts_waiting, s.in_turn, s.last_turn_event, s.marked_working = 0, False, 0.0, False
    s.background, s.said_waiting = [], False
    s.answer_watch = appdaemon.answer_backstop.TurnWatch()
    s.trim, s.archiving = {}, None
    s.started = []

    def start_agent(conversation):
        s.started.append(conversation)
        s.agent_proc = _Agent()
        return True
    monkeypatch.setattr(s, "start_agent", start_agent, raising=False)
    return s


def test_an_app_session_starts_its_agent_on_the_trimmed_conversation(settings, tmp_path, monkeypatch):
    path, s = _conversation(tmp_path, settings), _app_session(settings, monkeypatch)
    first = s.agent_proc
    s.handle_command({"payload": {"command": "text", "args": "/trim"}})
    assert s.started == []                                   # asked; done at the next tick
    s.tick()
    cut = s.trim["cut"]
    assert first.ended and s.started == [cut.conversation] and path.exists()
    assert not s.may_hand_over({})                           # an engine update waits for the trim
    s.on_message({"type": "system", "subtype": "init", "session_id": cut.conversation})
    assert not s.trim and s.transport.status[-1] == "idle"
    assert "trimmed" in s.transport.notes[-1][1]
    assert (appsessions.read(settings, "proj") or {}).get("conversation") == cut.conversation
    s.archiving.join(30)
    assert not path.exists() and transcript.archive_path(settings, "proj", cut).exists()
    assert s.may_hand_over({})


def test_an_app_session_waits_for_its_turn_to_end(settings, tmp_path, monkeypatch):
    _conversation(tmp_path, settings)
    s = _app_session(settings, monkeypatch)
    s.in_turn = True
    s.handle_command({"payload": {"command": "text", "args": "/trim"}})
    s.tick()
    s.tick()
    assert s.started == [] and s.transport.notes == [("info", transcript.QUEUED_NOTICE)]
    s.in_turn = False
    s.tick()
    assert len(s.started) == 1


def test_an_app_session_with_work_in_the_background_waits(settings, tmp_path, monkeypatch):
    _conversation(tmp_path, settings)
    s = _app_session(settings, monkeypatch)
    s.background = [{"id": "build"}]
    s.trim_wanted()
    s.tick()
    assert s.started == []


def test_an_app_sessions_agent_that_ends_on_the_trimmed_conversation_goes_back(settings, tmp_path, monkeypatch):
    path, s = _conversation(tmp_path, settings), _app_session(settings, monkeypatch)
    whole = path.read_bytes()
    s.trim_wanted()
    s.tick()
    cut = s.trim["cut"]
    s.on_message({"type": "_eof"})                           # it ended before saying a word
    assert s.started == [cut.conversation, OLD_ID] and not s.finished
    assert not cut.path.exists() and path.read_bytes() == whole
    assert s.transport.notes == [("error", transcript.FAILED_NOTICE)] and not s.trim
    assert (appsessions.read(settings, "proj") or {}).get("conversation") == OLD_ID
