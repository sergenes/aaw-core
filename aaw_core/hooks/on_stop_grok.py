"""Stop handler for Grok Composer. Called by the on_stop dispatcher, never directly.

Grok fires several Stop events per turn (one per tool step plus one at turn end)
and a separate session_end event. The handler deduplicates by hashing the
captured response and skipping the same content within 60 seconds.

Sources, best first:
1. The hook input's `last_assistant_message` (`lastAssistantMessage`), the turn's final
   answer, which Grok sends with every stop (clipped at 32,768 characters).
2. The transcript the hook input names (`transcript_path`). Grok Build, the program
   that replaced the Grok CLI and the Cursor CLI in December 2026, writes it as
   ~/.grok/agent-host/projects/{folder}/agent-transcripts/{session id}/{session id}.jsonl,
   in Cursor's format.
3. ~/.grok/sessions/{cwd}/{session_id}/chat_history.jsonl, which the Grok CLI writes
   before firing the hook (Grok Build does not).
4. The tmux pane (Grok is an alternate-screen TUI: capture-pane only sees the viewport).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import time
import urllib.parse
from pathlib import Path

from aaw_core.config import Settings
from aaw_core.hooks.common import hook_log, tmux_session
from aaw_core.tail import lines_from_end

# Block Elements U+2580..U+259F: Grok's streaming cursor characters.
# Deliberately excludes the step indicator (U+25C6).
_GROK_BLOCK = re.compile(r"[▀-▟]")
_SPINNER_CHARS = set("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣾⣽⣻⢿⡿⣟⣯⣷")
_BOX_CHARS = "─│╭╮╰╯├┤┬┴┼▶◀● "
# Grok Build's header line, "/p/t/c/-/1/s/agenttest/t-grok": the folder it runs in, with
# every parent but the last cut to one character. Seen 2026-12-06 as the "answer" in the
# feed, when no history file was found and the pane was read.
_GROK_BUILD_HEADER = re.compile(r"^(?:/[^/\s]){2,}(?:/[^/\s]+){0,2}/?$")
# How Grok marks a free-text field it clipped: "… [+1234 chars]".
_CLIPPED = re.compile(r"…\s*\[\+\d+ chars\]\s*$")


def grok_clean(s: str) -> str:
    return _GROK_BLOCK.sub("", s).strip()


def is_grok_diamond(stripped: str, cleaned: str) -> bool:
    """True for a step/hook marker line. Grok prefixes the marker with a streaming
    cursor character whose code point varies, so allow any non-word prefix."""
    return stripped.startswith("◆") or cleaned.startswith("◆") or bool(re.match(r"^[^\w]*◆", stripped))


def is_chrome(c: str) -> bool:
    """True if the cleaned line is pure UI chrome."""
    if not c:
        return True
    if all(ch in _BOX_CHARS + "\t" for ch in c):
        return True
    if c.startswith(("\u2014", "\u2013", "✓", "⎿", "↳")):  # em dash / en dash: Grok's own separator lines
        return True
    if c.startswith("~/") or bool(re.match(r"^\d+K\s*/\s*\d+K", c)):  # header bar: path, context usage
        return True
    if _GROK_BUILD_HEADER.match(c):  # Grok Build's header: the folder, each parent cut to a letter
        return True
    lc = c.lower()
    return (
        "always-approve" in lc or "grok build" in lc or "grok composer" in lc or "turn completed" in lc
        or bool(re.search(r"\bshift\+tab\b", lc)) or bool(re.search(r"\bctrl\+[a-z\d]\b", lc))
        or bool(re.search(r"\bspace:prompt\b", lc))
    )


def response_from_grok_pane(lines: list[str]) -> str:
    """Extract the response from ANSI-stripped pane lines.

    Primary path: the last "◆ user_prompt_submit" marker is visible; collect everything
    below it up to the spinner or the input box, skipping other markers and chrome.
    Fallback (the marker scrolled off): scan forward, resetting the collected text at
    confirmed turn boundaries (a new user_prompt_submit, or the input box), and treating
    a "◆ stop" as only a *pending* boundary that content afterwards cancels (an
    intermediate step stop within the same turn).
    """

    def is_box_chrome(stripped: str, c: str) -> bool:
        return any(ch in "╭╰" for ch in stripped) and all(ch in _BOX_CHARS for ch in c)

    ups_idx = None
    for i, line in enumerate(lines):
        stripped = line.strip()
        if is_grok_diamond(stripped, grok_clean(stripped)) and "user_prompt_submit" in stripped:
            ups_idx = i

    collected: list[str] = []
    if ups_idx is not None:
        for line in lines[ups_idx + 1:]:
            stripped = line.strip()
            c = grok_clean(stripped)
            if stripped and stripped[0] in _SPINNER_CHARS:
                break
            if is_box_chrome(stripped, c):
                break
            if is_grok_diamond(stripped, c):
                if "user_prompt_submit" in stripped.lower():
                    break  # a new turn started
                continue  # ◆ stop / session_end / Thought / tool_use: not a boundary
            if is_chrome(c):
                continue
            collected.append(line)
    else:
        pending_reset = False
        for line in lines:
            stripped = line.strip()
            c = grok_clean(stripped)
            if stripped and stripped[0] in _SPINNER_CHARS:
                break
            if is_box_chrome(stripped, c):
                collected, pending_reset = [], False
                continue
            if is_grok_diamond(stripped, c):
                sl = stripped.lower()
                if "user_prompt_submit" in sl:
                    collected, pending_reset = [], False
                elif "stop" in sl or "session_end" in sl:
                    pending_reset = True
                continue
            if is_chrome(c):
                continue
            if pending_reset:
                pending_reset = False  # content after a stop: it was an intermediate step
            collected.append(line)

    if not collected:
        return ""
    text = _GROK_BLOCK.sub("", "\n".join(collected))
    text = re.sub(r"\s+\d{1,2}:\d{2}\s*[AP]M\s*$", "", text, flags=re.IGNORECASE | re.MULTILINE)  # inline timestamps
    return "\n".join(ln for ln in text.split("\n") if ln.strip()).strip()


def session_dir(payload: dict) -> Path | None:
    """Where Grok keeps this session's files (~/.grok/sessions/{cwd}/{session id}), None
    when the hook names no session or folder."""
    session_id = os.environ.get("GROK_SESSION_ID") or payload.get("sessionId", "")
    workspace = os.environ.get("GROK_WORKSPACE_ROOT") or payload.get("workspaceRoot", "") or payload.get("cwd", "")
    if not session_id or not workspace:
        return None
    return Path.home() / ".grok" / "sessions" / urllib.parse.quote(workspace.rstrip("/"), safe="") / session_id


def session_model(payload: dict) -> str:
    """The model this Grok session answers with: `current_model_id` in the session's own
    summary.json (the Grok CLI), else Grok Build's agent-host store. Both follow a /model
    switch. Grok's hook input names no model. "" when neither names one yet."""
    folder = session_dir(payload)
    model = None
    if folder is not None:
        try:
            model = json.loads((folder / "summary.json").read_text(encoding="utf-8")).get("current_model_id")
        except (OSError, ValueError, AttributeError):
            model = None
    if isinstance(model, str) and model.strip():
        return model.strip()
    # Grok Build keeps no summary.json. Its store is keyed by the id its transcript is named
    # after; the hook's own session id is tried first and is the same id where checked.
    transcript = str(payload.get("transcript_path") or "")
    for sid in dict.fromkeys((session_id_of(payload), Path(transcript).stem if transcript else "")):
        model = agent_host_model(sid)
        if model:
            return model
    return ""


