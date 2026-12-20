"""Stop handler for Google's Antigravity CLI (`agy`). Called by the on_stop dispatcher,
never directly. Also what the other hooks share about its payloads.

Every hook input names the conversation (``conversationId``), the model (``modelName``),
the last prompt (``lastUserInput``) and the conversation's record (``transcriptPath``):
JSONL, one step per line, under
``~/.gemini/antigravity-cli/brain/<conversation id>/.system_generated/logs/``. A prompt is
a ``USER_INPUT`` step, each step of the answer a ``PLANNER_RESPONSE`` whose ``content`` is
missing while it only calls tools. No hook input carries the answer's text, and no Stop
fires for a turn the user interrupted: the daemon sees that one on the screen (checked
with 1.6.1, 2026-12-20).
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from aaw_core.tail import lines_from_end

ANSWER_WAIT_S = 1.5  # the record is written as the hook fires; give a late line a moment

# Its tool names, as the names the cards' and the status line's wording knows.
TOOLS = {"run_command": "Bash", "write_file": "Write", "edit_file": "Edit", "read_file": "Read"}


def tool_call(payload: dict) -> tuple[str, dict]:
    """(tool_name, tool_input) of a PreToolUse or PostToolUse input, in the shape the
    other agents' hooks use: ``toolCall`` holds ``name`` and ``args``, a shell command is
    ``CommandLine`` and a file ``Path``."""
    call = payload.get("toolCall")
    call = call if isinstance(call, dict) else {}
    name = str(call.get("name") or "")
    args = call.get("args")
    args = dict(args) if isinstance(args, dict) else {}
    if "CommandLine" in args and "command" not in args:
        args["command"] = args["CommandLine"]
    if "Path" in args and "file_path" not in args:
        args["file_path"] = args["Path"]
    return TOOLS.get(name, name), args


def is_subagent(payload: dict) -> bool:
    """A subagent's conversation fires the same hooks; ``rootConversationId`` then names
    the session's own conversation (CLI 1.5.22 and later)."""
    root, own = payload.get("rootConversationId"), payload.get("conversationId")
    return bool(root) and bool(own) and root != own


def transcript_path(payload: dict) -> str:
    """The conversation's record: what the hook names, else the file the CLI keeps for
    the conversation id. "" when neither is there."""
    named = str(payload.get("transcriptPath") or "")
    if named:
        return named
    conversation = str(payload.get("conversationId") or "")
    if not conversation or "/" in conversation or "\\" in conversation or conversation.startswith("."):
        return ""
    return str(Path.home() / ".gemini" / "antigravity-cli" / "brain" / conversation
               / ".system_generated" / "logs" / "transcript.jsonl")


def response_from_transcript(path_str: str) -> str:
    """The answer of the newest turn: its last step with text, read from the end of the
    record up to the turn's prompt. Never an older turn's: a turn that said nothing
    returns ""."""
    path = Path(path_str)
    if not path_str or not path.is_file():
        return ""
    try:
        for raw in lines_from_end(path):
            try:
                step = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                continue  # a line still being written
            if not isinstance(step, dict):
                continue
            if step.get("type") == "USER_INPUT":
                return ""
            content = step.get("content")
            if step.get("type") == "PLANNER_RESPONSE" and isinstance(content, str) and content.strip():
                return content.strip()
    except OSError:
        return ""
    return ""


def wait_for_response(path_str: str) -> str:
    deadline = time.time() + ANSWER_WAIT_S
    while True:
        answer = response_from_transcript(path_str)
        if answer or time.time() >= deadline:
            return answer
        time.sleep(0.25)


def session_model(payload: dict) -> str:
    """The model the hook input names ("gemini-helium-high"), "" when it names none."""
    model = payload.get("modelName")
    return model.strip() if isinstance(model, str) else ""


def run(payload: dict) -> tuple[str, str, bool, str]:
    """Returns (response_text, user_prompt, is_final_stop, api_error_text).

    Stop fires at the end of each turn and the session goes on; nothing fires when the
    session ends. The prompt comes from the PreInvocation hook. A turn that ended on an
    error says so in ``error``."""
    if is_subagent(payload):
        return "", "", False, ""
    error = str(payload.get("error") or "").strip()
    if payload.get("terminationReason") == "ERROR" and error:
        return "", "", False, error
    return wait_for_response(transcript_path(payload)), "", False, ""
