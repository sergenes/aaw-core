"""What differs between Unix and Windows, in one place.

On macOS and Linux every function here does exactly what the code did before it moved
here (fcntl.flock, os.getuid, os.uname, os.waitpid). The Windows branches exist so the
engine can be imported and tested there; the Windows host itself is future work.
"""

from __future__ import annotations

import os
import platform
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import IO

WINDOWS = os.name == "nt"
_LOCK_AT = 1 << 30  # Windows only: the byte that stands for the whole file's lock

if WINDOWS:  # pragma: no cover - exercised by the Windows CI job
    import msvcrt
else:
    import fcntl


@contextmanager
def locked(f: IO) -> Iterator[None]:
    """Hold an exclusive lock on the open file ``f`` for the block: other processes that
    lock the same file wait. The file position is the caller's, as with flock."""
    if not WINDOWS:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            # What was written under the lock is on disk before the next writer gets it:
            # without this the buffer was written when the file closed, after the unlock,
            # and two writers' lines could land in the other order.
            try:
                f.flush()
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
        return
    # Windows locks byte ranges, from the current position, and a locked range cannot be
    # read through another handle. So lock one byte far past any real content (a range
    # past the end is allowed): writers wait for each other, readers never block.
    fd = f.fileno()
    pos = f.tell()
    f.seek(_LOCK_AT)
    while True:
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            break
        except OSError:
            time.sleep(0.05)
    f.seek(pos)
    try:
        yield
    finally:
        f.flush()
        f.seek(_LOCK_AT)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


def uid() -> int | None:
    """This user's numeric id, or None where there is none (Windows)."""
    getuid = getattr(os, "getuid", None)
    return getuid() if getuid else None


def owned_by_me(st: os.stat_result) -> bool:
    """Whether a stat result belongs to this user. Windows has no owner in a stat result:
    the user's own folders are already private to them, so it counts as theirs."""
    me = uid()
    return True if me is None else st.st_uid == me


def others_can_write(st: os.stat_result) -> bool:
    """Whether the group or anyone else may write what ``st`` describes. Windows keeps no
    such bits (every mode reads as writable by all), and a user's own folders there are
    private to them, so it is False."""
    return False if WINDOWS else bool(st.st_mode & 0o022)


def win_processes() -> list[tuple[int, int, float, str, str]]:  # pragma: no cover - Windows only
    """Windows has no ps: (pid, parent pid, start time, program name, command line) of
    every process, read with psutil, which is installed on Windows alone. [] when it
    cannot be read. A process of another user has a name and no command line."""
    try:
        import psutil
    except ImportError:
        return []
    out = []
    for p in psutil.process_iter(["pid", "ppid", "create_time", "name", "cmdline"]):
        i = p.info
        out.append((i["pid"], i["ppid"] or 0, i["create_time"] or 0.0, i["name"] or "",
                    subprocess.list2cmdline(i["cmdline"] or [])))
    return out


def nodename() -> str:
    """The network hostname, as os.uname() gives it."""
    uname = getattr(os, "uname", None)
    return uname().nodename if uname else platform.node()


def reaped(pid: int) -> bool:
    """Reap ``pid`` if it is an exited child of this process; True if it was. Windows has
    no zombies to reap, so there it is always False."""
    wnohang = getattr(os, "WNOHANG", None)
    if wnohang is None:
        return False
    try:
        done, _ = os.waitpid(pid, wnohang)
        return done == pid
    except OSError:  # ChildProcessError included: not our child
        return False


def child_exit(pid: int) -> int | None:
    """The exit code of this process's child ``pid`` once it has ended, None while it runs;
    -1 when it is no child of ours (or was collected already). For a child that came with
    an ``exec`` and has no Popen. Unix only: Windows has no exec to bring one along."""
    try:
        done, status = os.waitpid(pid, getattr(os, "WNOHANG", 1))
    except ChildProcessError:
        return -1
    return os.waitstatus_to_exitcode(status) if done else None


def pid_alive(pid: int) -> bool:
    """True while process ``pid`` runs (or runs as another user, whom we may not signal).

    Unix: ``kill -0``. Never on Windows: there signal 0 is CTRL_C_EVENT, which Windows
    sends to every process on the console, the engine's own included. Windows asks the
    process handle instead."""
    if not WINDOWS:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True
    return _win_pid_alive(pid)  # pragma: no cover - exercised by the Windows CI job


def _win_pid_alive(pid: int) -> bool:  # pragma: no cover - Windows only
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    query_limited, synchronize, access_denied, wait_timeout = 0x1000, 0x00100000, 5, 0x102
    handle = kernel32.OpenProcess(query_limited | synchronize, False, pid)
    if not handle:
        return ctypes.get_last_error() == access_denied
    try:
        return kernel32.WaitForSingleObject(handle, 0) == wait_timeout
    finally:
        kernel32.CloseHandle(handle)


