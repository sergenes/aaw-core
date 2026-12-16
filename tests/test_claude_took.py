"""A prompt counts as delivered to Claude only once Claude's own history shows it.

2026-12-14, the articles session: the daemon typed a 220-character prompt into an idle
Claude, the input showed empty after Enter, and the feed said "sent"; Claude never had it
(not in its transcript, not in its history). The phones kept no "Send Again" for it."""
import json

import pytest

from aaw_core import daemon
from aaw_core.host import claude_history

PROMPT = ("should it be REPL instead cli? or CLI/REPL or cli is fine? Ctrl+R, the terminal's "
          "history search, works inside Claude Code, Codex CLI and Gemini CLI too.")


@pytest.fixture
def history(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(daemon, "TAKEN_WAIT_S", 0.0)
    monkeypatch.setattr(daemon, "_history_works", False)
    path = tmp_path / "history.jsonl"
    path.write_text("")

    def add(display, ts, pasted=None):
        with path.open("a") as f:
            f.write(json.dumps({"display": display, "pastedContents": pasted or {}, "timestamp": ts,
                                "project": "/x"}) + "\n")
    return add


def test_a_prompt_in_the_history_is_taken(history):
    history(PROMPT, 1_000)
    assert claude_history.prompt_recorded(PROMPT, 1_000) is True
    assert daemon.claude_took("claude", PROMPT, 1_000) is True


def test_an_older_entry_of_the_same_text_does_not_count(history):
    history(PROMPT, 1_000)
    assert claude_history.prompt_recorded(PROMPT, 60_000) is False


def test_multi_line_and_pasted_prompts_are_recognised(history):
    text = "Multi line probe alpha one\nsecond line here\nthird line"
    history(text, 5_000)
    assert claude_history.prompt_recorded(text, 5_000) is True
    long_text = "x " * 2000
    history("[Pasted text #1 +40 lines]", 9_000, {"1": {"id": 1, "type": "text", "content": long_text}})
    assert claude_history.prompt_recorded(long_text, 9_000) is True
    history("[Pasted text #2 +80 lines]", 12_000, {"1": {"id": 1, "type": "text", "contentHash": "ab12"}})
    assert claude_history.prompt_recorded("y " * 3000, 12_000) is True


def test_no_history_file_cannot_tell(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    assert claude_history.prompt_recorded(PROMPT, 0) is None
    assert daemon.claude_took("claude", PROMPT, 0) is True


def test_a_prompt_missing_from_a_working_history_is_not_taken(history):
    history("an earlier prompt this daemon typed", 1_000)
    assert daemon.claude_took("claude", "an earlier prompt this daemon typed", 1_000) is True
    assert daemon.claude_took("claude", PROMPT, 2_000) is False


def test_a_history_that_never_confirmed_anything_does_not_make_prompts_look_lost(history):
    """A Claude that keeps no history (or writes it elsewhere) must not turn every prompt
    into "not delivered": until the history has confirmed one prompt, it is not trusted."""
    assert daemon.claude_took("claude", PROMPT, 2_000) is True


def test_other_agents_are_not_checked(history):
    daemon._history_works = True
    assert daemon.claude_took("codex", PROMPT, 2_000) is True


def test_forward_text_reports_a_prompt_claude_did_not_take(history, monkeypatch):
    """The articles case end to end in the daemon: typed, input empty, not in the history:
    no "sent" echo in the feed, the typed note withdrawn, and False so the caller posts
    "did not reach the session" and marks the command failed."""
    history("an earlier prompt this daemon typed", 1_000)
    daemon.claude_took("claude", "an earlier prompt this daemon typed", 1_000)
    monkeypatch.setattr(daemon.tmux, "send_text", lambda text, session, agent: True)
    monkeypatch.setattr(daemon, "deliver_late", lambda transport, session: False)

    class T:
        def __init__(self):
            self.events, self.notes = [], []

        def expect_typed(self, typed, payload):
            self.notes.append(payload)

        def write_event(self, *a, **k):
            self.events.append(a)

    t = T()
    assert daemon.forward_text(t, "aaw-articles", "claude", PROMPT, command_id="c1") is False
    assert t.events == []
    assert t.notes[-1] is None
    daemon._late.clear()
