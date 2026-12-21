"""The hub: a hook's frames go out through the supervisor's socket and its own come back
(aaw_core.transport.hub). A real relay on a local port, a real supervisor transport, and
the phone simulated by the sync websocket client."""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
import time

import pytest
from test_relay import (  # noqa: F401 - live_relay is the fixture: a relay on a local port
    KEY,
    _phone_connect,
    _poll_until,
    _recv_until,
    live_relay,
)

from aaw_core.config import Settings, save_config
from aaw_core.encryption import decrypt
from aaw_core.hooks import common
from aaw_core.transport import hub
from aaw_core.transport.base import make_command
from aaw_core.transport.relay import RelayTransport, new_token


@pytest.fixture
def box(live_relay, tmp_path):  # noqa: F811
    """A linked computer: its supervisor's transport, a running hub and its settings."""
    state_dir = tmp_path / "state"
    (state_dir / "sessions").mkdir(parents=True)
    token = new_token()
    sup = RelayTransport(relay_url=live_relay, token=token, computer_id="mac-hub", project_id="_supervisor",
                         sessions_dir=state_dir / "sessions", computer_name="box", enc_key=KEY,
                         serves_requests=True, carries_hub=True).start()
    assert sup.wait_connected(10)
    on = {"hub": True}
    the_hub = hub.Hub(state_dir, sup, lambda: on["hub"]).start()
    _poll_until(lambda: hub.alive(state_dir))

    class Box:
        pass

    b = Box()
    b.url, b.state_dir, b.sup, b.hub, b.on, b.token = live_relay, state_dir, sup, the_hub, on, token
    b.client = lambda project="proj": RelayTransport(
        relay_url=live_relay, token=token, computer_id="mac-hub", project_id=project,
        sessions_dir=state_dir / "sessions", computer_name="box", enc_key=KEY,
        hub=hub.HubLink(state_dir, project, port=hub.alive(state_dir)["port"])).start()
    yield b
    the_hub.stop()
    sup.stop(flush_timeout=1)


def test_a_hooks_event_reaches_the_phone_through_the_supervisors_socket(box):
    phone = _phone_connect(box.url, box.sup.register_phone_token())
    phone.send(json.dumps({"type": "subscribe", "project_id": "proj"}))
    hook = box.client()
    try:
        assert hook.wait_connected(0)  # nothing to wait for: no socket of its own
        assert hook._loop is None
        began = time.monotonic()
        eid = hook.write_event("message", {"role": "assistant", "content": "done, 3 files changed"})
        assert hook.flush(0)
        wrote_in = time.monotonic() - began
        got = _recv_until(phone, lambda f: f.get("type") == "event")
        assert got["project_id"] == "proj" and got["event"]["id"] == eid
        assert decrypt(got["event"]["payload"]["content"], KEY) == "done, 3 files changed"
        assert wrote_in < 0.5  # the hook is done when the file is written
        _poll_until(lambda: not hub._frames(hub.hub_dir(box.state_dir) / "outbox"))  # the file went with the frame
        assert box.hub.forwarded >= 1
    finally:
        hook.stop()
    assert not list((hub.hub_dir(box.state_dir) / "clients").iterdir())  # a closed client leaves nothing


def test_a_request_through_the_hub_gets_its_own_reply(box):
    """Two hooks of two sessions ask at once: each reply goes to the one that asked."""
    one, two = box.client("alpha"), box.client("beta")
    try:
        one.update_project(status="running")
        two.update_project(status="waiting")
        assert _poll_until(lambda: one.get_project().get("status")) == "running"
        assert two.get_project()["status"] == "waiting"
        assert set(one.list_projects()) >= {"alpha", "beta"}
    finally:
        one.stop()
        two.stop()


def test_an_answer_from_the_phone_reaches_the_hook_that_waits(box):
    """The approval card: the hook asks, the phone answers, the hook reads it; a hook of
    another session sees nothing of it."""
    phone = _phone_connect(box.url, box.sup.register_phone_token())
    hook, other = box.client("proj"), box.client("elsewhere")
    try:
        hook.send_question("proj", "claude", "Run: rm -rf build?", options=["Yes", "No"])
        qid = hook._question_id
        assert hook.poll_perm_answer_once(qid) is None
        answer = {"id": "ans-1", "type": "answer", "ts": int(time.time() * 1000), "consumed": False,
                  "payload": {"question_id": qid, "answer": "Yes"}}
        phone.send(json.dumps({"type": "command", "project_id": "proj", "command": answer}))
        assert _poll_until(lambda: hook.poll_perm_answer_once(qid)) == "Yes"
        assert other.poll_perm_answer_once(qid) is None
        assert not other._inbox
        # consumed on the relay too: nothing waits for the session any more
        assert _poll_until(lambda: hook.list_commands("proj") == [])
    finally:
        hook.stop()
        other.stop()


