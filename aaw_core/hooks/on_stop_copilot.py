"""Stop handler for GitHub Copilot CLI. Called by the on_stop dispatcher, never directly.

Copilot keeps one record per session, ``events.jsonl`` under
``~/.copilot/session-state/<session id>/``: one JSON object per line, ``type`` and
``data``. A prompt is a ``user.message``, each step of the answer an
``assistant.message`` whose ``content`` is empty while it only calls tools and whose
``model`` names the model that wrote it. The Stop hook's input names the file
(``transcript_path``); the other hooks name only the session (checked with 1.0.123,
2026-12-09).
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

TAIL_BYTES = 8 * 1024 * 1024  # a turn's messages sit at the end; a long session's record is large
ANSWER_WAIT_S = 1.5  # the record is written just before the hook fires; give a late line a moment


def copilot_home() -> Path:
    return Path(os.environ.get("COPILOT_HOME") or Path.home() / ".copilot")


def transcript_path(payload: dict) -> str:
    """The session's record: what the hook names, else the file Copilot keeps for the
    session id. "" when neither is there."""
    named = str(payload.get("transcript_path") or payload.get("transcriptPath") or "")
    if named:
        return named
    session = str(payload.get("session_id") or payload.get("sessionId") or "")
    if not session or "/" in session or "\\" in session or session.startswith("."):
        return ""
    return str(copilot_home() / "session-state" / session / "events.jsonl")


def _tail_events(path_str: str) -> list[dict]:
    """The record's last TAIL_BYTES as events, oldest first. A first line cut by the
    window, or a last one still being written, is skipped."""
    path = Path(path_str)
    if not path_str or not path.is_file():
        return []
    try:
        with path.open("rb") as f:
            size = f.seek(0, 2)
            f.seek(max(0, size - TAIL_BYTES))
            raw = f.read()
    except OSError:
        return []
    events = []
    for line in raw.split(b"\n"):
        if not line.strip():
            continue
        try:
            event = json.loads(line.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if isinstance(event, dict) and isinstance(event.get("data"), dict):
            events.append(event)
    return events


def response_from_events(events: list[dict]) -> str:
    """The answer of the newest turn: the last assistant message with text after the last
    prompt. Never an older turn's: a turn that said nothing returns ""."""
    answer = ""
    for event in events:
        kind = event.get("type")
        if kind == "user.message":
            answer = ""
        elif kind == "assistant.message":
            content = event["data"].get("content")
            if isinstance(content, str) and content.strip():
                answer = content.strip()
    return answer


def response_from_transcript(path_str: str) -> str:
    deadline = time.time() + ANSWER_WAIT_S
    while True:
        answer = response_from_events(_tail_events(path_str))
        if answer or time.time() >= deadline:
            return answer
        time.sleep(0.25)


def session_model(payload: dict) -> str:
    """The model that wrote the session's newest answer, "" before the first one. With
    Copilot on "auto" each answer still names the model that was picked."""
    for event in reversed(_tail_events(transcript_path(payload))):
        if event.get("type") == "assistant.message":
            model = event["data"].get("model")
            if isinstance(model, str) and model.strip() and model.strip() != "auto":
                return model.strip()
    return ""


def run(payload: dict) -> tuple[str, str, bool, str]:
    """Returns (response_text, user_prompt, is_final_stop, api_error_text).

    Copilot fires Stop at the end of a turn (the session goes on) and SessionEnd when
    the session is over (the Stop before it already carried the last answer). The prompt
    comes from the UserPromptSubmit hook."""
    if payload.get("hook_event_name") == "SessionEnd":
        return "", "", True, ""
    return response_from_transcript(transcript_path(payload)), "", False, ""
