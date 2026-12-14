"""Grok Build (xAI, December 2026), the program that replaced the Grok CLI and the Cursor
CLI. It keeps no chat_history.jsonl and no summary.json, so the answer and the model come
from elsewhere. The formats below were captured from Grok Build 2.0.13 on 2026-12-06."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from aaw_core.config import Settings
from aaw_core.hooks import on_stop_claude, on_stop_grok

SID = "752dfdbe-dfc0-4848-9091-df7f6102114b"
# agentHostDaemon:requestedModel:<sid> in ~/.grok/agent-host/data.sqlite, as stored.
MODEL_BLOB = (b"\n\x08grok-4.7\x1a\x0f\n\x07context\x12\x04256k\x1a\x1a\n\x10reasoning_effort"
              b"\x12\x06medium\x1a\r\n\x04fast\x12\x05false")


@pytest.fixture
def settings(tmp_path):
    return Settings(state_dir=tmp_path / "state", relay_url=None, computer_name="box", keep_awake=False)


def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # the home folder on Windows
    for name in ("GROK_SESSION_ID", "GROK_WORKSPACE_ROOT", "GROK_HOOK_EVENT"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def _transcript(home, answers: list[str]) -> str:
    folder = home / ".grok" / "agent-host" / "projects" / "w-proj" / "agent-transcripts" / SID
    folder.mkdir(parents=True)
    path = folder / f"{SID}.jsonl"
    lines = []
    for answer in answers:
        lines.append({"role": "user", "message": {"content": [{"type": "text", "text": "<user_query>\nhi\n</user_query>"}]}})
        lines.append({"role": "assistant", "message": {"content": [{"type": "text", "text": answer}]}})
    path.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
    return str(path)


def _store(home, key_sid: str = SID, blob: bytes = MODEL_BLOB):
    folder = home / ".grok" / "agent-host"
    folder.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(folder / "data.sqlite")
    conn.execute("CREATE TABLE cursorDiskKV (key TEXT PRIMARY KEY, value BLOB)")
    conn.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", (f"agentHostDaemon:requestedModel:{key_sid}", blob))
    conn.commit()
    conn.close()


def test_the_header_line_is_not_an_answer():
    """The feed got "/p/t/c/-/1/s/agenttest/t-grok" as Grok Build's answer (2026-12-06)."""
    assert on_stop_grok.is_chrome("/p/t/c/-/1/s/agenttest/t-grok")
    assert on_stop_grok.is_chrome("/U/s/a/agent-bridge")
    assert not on_stop_grok.is_chrome("/usr/local/bin is on your PATH.")
    assert not on_stop_grok.is_chrome("/etc/hosts")
    pane = ["/p/t/c/-/1/s/agenttest/t-grok", "   ❯ Reply with just the word HELLO.", "   ◆ Thought for 0.5s",
            "   HELLO", "╭──────╮", "│ ❯    │", "╰──────╯", "  Shift+Tab:mode  │  Ctrl+x:shortcuts"]
    assert "/p/t/c" not in on_stop_grok.response_from_grok_pane(pane)


def test_the_answer_comes_from_the_hook_input_first(settings, tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    payload = {"hook_event_name": "Stop", "session_id": SID, "transcript_path": _transcript(home, ["older"]),
               "last_assistant_message": "HELLO"}
    assert on_stop_grok.run(payload, settings, "t-grok")[0] == "HELLO"
    camel = {"sessionId": SID, "lastAssistantMessage": "From the camelCase key."}
    assert on_stop_grok.run(camel, settings, "t-grok2")[0] == "From the camelCase key."


def test_a_clipped_answer_is_read_whole_from_the_transcript(settings, tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    payload = {"session_id": SID, "transcript_path": _transcript(home, ["first", "The whole long answer."]),
               "last_assistant_message": "The whole lo… [+40000 chars]"}
    assert on_stop_grok.run(payload, settings, "t-grok")[0] == "The whole long answer."


def test_without_the_message_the_transcript_has_the_answer(settings, tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    payload = {"session_id": SID, "transcript_path": _transcript(home, ["one", "HELLO"])}
    assert on_stop_grok.run(payload, settings, "t-grok")[0] == "HELLO"


def test_the_model_comes_from_the_agent_host_store(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    _store(home)
    assert on_stop_grok.agent_host_model(SID) == "grok-4.7"
    assert on_stop_grok.agent_host_model("someone-else") == ""
    assert on_stop_grok.agent_host_model("") == ""
    # what a hook sees: its session id, or only the transcript's name
    assert on_stop_claude.active_model({"session_id": SID, "cwd": "/w/proj"}, "grok") == "grok-4.7"
    transcript_only = {"transcript_path": f"/x/agent-transcripts/{SID}/{SID}.jsonl"}
    assert on_stop_claude.active_model(transcript_only, "grok") == "grok-4.7"
    monkeypatch.setenv("GROK_SESSION_ID", "other-id-format")  # the transcript's name still finds it
    assert on_stop_claude.active_model(transcript_only, "grok") == "grok-4.7"


def test_a_missing_or_odd_store_is_an_unknown_model(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    assert on_stop_grok.agent_host_model(SID) == ""  # no store at all
    _store(home, blob=b"\x12\x03abc")  # field 1 missing
    assert on_stop_grok.agent_host_model(SID) == ""
    assert on_stop_grok._protobuf_first_string(b"\n\x09grok") == ""  # shorter than it says
    assert on_stop_grok._protobuf_first_string(b"") == ""


def test_a_transcript_of_another_session_or_place_is_not_read(settings, tmp_path, monkeypatch):
    """Review, 2026-12-06: the hook read whatever transcript_path named, so a misrouted path
    could put another project's answer into this feed."""
    home = _home(tmp_path, monkeypatch)
    mine = _transcript(home, ["HELLO"])
    assert on_stop_grok.response_from_transcript({"session_id": SID, "transcript_path": mine}) == "HELLO"
    assert on_stop_grok.response_from_transcript({"session_id": "another-session", "transcript_path": mine}) == ""
    elsewhere = tmp_path / "elsewhere" / "agent-transcripts" / SID / f"{SID}.jsonl"
    elsewhere.parent.mkdir(parents=True)
    elsewhere.write_text(Path(mine).read_text(encoding="utf-8"), encoding="utf-8")
    assert on_stop_grok.response_from_transcript({"session_id": SID, "transcript_path": str(elsewhere)}) == ""
    assert on_stop_grok.response_from_transcript({"session_id": SID, "transcript_path": "/etc/hosts"}) == ""
