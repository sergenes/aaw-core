"""The daemon writes a turn's answer that the Stop hook could not deliver.

2026-12-15, the `sigmaspeaks` app session: the Mac had its lid closed and kept waking
and sleeping; Claude answered two prompts, and Claude Code cancelled the Stop hook at its
30 s limit both times before it wrote a line. The phone got neither answer."""
import json

from aaw_core import answer_backstop as ab
from aaw_core import appdaemon


class Feed:
    project_id = "proj"

    def __init__(self, *events):
        self.events = list(events)
        self.notes = []

    def local_events(self):
        return self.events

    def write_event(self, kind, payload, source=None, **kw):
        self.events.append({"type": kind, **payload, **({"source": source} if source else {})})
        return "e"

    def write_notification(self, text, level="info"):
        self.notes.append((level, text))


def prompt(text="Give me the post as a snippet", ts=1_000_000):
    return {"type": "message", "role": "user", "content": text, "ts": ts}


def hook_answer(text="Here it is."):
    return {"type": "message", "role": "assistant", "content": text, "source": "hook"}


def logs():
    out = []
    return out, out.append


def test_an_answer_the_hook_did_not_write_is_written_with_its_push():
    feed = Feed(prompt())
    _, log = logs()
    assert ab.post_if_missing(feed, "claude", "**Post:**\nIn 1837 an engineer...", log) is True
    assert feed.events[-1]["source"] == "backstop" and feed.events[-1]["content"].startswith("**Post:**")
    assert feed.notes == [("success", "Response ready: **Post:**")]


def test_an_answer_the_hook_wrote_is_not_written_again():
    feed = Feed(prompt(), hook_answer())
    assert ab.post_if_missing(feed, "claude", "Here it is.", print) is False
    assert feed.notes == []


def test_a_status_reply_after_the_prompt_is_not_the_answer():
    feed = Feed(prompt(), {"type": "message", "role": "assistant", "content": "Session 'proj' is running."})
    assert ab.post_if_missing(feed, "claude", "The real answer", print) is True


def test_an_answer_older_than_the_newest_prompt_is_not_posted_for_it():
    """A prompt that never reached Claude has no answer of its own: the transcript's newest
    answer belongs to the turn before, and must not show up again under the new prompt."""
    feed = Feed(prompt(ts=1_000_000), hook_answer("old"), prompt("lost prompt", ts=2_000_000))
    out, log = logs()
    assert ab.post_if_missing(feed, "claude", "old", log, answered_at_ms=1_500_000) is False
    assert feed.notes == [] and "older than it" in out[-1]
    assert ab.post_if_missing(feed, "claude", "new", log, answered_at_ms=2_100_000) is True


def test_a_late_hook_sees_the_backstops_answer():
    feed = Feed(prompt())
    ab.post_if_missing(feed, "claude", "Answer", print)
    assert ab.backstop_posted(feed) is True
    feed.events.append(prompt("next"))
    assert ab.backstop_posted(feed) is False


def test_the_watch_waits_for_its_grace_unless_a_new_prompt_comes():
    feed = Feed(prompt())
    w = ab.TurnWatch()
    w.turn_ended(60.0, "Answer")
    assert w.check(feed, "claude", print) is False  # the hook still has time
    assert w.check(feed, "claude", print, now=True) is True  # a new prompt is about to be typed
    assert w.check(feed, "claude", print, now=True) is False  # checked once


def test_the_terminal_reader_takes_the_answer_and_its_time_from_the_transcript(tmp_path):
    from types import SimpleNamespace

    from aaw_core.hooks.on_subagent import transcript_file
    settings = SimpleNamespace(run_dir=tmp_path)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(json.dumps({"type": "assistant", "timestamp": "2026-12-15T13:34:59.000Z",
                                      "message": {"role": "assistant", "content": [{"type": "text", "text": "Hi"}]}}) + "\n")
    transcript_file(settings, "proj").write_text(str(transcript))
    text, at = ab.claude_answer_reader(settings, "proj")()
    assert text == "Hi" and at == 1797341699000
    transcript_file(settings, "other").write_text("")
    assert ab.claude_answer_reader(settings, "other")() == ("", None)


# ── an app session (the sigmaspeaks case) ─────────────────────────────────────


class AppFeed(Feed):
    def set_project_status(self, *a, **k):
        pass

    def poll_perm_answer_once(self, event_id):
        return None


def app_session(feed, tmp_path):
    from collections import deque
    from types import SimpleNamespace
    s = appdaemon.AppSession.__new__(appdaemon.AppSession)
    s.settings = SimpleNamespace(sessions_dir=tmp_path, state_dir=tmp_path)
    s.agent, s.project_id, s.transport = "claude", "proj", feed
    s.agent_proc = SimpleNamespace(drain=list)
    s.requests, s.current, s.finished, s.model_card, s.local_command = deque(), None, False, None, None
    s.prompts_waiting, s.in_turn, s.last_turn_event, s.marked_working = 0, False, 0.0, False
    s.answer_watch = ab.TurnWatch()
    s.trim, s.archiving = {}, None
    return s


def test_an_app_sessions_answer_is_written_when_its_hook_was_cancelled(tmp_path, monkeypatch):
    monkeypatch.setattr(ab, "APP_HOOK_GRACE_S", 0.0)
    monkeypatch.setattr(appdaemon.AppSession, "mark_working", lambda self: None)
    feed = AppFeed(prompt())
    s = app_session(feed, tmp_path)
    s.on_message({"type": "result", "subtype": "success", "result": "**Post:** In 1837..."})
    s.tick()
    assert feed.events[-1]["source"] == "backstop" and feed.notes[-1][1] == "Response ready: **Post:** In 1837..."


def test_an_app_sessions_answer_written_by_its_hook_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(ab, "APP_HOOK_GRACE_S", 0.0)
    monkeypatch.setattr(appdaemon.AppSession, "mark_working", lambda self: None)
    feed = AppFeed(prompt())
    s = app_session(feed, tmp_path)
    s.on_message({"type": "result", "subtype": "success", "result": "Done."})
    feed.events.append(hook_answer("Done."))
    s.tick()
    assert [e.get("source") for e in feed.events].count("backstop") == 0 and feed.notes == []


def test_an_error_result_is_not_an_answer(tmp_path, monkeypatch):
    monkeypatch.setattr(ab, "APP_HOOK_GRACE_S", 0.0)
    monkeypatch.setattr(appdaemon.AppSession, "mark_working", lambda self: None)
    feed = AppFeed(prompt())
    s = app_session(feed, tmp_path)
    s.on_message({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "boom"})
    s.tick()
    assert feed.notes == []
