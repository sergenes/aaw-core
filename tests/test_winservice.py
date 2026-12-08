"""The Windows login service (Task Scheduler), tested off Windows with schtasks faked."""

from __future__ import annotations

import subprocess
import xml.etree.ElementTree as ET

from aaw_core import compat
from aaw_core.host import service, winservice

NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}


def test_task_runs_the_keeper_at_logon_without_limits():
    xml = winservice.render_task_xml(r"C:\Py\pythonw.exe", '-m aaw_core.host.winservice run "C:\\a b\\env.json"',
                                     "PC\\Sergey & co")
    root = ET.fromstring(xml.split("\n", 1)[1])  # ElementTree refuses the UTF-16 declaration in a str
    assert root.find("t:Triggers/t:LogonTrigger/t:UserId", NS).text == "PC\\Sergey & co"
    assert root.find("t:Principals/t:Principal/t:LogonType", NS).text == "InteractiveToken"
    settings = root.find("t:Settings", NS)
    assert settings.find("t:ExecutionTimeLimit", NS).text == "PT0S"
    assert settings.find("t:DisallowStartIfOnBatteries", NS).text == "false"
    assert settings.find("t:StopIfGoingOnBatteries", NS).text == "false"
    assert settings.find("t:MultipleInstancesPolicy", NS).text == "IgnoreNew"
    assert root.find("t:Actions/t:Exec/t:Command", NS).text == r"C:\Py\pythonw.exe"
    assert root.find("t:Actions/t:Exec/t:Arguments", NS).text.endswith('"C:\\a b\\env.json"')


def _fake_schtasks(monkeypatch, stdout="", returncode=0):
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, returncode, stdout=stdout, stderr="")

    monkeypatch.setattr(winservice.subprocess, "run", run)
    return calls


def test_task_state_reads_the_status_column(monkeypatch):
    _fake_schtasks(monkeypatch, stdout='\n"Agents At Work supervisor (s)","N/A","Running"\n')
    assert winservice.task_state() == "Running"
    _fake_schtasks(monkeypatch, returncode=1)
    assert winservice.task_state() is None


def test_install_writes_the_definition_and_starts_the_task(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("USERNAME", "sergey")
    calls = _fake_schtasks(monkeypatch)
    out = winservice.install({"AAW_RELAY_URL": "wss://x"})
    assert winservice.definition_path().read_text(encoding="utf-16").startswith('<?xml version="1.0" encoding="UTF-16"?>')
    assert '"AAW_RELAY_URL": "wss://x"' in winservice.env_path().read_text(encoding="utf-8")
    assert [c[1] for c in calls] == ["/End", "/Create", "/Run"]
    assert "Agents At Work supervisor (sergey)" in calls[1]
    assert out[-1].startswith("supervisor service started")


def test_service_goes_to_task_scheduler_on_windows(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(compat, "WINDOWS", True)
    assert service.unit_path() == winservice.definition_path()
    assert service.status() == "not installed"
    _fake_schtasks(monkeypatch, stdout='"t","N/A","Running"')
    winservice.definition_path().parent.mkdir(parents=True)
    winservice.definition_path().write_text("x", encoding="utf-16")
    assert service.status().startswith("installed, running")
    assert service.is_running()
    assert not service.linger_off()