_WIN_DETACH = 0x08000000 | 0x00000200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
_WIN_BREAKAWAY = 0x01000000  # CREATE_BREAKAWAY_FROM_JOB


def merged_path(current: str, more: list[str], sep: str = ";") -> str:
    """`current` with the folders of `more` it lacks added at its end, in their order. Told
    apart as Windows does: without regard to case or a last backslash."""
    def key(folder: str) -> str:
        return folder.strip().strip('"').rstrip("\\/").lower()

    seen = {key(f) for f in current.split(sep)}
    added = []
    for folder in more:
        if key(folder) and key(folder) not in seen:
            seen.add(key(folder))
            added.append(folder.strip())
    return sep.join([current, *added]) if current else sep.join(added)


def refresh_path() -> None:
    """Windows: add to this process's PATH the folders that were put on the machine's and
    the user's PATH since it started. A process there keeps the PATH it was started with,
    and the supervisor starts at sign-in: an agent installed afterwards was "not installed"
    to a session started from the phone until the next sign-in. Nothing happens on macOS
    and Linux, where a session gets its PATH another way."""
    if not WINDOWS:
        return
    import winreg  # pragma: no cover - Windows only

    folders: list[str] = []  # pragma: no cover
    for root, key in ((winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                      (winreg.HKEY_CURRENT_USER, "Environment")):  # pragma: no cover
        try:
            with winreg.OpenKey(root, key) as k:
                value, _ = winreg.QueryValueEx(k, "Path")
        except OSError:
            continue
        folders += winreg.ExpandEnvironmentStrings(str(value)).split(";")
    os.environ["PATH"] = merged_path(os.environ.get("PATH", ""), folders)  # pragma: no cover


def popen_detached(cmd: list[str], **kwargs) -> subprocess.Popen:
    """Start a process that outlives its caller and its terminal.

    Unix: its own session (``start_new_session``), as before. Windows: its own process
    group on a hidden console, so a Ctrl+C or a closed window in the terminal that started
    the engine does not reach it (its console children, the agents' hooks, share that
    hidden console and open no window); out of the caller's job when the job allows it."""
    if not WINDOWS:
        return subprocess.Popen(cmd, start_new_session=True, **kwargs)
    try:  # pragma: no cover - Windows only
        return subprocess.Popen(cmd, creationflags=_WIN_DETACH | _WIN_BREAKAWAY, **kwargs)
    except OSError:  # pragma: no cover - a job that forbids breakaway
        return subprocess.Popen(cmd, creationflags=_WIN_DETACH, **kwargs)


def win_job(handle: int = 0, own: bool = False) -> int:  # pragma: no cover - Windows only
    """A job around one process (its handle, or this process with ``own``) and all it starts
    from now on. They end when the returned handle is closed, which Windows does itself when
    this process ends, however it ends. What asks to break away (popen_detached) may."""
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
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = kill_on_close | breakaway_ok
    kernel32.SetInformationJobObject(job, extended_info, ctypes.byref(limits), ctypes.sizeof(limits))
    process = kernel32.GetCurrentProcess() if own else handle
    if not kernel32.AssignProcessToJobObject(job, process):
        error = ctypes.WinError(ctypes.get_last_error())
        kernel32.CloseHandle(job)
        raise error
    return job


def win_close(handle: int) -> None:  # pragma: no cover - Windows only
    """Close a handle win_job returned: what is still in the job ends."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle(handle)


def popen_owned(cmd: list[str], **kwargs) -> tuple[subprocess.Popen, int | None]:
    """Start a program that must not outlive this process: (the process, its job or None).

    Unix: a plain Popen, no job. Windows: npm's `claude` is a .cmd file, so the process
    started is cmd.exe and the agent is its child; ending cmd.exe left the agent at work
    (2026-12-27). The job holds both. The program starts suspended, so that it cannot start
    a child before it is in the job."""
    if not WINDOWS:
        return subprocess.Popen(cmd, **kwargs), None
    import psutil  # pragma: no cover - Windows only

    proc = subprocess.Popen(cmd, creationflags=0x00000004, **kwargs)  # CREATE_SUSPENDED
    job = None
    try:
        job = win_job(int(proc._handle))
    except OSError:
        pass  # it runs without one, as before
    try:
        psutil.Process(proc.pid).resume()
    except Exception:  # noqa: BLE001 - it would wait suspended for ever: start it the plain way
        proc.kill()
        proc.wait()
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe:
                pipe.close()
        if job:
            win_close(job)
        return subprocess.Popen(cmd, **kwargs), None
    return proc, job


def print_anything() -> None:
    """Windows writes piped output in an old code page, and one character it lacks (a tick
    box, an emoji in an answer) ended the command with a traceback (`aaw feed` in a pipe,
    2026-12-27). Such a character is written as "?" instead."""
    if not WINDOWS:
        return
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
