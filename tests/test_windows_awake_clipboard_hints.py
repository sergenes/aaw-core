"""What Windows lacked next to macOS and Linux: keep-awake, the clipboard card, and the
update hints. The Windows branches are reached here by saying the system is Windows, so
they are tested on every system; the calls only Windows has are tried in its CI job."""

from __future__ import annotations

import subprocess
import sys

import pytest

from aaw_core import compat
from aaw_core.config import Settings
from aaw_core.hooks import on_post_tool
from aaw_core.host import sessions, winawake


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(compat, "WINDOWS", True)
    monkeypatch.setattr(on_post_tool, "WINDOWS", True)


# ── keep-awake ───────────────────────────────────────────────────────────────


def test_macos_and_linux_keep_their_own_keep_awake_tools():
    cmd = sessions._keep_awake_cmd()
    if sys.platform == "darwin":
        assert cmd == ["caffeinate", "-d", "-i", "-m", "-s"]
    elif not compat.WINDOWS:
        assert cmd is None or cmd[0] == "systemd-inhibit"


def test_windows_keeps_awake_with_a_process_of_the_engines_own(windows):
    assert sessions._keep_awake_cmd() == [sys.executable, "-m", "aaw_core.host.winawake"]


def test_a_keep_awake_helper_already_running_on_windows_is_adopted(windows, tmp_path, monkeypatch):
    settings = Settings(state_dir=tmp_path, relay_url=None, computer_name="box", keep_awake=True)
    started = []
    monkeypatch.setattr(compat, "popen_detached", lambda cmd, **kw: started.append(cmd))
    # as Windows reports it: the path to python.exe quoted, because it has a space in it
    monkeypatch.setattr(sessions, "_processes", lambda: [
        (11, r'"C:\Users\a b\AppData\Local\AgentBridge\python\python.exe" -m aaw_core.host.winawake'),
        (12, r"C:\Windows\System32\notepad.exe winawake.txt")])
    assert "pid 11, adopted" in sessions.start_keep_awake(settings)
    assert started == [] and settings.keep_awake_pid_file.read_text(encoding="utf-8") == "11"


@pytest.mark.unix_only
def test_the_windows_helper_refuses_to_run_elsewhere():
    r = subprocess.run([sys.executable, "-m", "aaw_core.host.winawake"], capture_output=True, text=True, timeout=30,
                       check=False)
    assert r.returncode == 2 and "for Windows" in r.stderr
    assert winawake.ES_CONTINUOUS | winawake.ES_SYSTEM_REQUIRED == 0x80000001


# ── the clipboard card ───────────────────────────────────────────────────────


@pytest.mark.parametrize("command", [
    "echo hi | clip",
    r"type post.txt | C:\Windows\System32\clip.exe",
    r'type post.txt | "C:\Windows\System32\clip.exe"',
    'Set-Clipboard -Value "the post"',
    "Get-Content post.txt | set-clipboard",
    "$post | scb",
])
def test_a_windows_command_that_writes_the_clipboard_is_recognized(windows, command):
    assert on_post_tool.copies_to_clipboard(command)


@pytest.mark.parametrize("command", ["Get-Clipboard", "echo 'use clip to copy'", "git clip-list", "npm test"])
def test_a_windows_command_that_only_reads_or_mentions_it_is_not(windows, command):
    assert not on_post_tool.copies_to_clipboard(command)


@pytest.mark.unix_only
def test_clip_is_not_a_clipboard_tool_on_macos_and_linux():
    assert not on_post_tool.copies_to_clipboard("echo hi | clip")
    assert not on_post_tool.copies_to_clipboard('Set-Clipboard -Value "x"')


