"""Keeps a Windows computer awake while a session runs: `python -m aaw_core.host.winawake`.

What `caffeinate` is on macOS and `systemd-inhibit` on Linux (sessions.start_keep_awake).
Windows has no such program, only a call a process makes for itself: while this one
lives, the system does not go to sleep by itself. The screen may still turn off, and a
closed lid or the power button still sleeps the computer. Ending the process ends the
request; there is nothing to undo.
"""

from __future__ import annotations

import sys
import time

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def main() -> int:
    if sys.platform != "win32":
        print("aaw_core.host.winawake is for Windows; macOS and Linux use caffeinate and systemd-inhibit.",
              file=sys.stderr)
        return 2
    import ctypes  # pragma: no cover - Windows only
    kernel32 = ctypes.windll.kernel32  # pragma: no cover
    kernel32.SetThreadExecutionState.restype = ctypes.c_uint  # pragma: no cover
    if not kernel32.SetThreadExecutionState(ctypes.c_uint(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)):  # pragma: no cover
        print("SetThreadExecutionState failed", file=sys.stderr)
        return 1
    while True:  # pragma: no cover
        time.sleep(3600)


if __name__ == "__main__":
    raise SystemExit(main())
