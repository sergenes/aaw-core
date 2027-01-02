"""The size of a session's conversation file, for the apps.

An agent that comes back into the same conversation after every restart keeps one file for
weeks: `/compact` shortens what the agent reads, not the file (a Claude session reached
900 MB in three weeks), and the agent gets slower to start and heavier in memory with it.
The engine reads only the file's tail, so nothing here depends on the size. The user is
told, and decides.

One piece of code serves every agent: each one's end-of-turn hook names its conversation
file, and only the size is read. What differs per agent (where a file can be cut, how the
agent is started on a given conversation) is not needed to measure it.
"""

from __future__ import annotations

import json
from pathlib import Path

from aaw_core.config import Settings

MB = 1024 * 1024


def path_in(payload: dict) -> Path | None:
    """The conversation file a hook's input names, when it is a file that exists."""
    named = str(payload.get("transcript_path") or payload.get("transcriptPath") or "")
    if not named:
        return None
    path = Path(named).expanduser()
    try:
        return path if path.is_file() else None
    except OSError:
        return None


def size_mb(path: Path) -> int | None:
    """Whole megabytes, rounded down: a young conversation is 0."""
    try:
        return path.stat().st_size // MB
    except OSError:
        return None


def state_file(settings: Settings, project: str) -> Path:
    """The size last told to the apps, so a turn that did not move it sends nothing."""
    return settings.run_dir / f"transcript.{project}.json"


def last_published(settings: Settings, project: str) -> int | None:
    try:
        value = json.loads(state_file(settings, project).read_text(encoding="utf-8")).get("mb")
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def publish(settings: Settings, transport, project: str, payload: dict) -> int | None:
    """Tell the apps the size of the conversation file when it moved by a megabyte or the
    conversation is a new one. Returns what was sent, None when nothing was. A file that
    cannot be read is no news: the hook that calls this has an answer to deliver."""
    path = path_in(payload)
    mb = size_mb(path) if path is not None else None
    if mb is None or mb == last_published(settings, project):
        return None
    transport.update_project(transcript_mb=mb)
    try:
        target = state_file(settings, project)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"mb": mb}), encoding="utf-8")
    except OSError:
        pass  # sent once more next turn, which costs one small frame
    return mb
