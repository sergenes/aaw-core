"""What differs between Unix and Windows, in one place.

On macOS and Linux every function here does exactly what the code did before it moved
here (fcntl.flock, os.getuid, os.uname, os.waitpid). The Windows branches exist so the
engine can be imported and tested there; the Windows host itself is future work.
"""

from __future__ import annotations

import os
import platform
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