def test_windows_reads_the_clipboard_through_powershell_as_utf8(windows, monkeypatch):
    seen = []

    def run(cmd, **kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="The post: café\r\nline two\r\n".encode(), stderr=b"")

    monkeypatch.setattr(on_post_tool.shutil, "which", lambda name: name)
    monkeypatch.setattr(on_post_tool.subprocess, "run", run)
    assert on_post_tool.read_clipboard() == "The post: café\r\nline two"  # PowerShell's own last line break is dropped
    assert seen[0][0] == "powershell.exe" and "Get-Clipboard -Raw" in seen[0][-1] and "UTF8" in seen[0][-1]


# ── the update hints ─────────────────────────────────────────────────────────

LOCAL = r"C:\Users\ann\AppData\Local"


def test_the_engine_inside_the_windows_app_is_updated_by_the_app():
    app = LOCAL + r"\AgentBridge\python"
    exe = app + r"\python.exe"
    assert sessions.win_engine_update_command(app, exe, LOCAL) == ""
    assert sessions.win_engine_update_command(app.upper() + "\\", exe, LOCAL) == ""  # Windows paths ignore case
    assert sessions.win_engine_update_command(LOCAL + r"\AgentBridge\python-old", exe, LOCAL) != ""


def test_an_engine_installed_by_hand_on_windows_is_told_how():
    assert sessions.win_engine_update_command(r"C:\Users\ann\pipx\venvs\aaw-core", "x", LOCAL) == "pipx upgrade aaw-core"
    py = r"C:\Program Files\Python312\python.exe"
    assert sessions.win_engine_update_command(r"C:\Program Files\Python312", py, LOCAL) == \
        f'& "{py}" -m pip install --upgrade aaw-core'


def test_scoot_on_windows_is_updated_the_way_it_was_installed(tmp_path):
    assert sessions.win_scoot_update_command(r"C:\Users\ann\pipx\venvs\scootcli\Scripts\scoot.exe", "") == "pipx upgrade scootcli"
    assert sessions.win_scoot_update_command(r"C:\Users\ann\AppData\Roaming\uv\tools\scootcli\Scripts\scoot.exe", "") == \
        "uv tool upgrade scootcli"
    # uv puts a copy of scoot.exe in ~/.local/bin: its tools folder is what tells
    (tmp_path / "uv" / "tools" / "scootcli").mkdir(parents=True)
    assert sessions.win_scoot_update_command(r"C:\Users\ann\.local\bin\scoot.exe", str(tmp_path)) == "uv tool upgrade scootcli"
    assert sessions.win_scoot_update_command(r"C:\Python312\Scripts\scoot.exe", "") == "pip install --upgrade scootcli"


