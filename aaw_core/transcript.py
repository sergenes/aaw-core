"""The size of a session's conversation file, for the apps.

An agent that comes back into the same conversation after every restart keeps one file for
weeks: `/compact` shortens what the agent reads, not the file (a Claude session reached
900 MB in three weeks), and the agent gets slower to start and heavier in memory with it.
The engine reads only the file's tail, so nothing here depends on the size. The user is
told, and decides.

One piece of code serves every agent: each one's end-of-turn hook names its conversation
file, and only the size is read.

The file can be trimmed when the user asks: the part the agent still reads is written as a
new conversation, the agent is started on it, and the old file goes into an archive. What
is shared is here (the steps, the archive, the words the user reads). What differs per
agent is two answers: where its file can be cut without the agent losing anything (a
function in ``TRIMMERS``), and how it is started on a given conversation
(``tmux.agent_command``). An agent with no entry gets the size and nothing else.

The old file is never edited and never deleted before the agent is seen running on the
new one; when the new one does not open, the session goes back to the old file.
"""

from __future__ import annotations

import gzip
import json
import mmap
import os
import re
import shutil
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from aaw_core.config import Settings

MB = 1024 * 1024
CONVERSATION_ID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")


@dataclass(frozen=True)
class Cut:
    """A conversation file's kept part, written as a new conversation next to the old."""
    conversation: str      # the new conversation's id, what the agent is started on
    path: Path             # its file
    old_conversation: str
    old: Path              # the whole file, untouched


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


def _state(settings: Settings, project: str) -> dict:
    try:
        state = json.loads(state_file(settings, project).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _remember(settings: Settings, project: str, mb: int, path: Path) -> None:
    try:
        target = state_file(settings, project)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"mb": mb, "path": str(path)}), encoding="utf-8")
    except OSError:
        pass  # sent once more next turn, which costs one small frame


def last_published(settings: Settings, project: str) -> int | None:
    value = _state(settings, project).get("mb")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def known_path(settings: Settings, project: str) -> Path | None:
    """The session's conversation file, as its last turn named it."""
    named = _state(settings, project).get("path")
    return Path(named) if isinstance(named, str) and named else None


def publish(settings: Settings, transport, project: str, payload: dict, agent: str = "") -> int | None:
    """Tell the apps the size of the conversation file when it moved by a megabyte or the
    conversation is a new one, and whether this agent's file can be trimmed. Returns the
    size sent, None when nothing was. A file that cannot be read is no news: the hook
    that calls this has an answer to deliver."""
    path = path_in(payload)
    mb = size_mb(path) if path is not None else None
    if mb is None:
        return None
    if mb == last_published(settings, project) and path == known_path(settings, project):
        return None
    if mb != last_published(settings, project):
        transport.update_project(transcript_mb=mb, transcript_trim=can_trim(agent))
    _remember(settings, project, mb, path)
    return mb


# ── a session's start, as its hook saw it ───────────────────────────────────

def started_file(settings: Settings, project: str) -> Path:
    return settings.run_dir / f"transcript.{project}.started"


def started(settings: Settings, project: str, payload: dict) -> None:
    """The agent's session-start hook ran: note the conversation file it named. This is
    how a trim knows the agent opened the new conversation."""
    named = str(payload.get("transcript_path") or payload.get("transcriptPath") or "")
    if not named:
        return
    try:
        target = started_file(settings, project)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(named, encoding="utf-8")
    except OSError:
        pass


def started_on(settings: Settings, project: str, cut: Cut) -> bool:
    try:
        named = started_file(settings, project).read_text(encoding="utf-8")
    except OSError:
        return False
    return bool(named) and Path(named).name == cut.path.name


# ── where a file can be cut, per agent ──────────────────────────────────────

CLAUDE_BOUNDARY = b'"subtype":"compact_boundary"'


def _claude_boundary(mm) -> int | None:
    """Where the last compaction's line starts. Claude reads a resumed conversation from
    that line on (it has no parent), so everything before it is history the agent no
    longer has. Found from the end: the file may be a gigabyte."""
    at = mm.rfind(CLAUDE_BOUNDARY)
    while at != -1:
        start = mm.rfind(b"\n", 0, at) + 1
        end = mm.find(b"\n", at)
        if end != -1:  # a line still being written has no end yet
            try:
                entry = json.loads(mm[start:end])
            except ValueError:
                entry = None
            if (isinstance(entry, dict) and entry.get("type") == "system"
                    and entry.get("subtype") == "compact_boundary" and entry.get("parentUuid") is None):
                return start
        at = mm.rfind(CLAUDE_BOUNDARY, 0, start)
    return None


