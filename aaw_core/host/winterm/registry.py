"""Where aaw-term's sessions are found.

A folder per user holds one small file per session (its host's pid and address) and the
key every connection proves it knows. The address is a named pipe on Windows and a Unix
socket elsewhere. TMUX_TMPDIR moves the folder, as it moves tmux's socket, so a test gets
a private set of sessions the same way it gets a private tmux server.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sys
import tempfile
from multiprocessing.connection import Client, Connection
from pathlib import Path

from aaw_core import compat

WINDOWS = sys.platform == "win32"
FAMILY = "AF_PIPE" if WINDOWS else "AF_UNIX"


def base_dir() -> Path:
    who = str(compat.uid() if compat.uid() is not None else os.environ.get("USERNAME", "user"))
    if os.environ.get("TMUX_TMPDIR"):
        return Path(os.environ["TMUX_TMPDIR"]) / f"aaw-term-{who}"
    if WINDOWS:
        local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(local) / "aaw" / "term"
    return Path(tempfile.gettempdir()) / f"aaw-term-{who}"


def _ensure(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    if not WINDOWS:
        path.chmod(0o700)  # Windows: the user's AppData is private already
    return path


def sessions_dir() -> Path:
    return _ensure(base_dir() / "sessions")


def buffers_dir() -> Path:
    return _ensure(base_dir() / "buffers")


def safe(name: str) -> str:
    """A session or buffer name as a file name: anything unusual is spelled in hex."""
    return re.sub(r"[^A-Za-z0-9._-]", lambda m: f"%{ord(m.group()):02x}", name)


def authkey() -> bytes:
    path = _ensure(base_dir()) / "key"
    try:
        key = path.read_bytes()
        if len(key) >= 32:
            return key
    except OSError:
        pass
    key = secrets.token_bytes(32)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(key)
    if not WINDOWS:
        tmp.chmod(0o600)
    os.replace(tmp, path)
    return key


def address(name: str) -> str:
    digest = hashlib.sha256(f"{base_dir()}\0{name}".encode()).hexdigest()[:20]
    if WINDOWS:
        return rf"\\.\pipe\aaw-term-{digest}"
    return str(_ensure(base_dir() / "s") / f"{digest}.sock")  # short: macOS caps it at 104 bytes


def entry_path(name: str) -> Path:
    return sessions_dir() / f"{safe(name)}.json"


def write_entry(name: str, data: dict) -> None:
    path = entry_path(name)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


def read_entry(name: str) -> dict | None:
    try:
        return json.loads(entry_path(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def remove_entry(name: str) -> None:
    entry_path(name).unlink(missing_ok=True)


def names() -> list[str]:
    out = []
    for path in sorted(sessions_dir().glob("*.json")):
        try:
            out.append(json.loads(path.read_text(encoding="utf-8"))["name"])
        except (OSError, ValueError, KeyError):
            continue
    return out


def connect(name: str) -> Connection | None:
    """A connection to the session's host, or None when no host answers (a stale entry
    is removed then: its host was killed without cleaning up)."""
    entry = read_entry(name)
    if not entry:
        return None
    try:
        return Client(entry["address"], family=FAMILY, authkey=authkey())
    except (OSError, EOFError, KeyError, ValueError):
        if not _pid_alive(entry.get("pid")):
            remove_entry(name)
        return None


def _pid_alive(pid) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if WINDOWS:
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def request(name: str, op: str, **args) -> dict | None:
    """One request to a session's host and its answer, or None when it does not answer."""
    conn = connect(name)
    if conn is None:
        return None
    try:
        with conn:
            conn.send({"op": op, **args})
            return conn.recv()
    except (OSError, EOFError):
        return None