def test_the_windows_answers_are_used_on_windows_alone(windows, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", LOCAL)
    monkeypatch.setattr(sessions.sys, "prefix", LOCAL + r"\AgentBridge\python")
    assert sessions.engine_update_command() == ""
    monkeypatch.setattr(sessions.shutil, "which", lambda name: r"C:\Users\ann\pipx\venvs\scootcli\Scripts\scoot.exe")
    assert sessions.scoot_update_command() == "pipx upgrade scootcli"


# ── an agent installed after the engine started ──────────────────────────────


def test_folders_added_to_path_since_the_start_are_appended_once():
    now = r"C:\Windows;C:\Py\\"
    more = [r"c:\py", r"C:\Users\ann\.grok\bin", "", r'"C:\Program Files\nodejs\\"', r"C:\Users\ann\.grok\bin\\"]
    assert compat.merged_path(now, more) == now + r";C:\Users\ann\.grok\bin;" + r'"C:\Program Files\nodejs\\"'
    assert compat.merged_path(now, []) == now
    assert compat.merged_path("", [r"C:\a"]) == r"C:\a"


@pytest.mark.unix_only
def test_the_path_is_left_alone_on_macos_and_linux(monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    compat.refresh_path()
    assert __import__("os").environ["PATH"] == "/usr/bin:/bin"


# ── shell integration for PowerShell ─────────────────────────────────────────


def test_the_powershell_profiles_are_windows_powershells_and_sevens_when_it_is_there(tmp_path):
    from aaw_core.host import hooks_installer as hi
    five = tmp_path / "WindowsPowerShell" / "profile.ps1"
    seven = tmp_path / "PowerShell" / "profile.ps1"
    assert hi.powershell_profiles(tmp_path, pwsh=False) == [five]
    assert hi.powershell_profiles(tmp_path, pwsh=True) == [five, seven]
    seven.parent.mkdir()
    seven.write_text("# mine\n", encoding="utf-8")  # a profile of its own, though pwsh is not on PATH
    assert hi.powershell_profiles(tmp_path, pwsh=False) == [five, seven]


def test_the_line_goes_into_the_powershell_profiles_and_comes_out_again(windows, tmp_path, monkeypatch):
    from aaw_core.host import hooks_installer as hi
    five = tmp_path / "WindowsPowerShell" / "profile.ps1"
    seven = tmp_path / "PowerShell" / "profile.ps1"
    seven.parent.mkdir()
    seven.write_text("﻿Set-Alias ll Get-ChildItem", encoding="utf-8")  # a byte order mark, no last line break
    monkeypatch.setattr(hi, "powershell_profiles", lambda: [five, seven])
    assert hi.shell_integration_status() is False
    assert hi.add_shell_integration() is True and hi.add_shell_integration() is False
    assert five.read_text(encoding="utf-8") == f"\n{hi.PS_COMMENT}\n{hi.PS_LINE}\n"
    assert seven.read_text(encoding="utf-8") == f"Set-Alias ll Get-ChildItem\n\n{hi.PS_COMMENT}\n{hi.PS_LINE}\n"
    assert hi.shell_integration_status() is True and hi.shell_rc is not None
    assert hi.remove_shell_integration() is True and hi.remove_shell_integration() is False
    assert seven.read_text(encoding="utf-8") == "Set-Alias ll Get-ChildItem\n\n"
    assert hi.SHELL_MARKER not in five.read_text(encoding="utf-8")


def test_the_line_is_not_written_where_powershell_would_not_load_it(windows, tmp_path, monkeypatch, capsys):
    from aaw_core.host import cli
    from aaw_core.host import hooks_installer as hi
    profile = tmp_path / "WindowsPowerShell" / "profile.ps1"
    monkeypatch.setattr(hi, "powershell_profiles", lambda: [profile])
    assert hi.powershell_refusal("remotesigned") == "" and hi.powershell_refusal("bypass") == ""
    for policy in ("restricted", "allsigned", "undefined", ""):
        assert "Set-ExecutionPolicy -Scope CurrentUser RemoteSigned" in hi.powershell_refusal(policy)
    monkeypatch.setattr(hi, "powershell_policy", lambda: "restricted")
    with pytest.raises(SystemExit):
        cli.main(["shell-integration", "on"])
    assert not profile.exists() and "Restricted" in capsys.readouterr().err
    monkeypatch.setattr(hi, "powershell_policy", lambda: "remotesigned")
    assert cli.main(["shell-integration", "on"]) == 0 and hi.PS_LINE in profile.read_text(encoding="utf-8")
    assert "new PowerShell windows" in capsys.readouterr().out
    assert cli.main(["shell-integration", "status"]) == 0 and "shell integration: on" in capsys.readouterr().out
    assert cli.main(["shell-integration", "off"]) == 0 and hi.PS_LINE not in profile.read_text(encoding="utf-8")


def test_shell_init_prints_powershell_on_windows_and_the_shell_functions_elsewhere(windows, capsys, monkeypatch):
    from aaw_core.host import cli
    assert cli.main(["shell-init"]) == 0
    out = capsys.readouterr().out
    assert "function global:copilot" in out and "Invoke-AawAgent" in out and "_aaw_run()" not in out
    monkeypatch.setattr(compat, "WINDOWS", False)
    assert cli.main(["shell-init"]) == 0
    assert "_aaw_run()" in capsys.readouterr().out
