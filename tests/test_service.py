"""The service units: rendered with this executable and the AAW_* environment."""

from __future__ import annotations

import os
import plistlib
import subprocess
from pathlib import Path

import pytest

from aaw_core.host import service


def test_systemd_unit_carries_the_executable_and_env():
    text = service.render_systemd_unit("/opt/venv/bin/aaw", {"AAW_STATE_DIR": "/srv/aaw", "AAW_RELAY_URL": "wss://r"})
    assert "ExecStart=/opt/venv/bin/aaw supervisor" in text
    assert "Environment=AAW_RELAY_URL=wss://r\nEnvironment=AAW_STATE_DIR=/srv/aaw" in text
    assert "WantedBy=default.target" in text and "Restart=always" in text
    # A restart of the supervisor must not end the daemons, the agents and their builds.
    assert "KillMode=process" in text


def test_launchd_plist_is_valid_and_keeps_alive(tmp_path):
    raw = service.render_launchd_plist("/opt/venv/bin/aaw", {"AAW_RELAY_URL": "wss://r"}, tmp_path)
    plist = plistlib.loads(raw)
    assert plist["Label"] == service.LAUNCHD_LABEL
    assert plist["ProgramArguments"] == ["/opt/venv/bin/aaw", "supervisor"]
    assert plist["KeepAlive"] is True and plist["RunAtLoad"] is True
    assert plist["ProcessType"] == "Standard"  # the agents inherit it; "Background" is throttled
    assert plist["EnvironmentVariables"]["AAW_RELAY_URL"] == "wss://r"
    assert "PATH" in plist["EnvironmentVariables"]
    assert plist["StandardOutPath"] == str(tmp_path / "supervisor.launchd.log")


@pytest.mark.unix_only
def test_unit_path_is_per_platform(monkeypatch):
    monkeypatch.setattr(service, "is_macos", lambda: True)
    assert service.unit_path() == Path.home() / "Library/LaunchAgents" / f"{service.LAUNCHD_LABEL}.plist"
    monkeypatch.setattr(service, "is_macos", lambda: False)
    assert service.unit_path() == Path.home() / ".config/systemd/user" / f"{service.SYSTEMD_UNIT}.service"


def test_only_aaw_variables_are_captured(monkeypatch):
    for name in [n for n in os.environ if n.startswith("AAW_")]:
        monkeypatch.delenv(name)  # the suite may itself run inside a bridged session
    monkeypatch.setenv("AAW_RELAY_URL", "wss://r")
    monkeypatch.setenv("AAW_EMPTY", "")
    monkeypatch.setenv("OTHER", "x")
    assert service._aaw_env() == {"AAW_RELAY_URL": "wss://r"}


@pytest.mark.unix_only
def test_status_and_uninstall_without_a_unit(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "unit_path", lambda: tmp_path / "missing.service")
    monkeypatch.setattr(service, "is_macos", lambda: False)
    assert service.status() == "not installed"
    monkeypatch.setattr(service.shutil, "which", lambda name: None)
    assert service.uninstall() == ["  no systemctl; nothing to stop"]


def test_start_hint_names_the_service_to_install_or_start(monkeypatch, tmp_path):
    unit = tmp_path / "aaw-supervisor.service"
    monkeypatch.setattr(service, "unit_path", lambda: unit)
    assert "aaw service install" in service.start_hint()
    unit.write_text("[Unit]", encoding="utf-8")
    assert "aaw service start" in service.start_hint()


@pytest.mark.unix_only
def test_linger_off_reads_loginctl(monkeypatch):
    import subprocess
    monkeypatch.setattr(service, "is_macos", lambda: False)
    monkeypatch.setattr(service.shutil, "which", lambda name: "/usr/bin/" + name)
    for answer, off in (("Linger=no\n", True), ("Linger=yes\n", False)):
        monkeypatch.setattr(service, "_run", lambda args, a=answer: subprocess.CompletedProcess(args, 0, stdout=a))
        assert service.linger_off() is off


@pytest.mark.unix_only
def test_linux_install_restarts_a_running_supervisor(monkeypatch, tmp_path):
    """Review R10 (2026-10-23): `enable --now` leaves an already running unit alone, so an
    upgrade reinstalled the unit while the old supervisor kept running the previous code.
    The installer enables, then restarts (which also starts a stopped one)."""
    calls: list[list[str]] = []

    def fake_run(args):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(service, "is_macos", lambda: False)
    monkeypatch.setattr(service, "unit_path", lambda: tmp_path / "aaw-supervisor.service")
    monkeypatch.setattr(service.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(service, "_run", fake_run)
    monkeypatch.setenv("AAW_STATE_DIR", str(tmp_path))
    from aaw_core.config import load_settings
    out = service.install(load_settings())
    systemctl = [c[2:] for c in calls if c[:2] == ["systemctl", "--user"]]
    assert systemctl[:3] == [["show-environment"], ["daemon-reload"], ["enable", service.SYSTEMD_UNIT]]
    assert ["restart", service.SYSTEMD_UNIT] in systemctl
    assert all("--now" not in c for c in systemctl)
    assert any("(re)started" in line for line in out)
