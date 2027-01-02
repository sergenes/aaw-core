"""End to end on this machine: a real relay, the real daemon as a subprocess, a real tmux
session running a fake agent, and a simulated phone. Skipped where tmux is missing.

The fake agent is a shell loop that echoes what it is told, so the test proves the host
pipeline (session start, daemon registration, a phone prompt typed into the pane and
echoed to the feed, stop detection) without depending on a real agent's UI."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import pytest
from test_relay import _phone_connect, _poll_until, _recv_until, live_relay  # noqa: F401 (fixture)

from aaw_core import daemon
from aaw_core.config import load_settings
from aaw_core.encryption import decrypt, load_or_create_key
from aaw_core.hooks.common import tmux_session
from aaw_core.host import sessions, tmux
from aaw_core.host.identity import load_or_create_identity
from aaw_core.transport.base import make_command
from aaw_core.transport.relay import RelayTransport

pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is not installed")

FAKE_AGENT = """#!/usr/bin/env bash
echo "fake claude ready"
while IFS= read -r line; do
  echo "you said: $line"
  [ "$line" = "/exit" ] && exit 0
done
"""
SESSION_ID = "e2e"


@pytest.fixture
def host(tmp_path, monkeypatch, live_relay):  # noqa: F811 - the imported fixture
    # A private tmux server (short socket path: macOS caps it at 104 bytes) so the test
    # never touches the user's own sessions.
    tmux_dir = tempfile.mkdtemp(prefix="aaw-e2e-", dir="/tmp")
    monkeypatch.setenv("TMUX_TMPDIR", tmux_dir)
    monkeypatch.delenv("TMUX", raising=False)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "claude"
    fake.write_text(FAKE_AGENT, encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(tmp_path))  # an empty ~/.claude: no --continue
    monkeypatch.setenv("AAW_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("AAW_RELAY_URL", live_relay)
    monkeypatch.setenv("AAW_KEEP_AWAKE", "false")
    settings = load_settings()
    settings.state_dir.mkdir()
    ident = load_or_create_identity(settings)
    key = load_or_create_key(settings.session_key_file)
    settings.enabled_flag.write_text("1", encoding="utf-8")
    project = tmp_path / "proj"
    project.mkdir()
    try:
        yield settings, ident, key, project, live_relay
    finally:
        tmux.tmux_run(["kill-session", "-t", tmux_session(SESSION_ID)], capture_output=True)
        sessions.stop_daemon(settings, SESSION_ID, grace=0.5)
        tmux.tmux_run(["kill-server"], capture_output=True)
        shutil.rmtree(tmux_dir, ignore_errors=True)


def test_session_bridges_prompts_and_reports_stop(host):
    settings, ident, key, project, relay_url = host
    lines = sessions.start_session(settings, project, SESSION_ID, "claude")
    assert any("daemon started" in ln for ln in lines), lines
    session = tmux_session(SESSION_ID)
    assert tmux.has_session(session)
    assert sessions.session_agent(SESSION_ID) == "claude"
    assert _poll_until(lambda: "fake claude ready" in tmux.visible_pane(session), timeout=15)

    reader = RelayTransport(relay_url=relay_url, token=ident.token, computer_id=ident.computer_id,
                            project_id="_test", sessions_dir=settings.sessions_dir, enc_key=key).start()
    try:
        assert reader.wait_connected(10)

        # the daemon registers the project on the relay, with its path encrypted
        def registered():
            doc = reader.list_projects().get(SESSION_ID) or {}
            return doc if doc.get("status") in ("running", "idle") and doc.get("project_path") else None
        doc = _poll_until(registered, timeout=30)
        assert doc["agent"] == "claude"
        assert decrypt(doc["project_path"], key) == str(project)
        assert sessions.daemon_pid(settings, SESSION_ID)

        # a prompt from the phone is typed into the pane, consumed, and echoed to the feed
        phone = _phone_connect(relay_url, reader.register_phone_token())
        phone.send(json.dumps({"type": "subscribe", "project_id": SESSION_ID}))
        cmd = make_command("hello from the phone", key, source="phone")
        phone.send(json.dumps({"type": "command", "project_id": SESSION_ID, "command": cmd}))
        assert _poll_until(lambda: "you said: hello from the phone" in tmux.visible_pane(session), timeout=30)
        # the daemon echoes the prompt to the feed first, then marks the command consumed
        ev = _recv_until(phone, lambda f: f.get("type") == "event" and f["event"]["type"] == "message", timeout=30)
        assert decrypt(ev["event"]["payload"]["content"], key) == "hello from the phone"
        upd = _recv_until(phone, lambda f: f.get("type") == "command_update" and f["command_id"] == cmd["id"],
                          timeout=30)
        assert upd["fields"]["consumed"] is True
        local = (settings.sessions_dir / f"{SESSION_ID}.jsonl").read_text(encoding="utf-8")
        assert '"content": "hello from the phone"' in local  # plaintext stays on the computer

        # the agent goes away: the daemon writes "stopped" on its own and exits
        tmux.tmux_run(["kill-session", "-t", session], capture_output=True)
        assert _poll_until(lambda: (reader.list_projects().get(SESSION_ID) or {}).get("status") == "stopped",
                           timeout=45)
        assert _poll_until(lambda: sessions.daemon_pid(settings, SESSION_ID) is None, timeout=30)
        phone.close()
    finally:
        reader.stop(flush_timeout=0)


def test_a_prompt_sent_during_the_stopped_gap_lands_on_restart(host):
    """The 2026-09-29 incident: /exit killed the session, a phone prompt arrived in the
    gap before the user restarted, and the restarted session never saw it. The feed said
    sent; the terminal said nothing. A prompt sent while no daemon is alive must land
    exactly once in the next session for that folder (the relay replays unconsumed
    commands to every new computer connection)."""
    settings, ident, key, project, relay_url = host
    sessions.start_session(settings, project, SESSION_ID, "claude")
    session = tmux_session(SESSION_ID)
    assert _poll_until(lambda: "fake claude ready" in tmux.visible_pane(session), timeout=15)

    reader = RelayTransport(relay_url=relay_url, token=ident.token, computer_id=ident.computer_id,
                            project_id="_test", sessions_dir=settings.sessions_dir, enc_key=key).start()
    try:
        assert reader.wait_connected(10)
        assert _poll_until(lambda: (reader.list_projects().get(SESSION_ID) or {}).get("status")
                           in ("running", "idle"), timeout=30)

        # the session dies and its daemon exits: the gap begins
        tmux.tmux_run(["kill-session", "-t", session], capture_output=True)
        assert _poll_until(lambda: (reader.list_projects().get(SESSION_ID) or {}).get("status") == "stopped",
                           timeout=45)
        assert _poll_until(lambda: sessions.daemon_pid(settings, SESSION_ID) is None, timeout=30)

        # a prompt arrives while nothing is alive to deliver it
        phone = _phone_connect(relay_url, reader.register_phone_token())
        cmd = make_command("missed while stopped", key, source="phone")
        phone.send(json.dumps({"type": "command", "project_id": SESSION_ID, "command": cmd}))

        def stored_unconsumed():
            docs = reader.list_commands(SESSION_ID)
            return any(d.get("id") == cmd["id"] and not d.get("consumed") for d in docs)
        assert _poll_until(stored_unconsumed, timeout=15)

        # the user restarts the session: the prompt must land exactly once
        sessions.start_session(settings, project, SESSION_ID, "claude")
        assert _poll_until(lambda: "fake claude ready" in tmux.visible_pane(session), timeout=15)
        assert _poll_until(lambda: tmux.visible_pane(session).count("you said: missed while stopped") == 1,
                           timeout=30)

        def consumed():
            docs = reader.list_commands(SESSION_ID)
            return all(d.get("consumed") for d in docs if d.get("id") == cmd["id"])
        assert _poll_until(consumed, timeout=30)

        # a prompt that waited past the cap is dropped with a feed notice, not typed:
        # same gap, but the command's ts says it has been waiting over STALE_COMMAND_S
        from aaw_core.daemon import STALE_COMMAND_S
        from aaw_core.transport.base import now_ms
        tmux.tmux_run(["kill-session", "-t", session], capture_output=True)
        assert _poll_until(lambda: sessions.daemon_pid(settings, SESSION_ID) is None, timeout=30)
        old = make_command("too late to matter", key, source="phone")
        old["ts"] = now_ms() - (STALE_COMMAND_S + 120) * 1000
        phone.send(json.dumps({"type": "command", "project_id": SESSION_ID, "command": old}))
        assert _poll_until(lambda: any(d.get("id") == old["id"] for d in reader.list_commands(SESSION_ID)),
                           timeout=15)
        phone.send(json.dumps({"type": "subscribe", "project_id": SESSION_ID}))
        sessions.start_session(settings, project, SESSION_ID, "claude")
        assert _poll_until(lambda: "fake claude ready" in tmux.visible_pane(session), timeout=15)
        notice = _recv_until(phone, lambda f: f.get("type") == "event" and f["event"]["type"] == "notification"
                             and "Not delivered" in decrypt(f["event"]["payload"]["message"], key), timeout=30)
        assert "too late to matter" in decrypt(notice["event"]["payload"]["message"], key)
        assert "you said: too late to matter" not in tmux.visible_pane(session)
        assert _poll_until(lambda: all(d.get("consumed") for d in reader.list_commands(SESSION_ID)
                                       if d.get("id") == old["id"]), timeout=30)
        phone.close()
    finally:
        reader.stop(flush_timeout=0)


MENU_THEN_PROMPT_AGENT = r"""#!/usr/bin/env bash
echo "fake claude ready"
read -r line
printf '\033[2J\033[H'
printf '⏺ Bash(git commit -m "earlier work")\n  ⎿  Done\n✻ Brewed for 9s\n❯ /model\n'
printf '────────────────────────────────────────\n  Select model\n'
printf '  Switch between Claude models. Your pick becomes the default for new sessions.\n\n'
printf '  ❯ 1. Default (recommended)  Opus 5.5\n    2. Fable 5.1              For your toughest challenges\n'
printf '    3. Sonnet 5.5             Most efficient for simpler tasks\n\n'
printf '  Enter to set as default · s to use this session only · Esc to cancel\n'
read -r line
# One write: the model menu is replaced by a tool approval between two daemon polls,
# so the daemon never sees a pane without a menu (the 2026-10-23 stuck card).
printf '\033[2J\033[H⏺ Bash(touch hello.txt)\n  ⎿  Waiting…\n────────────────────────────────────────\n Bash command\n touch hello.txt\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n Esc to cancel · Tab to amend\n'
read -r -n1 key  # Claude takes the answer as a single keypress
echo "you said: $key"
while IFS= read -r line; do echo "you said: $line"; done
"""


def test_a_menu_replaced_by_an_auto_approved_prompt_leaves_no_card(host):
    """2026-10-23: /model opened mid-turn reached the phone as a "permission prompt" titled
    with the agent's last git command, and when the next tool approval replaced it and
    auto-approve answered that, the model card stayed on the phone until the turn ended.
    The menu must arrive as a choice titled by its header, and the card must clear when
    the menu it belongs to is replaced."""
    settings, ident, key, project, relay_url = host
    fake = shutil.which("claude")
    with open(fake, "w", encoding="utf-8") as f:
        f.write(MENU_THEN_PROMPT_AGENT)
    settings.mobile_mode_file.write_text("manual", encoding="utf-8")
    sessions.start_session(settings, project, SESSION_ID, "claude")
    session = tmux_session(SESSION_ID)
    assert _poll_until(lambda: "fake claude ready" in tmux.visible_pane(session), timeout=15)

    reader = RelayTransport(relay_url=relay_url, token=ident.token, computer_id=ident.computer_id,
                            project_id="_test", sessions_dir=settings.sessions_dir, enc_key=key).start()
    try:
        assert reader.wait_connected(10)
        assert _poll_until(lambda: (reader.list_projects().get(SESSION_ID) or {}).get("status")
                           in ("running", "idle"), timeout=30)
        phone = _phone_connect(relay_url, reader.register_phone_token())
        phone.send(json.dumps({"type": "subscribe", "project_id": SESSION_ID}))
        phone.send(json.dumps({"type": "state", "project_id": SESSION_ID, "fields": {"auto_approve": True}}))
        assert _poll_until(lambda: (reader.list_projects().get(SESSION_ID) or {}).get("auto_approve"), timeout=15)

        # the user opens /model: a choice card titled by the menu, never auto-answered
        tmux.send_keys(session, "go", "Enter")
        ev = _recv_until(phone, lambda f: f.get("type") == "event" and f["event"]["type"] == "question",
                         timeout=30)
        payload = ev["event"]["payload"]
        assert payload["kind"] == "choice"
        assert decrypt(payload["question"], key) == "Select model"
        card = ev["event"]["id"]
        assert _poll_until(lambda: (reader.list_projects().get(SESSION_ID) or {}).get("pending_question_id")
                           == card, timeout=15)
        assert "you said" not in tmux.visible_pane(session)  # no key went into the menu

        # the menu gives way to a Yes/No approval in one screen write; auto-approve answers it
        tmux.send_keys(session, "next", "Enter")
        assert _poll_until(lambda: "you said: 1" in tmux.visible_pane(session), timeout=30)
        assert _poll_until(lambda: not (reader.list_projects().get(SESSION_ID) or {}).get("pending_question_id"),
                           timeout=15)
        phone.close()
    finally:
        reader.stop(flush_timeout=0)


# Claude Code 2.1.312 during an API retry: Enter queues the prompt and the input box shows
# a placeholder until the turn frees up (captured 2026-10-28 against a dead API address).
RETRY_QUEUE_AGENT = r"""#!/usr/bin/env bash
RULE=$(printf '─%.0s' $(seq 1 60))
echo "fake claude ready"
printf '\033[2J\033[H❯ say hi\n✻ Unable to connect to API (EPROTO) · Retrying in 9s · attempt 3/10\n%s\n❯ \n%s\n' "$RULE" "$RULE"
read -r line
printf '\033[2J\033[H❯ say hi\n❯ %s\n  ctrl+x ctrl+s to send now\n' "$line"
printf '✻ Unable to connect to API (EPROTO) · Retrying in 8s · attempt 3/10\n%s\n❯ Press up to edit queued messages\n%s\n' "$RULE" "$RULE"
while IFS= read -r more; do :; done
"""


def test_a_prompt_sent_during_an_api_retry_is_delivered_not_reported_lost(host):
    """2026-10-26: Claude was retrying its API, every phone prompt was queued by Claude
    and later ran, yet each one also got "Your message did not reach the session": the
    daemon read the queued-prompt placeholder as text left in the input box. A queued
    prompt is delivered: echoed to the feed once, and no undelivered notice."""
    settings, ident, key, project, relay_url = host
    with open(shutil.which("claude"), "w", encoding="utf-8") as f:
        f.write(RETRY_QUEUE_AGENT)
    sessions.start_session(settings, project, SESSION_ID, "claude")
    session = tmux_session(SESSION_ID)
    assert _poll_until(lambda: "Retrying in 9s" in tmux.visible_pane(session), timeout=15)

    reader = RelayTransport(relay_url=relay_url, token=ident.token, computer_id=ident.computer_id,
                            project_id="_test", sessions_dir=settings.sessions_dir, enc_key=key).start()
    try:
        assert reader.wait_connected(10)
        assert _poll_until(lambda: (reader.list_projects().get(SESSION_ID) or {}).get("status")
                           in ("running", "idle"), timeout=30)
        phone = _phone_connect(relay_url, reader.register_phone_token())
        phone.send(json.dumps({"type": "subscribe", "project_id": SESSION_ID}))
        cmd = make_command("Status", key, source="phone")
        phone.send(json.dumps({"type": "command", "project_id": SESSION_ID, "command": cmd}))
        assert _poll_until(lambda: "Press up to edit queued messages" in tmux.visible_pane(session), timeout=30)
        ev = _recv_until(phone, lambda f: f.get("type") == "event" and f["event"]["type"] == "message"
                         and f["event"]["payload"].get("role") == "user", timeout=30)
        assert decrypt(ev["event"]["payload"]["content"], key) == "Status"
        # the old code re-sent Enter five times (about 8 s) before reporting it lost
        time.sleep(10)
        local = (settings.sessions_dir / f"{SESSION_ID}.jsonl").read_text(encoding="utf-8")
        assert "did not reach" not in local
        assert '"content": "Status"' in local
        phone.close()
    finally:
        reader.stop(flush_timeout=0)


# Claude Code 2.1.312 with an expired login: the turn ends at once with a ⏺ reply, and
# Claude runs its StopFailure hook (not Stop) with the error named in the payload.
STOP_FAILURE_AGENT = r"""#!/usr/bin/env bash
echo "fake claude ready"
while IFS= read -r line; do
  printf '❯ %s\n⏺ Please run /login · API Error: 401 Invalid bearer token\n' "$line"
  printf '{"hook_event_name": "StopFailure", "error": "authentication_failed", "last_assistant_message": "Please run /login · API Error: 401 Invalid bearer token"}' \
    | "__PYTHON__" -m aaw_core.hooks.on_stop_failure
