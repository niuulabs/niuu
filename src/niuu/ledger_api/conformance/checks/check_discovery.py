"""Discovery, identity and the read profile: what Forge checks at start (all read-only)."""

from __future__ import annotations

import httpx
import pytest

from niuu.ledger_api import contract
from niuu.ledger_api.client import LedgerClient
from niuu.ledger_api.conformance.harness import Harness

pytestmark = pytest.mark.readonly

CORE_KINDS = {"task", "decision", "approval", "waiting"}
EXPECTED_ROLE = {
    "owner": "owner",
    "agent": "agent",
    "other_agent": "agent",
    "authority": "answer_authority",
    "dispatcher": "dispatcher",
}


def test_discovery_document_matches_the_contract(ledger: Harness) -> None:
    """GET /.well-known/ledger-api: the Discovery schema, major version 1, the core kinds."""
    assert contract.schema_errors("Discovery", ledger.discovery) == []
    assert ledger.discovery["version"].split(".")[0] == "1"
    assert CORE_KINDS <= set(ledger.discovery["kinds"])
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


def test_unknown_call_is_not_found(ledger: Harness) -> None:
    """A call the contract does not name answers not_found."""
    party = next(iter(ledger.parties.values()))
    reply = party.client.call("conformance_no_such_call", {})
    assert reply.status == 404 and reply.code == "not_found", reply.describe()


@pytest.mark.parametrize("view", ["ready", "needs_review", "waiting", "awaiting_owner"])
def test_views_read(ledger: Harness, view: str) -> None:
    """Each neutral view answers for the owner, with open items of that owner only."""
    if ledger.owner_principal is None:
        pytest.skip("no [owner] principal in the credentials file")
    party = ledger.parties.get("owner") or next(iter(ledger.parties.values()))
    result = party.client.call("view", {"name": view, "owner": ledger.owner_principal}).result
    assert result["name"] == view and result["owner"] == ledger.owner_principal
    for item in result["items"]:
        assert item["owner"] == ledger.owner_principal
        assert item["state"] == "open"


def test_feed_reads_in_order(ledger: Harness) -> None:
    """The feed pages forward with strictly increasing seq; next is always given."""
    party = next(iter(ledger.parties.values()))
    first = party.client.call("feed", {"limit": 50}).result
    seqs = [e["seq"] for e in first["events"]]
    assert seqs == sorted(set(seqs))
    second = party.client.call("feed", {"after": first["next"], "limit": 50}).result
    assert second["generation"] == first["generation"]
    if seqs and second["events"]:
        assert second["events"][0]["seq"] > seqs[-1]
