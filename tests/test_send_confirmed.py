"""`aaw send` says "Sent" only once the relay holds the prompt.

A prompt typed in the Mac app was lost on 2026-12-11: the command ended with "Sent to
upwrite." and status 0, the relay never stored anything, and the app had already taken
the text out of its field. `aaw send` wrote the frame to the socket and left; nothing
asked the relay whether it had kept it."""

from __future__ import annotations

import pytest
from test_relay import live_relay  # noqa: F401 - the fixture: a relay on a local port

from aaw_core.encryption import generate_key_b64
from aaw_core.host import cli, sessions
from aaw_core.relay import server
from aaw_core.transport.relay import RelayTransport, new_token

KEY = generate_key_b64()


@pytest.fixture
def sender(live_relay, tmp_path, monkeypatch):  # noqa: F811
    """`aaw send` and `aaw schedule` with a real connection to the relay of this test."""
    monkeypatch.setenv("AAW_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(sessions, "session_alive", lambda p: True)
    token = new_token()
    made: list[RelayTransport] = []

    def transport(settings, project):
        t = RelayTransport(relay_url=live_relay, token=token, computer_id="mac-send", project_id=project,
                           sessions_dir=tmp_path / "sessions", computer_name="box", enc_key=KEY).start()
        assert t.wait_connected(10)
        made.append(t)
        return t

    monkeypatch.setattr(cli, "_transport", transport)

    def stored(project: str = "proj") -> list:
        t = transport(None, project)
        try:
            return t.list_commands(project)
        finally:
            t.stop()

    return stored


def test_send_reports_a_prompt_the_relay_stored(sender, capsys):
    assert cli.main(["send", "proj", "run the tests"]) == 0
    assert "Sent to proj." in capsys.readouterr().out
    assert len(sender()) == 1


def test_send_fails_when_the_relay_refuses_the_prompt(sender, capsys, monkeypatch):
    """The relay answers a command it will not keep with an error frame. `aaw send` printed
    it to stderr and still said "Sent"."""
    monkeypatch.setattr(server, "COMMANDS_OPEN_MAX", 0)
    with pytest.raises(SystemExit) as stop:
        cli.main(["send", "proj", "run the tests"])
    assert stop.value.code == 1
    io = capsys.readouterr()
    assert "Sent to" not in io.out
    assert "not sent" in io.err and "storage quota exceeded" in io.err
    monkeypatch.setattr(server, "COMMANDS_OPEN_MAX", 500)
    assert sender() == []


def test_send_fails_when_the_relay_does_not_answer(sender, capsys, monkeypatch):
    """The socket took the frame and nothing came back: the prompt may be nowhere."""
    def silent(self, frame, timeout=15.0):
        raise TimeoutError("no reply from the relay in 15 s")

    monkeypatch.setattr(RelayTransport, "_request", silent)
    with pytest.raises(SystemExit) as stop:
        cli.main(["send", "proj", "run the tests"])
    assert stop.value.code == 1
    io = capsys.readouterr()
    assert "Sent to" not in io.out and "not sent" in io.err


def test_schedule_fails_when_the_relay_refuses_the_prompt(sender, capsys, monkeypatch):
    monkeypatch.setattr(server, "COMMANDS_OPEN_MAX", 0)
    with pytest.raises(SystemExit) as stop:
        cli.main(["schedule", "proj", "run the tests", "--at", "+10m"])
    assert stop.value.code == 1
    assert "Scheduled for" not in capsys.readouterr().out


def test_a_prompt_the_session_took_already_counts_as_sent(sender, live_relay, tmp_path):  # noqa: F811
    """The session's daemon can take the prompt before the question about it is answered:
    it is then no longer waiting on the relay, and it was not refused either."""
    t = cli._transport(None, "proj")
    try:
        command_id = t.write_command("run the tests")
        t.flush()
        t.mark_command_done(command_id)
        t.flush()
        t.confirm_command(command_id)
    finally:
        t.stop()
    assert sender() == []
