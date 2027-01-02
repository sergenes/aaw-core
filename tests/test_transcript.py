"""The size of a session's conversation file, as the apps are told it."""

from __future__ import annotations

import json

import pytest

from aaw_core import transcript
from aaw_core.config import Settings


def _settings(tmp_path) -> Settings:
    return Settings(state_dir=tmp_path / "state", relay_url=None, computer_name="box", keep_awake=False)


class _Transport:
    def __init__(self):
        self.fields: list[dict] = []

    def update_project(self, **fields):
        self.fields.append(fields)


def _file(tmp_path, name: str, size: int):
    path = tmp_path / name
    with open(path, "wb") as f:
        f.truncate(size)  # a sparse file: the size without the megabytes on disk
    return path


def test_the_size_is_sent_in_whole_megabytes(tmp_path):
    s, t = _settings(tmp_path), _Transport()
    path = _file(tmp_path, "c.jsonl", 212 * transcript.MB + 900_000)
    assert transcript.publish(s, t, "p", {"transcript_path": str(path)}) == 212
    assert t.fields == [{"transcript_mb": 212}]


def test_a_turn_that_did_not_move_the_size_sends_nothing(tmp_path):
    s, t = _settings(tmp_path), _Transport()
    path = _file(tmp_path, "c.jsonl", 5 * transcript.MB)
    payload = {"transcript_path": str(path)}
    assert transcript.publish(s, t, "p", payload) == 5
    with open(path, "r+b") as f:
        f.truncate(5 * transcript.MB + 1000)
    assert transcript.publish(s, t, "p", payload) is None
    with open(path, "r+b") as f:
        f.truncate(6 * transcript.MB)
    assert transcript.publish(s, t, "p", payload) == 6
    assert t.fields == [{"transcript_mb": 5}, {"transcript_mb": 6}]


def test_a_new_conversation_takes_the_large_size_away(tmp_path):
    s, t = _settings(tmp_path), _Transport()
    old = _file(tmp_path, "old.jsonl", 300 * transcript.MB)
    new = _file(tmp_path, "new.jsonl", 4000)
    transcript.publish(s, t, "p", {"transcript_path": str(old)})
    assert transcript.publish(s, t, "p", {"transcript_path": str(new)}) == 0
    assert t.fields[-1] == {"transcript_mb": 0}


def test_each_session_keeps_its_own_size(tmp_path):
    s, t = _settings(tmp_path), _Transport()
    path = _file(tmp_path, "c.jsonl", 7 * transcript.MB)
    assert transcript.publish(s, t, "one", {"transcript_path": str(path)}) == 7
    assert transcript.publish(s, t, "two", {"transcript_path": str(path)}) == 7


def test_the_other_spelling_of_the_field_is_read(tmp_path):
    s, t = _settings(tmp_path), _Transport()
    path = _file(tmp_path, "c.jsonl", 2 * transcript.MB)
    assert transcript.publish(s, t, "p", {"transcriptPath": str(path)}) == 2


@pytest.mark.parametrize("payload", [{}, {"transcript_path": ""}, {"transcript_path": "/nowhere/at/all.jsonl"}])
def test_no_file_is_no_news(tmp_path, payload):
    s, t = _settings(tmp_path), _Transport()
    assert transcript.publish(s, t, "p", payload) is None
    assert t.fields == []


def test_a_folder_is_not_a_conversation_file(tmp_path):
    s, t = _settings(tmp_path), _Transport()
    assert transcript.publish(s, t, "p", {"transcript_path": str(tmp_path)}) is None
    assert t.fields == []


def test_a_damaged_note_of_the_last_size_heals(tmp_path):
    s, t = _settings(tmp_path), _Transport()
    path = _file(tmp_path, "c.jsonl", 3 * transcript.MB)
    transcript.state_file(s, "p").parent.mkdir(parents=True)
    for damaged in ("not json", "[]", json.dumps({"mb": "3"}), json.dumps({"mb": True})):
        transcript.state_file(s, "p").write_text(damaged, encoding="utf-8")
        assert transcript.publish(s, t, "p", {"transcript_path": str(path)}) == 3
    assert transcript.publish(s, t, "p", {"transcript_path": str(path)}) is None
