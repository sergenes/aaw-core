"""Session lifecycle on the computer: the tmux session, its daemon, and the keep-awake helper.

Everything the shell start/stop scripts used to do lives here, in one place, so the
rules (which daemon to kill, when the keep-awake helper is released) exist once and
the ``aaw`` command, the supervisor, and the shell integration all share them.

Process discovery goes through ``ps -A -o pid=,args=`` (POSIX, the same on macOS and
Linux) rather than pgrep patterns: a daemon is recognized by the module it runs and the
exact ``--project-id <id> --agent`` pair on its command line, so two sessions on one
folder (Claude and Codex in parallel) never kill each other's daemon.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from aaw_core import compat
from aaw_core.config import Settings, load_settings
from aaw_core.hooks.common import TMUX_PREFIX, tmux_session
from aaw_core.host import appsessions, tmux
from aaw_core.host.session_id import Known

DAEMON_MODULE = "aaw_core.daemon"
LOG_ROTATE_BYTES = 20 * 1024 * 1024
STOP_GRACE_S = 8.0  # the daemon notices tmux is gone within ~3 s and writes "stopped" itself

AGENTS = ("claude", "codex", "gemini", "grok", "cursor", "scoot", "copilot", "antigravity")
AGENT_BINARIES = {"claude": "claude", "codex": "codex", "gemini": "gemini",
                  "grok": "grok", "cursor": "cursor-agent", "scoot": "scoot", "copilot": "copilot",
                  "antigravity": "agy"}


class SessionError(Exception):
    """A start or stop that cannot proceed; the message is for the user."""


@dataclass
class Session:
    id: str  # tmux name, e.g. aaw-articles
    project: str  # id without the prefix, e.g. articles
    path: str
    attached: bool
    app: bool = False  # an app session: the agent runs with no terminal (host/appsessions.py)


# ── processes ────────────────────────────────────────────────────────────────


def _processes() -> list[tuple[int, str]]:
    """(pid, command line) of every process visible to this user."""
    if compat.WINDOWS:
        return [(pid, args) for pid, _, _, _, args in compat.win_processes() if args]
    try:
        # -ww: procps truncates args to 80 columns when stdout is not a tty (a service, CI)
        r = subprocess.run(["ps", "-A", "-ww", "-o", "pid=,args="], capture_output=True, text=True,
                           timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    out = []
    for line in r.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            out.append((int(parts[0]), parts[1]))
    return out


def _alive(pid: int) -> bool:
    """False once the process has exited. A child of this process that exited is a zombie
    until reaped, and kill -0 still answers for it (macOS has no /proc to tell), so reap
    our own children here: the supervisor spawns daemons and must see them go."""
    if compat.reaped(pid) or not compat.pid_alive(pid):
        return False
    return not _is_zombie(pid)


def _is_zombie(pid: int) -> bool:
    """Linux: a child nobody reaped answers kill -0 but is dead (seen in a container
    whose PID 1 was `sleep`). No /proc elsewhere, so False there."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        return stat.rsplit(")", 1)[1].split()[0] == "Z"
    except (OSError, IndexError):
        return False


def _terminate(pid: int, grace: float) -> None:
    """SIGTERM, wait up to `grace`, then SIGKILL."""
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.time() + grace
    while time.time() < deadline:
        if not _alive(pid):
            return
        time.sleep(0.2)
    try:
        os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))  # Windows: SIGTERM is TerminateProcess
    except OSError:
        pass


