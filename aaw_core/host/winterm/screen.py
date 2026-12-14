"""The agent's screen as tmux would show it, and the answers a terminal gives.

An agent asks its terminal questions when it starts (where is the cursor, what colour is
the background, which keyboard modes are on) and some wait for the answers before they
draw anything. tmux answers them; so does this screen.

pyte raises TypeError on private forms of a few sequences it knows in their plain form
(Copilot's `ESC[?996n`, Gemini's `ESC[>4;?m`). Found by the Windows probe, 2026-12-07:
the error stopped the reader and the screen froze. Those forms are accepted here, and the
host also catches any error from a feed, so one bad sequence never stops the reading.
"""

from __future__ import annotations

import re
from collections.abc import Callable

import pyte

# Queries pyte does not answer, with the answers a terminal like tmux gives.
EXTRA_ANSWERS = {
    "\x1b]10;?": "\x1b]10;rgb:ffff/ffff/ffff\x1b\\",  # foreground colour: light
    "\x1b]11;?": "\x1b]11;rgb:0000/0000/0000\x1b\\",  # background colour: dark
    "\x1b[?u": "\x1b[?0u",                              # kitty keyboard flags: none
    "\x1b[>q": "\x1bP>|tmux 3.5a\x1b\\",               # XTVERSION
    "\x1b[>0q": "\x1bP>|tmux 3.5a\x1b\\",
    "\x1b[?996n": "\x1b[?997;1n",                       # colour scheme: dark
    "\x1b[16t": "\x1b[6;20;10t",                        # cell size in pixels
}
_DECRQM = re.compile(r"\x1b\[(\??)(\d+)\$p")                  # is mode N set?
_PALETTE = re.compile(r"\x1b\]4;(\d+);\?(?:\x1b\\|\x07)")      # palette colour N
BRACKETED_ON, BRACKETED_OFF = "\x1b[?2004h", "\x1b[?2004l"
# What tmux swallows and pyte would print as text: APC strings such as the kitty graphics
# query Claude Code sends (ESC _ G ... ESC \\), and the kitty keyboard stack (ESC [ > 1 u,
# ESC [ < u, ESC [ = 1 ; 1 u). Seen as "Gi=31,s=1,..." and stray "u" lines, 2026-12-07.
_SWALLOWED = re.compile(r"\x1b_[^\x1b\x07]*(?:\x1b\\|\x07)|\x1b\[[<=>][\d;:]*u")
_MAX_CARRY = 1 << 16  # an APC string never closed is dropped, not kept forever


def swallow(carry: str, data: str) -> tuple[str, str]:
    """``data`` without what tmux swallows, and the unfinished tail to prepend next time:
    an APC string or an escape cut off at the end of a read."""
    data = carry + data
    tail = ""
    start = data.rfind("\x1b_")
    if start != -1 and not _SWALLOWED.match(data, start):
        data, tail = data[:start], data[start:]
        if len(tail) > _MAX_CARRY:
            tail = ""
    elif data.endswith("\x1b"):
        data, tail = data[:-1], "\x1b"
    return _SWALLOWED.sub("", data), tail


class Screen(pyte.HistoryScreen):
    """A screen with scrollback that answers the terminal queries agents send."""

    def __init__(self, cols: int, rows: int, history: int = 3000):
        super().__init__(cols, rows, history=history, ratio=0.5)
        self.reply: Callable[[str], None] | None = None
        self.bracketed_paste = False

    # pyte calls this for the answers it gives itself (cursor position, device attributes).
    def write_process_input(self, data: str) -> None:
        if self.reply:
            self.reply(data)

    def report_device_status(self, mode: int, **kwargs) -> None:
        if not kwargs.get("private"):
            super().report_device_status(mode)

    def select_graphic_rendition(self, *attrs, **kwargs) -> None:
        if not kwargs.get("private"):
            super().select_graphic_rendition(*attrs)

    def answers(self, data: str) -> list[str]:
        """The answers to the queries in ``data`` that pyte does not answer itself."""
        out = [a for q, a in EXTRA_ANSWERS.items() if q in data]
        if "\x1b[14t" in data:  # window size in pixels, at 10x20 per cell
            out.append(f"\x1b[4;{self.lines * 20};{self.columns * 10}t")
        if "\x1b[18t" in data:  # text area in cells
            out.append(f"\x1b[8;{self.lines};{self.columns}t")
        out += [f"\x1b[{m.group(1)}{m.group(2)};2$y" for m in _DECRQM.finditer(data)]  # 2: reset
        out += [f"\x1b]4;{m.group(1)};rgb:8080/8080/8080\x1b\\" for m in _PALETTE.finditer(data)]
        return out

    def note_modes(self, data: str) -> None:
        """Bracketed paste on or off: tmux wraps a paste in brackets only when it is on."""
        on, off = data.rfind(BRACKETED_ON), data.rfind(BRACKETED_OFF)
        if on > off:
            self.bracketed_paste = True
        elif off > on:
            self.bracketed_paste = False

    # -- reading, as capture-pane prints it

    def _row(self, line) -> str:
        return "".join(line[x].data for x in range(self.columns)).rstrip()

    def visible(self) -> list[str]:
        return [self._row(self.buffer[y]) for y in range(self.lines)]

    def scrollback(self, count: int) -> list[str]:
        """The last ``count`` lines that scrolled off the top, oldest first."""
        if count <= 0:
            return []
        top = list(self.history.top)[-count:]
        return [self._row(line) for line in top]
