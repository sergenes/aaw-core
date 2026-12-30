"""Muting a session or a whole computer on one phone (0.1.49): that phone is told nothing
from there, its own turns included, and every other phone is told as before. Two people
linked to one computer as owners are one owner to the pause, so the pause cannot do this."""

from __future__ import annotations

import sqlite3

import pytest
from starlette.testclient import TestClient

from aaw_core.relay import server
from aaw_core.relay.server import create_app
from tests.test_relay import RecordingPush, alert, hello_computer, hello_phone, register_phone
from tests.test_relay_pause import prompt_echo, pushed, question
from tests.test_relay_sharing import barrier, command, recv_type, share

FATHER_PUSH, SON_PUSH = "father-push", "son-push"


@pytest.fixture
def relay(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "ACK_WAIT_S", 0.05)
    push = RecordingPush()
    app = create_app(str(tmp_path / "relay.sqlite"), push=push)
    with TestClient(app) as client:
        client.push = push
        client.db = str(tmp_path / "relay.sqlite")
        yield client


def mute(phone, muted: bool | None = True, project_id: str | None = "proj") -> dict:
    """Mute, unmute or read one session; the whole computer with `project_id=None`."""
    frame: dict = {"type": "notify_mute", "req": "nm"}
    if project_id is None:
        frame["computer"] = True
    else:
        frame["project_id"] = project_id
    if muted is not None:
        frame["muted"] = muted
    phone.send_json(frame)
    return recv_type(phone, "notify_mute")


def two_owners(relay, **father_mutes):
    """A computer with two owners' phones, both offline afterwards; the father mutes as asked
    (`session=True`, `computer=True`)."""
    comp = relay.websocket_connect("/v1/ws").__enter__()
    hello_computer(comp)
    register_phone(comp, "ftok")
    register_phone(comp, "stok")
    with relay.websocket_connect("/v1/ws") as father, relay.websocket_connect("/v1/ws") as son:
        hello_phone(father, "ftok", platform="ios", push_token=FATHER_PUSH)
        hello_phone(son, "stok", platform="android", push_token=SON_PUSH)
        if father_mutes.get("session"):
            assert mute(father)["muted"] is True
        if father_mutes.get("computer"):
            assert mute(father, project_id=None) == {"type": "notify_mute", "req": "nm", "muted": True,
                                                     "computer": True}
    return comp


def events(comp, project_id: str, *items: dict) -> None:
    for e in items:
        comp.send_json({"type": "event", "project_id": project_id, "event": e})
    barrier(comp)


def test_a_muted_session_pushes_nothing_to_that_phone_and_the_other_owner_hears_it(relay):
    comp = two_owners(relay, session=True)
    events(comp, "proj", question("q1"), alert("n1"))
    assert pushed(relay) == [(SON_PUSH, "q1"), (SON_PUSH, "n1")]
    relay.push.calls.clear()
    events(comp, "other", alert("n2"))  # another session of the same computer is not muted
    assert sorted(pushed(relay)) == sorted([(FATHER_PUSH, "n2"), (SON_PUSH, "n2")])
    comp.__exit__(None, None, None)


def test_a_mute_covers_the_phones_own_turn_too(relay):
    comp = two_owners(relay, session=True)
    with relay.websocket_connect("/v1/ws") as father:
        hello_phone(father, "ftok")
        father.send_json({"type": "command", "project_id": "proj", "command": command("f1")})
        barrier(father)
    events(comp, "proj", prompt_echo("echo-f1", command_id="f1"), alert("n1"))
    assert pushed(relay) == [(SON_PUSH, "n1")]
    comp.__exit__(None, None, None)


def test_a_muted_computer_pushes_nothing_from_any_session(relay):
    comp = two_owners(relay, computer=True)
    events(comp, "proj", alert("n1"))
    events(comp, "other", question("q2"))
    assert pushed(relay) == [(SON_PUSH, "n1"), (SON_PUSH, "q2")]
    comp.__exit__(None, None, None)


def test_a_muted_phone_that_is_connected_gets_the_event_marked_quiet(relay):
    comp = two_owners(relay, session=True)
    with relay.websocket_connect("/v1/ws") as father, relay.websocket_connect("/v1/ws") as son:
        hello_phone(father, "ftok")
        hello_phone(son, "stok")
        for phone in (father, son):
            phone.send_json({"type": "subscribe", "project_id": "proj"})
            barrier(phone)
        events(comp, "proj", alert("n1"))
        assert recv_type(father, "event")["quiet"] is True
        assert "quiet" not in recv_type(son, "event")
    comp.__exit__(None, None, None)


def test_unmuting_brings_the_pushes_back_and_the_list_says_what_is_muted(relay):
    comp = two_owners(relay, session=True, computer=True)
    with relay.websocket_connect("/v1/ws") as father:
        hello_phone(father, "ftok")
        assert mute(father, project_id="other")["muted"] is True
        father.send_json({"type": "notify_mute", "req": "all"})
        listed = recv_type(father, "notify_mute")
        assert listed["computer"] is True and listed["muted_projects"] == ["other", "proj"]
        assert mute(father, muted=None)["muted"] is True  # read alone
        assert mute(father, muted=False, project_id=None)["muted"] is False
        assert mute(father, muted=False)["muted"] is False
        father.send_json({"type": "notify_mute", "req": "all"})
        listed = recv_type(father, "notify_mute")
        assert listed["computer"] is False and listed["muted_projects"] == ["other"]
    events(comp, "proj", alert("n1"))
    assert sorted(pushed(relay)) == sorted([(FATHER_PUSH, "n1"), (SON_PUSH, "n1")])
    comp.__exit__(None, None, None)


def test_a_guest_mutes_only_its_own_session_and_an_unlink_drops_the_mutes(relay):
    with relay.websocket_connect("/v1/ws") as comp, relay.websocket_connect("/v1/ws") as owner, \
            relay.websocket_connect("/v1/ws") as guest:
        hello_computer(comp)
        register_phone(comp, "ptok")
        hello_phone(owner, "ptok", platform="ios", push_token=FATHER_PUSH)
        share(owner)
        hello_phone(guest, "gtok", platform="android", push_token="guest-push")
        guest.send_json({"type": "notify_mute", "req": "x", "project_id": "other", "muted": True})
        assert recv_type(guest, "error")["message"] == "not allowed for a shared session"
        guest.send_json({"type": "notify_mute", "req": "y", "computer": True, "muted": True})
        assert recv_type(guest, "error")["message"] == "not allowed for a shared session"
        assert mute(guest)["muted"] is True
        guest.send_json({"type": "notify_mute", "req": "all"})
        assert recv_type(guest, "notify_mute")["muted_projects"] == ["proj"]
        for bad in ({"project_id": "proj", "muted": "yes"}, {"computer": False, "muted": True},
                    {"computer": True, "project_id": "proj", "muted": True}, {"muted": True}):
            owner.send_json({"type": "notify_mute", "req": "bad", **bad})
            assert recv_type(owner, "error")["req"] == "bad"
        comp.send_json({"type": "notify_mute", "req": "c", "project_id": "proj", "muted": True})
        barrier(comp)  # a computer's is ignored
        assert mute(owner, project_id=None)["muted"] is True
        for phone in (guest, owner):
            phone.send_json({"type": "forget_phone", "req": "f"})
            recv_type(phone, "forgotten")
    assert sqlite3.connect(relay.db).execute("SELECT COUNT(*) FROM mutes").fetchone()[0] == 0
