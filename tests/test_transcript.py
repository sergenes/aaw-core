"""The size of a session's conversation file, as the apps are told it."""

from __future__ import annotations

import gzip
import json

import pytest

from aaw_core import transcript
from aaw_core.config import Settings


def _settings(tmp_path) -> Settings:
    return Settings(state_dir=tmp_path / "state", relay_url=None, computer_name="box", keep_awake=False)


class _Transport:
    def __init__(self):
        self.fields: list[dict] = []
        self.notes: list[tuple[str, str]] = []

    def update_project(self, **fields):
        self.fields.append(fields)

    def write_notification(self, message, level="info"):
        self.notes.append((level, message))


def _file(tmp_path, name: str, size: int):
    path = tmp_path / name
    with open(path, "wb") as f:
        f.truncate(size)  # a sparse file: the size without the megabytes on disk
    return path


def test_the_size_is_sent_in_whole_megabytes(tmp_path):
    s, t = _settings(tmp_path), _Transport()
    path = _file(tmp_path, "c.jsonl", 212 * transcript.MB + 900_000)
    assert transcript.publish(s, t, "p", {"transcript_path": str(path)}) == 212
    assert t.fields == [{"transcript_mb": 212, "transcript_trim": False}]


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
    assert [f["transcript_mb"] for f in t.fields] == [5, 6]


def test_a_new_conversation_takes_the_large_size_away(tmp_path):
    s, t = _settings(tmp_path), _Transport()
    old = _file(tmp_path, "old.jsonl", 300 * transcript.MB)
    new = _file(tmp_path, "new.jsonl", 4000)
    transcript.publish(s, t, "p", {"transcript_path": str(old)})
    assert transcript.publish(s, t, "p", {"transcript_path": str(new)}) == 0
    assert t.fields[-1]["transcript_mb"] == 0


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


def test_only_an_agent_whose_file_can_be_cut_is_offered_the_trim(tmp_path):
    s, t = _settings(tmp_path), _Transport()
    path = _file(tmp_path, "c.jsonl", 2 * transcript.MB)
    transcript.publish(s, t, "one", {"transcript_path": str(path)}, "claude")
    transcript.publish(s, t, "two", {"transcript_path": str(path)}, "gemini")
    assert [f["transcript_trim"] for f in t.fields] == [True, False]


# ── the cut ─────────────────────────────────────────────────────────────────

OLD_ID = "11111111-2222-3333-4444-555555555555"


def _line(**entry) -> bytes:
    return json.dumps({"sessionId": OLD_ID, **entry}, separators=(",", ":")).encode() + b"\n"


def _boundary(uuid: str, parent=None) -> bytes:
    return _line(parentUuid=parent, type="system", subtype="compact_boundary", uuid=uuid)


def _conversation(tmp_path, *lines: bytes, name: str = OLD_ID):
    path = tmp_path / f"{name}.jsonl"
    path.write_bytes(b"".join(lines))
    return path


def test_a_claude_file_is_cut_at_its_last_compaction(tmp_path):
    saved = f"/home/u/.claude/projects/p/{OLD_ID}/tool-results/x.txt"
    kept = [_boundary("b2"),
            _line(type="user", uuid="u3", parentUuid="b2", message={"content": f"see {saved}"}),
            _line(type="assistant", uuid="a3", parentUuid="u3",
                  message={"content": 'it said "subtype":"compact_boundary" in a log'})]
    path = _conversation(tmp_path, _line(type="user", uuid="u1"), _boundary("b1"), _line(type="user", uuid="u2"),
                         *kept, b'{"type":"assistant","uuid":"half wri')
    whole = path.read_bytes()
    cut = transcript.claude_cut(path)
    assert cut is not None and cut.old == path and cut.old_conversation == OLD_ID
    assert cut.path == tmp_path / f"{cut.conversation}.jsonl" and cut.conversation != OLD_ID
    entries = [json.loads(line) for line in cut.path.read_bytes().splitlines()]
    assert [e["uuid"] for e in entries] == ["b2", "u3", "a3"]              # from the last compaction, whole lines
    assert {e["sessionId"] for e in entries} == {cut.conversation}          # the new conversation's own
    assert entries[1]["message"]["content"] == f"see {saved}"               # a path keeps pointing where it did
    assert path.read_bytes() == whole                                       # the old file is not touched
    assert not list(tmp_path.glob(".*.partial"))


def test_a_line_that_only_looks_like_a_compaction_is_not_the_cut(tmp_path):
    # Not the start of what the agent reads: it has a parent.
    path = _conversation(tmp_path, _line(type="user", uuid="u1"), _boundary("real"),
                         _line(type="user", uuid="u2"), _boundary("fake", parent="u2"), _line(type="user", uuid="u3"))
    cut = transcript.claude_cut(path)
    assert [json.loads(line)["uuid"] for line in cut.path.read_bytes().splitlines()] == ["real", "u2", "fake", "u3"]


