"""/usage reads each agent's own local records. Formats captured on 2026-12-06 from Gemini
CLI 0.72.0, scoot and Grok Build 2.0.13. Before, scoot and Cursor got Claude Code's usage,
Gemini counted 0 messages, and Grok Build's was empty."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from aaw_core.host import usage


class _Transport:
    def __init__(self):
        self.messages: list[str] = []

    def update_computer(self, **kw):
        pass

    def write_event(self, kind, payload):
        self.messages.append(payload["content"])


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("SCOOT_STATE_DIR", raising=False)
    monkeypatch.setattr(usage.shutil, "which", lambda command: None)
    return tmp_path


def _report(agent: str, project: Path) -> str:
    t = _Transport()
    usage.fetch_usage(t, project, agent)
    assert len(t.messages) == 1
    return t.messages[0]


def test_gemini_counts_the_users_messages_in_its_compact_json(home):
    chats = home / ".gemini" / "tmp" / "proj" / "chats"
    chats.mkdir(parents=True)
    now = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
    rows = [{"sessionId": "s", "startTime": now, "lastUpdated": now, "kind": "main"},
            {"id": "1", "type": "user", "content": [{"text": "<session_context>\nThis is the Gemini CLI."}]},
            {"$set": {"lastUpdated": now}},
            {"id": "2", "type": "user", "content": [{"text": "Reply with just the word HI."}]},
            {"id": "3", "type": "gemini", "content": "HI"}]
    (chats / "session-1.jsonl").write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows), encoding="utf-8")
    report = _report("gemini", home / "w" / "proj")
    assert "Today: 1 message\n" in report and "1 message · 1 session" in report


def test_scoot_reports_its_own_sessions_and_tokens(home):
    state = home / ".local" / "state" / "scoot" / "sessions"
    state.mkdir(parents=True)
    session = {"version": 1, "id": "a", "root": str(Path("/w/proj")), "created": time.time(), "updated": time.time(),
               "model": "ollama/qwen2.5:latest", "usage_by_model": {"ollama/qwen2.5:latest":
                                                                    {"prompt": 2369, "completion": 3, "calls": 1}},
               "messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]}
    (state / "a.json").write_text(json.dumps(session), encoding="utf-8")
    report = _report("scoot", Path("/w/proj"))
    assert report.startswith("📊 scoot Usage") and "Project (proj):" in report
    assert "ollama/qwen2.5:latest: 2K" in report and "Claude" not in report


def test_grok_build_and_cursor_read_their_transcripts(home, monkeypatch):
    def transcript(root: Path, folder: str, sid: str, prompts: int):
        d = root / folder / "agent-transcripts" / sid
        d.mkdir(parents=True)
        line = {"role": "user", "message": {"content": [{"type": "text", "text": "<user_query>\nhi\n</user_query>"}]}}
        answer = {"role": "assistant", "message": {"content": [{"type": "text", "text": "hello"}]}}
        (d / f"{sid}.jsonl").write_text("".join(json.dumps(x, separators=(",", ":")) + "\n"
                                                for _ in range(prompts) for x in (line, answer)), encoding="utf-8")

    transcript(home / ".grok" / "agent-host" / "projects", "w-my-proj", "g1", 3)
    transcript(home / ".cursor" / "projects", "w-other", "c1", 2)
    grok = _report("grok", Path("/w/my_proj"))  # "_" and "/" both become "-"
    assert grok.startswith("📊 Grok Build Usage") and "All: 3 messages · 1 session" in grok
    assert "Total: 3 messages" in grok  # never the Cursor CLI's
    assert "Total: 2 messages" in _report("cursor", Path("/w/x"))
    # cursor-agent that is Grok Build reads Grok Build's records
    monkeypatch.setattr(usage.shutil, "which", lambda command: str(home / "agent-host-2.0.13-macos-aarch64"))
    assert "Total: 3 messages" in _report("cursor", Path("/w/x"))


def test_an_agent_without_records_says_so(home):
    for agent in ("scoot", "cursor", "gemini", "grok"):
        assert _report(agent, Path("/w/p")).startswith(f"No usage to show: {agent}"), agent


def test_counts_dated_by_session_say_so(home):
    """Review, 2026-12-06: scoot's records date a session, not its messages, so a long
    session used today counted whole as "Today"."""
    state = home / ".local" / "state" / "scoot" / "sessions"
    state.mkdir(parents=True)
    old = {"version": 1, "id": "a", "root": "/w/proj", "created": time.time() - 40 * 86400, "updated": time.time(),
           "messages": [{"role": "user", "content": "hi"}] * 30}
    (state / "a.json").write_text(json.dumps(old), encoding="utf-8")
    report = _report("scoot", Path("/w/proj"))
    assert "In sessions used today: 30 messages" in report and "Today:" not in report


def test_grok_build_is_named_as_the_sessions_variant(home, monkeypatch):
    """The phones and the Mac app show Grok Build's own badge for a session started as
    grok or cursor when that command is Grok Build (2026-12-07)."""
    agent_host = home / "agent-host-2.0.13-macos-aarch64"
    agent_host.write_text("")
    monkeypatch.setattr(usage.shutil, "which", lambda command: str(agent_host) if command in ("grok", "cursor-agent")
                        else None)
    assert usage.agent_variant("grok") == "grok-build" and usage.agent_variant("cursor") == "grok-build"
    assert usage.agent_variant("claude") == ""
    monkeypatch.setattr(usage.shutil, "which", lambda command: "/usr/local/bin/grok")
    assert usage.agent_variant("grok") == ""  # the old Grok CLI
