"""A transcript is read from its end, never whole.

2026-12-15, the `agent-bridge` session: its Claude transcript had grown to 628 MB in 18
days (`/compact` does not shrink it). The Stop hook and the daemon's answer backstop read
it whole after every turn: 2 s and 5.6 GB of memory each time, on a Mac already short of
memory, and a prompt from the phone waited 36 s behind one such read."""
import json
import tracemalloc
from pathlib import Path

import pytest

from aaw_core import answer_backstop as ab
from aaw_core.config import Settings
from aaw_core.hooks import on_stop_claude, on_stop_cursor, on_stop_grok
from aaw_core.tail import lines_from_end

FILLER = json.dumps({"type": "user", "message": {"role": "user", "content": [
    {"type": "tool_result", "content": "x" * 4000}]}})


def answer(text, stamp="2026-12-15T23:15:52.000Z"):
    return json.dumps({"type": "assistant", "timestamp": stamp, "message": {
        "role": "assistant", "content": [{"type": "text", "text": text}]}})


def big_transcript(tmp_path, *last, megabytes=24) -> Path:
    path = tmp_path / "big.jsonl"
    with path.open("w", encoding="utf-8") as f:
        for _ in range(megabytes * 1024 * 1024 // (len(FILLER) + 1)):
            f.write(FILLER + "\n")
        for line in last:
            f.write(line + "\n")
    return path


@pytest.fixture
def settings(tmp_path):
    return Settings(state_dir=tmp_path / "state", relay_url=None, computer_name="box", keep_awake=False)


@pytest.fixture
def no_whole_reads(monkeypatch):
    def refuse(self, *a, **kw):
        raise AssertionError(f"{self.name} was read whole")
    monkeypatch.setattr(Path, "read_text", refuse)
    monkeypatch.setattr(Path, "read_bytes", refuse)


def peak_of(call) -> tuple[object, int]:
    tracemalloc.start()
    try:
        out = call()
        return out, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


# ── the reader ────────────────────────────────────────────────────────────────


def test_lines_come_newest_first_whole_across_blocks(tmp_path):
    path = tmp_path / "f"
    lines = [f"line {i} " + "y" * (i * 7 % 50) for i in range(400)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    got = [raw.decode() for raw in lines_from_end(path, block=64) if raw]
    assert got == lines[::-1]


def test_a_line_larger_than_a_block_is_kept_whole(tmp_path):
    path = tmp_path / "f"
    path.write_text("first\n" + "z" * 5000 + "\nlast\n", encoding="utf-8")
    assert [raw.decode() for raw in lines_from_end(path, block=16) if raw] == ["last", "z" * 5000, "first"]


def test_a_file_without_a_final_line_end_and_an_empty_one(tmp_path):
    path = tmp_path / "f"
    path.write_text("a\nb", encoding="utf-8")
    assert [raw for raw in lines_from_end(path, block=1)] == [b"b", b"a"]
    path.write_text("", encoding="utf-8")
    assert list(lines_from_end(path)) == []


def test_the_scan_stops_at_its_window(tmp_path):
    path = tmp_path / "f"
    path.write_text("".join(f"{i:04d}\n" for i in range(1000)), encoding="utf-8")
    got = [raw.decode() for raw in lines_from_end(path, max_bytes=52, block=8) if raw]
    assert got[0] == "0999" and "0989" not in got  # the oldest piece is a cut line


# ── Claude ────────────────────────────────────────────────────────────────────


def test_the_last_answer_of_a_large_transcript_costs_little(tmp_path, no_whole_reads):
    path = big_transcript(tmp_path, answer("the answer"))
    text, peak = peak_of(lambda: on_stop_claude.response_from_transcript(str(path)))
    assert text == "the answer"
    assert peak < 2 * 1024 * 1024  # of a 24 MB file


def test_an_api_error_and_a_turn_not_finished_are_read_from_the_end(tmp_path, no_whole_reads):
    error = json.dumps({"type": "assistant", "isApiErrorMessage": True, "message": {
        "role": "assistant", "content": [{"type": "text", "text": "API Error: 401 Invalid bearer token"}]}})
    path = big_transcript(tmp_path, answer("an earlier answer"), error, json.dumps({"type": "summary"}), megabytes=2)
    assert on_stop_claude.api_error_kind_from_transcript(str(path))[0] == "auth"
    unfinished = big_transcript(tmp_path, answer("an earlier answer"), FILLER, megabytes=2)
    assert on_stop_claude.response_from_transcript(str(unfinished)) == ""  # a tool result came last


def test_an_entry_larger_than_a_block_is_still_found(tmp_path, no_whole_reads):
    path = big_transcript(tmp_path, answer("w" * 900_000), megabytes=2)
    assert on_stop_claude.response_from_transcript(str(path)) == "w" * 900_000


def test_the_stop_hook_takes_the_answer_claude_hands_over(monkeypatch, settings, tmp_path, no_whole_reads):
    """Claude Code 2.1.347 gives the Stop hook ``last_assistant_message``: the transcript
    is not waited for (it can lag the Stop event), only its end is checked for an API error."""
    path = big_transcript(tmp_path, answer("the same answer, in the transcript"), megabytes=2)
    monkeypatch.setattr(on_stop_claude, "limit_response_from_tmux", lambda s: "")
    monkeypatch.setattr(on_stop_claude, "api_error_from_tmux", lambda s: "")
    monkeypatch.setattr(on_stop_claude, "pane_raw", lambda s: "")
    monkeypatch.setattr(on_stop_claude, "response_from_transcript", lambda p: pytest.fail("the transcript was read"))
    payload = {"transcript_path": str(path), "last_assistant_message": "  The answer Claude handed over.\n"}
    response, _, final, api_error = on_stop_claude.run(payload, settings, "proj", "claude")
    assert (response, final, api_error) == ("The answer Claude handed over.", False, "")


def test_an_older_claude_without_the_handed_answer_reads_the_transcript(monkeypatch, settings, tmp_path, no_whole_reads):
    path = big_transcript(tmp_path, answer("from the transcript"), megabytes=2)
    monkeypatch.setattr(on_stop_claude, "limit_response_from_tmux", lambda s: "")
    monkeypatch.setattr(on_stop_claude, "api_error_from_tmux", lambda s: "")
    monkeypatch.setattr(on_stop_claude, "pane_raw", lambda s: "")
    response, _, _, _ = on_stop_claude.run({"transcript_path": str(path)}, settings, "proj", "claude")
    assert response == "from the transcript"


# ── the daemon's backstop ─────────────────────────────────────────────────────


class Feed:
    project_id = "proj"

    def __init__(self, *events):
        self.events = list(events)

    def local_events(self):
        return self.events

    def write_event(self, kind, payload, source=None, **kw):
        self.events.append({"type": kind, **payload, "source": source})
        return "e"

    def write_notification(self, text, level="info"):
        pass


PROMPT = {"type": "message", "role": "user", "content": "go", "ts": 1_000}


def test_the_backstop_reads_nothing_when_the_hook_delivered():
    feed = Feed(PROMPT, {"type": "message", "role": "assistant", "content": "done", "source": "hook"})
    watch = ab.TurnWatch()
    watch.turn_ended(0, lambda: pytest.fail("the transcript was read"))
    assert watch.check(feed, "claude", print, now=True) is False


def test_the_backstop_reads_the_transcripts_end_once(tmp_path, settings, monkeypatch):
    from aaw_core.hooks.on_subagent import transcript_file
    path = big_transcript(tmp_path, answer("the answer the hook lost", "2099-01-01T00:00:00+00:00"), megabytes=2)
    named = transcript_file(settings, "proj")
    named.parent.mkdir(parents=True, exist_ok=True)
    named.write_text(str(path), encoding="utf-8")
    reads = []
    real = on_stop_claude._latest_real_entry
    monkeypatch.setattr(on_stop_claude, "_latest_real_entry", lambda p: reads.append(p) or real(p))
    feed = Feed(PROMPT)
    watch = ab.TurnWatch()
    watch.turn_ended(0, ab.claude_answer_reader(settings, "proj"))
    assert watch.check(feed, "claude", print, now=True) is True
    assert feed.events[-1]["content"] == "the answer the hook lost" and len(reads) == 1


# ── Cursor and Grok ───────────────────────────────────────────────────────────


def test_cursors_last_answer_is_read_from_the_end(tmp_path, no_whole_reads):
    def entry(role, text):
        return json.dumps({"role": role, "message": {"content": [{"type": "text", "text": text}]}})
    tool_only = json.dumps({"role": "assistant", "message": {"content": [{"type": "tool_use", "name": "x"}]}})
    path = big_transcript(tmp_path, entry("assistant", "first"), entry("user", "more"),
                          entry("assistant", "final"), tool_only, megabytes=2)
    text, peak = peak_of(lambda: on_stop_cursor.response_from_transcript(str(path)))
    assert text == "final" and peak < 2 * 1024 * 1024


def test_groks_last_answer_is_read_from_the_end(tmp_path, settings, monkeypatch, no_whole_reads):
    folder = tmp_path / "grok"
    folder.mkdir()
    rows = [{"type": "user", "content": "q" * 3000}] * 600 + [
        {"type": "assistant", "content": "first"}, {"type": "user", "content": "more"},
        {"type": "assistant", "content": [{"type": "text", "text": "fin"}, {"type": "text", "text": "al"}]},
        {"type": "assistant", "content": ""}]
    with (folder / "chat_history.jsonl").open("w", encoding="utf-8") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)
    monkeypatch.setattr(on_stop_grok, "session_dir", lambda payload: folder)
    assert on_stop_grok.response_from_chat_history({}, settings) == "final"
