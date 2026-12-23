"""The aaw command line: time parsing, the feed renderer, the QR payload, and the parser."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from aaw_core.config import Settings
from aaw_core.host import cli, sessions
from aaw_core.host.identity import load_identity

TZ = timezone(timedelta(hours=-4))
NOW = datetime(2026, 9, 15, 21, 30, tzinfo=TZ)


@pytest.mark.parametrize("text,expected", [
    ("22:00", (22, 0)), ("8:05", (8, 5)), ("10pm", (22, 0)), ("10:30 PM", (22, 30)), ("12am", (0, 0)),
    ("12pm", (12, 0)), ("12:15 a.m.", (0, 15)), ("8", None), ("24:00", None), ("13pm", None), ("x", None),
])
def test_parse_time_of_day(text, expected):
    assert cli.parse_time_of_day(text) == expected


def test_parse_when_relative_next_occurrence_and_absolute():
    assert cli.parse_when("+90m", NOW) == int((NOW + timedelta(minutes=90)).timestamp() * 1000)
    assert cli.parse_when("+3h", NOW) == int((NOW + timedelta(hours=3)).timestamp() * 1000)
    later_today = cli.parse_when("22:00", NOW)
    assert later_today == int(NOW.replace(hour=22, minute=0).timestamp() * 1000)
    tomorrow = cli.parse_when("8pm", NOW)  # already past today
    assert tomorrow == int((NOW + timedelta(days=1)).replace(hour=20, minute=0).timestamp() * 1000)
    absolute = cli.parse_when("2026-09-16 10:30 PM", NOW)
    assert absolute == int(NOW.replace(day=16, hour=22, minute=30).timestamp() * 1000)
    with pytest.raises(ValueError, match="in the past"):
        cli.parse_when("2026-09-15 20:00", NOW)
    with pytest.raises(ValueError, match="couldn't parse"):
        cli.parse_when("tomorrow", NOW)
    assert cli.fmt_when(absolute).endswith(":30")


def test_render_feed_wraps_and_labels(monkeypatch):
    entries = [
        {"type": "message", "role": "user", "ts": 0, "content": "hi"},
        {"type": "message", "role": "assistant", "ts": 0, "content": "word " * 30},
        {"type": "question", "ts": 0, "question": "Allow?", "options": ["Yes", "No"]},
        {"type": "notification", "ts": 0, "message": "done"},
        {"type": "unknown", "ts": 0},
    ]
    text = cli.render_feed(entries, 40, tty=False)
    assert "] user\n  hi" in text
    assert "] QUESTION\n  Allow?\n  options: Yes, No" in text
    assert "] note\n  done" in text
    assert all(len(line) <= 40 for line in text.splitlines())
    colored = cli.render_feed(entries[:1], 40, tty=True)
    assert "\033[36m" in colored


def test_qr_payload_creates_identity_and_key(tmp_path, assert_mode):
    settings = Settings(state_dir=tmp_path, relay_url="wss://relay.example/v1/ws", computer_name="box",
                        keep_awake=False)
    payload = json.loads(cli.qr_payload(settings, "phone-token"))
    ident = load_identity(settings)
    assert payload == {"v": 1, "computer_id": ident.computer_id, "name": "box",
                       "relay_url": "wss://relay.example/v1/ws", "key": settings.session_key_file.read_text(encoding="utf-8").strip(),
                       "token": "phone-token"}
    assert_mode(settings.session_key_file, 0o600)


def test_deep_link_round_trips_the_qr_payload(tmp_path):
    import base64
    settings = Settings(state_dir=tmp_path, relay_url="wss://relay.example/v1/ws", computer_name="box",
                        keep_awake=False)
    payload = cli.qr_payload(settings, "phone-token")
    link = cli.deep_link(payload)
    assert link.startswith("agentsatwork://link?d=")
    enc = link.split("d=", 1)[1]
    # a url-safe-base64 value never needs escaping in a URL (the app re-pads before decoding)
    assert "/" not in enc and "+" not in enc and "=" not in enc
    decoded = base64.urlsafe_b64decode(enc + "=" * (-len(enc) % 4)).decode()
    assert json.loads(decoded) == json.loads(payload)


def test_configure_relay_offers_the_hosted_relay_and_saves_the_choice(tmp_path, monkeypatch):
    monkeypatch.setenv("AAW_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("AAW_RELAY_URL", raising=False)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    settings = cli.load_settings()
    assert settings.relay_url is None
    answers = iter([""])  # Enter = the hosted relay
    settings = cli.configure_relay(settings, ask=lambda prompt: next(answers))
    assert settings.relay_url == cli.HOSTED_RELAY_URL
    assert json.loads((tmp_path / "config.json").read_text(encoding="utf-8")) == {"relay_url": cli.HOSTED_RELAY_URL}

    answers = iter(["2", "wss://relay.example/v1/ws"])
    settings = cli.configure_relay(settings, ask=lambda prompt: next(answers))
    assert settings.relay_url == "wss://relay.example/v1/ws"
    with pytest.raises(SystemExit):
        cli.configure_relay(settings, url="https://not-a-relay")
    settings = cli.configure_relay(settings, url="ws://192.168.1.5:8765/v1/ws")  # --relay, a LAN test
    assert settings.relay_url == "ws://192.168.1.5:8765/v1/ws"


def test_parser_covers_the_commands():
    p = cli.build_parser()
    a = p.parse_args(["start", "~/proj", "--agent", "codex", "--no-attach"])
    assert (a.fn, a.agent, a.no_attach) == (cli.cmd_start, "codex", True)
    a = p.parse_args(["schedule", "proj", "run it", "--at", "10pm"])
    assert (a.fn, a.at) == (cli.cmd_schedule, "10pm")
    a = p.parse_args(["scheduled", "proj", "new text", "--edit", "2", "--at", "+3h"])
    assert (a.edit, a.text) == (2, "new text")
    for name in ("link", "status", "quit", "supervisor", "shell-init", "install-hooks"):
        assert p.parse_args([name]).fn is not None
    assert p.parse_args(["service", "install"]).fn is cli.cmd_service
    with pytest.raises(SystemExit):
        p.parse_args(["start", "~/proj", "--agent", "ollama"])


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["--version"])
    assert e.value.code == 0
    assert capsys.readouterr().out.startswith("aaw-core ")


def test_shell_init_prints_the_functions(capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("AAW_STATE_DIR", str(tmp_path))
    assert cli.main(["shell-init"]) == 0
    out = capsys.readouterr().out
    assert "claude()" in out and "cursor-agent()" in out and "aaw start" in out


def test_status_json_reads_the_mirror_and_host_state(tmp_path, monkeypatch, capsys):
    from aaw_core.config import Settings
    from aaw_core.host import sessions, state
    settings = Settings(state_dir=tmp_path, relay_url="wss://r/v1/ws", computer_name="box", keep_awake=False)
    state.merge_project(state.mirror_dir(tmp_path), "proj", {"status": "running", "agent": "claude"})
    tmp_path.joinpath("mobile_mode").write_text("manual", encoding="utf-8")
    monkeypatch.setattr(sessions, "list_sessions", lambda: [sessions.Session(id="aaw-proj", project="proj", path="/p", attached=False)])
    monkeypatch.setattr(sessions, "session_agent", lambda p: "claude")
    monkeypatch.setattr(sessions, "daemon_pid", lambda s, p: 4242)
    a = cli.build_parser().parse_args(["status", "--json"])
    cli.cmd_status(a, settings)
    out = json.loads(capsys.readouterr().out)
    assert out["sessions"] == [{"id": "proj", "agent": "claude", "path": "/p", "daemon_pid": 4242, "app": False}]
    assert out["projects"]["proj"]["status"] == "running"
    assert out["mobile_mode"] == "manual" and out["linked"] is False and out["relay_url"] == "wss://r/v1/ws"
    assert out["supervisor"] == {"enabled": False, "enabled_at": 0, "fresh": False}


def test_parser_json_flags():
    p = cli.build_parser()
    assert p.parse_args(["link", "--json"]).json
    assert p.parse_args(["status", "--json", "--agents"]).agents
    assert p.parse_args(["scheduled", "proj", "--json"]).json
    assert p.parse_args(["models", "--json"]).json


def test_identity_honours_a_migrated_computer_id(tmp_path, monkeypatch):
    from aaw_core.config import Settings
    from aaw_core.host.identity import load_or_create_identity
    monkeypatch.setenv("AAW_COMPUTER_ID", "OLD-MAC-ID")
    settings = Settings(state_dir=tmp_path, relay_url="wss://r", computer_name="mac", keep_awake=False)
    ident = load_or_create_identity(settings)
    assert ident.computer_id == "OLD-MAC-ID" and ident.token
    monkeypatch.setenv("AAW_COMPUTER_ID", "OTHER")
    assert load_or_create_identity(settings).computer_id == "OLD-MAC-ID"  # persisted, never re-minted


def test_scheduled_parser_by_id():
    p = cli.build_parser()
    a = p.parse_args(["scheduled", "proj", "--id", "cmd-1"])
    assert a.by_id == "cmd-1" and a.delete is None
    a = p.parse_args(["scheduled", "proj", "new text", "--id", "cmd-1", "--edit", "0", "--at", "+1h"])
    assert (a.by_id, a.edit, a.text) == ("cmd-1", 0, "new text")


def test_module_entry_point_runs(tmp_path):
    """`python -m aaw_core.host.cli` is how an embedding app (the Mac app) drives the host."""
    import subprocess
    import sys
    r = subprocess.run([sys.executable, "-m", "aaw_core.host.cli", "status", "--json"],
                       env={**__import__("os").environ, "AAW_STATE_DIR": str(tmp_path)},
                       capture_output=True, text=True, timeout=60, check=False)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["linked"] is False


def test_link_json_prints_only_the_payload(tmp_path, monkeypatch, capsys):
    """A GUI reads stdout as the payload; the first link on a fresh install must not add lines."""
    from aaw_core.config import Settings
    settings = Settings(state_dir=tmp_path, relay_url=None, computer_name="box", keep_awake=False)
    monkeypatch.setattr(cli, "_transport", lambda s, p: type("T", (), {
        "register_phone_token": lambda self: "tok", "flush": lambda self, t: True, "stop": lambda self, **k: None})())
    a = cli.build_parser().parse_args(["link", "--json"])
    cli.cmd_link(a, settings)
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 1 and json.loads(out[0])["token"] == "tok"



def test_link_json_with_a_relay_prints_the_payload_alone(tmp_path, monkeypatch, capsys):
    """`aaw link --relay URL --json` printed "Relay saved to ..." before the payload
    (found 2026-12-13 while pairing a test computer by script)."""
    from aaw_core.config import Settings
    monkeypatch.setenv("AAW_STATE_DIR", str(tmp_path))  # the folder link saves to and reads back
    settings = Settings(state_dir=tmp_path, relay_url=None, computer_name="box", keep_awake=False)
    monkeypatch.setattr(cli, "_transport", lambda s, p: type("T", (), {
        "register_phone_token": lambda self: "tok", "flush": lambda self, t: True, "stop": lambda self, **k: None})())
    a = cli.build_parser().parse_args(["link", "--relay", "ws://192.168.1.2:8790/v1/ws", "--json"])
    cli.cmd_link(a, settings)
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 1 and json.loads(out[0])["relay_url"] == "ws://192.168.1.2:8790/v1/ws"


def test_feed_names_the_guest_who_wrote_a_prompt():
    """The phone and the agent see who wrote a guest's prompt; `aaw feed` did not."""
    entries = [
        {"type": "message", "role": "user", "ts": 0, "content": "hi", "from": "ab12", "from_label": "Gina"},
        {"type": "message", "role": "user", "ts": 0, "content": "hey", "from": "cd34"},
        {"type": "message", "role": "user", "ts": 0, "content": "mine"},
    ]
    text = cli.render_feed(entries, 60, tty=False)
    assert "] user (from Gina)\n  hi" in text
    assert "] user (from a guest)\n  hey" in text
    assert "] user\n  mine" in text

