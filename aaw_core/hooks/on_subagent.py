"""SubagentStart/SubagentStop hook: the phone shows work still running in the background.

Claude Code fires SubagentStart when a turn spawns a subagent and SubagentStop when one
finishes, which may be after the turn itself ended ("Waiting for 1 background agent to
finish"). The ids of a real subagent match between the two events; Claude also fires
stop-only events for its internal helper agents, so an unknown id's stop is a no-op.
The current set lives in a file the daemon clears on session start, /restart, /stop and
when the tmux session is confirmed gone; its ids are mirrored to the project document as
``background_agents``. Hook events can outlive the session that fired them (a kill while
a turn is winding down), so a SubagentStart whose tmux session no longer exists is
dropped rather than allowed to resurrect state for a dead session.

Claude fires no SubagentStop when a background agent ends on a usage limit or out of
credits, and fires SubagentStart again (same id) each time the coordinator resumes one,
so the set alone can hold an id forever. Claude does record the end in the agent's
own ``agent-<id>.meta.json`` (``"finished": true``) next to the session transcript, so
the set is reconciled against those files: here on every event, in the Stop hook at the
end of each turn, and on a slow daemon tick for a session that stays idle. The session
transcript path, which every Claude hook payload carries, is kept in a sidecar file so
the daemon can find the records without a hook.

Claude does not always write that mark either (about one record in fifteen has none: an
agent whose Claude process was killed, some that simply ended), and a conversation that
changed (/clear) leaves the records under its earlier transcript. So the agent's own log,
``agent-<id>.jsonl``, is read as the proof of life: an agent whose log holds a tool call
with no result is inside a command and stays, however long that takes; any other agent
whose log stood still for QUIET_S waits for a model that will not answer, and is dropped.
The records are looked for under every conversation of the folder, not only the current one.
Never blocks: always exits 0.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from aaw_core.compat import locked
from aaw_core.config import Settings
from aaw_core.hooks.common import hook_log, open_transport, preamble, read_payload, tmux_session
from aaw_core.host import appsessions
from aaw_core.host.tmux import session_confirmed_gone

# An agent that is not inside a command waits for the model, which answers in seconds or
# minutes. A log that stood still this long without an open tool call is an agent that ended.
QUIET_S = 15 * 60
# A daemon asks about the same quiet log once a minute: (size, mtime) -> the answer.
_command_cache: dict[str, tuple[tuple[int, float], bool]] = {}


def subagents_file(settings: Settings, project: str) -> Path:
    return settings.run_dir / f"subagents.{project}.json"


def transcript_file(settings: Settings, project: str) -> Path:
    """Sidecar holding the Claude session transcript path last seen by a hook."""
    return settings.run_dir / f"subagents.{project}.transcript"


def remember_transcript(settings: Settings, project: str, transcript_path: str) -> None:
    if not transcript_path:
        return
    path = transcript_file(settings, project)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.read_text(encoding="utf-8") == transcript_path:
            return
        path.write_text(transcript_path, encoding="utf-8")
    except OSError:
        pass


def agents_dir(transcript_path: str) -> Path | None:
    """Claude keeps a session's subagent records in <transcript stem>/subagents/."""
    if not transcript_path:
        return None
    t = Path(transcript_path)
    return t.with_suffix("") / "subagents" if t.suffix == ".jsonl" else t / "subagents"


def record_dirs(transcript_path: str) -> list[Path]:
    """Where an agent of this session may have its records: the current conversation's
    folder first, then those of the folder's other conversations (a /clear starts a new
    transcript beside the old one, and the agents of the old one keep their records there)."""
    d = agents_dir(transcript_path)
    if d is None:
        return []
    dirs = [d] if d.is_dir() else []
    try:
        dirs += sorted(o for o in d.parent.parent.glob("*/subagents") if o != d and o.is_dir())
    except OSError:
        pass
    return dirs


def in_a_command(log: Path) -> bool:
    """True when the agent's log holds a tool call with no result yet: the agent is inside
    a command (a build, a test run, a card that waits for the user) and writes nothing
    until it returns. The whole log is read, not its end: Claude writes earlier messages
    again further down (seen in a 2 MB log, 2026-12-31), so a call near the end can have
    its result megabytes before it. A log that did not change is not read twice."""
    try:
        st = log.stat()
        stamp = (st.st_size, st.st_mtime)
        cached = _command_cache.get(str(log))
        if cached is not None and cached[0] == stamp:
            return cached[1]
        calls: set[str] = set()
        results: set[str] = set()
        with log.open("rb") as f:
            for line in f:
                if b"tool_use" not in line and b"tool_result" not in line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                message = entry.get("message") if isinstance(entry, dict) else None
                content = message.get("content") if isinstance(message, dict) else None
                if not isinstance(content, list):
                    continue
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    if part.get("type") == "tool_use":
                        calls.add(str(part.get("id") or ""))
                    elif part.get("type") == "tool_result":
                        results.add(str(part.get("tool_use_id") or ""))
    except OSError:
        return False
    answer = bool(calls - results)
    _command_cache[str(log)] = (stamp, answer)
    return answer


