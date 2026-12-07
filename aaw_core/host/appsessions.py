"""The record of an app session: a session whose agent runs with no terminal.

A terminal session exists while its tmux session does. An app session has no tmux
session, so its existence is this small file, `run/app.<id>.json`:

    {"agent": "claude", "path": "/home/sam/site", "conversation": "<the agent's session id>",
     "stopped": false}

It is written when the session starts. A stop, or the agent ending, marks it stopped and
keeps it: the session is then known as an app session, and a later start continues the
same conversation. Deleting the session removes the file.

The daemon that drives the agent (`aaw_core.appdaemon`) may be restarted while the
session lives: the new daemon starts the agent again inside the same conversation.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from aaw_core.config import Settings

PREFIX = "app."
SUFFIX = ".json"
# The agents an app session can run. Claude Code first; the others follow as each
# one's machine interface is proven.
AGENTS = ("claude",)


def record_file(settings: Settings, project: str) -> Path:
    return settings.run_dir / f"{PREFIX}{project}{SUFFIX}"


def read(settings: Settings, project: str) -> dict | None:
    """The session's record, or None when there is no app session by this id."""
    try:
        data = json.loads(record_file(settings, project).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def exists(settings: Settings, project: str) -> bool:
    """True while the app session lives (started, and neither stopped nor ended)."""
    data = read(settings, project)
    return data is not None and not data.get("stopped")


def mark_stopped(settings: Settings, project: str) -> bool:
    """End the session and keep its record. False when it was not a live app session."""
    if not exists(settings, project):
        return False
    write(settings, project, stopped=True)
    return True


def write(settings: Settings, project: str, **fields) -> dict:
    """Create the record or merge fields into it. Atomic: a reader never sees half a file."""
    settings.run_dir.mkdir(parents=True, exist_ok=True)
    data = {**(read(settings, project) or {}), **fields}
    path = record_file(settings, project)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)
    return data


def remove(settings: Settings, project: str) -> bool:
    try:
        record_file(settings, project).unlink()
        return True
    except OSError:
        return False


def all_records(settings: Settings) -> dict[str, dict]:
    """Every live app session on this computer, by id."""
    out: dict[str, dict] = {}
    try:
        names = sorted(p.name for p in settings.run_dir.iterdir())
    except OSError:
        return out
    for name in names:
        if name.startswith(PREFIX) and name.endswith(SUFFIX):
            project = name[len(PREFIX):-len(SUFFIX)]
            data = read(settings, project)
            if data is not None and not data.get("stopped"):
                out[project] = data
    return out
