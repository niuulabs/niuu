"""A test-only, in-memory Ledger implementing ledger-api/1, to prove the contract and the suite.

It is not a product Ledger and is never shipped: niuu ships no Ledger. It exists so the
conformance suite can be run green in niuu's own tests, and so deliberately broken
variants (``mutations``) can prove the suite catches each broken promise.

Every call runs on the event loop without awaiting, so calls are serialised; the
``race_window`` mutation yields between check and write to let races through.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import uuid
from collections.abc import Iterable
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from niuu.ledger_api import contract
from niuu.ledger_api.canonical import canonical_bytes, terms_digest
from niuu.ledger_api.contract import parse_timestamp
from niuu.ledger_api.statement import public_key_from_b64url, verify_statement

REST_BASE = "/ledger-api/v1"
MUTATIONS = frozenset(
    {
        "agent_answers",
        "no_stale_check",
        "race_window",
        "withdraw_unprotects",
        "no_replay",
        "default_unchecked",
        "plain_edge_after_answer",
        "approval_takes_one_tap",
        "approval_takes_one_tap_in_views",
        "plain_edge_onto_a_decision",
        "plain_edge_onto_an_approval",
        "plain_edge_onto_a_closed_decision",
        "plain_edge_onto_asked_work",
        "plain_edge_onto_closed_asked_work",
        "ask_on_a_task",
        "ask_on_a_commitment",
        "ask_on_work_by_its_owner",
        "permit_any_revision",
        "unbound_consequences",
        "replay_stale_claim",
        "options_mutable",
        "agent_reopens",
        "late_edge_release",
        "bare_ask_answered",
        "lost_default_receipt",
        "rebase_on_edges_only",
        "invented_event_type",
        "late_retitle",
        "late_retitle_if_blocked",
        "retitle_locked",
        "approval_retitle",
        "approval_retitle_if_refused",
        "asked_titles_locked",
        "dependent_body_revises",
        "agents_own_nothing",
        "item_owner_protects",
        "steward_decides",
        "steward_cannot_close",
        "any_decider",
        "reassign_moves_decider",
        "reassign_revises",
        "reassign_silent",
        "ready_lists_asks",
        "approvals_are_work",
        "approvals_lost",
        "awaiting_by_owner",
        "owners_steer_all",
        "close_releases",
        "first_ask_only",
        "owner_protects_after_answer",
        "reassign_resets_default",
        "causeless_receipts",
        "events_without_item",
        "undeclared_protection",
        "close_protected_for_good",
        "done_after_a_no",
        "done_after_a_withdrawal",
        "one_yes_is_enough",
        "close_during_a_revision",
        "withdrawn_item_locked",
        "one_decider_closes",
        "decider_shut_out",
        "released_retitle",
        "earlier_yes_releases",
        "authority_edits",
        "authority_edits_its_own",
        "approval_retitle_in_revision",
        "changed_answer_undelivered",
        "reason_optional",
        "reason_outside_key",
        "reason_follows_updates",
    }
)
OPEN_RECEIPT_STATES = {"pending", "sent", "unknown", "claimed"}
SETTLED = {"done", "failed", "declined"}
_DURATION = re.compile(
    r"^P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?$"
)


class Refusal(Exception):  # noqa: N818 - a refusal is an answer, not a failure
    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code, self.message, self.extra = code, message, extra


def _now() -> datetime:
    return datetime.now(UTC)


def _ts(when: datetime) -> str:
    return when.isoformat().replace("+00:00", "Z")


def _duration(text: str) -> timedelta:
    m = _DURATION.match(text)
    if m is None:
        raise Refusal("validation_failed", f"bad duration {text}")
    w, d, h, mi = (int(x) if x else 0 for x in m.groups()[:4])
    seconds = float(m.group(5)) if m.group(5) else 0.0
    return timedelta(weeks=w, days=d, hours=h, minutes=mi, seconds=seconds)


def _due(default: dict, revised: datetime) -> datetime:
    """When a default falls due; terms that name no date there is are refused."""
    try:
        if "after" in default:
            return revised + _duration(default["after"])
        return parse_timestamp(default["at"])
    except OverflowError as exc:
        raise Refusal("validation_failed", "default.after is out of range") from exc


@dataclass
class Credential:
    principal: str
    roles: tuple[str, ...]
    read_only: bool = False
    #: The one session this credential is bound to, when it is.
    session: str | None = None
    #: The principals whose items (as owner) and asks (as decider) it sees; None: the whole tenant.
    scope: frozenset[str] | None = None


#: The scope of the call being served.
_SCOPE: ContextVar[frozenset[str] | None] = ContextVar("scope", default=None)


@dataclass
class Edge:
    src: str
    dst: str
    condition: dict | None
    released: bool = False


@dataclass
class State:
    items: dict[str, dict] = field(default_factory=dict)
    asks: dict[str, dict] = field(default_factory=dict)
    edges: dict[tuple[str, str], Edge] = field(default_factory=dict)
    receipts: dict[str, dict] = field(default_factory=dict)
    evidence: dict[str, tuple[dict, bytes | None]] = field(default_factory=dict)
    events: list[dict] = field(default_factory=list)
    requests: dict[tuple[str, str], tuple[bytes, dict]] = field(default_factory=dict)
    producer_keys: dict[tuple[str, str], tuple[str, bytes]] = field(default_factory=dict)


class ReferenceLedger:
    def __init__(
        self,
        *,
        tenant: str,
        credentials: dict[str, Credential],
        authorities: dict[str, str],
        mutations: frozenset[str] = frozenset(),
        max_evidence_bytes: int = 64 * 1024,
        pointer_schemes: tuple[str, ...] = ("artifact",),
        pointer_targets: dict[str, tuple[str, str]] | None = None,
        persons: frozenset[str] = frozenset(),
        default_decider: str | None = None,
    ) -> None:
        unknown = mutations - MUTATIONS
        if unknown:
            raise ValueError(f"unknown mutations {sorted(unknown)}")
        self.tenant = tenant
        self.credentials = credentials
        self.authorities = {p: public_key_from_b64url(k) for p, k in authorities.items()}
        self.mutations = mutations
        self.max_evidence_bytes = max_evidence_bytes
        self.pointer_schemes = pointer_schemes
        #: The pointer targets this Ledger can verify durably: uri -> (version, sha256).
        self.pointer_targets = pointer_targets or {}
        #: The people of this tenant (who may decide), and who decides when an ask names nobody.
        self.persons = persons
        self.default_decider = default_decider
        self.generation = uuid.uuid4().hex[:8]
        self.s = State()
        self.max_page = 200
        self.version = "1.0"
        #: Calls whose every write by an agent is refused (declared in discovery).
        self.protects: tuple[str, ...] = ()
        #: Names of terms a later minor accepts.
        self.later_terms: tuple[str, ...] = ()
        #: Three things the contract leaves open: refusing done for an unanswered decision, the
        #: revision a new item starts at, and refusing an answer authority as an owner.
        self.decisions_need_answers = False
        self.first_revision = 1
        self.authorities_own_nothing = False
        #: Seconds a call takes before it runs, by call name (a slow Ledger).
        self.delays: dict[str, float] = {}
        self.kinds = ["task", "decision", "approval", "waiting", "commitment", "idea"]

    # ── plumbing ───────────────────────────────────────────────────────────
    def app(self) -> Starlette:
        return Starlette(
            routes=[
                Route("/.well-known/ledger-api", self._discovery, methods=["GET"]),
                Route(REST_BASE + "/{call}", self._call, methods=["POST"]),
            ]
        )

    async def _discovery(self, _request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "api": "ledger-api",
                "version": self.version,
                "implementation": {"name": "niuu-test-reference", "version": "0"},
                "rest_base": REST_BASE,
                "sign_in": {"scheme": "bearer"},
                "capabilities": ["extra_kinds", *(contract.PROTECTS + c for c in self.protects)],
                "kinds": self.kinds,
                "limits": {
                    "max_options": 16,
                    "max_evidence_bytes": self.max_evidence_bytes,
                    "max_page": self.max_page,
                },
                "evidence": {"pointer_schemes": list(self.pointer_schemes)},
            }
        )

    def _error(self, r: Refusal) -> JSONResponse:
        status = contract.errors()[r.code]["status"]
        return JSONResponse(
            {"ok": False, "code": r.code, "error": r.message, **r.extra}, status_code=status
        )

    async def _call(self, request: Request) -> JSONResponse:
        name = request.path_params["call"]
        try:
            auth = request.headers.get("authorization", "")
            cred = self.credentials.get(auth[7:]) if auth.startswith("Bearer ") else None
            if cred is None:
                raise Refusal("unauthenticated", "no or unknown credential")
            names = {c.name for c in contract.calls()}
            if name not in names:
                raise Refusal("not_found", "no such call")
            await asyncio.sleep(self.delays.get(name, 0))
            raw = await request.body()
            body = json.loads(raw) if raw else {}
            if not isinstance(body, dict):
                raise Refusal("validation_failed", "the body must be an object")
            named = body
            if self.later_terms and isinstance(body.get("terms"), dict):
                terms = {k: v for k, v in body["terms"].items() if k not in self.later_terms}
                named = {**body, "terms": terms}
            if "reason_optional" in self.mutations and name == "item_create":
                named = {"reason": "n/a", **named}
            problems = contract.schema_errors(f"{name}.input", named)
            if name == "item_create" and any("reason" in p for p in problems):
                problems.insert(0, 'send reason: one line on why this task exists, or "n/a"')
            if problems:
                raise Refusal("validation_failed", "; ".join(problems)[:1900])
            definition = contract.call(name)
            if definition.write and cred.read_only:
                raise Refusal("forbidden", "this credential is read-only")
            if cred.session is not None and body.get("session", cred.session) != cred.session:
                raise Refusal("forbidden", "this credential is bound to another session")
            _SCOPE.set(cred.scope)
            undeclared = "undeclared_protection" in self.mutations and name == "item_update"
            if (undeclared or name in self.protects) and "agent" in cred.roles:
                raise Refusal("protected", "this Ledger lets agents make no such write")
            handler = getattr(self, f"c_{name}")
            if not definition.write:
                result = await handler(cred, body)
            elif name == "answer":
                result = await handler(cred, body)
            else:
                result = await self._write(cred, name, body, handler)
            return JSONResponse({"ok": True, "result": result})
        except Refusal as r:
            return self._error(r)

    @staticmethod
    def _request_key(call: str, body: dict) -> bytes:
        return canonical_bytes({"call": call, "body": body})

    def _replay(self, cred: Credential, call: str, body: dict) -> dict | None:
        if "no_replay" in self.mutations:
            return None
        stored = self.s.requests.get((cred.principal, body["request_id"]))
        if stored is None:
            return None
        if stored[0] != self._request_key(call, body):
            raise Refusal("request_id_reused", "this request id was used for another call or body")
        if call == "delivery_claim" and "replay_stale_claim" not in self.mutations:
            # A replayed claim authorises acting: only while this session still holds it.
            r = self._recipient_receipt(cred, body["receipt_id"])
            if r["state"] != "claimed":
                raise Refusal("receipt_state", "the claim was released: claim again")
            if r["claim"]["session"] != body["session"]:
                raise Refusal("receipt_claimed", "another session holds the claim")
        return {**stored[1], "replayed": True}

    def _store(self, cred: Credential, call: str, body: dict, result: dict) -> dict:
        self.s.requests[(cred.principal, body["request_id"])] = (
            self._request_key(call, body),
            result,
        )
        return result

    async def _write(self, cred: Credential, call: str, body: dict, handler: Any) -> dict:
        replay = self._replay(cred, call, body)
        if replay is not None:
            return replay
        result = await handler(cred, body)
        return self._store(cred, call, body, {**result, "replayed": False})

    def _event(self, type_: str, item_id: str, by: str, **extra: Any) -> None:
        if type_ == "edge.added" and "invented_event_type" in self.mutations:
            # About something else than an item, as a type 1.x adds may be.
            self._event("edge.noted", item_id, by, **extra)
            del self.s.events[-1]["item_id"]
        self.s.events.append(
            {
                "seq": len(self.s.events) + 1,
                "at": _ts(_now()),
                "type": type_,
                "item_id": item_id,
                "by": by,
                **extra,
            }
        )
        if type_ == "item.closed" and "events_without_item" in self.mutations:
            del self.s.events[-1]["item_id"]

    def _seen(self, item_id: str) -> bool:
        scope = _SCOPE.get()
        if scope is None:
            return True
        item = self.s.items[item_id]
        ask = self.s.asks.get(item.get("_ask") or "")
        return item["owner"] in scope or (ask is not None and ask["decider"] in scope)

    def _item(self, item_id: str) -> dict:
        item = self.s.items.get(item_id)
        if item is None or not self._seen(item_id):
            raise Refusal("not_found", "no such item")
        return item

    def _ask(self, ask_id: str) -> dict:
        ask = self.s.asks.get(ask_id)
        if ask is None or not self._seen(ask["item_id"]):
            raise Refusal("not_found", "no such ask")
        return ask

    def _receipt(self, receipt_id: str) -> dict:
        receipt = self.s.receipts.get(receipt_id)
        if receipt is None or not self._seen(receipt["item_id"]):
            raise Refusal("not_found", "no such receipt")
        return receipt

    # ── readiness and rendering ────────────────────────────────────────────
    def _edge_state(self, e: Edge) -> str:
        prerequisite = self.s.items[e.dst]
        # A plain edge onto a decision can only be one from before the rule: closing meets it never.
        plain = e.condition is None and prerequisite["kind"] not in ("decision", "approval")
        if plain or "close_releases" in self.mutations:
            if prerequisite["state"] == "done":
                return "met"
        if e.condition is None:
            return "pending"
        if e.released:
            return "met"
        ask = self.s.asks[e.condition["ask_id"]]
        if ask["state"] == "withdrawn":
            return "blocked"
        if ask["state"] == "answered":
            return "blocked"
        return "pending"

    def _ready(self, item: dict) -> bool:
        if item["state"] != "open":
            return False
        return all(
            self._edge_state(e) == "met"
            for (src, _), e in self.s.edges.items()
            if src == item["item_id"]
        )

    def _render_edge(self, e: Edge) -> dict:
        out = {"from": e.src, "to": e.dst, "type": "depends_on", "state": self._edge_state(e)}
        if e.condition is not None:
            out["condition"] = e.condition
        return out

    def _render_item(self, item: dict) -> dict:
        out = {k: v for k, v in item.items() if not k.startswith("_")}
        out["ready"] = self._ready(item)
        out["depends_on"] = [
            self._render_edge(e) for (src, _), e in self.s.edges.items() if src == item["item_id"]
        ]
        ask_id = item.get("_ask")
        if ask_id is not None:
            out["ask_id"] = ask_id
            out["ask_state"] = self.s.asks[ask_id]["state"]
        one_tap = item["kind"] == "decision" or "approval_takes_one_tap" in self.mutations
        out["needs_confirmation"] = not one_tap
        return out

    def _render_ask(self, ask: dict) -> dict:
        out = {k: v for k, v in ask.items() if not k.startswith("_")}
        out["ready"] = self._ready(self.s.items[ask["item_id"]])
        out["acceptances"] = [dict(a) for a in ask["_acceptances"]]
        return out

    # ── evidence ───────────────────────────────────────────────────────────
    def _keep_evidence(self, entries: list[dict]) -> list[dict]:
        kept: list[tuple[dict, bytes | None]] = []
        for e in entries:
            eid = "E-" + uuid.uuid4().hex[:12]
            if e["kind"] == "copy":
                data = base64.b64decode(e["content_base64"])
                if len(data) > self.max_evidence_bytes:
                    raise Refusal("evidence_not_kept", "the copy is larger than max_evidence_bytes")
                ref = {
                    "evidence_id": eid,
                    "kind": "copy",
                    "media_type": e["media_type"],
                    "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
                if "name" in e:
                    ref["name"] = e["name"]
                kept.append((ref, data))
                continue
            scheme = e["uri"].split(":", 1)[0]
            if scheme not in self.pointer_schemes:
                raise Refusal("evidence_not_kept", f"pointers with scheme {scheme} are not kept")
            if self.pointer_targets.get(e["uri"]) != (e["version"], e["sha256"]):
                raise Refusal("evidence_not_kept", "the pointer's version and hash do not verify")
            ref = {
                "evidence_id": eid,
                "kind": "pointer",
                "uri": e["uri"],
                "version": e["version"],
                "sha256": e["sha256"],
            }
            if "name" in e:
                ref["name"] = e["name"]
            kept.append((ref, None))
        for ref, data in kept:
            self.s.evidence[ref["evidence_id"]] = (ref, data)
        return [ref for ref, _ in kept]

    # ── calls ──────────────────────────────────────────────────────────────
    async def c_whoami(self, cred: Credential, _body: dict) -> dict:
        bound = {} if cred.session is None else {"session": cred.session}
        if self.default_decider is not None:
            bound["default_decider"] = self.default_decider
        return {
            "principal": cred.principal,
            "tenant": self.tenant,
            "roles": list(cred.roles),
            "read_only": cred.read_only,
            **bound,
        }

    def _need(self, cred: Credential, *roles: str, code: str = "forbidden") -> None:
        if not set(roles) & set(cred.roles):
            raise Refusal(code, f"needs one of the roles {roles}")

    def _own_items_only(self, cred: Credential, owner: str, concerned: Iterable[dict] = ()) -> None:
        """An owner acts on their own items; they and an authority on asks they may decide."""
        free = {"agent", "steward"} & set(cred.roles)
        if "authority_edits" in self.mutations and "answer_authority" in cred.roles:
            return
        own = owner == cred.principal and (
            "owner" in cred.roles or "authority_edits_its_own" in self.mutations
        )
        if free or own or "owners_steer_all" in self.mutations:
            return
        concerned = list(concerned)
        if not concerned or not self._decides(cred, concerned):
            raise Refusal("forbidden", "neither yours nor a step an ask gives you a say in")

    def _current_acceptance(self, ask: dict) -> dict | None:
        current = [a for a in ask["_acceptances"] if a["ask_revision"] == ask["revision"]]
        return current[0] if current else None

    def _decides(self, cred: Credential, concerned: Iterable[dict]) -> bool:
        """An authority, or the person who decides every ask concerned; owning is no say."""
        if "answer_authority" in cred.roles:
            return True
        if "first_ask_only" in self.mutations:
            concerned = list(concerned)[:1]
        if (
            "owner_protects_after_answer" in self.mutations
            and "owner" in cred.roles
            and all(
                ask["state"] == "answered"
                and self.s.items[ask["item_id"]]["owner"] == cred.principal
                for ask in concerned
            )
        ):
            return True
        if "steward" in cred.roles and "steward_decides" in self.mutations:
            return True
        if "item_owner_protects" in self.mutations and all(
            self.s.items[ask["item_id"]]["owner"] == cred.principal for ask in concerned
        ):
            return True
        person = {"owner", "steward"} & set(cred.roles) and "agent" not in cred.roles
        return bool(person) and all(ask["decider"] == cred.principal for ask in concerned)

    def _is_agent(self, principal: str) -> bool:
        return principal.startswith("agent:") or any(
            c.principal == principal and "agent" in c.roles for c in self.credentials.values()
        )

    def _may_own(self, principal: str) -> None:
        if self.authorities_own_nothing and principal.startswith("authority:"):
            raise Refusal("validation_failed", "an answer authority is responsible for no work")

    async def c_item_create(self, cred: Credential, b: dict) -> dict:
        lax = ["answer_authority"] if "authority_edits" in self.mutations else []
        self._need(cred, "owner", "steward", "agent", *lax)
        if self._is_agent(b["owner"]) and "agents_own_nothing" in self.mutations:
            raise Refusal("validation_failed", "an item's owner is a person, never an agent")
        self._own_items_only(cred, b["owner"])
        self._may_own(b["owner"])
        if b["kind"] not in self.kinds:
            raise Refusal("validation_failed", "unknown kind")
        named = ("owner", "kind", "title", "reason", "body", "evidence")
        if "reason_outside_key" in self.mutations:
            named = tuple(k for k in named if k != "reason")
        content = canonical_bytes({k: b.get(k) for k in named})
        known = self.s.producer_keys.get((cred.principal, b["producer_key"]))
        if known is not None:
            self._item(known[0])  # not_found once it is outside the scope, whatever is sent
            if known[1] != content:
                raise Refusal(
                    "producer_key_conflict", "the key names another item", item_id=known[0]
                )
            return {"item": self._render_item(self._item(known[0])), "created": False}
        evidence = self._keep_evidence(b.get("evidence", []))
        now = _ts(_now())
        item_id = "I-" + uuid.uuid4().hex[:12]
        item = {
            "item_id": item_id,
            "tenant": self.tenant,
            "owner": b["owner"],
            "kind": b["kind"],
            "title": b["title"],
            "state": "open",
            "revision": self.first_revision,
            "producer": {"principal": cred.principal, "key": b["producer_key"]},
            "created_by": cred.principal,
            "created_at": now,
            "updated_at": now,
            "evidence": evidence,
        }
        for k in ("reason", "body"):
            if k in b:
                item[k] = b[k]
        self.s.items[item_id] = item
        self.s.producer_keys[(cred.principal, b["producer_key"])] = (item_id, content)
        self._event("item.created", item_id, cred.principal)
        return {"item": self._render_item(item), "created": True}

    async def c_item_get(self, _cred: Credential, b: dict) -> dict:
        item = self._item(b["item_id"])
        out: dict[str, Any] = {"item": self._render_item(item)}
        if item.get("_ask"):
            out["ask"] = self._render_ask(self.s.asks[item["_ask"]])
        return out

    def _touch(self, item: dict) -> None:
        item["revision"] += 1
        item["updated_at"] = _ts(_now())

    def _title_asks(self, item: dict) -> list[dict]:
        """The asks this title was answered on: its own approval, and those it waits for."""
        found = []
        ask = self.s.asks.get(item.get("_ask") or "")
        answered = ask is not None and ask["state"] == "answered"
        kept = ask is not None and item["kind"] == "approval" and bool(ask["_acceptances"])
        if "approval_retitle_in_revision" in self.mutations:
            kept = kept and answered
        if answered or kept:
            refused = ask["_acceptances"][-1]["answer"]["options"] == ["reject"]
            lax = "approval_retitle" in self.mutations or (
                refused and "approval_retitle_if_refused" in self.mutations
            )
            if "asked_titles_locked" in self.mutations or (item["kind"] == "approval" and not lax):
                found.append(ask)
        if "late_retitle" in self.mutations:
            return found
        for e in self.s.edges.values():
            if e.condition is None or e.src != item["item_id"]:
                continue
            ask = self.s.asks[e.condition["ask_id"]]
            lax = not e.released and "late_retitle_if_blocked" in self.mutations
            released = e.released and "released_retitle" not in self.mutations
            if (ask["state"] == "answered" or released) and not lax:
                found.append(ask)
        return found

    async def c_item_update(self, cred: Credential, b: dict) -> dict:
        self._need(cred, "owner", "steward", "agent", "answer_authority")
        item = self._item(b["item_id"])
        retitled = "title" in b and b["title"] != item["title"]
        concerned = self._title_asks(item) if retitled else []
        # Deciding lets a person set the protected title, nothing else of somebody's item.
        title_only = not {"body", "owner"} & set(b)
        self._own_items_only(cred, item["owner"], concerned if title_only else [])
        if item["state"] != "open":
            raise Refusal("item_closed", "the item is closed")
        if b["if_revision"] != item["revision"]:
            raise Refusal("revision_conflict", "the item changed")
        self._may_own(b.get("owner", item["owner"]))
        rewritten = "body" in b and b["body"] != item.get("body")
        locked = "retitle_locked" in self.mutations
        if locked or (concerned and not self._decides(cred, concerned)):
            raise Refusal(
                "protected", "only the decider or an authority retitles work an answer was about"
            )
        for k in ("title", "body"):
            if k in b:
                item[k] = b[k]
        if "reason_follows_updates" in self.mutations:
            item["reason"] = b.get("body", item.get("reason"))
        before, after = item["owner"], b.get("owner", item["owner"])
        item["owner"] = after
        self._touch(item)
        silent = "reassign_silent" in self.mutations
        if retitled or rewritten or before == after or silent:
            self._event("item.updated", item["item_id"], cred.principal)
        if before != after:
            ask = self.s.asks.get(item.get("_ask") or "")
            if not silent:
                self._event(
                    "item.reassigned",
                    item["item_id"],
                    cred.principal,
                    from_owner=before,
                    owner=after,
                )
            if ask is not None and "reassign_moves_decider" in self.mutations:
                ask["decider"] = after
                self._bind(ask)
            if ask is not None and "reassign_resets_default" in self.mutations:
                ask["default_permitted"] = False
            if "reassign_revises" in self.mutations:
                self._consequences_changed(item.get("_ask"), cred.principal)
        if retitled or rewritten:
            self._consequences_changed(item.get("_ask"), cred.principal)
        if retitled or (rewritten and "dependent_body_revises" in self.mutations):
            # It may be a consequence shown on other asks too: those get a new revision.
            for e in list(self.s.edges.values()):
                if e.condition is not None and e.src == item["item_id"]:
                    self._consequences_changed(e.condition["ask_id"], cred.principal)
        return {"item": self._render_item(item)}

    def _asks_concerned(self, item: dict) -> tuple[list[dict], list[Edge]]:
        """The item's own ask and those its conditional edges wait on, and these edges."""
        own = self.s.asks.get(item.get("_ask") or "")
        edges = [
            e for e in self.s.edges.values() if e.condition is not None and e.src == item["item_id"]
        ]
        waits_on = [self.s.asks[e.condition["ask_id"]] for e in edges]
        return [a for a in (own, *waits_on) if a is not None], edges

    def _close_protected(self, item: dict, state: str) -> bool:
        """While an ask concerned is open; for done also while a condition is not met."""
        asks, edges = self._asks_concerned(item)
        if "close_protected_for_good" in self.mutations:
            return bool(asks)
        if "withdrawn_item_locked" in self.mutations and any(
            a["state"] == "withdrawn" and a["item_id"] == item["item_id"] for a in asks
        ):
            return state == "done"
        lax = "close_during_a_revision" in self.mutations
        if any(a["state"] == "open" and not (lax and a["_acceptances"]) for a in asks):
            return True
        unmet = [self.s.asks[e.condition["ask_id"]] for e in edges if self._edge_state(e) != "met"]
        if "done_after_a_no" in self.mutations:
            unmet = [a for a in unmet if a["state"] != "answered"]
        if "done_after_a_withdrawal" in self.mutations:
            unmet = [a for a in unmet if a["state"] != "withdrawn"]
        if "one_yes_is_enough" in self.mutations and len(unmet) < len(edges):
            unmet = []
        return state == "done" and bool(unmet)

    async def c_item_close(self, cred: Credential, b: dict) -> dict:
        self._need(cred, "owner", "steward", "agent", "answer_authority")
        item = self._item(b["item_id"])
        concerned, edges = self._asks_concerned(item)
        protected = self._close_protected(item, b["state"])
        shut_out = "decider_shut_out" in self.mutations and not protected
        self._own_items_only(cred, item["owner"], [] if shut_out else concerned)
        if item["state"] != "open":
            raise Refusal("item_closed", "the item is closed")
        ask = self.s.asks.get(item.get("_ask") or "")
        answered = ask is not None and bool(ask["_acceptances"])
        if self.decisions_need_answers and item["kind"] == "decision" and b["state"] == "done":
            if not answered:
                raise Refusal("validation_failed", "nobody answered this decision: drop it")
        steward = "steward" in cred.roles and "steward_cannot_close" not in self.mutations
        if "one_decider_closes" in self.mutations:
            unmet = [e.condition["ask_id"] for e in edges if self._edge_state(e) != "met"]
            concerned = [a for a in concerned if a["ask_id"] in unmet] or concerned
        if protected and not steward and not self._decides(cred, concerned):
            raise Refusal(
                "protected", "only the ask's decider, a steward or an authority closes this item"
            )
        item["state"] = b["state"]
        self._touch(item)
        self._event("item.closed", item["item_id"], cred.principal)
        return {"item": self._render_item(item)}

    def _reaches(self, start: str, goal: str) -> bool:
        seen, todo = set(), [start]
        while todo:
            cur = todo.pop()
            if cur == goal:
                return True
            if cur in seen:
                continue
            seen.add(cur)
            todo.extend(dst for (src, dst) in self.s.edges if src == cur)
        return False

    async def c_edge_add(self, cred: Credential, b: dict) -> dict:
        self._need(cred, "owner", "steward", "agent", "answer_authority")
        src, dst = self._item(b["from"]), self._item(b["to"])
        if src["state"] != "open":
            raise Refusal("item_closed", "the dependent item is closed")
        condition = b.get("condition")
        ask_id = dst.get("_ask")
        answered = [self.s.asks[ask_id]] if ask_id is not None else []
        answered = [a for a in answered if a["state"] == "answered" and condition is not None]
        self._own_items_only(cred, src["owner"], answered)
        lax = ask_id is not None and (
            ("plain_edge_after_answer" in self.mutations and self.s.asks[ask_id]["state"] != "open")
            or ("plain_edge_onto_asked_work" in self.mutations and dst["kind"] == "waiting")
            or ("plain_edge_onto_closed_asked_work" in self.mutations and dst["state"] != "open")
        )
        if ask_id is not None and condition is None and not lax:
            raise Refusal("conditional_edge_required", "the prerequisite carries an ask")
        left_out = {
            "decision": "plain_edge_onto_a_decision",
            "approval": "plain_edge_onto_an_approval",
        }
        if ask_id is None and condition is None and dst["kind"] in left_out:
            lax = left_out[dst["kind"]] in self.mutations or (
                "plain_edge_onto_a_closed_decision" in self.mutations and dst["state"] != "open"
            )
            if not lax:
                raise Refusal(
                    "conditional_edge_required",
                    f"the prerequisite is a {dst['kind']} without an ask: it needs one first",
                )
        if condition is not None:
            if condition["ask_id"] != ask_id:
                raise Refusal("validation_failed", "condition.ask_id is not the prerequisite's ask")
            ids = {o["id"] for o in self.s.asks[ask_id]["terms"]["options"]}
            if not set(condition["options"]) <= ids:
                raise Refusal(
                    "validation_failed", "condition.options names options the ask does not have"
                )
        if b["from"] == b["to"] or self._reaches(b["to"], b["from"]):
            raise Refusal("dependency_cycle", "the edge would close a cycle")
        key = (b["from"], b["to"])
        if key in self.s.edges:
            if self.s.edges[key].condition != condition:
                raise Refusal("validation_failed", "the edge exists with another condition")
            return {"edge": self._render_edge(self.s.edges[key])}
        if (
            answered
            and not self._decides(cred, answered)
            and "late_edge_release" not in self.mutations
        ):
            raise Refusal(
                "protected", "only the decider or an authority adds work to an answered ask"
            )
        edge = Edge(b["from"], b["to"], condition)
        if condition is not None:
            # Added after an accepted answer: it follows that acceptance (met if it permits).
            current = self._current_acceptance(self.s.asks[ask_id])
            if "earlier_yes_releases" in self.mutations and self.s.asks[ask_id]["_acceptances"]:
                current = self.s.asks[ask_id]["_acceptances"][-1]
            if current is not None and set(condition["options"]) & set(
                current["answer"]["options"]
            ):
                edge.released = True
        self.s.edges[key] = edge
        self._touch(src)
        self._event("edge.added", b["from"], cred.principal)
        if condition is not None:
            self._consequences_changed(ask_id, cred.principal, edge=True)
        return {"edge": self._render_edge(edge)}

    async def c_edge_remove(self, cred: Credential, b: dict) -> dict:
        self._need(cred, "owner", "steward", "agent", "answer_authority")
        key = (b["from"], b["to"])
        edge = self.s.edges.get(key)
        if edge is None:
            raise Refusal("not_found", "no such edge")
        held = [] if edge.condition is None else [self.s.asks[edge.condition["ask_id"]]]
        self._own_items_only(cred, self._item(edge.src)["owner"], held)
        if held:
            exempt = "withdraw_unprotects" in self.mutations and held[0]["state"] == "withdrawn"
            if not exempt and not self._decides(cred, held):
                raise Refusal(
                    "protected",
                    "only the ask's decider or an answer authority removes a conditional edge",
                )
        rendered = self._render_edge(edge)
        del self.s.edges[key]
        self._touch(self.s.items[edge.src])
        self._event("edge.removed", edge.src, cred.principal)
        if edge.condition is not None:
            self._consequences_changed(edge.condition["ask_id"], cred.principal, edge=True)
        return {"removed": rendered}

    def _check_terms(self, terms: dict) -> None:
        options = terms["options"]
        if "default" in terms:
            _due(terms["default"], _now())
        if not options and terms["text"] != "required":
            raise Refusal("validation_failed", "an ask with no options must require text")
        if len({o["id"] for o in options}) != len(options) or len(
            {o["label"] for o in options}
        ) != len(options):
            raise Refusal("validation_failed", "option ids and labels are unique")
        if sum(1 for o in options if o.get("recommended")) > 1:
            raise Refusal("validation_failed", "at most one option is recommended")
        default = terms.get("default")
        if default is not None and terms["text"] == "required":
            raise Refusal("validation_failed", "a default cannot apply where text is required")
        if default is not None and default["option"] not in {o["id"] for o in options}:
            raise Refusal("validation_failed", "default.option is not an option")

    def _set_terms(self, ask: dict, terms: dict, evidence: list[dict], revised: datetime) -> None:
        ask["terms"] = terms
        ask["recipient"] = terms.get("recipient", ask["asking_agent"])
        ask["evidence"] = evidence
        ask["revised_at"] = _ts(revised)
        ask["default_permitted"] = False
        ask.pop("default_due_at", None)
        default = terms.get("default")
        if default is not None:
            ask["default_due_at"] = _ts(_due(default, revised))
        self._bind(ask)

    def _dependents(self, ask_id: str) -> list[dict]:
        found = [
            {
                "item_id": e.src,
                "title": self.s.items[e.src]["title"],
                "options": e.condition["options"],
            }
            for e in self.s.edges.values()
            if e.condition is not None and e.condition["ask_id"] == ask_id
        ]
        return sorted(found, key=lambda d: d["item_id"])

    def _bind(self, ask: dict) -> None:
        """Freeze what this revision shows (title, consequences) and digest it."""
        ask["item_title"] = self.s.items[ask["item_id"]]["title"]
        ask["dependents"] = self._dependents(ask["ask_id"])
        ask["digest"] = terms_digest(ask)

    def _consequences_changed(self, ask_id: str | None, by: str, *, edge: bool = False) -> None:
        """An open ask whose title or consequences changed gets a new revision (a stale tap)."""
        if ask_id is None or "unbound_consequences" in self.mutations:
            return
        ask = self.s.asks[ask_id]
        if ask["state"] != "open":
            return
        now = _now()
        ask["revision"] += 1
        if "rebase_on_edges_only" in self.mutations and not edge:
            self._bind(ask)
            return
        ask["revised_at"] = _ts(now)
        ask["default_permitted"] = False
        default = ask["terms"].get("default")
        if default is not None and "after" in default:
            ask["default_due_at"] = _ts(now + _duration(default["after"]))
        self._bind(ask)
        self._event("ask.revised", ask["item_id"], by, ask_id=ask_id, ask_revision=ask["revision"])

    async def c_ask_open(self, cred: Credential, b: dict) -> dict:
        self._need(cred, "owner", "steward", "agent")
        item = self._item(b["item_id"])
        self._own_items_only(cred, item["owner"])
        if item["state"] != "open":
            raise Refusal("item_closed", "the item is closed")
        if item["kind"] in ("task", "commitment"):
            lax = f"ask_on_a_{item['kind']}" in self.mutations or (
                "ask_on_work_by_its_owner" in self.mutations and cred.principal == item["owner"]
            )
            if not lax:
                raise Refusal(
                    "validation_failed",
                    f"a {item['kind']} carries no ask: put it on an item of its own and let this "
                    "one wait for the options that free it",
                )
        if item.get("_ask"):
            raise Refusal("ask_exists", "the item already carries an ask")
        plain = [
            e
            for (_, dst), e in self.s.edges.items()
            if dst == item["item_id"]
            and e.condition is None
            and self.s.items[e.src]["state"] == "open"
        ]
        if plain:
            raise Refusal("conditional_edge_required", "the item has plain dependents")
        decider = b.get("decider", self.default_decider)
        if decider is None:
            raise Refusal("validation_failed", "no default decider is configured: name one")
        if "any_decider" not in self.mutations and (
            decider not in self.persons or self._is_agent(decider)
        ):
            raise Refusal("validation_failed", "the decider is no person of this tenant")
        self._check_terms(b["terms"])
        evidence = self._keep_evidence(b.get("evidence", []))
        now = _now()
        ask_id = "A-" + uuid.uuid4().hex[:12]
        ask = {
            "ask_id": ask_id,
            "item_id": item["item_id"],
            "dependents": [],
            "decider": decider,
            "tenant": self.tenant,
            "revision": 1,
            "state": "open",
            "asking_agent": cred.principal,
            "opened_at": _ts(now),
            "_acceptances": [],
        }
        self._set_terms(ask, b["terms"], evidence, now)
        self.s.asks[ask_id] = ask
        item["_ask"] = ask_id
        self._touch(item)
        self._event("ask.opened", item["item_id"], cred.principal, ask_id=ask_id, ask_revision=1)
        return {"ask": self._render_ask(ask)}

    def _check_options_kept(self, ask: dict, terms: dict) -> None:
        """Options a not-yet-met conditional edge names keep their meaning across revisions."""
        if "options_mutable" in self.mutations:
            return
        old = {o["id"]: o for o in ask["terms"]["options"]}
        new = {o["id"]: o for o in terms["options"]}
        keys = ("label", "description", "next_step")
        for e in self.s.edges.values():
            if e.condition is None or e.condition["ask_id"] != ask["ask_id"] or e.released:
                continue
            for option_id in e.condition["options"]:
                before, after = old.get(option_id, {}), new.get(option_id)
                if after is None or any(before.get(k) != after.get(k) for k in keys):
                    raise Refusal("option_in_use", f"option {option_id} is named by a dependency")

    def _may_steer(self, cred: Credential, ask: dict) -> bool:
        return cred.principal == ask["asking_agent"] or self._decides(cred, [ask])

    async def c_ask_revise(self, cred: Credential, b: dict) -> dict:
        self._need(cred, "owner", "steward", "agent", "answer_authority")
        ask = self._ask(b["ask_id"])
        if not self._may_steer(cred, ask):
            raise Refusal("forbidden", "not the asking agent, the decider or an authority")
        if ask["state"] == "withdrawn":
            raise Refusal("ask_closed", "the ask is withdrawn", current=self._render_ask(ask))
        reopen_ok = "agent_reopens" in self.mutations
        if ask["state"] == "answered" and not reopen_ok and not self._decides(cred, [ask]):
            raise Refusal("forbidden", "only the decider or an authority reopens an answer")
        if b["if_revision"] != ask["revision"]:
            raise Refusal("ask_stale", "another revision is current", current=self._render_ask(ask))
        if self.s.items[ask["item_id"]]["state"] != "open":
            raise Refusal("item_closed", "the item is closed")
        if self.s.items[ask["item_id"]]["kind"] in ("task", "commitment"):
            raise Refusal("validation_failed", "work carries no ask: put it on a new item")
        self._check_terms(b["terms"])
        self._check_options_kept(ask, b["terms"])
        evidence = self._keep_evidence(b.get("evidence", []))
        ask["revision"] += 1
        ask["state"] = "open"
        self._set_terms(ask, b["terms"], evidence, _now())
        superseded = []
        for r in self.s.receipts.values():
            if r["ask_id"] == ask["ask_id"] and r["state"] in OPEN_RECEIPT_STATES:
                r["state"] = "superseded"
                r.pop("claim", None)
                r["updated_at"] = _ts(_now())
                superseded.append(r["receipt_id"])
        self._event(
            "ask.revised",
            ask["item_id"],
            cred.principal,
            ask_id=ask["ask_id"],
            ask_revision=ask["revision"],
        )
        return {"ask": self._render_ask(ask), "superseded_receipts": superseded}

    async def c_ask_withdraw(self, cred: Credential, b: dict) -> dict:
        self._need(cred, "owner", "steward", "agent", "answer_authority")
        ask = self._ask(b["ask_id"])
        if not self._may_steer(cred, ask):
            raise Refusal("forbidden", "not the asking agent, the decider or an authority")
        if ask["state"] == "withdrawn":
            raise Refusal("ask_closed", "already withdrawn", current=self._render_ask(ask))
        if ask["state"] == "answered":
            raise Refusal(
                "ask_answered",
                "answered asks are revised, not withdrawn",
                acceptance=self._current_acceptance(ask),
                current=self._render_ask(ask),
            )
        ask["state"] = "withdrawn"
        self._event(
            "ask.withdrawn",
            ask["item_id"],
            cred.principal,
            ask_id=ask["ask_id"],
            ask_revision=ask["revision"],
        )
        return {"ask": self._render_ask(ask)}

    async def c_ask_get(self, _cred: Credential, b: dict) -> dict:
        return {"ask": self._render_ask(self._ask(b["ask_id"]))}

    def _fit(self, ask: dict, answer: dict) -> None:
        terms = ask["terms"]
        ids = {o["id"] for o in terms["options"]}
        chosen = answer["options"]
        if not set(chosen) <= ids:
            raise Refusal("answer_invalid", "unknown option")
        if terms["options"]:
            if terms["select"] == "one" and len(chosen) != 1:
                raise Refusal("answer_invalid", "select one takes exactly one option")
            if terms["select"] == "many" and not chosen:
                raise Refusal("answer_invalid", "select many takes at least one option")
        elif chosen:
            raise Refusal("answer_invalid", "this ask has no options")
        if terms["text"] == "none" and "text" in answer:
            raise Refusal("answer_invalid", "no free text is declared")
        if terms["text"] == "required" and "text" not in answer:
            raise Refusal("answer_invalid", "free text is required")

    async def c_answer(self, cred: Credential, b: dict) -> dict:
        st = b["statement"]
        if "agent_answers" not in self.mutations:
            if "answer_authority" not in cred.roles or st["authority"] != cred.principal:
                raise Refusal(
                    "not_answer_authority", "only the calling answer authority may answer"
                )
        key = self.authorities.get(st["authority"])
        if b["request_id"] != st["request_id"] or (
            key is not None and not verify_statement(st, b["signature"], key)
        ):
            raise Refusal("statement_invalid", "the statement does not verify")
        if key is None and "agent_answers" not in self.mutations:
            raise Refusal("statement_invalid", "no key for this authority")
        if st["answer"]["options"] != sorted(st["answer"]["options"]):
            raise Refusal("statement_invalid", "a signed answer lists its options sorted")
        ask = self._ask(st["ask_id"])
        if (st["tenant"], st["decider"], st["item_id"]) != (
            ask["tenant"],
            ask["decider"],
            ask["item_id"],
        ):
            raise Refusal("statement_invalid", "the statement is for another ask")
        replay = self._replay(cred, "answer", b)
        if replay is not None:
            return replay
        if ask["state"] == "withdrawn":
            raise Refusal("ask_closed", "the ask is withdrawn", current=self._render_ask(ask))
        if "no_stale_check" not in self.mutations and (st["ask_revision"], st["digest"]) != (
            ask["revision"],
            ask["digest"],
        ):
            raise Refusal("ask_stale", "the ask changed", current=self._render_ask(ask))
        current = [a for a in ask["_acceptances"] if a["ask_revision"] == ask["revision"]]
        if current:
            raise Refusal(
                "ask_answered",
                "the first answer stands",
                acceptance=current[0],
                **(
                    {}
                    if "bare_ask_answered" in self.mutations
                    else {"current": self._render_ask(ask)}
                ),
            )
        if self.s.items[ask["item_id"]]["kind"] in ("task", "commitment"):
            raise Refusal("answer_invalid", "work takes no answer: put the ask on a new item")
        if not self._ready(self.s.items[ask["item_id"]]):
            raise Refusal("ask_not_ready", "the item is not Ready")
        self._fit(ask, st["answer"])
        if st["basis"] == "default" and "default_unchecked" not in self.mutations:
            default = ask["terms"].get("default")
            if default is None or not ask["default_permitted"]:
                raise Refusal("default_not_permitted", "the default is not permitted")
            due = datetime.fromisoformat(ask["default_due_at"].replace("Z", "+00:00"))
            if _now() < due:
                raise Refusal("default_not_due", "the default is not due")
            if st["answer"] != {"options": [default["option"]]}:
                raise Refusal("default_mismatch", "not the default option")
        if "race_window" in self.mutations:
            await asyncio.sleep(0.05)
        now = _ts(_now())
        receipt_id = "R-" + uuid.uuid4().hex[:12]
        acceptance = {
            "acceptance_id": "C-" + uuid.uuid4().hex[:12],
            "ask_id": ask["ask_id"],
            "ask_revision": st["ask_revision"],
            "digest": st["digest"],
            "answer": st["answer"],
            "basis": st["basis"],
            "authority": st["authority"],
            "request_id": b["request_id"],
            "accepted_at": now,
            "receipt_id": receipt_id,
        }
        receipt = {
            "receipt_id": receipt_id,
            "cause": "answer",
            "item_id": ask["item_id"],
            "ask_id": ask["ask_id"],
            "ask_revision": st["ask_revision"],
            "acceptance_id": acceptance["acceptance_id"],
            "recipient": ask["recipient"],
            "state": "pending",
            "updated_at": now,
        }
        if "causeless_receipts" in self.mutations:
            del receipt["cause"]
        ask["_acceptances"].append(acceptance)
        ask["state"] = "answered"
        lost = st["basis"] == "default" and "lost_default_receipt" in self.mutations
        if len(ask["_acceptances"]) > 1 and "changed_answer_undelivered" in self.mutations:
            lost = True
        if not lost:
            self.s.receipts[receipt_id] = receipt
        for e in self.s.edges.values():
            if (
                e.condition
                and e.condition["ask_id"] == ask["ask_id"]
                and set(e.condition["options"]) & set(st["answer"]["options"])
            ):
                e.released = True
        self._event(
            "ask.answered",
            ask["item_id"],
            cred.principal,
            ask_id=ask["ask_id"],
            ask_revision=st["ask_revision"],
            receipt_id=receipt_id,
        )
        result = {"acceptance": dict(acceptance), "receipt": dict(receipt), "replayed": False}
        return self._store(cred, "answer", b, result)

    async def c_default_permit(self, cred: Credential, b: dict) -> dict:
        self._need(cred, "answer_authority", code="not_answer_authority")
        ask = self._ask(b["ask_id"])
        if ask["state"] != "open":
            raise Refusal("ask_closed", "the ask is not open", current=self._render_ask(ask))
        if "default" not in ask["terms"]:
            raise Refusal("default_not_permitted", "the ask has no default")
        if "permit_any_revision" not in self.mutations and (b["ask_revision"], b["digest"]) != (
            ask["revision"],
            ask["digest"],
        ):
            raise Refusal(
                "ask_stale", "the decider permitted other terms", current=self._render_ask(ask)
            )
        ask["default_permitted"] = b["permitted"]
        self._event(
            "ask.default_permitted",
            ask["item_id"],
            cred.principal,
            ask_id=ask["ask_id"],
            ask_revision=ask["revision"],
        )
        return {"ask": self._render_ask(ask)}

    def _receipt_changed(self, r: dict, by: str) -> None:
        r["updated_at"] = _ts(_now())
        self._event(
            "delivery.changed", r["item_id"], by, ask_id=r["ask_id"], receipt_id=r["receipt_id"]
        )

    async def c_delivery_record(self, cred: Credential, b: dict) -> dict:
        self._need(cred, "dispatcher")
        r = self._receipt(b["receipt_id"])
        if r["state"] == "superseded":
            raise Refusal("receipt_superseded", "superseded")
        allowed = {
            "sent": {"pending", "unknown", "sent"},
            "unknown": {"pending", "sent", "unknown"},
            "released": {"claimed", "unknown"},
        }
        if r["state"] not in allowed[b["event"]]:
            raise Refusal("receipt_state", f"{b['event']} is not possible from {r['state']}")
        if b["event"] == "released" and r["state"] == "claimed":
            if b.get("claim_session") != r["claim"]["session"]:
                raise Refusal("receipt_state", "claim_session is not the current claim")
        r["state"] = "sent" if b["event"] == "released" else b["event"]
        r.pop("claim", None)
        if "message_ref" in b:
            r["message_ref"] = b["message_ref"]
        self._receipt_changed(r, cred.principal)
        return {"receipt": dict(r)}

    def _recipient_receipt(self, cred: Credential, receipt_id: str) -> dict:
        r = self._receipt(receipt_id)
        if r["recipient"] != cred.principal:
            raise Refusal("forbidden", "only the recipient claims or acknowledges")
        if r["state"] == "superseded":
            raise Refusal("receipt_superseded", "superseded")
        if r["state"] in SETTLED:
            raise Refusal("receipt_state", "already settled")
        return r

    async def c_delivery_claim(self, cred: Credential, b: dict) -> dict:
        self._need(cred, "agent", "owner", "steward")
        r = self._recipient_receipt(cred, b["receipt_id"])
        if r["state"] == "claimed" and r["claim"]["session"] != b["session"]:
            raise Refusal("receipt_claimed", "another session holds the claim")
        if r["state"] != "claimed":
            if "race_window" in self.mutations:
                await asyncio.sleep(0.05)
            r["state"] = "claimed"
            r["claim"] = {
                "principal": cred.principal,
                "session": b["session"],
                "claimed_at": _ts(_now()),
            }
            self._receipt_changed(r, cred.principal)
        acceptance = next(
            a
            for a in self.s.asks[r["ask_id"]]["_acceptances"]
            if a["acceptance_id"] == r["acceptance_id"]
        )
        return {"receipt": dict(r), "acceptance": dict(acceptance)}

    async def c_delivery_ack(self, cred: Credential, b: dict) -> dict:
        self._need(cred, "agent", "owner", "steward")
        r = self._recipient_receipt(cred, b["receipt_id"])
        if r["state"] != "claimed":
            raise Refusal("receipt_state", "claim before acknowledging")
        if r["claim"]["session"] != b["session"]:
            raise Refusal("receipt_claimed", "another session holds the claim")
        r["state"] = b["outcome"]
        if "note" in b:
            r["note"] = b["note"]
        self._receipt_changed(r, cred.principal)
        return {"receipt": dict(r)}

    def _position(self, b: dict) -> int:
        """The position a cursor names (the start without one)."""
        if "after" not in b:
            return 0
        gen, _, pos = b["after"].partition(":")
        if not pos.isdigit():
            raise Refusal("validation_failed", "not a cursor")
        if gen != self.generation:
            raise Refusal("cursor_expired", "another generation")
        return int(pos)

    def _page(self, rows: list[dict], b: dict) -> tuple[list[dict], str | None]:
        limit = b.get("limit", self.max_page)
        if limit > self.max_page:
            raise Refusal("validation_failed", "limit is above max_page")
        start = self._position(b)
        page = rows[start : start + limit]
        more = start + limit < len(rows)
        return page, f"{self.generation}:{start + limit}" if more else None

    async def c_delivery_list(self, cred: Credential, b: dict) -> dict:
        rows = [r for r in self.s.receipts.values() if self._seen(r["item_id"])]
        if not set(cred.roles) & {"dispatcher", "answer_authority", "steward"}:
            person = "owner" in cred.roles
            rows = [
                r
                for r in rows
                if r["recipient"] == cred.principal
                or (person and self.s.items[r["item_id"]]["owner"] == cred.principal)
                or (person and self.s.asks[r["ask_id"]]["decider"] == cred.principal)
            ]
        if "states" in b:
            rows = [r for r in rows if r["state"] in b["states"]]
        for k in ("ask_id", "recipient"):
            if k in b:
                rows = [r for r in rows if r[k] == b[k]]
        page, nxt = self._page([dict(r) for r in rows], b)
        out: dict[str, Any] = {"receipts": page}
        if nxt:
            out["next"] = nxt
        return out

    def _current_receipt(self, ask: dict) -> dict | None:
        current = [a for a in ask["_acceptances"] if a["ask_revision"] == ask["revision"]]
        return self.s.receipts[current[0]["receipt_id"]] if current else None

    async def c_view(self, cred: Credential, b: dict) -> dict:
        if cred.principal != b["principal"] and set(cred.roles) == {"owner"}:
            raise Refusal("forbidden", "an owner who is no steward reads only their own views")
        rows = []
        name = b["name"]
        for item in self.s.items.values():
            if item["state"] != "open" or not self._seen(item["item_id"]):
                continue
            ask = self.s.asks.get(item.get("_ask") or "")
            asked = ask is not None and ask["state"] == "open"
            whose = item["owner"]
            if name in {"awaiting_decider", "needs_followup"}:
                if "awaiting_by_owner" not in self.mutations:
                    whose = ask["decider"] if ask is not None else None
            if whose != b["principal"]:
                continue
            # An approval is a question, never work, whatever became of its ask.
            question = item["kind"] == "approval" and "approvals_are_work" not in self.mutations
            waits = asked or question or item["kind"] == "waiting" or not self._ready(item)
            if name == "ready":
                keep = not waits
                if "ready_lists_asks" in self.mutations:
                    keep = asked and self._ready(item)
            elif name == "waiting":
                lost = question and not asked and "approvals_lost" in self.mutations
                keep = waits and not lost
            elif name == "awaiting_decider":
                keep = asked
            else:
                receipt = (
                    self._current_receipt(ask)
                    if ask is not None and ask["state"] == "answered"
                    else None
                )
                keep = receipt is not None and receipt["state"] in {"failed", "declined", "unknown"}
            if keep:
                needed = (ask or {}).get("terms", {}).get("needed_by")
                rows.append(
                    ((needed is None, needed or "", item["created_at"], item["item_id"]), item)
                )
        rows.sort(key=lambda r: r[0])
        shown = [self._render_item(i) for _, i in rows]
        if "approval_takes_one_tap_in_views" in self.mutations:
            shown = [{**i, "needs_confirmation": False} for i in shown]
        page, nxt = self._page(shown, b)
        out: dict[str, Any] = {"name": name, "principal": b["principal"], "items": page}
        if nxt:
            out["next"] = nxt
        return out

    async def c_feed(self, _cred: Credential, b: dict) -> dict:
        # The cursor counts every event, seen or not: a scope that gains or loses an item between
        # two pages neither skips nor repeats another item's events.
        limit = b.get("limit", self.max_page)
        if limit > self.max_page:
            raise Refusal("validation_failed", "limit is above max_page")
        start = self._position(b)
        page: list[dict] = []
        end = start
        for event in self.s.events[start:]:
            if len(page) == limit:
                break
            end += 1
            if "item_id" not in event or self._seen(event["item_id"]):
                page.append(event)
        return {
            "events": page,
            "next": f"{self.generation}:{end}",
            "generation": self.generation,
        }

    async def c_evidence_get(self, _cred: Credential, b: dict) -> dict:
        kept = self.s.evidence.get(b["evidence_id"])
        cited = any(
            b["evidence_id"] in [e["evidence_id"] for e in holder["evidence"]]
            for holder in (*self.s.items.values(), *self.s.asks.values())
            if self._seen(holder["item_id"])
        )
        if kept is None or not (cited or _SCOPE.get() is None):
            raise Refusal("not_found", "no such evidence")
        ref, data = kept
        out: dict[str, Any] = {"evidence": dict(ref)}
        if data is not None:
            out["content_base64"] = base64.b64encode(data).decode()
        return out
