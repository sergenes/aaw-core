"""`aaw-term`: tmux's arguments in, tmux's output and exit codes out, for the commands the
engine uses (see host/tmux.py). Anything else is "unknown command", exit 1.

  new-session -d -s NAME [-c DIR] [-x W] [-y H] [-e K=V]... [COMMAND]
  has-session -t T            list-sessions [-F FMT]        kill-session -t T
  kill-server                 send-keys -t T [-l] [--] KEY...
  load-buffer -b B -|FILE     paste-buffer [-p] [-d] [-r] -b B -t T
  capture-pane -t T -p [-S N] display-message -p [-t T] FMT
  list-panes (-a | -t T) [-F FMT]                          show-environment -t T [NAME]
  resize-window -t T (-x W -y H | -A)                      set-window-option [-u] -t T OPTION [VALUE]
  attach-session -t T  (or attach, a)

Targets are tmux's exact form, "=name:" (tmux_run writes them so); a bare name works too.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time
import uuid
from pathlib import Path

from aaw_core.host.winterm import registry
from aaw_core.host.winterm.keys import keys_bytes

DEFAULT_COLS, DEFAULT_ROWS = 80, 24


class Usage(Exception):
    pass


def _target(t: str | None) -> str:
    if not t:
        raise Usage("no target")
    t = t.removeprefix("=")
    return t.split(":", 1)[0]


def _parse(args: list[str], flags: str, valued: str) -> tuple[dict, list[str]]:
    """getopt for tmux: ``flags`` take no value, ``valued`` take one; repeated -e collects."""
    opts: dict = {}
    rest: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            rest.extend(args[i + 1:])
            break
        if a.startswith("-") and len(a) >= 2 and a != "-":
            for j, ch in enumerate(a[1:], start=1):
                if ch in valued:
                    value = a[j + 1:] or (args[i + 1] if i + 1 < len(args) else None)
                    if value is None:
                        raise Usage(f"-{ch} expects an argument")
                    if not a[j + 1:]:
                        i += 1
                    opts.setdefault(ch, []).append(value)
                    break
                if ch in flags:
                    opts[ch] = True
                else:
                    raise Usage(f"unknown flag -{ch}")
            i += 1
            continue
        rest.extend(args[i:])
        break
    return opts, rest


def _one(opts: dict, key: str, default=None):
    v = opts.get(key)
    return v[-1] if isinstance(v, list) else (default if v is None else v)


def _expand(fmt: str, info: dict | None) -> str:
    info = info or {}
    values = {
        "session_name": info.get("name", ""),
        "session_attached": str(info.get("attached", 0)),
        "session_created": str(info.get("created", 0)),
        "pane_current_path": info.get("cwd", ""),
        "pane_pid": str(info.get("pid", "")),
        "pane_dead": "1" if info.get("ended") else "0",
        "window_width": str(info.get("cols", "")),
        "window_height": str(info.get("rows", "")),
        "aaw_agent_running": "1" if info.get("agent_alive") else "0",
    }
    return re.sub(r"#\{([a-z_]+)\}", lambda m: values.get(m.group(1), ""), fmt)


def _no_server() -> str:
    return f"no server running on {registry.base_dir()}"


def _live() -> list[dict]:
    out = []
    for name in registry.names():
        info = registry.request(name, "info")
        if info and "error" not in info:
            out.append(info)
    return out


def _info_or_fail(target: str) -> dict:
    info = registry.request(target, "info")
    if not info or "error" in info:
        raise LookupError(f"can't find session: {target}" if registry.names() else _no_server())
    return info


# -- the commands


def new_session(args: list[str]) -> int:
    opts, rest = _parse(args, "dPA", "scxyeEnFt")
    name = _one(opts, "s") or f"{len(registry.names())}"
    if registry.request(name, "info"):
        print(f"duplicate session: {name}", file=sys.stderr)
        return 1
    cwd = _one(opts, "c") or os.getcwd()
    session_env = dict(e.split("=", 1) for e in opts.get("e", []) if "=" in e)
    env = {**os.environ, **session_env}
    env.setdefault("TERM", "xterm-256color")
    env.pop("TMUX", None)
    command = " ".join(rest).strip()
    if command:
        argv = split_command(command)
    else:
        argv = [os.environ.get("COMSPEC", "cmd.exe")] if registry.WINDOWS else [os.environ.get("SHELL", "/bin/sh")]
    spec = {"name": name, "cwd": str(cwd), "env": env, "session_env": session_env, "argv": argv,
            "cols": int(_one(opts, "x") or DEFAULT_COLS), "rows": int(_one(opts, "y") or DEFAULT_ROWS)}
    spec_path = registry.sessions_dir() / f".spec-{uuid.uuid4().hex}.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    if not registry.WINDOWS:
        spec_path.chmod(0o600)
    _spawn_host(spec_path)
    end = time.monotonic() + 8  # inside the 10 s create_session gives the whole command
    while time.monotonic() < end:
        if registry.request(name, "info"):
            return 0
        time.sleep(0.05)
    spec_path.unlink(missing_ok=True)
    print(f"aaw-term: the host for {name} did not start", file=sys.stderr)
    try:
        log = (registry.base_dir() / "host.log").read_text(encoding="utf-8", errors="replace")
        print("\n".join(log.splitlines()[-15:]), file=sys.stderr)
    except OSError:
        pass
    return 1


def split_command(command: str) -> list[str]:
    """The words of a command line. Windows paths keep their backslashes there, and the
    quotes around a path with spaces come off ("C:\\Program Files\\x.exe" is one word)."""
    if not registry.WINDOWS:
        return shlex.split(command)
    words = shlex.split(command, posix=False)
    return [w[1:-1] if len(w) >= 2 and w[0] == w[-1] == '"' else w for w in words]


def _spawn_host(spec_path: Path) -> None:
    cmd = [sys.executable, "-m", "aaw_core.host.winterm", "_host", str(spec_path)]
    log = open(registry.base_dir() / "host.log", "ab")  # noqa: SIM115 - handed to the child
    kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": log, "stderr": log, "close_fds": True}
    if registry.WINDOWS:
        # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP: a hidden console of its own. With none
        # (DETACHED_PROCESS) pywinpty allocates one, and Windows Terminal shows it as an
        # empty window titled python.exe (seen in the first VM run, 2026-12-07).
        detached = 0x08000000 | 0x00000200
        try:  # out of the caller's job, so a service manager stopping the engine spares it
            subprocess.Popen(cmd, creationflags=detached | 0x01000000, **kwargs)  # CREATE_BREAKAWAY_FROM_JOB
            return
        except OSError:
            subprocess.Popen(cmd, creationflags=detached, **kwargs)
            return
    subprocess.Popen(cmd, start_new_session=True, **kwargs)


def has_session(args: list[str]) -> int:
    opts, _ = _parse(args, "", "t")
    _info_or_fail(_target(_one(opts, "t")))
    return 0


def list_sessions(args: list[str]) -> int:
    opts, _ = _parse(args, "", "Ff")
    live = _live()
    if not live:
        print(_no_server(), file=sys.stderr)
        return 1
    fmt = _one(opts, "F") or "#{session_name}: 1 windows (created #{session_created})"
    for info in live:
        print(_expand(fmt, info))
    return 0


def kill_session(args: list[str]) -> int:
    opts, _ = _parse(args, "a", "t")
    target = _target(_one(opts, "t"))
    _info_or_fail(target)
    registry.request(target, "kill")
    _wait_gone(target)
    return 0


def kill_server(args: list[str]) -> int:
    names = registry.names()
    if not names:
        print(_no_server(), file=sys.stderr)
        return 1
    for name in names:
        registry.request(name, "kill")
    for name in names:
        _wait_gone(name)
    return 0


def _wait_gone(name: str, seconds: float = 5.0) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end and registry.read_entry(name):
        if registry.connect(name) is None:
            break
        time.sleep(0.05)


def send_keys(args: list[str]) -> int:
    opts, keys = _parse(args, "lHMRX", "tN")
    target = _target(_one(opts, "t"))
    _info_or_fail(target)
    registry.request(target, "keys", data=keys_bytes(keys, literal=bool(opts.get("l"))))
    return 0


def load_buffer(args: list[str]) -> int:
    opts, rest = _parse(args, "w", "bt")
    name = _one(opts, "b") or "buffer0"
    src = rest[0] if rest else "-"
    data = sys.stdin.buffer.read() if src == "-" else Path(src).read_bytes()
    (registry.buffers_dir() / registry.safe(name)).write_bytes(data)
    return 0


def paste_buffer(args: list[str]) -> int:
    opts, _ = _parse(args, "dpr", "bst")
    target = _target(_one(opts, "t"))
    _info_or_fail(target)
    path = registry.buffers_dir() / registry.safe(_one(opts, "b") or "buffer0")
    try:
        text = path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        print("no buffer", file=sys.stderr)
        return 1
    registry.request(target, "paste", text=text, bracketed=bool(opts.get("p")), raw=bool(opts.get("r")))
    if opts.get("d"):
        path.unlink(missing_ok=True)
    return 0


def capture_pane(args: list[str]) -> int:
    opts, _ = _parse(args, "pJNeCaq", "tSEb")
    target = _target(_one(opts, "t"))
    _info_or_fail(target)
    start = _one(opts, "S")
    history = 0
    if start == "-":
        history = 10**9
    elif start:
        history = max(0, -int(start))
    reply = registry.request(target, "capture", history=history) or {}
    sys.stdout.write(reply.get("text", ""))
    return 0


def display_message(args: list[str]) -> int:
    opts, rest = _parse(args, "paIv", "tFc")
    fmt = _one(opts, "F") or " ".join(rest)
    target = _one(opts, "t")
    info = _info_or_fail(_target(target)) if target else None
    print(_expand(fmt, info))
    return 0


def list_panes(args: list[str]) -> int:
    opts, _ = _parse(args, "as", "tFf")
    fmt = _one(opts, "F") or "#{session_name}: [#{window_width}x#{window_height}]"
    if opts.get("a"):
        live = _live()
        if not live:
            print(_no_server(), file=sys.stderr)
            return 1
    else:
        live = [_info_or_fail(_target(_one(opts, "t")))]
    for info in live:
        print(_expand(fmt, info))
    return 0


def show_environment(args: list[str]) -> int:
    opts, rest = _parse(args, "gsh", "t")
    info = _info_or_fail(_target(_one(opts, "t")))
    env = info.get("env") or {}
    if rest:
        if rest[0] not in env:
            print(f"unknown variable: {rest[0]}", file=sys.stderr)
            return 1
        print(f"{rest[0]}={env[rest[0]]}")
        return 0
    for k, v in env.items():
        print(f"{k}={v}")
    return 0


def resize_window(args: list[str]) -> int:
    opts, _ = _parse(args, "ADLRUa", "txy")
    target = _target(_one(opts, "t"))
    _info_or_fail(target)
    if opts.get("A"):
        registry.request(target, "resize", auto=True)
    else:
        registry.request(target, "resize", cols=_one(opts, "x"), rows=_one(opts, "y"))
    return 0


def set_window_option(args: list[str]) -> int:
    """The engine only unsets window-size after a resize; the host's own size rule covers it."""
    opts, _ = _parse(args, "aFgoqu", "t")
    if opts.get("t"):
        _info_or_fail(_target(_one(opts, "t")))
    return 0