def _read_pid(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


# ── sessions: terminal (tmux) and app ────────────────────────────────────────


def app_record(project: str, settings: Settings | None = None) -> dict | None:
    """The record of a live app session by this id, or None (a terminal session, or none)."""
    settings = settings or load_settings()
    return appsessions.read(settings, project) if appsessions.exists(settings, project) else None


def list_sessions(settings: Settings | None = None) -> list[Session]:
    """Every live session: the tmux sessions, then the app sessions that have no tmux
    session of the same id."""
    out = _tmux_sessions()
    seen = {s.project for s in out}
    for project, record in appsessions.all_records(settings or load_settings()).items():
        if project not in seen:
            out.append(Session(tmux_session(project), project, str(record.get("path") or ""), False, app=True))
    return sorted(out, key=lambda s: s.project)


def _tmux_sessions() -> list[Session]:
    r = tmux.tmux_run(["list-panes", "-a", "-F", "#{session_name}|#{session_attached}|#{pane_current_path}"],
                      capture_output=True, text=True, timeout=10)
    if r.returncode != 0:
        return []
    seen, out = set(), []
    for line in r.stdout.splitlines():
        parts = line.split("|", 2)
        if len(parts) != 3 or not parts[0].startswith(TMUX_PREFIX) or parts[0] in seen:
            continue
        seen.add(parts[0])
        out.append(Session(parts[0], parts[0][len(TMUX_PREFIX):], parts[2], parts[1] not in ("", "0")))  # the count of attached clients
    return out


def session_alive(project: str) -> bool:
    return app_record(project) is not None or tmux.has_session(tmux_session(project))


def session_agent(project: str) -> str | None:
    """The agent a live session was created for (its AAW_AGENT). A session with no
    recorded agent counts as claude."""
    record = app_record(project)
    if record is not None:
        return str(record.get("agent") or "claude")
    r = tmux.tmux_run(["show-environment", "-t", tmux_session(project), "AAW_AGENT"], capture_output=True, text=True)
    if r.returncode == 0 and "=" in r.stdout:
        value = r.stdout.strip().split("=", 1)[1]
        if value:
            return value
    return "claude" if session_alive(project) else None


def session_path(project: str) -> str | None:
    record = app_record(project)
    if record is not None:
        return str(record.get("path") or "") or None
    r = tmux.tmux_run(["display-message", "-p", "-t", tmux_session(project), "#{pane_current_path}"],
                      capture_output=True, text=True)
    return r.stdout.strip() or None if r.returncode == 0 else None


def attach_command(project: str) -> str:
    # Quoted: zsh reads a word that starts with "=" as the path of a command by that name
    # ("zsh: aaw-x not found", 2026-12-06), and the "=" keeps tmux to the exact name.
    if compat.WINDOWS:  # cmd and PowerShell take "=name" as it is
        return f"{tmux.TERMINAL} attach -t ={tmux_session(project)}"
    return f"tmux attach -t {tmux.sh_quote('=' + tmux_session(project))}"


# ── daemons ───────────────────────────────────────────────────────────────────


def _daemon_processes(project: str) -> list[int]:
    """Pids of every daemon carrying exactly this session id."""
    needle = f"--project-id {project} --agent"
    if compat.WINDOWS:
        # A venv's python.exe is a launcher: it starts the real interpreter with the same
        # command line and ends with it. The daemon is the one no other match started.
        found = {pid: parent for pid, parent, _, _, args in compat.win_processes()
                 if DAEMON_MODULE in args and needle in args}
        return [pid for pid, parent in found.items() if parent not in found]
    return [pid for pid, args in _processes() if DAEMON_MODULE in args and needle in args]


def daemon_pid(settings: Settings, project: str) -> int | None:
    pid = _read_pid(settings.daemon_pid_file(project))
    if pid and _alive(pid):
        return pid
    found = _daemon_processes(project)
    return found[0] if found else None


def running_daemon_agent(settings: Settings, project: str) -> str | None:
    pid = daemon_pid(settings, project)
    if not pid:
        return None
    for p, args in _processes():
        if p == pid:
            words = args.split()
            if "--agent" in words and words.index("--agent") + 1 < len(words):
                return words[words.index("--agent") + 1]
    return None


def _rotate_log(path: Path) -> None:
    try:
        if path.exists() and path.stat().st_size > LOG_ROTATE_BYTES:
            os.replace(path, path.with_suffix(path.suffix + ".1"))
    except OSError:
        pass


def start_daemon(settings: Settings, project_dir: Path, project: str, agent: str,
                 new_agent: bool = False) -> list[str]:
    """Kill any daemon for this id (pid file, then any process with the id on its command
    line) and start a fresh one. Returns the log lines. ``new_agent``: the agent's tmux
    session was created just now, so the session starts idle."""
    out = [f"starting daemon for {project}"]
    settings.run_dir.mkdir(parents=True, exist_ok=True)
    settings.logs_dir.mkdir(parents=True, exist_ok=True)
    pid_file = settings.daemon_pid_file(project)
    old = _read_pid(pid_file)
    if old and _alive(old):
        out.append(f"  stopping the previous daemon (pid {old})")
        _terminate(old, 5.0)
    pid_file.unlink(missing_ok=True)
    for pid in _daemon_processes(project):
        _terminate(pid, 2.0)
        out.append(f"  stopped an orphaned daemon (pid {pid})")
    proc_pid, log_file = spawn_daemon(settings, project_dir, project, agent, new_agent)
    out.append(f"  daemon started (pid {proc_pid}); log: {log_file}")
    return out


def refresh_daemon(settings: Settings, project_dir: Path, project: str, agent: str) -> list[str]:
    """A fresh daemon for a live session, for the engine's own sake (the supervisor's start,
    which follows an update): nobody asked for this one, so it must not cost the user work.

    A terminal session's agent lives in tmux and does not notice. An app session's agent
    is its daemon's child and ends with it, and so does what the agent left running (a
    build, a dev server). Its daemon is left alone and told of the update: when no turn
    runs it becomes the new engine's daemon itself, with the agent as it is (macOS and
    Linux), or ends and starts its successor once the agent has nothing in the background
    (Windows). See `aaw_core.appdaemon`."""
    record = appsessions.read(settings, project) if appsessions.exists(settings, project) else None
    if record and daemon_pid(settings, project):
        if not record.get("restart"):  # a wish already waiting keeps its time
            appsessions.write(settings, project, restart=True, restart_at=int(time.time()))
        if record.get("working"):
            return [f"{project}: its agent is working; the daemon is replaced when the turn ends"]
        return [f"{project}: its daemon takes up the updated engine itself; the agent stays as it is"]
    return start_daemon(settings, project_dir, project, agent)


def spawn_daemon(settings: Settings, project_dir: Path, project: str, agent: str,
                 new_agent: bool = False) -> tuple[int, Path]:
    """Start a daemon for this id and record its pid. Stops nothing: start_daemon does, and
    a daemon that hands over to its successor is on its way out. Returns (pid, log file)."""
    settings.run_dir.mkdir(parents=True, exist_ok=True)
    settings.logs_dir.mkdir(parents=True, exist_ok=True)
    log_file = settings.daemon_log_file(project)
    _rotate_log(log_file)
    cmd = [sys.executable, "-m", DAEMON_MODULE, "--project-dir", str(project_dir),
           "--project-id", project, "--agent", agent]
    if appsessions.exists(settings, project):
        cmd.append("--app")  # after --agent: daemons are found by "--project-id <id> --agent"
    if new_agent:
        cmd.append("--new-agent")
    with log_file.open("ab") as log:
        proc = compat.popen_detached(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                     close_fds=True)
    settings.daemon_pid_file(project).write_text(str(proc.pid), encoding="utf-8")
    return proc.pid, log_file


def stop_daemon(settings: Settings, project: str, grace: float = STOP_GRACE_S) -> list[str]:
    """Stop this session's daemon only. Called after its tmux session is gone, so give the
    daemon a moment to notice and write "stopped" itself before terminating it."""
    pid_file = settings.daemon_pid_file(project)
    pids = set(_daemon_processes(project))
    known = _read_pid(pid_file)
    if known and _alive(known):
        pids.add(known)
    pid_file.unlink(missing_ok=True)
    if not pids:
        return [f"  no daemon running for {project}"]
    deadline = time.time() + grace
    while time.time() < deadline and any(_alive(p) for p in pids):
        time.sleep(0.25)
    for pid in pids:
        if _alive(pid):
            _terminate(pid, 3.0)
    return [f"  daemon stopped for {project}"]


# ── keep-awake ────────────────────────────────────────────────────────────────


WIN_KEEP_AWAKE_MODULE = "aaw_core.host.winawake"


def _keep_awake_cmd() -> list[str] | None:
    if compat.WINDOWS:  # no program for it there: a small process of our own (winawake.py)
        return [sys.executable, "-m", WIN_KEEP_AWAKE_MODULE]
    if sys.platform == "darwin":
        # Spelled out, not "-dims": the commercial host adopts any "caffeinate -dims" as
        # its own and kills it when its last session ends, and this one would do the same
        # to it. Distinct command lines keep the two helpers apart.
        return ["caffeinate", "-d", "-i", "-m", "-s"]
    if shutil.which("systemd-inhibit"):
        return ["systemd-inhibit", "--what=idle:sleep", "--who=aaw-core", "--why=agent-session",
                "sleep", "infinity"]
    return None  # a Linux box without systemd; servers do not sleep


def start_keep_awake(settings: Settings) -> str:
    """Keep the computer awake while a session runs. One helper is shared by every session;
    an instance with exactly our command line is adopted, never a user's own."""
    if not settings.keep_awake:
        return "  keep-awake disabled in settings"
    cmd = _keep_awake_cmd()
    if cmd is None:
        return "  no keep-awake tool on this system; skipping"
    pid_file = settings.keep_awake_pid_file
    pid = _read_pid(pid_file)
    if pid and _alive(pid):
        return f"  keep-awake already running (pid {pid})"
    wanted = " ".join(cmd)
    for p, args in _processes():
        # Windows quotes a path with a space in it, so the command line is told by its end.
        if args == wanted or (compat.WINDOWS and args.endswith(f"-m {WIN_KEEP_AWAKE_MODULE}")):
            pid_file.parent.mkdir(parents=True, exist_ok=True)
            pid_file.write_text(str(p), encoding="utf-8")
            return f"  keep-awake already running (pid {p}, adopted)"
    try:
        # On macOS and Linux this is the call it always was: a session of its own.
        proc = compat.popen_detached(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     stdin=subprocess.DEVNULL)
    except OSError as e:
        return f"  keep-awake failed to start: {e}"
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(str(proc.pid), encoding="utf-8")
    return f"  keep-awake started (pid {proc.pid})"


def stop_keep_awake_if_idle(settings: Settings) -> str:
    """Release the shared helper only once no bridged session is left."""
    pid_file = settings.keep_awake_pid_file
    pid = _read_pid(pid_file)
    running = bool(pid and _alive(pid))
    if not running:  # no tool on this system, switched off, or ended on its own
        pid_file.unlink(missing_ok=True)
        return "  keep-awake was not running"
    if list_sessions():
        return "  keep-awake left running (other sessions still active)"
    pid_file.unlink(missing_ok=True)
    _terminate(pid, 2.0)
    return f"  keep-awake stopped (pid {pid})"


# ── sessions ─────────────────────────────────────────────────────────────────


def start_app_session(settings: Settings, project_dir: Path, project: str, agent: str) -> list[str]:
    """Bring up one app session: keep-awake, its record, then the daemon that starts the
    agent and drives it. No tmux. Starting a session that already runs changes nothing."""
    if agent not in appsessions.AGENTS:
        raise SessionError(f"an app session runs {', '.join(appsessions.AGENTS)} for now, not {agent}")
    compat.refresh_path()  # Windows: an agent installed since this process started
    if not shutil.which(AGENT_BINARIES[agent]):
        raise SessionError(f"{AGENT_BINARIES[agent]} is not installed, or not on PATH")
    if not settings.enabled_flag.exists():
        from aaw_core.host import service
        raise SessionError(f"the host is off: {service.start_hint()}")
    if tmux.has_session(tmux_session(project)):
        raise SessionError(f"{project} already runs as a terminal session; stop it first (aaw stop {project})")
    out = [start_keep_awake(settings)]
    if appsessions.exists(settings, project) and daemon_pid(settings, project):
        out.append(f"  app session '{project}' is already running; leaving it")
    else:
        # The conversation id of an earlier run stays, so the agent picks up where it was.
        appsessions.write(settings, project, agent=agent, path=str(project_dir), stopped=False)
        (settings.state_dir / "peer" / "told" / f"{project}.json").unlink(missing_ok=True)
        _forget_owed(settings, project)
        out.append(f"  app session '{project}' recorded for {project_dir}")
        out += start_daemon(settings, project_dir, project, agent)
    out += ["", f"session ready: {project}", "  an app session: no terminal; use the phone or `aaw send`",
            f"  stop with    : aaw stop {project}"]
    return out


def was_app_session(settings: Settings, project: str, agent: str) -> bool:
    """True when this id last ran as an app session of this agent: it then starts as one
    again. The record of another agent says nothing about this one (seen 2026-12-09: a
    folder that had run Claude Code with no terminal refused Copilot and every other agent
    with "an app session runs claude for now", though nobody had asked for an app session)."""
    record = appsessions.read(settings, project)
    return record is not None and (record.get("agent") or agent) == agent


def start_session(settings: Settings, project_dir: Path, project: str, agent: str, *,
                  model: str | None = None, app: bool | None = None) -> list[str]:
    """Bring up one session: keep-awake, the tmux session (left alone if it already
    exists), then its daemon, in that order so the daemon's first check never sees a
    session that is not there yet. Returns the log lines; raises SessionError.

    ``app`` picks the kind: True an app session (the agent runs with no terminal), False a
    terminal session, None whichever this session was the last time it ran."""
    if not project_dir.is_dir():
        raise SessionError(f"project folder not found: {project_dir}\n"
                           "  The folder was moved or deleted, or is not mounted.")
    if agent not in AGENTS:
        raise SessionError(f"agent must be one of {', '.join(AGENTS)}")
    compat.refresh_path()  # Windows: an agent installed since this process started
    if app or (app is None and was_app_session(settings, project, agent)):
        # A session that ran as an app session starts as one again, in its conversation.
        return start_app_session(settings, project_dir, project, agent)
    if appsessions.exists(settings, project):
        raise SessionError(f"{project} runs as an app session; stop it first (aaw stop {project})")
    appsessions.remove(settings, project)  # a terminal session from here on
    if not compat.WINDOWS and not shutil.which("tmux"):  # Windows: aaw-term, installed with the engine
        raise SessionError("tmux is not installed (brew install tmux / apt install tmux)")
    if not settings.enabled_flag.exists():
        from aaw_core.host import service
        raise SessionError(f"the host is off: {service.start_hint()}")
    session = tmux_session(project)
    exists = tmux.has_session(session)
    replaced = exists and tmux.agent_gone(session)
    if replaced:
        # The agent exited or was killed and the pane waits on "Press Enter to close":
        # starting the session means a new agent, not that dead pane.
        tmux.tmux_run(["kill-session", "-t", session], capture_output=True)
        exists = False
    ollama_lines: list[str] = []
    if agent == "scoot" and not exists:
        # An Ollama model needs Ollama up before scoot starts (0.1.22): the model asked
        # for, else the one this folder's saved session resumes with.
        from aaw_core.host import ollama
        from aaw_core.host.detect import scoot_saved_model
        try:
            ollama_lines = ollama.ready_for(model or scoot_saved_model(project_dir), scoot_status,
                                            settings.state_dir / "ollama.log")
        except ollama.NotReady as e:
            raise SessionError(str(e)) from e
    out = [start_keep_awake(settings), *ollama_lines]
    if exists:
        out.append(f"  tmux session '{session}' already exists; leaving it running")
    else:
        extra = {"SCOOT_MODEL": model} if (agent == "scoot" and model) else None
        ok, err = tmux.create_session(session, project_dir, agent, project, extra)
        if not ok:
            raise SessionError(f"could not create the tmux session: {err}")
        out.append(f"  tmux session '{session}' {'replaced (its agent had ended)' if replaced else 'started'}"
                   f" in {project_dir}")
        # A new agent process knows nothing yet: it is told about the other sessions again,
        # and it owes no answer to a message the last one read.
        (settings.state_dir / "peer" / "told" / f"{project}.json").unlink(missing_ok=True)
        _forget_owed(settings, project)
    out += start_daemon(settings, project_dir, project, agent, new_agent=not exists)
    out += ["", f"session ready: {project}", f"  tmux session : {session}",
            f"  attach with  : {attach_command(project)}", f"  stop with    : aaw stop {project}"]
    return out


def _forget_owed(settings: Settings, project: str) -> None:
    """The answers a session owed other sessions end with its agent (host/peers.py imports
    this module, hence the import here). Never a reason for a start or a stop to fail."""
    try:
        from aaw_core.host import peers
        peers.forget_owed(settings, project)
    except OSError:
        pass


def stop_session(settings: Settings, project: str) -> list[str]:
    """Stop one session: tmux first (so the daemon sees it go and writes "stopped"),
    then the daemon, then the shared keep-awake if nothing is left."""
    session = tmux_session(project)
    out = [f"stopping session {project}"]
    if appsessions.mark_stopped(settings, project):
        # The daemon sees its record go, ends the agent and writes "stopped".
        out.append(f"  app session '{project}' ended")
    elif tmux.has_session(session):
        tmux.tmux_run(["kill-session", "-t", session], capture_output=True)
        out.append(f"  tmux session '{session}' killed")
    else:
        out.append(f"  tmux session '{session}' was not running")
    out += stop_daemon(settings, project)
    _forget_owed(settings, project)
    out.append(stop_keep_awake_if_idle(settings))
    return out


def known_sessions(project_docs: dict[str, dict], decrypt) -> list[Known]:
    """What the id resolver needs: live tmux sessions (authoritative) plus the stopped
    project documents from the relay, with their paths decrypted by `decrypt` (a
    ciphertext this key cannot read becomes "", never a foreign folder)."""
    known, live_ids = [], set()
    for s in list_sessions():
        known.append(Known(s.project, s.path, session_agent(s.project), True))
        live_ids.add(s.project)
    for pid, doc in project_docs.items():
        if pid in live_ids or pid.startswith("_"):
            continue
        known.append(Known(pid, decrypt(doc.get("project_path") or ""), doc.get("agent"), False))
    return known


# ── scoot ─────────────────────────────────────────────────────────────────────


def scoot_installed() -> bool:
    return shutil.which("scoot") is not None


SCOOT_ERROR_MAX = 300  # a provider's error, as shown next to a scoot that has no models


def scoot_status() -> tuple[list[str], dict[str, str]] | None:
    """What the installed scoot can serve: its model ids (provider/model) and, for each
    provider it could not reach, why (`scoot models --json` reports them as `errors`:
    Ollama not running, a rejected API key). None when scoot is absent or unreadable."""
    if not scoot_installed():
        return None
    try:
        r = subprocess.run(["scoot", "models", "--json"], capture_output=True, text=True, timeout=30, check=False)
        data = json.loads(r.stdout or "{}")
        models = sorted(m["id"] for m in data.get("models", []) if m.get("id"))
        raw = data.get("errors")
        errors = {str(k): " ".join(str(v).split())[:SCOOT_ERROR_MAX]
                  for k, v in (raw.items() if isinstance(raw, dict) else []) if v}
        return models, errors
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError):
        return None


