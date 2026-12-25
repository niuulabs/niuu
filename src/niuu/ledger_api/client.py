"""A small synchronous client for a Ledger API endpoint, checking every answer against the contract.

It is what the conformance suite drives a Ledger with: each call is ``POST {rest_base}/{call}``
with a Bearer credential, and each answer is checked against the call's output schema (or
the Error schema and errors.json for a refusal). Violations are collected, never raised
mid-call, so a test can make its own assertion first and the suite still fails on them.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin

import httpx

from niuu.ledger_api import contract

DISCOVERY_PATH = "/.well-known/ledger-api"
#: The page a start check or a read-only check asks for (never above discovery's max_page):
#: one page is all those checks read, so the number only sizes that one answer.
CHECK_PAGE = 50


#: Starts the text of a refusal the Ledger's discovery declares (``protects.{call}``).
DECLARED = "[protected, as discovery declares] "


@dataclass(repr=False)
class Reply:
    """One HTTP answer from a Ledger, parsed."""

    call: str
    status: int
    body: Any
    #: Refused as ``protected`` where discovery declares ``protects.{call}``.
    declared: bool = False

    def __repr__(self) -> str:
        return self.describe()

    @property
    def ok(self) -> bool:
        return self.status == 200 and isinstance(self.body, dict) and self.body.get("ok") is True

    @property
    def code(self) -> str | None:
        if isinstance(self.body, dict) and self.body.get("ok") is False:
            code = self.body.get("code")
            return code if isinstance(code, str) else None
        return None

    @property
    def result(self) -> Any:
        if not self.ok:
            raise LedgerCallError(self)
        return self.body["result"]

    def describe(self) -> str:
        text = json.dumps(self.body, ensure_ascii=False)
        return f"{DECLARED if self.declared else ''}{self.call} -> HTTP {self.status} {text}"


class LedgerCallError(AssertionError):
    """A call expected to succeed was refused (or answered malformed)."""

    def __init__(self, reply: Reply) -> None:
        super().__init__(f"expected success: {reply.describe()}")
        self.reply = reply


def _redact(node: Any, secret: str) -> Any:
    """``node`` with ``secret`` replaced in every string and member name."""
    if isinstance(node, str):
        return node.replace(secret, "[credential]")
    if isinstance(node, list):
        return [_redact(v, secret) for v in node]
    if isinstance(node, dict):
        return {_redact(k, secret): _redact(v, secret) for k, v in node.items()}
    return node


@dataclass
class LedgerClient:
    """One credential's view of one Ledger.

    ``exact``: the Ledger declares the version of niuu's contract files, so a code or an enum
    value they do not name is a violation, not an addition of a later 1.x.
    """

    rest_base: str
    token: str | None = field(repr=False)
    timeout_s: float
    violations: list[str] = field(default_factory=list)
    exact: bool = False
    #: Calls this Ledger may refuse this credential as ``protected`` beyond the contract's list
    #: (discovery's ``protects.{call}``).
    may_protect: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        headers = {"accept": "application/json"}
        if self.token is not None:
            headers["authorization"] = f"Bearer {self.token}"
        self._http = httpx.Client(headers=headers, timeout=self.timeout_s)

    def close(self) -> None:
        self._http.close()

    def raw(self, name: str, body: Any, headers: dict[str, str] | None = None) -> httpx.Response:
        url = self.rest_base.rstrip("/") + "/" + name
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        merged = {"content-type": "application/json", **(headers or {})}
        return self._http.post(url, content=payload, headers=merged)

    def call(self, name: str, body: dict[str, Any] | None = None) -> Reply:
        response = self.raw(name, {} if body is None else body)
        try:
            parsed: Any = json.loads(response.text)
        except ValueError:
            parsed = None
        if self.token:
            # Never let an echoed credential reach a report or a failure message. Judged on the
            # decoded answer: JSON may spell the credential with escapes.
            clean = _redact(parsed, self.token)
            if clean != parsed:
                self.violations.append(f"{name}: the Ledger echoed the credential in its answer")
            parsed = clean
        reply = Reply(call=name, status=response.status_code, body=parsed)
        reply.declared = reply.code == "protected" and name in self.may_protect
        self._check(reply)
        return reply

    def _check(self, reply: Reply) -> None:
        where = f"{reply.call} (HTTP {reply.status})"
        if not isinstance(reply.body, dict):
            self.violations.append(f"{where}: the answer is not a JSON object")
            return
        if reply.ok:
            known = {c.name for c in contract.calls()}
            if reply.call not in known:
                return
            output = f"{reply.call}.output"
            for problem in contract.schema_errors(
                output, reply.body.get("result"), lenient=True, exact=self.exact
            ):
                self.violations.append(f"{where}: result {problem}")
            return
        for problem in contract.schema_errors("Error", reply.body, lenient=True, exact=self.exact):
            self.violations.append(f"{where}: error body {problem}")
        code = reply.code
        spec = contract.errors().get(code or "")
        if spec is None:
            if self.exact:
                self.violations.append(f"{where}: code {code} is not in errors.json")
            # A code a later 1.x adds: a 1.0 reader judges it by its status alone.
            if not 400 <= reply.status <= 599:
                self.violations.append(f"{where}: a refusal must have a 4xx or 5xx status")
            return
        if spec["status"] != reply.status:
            self.violations.append(
                f"{where}: code {code} must be HTTP {spec['status']}, not {reply.status}"
            )
        known = {c.name for c in contract.calls()}
        if reply.declared:
            return
        if reply.call in known and code not in contract.allowed_errors(reply.call):
            self.violations.append(f"{where}: {reply.call} may not answer {code} (calls.json)")


def discover(url: str, timeout_s: float) -> tuple[httpx.Response, Any]:
    """GET the discovery document at ``url`` (an origin, or the document's own URL)."""
    target = url if url.rstrip("/").endswith(DISCOVERY_PATH) else url.rstrip("/") + DISCOVERY_PATH
    with httpx.Client(timeout=timeout_s, headers={"accept": "application/json"}) as http:
        response = http.get(target)
    try:
        return response, response.json()
    except ValueError:
        return response, None


def rest_base_of(discovery_url: str, document: dict[str, Any]) -> str:
    """The absolute REST base a discovery document names (relative to the discovery origin)."""
    return urljoin(
        discovery_url if "://" in discovery_url else f"http://{discovery_url}",
        document["rest_base"],
    )
