"""The host's identity: a stable computer id and its relay routing token.

Persisted in ``<state dir>/host.json`` (mode 0600). The token is a routing
credential the relay binds to this computer id on first use; it is not the
encryption key (that lives in ``session.key`` and only ever reaches the phone
by QR code).
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from dataclasses import asdict, dataclass

from aaw_core.config import ACCOUNT_SEPARATOR, Settings, hostname_fallback, with_account


@dataclass(frozen=True)
class HostIdentity:
    computer_id: str
    token: str
    computer_name: str


def load_identity(settings: Settings) -> HostIdentity | None:
    """The persisted identity, or None if this host has never been set up."""
    try:
        d = json.loads(settings.host_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not d.get("computer_id") or not d.get("token"):
        return None
    # The name is resolved on every load, not pinned at setup: renaming the computer (or
    # setting computer_name) reaches the phones with the next update. On macOS the lookup
    # can fail under load and fall back to the hostname ("Serges-MacBook-Pro"); the name
    # saved at setup is better than that, so it wins over the hostname fallback only.
    name = settings.computer_name
    saved = d.get("computer_name") or ""
    if sys.platform == "darwin" and saved and name.split(ACCOUNT_SEPARATOR)[0] == hostname_fallback():
        name = with_account(saved.split(ACCOUNT_SEPARATOR)[0])
    return HostIdentity(d["computer_id"], d["token"], name)


def load_or_create_identity(settings: Settings) -> HostIdentity:
    """The persisted identity, created on first call (the `aaw` setup path, never a hook)."""
    ident = load_identity(settings)
    if ident is not None:
        return ident
    from aaw_core.transport.relay import new_token  # the socket stack, only when minting

    # AAW_COMPUTER_ID: an installer migrating an older setup keeps the id its phones already know.
    computer_id = os.environ.get("AAW_COMPUTER_ID", "").strip() or uuid.uuid4().hex
    ident = HostIdentity(computer_id=computer_id, token=new_token(), computer_name=settings.computer_name)
    path = settings.host_file
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(asdict(ident), f, indent=2)
    return ident