def scoot_models() -> list[str] | None:
    """Model ids the installed scoot can serve (provider/model), or None when scoot is absent."""
    status = scoot_status()
    return status[0] if status is not None else None


SCOOT_PYPI_URL = "https://pypi.org/pypi/scootcli/json"
SCOOT_INSTALLER = "curl -fsSL https://raw.githubusercontent.com/sergenes/scootcli/main/install.sh | bash"
SCOOT_CHECK_EVERY_S = 24 * 3600
SCOOT_CHECK_RETRY_S = 3600  # after a failed look (offline), not a day later
SCOOT_CHECK_TIMEOUT_S = 4.0


def version_tuple(text: str) -> tuple[int, ...] | None:
    """"scoot 0.15.0" or "0.15.0" as (0, 15, 0); None for anything that is not a plain
    release number (a dev or pre-release build is never offered an update)."""
    word = text.strip().split()[-1] if text.strip() else ""
    parts = word.split(".")
    if len(parts) < 2 or not all(p.isdigit() for p in parts):
        return None
    return tuple(int(p) for p in parts)


def scoot_installed_version() -> str:
    """The version `scoot --version` prints ("0.15.0"), or "" when it cannot be read."""
    try:
        r = subprocess.run(["scoot", "--version"], capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    out = (r.stdout or "").strip()
    word = out.split()[-1] if out else ""
    return word if version_tuple(word) else ""


def scoot_latest_version(settings: Settings, now: float | None = None) -> str:
    """The newest scootcli on PyPI; see pypi_latest_version."""
    return pypi_latest_version(settings, SCOOT_PYPI_URL, "scoot_latest.json", now)


def pypi_latest_version(settings: Settings, url: str, cache_name: str, now: float | None = None) -> str:
    """The newest release of one package on PyPI, asked at most once a day and remembered
    in the state dir. "" when it is not known (never asked, offline, or
    AAW_NO_UPDATE_CHECK is set): the request carries nothing but the package name."""
    if os.environ.get("AAW_NO_UPDATE_CHECK", "").strip() not in ("", "0"):
        return ""
    now = time.time() if now is None else now
    cache = settings.state_dir / cache_name
    known, due = "", 0.0
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
        known, due = str(data.get("version") or ""), float(data.get("next_check") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    if now < due:
        return known
    try:
        import urllib.request
        with urllib.request.urlopen(url, timeout=SCOOT_CHECK_TIMEOUT_S) as resp:
            latest = str(json.loads(resp.read().decode("utf-8"))["info"]["version"])
    except Exception:  # noqa: BLE001  (offline, a proxy page, a changed answer: ask again in an hour)
        latest = ""
    wait = SCOOT_CHECK_RETRY_S
    if version_tuple(latest):
        known, wait = latest, SCOOT_CHECK_EVERY_S
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"version": known, "next_check": now + wait}), encoding="utf-8")
    except OSError:
        pass
    return known