def has_ended(agent_id: str, dirs: list[Path], now: float) -> bool:
    """Claude's record says finished, or the agent's log shows no life: it stood still
    for QUIET_S and no command is open in it. An agent with no record and no log is not
    ended (nothing is dropped on a guess)."""
    for d in dirs:
        try:
            meta = json.loads((d / f"agent-{agent_id}.meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = None
        if isinstance(meta, dict) and meta.get("finished") is True:
            return True
        log = d / f"agent-{agent_id}.jsonl"
        try:
            quiet = now - log.stat().st_mtime
        except OSError:
            continue
        return quiet >= QUIET_S and not in_a_command(log)
    return False


def finished_ids(ids: list[str], transcript_path: str, now: float | None = None) -> list[str]:
    """The ids among ``ids`` whose agent ended, by Claude's records (see ``has_ended``)."""
    dirs = record_dirs(transcript_path)
    if not dirs:
        return []
    now = time.time() if now is None else now
    return [agent_id for agent_id in ids if has_ended(agent_id, dirs, now)]


def reconcile_subagents(settings: Settings, project: str, transcript_path: str | None = None,
                        keep: str | None = None) -> list[str] | None:
    """Drop every id whose agent ended by Claude's records. Returns the new set when
    something was dropped, else None. Without a transcript path the sidecar is used.
    ``keep`` is the agent the current event is about: a resumed agent's record still says
    finished from its previous run, so its own event outranks the record."""
    if transcript_path is None:
        try:
            transcript_path = transcript_file(settings, project).read_text(encoding="utf-8").strip()
        except OSError:
            return None
    ids = update_subagents(settings, project)
    if not ids:
        return None
    done = [i for i in finished_ids(ids, transcript_path) if i != keep]
    if not done:
        return None
    for agent_id in done:
        ids = update_subagents(settings, project, discard=agent_id)
    hook_log(settings, "on_subagent", f"reconcile: {', '.join(done)} ended per Claude's records -> {len(ids)} running")
    return ids


def update_subagents(settings: Settings, project: str, *, add: str | None = None,
                     discard: str | None = None, clear: bool = False) -> list[str]:
    """The set of running subagent ids, updated under a file lock (each hook is its own
    process). Returns the new set, sorted. A discard of an unknown id changes nothing."""
    path = subagents_file(settings, project)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as f, locked(f):
        f.seek(0)
        try:
            ids = set(json.loads(f.read() or "[]"))
        except ValueError:
            ids = set()
        if clear:
            ids = set()
        if add:
            ids.add(add)
        if discard:
            ids.discard(discard)
        out = sorted(ids)
        f.seek(0)
        f.truncate()
        f.write(json.dumps(out))
        return out


def main() -> int:
    settings, project, _agent = preamble()
    payload = read_payload()
    event = payload.get("hook_event_name", "")
    agent_id = str(payload.get("agent_id") or "")
    if not agent_id:
        return 0
    transcript_path = str(payload.get("transcript_path") or "")
    if event == "SubagentStart":
        # An app session has no tmux session to be gone: its record says it lives.
        if not appsessions.exists(settings, project) and session_confirmed_gone(tmux_session(project)):
            hook_log(settings, "on_subagent",
                     f"{event} {agent_id} dropped: the tmux session is gone")
            return 0
        remember_transcript(settings, project, transcript_path)
        ids = update_subagents(settings, project, add=agent_id)
    elif event == "SubagentStop":
        before = update_subagents(settings, project)
        if agent_id not in before:
            return 0  # an internal helper's stop; it was never shown
        ids = update_subagents(settings, project, discard=agent_id)
    else:
        return 0
    hook_log(settings, "on_subagent", f"{event} {agent_id} -> {len(ids)} running")
    # Other agents in the set may have died without a Stop (usage limit). The one this
    # event is about is kept: a resumed agent's record still says finished from before.
    reconciled = reconcile_subagents(settings, project, transcript_path or None, keep=agent_id)
    if reconciled is not None:
        ids = reconciled
    transport = open_transport(settings, project)
    try:
        if transport is not None:
            transport.update_project(background_agents=ids)
    finally:
        if transport is not None:
            transport.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