@pytest.mark.unix_only
def test_root_is_refused_with_what_to_do(monkeypatch, capsys):
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
    ran = []
    monkeypatch.setattr(cli, "load_settings", lambda: ran.append("settings"))
    for argv in (["start", "/root/proj"], ["link"], ["status"], []):
        assert cli.main(argv) == 1
        err = capsys.readouterr().err
        assert "does not run as root" in err and "adduser" in err and "install-linux.sh" in err
    assert ran == []  # stopped before touching any state
    # Looking around and removing an install made as root still work.
    assert not cli._refused_as_root(["uninstall", "--yes"])
    assert not cli._refused_as_root(["quit"])
    assert not cli._refused_as_root(["--help"])
    with pytest.raises(SystemExit) as e:
        cli.main(["--version"])
    assert e.value.code == 0
    monkeypatch.setattr(cli.os, "geteuid", lambda: 501)
    assert not cli._refused_as_root(["start", "proj"])


@pytest.mark.unix_only
def test_without_tmux_the_cli_says_so_instead_of_a_traceback(tmp_path, monkeypatch, capsys):
    """Seen 2026-11-14 in a pip-only install in a clean container: `aaw status` ended in
    FileNotFoundError: 'tmux'. The installer checks for tmux; the CLI did not."""
    from aaw_core.host import tmux
    monkeypatch.setenv("AAW_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(tmux, "_TMUX_BIN", str(tmp_path / "bin" / "tmux"))
    assert cli.main(["status"]) == 1
    err = capsys.readouterr().err
    assert "tmux is not installed" in err and "brew install tmux" in err and "Traceback" not in err


def test_a_missing_file_that_is_not_tmux_is_not_swallowed(tmp_path, monkeypatch):
    monkeypatch.setenv("AAW_STATE_DIR", str(tmp_path))

    def boom(a, settings):
        raise FileNotFoundError(2, "No such file or directory", "/etc/else")
    monkeypatch.setattr(cli, "cmd_status", boom)
    with pytest.raises(FileNotFoundError):
        cli.main(["status"])


@pytest.mark.unix_only
@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_a_wrapper_without_its_helper_reaches_the_real_binary(shell, tmp_path):
    """Claude Code's Bash tool copies the shell's functions into its own shell and leaves
    out the names that start with an underscore, so `claude` there failed with
    "command not found: _aaw_run" (seen 2026-11-14)."""
    import shutil
    import subprocess
    from pathlib import Path
    if not shutil.which(shell):
        pytest.skip(f"{shell} is not installed")
    script = Path(cli.__file__).parent / "scripts" / "shell_integration.sh"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name in ("claude", "codex", "gemini", "grok", "cursor-agent", "scoot", "agent"):
        (bindir / name).write_text(f'#!/bin/sh\necho "real {name} $*"\n', encoding="utf-8")
        (bindir / name).chmod(0o755)
    run = (f'. "{script}"; unset -f _aaw_run _aaw_interactive; PATH="{bindir}:$PATH"; '
           'claude a; codex b; gemini c; grok d; cursor-agent e; scoot f; agent; agent g')
    r = subprocess.run([shell, "-c", run], capture_output=True, text=True, timeout=20, check=False)
    assert r.stdout.split("\n")[:8] == ["real claude a", "real codex b", "real gemini c", "real grok d",
                                        "real cursor-agent e", "real scoot f", "real agent ", "real agent g"], r.stderr
    assert "_aaw_run" not in r.stderr


@pytest.mark.unix_only
@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_agent_is_bridged_as_the_program_it_really_is(shell, tmp_path):
    """2026-12-06: a session started as `agent` was not bridged. Grok Build owns `agent`
    now (a link to agent-host); the Cursor CLI and the old Grok CLI installed one too."""
    import shutil
    import subprocess
    from pathlib import Path
    if not shutil.which(shell):
        pytest.skip(f"{shell} is not installed")
    script = Path(cli.__file__).parent / "scripts" / "shell_integration.sh"

    def bridged_as(target_name: str, args: str = "") -> str:
        root = tmp_path / target_name.replace("/", "_")
        real = root / target_name
        real.parent.mkdir(parents=True)
        real.write_text('#!/bin/sh\necho "real $*"\n', encoding="utf-8")
        real.chmod(0o755)
        bindir = root / "bin"
        bindir.mkdir()
        (bindir / "agent").symlink_to(real)
        run = (f'. "{script}"; _aaw_run() {{ echo "bridged $1 $2"; }}; PATH="{bindir}:$PATH"; agent {args}')
        r = subprocess.run([shell, "-c", run], capture_output=True, text=True, timeout=20, check=False)
        return r.stdout.strip()

    assert bridged_as(".grok/downloads/agent-host-2.0.13-macos-aarch64") == "bridged grok agent"
    assert bridged_as(".local/share/cursor-agent/versions/1/cursor-agent") == "bridged cursor agent"
    assert bridged_as("tools/agent") == "real"  # some other program: untouched
    assert bridged_as(".grok/bin/agent-host", "login") == "real login"  # arguments: untouched


def test_status_json_says_why_scoot_has_no_models(tmp_path, monkeypatch, capsys):
    """The Mac's Start Session hid scoot when it had no models (Ollama stopped, a rejected
    key), with nothing to say why. `scoot models --json` knows; pass it through."""
    import subprocess

    from aaw_core.host import hooks_installer, sessions
    monkeypatch.setenv("AAW_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(sessions, "list_sessions", list)
    monkeypatch.setattr(hooks_installer, "detected_agents", lambda: ["scoot"])
    monkeypatch.setattr(sessions, "scoot_installed", lambda: True)
    out = {"models": [], "errors": {"ollama": "could not connect\n to http://localhost:11434",
                                    "openai": "Incorrect API key provided: sk-x" + "y" * 400, "groq": ""}}
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, json.dumps(out), ""))
    assert cli.main(["status", "--json", "--agents"]) == 0
    snap = json.loads(capsys.readouterr().out)
    assert snap["scoot_models"] == []
    assert snap["scoot_errors"]["ollama"] == "could not connect to http://localhost:11434"
    assert len(snap["scoot_errors"]["openai"]) == sessions.SCOOT_ERROR_MAX and "groq" not in snap["scoot_errors"]
    # no errors key at all (an older scoot): an empty map, and the models as before
    out = {"models": [{"id": "ollama/qwen"}]}
    assert cli.main(["status", "--json", "--agents"]) == 0
    snap = json.loads(capsys.readouterr().out)
    assert (snap["scoot_models"], snap["scoot_errors"]) == (["ollama/qwen"], {})
    monkeypatch.setattr(sessions, "scoot_installed", lambda: False)
    assert cli.main(["status", "--json", "--agents"]) == 0
    snap = json.loads(capsys.readouterr().out)
    assert (snap["scoot_models"], snap["scoot_errors"]) == (None, None)