def session_id_of(payload: dict) -> str:
    """The session the hook fired in: the environment, the hook input, or the name of the
    transcript (Grok Build names it after the session)."""
    sid = os.environ.get("GROK_SESSION_ID") or payload.get("sessionId") or payload.get("session_id") or ""
    if not sid:
        transcript = str(payload.get("transcript_path") or "")
        sid = Path(transcript).stem if transcript else ""
    return str(sid)


def _protobuf_first_string(blob: bytes) -> str:
    """Field 1 of a protobuf message when it is a string ("\\n" <length> <bytes>), else ""."""
    if len(blob) < 2 or blob[0] != 0x0A:
        return ""
    length, shift, i = 0, 0, 1
    while i < len(blob):
        byte = blob[i]
        length |= (byte & 0x7F) << shift
        i += 1
        if not byte & 0x80:
            break
        shift += 7
    raw = blob[i:i + length]
    if len(raw) != length:
        return ""
    try:
        return raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return ""


def agent_host_model(session_id: str) -> str:
    """The model a Grok Build session runs on: ~/.grok/agent-host/data.sqlite, table
    cursorDiskKV, key agentHostDaemon:requestedModel:{session id}, a protobuf message
    whose first field is the model id ("grok-4.7"). It follows a /model switch. ""
    when the store or the key is missing."""
    if not session_id:
        return ""
    store = Path.home() / ".grok" / "agent-host" / "data.sqlite"
    if not store.exists():
        return ""
    try:
        conn = sqlite3.connect(f"file:{store}?mode=ro", uri=True, timeout=1)
        try:
            row = conn.execute("SELECT value FROM cursorDiskKV WHERE key = ?",
                               (f"agentHostDaemon:requestedModel:{session_id}",)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return ""
    if not row or row[0] is None:
        return ""
    value = row[0] if isinstance(row[0], bytes) else str(row[0]).encode("utf-8", errors="replace")
    return _protobuf_first_string(value)


def response_from_payload(payload: dict) -> str:
    """The turn's final answer as the hook input carries it, "" when there is none or Grok
    clipped it (the transcript then has it whole)."""
    text = payload.get("last_assistant_message") or payload.get("lastAssistantMessage") or ""
    text = text.strip() if isinstance(text, str) else ""
    return "" if _CLIPPED.search(text) else text


def own_transcript(payload: dict) -> str:
    """The transcript the hook input names, if it is one of Grok Build's (or the Cursor
    CLI's) and belongs to this hook's session: a path elsewhere could put another
    project's answer into this feed (review, 2026-12-06). "" otherwise."""
    raw = payload.get("transcript_path")
    if not isinstance(raw, str) or not raw.endswith(".jsonl"):
        return ""
    try:
        path = Path(raw).resolve(strict=True)
    except (OSError, RuntimeError):
        return ""
    home = Path.home()
    roots = [(home / ".grok" / "agent-host" / "projects").resolve(), (home / ".cursor" / "projects").resolve()]
    if not any(path.is_relative_to(root) for root in roots) or path.parent.parent.name != "agent-transcripts":
        return ""
    # The hook input's own id (GROK_SESSION_ID can be in another format, see session_model).
    sid = str(payload.get("session_id") or payload.get("sessionId") or "")
    if sid and path.stem != sid and path.parent.name != sid:
        return ""
    return str(path)


def response_from_transcript(payload: dict) -> str:
    """The last answer in the transcript the hook input names (Grok Build's, in Cursor's
    format)."""
    from aaw_core.hooks.on_stop_cursor import response_from_transcript as from_transcript
    path = own_transcript(payload)
    return from_transcript(path).strip() if path else ""


def response_from_chat_history(payload: dict, settings: Settings) -> str:
    """The completed assistant response from Grok's own chat_history.jsonl."""
    folder = session_dir(payload)
    if folder is None:
        return ""
    chat_path = folder / "chat_history.jsonl"
    if not chat_path.exists():
        hook_log(settings, "on_stop", f"grok chat_history not found: {chat_path}")
        return ""
    try:
        for raw in lines_from_end(chat_path):  # newest first: the first answer met is the last one
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            msg = json.loads(line)
            if msg.get("type") != "assistant":
                continue
            c = msg.get("content", "")
            if isinstance(c, str):
                text = c.strip()
            elif isinstance(c, list):
                text = "".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text").strip()
            else:
                text = ""
            if text:
                return text
    except (OSError, ValueError) as e:
        hook_log(settings, "on_stop", f"grok chat_history read error: {e}")
        return ""
    return ""


def capture_response(session: str) -> str:
    """Fallback: the response from the tmux pane."""
    try:
        result = subprocess.run(["tmux", "capture-pane", "-t", f"={session}:", "-p", "-S", "-3000"],
                                capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode != 0:
        return ""
    clean = re.sub(r"\x1B\[[0-9;]*[mGKHFABCDJK]", "", result.stdout)
    clean = re.sub(r"\x1B\(B", "", clean)
    return response_from_grok_pane([ln.rstrip() for ln in clean.split("\n")])


def run(payload: dict, settings: Settings, project: str) -> tuple[str, str, bool, str]:
    """Returns (response_text, user_prompt, is_final_stop, api_error_text)."""
    hook_event = os.environ.get("GROK_HOOK_EVENT", "")
    hook_log(settings, "on_stop", f"grok stop: hook_event={hook_event!r} reason={payload.get('reason', '')!r}")
    if hook_event == "session_end":
        return "", "", True, ""

    hook_log(settings, "on_stop", f"grok stop input keys: {sorted(payload)}")
    raw, source = response_from_payload(payload), "hook_input"
    if not raw:
        raw, source = response_from_transcript(payload), "transcript"
    if not raw:
        raw, source = response_from_chat_history(payload, settings), "chat_history"
    if not raw:
        raw, source = capture_response(tmux_session(project)), "pane_capture"
    if not raw:
        return "", "", False, ""

    digest = hashlib.md5(raw.encode()).hexdigest()[:8]
    dedup_file = settings.state_dir / f"grok_last_{project or 'default'}"
    is_dup = False
    try:
        if dedup_file.exists():
            parts = dedup_file.read_text(encoding="utf-8").split("|")
            if len(parts) == 2 and parts[0] == digest and time.time() - float(parts[1]) < 60:
                is_dup = True
        if not is_dup:
            dedup_file.parent.mkdir(parents=True, exist_ok=True)
            dedup_file.write_text(f"{digest}|{time.time()}", encoding="utf-8")
    except (OSError, ValueError):
        pass
    hook_log(settings, "on_stop", f"grok response source={source} hash={digest} is_dup={is_dup} len={len(raw)}")
    return ("" if is_dup else raw), "", False, ""
