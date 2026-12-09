"""A prompt typed on a computer that is very busy.

Seen 2026-12-09 on a Mac with a load average over 150: the daemon typed a phone's prompt,
did not see it in Claude Code's input within its 1.8 s, did not press Enter and wrote
"Your message did not reach the session". The text was drawn a moment later and stayed
in the input, so the next prompt was typed after it and both went as one.

Real tmux on a private server, and a fake agent that draws its input the way Claude Code
does, a set time after the keys arrive."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time

import pytest

from aaw_core import daemon
from aaw_core.host import tmux

pytestmark = pytest.mark.unix_only

SLOW_AGENT = r'''
import os, select, sys, termios, time, tty
delay = float(sys.argv[1])
fd = sys.stdin.fileno()
tty.setraw(fd)
typed, shown, due = "", "", None
def draw():
    sys.stdout.write("\x1b[2J\x1b[H" + "\r\n".join(got) + "\r\n" + "─" * 60 + "\r\n❯ " + shown + "\r\n" + "─" * 60 + "\r\n")
    sys.stdout.flush()
got = []
draw()
while True:
    ready, _, _ = select.select([fd], [], [], 0.05)
    if ready:
        data = os.read(fd, 4096).decode("utf-8", "replace").replace("\x1b[200~", "").replace("\x1b[201~", "")
        for ch in data:
            if ch in "\r\n":
                got.append("GOT: " + typed)  # Enter takes what was typed, drawn or not
                typed = shown = ""
                due = None
                draw()
            else:
                typed += ch
                due = due or time.time() + delay
    if due and time.time() >= due:
        shown, due = typed, None
        draw()
'''


@pytest.fixture
def pane(tmp_path, monkeypatch):
    """Start the fake agent in a private tmux server; returns start(delay) -> session."""
    if not shutil.which("tmux"):
        pytest.skip("no tmux")
    tmux_dir = tempfile.mkdtemp(prefix="aaw-busy-", dir="/tmp")
    monkeypatch.setenv("TMUX_TMPDIR", tmux_dir)
    monkeypatch.delenv("TMUX", raising=False)
    script = tmp_path / "slow_agent.py"
    script.write_text(SLOW_AGENT, encoding="utf-8")

    def start(delay: float) -> str:
        tmux.tmux_run(["new-session", "-d", "-s", "aaw-busy", "-x", "100", "-y", "30",
                       f"{sys.executable} {script} {delay}"], capture_output=True, check=True)
        deadline = time.time() + 10
        while "❯" not in tmux.visible_pane("aaw-busy") and time.time() < deadline:
            time.sleep(0.1)
        return "aaw-busy"

    try:
        yield start
    finally:
        tmux.tmux_run(["kill-server"], capture_output=True)
        shutil.rmtree(tmux_dir, ignore_errors=True)


def screen(session: str) -> str:
    return tmux.visible_pane(session)


def test_a_prompt_drawn_late_is_waited_for_and_sent(pane, monkeypatch):
    monkeypatch.setattr(tmux, "_slow_at", 0.0)
    monkeypatch.setattr(os, "getloadavg", lambda: (0.5, 0.5, 0.5))
    assert not tmux.computer_is_busy()
    session = pane(4.0)  # longer than the 1.8 s the daemon used to wait
    assert tmux.send_text("hello from the phone", session, "claude") is True
    assert "GOT: hello from the phone" in screen(session)
    assert tmux.computer_is_busy()  # text that took seconds to show: the computer is slow


class Feed:
    """What the daemon writes, in order."""

    def __init__(self):
        self.rows: list[tuple] = []

    def expect_typed(self, typed, payload):
        self.rows.append(("expect", typed, payload is not None))

    def write_event(self, kind, payload, **kw):
        self.rows.append((kind, payload["content"]))

    def write_notification(self, message, level):
        self.rows.append(("notice", level, message))


def test_a_prompt_drawn_too_late_is_sent_when_it_shows_and_not_glued_to_the_next(pane, monkeypatch):
    monkeypatch.setattr(tmux, "LANDING_WAIT_S", 1.5)
    monkeypatch.setattr(tmux, "SLOW_LANDING_S", 1.0)
    monkeypatch.setattr(tmux, "_slow_at", 0.0)
    session = pane(4.0)
    feed = Feed()
    assert daemon.forward_text(feed, session, "claude", "first prompt") is False
    assert "GOT" not in screen(session)  # no Enter on text nobody saw
    monkeypatch.setattr(os, "getloadavg", lambda: (160.0, 150.0, 140.0))
    daemon.report_undelivered(feed)
    assert feed.rows[-1] == ("notice", "error", daemon.BUSY_UNDELIVERED_NOTICE)

    # Not drawn yet: nothing to send.
    assert daemon.deliver_late(feed, session) is False
    deadline = time.time() + 10
    while "first prompt" not in screen(session) and time.time() < deadline:
        time.sleep(0.2)
    # The user sends again, as the notice of old asked: the first goes alone, then the second.
    monkeypatch.setattr(tmux, "LANDING_WAIT_S", 20.0)
    assert daemon.forward_text(feed, session, "claude", "second prompt") is True
    deadline = time.time() + 10
    while "GOT: second prompt" not in screen(session) and time.time() < deadline:
        time.sleep(0.2)
    got = [ln.strip() for ln in screen(session).splitlines() if ln.startswith("GOT")]
    assert got == ["GOT: first prompt", "GOT: second prompt"]
    assert ("message", "first prompt") in feed.rows and ("notice", "info", daemon.LATE_NOTICE) in feed.rows
    assert feed.rows.index(("message", "first prompt")) < feed.rows.index(("message", "second prompt"))
    assert daemon.deliver_late(feed, session) is False  # once


def test_the_notice_on_a_computer_that_is_not_busy_is_the_plain_one(monkeypatch):
    monkeypatch.setattr(tmux, "_slow_at", 0.0)
    monkeypatch.setattr(os, "getloadavg", lambda: (0.5, 0.5, 0.5))
    feed = Feed()
    daemon.report_undelivered(feed)
    assert feed.rows == [("notice", "error", daemon.UNDELIVERED_NOTICE)]
    monkeypatch.setattr(os, "getloadavg", lambda: (160.0, 150.0, 140.0))
    daemon.report_undelivered(feed)
    assert feed.rows[-1] == ("notice", "error", daemon.BUSY_UNDELIVERED_NOTICE)