def scoot_update_command() -> str:
    """How this scoot was installed decides how it is updated: pipx, the one-line
    installer (a zipapp on PATH), or pip in the Python environment that holds it."""
    import zipfile
    found = shutil.which("scoot")
    if not found:
        return ""
    if compat.WINDOWS:
        return win_scoot_update_command(found, os.environ.get("APPDATA", ""))
    real = os.path.realpath(found)
    if "/pipx/" in real:
        return "pipx upgrade scootcli"
    try:
        if zipfile.is_zipfile(real):
            return SCOOT_INSTALLER
        with open(real, "rb") as f:
            first = f.readline(512).decode("utf-8", "replace").strip()
    except OSError:
        first = ""
    words = first[2:].split() if first.startswith("#!") else []
    if len(words) > 1 and os.path.basename(words[0]) == "env":  # "#!/usr/bin/env python3"
        words = words[1:]
    python = words[0] if words else ""
    if "python" in os.path.basename(python):
        return f"{python} -m pip install --upgrade scootcli"
    return "pip install --upgrade scootcli"


ENGINE_PYPI_URL = "https://pypi.org/pypi/aaw-core/json"
ENGINE_INSTALLER = "curl -fsSL https://agentsatwork.app/install-linux.sh | bash"
ENGINE_INSTALLER_VENV = os.path.join("aaw-core", "venv")  # scripts/install.sh: <data dir>/aaw-core/venv
MAC_APP_PYTHON = Path("Library") / "Application Support" / "AgentBridge" / "python"


