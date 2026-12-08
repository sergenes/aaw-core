"""Protocol 2: sealed strings (docs/protocol.2.md, sections 3 and 4).

A sealed string is AES-256-GCM over one JSON value, with a key derived from the paired
key for one scope (the computer, or one session) and associated data that says where the
string belongs: who wrote it, for which computer and session, as which kind of document,
under which id and field. Moved anywhere else, it does not open.

    sealed = "s2." + base64url_no_padding(nonce(12) || ciphertext || tag(16))
    sealed = "s2." + epoch + "." + base64url_no_padding(...)      a session key of epoch 1 or later
    aad    = "aaw2" LF dir LF computer_id LF project_id LF kind LF id LF field

The phone apps implement the same; `tests/vectors/protocol2.json` is shared with them.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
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
KINDS = frozenset({"event", "push", "command", "answer", "project", "computer", "request", "response", "key"})
MAX_EPOCH = 1_000_000


class NotSealed(ValueError):
    """The string is not a sealed string that opens here: wrong place, wrong key, or damaged."""


def _derive(root: bytes, info: str) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=SALT, info=info.encode()).derive(root)


def computer_key(root_b64: str) -> bytes:
    """Kc: seals the computer document and an owner's requests."""
    return _derive(base64.b64decode(root_b64), "computer")


def session_key(root_b64: str, project_id: str, epoch: int = 0) -> bytes:
    """Ks: seals one session's events, commands, project document and a guest's requests.
    The epoch goes up each time a guest is removed (section 8); the key of epoch 0 is the
    one of the first protocol 2 phones. A line feed cannot be part of a session's id."""
    info = "session:" + project_id + (f"\n{epoch}" if epoch else "")
    return _derive(base64.b64decode(root_b64), info)


def guest_key(root_b64: str, project_id: str, guest_id: str) -> bytes:
    """Kg: one guest's own key. It opens nothing but the slip that hands that guest the
    session's keys, so taking the slip away takes the session away."""
    return _derive(base64.b64decode(root_b64), "guest:" + project_id + "\n" + guest_id)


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


def seal(value, key: bytes, place: Place, *, epoch: int = 0, nonce: bytes | None = None) -> str:
    """Seal one JSON value for `place`. `epoch` says which of a session's keys `key` is, and
    is written in front for the reader to pick the same. `nonce` is for test vectors only."""
    nonce = nonce or os.urandom(NONCE_BYTES)
    plain = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()
    blob = nonce + AESGCM(key).encrypt(nonce, plain, place.aad())
    return PREFIX + (f"{epoch}." if epoch else "") + base64.urlsafe_b64encode(blob).rstrip(b"=").decode()


def owner_key(root_b64: str, project_id: str) -> bytes:
    """Ko: what the owner's phones and this computer sign a prompt or an answer with. A guest
    never holds it, so a guest cannot pass for the owner, whatever the relay says."""
    return _derive(base64.b64decode(root_b64), "owner:" + project_id)


def proof(key: bytes, computer_id: str, project_id: str, kind: str, id_: str, ts: int, deliver_at: int,
          first: str, second: str) -> str:
    """Who wrote a command or an answer (section 9): HMAC-SHA256 with the writer's key over

        "aaw2-by" LF computer_id LF project_id LF kind LF id LF ts LF deliver_at LF H(first) LF H(second)

    where H is the SHA-256 of the UTF-8 text in hex, `deliver_at` is 0 without one, and the
    two texts are `args` and "" for a prompt, `question_id` and `answer` for an answer."""
    def h(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()

    message = "\n".join(("aaw2-by", computer_id, project_id, kind, id_, str(ts), str(deliver_at), h(first), h(second)))
    return base64.urlsafe_b64encode(hmac.new(key, message.encode(), hashlib.sha256).digest()).rstrip(b"=").decode()


def epoch_of(text: object) -> int:
    """Which session key a sealed string asks for: 0 without an epoch in front. It is the
    relay's to change, and all a change does is pick a key that does not open the string."""
    if not is_sealed(text):
        raise NotSealed("not a sealed string")
    head, dot, _ = text[len(PREFIX):].partition(".")
    if not dot:
        return 0
    if not head.isascii() or not head.isdigit() or head[0] == "0" or int(head) > MAX_EPOCH:
        raise NotSealed("not an epoch")
    return int(head)


def open_sealed(text: object, key: bytes, place: Place):
    """The JSON value inside, or NotSealed. Never returns the input as it came."""
    if not is_sealed(text):
        raise NotSealed("not a sealed string")
    body = text[len(PREFIX):].rpartition(".")[2]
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
