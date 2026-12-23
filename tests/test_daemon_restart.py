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

    def write_notification(self, message, level="info", **kw):
        self.calls.append(f"notice={message}")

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


def test_interrupt_sends_each_agents_own_stop_key(monkeypatch, tmp_path):
    """Escape for Claude Code, Codex, Gemini and scoot; Ctrl+C for Grok Build, and only
    while its footer says a turn runs, since at rest Ctrl+C quits it. Never a prompt."""
    keys, typed, panes = [], [], {"pane": ""}
    monkeypatch.setattr(daemon.tmux, "send_keys", lambda session, *k: keys.append(k) or True)
    monkeypatch.setattr(daemon.tmux, "visible_pane", lambda session: panes["pane"])
    monkeypatch.setattr(daemon.tmux, "agent_gone", lambda session: False)
    monkeypatch.setattr(daemon, "forward_text", lambda t, s, agent, text, *a, **k: typed.append((agent, text)) or True)
    settings = Settings(state_dir=tmp_path, relay_url=None, computer_name="box", keep_awake=False)
    cmd = {"payload": {"command": "text", "args": "/interrupt", "source": "desktop"}}

    def interrupt(agent, pane=""):
        keys.clear()
        panes["pane"] = pane
        daemon.handle_command(cmd, FakeTransport(), settings, session="aaw-p", agent=agent, project_dir=tmp_path,
                              project_id="p")
        return list(keys)

    for agent in ("claude", "codex", "gemini", "scoot"):
        assert interrupt(agent) == [("Escape",)], agent
    working = "   ⠸ Waiting for response… 2.0s   [stop]\n  Shift+Tab:mode  │  Ctrl+c:cancel  │  Ctrl+x:shortcuts  [unified]"
    resting = "  │ ❯   │\n  Shift+Tab:mode  │  Ctrl+x:shortcuts     [unified]"
    assert interrupt("grok", working) == [("C-c",)]
    assert interrupt("cursor", working) == [("C-c",)]  # cursor-agent is Grok Build too
    assert interrupt("grok", resting) == []  # Ctrl+C would quit it
    assert typed == []


def test_a_new_conversation_from_the_phone_resets_the_feed(monkeypatch, tmp_path):
    """2026-12-06: after Codex's /new the feed still showed the old conversation. Claude
    Code's /clear is reset by its SessionStart hook; the others have none of ours."""
    monkeypatch.setattr(daemon.tmux, "agent_gone", lambda session: False)
    monkeypatch.setattr(daemon.tmux, "visible_pane", lambda session: "")
    monkeypatch.setattr(daemon, "update_subagents", lambda *a, **k: None)
    delivered = {"ok": True}
    monkeypatch.setattr(daemon, "forward_text", lambda *a, **k: delivered["ok"])
    settings = Settings(state_dir=tmp_path, relay_url=None, computer_name="box", keep_awake=False)

    def send(agent, text):
        t = FakeTransport()
        t.sender_of = lambda c: {}
        t.write_event = lambda kind, payload, **k: t.calls.append(f"echo={payload['content']}:{payload.get('command_id')}")
        daemon.handle_command({"id": "c1", "payload": {"command": "text", "args": text, "source": "desktop"}}, t,
                              settings, session="aaw-p", agent=agent, project_dir=tmp_path, project_id="p",
                              turn_watch={})
        return t.calls

    for agent, text in (("codex", "/new"), ("codex", "/clear"), ("grok", "/new"), ("gemini", "/clear"),
                        ("antigravity", "/clear")):
        calls = send(agent, text)
        assert "clear_events" in calls, (agent, text)
        # 2026-12-20: the echo went with the old feed and the phone offered to send the
        # command again; the new feed starts with it.
        assert calls[-1] == f"echo={text}:c1" and calls.index("clear_events") < len(calls) - 1
    assert "clear_events" not in send("claude", "/clear")  # its SessionStart hook does it
    assert "clear_events" not in send("codex", "/newsletter draft")
    assert "clear_events" not in send("gemini", "/new")  # not a Gemini command
    delivered["ok"] = False
    assert "clear_events" not in send("codex", "/new")  # never reached the agent
    # Review, 2026-12-06: typed and Enter pressed, but the agent still shows it in its input
    delivered["ok"] = True
    stuck = "• an earlier answer about the build\n• and its second paragraph here\n› /new\n"
    monkeypatch.setattr(daemon.tmux, "visible_pane", lambda session: stuck)
    monkeypatch.setattr(daemon, "RESET_CONFIRM_S", 0.3)
    monkeypatch.setattr(daemon.reset_confirmed, "__defaults__", (0.3,))
    assert "clear_events" not in send("codex", "/new")
    panes = iter([stuck, "› /new\n", "╭ OpenAI Codex ╮\n› \n"])
    monkeypatch.setattr(daemon.tmux, "visible_pane", lambda session: next(panes, "› \n"))
    assert "clear_events" in send("codex", "/new")  # the conversation went from the screen


