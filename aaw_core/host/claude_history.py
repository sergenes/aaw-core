"""Claude Code's prompt history, read to confirm that Claude took a prompt.

Claude Code appends every prompt it accepts to ``history.jsonl`` in its config folder the
moment it is submitted, queued behind a running turn or not, slash commands included:
``{"display": <text>, "pastedContents": {...}, "timestamp": <epoch ms>, "project": <cwd>}``.
Claude writes it itself, so a hook that times out on a sleeping or busy computer does
not hide it.

Why it is read (2026-12-14): a prompt the daemon typed into an idle Claude, which then
showed an empty input, never reached Claude: not in its transcript, not in this file.
An empty input after Enter does not prove that Claude took the prompt; this file does.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

TAIL_BYTES = 256 * 1024  # the newest entries; a prompt being confirmed is among the last few
PROBE_CHARS = 40
CLOCK_SLACK_MS = 2000


def history_path() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base) if base else Path.home() / ".claude") / "history.jsonl"


def _squash(text: str) -> str:
    return " ".join(text.split())


def probe_of(text: str) -> str:
    """The start of a prompt as Claude's history would show it, whitespace collapsed."""
    return _squash(text)[:PROBE_CHARS]


def _entries_since(path: Path, since_ms: int) -> list[dict]:
    with path.open("rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - TAIL_BYTES))
        tail = f.read().decode("utf-8", errors="replace")
    out = []
    for line in tail.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue  # the first line of the tail is usually cut
        if isinstance(entry, dict) and int(entry.get("timestamp") or 0) >= since_ms - CLOCK_SLACK_MS:
            out.append(entry)
    return out


def _matches(entry: dict, probe: str) -> bool:
    if probe in _squash(str(entry.get("display") or "")):
        return True
    pasted = entry.get("pastedContents") or {}
    if not isinstance(pasted, dict):
        return False
    for item in pasted.values():
        if isinstance(item, dict) and probe in _squash(str(item.get("content") or "")):
            return True
    # A long paste shows as "[Pasted text #1 +40 lines]" and may keep only a hash of its
    # text: an entry like that in this short window is taken as this prompt.
    return str(entry.get("display") or "").startswith("[Pasted text") and any(
        isinstance(item, dict) and not item.get("content") for item in pasted.values())


def prompt_recorded(text: str, since_ms: int, path: Path | None = None) -> bool | None:
    """True when Claude recorded a prompt starting like ``text`` at or after ``since_ms``,
    False when it did not, None when there is no history to read (no file, unreadable,
    or a text too short to recognise)."""
    path = path or history_path()
    probe = probe_of(text)
    if len(probe) < 2:
        return None
    try:
        entries = _entries_since(path, since_ms)
    except OSError:
        return None
    return any(_matches(e, probe) for e in entries)
