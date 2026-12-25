"""Forge's start check of a configured Ledger, without pytest (docs/ledger-api/discovery.md).

The same reads as the suite's ``--read-only`` profile, cut to what a service runs on every
start: discovery (a ledger-api/1 document whose rest_base is on the configured origin),
``whoami`` for its credential, every view for one person, and one feed page, each answer
checked against the contract. It writes nothing. Any failure raises: a Ledger that fails it
is a configuration error, never a silent fallback.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlsplit

from niuu.ledger_api import contract
from niuu.ledger_api.client import CHECK_PAGE, LedgerClient, discover, rest_base_of

VIEWS = ("ready", "needs_followup", "waiting", "awaiting_decider")


class LedgerStartCheckError(RuntimeError):
    """The configured Ledger is not usable as ledger-api/1."""


@dataclass(frozen=True)
class StartCheckResult:
    discovery_url: str
    rest_base: str
    version: str
    principal: str
    roles: tuple[str, ...]
    capabilities: tuple[str, ...] = field(default_factory=tuple)


def check_ledger(*, url: str, token: str, principal: str, timeout_s: float) -> StartCheckResult:
    """Run the start check against ``url`` with ``token``, reading ``principal``'s views."""
    response, document = discover(url, timeout_s)
    if response.status_code != 200 or not isinstance(document, dict):
        raise LedgerStartCheckError(
            f"no ledger-api discovery document at {response.request.url} "
            f"(HTTP {response.status_code})"
        )
    problems = contract.schema_errors("Discovery", document, lenient=True)
    if problems:
        raise LedgerStartCheckError(f"the discovery document is not ledger-api/1: {problems}")
    discovery_url = str(response.request.url)
    rest_base = rest_base_of(discovery_url, document)
    parts = urlsplit(rest_base)
    if parts.query or parts.fragment or parts[:2] != urlsplit(discovery_url)[:2]:
        raise LedgerStartCheckError(f"rest_base {rest_base} is not on {discovery_url}'s origin")
    client = LedgerClient(rest_base, token, timeout_s)
    try:
        who = client.call("whoami", {})
        if not who.ok:
            raise LedgerStartCheckError(f"whoami refused the credential: {who.describe()}")
        misplaced = contract.misplaced_roles(who.result["principal"], who.result["roles"])
        if misplaced:
            raise LedgerStartCheckError(
                f"{who.result['principal']} holds {', '.join(misplaced)}: no agent or session may"
            )
        page = min(CHECK_PAGE, document["limits"]["max_page"])
        for view in VIEWS:
            reply = client.call("view", {"name": view, "principal": principal, "limit": page})
            if not reply.ok:
                raise LedgerStartCheckError(f"view {view} failed: {reply.describe()}")
        feed = client.call("feed", {"limit": page})
        if not feed.ok:
            raise LedgerStartCheckError(f"feed failed: {feed.describe()}")
        if client.violations:
            raise LedgerStartCheckError(
                "answers outside the contract: " + "; ".join(client.violations)
            )
        result = who.result
        return StartCheckResult(
            discovery_url=discovery_url,
            rest_base=rest_base,
            version=document["version"],
            principal=result["principal"],
            roles=tuple(result["roles"]),
            capabilities=tuple(document["capabilities"]),
        )
    finally:
        client.close()
