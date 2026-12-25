"""The conformance suite's view of a Ledger under test: credentials, parties and helpers.

Black box: everything goes through the Ledger's HTTP calls. Every id the suite writes
carries a per-run tag, so the suite can run again and again against one test instance.
"""

from __future__ import annotations

import itertools
import threading
import tomllib
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from niuu.ledger_api import contract
from niuu.ledger_api.canonical import terms_digest
from niuu.ledger_api.client import LedgerClient, Reply, discover, rest_base_of
from niuu.ledger_api.statement import build_statement, private_key_from_seed, sign_statement

#: The parties a full run needs, by section of the credentials file.
FULL_PARTIES = ("owner", "steward", "agent", "other_agent", "authority", "dispatcher")
CREDENTIAL_KEYS = {"token", "token_file", "principal", "signing_key", "signing_key_file"}
#: The [evidence] section: a pointer target the test instance can verify durably.
#: The largest request body a check sends by default (--ledger-max-send-bytes): the
#: oversized-evidence check sends one copy above max_evidence_bytes, and a Ledger may set
#: that limit higher than a suite run should upload. A check that needs more is skipped
#: and the run reports itself incomplete.
DEFAULT_MAX_SEND_BYTES = 16 * 1024 * 1024
EVIDENCE_KEYS = {"pointer_uri", "pointer_version", "pointer_sha256"}


class CredentialsError(ValueError):
    """The conformance credentials file is missing something a run needs."""


def _secret(section: dict[str, Any], name: str, base: Path, where: str) -> str | None:
    inline, path = section.get(name), section.get(f"{name}_file")
    if inline is not None and path is not None:
        raise CredentialsError(f"[{where}] gives both {name} and {name}_file")
    if path is not None:
        return (base / str(path)).expanduser().read_text(encoding="utf-8").strip()
    return None if inline is None else str(inline).strip()


@dataclass(frozen=True)
class PartyCredentials:
    section: str
    token: str | None = field(repr=False)
    principal: str | None
    signing_key: Ed25519PrivateKey | None = field(repr=False)


def load_credentials(path: Path) -> dict[str, PartyCredentials]:
    """Read the suite's credentials file (TOML, one section per party; docs/ledger-
    api/conformance.md)."""
    document = tomllib.loads(path.read_text(encoding="utf-8"))
    out: dict[str, PartyCredentials] = {}
    for section, values in document.items():
        if not isinstance(values, dict):
            raise CredentialsError(f"{section} must be a [section]")
        if section == "evidence":
            continue
        unknown = set(values) - CREDENTIAL_KEYS
        if unknown:
            raise CredentialsError(f"[{section}] has unknown keys: {', '.join(sorted(unknown))}")
        seed = _secret(values, "signing_key", path.parent, section)
        out[section] = PartyCredentials(
            section=section,
            token=_secret(values, "token", path.parent, section),
            principal=values.get("principal"),
            signing_key=None if seed is None else private_key_from_seed(seed),
        )
    return out


def load_evidence_fixture(path: Path) -> dict[str, str] | None:
    """The [evidence] section: a pointer target provisioned on the test instance, or None."""
    section = tomllib.loads(path.read_text(encoding="utf-8")).get("evidence")
    if section is None:
        return None
    if set(section) != EVIDENCE_KEYS:
        raise CredentialsError(f"[evidence] needs exactly {', '.join(sorted(EVIDENCE_KEYS))}")
    return {k: str(v) for k, v in section.items()}


@dataclass
class Party:
    """One credential, resolved through whoami."""

    name: str
    client: LedgerClient
    principal: str
    tenant: str
    roles: tuple[str, ...]
    signing_key: Ed25519PrivateKey | None = field(default=None, repr=False)


