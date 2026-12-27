"""The engine imports and runs on Windows too (2026-12-07): what differs lives in
aaw_core/compat.py, and these tests keep new code from bringing a Unix-only call back."""

from __future__ import annotations

import ast
import multiprocessing
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from aaw_core import compat

PACKAGE = Path(compat.__file__).parent
UNIX_ONLY = {"fcntl", "termios", "pwd", "grp", "resource"}
UNIX_ONLY_OS = {"getuid", "geteuid", "uname", "WNOHANG", "fork", "setsid", "killpg", "getpgid"}


# Split by platform on purpose: the pty half runs only off Windows, where aaw-term's host
# is tested (the engine uses aaw-term on Windows alone).
PLATFORM_SPLIT = {PACKAGE / "compat.py", PACKAGE / "host" / "winterm" / "ptys.py"}


def _sources(skip=PLATFORM_SPLIT):
    for path in sorted(PACKAGE.rglob("*.py")):
        if path not in skip:
            yield path, ast.parse(path.read_text(encoding="utf-8"))


def test_unix_only_modules_and_calls_stay_in_compat():
    found = []
    for path, tree in _sources():
        for node in ast.walk(tree):
            top_level_import = isinstance(node, ast.Import) and node.col_offset == 0
            if top_level_import and any(a.name in UNIX_ONLY for a in node.names):
                found.append(f"{path.name}:{node.lineno} imports a Unix-only module")
            if (isinstance(node, ast.Attribute) and node.attr in UNIX_ONLY_OS
                    and isinstance(node.value, ast.Name) and node.value.id == "os"):
                found.append(f"{path.name}:{node.lineno} os.{node.attr}")
    assert found == []


def test_text_files_are_opened_as_utf_8():
    """Windows reads text in its own code page unless told: an agent's screen with "❯"
    failed to decode there."""
    found = []
    for path, tree in _sources(skip={PACKAGE / "compat.py"}):
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _text_call_without_encoding(node):
                found.append(f"{path.name}:{node.lineno}")
    assert found == []


def _text_call_without_encoding(node: ast.Call) -> bool:
    if any(k.arg == "encoding" for k in node.keywords):
        return False
    f = node.func
    on_os = isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "os"
    if isinstance(f, ast.Attribute) and f.attr in ("read_text", "write_text"):
        return True
    is_open = isinstance(f, ast.Name) and f.id == "open"
    is_fdopen = isinstance(f, ast.Attribute) and f.attr == "fdopen" and on_os
    if is_open or is_fdopen:
        mode_at = 1
    elif isinstance(f, ast.Attribute) and f.attr == "open" and not on_os:
        mode_at = 0  # Path.open(mode)
    else:
        return False
    mode = node.args[mode_at] if len(node.args) > mode_at else None
    mode = next((k.value for k in node.keywords if k.arg == "mode"), mode)
    text = mode.value if isinstance(mode, ast.Constant) else "r"
    return "b" not in str(text)


def _hold(path: str, ready) -> None:
    with open(path, "a+", encoding="utf-8") as f, compat.locked(f):
        ready.set()
        time.sleep(0.8)
        f.write("first\n")


def test_locked_makes_a_second_writer_wait(tmp_path):
    path = tmp_path / "log.jsonl"
    path.write_text("", encoding="utf-8")
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    holder = ctx.Process(target=_hold, args=(str(path), ready))
    holder.start()
    try:
        assert ready.wait(20)
        assert path.read_text(encoding="utf-8") == ""  # a reader is never blocked
        started = time.monotonic()
        with open(path, "a+", encoding="utf-8") as f, compat.locked(f):
            waited = time.monotonic() - started
            f.write("second\n")
    finally:
        holder.join(20)
    assert waited >= 0.3
    assert path.read_text(encoding="utf-8") == "first\nsecond\n"


def test_uid_and_ownership_on_this_system():
    st = os.stat(Path.home())
    if compat.WINDOWS:
        assert compat.uid() is None and compat.owned_by_me(st)
    else:
        assert compat.uid() == os.getuid() and compat.owned_by_me(st)
    assert compat.nodename()


def test_reaped_is_false_for_a_process_that_is_not_our_child():
    assert compat.reaped(os.getpid()) is False


def test_pid_alive_sees_a_running_and_a_finished_process():
    import subprocess
    import sys
    assert compat.pid_alive(os.getpid())
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    assert not compat.pid_alive(child.pid)


def test_pid_alive_never_signals_on_windows(monkeypatch):
    """os.kill(pid, 0) is Ctrl+C to the whole console on Windows: it stopped the
    supervisor and every daemon in the first real Windows run."""
    if not compat.WINDOWS:
        return
    monkeypatch.setattr(os, "kill", lambda *a: (_ for _ in ()).throw(AssertionError("os.kill called")))
    assert compat.pid_alive(os.getpid())


def test_popen_detached_runs_in_its_own_session_or_group(tmp_path, monkeypatch):
    import subprocess
    import sys
    out = tmp_path / "out.txt"
    proc = compat.popen_detached([sys.executable, "-c", f"open({str(out)!r}, 'w').write('ok')"])
    assert proc.wait(timeout=30) == 0
    assert out.read_text() == "ok"
    seen: dict = {}
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: seen.update(kw))
    compat.popen_detached(["x"], stdin=subprocess.DEVNULL)
    if compat.WINDOWS:
        assert seen["creationflags"] & 0x00000200  # CREATE_NEW_PROCESS_GROUP
    else:
        assert seen["start_new_session"] is True


def test_a_program_started_as_owned_is_a_plain_child_on_unix():
    if compat.WINDOWS:
        return
    proc, job = compat.popen_owned([sys.executable, "-c", "print('hi')"], stdout=subprocess.PIPE, text=True)
    assert (proc.communicate(timeout=20)[0].strip(), job) == ("hi", None)


@pytest.mark.skipif(not compat.WINDOWS, reason="jobs are Windows' own")
def test_what_an_owned_program_started_ends_with_its_job(tmp_path):
    """npm's claude is a .cmd: cmd.exe in front of the agent. Stop in a turn ended cmd.exe
    and left the agent at work (2026-12-27)."""
    script = tmp_path / "agent.cmd"
    script.write_text(f'@"{sys.executable}" -c "import os, time; print(os.getpid(), flush=True); time.sleep(60)"\n',
                      encoding="utf-8")
    proc, job = compat.popen_owned([str(script)], stdout=subprocess.PIPE, text=True)
    agent = int(proc.stdout.readline())
    assert job and agent != proc.pid
    proc.terminate()
    proc.wait(timeout=10)
    assert compat.pid_alive(agent), "ending cmd.exe does not reach the agent"
    compat.win_close(job)
    deadline = time.time() + 10
    while compat.pid_alive(agent) and time.time() < deadline:
        time.sleep(0.1)
    assert not compat.pid_alive(agent)


def test_output_with_a_character_the_code_page_lacks(monkeypatch):
    import io
    out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    monkeypatch.setattr(compat, "WINDOWS", True)
    monkeypatch.setattr(compat.sys, "stdout", out)
    compat.print_anything()
    out.write("☑ Fish, café")
    out.flush()
    assert out.buffer.getvalue() == "? Fish, café".encode("cp1252")
