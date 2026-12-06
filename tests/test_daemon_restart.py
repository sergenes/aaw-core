"""/restart keeps the phone's feed when the agent resumes its conversation."""

from __future__ import annotations

from aaw_core import daemon
from aaw_core.config import Settings


class FakeTransport:
    def __init__(self):
        self.calls: list[str] = []

    def clear_events(self):
        self.calls.append("clear_events")

    def init_local_log(self, is_reconnect=False):
        self.calls.append(f"init_local_log(reconnect={is_reconnect})")

    def set_project_status(self, status, **kw):
        self.calls.append(f"status={status}")

    def update_project(self, **fields):
        self.calls.append(f"update={sorted(fields)}")


def _restart(monkeypatch, tmp_path, resumed: bool) -> list[str]:
    monkeypatch.setattr(daemon.tmux, "resumes_conversation", lambda agent, d: resumed)
    monkeypatch.setattr(daemon.tmux, "restart_agent", lambda *a, **k: True)
    t = FakeTransport()
    settings = Settings(state_dir=tmp_path, relay_url=None, computer_name="box", keep_awake=False)
    cmd = {"payload": {"command": "text", "args": "/restart", "source": "desktop"}}
    daemon.handle_command(cmd, t, settings, session="aaw-p", agent="claude", project_dir=tmp_path, project_id="p")
    return t.calls


def test_restart_that_resumes_keeps_the_feed(monkeypatch, tmp_path):
    calls = _restart(monkeypatch, tmp_path, resumed=True)
    assert "clear_events" not in calls
    assert calls == ["status=running", "update=['background_agents']"]


def test_restart_that_starts_fresh_clears_the_feed_and_the_summary(monkeypatch, tmp_path):
    # The summary line goes with the feed: the previous conversation's "Claude is waiting
    # for your input" must not head a fresh session (seen on Gemini and Scoot sessions in
    # folders that ran Claude before; those agents never write a summary of their own).
    calls = _restart(monkeypatch, tmp_path, resumed=False)
    assert calls == ["clear_events", "init_local_log(reconnect=False)",
                     "status=running", "update=['background_agents', 'last_event_summary', 'last_event_ts']"]


# ── stale commands: the age cap on deliver-on-reconnect ─────────────────────


def test_stale_notice_only_past_the_cap():
    now = 1_700_000_000.0
    fresh = {"ts": int((now - 60) * 1000), "payload": {"args": "hi"}}
    assert daemon.stale_notice(fresh, now_s=now) is None

    at_the_cap = {"ts": int((now - daemon.STALE_COMMAND_S) * 1000), "payload": {"args": "hi"}}
    assert daemon.stale_notice(at_the_cap, now_s=now) is None  # the cap itself is still fresh

    old = {"ts": int((now - daemon.STALE_COMMAND_S - 60) * 1000), "payload": {"args": "fix the tests"}}
    notice = daemon.stale_notice(old, now_s=now)
    assert notice is not None
    assert "fix the tests" in notice and "Not delivered" in notice and "31m" in notice


def test_stale_notice_ages_scheduled_prompts_from_deliver_at():
    now = 1_700_000_000.0
    # queued two days ago, due one minute ago: fresh, the 2 AM prompt must still fire
    due_now = {"ts": int((now - 2 * 86400) * 1000), "deliver_at": int((now - 60) * 1000),
               "payload": {"args": "run the nightly"}}
    assert daemon.stale_notice(due_now, now_s=now) is None

    # due three hours ago (the computer slept through it): expired, with the age in hours
    overslept = {"ts": int((now - 2 * 86400) * 1000), "deliver_at": int((now - 3 * 3600) * 1000),
                 "payload": {"args": "run the nightly"}}
    notice = daemon.stale_notice(overslept, now_s=now)
    assert notice is not None and "3h" in notice


def test_stale_notice_without_any_timestamp_is_fresh():
    assert daemon.stale_notice({"payload": {"args": "hi"}}, now_s=1_700_000_000.0) is None


def test_answer_keys_walk_the_cursor_past_option_nine():
    """A digit picks options 1 to 9 at once. "10" would be the keys 1 and 0, and the 1 alone
    picks the first option (the /model picker lists up to ten models), so later options are
    reached with arrow keys from where the capture saw the cursor, then Enter."""
    assert daemon.answer_keys(0, 0) == ["1"]
    assert daemon.answer_keys(8, None) == ["9"]
    assert daemon.answer_keys(9, 1) == ["Down"] * 8 + ["Enter"]
    assert daemon.answer_keys(9, 11) == ["Up"] * 2 + ["Enter"]
    assert daemon.answer_keys(9, 9) == ["Enter"]
    assert daemon.answer_keys(9, None) == ["10"]  # no cursor seen: the digit is the best left


def test_interrupt_presses_escape_for_claude_and_stays_a_prompt_for_the_others(monkeypatch, tmp_path):
    keys, typed = [], []
    monkeypatch.setattr(daemon.tmux, "send_keys", lambda session, *k: keys.append((session, *k)) or True)
    monkeypatch.setattr(daemon.tmux, "agent_gone", lambda session: False)
    monkeypatch.setattr(daemon, "forward_text", lambda t, s, agent, text, *a, **k: typed.append((agent, text)) or True)
    settings = Settings(state_dir=tmp_path, relay_url=None, computer_name="box", keep_awake=False)
    cmd = {"payload": {"command": "text", "args": "/interrupt", "source": "desktop"}}
    daemon.handle_command(cmd, FakeTransport(), settings, session="aaw-p", agent="claude", project_dir=tmp_path,
                          project_id="p")
    assert keys == [("aaw-p", "Escape")] and typed == []
    t = FakeTransport()
    t.sender_of = lambda c: {}
    daemon.handle_command(cmd, t, settings, session="aaw-p", agent="codex", project_dir=tmp_path, project_id="p")
    assert keys == [("aaw-p", "Escape")] and typed == [("codex", "/interrupt")]


# ── the status a session starts in ───────────────────────────────────────────


def test_a_new_agent_starts_idle():
    # A new Codex or Scoot session read "Working" until its first answer (2026-12-05).
    assert daemon.start_status(new_agent=True, stored=None) == "idle"
    assert daemon.start_status(new_agent=True, stored="running") == "idle"  # the folder's last session


def test_a_reconnect_keeps_an_idle_session_idle():
    # A service restart must not turn every idle session into "Working".
    assert daemon.start_status(new_agent=False, stored="idle") == "idle"
    assert daemon.start_status(new_agent=False, stored="running") == "running"
    assert daemon.start_status(new_agent=False, stored="waiting") == "running"
    assert daemon.start_status(new_agent=False, stored=None) == "running"


def test_start_session_tells_the_daemon_its_agent_is_new(monkeypatch, tmp_path):
    from aaw_core.host import sessions
    launched: list[list[str]] = []

    class Proc:
        pid = 4242

    monkeypatch.setattr(sessions.subprocess, "Popen", lambda cmd, **kw: launched.append(cmd) or Proc())
    monkeypatch.setattr(sessions, "_daemon_processes", lambda project: [])
    settings = Settings(state_dir=tmp_path, relay_url=None, computer_name="box", keep_awake=False)
    sessions.start_daemon(settings, tmp_path, "p", "codex", new_agent=True)
    sessions.start_daemon(settings, tmp_path, "p", "codex")
    assert launched[0][-1] == "--new-agent"
    assert "--new-agent" not in launched[1]
    assert launched[0][launched[0].index("--project-id") + 2] == "--agent"  # how daemons are found