def engine_update_command(prefix: str | None = None) -> str:
    """How this engine was installed decides how it is updated: the one-line installer
    (its own venv), pipx, or pip in the Python environment that holds it. "" for the
    engine inside the Mac app, which the app replaces when the app itself is updated."""
    if compat.WINDOWS:
        return win_engine_update_command(prefix or sys.prefix, sys.executable, os.environ.get("LOCALAPPDATA", ""))
    prefix = os.path.realpath(prefix or sys.prefix)
    home = os.path.realpath(Path.home())
    if prefix == os.path.join(home, MAC_APP_PYTHON) or prefix.startswith(os.path.join(home, MAC_APP_PYTHON) + os.sep):
        return ""
    if prefix.endswith(os.sep + ENGINE_INSTALLER_VENV):
        return ENGINE_INSTALLER
    if "/pipx/" in prefix:
        return "pipx upgrade aaw-core"
    return f"{sys.executable} -m pip install --upgrade aaw-core"


# ── the same two answers on Windows ──────────────────────────────────────────
# Paths there use "\\" and a program is an .exe with no "#!" line to read, so the Unix
# rules above say nothing. Both take what they look at as arguments: they are tested on
# any system.

WIN_APP_PYTHON = ("AgentBridge", "python")  # under %LOCALAPPDATA%: the Windows app's own Python


