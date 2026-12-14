"""AES-256-GCM encryption for prompt, response, and question fields.

Wire format (a JSON string), identical on the computer and in the phone apps:

    {"iv": "<base64 12-byte nonce>", "ct": "<base64 ciphertext>", "tag": "<base64 16-byte GCM tag>"}

The key is 32 random bytes, generated once on the computer, stored base64-encoded
in a 0600 file, and handed to the phone exactly once by QR code. It never travels
over the relay, so the relay only ever sees ciphertext.

Compatibility contract: the envelope above and this key encoding are what the
already-shipped phone apps read and write. Do not change them.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

KEY_BYTES = 32
NONCE_BYTES = 12
TAG_BYTES = 16


def generate_key_b64() -> str:
    """A fresh 256-bit key, base64-encoded (the form stored on disk and put in the QR)."""
    return base64.b64encode(os.urandom(KEY_BYTES)).decode()


def _valid_key(text: str) -> bool:
    try:
        return len(base64.b64decode(text, validate=True)) == KEY_BYTES
    except (ValueError, binascii.Error):
        return False


def load_or_create_key(path: Path) -> str:
    """Return the base64 key stored at ``path``, creating it (mode 0600) if missing.

    Two processes creating it at once agree on one key: each writes its own to a private
    file and links it into place, and the one that loses reads the winner's (review,
    2026-12-06: both returned their own, so one encrypted with a key no phone had). A key
    file others can read is made private; a damaged one is set aside, so `aaw link` can
    make a new key instead of failing on it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(3):
        try:
            key_b64 = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            key_b64 = None
        if key_b64 is not None:
            if _valid_key(key_b64):
                if path.stat().st_mode & 0o077:
                    path.chmod(0o600)
                return key_b64
            path.replace(path.with_name(path.name + ".damaged"))
        key_b64 = generate_key_b64()
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{os.urandom(4).hex()}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(key_b64)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, path)  # fails if another process put its key there first
            return key_b64
        except FileExistsError:
            continue  # read the winner's
        finally:
            tmp.unlink(missing_ok=True)
    raise RuntimeError(f"{path}: could not create the key")


def encrypt(plaintext: str, key_b64: str) -> str:
    key = base64.b64decode(key_b64)
    nonce = os.urandom(NONCE_BYTES)
    ct_and_tag = AESGCM(key).encrypt(nonce, plaintext.encode(), None)
    ct, tag = ct_and_tag[:-TAG_BYTES], ct_and_tag[-TAG_BYTES:]
    return json.dumps(
        {
            "iv": base64.b64encode(nonce).decode(),
            "ct": base64.b64encode(ct).decode(),
            "tag": base64.b64encode(tag).decode(),
        },
        separators=(",", ":"),
    )


def decrypt(ciphertext_json: str, key_b64: str) -> str:
    """Decrypt an envelope. Raises on a bad key, a tampered payload, or a malformed envelope."""
    d = json.loads(ciphertext_json)
    key = base64.b64decode(key_b64)
    nonce = base64.b64decode(d["iv"])
    ct = base64.b64decode(d["ct"]) + base64.b64decode(d["tag"])
    return AESGCM(key).decrypt(nonce, ct, None).decode()


def is_encrypted(value: object) -> bool:
    """True if ``value`` looks like an envelope rather than plaintext."""
    if not isinstance(value, str) or not value.startswith("{"):
        return False
    try:
        d = json.loads(value)
    except ValueError:
        return False
    return isinstance(d, dict) and "iv" in d and "ct" in d and "tag" in d


def decrypt_if_encrypted(value: str, key_b64: str | None) -> str:
    """Fail-soft decrypt: plaintext, a missing key, or an undecryptable envelope is returned as-is.

    This is how every client behaves, so old plaintext records and key mismatches never crash a feed.
    """
    if not key_b64 or not is_encrypted(value):
        return value
    try:
        return decrypt(value, key_b64)
    except (InvalidTag, ValueError, KeyError):
        # InvalidTag: wrong key or tampered payload. ValueError/KeyError: malformed envelope or key.
        return value
