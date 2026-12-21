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

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from niuu.ledger_api.canonical import terms_digest
from niuu.ledger_api.client import LedgerClient, Reply, discover, rest_base_of
from niuu.ledger_api.statement import build_statement, private_key_from_seed, sign_statement

#: The parties a full run needs, by section of the credentials file.
FULL_PARTIES = ("owner", "agent", "other_agent", "authority", "dispatcher")
CREDENTIAL_KEYS = {"token", "token_file", "principal", "signing_key", "signing_key_file"}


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
    token: str | None
    principal: str | None
    signing_key: Ed25519PrivateKey | None


def load_credentials(path: Path) -> dict[str, PartyCredentials]:
    """Read the suite's credentials file (TOML, one section per party; docs/ledger-
    api/conformance.md)."""
    document = tomllib.loads(path.read_text(encoding="utf-8"))
    out: dict[str, PartyCredentials] = {}
    for section, values in document.items():
        if not isinstance(values, dict):
            raise CredentialsError(f"{section} must be a [section]")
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


@dataclass
class Party:
    """One credential, resolved through whoami."""

    name: str
    client: LedgerClient
    principal: str
    tenant: str
    roles: tuple[str, ...]
    signing_key: Ed25519PrivateKey | None = None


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
        client = LedgerClient(self.rest_base, source.token, self.timeout_s)
        client.violations = source.violations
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

    def open_ask(self, item_id: str, by: str = "agent", **over: Any) -> dict[str, Any]:
        evidence = over.pop("evidence", None)
        body: dict[str, Any] = {
            "request_id": self.rid("ask"),
            "item_id": item_id,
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
    rest_base = rest_base_of(str(response.request.url), document)
    missing = [
        name for name in require if name not in credentials or credentials[name].token is None
    ]
    if missing:
        raise CredentialsError(f"the credentials file has no token for: {', '.join(missing)}")
    parties: dict[str, Party] = {}
    for name, creds in credentials.items():
        if creds.token is None:
            continue
        client = LedgerClient(rest_base, creds.token, timeout_s)
        who = client.call("whoami", {})
        if not who.ok:
            client.close()
            for party in parties.values():
                party.client.close()
            raise CredentialsError(f"[{name}] is not accepted by whoami: {who.describe()}")
        result = who.result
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
    )


def race(
    ledger: Harness, bodies: list[dict], party: str = "authority", call: str = "answer"
) -> list[Reply]:
    """Send every body at once, one connection each (the suite's race checks)."""
    clients = [ledger.fresh_client(party) for _ in bodies]
    barrier = threading.Barrier(len(bodies))
    replies: list[Reply | None] = [None] * len(bodies)

    def send(i: int) -> None:
        barrier.wait()
        replies[i] = clients[i].call(call, bodies[i])

    threads = [threading.Thread(target=send, args=(i,)) for i in range(len(bodies))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for c in clients:
        c.close()
    return [r for r in replies if r is not None]