def test_what_one_client_writes_for_a_session_reaches_the_others_of_that_session(box):
    """Sockets of one computer hear each other through the relay. Clients of the hub share
    one socket, which the relay never echoes to, so the hub tells them itself."""
    writer, waiter, elsewhere = box.client("proj"), box.client("proj"), box.client("other")
    try:
        writer.send_question("proj", "claude", "Deploy?", options=["Yes", "No"])
        waiter._question_id = qid = writer._question_id
        assert waiter.poll_perm_answer_once(qid) is None
        writer.write_answer(qid, "Yes")  # as `aaw answer` does
        assert _poll_until(lambda: waiter.poll_perm_answer_once(qid)) == "Yes"
        assert not writer._inbox and not elsewhere._inbox
    finally:
        for t in (writer, waiter, elsewhere):
            t.stop()


def test_what_waited_before_the_hook_started_is_fetched_on_the_first_look(box):
    """A socket of its own is sent every waiting command on connect; through the hub the
    first look at the inbox asks for them."""
    phone = _phone_connect(box.url, box.sup.register_phone_token())
    cmd = make_command("run the tests", KEY, source="phone")
    phone.send(json.dumps({"type": "command", "project_id": "proj", "command": cmd}))
    _poll_until(lambda: box.sup.list_commands("proj"))
    hook = box.client()
    try:
        assert not hook._inbox_req  # no frame spent until somebody looks
        delivered = _poll_until(hook.poll_commands)
        assert delivered[0]["id"] == cmd["id"] and delivered[0]["payload"]["args"] == "run the tests"
    finally:
        hook.stop()


def test_frames_written_while_the_relay_is_away_wait_on_disk_in_order(box, tmp_path):
    """The supervisor's socket is gone: the hook is done anyway, and a new hub (a restarted
    supervisor) sends what the files hold, oldest first."""
    box.hub.stop()
    box.sup.stop(flush_timeout=1)
    link = hub.HubLink(box.state_dir, "proj")
    for n in range(5):
        link.send({"type": "state", "project_id": "proj", "fields": {"n": n, "status": f"s{n}"}})
    link.close()
    outbox = hub.hub_dir(box.state_dir) / "outbox"
    assert len(hub._frames(outbox)) == 5

    sup = RelayTransport(relay_url=box.url, token=box.token, computer_id="mac-hub", project_id="_supervisor",
                         sessions_dir=box.state_dir / "sessions", computer_name="box", enc_key=KEY).start()
    again = hub.Hub(box.state_dir, sup, lambda: True).start()
    try:
        assert sup.wait_connected(10)
        _poll_until(lambda: not hub._frames(outbox))
        assert _poll_until(lambda: sup.list_projects().get("proj", {}).get("status") == "s4")  # the last write won
    finally:
        again.stop()
        sup.stop(flush_timeout=1)


def test_a_file_that_left_between_the_listing_and_the_read_is_not_called_dropped(box, monkeypatch):
    """The socket's callback removes a file the moment its frame has gone, and the hub may
    have listed it just before: that is a frame sent, not a frame lost."""
    lines = []
    box.hub._log = lines.append
    box.hub.stop()
    outbox = hub.hub_dir(box.state_dir) / "outbox"
    gone = outbox / "00000000000000000001-1-aa-000001.json"
    bad = outbox / "00000000000000000002-1-aa-000002.json"
    bad.write_text("not json")
    monkeypatch.setattr(hub, "_frames", lambda folder: [gone, bad])
    box.hub.forward()
    assert lines == [f"hub: dropped an unreadable frame ({bad.name})"]
    assert not bad.exists() and not box.hub._in_flight


