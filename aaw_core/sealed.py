"""Protocol 2: sealed strings (docs/protocol.2.md, sections 3 and 4).

A sealed string is AES-256-GCM over one JSON value, with a key derived from the paired
key for one scope (the computer, or one session) and associated data that says where the
string belongs: who wrote it, for which computer and session, as which kind of document,
under which id and field. Moved anywhere else, it does not open.

    sealed = "s2." + base64url_no_padding(nonce(12) || ciphertext || tag(16))
    aad    = "aaw2" LF dir LF computer_id LF project_id LF kind LF id LF field

The phone apps implement the same; `tests/vectors/protocol2.json` is shared with them.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

PREFIX = "s2."
SALT = b"agents-at-work/2"
NONCE_BYTES = 12
TAG_BYTES = 16

FROM_COMPUTER = "c"
FROM_PHONE = "p"
KINDS = frozenset({"event", "push", "command", "answer", "project", "computer", "request", "response"})


class NotSealed(ValueError):
    """The string is not a sealed string that opens here: wrong place, wrong key, or damaged."""


def _derive(root: bytes, info: str) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=SALT, info=info.encode()).derive(root)


def computer_key(root_b64: str) -> bytes:
    """Kc: seals the computer document and an owner's requests."""
    return _derive(base64.b64decode(root_b64), "computer")


def session_key(root_b64: str, project_id: str) -> bytes:
    """Ks: seals one session's events, commands, project document and a guest's requests."""
    return _derive(base64.b64decode(root_b64), "session:" + project_id)


@dataclass(frozen=True)
class Place:
    """Where a sealed string belongs; the associated data is built from it."""

    dir: str
    computer_id: str
    project_id: str = ""
    kind: str = ""
    id: str = ""
    field: str = ""

    def aad(self) -> bytes:
        parts = ("aaw2", self.dir, self.computer_id, self.project_id, self.kind, self.id, self.field)
        if self.dir not in (FROM_COMPUTER, FROM_PHONE) or self.kind not in KINDS:
            raise ValueError(f"not a place: {self}")
        if any("\n" in p for p in parts):
            raise ValueError("a line feed in the place of a sealed string")
        return "\n".join(parts).encode()


def is_sealed(value: object) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def seal(value, key: bytes, place: Place, *, nonce: bytes | None = None) -> str:
    """Seal one JSON value for `place`. `nonce` is for test vectors only."""
    nonce = nonce or os.urandom(NONCE_BYTES)
    plain = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()
    blob = nonce + AESGCM(key).encrypt(nonce, plain, place.aad())
    return PREFIX + base64.urlsafe_b64encode(blob).rstrip(b"=").decode()


def open_sealed(text: object, key: bytes, place: Place):
    """The JSON value inside, or NotSealed. Never returns the input as it came."""
    if not is_sealed(text):
        raise NotSealed("not a sealed string")
    body = text[len(PREFIX):]
    try:
        blob = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
        if len(blob) < NONCE_BYTES + TAG_BYTES:
            raise NotSealed("too short")
        plain = AESGCM(key).decrypt(blob[:NONCE_BYTES], blob[NONCE_BYTES:], place.aad())
        return json.loads(plain)
    except (InvalidTag, ValueError, binascii.Error) as e:
        if isinstance(e, NotSealed):
            raise
        raise NotSealed("does not open here") from e
