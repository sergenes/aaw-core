"""App sessions: the agent runs with no terminal and the daemon speaks its JSON stream.

The end-to-end test uses a real relay, the real daemon as a subprocess and a simulated
phone, like test_e2e_host.py, with a fake `claude` that speaks the stream: it asks for
permission, asks a question with options, answers, and can be told to die. No tmux."""

from __future__ import annotations

import gzip
import json
import os
import sys
from pathlib import Path

import pytest
from test_relay import _phone_connect, _poll_until, _recv_until, live_relay  # noqa: F401 (fixture)

from aaw_core import appdaemon, compat, transcript
from aaw_core.config import load_settings
from aaw_core.encryption import decrypt, load_or_create_key
from aaw_core.host import appsessions, sessions, tmux
from aaw_core.host.identity import load_or_create_identity
from aaw_core.transport.base import make_command
from aaw_core.transport.relay import RelayTransport

FAKE_CLAUDE = r'''#!{python}
import json, os, sys, uuid

args = sys.argv[1:]
conversation = args[args.index("--resume") + 1] if "--resume" in args else "conv-" + uuid.uuid4().hex[:8]
log = open(os.environ["FAKE_CLAUDE_LOG"], "a")


def note(obj):
    log.write(json.dumps(obj) + "\n")
    log.flush()


def out(obj):
    print(json.dumps(obj), flush=True)


def ask(tool, data):
    out({{"type": "control_request", "request_id": "req-" + uuid.uuid4().hex[:6],
          "request": {{"subtype": "can_use_tool", "tool_name": tool, "display_name": tool, "input": data}}}})
    reply = json.loads(sys.stdin.readline())
    note({{"reply": reply["response"]["response"]}})


note({{"argv": args, "project": os.environ.get("AAW_PROJECT"), "agent": os.environ.get("AAW_AGENT"),
      "tmux": os.environ.get("TMUX"), "pid": os.getpid()}})
if conversation == "conv-gone":
    sys.exit(1)  # a conversation that cannot be opened
opens = os.environ["FAKE_CLAUDE_LOG"] + ".opens"
if "--resume" in args and os.path.exists(opens) and conversation not in open(opens, encoding="utf-8").read():
    sys.exit(1)  # the test named the only conversations that open
out({{"type": "system", "subtype": "init", "session_id": conversation}})
for line in sys.stdin:
    msg = json.loads(line)
    if msg["type"] == "control_request":
        note({{"control": msg["request"]["subtype"]}})
        out({{"type": "control_response", "response": {{"subtype": "success", "request_id": msg["request_id"]}}}})
        continue
    if msg["type"] != "user":
        continue
    text = msg["message"]["content"][0]["text"]
    note({{"prompt": text}})
    out({{"type": "system", "subtype": "init", "session_id": conversation}})  # as Claude Code does, per turn
    if "serve" in text:  # something left running in the background
        import subprocess
        note({{"child": subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL).pid}})
    if text.startswith("write"):
        ask("Write", {{"file_path": "/tmp/notes.txt", "content": "x"}})
    elif text.startswith("ask"):
        ask("AskUserQuestion", {{"questions": [
            {{"question": "Which color?", "header": "Color", "options": [{{"label": "Red"}}, {{"label": "Blue"}}]}},
            {{"question": "Which size?", "header": "Size", "options": [{{"label": "S"}}, {{"label": "L"}}]}}]}})
    elif text == "die":
        sys.exit(3)
    elif text.startswith("slow"):  # a long turn: it ends when the test says so
        import time
        gate = os.environ["FAKE_CLAUDE_LOG"] + ".go"
        while not os.path.exists(gate):
            time.sleep(0.05)
        os.remove(gate)
    out({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "done: " + text}}]}}}})
    out({{"type": "result", "subtype": "success"}})
'''
SESSION_ID = "appe2e"


