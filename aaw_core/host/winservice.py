"""The supervisor as a login service on Windows: a Task Scheduler task.

A per-user task starts at logon and runs ``pythonw -m aaw_core.host.winservice run``, the
keeper. The keeper has no window. It puts itself in a job object and runs ``aaw
supervisor`` on a hidden console, so the agents' hooks and aaw-term open no window
either, and starts it again 5 seconds after it exits, as launchd's KeepAlive and
systemd's Restart=always do. Stopping the task ends the keeper; the job then ends the
supervisor. Session daemons and aaw-term hosts leave the job when they start (they are
started with CREATE_BREAKAWAY_FROM_JOB), so sessions outlive a supervisor restart, as on
macOS and Linux.

The AAW_* variables present at install time are kept in a JSON file next to the task's
definition and set again by the keeper: Task Scheduler has no environment of its own.
Everything here runs on Windows only; ``service`` calls it there and nowhere else.
"""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from xml.sax.saxutils import escape

TASK_DESCRIPTION = "Agents At Work: runs the engine's supervisor (session watchdogs, phone relay) at logon."
RESTART_DELAY_S = 5
_CREATE_NO_WINDOW = 0x08000000


def task_name() -> str:
    # Task names are global to the machine: one task per Windows user.
    return f"Agents At Work supervisor ({os.environ.get('USERNAME', 'user')})"


def _user_id() -> str:
    domain, user = os.environ.get("USERDOMAIN", ""), os.environ.get("USERNAME", "")
    return f"{domain}\\{user}" if domain else user


def definition_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "aaw"


def definition_path() -> Path:
    """The task's XML as installed; its presence means installed, like a launchd plist."""
    return definition_dir() / "supervisor-task.xml"


def env_path() -> Path:
    return definition_dir() / "supervisor-task.env.json"


def pythonw() -> str:
    """The windowless interpreter next to this one (a console python opens a window)."""
    candidate = Path(sys.executable).with_name("pythonw.exe")
    return str(candidate if candidate.exists() else Path(sys.executable))


def render_task_xml(command: str, arguments: str, user_id: str) -> str:
    """A logon task for ``user_id`` that never times out, runs on battery, starts once."""
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>{escape(TASK_DESCRIPTION)}</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{escape(user_id)}</UserId>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{escape(user_id)}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>5</Priority>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>999</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(command)}</Command>
      <Arguments>{escape(arguments)}</Arguments>
    </Exec>
  </Actions>
</Task>
"""


def _schtasks(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["schtasks", *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", check=False, creationflags=_CREATE_NO_WINDOW)


def _err(r: subprocess.CompletedProcess) -> str:
    return (r.stderr or r.stdout or "").strip()


def install(env: dict[str, str]) -> list[str]:
    """Write the task, register it (replacing an older one) and start it now."""
    out = []
    definition_dir().mkdir(parents=True, exist_ok=True)
    env_path().write_text(json.dumps(env, indent=2), encoding="utf-8")
    xml = render_task_xml(pythonw(), f'-m aaw_core.host.winservice run "{env_path()}"', _user_id())
    definition_path().write_text(xml, encoding="utf-16")
    out.append(f"wrote {definition_path()}")
    _schtasks("/End", "/TN", task_name())  # an upgrade: the running keeper has the old code
    r = _schtasks("/Create", "/F", "/TN", task_name(), "/XML", str(definition_path()))
    if r.returncode != 0:
        out.append(f"schtasks /Create failed: {_err(r)}")
        return out
    r = _schtasks("/Run", "/TN", task_name())
    if r.returncode != 0:
        out.append(f"schtasks /Run failed: {_err(r)}")
    else:
        out.append(f"supervisor service started (Task Scheduler: {task_name()}); it starts again at every logon")
    return out


def start() -> str:
    if not definition_path().exists():
        return "  no service installed (aaw service install)"
    if is_running():
        return "  supervisor service: already running"
    r = _schtasks("/Run", "/TN", task_name())
    return "  supervisor service started" if r.returncode == 0 else f"  {_err(r) or 'not installed'}"


def stop() -> str:
    r = _schtasks("/End", "/TN", task_name())
    return "  supervisor service stopped" if r.returncode == 0 else "  supervisor service: not running"


def uninstall() -> list[str]:
    out = [stop()]
    r = _schtasks("/Delete", "/F", "/TN", task_name())
    if r.returncode == 0:
        out.append(f"  removed the task {task_name()}")
    for path in (definition_path(), env_path()):
        if path.exists():
            path.unlink()
            out.append(f"  removed {path}")
    return out


def task_state() -> str | None:
    """Task Scheduler's word for the task ("Running", "Ready", "Disabled"), None when absent."""
    r = _schtasks("/Query", "/TN", task_name(), "/FO", "CSV", "/NH")
    rows = [row for row in csv.reader(r.stdout.splitlines()) if row] if r.returncode == 0 else []
    return rows[-1][-1] if rows else None  # "TaskName","Next Run Time","Status"


