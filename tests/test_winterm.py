"""aaw-term, the engine's tmux on Windows (aaw_core/host/winterm). It runs here too, with a
pty in place of ConPTY, so these tests run on every platform; the Windows CI job is where
it matters. The second half drives it through the engine's own tmux.py functions, the way
the daemon does on Windows."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

pyte = pytest.importorskip("pyte")

from aaw_core.host import tmux  # noqa: E402 - after the skip above
from aaw_core.host.detect import SESSION_ENDED_SENTINEL, session_ended  # noqa: E402
from aaw_core.host.winterm import cli, keys, screen  # noqa: E402

PASTED = re.compile(r"you said: (<paste>)?pasted words(</paste>)?")

FAKE_AGENT = r'''
import sys
sys.stdout.write("\x1b[?2004h")  # asks for bracketed paste, as Claude Code does
print("fake agent ready", flush=True)
while True:
    try:
        line = input()
    except EOFError:
        break
    line = line.replace("\x1b[200~", "<paste>").replace("\x1b[201~", "</paste>")
    print(f"you said: {line}", flush=True)
    if line == "/exit":
        break
'''


# -- pieces


def test_key_names_are_what_a_terminal_sends():
    assert keys.keys_bytes(["Enter", "Down", "C-c", "BTab", "Escape", "y"]) == "\r\x1b[B\x03\x1b[Z\x1by"
    assert keys.keys_bytes(["C-o", "Space", "Tab", "Up"]) == "\x0f \t\x1b[A"
    assert keys.keys_bytes(["Enter", "C-c"], literal=True) == "EnterC-c"


def test_arguments_parse_as_tmux_does():
    opts, rest = cli._parse(["-d", "-s", "aaw-x", "-c", "/p", "-x200", "-e", "A=1", "-e", "B=2", "claude --continue"],
                            "dPA", "scxyeEnFt")
    assert opts["d"] is True and opts["s"] == ["aaw-x"] and opts["x"] == ["200"]
    assert opts["e"] == ["A=1", "B=2"] and rest == ["claude --continue"]
    opts, rest = cli._parse(["-t", "=s:", "-l", "--", "-not a flag"], "lHMRX", "tN")
    assert opts["l"] is True and rest == ["-not a flag"]
    assert cli._target("=aaw-ideas:") == "aaw-ideas" and cli._target("aaw-ideas") == "aaw-ideas"


def test_windows_command_lines_split_without_their_quotes(monkeypatch):
    monkeypatch.setattr(cli.registry, "WINDOWS", True)
    line = r'"C:\Program Files\Py\python.exe" "C:\Temp\fake agent.py" --continue'
    assert cli.split_command(line) == [r"C:\Program Files\Py\python.exe", r"C:\Temp\fake agent.py", "--continue"]
    assert cli.split_command("claude --continue") == ["claude", "--continue"]


def test_formats_expand_like_tmux():
    info = {"name": "aaw-x", "attached": 0, "cwd": "/p", "pid": 7, "cols": 120, "rows": 40, "agent_alive": True}
    assert cli._expand("#{session_name}|#{session_attached}|#{pane_current_path}", info) == "aaw-x|0|/p"
    assert cli._expand("#{window_width} #{window_height}", info) == "120 40"
    assert cli._expand("#{aaw_agent_running} #{pane_dead}", info) == "1 0"
    assert cli._expand("ok", None) == "ok"


def test_the_screen_answers_queries_and_survives_private_forms():
    sent = []
    s = screen.Screen(100, 30)
    s.reply = sent.append
    stream = pyte.Stream(s)
    stream.feed("\x1b[?996n\x1b[>4;?m\x1b[6n")  # Copilot's and Gemini's: pyte raised on both
    assert "\x1b[1;1R" in sent  # the cursor position, answered by pyte
    assert "\x1b[?997;1n" in s.answers("\x1b[?996n")
    assert "\x1b[?2026;2$y" in s.answers("\x1b[?2026$p")
    assert "\x1b[8;30;100t" in s.answers("\x1b[18t")
    s.note_modes("\x1b[?2004h")
    assert s.bracketed_paste is True


def test_scrollback_is_kept_and_returned_oldest_first():
    s = screen.Screen(20, 3)
    stream = pyte.Stream(s)
    stream.feed("\r\n".join(f"line {i}" for i in range(8)))
    assert s.visible() == ["line 5", "line 6", "line 7"]
    assert s.scrollback(2) == ["line 3", "line 4"]


# -- the command, with a real session


@pytest.fixture
def term(tmp_path, monkeypatch):
    """A private set of sessions, an aaw-term the engine can run, and the fake agent."""
    # Short: a Unix socket path is capped at 104 bytes on macOS.
    base = tempfile.mkdtemp(prefix="aawt-", dir=None if sys.platform == "win32" else "/tmp")
    monkeypatch.setenv("TMUX_TMPDIR", base)
    root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("PYTHONPATH", f"{root}{os.pathsep}{os.environ.get('PYTHONPATH', '')}")
    if sys.platform == "win32":
        # The console script pip installs, as the engine runs it. Not a .cmd wrapper: cmd.exe
        # would read the "|" in a -F format as a pipe.
        exe = shutil.which("aaw-term")
        if not exe:
            pytest.skip("aaw-term is not installed (pip install -e .)")
        shim = Path(exe)
    else:
        shim = tmp_path / "aaw-term"
        shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m aaw_core.host.winterm "$@"\n', encoding="utf-8")
        shim.chmod(0o755)
    monkeypatch.setattr(tmux, "_TMUX_BIN", str(shim))
    agent = tmp_path / "fake_agent.py"
    agent.write_text(FAKE_AGENT, encoding="utf-8")
    yield f'"{sys.executable}" "{agent}"' if sys.platform == "win32" else f"{sys.executable} {agent}"
    tmux.tmux_run(["kill-server"], capture_output=True)
    shutil.rmtree(base, ignore_errors=True)


def run(*args: str, **kw) -> subprocess.CompletedProcess:
    return tmux.tmux_run(list(args), capture_output=True, text=True, timeout=15, **kw)


def wait_for(pred, timeout: float = 15.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.1)
    return False


def test_no_sessions_reads_as_no_server(term):
    r = run("list-sessions", "-F", "#{session_name}")
    assert r.returncode == 1 and "no server running" in r.stderr
    assert tmux.session_confirmed_gone("aaw-none")
    assert not tmux.has_session("aaw-none")


def test_a_session_runs_reads_types_and_ends(term, tmp_path):
    r = run("new-session", "-d", "-s", "aaw-t", "-c", str(tmp_path), "-x", "100", "-y", "30",
            "-e", "AAW_AGENT=claude", term)
    assert r.returncode == 0, r.stderr
    assert run("new-session", "-d", "-s", "aaw-t", term).stderr.startswith("duplicate session")
    assert tmux.has_session("aaw-t")
    assert wait_for(lambda: "fake agent ready" in tmux.visible_pane("aaw-t"))

    assert run("show-environment", "-t", "aaw-t", "AAW_AGENT").stdout.strip() == "AAW_AGENT=claude"
    assert run("display-message", "-p", "-t", "aaw-t", "#{window_width} #{window_height}").stdout.strip() == "100 30"
    panes = run("list-panes", "-a", "-F", "#{session_name}|#{session_attached}|#{pane_current_path}").stdout
    assert panes.strip() == f"aaw-t|0|{tmp_path}"

    assert tmux.send_keys("aaw-t", "h", "i", "Enter")
    assert wait_for(lambda: "you said: hi" in tmux.visible_pane("aaw-t"))
    assert run("send-keys", "-t", "aaw-t", "-l", "--", "Enter as text").returncode == 0
    assert tmux.send_keys("aaw-t", "Enter")
    assert wait_for(lambda: "you said: Enter as text" in tmux.visible_pane("aaw-t"))

    # a paste comes in brackets, because the agent asked for them
    assert run("load-buffer", "-b", "b1", "-", input="pasted words").returncode == 0
    assert run("paste-buffer", "-p", "-d", "-b", "b1", "-t", "aaw-t").returncode == 0
    assert tmux.send_keys("aaw-t", "Enter")
    # (Windows' console takes the brackets off before a line-reading program sees them;
    # agents that read raw input, as Claude Code does, get them.)
    assert wait_for(lambda: PASTED.search(tmux.visible_pane("aaw-t")))

    # resize, and back to the size it was set to
    run("resize-window", "-t", "aaw-t", "-x", "120", "-y", "40")
    assert tmux._window_size("aaw-t") == (120, 40)
    run("resize-window", "-A", "-t", "aaw-t")
    assert run("set-window-option", "-u", "-t", "aaw-t", "window-size").returncode == 0
    assert tmux._window_size("aaw-t") == (100, 30)

    # the agent exits: the ended line, the pane stays, and the engine sees the agent gone
    assert not tmux.agent_gone("aaw-t")
    assert tmux.send_keys("aaw-t", "/", "e", "x", "i", "t", "Enter")
    assert wait_for(lambda: session_ended(tmux.visible_pane("aaw-t")))
    assert SESSION_ENDED_SENTINEL in tmux.pane("aaw-t")
    assert wait_for(lambda: tmux.agent_gone("aaw-t"))
    assert tmux.has_session("aaw-t")
    tmux.send_keys("aaw-t", "Enter")  # "Press Enter to close"
    assert wait_for(lambda: not tmux.has_session("aaw-t"))
    assert tmux.session_confirmed_gone("aaw-t")


def test_the_engine_starts_and_drives_a_session(term, tmp_path, monkeypatch):
    """tmux.create_session and tmux.send_text, as the daemon calls them on Windows."""
    monkeypatch.setattr(tmux, "agent_command", lambda agent, project_dir: term)
    monkeypatch.setattr(tmux.compat, "WINDOWS", True)  # the host writes the ended line, not bash
    ok, err = tmux.create_session("aaw-e", tmp_path, "scoot", "e")
    assert ok, err
    assert wait_for(lambda: "fake agent ready" in tmux.visible_pane("aaw-e"))
    assert run("show-environment", "-t", "aaw-e", "AAW_PROJECT").stdout.strip() == "AAW_PROJECT=e"
    assert tmux._window_size("aaw-e") == (200, 50)
    assert tmux.send_text("hello from the phone", "aaw-e", agent="codex")
    assert wait_for(lambda: "you said: hello from the phone" in tmux.visible_pane("aaw-e"))
    assert tmux.send_text("two\nlines", "aaw-e", agent="codex")
    assert wait_for(lambda: re.search(r"you said: (<paste>)?two", tmux.pane("aaw-e")))
    assert run("kill-session", "-t", "aaw-e").returncode == 0
    assert not tmux.has_session("aaw-e")


def test_a_session_outlives_the_process_that_started_it(term, tmp_path):
    """The reason for a host per session: tmux keeps agents alive when the engine
    restarts. Here the starter is a separate Python that exits at once."""
    code = ("import subprocess,sys;"
            f"sys.exit(subprocess.run([{str(tmux._TMUX_BIN)!r},'new-session','-d','-s','aaw-o',{term!r}]).returncode)")
    assert subprocess.run([sys.executable, "-c", code], timeout=30, check=False).returncode == 0
    assert wait_for(lambda: "fake agent ready" in tmux.visible_pane("aaw-o"))
    time.sleep(1.0)
    assert tmux.has_session("aaw-o")
    tmux.send_keys("aaw-o", "s", "t", "i", "l", "l", "Enter")
    assert wait_for(lambda: "you said: still" in tmux.visible_pane("aaw-o"))


def test_screen_swallows_what_tmux_swallows():
    """Claude Code's kitty graphics query and keyboard stack showed as text (2026-12-07)."""
    from aaw_core.host.winterm.screen import swallow
    out, tail = swallow("", "a\x1b_Gi=31,s=1,v=1,a=q,t=d,f=24;AAAA\x1b\\b\x1b[>1uc\x1b[<ud\x1b[=1;1ue\x1b[1mf")
    assert (out, tail) == ("abcde\x1b[1mf", "")


def test_screen_swallow_keeps_a_cut_off_string_for_the_next_read():
    from aaw_core.host.winterm.screen import swallow
    out, tail = swallow("", "x\x1b_Gi=31,s=1")
    assert (out, tail) == ("x", "\x1b_Gi=31,s=1")
    out, tail = swallow(tail, ";AAAA\x1b")
    assert (out, tail) == ("", "\x1b_Gi=31,s=1;AAAA\x1b")
    out, tail = swallow(tail, "\\y")
    assert (out, tail) == ("y", "")
    out, tail = swallow("", "z\x1b")
    assert (out, tail) == ("z", "\x1b")
    assert swallow(tail, "[1m") == ("\x1b[1m", "")
