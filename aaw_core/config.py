"""Configuration for the aaw-core host.

Config-first by construction: everything comes from environment variables or
``~/.aaw/config.json``. There are no defaults that point at any hosted project,
which is what makes this repository safe to publish without a secrets audit.

Precedence: environment variable > config file > built-in default.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from aaw_core import compat

# A distinct state directory so aaw-core can coexist on one machine with the
# commercial Agents At Work host, which uses ~/.agent-bridge.
DEFAULT_STATE_DIR = Path.home() / ".aaw"

# The relay we host for free users. A public endpoint, not a secret, and never a
# silent default: `aaw link` offers it and writes the choice to config.json.
HOSTED_RELAY_URL = "wss://relay.agentsatwork.app/v1/ws"


ACCOUNT_SEPARATOR = " · "


def default_computer_name() -> str:
    """The name a person knows this computer by.

    On macOS that is the Computer Name from System Settings ("Sergey's MacBook Pro"),
    not the network hostname ("Sergeys-MacBook-Pro.local"). Elsewhere the hostname,
    without a trailing ".local". On a computer that several people's accounts share,
    the account follows ("Sergey's MacBook Pro · testing"): each account is a computer
    of its own to the phones, and two with one name could not be told apart (seen with
    a second account on one Mac, 2026-12-06).
    """
    return with_account(machine_name())


def machine_name() -> str:
    if sys.platform == "darwin":
        try:
            out = subprocess.run(["scutil", "--get", "ComputerName"], capture_output=True, text=True,
                                 timeout=2, check=False).stdout.strip()
            if out:
                return out
        except (OSError, subprocess.SubprocessError):
            pass
    return hostname_fallback()


def with_account(name: str) -> str:
    """``name`` with this account's login name after it, when more than one person has an
    account on this computer."""
    if len(people_accounts()) < 2:
        return name
    try:
        import getpass
        return f"{name}{ACCOUNT_SEPARATOR}{getpass.getuser()}"
    except (OSError, KeyError):
        return name


def people_accounts() -> list[str]:
    """The login names of the people's accounts on this computer, not the system's own
    (macOS: user ids from 501, no leading "_"; elsewhere: ids from 1000 with a login
    shell). Empty when they cannot be read, which reads as one person."""
    try:
        if sys.platform == "darwin":
            out = subprocess.run(["dscl", ".", "-list", "/Users", "UniqueID"], capture_output=True, text=True,
                                 timeout=2, check=False).stdout
            names = []
            for line in out.splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[1].isdigit() and int(parts[1]) >= 501 and not parts[0].startswith("_"):
                    names.append(parts[0])
            return names
        import pwd
        return [p.pw_name for p in pwd.getpwall()
                if 1000 <= p.pw_uid < 65534 and not p.pw_shell.endswith(("nologin", "false"))]
    except (OSError, subprocess.SubprocessError, ImportError):
        return []


def hostname_fallback() -> str:
    """The network hostname without a trailing ".local": the name of last resort."""
    return compat.nodename().removesuffix(".local")


def _config_file(state_dir: Path) -> dict:
    path = state_dir / "config.json"
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        return {}


@dataclass(frozen=True)
class Settings:
    """Resolved settings for one host process."""

    state_dir: Path
    relay_url: str | None  # wss://... ; required to bridge to a phone, None = local only
    computer_name: str
    keep_awake: bool
    browse_roots: tuple[str, ...] = ("~",)  # folders the phone may browse and start sessions in
    local_notifications: bool = True  # desktop banners (osascript / notify-send)
    waiting_alert_seconds: int = 0  # 0 = no "waiting for your answer" desktop alert
    peers: bool = False  # agents may propose notes and messages to other sessions (`aaw peers on`)
    # A message to another session goes out with no approval card (`aaw peers --cards off`).
    # The receiver is then asked about every tool that acts: see host/peers.py.
    peers_unattended: bool = False
    # Shell commands that only read, which the receiver runs with no extra card while it
    # answers such a message (`aaw peers --quiet "ls, cat"`; aaw_core/quiet.py). Empty: none.
    peers_quiet_commands: tuple[str, ...] = ()
    # Hooks hand their frames to the supervisor, which holds the computer's one socket for
    # them (aaw_core.transport.hub). Off: every hook run opens its own, as before 0.1.41.
    hub: bool = False

    @property
    def sessions_dir(self) -> Path:
        return self.state_dir / "sessions"

    @property
    def attachments_dir(self) -> Path:
        """Images the phone attaches to a prompt land here (decrypted), and the prompt
        references the path. Swept on a TTL; never a session's own files."""
        return self.state_dir / "attachments"

    @property
    def run_dir(self) -> Path:
        """Pid files of the daemons and the keep-awake helper."""
        return self.state_dir / "run"

    def daemon_pid_file(self, project_id: str) -> Path:
        return self.run_dir / f"daemon.{project_id}.pid"

    def daemon_log_file(self, project_id: str) -> Path:
        return self.logs_dir / f"daemon.{project_id}.log"

    @property
    def keep_awake_pid_file(self) -> Path:
        return self.run_dir / "keep-awake.pid"

    @property
    def supervisor_log_file(self) -> Path:
        return self.logs_dir / "supervisor.log"

    @property
    def session_key_file(self) -> Path:
        return self.state_dir / "session.key"

    @property
    def enabled_flag(self) -> Path:
        return self.state_dir / "enabled"

    @property
    def mobile_mode_file(self) -> Path:
        """Holds "manual" or a timestamp while permission prompts should go to the phone."""
        return self.state_dir / "mobile_mode"

    @property
    def host_file(self) -> Path:
        """The persisted host identity (computer id + relay routing token)."""
        return self.state_dir / "host.json"

    @property
    def logs_dir(self) -> Path:
        return self.state_dir / "logs"