@pytest.mark.parametrize("lines", [
    [],                                                            # an empty file
    [_line(type="user", uuid="u1"), _line(type="assistant", uuid="a1")],   # never compacted
    [_boundary("b1"), _line(type="user", uuid="u1")],              # starts at its compaction: trimmed already
    [_line(type="user", uuid="u1"), _boundary("b1")[:-1]],         # the compaction is still being written
])
def test_nothing_to_cut(tmp_path, lines):
    path = _conversation(tmp_path, *lines)
    assert transcript.claude_cut(path) is None
    assert [p.name for p in tmp_path.iterdir()] == [path.name]


def test_a_file_not_named_as_claude_names_them_is_left_alone(tmp_path):
    path = _conversation(tmp_path, _line(type="user", uuid="u1"), _boundary("b1"), name="notes")
    assert transcript.claude_cut(path) is None


def _known(s, t, project, path, agent="claude"):
    transcript.publish(s, t, project, {"transcript_path": str(path)}, agent)


def test_prepare_says_why_not(tmp_path):
    s, t = _settings(tmp_path), _Transport()
    assert transcript.prepare(s, "p", "gemini", "Gemini") == (None, transcript.unavailable_notice("Gemini"))
    assert transcript.prepare(s, "p", "claude") == (None, transcript.UNKNOWN_FILE_NOTICE)
    never = _conversation(tmp_path, _line(type="user", uuid="u1"))
    _known(s, t, "p", never)
    assert transcript.prepare(s, "p", "claude") == (None, transcript.NOTHING_TO_CUT_NOTICE)
    never.unlink()
    assert transcript.prepare(s, "p", "claude") == (None, transcript.UNKNOWN_FILE_NOTICE)


def test_a_trim_that_worked_archives_the_old_file_and_says_so(tmp_path):
    s, t = _settings(tmp_path), _Transport()
    path = _conversation(tmp_path, _line(type="user", uuid="u1", text="x" * 3 * transcript.MB), _boundary("b1"),
                         _line(type="user", uuid="u2"))
    whole = path.read_bytes()
    _known(s, t, "p", path)
    cut, problem = transcript.prepare(s, "p", "claude")
    assert cut is not None and problem == ""
    logged = []
    transcript.finish(s, t, "p", cut, logged.append).join(30)
    saved = transcript.archive_path(s, "p", cut)
    assert gzip.decompress(saved.read_bytes()) == whole                    # all of it, readable
    assert not path.exists() and cut.path.exists()
    assert t.fields[-1] == {"transcript_mb": 0, "transcript_trim": True}
    said = f"Conversation file trimmed: 3 MB to 1 MB. The agent keeps what it knew. The older history is saved in {saved}"
    assert t.notes == [("info", said)]
    assert transcript.known_path(s, "p") == cut.path                       # the next turn measures the new file
    assert any("archived" in line for line in logged)


def test_a_trim_that_failed_leaves_the_old_file_as_it_was(tmp_path):
    path = _conversation(tmp_path, _line(type="user", uuid="u1"), _boundary("b1"), _line(type="user", uuid="u2"))
    whole = path.read_bytes()
    cut = transcript.claude_cut(path)
    transcript.discard(cut)
    assert [p.name for p in tmp_path.iterdir()] == [path.name] and path.read_bytes() == whole


def test_an_archive_that_cannot_be_written_keeps_the_old_file(tmp_path):
    s = _settings(tmp_path)
    path = _conversation(tmp_path, _line(type="user", uuid="u1"), _boundary("b1"), _line(type="user", uuid="u2"))
    cut = transcript.claude_cut(path)
    transcript.archive_path(s, "p", cut).parent.parent.mkdir(parents=True)
    transcript.archive_path(s, "p", cut).parent.write_text("a file where the folder should be", encoding="utf-8")
    logged = []
    transcript.archive_in_background(s, "p", cut, logged.append).join(30)
    assert path.exists() and any("could not be archived" in line for line in logged)


def test_the_session_start_hook_tells_which_conversation_the_agent_opened(tmp_path):
    s = _settings(tmp_path)
    path = _conversation(tmp_path, _line(type="user", uuid="u1"), _boundary("b1"), _line(type="user", uuid="u2"))
    cut = transcript.claude_cut(path)
    assert not transcript.started_on(s, "p", cut)
    transcript.started(s, "p", {"transcript_path": str(path)})             # the old one: not yet
    assert not transcript.started_on(s, "p", cut)
    transcript.started(s, "p", {})                                         # a hook that names none changes nothing
    transcript.started(s, "p", {"transcript_path": str(cut.path)})
    assert transcript.started_on(s, "p", cut)


def test_the_launcher_starts_claude_on_a_named_conversation():
    from aaw_core.host import tmux
    assert tmux.agent_command("claude", None, OLD_ID) == f"claude --resume {OLD_ID}"
    assert tmux.agent_command("claude", None, "x; rm -rf ~") == "claude"   # not an id: never reaches a shell
    assert tmux.agent_command("codex", None, OLD_ID) == "codex"            # an agent that cannot: as before