def test_the_compact_result_is_posted_once(monkeypatch, tmp_path):
    panes = {"pane": "• Context compacted · 0s\n"}  # an earlier compaction still on screen
    monkeypatch.setattr(daemon.tmux, "agent_gone", lambda session: False)
    monkeypatch.setattr(daemon.tmux, "visible_pane", lambda session: panes["pane"])
    monkeypatch.setattr(daemon, "forward_text", lambda *a, **k: True)
    settings = Settings(state_dir=tmp_path, relay_url=None, computer_name="box", keep_awake=False)
    posted = []
    t = FakeTransport()
    t.sender_of = lambda c: {}
    t.write_event = lambda kind, payload, **k: posted.append(payload["content"])
    watch: dict = {}
    daemon.handle_command({"payload": {"command": "text", "args": "/compact", "source": "desktop"}}, t, settings,
                          session="aaw-p", agent="codex", project_dir=tmp_path, project_id="p", turn_watch=watch)
    daemon.watch_for_compact(t, "codex", panes["pane"], watch)
    assert posted == []  # the old line is not this compaction
    panes["pane"] = "› /compact\n• Context compacted · 3s\n"
    daemon.watch_for_compact(t, "codex", panes["pane"], watch)
    daemon.watch_for_compact(t, "codex", panes["pane"], watch)
    assert posted == ["Context compacted · 3s."]
    # Review, 2026-12-06: a second compaction with the same words, under the earlier one
    panes["pane"] = "• Context compacted · 3s\n› hi\n• hello\n"
    daemon.handle_command({"payload": {"command": "text", "args": "/compact", "source": "desktop"}}, t, settings,
                          session="aaw-p", agent="codex", project_dir=tmp_path, project_id="p", turn_watch=watch)
    daemon.watch_for_compact(t, "codex", panes["pane"], watch)
    assert len(posted) == 1
    panes["pane"] += "› /compact\n• Context compacted · 3s\n"
    daemon.watch_for_compact(t, "codex", panes["pane"], watch)
    daemon.watch_for_compact(t, "codex", panes["pane"], watch)
    assert posted == ["Context compacted · 3s."] * 2
    grok = "Compacting conversation…\nCompaction completed in 3.8s.\n"
    gemini = "✦ Chat history compressed from 11097 to 590 tokens.\n"
    assert daemon.COMPACT_RESULTS["grok"][1].search(grok).group(0) == "Compaction completed in 3.8s."
    assert daemon.COMPACT_RESULTS["gemini"][1].search(gemini)
    assert daemon.is_compact_command("gemini", "/compress") and not daemon.is_compact_command("gemini", "/compact")


def test_geminis_screen_answer_is_a_fallback_for_its_hook():
    """The AfterAgent hook writes each answer; the daemon's copy from the screen was a
    second one in the feed (2026-12-06). It is posted only when no answer followed the
    newest prompt."""
    class T:
        def __init__(self, events):
            self.events = events

        def local_events(self):
            return self.events

    user = {"type": "message", "role": "user", "content": "Reply ALPHA."}
    answer = {"type": "message", "role": "assistant", "content": "ALPHA", "source": "hook"}
    note = {"type": "notification", "message": "Response ready: ALPHA"}
    status = {"type": "message", "role": "assistant", "content": "Session running."}
    assert daemon.answered_since_last_prompt(T([user, answer, note]))
    assert not daemon.answered_since_last_prompt(T([user, status]))  # a /status reply is no answer
    assert not daemon.answered_since_last_prompt(T([answer, user]))
    assert not daemon.answered_since_last_prompt(T([]))
    assert daemon.GEMINI_HOOK_GRACE_S > 1.5


def test_scoot_publishes_the_model_its_status_bar_shows_and_rests_after_a_command(monkeypatch):
    """The session showed "qwen2.5", from an old saved session, while scoot ran
    openai/chat-latest; and after /model it stayed "working"."""
    class T:
        def __init__(self):
            self.models, self.statuses = [], []

        def update_project(self, **k):
            self.models.append(k.get("model"))

        def set_project_status(self, status, **k):
            self.statuses.append(status)

        def get_project(self):
            return self.doc

    bar = " ╭o o╮  │  ⏻ openai  │  ⌂ proj  │  ⚙ openai/chat-latest  │  ◈ yolo\n"
    t, watch = T(), {}
    t.doc = {}
    seen = daemon.watch_scoot(t, "›\n" + bar, watch, "")
    assert seen == "openai/chat-latest" and t.models == ["openai/chat-latest"]
    daemon.watch_scoot(t, "›\n" + bar, watch, seen)
    assert t.models == ["openai/chat-latest"]  # once per change
    clock = {"now": 100.0}
    monkeypatch.setattr(daemon.time, "monotonic", lambda: clock["now"])
    watch["slash_since"] = 100.0
    clock["now"] = 103.0
    daemon.watch_scoot(t, "›\n" + bar.replace("o o", "> >"), watch, seen)
    assert t.statuses == []  # working
    daemon.watch_scoot(t, "›\n" + bar, watch, seen)
    assert t.statuses == ["idle"] and "slash_since" not in watch
    t.doc, watch["slash_since"] = {"pending_question_id": "q1"}, 100.0  # a tool card waits
    daemon.watch_scoot(t, "›\n" + bar, watch, seen)
    assert t.statuses == ["idle"]  # not cleared


