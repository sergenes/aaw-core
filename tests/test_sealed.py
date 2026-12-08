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