def claude_cut(path: Path) -> Cut | None:
    """The part of a Claude conversation from its last compaction on, as a new
    conversation. None when there is nothing to cut: no compaction yet, or the file
    already starts at one."""
    old_id = path.stem
    if not CONVERSATION_ID.fullmatch(old_id):
        return None
    new_id = str(uuid.uuid4())
    target = path.with_name(f"{new_id}.jsonl")
    partial = path.with_name(f".{new_id}.partial")
    # Only the field that names the conversation: the same id inside a message (a path to
    # a saved tool result, say) must keep pointing where it points.
    old_field, new_field = f'"sessionId":"{old_id}"'.encode(), f'"sessionId":"{new_id}"'.encode()
    try:
        with open(path, "rb") as f:
            try:
                mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
            except ValueError:  # an empty file
                return None
            try:
                start = _claude_boundary(mm)
                end = mm.rfind(b"\n") + 1  # whole lines only
            finally:
                mm.close()
            if not start or end <= start:
                return None
            f.seek(start)
            left = end - start
            with open(partial, "wb") as out:
                while left > 0:
                    line = f.readline(left)
                    if not line:
                        break
                    left -= len(line)
                    out.write(line.replace(old_field, new_field))
        shutil.copymode(path, partial)
        os.replace(partial, target)
    except OSError:
        partial.unlink(missing_ok=True)
        return None
    return Cut(conversation=new_id, path=target, old_conversation=old_id, old=path)


TRIMMERS: dict[str, Callable[[Path], Cut | None]] = {"claude": claude_cut}


def can_trim(agent: str) -> bool:
    return agent in TRIMMERS


# ── the shared steps of a trim ──────────────────────────────────────────────

CONFIRM_S = 90.0  # an agent started on the new conversation says so within this
QUEUED_NOTICE = "The conversation file will be trimmed when the agent finishes what it is doing."
UNKNOWN_FILE_NOTICE = "The conversation file is not known yet. Send a prompt first, then trim."
NOTHING_TO_CUT_NOTICE = ("Nothing to trim yet: the agent has not compacted this conversation, "
                         "so it still reads the whole file.")
FAILED_NOTICE = ("The trimmed conversation did not open, so the session is back on its full file. "
                 "Nothing was lost.")
UNCONFIRMED_NOTICE = ("The agent was started on the trimmed conversation, but did not confirm it. "
                      "The full file is kept where it was.")


def unavailable_notice(label: str) -> str:
    return f"Trimming the conversation file is not available for {label} yet."


def prepare(settings: Settings, project: str, agent: str, label: str = "") -> tuple[Cut | None, str]:
    """Write the kept part as a new conversation. Returns it, or None with the words for
    the user. Nothing about the session has changed yet either way."""
    trimmer = TRIMMERS.get(agent)
    if trimmer is None:
        return None, unavailable_notice(label or agent)
    path = known_path(settings, project)
    if path is None or not path.is_file():
        return None, UNKNOWN_FILE_NOTICE
    cut = trimmer(path)
    return (cut, "") if cut is not None else (None, NOTHING_TO_CUT_NOTICE)


def discard(cut: Cut) -> None:
    """The new conversation did not open: take it away, the old file is the conversation."""
    cut.path.unlink(missing_ok=True)


def archive_path(settings: Settings, project: str, cut: Cut) -> Path:
    return settings.state_dir / "archive" / project / f"{cut.old_conversation}.jsonl.gz"


def archive(settings: Settings, project: str, cut: Cut) -> Path:
    """The old file, compressed, out of the agent's folder. It is removed only after its
    copy is whole."""
    target = archive_path(settings, project, cut)
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".partial")
    try:
        with open(cut.old, "rb") as src, gzip.GzipFile(partial, "wb", compresslevel=6) as dst:
            shutil.copyfileobj(src, dst, 4 * MB)
        os.replace(partial, target)
    except OSError:
        partial.unlink(missing_ok=True)
        raise
    cut.old.unlink()
    return target


def archive_in_background(settings: Settings, project: str, cut: Cut, log=print) -> threading.Thread:
    """Compressing a gigabyte takes a while and the session is usable meanwhile. The thread
    is not a daemon thread: a process that ends waits for the copy to be whole."""
    def run() -> None:
        try:
            target = archive(settings, project, cut)
            log(f"trim: the old conversation file is archived at {target}")
        except OSError as e:
            log(f"trim: the old conversation file could not be archived and stays where it is: {e}")
    thread = threading.Thread(target=run, name="aaw-trim-archive")
    thread.start()
    return thread


def finish(settings: Settings, transport, project: str, cut: Cut, log=print) -> threading.Thread:
    """The agent runs on the new conversation: tell the user, correct the size, and put the
    old file away."""
    before, after = size_mb(cut.old) or 0, size_mb(cut.path) or 0
    transport.update_project(transcript_mb=after, transcript_trim=True)
    _remember(settings, project, after, cut.path)
    transport.write_notification(
        f"Conversation file trimmed: {before} MB to {max(after, 1)} MB. The agent keeps what it knew. "
        f"The older history is saved in {archive_path(settings, project, cut)}", level="info")
    log(f"trim: done, {before} MB to {after} MB, conversation {cut.conversation[:8]}")
    return archive_in_background(settings, project, cut, log)