def is_running() -> bool:
    return task_state() == "Running"


def status() -> str:
    if not definition_path().exists():
        return "not installed"
    state = task_state()
    if state is None:
        return "installed, not registered (Task Scheduler); run `aaw service install` again"
    return f"installed, {'running' if state == 'Running' else 'not running'} (Task Scheduler: {state})"


# -- the keeper, run by the task


def _job_holding_this_process():  # pragma: no cover - Windows only
    """A job that ends its processes when the keeper ends, and lets them break away."""
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class IoCounters(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("ReadOperationCount", "WriteOperationCount",
                                                    "OtherOperationCount", "ReadTransferCount",
                                                    "WriteTransferCount", "OtherTransferCount")]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", BasicLimits), ("IoInfo", IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    kill_on_close, breakaway_ok, extended_info = 0x2000, 0x0800, 9
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    # Declared types throughout: GetCurrentProcess returns the pseudo-handle -1, which as an
    # undeclared argument overflows a C int and raises.
    kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = kill_on_close | breakaway_ok
    kernel32.SetInformationJobObject(job, extended_info, ctypes.byref(limits), ctypes.sizeof(limits))
    if not kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess()):
        raise ctypes.WinError(ctypes.get_last_error())
    return job  # never closed: the job ends with the keeper, and the supervisor with it


def keep(env_file: str) -> int:  # pragma: no cover - Windows only, exercised in the VM
    """Run the supervisor on a hidden console, again after every exit, until stopped."""
    try:
        os.environ.update(json.loads(Path(env_file).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    os.environ["PYTHONUNBUFFERED"] = "1"
    from aaw_core.config import load_settings

    logs = load_settings().logs_dir
    logs.mkdir(parents=True, exist_ok=True)
    try:
        _job_holding_this_process()  # a bare int handle, never closed: the job lasts as long as the keeper
    except Exception as exc:  # noqa: BLE001 - pythonw has no console: say it in the log, go on
        with (logs / "supervisor.service.log").open("ab") as log:
            log.write(f"[keeper] no job object ({exc!r}); a stopped task leaves the supervisor running\n".encode())
    python = Path(sys.executable).with_name("python.exe")
    cmd = [str(python if python.exists() else sys.executable), "-m", "aaw_core.host.cli", "supervisor"]
    while True:
        with (logs / "supervisor.service.log").open("ab") as log:
            log.write(f"[keeper] starting the supervisor, {time.strftime('%Y-%m-%d %H:%M:%S')}\n".encode())
            log.flush()
            code = subprocess.call(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                   creationflags=_CREATE_NO_WINDOW)
            log.write(f"[keeper] the supervisor exited with {code}; again in {RESTART_DELAY_S}s\n".encode())
        time.sleep(RESTART_DELAY_S)


if __name__ == "__main__":  # pragma: no cover
    if sys.argv[1:2] == ["run"] and len(sys.argv) == 3:
        raise SystemExit(keep(sys.argv[2]))
    print("usage: pythonw -m aaw_core.host.winservice run <env.json>", file=sys.stderr)
    raise SystemExit(2)