def _win_path(path: str) -> str:
    return path.replace("/", "\\").rstrip("\\").lower()


def win_engine_update_command(prefix: str, executable: str, local_appdata: str) -> str:
    """Nothing for the engine inside the Windows app, which the app replaces when the app
    itself is updated (as the Mac app does); else pipx, or pip in the Python that holds it."""
    where = _win_path(prefix)
    if local_appdata:
        app = _win_path(local_appdata) + "\\" + "\\".join(WIN_APP_PYTHON).lower()
        if where == app or where.startswith(app + "\\"):
            return ""
    if "\\pipx\\" in where + "\\":
        return "pipx upgrade aaw-core"
    return f'& "{executable}" -m pip install --upgrade aaw-core'


def win_scoot_update_command(found: str, appdata: str) -> str:
    """How scoot is updated on Windows: `uv tool` when uv holds it (the setup guide's way;
    uv puts a copy of scoot.exe on PATH, so its own folder is what tells), pipx, or pip."""
    where = _win_path(os.path.realpath(found))
    if "\\pipx\\" in where:
        return "pipx upgrade scootcli"
    if "\\uv\\tools\\" in where or (appdata and os.path.isdir(os.path.join(appdata, "uv", "tools", "scootcli"))):
        return "uv tool upgrade scootcli"
    return "pip install --upgrade scootcli"


def engine_update(settings: Settings, installed: str | None = None) -> dict[str, str] | None:
    """{"installed", "latest", "command"} when PyPI has a newer aaw-core than the one
    running, else None: up to date, a dev build, the latest not known, or the engine
    inside the Mac app (the app says so itself when a newer app is out)."""
    if installed is None:
        from aaw_core import __version__ as installed
    have = version_tuple(installed)
    command = engine_update_command()
    if have is None or not command:
        return None
    latest = pypi_latest_version(settings, ENGINE_PYPI_URL, "engine_latest.json")
    newest = version_tuple(latest)
    if newest is None or newest <= have:
        return None
    return {"installed": installed, "latest": latest, "command": command}


def scoot_update(settings: Settings) -> dict[str, str] | None:
    """{"installed", "latest", "command"} when PyPI has a newer scoot than the one on
    PATH, else None (scoot absent, up to date, a dev build, or the latest not known)."""
    if not scoot_installed():
        return None
    installed = scoot_installed_version()
    have = version_tuple(installed)
    if have is None:
        return None
    latest = scoot_latest_version(settings)
    newest = version_tuple(latest)
    if newest is None or newest <= have:
        return None
    return {"installed": installed, "latest": latest, "command": scoot_update_command()}
