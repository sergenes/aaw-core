"""Encryption: round trips, the envelope shape, tamper detection, key files, and
byte-compatibility with the shipped implementation (a fixed-key vector minted by it)."""

from __future__ import annotations

import base64
import json
import os

import pytest
from cryptography.exceptions import InvalidTag

from aaw_core.encryption import (
    KEY_BYTES,
    decrypt,
    decrypt_if_encrypted,
    encrypt,
    generate_key_b64,
    is_encrypted,
    load_or_create_key,
)

# Minted once by the original implementation with this fixed, non-secret key.
# If this test ever fails, the wire format has drifted and the phone apps would break.
COMPAT_KEY_B64 = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8="
COMPAT_PLAINTEXT = "Refactor the auth module and run the tests. ünïcödé ✓ \U0001f6f4"
COMPAT_VECTOR = (
    '{"iv":"OHxZD6qfOUqkNnVe",'
    '"ct":"4OFE1TJKprTFyIN0GXfX7QzlpBSCzQ6h8QzIIwla4hjRyzQItOma+YIwSEhaXHstWXuKV3XGpXQzZz283Nf4Bg==",'
    '"tag":"hW9EqXVCrXrsOZ5urDp4ow=="}'
)


def test_decrypts_vector_from_original_implementation():
    assert decrypt(COMPAT_VECTOR, COMPAT_KEY_B64) == COMPAT_PLAINTEXT


def test_round_trip_and_envelope_shape():
    key = generate_key_b64()
    ct = encrypt("hello, world", key)
    env = json.loads(ct)
    assert set(env) == {"iv", "ct", "tag"}
    assert len(base64.b64decode(env["iv"])) == 12
    assert len(base64.b64decode(env["tag"])) == 16
    assert ct == json.dumps(env, separators=(",", ":"))  # compact, no spaces
    assert decrypt(ct, key) == "hello, world"


def test_each_encryption_uses_a_fresh_nonce():
    key = generate_key_b64()
    assert encrypt("same", key) != encrypt("same", key)


def test_is_encrypted():
    key = generate_key_b64()
    assert is_encrypted(encrypt("x", key))
    assert not is_encrypted("plain text")
    assert not is_encrypted('{"not": "an envelope"}')
    assert not is_encrypted("{broken json")
    assert not is_encrypted(None)
    assert not is_encrypted(42)


def test_tampering_and_wrong_key_are_rejected():
    key = generate_key_b64()
    env = json.loads(encrypt("secret", key))
    tampered = dict(env, ct=base64.b64encode(b"\x00" * len(base64.b64decode(env["ct"]))).decode())
    with pytest.raises(InvalidTag):
        decrypt(json.dumps(tampered), key)
    with pytest.raises(InvalidTag):
        decrypt(encrypt("secret", key), generate_key_b64())


def test_decrypt_if_encrypted_is_fail_soft():
    key = generate_key_b64()
    ct = encrypt("payload", key)
    assert decrypt_if_encrypted(ct, key) == "payload"
    assert decrypt_if_encrypted("plain", key) == "plain"  # plaintext passes through
    assert decrypt_if_encrypted(ct, None) == ct  # no key: leave the envelope alone
    assert decrypt_if_encrypted(ct, generate_key_b64()) == ct  # wrong key: leave it alone


def test_load_or_create_key(tmp_path, assert_mode):
    path = tmp_path / "state" / "session.key"
    key = load_or_create_key(path)
    assert len(base64.b64decode(key)) == KEY_BYTES
    assert path.read_text(encoding="utf-8") == key
    assert_mode(path, 0o600)
    assert load_or_create_key(path) == key  # stable on reload
    path.write_text(base64.b64encode(b"short").decode(), encoding="utf-8")
    fresh = load_or_create_key(path)  # a damaged key is set aside, so `aaw link` can go on
    assert fresh != key and len(base64.b64decode(fresh)) == KEY_BYTES
    assert (path.parent / "session.key.damaged").read_text(encoding="utf-8") == base64.b64encode(b"short").decode()


@pytest.mark.unix_only
def test_a_key_others_can_read_is_made_private(tmp_path):
    path = tmp_path / "session.key"
    key = load_or_create_key(path)
    path.chmod(0o644)
    assert load_or_create_key(path) == key
    assert oct(path.stat().st_mode & 0o777) == oct(0o600)


def test_two_processes_creating_the_key_agree_on_one(tmp_path):
    """Review, 2026-12-06: two first-time creators each returned their own key, and only the
    last write survived, so one process encrypted with a key no phone would get."""
    import multiprocessing
    path = tmp_path / "session.key"
    ctx = multiprocessing.get_context("spawn")
    with ctx.Pool(8) as pool:
        keys = pool.map(load_or_create_key, [path] * 8)
    assert len(set(keys)) == 1 and keys[0] == path.read_text(encoding="utf-8")
    assert [p.name for p in tmp_path.iterdir()] == ["session.key"]  # no temp files left


def test_key_generation_is_random():
    assert generate_key_b64() != generate_key_b64()
    assert len(base64.b64decode(generate_key_b64())) == KEY_BYTES
    assert os.urandom  # the source of randomness we rely on


@pytest.mark.unix_only
def test_the_state_dir_is_made_private(tmp_path):
    """Review, 2026-12-06: ~/.aaw was 0755, so on a Linux box with an open home folder other
    accounts could read the plaintext feeds. A symlinked state dir is left alone."""
    import os

    from aaw_core.config import make_private
    state = tmp_path / "state"
    state.mkdir(mode=0o755)
    os.chmod(state, 0o755)
    make_private(state)
    assert oct(state.stat().st_mode & 0o777) == oct(0o700)
    target = tmp_path / "elsewhere"
    target.mkdir()
    os.chmod(target, 0o755)
    (tmp_path / "link").symlink_to(target)
    make_private(tmp_path / "link")
    assert oct(target.stat().st_mode & 0o777) == oct(0o755)
    make_private(tmp_path / "new")
    assert oct((tmp_path / "new").stat().st_mode & 0o777) == oct(0o700)