def attach_session(args: list[str]) -> int:
    opts, _ = _parse(args, "dErx", "tcf")
    target = _target(_one(opts, "t") or (registry.names() or [""])[-1])
    _info_or_fail(target)
    from aaw_core.host.winterm.attach import attach

    return attach(target)


COMMANDS = {
    "new-session": new_session, "new": new_session,
    "has-session": has_session, "has": has_session,
    "list-sessions": list_sessions, "ls": list_sessions,
    "kill-session": kill_session,
    "kill-server": kill_server,
    "send-keys": send_keys, "send": send_keys,
    "load-buffer": load_buffer, "loadb": load_buffer,
    "paste-buffer": paste_buffer, "pasteb": paste_buffer,
    "capture-pane": capture_pane, "capturep": capture_pane,
    "display-message": display_message, "display": display_message,
    "list-panes": list_panes, "lsp": list_panes,
    "show-environment": show_environment, "showenv": show_environment,
    "resize-window": resize_window, "resizew": resize_window,
    "set-window-option": set_window_option, "setw": set_window_option,
    "attach-session": attach_session, "attach": attach_session, "a": attach_session,
}


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["_host"]:
        from aaw_core.host.winterm.host import run

        return run(argv[1])
    if not argv:
        print(__doc__.strip(), file=sys.stderr)
        return 1
    if registry.WINDOWS:  # the screen holds box drawing; the console code page cannot print it
        for stream in (sys.stdout, sys.stderr):
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    cmd, args = argv[0], argv[1:]
    fn = COMMANDS.get(cmd)
    if fn is None:
        print(f"unknown command: {cmd}", file=sys.stderr)
        return 1
    try:
        return fn(args)
    except Usage as e:
        print(f"usage: {cmd}: {e}", file=sys.stderr)
        return 1
    except LookupError as e:
        print(e.args[0] if e.args else e, file=sys.stderr)
        return 1