done
"""


def test_a_turn_that_dies_on_an_expired_login_tells_the_phone_once(host):
    """2026-10-26: Claude's login expired and every phone prompt got "Login expired ·
    Please run /login" in the pane while the phone heard nothing, because Claude reports
    an API error through StopFailure, which nothing listened to. The phone must get one
    push saying to sign in again, and each failed prompt still shows in the feed."""
    settings, ident, key, project, relay_url = host
    with open(shutil.which("claude"), "w", encoding="utf-8") as f:
        f.write(STOP_FAILURE_AGENT.replace("__PYTHON__", sys.executable))
    sessions.start_session(settings, project, SESSION_ID, "claude")
    session = tmux_session(SESSION_ID)
    assert _poll_until(lambda: "fake claude ready" in tmux.visible_pane(session), timeout=15)

    reader = RelayTransport(relay_url=relay_url, token=ident.token, computer_id=ident.computer_id,
                            project_id="_test", sessions_dir=settings.sessions_dir, enc_key=key).start()
    try:
        assert reader.wait_connected(10)
        assert _poll_until(lambda: (reader.list_projects().get(SESSION_ID) or {}).get("status")
                           in ("running", "idle"), timeout=30)
        phone = _phone_connect(relay_url, reader.register_phone_token())
        phone.send(json.dumps({"type": "subscribe", "project_id": SESSION_ID}))
        for n, text in enumerate(("Hey", "Status"), start=1):
            cmd = make_command(text, key, source="phone")
            phone.send(json.dumps({"type": "command", "project_id": SESSION_ID, "command": cmd}))
            assert _poll_until(lambda n=n: tmux.visible_pane(session).count("401 Invalid bearer token") == n,
                               timeout=30)
        log = settings.sessions_dir / f"{SESSION_ID}.jsonl"
        assert _poll_until(lambda: log.read_text(encoding="utf-8").count("sign back in") >= 3, timeout=30)
        events = [json.loads(ln) for ln in log.read_text(encoding="utf-8").splitlines()]
        pushes = [e for e in events if e["type"] == "notification" and "sign back in" in e["message"]]
        feed = [e for e in events if e["type"] == "message" and "sign back in" in e.get("content", "")]
        assert len(pushes) == 1 and pushes[0]["level"] == "error"
        assert len(feed) == 2 and all("⏺" not in e["content"] for e in feed)
        phone.close()
    finally:
        reader.stop(flush_timeout=0)


def test_a_guest_of_a_shared_session_is_named_and_fenced(host):
    """0.1.16, both halves of sharing end to end: the owner's phone invites a guest, the
    guest's prompt reaches the agent behind a note of who wrote it and the feed names
    them, and the guest's file requests see the session's folder and nothing above it."""
    import base64
    import hashlib
    import threading

    from aaw_core.encryption import encrypt
    from aaw_core.host.supervisor import Supervisor

    settings, _ident, key, project, relay_url = host
    (project / "notes.md").write_text("shared notes", encoding="utf-8")
    (project.parent / "private.md").write_text("the owner's", encoding="utf-8")
    sessions.start_session(settings, project, SESSION_ID, "claude")
    session = tmux_session(SESSION_ID)
    assert _poll_until(lambda: "fake claude ready" in tmux.visible_pane(session), timeout=15)

    sup = Supervisor(settings)
    assert sup.connect() and sup.transport.wait_connected(10)
    threading.Thread(target=sup._serve_loop, daemon=True).start()
    try:
        assert _poll_until(lambda: (sup.transport.list_projects().get(SESSION_ID) or {}).get("project_path"),
                           timeout=30)
        owner = _phone_connect(relay_url, sup.transport.register_phone_token())
        owner.send(json.dumps({"type": "subscribe", "project_id": SESSION_ID}))
        owner.send(json.dumps({"type": "share", "req": "s", "project_id": SESSION_ID, "guest_token": "guest-token",
                               "label_enc": encrypt("Anna", key)}))
        share_id = _recv_until(owner, lambda f: f.get("type") == "shares")["shares"][0]["id"]
        assert share_id == hashlib.sha256(b"guest-token").hexdigest()[:16]  # a guest can tell which is its own
        guest = _phone_connect(relay_url, "guest-token")

        def message_on_owner():
            return _recv_until(owner, lambda f: f.get("type") == "event" and f["event"]["type"] == "message",
                               timeout=30)["event"]["payload"]

        # the guest's prompt: the agent reads who wrote it, the feed shows the text and the name
        guest.send(json.dumps({"type": "command", "project_id": SESSION_ID,
                               "command": make_command("fix the test", key, source="phone")}))
        assert _poll_until(lambda: "you said: [from guest Anna] fix the test" in tmux.visible_pane(session),
                           timeout=30)
        echo = message_on_owner()
        assert decrypt(echo["content"], key) == "fix the test"
        assert echo["from"] == share_id and decrypt(echo["from_label"], key) == "Anna"

        # the owner's prompt is typed and echoed as it always was
        owner.send(json.dumps({"type": "command", "project_id": SESSION_ID,
                               "command": make_command("now mine", key, source="phone")}))
        assert _poll_until(lambda: "you said: now mine" in tmux.visible_pane(session), timeout=30)
        echo = message_on_owner()
        assert decrypt(echo["content"], key) == "now mine" and "from" not in echo

        # the guest browses: the root is the session's folder, with no way up
        def ask(req: str, kind: str, payload: dict) -> dict:
            guest.send(json.dumps({"type": "request", "req": req, "kind": kind, "payload": payload}))
            reply = _recv_until(guest, lambda f: f.get("type") == "response" and f.get("req") == req, timeout=15)
            assert reply["kind"] == kind
            return reply["payload"]

        root = ask("b1", "fs_browse", {})
        assert root["error"] == "" and root["at_root"] and root["parent_enc"] is None
        assert decrypt(root["resolved_path_enc"], key) == os.path.realpath(project)
        assert [decrypt(e["name_enc"], key) for e in root["entries"]] == ["notes.md"]
        assert ask("b2", "fs_browse", {"path_enc": encrypt(str(project.parent), key)})["error"] == "outside_roots"
        got = ask("f1", "fs_fetch", {"path_enc": encrypt(str(project / "notes.md"), key)})
        assert base64.b64decode(decrypt(got["chunks"][0], key)) == b"shared notes"
        assert ask("f2", "fs_fetch", {"path_enc": encrypt(str(project.parent / "private.md"), key)}) == {
            "error": "outside_roots", "total_chunks": 0}
        # and still cannot start a session anywhere
        guest.send(json.dumps({"type": "request", "req": "n1", "kind": "new_session",
                               "payload": {"path_enc": encrypt(str(project.parent), key), "agent": "claude"}}))
        assert _recv_until(guest, lambda f: f.get("req") == "n1")["type"] == "error"
        owner.close()
        guest.close()
    finally:
        sup.running = False
        sup.transport.stop(flush_timeout=0)


# Claude Code at its idle prompt, with the terminal in raw mode as a TUI leaves it. The
# exec makes the pane shell's child one process, so one kill -9 is "the agent was killed".
KILLED_AGENT = r"""#!/usr/bin/env bash
RULE=$(printf '─%.0s' $(seq 1 60))
stty raw -echo
printf '⏺ All done.\r\n\r\n%s\r\n❯ \r\n%s\r\n  ? for shortcuts\r\n' "$RULE" "$RULE"
exec cat > /dev/null
"""


def _pane_children(session: str) -> list[int]:
    pane_pid = tmux.tmux_run(["list-panes", "-t", session, "-F", "#{pane_pid}"],
                             capture_output=True, text=True).stdout.split()[0]
    out = subprocess.run(["ps", "-axo", "ppid=,pid="], capture_output=True, text=True, check=True).stdout
    return [int(pid) for ppid, pid in (ln.split() for ln in out.splitlines()) if ppid == pane_pid]


def test_a_killed_agent_is_reported_stopped_and_a_prompt_is_refused_at_once(host):
    """2026-11-28: seven sessions on one Mac had their agent killed (out of memory).
    The pane stayed open on "Press Enter to close" with Claude's last frame still drawn,
    so the daemon read its ❯ as the idle prompt: the phone showed the session as ready,
    and two prompts were typed into the start script's `read` and lost, each reported
    after five tries as "tmux was unresponsive". The killed agent also left the terminal
    raw, so Enter never closed the pane.

    A session whose agent is gone is stopped, says so once in the feed, refuses a prompt
    at once with the real reason, and a start from the phone replaces the dead pane."""
    settings, ident, key, project, relay_url = host
    with open(shutil.which("claude"), "w", encoding="utf-8") as f:
        f.write(KILLED_AGENT)
    sessions.start_session(settings, project, SESSION_ID, "claude")
    session = tmux_session(SESSION_ID)
    assert _poll_until(lambda: "? for shortcuts" in tmux.visible_pane(session), timeout=15)

    reader = RelayTransport(relay_url=relay_url, token=ident.token, computer_id=ident.computer_id,
                            project_id="_test", sessions_dir=settings.sessions_dir, enc_key=key).start()
    try:
        assert reader.wait_connected(10)

        def status():
            return (reader.list_projects().get(SESSION_ID) or {}).get("status")
        assert _poll_until(lambda: status() == "idle", timeout=30)

        (agent_pid,) = _pane_children(session)
        os.kill(agent_pid, signal.SIGKILL)
        assert _poll_until(lambda: tmux.SESSION_ENDED_SENTINEL in tmux.visible_pane(session), timeout=10)
        assert tmux.has_session(session)  # the pane stays, so a crash stays readable

        assert _poll_until(lambda: status() == "stopped", timeout=20), status()
        local = settings.sessions_dir / f"{SESSION_ID}.jsonl"
        # The status is written before the feed's first line: the file may not be there yet.
        assert _poll_until(lambda: local.exists() and "is no longer running" in local.read_text(encoding="utf-8"),
                           timeout=10)
        time.sleep(4)  # it stays stopped: the stale ❯ is not read as the idle prompt again
        assert status() == "stopped"
        assert local.read_text(encoding="utf-8").count("is no longer running") == 1
        assert sessions.daemon_pid(settings, SESSION_ID)  # the daemon stays, to answer the phone

        # a prompt is refused at once, with the reason, and is not typed into the dead pane
        phone = _phone_connect(relay_url, reader.register_phone_token())
        phone.send(json.dumps({"type": "subscribe", "project_id": SESSION_ID}))
        cmd = make_command("are you there", key, source="phone")
        sent = time.monotonic()
        phone.send(json.dumps({"type": "command", "project_id": SESSION_ID, "command": cmd}))
        note = _recv_until(phone, lambda f: f.get("type") == "event" and f["event"]["type"] == "notification",
                           timeout=30)
        assert "is no longer running" in decrypt(note["event"]["payload"]["message"], key)
        assert time.monotonic() - sent < 8
        assert "are you there" not in tmux.visible_pane(session)
        assert "did not reach" not in local.read_text(encoding="utf-8")
        assert status() == "stopped"
        phone.close()

        # Enter closes the pane: the start script put the terminal back in order
        tmux.send_keys(session, "Enter")
        assert _poll_until(lambda: not tmux.has_session(session), timeout=10)
    finally:
        reader.stop(flush_timeout=0)


def test_starting_a_session_whose_agent_is_gone_replaces_the_dead_pane(host):
    """The phone's Start on a stopped session calls start_session; before, it found the
    tmux session still there and left the dead pane "running"."""
    settings, _ident, _key, project, _relay_url = host
    with open(shutil.which("claude"), "w", encoding="utf-8") as f:
        f.write(KILLED_AGENT)
    sessions.start_session(settings, project, SESSION_ID, "claude")
    session = tmux_session(SESSION_ID)
    assert _poll_until(lambda: "? for shortcuts" in tmux.visible_pane(session), timeout=15)
    (agent_pid,) = _pane_children(session)
    os.kill(agent_pid, signal.SIGKILL)
    assert _poll_until(lambda: tmux.SESSION_ENDED_SENTINEL in tmux.visible_pane(session), timeout=10)

    lines = sessions.start_session(settings, project, SESSION_ID, "claude")
    assert any("replaced" in ln for ln in lines), lines
    assert _poll_until(lambda: len(_pane_children(session)) == 1, timeout=10)
    assert _pane_children(session) != [agent_pid]
    assert _poll_until(lambda: tmux.SESSION_ENDED_SENTINEL not in tmux.visible_pane(session), timeout=10)


def test_a_prompt_is_typed_once_when_tmux_answers_late(host):
    """2026-11-27: the Mac was out of memory, `tmux send-keys` for a prompt hit its 5 s
    timeout, and the daemon typed the text again although the first send had reached the
    server. The agent got "text!text!" as one prompt. A timeout is not a failure: the
    server still delivers once it runs again."""
    settings, ident, key, project, relay_url = host
    sessions.start_session(settings, project, SESSION_ID, "claude")
    session = tmux_session(SESSION_ID)
    assert _poll_until(lambda: "fake claude ready" in tmux.visible_pane(session), timeout=15)
    server_pid = int(tmux.tmux_run(["display-message", "-p", "#{pid}"], capture_output=True, text=True).stdout)

    reader = RelayTransport(relay_url=relay_url, token=ident.token, computer_id=ident.computer_id,
                            project_id="_test", sessions_dir=settings.sessions_dir, enc_key=key).start()
    try:
        assert reader.wait_connected(10)
        assert _poll_until(lambda: (reader.list_projects().get(SESSION_ID) or {}).get("status")
                           in ("running", "idle"), timeout=30)
        phone = _phone_connect(relay_url, reader.register_phone_token())
        phone.send(json.dumps({"type": "subscribe", "project_id": SESSION_ID}))
        log = settings.logs_dir / f"daemon.{SESSION_ID}.log"
        os.kill(server_pid, signal.SIGSTOP)
        try:
            cmd = make_command("slow hello!", key, source="phone")
            phone.send(json.dumps({"type": "command", "project_id": SESSION_ID, "command": cmd}))
            # hold the server until the daemon's first send has timed out
            assert _poll_until(lambda: "TimeoutExpired" in log.read_text(encoding="utf-8"), timeout=90)
        finally:
            os.kill(server_pid, signal.SIGCONT)
        assert _poll_until(lambda: "you said: slow hello!" in tmux.visible_pane(session), timeout=40)
        time.sleep(3)
        pane = tmux.visible_pane(session)
        assert "slow hello!slow hello!" not in pane, pane
        assert pane.count("you said:") == 1, pane
        local = (settings.sessions_dir / f"{SESSION_ID}.jsonl").read_text(encoding="utf-8")
        assert local.count('"content": "slow hello!"') == 1
        assert "did not reach" not in local
        phone.close()
    finally:
        os.kill(server_pid, signal.SIGCONT)
        reader.stop(flush_timeout=0)


# Claude Code with its transcript view open (ctrl+o): the input box is hidden and typed
# text goes nowhere. The fake shows the view's footer until it reads ctrl+o (0x0f), then
# echoes like the plain fake.
TRANSCRIPT_VIEW_AGENT = r"""#!/usr/bin/env bash
echo "fake claude ready"
echo "  Showing detailed transcript · ctrl+o to toggle · ctrl+e to show all"
stty raw -echo -iexten discard undef
while IFS= read -rsn1 c; do
  [ "$c" = $'\x0f' ] && break
