"""Reading a file from its end, for the files an agent keeps appending to.

An agent's transcript holds a whole conversation and only grows: `/compact` adds a
summary and keeps everything before it, and a session resumed for weeks keeps one file
(628 MB after 18 days, 2026-12-15). What the engine wants from it is at the end: the
last answer, the model in use. Read whole, that file took 2 s and 5.6 GB of memory after
every turn, in the Stop hook and in the daemon.
"""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

BLOCK_BYTES = 256 * 1024  # the backward scan's first step
SCAN_BYTES = 64 * 1024 * 1024  # how far back from the end a file is searched


def lines_from_end(path: Path, max_bytes: int = SCAN_BYTES, block: int = BLOCK_BYTES) -> Iterator[bytes]:
    """The lines of ``path``, newest first, as bytes without their line ends: never the
    whole file at once, at most the last ``max_bytes`` of it. The file is read backwards
    in blocks and a line that spans two blocks is kept whole; a block that holds no line
    end (one entry larger than it) doubles the next step. The oldest line may be cut
    where the window starts. Raises OSError as ``open`` and ``read`` do."""
    with path.open("rb") as f:
        pos = f.seek(0, 2)
        floor = max(0, pos - max_bytes)
        carry = b""  # the start of a line whose beginning is in an earlier block
        while pos > floor:
            size = min(block, pos - floor)
            pos -= size
            f.seek(pos)
            lines = (f.read(size) + carry).split(b"\n")
            # The first piece may be cut: it waits for the earlier block that ends with
            # its beginning. At the file's start (or the window's) it is a line.
            carry = lines.pop(0) if pos > floor else b""
            if not lines:
                block *= 2
            yield from reversed(lines)