def test_the_hub_paces_itself_under_the_relays_frame_budget(box, monkeypatch):
    """The relay closes a socket that sends more than its budget in a minute, and that
    socket is now the whole computer's: a burst leaves at the allowed rate, the rest waits."""
    monkeypatch.setattr(hub, "FORWARD_BURST", 10)
    monkeypatch.setattr(hub, "FORWARD_PER_MINUTE", 60)
    box.sup.frames_per_minute = 0  # an older relay: no budget named, the careful default applies
    box.hub._tokens = 10.0
    link = hub.HubLink(box.state_dir, "proj")
    before = box.hub.forwarded
    for n in range(40):
        link.send({"type": "state", "project_id": "proj", "fields": {"n": n}})
    time.sleep(1.2)
    sent = box.hub.forwarded - before
    assert 10 <= sent <= 13  # the burst, then one a second
    assert len(hub._frames(hub.hub_dir(box.state_dir) / "outbox")) == 40 - sent
    assert box.sup.connected.is_set()
    link.close()


def test_the_setting_takes_effect_without_a_restart_and_the_outbox_is_emptied_first(box):
    link = hub.HubLink(box.state_dir, "proj")
    box.on["hub"] = False
    link.send({"type": "state", "project_id": "proj", "fields": {"status": "late"}})
    link.close()  # a hub that is closing waits for the clients that live
    _poll_until(lambda: hub.alive(box.state_dir) is None, timeout=8)
    assert not hub._frames(hub.hub_dir(box.state_dir) / "outbox")  # sent before the hub went quiet
    assert hub.usable(box.state_dir) is None
    box.on["hub"] = True
    _poll_until(lambda: hub.alive(box.state_dir), timeout=8)


def test_a_client_that_died_is_cleaned_up_and_a_living_one_is_kept(box):
    dead = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True,
                          check=True)
    gone = hub.hub_dir(box.state_dir) / "clients" / "gone"
    gone.mkdir(parents=True)
    (gone / "meta.json").write_text(json.dumps({"project_id": "proj", "pid": int(dead.stdout)}))
    living = hub.HubLink(box.state_dir, "proj")
    box.hub.reap()
    assert not gone.exists() and living._dir.exists()
    living.close()


# ── session daemons: long-lived clients ─────────────────────────────────────


def test_a_daemon_through_the_hub_gets_a_prompt_from_the_phone_and_marks_it_done(box):
    phone = _phone_connect(box.url, box.sup.register_phone_token())
    daemon = box.client("proj")
    try:
        assert daemon.poll_commands() == []
        cmd = make_command("run the tests", KEY, source="phone")
        phone.send(json.dumps({"type": "command", "project_id": "proj", "command": cmd}))
        delivered = _poll_until(daemon.poll_commands)
        assert delivered[0]["payload"]["args"] == "run the tests"
        daemon.mark_command_done(cmd["id"])
        upd = _recv_until(phone, lambda f: f.get("type") == "command_update" and f["command_id"] == cmd["id"])
        assert upd["fields"]["consumed"] is True
        phone.send(json.dumps({"type": "project_delete", "project_id": "proj"}))  # the phone removes the session
        assert daemon.delete_requested.wait(5)
    finally:
        daemon.stop()


def test_an_idle_client_sleeps_and_is_woken_for_a_frame_and_for_the_end(box, monkeypatch):
    """A daemon lives for days: it must not look at its folder thirty times a second. The
    hub wakes it when a frame arrives, and stop() wakes it to end."""
    monkeypatch.setattr(hub, "CLIENT_POLL_S", 30.0)
    monkeypatch.setattr(hub, "WATCH_S", 30.0)
    phone = _phone_connect(box.url, box.sup.register_phone_token())
    daemon = box.client("proj")
    try:
        time.sleep(0.3)  # asleep in its wait by now
        cmd = make_command("wake up", KEY, source="phone")
        began = time.monotonic()
        phone.send(json.dumps({"type": "command", "project_id": "proj", "command": cmd}))
        _poll_until(lambda: cmd["id"] in daemon._inbox, timeout=3)
        assert time.monotonic() - began < 1.0
    finally:
        began = time.monotonic()
        daemon.stop()
        assert time.monotonic() - began < 1.0


