"""UserPromptSubmit hook: the user's prompt appears on the phone right away.

Fires each time the user submits a prompt to Claude Code, Codex, or Gemini, and before
each call Antigravity CLI makes to its model (its PreInvocation: see user_prompt_from).
Never blocks: it always exits 0 with no output, whatever happens.
"""

from __future__ import annotations

import json
import re
import sys

from aaw_core.hooks.common import mark_prompt, open_transport, preamble, read_payload
from aaw_core.hooks.on_stop_claude import active_model, model_from_hook

# Claude Code fires UserPromptSubmit for its own synthetic turns too, e.g. a finished
# background task wrapped in <task-notification>, and a subagent's report wrapped
# in <agent-message>. Not the user's words, so they never reach the feed.
SYNTHETIC_PROMPT_PREFIXES = ("<task-notification>", "<agent-message")

# Claude Code wraps each block pasted into the terminal in <pasted_content id="..."> ...
# </pasted_content id="..."> (a random id per paste, repeated on the closing tag) before
# the prompt reaches the hook. Markup, not the user's words: the phone shows the pasted
# text itself, with whatever was typed around it.
_MARKER = r"</?pasted_content(?:[ \t]+id=\"[^\"]*\")?[ \t]*>"
# A marker alone on its line goes with the line; one inside a line goes alone.
_PASTE_MARKER_LINE = re.compile(r"^[ \t]*" + _MARKER + r"[ \t]*\n?", re.IGNORECASE | re.MULTILINE)
_PASTE_MARKER = re.compile(_MARKER, re.IGNORECASE)


def strip_paste_markers(text: str) -> str:
    """The prompt without Claude Code's <pasted_content> wrappers, every pair; the pasted
    text and whatever was typed around it stay as they were."""
    if "pasted_content" not in text:
        return text
    return _PASTE_MARKER.sub("", _PASTE_MARKER_LINE.sub("", text)).strip()


def user_prompt_from(payload: dict, agent: str) -> str:
    """The prompt text worth showing, or "" for slash commands and synthetic turns."""
    text = (payload.get("user_prompt") or payload.get("prompt") or "").strip()
    if agent == "antigravity":
        # It has no prompt hook: PreInvocation fires before each call to the model, and
        # the first one of a turn (invocationNum 0) is the prompt, in lastUserInput.
        from aaw_core.hooks.on_stop_antigravity import is_subagent
        first = payload.get("invocationNum") == 0 and not is_subagent(payload)
        text = str(payload.get("lastUserInput") or "").strip() if first else ""
    if agent == "grok":  # Grok wraps prompts in <user_query> tags
        text = re.sub(r"</?user_query>", "", text, flags=re.IGNORECASE).strip()
    if not text or text.startswith("/") or text.startswith(SYNTHETIC_PROMPT_PREFIXES):
        return ""
    return strip_paste_markers(text)


def main() -> int:
    settings, project, agent = preamble()
    payload = read_payload()
    text = user_prompt_from(payload, agent)
    # Codex names the active model in this hook's input: stamping it as the turn starts
    # shows the model on a running session, and a /model switch at the next prompt rather
    # than after a long turn. Only the input counts here: the transcript's turn record may
    # not be written yet, so reading it now could show the previous model.
    # Grok names none in the input; its session summary holds the current one.
    model = model_from_hook(payload) if agent in ("claude", "codex") else ""
    if agent == "grok" or (agent == "antigravity" and payload.get("invocationNum") == 0):
        model = active_model(payload, agent)
    if text or model:
        transport = open_transport(settings, project)
        if transport is not None:
            try:
                if model:
                    transport.update_project(model=model)
                if text:
                    transport.write_event("message", {"role": "user", "content": text, "agent": agent}, via="hook")
                    # The turn starts here. Until 0.1.45 the session read "idle" until the
                    # agent's first tool, seconds later, or to the end of a turn with none.
                    transport.set_project_status("running")
                    mark_prompt(settings, project)
            finally:
                transport.stop()
    # Codex and scoot learn at their first prompt that other sessions can be reached
    # (`aaw peers on`): the hook's answer adds it to the model's context.
    from aaw_core.hooks.on_session_start import told_block
    block = told_block(settings, project, agent, str(payload.get("session_id") or payload.get("conversation_id") or ""))
    if block:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": block}}))
    elif agent == "antigravity":
        print("{}")  # it counts an empty answer as a failed hook
    return 0


if __name__ == "__main__":
    sys.exit(main())