def test_status_offers_a_newer_scoot(tmp_path, monkeypatch, capsys):
    """Nothing told a user that scoot had a new release. `aaw status` says so, with the
    command for the way this scoot was installed, and the JSON carries it for the apps."""
    from aaw_core.host import hooks_installer, sessions
    monkeypatch.setenv("AAW_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(sessions, "list_sessions", list)
    monkeypatch.setattr(hooks_installer, "detected_agents", lambda: ["scoot"])
    monkeypatch.setattr(sessions, "scoot_status", lambda: (["ollama/qwen"], {}))
    offer = {"installed": "0.15.0", "latest": "0.16.0", "command": "pipx upgrade scootcli"}
    monkeypatch.setattr(sessions, "scoot_update", lambda settings: offer)
    assert cli.main(["status", "--json", "--agents"]) == 0
    assert json.loads(capsys.readouterr().out)["scoot_update"] == offer
    assert cli.main(["status"]) == 0
    assert ("  scoot 0.16.0 is available (installed: 0.15.0). Update with: pipx upgrade scootcli"
            in capsys.readouterr().out)
    monkeypatch.setattr(sessions, "scoot_update", lambda settings: None)
    assert cli.main(["status", "--json", "--agents"]) == 0
    assert json.loads(capsys.readouterr().out)["scoot_update"] is None
    assert cli.main(["status"]) == 0
    assert "is available" not in capsys.readouterr().out
    # the engine's own update (0.1.27), with or without --agents
    engine = {"installed": "0.1.26", "latest": "0.1.27", "command": sessions.ENGINE_INSTALLER}
    monkeypatch.setattr(sessions, "engine_update", lambda settings: engine)
    assert cli.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["update"] == engine
    assert cli.main(["status"]) == 0
    assert ("Update: aaw-core 0.1.27 is available (installed: 0.1.26). "
            "Update with: curl -fsSL https://agentsatwork.app/install-linux.sh | bash") in capsys.readouterr().out
    monkeypatch.setattr(sessions, "engine_update", lambda settings: None)
    assert cli.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["update"] is None


class _RecordingTransport:
    """Stands in for the relay connection of one `aaw` command."""

    def __init__(self, doc=None):
        self.doc = doc or {}
        self.commands = []
        self.fields = []

    def write_command(self, text, **kw):
        self.commands.append((text, kw))
        return f"c{len(self.commands)}"

    def confirm_command(self, command_id):
        assert command_id == f"c{len(self.commands)}"

    def update_project(self, **fields):
        self.fields.append(fields)
        self.doc.update(fields)

    def get_project(self):
        return self.doc

    def flush(self, *a):
        return True

    def stop(self, **kw):
        pass


def test_send_marks_a_prompt_typed_at_the_computer(tmp_path, monkeypatch):
    monkeypatch.setenv("AAW_STATE_DIR", str(tmp_path))
    t = _RecordingTransport()
    monkeypatch.setattr(cli, "_transport", lambda s, p: t)
    monkeypatch.setattr(sessions, "session_alive", lambda p: True)
    assert cli.main(["send", "proj", "hello"]) == 0
    assert cli.main(["send", "--desktop", "proj", "from the app"]) == 0
    assert t.commands == [("hello", {"source": "cli"}), ("from the app", {"source": "desktop"})]


def test_only_a_phones_command_turns_mobile_mode_on(monkeypatch):
    """A command written on this computer (an app, `aaw send`, a message from another
    session) leaves mobile mode alone. Until 0.1.44 only "desktop" did, so a message
    between sessions sent the receiver's every search to the phone."""
    from aaw_core import appdaemon
    seen = []
    monkeypatch.setattr(appdaemon, "set_mobile_mode", lambda s: seen.append("mobile"))
    session = appdaemon.AppSession.__new__(appdaemon.AppSession)
    session.settings = None
    monkeypatch.setattr(appdaemon.AppSession, "stop", lambda self: seen.append("stop"))
    session.handle_command({"payload": {"command": "stop", "source": "desktop"}})
    session.handle_command({"payload": {"command": "stop", "source": "cli"}})
    assert seen == ["stop", "stop"]
    session.handle_command({"payload": {"command": "stop", "source": "phone"}})
    assert seen == ["stop", "stop", "mobile", "stop"]
    session.handle_command({"payload": {"command": "stop"}})  # a phone older than the field
    assert seen == ["stop", "stop", "mobile", "stop", "mobile", "stop"]


def test_auto_approve_reads_and_sets_the_session_field(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AAW_STATE_DIR", str(tmp_path))
    t = _RecordingTransport({"auto_approve": True})
    monkeypatch.setattr(cli, "_transport", lambda s, p: t)
    assert cli.main(["auto-approve", "proj"]) == 0
    assert capsys.readouterr().out.strip() == "on"
    assert cli.main(["auto-approve", "proj", "off"]) == 0
    assert t.fields == [{"auto_approve": False}]
    assert cli.main(["auto-approve", "proj"]) == 0
    assert capsys.readouterr().out.strip().endswith("off")


@pytest.mark.unix_only
@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_a_call_with_arguments_reaches_the_agent_with_them(shell, tmp_path):
    """Review, 2026-12-06: `claude --model opus` was bridged, and `aaw start` dropped the
    arguments, so the default model started. Only a bare call is bridged now."""
    import shutil
    import subprocess
    from pathlib import Path
    if not shutil.which(shell):
        pytest.skip(f"{shell} is not installed")
    script = Path(cli.__file__).parent / "scripts" / "shell_integration.sh"
    bindir, state = tmp_path / "bin", tmp_path / "state"
    bindir.mkdir()
    state.mkdir()
    (state / "enabled").write_text("", encoding="utf-8")
    (bindir / "claude").write_text('#!/bin/sh\necho "real claude $*"\n', encoding="utf-8")
    calls = tmp_path / "aaw-calls"
    (bindir / "aaw").write_text(f'#!/bin/sh\necho "aaw $*" >> "{calls}"\n', encoding="utf-8")
    (bindir / "tmux").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    for f in bindir.iterdir():
        f.chmod(0o755)

    def run(args: str) -> subprocess.CompletedProcess:
        line = (f'. "{script}"; _aaw_interactive() {{ return 0; }}; unset TMUX; '
                f'AAW_STATE_DIR="{state}"; PATH="{bindir}:$PATH"; claude {args}')
        return subprocess.run([shell, "-c", line], capture_output=True, text=True, timeout=20, check=False)

    r = run("--model opus")
    assert r.stdout.strip() == "real claude --model opus" and not calls.exists()
    run("")
    assert "aaw start" in calls.read_text(encoding="utf-8")  # a bare call is still bridged