def test_a_daemon_opens_its_own_socket_when_the_supervisor_is_gone_and_sends_what_waited_first(box, monkeypatch):
    """The supervisor died and nobody started it again. What the daemon wrote meanwhile
    leaves on its own socket, in the order it was written, and prompts reach it again."""
    monkeypatch.setattr(hub, "LOST_S", 1.0)
    monkeypatch.setattr(hub, "WATCH_S", 0.2)
    phone = _phone_connect(box.url, box.sup.register_phone_token())
    daemon = box.client("proj")
    try:
        daemon.update_project(status="running")
        _poll_until(lambda: box.sup.list_projects().get("proj", {}).get("status") == "running")
        box.hub.stop()  # no heartbeat from here
        for n in range(4):
            daemon.update_project(status=f"s{n}", n=n)
        assert len(hub._frames(hub.hub_dir(box.state_dir) / "outbox")) == 4  # nobody sends them
        _poll_until(lambda: daemon._hub is None and daemon.connected.is_set(), timeout=10)
        assert not hub._frames(hub.hub_dir(box.state_dir) / "outbox")  # taken back
        assert _poll_until(lambda: daemon.get_project().get("status") == "s3")
        assert daemon.get_project()["n"] == 3
        cmd = make_command("still there?", KEY, source="phone")
        phone.send(json.dumps({"type": "command", "project_id": "proj", "command": cmd}))
        assert _poll_until(daemon.poll_commands)[0]["id"] == cmd["id"]
    finally:
        daemon.stop()
    assert not list((hub.hub_dir(box.state_dir) / "clients").iterdir())


def test_turning_the_setting_off_moves_a_daemon_to_its_own_socket_and_then_the_hub_closes(box, monkeypatch):
    monkeypatch.setattr(hub, "WATCH_S", 0.2)
    daemon = box.client("proj")
    try:
        daemon.update_project(status="before")
        box.on["hub"] = False
        _poll_until(lambda: daemon._hub is None and daemon.connected.is_set(), timeout=10)
        daemon.update_project(status="after")
        assert _poll_until(lambda: daemon.get_project().get("status") == "after")
        _poll_until(lambda: hub.alive(box.state_dir) is None, timeout=10)  # everyone left: the hub is off
        assert not hub._frames(hub.hub_dir(box.state_dir) / "outbox")
    finally:
        daemon.stop()


def test_a_hub_that_is_closing_waits_for_its_clients(box):
    daemon = box.client("proj")  # WATCH_S is 2 s: it has not looked yet
    try:
        box.on["hub"] = False
        _poll_until(lambda: (hub.alive(box.state_dir) or {}).get("closing"), timeout=8)
        assert hub.usable(box.state_dir) is None  # nobody new comes in
        daemon.update_project(status="late")
        assert _poll_until(lambda: box.sup.list_projects().get("proj", {}).get("status") == "late")
    finally:
        daemon.stop()
    _poll_until(lambda: hub.alive(box.state_dir) is None, timeout=10)


def test_the_supervisor_is_told_when_the_setting_changes_but_not_at_the_start(box):
    seen = []
    box.hub.on_change = seen.append
    time.sleep(0.6)
    assert seen == []
    box.on["hub"] = False
    _poll_until(lambda: seen == [False], timeout=8)
    box.on["hub"] = True
    _poll_until(lambda: seen == [False, True], timeout=12)


def test_the_relay_grants_a_hub_socket_a_larger_frame_budget_and_says_so(box):
    from aaw_core.relay import server

    assert box.sup.frames_per_minute == server.HUB_FRAMES_PER_MINUTE
    assert box.hub._per_minute() == int(server.HUB_FRAMES_PER_MINUTE * hub.FORWARD_SHARE)
    plain = RelayTransport(relay_url=box.url, token=box.token, computer_id="mac-hub", project_id="p2",
                           sessions_dir=box.state_dir / "sessions", computer_name="box", enc_key=KEY).start()
    try:
        assert plain.wait_connected(10)
        assert plain.frames_per_minute == 0  # its welcome is what it always was
    finally:
        plain.stop(flush_timeout=1)
    box.sup.frames_per_minute = 0  # an older relay names no budget
    assert box.hub._per_minute() == hub.FORWARD_PER_MINUTE


def test_a_daemon_uses_the_hub_when_it_is_on_and_its_own_socket_when_not(box, linked, monkeypatch):
    from aaw_core import daemon as daemon_mod

    through = daemon_mod.build_transport(linked, "proj")
    try:
        assert through._hub is not None and through.announces_name is False
    finally:
        through.stop()
    own = daemon_mod.build_transport(dataclasses.replace(linked, hub=False), "proj")
    try:
        assert own._hub is None and own.wait_connected(10)
    finally:
        own.stop(flush_timeout=1)


