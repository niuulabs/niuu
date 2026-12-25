"""Canonical JSON, the terms digest and the signed answer statement."""

from __future__ import annotations

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from niuu.ledger_api.canonical import (
    CanonicalError,
    canonical_bytes,
    canonical_text,
    digest_input,
    terms_digest,
)
from niuu.ledger_api.statement import (
    b64url,
    build_statement,
    normalized_answer,
    private_key_from_seed,
    public_key_b64url,
    public_key_from_b64url,
    sign_statement,
    verify_statement,
)

ASK = {
    "ask_id": "A-1",
    "item_id": "I-1",
    "item_title": "Ship the change",
    "dependents": [{"item_id": "I-2", "title": "Deploy", "options": ["yes"]}],
    "decider": "person:alex",
    "tenant": "home",
    "revision": 2,
    "asking_agent": "agent:steve",
    "recipient": "agent:steve",
    "digest": "sha256:" + "a" * 64,
    "terms": {
        "question": "Ship?",
        "options": [{"id": "yes", "label": "Yes", "next_step": "ships"}],
        "select": "one",
        "text": "none",
        "default": {"option": "yes", "after": "PT1H", "terms": "t"},
    },
    "evidence": [{"evidence_id": "E-1", "kind": "copy", "sha256": "0" * 64}],
}


def test_canonical_sorts_members_by_utf16_and_escapes_minimally() -> None:
    assert canonical_text({"b": 1, "a": [True, None, "x"]}) == '{"a":[true,null,"x"],"b":1}'
    # UTF-16 order, not code-point order: U+1F600 is 0xD83D 0xDE00, below U+E000.
    assert canonical_text({"": 1, "\U0001f600": 2}) == '{"\U0001f600":2,"":1}'
    assert canonical_text('a"\\\b\f\n\r\t\x01é/') == '"a\\"\\\\\\b\\f\\n\\r\\t\\u0001é/"'
    assert canonical_bytes({"k": "é"}) == '{"k":"é"}'.encode()


@pytest.mark.parametrize("bad", [1.5, {1: "x"}, {"s": {1, 2}}])
def test_canonical_refuses_what_has_no_form(bad: object) -> None:
    with pytest.raises(CanonicalError):
        canonical_text(bad)


def test_digest_covers_terms_and_ask_identity() -> None:
    covered = digest_input(ASK)
    assert covered["evidence"] == ["E-1"]
    assert covered["revision"] == 2 and covered["default"]["option"] == "yes"
    assert "needed_by" not in covered and "digest" not in covered
    base = terms_digest(ASK)
    assert base.startswith("sha256:") and len(base) == 71
    assert terms_digest({**ASK, "revision": 3}) != base
    assert terms_digest({**ASK, "recipient": "agent:data"}) != base


def test_the_digest_covers_terms_it_does_not_know() -> None:
    option = {**ASK["terms"]["options"][0], "icon": "ship"}
    for more in ({"audience": "all"}, {"options": [option]}):
        assert terms_digest({**ASK, "terms": {**ASK["terms"], **more}}) != terms_digest(ASK)


def test_digest_ignores_what_a_later_minor_adds_to_a_dependent() -> None:
    more = [{**d, "state": "open"} for d in ASK["dependents"]]
    assert terms_digest({**ASK, "dependents": more}) == terms_digest(ASK)


def test_answer_is_normalized() -> None:
    assert normalized_answer(["b", "a"]) == {"options": ["a", "b"]}
    assert normalized_answer([], "free") == {"options": [], "text": "free"}
    with pytest.raises(ValueError):
        normalized_answer(["a", "a"])


def test_statement_signs_and_verifies() -> None:
    key = Ed25519PrivateKey.generate()
    st = build_statement(authority="authority:forge", ask=ASK, options=["yes"], request_id="r-1")
    assert st["ask_revision"] == 2 and st["basis"] == "explicit" and st["signed_at"].endswith("Z")
    sig = sign_statement(st, key)
    assert len(sig) == 86
    public = public_key_from_b64url(public_key_b64url(key))
    assert verify_statement(st, sig, public)
    assert not verify_statement({**st, "answer": {"options": []}}, sig, public)
    assert not verify_statement(st, sig, Ed25519PrivateKey.generate().public_key())
    assert not verify_statement(st, "!!", public)
    with pytest.raises(ValueError):
        build_statement(
            authority="authority:forge", ask=ASK, options=["yes"], request_id="r", basis="guess"
        )


def test_key_from_seed() -> None:
    seed = bytes(range(32))
    key = private_key_from_seed(b64url(seed))
    assert public_key_b64url(key) == public_key_b64url(key.public_key())
    with pytest.raises(ValueError):
        private_key_from_seed(b64url(b"short"))


def _vectors() -> dict:
    import json

    from niuu.ledger_api import contract

    return json.loads((contract.contract_dir() / "vectors.json").read_text(encoding="utf-8"))


def test_known_answer_vectors() -> None:
    vectors = _vectors()
    for case in vectors["canonical"]:
        assert canonical_text(case["value"]) == case["text"]
    d = vectors["digest"]
    assert canonical_text(digest_input(d["ask"])) == d["digest_input_text"]
    assert terms_digest(d["ask"]) == d["digest"]
    later = vectors["digest_later_term"]
    changed = {**d["ask"], "terms": {**d["ask"]["terms"], **later["added_terms"]}}
    assert canonical_text(digest_input(changed)) == later["digest_input_text"]
    assert terms_digest(changed) == later["digest"] != d["digest"]
    s = vectors["statement"]
    key = private_key_from_seed(s["seed_b64url"])
    assert public_key_b64url(key) == s["public_key_b64url"]
    assert canonical_text(s["statement"]) == s["canonical_text"]
    assert sign_statement(s["statement"], key) == s["signature"]
    assert verify_statement(s["statement"], s["signature"], key.public_key())


def test_vector_ask_has_the_contracts_shape() -> None:
    """Every member of the vector's ask is one the Ask schema accepts (dependents with titles)."""
    from jsonschema import Draft202012Validator

    from niuu.ledger_api import contract

    defs = contract.schema_document()["$defs"]
    ask = _vectors()["digest"]["ask"]
    members = {k: v for k, v in defs["Ask"]["properties"].items() if k in ask}
    assert set(members) == set(ask)
    schema = {"type": "object", "properties": members, "$defs": defs}
    assert [e.message for e in Draft202012Validator(schema).iter_errors(ask)] == []


def test_integers_and_unicode_are_bounded() -> None:
    assert canonical_text(2**53 - 1) == "9007199254740991"
    with pytest.raises(CanonicalError):
        canonical_text(2**53)
    with pytest.raises(CanonicalError):
        canonical_text({"k": "\ud800"})


def test_signature_encoding_is_strict() -> None:
    s = _vectors()["statement"]
    key = private_key_from_seed(s["seed_b64url"]).public_key()
    sig = s["signature"]
    assert verify_statement(s["statement"], sig, key)
    # The last character carries 2 spare bits: a different character decoding to the same
    # bytes is a non-canonical encoding and is refused.
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    last = alphabet.index(sig[-1])
    twin = alphabet[(last & ~0b11) | ((last + 1) & 0b11)]
    assert not verify_statement(s["statement"], sig[:-1] + twin, key)
    assert not verify_statement(s["statement"], sig + "A", key)
    assert not verify_statement(s["statement"], sig[:-2] + "==", key)
