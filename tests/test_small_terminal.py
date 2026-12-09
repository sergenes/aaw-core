"""A long prompt typed into a small terminal.

Seen 2026-12-09: the session's Terminal window was a small tile, and a phone's prompt of
some 600 characters filled all of it. Claude Code keeps the end of its input in view, so
the first line and the "❯" in front of it had scrolled away. The daemon looked for the
start of the text, did not find it, did not press Enter and wrote "Your message did not
reach the session", with the whole prompt sitting in the input.

Real tmux on a private server, 80 by 8, and a fake agent that draws its input the way
Claude Code does: wrapped at words, the end in view."""

from __future__ import annotations

import shutil
import sys
import tempfile
import textwrap
import time

import pytest

from aaw_core.host import tmux

pytestmark = pytest.mark.unix_only

SMALL_AGENT = r'''
import os, select, shutil, sys, textwrap, tty
fd = sys.stdin.fileno()
tty.setraw(fd)
typed, got = "", []
def draw():
    cols, rows = shutil.get_terminal_size()
    field = textwrap.wrap(typed, cols - 4) or [""]
    field = ["❯ " + field[0]] + ["  " + ln for ln in field[1:]]
    body = got + ["─" * cols] + field
    body = body[-(rows - 2):]  # the end of the input stays in view; what is above scrolls away
    sys.stdout.write("\x1b[2J\x1b[H" + "\r\n".join(body + ["─" * cols, "  auto mode on"]))
    sys.stdout.flush()
draw()
while True:
    ready, _, _ = select.select([fd], [], [], 0.05)
    if not ready:
        continue
    data = os.read(fd, 65536).decode("utf-8", "replace").replace("\x1b[200~", "").replace("\x1b[201~", "")
    for ch in data:
        if ch in "\r\n":
            got.append("GOT: " + typed[:30] + " ... " + typed[-20:])
            typed = ""
        else:
            typed += ch
    draw()
'''

LONG = ("agreed, but i have some extras, we need to update appstore header and search banners to include two "
        "extra badges Grok Build and Copilot, same update for OG-image on website, maybe add Windows comming "
        "soon (og image have a liitle real estate let's get rid of grok and cursor pills there, will have grok "
        "build instead grok and copilot instead of cursor), and ofcourse website should be updated where "
        "nececery adding the copilot, grok and cursor removing from og image only this time! I will test "
        "android, tell me when you ready for my sign-off")


@pytest.fixture
def small(tmp_path, monkeypatch):
    if not shutil.which("tmux"):
        pytest.skip("no tmux")
    tmux_dir = tempfile.mkdtemp(prefix="aaw-small-", dir="/tmp")
    monkeypatch.setenv("TMUX_TMPDIR", tmux_dir)
    monkeypatch.delenv("TMUX", raising=False)
    script = tmp_path / "small_agent.py"
    script.write_text(SMALL_AGENT, encoding="utf-8")
    tmux.tmux_run(["new-session", "-d", "-s", "aaw-small", "-x", "80", "-y", "8", f"{sys.executable} {script}"],
                  capture_output=True, check=True)
    deadline = time.time() + 10
    while "❯" not in tmux.visible_pane("aaw-small") and time.time() < deadline:
        time.sleep(0.1)
    try:
        yield "aaw-small"
    finally:
        tmux.tmux_run(["kill-server"], capture_output=True)
        shutil.rmtree(tmux_dir, ignore_errors=True)


def test_a_long_prompt_whose_start_scrolled_out_of_a_small_terminal_is_sent(small, monkeypatch):
    monkeypatch.setattr(tmux, "LANDING_WAIT_S", 3.0)
    assert tmux.send_text(LONG, small, "claude") is True
    screen = tmux.visible_pane(small)
    assert "GOT: agreed, but i have some extras ... eady for my sign-off" in screen
    assert small not in tmux._unconfirmed


def test_the_end_of_a_text_is_read_across_the_rows_it_wraps_over():
    rows = textwrap.wrap(LONG, 76)
    pane = "\n".join(["  " + ln for ln in rows[-5:]] + ["─" * 80, "  auto mode on"])
    end = tmux._end_of(LONG)
    assert end and tmux._end_shows(pane, end)
    # Not the same words further up, out of the rows an input is drawn in.
    assert not tmux._end_shows("\n".join(["  " + ln for ln in rows[-2:]] + ["x"] * 12), end)
    # A short text has no end to look for: its start is what the pane shows.
    assert tmux._end_of("continue") == ""
    assert not tmux._end_shows(pane, "")