# ── which path a hook takes ─────────────────────────────────────────────────


@pytest.fixture
def linked(box, monkeypatch):
    """Settings of a linked computer whose supervisor runs the hub of `box`."""
    monkeypatch.setenv("AAW_STATE_DIR", str(box.state_dir))
    settings = Settings(state_dir=box.state_dir, relay_url=box.url, computer_name="box", keep_awake=False, hub=True)
    settings.host_file.write_text(json.dumps({"computer_id": "mac-hub", "token": box.token, "computer_name": "box"}))
    settings.session_key_file.write_text(KEY)
    return settings


def test_a_hook_uses_the_hub_when_it_is_on_and_forwarding(box, linked):
    transport = common.open_transport(linked, "proj")
    try:
        assert transport._hub is not None and transport._loop is None
    finally:
        transport.stop()


def test_a_hook_opens_its_own_socket_when_the_setting_is_off(box, linked):
    off = dataclasses.replace(linked, hub=False)
    transport = common.open_transport(off, "proj")
    try:
        assert transport._hub is None and transport.connected.is_set()
    finally:
        transport.stop()


def test_a_hook_opens_its_own_socket_when_no_supervisor_forwards(box, linked):
    """The fallback: a supervisor that stopped, or one whose heartbeat is old, costs no event."""
    box.hub.stop()
    assert hub.usable(box.state_dir) is None
    transport = common.open_transport(linked, "proj")
    try:
        assert transport._hub is None and transport.connected.is_set()
    finally:
        transport.stop()


def test_an_old_heartbeat_or_a_long_queue_is_not_usable(tmp_path):
    root = hub.hub_dir(tmp_path)
    root.mkdir()
    beat = root / "alive"
    beat.write_text(json.dumps({"pid": os.getpid(), "port": 0, "waiting": 0}))
    assert hub.usable(tmp_path)
    beat.write_text(json.dumps({"pid": os.getpid(), "port": 0, "waiting": hub.WAITING_MAX}))
    assert hub.usable(tmp_path) is None  # far behind: do not add to it
    beat.write_text(json.dumps({"pid": os.getpid(), "port": 0, "waiting": 0}))
    old = time.time() - hub.ALIVE_FRESH_S - 1
    os.utime(beat, (old, old))
    began = time.monotonic()
    assert hub.usable(tmp_path) is None
    assert time.monotonic() - began >= hub.ALIVE_WAIT_S  # a computer just woken gets a moment
    beat.write_text(json.dumps({"pid": 0, "port": 0}))
    assert hub.alive(tmp_path) is None  # pid 0 is nobody, not "our process group"


def test_the_socket_modules_are_not_loaded_for_a_hook_that_uses_the_hub():
    """asyncio and websockets are 90 ms of imports; a hook through the hub needs neither."""
    code = ("import sys; import aaw_core.transport.relay as r; "
            "print(int('asyncio' in sys.modules), int('websockets' in sys.modules)); "
            "r.websockets; print(int('websockets' in sys.modules))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.split()
    assert out == ["0", "0", "1"]


def test_the_switch_is_the_users_and_is_kept_in_the_config(tmp_path, monkeypatch, capsys):
    from aaw_core.config import load_settings
    from aaw_core.host import cli

    monkeypatch.setenv("AAW_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("AAW_PROJECT", raising=False)
    monkeypatch.delenv("AAW_HUB", raising=False)
    assert load_settings().hub is False  # off unless asked for
    save_config(tmp_path, relay_url="ws://127.0.0.1:1/v1/ws")
    monkeypatch.setattr(sys, "argv", ["aaw", "hub", "on"])
    cli.main()
    assert load_settings().hub is True
    monkeypatch.setattr(sys, "argv", ["aaw", "hub", "--json"])
    cli.main()
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {
        "hub": True, "forwarding": False, "waiting": 0, "forwarded": 0, "per_minute": 0}
    monkeypatch.setenv("AAW_PROJECT", "proj")  # an agent inside a session
    monkeypatch.setattr(sys, "argv", ["aaw", "hub", "off"])
    with pytest.raises(SystemExit):
        cli.main()
    assert load_settings().hub is True
