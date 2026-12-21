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
    """A pointer with a kept scheme comes back pinned to its version and hash."""
    schemes = ledger.discovery["evidence"]["pointer_schemes"]
    if not schemes:
        pytest.skip(
            "this Ledger keeps no pointer schemes (discovery evidence.pointer_schemes is empty)"
        )
    pointer = {
        "kind": "pointer",
        "uri": f"{schemes[0]}:conformance/{ledger.run_id}",
        "version": "v1",
        "sha256": hashlib.sha256(BYTES).hexdigest(),
    }
    item = ledger.create_item(evidence=[pointer])
    [ref] = item["evidence"]
    got = ledger.owner.client.call("evidence_get", {"evidence_id": ref["evidence_id"]}).result[
        "evidence"
    ]
    assert (got["uri"], got["version"], got["sha256"]) == (pointer["uri"], "v1", pointer["sha256"])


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
    if limit > 16 * 1024 * 1024:
        pytest.skip(f"max_evidence_bytes {limit} is too large to send in a check")
    item = ledger.create_item()
    reply = ledger.agent.client.call(
        "ask_open",
        {
            "request_id": ledger.rid("ask"),
            "item_id": item["item_id"],
            "terms": ledger.terms(),
            "evidence": [_copy(b"x" * (limit + 1))],
        },
    )
    assert reply.code == "evidence_not_kept", reply.describe()
    assert "ask_id" not in ledger.get_item(item["item_id"])["item"]
