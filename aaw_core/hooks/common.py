"""Shared plumbing for the hook scripts.

Every hook is a short-lived process the agent spawns. They all: bail out unless
the host is enabled and this is a bridged session, read the project and agent
from the environment, log under the state dir, and talk to the relay through a
short-lived ``RelayTransport`` built from the persisted host identity. The
notification helper here replaces the old ``notify.py`` subprocess.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from typing import TYPE_CHECKING

from aaw_core.config import Settings, load_settings
from aaw_core.hooks import owner

if TYPE_CHECKING:
    from aaw_core.transport.relay import RelayTransport

# Only aaw-core's own names. The commercial Agents At Work host exports AGENT_BRIDGE_*
# in its sessions; reading those would run these hooks inside its sessions when both
# hosts share a machine.
_PROJECT_VARS = ("AAW_PROJECT",)
_AGENT_VARS = ("AAW_AGENT",)

LEVEL_EMOJI = {"info": "ℹ", "success": "✓", "warning": "⚠", "error": "✗"}


def _env_first(names: tuple[str, ...], default: str = "") -> str:
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return default


def env_project() -> str:
    return _env_first(_PROJECT_VARS)


def env_agent() -> str:
    return _env_first(_AGENT_VARS, "claude")


def preamble() -> tuple[Settings, str, str]:
    """Exit 0 silently unless the host is enabled and this is a bridged session.

    Hooks are registered globally, so they run for every session on the machine. A
    session the host did not start has no project variable and must never write
    anywhere (an IDE-launched agent in the same repo would otherwise pollute the feed).
    Returns (settings, project_id, agent).
    """
    settings = load_settings()
    if not settings.enabled_flag.exists():
        sys.exit(0)
    project, agent = env_project(), env_agent()
    global _payload
    _payload = _read_stdin_payload()
    if owner.is_codex_hook(_payload, agent):
        # Codex fires hooks from a daemon shared by all its sessions, with the first
        # session's environment: the hook's own folder names the session (see owner.py).
        agent = "codex"
        project, nested = owner.codex_session(settings, _payload, project)
        if not project:
            sys.exit(0)
    else:
        if not project:
            sys.exit(0)
        # An agent the session's agent started (a script running `claude -p`) inherits the
        # project variable and is not the session: its hooks stay silent too.
        nested = owner.foreign_agent(_payload, agent) or owner.nested_agent(settings, project, agent, _payload)
    if nested:
        hook_log(settings, "nested", f"project={project!r} agent={agent} ignored {_hook_name()}: {nested}")
        sys.exit(0)
    return settings, project, agent


_payload: dict | None = None  # read by preamble(), handed out once by read_payload()


def _hook_name() -> str:
    return os.path.splitext(os.path.basename(sys.argv[0] or ""))[0] or "hook"


def _read_stdin_payload() -> dict:
    try:
        data = json.loads(sys.stdin.read())
    except (ValueError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def read_payload() -> dict:
    """The hook's JSON payload from stdin, or {} if there is none or it is malformed.
    preamble() has usually read it already (it needs the session id); stdin is read here
    only when it has not."""
    global _payload
    if _payload is not None:
        payload, _payload = _payload, None
        return payload
    return _read_stdin_payload()


def hook_log(settings: Settings, name: str, msg: str) -> None:
    """Append one timestamped line to <logs dir>/<name>.log. Never raises."""
    try:
        settings.logs_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]  # local, tz-aware
        with (settings.logs_dir / f"{name}.log").open("a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except OSError:
        pass


KEY_BYTES = 32  # aaw_core.encryption.KEY_BYTES; not imported, a hook stays light at load


def read_key(settings: Settings) -> str | None:
    """The session key if the host has a valid one (32 bytes, base64). Hooks never create keys."""
    try:
        key = settings.session_key_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        if len(base64.b64decode(key, validate=True)) != KEY_BYTES:
            return None
    except (ValueError, binascii.Error):
        return None
    return key


# A linked computer with no valid key connects to nothing: everything it sends would go to
# the relay in plaintext (review, 2026-12-06). The phone sees the computer offline.
NO_KEY_MESSAGE = ("the encryption key in {path} is missing or damaged, so nothing is sent to the relay; "
                  "link this computer again (`aaw link`) to make a new one")


def open_transport(settings: Settings, project_id: str, *, wait: float = 10.0) -> RelayTransport | None:
    """A short-lived relay transport for one hook run, or None if the host is not linked.

    Callers must ``stop()`` it before exiting (which flushes queued frames). The socket
    and AES modules are imported here, not at module load: every hook runs on every
    agent event and most of them exit at the preamble; those must not pay ~50 ms of
    imports first."""
    if not settings.relay_url:
        return None
    from aaw_core.host.identity import load_identity
    from aaw_core.transport.relay import RelayTransport

    ident = load_identity(settings)
    if ident is None:
        return None
    if read_key(settings) is None:
        return None
    if settings.hub:
        # The supervisor holds the socket: write the frames down and be done. No connect, no
        # waiting on a computer that dozes; `wait` does not apply. When the supervisor is
        # not forwarding (stopped, starting, far behind) the socket below is the fallback.
        from aaw_core.transport import hub
        beat = hub.usable(settings.state_dir)
        if beat is not None:
            try:
                link = hub.HubLink(settings.state_dir, project_id, port=int(beat.get("port") or 0))
            except OSError:
                link = None
            if link is not None:
                return RelayTransport(
                    relay_url=settings.relay_url, token=ident.token, computer_id=ident.computer_id,
                    project_id=project_id, sessions_dir=settings.sessions_dir,
                    computer_name=ident.computer_name, enc_key=read_key(settings), hub=link,
                ).start()
    transport = RelayTransport(
        relay_url=settings.relay_url, token=ident.token, computer_id=ident.computer_id,
        project_id=project_id, sessions_dir=settings.sessions_dir,
        computer_name=ident.computer_name, enc_key=read_key(settings),
    ).start()
    if not transport.wait_connected(wait):
        transport.stop(flush_timeout=0)
        return None
    return transport


# ── a turn that a prompt started ────────────────────────────────────────────


def mark_prompt(settings: Settings, project: str) -> None:
    """Touched by the prompt hook when it writes "running": the daemon reads its time to
    take the status back when no turn followed (see `daemon.turn_never_started`)."""
    try:
        settings.run_dir.mkdir(parents=True, exist_ok=True)
        (settings.run_dir / f"prompted.{project}").touch()
    except OSError:
        pass


def prompted_at(settings: Settings, project: str) -> float:
    try:
        return (settings.run_dir / f"prompted.{project}").stat().st_mtime
    except OSError:
        return 0.0


# ── mobile mode ─────────────────────────────────────────────────────────────


def is_mobile_mode(settings: Settings) -> bool:
    """True while permission prompts should go to the phone ("manual", or a timestamp)."""
    try:
        content = settings.mobile_mode_file.read_text(encoding="utf-8").strip()
        return content == "manual" or bool(float(content))
    except (OSError, ValueError):
        return False


def refresh_mobile_mode(settings: Settings) -> None:
    """Answering from the phone counts as phone activity; extend the timed mode.
    A manually enabled mode has no expiry and is left alone."""
    try:
        if settings.mobile_mode_file.read_text(encoding="utf-8").strip() == "manual":
            return
    except OSError:
        pass
    try:
        settings.mobile_mode_file.parent.mkdir(parents=True, exist_ok=True)
        settings.mobile_mode_file.write_text(str(time.time()), encoding="utf-8")
    except OSError:
        pass


# Who wrote a command that is not the phone: the desktop apps ("desktop"), and `aaw send`,
# scheduled prompts and a message from another session ("cli", the default of
# `write_command`). A phone writes "phone"; the phones before that field wrote none.
LOCAL_SOURCES = ("desktop", "cli")


def from_phone(payload: dict) -> bool:
    """Whether a command counts as phone activity. Until 0.1.44 everything but "desktop"
    did, so a message between two sessions switched mobile mode on, and every search of
    the receiver became a question for the phone."""
    return payload.get("source") not in LOCAL_SOURCES


def set_mobile_mode(settings: Settings) -> None:
    """Record phone activity (the daemon calls this on every phone command or answer).
    Same rule as refresh: a manually enabled mode is never overwritten."""
    refresh_mobile_mode(settings)


def clear_mobile_mode(settings: Settings) -> None:
    try:
        settings.mobile_mode_file.unlink(missing_ok=True)
    except OSError:
        pass


# ── notifications ───────────────────────────────────────────────────────────


def desktop_banner(title: str, message: str) -> None:
    """A banner on the computer itself: osascript on macOS, notify-send on a Linux desktop.
    A headless box has none; the phone is the primary channel anyway. Best effort."""
    try:
        if sys.platform == "darwin":
            script = f"display notification {json.dumps(message)} with title {json.dumps(title)} sound name \"default\""
            subprocess.run(["osascript", "-e", script], check=False, timeout=5, capture_output=True)
        elif shutil.which("notify-send"):
            subprocess.run(["notify-send", title, message], check=False, timeout=5, capture_output=True)
    except (OSError, subprocess.SubprocessError):
        pass


def notify(transport: RelayTransport | None, message: str, level: str = "info", *,
           project: str = "", agent: str = "", settings: Settings | None = None) -> None:
    """A notification event on the feed (a push on the phone for success/warning/error)
    plus a desktop banner, unless ``local_notifications`` is off in the config (a GUI that
    shows its own banners turns it off). Replaces the old notify.py subprocess."""
    if transport is not None:
        transport.write_notification(message, level)
    settings = settings or load_settings()
    if not settings.local_notifications:
        return
    header = " / ".join(p for p in (project, agent) if p)
    title = f"[{header}] Agents At Work" if header else "Agents At Work"
    desktop_banner(title, f"{LEVEL_EMOJI.get(level, LEVEL_EMOJI['info'])} {message}")


# ── tmux ────────────────────────────────────────────────────────────────────

TMUX_PREFIX = "aaw-"  # distinct from the commercial host's "cb-", so both can share a machine


def tmux_session(project_id: str) -> str:
    """The tmux session that hosts a bridged project's agent."""
    return f"{TMUX_PREFIX}{project_id}" if project_id else "claude"