# ── the record ───────────────────────────────────────────────────────────────


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("AAW_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("AAW_KEEP_AWAKE", "false")
    s = load_settings()
    s.state_dir.mkdir()
    return s


def test_a_record_lives_until_it_is_stopped_and_keeps_its_conversation(settings):
    assert appsessions.read(settings, "site") is None
    assert not appsessions.exists(settings, "site")
    appsessions.write(settings, "site", agent="claude", path="/p/site", stopped=False)
    appsessions.write(settings, "site", conversation="abc")
    assert appsessions.exists(settings, "site")
    assert appsessions.all_records(settings) == {
        "site": {"agent": "claude", "path": "/p/site", "conversation": "abc", "stopped": False}}

    assert appsessions.mark_stopped(settings, "site")
    assert not appsessions.exists(settings, "site")
    assert appsessions.all_records(settings) == {}
    assert appsessions.read(settings, "site")["conversation"] == "abc"  # kept for the next start
    assert not appsessions.mark_stopped(settings, "site")  # already stopped

    assert appsessions.remove(settings, "site")
    assert appsessions.read(settings, "site") is None


def test_an_app_session_is_a_live_session_without_tmux(settings, monkeypatch):
    monkeypatch.setattr(sessions, "_tmux_sessions", list)
    monkeypatch.setattr(tmux, "has_session", lambda *a, **k: False)
    appsessions.write(settings, "site", agent="claude", path="/p/site", stopped=False)
    live = sessions.list_sessions()
    assert [(s.project, s.path, s.app) for s in live] == [("site", "/p/site", True)]
    assert sessions.session_alive("site")
    assert sessions.session_agent("site") == "claude"
    assert sessions.session_path("site") == "/p/site"
    appsessions.mark_stopped(settings, "site")
    assert sessions.list_sessions() == []
    assert not sessions.session_alive("site")


def test_the_record_of_another_agent_does_not_make_an_app_session(settings, tmp_path, monkeypatch):
    """A folder that ran Claude Code with no terminal, then another agent with no kind named."""
    appsessions.write(settings, "lab", agent="claude", path=str(tmp_path), stopped=True)
    assert sessions.was_app_session(settings, "lab", "claude")
    assert not sessions.was_app_session(settings, "lab", "codex")
    assert not sessions.was_app_session(settings, "other", "claude")
    # It goes on as a terminal session (which fails here on the host being off, not on the kind).
    monkeypatch.setattr(sessions.shutil, "which", lambda name: "/usr/bin/" + name)
    with pytest.raises(sessions.SessionError, match="the host is off"):
        sessions.start_session(settings, tmp_path, "lab", "codex")
    assert appsessions.read(settings, "lab") is None  # a terminal session from here on


def test_only_claude_runs_as_an_app_session(settings, tmp_path):
    settings.enabled_flag.write_text("1", encoding="utf-8")
    with pytest.raises(sessions.SessionError, match="app session runs claude"):
        sessions.start_session(settings, tmp_path, "site", "codex", app=True)
    assert appsessions.read(settings, "site") is None


# ── cards ────────────────────────────────────────────────────────────────────


def test_a_tool_request_reads_as_a_terminal_card_does():
    assert appdaemon.describe_tool({"tool_name": "Bash", "input": {"command": "npm test"}}) == "Run: npm test"
    assert appdaemon.describe_tool({"tool_name": "Write", "input": {"file_path": "/p/a.txt"}}) \
        == "Create / overwrite: /p/a.txt"
    assert appdaemon.describe_tool({"tool_name": "Mystery", "input": {}}) == "Allow Mystery?"


def test_the_engines_own_commands_are_not_asked_about():
    assert appdaemon.own_command({"tool_name": "Bash", "input": {"command": "aaw tell site 'hello'"}})
    assert not appdaemon.own_command({"tool_name": "Bash", "input": {"command": "aaw tell site hi; rm -rf /"}})
    assert not appdaemon.own_command({"tool_name": "Write", "input": {"command": "aaw peers"}})


def test_the_pre_tool_hook_stays_out_of_an_app_session(settings, monkeypatch):
    from aaw_core.hooks import on_pre_tool
    monkeypatch.setenv("AAW_PROJECT", "site")
    monkeypatch.setenv("AAW_AGENT", "claude")
    monkeypatch.setenv("AAW_APP_SESSION", "1")
    settings.enabled_flag.write_text("1", encoding="utf-8")
    settings.mobile_mode_file.write_text("manual", encoding="utf-8")
    monkeypatch.setattr(on_pre_tool, "decide", lambda *a: pytest.fail("the hook asked"))
    assert on_pre_tool.main() == 0


def test_an_answer_names_an_option_by_text_or_by_index():
    assert appdaemon.pick_option("No", ["Yes", "No"]) == "No"
    assert appdaemon.pick_option("o1", ["Yes", "No"]) == "No"
    assert appdaemon.pick_option("o7", ["Yes", "No"]) is None
    assert appdaemon.pick_option("something else", ["Yes", "No"]) is None


# ── end to end ───────────────────────────────────────────────────────────────


@pytest.fixture
def host(tmp_path, monkeypatch, live_relay):  # noqa: F811 - the imported fixture
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "claude"
    fake.write_text(FAKE_CLAUDE.format(python=sys.executable), encoding="utf-8")
    fake.chmod(0o755)
    if os.name == "nt":  # no "#!" there: a .cmd next to it runs the script
        (bin_dir / "claude.cmd").write_text(f'@"{sys.executable}" "%~dp0claude" %*\r\n', encoding="utf-8")
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
    agent_log = tmp_path / "claude.log"
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(agent_log))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(tmp_path))  # an empty ~/.claude: no --continue
    monkeypatch.setenv("TMUX", "/tmp/someone-elses-tmux,1,0")  # must not reach the agent
    monkeypatch.setenv("AAW_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("AAW_RELAY_URL", live_relay)
    monkeypatch.setenv("AAW_KEEP_AWAKE", "false")
    monkeypatch.setattr(tmux, "has_session", lambda *a, **k: False)  # no tmux in this test at all
    monkeypatch.setattr(sessions, "_tmux_sessions", list)
    settings = load_settings()
    settings.state_dir.mkdir()
    ident = load_or_create_identity(settings)
    key = load_or_create_key(settings.session_key_file)
    settings.enabled_flag.write_text("1", encoding="utf-8")
    project = tmp_path / "proj"
    project.mkdir()

    def notes() -> list[dict]:
        return [json.loads(ln) for ln in agent_log.read_text(encoding="utf-8").splitlines()] if agent_log.exists() else []

    try:
        yield settings, ident, key, project, live_relay, notes
    finally:
        appsessions.remove(settings, SESSION_ID)
        sessions.stop_daemon(settings, SESSION_ID, grace=3)
        # A fake agent held in a long turn outlives a daemon that was killed: it waits for a
        # gate no test opens any more. 23 of them had piled up on a Mac by 2026-12-25.
        for pid in [n.get("pid") or n["child"] for n in notes() if "pid" in n or "child" in n]:
            if sessions._alive(pid):
                sessions._terminate(pid, 3)


def test_app_session_end_to_end(host):
    settings, ident, key, project, relay_url, notes = host
    lines = sessions.start_session(settings, project, SESSION_ID, "claude", app=True)
    assert any("daemon started" in ln for ln in lines), lines
    assert [s.project for s in sessions.list_sessions() if s.app] == [SESSION_ID]

    reader = RelayTransport(relay_url=relay_url, token=ident.token, computer_id=ident.computer_id,
                            project_id=SESSION_ID, sessions_dir=settings.sessions_dir / "reader", enc_key=key).start()
    try:
        assert reader.wait_connected(10)

        def status():
            return (reader.list_projects().get(SESSION_ID) or {}).get("status")

        # the agent starts with the session's identity and no terminal around it
        start = _poll_until(lambda: next((n for n in notes() if "argv" in n), None), timeout=30)
        assert start["project"] == SESSION_ID and start["agent"] == "claude" and start["tmux"] is None
        assert "--resume" not in start["argv"] and "--continue" not in start["argv"]
        assert {"-p", "stream-json", "--permission-prompt-tool", "stdio"} <= set(start["argv"])
        assert _poll_until(lambda: status() == "idle", timeout=30)
        doc = reader.list_projects()[SESSION_ID]
        assert doc["agent"] == "claude" and doc["app"] is True
        assert decrypt(doc["project_path"], key) == str(project)
        conversation = _poll_until(lambda: (appsessions.read(settings, SESSION_ID) or {}).get("conversation"),
                                   timeout=15)

        phone = _phone_connect(relay_url, reader.register_phone_token())
        phone.send(json.dumps({"type": "subscribe", "project_id": SESSION_ID}))

        def send(text: str) -> dict:
            cmd = make_command(text, key, source="phone")
            phone.send(json.dumps({"type": "command", "project_id": SESSION_ID, "command": cmd}))
            return cmd

        def next_question() -> dict:
            frame = _recv_until(phone, lambda f: f.get("type") == "event" and f["event"]["type"] == "question",
                                timeout=30)
            return frame["event"]

        # a prompt reaches the agent, is echoed to the feed, and its command is consumed
        cmd = send("write the notes")
        ev = _recv_until(phone, lambda f: f.get("type") == "event" and f["event"]["type"] == "message", timeout=30)
        assert decrypt(ev["event"]["payload"]["content"], key) == "write the notes"
        assert _poll_until(lambda: {"prompt": "write the notes"} in notes(), timeout=15)

        # the tool it wants to use is a card; "Yes" lets it go on
        q = next_question()
        assert decrypt(q["payload"]["question"], key) == "Create / overwrite: /tmp/notes.txt"
        assert [decrypt(o, key) for o in q["payload"]["options_enc"]] == ["Yes", "Yes for this session", "No"]
        assert _poll_until(lambda: status() == "waiting", timeout=15)
        reader.write_answer(q["id"], "Yes")
        reply = _poll_until(lambda: next((n["reply"] for n in notes() if "reply" in n), None), timeout=30)
        assert reply == {"behavior": "allow", "updatedInput": {"file_path": "/tmp/notes.txt", "content": "x"}}
        assert _poll_until(lambda: status() == "idle", timeout=30)
        assert all(d.get("consumed") for d in reader.list_commands(SESSION_ID) if d.get("id") == cmd["id"])

        # "No" refuses it
        send("write it again")
        reader.write_answer(next_question()["id"], "No")
        assert _poll_until(lambda: [n["reply"] for n in notes() if "reply" in n][1:2]
                           == [{"behavior": "deny", "message": appdaemon.DENIED}], timeout=30)

        # a question with options, two of them in one request, asked one after the other
        send("ask me")
        q1 = next_question()
        assert decrypt(q1["payload"]["question"], key) == "Which color?"
        reader.write_answer(q1["id"], "Blue")
        q2 = next_question()
        assert decrypt(q2["payload"]["question"], key) == "Which size?"
        reader.write_answer(q2["id"], "o1")  # by index
        answered = _poll_until(lambda: [n["reply"] for n in notes() if "reply" in n][2:3], timeout=30)[0]
        assert answered["behavior"] == "allow"
        assert answered["updatedInput"]["answers"] == {"Which color?": "Blue", "Which size?": "L"}
        assert _poll_until(lambda: status() == "idle", timeout=30)

        # "/interrupt" reaches the agent as a control request, not as a prompt
        send("/interrupt")
        assert _poll_until(lambda: {"control": "interrupt"} in notes(), timeout=15)
        assert {"prompt": "/interrupt"} not in notes()

        # a stop ends the agent and keeps the conversation for the next start
        sessions.stop_session(settings, SESSION_ID)
        assert _poll_until(lambda: status() == "stopped", timeout=30)
        assert _poll_until(lambda: sessions.daemon_pid(settings, SESSION_ID) is None, timeout=30)
        assert sessions.list_sessions() == []
        assert appsessions.read(settings, SESSION_ID)["conversation"] == conversation

        # started again with no kind named: an app session again, inside that conversation
        sessions.start_session(settings, project, SESSION_ID, "claude")
        resumed = _poll_until(lambda: [n for n in notes() if "argv" in n][1:2], timeout=30)[0]
        assert resumed["argv"][resumed["argv"].index("--resume") + 1] == conversation
        assert _poll_until(lambda: status() == "idle", timeout=30)

        # the agent dies by itself: the session says so and is stopped
        send("die")
        assert _poll_until(lambda: status() == "stopped", timeout=45)
        assert _poll_until(lambda: sessions.daemon_pid(settings, SESSION_ID) is None, timeout=30)
        assert not appsessions.exists(settings, SESSION_ID)
        local = (settings.sessions_dir / f"{SESSION_ID}.jsonl").read_text(encoding="utf-8")
        assert "Claude Code ended (exit 3)" in local
        phone.close()
    finally:
        reader.stop(flush_timeout=0)


def test_restart_says_what_it_did_and_an_ended_session_can_be_removed(host, capsys):
    """`/restart` in an app session shows nothing by itself (no terminal redraws), so the
    feed says it; and `aaw remove` forgets an ended session here and on the relay, which
    tells the phone."""
    from aaw_core.host import cli, state
    settings, ident, key, project, relay_url, notes = host
    sessions.start_session(settings, project, SESSION_ID, "claude", app=True)
    reader = RelayTransport(relay_url=relay_url, token=ident.token, computer_id=ident.computer_id,
                            project_id=SESSION_ID, sessions_dir=settings.sessions_dir / "reader", enc_key=key).start()
    log = settings.sessions_dir / f"{SESSION_ID}.jsonl"
    mirror = state.mirror_dir(settings.state_dir)
    try:
        assert reader.wait_connected(10)

        def status():
            return (reader.list_projects().get(SESSION_ID) or {}).get("status")

        assert _poll_until(lambda: status() == "idle", timeout=30)
        conversation = _poll_until(lambda: (appsessions.read(settings, SESSION_ID) or {}).get("conversation"),
                                   timeout=15)
        phone = _phone_connect(relay_url, reader.register_phone_token())
        phone.send(json.dumps({"type": "subscribe", "project_id": SESSION_ID}))
        phone.send(json.dumps({"type": "command", "project_id": SESSION_ID,
                               "command": make_command("/restart", key, source="phone")}))
        again = _poll_until(lambda: [n for n in notes() if "argv" in n][1:2], timeout=30)[0]
        assert again["argv"][again["argv"].index("--resume") + 1] == conversation
        assert _poll_until(lambda: "Claude Code was started again" in log.read_text(encoding="utf-8"), timeout=15)
        assert {"prompt": "/restart"} not in notes()

        # a running session is not removed
        with pytest.raises(SystemExit):
            cli.main(["remove", SESSION_ID])
        assert "is running" in capsys.readouterr().err
        assert log.exists()

        sessions.stop_session(settings, SESSION_ID)
        assert _poll_until(lambda: status() == "stopped", timeout=30)
        assert _poll_until(lambda: sessions.daemon_pid(settings, SESSION_ID) is None, timeout=30)
        reader.mirror_projects(reader.list_projects())
        assert SESSION_ID in state.read_projects(mirror)

        assert cli.main(["remove", SESSION_ID]) == 0
        assert capsys.readouterr().out.strip() == f"Removed {SESSION_ID}."
        _recv_until(phone, lambda f: f == {"type": "project_delete", "project_id": SESSION_ID}, timeout=15)
        assert SESSION_ID not in reader.list_projects()
        assert not log.exists() and SESSION_ID not in state.read_projects(mirror)
        assert appsessions.read(settings, SESSION_ID) is None
        with pytest.raises(SystemExit):  # nothing left by that name
            cli.main(["remove", SESSION_ID])
        assert "no session" in capsys.readouterr().err
        phone.close()
    finally:
        reader.stop(flush_timeout=0)


def test_a_conversation_that_cannot_be_opened_starts_fresh(host):
    settings, _ident, _key, project, _relay_url, notes = host
    appsessions.write(settings, SESSION_ID, agent="claude", path=str(project), conversation="conv-gone", stopped=True)
    sessions.start_session(settings, project, SESSION_ID, "claude")
    starts = _poll_until(lambda: [n for n in notes() if "argv" in n][1:2], timeout=40)
    assert "--resume" not in starts[0]["argv"]
    fresh = _poll_until(lambda: (appsessions.read(settings, SESSION_ID) or {}).get("conversation") or None, timeout=15)
    assert fresh.startswith("conv-") and fresh != "conv-gone"
    assert sessions.daemon_pid(settings, SESSION_ID)


TRIM_OLD = "11111111-2222-3333-4444-555555555555"


def _trim_setup(host):
    """An idle app session whose last turn named a compacted conversation file."""
    settings, ident, key, project, relay_url, _notes = host
    sessions.start_session(settings, project, SESSION_ID, "claude", app=True)
    reader = RelayTransport(relay_url=relay_url, token=ident.token, computer_id=ident.computer_id,
                            project_id=SESSION_ID, sessions_dir=settings.sessions_dir / "reader", enc_key=key).start()
    assert reader.wait_connected(10)
    _poll_until(lambda: (reader.list_projects().get(SESSION_ID) or {}).get("status") == "idle", timeout=40)
    folder = Path(os.environ["HOME"]) / ".claude" / "projects" / "proj"
    folder.mkdir(parents=True)
    old = folder / f"{TRIM_OLD}.jsonl"

    def line(**entry) -> str:
        return json.dumps({"sessionId": TRIM_OLD, **entry}, separators=(",", ":")) + "\n"
    old.write_text(line(type="user", uuid="u1") + line(parentUuid=None, type="system", subtype="compact_boundary",
                                                       uuid="b1") + line(type="user", uuid="u2"), encoding="utf-8")
    # What the agent's Stop hook does at the end of a turn.
    transcript.publish(settings, reader, SESSION_ID, {"transcript_path": str(old)}, "claude")
    phone = _phone_connect(relay_url, reader.register_phone_token())
    return reader, phone, old


def _notices(settings) -> str:
    feed = settings.sessions_dir / f"{SESSION_ID}.jsonl"
    return feed.read_text(encoding="utf-8") if feed.exists() else ""


def test_trim_end_to_end(host):
    settings, _ident, key, _project, _relay_url, notes = host
    reader, phone, old = _trim_setup(host)
    try:
        whole = old.read_bytes()
        phone.send(json.dumps({"type": "command", "project_id": SESSION_ID,
                               "command": make_command("/trim", key, source="phone")}))
        new = _poll_until(lambda: next((p for p in old.parent.glob("*.jsonl") if p != old), None), timeout=30)
        # the agent is started on the new conversation, and says so
        assert _poll_until(lambda: (appsessions.read(settings, SESSION_ID) or {}).get("conversation") == new.stem,
                           timeout=30)
        assert [n["argv"][-2:] for n in notes() if "argv" in n][-1] == ["--resume", new.stem]
        assert not any("prompt" in n for n in notes())            # "/trim" was never typed to the agent
        # only then is the old file put away, whole
        saved = settings.state_dir / "archive" / SESSION_ID / f"{TRIM_OLD}.jsonl.gz"
        assert _poll_until(lambda: saved.exists() and not old.exists(), timeout=30)
        assert gzip.decompress(saved.read_bytes()) == whole
        assert [json.loads(ln)["uuid"] for ln in new.read_text(encoding="utf-8").splitlines()] == ["b1", "u2"]
        def trimmed_doc():
            doc = reader.list_projects().get(SESSION_ID) or {}
            return doc if doc.get("transcript_trim") else None

        doc = _poll_until(trimmed_doc, timeout=15)
        assert doc["transcript_mb"] == 0 and doc["status"] == "idle"
        assert _poll_until(lambda: "Conversation file trimmed" in _notices(settings), timeout=15)
        assert sessions.daemon_pid(settings, SESSION_ID)
        phone.close()
    finally:
        reader.stop(flush_timeout=0)


def test_a_trimmed_conversation_that_does_not_open_goes_back_to_the_old_file(host):
    settings, _ident, key, _project, _relay_url, notes = host
    reader, phone, old = _trim_setup(host)
    try:
        whole = old.read_bytes()
        Path(os.environ["FAKE_CLAUDE_LOG"] + ".opens").write_text(TRIM_OLD, encoding="utf-8")
        phone.send(json.dumps({"type": "command", "project_id": SESSION_ID,
                               "command": make_command("/trim", key, source="phone")}))
        assert _poll_until(lambda: "did not open" in _notices(settings), timeout=40)
        def resumes() -> list[str]:
            return [n["argv"][-1] for n in notes() if "argv" in n and "--resume" in n["argv"]]

        # The agent started on the old file writes its line a moment after the notice.
        _poll_until(lambda: len(resumes()) == 2, timeout=30)
        assert resumes()[1] == TRIM_OLD and resumes()[0] != TRIM_OLD
        assert [p.name for p in old.parent.glob("*.jsonl")] == [old.name] and old.read_bytes() == whole
        assert _poll_until(lambda: (appsessions.read(settings, SESSION_ID) or {}).get("conversation") == TRIM_OLD,
                           timeout=15)
        assert not (settings.state_dir / "archive").exists()
        assert sessions.daemon_pid(settings, SESSION_ID)
        phone.close()
    finally:
        reader.stop(flush_timeout=0)


def test_an_engine_update_waits_for_the_turn_and_a_forced_restart_says_what_it_cost(host):
    """Seen 2026-12-09: three engine updates in a morning each ended an app session's agent
    in the middle of its work, and nothing in the feed said so."""
    settings, ident, key, project, relay_url, notes = host
    sessions.start_session(settings, project, SESSION_ID, "claude", app=True)
    _poll_until(lambda: (appsessions.read(settings, SESSION_ID) or {}).get("conversation"), timeout=30)
    first = sessions.daemon_pid(settings, SESSION_ID)
    sender = RelayTransport(relay_url=relay_url, token=ident.token, computer_id=ident.computer_id,
                            project_id=SESSION_ID, sessions_dir=settings.sessions_dir / "sender", enc_key=key).start()
    try:
        assert sender.wait_connected(10)
        _update_and_restart(settings, project, notes, first, sender)
    finally:
        sender.stop(flush_timeout=0)


def _update_and_restart(settings, project, notes, first, sender):
    gate = Path(os.environ["FAKE_CLAUDE_LOG"] + ".go")
    feed = settings.sessions_dir / f"{SESSION_ID}.jsonl"

    def record() -> dict:
        return appsessions.read(settings, SESSION_ID) or {}

    def starts() -> int:
        return len([n for n in notes() if "argv" in n])

    def done(text: str) -> bool:
        return feed.exists() and f"done: {text}" in feed.read_text(encoding="utf-8")

    # The fake agent does not run the Stop hook that writes an answer: the feed's status says the turn is over.
    def idle() -> bool:
        return not record().get("working")

    sender.write_command("slow one", source="cli")
    assert _poll_until(lambda: {"prompt": "slow one"} in notes(), timeout=30)
    assert _poll_until(lambda: record().get("working"), timeout=15)

    # The supervisor's start after an update: the daemon stays, with a wish in the record.
    lines = sessions.refresh_daemon(settings, project, SESSION_ID, "claude")
    assert "is working" in lines[0], lines
    assert record().get("restart") is True
    assert sessions.daemon_pid(settings, SESSION_ID) == first and starts() == 1

    gate.write_text("", encoding="utf-8")
    if compat.WINDOWS:
        # The turn ends: the daemon goes, and its successor continues the conversation.
        assert _poll_until(lambda: starts() == 2, timeout=30)
        assert "--resume" in [n for n in notes() if "argv" in n][1]["argv"]
        assert _poll_until(lambda: (pid := sessions.daemon_pid(settings, SESSION_ID)) and pid != first, timeout=15)
        assert _poll_until(lambda: record().get("restart") is False and idle(), timeout=15)
        # An idle session's daemon is told too, and goes at once.
        sessions.refresh_daemon(settings, project, SESSION_ID, "claude")
        assert _poll_until(lambda: starts() == 3, timeout=30)
        agents = 3
    else:
        # The turn ends: the daemon becomes the next one in place. The agent is not started
        # again, so what it left running in the background goes on (2026-12-15).
        daemon_log = settings.daemon_log_file(SESSION_ID)

        def taken_over() -> int:
            return daemon_log.read_text(encoding="utf-8").count("took over the agent")

        def a_turn(text: str) -> None:
            sender.write_command(text, source="cli")
            assert _poll_until(lambda: {"prompt": text} in notes(), timeout=30)  # the daemon writes to it
            assert _poll_until(lambda: record().get("working"), timeout=15)  # and reads it: the turn began
            gate.write_text("", encoding="utf-8")
            assert _poll_until(idle, timeout=15)  # and ended

        assert _poll_until(lambda: taken_over() == 1, timeout=30)
        assert _poll_until(lambda: record().get("restart") is False and idle(), timeout=15)
        agent_pid = next(n["pid"] for n in notes() if "pid" in n)
        assert sessions.daemon_pid(settings, SESSION_ID) == first and starts() == 1 and sessions._alive(agent_pid)
        a_turn("slow, and serve something")
        server = next(n["child"] for n in notes() if "child" in n)
        # An idle session's daemon does the same at once.
        lines = sessions.refresh_daemon(settings, project, SESSION_ID, "claude")
        assert "the agent stays" in lines[0], lines
        assert _poll_until(lambda: taken_over() == 2, timeout=30)
        assert _poll_until(lambda: record().get("restart") is False, timeout=15)
        a_turn("slow, after the second update")
        assert sessions.daemon_pid(settings, SESSION_ID) == first and starts() == 1 and sessions._alive(agent_pid)
        assert sessions._alive(server), "what the agent left running ended with the update"
        agents = 1
    assert appdaemon.CUT_OFF not in feed.read_text(encoding="utf-8")

    # A restart that does not wait (a wedged daemon, `aaw start`): the feed says the turn was cut off.
    _poll_until(lambda: (appsessions.read(settings, SESSION_ID) or {}).get("conversation"), timeout=30)
    sender.write_command("slow two", source="cli")
    assert _poll_until(lambda: record().get("working"), timeout=30)
    sessions.start_daemon(settings, project, SESSION_ID, "claude")
    assert _poll_until(lambda: appdaemon.CUT_OFF in feed.read_text(encoding="utf-8"), timeout=30)
    assert _poll_until(lambda: starts() == agents + 1 and idle(), timeout=30)
    # Its agent went with it: two agents must not work on one conversation (2026-12-25).
    cut_off = [n["pid"] for n in notes() if "pid" in n][agents - 1]
    assert _poll_until(lambda: not sessions._alive(cut_off), timeout=5), "the cut-off agent is still running"

    # A daemon that died in a turn without a word: the next one says it.
    sessions.stop_session(settings, SESSION_ID)
    assert _poll_until(lambda: sessions.daemon_pid(settings, SESSION_ID) is None, timeout=30)
    before = feed.read_text(encoding="utf-8").count(appdaemon.CUT_OFF)
    appsessions.write(settings, SESSION_ID, working=123)
    sessions.start_session(settings, project, SESSION_ID, "claude")
    assert _poll_until(lambda: feed.read_text(encoding="utf-8").count(appdaemon.CUT_OFF) == before + 1, timeout=30)
    assert _poll_until(idle, timeout=15)


class _Quiet:
    def __getattr__(self, name):
        return lambda *a, **k: None


def test_working_means_a_turn_a_waiting_prompt_or_an_open_card(settings, monkeypatch):
    s = appdaemon.AppSession(settings, _Quiet(), Path("/p"), "claude", "site")
    s.agent_proc = _Quiet()
    appsessions.write(settings, "site", agent="claude", path="/p")
    assert not s.busy
    s.prompts_waiting, s.last_turn_event = 1, appdaemon.time.time()
    assert s.busy  # handed over, not taken up yet
    s.on_message({"type": "system", "subtype": "init"})
    assert s.in_turn and s.prompts_waiting == 0 and s.busy
    s.mark_working()
    assert appsessions.read(settings, "site")["working"] > 0
    s.on_message({"type": "result", "result": ""})
    assert not s.busy
    s.mark_working()
    assert appsessions.read(settings, "site")["working"] == 0
    # The agent's init when it starts is no turn.
    s.on_message({"type": "system", "subtype": "init"})
    assert not s.busy
    # A prompt the agent folded into the turn it was in is not waited for forever.
    s.prompts_waiting, s.last_turn_event = 1, appdaemon.time.time() - appdaemon.UNANNOUNCED_PROMPT_S - 1
    assert not s.busy
    # An open card is work in progress, whatever else.
    s.current = object()
    assert s.busy


# ── /model (0.1.30) ──────────────────────────────────────────────────────────


class _ModelTransport:
    def __init__(self):
        self.cards, self.notes, self.fields, self.status, self.answers = [], [], [], [], {}

    def write_event(self, kind, payload, **kw):
        self.cards.append(payload)
        return f"card-{len(self.cards)}"

    def set_project_status(self, status, **kw):
        self.status.append((status, kw))

    def update_project(self, **fields):
        self.fields.append(fields)

    def write_notification(self, text, level="info"):
        self.notes.append((level, text))

    def poll_perm_answer_once(self, event_id):
        return self.answers.pop(event_id, None)


class _ModelAgent:
    def __init__(self):
        self.asked = []

    def set_model(self, model):
        self.asked.append(model)
        return f"req-{len(self.asked)}"

    def drain(self):
        return []


MODELS = [{"value": "default", "resolvedModel": "claude-opus-5-5", "displayName": "Default (recommended)"},
          {"value": "sonnet", "resolvedModel": "claude-sonnet-5-5", "displayName": "Sonnet 5.5"},
          {"value": "claude-opus-4-6", "resolvedModel": "claude-opus-4-6", "displayName": "Opus 4.6", "overflow": True}]


def _model_session():
    from collections import deque
    s = appdaemon.AppSession.__new__(appdaemon.AppSession)
    s.settings, s.agent, s.project_id = None, "claude", "proj"
    s.transport, s.agent_proc = _ModelTransport(), _ModelAgent()
    s.requests, s.current, s.finished = deque(), None, False
    s.models, s.model_card, s.model_asked = [], None, {}
    s.prompts_waiting, s.in_turn, s.last_turn_event, s.marked_working = 0, False, 0.0, False
    s.answer_watch = appdaemon.answer_backstop.TurnWatch()
    s.trim, s.archiving, s.background = {}, None, []
    return s


def test_model_asks_on_a_card_and_changes_to_the_answer():
    s = _model_session()
    s.change_model("")
    assert "has not said yet" in s.transport.notes[-1][1]  # before the agent listed its models

    s.on_control_response({"subtype": "success", "request_id": "init", "response": {"models": MODELS}})
    s.change_model("")
    card = s.transport.cards[-1]
    # The old versions are not on the card.
    assert card["options"] == ["Default (recommended)", "Sonnet 5.5"] and card["kind"] == "choice"
    assert s.transport.status[-1] == ("waiting", {"pending_question_id": "card-1"})

    s.transport.answers["card-1"] = "Sonnet 5.5"
    s.tick()
    assert s.agent_proc.asked == ["sonnet"] and s.model_card is None
    assert s.transport.status[-1] == ("idle", {"pending_question_id": ""})

    s.on_control_response({"subtype": "success", "request_id": "req-1", "response": {"model": "claude-sonnet-5-5"}})
    assert s.transport.fields[-1] == {"model": "claude-sonnet-5-5"}
    assert s.transport.notes[-1][1].startswith("Model: Sonnet 5.5")


def test_model_by_name_and_a_name_the_agent_refuses():
    s = _model_session()
    s.on_control_response({"subtype": "success", "request_id": "init", "response": {"models": MODELS}})
    s.change_model("claude-opus-4-6")  # by id, and one that is not on the card
    s.change_model("SONNET")           # by alias, any case
    s.change_model("no-such")          # passed on as it is
    assert s.agent_proc.asked == ["claude-opus-4-6", "sonnet", "no-such"]
    s.on_control_response({"subtype": "error", "request_id": "req-3", "error": "Model 'no-such' not found"})
    assert s.transport.notes[-1] == ("error", "The model was not changed: Model 'no-such' not found")
    assert s.transport.fields == []  # nothing was recorded as changed


def test_model_is_a_command_of_the_session_not_a_prompt(monkeypatch):
    monkeypatch.setattr(appdaemon, "set_mobile_mode", lambda settings: None)
    s = _model_session()
    s.on_control_response({"subtype": "success", "request_id": "init", "response": {"models": MODELS}})
    delivered = []
    monkeypatch.setattr(appdaemon.AppSession, "deliver", lambda self, text, cmd: delivered.append(text))
    s.handle_command({"payload": {"command": "text", "args": "/model sonnet"}})
    s.handle_command({"payload": {"command": "text", "args": "/model"}})
    s.handle_command({"payload": {"command": "text", "args": "/models are fun"}})
    assert s.agent_proc.asked == ["sonnet"] and len(s.transport.cards) == 1
    assert delivered == ["/models are fun"]


# ── slash commands answered by the agent itself (0.1.32) ─────────────────────


class _CommandTransport(_ModelTransport):
    def __init__(self):
        super().__init__()
        self.messages = []

    def write_event(self, kind, payload, **kw):
        if kind == "message":
            self.messages.append(payload)
            return "m"
        return super().write_event(kind, payload, **kw)


def _command_session(tmp_path):
    from types import SimpleNamespace
    s = _model_session()
    s.transport = _CommandTransport()
    s.settings = SimpleNamespace(sessions_dir=tmp_path)
    s.local_command = None
    return s


def test_a_slash_commands_answer_reaches_the_conversation(tmp_path):
    s = _command_session(tmp_path)
    s.local_command = "/context"
    s.on_message({"type": "result", "subtype": "success", "result": "## Context Usage\n18.1k / 1m"})
    assert s.transport.messages == [{"role": "assistant", "content": "## Context Usage\n18.1k / 1m", "agent": "claude"}]
    assert s.local_command is None and s.transport.status[-1][0] == "idle"


def test_an_ordinary_answer_is_left_to_the_stop_hook(tmp_path):
    s = _command_session(tmp_path)
    s.on_message({"type": "result", "subtype": "success", "result": "Done."})
    assert s.transport.messages == []


def test_an_empty_answer_or_one_already_written_is_not_written_again(tmp_path):
    s = _command_session(tmp_path)
    s.local_command = "/clear"
    s.on_message({"type": "result", "subtype": "success", "result": ""})
    (tmp_path / "proj.jsonl").write_text('{"type": "message", "role": "assistant", "content": "Usage: 4%"}\n', encoding="utf-8")
    s.local_command = "/usage"
    s.on_message({"type": "result", "subtype": "success", "result": "Usage: 4%"})
    assert s.transport.messages == []


def test_usage_goes_to_the_agent(monkeypatch):
    monkeypatch.setattr(appdaemon, "set_mobile_mode", lambda settings: None)
    s = _model_session()
    delivered = []
    monkeypatch.setattr(appdaemon.AppSession, "deliver", lambda self, text, cmd: delivered.append(text))
    s.handle_command({"payload": {"command": "text", "args": "/usage"}})
    assert delivered == ["/usage"] and s.transport.notes == []


def test_on_windows_an_engine_update_waits_for_the_agents_background_work(settings, monkeypatch):
    """Windows has no exec, and the agent's job ends all it started with the daemon: the
    update waits for a build or a dev server, for a day at most."""
    s = appdaemon.AppSession(settings, _Quiet(), Path("/p"), "claude", "site")
    s.agent_proc = _Quiet()
    now = appdaemon.time.time()
    s.on_message({"type": "system", "subtype": "background_tasks_changed",
                  "tasks": [{"task_id": "b1", "task_type": "local_bash", "description": "npm run dev"}]})
    assert len(s.background) == 1
    monkeypatch.setattr(compat, "WINDOWS", False)
    assert s.may_hand_over({"restart_at": now})  # macOS and Linux: nothing of the agent's ends
    monkeypatch.setattr(compat, "WINDOWS", True)
    assert not s.may_hand_over({"restart_at": now})
    assert s.may_hand_over({"restart_at": now - appdaemon.BACKGROUND_WAIT_S - 1})
    s.on_message({"type": "system", "subtype": "background_tasks_changed", "tasks": []})
    assert s.may_hand_over({"restart_at": now})
    # Never in a turn, or while a card of the model list is open.
    s.in_turn = True
    assert not s.may_hand_over({})
    s.in_turn, s.model_card = False, "q1"
    assert not s.may_hand_over({})


def test_a_handed_agent_that_is_gone_is_started_again(settings, monkeypatch):
    s = appdaemon.AppSession(settings, _Quiet(), Path("/p"), "claude", "site")
    monkeypatch.setenv(appdaemon.ADOPT_ENV, json.dumps({"pid": 1, "stdin": 987, "stdout": 988, "stderr": 989}))
    state = appdaemon.handed_agent()
    assert state["pid"] == 1 and appdaemon.ADOPT_ENV not in os.environ  # read once
    assert not s.adopt_agent(state) and not s.adopt_agent(None)


def test_a_new_agent_process_forgets_the_background_agents_of_the_one_before(settings):
    # Seen 2026-12-30: a PC restarted while ten agents ran, and the phone read "Waiting for
    # 10 background agents to finish" a day later. Nothing of Claude's says they ended.
    from aaw_core.hooks.on_subagent import update_subagents
    t = _ModelTransport()
    assert not appdaemon.forget_background_agents(settings, t, "proj")   # nothing to forget
    assert t.fields == []
    update_subagents(settings, "proj", add="a1")
    update_subagents(settings, "proj", add="a2")
    assert appdaemon.forget_background_agents(settings, t, "proj")
    assert update_subagents(settings, "proj") == []
    assert t.fields == [{"background_agents": []}]


def test_an_idle_app_session_rechecks_its_background_agents(settings, tmp_path):
    from aaw_core.hooks.on_subagent import transcript_file, update_subagents
    d = tmp_path / "claude" / "sess" / "subagents"
    d.mkdir(parents=True)
    (d / "agent-done.meta.json").write_text(json.dumps({"finished": True}), encoding="utf-8")
    update_subagents(settings, "proj", add="done")
    update_subagents(settings, "proj", add="alive")
    t = _ModelTransport()
    appdaemon.recheck_background_agents(settings, t, "proj")             # no transcript known yet
    assert t.fields == []
    transcript_file(settings, "proj").write_text(str(tmp_path / "claude" / "sess.jsonl"), encoding="utf-8")
    appdaemon.recheck_background_agents(settings, t, "proj")
    assert t.fields == [{"background_agents": ["alive"]}]
