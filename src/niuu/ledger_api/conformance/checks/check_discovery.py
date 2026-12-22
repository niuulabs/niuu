"""Discovery, identity and the read profile: what Forge checks at start (all read-only)."""

from __future__ import annotations

import httpx
import pytest

from niuu.ledger_api import contract
from niuu.ledger_api.client import CHECK_PAGE, LedgerClient
from niuu.ledger_api.conformance.harness import Harness

pytestmark = pytest.mark.readonly

CORE_KINDS = {"task", "decision", "approval", "waiting"}
EXPECTED_ROLE = {
    "owner": "owner",
    "steward": "steward",
    "agent": "agent",
    "other_agent": "agent",
    "authority": "answer_authority",
    "dispatcher": "dispatcher",
}


def test_discovery_document_matches_the_contract(ledger: Harness) -> None:
    """GET /.well-known/ledger-api: the Discovery schema, major version 1, the core kinds."""
    assert contract.schema_errors("Discovery", ledger.discovery, lenient=True) == []
    assert ledger.discovery["version"].split(".")[0] == "1"
    assert CORE_KINDS <= set(ledger.discovery["kinds"])
    declared = contract.protected_calls(ledger.discovery)
    calls = {c.name: c.write for c in contract.calls()}
    assert not [c for c in declared if calls.get(c) is False], "protects.{call} names a write"
    if ledger.discovery["version"] == contract.VERSION:
        assert declared <= set(calls), "protects.{call} names a call this version does not have"
    if "mcp" in ledger.discovery["capabilities"]:
        assert "mcp" in ledger.discovery


def test_discovery_needs_no_credential(ledger: Harness) -> None:
    """Discovery is readable without a credential and holds no data."""
    with httpx.Client(timeout=ledger.timeout_s) as http:
        response = http.get(ledger.discovery_url)
    assert response.status_code == 200
    assert response.json() == ledger.discovery


def test_every_credential_resolves_to_its_role(ledger: Harness) -> None:
    """whoami names each credential's principal, one tenant, the role its section needs."""
    tenants = {party.tenant for party in ledger.parties.values()}
    assert len(tenants) == 1, f"the suite's credentials span tenants {sorted(tenants)}"
    for name, party in ledger.parties.items():
        role = EXPECTED_ROLE.get(name)
        if role is not None:
            assert role in party.roles, f"[{name}] ({party.principal}) lacks role {role}"
        misplaced = contract.misplaced_roles(party.principal, party.roles)
        assert not misplaced, f"[{name}] ({party.principal}) holds {misplaced}"
        if "agent" in party.roles:
            # An agent credential never also acts as a person, answers, permits or dispatches.
            extra = set(party.roles) & {"owner", "steward", "answer_authority", "dispatcher"}
            assert not extra, f"[{name}] ({party.principal}) is an agent with {sorted(extra)}"


def test_no_credential_is_unauthenticated(ledger: Harness) -> None:
    """A call without a credential, or with an unknown one, is refused unauthenticated (401)."""
    for token in (None, "conformance-not-a-token"):
        client = LedgerClient(ledger.rest_base, token, ledger.timeout_s)
        try:
            reply = client.call("whoami", {})
        finally:
            client.close()
        assert reply.status == 401 and reply.code == "unauthenticated", reply.describe()
        assert client.violations == []


def test_unknown_input_field_is_refused(ledger: Harness) -> None:
    """Inputs are closed: an unknown field is validation_failed."""
    party = next(iter(ledger.parties.values()))
    reply = party.client.call("whoami", {"conformance": True})
    assert reply.code == "validation_failed", reply.describe()


@pytest.mark.parametrize("view", ["ready", "needs_followup", "waiting", "awaiting_decider"])
def test_views_read(ledger: Harness, view: str) -> None:
    """Each neutral view answers for [owner]'s person, with open items only."""
    party = ledger.parties.get("owner") or next(iter(ledger.parties.values()))
    result = party.client.call("view", {"name": view, "principal": ledger.owner_principal}).result
    assert result["name"] == view and result["principal"] == ledger.owner_principal
    for item in result["items"]:
        if view in ("ready", "waiting"):
            assert item["owner"] == ledger.owner_principal
        assert item["state"] == "open"


def test_feed_reads_in_order(ledger: Harness) -> None:
    """The feed pages forward with strictly increasing seq; next is always given."""
    party = next(iter(ledger.parties.values()))
    page = min(CHECK_PAGE, ledger.discovery["limits"]["max_page"])
    first = party.client.call("feed", {"limit": page}).result
    seqs = [e["seq"] for e in first["events"]]
    assert seqs == sorted(set(seqs))
    second = party.client.call("feed", {"after": first["next"], "limit": page}).result
    assert second["generation"] == first["generation"]
    if seqs and second["events"]:
        assert second["events"][0]["seq"] > seqs[-1]