def test_an_answer_matching_no_option_chooses_nothing():
    """Review, 2026-12-06: a menu answer that matched no option pressed option 0, usually
    "Yes"; an answer that could not be decrypted arrives as its ciphertext."""
    options = ["Yes", "Yes, and don't ask again", "No"]
    assert daemon.option_index("No", options) == 2
    assert daemon.option_index("o1", options) == 1
    for bad in ("v1:Zm9vYmFy", "o3", "o", "", "yes"):
        assert daemon.option_index(bad, options) is None, bad


def test_a_card_is_retired_only_while_it_is_the_one_waiting():
    """Review, 2026-12-06: a daemon whose menu left the screen cleared pending_question_id
    whatever it was, so a hook's card posted meanwhile vanished from the phone."""
    class T:
        def __init__(self, pending):
            self.doc, self.calls = {"pending_question_id": pending}, []

        def get_project(self):
            return self.doc

        def set_project_status(self, status, **kw):
            self.calls.append((status, kw.get("pending_question_id")))

    newer = T("hook-card")
    daemon.retire_card(newer, "menu-card")
    assert newer.calls == [("running", None)]  # the hook's card stays
    mine = T("menu-card")
    daemon.retire_card(mine, "menu-card")
    assert mine.calls == [("running", "")]
    unreadable = T(None)
    unreadable.get_project = lambda: (_ for _ in ()).throw(TimeoutError())
    daemon.retire_card(unreadable, "menu-card")
    assert unreadable.calls == [("running", "")]


def test_one_gemini_answer_per_turn_whichever_writer_is_first(tmp_path):
    """Review, 2026-12-06: the hook and the screen fallback were told apart by time alone,
    so a /status reply suppressed the real answer and a late hook posted it twice. Through
    a real transport's local log (not connected), one turn at a time."""
    from aaw_core.hooks import on_stop
    from aaw_core.transport.relay import RelayTransport
    t = RelayTransport(relay_url="ws://127.0.0.1:9", token="t", computer_id="c", project_id="p",
                       sessions_dir=tmp_path / "sessions", enc_key=None)
    t.init_local_log()
    prompt = {"role": "user", "content": "Reply ALPHA.", "agent": "gemini"}
    # an early hook: the screen copy is not needed
    t.write_event("message", prompt, via="daemon")
    t.write_event("message", {"role": "assistant", "content": "ALPHA", "agent": "gemini"}, source="hook")
    assert daemon.answered_since_last_prompt(t)
    # a /status reply after the next prompt does not count as its answer
    t.write_event("message", dict(prompt, content="Reply BETA."), via="daemon")
    t.write_event("message", {"role": "assistant", "content": "Session running."})
    assert not daemon.answered_since_last_prompt(t) and not on_stop.screen_copy_posted(t)
    # the screen copy goes first; the late hook sees it and does not post again
    t.write_event("message", {"role": "assistant", "content": "BETA", "agent": "gemini"}, source="screen")
    assert on_stop.screen_copy_posted(t)
    assert "source" not in str(t._buffer)  # local only: never sent to the relay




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


def test_a_screen_question_waits_for_a_hooks_card():
    class T:
        def __init__(self, pending):
            self.doc = {"pending_question_id": pending}

        def get_project(self):
            return self.doc

    assert daemon.hook_card_waiting(T("hook-card"))
    assert not daemon.hook_card_waiting(T(""))


def test_a_command_written_on_this_computer_leaves_mobile_mode_alone(monkeypatch, tmp_path):
    """`aaw send` and a message from another session arrive with source "cli": not the phone."""
    monkeypatch.setattr(daemon.tmux, "resumes_conversation", lambda agent, d: True)
    monkeypatch.setattr(daemon.tmux, "restart_agent", lambda *a, **k: True)
    settings = Settings(state_dir=tmp_path, relay_url=None, computer_name="box", keep_awake=False)

    def restart(payload):
        cmd = {"payload": {"command": "text", "args": "/restart", **payload}}
        daemon.handle_command(cmd, FakeTransport(), settings, session="aaw-p", agent="claude", project_dir=tmp_path,
                              project_id="p")
        return settings.mobile_mode_file.exists()

    assert not restart({"source": "cli"})
    assert not restart({"source": "desktop"})
    assert restart({"source": "phone"})
    settings.mobile_mode_file.unlink()
    assert restart({})  # a phone older than the field