done
stty sane
clear
echo "fake claude ready again"
while IFS= read -r line; do
  echo "you said: $line"
done
"""

# An agent whose input never shows typed text (a view or menu that swallows keys).
SWALLOWING_AGENT = r"""#!/usr/bin/env bash
echo "fake claude ready"
stty -echo
while IFS= read -r line; do :; done
"""


def _start_with(host, script: str, ready: str):
    settings, ident, key, project, relay_url = host
    with open(shutil.which("claude"), "w", encoding="utf-8") as f:
        f.write(script)
    sessions.start_session(settings, project, SESSION_ID, "claude")
    session = tmux_session(SESSION_ID)
    assert _poll_until(lambda: ready in tmux.visible_pane(session), timeout=15)
    reader = RelayTransport(relay_url=relay_url, token=ident.token, computer_id=ident.computer_id,
                            project_id="_test", sessions_dir=settings.sessions_dir, enc_key=key).start()
    assert reader.wait_connected(10)
    assert _poll_until(lambda: (reader.list_projects().get(SESSION_ID) or {}).get("status")
                       in ("running", "idle"), timeout=30)
    phone = _phone_connect(relay_url, reader.register_phone_token())
    phone.send(json.dumps({"type": "subscribe", "project_id": SESSION_ID}))
    return settings, key, session, reader, phone


def test_a_prompt_sent_while_the_transcript_view_is_open_is_delivered(host):
    """2026-12-06: two prompts from the Mac app showed as sent and never reached Claude
    Code, whose transcript view (ctrl+o) was open. The view is closed, then the prompt typed."""
    settings, key, session, reader, phone = _start_with(host, TRANSCRIPT_VIEW_AGENT, "Showing detailed transcript")
    try:
        cmd = make_command("hello through the view", key, source="phone")
        phone.send(json.dumps({"type": "command", "project_id": SESSION_ID, "command": cmd}))
        assert _poll_until(lambda: "you said: hello through the view" in tmux.visible_pane(session), timeout=30)
        feed = settings.sessions_dir / f"{SESSION_ID}.jsonl"
        assert _poll_until(lambda: feed.exists() and '"content": "hello through the view"' in feed.read_text(encoding="utf-8"), timeout=30)
        time.sleep(2)
        local = feed.read_text(encoding="utf-8")
        assert local.count('"content": "hello through the view"') == 1
        assert "did not reach" not in local
        phone.close()
    finally:
        reader.stop(flush_timeout=0)


def test_text_that_never_shows_in_the_input_is_reported_not_sent(host):
    """The keys went somewhere the input box is not: the feed must not show the prompt as
    sent, and the phone is told to send it again."""
    settings, key, _session, reader, phone = _start_with(host, SWALLOWING_AGENT, "fake claude ready")
    try:
        cmd = make_command("lost in a view", key, source="phone")
        phone.send(json.dumps({"type": "command", "project_id": SESSION_ID, "command": cmd}))
        feed = settings.sessions_dir / f"{SESSION_ID}.jsonl"
        # Either wording reports it: on a computer under load (a full test run on a busy
        # machine is one) the daemon says the message may not have reached the session.
        notices = (daemon.UNDELIVERED_NOTICE, daemon.BUSY_UNDELIVERED_NOTICE)

        def reported() -> bool:
            text = feed.read_text(encoding="utf-8") if feed.exists() else ""
            return any(json.dumps(n)[1:-1] in text for n in notices)

        assert _poll_until(reported, timeout=60)
        assert '"content": "lost in a view"' not in feed.read_text(encoding="utf-8")
        phone.close()
    finally:
        reader.stop(flush_timeout=0)
