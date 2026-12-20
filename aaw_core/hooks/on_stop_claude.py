"""Stop handler for Claude Code, Codex, and scoot. Called by the on_stop dispatcher.

The response comes from the agent's transcript when there is one (Claude Code),
from the stop payload (Codex, scoot), or as a last resort from the tmux pane.
Rate-limit and API-error banners are recognized so the phone gets an actionable
message instead of a raw error string.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from aaw_core.config import Settings
from aaw_core.hooks.common import hook_log, tmux_session
from aaw_core.tail import lines_from_end

LIMIT_KEYWORDS = ("out of extra usage", "usage limit", "rate limit", "out of usage")
API_ERROR_KEYWORDS = ("api error:", "sso session", "aws sso login", "invalid credentials")
# Braille is the pre-2.x spinner; Claude Code 2.x status lines start with the ·✢✳✶✻✽
# cycle (including the "✻ ... · done" line), all filtered from scraped responses here.
_SPINNERS = set("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣾⣽⣻⢿⡿⣟⣯⣷·✢✳✶✻✽")


# ── tmux pane ───────────────────────────────────────────────────────────────


def pane_lines(session: str, scrollback: int = 500) -> list[str]:
    """The tmux pane, ANSI-stripped, as lines."""
    try:
        result = subprocess.run(["tmux", "capture-pane", "-t", f"={session}:", "-p", "-S", f"-{scrollback}"],
                                capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    clean = re.sub(r"\x1B\[[0-9;]*[mGKHFABCDJK]", "", result.stdout)
    clean = re.sub(r"\x1B\(B", "", clean)
    return [ln.rstrip() for ln in clean.split("\n")]


def pane_raw(session: str) -> str:
    """The visible pane (no scrollback), for sentinel detection."""
    try:
        r = subprocess.run(["tmux", "capture-pane", "-t", f"={session}:", "-p"],
                           capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout if r.returncode == 0 else ""


# ── transcript ──────────────────────────────────────────────────────────────


MODEL_AGENTS = ("claude", "codex", "gemini", "grok", "cursor", "copilot", "antigravity")  # scoot publishes its own at start
MODEL_BLOCK_BYTES = 256 * 1024  # the backward scan's step
MODEL_SCAN_BYTES = 64 * 1024 * 1024  # how far back a transcript is searched for its model


def _latest_real_entry(path_str: str):
    """The transcript's most recent entry with a role, skipping metadata-only lines. Read
    from the end of the file (aaw_core.tail): the entry is among the last few lines."""
    path = Path(path_str)
    if not path_str or not path.exists():
        return None
    try:
        for raw in lines_from_end(path):
            try:
                entry = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            msg = entry.get("message", entry)
            if isinstance(msg, dict) and msg.get("role") in ("assistant", "user"):
                return entry
    except OSError:
        return None
    return None


def _usable_model(value) -> str:
    """A model id worth showing: a non-empty string that is not a placeholder."""
    if isinstance(value, str):
        value = value.strip()
        if value and not value.startswith("<") and value != "auto":  # "<synthetic>" is no model
            return value
    return ""


def model_from_hook(payload: dict) -> str:
    """The model the hook input names. Codex puts the active model slug in every hook's
    input (UserPromptSubmit, Stop, SessionStart, since 2026-03); Claude Code names it on
    SessionStart. Truer than the transcript, and there when the transcript is not yet."""
    return _usable_model(payload.get("model"))


def _model_in_entry(entry: dict, agent: str) -> str:
    if agent == "codex":
        payload = entry.get("payload") or {}
        if not isinstance(payload, dict):
            return ""
        settings = payload.get("thread_settings")
        return _usable_model(payload.get("model") or (settings.get("model") if isinstance(settings, dict) else None))
    if agent == "gemini":  # each answer names the model that wrote it, also when the CLI is on Auto
        return _usable_model(entry.get("model")) if entry.get("type") == "gemini" else ""
    msg = entry.get("message") or {}
    return _usable_model(msg.get("model")) if isinstance(msg, dict) and msg.get("role") == "assistant" else ""


def model_from_transcript(path_str: str, agent: str = "claude") -> str:
    """The newest model the agent's own transcript records, or "" when it names none.
    Claude's assistant entries carry message.model, and Gemini's answers ("type": "gemini")
    a model of their own; a Codex rollout records the model once
    per turn (turn_context, and thread_settings_applied at start), so one long Codex turn
    leaves it megabytes from the end. The file is read backwards in fixed blocks, a line
    that spans two blocks kept whole, and the scan stops at the newest record: never the
    whole file at once, at most MODEL_SCAN_BYTES of it."""
    path = Path(path_str)
    if not path_str or not path.is_file():
        return ""
    needle = b'"model"'
    try:
        for raw in lines_from_end(path, MODEL_SCAN_BYTES, MODEL_BLOCK_BYTES):
            if needle not in raw:
                continue
            try:
                entry = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                continue  # a line still being written
            if isinstance(entry, dict):
                model = _model_in_entry(entry, agent)
                if model:
                    return model
    except OSError:
        return ""
    return ""


def active_model(payload: dict, agent: str) -> str:
    """The model to show for this session: the hook input's, else the newest one the
    agent's own record of the session names, else "" (unknown: never a guess from the
    agent's config defaults). Claude, Codex and Gemini record it in the transcript, Grok
    in the session's summary, Cursor in the session's store, Copilot in the session's record;
    Antigravity names it in every hook input."""
    if agent == "grok":
        from aaw_core.hooks import on_stop_grok
        return on_stop_grok.session_model(payload)
    if agent == "cursor":
        from aaw_core.hooks import on_stop_cursor
        return on_stop_cursor.model_for(payload)
    if agent == "copilot":
        from aaw_core.hooks import on_stop_copilot
        return on_stop_copilot.session_model(payload)
    if agent == "antigravity":
        from aaw_core.hooks import on_stop_antigravity
        return on_stop_antigravity.session_model(payload)
    return model_from_hook(payload) or model_from_transcript(str(payload.get("transcript_path") or ""), agent)


def response_from_transcript(path_str: str) -> str:
    """The assistant's text from the single most recent real transcript entry.

    Never falls back to older history: if the file ends mid-round (a tool result just
    landed, or the latest assistant entry is tool_use-only) the turn is not finished,
    so this returns "" rather than a stale earlier sentence.
    """
    return entry_text(_latest_real_entry(path_str))


def entry_text(entry: dict | None) -> str:
    """The answer in a transcript entry: its last text block, "" for a user entry, an
    entry with tool calls only, or none."""
    if entry is None:
        return ""
    msg = entry.get("message", entry)
    if msg.get("role") == "user":
        return ""
    content = msg.get("content", "")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        texts = [b.get("text", "").strip() for b in content if isinstance(b, dict) and b.get("type") == "text"]
        texts = [t for t in texts if t]
        return texts[-1] if texts else ""
    return ""


def api_error_kind_from_text(text: str) -> str:
    """The error family a Claude message belongs to: "auth", "limit", "prompt_too_long",
    or "" when it matches none (the caller then shows the text as it is)."""
    low = text.lower()
    # "Login expired · Please run /login" (2026-10-26) and "Please run /login · API Error:
    # 401 Invalid bearer token" (Claude Code 2.1.312) are the same story: sign in again.
    if any(k in low for k in ("login expired", "not logged in", "please run /login", "invalid api key",
                              "invalid bearer token", "oauth token has expired")):
        return "auth"
    if "usage limit" in low or "usage credits" in low or "session limit" in low:
        return "limit"
    if "prompt is too long" in low:
        return "prompt_too_long"
    return ""


def api_error_kind_from_transcript(path_str: str) -> tuple[str, str]:
    """(kind, text) if the latest transcript entry is one of Claude Code's own structured
    API-error messages (``isApiErrorMessage``), else ("", ""). kind is "auth", "limit",
    "prompt_too_long", or "connection"."""
    entry = _latest_real_entry(path_str)
    if entry is None:
        return "", ""
    msg = entry.get("message", entry)
    if msg.get("role") == "user" or not entry.get("isApiErrorMessage"):
        return "", ""
    content = msg.get("content", "")
    if isinstance(content, list):
        text = " ".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text").strip()
    else:
        text = str(content).strip()
    if not text:
        return "", ""
    # A structured API-error entry that matches no family is a connection problem.
    return api_error_kind_from_text(text) or "connection", text


def friendly_api_error_message(kind: str, text: str) -> str:
    """Plain language on what happened and what to do, with the original text kept verbatim."""
    if kind == "auth":
        return ("Claude Code needs you to sign back in: run /login in the terminal on your computer, "
                f"then resend your message.\n\n({text})")
    if kind == "prompt_too_long":
        return ("Claude's prompt got too long for this turn: try shortening your message or starting "
                f"a fresh session.\n\n({text})")
    if kind == "limit":
        return text  # already clear, and may carry a reset time the reminder feature parses
    return ("Claude lost its connection to the API and the turn stopped. This is usually a network problem "
            "on the computer, not a sign-in issue. Resend your prompt; if it keeps failing, use Restart in "
            f"the session menu, which reconnects and keeps the conversation.\n\n({text})")


# StopFailure's "error" field (Claude Code 2.1.312) to our families: the text decides
# the rest, and anything else is a connection problem.
STOP_FAILURE_KINDS = {"authentication_failed": "auth", "rate_limit": "limit", "billing_error": "limit"}


def api_error_kind_from_stop_failure(error: str, text: str) -> str:
    return STOP_FAILURE_KINDS.get(error) or api_error_kind_from_text(text) or "connection"


def auth_alert_file(settings: Settings, project: str) -> Path:
    """Present while a session's expired login has been pushed to the phone: every prompt
    until the user signs in again fails the same way, and one push says it all. The next
    turn that ends normally removes it."""
    return settings.run_dir / f"auth_alert.{project}"


# ── pane fallbacks ──────────────────────────────────────────────────────────


def looks_like_stray_line_dump(lines: list[str]) -> bool:
    """True if every line looks like `cat -n` file content (an indented line number, then
    text) rather than prose: the pane fallback can catch a transient Read-tool preview.
    A genuine numbered list starts at 1, so a block whose first number is not 1 is noise."""
    if not lines:
        return False
    nums = []
    for ln in lines:
        m = re.match(r"^\s{2,}(\d{1,5})(?:\s+\S.*)?$", ln)
        if not m:
            return False
        nums.append(int(m.group(1)))
    return nums[0] != 1


def response_from_tmux(session: str) -> str:
    """The last response from the pane, scanning bottom-up to the user's last prompt or the
    last tool call (the final prose always follows the last tool call)."""
    lines = pane_lines(session)
    if not lines:
        return ""
    response: list[str] = []
    for line in reversed(lines):
        s = line.strip()
        if re.match(r"^❯\s+[^/]", s) or s.startswith("⏺"):
            break
        if (not s or s == "❯"
                or all(c in "─│╭╮╰╯├┤┬┴┼▶◀● " for c in s)
                or s.startswith(("✓", "⎿", "↳", "esc ", "ctrl ", "?"))
                or s[0] in _SPINNERS
                or "running stop hook" in s.lower() or "running hook" in s.lower()
                or re.search(r"shift\+tab|accept edits|tab to cycle", s, re.IGNORECASE)
                or re.match(r"^(Read|Added|Updated|Wrote|Ran|Created|Deleted|Found|Listed|Searched|Replaced)\s+\d+\s+\w", s)):
            continue
        response.insert(0, line)
    if not response or looks_like_stray_line_dump(response):
        return ""
    return re.sub(r"^[⏺\s]+", "", "\n".join(response), flags=re.MULTILINE).strip()


def scan_pane_for_keywords(session: str, keywords: tuple[str, ...]) -> str:
    """The first of the last 50 pane lines containing a keyword, plus up to 4 lines after it."""
    lines = pane_lines(session, scrollback=50)
    for i, line in enumerate(lines):
        text = re.sub(r"^[⎿⏺\s]+", "", line.strip()).strip()  # the pane's glyphs never reach the phone
        if any(kw in text.lower() for kw in keywords):
            out = [text]
            for j in range(i + 1, min(i + 5, len(lines))):
                nxt = re.sub(r"^[⎿⏺\s]+", "", lines[j].strip()).strip()
                if nxt and not re.match(r"^❯", nxt):
                    out.append(nxt)
                else:
                    break
            return "\n".join(out)
    return ""


def limit_response_from_tmux(session: str) -> str:
    return scan_pane_for_keywords(session, LIMIT_KEYWORDS)


def api_error_from_tmux(session: str) -> str:
    return scan_pane_for_keywords(session, API_ERROR_KEYWORDS)


def parse_reset_info(text: str) -> tuple[int, str]:
    """Parse "resets 2pm (America/New_York)" from a rate-limit message into
    (unix timestamp, label), or (0, "")."""
    m = re.search(r"resets\s+(?:at\s+)?(\d{1,2}(?::\d{2})?\s*[ap]m)(?:\s*\(([^)]+)\))?", text, re.IGNORECASE)
    if not m:
        return 0, ""
    time_str = m.group(1).strip()
    try:
        tz = ZoneInfo((m.group(2) or "UTC").strip())
    except Exception:  # noqa: BLE001 - ZoneInfo raises several types for an unknown zone
        tz = ZoneInfo("UTC")
    now = datetime.now(tz)
    normalized = time_str.upper().replace(" ", "")
    parsed = None
    for fmt in ("%I%p", "%I:%M%p"):
        try:
            parsed = datetime.strptime(normalized, fmt).replace(tzinfo=tz)  # only hour/minute are used
            break
        except ValueError:
            continue
    if parsed is None:
        return 0, ""
    reset = now.replace(hour=parsed.hour, minute=parsed.minute, second=0, microsecond=0)
    if reset <= now:
        reset += timedelta(days=1)
    return int(reset.timestamp()), f"{time_str} {reset.strftime('%Z')}"


# ── entry point ─────────────────────────────────────────────────────────────


def run(payload: dict, settings: Settings, project: str, agent: str) -> tuple[str, str, bool, str]:
    """Returns (response_text, user_prompt, is_final_stop, api_error_text)."""
    session = tmux_session(project)
    transcript_path = payload.get("transcript_path", "")

    if agent in ("codex", "scoot"):
        # Both hand us last_assistant_message directly. scoot's transcript_path is its own
        # session JSON, not a Claude transcript, so never parse it as one.
        response = payload.get("last_assistant_message") or "" or response_from_tmux(session)
        is_final = not payload.get("last_assistant_message")  # only a true exit is final
        return response, "", is_final, ""

    limit_text = limit_response_from_tmux(session)
    api_error = api_error_from_tmux(session) if not limit_text else ""
    # Claude Code hands the Stop hook the turn's answer (``last_assistant_message``, seen
    # in 2.1.347): with it the transcript is not waited for. An older Claude names only
    # the transcript.
    response = str(payload.get("last_assistant_message") or "").strip()
    if not response and transcript_path:
        # The transcript's final text can lag the Stop event on tool-heavy turns:
        # three checkpoints (now, +3s, +5s) instead of tight polling.
        start = time.monotonic()
        response = response_from_transcript(transcript_path)
        for checkpoint in (3.0, 5.0):
            if response:
                break
            remaining = checkpoint - (time.monotonic() - start)
            if remaining > 0:
                time.sleep(remaining)
            response = response_from_transcript(transcript_path)
        if not response:
            hook_log(settings, "on_stop", f"transcript empty after retries; falling back to tmux ({transcript_path})")

    if response:
        # A real transcript reply wins over any banner sitting in the pane's scrollback,
        # and so does its verdict: an "API Error" line left on screen by an earlier failed
        # turn is history (seen 2026-10-26: a turn that answered after its retries came
        # through as "⏺ API Error: Unable to connect to API (EPROTO)" instead of "Response
        # ready"). The reply can itself be a structured API-error message: swap in an
        # actionable one.
        api_error = ""
        kind, text = api_error_kind_from_transcript(transcript_path)
        if kind:
            response = friendly_api_error_message(kind, text)
            api_error = response
    elif limit_text:
        response = limit_text
    elif api_error:
        response = api_error
    else:
        response = response_from_tmux(session)
        hook_log(settings, "on_stop", f"tmux fallback used, first 200 chars: {response[:200]!r}")

    is_final = "--- session ended ---" in pane_raw(session)  # sentinel echoed by the start script
    return response, "", is_final, api_error
