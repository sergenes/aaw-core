"""The daemon's copy of an answer the Stop hook did not deliver.

The Stop hook is what takes a Claude answer to the feed and the phones. It is a short
process started by Claude Code, which cancels it after 30 seconds. On 2026-12-15, a Mac
with its lid closed kept waking and sleeping, and the hook of the `sigmaspeaks` session
never reached its first line: two answers stayed on the Mac, and the phone showed none.

The daemon runs all along and holds a relay connection, so after a turn it checks that
the turn's answer reached the feed, and writes it itself when it did not. The hook stays
the normal path. Its copy is marked ``source: "backstop"``, and a hook that runs late
leaves the answer alone when the backstop wrote it (``backstop_posted``).
"""
from __future__ import annotations

import time

from aaw_core.transport.utils import clean_box_tables

SOURCE = "backstop"
# How long after the end of a turn the hook is given before the daemon steps in. Claude
# Code ends a Stop hook after 30 s; the hook reads the transcript up to 5 s before that.
HOOK_GRACE_S = 40.0
# An app session learns the turn's end from Claude's own `result`, which comes after the
# Stop hook has finished or been cancelled: a short wait covers the hook's last write.
APP_HOOK_GRACE_S = 3.0
CLOCK_SLACK_MS = 2000


def _recent(transport) -> list[dict]:
    try:
        return transport.local_events()[-80:]
    except Exception:  # noqa: BLE001
        return []


def newest_prompt_ts(transport) -> int:
    """When the feed's newest prompt was written (epoch ms), 0 when it has none."""
    for e in reversed(_recent(transport)):
        if e.get("type") == "message" and e.get("role") == "user" and not e.get("question_id"):
            return int(e.get("ts") or 0)
    return 0


def answer_written(transport) -> bool:
    """The feed has an assistant answer after its newest prompt, from the hook or from an
    earlier backstop; or it has no prompt at all. Answers to a /status or the like carry
    no source and do not count (see daemon.answered_since_last_prompt)."""
    for e in reversed(_recent(transport)):
        if e.get("type") != "message":
            continue
        if e.get("role") == "user" and not e.get("question_id"):
            return False
        if e.get("role") == "assistant" and e.get("source") in ("hook", SOURCE):
            return True
    return True  # no prompt in sight: nothing is owed


def backstop_posted(transport) -> bool:
    """The backstop wrote this turn's answer already (read by a Stop hook that ran late)."""
    for e in reversed(_recent(transport)):
        if e.get("type") != "message":
            continue
        if e.get("role") == "user" and not e.get("question_id"):
            return False
        if e.get("role") == "assistant" and e.get("source") == SOURCE:
            return True
    return False


def ready_notice(response: str) -> str:
    first = response.split("\n")[0].strip()
    return "Response ready: " + ((first[:120] + "…") if len(first) > 120 else first)


def post_if_missing(transport, agent: str, response: str, log, settings=None, answered_at_ms: int | None = None) -> bool:
    """Write ``response`` as the turn's answer, with the "Response ready" push, unless the
    feed has it already; and, as the hook would, send it back to another agent whose
    message this turn answered. True when it was written.

    ``answered_at_ms``, when known, is when the agent wrote the answer: one older than the
    feed's newest prompt answers an earlier prompt, not this one (a prompt that never
    reached Claude must not get the previous answer again)."""
    response = (response or "").strip()
    if not response or answer_written(transport):
        return False
    if answered_at_ms is not None and answered_at_ms < newest_prompt_ts(transport) - CLOCK_SLACK_MS:
        log("the feed's newest prompt has no answer, and Claude's newest answer is older than it; not posting")
        return False
    transport.write_event("message", {"role": "assistant", "content": clean_box_tables(response), "agent": agent},
                          source=SOURCE)
    transport.write_notification(ready_notice(response), level="success")
    log(f"the Stop hook did not deliver this turn's answer; the daemon wrote it ({len(response)} chars)")
    if settings is not None and (settings.state_dir / "peer" / "awaiting" / f"{transport.project_id}.json").exists():
        from aaw_core.hooks.common import open_transport
        from aaw_core.host import peers
        done = peers.return_answer(settings, transport.project_id, agent, response, open_transport)
        if done:
            log(f"peers: {done}")
    return True


class TurnWatch:
    """The pending check of the turn that ended last: look again after a grace period, or
    at once when a new prompt is about to be typed (after it, the feed's newest prompt is
    the new one, and the old turn's answer could no longer be told apart)."""

    def __init__(self) -> None:
        self.due: float | None = None
        self.response = None  # the answer, or a function that reads it when the check runs
        self.settings = None

    def turn_ended(self, grace: float, response, settings=None) -> None:
        self.due = time.monotonic() + grace
        self.response = response
        self.settings = settings

    def check(self, transport, agent: str, log, *, now: bool = False, settings=None) -> bool:
        """Run the check when it is due (or ``now``). True when the answer was written."""
        if self.due is None or (not now and time.monotonic() < self.due):
            return False
        response, self.due, self.response = self.response, None, None
        try:
            if answer_written(transport):
                return False  # the hook delivered, as nearly always: nothing is read
            got = response() if callable(response) else response
            text, at_ms = got if isinstance(got, tuple) else (got, None)
            return post_if_missing(transport, agent, text or "", log, settings or self.settings, at_ms)
        except Exception as e:  # noqa: BLE001 - a backstop must never stop the daemon
            log(f"answer backstop failed: {e}")
            return False


def claude_answer_reader(settings, project_id: str):
    """For a terminal session: a function that reads the last turn's answer, and when Claude
    wrote it, from the Claude transcript a hook of this session last named
    (hooks/on_subagent.remember_transcript). ("", None) when there is none."""
    def read() -> tuple[str, int | None]:
        from aaw_core.hooks.on_stop_claude import _latest_real_entry, entry_text
        from aaw_core.hooks.on_subagent import transcript_file
        try:
            path = transcript_file(settings, project_id).read_text(encoding="utf-8").strip()
        except OSError:
            return "", None
        if not path:
            return "", None
        entry = _latest_real_entry(path)  # one read, of the transcript's end
        return entry_text(entry), _iso_ms(str((entry or {}).get("timestamp") or ""))
    return read


def _iso_ms(stamp: str) -> int:
    """An ISO-8601 time as epoch ms; 0 when there is none, so the answer counts as old."""
    from datetime import datetime
    try:
        return int(datetime.fromisoformat(stamp).timestamp() * 1000)
    except ValueError:
        return 0