def make_private(state_dir: Path) -> None:
    """The state dir holds the feeds in plaintext, the key and the identity: only its owner
    may enter it, whatever the umask made it (it was 0755, review 2026-12-06). A symlink is
    left alone; a failure is not fatal."""
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        st = os.lstat(state_dir)
        if stat.S_ISDIR(st.st_mode) and compat.owned_by_me(st) and st.st_mode & 0o077:
            os.chmod(state_dir, 0o700)
    except OSError:
        pass


def save_config(state_dir: Path, **fields) -> Path:
    """Merge fields into <state dir>/config.json (created if missing)."""
    path = state_dir / "config.json"
    current = _config_file(state_dir)
    current.update(fields)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
    return path


def _quiet_commands(value) -> tuple[str, ...]:
    from aaw_core import quiet
    return quiet.from_config(value)


def load_settings() -> Settings:
    state_dir = Path(os.environ.get("AAW_STATE_DIR") or DEFAULT_STATE_DIR).expanduser()
    cfg = _config_file(state_dir)

    def pick(env: str, key: str, default):
        value = os.environ.get(env)
        if value is not None and value != "":
            return value
        return cfg.get(key, default)

    def flag(env: str, key: str, default: str) -> bool:
        return str(pick(env, key, default)).lower() in ("1", "true", "yes")

    roots = pick("AAW_BROWSE_ROOTS", "browse_roots", "~")
    if isinstance(roots, str):
        roots = [r for r in roots.split(os.pathsep) if r]
    try:
        waiting = int(pick("AAW_WAITING_ALERT_SECONDS", "waiting_alert_seconds", 0))
    except (TypeError, ValueError):
        waiting = 0
    return Settings(
        state_dir=state_dir,
        relay_url=pick("AAW_RELAY_URL", "relay_url", None),
        computer_name=pick("AAW_COMPUTER_NAME", "computer_name", None) or default_computer_name(),
        keep_awake=flag("AAW_KEEP_AWAKE", "keep_awake", "true"),
        browse_roots=tuple(str(r) for r in roots) or ("~",),
        local_notifications=flag("AAW_LOCAL_NOTIFICATIONS", "local_notifications", "true"),
        waiting_alert_seconds=max(0, waiting),
        peers=flag("AAW_PEERS", "peers", "false"),
        peers_unattended=flag("AAW_PEERS_UNATTENDED", "peers_unattended", "false"),
        peers_quiet_commands=_quiet_commands(pick("AAW_PEERS_QUIET_COMMANDS", "peers_quiet_commands", None)),
        hub=flag("AAW_HUB", "hub", "false"),
    )