@dataclass
class Harness:
    """Everything a conformance test needs to drive one Ledger."""

    discovery_url: str
    discovery: dict[str, Any]
    rest_base: str
    timeout_s: float
    concurrency: int
    parties: dict[str, Party]
    other_owner: str | None
    owner_principal: str | None
    #: whoami's default_decider, when the tenant has one configured.
    default_decider: str | None = None
    evidence_fixture: dict[str, str] | None = None
    max_send_bytes: int = DEFAULT_MAX_SEND_BYTES
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    _counter: itertools.count = field(default_factory=lambda: itertools.count(1))
    _lock: threading.Lock = field(default_factory=threading.Lock)

    # ── parties ────────────────────────────────────────────────────────────
    def party(self, name: str) -> Party:
        if name not in self.parties:
            raise CredentialsError(f"this check needs the [{name}] credential")
        return self.parties[name]

    @property
    def owner(self) -> Party:
        return self.party("owner")

    @property
    def steward(self) -> Party:
        return self.party("steward")

    @property
    def agent(self) -> Party:
        return self.party("agent")

    @property
    def other_agent(self) -> Party:
        return self.party("other_agent")

    @property
    def authority(self) -> Party:
        return self.party("authority")

    @property
    def dispatcher(self) -> Party:
        return self.party("dispatcher")

    def close(self) -> None:
        for party in self.parties.values():
            party.client.close()

    def violations(self) -> list[str]:
        found: list[str] = []
        for party in self.parties.values():
            found.extend(party.client.violations)
        return found

    def clear_violations(self) -> None:
        for party in self.parties.values():
            party.client.violations.clear()

    def fresh_client(self, name: str) -> LedgerClient:
        """Another connection with the same credential (for concurrent calls)."""
        source = self.party(name).client
        client = LedgerClient(self.rest_base, source.token, self.timeout_s, exact=source.exact)
        client.violations = source.violations
        client.may_protect = source.may_protect
        return client

    # ── ids ────────────────────────────────────────────────────────────────
    def rid(self, tag: str) -> str:
        with self._lock:
            n = next(self._counter)
        return f"cf-{self.run_id}-{tag}-{n}"

    # ── items, asks, answers ───────────────────────────────────────────────
    def create_item(
        self, by: str = "agent", *, kind: str = "decision", owner: str | None = None, **extra: Any
    ) -> dict[str, Any]:
        body = {
            "request_id": self.rid("item"),
            "producer_key": self.rid("key"),
            "owner": owner or self.owner.principal,
            "kind": kind,
            "title": extra.pop("title", f"conformance {self.run_id}"),
            "reason": "The conformance suite needs an item.",
            **extra,
        }
        return self.party(by).client.call("item_create", body).result["item"]

    @staticmethod
    def terms(**over: Any) -> dict[str, Any]:
        terms: dict[str, Any] = {
            "question": "Ship the conformance change?",
            "options": [
                {
                    "id": "approve",
                    "label": "Approve",
                    "next_step": "The agent ships it.",
                    "recommended": True,
                },
                {"id": "reject", "label": "Reject", "next_step": "The agent drops it."},
            ],
            "select": "one",
            "text": "none",
        }
        terms.update(over)
        return terms

    def open_ask(
        self, item_id: str, by: str = "agent", *, decider: str | None = None, **over: Any
    ) -> dict[str, Any]:
        """An ask [owner]'s person decides, unless ``decider`` names another."""
        evidence = over.pop("evidence", None)
        body: dict[str, Any] = {
            "request_id": self.rid("ask"),
            "item_id": item_id,
            "decider": decider or self.owner.principal,
            "terms": self.terms(**over),
        }
        if evidence is not None:
            body["evidence"] = evidence
        return self.party(by).client.call("ask_open", body).result["ask"]

    def item_with_ask(self, **over: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        item = self.create_item()
        return item, self.open_ask(item["item_id"], **over)

    def get_ask(self, ask_id: str, by: str = "owner") -> dict[str, Any]:
        return self.party(by).client.call("ask_get", {"ask_id": ask_id}).result["ask"]

    def get_item(self, item_id: str, by: str = "owner") -> dict[str, Any]:
        return self.party(by).client.call("item_get", {"item_id": item_id}).result

    def view_ids(
        self, name: str, principal: str | None = None, by: str = "owner", **extra: Any
    ) -> list[str]:
        """The item ids of one view, every page of it."""
        return [i["item_id"] for i in Harness.view_rows(self, name, principal, by, **extra)]

    def view_rows(
        self, name: str, principal: str | None = None, by: str = "owner", **extra: Any
    ) -> list[dict[str, Any]]:
        """The items of one view, every page of it."""
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        body = {"name": name, "principal": principal or self.owner.principal, **extra}
        while True:
            result = self.party(by).client.call("view", body).result
            rows.extend(result["items"])
            if "next" not in result:
                return rows
            assert result["next"] not in seen, "the view's cursor did not advance"
            seen.add(result["next"])
            body = {**body, "after": result["next"]}

    def feed_from(self, cursor: str, limit: int | None = None) -> list[dict[str, Any]]:
        """Every event after ``cursor``, every page of it."""
        events: list[dict[str, Any]] = []
        seen = {cursor}
        body: dict[str, Any] = {"after": cursor}
        if limit is not None:
            body["limit"] = limit
        while True:
            result = self.agent.client.call("feed", body).result
            if not result["events"]:
                return events
            assert result["next"] not in seen, "the feed's cursor did not advance"
            seen.add(result["next"])
            events.extend(result["events"])
            body = {**body, "after": result["next"]}

    def feed_head(self) -> str:
        """The cursor after the last event so far."""
        seen: set[str] = set()
        body: dict[str, Any] = {}
        while True:
            result = self.agent.client.call("feed", body).result
            if not result["events"]:
                return result["next"]
            assert result["next"] not in seen, "the feed's cursor did not advance"
            seen.add(result["next"])
            body = {"after": result["next"]}

    def answer_body(
        self,
        ask: dict[str, Any],
        options: list[str],
        *,
        text: str | None = None,
        basis: str = "explicit",
        request_id: str | None = None,
        signer: Ed25519PrivateKey | None = None,
        authority: str | None = None,
        **statement_over: Any,
    ) -> dict[str, Any]:
        rid = request_id or self.rid("answer")
        statement = build_statement(
            authority=authority or self.authority.principal,
            ask=ask,
            options=options,
            text=text,
            basis=basis,
            request_id=rid,
        )
        statement.update(statement_over)
        key = signer or self.authority.signing_key
        if key is None:
            raise CredentialsError("[authority] needs signing_key or signing_key_file")
        return {
            "request_id": rid,
            "statement": statement,
            "signature": sign_statement(statement, key),
        }

    def permit(self, ask: dict[str, Any], by: str = "authority", permitted: bool = True) -> Reply:
        """default_permit for the revision and digest of ``ask`` (what the decider saw)."""
        body = {
            "request_id": self.rid("permit"),
            "ask_id": ask["ask_id"],
            "ask_revision": ask["revision"],
            "digest": ask["digest"],
            "permitted": permitted,
        }
        return self.party(by).client.call("default_permit", body)

    def answer(
        self, ask: dict[str, Any], options: list[str], by: str = "authority", **kw: Any
    ) -> Reply:
        return self.party(by).client.call("answer", self.answer_body(ask, options, **kw))

    @staticmethod
    def digest_of(ask: dict[str, Any]) -> str:
        return terms_digest(ask)


def build_harness(
    *,
    url: str,
    credentials: dict[str, PartyCredentials],
    timeout_s: float,
    concurrency: int,
    require: tuple[str, ...],
) -> Harness:
    """Discover the Ledger and resolve each credential through whoami."""
    response, document = discover(url, timeout_s)
    if response.status_code != 200 or not isinstance(document, dict) or "rest_base" not in document:
        raise ConnectionError(
            f"no ledger-api discovery document at {response.request.url} "
            f"(HTTP {response.status_code})"
        )
    # No credential leaves before the document is a ledger-api/1 one and its rest_base is on
    # the very origin the operator named (scheme, host and port): a hostile or downgraded
    # discovery answer must not collect the suite's tokens.
    problems = contract.schema_errors("Discovery", document, lenient=True)
    if problems:
        raise ConnectionError(f"the discovery document is not ledger-api/1: {problems[0]}")
    discovery_url = str(response.request.url)
    rest_base = rest_base_of(discovery_url, document)
    parts = urlsplit(rest_base)
    if parts.query or parts.fragment:
        raise ConnectionError(f"rest_base {rest_base} carries a query or fragment")
    if parts[:2] != urlsplit(discovery_url)[:2]:
        raise ConnectionError(
            f"rest_base {rest_base} is not on the discovery origin {discovery_url}: refusing to "
            "send credentials there"
        )
    missing = [
        name for name in require if name not in credentials or credentials[name].token is None
    ]
    if missing:
        raise CredentialsError(f"the credentials file has no token for: {', '.join(missing)}")
    exact = document["version"] == contract.VERSION
    parties: dict[str, Party] = {}
    default_decider: str | None = None
    for name, creds in credentials.items():
        if creds.token is None:
            continue
        client = LedgerClient(rest_base, creds.token, timeout_s, exact=exact)
        who = client.call("whoami", {})
        if not who.ok:
            client.close()
            for party in parties.values():
                party.client.close()
            raise CredentialsError(f"[{name}] is not accepted by whoami: {who.describe()}")
        result = who.result
        # Only a full run claims; the read-only profile takes a bound credential as it is.
        if require and "agent" in result["roles"] and "session" in result:
            client.close()
            for party in parties.values():
                party.client.close()
            raise CredentialsError(
                f"[{name}] is bound to one session, and the suite claims from several: use an "
                "agent credential not bound to a session (binding is the implementation's to test)"
            )
        default_decider = result.get("default_decider", default_decider)
        if "agent" in result["roles"]:
            client.may_protect = contract.protected_calls(document)
        parties[name] = Party(
            name=name,
            client=client,
            principal=result["principal"],
            tenant=result["tenant"],
            roles=tuple(result["roles"]),
            signing_key=creds.signing_key,
        )
    other = credentials.get("other_owner")
    owner_creds = credentials.get("owner")
    owner_principal = parties["owner"].principal if "owner" in parties else None
    if owner_principal is None and owner_creds is not None:
        owner_principal = owner_creds.principal
    return Harness(
        discovery_url=str(response.request.url),
        discovery=document,
        rest_base=rest_base,
        timeout_s=timeout_s,
        concurrency=concurrency,
        parties=parties,
        other_owner=None if other is None else other.principal,
        owner_principal=owner_principal,
        default_decider=default_decider,
    )


def race(
    ledger: Harness, bodies: list[dict], party: str = "authority", call: str = "answer"
) -> list[Reply]:
    """Send every body to one call at once, one connection each (the suite's race checks)."""
    return race_calls(ledger, [(party, call, body) for body in bodies])


def race_calls(ledger: Harness, requests: list[tuple[str, str, dict]]) -> list[Reply]:
    """Send ``(party, call, body)`` requests at once; one reply per request, in order.

    A request that raised (a timeout, a dropped connection) fails the check: a race is
    judged on every request's answer, never on the ones that happened to come back.
    """
    clients = [ledger.fresh_client(party) for party, _, _ in requests]
    barrier = threading.Barrier(len(requests))
    replies: list[Reply | None] = [None] * len(requests)
    failures: list[str] = []

    def send(i: int) -> None:
        _, call, body = requests[i]
        try:
            barrier.wait()
            replies[i] = clients[i].call(call, body)
        except Exception as exc:  # noqa: BLE001 - reported below, the race fails
            failures.append(f"request {i} ({call}): {type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=send, args=(i,)) for i in range(len(requests))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for c in clients:
        c.close()
    if failures:
        raise AssertionError("a raced request got no answer: " + "; ".join(failures))
    return [r for r in replies if r is not None]
