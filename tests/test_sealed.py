"""Protocol 2 sealed strings: the shared vectors, and that a string opens only in its place."""

import base64
import json
from dataclasses import replace
from pathlib import Path

import pytest

from aaw_core import sealed

VECTORS = json.loads((Path(__file__).parent / "vectors" / "protocol2.json").read_text(encoding="utf-8"))
ROOT = VECTORS["root_key_b64"]


def _key(case):
    place = case["place"]
    return sealed.computer_key(ROOT) if case["key"] == "computer" else sealed.session_key(ROOT, place["project_id"])


def test_the_derived_keys_match_the_vectors():
    assert sealed.computer_key(ROOT).hex() == VECTORS["computer_key_hex"]
    for project, key_hex in VECTORS["session_key_hex"].items():
        assert sealed.session_key(ROOT, project).hex() == key_hex
    assert len({VECTORS["computer_key_hex"], *VECTORS["session_key_hex"].values()}) == 3


@pytest.mark.parametrize("case", VECTORS["cases"], ids=lambda c: c["name"])
def test_every_vector_seals_and_opens(case):
    place = sealed.Place(**case["place"])
    assert place.aad().decode() == case["aad"]
    value = json.loads(case["plaintext"])
    assert sealed.seal(value, _key(case), place, nonce=bytes.fromhex(case["nonce_hex"])) == case["sealed"]
    assert sealed.open_sealed(case["sealed"], _key(case), place) == value


def test_a_sealed_string_opens_only_in_its_place():
    case = VECTORS["cases"][1]  # a prompt from the phone
    place, key = sealed.Place(**case["place"]), _key(case)
    elsewhere = [replace(place, dir="c"), replace(place, computer_id="f" * 32), replace(place, project_id="other"),
                 replace(place, kind="answer"), replace(place, id="c9"), replace(place, field="x")]
    for wrong in elsewhere:
        with pytest.raises(sealed.NotSealed):
            sealed.open_sealed(case["sealed"], key, wrong)
    with pytest.raises(sealed.NotSealed):  # another session's key, the right place
        sealed.open_sealed(case["sealed"], sealed.session_key(ROOT, "other"), place)
    with pytest.raises(sealed.NotSealed):  # the root key itself is never used to seal
        sealed.open_sealed(case["sealed"], base64.b64decode(ROOT), place)


def test_damage_and_other_text_are_refused_not_returned():
    case = VECTORS["cases"][0]
    place, key = sealed.Place(**case["place"]), _key(case)
    flipped = case["sealed"][:-2] + ("A" if case["sealed"][-2] != "A" else "B") + case["sealed"][-1]
    for bad in (flipped, "s2.", "s2.AAAA", "plain text", '{"iv":"a","ct":"b","tag":"c"}', None, 7):
        with pytest.raises(sealed.NotSealed):
            sealed.open_sealed(bad, key, place)


def test_each_seal_uses_a_fresh_nonce_and_a_place_holds_no_line_feed():
    place = sealed.Place("c", "cid", "p", "event", "e1")
    key = sealed.session_key(ROOT, "p")
    assert sealed.seal({"a": 1}, key, place) != sealed.seal({"a": 1}, key, place)
    with pytest.raises(ValueError):
        sealed.seal({}, key, replace(place, id="e1\nx"))
    with pytest.raises(ValueError):
        sealed.seal({}, key, replace(place, kind="nonsense"))


def test_the_rotation_vectors_open_with_the_keys_they_name():
    """`protocol2_rotation.json` is what the phones test section 8 against."""
    v = json.loads((Path(__file__).parent / "vectors" / "protocol2_rotation.json").read_text(encoding="utf-8"))
    root, cid, pid, gid = v["root_key_b64"], v["computer_id"], v["project_id"], v["guest_id"]
    keys = {int(e): bytes.fromhex(k) for e, k in v["session_key_hex"].items()}
    assert keys == {e: sealed.session_key(root, pid, e) for e in range(3)} and len(set(keys.values())) == 3
    kg = sealed.guest_key(root, pid, gid)
    assert kg.hex() == v["guest_key_hex"] and kg not in keys.values()

    slip = sealed.open_sealed(v["project_fields"]["guest_keys"][gid], kg, sealed.Place("c", cid, pid, "key", gid))
    assert slip["e"] == 2
    handed = {int(e): base64.urlsafe_b64decode(k + "=" * (-len(k) % 4)) for e, k in slip["keys"].items()}
    assert handed == keys

    text = v["event"]["payload"]["sealed"]
    assert text.startswith("s2.2.") and sealed.epoch_of(text) == 2
    place = sealed.Place("c", cid, pid, "event", v["event"]["id"])
    assert {k: x for k, x in sealed.open_sealed(text, keys[2], place).items() if k not in ("type", "ts")} == v["event_payload"]
    for wrong in (keys[0], keys[1]):
        with pytest.raises(sealed.NotSealed):
            sealed.open_sealed(text, wrong, place)


def test_the_proof_vectors_are_what_this_engine_makes():
    """`protocol2_proof.json` is what the phones test section 9 against."""
    v = json.loads((Path(__file__).parent / "vectors" / "protocol2_proof.json").read_text(encoding="utf-8"))
    root, cid, pid, gid = v["root_key_b64"], v["computer_id"], v["project_id"], v["guest_id"]
    ko, kg = sealed.owner_key(root, pid), sealed.guest_key(root, pid, gid)
    assert ko.hex() == v["owner_key_hex"] and kg.hex() == v["guest_key_hex"]
    assert ko not in (kg, sealed.session_key(root, pid), sealed.computer_key(root))
    for c in v["proofs"]:
        key = ko if c["by"] == "owner" else kg
        made = sealed.proof(key, cid, pid, c["kind"], c["id"], c["ts"], c["deliver_at"], c["first"], c["second"])
        assert made == c["m"], c["name"]
        assert made != sealed.proof(key, cid, pid, c["kind"], c["id"], c["ts"] + 1, c["deliver_at"], c["first"], c["second"])
    assert len({c["m"] for c in v["proofs"]}) == len(v["proofs"])


def test_an_epoch_in_front_is_a_number_or_the_string_is_not_sealed():
    assert sealed.epoch_of("s2.AAAA") == 0 and sealed.epoch_of("s2.7.AAAA") == 7
    for bad in ("s2.07.AAAA", "s2.-1.AAAA", "s2.x.AAAA", "s2..AAAA", "s2.99999999.AAAA", "nothing"):
        with pytest.raises(sealed.NotSealed):
            sealed.epoch_of(bad)
