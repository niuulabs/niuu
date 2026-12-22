"""Evidence kept: copies and pinned pointers; what cannot be kept refuses the write (promise 8)."""

from __future__ import annotations

import base64
import hashlib

import pytest

from niuu.ledger_api.conformance.harness import Harness

BYTES = b"conformance evidence\n"


def _copy(data: bytes = BYTES) -> dict:
    return {
        "kind": "copy",
        "name": "evidence.txt",
        "media_type": "text/plain",
        "content_base64": base64.b64encode(data).decode(),
    }


def test_copy_is_kept(ledger: Harness) -> None:
    """A copy cited on an ask is kept byte for byte, and the digest covers it."""
    item = ledger.create_item()
    ask = ledger.open_ask(item["item_id"], evidence=[_copy()])
    [ref] = ask["evidence"]
    assert ref["kind"] == "copy" and ref["sha256"] == hashlib.sha256(BYTES).hexdigest()
    assert ask["digest"] == ledger.digest_of(ask)
    got = ledger.owner.client.call("evidence_get", {"evidence_id": ref["evidence_id"]}).result
    assert base64.b64decode(got["content_base64"]) == BYTES


def test_pointer_is_kept_pinned(ledger: Harness) -> None:
    """A verifiable pointer is kept pinned; a wrong hash refuses the write."""
    if not ledger.discovery["evidence"]["pointer_schemes"]:
        # It keeps no pointers, as it may: test_unkept_pointer_refuses_the_write covers it.
        return
    fixture = ledger.evidence_fixture
    # A Ledger that keeps pointers must prove it verifies them: give it a target.
    assert fixture is not None, (
        "discovery declares pointer_schemes: add an [evidence] pointer target to the "
        "credentials file so pointer verification can be checked"
    )
    pointer = {
        "kind": "pointer",
        "uri": fixture["pointer_uri"],
        "version": fixture["pointer_version"],
        "sha256": fixture["pointer_sha256"],
    }
    item = ledger.create_item(evidence=[pointer])
    [ref] = item["evidence"]
    got = ledger.owner.client.call("evidence_get", {"evidence_id": ref["evidence_id"]}).result
    kept = got["evidence"]
    assert (kept["uri"], kept["version"], kept["sha256"]) == (
        pointer["uri"],
        pointer["version"],
        pointer["sha256"],
    )
    wrong_hash = {**pointer, "sha256": "0" * 64 if pointer["sha256"] != "0" * 64 else "1" * 64}
    wrong_version = {**pointer, "version": pointer["version"] + "-conformance-missing"}
    for wrong in (wrong_hash, wrong_version):
        body = {
            "request_id": ledger.rid("item"),
            "producer_key": ledger.rid("key"),
            "owner": ledger.owner.principal,
            "kind": "task",
            "title": "wrong pointer",
            "reason": "n/a",
            "evidence": [wrong],
        }
        reply = ledger.agent.client.call("item_create", body)
        assert reply.code == "evidence_not_kept", reply.describe()


def test_unkept_pointer_refuses_the_write(ledger: Harness) -> None:
    """A pointer with a scheme the Ledger does not keep is evidence_not_kept, and nothing is
    written."""
    key = ledger.rid("key")
    body = {
        "request_id": ledger.rid("item"),
        "producer_key": key,
        "owner": ledger.owner.principal,
        "kind": "task",
        "title": "unkept",
        "reason": "n/a",
        "evidence": [
            {"kind": "pointer", "uri": "conformance-unkept:x", "version": "1", "sha256": "0" * 64}
        ],
    }
    reply = ledger.agent.client.call("item_create", body)
    assert reply.code == "evidence_not_kept", reply.describe()
    clean = {k: v for k, v in body.items() if k != "evidence"} | {"request_id": ledger.rid("item")}
    assert ledger.agent.client.call("item_create", clean).result["created"] is True


def test_oversized_copy_refuses_the_ask(ledger: Harness) -> None:
    """A copy above max_evidence_bytes is evidence_not_kept and the ask is not opened."""
    limit = ledger.discovery["limits"]["max_evidence_bytes"]
    if limit * 4 // 3 + 4096 > ledger.max_send_bytes:
        pytest.skip(
            f"max_evidence_bytes {limit} needs a larger body than --ledger-max-send-bytes "
            f"{ledger.max_send_bytes}: the limit was not checked"
        )
    item = ledger.create_item()
    reply = ledger.agent.client.call(
        "ask_open",
        {
            "request_id": ledger.rid("ask"),
            "item_id": item["item_id"],
            "decider": ledger.owner.principal,
            "terms": ledger.terms(),
            "evidence": [_copy(b"x" * (limit + 1))],
        },
    )
    assert reply.code == "evidence_not_kept", reply.describe()
    assert "ask_id" not in ledger.get_item(item["item_id"])["item"]


def test_evidence_survives_a_revision(ledger: Harness) -> None:
    """Evidence cited on an earlier revision stays kept and readable after the ask is revised."""
    item = ledger.create_item()
    ask = ledger.open_ask(item["item_id"], evidence=[_copy()])
    [ref] = ask["evidence"]
    revised = ledger.agent.client.call(
        "ask_revise",
        {
            "request_id": ledger.rid("rev"),
            "ask_id": ask["ask_id"],
            "if_revision": 1,
            "terms": ledger.terms(question="Revised without evidence?"),
        },
    ).result["ask"]
    assert revised["evidence"] == []
    got = ledger.owner.client.call("evidence_get", {"evidence_id": ref["evidence_id"]}).result
    assert base64.b64decode(got["content_base64"]) == BYTES
