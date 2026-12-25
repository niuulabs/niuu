"""Registry-backed Forge runtime facade for the shared Niuu shell."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from urllib.parse import parse_qs, quote, urlencode, urlsplit, urlunsplit
from uuid import UUID, uuid4

import httpx
from fastapi import (
    APIRouter,
    Body,
    Depends,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketException,
    status,
)
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp

from niuu.adapters.inbound.attachment_proxy import (
    EmbeddedAttachmentResponse,
    forwarded_request_headers,
    stream_remote_attachment,
)
from niuu.adapters.inbound.auth import extract_principal, presented_session_claims
from niuu.adapters.inbound.auth_context import presents_scoped_credential
from niuu.adapters.inbound.forge_bookmark_feed import (
    FleetCursor,
    FleetCursorError,
    NodeBookmarks,
    NodePageError,
    decode_fleet_cursor,
    encode_fleet_cursor,
    merge_bookmarks,
    parse_node_page,
)
from niuu.adapters.inbound.forge_notification_feed import (
    FEEDLESS_INSTANCES_HEADER,
    CursorError,
    InstancePage,
    decode_cursor,
    encode_cursor,
    merge_after,
    merge_newest,
)
from niuu.adapters.inbound.forge_session_stream import merge_events, remote_events
from niuu.adapters.inbound.logged_send import send_logged
from niuu.adapters.inbound.remote_urls import (
    build_remote_url,
)
from niuu.adapters.inbound.remote_urls import (
    forward_identity_headers as _forward_headers,
)
from niuu.adapters.inbound.remote_urls import (
    forward_local_identity_headers as _forward_local_headers,
)
from niuu.adapters.inbound.remote_urls import (
    forward_websocket_identity_headers as _forward_websocket_headers,
)
from niuu.adapters.inbound.rest_project_teams import add_project_team_routes
from niuu.adapters.inbound.session_file_stream import (
    IDENTITY_ENCODING,
    EmbeddedPassthroughResponse,
    body_headers,
    open_stream,
    read_and_close,
    relay_stream,
)
from niuu.adapters.inbound.source_health import (
    SOURCE_FAILURES_HEADER,
    SourceFailure,
    describe_remote_failure,
    instance_source_failures,
    set_source_health_header,
    source_failure,
    source_failures_header_value,
)
from niuu.adapters.inbound.ws_forge_replay import forward_replay
from niuu.adapters.outbound.guild_transport import (
    GuildTransportError,
    build_guild_httpx_client,
)
from niuu.domain.bookmark_cursor import (
    BIGINT_MAX,
    BOOKMARK_READER_HEADER,
    BOOKMARK_READER_MISMATCH,
    BookmarkCursor,
    BookmarkCursorError,
    BookmarkReaderError,
    decode_reader,
    encode_reader,
)
from niuu.domain.guild_membership import GuildInstance, GuildMembership
from niuu.domain.message_log import MessageEntry, SenderProof, keeps_text
from niuu.domain.message_sender import (
    SENDER_NODE_HEADER,
    parse_claimed_sender,
    sender_for_request_id,
    session_sender,
)
from niuu.domain.models import InstanceKind, Principal, RegisteredInstance
from niuu.domain.notifications import (
    notification_attachment_url,
    notification_image_url,
    notification_standby_link,
    notification_visible_to,
)
from niuu.domain.open_url import OPEN_URL_REQUEST_ID_PATTERN
from niuu.domain.presented_files import (
    PRESENTED_FILE_CACHE_POLICIES,
    PRESENTED_FILE_DEFAULT_MAX_BYTES,
    PRESENTED_FILE_ID_PATTERN,
    PRESENTED_FILE_LIVE_CACHE,
    PRESENTED_FILE_NAME_HEADER,
    presented_file_safety_headers,
)
from niuu.domain.services.forge_session_policy import policy_refusal
from niuu.domain.services.instances import InstanceService
from niuu.domain.services.message_log import LoggedMessage, MessageLog
from niuu.domain.services.token_scope import (
    FORGE_PUSH_CALL_SCOPE,
    FORGE_SESSION_READ_SCOPE,
    FORGE_SESSION_TOKEN_USE,
    NOTIFICATION_DELIVERY_SCOPE,
    is_notification_delivery_token,
    require_scope,
)
from niuu.domain.session_icon import ICON_MAX_INPUT_BYTES, ICON_MEDIA_TYPE
from niuu.domain.session_owners import SessionOwners
from niuu.domain.tags import matches_tags, residual_selector, satisfiable, validate_match
from niuu.forge_mcp.credentials import token_scopes
from niuu.ports.instances import InvalidInstanceIdError
from niuu.ports.project_teams import ProjectTeamRecords

logger = logging.getLogger(__name__)

UNAVAILABLE_INSTANCES_HEADER = "X-Forge-Unavailable-Instances"
#: The push-token kind every node pushes to; other kinds serve only the push gateway.
ALERT_TOKEN_KIND = "alert"
#: The registry ``config`` key that marks the one Forge running the Guild push gateway.
PUSH_GATEWAY_CONFIG_KEY = "push_gateway"
#: Marks a facade's owner probe of another node, and its owner-hint question to the
#: Guild: the facade answering it reports only its own nodes and never asks back,
#: so two facades cannot ask each other in a loop (LEX-1738).
OWNER_PROBE_HEADER = "X-Niuu-Owner-Probe"
#: The Forge-hosted MCP endpoint, under the Forge API prefix on every node.
MCP_PATH = "/mcp"
NOTIFICATION_EVENT = "session_notification"
# Gateway-only selectors: never forwarded to a Forge node, whose ids differ.
_FLEET_SELECTORS = frozenset({"instance_id", "all_instances", "scope"})
#: The actions Forge offers on one secret request (``rest_secret_requests``).
SECRET_REQUEST_OPERATIONS = frozenset({"fulfill", "decline", "claim", "cancel"})

_DELIVERY_POST_PATHS = frozenset(
    {
        "refs/resolve",
        "forge/reviews",
        "forge/branches",
        "workspaces/allocate",
        "workspaces/verify",
        "workspaces/integration/inspect",
        "workspaces/integration/inspect-chain",
        "evidence/policy",
        "evidence/validate",
        "workspaces/integrate",
        "forge/inspect",
        "forge/merge",
        "forge/reconcile",
    }
)


class SessionProjectAssignment(BaseModel):
    """Attach, move, re-parent or detach a session (see the host contract).

    ``parent`` may name its host by Guild instance id or slug; the facade translates it
    to that host's project instance id before forwarding.
    """

    model_config = ConfigDict(extra="forbid")
    project_id: UUID | None = None
    project_instance_id: str | None = Field(default=None, min_length=1, max_length=100)
    expected_revision: int = Field(ge=0)
    role: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_-]{0,39}$")
    parent: dict[str, Any] | None = None


#: Public project fields a metadata replica carries; never a checkout, scope or credential.
_PROJECT_REPLICA_FIELDS = ("id", "slug", "name", "description", "brief", "repo_url")
#: Fields refreshed on a replica from its home copy before a launch or assignment.
_PROJECT_SYNC_FIELDS = ("name", "description", "brief", "repo_url", "status")


LOCAL_NODE_ONLY_DETAIL = (
    "Forge session tokens are local credentials: peer supervision is limited to the "
    "session's own Forge node, so this request cannot go to instance {instance_id}. "
    "Use a PAT or your own identity to act on other nodes."
)
RELAY_LOGIN_REQUIRED_DETAIL = (
    "The node that owns session {session_id} requires a login, and a session credential "
    "is valid only on its own node. Messages between sessions on different nodes of such "
    "a Guild need a node credential, which is not configured (LEX-1710 follow-up)."
)
#: Seconds to ask the Guild which node owns a session, for a member's clear refusal.
OWNER_HINT_TIMEOUT_SECONDS = 5.0
#: Seconds a relayed session message may take end to end (delivery waits for the ACK).
RELAY_TIMEOUT_SECONDS = 60.0
#: Seconds a Forge may take to report its host tag sets while a tag selector picks an
#: instance. Bound by the read being one small query on the Forge; a Forge slower than
#: this is reported as unreadable by name, never skipped quietly.
HOST_TAG_SETS_TIMEOUT_SECONDS = 10.0
#: The Forge route that reports its hosts' distinct tag sets (404 on a Forge without hosts).
HOST_TAG_SETS_PATH = "/compute/hosts/tag-sets"
#: The key the residual host selector travels in, inside a session's ``workload_config``.
HOST_SELECTOR_KEY = "host_selector"
#: WebSocket close code mirroring HTTP 403, and the close-frame reason bound.
_WS_FORBIDDEN = 4403
_WS_REASON_CHARS = 120


#: Read-only collections under a project's team integrations.
_TEAM_INTEGRATION_LISTS = frozenset({"catalog", "routes", "usage"})


def _team_integration_operation(method: str, pieces: list[str]) -> bool:
    """Whether ``method`` on ``/projects/{id}/<pieces>`` is a team-integrations route."""
    if not pieces or pieces[0] != "integrations":
        return False
    match pieces[1:]:
        case []:
            return method in ("GET", "POST")
        case [name] if name in _TEAM_INTEGRATION_LISTS:
            return method == "GET"
        case [connection_id] if connection_id:
            return method in ("PATCH", "DELETE")
        case ["routes", event] if event:
            return method in ("PUT", "DELETE")
    return False


def _project_memory_operation(method: str, pieces: list[str]) -> bool:
    """Whether ``method`` on ``/projects/{id}/<pieces>`` is a project memory route: the
    memories it attaches (``memory``, ``memory/<name>``) and the notice that one of its
    memory proposals was decided (``memory/proposals/<id>/decided``)."""
    if not pieces or pieces[0] != "memory":
        return False
    match pieces[1:]:
        case []:
            return method in ("GET", "POST")
        case ["proposals", proposal_id, "decided"] if proposal_id:
            return method == "POST"
        case [name] if name:
            return method in ("PATCH", "DELETE")
    return False


def _is_session_principal(principal: Principal) -> bool:
    return principal.token_use == FORGE_SESSION_TOKEN_USE


def _local_only(instances: list[RegisteredInstance]) -> list[RegisteredInstance]:
    return [instance for instance in instances if _uses_embedded_transport(instance)]


def _bearer_token(request: Request) -> str:
    value = request.headers.get("authorization", "")
    return value[7:] if value.startswith("Bearer ") else ""


async def _visible_instances(
    service: InstanceService,
    principal: Principal,
) -> list[RegisteredInstance]:
    instances = await service.list_visible(
        principal,
        kind=InstanceKind.VOLUNDR,
        enabled_only=True,
    )
    # A session credential is only valid on its own (the local) node.
    return _local_only(instances) if _is_session_principal(principal) else instances


def _strip_instance_hints(payload: Any) -> Any:
    if not isinstance(payload, dict):
        return payload
    sanitized = dict(payload)
    for key in (
        "instance_id",
        "instanceId",
        "instance_name",
        "instanceName",
        "target_tags",
        "targetTags",
        "target_match",
        "targetMatch",
    ):
        sanitized.pop(key, None)
    return sanitized


FORGE_READ_MS_HEADER = "X-Forge-Read-Ms"


def _read_ms(started: float) -> str:
    return f"{(time.perf_counter() - started) * 1000.0:.1f}"


def _with_instance(
    payload: Any,
    instance: RegisteredInstance,
    *,
    rebase_chat_endpoint: bool = True,
) -> Any:
    if not isinstance(payload, dict):
        return payload
    enriched = dict(payload)
    enriched["instance_id"] = instance.id
    enriched["instance_name"] = instance.name
    enriched["instance_slug"] = instance.slug
    if rebase_chat_endpoint and not _uses_embedded_transport(instance):
        for key in ("chat_endpoint", "chatEndpoint"):
            value = enriched.get(key)
            if isinstance(value, str) and value.startswith("/"):
                enriched[key] = _instance_websocket_url(instance, value)
    return enriched


def _instance_websocket_url(instance: RegisteredInstance, path: str) -> str:
    """Resolve a target-relative session socket against its public instance origin."""
    parsed = urlsplit(instance.base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Instance {instance.id} has no public HTTP origin")
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return urlunsplit((scheme, parsed.netloc, path, "", ""))


def _query_params(request: Request) -> list[tuple[str, str]]:
    # The selector belongs to this gateway's registry. A downstream Forge has
    # its own IDs; forwarding ours makes it look up a target that does not exist.
    return [
        (key, value) for key, value in request.query_params.multi_items() if key != "instance_id"
    ]


def _normalize_timestamp(value: Any) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return 0.0
    try:
        return float(value)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _merge_sparklines(items: list[dict[str, Any]]) -> dict[str, list[float]]:
    merged: dict[str, list[float]] = {}
    for item in items:
        sparklines = item.get("sparklines")
        if not isinstance(sparklines, Mapping):
            continue
        for key, raw_points in sparklines.items():
            if not isinstance(raw_points, list):
                continue
            bucket = merged.setdefault(str(key), [0.0] * len(raw_points))
            if len(bucket) < len(raw_points):
                bucket.extend([0.0] * (len(raw_points) - len(bucket)))
            for index, raw_point in enumerate(raw_points):
                if isinstance(raw_point, (int, float)):
                    bucket[index] += float(raw_point)
    return merged


def _merge_cluster_resources(
    items: list[dict[str, Any]],
    instances: list[RegisteredInstance],
) -> dict[str, Any]:
    resource_types: dict[str, dict[str, Any]] = {}
    nodes: list[dict[str, Any]] = []
    instance_items: list[dict[str, Any]] = []
    for instance, item in zip(instances, items, strict=False):
        instance_items.append(
            {
                "id": instance.id,
                "name": instance.name,
                "slug": instance.slug,
                "is_default": instance.is_default,
                "tags": instance.tags,
            }
        )
        for raw_type in item.get("resource_types") or item.get("resourceTypes") or []:
            if isinstance(raw_type, dict):
                key = str(raw_type.get("name") or raw_type.get("resource_key") or raw_type)
                resource_types.setdefault(key, raw_type)
        for raw_node in item.get("nodes") or []:
            if not isinstance(raw_node, dict):
                continue
            node = dict(raw_node)
            node["instance_id"] = instance.id
            node["instance_name"] = instance.name
            node["instance_slug"] = instance.slug
            if node.get("name"):
                node["name"] = f"{instance.slug}/{node['name']}"
            nodes.append(node)
    resource_type_items = [_with_resource_type_aliases(item) for item in resource_types.values()]
    return {
        "instances": instance_items,
        "resource_types": resource_type_items,
        "resourceTypes": resource_type_items,
        "nodes": nodes,
    }


def _with_resource_type_aliases(item: dict[str, Any]) -> dict[str, Any]:
    enriched = dict(item)
    for snake_key, camel_key in (
        ("resource_key", "resourceKey"),
        ("display_name", "displayName"),
    ):
        if snake_key in enriched and camel_key not in enriched:
            enriched[camel_key] = enriched[snake_key]
        if camel_key in enriched and snake_key not in enriched:
            enriched[snake_key] = enriched[camel_key]
    return enriched


def _upstream_detail(response: httpx.Response) -> str:
    """The upstream's own message: the ``detail`` of a FastAPI error body,
    otherwise the body text, otherwise the reason phrase. Forwarding the raw
    JSON body used to wrap the message in a second ``{"detail": ...}`` layer,
    which the clients then showed verbatim."""
    text = response.text.strip()
    if text.startswith("{"):
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get("detail"), str):
            return payload["detail"]
    return text or response.reason_phrase


def _route_missing(response: httpx.Response) -> bool:
    """The owning host predates this route (FastAPI's bare 404/405, not a domain 404)."""
    if response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED:
        return True
    if response.status_code != status.HTTP_404_NOT_FOUND:
        return False
    try:
        payload = response.json()
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("detail") == "Not Found"


#: A node's structured answer refusals (LEX-1932): passed through whole, so the app
#: reads the first answer, the close, or that it must retry with the same request_id.
_ANSWER_CODES = frozenset(
    {"question_answered", "question_closed", "answer_not_delivered", "answer_unconfirmed"}
)


def _answer_code(response: httpx.Response) -> str | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    detail = payload.get("detail") if isinstance(payload, dict) else None
    code = detail.get("code") if isinstance(detail, dict) else None
    return code if isinstance(code, str) else None


#: A cap exists only when the operator set one on purpose; the refusal names it.
_PRESENTED_TOO_LARGE = (
    "file exceeds presented_files.max_bytes: raise it, or set it to 0 for no limit"
)


#: Seconds past the caller's wait_seconds that the facade waits for the node's answer.
_RESIZE_ANSWER_MARGIN_SECONDS = 20.0


def _resize_timeout(body: bytes) -> float:
    """How long to wait for a node's resize answer: the caller's wait, plus the margin."""
    try:
        wait = float(json.loads(body or b"{}").get("wait_seconds", 10.0))
    except (ValueError, TypeError, AttributeError):
        wait = 10.0
    return max(wait, 0.0) + _RESIZE_ANSWER_MARGIN_SECONDS


#: How long the facade waits for a node's MCP reconnect: Forge's own mcp_broker_timeout.
_MCP_RECONNECT_ANSWER_SECONDS = 600.0


#: A node's machine-readable error code header (e.g. ``resolve_path_unsupported``),
#: passed through with the error so a client can tell refusals apart.
FORGE_ERROR_CODE_HEADER = "x-forge-error-code"


def _ensure_remote_success(response: httpx.Response) -> None:
    if response.status_code < 400:
        return
    code = response.headers.get(FORGE_ERROR_CODE_HEADER)
    raise HTTPException(
        status_code=response.status_code,
        detail=_upstream_detail(response)[:1000],
        headers={FORGE_ERROR_CODE_HEADER: code} if code else None,
    )


#: A node's answers to an open-url result that carry the request's state (LEX-3033).
_OPEN_URL_RESULT_STATUSES = frozenset({200, 400, 409, 410})


def _merge_layer_ends(answers: list[dict[str, Any]]) -> dict[str, Any]:
    """One answer from what each Forge node said about a session or a workflow run.

    A node that has none of it says ``gone``; the run's sessions may sit on several nodes. It
    is ``active`` if any node has it active, else ``ended`` at the latest end any node
    reports, else ``gone``: the memory gateway deletes a layer on ``gone`` and on an end past
    its retention, so a node that does not know something must never outvote one that does.
    """
    if any(answer.get("state") == "active" for answer in answers):
        return {"state": "active", "ended_at": None}
    ended = [answer for answer in answers if answer.get("state") == "ended"]
    if not ended:
        return {"state": "gone", "ended_at": None}
    return {
        "state": "ended",
        "ended_at": max(
            (answer["ended_at"] for answer in ended),
            key=lambda value: datetime.fromisoformat(value),
        ),
    }


#: A node's refusal of a message while a native control is pending (LEX-1936): passed
#: through whole, so a sender reads which card blocks it and what the screen shows.
_NATIVE_CONTROL_CODES = frozenset({"native_control_pending"})


def _ensure_message_delivered(response: httpx.Response) -> None:
    if response.status_code >= 400 and _answer_code(response) in _NATIVE_CONTROL_CODES:
        raise HTTPException(response.status_code, response.json()["detail"])
    _ensure_remote_success(response)


def _ensure_history_success(response: httpx.Response) -> None:
    """Preserve machine-readable history recovery through the aggregate facade."""
    if response.status_code < 400:
        return
    try:
        payload = response.json()
        detail = payload.get("detail") if isinstance(payload, dict) else None
    except ValueError:
        detail = None
    if isinstance(detail, dict) and detail.get("code") in {
        "history_cursor_invalid",
        "history_busy",
        "history_page_too_large",
    }:
        headers = {"Retry-After": "1"} if detail["code"] == "history_busy" else None
        raise HTTPException(response.status_code, detail, headers=headers)
    _ensure_remote_success(response)


def _passthrough_json(
    response: httpx.Response, *, headers: Mapping[str, str] | None = None
) -> Response:
    """The owner's JSON body, relayed byte for byte (no parse, no re-encode).

    Transcript reads can be tens of MB; holding them once as bytes keeps Guild's
    memory flat where a parsed copy plus its re-encoding multiplied it.
    """
    media_type = response.headers.get("content-type", "")
    if not media_type.startswith("application/json"):
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            f"Forge node answered {media_type or 'no content type'}, not JSON",
        )
    return Response(
        content=response.content,
        status_code=response.status_code,
        media_type=media_type,
        headers=dict(headers or {}),
    )


#: Per-reader hints (LEX-3516): only the reader they name may receive them.
READER_EVENTS = frozenset({"session_read_state", "session_bookmark"})
BOOKMARK_EVENT = "session_bookmark"
#: The only fields a relayed bookmark hint carries (an older node also sent a snapshot).
BOOKMARK_HINT_FIELDS = ("session_id", "owner_id", "tenant_id", "turn_id")


def _event_visible(name: str, data: Any, principal: Principal) -> bool:
    """Owner-scope notifications and reader-scope hints; every other event passes.

    Nodes filter too; this re-check keeps an older or unscoped node from relaying a
    reader's hint (or another owner's notification) to every subscriber of its stream.
    A bookmark hint must also name the subscriber's tenant when the subscriber has one;
    a read-state hint carries no tenant and is matched on the reader alone.
    """
    if name in READER_EVENTS:
        if not isinstance(data, dict) or data.get("owner_id") != principal.user_id:
            return False
        tenant = data.get("tenant_id")
        if name == BOOKMARK_EVENT and principal.tenant_id:
            return tenant == principal.tenant_id
        return not (tenant and principal.tenant_id and tenant != principal.tenant_id)
    if name != NOTIFICATION_EVENT:
        return True
    if not isinstance(data, dict):
        return False
    return notification_visible_to(
        user_id=principal.user_id,
        roles=principal.roles,
        tenant_id=principal.tenant_id,
        owner_id=data.get("owner_id"),
        notification_tenant_id=data.get("tenant_id"),
        recipient_copy=data.get("copy_of") is not None,
    )


@dataclass(frozen=True)
class EmbeddedIdentity:
    """The caller's resolved identity, for a Forge in this same process only.

    Every ``x-auth-*`` key is set, empty when the principal has no value, so nothing the
    client sent alongside survives into a mixed identity. Header values travel as
    Latin-1 bytes (what the in-process Forge reads them as); an id Latin-1 cannot carry
    (``陳``) travels instead in the ``devUserId``/``devEmail``/``devTenantId``/``devRoles``
    parameters, with the headers cleared. Only an allow-all Forge reads either form; a
    token identity validates the bearer itself and ignores both.
    """

    headers: dict[str, bytes]
    params: list[tuple[str, str]]

    @classmethod
    def of(cls, principal: Principal) -> EmbeddedIdentity:
        fields = {
            "x-auth-user-id": principal.user_id,
            "x-auth-email": principal.email or "",
            "x-auth-tenant": principal.tenant_id or "",
            "x-auth-roles": ",".join(principal.roles),
        }
        try:
            return cls({key: value.encode("latin-1") for key, value in fields.items()}, [])
        except UnicodeEncodeError:
            return cls(
                {key: b"" for key in fields},
                [
                    ("devUserId", principal.user_id),
                    ("devEmail", principal.email or ""),
                    ("devTenantId", principal.tenant_id or ""),
                    ("devRoles", ",".join(principal.roles)),
                ],
            )


def _served_reader(response: httpx.Response) -> str | None:
    """The reader a bookmark answer names, or None when it names none it can prove."""
    value = response.headers.get(BOOKMARK_READER_HEADER)
    if value is None:
        return None
    try:
        return decode_reader(value)
    except BookmarkReaderError:
        return None


def _require_reader(
    response: httpx.Response, principal: Principal, instance: RegisteredInstance
) -> None:
    """Refuse a bookmark answer served for anyone but the caller (LEX-3516).

    Forges of this release refuse a mismatch before acting (the request asserts the
    reader); this check also covers an older Forge, which only names its reader.
    """
    served_for = _served_reader(response)
    if served_for == principal.user_id:
        return
    raise HTTPException(
        status.HTTP_502_BAD_GATEWAY,
        f"Forge instance {instance.id} did not act as the caller for bookmarks "
        f"(it named {'another reader' if served_for else 'no reader'}); its identity "
        "configuration must resolve the caller's own credential",
    )


def _refused_reader(answer: httpx.Response) -> bool:
    """A Forge (or facade) refused the asserted reader: it resolved someone else."""
    return (
        answer.status_code == status.HTTP_409_CONFLICT
        and answer.headers.get(FORGE_ERROR_CODE_HEADER) == BOOKMARK_READER_MISMATCH
    )


def _asserted_reader_matches(request: Request, principal: Principal) -> None:
    """A facade asked by another facade honours that facade's reader assertion."""
    asserted = request.headers.get(BOOKMARK_READER_HEADER)
    if asserted is None:
        return
    try:
        reader = decode_reader(asserted)
    except BookmarkReaderError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    if reader != principal.user_id:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This host resolved the caller as a different reader than the one asserted",
            headers={FORGE_ERROR_CODE_HEADER: BOOKMARK_READER_MISMATCH},
        )


def _tag_event(name: str, data: Any, instance: RegisteredInstance) -> Any:
    """Tag a live event with its node; notifications also get node-routed image URLs."""
    if name == NOTIFICATION_EVENT:
        return _tag_notification(data, instance)
    if name == BOOKMARK_EVENT and isinstance(data, dict):
        data = {key: data[key] for key in BOOKMARK_HINT_FIELDS if key in data}
    return _with_instance(data, instance)


def _fleet_request(request: Request) -> bool:
    params = request.query_params
    return (
        params.get("all_instances") == "true"
        and not params.get("instance_id")
        and params.get("scope", "guild") != "local"
    )


def _forward_params(request: Request, *, drop: frozenset[str]) -> list[tuple[str, str]]:
    return [(key, value) for key, value in request.query_params.multi_items() if key not in drop]


def _remote_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Forge returned invalid JSON") from exc


def _tag_items(payload: Any, instance: RegisteredInstance) -> Any:
    if not isinstance(payload, list):
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Unexpected Forge notification response")
    return [_with_instance(item, instance, rebase_chat_endpoint=False) for item in payload]


def _route_attachment(
    attachment: dict[str, Any], notification_id: str, instance: RegisteredInstance
) -> dict[str, Any]:
    """An attachment's URLs through this facade: its bytes and, once rendered, its
    thumbnail (LEX-3062) are served by the node that holds them."""
    routed = {
        **attachment,
        "content_url": notification_attachment_url(
            notification_id, attachment["index"], instance_id=instance.id
        ),
    }
    if attachment.get("thumb_url"):
        routed["thumb_url"] = notification_attachment_url(
            notification_id, attachment["index"], thumbnail=True, instance_id=instance.id
        )
    return routed


def _tag_notification(item: Any, instance: RegisteredInstance) -> Any:
    """Tag a notification with its node and route its image and attachment URLs there.

    A node serves ``/api/v1/forge/notifications/{id}/image``; through this facade the
    same path needs ``instance_id`` so the request reaches the node holding the image.
    """
    tagged = _with_instance(item, instance, rebase_chat_endpoint=False)
    if not isinstance(tagged, dict):
        return tagged
    image = tagged.get("image")
    notification_id = tagged.get("id")
    if isinstance(notification_id, str) and isinstance(tagged.get("attachments"), list):
        # Attachments (LEX-3057) are served by the node that holds them, like images.
        tagged["attachments"] = [
            _route_attachment(attachment, notification_id, instance)
            if isinstance(attachment, dict) and isinstance(attachment.get("index"), int)
            else attachment
            for attachment in tagged["attachments"]
        ]
    if not isinstance(image, dict) or not isinstance(notification_id, str):
        return tagged
    tagged["image"] = {
        **image,
        "url": notification_image_url(notification_id, instance_id=instance.id),
        "thumbnail_url": notification_image_url(
            notification_id, thumbnail=True, instance_id=instance.id
        ),
    }
    tagged["image"].pop("standby_url", None)
    standby_url = _routed_standby_link(image.get("standby_url"), notification_id, instance)
    if standby_url is not None:
        tagged["image"]["standby_url"] = standby_url
    return tagged


def _routed_standby_link(
    link: Any, notification_id: str, instance: RegisteredInstance
) -> str | None:
    """The node's signed StandBy image link, routed to that node (LEX-3052 r1); the
    signature is the node's and passes through untouched."""
    if not isinstance(link, str) or not link:
        return None
    query = parse_qs(urlsplit(link).query)
    expires, signature = query.get("expires", [""])[0], query.get("signature", [""])[0]
    if not expires.isdigit() or not signature:
        return None
    return notification_standby_link(
        notification_id, expires=int(expires), signature=signature, instance_id=instance.id
    )


def _tag_notifications(payload: Any, instance: RegisteredInstance) -> list[Any]:
    if not isinstance(payload, list):
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Unexpected Forge notification response")
    return [_tag_notification(item, instance) for item in payload]


def _instance_page(response: httpx.Response, instance: RegisteredInstance) -> InstancePage | None:
    """Parse one node's feed page, or ``None`` when it is malformed."""
    try:
        payload = response.json()
    except ValueError:
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        return None
    counters = [payload.get(key) for key in ("head_seq", "read_through_seq", "unread_count")]
    next_before = payload.get("next_before")
    if any(type(value) is not int for value in counters):
        return None
    if next_before is not None and type(next_before) is not int:
        return None
    return InstancePage(
        items=[
            _tag_notification(item, instance)
            for item in payload["items"]
            if isinstance(item, dict) and type(item.get("seq")) is int
        ],
        next_before=next_before,
        head_seq=counters[0],
        read_through_seq=counters[1],
        unread_count=counters[2],
        revision=payload.get("revision") if type(payload.get("revision")) is int else None,
        delivery=payload.get("delivery") if isinstance(payload.get("delivery"), dict) else None,
    )


def _optional_limit(raw: str | None) -> int | None:
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "limit must be an integer"
        ) from exc
    if value < 1:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "limit must be at least 1")
    return value


def _is_client_error(response: httpx.Response) -> bool:
    """A request error every node would repeat (bad filter or body), not an outage."""
    return response.status_code in {
        status.HTTP_400_BAD_REQUEST,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
    }


#: Bound on an upstream error message echoed into a device-route failure detail.
_DEVICE_FAILURE_DETAIL_CHARS = 200


def _raise_device_failures(
    action: str,
    instances: list[RegisteredInstance],
    responses: dict[str, httpx.Response],
    unavailable: set[str],
    *,
    accepted: Callable[[httpx.Response], bool],
) -> None:
    """Fail a device fan-out unless every instance accepted it.

    A device registry is per node, so a call that only some nodes honoured leaves
    the others without the device: that is reported, never returned as success.
    ``accepted`` says whether one node's answer counts as done. The first node
    that refused with a 4xx decides the status (its refusal would repeat on a
    retry); an unreachable node or a 5xx is a 502.
    """
    reasons: list[str] = []
    refusal: int | None = None
    for instance in instances:
        result = responses.get(instance.id)
        if instance.id in unavailable or result is None:
            reasons.append(f"{instance.id} (unreachable)")
            continue
        if accepted(result):
            continue
        detail = _upstream_detail(result)[:_DEVICE_FAILURE_DETAIL_CHARS]
        reasons.append(f"{instance.id} (HTTP {result.status_code}: {detail})")
        if refusal is None and status.HTTP_400_BAD_REQUEST <= result.status_code < 500:
            refusal = result.status_code
    if not reasons:
        return
    raise HTTPException(
        status_code=refusal or status.HTTP_502_BAD_GATEWAY,
        detail=f"Device {action} failed on Forge instance(s): {', '.join(reasons)}",
    )


def _set_unavailable(response: Response, unavailable: set[str]) -> None:
    if unavailable:
        response.headers[UNAVAILABLE_INSTANCES_HEADER] = ",".join(sorted(unavailable))


def _uses_embedded_transport(instance: RegisteredInstance) -> bool:
    return str(instance.config.get("transport", "")).strip().lower() == "embedded"


def _route_is_missing(response: httpx.Response) -> bool:
    """A 404 for the route itself (an older Forge), not for something the route looked up."""
    if response.status_code != status.HTTP_404_NOT_FOUND:
        return False
    try:
        return response.json() == {"detail": "Not Found"}
    except ValueError:
        return False


def _session_list_payload(response: httpx.Response) -> list[dict[str, Any]]:
    """A node's session listing, or ValueError naming what it answered instead."""
    if response.status_code != status.HTTP_200_OK:
        raise ValueError(f"HTTP {response.status_code}")
    payload = response.json()
    if not isinstance(payload, list):
        raise ValueError("session listing is not a list")
    return [item for item in payload if isinstance(item, dict)]


async def _request_remote(
    instance: RegisteredInstance,
    request: Request,
    *,
    method: str,
    path: str,
    remote_prefix: str = "/api/v1/forge",
    base_url: str | None = None,
    json_body: Any | None = None,
    content_body: bytes | None = None,
    content_stream: AsyncIterator[bytes] | None = None,
    params: list[tuple[str, str]] | None = None,
    extra_headers: dict[str, str] | None = None,
    embedded_app: ASGIApp | None = None,
    timeout: float = 30.0,
    connect_timeout: float | None = None,
    node_relay: bool = False,
) -> httpx.Response:
    embedded = _uses_embedded_transport(instance)
    if not embedded and not node_relay and presented_session_claims(request) is not None:
        # Never forward a session credential to another node: it is local, and the
        # remote node could not (and must not) honour it.
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=LOCAL_NODE_ONLY_DETAIL.format(instance_id=instance.id),
        )
    # An embedded target shares this process (ASGITransport, no network hop),
    # so it is not a separate trust domain and gets the caller's full resolved
    # identity, same as today. A non-embedded target is a genuinely remote
    # Guild instance and gets only the bearer token — see
    # niuu.adapters.inbound.remote_urls.forward_identity_headers.
    if node_relay:
        # A session-to-session relay (LEX-1710) carries no caller identity: the
        # session credential is local, and the sender travels in the body.
        headers: dict[str, str] = {}
    else:
        headers = _forward_local_headers(request) if embedded else _forward_headers(request)
    if extra_headers:
        headers.update(extra_headers)
    request_kwargs: dict[str, Any] = {
        "headers": headers,
        "params": params,
    }
    if content_body is not None:
        request_kwargs["content"] = content_body
    elif content_stream is not None:
        # Sent as it is read (a large file never sits in memory here); a caller that knows
        # the length passes it as ``content-length`` in ``extra_headers``.
        request_kwargs["content"] = content_stream
    elif json_body is not None:
        request_kwargs["json"] = json_body
    if embedded:
        return await _request_embedded(
            embedded_app, method=method, path=path, remote_prefix=remote_prefix, **request_kwargs
        )

    dial_url = base_url or instance.base_url
    try:
        remote_url = build_remote_url(dial_url, remote_prefix, path)
    except ValueError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    try:
        client = await build_guild_httpx_client(
            instance,
            dial_url=dial_url,
            timeout_seconds=timeout,
            connect_timeout_seconds=connect_timeout,
        )
    except GuildTransportError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    async with client:
        response = await client.request(
            method,
            remote_url,
            **request_kwargs,
        )
    return response


#: What the send route accepts as a request id.
_MESSAGE_REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{1,200}")


def _message_log_entry(
    principal: Principal, session_id: str, body: dict[str, Any], *, relayed: bool
) -> MessageEntry | None:
    """The message as the front door sees it; ``None`` when no send route would take it."""
    content, request_id = body.get("content"), body["request_id"]
    if not isinstance(content, str) or not content.strip():
        return None
    if not isinstance(request_id, str) or not _MESSAGE_REQUEST_ID.fullmatch(request_id):
        return None
    claimed = body.get("sender")
    proof: SenderProof = "inferred" if claimed is None else "named"
    try:
        if relayed:
            proof = "relay"
            sender = _attested_sender(claimed, relayed=True)
        elif _is_session_principal(principal):
            proof = "credential"
            sender = _attested_sender({"session_id": principal.bound_session_id})
        elif claimed is None:
            sender = sender_for_request_id(request_id)
        else:
            sender = parse_claimed_sender(claimed)
        target = UUID(session_id)
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    return MessageEntry(
        target, sender, proof, request_id, body=content if keeps_text(sender) else None
    )


def _json_or_none(response: httpx.Response) -> Any:
    try:
        return response.json()
    except (ValueError, RecursionError):
        return None


def _passed_on(logged: LoggedMessage | None) -> contextlib.AbstractContextManager[None]:
    """Around a request that may stay in this process: its send route then has the entry."""
    return contextlib.nullcontext() if logged is None else logged.passed_on()


def _attested_sender(attested: dict[str, Any], *, relayed: bool = False) -> dict[str, Any]:
    return session_sender(
        session_id=str(UUID(attested["session_id"])),
        name=attested.get("session_name") or "",
        host=attested.get("instance_name") or "",
        relayed=relayed,
    )


async def _request_embedded(
    embedded_app: ASGIApp | None,
    *,
    method: str,
    path: str,
    remote_prefix: str = "/api/v1/forge",
    **request_kwargs: Any,
) -> httpx.Response:
    """A request to the Forge sharing this process (no network hop)."""
    if embedded_app is None:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Embedded Forge target is not available in this process",
        )
    remote_url = build_remote_url("http://embedded.local", remote_prefix, path)
    transport = httpx.ASGITransport(app=embedded_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://embedded.local") as client:
        return await client.request(method, remote_url, **request_kwargs)


async def _sync_persona_to_instance(
    instance: RegisteredInstance,
    request: Request,
    principal: Principal,
    persona_name: object,
    *,
    embedded_app: ASGIApp | None,
) -> None:
    """Materialize the central user persona on a remote target before launch."""
    name = str(persona_name or "").strip()
    if not name or embedded_app is None or _uses_embedded_transport(instance):
        return

    registry = getattr(getattr(embedded_app, "state", None), "persona_registry", None)
    if registry is None:
        return
    view = await registry.get_persona(principal.user_id, name)
    if view is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Persona not found: {name}",
        )

    encoded_name = quote(name, safe="")
    existing = await _request_remote(
        instance,
        request,
        method="GET",
        path=f"/personas/{encoded_name}",
        remote_prefix="/api/v1",
        embedded_app=embedded_app,
    )
    if existing.status_code < 400 and not view.has_override:
        return
    if existing.status_code not in {status.HTTP_200_OK, status.HTTP_404_NOT_FOUND}:
        _ensure_remote_success(existing)

    method = "PUT" if existing.status_code == status.HTTP_200_OK else "POST"
    path = f"/personas/{encoded_name}" if method == "PUT" else "/personas"
    synced = await _request_remote(
        instance,
        request,
        method=method,
        path=path,
        remote_prefix="/api/v1",
        json_body=view.payload,
        embedded_app=embedded_app,
    )
    if synced.status_code == status.HTTP_409_CONFLICT and method == "POST":
        synced = await _request_remote(
            instance,
            request,
            method="PUT",
            path=f"/personas/{encoded_name}",
            remote_prefix="/api/v1",
            json_body=view.payload,
            embedded_app=embedded_app,
        )
    _ensure_remote_success(synced)


async def _sync_realm_to_instance(
    instance: RegisteredInstance,
    request: Request,
    principal: Principal,
    realm_id: object,
    *,
    embedded_app: ASGIApp | None,
) -> None:
    """Sync a realm from this host's local database onto a remote target.

    Deploying a resident bound to a realm (realm_id in the create body)
    forwards that id verbatim to the target instance, whose ResidentRuntime
    FK requires a matching realms row on ITS OWN database. Realms otherwise
    only exist wherever they were created (e.g. ymir), so without this a
    resident deployed on a different instance (e.g. noatun, valhalla) fails
    at create with "Realm not found" and is left half-made. This makes the
    same realm identity (id + slug) exist on the target first — the same
    "materialize the source of truth on the remote before launch" pattern
    _sync_persona_to_instance uses for personas.

    Raises on any failure: a realm_id was explicitly requested, so a resident
    created without it actually being synced would silently drop the link
    the caller asked for (see .claude/rules/no-fallbacks.md) — worse than
    refusing the create.

    This syncs the realm ROW, not its Mímir charter page (realms/<slug>/
    charter.md, written by the create-realm wizard to whichever Mímir mount
    it targeted). The deployed resident resolves that page for itself at
    startup (environment.charter_mimir_page) and fails loudly if it cannot
    read it — see resident_runtime_wiring.py's _resolve_environment_charter.
    For that to succeed on a resident deployed on a DIFFERENT instance than
    the one the realm was created on, the target instance's resident
    deployment profile (resident.mimir.instances in its deployment.values)
    must itself be configured with a Mímir mount that can read the SAME
    underlying pages — either a Mímir shared/reachable across instances, or
    an operator-configured mount pointing at the realm-owning instance's
    Mímir. This function cannot discover or provision that network path; if
    it is not configured, the resident's own charter check raises with a
    precise "page does not exist" error naming the missing page, which is
    the intended fail-loud outcome documented here rather than solved here.
    """
    raw_id = str(realm_id or "").strip()
    if not raw_id:
        return
    if _uses_embedded_transport(instance):
        return  # The target IS this host; the realm already lives here.

    try:
        parsed_id = UUID(raw_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid realm id: {raw_id!r}",
        ) from exc

    realm_service = getattr(getattr(embedded_app, "state", None), "realm_service", None)
    if realm_service is None:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=(
                f"Cannot deploy a resident bound to realm {parsed_id}: this host has no "
                "local realm service to read it from before syncing it to the target "
                "instance."
            ),
        )
    realm = await realm_service.get_realm(parsed_id, principal.tenant_id)
    if realm is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Realm not found: {parsed_id}",
        )

    synced = await _request_remote(
        instance,
        request,
        method="PUT",
        path=f"/realms/by-id/{parsed_id}",
        remote_prefix="/api/v1",
        json_body={
            "slug": realm.slug,
            "name": realm.name,
            "sleipnir_domain": realm.sleipnir_domain,
            "owner_id": realm.owner_id,
            "instance_id": realm.instance_id,
            "autonomy_profile": realm.autonomy_profile,
            "project_id": str(realm.project_id) if realm.project_id else None,
        },
        embedded_app=embedded_app,
    )
    _ensure_remote_success(synced)


async def _local_session_instance(
    service: InstanceService,
    principal: Principal,
    request: Request,
    *,
    honour_selection: bool = True,
) -> RegisteredInstance:
    """Resolve this shell's local runtime, never a default/remote guild member.

    Use the existing explicit embedded transport identity and normal visibility
    policy. A pure registry shell has no local sessions service: that is an error,
    not permission to silently query an arbitrary registered node.
    """
    local = [
        instance
        for instance in await _visible_instances(service, principal)
        if _uses_embedded_transport(instance)
    ]
    if len(local) != 1:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Local sessions require exactly one visible, enabled embedded Forge runtime",
        )
    selected = request.query_params.get("instance_id") if honour_selection else None
    if selected and selected != local[0].id:
        raise HTTPException(422, "scope=local cannot select a different guild instance")
    return local[0]


def _local_session_scope(request: Request) -> bool:
    scope = request.query_params.get("scope", "guild")
    if scope not in {"guild", "local"}:
        raise HTTPException(422, "Session scope must be local or guild")
    return scope == "local"


def _unanswered(
    instance: RegisteredInstance, result: httpx.Response | httpx.RequestError | HTTPException
) -> SourceFailure:
    """A node that did not answer an owner lookup: unreachable, failed, or rejected us."""
    if isinstance(result, HTTPException):
        return source_failure(instance_id=instance.id, name=instance.name, error=str(result.detail))
    rejected = isinstance(result, httpx.Response) and result.status_code < 500
    return source_failure(
        instance_id=instance.id,
        name=instance.name,
        error=describe_remote_failure(result),
        status="rejected" if rejected else "unreachable",
    )


async def _find_runtime_owner(
    service: InstanceService,
    principal: Principal,
    request: Request,
    path: str,
    not_found_detail: str,
    *,
    embedded_app: ASGIApp | None,
    rebase_chat_endpoint: bool = True,
    local_scope: bool = False,
    extra_headers: dict[str, str] | None = None,
    embedded_identity: EmbeddedIdentity | None = None,
    candidates: list[RegisteredInstance] | None = None,
    refusal_locates: bool = False,
) -> tuple[RegisteredInstance, dict[str, Any]]:
    """The node that holds the resource at *path*, and its answer.

    Only the node that holds a resource can refuse the caller it (403); every other
    node has no such resource (404). A refusal is therefore never "not here": with no
    node serving the resource, the caller gets that node's 403, not a 404. With
    *refusal_locates*, the refusing node is returned instead (with an empty payload),
    for a route the node authorizes more widely than *path*: the session's people
    read its conversation on "read_room" although the node refuses them the session.

    *embedded_identity* goes only to a Forge in this process, never over the network.
    """

    async def probe(
        instance: RegisteredInstance,
    ) -> tuple[RegisteredInstance, httpx.Response | httpx.RequestError | HTTPException]:
        local = embedded_identity if _uses_embedded_transport(instance) else None
        try:
            response = await _request_remote(
                instance,
                request,
                method="GET",
                path=path,
                params=local.params if local and local.params else None,
                extra_headers={
                    **(extra_headers or {}),
                    **(local.headers if local else {}),
                    OWNER_PROBE_HEADER: "1",
                },
                embedded_app=embedded_app,
                timeout=5.0,
            )
        except httpx.RequestError as exc:
            return instance, exc
        except HTTPException as exc:
            if exc.status_code < 500:
                raise  # a policy refusal (a session credential stays on its node)
            return instance, exc  # the node's transport failed: it did not answer
        return instance, response

    selected = request.query_params.get("instance_id")
    if request.headers.get(OWNER_PROBE_HEADER):
        # Another facade is asking: answer from this node's own store and never fan
        # out, so facades that list each other cannot probe each other in a loop. A
        # client setting it only narrows its own read, like scope=local.
        instances = [await _local_session_instance(service, principal, request)]
    elif candidates is not None:
        instances = candidates  # the caller already knows where to look
    elif local_scope:
        instances = [await _local_session_instance(service, principal, request)]
    elif selected:
        instances = [await _resolve_target_instance(service, principal, selected)]
    else:
        instances = await _visible_instances(service, principal)
    if not instances:
        # With nothing to search, "not found" would be a guess; say why.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="No enabled Volundr instances are registered for this user",
        )
    local = [instance for instance in instances if _uses_embedded_transport(instance)]
    if local and len(instances) > 1:
        # This node's own store first (LEX-1738): a resource it holds needs no question
        # to every other node, and a node that lacks it is asked only when needed.
        # Only "not here" moves on: a local store error must not read as absent.
        instance, response = await probe(local[0])
        if not isinstance(response, httpx.Response) or response.status_code >= 500:
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY,
                "This node's Forge failed during owner lookup",
                headers={
                    SOURCE_FAILURES_HEADER: source_failures_header_value(
                        [_unanswered(instance, response)]
                    )
                },
            )
        if refusal_locates and response.status_code == status.HTTP_403_FORBIDDEN:
            return instance, {}
        if response.status_code != status.HTTP_404_NOT_FOUND:
            _ensure_remote_success(response)
            payload = response.json()
            if isinstance(payload, dict):
                return instance, _with_instance(
                    payload, instance, rebase_chat_endpoint=rebase_chat_endpoint
                )
        instances = [instance for instance in instances if instance is not local[0]]
    tasks = [asyncio.create_task(probe(instance)) for instance in instances]
    refused: HTTPException | None = None
    holder_refused: tuple[RegisteredInstance, httpx.Response] | None = None
    unanswered: list[SourceFailure] = []
    try:
        # Ownership is unknown until a visible instance returns the resource.
        # An unrelated offline instance must not delay a healthy owner's reply.
        for task in asyncio.as_completed(tasks):
            try:
                instance, response = await task
            except HTTPException as exc:
                refused = exc  # a policy refusal (a session credential stays on its node)
                continue
            if isinstance(response, httpx.Response):
                if response.status_code == status.HTTP_403_FORBIDDEN:
                    # It holds the resource and refused it. A node that serves it still
                    # wins, so this is only the answer once no node has.
                    holder_refused = holder_refused or (instance, response)
                    continue
                if response.status_code == status.HTTP_404_NOT_FOUND:
                    continue
            if not isinstance(response, httpx.Response) or response.is_error:
                unanswered.append(_unanswered(instance, response))
                continue
            payload = response.json()
            if isinstance(payload, dict):
                return instance, _with_instance(
                    payload, instance, rebase_chat_endpoint=rebase_chat_endpoint
                )
        if holder_refused is not None and refusal_locates:
            return holder_refused[0], {}
        if refused is not None:
            raise refused
        if holder_refused is not None:
            # The node that holds it said no; a 404 would tell the caller it is gone.
            _ensure_remote_success(holder_refused[1])
        if unanswered:
            # A partial search cannot establish that the resource is absent: a client may
            # read 404 as "gone", and a sleeping node must never make a live session
            # vanish. The nodes that did not answer are named.
            reasons = "; ".join(f"{f['name']}: {f['error']}" for f in unanswered)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"An instance was unreachable during owner lookup ({reasons})",
                headers={SOURCE_FAILURES_HEADER: source_failures_header_value(unanswered)},
            )
        raise HTTPException(status_code=404, detail=not_found_detail)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _find_session_owner(
    service: InstanceService,
    principal: Principal,
    request: Request,
    session_id: str,
    *,
    embedded_app: ASGIApp | None = None,
    extra_headers: dict[str, str] | None = None,
    embedded_identity: EmbeddedIdentity | None = None,
    candidates: list[RegisteredInstance] | None = None,
    transcript: bool = False,
) -> tuple[RegisteredInstance, dict[str, Any]]:
    """The node that holds a session, found through the session read ("read").

    *transcript*: the route is one the node also opens to the people in the session's
    room ("read_room": its conversation, tool results, attachments and read state), so
    a node that refuses the caller the session itself is still where it goes; that
    node decides. The payload is then empty.
    """
    return await _find_runtime_owner(
        service,
        principal,
        request,
        f"/sessions/{session_id}",
        f"Session not found: {session_id}",
        embedded_app=embedded_app,
        local_scope=_local_session_scope(request),
        extra_headers=extra_headers,
        embedded_identity=embedded_identity,
        candidates=candidates,
        refusal_locates=transcript,
    )


#: The Guild-wide lookup; the router wraps it to name the owning node for a session.
_find_session_owner_anywhere = _find_session_owner


async def _find_resident_owner(
    service: InstanceService,
    principal: Principal,
    request: Request,
    runtime_id: str,
    *,
    embedded_app: ASGIApp | None = None,
) -> tuple[RegisteredInstance, dict[str, Any]]:
    return await _find_runtime_owner(
        service,
        principal,
        request,
        f"/resident-runtimes/{runtime_id}",
        f"Resident runtime not found: {runtime_id}",
        embedded_app=embedded_app,
        rebase_chat_endpoint=False,
    )


async def _find_trace_owner(
    service: InstanceService,
    principal: Principal,
    request: Request,
    subject_id: str,
    *,
    embedded_app: ASGIApp | None = None,
) -> RegisteredInstance:
    try:
        instance, _ = await _find_session_owner(
            service,
            principal,
            request,
            subject_id,
            embedded_app=embedded_app,
        )
        return instance
    except HTTPException as exc:
        if exc.status_code != status.HTTP_404_NOT_FOUND:
            raise

    instance, _ = await _find_resident_owner(
        service,
        principal,
        request,
        subject_id,
        embedded_app=embedded_app,
    )
    return instance


class _HostTagSetsUnreadableError(Exception):
    """A Forge's host tag sets could not be read; the message says why."""


def _host_tag_sets_from(response: httpx.Response) -> list[list[str]]:
    """The tag sets in a ``GET /compute/hosts/tag-sets`` answer, or why it is unusable.

    A 404 is the Forge's answer that it has no hosts (no ``compute.hosts``), so it has
    no host tags. Any other status, or a body that is not the documented shape, is a
    failed read.
    """
    if response.status_code == status.HTTP_404_NOT_FOUND:
        return []
    if response.status_code != status.HTTP_200_OK:
        raise _HostTagSetsUnreadableError(f"HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise _HostTagSetsUnreadableError("the answer is not JSON") from exc
    tag_sets = payload.get("tag_sets") if isinstance(payload, dict) else None
    if not isinstance(tag_sets, list) or not all(
        isinstance(tag_set, list) and all(isinstance(tag, str) for tag in tag_set)
        for tag_set in tag_sets
    ):
        raise _HostTagSetsUnreadableError('the answer is not {"tag_sets": [[str, ...], ...]}')
    return tag_sets


async def _read_host_tag_sets(
    instance: RegisteredInstance,
    request: Request,
    embedded_app: ASGIApp | None,
) -> list[list[str]]:
    """The distinct host tag sets one Forge reports; ``_HostTagSetsUnreadableError`` on failure."""
    try:
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path=HOST_TAG_SETS_PATH,
            embedded_app=embedded_app,
            timeout=HOST_TAG_SETS_TIMEOUT_SECONDS,
        )
    except HTTPException as exc:
        raise _HostTagSetsUnreadableError(f"HTTP {exc.status_code}: {exc.detail}") from exc
    except httpx.HTTPError as exc:
        raise _HostTagSetsUnreadableError(f"{type(exc).__name__}: {exc}") from exc
    return _host_tag_sets_from(response)


def _safe_log_value(value: str) -> str:
    """Keep request-supplied selectors from forging additional log records."""
    return value.replace("\r", "").replace("\n", "")


async def _instances_serving_tags(
    instances: list[RegisteredInstance],
    request: Request,
    embedded_app: ASGIApp | None,
    *,
    tags: list[str],
    match: str,
    own_tags: bool = True,
) -> tuple[list[RegisteredInstance], dict[str, str]]:
    """Instances that can serve the selector, and the ones whose hosts could not be read.

    With ``own_tags=False`` only a host's tags count, as for a launch's own
    ``workload_config.host_selector``.

    An instance serves it when its own tags match, or when its own tags together with
    ONE of its host tag sets do (``niuu.domain.tags.satisfiable``). Only an instance
    whose own tags fall short is asked for its host tag sets. The second result maps
    an unreadable instance's name to the reason: it is neither eligible nor dropped
    without a trace.
    """
    to_read = [i for i in instances if not (own_tags and matches_tags(i.tags, tags, match))]
    unreadable: dict[str, str] = {}
    serving = {i.id for i in instances} - {i.id for i in to_read}

    async def read_one(instance: RegisteredInstance) -> None:
        try:
            tag_sets = await _read_host_tag_sets(instance, request, embedded_app)
        except _HostTagSetsUnreadableError as exc:
            unreadable[instance.name] = str(exc)
            return
        if satisfiable(instance.tags if own_tags else [], tag_sets, tags, match):
            serving.add(instance.id)

    await asyncio.gather(*(read_one(i) for i in to_read))
    return [i for i in instances if i.id in serving], unreadable


def _selector_miss(tags: list[str], match: str, unreadable: dict[str, str]) -> HTTPException:
    """The refusal when no instance serves the selector: a miss, or a failed read."""
    if not unreadable:
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"No enabled Volundr instance matches tags {sorted(tags)} (match={match})",
        )
    named = "; ".join(f"{name} ({reason})" for name, reason in sorted(unreadable.items()))
    return HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail=(
            f"No enabled Volundr instance matches tags {sorted(tags)} (match={match}) by its "
            f"own tags, and the host tags of these instances could not be read, so they "
            f"cannot be ruled out: {named}"
        ),
    )


def _host_selector_for(
    instance: RegisteredInstance, tags: list[str] | None, match: str
) -> dict[str, Any] | None:
    """What the chosen Forge must still satisfy with a host, as the session-create value."""
    if not tags:
        return None
    residual = residual_selector(instance.tags, tags, match)
    if residual is None:
        return None
    residual_tags, residual_match = residual
    return {"tags": list(residual_tags), "match": residual_match}


def _refuse_caller_host_selector(body: dict[str, Any]) -> None:
    """422 when a request names target tags and also sets its own host selector.

    Two selectors for the same placement would leave the facade to pick one, so the
    caller must choose: target tags (the facade splits them into the instance and the
    host part) or an explicit ``workload_config.host_selector`` for a named Forge.
    """
    workload_config = body.get("workload_config")
    if workload_config is None:
        return
    if not isinstance(workload_config, dict):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="workload_config must be an object",
        )
    if HOST_SELECTOR_KEY in workload_config:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                f"Send either target_tags/target_match or workload_config.{HOST_SELECTOR_KEY}, "
                "not both: the facade derives the host selector from the target tags"
            ),
        )


def _with_host_selector(body: dict[str, Any], host_selector: dict[str, Any]) -> dict[str, Any]:
    """The session-create body with ``workload_config.host_selector`` set."""
    workload_config = body.get("workload_config") or {}
    return {**body, "workload_config": {**workload_config, HOST_SELECTOR_KEY: host_selector}}


async def _resolve_target_instance(
    service: InstanceService,
    principal: Principal,
    instance_id: str | None,
    *,
    tags: list[str] | None = None,
    match: str = "all",
    request: Request | None = None,
    embedded_app: ASGIApp | None = None,
) -> RegisteredInstance:
    """The instance a request targets: a named one, or one that serves the tag selector.

    With ``tags`` alone, an instance serves the selector when its own tags match. Pass
    ``request`` when the caller places a session, which a Forge's hosts can serve: an
    instance then also serves it through its own tags plus ONE of its hosts' tag sets,
    read from the Forge with that request's credentials.
    """
    if tags:
        try:
            validate_match(match)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
            ) from exc
    if instance_id:
        try:
            instance = await service.get_visible(principal, instance_id)
        except InvalidInstanceIdError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        if instance is None or instance.kind != InstanceKind.VOLUNDR or not instance.enabled:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Target not found: {instance_id}",
            )
        return instance

    instances = await service.list_visible(
        principal,
        kind=InstanceKind.VOLUNDR,
        enabled_only=True,
    )
    if _is_session_principal(principal):
        instances = _local_only(instances)
    if tags:
        if request is None:
            instances = [i for i in instances if matches_tags(i.tags, tags, match)]
            unreadable: dict[str, str] = {}
        else:
            instances, unreadable = await _instances_serving_tags(
                instances, request, embedded_app, tags=tags, match=match
            )
        if unreadable:
            logger.error(
                "Host tags of %d Volundr instance(s) could not be read for selector %s "
                "(match=%s) and they were not considered: %s",
                len(unreadable),
                _safe_log_value(str(sorted(tags))),
                _safe_log_value(match),
                unreadable,
            )
        if not instances:
            # Fail loud: never fall back to an untagged backend when a tag selector was
            # requested, and never read an unreadable instance as "no match".
            raise _selector_miss(tags, match, unreadable)
    if not instances:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="No enabled Volundr instances are registered for this user",
        )
    default_instance = next((instance for instance in instances if instance.is_default), None)
    return default_instance or instances[0]


def _host_selector_tags(body: dict[str, Any]) -> tuple[list[str], str] | None:
    """The tags a launch's own host selector asks of a machine, when it is well formed.

    A malformed one is left for the Forge that takes the launch to refuse.
    """
    workload_config = body.get("workload_config")
    selector = workload_config.get(HOST_SELECTOR_KEY) if isinstance(workload_config, dict) else None
    if not isinstance(selector, dict):
        return None
    tags, match = selector.get("tags"), selector.get("match") or "all"
    if not tags or not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        return None
    return (tags, match) if match in ("all", "any") else None


async def _instance_for_host_selector(
    service: InstanceService,
    principal: Principal,
    tags: list[str],
    match: str,
    *,
    request: Request,
    embedded_app: ASGIApp | None,
) -> RegisteredInstance:
    """A Forge with a host carrying ``tags``, for a launch that names no Forge.

    Sending such a launch to the default Forge would ignore the selector when its
    machines lack those tags, or when it has no machines at all.
    """
    instances = await service.list_visible(principal, kind=InstanceKind.VOLUNDR, enabled_only=True)
    if _is_session_principal(principal):
        instances = _local_only(instances)
    serving, unreadable = await _instances_serving_tags(
        instances, request, embedded_app, tags=tags, match=match, own_tags=False
    )
    if serving:
        return next((i for i in serving if i.is_default), serving[0])
    detail = (
        f"No enabled Volundr instance has a host for workload_config.{HOST_SELECTOR_KEY} "
        f"tags {sorted(tags)} (match={match})"
    )
    if not unreadable:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail)
    named = "; ".join(f"{name} ({reason})" for name, reason in sorted(unreadable.items()))
    raise HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail=f"{detail}, and these instances' hosts could not be read: {named}",
    )


async def _session_route_guard(connection: HTTPConnection) -> None:
    """Apply the session-credential allow-list at the edge (Forge enforces it too)."""
    claims = presented_session_claims(connection)
    if claims is None:
        return
    websocket = connection.scope["type"] == "websocket"
    method = "GET" if websocket else str(connection.scope.get("method", ""))
    refusal = policy_refusal(method, connection.url.path, token_scopes(claims))
    if refusal is None:
        return
    if websocket:
        raise WebSocketException(code=_WS_FORBIDDEN, reason=refusal[:_WS_REASON_CHARS])
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=refusal)


RawHeaders = list[tuple[bytes, bytes]]


def _download_headers(node: Mapping[str, str]) -> dict[str, str]:
    """A session download keeps its type and disposition."""
    headers = {"content-type": node.get("content-type") or "application/octet-stream"}
    if disposition := node.get("content-disposition"):
        headers["content-disposition"] = disposition
    return headers


def _presented_file_headers(node: Mapping[str, str]) -> dict[str, str]:
    """Agent-supplied content (judge R16-1): the safety policy is enforced here too,
    whatever the node sent, and the node's cache policy is kept only when it is one of
    the two known policies (an old or wrong node's answer is never cached)."""
    media_type = node.get("content-type") or "application/octet-stream"
    cache = node.get("cache-control")
    headers = {
        "content-type": media_type,
        "cache-control": (
            cache if cache in PRESENTED_FILE_CACHE_POLICIES else PRESENTED_FILE_LIVE_CACHE
        ),
        **presented_file_safety_headers(media_type),
    }
    if disposition := node.get("content-disposition"):
        headers["content-disposition"] = disposition
    return headers


def create_volundr_router(
    service: InstanceService,
    *,
    embedded_forge_app: ASGIApp | None = None,
    forge_stream_remote_timeout_seconds: float = 45.0,
    forge_stream_remote_connect_timeout_seconds: float = 5.0,
    forge_stream_retry_seconds: float = 5.0,
    forge_stream_keepalive_seconds: float = 15.0,
    forge_stream_queue_maxsize: int = 256,
    guild_membership: GuildMembership | None = None,
    project_teams: ProjectTeamRecords | None = None,
    presented_file_max_bytes: int = PRESENTED_FILE_DEFAULT_MAX_BYTES,
    feedless_recheck_seconds: float | None = None,
    session_owner_ttl_seconds: float | None = None,
    notification_attachment_timeout_seconds: float = 90.0,
    session_file_connect_timeout_seconds: float = 10.0,
    session_file_read_timeout_seconds: float = 60.0,
) -> APIRouter:
    """Create a registry-aware Forge runtime router.

    ``guild_membership`` is this host's ``guild:`` configuration: on a Guild, its
    own public origin, served at ``GET /guild`` with the node it fronts.
    ``notification_attachment_timeout_seconds`` bounds the calls that stage
    attachments on a node (it copies url attachments first) and each read of an
    attachment streamed back from one. ``session_file_*_timeout_seconds`` bound a
    session download or presented file streamed from a remote node: connecting, and
    the gap between chunks (no total limit, LEX-3349).
    """
    router = APIRouter(
        prefix="/api/v1/forge",
        tags=["Forge"],
        dependencies=[Depends(_session_route_guard)],
    )

    @router.post("/delivery/{operation:path}")
    async def delivery_operation(
        request: Request,
        operation: str,
        instance_id: str | None = Query(default=None),
        target_tags: list[str] | None = Query(default=None),
        target_match: str = Query(default="all"),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """Forward the typed coordinator delivery surface to one visible Forge."""
        if operation not in _DELIVERY_POST_PATHS:
            raise HTTPException(status_code=404, detail="Unknown delivery operation")
        instance = await _resolve_target_instance(
            service,
            principal,
            instance_id,
            tags=target_tags,
            match=target_match,
        )
        body = await request.body()
        content_type = request.headers.get("content-type")
        response = await _request_remote(
            instance,
            request,
            method="POST",
            path=f"/delivery/{operation}",
            content_body=body,
            params=[
                (key, value)
                for key, value in request.query_params.multi_items()
                if key not in {"instance_id", "target_tags", "target_match"}
            ],
            extra_headers={"content-type": content_type} if content_type else None,
            embedded_app=embedded_forge_app,
        )
        forwarded_headers = {
            name: response.headers[name]
            for name in ("content-type", "retry-after", "www-authenticate")
            if name in response.headers
        }
        return Response(
            content=response.content,
            status_code=response.status_code,
            headers=forwarded_headers,
        )

    @router.get("/storage/home")
    @router.delete("/storage/home")
    async def manage_user_home(
        request: Request,
        instance_id: str = Query(...),
        path: str = Query(default=""),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        instance = await _resolve_target_instance(service, principal, instance_id)
        response = await _request_remote(
            instance,
            request,
            method=request.method,
            path="/storage/home",
            params=[("path", path)],
            embedded_app=embedded_forge_app,
        )
        return Response(
            content=response.content,
            status_code=response.status_code,
            media_type="application/json",
        )

    @router.get("/resident-profiles")
    async def list_resident_profiles(
        request: Request,
        principal: Principal = Depends(extract_principal),
    ) -> list[dict[str, Any]]:
        instances = await _visible_instances(service, principal)
        results = await asyncio.gather(
            *[
                _request_remote(
                    instance,
                    request,
                    method="GET",
                    path="/resident-profiles",
                    embedded_app=embedded_forge_app,
                )
                for instance in instances
            ],
            return_exceptions=True,
        )
        profiles: list[dict[str, Any]] = []
        for instance, result in zip(instances, results, strict=False):
            if isinstance(result, Exception) or result.status_code >= 400:
                continue
            payload = result.json()
            if not isinstance(payload, list):
                continue
            profiles.extend(
                _with_instance(item, instance, rebase_chat_endpoint=False)
                for item in payload
                if isinstance(item, dict)
            )
        return profiles

    @router.get("/resident-runtimes")
    async def list_resident_runtimes(
        request: Request,
        principal: Principal = Depends(extract_principal),
    ) -> list[dict[str, Any]]:
        instances = await _visible_instances(service, principal)
        results = await asyncio.gather(
            *[
                _request_remote(
                    instance,
                    request,
                    method="GET",
                    path="/resident-runtimes",
                    embedded_app=embedded_forge_app,
                )
                for instance in instances
            ],
            return_exceptions=True,
        )
        runtimes: list[dict[str, Any]] = []
        for instance, result in zip(instances, results, strict=False):
            if isinstance(result, Exception) or result.status_code >= 400:
                continue
            payload = result.json()
            if not isinstance(payload, list):
                continue
            runtimes.extend(
                _with_instance(item, instance, rebase_chat_endpoint=False)
                for item in payload
                if isinstance(item, dict)
            )
        return runtimes

    @router.post("/resident-runtimes", status_code=status.HTTP_201_CREATED)
    async def create_resident_runtime(
        request: Request,
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        requested_instance_id = body.get("instance_id") or body.get("instanceId")
        instance = await _resolve_target_instance(
            service,
            principal,
            str(requested_instance_id) if requested_instance_id else None,
        )
        response = await _request_remote(
            instance,
            request,
            method="POST",
            path="/resident-runtimes",
            json_body=_strip_instance_hints(body),
            embedded_app=embedded_forge_app,
            timeout=600.0,
        )
        _ensure_remote_success(response)
        payload = response.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=502, detail="Unexpected resident create response")
        return _with_instance(payload, instance, rebase_chat_endpoint=False)

    @router.get("/resident-runtimes/{runtime_id}")
    async def get_resident_runtime(
        request: Request,
        runtime_id: str,
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        _, payload = await _find_resident_owner(
            service,
            principal,
            request,
            runtime_id,
            embedded_app=embedded_forge_app,
        )
        return payload

    async def _resident_owner_request(
        request: Request,
        principal: Principal,
        runtime_id: str,
        *,
        method: str,
        path_suffix: str = "",
        json_body: Any | None = None,
        timeout: float = 30.0,
    ) -> tuple[RegisteredInstance, httpx.Response]:
        instance, _ = await _find_resident_owner(
            service,
            principal,
            request,
            runtime_id,
            embedded_app=embedded_forge_app,
        )
        response = await _request_remote(
            instance,
            request,
            method=method,
            path=f"/resident-runtimes/{runtime_id}{path_suffix}",
            json_body=json_body,
            params=_query_params(request),
            embedded_app=embedded_forge_app,
            timeout=timeout,
        )
        _ensure_remote_success(response)
        return instance, response

    async def _control_resident_runtime(
        request: Request,
        runtime_id: str,
        action: str,
        principal: Principal,
    ) -> dict[str, Any]:
        instance, response = await _resident_owner_request(
            request,
            principal,
            runtime_id,
            method="POST",
            path_suffix=f"/{action}",
            timeout=600.0,
        )
        payload = response.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=502, detail="Unexpected resident lifecycle response")
        return _with_instance(payload, instance, rebase_chat_endpoint=False)

    @router.post("/resident-runtimes/{runtime_id}/restart")
    async def restart_resident_runtime(
        request: Request,
        runtime_id: str,
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        return await _control_resident_runtime(request, runtime_id, "restart", principal)

    @router.post("/resident-runtimes/{runtime_id}/suspend")
    async def suspend_resident_runtime(
        request: Request,
        runtime_id: str,
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        return await _control_resident_runtime(request, runtime_id, "suspend", principal)

    @router.post("/resident-runtimes/{runtime_id}/resume")
    async def resume_resident_runtime(
        request: Request,
        runtime_id: str,
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        return await _control_resident_runtime(request, runtime_id, "resume", principal)

    @router.get("/resident-runtimes/{runtime_id}/logs")
    async def get_resident_runtime_logs(
        request: Request,
        runtime_id: str,
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance, response = await _resident_owner_request(
            request,
            principal,
            runtime_id,
            method="GET",
            path_suffix="/logs",
        )
        payload = response.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=502, detail="Unexpected resident logs response")
        return payload

    @router.post("/resident-runtimes/{runtime_id}/usage")
    async def record_resident_runtime_usage(
        request: Request,
        runtime_id: str,
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance, response = await _resident_owner_request(
            request,
            principal,
            runtime_id,
            method="POST",
            path_suffix="/usage",
            json_body=body,
        )
        payload = response.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=502, detail="Unexpected resident usage response")
        return _with_instance(payload, instance, rebase_chat_endpoint=False)

    @router.get("/resident-runtimes/{runtime_id}/sessions")
    async def list_resident_sessions(
        request: Request,
        runtime_id: str,
        principal: Principal = Depends(extract_principal),
    ) -> list[dict[str, Any]]:
        instance, response = await _resident_owner_request(
            request,
            principal,
            runtime_id,
            method="GET",
            path_suffix="/sessions",
        )
        payload = response.json()
        if not isinstance(payload, list):
            raise HTTPException(status_code=502, detail="Unexpected resident sessions response")
        return [
            _with_instance(item, instance, rebase_chat_endpoint=False)
            for item in payload
            if isinstance(item, dict)
        ]

    @router.post(
        "/resident-runtimes/{runtime_id}/sessions",
        status_code=status.HTTP_201_CREATED,
    )
    async def create_resident_session(
        request: Request,
        runtime_id: str,
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance, response = await _resident_owner_request(
            request,
            principal,
            runtime_id,
            method="POST",
            path_suffix="/sessions",
            json_body=body,
        )
        payload = response.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=502, detail="Unexpected resident session response")
        return _with_instance(payload, instance, rebase_chat_endpoint=False)

    @router.delete(
        "/resident-runtimes/{runtime_id}/sessions/{session_id}",
        status_code=status.HTTP_204_NO_CONTENT,
    )
    async def delete_resident_session(
        request: Request,
        runtime_id: str,
        session_id: str,
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        await _resident_owner_request(
            request,
            principal,
            runtime_id,
            method="DELETE",
            path_suffix=f"/sessions/{session_id}",
        )
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.get("/resident-runtimes/{runtime_id}/a2a/.well-known/agent-card.json")
    async def get_resident_agent_card(
        request: Request,
        runtime_id: str,
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """The resident's A2A Agent Card, from the target that runs it."""
        _, response = await _resident_owner_request(
            request,
            principal,
            runtime_id,
            method="GET",
            path_suffix="/a2a/.well-known/agent-card.json",
        )
        return Response(
            content=response.content,
            media_type="application/json",
            headers={"Cache-Control": response.headers.get("cache-control", "no-store")},
        )

    @router.post("/resident-runtimes/{runtime_id}/a2a")
    async def resident_a2a(
        request: Request,
        runtime_id: str,
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """Relay one A2A JSON-RPC call to the target that runs the resident."""
        instance, _ = await _find_resident_owner(
            service,
            principal,
            request,
            runtime_id,
            embedded_app=embedded_forge_app,
        )
        version = request.headers.get("a2a-version", "")
        response = await _request_remote(
            instance,
            request,
            method="POST",
            path=f"/resident-runtimes/{runtime_id}/a2a",
            content_body=await request.body(),
            extra_headers={
                "Content-Type": "application/json",
                **({"A2A-Version": version} if version else {}),
            },
            embedded_app=embedded_forge_app,
            timeout=300.0,
        )
        _ensure_remote_success(response)
        return Response(content=response.content, media_type="application/json")

    @router.delete(
        "/resident-runtimes/{runtime_id}",
        status_code=status.HTTP_204_NO_CONTENT,
    )
    async def delete_resident_runtime(
        request: Request,
        runtime_id: str,
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        await _resident_owner_request(
            request,
            principal,
            runtime_id,
            method="DELETE",
            timeout=600.0,
        )
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    async def _host_project_instance_id(
        instance: RegisteredInstance, request: Request
    ) -> str | None:
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path="/feature-flags",
            embedded_app=embedded_forge_app,
        )
        if response.status_code >= 400:
            return None
        try:
            value = response.json().get("project_instance_id")
        except (ValueError, AttributeError):
            return None
        return value if isinstance(value, str) and value else None

    async def _normalize_parent(
        request: Request, principal: Principal, parent: Any, target: RegisteredInstance
    ) -> Any:
        """Clients name hosts by Guild id or slug; project links use the host's project id.

        *target* is the Forge that stores the link, and it reads a parent under its own name
        as one of its own sessions. A parent on another Forge with that same name is refused.
        """
        if not isinstance(parent, dict):
            return parent
        value = parent.get("instance_id")
        if not isinstance(value, str) or not value:
            return parent
        instances = await _visible_instances(service, principal)
        match = next((item for item in instances if value in (item.id, item.slug)), None)
        if match is None:
            return parent
        project_instance = await _host_project_instance_id(match, request)
        if not project_instance:
            return parent
        if match.id != target.id:
            if project_instance == await _host_project_instance_id(target, request):
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    f"Forges '{match.name}' (the parent's) and '{target.name}' both call "
                    f"themselves '{project_instance}' in projects, so a link between them "
                    "would read as local. Give each its own name: set guild.instanceId "
                    "(its id in this Guild) or projects.instance_id on each.",
                )
        return {**parent, "instance_id": project_instance}

    async def _locate_project(
        request: Request,
        principal: Principal,
        project_id: str,
        hint: str | None,
        exclude: RegisteredInstance,
    ) -> tuple[RegisteredInstance, dict[str, Any]]:
        """The authoritative copy of a project: the hinted host, else the first home copy."""
        path = f"/projects/{project_id}"
        if hint:
            holder = await _resolve_target_instance(service, principal, hint)
            response = await _request_remote(
                holder, request, method="GET", path=path, embedded_app=embedded_forge_app
            )
            _ensure_remote_success(response)
            return holder, response.json()
        candidates = [item for item in await _visible_instances(service, principal)]
        candidates.sort(key=lambda item: not item.is_default)
        found: list[tuple[RegisteredInstance, dict[str, Any]]] = []
        for candidate in candidates:
            if candidate.id == exclude.id:
                continue
            response = await _request_remote(
                candidate, request, method="GET", path=path, embedded_app=embedded_forge_app
            )
            if response.status_code != 200:
                continue
            payload = response.json()
            if isinstance(payload, dict):
                found.append((candidate, payload))
                if not payload.get("home_instance_id"):
                    return candidate, payload
        if found:
            return found[0]
        raise HTTPException(404, "Project not found on any Forge host")

    def _session_cannot_reach_home(project_id: str) -> HTTPException:
        """A session credential stays on its node, so it cannot copy a project from another."""
        return HTTPException(
            status.HTTP_403_FORBIDDEN,
            f"Project {project_id} is not homed on this node, and a session credential reads "
            "only its own node, so it cannot bring the project here. Create the session "
            "standalone and ask an operator to file it with PUT /sessions/{id}/project (a "
            "session credential cannot), or have an operator create it through the Guild "
            "with their own identity.",
        )

    async def _ensure_project_on_instance(
        request: Request,
        principal: Principal,
        project_id: str,
        target: RegisteredInstance,
        *,
        hint: str | None = None,
    ) -> dict[str, Any]:
        """Make *target* know the project before a session there joins it.

        Missing: register a metadata replica pointing at its home host. Present as a
        replica: refresh its public fields from home (best effort; an unreachable home
        leaves the replica as it was). An independent registration is left alone.
        """
        path = f"/projects/{project_id}"
        local = await _request_remote(
            target, request, method="GET", path=path, embedded_app=embedded_forge_app
        )
        if local.status_code == 200:
            copy = local.json()
            home_id = copy.get("home_instance_id") if isinstance(copy, dict) else None
            if not home_id or home_id == target.id:
                return copy
            if _is_session_principal(principal):
                raise _session_cannot_reach_home(project_id)
            try:
                home, source = await _locate_project(
                    request, principal, project_id, home_id, target
                )
            except HTTPException:
                return copy
            changes = {
                key: source.get(key, "")
                for key in _PROJECT_SYNC_FIELDS
                if key in source and source.get(key, "") != copy.get(key, "")
            }
            if not changes:
                return copy
            refreshed = await _request_remote(
                target,
                request,
                method="PATCH",
                path=path,
                json_body={**changes, "revision": copy.get("revision", 1)},
                embedded_app=embedded_forge_app,
            )
            return refreshed.json() if refreshed.status_code == 200 else copy
        if local.status_code != 404:
            _ensure_remote_success(local)
        if _is_session_principal(principal):
            raise _session_cannot_reach_home(project_id)
        holder, project = await _locate_project(request, principal, project_id, hint, target)
        if not isinstance(project, dict) or str(project.get("id")) != str(project_id):
            raise HTTPException(502, "Project host returned a different project")
        if any(
            not isinstance(project.get(key), str) or not project[key] for key in ("slug", "name")
        ):
            raise HTTPException(502, "Project host returned incomplete project metadata")
        if project.get("status") != "active":
            raise HTTPException(409, "Restore the archived project before adding sessions")
        replica = {key: project[key] for key in _PROJECT_REPLICA_FIELDS if project.get(key)}
        replica.update(home_instance_id=holder.id, workspace_path="")
        registered = await _request_remote(
            target,
            request,
            method="POST",
            path="/projects",
            json_body=replica,
            embedded_app=embedded_forge_app,
        )
        if registered.status_code == 422 and project.get("repo_url"):
            # A host from before lightweight projects: send its version-1 shape.
            legacy = {key: project.get(key, "") for key in ("id", "slug", "name", "description")}
            legacy.update(repo_url=project["repo_url"], workspace_path="")
            registered = await _request_remote(
                target,
                request,
                method="POST",
                path="/projects",
                json_body=legacy,
                embedded_app=embedded_forge_app,
            )
        if registered.status_code == 422:
            raise HTTPException(
                501, "Update this session's Forge host to use projects without a repository"
            )
        if registered.status_code != 409:
            _ensure_remote_success(registered)
        # Its people and team integrations too, so whoever launched here is not left as the
        # copy's only owner, and someone on the team sees a copy another person made. A host
        # from before project teams has no such route.
        team = await _request_remote(
            target,
            request,
            method="POST",
            path=f"{path}/team/refresh",
            embedded_app=embedded_forge_app,
        )
        if not _route_missing(team):
            _ensure_remote_success(team)
        # A simultaneous registration may have won; validate the actual record.
        existing = await _request_remote(
            target, request, method="GET", path=path, embedded_app=embedded_forge_app
        )
        _ensure_remote_success(existing)
        local_project = existing.json()
        if not isinstance(local_project, dict) or (
            str(local_project.get("id")),
            local_project.get("status"),
        ) != (str(project_id), "active"):
            raise HTTPException(409, "Project registration on the session host conflicts")
        return local_project

    @router.get("/projects")
    async def list_projects(
        request: Request,
        response: Response,
        principal: Principal = Depends(extract_principal),
    ) -> list[dict[str, Any]]:
        instances = await _visible_instances(service, principal)
        selected = request.query_params.get("instance_id")
        if selected:
            instances = [await _resolve_target_instance(service, principal, selected)]
        results = await asyncio.gather(
            *[
                _request_remote(
                    instance,
                    request,
                    method="GET",
                    path="/projects",
                    embedded_app=embedded_forge_app,
                )
                for instance in instances
            ],
            return_exceptions=True,
        )
        projects, unavailable = [], []
        successful = 0
        for instance, result in zip(instances, results, strict=True):
            if isinstance(result, Exception) or result.status_code >= 400:
                unavailable.append(instance.id)
                continue
            try:
                payload = result.json()
            except ValueError:
                unavailable.append(instance.id)
                continue
            if not isinstance(payload, list):
                unavailable.append(instance.id)
                continue
            successful += 1
            projects.extend(
                _with_instance(item, instance) for item in payload if isinstance(item, dict)
            )
        if instances and not successful:
            raise HTTPException(503, "No Forge host could load projects")
        if unavailable:
            response.headers["X-Forge-Unavailable-Instances"] = ",".join(unavailable)
        return projects

    @router.post("/projects", status_code=201)
    async def register_project(
        request: Request,
        body: dict[str, Any] = Body(...),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance = await _resolve_target_instance(service, principal, body.get("instance_id"))
        response = await _request_remote(
            instance,
            request,
            method="POST",
            path="/projects",
            json_body=_strip_instance_hints(body),
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        return _with_instance(response.json(), instance)

    async def _project_checkout_request(request, body, principal, path):
        instance = await _resolve_target_instance(
            service, principal, body.get("instance_id") or request.query_params.get("instance_id")
        )
        response = await _request_remote(
            instance,
            request,
            method="POST",
            path=path,
            json_body=_strip_instance_hints(body),
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        return _with_instance(response.json(), instance)

    @router.post("/projects/discover")
    async def discover_project_checkout(
        request: Request,
        body: dict[str, Any] = Body(...),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        return await _project_checkout_request(request, body, principal, "/projects/discover")

    @router.post("/projects/connect", status_code=201)
    async def connect_project_checkout(
        request: Request,
        body: dict[str, Any] = Body(...),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        return await _project_checkout_request(request, body, principal, "/projects/connect")

    if project_teams is not None:

        async def _resolve_forge(principal: Principal, instance_id: str) -> RegisteredInstance:
            return await _resolve_target_instance(service, principal, instance_id)

        async def _call_forge(
            instance: RegisteredInstance, request: Request, method: str, path: str
        ) -> httpx.Response:
            return await _request_remote(
                instance, request, method=method, path=path, embedded_app=embedded_forge_app
            )

        add_project_team_routes(
            router,
            project_teams,
            resolve=_resolve_forge,
            visible=lambda principal: _visible_instances(service, principal),
            call=_call_forge,
        )

    @router.get("/projects/{project_id}")
    @router.patch("/projects/{project_id}")
    @router.get("/projects/{project_id}/{operation:path}")
    @router.post("/projects/{project_id}/{operation:path}")
    @router.put("/projects/{project_id}/{operation:path}")
    @router.patch("/projects/{project_id}/{operation:path}")
    @router.delete("/projects/{project_id}/{operation:path}")
    async def project_operation(
        request: Request,
        project_id: UUID,
        operation: str = "",
        principal: Principal = Depends(extract_principal),
    ) -> Any:
        allowed = {
            ("GET", ""),
            ("PATCH", ""),
            ("GET", "context"),
            ("GET", "receipts"),
            ("POST", "receipts"),
            ("POST", "export"),
            ("GET", "members"),
            ("POST", "members"),
            ("GET", "member-candidates"),
            ("GET", "role"),
            ("GET", "team"),
            ("POST", "team/refresh"),
        }
        pieces = operation.split("/")
        is_ack = len(pieces) == 3 and pieces[0] == "receipts" and pieces[2] == "ack"
        if is_ack:
            try:
                UUID(pieces[1])
            except ValueError as exc:
                raise HTTPException(422, "Invalid receipt ID") from exc
        # One member: change their role or profile, or remove them.
        is_member = len(pieces) == 2 and pieces[0] == "members" and bool(pieces[1])
        known = (
            (request.method, operation) in allowed
            or (request.method == "POST" and is_ack)
            or (request.method in ("PATCH", "DELETE") and is_member)
            or _team_integration_operation(request.method, pieces)
            or _project_memory_operation(request.method, pieces)
        )
        if not known:
            raise HTTPException(404, "Unknown project operation")
        instance = await _resolve_target_instance(
            service,
            principal,
            request.query_params.get("instance_id"),
        )
        body = await request.body()
        try:
            document = json.loads(body) if body else None
        except ValueError as exc:
            raise HTTPException(422, "Project request must contain valid JSON") from exc
        if document is not None and not isinstance(document, dict):
            raise HTTPException(422, "Project request must be a JSON object")
        response = await _request_remote(
            instance,
            request,
            method=request.method,
            path=f"/projects/{project_id}" + (f"/{operation}" if operation else ""),
            params=_query_params(request),
            json_body=document,
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        if response.status_code == status.HTTP_204_NO_CONTENT:
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        payload = response.json()
        if not operation:
            return _with_instance(payload, instance)
        return JSONResponse(payload, status_code=response.status_code)

    @router.get("/sessions")
    async def list_sessions(
        request: Request,
        response: Response,
        scope: Literal["guild", "local"] = Query(
            default="guild", description="Guild aggregation, or only this server's embedded runtime"
        ),
        limit: int | None = Query(
            default=None, ge=1, description="Only the N sessions with the newest activity."
        ),
        principal: Principal = Depends(extract_principal),
    ) -> list[dict[str, Any]] | dict[str, Any]:
        started = time.perf_counter()
        if "changed_since" in request.query_params:
            return await _session_changes(request, response, scope, principal, started)
        if scope == "local":
            instance = await _local_session_instance(service, principal, request)
            result = await _request_remote(
                instance,
                request,
                method="GET",
                path="/sessions",
                params=_query_params(request),
                embedded_app=embedded_forge_app,
            )
            # Unlike best-effort guild aggregation, a failed local read must not
            # look like an empty successful list or fall through to remote nodes.
            _ensure_remote_success(result)
            try:
                payload = result.json()
            except ValueError as exc:
                raise HTTPException(502, "Local Forge sessions response is not JSON") from exc
            if not isinstance(payload, list) or any(not isinstance(item, dict) for item in payload):
                raise HTTPException(502, "Unexpected local Forge sessions response")
            response.headers["X-Forge-Session-Scope"] = "local"
            response.headers[FORGE_READ_MS_HEADER] = _read_ms(started)
            return [_with_instance(item, instance) for item in payload]
        selected = request.query_params.get("instance_id")
        instances = (
            [await _resolve_target_instance(service, principal, selected)]
            if selected
            else await _visible_instances(service, principal)
        )
        # A session credential only reads its own node, so that node's refusal (a
        # revoked token, a missing scope) is the answer, not a skipped host.
        strict = bool(selected) or _is_session_principal(principal)
        params = _query_params(request)
        results = await asyncio.gather(
            *[
                _request_remote(
                    instance,
                    request,
                    method="GET",
                    path="/sessions",
                    params=params,
                    embedded_app=embedded_forge_app,
                )
                for instance in instances
            ],
            return_exceptions=True,
        )

        merged: dict[str, dict[str, Any]] = {}
        for instance, result in zip(instances, results, strict=False):
            if isinstance(result, Exception):
                if strict:
                    if isinstance(result, HTTPException):
                        raise result
                    raise HTTPException(
                        status_code=502, detail="Selected Forge host is unavailable"
                    ) from result
                continue
            if result.status_code >= 400:
                if strict:
                    _ensure_remote_success(result)
                continue
            try:
                payload = result.json()
            except ValueError as exc:
                raise HTTPException(
                    status_code=502, detail="Invalid Forge session response"
                ) from exc
            if not isinstance(payload, list):
                if selected:
                    raise HTTPException(status_code=502, detail="Invalid Forge session response")
                continue
            for item in payload:
                if selected and (not isinstance(item, dict) or not item.get("id")):
                    raise HTTPException(status_code=502, detail="Invalid Forge session response")
                if not isinstance(item, dict):
                    continue
                merged[f"{instance.id}:{item.get('id') or ''}"] = _with_instance(item, instance)

        guild_failures: list[SourceFailure] = []
        if _is_session_principal(principal) and not selected:
            seen = {item.get("id") for item in merged.values()}
            others, guild_failures = await _guild_session_listing(
                request, principal, instances, params
            )
            for item in others:
                if item.get("id") and item["id"] not in seen:
                    seen.add(item["id"])
                    merged[f"{item.get('instance_id')}:{item['id']}"] = item
        sessions = [item for item in merged.values() if item.get("id")]
        if session_owners is not None and not selected:
            # Only a whole-Guild listing shows every holder of an id. An id two nodes
            # list is ambiguous: forgotten, and left to the full search.
            seen = Counter(str(item["id"]) for item in sessions)
            for session_id, count in seen.items():
                if count > 1:
                    session_owners.forget(session_id)
            session_owners.learn(
                (str(item["id"]), str(item.get("instance_id") or ""))
                for item in sessions
                if seen[str(item["id"])] == 1
            )
        sessions.sort(
            key=lambda item: _normalize_timestamp(
                item.get("last_active") or item.get("lastActive") or item.get("last_activity_at")
            ),
            reverse=True,
        )
        if limit is not None:
            # Each node already returned at most `limit`; keep the newest across nodes.
            sessions = sessions[:limit]
        if session_owners is not None:
            _with_parent_guild_ids(
                request,
                instances if not selected else await _visible_instances(service, principal),
                sessions,
            )
        if not selected:
            set_source_health_header(
                response, instance_source_failures(instances, results) + guild_failures
            )
        response.headers[FORGE_READ_MS_HEADER] = _read_ms(started)
        return sessions

    async def _session_changes(
        request: Request,
        response: Response,
        scope: str,
        principal: Principal,
        started: float,
    ) -> dict[str, Any]:
        """One host's ``changed_since`` read. A cursor belongs to one Forge's database."""
        selected = request.query_params.get("instance_id")
        if scope == "local":
            instance = await _local_session_instance(service, principal, request)
        elif selected:
            instance = await _resolve_target_instance(service, principal, selected)
        else:
            raise HTTPException(
                400, "changed_since reads one Forge: pass instance_id, or scope=local"
            )
        result = await _request_remote(
            instance,
            request,
            method="GET",
            path="/sessions",
            params=_query_params(request),
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(result)
        payload = _remote_json(result)
        if isinstance(payload, list):
            # A Forge from before changed_since answers with its whole inventory. That
            # is a complete answer; cursor 0 asks it for everything again next time.
            response.headers["X-Forge-Session-Changes"] = "full"
            payload = {
                "cursor": "0",
                "ids": [item.get("id") for item in payload if isinstance(item, dict)],
                "sessions": payload,
            }
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("cursor"), str)
            or not isinstance(payload.get("ids"), list)
            or not isinstance(payload.get("sessions"), list)
            or any(not isinstance(item, dict) or not item.get("id") for item in payload["sessions"])
            or any(not isinstance(item, str) or not item for item in payload["ids"])
        ):
            raise HTTPException(502, "Invalid Forge session changes response")
        sessions = [_with_instance(item, instance) for item in payload["sessions"]]
        if session_owners is not None:
            _with_parent_guild_ids(request, await _visible_instances(service, principal), sessions)
        if scope == "local":
            response.headers["X-Forge-Session-Scope"] = "local"
        response.headers[FORGE_READ_MS_HEADER] = _read_ms(started)
        return {"cursor": payload["cursor"], "ids": payload["ids"], "sessions": sessions}

    @router.get("/sessions/stream")
    async def stream_sessions(
        request: Request,
        scope: Literal["guild", "local"] = Query(default="guild"),
        principal: Principal = Depends(extract_principal),
    ) -> StreamingResponse:
        """Stream a selected/default host, or opt in to every visible Guild host.

        Remote reads deliberately omit all_instances so facade-to-facade
        connections never recursively fan out to each other's registries.
        Session credentials never get here: the stream is not on their allow-list.
        """
        selected = request.query_params.get("instance_id")
        fleet = (
            scope != "local"
            and request.query_params.get("all_instances") == "true"
            and not selected
        )
        instances = (
            [await _local_session_instance(service, principal, request)]
            if scope == "local"
            else await _visible_instances(service, principal)
            if fleet
            else [await _resolve_target_instance(service, principal, selected)]
        )
        headers = _forward_headers(request)
        # The embedded Forge's principal-scoped stream, never its raw broadcaster:
        # a subscriber only receives events for sessions it may list.
        local_stream = getattr(
            getattr(embedded_forge_app, "state", None), "session_event_stream", None
        )
        if not fleet and _uses_embedded_transport(instances[0]) and local_stream is None:
            raise HTTPException(status_code=503, detail="Session event stream unavailable")
        if local_stream is not None and any(map(_uses_embedded_transport, instances)):
            try:
                local_stream.authorize(principal)
            except PermissionError as exc:
                raise HTTPException(status_code=401, detail=str(exc)) from exc

        async def events(instance: RegisteredInstance) -> Any:
            if _uses_embedded_transport(instance):
                if local_stream is None:
                    raise RuntimeError("Session event stream unavailable")
                async for event in local_stream.subscribe(principal):
                    # Notifications are the owner's (or an admin's) only.
                    if not _event_visible(event.type.value, event.data, principal):
                        continue
                    yield event.type.value, _tag_event(event.type.value, event.data, instance)
            else:
                url = build_remote_url(instance.base_url, "/api/v1/forge", "/sessions/stream")
                # A GuildTransportError here (policy refusal or pin mismatch)
                # is not caught specially: it propagates to merge_events'
                # own per-source Exception handler, which already logs and
                # retries this source exactly like any other stream failure.
                client = await build_guild_httpx_client(
                    instance,
                    dial_url=instance.base_url,
                    timeout_seconds=forge_stream_remote_timeout_seconds,
                    connect_timeout_seconds=forge_stream_remote_connect_timeout_seconds,
                )
                async for name, payload in remote_events(client, url, headers):
                    # The node filters too; re-check so an older node cannot leak
                    # another owner's notification through the fleet stream.
                    if not _event_visible(name, payload, principal):
                        continue
                    yield name, _tag_event(name, payload, instance)

        return StreamingResponse(
            merge_events(
                {instance.id: lambda item=instance: events(item) for instance in instances},
                retry_seconds=forge_stream_retry_seconds,
                keepalive_seconds=forge_stream_keepalive_seconds,
                queue_maxsize=forge_stream_queue_maxsize,
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                "X-Forge-Session-Scope": scope,
            },
        )

    @router.get("/sessions/{session_id}")
    async def get_session(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        _, payload = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
        )
        return payload

    @router.get("/sessions/{session_id}/room")
    async def get_session_room(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        """The room view of a session, for a person who shares it without owning it.

        A project member or invitee is refused ``GET /sessions/{id}`` by the node that
        holds the session, so the owner lookup behind it never finds the node. This
        looks for the session through its room view, which the node grants to every
        participant (and to the owner), and names the node that answers.
        """
        _, payload = await _find_runtime_owner(
            service,
            principal,
            request,
            f"/sessions/{session_id}/room",
            f"Session not found: {session_id}",
            embedded_app=embedded_forge_app,
            local_scope=_local_session_scope(request),
        )
        return payload

    async def _place_launch(
        request: Request, principal: Principal, body: dict[str, Any]
    ) -> tuple[RegisteredInstance, dict[str, Any]]:
        """The Forge a launch request targets, and the body with its host selector applied.

        The target comes from ``instance_id`` or ``target_tags``/``target_match`` in the
        body, as for a session; tags that the Forge's own tags do not satisfy become the
        ``workload_config.host_selector`` the Forge must still satisfy with a host.
        """
        requested_instance_id = body.get("instance_id") or body.get("instanceId")
        target_tags = body.get("target_tags") or body.get("targetTags")
        target_match = body.get("target_match") or body.get("targetMatch") or "all"
        tags = list(target_tags) if target_tags else None
        if tags:
            _refuse_caller_host_selector(body)
        elif not requested_instance_id and (selector := _host_selector_tags(body)):
            instance = await _instance_for_host_selector(
                service,
                principal,
                *selector,
                request=request,
                embedded_app=embedded_forge_app,
            )
            return instance, body
        instance = await _resolve_target_instance(
            service,
            principal,
            str(requested_instance_id) if requested_instance_id else None,
            tags=tags,
            match=str(target_match),
            request=request,
            embedded_app=embedded_forge_app,
        )
        host_selector = _host_selector_for(instance, tags, str(target_match))
        if host_selector is not None:
            body = _with_host_selector(body, host_selector)
        return instance, body

    @router.post("/sessions", status_code=status.HTTP_201_CREATED)
    async def create_session(
        request: Request,
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance, body = await _place_launch(request, principal, body)
        await _sync_persona_to_instance(
            instance,
            request,
            principal,
            body.get("persona_name") or body.get("personaName"),
            embedded_app=embedded_forge_app,
        )
        coordination = body.get("coordination")
        if isinstance(coordination, dict) and coordination.get("project_id"):
            body = {
                **body,
                "coordination": {
                    **coordination,
                    **(
                        {
                            "parent": await _normalize_parent(
                                request, principal, coordination["parent"], instance
                            )
                        }
                        if coordination.get("parent")
                        else {}
                    ),
                },
            }
            await _ensure_project_on_instance(
                request,
                principal,
                str(coordination["project_id"]),
                instance,
                hint=body.get("project_instance_id") or None,
            )
            body.pop("project_instance_id", None)
        response = await _request_remote(
            instance,
            request,
            method="POST",
            path="/sessions",
            json_body=_strip_instance_hints(body),
            # The in-process Forge records a creating session's node (LEX-1910).
            extra_headers=(
                {SENDER_NODE_HEADER: instance.name} if _uses_embedded_transport(instance) else None
            ),
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        if not isinstance(payload, dict):
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Unexpected response from target Volundr instance",
            )
        return _with_instance(payload, instance)

    @router.post("/teams", status_code=status.HTTP_201_CREATED)
    async def create_team(
        request: Request,
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        """Start a team on the Forge the request targets (``instance_id`` or ``target_tags``).

        A team is one unit on one Forge, so the root and every member are created there:
        each member's persona is materialised on the target first, and the root and every
        member come back marked with the instance that holds them.
        """
        instance, body = await _place_launch(request, principal, body)
        members = body.get("members")
        for member in members if isinstance(members, list) else []:
            if not isinstance(member, dict):
                continue
            await _sync_persona_to_instance(
                instance,
                request,
                principal,
                member.get("persona_name") or member.get("personaName"),
                embedded_app=embedded_forge_app,
            )
        response = await _request_remote(
            instance,
            request,
            method="POST",
            path="/teams",
            json_body=_strip_instance_hints(body),
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = _remote_json(response)
        root = payload.get("session") if isinstance(payload, dict) else None
        started = payload.get("members") if isinstance(payload, dict) else None
        if (
            not isinstance(root, dict)
            or not isinstance(started, list)
            or not all(isinstance(member, dict) for member in started)
        ):
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Unexpected team response from target Volundr instance",
            )
        return {
            **payload,
            "session": _with_instance(root, instance),
            "members": [_with_instance(member, instance) for member in started],
        }

    @router.get("/participant-candidates")
    async def participant_candidates(
        request: Request,
        q: str = Query(""),
        instance_id: str | None = Query(default=None),
        principal: Principal = Depends(extract_principal),
    ) -> list[Any]:
        """People of the caller's org who could be invited, before any session exists.

        Answered by the targeted Forge (the default one without ``instance_id``): it holds
        the org's people, so a team can invite them before it is started.
        """
        instance = await _resolve_target_instance(service, principal, instance_id)
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path="/participant-candidates",
            params=[("q", q)],
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = _remote_json(response)
        if not isinstance(payload, list):
            raise HTTPException(502, "Unexpected Forge response from /participant-candidates")
        return payload

    @router.post("/repos/prs", status_code=status.HTTP_201_CREATED)
    async def create_pull_request(
        request: Request,
        body: dict[str, Any] = Body(...),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        """Open a pull request from a session on the Forge that owns it.

        The PR is built from that instance's session branch and chronicle, so
        only the owning instance can serve it. Reading, merging and CI status
        of PRs need no session and live at ``/api/v1/niuu/repos/prs``.
        """
        raw_session_id = body.get("session_id")
        try:
            session_id = str(UUID(str(raw_session_id)))
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"create_pr needs the UUID of a Forge session, got {raw_session_id!r}",
            ) from exc
        owner, _ = await _find_runtime_owner(
            service,
            principal,
            request,
            f"/sessions/{session_id}",
            (
                f"Session {session_id} is not owned by any Forge instance visible to you; "
                "create_pr needs the id of an existing session that has a repository"
            ),
            embedded_app=embedded_forge_app,
            local_scope=_local_session_scope(request),
        )
        response = await _request_remote(
            owner,
            request,
            method="POST",
            path="/repos/prs",
            json_body=_strip_instance_hints(body),
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        return _with_instance(response.json(), owner, rebase_chat_endpoint=False)

    @router.get("/stats")
    async def get_stats(
        request: Request,
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        selected = request.query_params.get("instance_id")
        if selected:
            instance = await _resolve_target_instance(service, principal, selected)
            response = await _request_remote(
                instance,
                request,
                method="GET",
                path="/stats",
                embedded_app=embedded_forge_app,
            )
            _ensure_remote_success(response)
            payload = response.json()
            if not isinstance(payload, dict):
                raise HTTPException(status_code=502, detail="Unexpected Forge metrics response")
            return _with_instance(payload, instance, rebase_chat_endpoint=False)
        instances = await _visible_instances(service, principal)
        results = await asyncio.gather(
            *[
                _request_remote(
                    instance,
                    request,
                    method="GET",
                    path="/stats",
                    embedded_app=embedded_forge_app,
                )
                for instance in instances
            ],
            return_exceptions=True,
        )

        payloads = [
            result.json()
            for result in results
            if not isinstance(result, Exception)
            and result.status_code < 400
            and isinstance(result.json(), dict)
        ]

        def _sum_int(snake_key: str, camel_key: str) -> int:
            return sum(int(item.get(snake_key) or item.get(camel_key) or 0) for item in payloads)

        def _sum_float(snake_key: str, camel_key: str) -> float:
            return sum(float(item.get(snake_key) or item.get(camel_key) or 0) for item in payloads)

        return {
            "active_sessions": _sum_int("active_sessions", "activeSessions"),
            "total_sessions": _sum_int("total_sessions", "totalSessions"),
            "sessions_today": _sum_int("sessions_today", "sessionsToday"),
            "tokens_today": _sum_int("tokens_today", "tokensToday"),
            "local_tokens": _sum_int("local_tokens", "localTokens"),
            "cloud_tokens": _sum_int("cloud_tokens", "cloudTokens"),
            "cost_today": _sum_float("cost_today", "costToday"),
            "sparklines": _merge_sparklines(payloads),
        }

    @router.get("/cluster/resources")
    async def get_cluster_resources(
        request: Request,
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        selected = request.query_params.get("instance_id")
        if selected:
            instance = await _resolve_target_instance(service, principal, selected)
            response = await _request_remote(
                instance,
                request,
                method="GET",
                path="/resources",
                remote_prefix="/api/v1/volundr",
                embedded_app=embedded_forge_app,
            )
            _ensure_remote_success(response)
            payload = response.json()
            if not isinstance(payload, dict):
                raise HTTPException(status_code=502, detail="Unexpected Forge resources response")
            return _merge_cluster_resources([payload], [instance])
        instances = await _visible_instances(service, principal)
        results = await asyncio.gather(
            *[
                _request_remote(
                    instance,
                    request,
                    method="GET",
                    path="/resources",
                    remote_prefix="/api/v1/volundr",
                    embedded_app=embedded_forge_app,
                )
                for instance in instances
            ],
            return_exceptions=True,
        )
        payload_instances: list[RegisteredInstance] = []
        payloads: list[dict[str, Any]] = []
        for instance, result in zip(instances, results, strict=False):
            if isinstance(result, Exception) or result.status_code >= 400:
                continue
            payload = result.json()
            if isinstance(payload, dict):
                payload_instances.append(instance)
                payloads.append(payload)
        return _merge_cluster_resources(payloads, payload_instances)

    @router.get("/mcp-servers")
    async def list_mcp_servers(
        request: Request,
        instance_id: str | None = Query(default=None),
        target_tags: list[str] | None = Query(default=None),
        target_match: str = Query(default="all"),
        principal: Principal = Depends(extract_principal),
    ) -> list[dict[str, Any]]:
        instance = await _resolve_target_instance(
            service,
            principal,
            instance_id,
            tags=target_tags,
            match=target_match,
        )
        response = await _request_remote(
            instance,
            request,
            method="GET",
            remote_prefix="/api/v1/credentials",
            path="/mcp-servers",
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        if not isinstance(payload, list):
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Unexpected MCP server response from target Volundr instance",
            )
        return [item for item in payload if isinstance(item, dict)]

    @router.get("/mcp-servers/{server_name}")
    async def get_mcp_server(
        request: Request,
        server_name: str = Path(description="MCP server name to retrieve"),
        instance_id: str | None = Query(default=None),
        target_tags: list[str] | None = Query(default=None),
        target_match: str = Query(default="all"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance = await _resolve_target_instance(
            service,
            principal,
            instance_id,
            tags=target_tags,
            match=target_match,
        )
        response = await _request_remote(
            instance,
            request,
            method="GET",
            remote_prefix="/api/v1/credentials",
            path=f"/mcp-servers/{server_name}",
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        if not isinstance(payload, dict):
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Unexpected MCP server response from target Volundr instance",
            )
        return payload

    @router.post("/sessions/archive-stopped")
    async def archive_stopped_sessions(
        request: Request,
        principal: Principal = Depends(extract_principal),
    ) -> list[str]:
        instances = await _visible_instances(service, principal)
        results = await asyncio.gather(
            *[
                _request_remote(
                    instance,
                    request,
                    method="POST",
                    path="/sessions/archive-stopped",
                    embedded_app=embedded_forge_app,
                )
                for instance in instances
            ],
            return_exceptions=True,
        )
        archived: list[str] = []
        for result in results:
            if isinstance(result, Exception) or result.status_code >= 400:
                continue
            payload = result.json()
            if isinstance(payload, list):
                archived.extend(str(item) for item in payload)
        return archived

    async def _mcp_target(request: Request, principal: Principal) -> RegisteredInstance:
        """The node whose MCP endpoint serves this request: named, else the local one."""
        selected = request.query_params.get("instance_id")
        if selected:
            return await _resolve_target_instance(service, principal, selected)
        local = _local_only(await _visible_instances(service, principal))
        if len(local) == 1:
            return local[0]
        return await _resolve_target_instance(service, principal, None)

    @router.post("/mcp")
    async def forge_mcp(
        request: Request,
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """The Forge-hosted MCP (Streamable HTTP) of the local node, or ``?instance_id=``.

        The body and the MCP transport headers pass through unchanged; the node
        validates Origin, negotiates the protocol and authorizes every tool call.
        A Forge session token only reaches its own (local) node.
        """
        instance = await _mcp_target(request, principal)
        passthrough = {
            name: value
            for name in ("content-type", "accept", "origin", "mcp-protocol-version")
            if (value := request.headers.get(name)) is not None
        }
        upstream = await _request_remote(
            instance,
            request,
            method="POST",
            path=MCP_PATH,
            content_body=await request.body(),
            params=_forward_params(request, drop=_FLEET_SELECTORS),
            extra_headers=passthrough,
            embedded_app=embedded_forge_app,
        )
        return Response(
            content=upstream.content,
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type"),
        )

    @router.api_route("/mcp", methods=["GET", "DELETE"], include_in_schema=False)
    async def forge_mcp_not_offered() -> Response:
        """The endpoint is stateless and offers no server stream (MCP JSON mode)."""
        return Response(status_code=status.HTTP_405_METHOD_NOT_ALLOWED, headers={"Allow": "POST"})

    @router.get("/health")
    async def get_forge_health(
        request: Request,
        instance_id: str | None = Query(default=None),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        """The node's Forge health, including presented-file usage against its quota
        (LEX-1514), from the local node or the one named by ``instance_id``."""
        instance = (
            await _local_session_instance(service, principal, request)
            if _local_session_scope(request)
            else await _resolve_target_instance(service, principal, instance_id)
        )
        response = await _request_remote(
            instance, request, method="GET", path="/health", embedded_app=embedded_forge_app
        )
        _ensure_remote_success(response)
        payload = response.json()
        return _with_instance(payload, instance) if isinstance(payload, dict) else {}

    @router.get("/feature-flags")
    async def get_feature_flags(
        request: Request,
        instance_id: str | None = Query(default=None),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance = (
            await _local_session_instance(service, principal, request)
            if _local_session_scope(request)
            else await _resolve_target_instance(service, principal, instance_id)
        )
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path="/feature-flags",
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        flags = dict(payload) if isinstance(payload, dict) else {}
        # Advertise this facade's public surface, not routes that exist only on
        # its embedded service. Clients can avoid expected 404s and keep the
        # existing Bifrost model fallback.
        node_capabilities = flags.get("capabilities")
        node_capabilities = node_capabilities if isinstance(node_capabilities, dict) else {}
        push_capabilities = await _push_gateway_capabilities(
            request, principal, instance, node_capabilities
        )
        flags["capabilities"] = {
            "models": False,
            "chronicles": False,
            "session_chronicle": False,
            "session_events": False,
            "message_delivery": True,
            "native_history_import": True,
            "local_session_scope": True,
            "notifications": True,
            # Forwarded reads: true only when the node behind this facade serves them.
            "voice_conversation": node_capabilities.get("voice_conversation") is True,
            "summary_sessions": node_capabilities.get("summary_sessions") is True,
            # Typed push registrations (Live Activity, widget, voip): POST /devices sends
            # them on to the Guild's push gateway node, so its flags are the ones that hold.
            "push_installs": push_capabilities.get("push_installs") is True,
            "push_voip": push_capabilities.get("push_voip") is True,
            # LEX-2110: POST /sessions/{id}/files/resolve, when the node serves it.
            "resolve_path": node_capabilities.get("resolve_path") is True,
            "present_by_path": node_capabilities.get("resolve_path") is True,
            # LEX-3033: POST /sessions/{id}/open-url/{request_id}/result, when the node
            # serves it (this facade relays it to the owning node).
            "open_url": node_capabilities.get("open_url") is True,
        }
        return flags

    @router.get("/settings/live-preview")
    async def get_live_preview_settings(
        request: Request,
        instance_id: str | None = Query(default=None),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        """Where previews of the node's sessions open: each Forge has its own preview domain."""
        instance = await _resolve_target_instance(service, principal, instance_id)
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path="/settings/live-preview",
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        return response.json()

    async def _team_oauth_on_this_node(
        request: Request, method: str, path: str, headers: dict[str, str]
    ) -> Response:
        """Forward a team app install to this node's own Forge, where its state lives.

        The install starts and returns on the same Forge (the browser's callback carries
        no identity to route by), so a node without an embedded Forge refuses it.
        """
        if embedded_forge_app is None:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=(
                    "Team installs run on the Forge that holds the project; this node has "
                    "no Forge of its own; name the project's Forge with instance_id"
                ),
            )
        transport = httpx.ASGITransport(app=embedded_forge_app)
        # A fixed in-process address; the browser's scheme and Host travel along so Forge
        # builds the provider's redirect back to the browser's origin, not to this hop.
        base = (
            "https://embedded.local" if request.url.scheme == "https" else "http://embedded.local"
        )
        async with httpx.AsyncClient(transport=transport, base_url=base) as c:
            upstream = await c.request(
                method,
                f"/api/v1/forge{path}",
                params=_query_params(request),
                content=await request.body(),
                headers={
                    **headers,
                    "host": request.headers.get("host", "embedded.local"),
                    "content-type": request.headers.get("content-type", ""),
                },
            )
        return Response(
            content=upstream.content,
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type"),
        )

    @router.post("/integrations/oauth/authorize-team")
    async def authorize_team_install(
        request: Request, principal: Principal = Depends(extract_principal)
    ) -> Response:
        """Start a project team's app install (project owners only, checked by Forge).

        The integration travels in the body, so the forwarded path is a constant. With
        ``instance_id`` it starts on that Forge, where the provider then comes back to, at
        the Forge's own ``oauth.redirect_base_url``.
        """
        instance_id = request.query_params.get("instance_id")
        if instance_id:
            instance = await _resolve_target_instance(service, principal, instance_id)
            if not _uses_embedded_transport(instance):
                response = await _request_remote(
                    instance,
                    request,
                    method="POST",
                    path="/integrations/oauth/authorize-team",
                    content_body=await request.body(),
                    extra_headers={"content-type": "application/json"},
                )
                return Response(
                    content=response.content,
                    status_code=response.status_code,
                    media_type=response.headers.get("content-type"),
                )
        return await _team_oauth_on_this_node(
            request, "POST", "/integrations/oauth/authorize-team", _forward_local_headers(request)
        )

    @router.get("/integrations/oauth/callback")
    async def team_install_callback(request: Request) -> Response:
        """The provider's redirect back from a team install; Forge checks the state."""
        return await _team_oauth_on_this_node(request, "GET", "/integrations/oauth/callback", {})

    @router.get("/session-runtimes")
    async def get_session_runtimes(
        request: Request,
        instance_id: str | None = Query(default=None),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        """What a launch on the node may run as: each Forge offers its own runtimes."""
        instance = await _resolve_target_instance(service, principal, instance_id)
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path="/session-runtimes",
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        return response.json()

    async def _proxy_compute_hosts(
        request: Request,
        principal: Principal,
        instance_id: str | None,
        *,
        method: str,
        path: str,
    ) -> Response:
        """Pass one compute-host call to one Forge, answer and status untouched.

        Which Forge the caller may address is the node's visibility
        (``_resolve_target_instance``); what they may do there is the Forge's own: the
        list is open to anyone who reaches it, every change needs ``volundr:admin``, and
        4xx bodies pass through so the console shows the Forge's own reason.
        """
        instance = await _resolve_target_instance(service, principal, instance_id)
        body = await request.body()
        content_type = request.headers.get("content-type")
        response = await _request_remote(
            instance,
            request,
            method=method,
            path=path,
            content_body=body or None,
            params=_forward_params(request, drop=_FLEET_SELECTORS),
            extra_headers={"content-type": content_type} if content_type and body else None,
            embedded_app=embedded_forge_app,
        )
        forwarded_headers = {
            name: response.headers[name]
            for name in ("content-type", "retry-after", "www-authenticate")
            if name in response.headers
        }
        return Response(
            content=response.content,
            status_code=response.status_code,
            headers=forwarded_headers,
        )

    @router.get("/compute/hosts")
    async def list_compute_hosts(
        request: Request,
        instance_id: str | None = Query(default=None),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """The Forge's registered hosts and pool summary, for anyone who can see the node.

        A caller who may manage hosts also gets the connectors, runtimes and pairing codes;
        ``can_manage`` says which view this is.
        """
        return await _proxy_compute_hosts(
            request, principal, instance_id, method="GET", path="/compute/hosts"
        )

    @router.post("/compute/hosts/pairing-codes")
    async def create_compute_host_pairing_code(
        request: Request,
        instance_id: str | None = Query(default=None),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        return await _proxy_compute_hosts(
            request, principal, instance_id, method="POST", path="/compute/hosts/pairing-codes"
        )

    @router.delete("/compute/hosts/pairing-codes/{code_id}")
    async def revoke_compute_host_pairing_code(
        request: Request,
        code_id: UUID,
        instance_id: str | None = Query(default=None),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        return await _proxy_compute_hosts(
            request,
            principal,
            instance_id,
            method="DELETE",
            path=f"/compute/hosts/pairing-codes/{code_id}",
        )

    @router.patch("/compute/hosts/{host_id}")
    async def update_compute_host(
        request: Request,
        host_id: UUID,
        instance_id: str | None = Query(default=None),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        return await _proxy_compute_hosts(
            request, principal, instance_id, method="PATCH", path=f"/compute/hosts/{host_id}"
        )

    @router.delete("/compute/hosts/{host_id}")
    async def remove_compute_host(
        request: Request,
        host_id: UUID,
        instance_id: str | None = Query(default=None),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        return await _proxy_compute_hosts(
            request, principal, instance_id, method="DELETE", path=f"/compute/hosts/{host_id}"
        )

    @router.post("/compute/hosts/{host_id}/{action}")
    async def act_on_compute_host(
        request: Request,
        host_id: UUID,
        action: Literal["drain", "resume", "check", "reprepare"],
        instance_id: str | None = Query(default=None),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """Drain, resume, check or re-prepare one host (the Forge answers 409 for a wrong
        state)."""
        return await _proxy_compute_hosts(
            request,
            principal,
            instance_id,
            method="POST",
            path=f"/compute/hosts/{host_id}/{action}",
        )

    async def _push_gateway_capabilities(
        request: Request,
        principal: Principal,
        read: RegisteredInstance,
        read_capabilities: dict[str, Any],
    ) -> dict[str, Any]:
        """The capabilities of the node ``POST /devices`` sends typed tokens to: the one
        the registry marks as the Guild's push gateway. None (or several): no typed push."""
        gateways = [
            instance
            for instance in await _visible_instances(service, principal)
            if (instance.config or {}).get(PUSH_GATEWAY_CONFIG_KEY) is True
        ]
        if len(gateways) != 1:
            return {}
        [gateway] = gateways
        if gateway.id == read.id:
            return read_capabilities
        try:
            response = await _request_remote(
                gateway,
                request,
                method="GET",
                path="/feature-flags",
                embedded_app=embedded_forge_app,
                timeout=10.0,
            )
        except (HTTPException, httpx.HTTPError):
            return {}
        if response.status_code >= status.HTTP_400_BAD_REQUEST:
            return {}
        try:
            payload = response.json()
        except ValueError:
            return {}
        capabilities = payload.get("capabilities") if isinstance(payload, dict) else None
        return capabilities if isinstance(capabilities, dict) else {}

    # -- Guild discovery -------------------------------------------------------

    @router.get("/guild")
    async def get_guild(
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        """The Guild a client reached through this facade.

        Same shape as a Forge node's ``GET /api/v1/forge/guild``. The instance is the
        one this host's own ``guild:`` names (a joined host), else the node the facade
        targets by default here (its embedded Forge, else the registry default), else
        null.
        """
        if guild_membership is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, "This host is not configured as part of a Guild"
            )
        if guild_membership.instance is not None:
            return guild_membership.wire()
        visible = await _visible_instances(service, principal)
        default = next(
            (instance for instance in visible if _uses_embedded_transport(instance)),
            next((instance for instance in visible if instance.is_default), None),
        )
        if default is None:
            return guild_membership.wire()
        return GuildMembership(
            guild_url=guild_membership.guild_url,
            instance=GuildInstance(id=default.id, name=default.name, slug=default.slug),
            projects_url=guild_membership.projects_url,
        ).wire()

    # -- Notifications (contract §6) -------------------------------------------

    async def _notification_target(request: Request, principal: Principal) -> RegisteredInstance:
        """The selected instance, or the default (local) one."""
        if _local_session_scope(request):
            return await _local_session_instance(service, principal, request)
        return await _resolve_target_instance(
            service, principal, request.query_params.get("instance_id")
        )

    async def _fan_out(
        instances: list[RegisteredInstance],
        request: Request,
        *,
        method: str,
        path: str,
        params_for: Any,
        json_for: Any = None,
    ) -> tuple[dict[str, httpx.Response], set[str]]:
        async def call(instance: RegisteredInstance) -> httpx.Response:
            return await _request_remote(
                instance,
                request,
                method=method,
                path=path,
                params=params_for(instance),
                json_body=json_for(instance) if json_for else None,
                embedded_app=embedded_forge_app,
            )

        results = await asyncio.gather(*(call(i) for i in instances), return_exceptions=True)
        responses: dict[str, httpx.Response] = {}
        unavailable: set[str] = set()
        for instance, result in zip(instances, results, strict=True):
            if isinstance(result, Exception):
                unavailable.add(instance.id)
                continue
            if isinstance(result, BaseException):
                raise result
            responses[instance.id] = result
        return responses, unavailable

    async def _proxy_to(
        instance: RegisteredInstance,
        request: Request,
        *,
        method: str,
        path: str,
        body: Any = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        response = await _request_remote(
            instance,
            request,
            method=method,
            path=path,
            params=_forward_params(request, drop=_FLEET_SELECTORS),
            json_body=body,
            embedded_app=embedded_forge_app,
            **({"timeout": timeout} if timeout is not None else {}),
        )
        _ensure_remote_success(response)
        return response

    async def _feed_instances(request: Request, principal: Principal) -> list[RegisteredInstance]:
        """The nodes whose feeds a caller reads: those it sees, or every Forge node for
        the push gateway's delivery credential (it pushes for every owner and org)."""
        if is_notification_delivery_token(_bearer_token(request)):
            return await service.list_for_delivery(kind=InstanceKind.VOLUNDR)
        return await _visible_instances(service, principal)

    @router.get(
        "/notifications",
        dependencies=[
            Depends(require_scope(FORGE_SESSION_READ_SCOPE, NOTIFICATION_DELIVERY_SCOPE))
        ],
    )
    async def list_notifications(
        request: Request,
        response: Response,
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        """One node's feed, or with ``all_instances=true`` every visible node's feed
        merged newest first with opaque per-node cursors."""
        if not _fleet_request(request):
            instance = await _notification_target(request, principal)
            remote = await _proxy_to(instance, request, method="GET", path="/notifications")
            payload = _remote_json(remote)
            if not isinstance(payload, dict):
                raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Unexpected Forge feed response")
            payload["items"] = _tag_notifications(payload.get("items"), instance)
            payload["instance_id"] = instance.id
            return payload

        query = request.query_params
        try:
            before = decode_cursor(query["before"]) if "before" in query else None
            after = decode_cursor(query["after"]) if "after" in query else None
        except CursorError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
        if before is not None and after is not None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, "Use either before or after, not both"
            )
        limit = _optional_limit(query.get("limit"))
        visible = await _feed_instances(request, principal)
        # A cursor names the nodes it continues: a node missing from a before-cursor
        # has no older rows left, and one missing from an after-cursor is not being
        # gap-filled (a client that wants a node from the start sends it with seq 0).
        cursor = before if before is not None else after
        instances = [i for i in visible if i.id in cursor] if cursor is not None else visible
        base = _forward_params(request, drop=_FLEET_SELECTORS | {"before", "after"})

        def params_for(instance: RegisteredInstance) -> list[tuple[str, str]]:
            if before is not None and before.get(instance.id) is not None:
                return [*base, ("before", str(before[instance.id]))]
            if after is not None:
                return [*base, ("after", str(after.get(instance.id) or 0))]
            return base

        # A node without the feed (an older Forge, Spark) is remembered and not asked again
        # until feedless_recheck_seconds pass; it has no notifications (LEX-1738).
        asked, feedless, now = _split_feedless("/notifications", instances)
        responses, unavailable = await _fan_out(
            asked, request, method="GET", path="/notifications", params_for=params_for
        )
        pages: dict[str, InstancePage] = {}
        for instance in asked:
            result = responses.get(instance.id)
            if result is None:
                continue
            if _is_client_error(result):
                _ensure_remote_success(result)
            if _route_is_missing(result):
                feedless.add(instance.id)
                _remember_feedless("/notifications", instance.id, now)
                continue
            page = _instance_page(result, instance) if result.status_code < 400 else None
            if page is None:
                unavailable.add(instance.id)
                continue
            pages[instance.id] = page
        if instances and not pages and not unavailable and feedless:
            raise _no_feed_anywhere(feedless)
        if instances and not pages:
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY, "No Forge instance answered the notification feed"
            )
        _set_unavailable(response, unavailable)
        if feedless:
            response.headers[FEEDLESS_INSTANCES_HEADER] = ",".join(sorted(feedless))
        # A feedless node keeps its cursor position, so it is read once it has a feed.
        kept = unavailable | feedless
        merged = (
            merge_after(pages, previous=after, unavailable=kept)
            if after is not None
            else merge_newest(pages, previous=before or {}, unavailable=kept, limit=limit)
        )
        return {
            "items": merged.items,
            "next_before": encode_cursor(merged.next_before) if merged.next_before else None,
            "next_after": encode_cursor(merged.next_after),
            # Seqs are per node: the fleet-wide values live under ``instances``.
            "head_seq": None,
            "read_through_seq": None,
            "unread_count": sum(page.unread_count for page in pages.values()),
            "instances": merged.summaries,
        }

    @router.get("/notifications/read-state")
    async def get_notification_read_state(
        request: Request,
        response: Response,
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        if not _fleet_request(request):
            instance = await _notification_target(request, principal)
            remote = await _proxy_to(
                instance, request, method="GET", path="/notifications/read-state"
            )
            payload = _remote_json(remote)
            return {**payload, "instance_id": instance.id} if isinstance(payload, dict) else {}
        instances = await _visible_instances(service, principal)
        base = _forward_params(request, drop=_FLEET_SELECTORS)
        # A node without the feed has no read state either (an older Forge, Spark).
        asked, feedless, now = _split_feedless("/notifications/read-state", instances)
        responses, unavailable = await _fan_out(
            asked,
            request,
            method="GET",
            path="/notifications/read-state",
            params_for=lambda _instance: base,
        )
        states: dict[str, Any] = {}
        for instance_id, result in responses.items():
            if _is_client_error(result):
                _ensure_remote_success(result)
            if _route_is_missing(result):
                _remember_feedless("/notifications/read-state", instance_id, now)
                feedless.add(instance_id)
                continue
            payload = _remote_json(result) if result.status_code < 400 else None
            if not isinstance(payload, dict) or type(payload.get("unread_count")) is not int:
                unavailable.add(instance_id)
                continue
            states[instance_id] = payload
        if instances and not states and not unavailable and feedless:
            raise _no_feed_anywhere(feedless)
        if instances and not states:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "No Forge instance answered")
        _set_unavailable(response, unavailable)
        if feedless:
            response.headers[FEEDLESS_INSTANCES_HEADER] = ",".join(sorted(feedless))
        return {
            "unread_count": sum(state["unread_count"] for state in states.values()),
            "instances": states,
        }

    @router.get("/bookmarks")
    async def list_bookmarks(
        request: Request,
        response: Response,
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        """The caller's message bookmarks, newest first (LEX-3516).

        One node's list, or with ``all_instances=true`` every visible node's merged
        newest first (``forge_bookmark_feed``). Paged with ``limit`` and the opaque
        ``before`` cursor from ``next_before``. Only ``limit`` and ``before`` reach a
        node. A node that fails, does not answer, answers malformed or names no reader is
        listed in ``unavailable`` and asked again on the next page; one that acted as
        someone else is listed there too but not asked again; a node without the
        bookmark routes (an older Forge) is listed in ``unsupported``. Paging ends
        (``next_before`` null) when only unanswering nodes are left. Never a 5xx.

        ```
        curl -H "Authorization: Bearer $TOKEN" \\
          "$NIUU/api/v1/forge/bookmarks?all_instances=true&limit=50"
        ```
        """
        _asserted_reader_matches(request, principal)
        query = request.query_params
        limit = _optional_limit(query.get("limit"))
        if limit is not None and limit >= BIGINT_MAX:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, f"limit must be below {BIGINT_MAX}"
            )
        limit_param = [("limit", str(limit))] if limit is not None else []
        if not _fleet_request(request):
            instance = await _notification_target(request, principal)
            before = None
            if "before" in query:
                try:
                    before = BookmarkCursor.parse(query["before"])
                except BookmarkCursorError as exc:
                    raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
            params = [*limit_param, *([("before", before.token())] if before else [])]
            remote = await _bookmark_request(
                instance, request, principal, method="GET", path="/bookmarks", params=params
            )
            _ensure_remote_success(remote)
            _require_reader(remote, principal, instance)
            payload = _remote_json(remote)
            try:
                page = parse_node_page(payload, limit=limit, before=before)
            except NodePageError as exc:
                raise HTTPException(
                    status.HTTP_502_BAD_GATEWAY, f"Unexpected Forge bookmark response: {exc}"
                ) from exc
            return _relayed(
                response,
                principal,
                {
                    "items": [_with_instance(item, instance) for _, item in page.items],
                    "next_before": page.next_before.token() if page.next_before else None,
                    "instance_id": instance.id,
                },
            )
        try:
            before_cursor = decode_fleet_cursor(query["before"]) if "before" in query else None
        except FleetCursorError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
        visible = await _visible_instances(service, principal)
        # A node missing from a before-cursor has no older bookmarks left.
        cursor = before_cursor or FleetCursor({}, None)
        instances = (
            [i for i in visible if i.id in cursor.nodes] if before_cursor is not None else visible
        )
        asked = {instance.id: cursor.bound_for(instance.id) for instance in instances}

        async def ask(instance: RegisteredInstance) -> httpx.Response:
            position = asked[instance.id]
            params = [*limit_param, *([("before", position.token())] if position else [])]
            return await _bookmark_request(
                instance, request, principal, method="GET", path="/bookmarks", params=params
            )

        answers = await asyncio.gather(*(ask(i) for i in instances), return_exceptions=True)
        pages: dict[str, NodeBookmarks] = {}
        unavailable: set[str] = set()
        retry: set[str] = set()
        unsupported: set[str] = set()
        for instance, answer in zip(instances, answers, strict=True):
            if not isinstance(answer, Exception) and isinstance(answer, BaseException):
                raise answer  # cancellation and process control are never one node's fault
            if isinstance(answer, httpx.Response) and _is_client_error(answer):
                _ensure_remote_success(answer)  # a request error every node would repeat
            try:
                outcome = _node_outcome(instance, answer, principal, limit, asked[instance.id])
            except Exception as exc:  # noqa: BLE001 — one node's fault, named below
                logger.error("Forge instance %s failed the bookmark list: %s", instance.id, exc)
                outcome = "retry"
            if outcome == "unsupported":
                unsupported.add(instance.id)
            elif outcome in ("retry", "refused"):
                unavailable.add(instance.id)
                if outcome == "retry":
                    retry.add(instance.id)
            else:
                pages[instance.id] = outcome
        _set_unavailable(response, unavailable)
        items, next_cursor = merge_bookmarks(
            pages, asked=asked, previous_last=cursor.last, retry=retry, limit=limit
        )
        return _relayed(
            response,
            principal,
            {
                "items": items,
                "next_before": encode_fleet_cursor(next_cursor) if next_cursor else None,
                "unavailable": sorted(unavailable),
                "unsupported": sorted(unsupported),
            },
        )

    def _node_outcome(
        instance: RegisteredInstance,
        answer: Any,
        principal: Principal,
        limit: int | None,
        before: BookmarkCursor | None,
    ) -> NodeBookmarks | str:
        """One node's part of the fleet list: its page, or how it failed.

        ``retry``: it failed or cannot be verified (asked again next page); ``refused``:
        it acted as someone else (not asked again); ``unsupported``: an older Forge.
        """
        if isinstance(answer, Exception):
            if isinstance(answer, HTTPException) and answer.status_code < 500:
                raise answer
            return "retry"
        if _route_is_missing(answer):
            return "unsupported"
        if _refused_reader(answer):
            return "refused"
        if answer.status_code >= 400:
            return "retry"
        served_for = _served_reader(answer)
        if served_for is None:
            return "retry"  # e.g. a login page: nothing proves who it answered for
        if served_for != principal.user_id:
            return "refused"
        try:
            page = parse_node_page(answer.json(), limit=limit, before=before)
        except (ValueError, RecursionError, NodePageError) as exc:
            logger.error("Forge instance %s answered a bad bookmark page: %s", instance.id, exc)
            return "retry"
        return NodeBookmarks(
            [(position, _with_instance(item, instance)) for position, item in page.items],
            page.next_before,
        )

    # -- artifact publications (F1/F1n) and host identity (F7): one node at a time --------

    async def _artifact_read(request: Request, principal: Principal, path: str) -> dict[str, Any]:
        instance = await _notification_target(request, principal)
        payload = _remote_json(await _proxy_to(instance, request, method="GET", path=path))
        if not isinstance(payload, dict):
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Unexpected Forge artifact response")
        return {**payload, "instance_id": instance.id}

    @router.get("/artifact-publications")
    async def list_artifact_publications(
        request: Request, principal: Principal = Depends(extract_principal)
    ) -> dict[str, Any]:
        """One node's publication feed (``after=<seq>``); ``scope=local`` pins this node."""
        return await _artifact_read(request, principal, "/artifact-publications")

    @router.get("/artifact-bursts")
    async def list_artifact_bursts(
        request: Request, principal: Principal = Depends(extract_principal)
    ) -> dict[str, Any]:
        """One node's bursts in change order (``after=<rev>``)."""
        return await _artifact_read(request, principal, "/artifact-bursts")

    @router.get("/artifact-bursts/{burst_id}")
    async def get_artifact_burst(
        request: Request, burst_id: UUID, principal: Principal = Depends(extract_principal)
    ) -> dict[str, Any]:
        return await _artifact_read(request, principal, f"/artifact-bursts/{burst_id}")

    @router.post("/artifact-publications/backfill")
    async def backfill_artifact_publications(
        request: Request,
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        """Replay this node's durable log into publications (silent; admin only)."""
        instance = await _local_session_instance(service, principal, request)
        remote = await _proxy_to(
            instance, request, method="POST", path="/artifact-publications/backfill", body=body
        )
        payload = _remote_json(remote)
        return {**payload, "instance_id": instance.id} if isinstance(payload, dict) else {}

    @router.get("/instance")
    async def local_instance(
        request: Request, principal: Principal = Depends(extract_principal)
    ) -> dict[str, Any]:
        """This node's self id and slug (F7) with the Forge's host and tailnet names."""
        instance = await _local_session_instance(service, principal, request)
        payload = _remote_json(await _proxy_to(instance, request, method="GET", path="/instance"))
        identity = payload if isinstance(payload, dict) else {}
        return {
            "instance_id": instance.id,
            "slug": instance.slug,
            "name": instance.name,
            "host": identity.get("host"),
            "tailnet_name": identity.get("tailnet_name"),
            "projects_instance_id": identity.get("instance_id"),
        }

    @router.put("/notifications/read-state")
    async def put_notification_read_state(
        request: Request,
        response: Response,
        body: dict[str, Any] = Body(...),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        """Advance one node's watermark, or several with ``{"instances": {id: {...}}}``."""
        targets = body.get("instances")
        if targets is None:
            instance = await _notification_target(request, principal)
            remote = await _proxy_to(
                instance, request, method="PUT", path="/notifications/read-state", body=body
            )
            payload = _remote_json(remote)
            return {**payload, "instance_id": instance.id} if isinstance(payload, dict) else {}
        if not isinstance(targets, dict) or not targets:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "instances must map instance ids to {read_through_seq, expected_revision}",
            )
        instances = [
            await _resolve_target_instance(service, principal, instance_id)
            for instance_id in targets
        ]
        base = _forward_params(request, drop=_FLEET_SELECTORS)
        responses, unavailable = await _fan_out(
            instances,
            request,
            method="PUT",
            path="/notifications/read-state",
            params_for=lambda _instance: base,
            json_for=lambda instance: targets[instance.id],
        )
        states: dict[str, Any] = {}
        conflicts: list[str] = []
        for instance in instances:
            result = responses.get(instance.id)
            if result is None:
                continue
            if result.status_code == status.HTTP_409_CONFLICT:
                conflicts.append(instance.id)
                continue
            if status.HTTP_400_BAD_REQUEST <= result.status_code < 500:
                _ensure_remote_success(result)
            payload = _remote_json(result) if result.status_code < 400 else None
            if not isinstance(payload, dict):
                unavailable.add(instance.id)
                continue
            states[instance.id] = payload
        _set_unavailable(response, unavailable)
        if conflicts:
            headers = (
                {UNAVAILABLE_INSTANCES_HEADER: ",".join(sorted(unavailable))}
                if unavailable
                else None
            )
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail={
                    "message": "Notification read state changed; refresh before changing it",
                    "conflicts": sorted(conflicts),
                    "instances": states,
                },
                headers=headers,
            )
        if not states:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "No Forge instance answered")
        return {
            "unread_count": sum(
                state["unread_count"]
                for state in states.values()
                if type(state.get("unread_count")) is int
            ),
            "instances": states,
        }

    async def _proxy_rule_request(
        request: Request, principal: Principal, *, method: str, path: str, body: Any = None
    ) -> Response:
        instance = await _notification_target(request, principal)
        remote = await _proxy_to(instance, request, method=method, path=path, body=body)
        if remote.status_code == status.HTTP_204_NO_CONTENT or not remote.content:
            return Response(status_code=remote.status_code)
        payload = _remote_json(remote)
        if isinstance(payload, list):
            payload = _tag_items(payload, instance)
        elif isinstance(payload, dict):
            payload = _with_instance(payload, instance, rebase_chat_endpoint=False)
        return JSONResponse(payload, status_code=remote.status_code)

    @router.put("/notifications/{notification_id}/read")
    async def mark_notification_read(
        request: Request,
        notification_id: UUID,
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance = await _notification_target(request, principal)
        remote = await _proxy_to(
            instance, request, method="PUT", path=f"/notifications/{notification_id}/read"
        )
        payload = _remote_json(remote)
        if not isinstance(payload, dict):
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Invalid activity read response")
        return {**payload, "instance_id": instance.id}

    @router.put("/notifications/{notification_id}/resolve")
    async def resolve_notification(
        request: Request,
        notification_id: UUID,
        body: dict[str, Any] | None = Body(default=None),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        """Resolve one notification on the node that holds it (LEX-1442)."""
        instance = await _notification_target(request, principal)
        remote = await _proxy_to(
            instance,
            request,
            method="PUT",
            path=f"/notifications/{notification_id}/resolve",
            body=body,
        )
        _ensure_remote_success(remote)
        payload = _remote_json(remote)
        if not isinstance(payload, dict):
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Invalid notification response")
        return _tag_notification(payload, instance)

    @router.put("/notifications/{notification_id}/spoken")
    async def report_notification_spoken(
        request: Request,
        notification_id: UUID,
        body: dict[str, Any] | None = Body(default=None),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        """A voice client spoke one notification, on the node that holds it (LEX-3067)."""
        instance = await _notification_target(request, principal)
        remote = await _proxy_to(
            instance,
            request,
            method="PUT",
            path=f"/notifications/{notification_id}/spoken",
            body=body,
        )
        _ensure_remote_success(remote)
        payload = _remote_json(remote)
        if not isinstance(payload, dict):
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Invalid notification response")
        return _tag_notification(payload, instance)

    @router.post("/notifications/{notification_id}/answer")
    async def answer_question(
        request: Request,
        notification_id: UUID,
        body: dict[str, Any] = Body(...),
        principal: Principal = Depends(extract_principal),
    ) -> JSONResponse:
        """Answer a question on the node that holds it (LEX-1932).

        The node's answer passes through as it is, its structured refusals included:
        ``question_answered`` / ``question_closed`` (409, with the first answer or the
        close), ``answer_not_delivered`` (recorded; retry with the same request_id) and
        ``answer_unconfirmed`` (recorded; its message says how to go on)."""
        instance = await _notification_target(request, principal)
        remote = await _request_remote(
            instance,
            request,
            method="POST",
            path=f"/notifications/{notification_id}/answer",
            params=_forward_params(request, drop=_FLEET_SELECTORS),
            json_body=body,
            embedded_app=embedded_forge_app,
        )
        if remote.status_code >= 400 and _answer_code(remote) not in _ANSWER_CODES:
            _ensure_remote_success(remote)
        payload = _remote_json(remote)
        if not isinstance(payload, dict):
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Invalid question answer response")
        return JSONResponse({**payload, "instance_id": instance.id}, status_code=remote.status_code)

    @router.get("/notifications/questions/events")
    async def list_question_events(
        request: Request, principal: Principal = Depends(extract_principal)
    ) -> dict[str, Any]:
        """One node's question state changes, oldest first (LEX-1932)."""
        instance = await _notification_target(request, principal)
        remote = await _proxy_to(
            instance, request, method="GET", path="/notifications/questions/events"
        )
        _ensure_remote_success(remote)
        payload = _remote_json(remote)
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Invalid question events response")
        return {**payload, "instance_id": instance.id}

    @router.get("/notifications/rules")
    async def list_notification_rules(
        request: Request, principal: Principal = Depends(extract_principal)
    ) -> Response:
        return await _proxy_rule_request(
            request, principal, method="GET", path="/notifications/rules"
        )

    @router.post("/notifications/rules", status_code=status.HTTP_201_CREATED)
    async def create_notification_rule(
        request: Request,
        body: dict[str, Any] = Body(...),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        return await _proxy_rule_request(
            request, principal, method="POST", path="/notifications/rules", body=body
        )

    @router.put("/notifications/rules/{rule_id}")
    async def update_notification_rule(
        request: Request,
        rule_id: str = Path(description="Rule id"),
        body: dict[str, Any] = Body(...),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        return await _proxy_rule_request(
            request,
            principal,
            method="PUT",
            path=f"/notifications/rules/{quote(rule_id, safe='')}",
            body=body,
        )

    @router.delete("/notifications/rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def delete_notification_rule(
        request: Request,
        rule_id: str = Path(description="Rule id"),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        return await _proxy_rule_request(
            request,
            principal,
            method="DELETE",
            path=f"/notifications/rules/{quote(rule_id, safe='')}",
        )

    @router.get("/notifications/sinks")
    async def list_notification_sinks(
        request: Request, principal: Principal = Depends(extract_principal)
    ) -> Response:
        return await _proxy_rule_request(
            request, principal, method="GET", path="/notifications/sinks"
        )

    # -- Push gateway -----------------------------------------------------------
    # The gateway runs on the one node the registry marks (config.push_gateway), unless
    # ``instance_id`` selects another; a node without push answers 503.

    @router.get("/push/status")
    async def push_status(
        request: Request, principal: Principal = Depends(extract_principal)
    ) -> Response:
        """The push gateway's counters, from the node that runs it."""
        return await _proxy_to_push_gateway(request, principal, method="GET", path="/push/status")

    @router.post("/push/test")
    async def send_test_push(
        request: Request,
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """Push once to the caller's own registered tokens (the gateway node sends it)."""
        return await _proxy_to_push_gateway(
            request, principal, method="POST", path="/push/test", body=body
        )

    @router.post("/push/call", dependencies=[Depends(require_scope(FORGE_PUSH_CALL_SCOPE))])
    async def ring_owner(
        request: Request,
        body: dict[str, Any] = Body(...),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """A resident rings its owner's phone (a VoIP push of its call.request). The
        gateway node checks the credential, the frame and the per-owner cap itself."""
        return await _proxy_to_push_gateway(
            request, principal, method="POST", path="/push/call", body=body
        )

    @router.get("/notifications/{notification_id}/image")
    async def get_notification_image(
        request: Request,
        notification_id: UUID,
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """The stored image from the node that holds the notification (``instance_id``
        selects it, as for reads; the default node otherwise). The node applies the
        notification's own read access."""
        instance = await _notification_target(request, principal)
        remote = await _proxy_to(
            instance, request, method="GET", path=f"/notifications/{notification_id}/image"
        )
        headers = {
            name: value
            for name in ("cache-control", "x-content-type-options")
            if (value := remote.headers.get(name))
        }
        return Response(
            content=remote.content,
            media_type=remote.headers.get("content-type"),
            headers=headers,
        )

    async def _node_attachment(request: Request, principal: Principal, path: str) -> Response:
        """Stream ``path`` (an attachment or its thumbnail) from the node holding it."""
        instance = await _notification_target(request, principal)
        conditional = forwarded_request_headers(request.headers)
        if _uses_embedded_transport(instance):
            if embedded_forge_app is None:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail="Embedded Forge target is not available in this process",
                )
            return EmbeddedAttachmentResponse(
                embedded_forge_app,
                path=f"/api/v1/forge{path}",
                headers={**_forward_local_headers(request), **conditional},
                client=request.scope.get("client"),
            )
        if presented_session_claims(request) is not None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=LOCAL_NODE_ONLY_DETAIL.format(instance_id=instance.id),
            )
        try:
            url = build_remote_url(instance.base_url, "/api/v1/forge", path)
            client = await build_guild_httpx_client(
                instance,
                dial_url=instance.base_url,
                timeout_seconds=notification_attachment_timeout_seconds,
            )
        except (ValueError, GuildTransportError) as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return await stream_remote_attachment(
            client, url, headers={**_forward_headers(request), **conditional}
        )

    @router.get("/notifications/{notification_id}/attachments/{index}")
    async def get_notification_attachment(
        request: Request,
        notification_id: UUID,
        index: int = Path(ge=0),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """One attached document from the node that holds it (LEX-3057; ``instance_id``
        selects it, as for reads). The node applies the notification's read access and
        its safety headers. Streamed, never held: ``Range``, ``If-Range`` and
        ``If-None-Match`` go to the node, and its 206/304 come back as they are."""
        return await _node_attachment(
            request, principal, f"/notifications/{notification_id}/attachments/{index}"
        )

    @router.get("/notifications/{notification_id}/attachments/{index}/thumb")
    async def get_notification_attachment_thumb(
        request: Request,
        notification_id: UUID,
        index: int = Path(ge=0),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """An attachment's thumbnail from the node that holds it (LEX-3062), proxied like
        the attachment: the node's 200/304/404 and headers come back as they are."""
        return await _node_attachment(
            request, principal, f"/notifications/{notification_id}/attachments/{index}/thumb"
        )

    @router.post("/sessions/{session_id}/notifications/attachments")
    async def stage_session_notification_attachments(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        body: dict[str, Any] = Body(...),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """Stage a notification's attachments on the node that owns the session
        (LEX-3057): the broker's check before it writes the notify turn. The node's
        refusals (404/413/422/429/503/507 with ``detail.code``) come back as they are."""
        instance, _ = await _find_session_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        try:
            remote = await _request_remote(
                instance,
                request,
                method="POST",
                path=f"/sessions/{session_id}/notifications/attachments",
                params=_forward_params(request, drop=_FLEET_SELECTORS),
                json_body=body,
                embedded_app=embedded_forge_app,
                timeout=notification_attachment_timeout_seconds,
            )
        except httpx.TimeoutException as exc:
            # The node is still copying past the facade's budget: a timeout the
            # broker can name, not a 500 (r2 item 11).
            raise HTTPException(
                status.HTTP_504_GATEWAY_TIMEOUT,
                "the node did not finish staging within "
                f"{notification_attachment_timeout_seconds:g} s "
                "(guild_notification_attachment_timeout_seconds)",
            ) from exc
        except httpx.HTTPError as exc:
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY, f"the node did not answer ({type(exc).__name__})"
            ) from exc
        try:
            payload = remote.json()
        except ValueError:
            _ensure_remote_success(remote)
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY, "Forge returned invalid JSON"
            ) from None
        # Whole, so the broker reads ``detail.code`` (storage_full, attachment_too_large…).
        return JSONResponse(payload, status_code=remote.status_code)

    @router.get("/notifications/{notification_id}/standby-image")
    async def get_standby_image_by_link(
        request: Request,
        notification_id: UUID,
        expires: int = Query(description="The link's expiry (signed by the node)"),
        signature: str = Query(min_length=1, max_length=128, description="The node's HMAC"),
        instance_id: str | None = Query(
            default=None,
            min_length=1,
            description="The node holding the image; without it, this node's own Forge",
        ),
    ) -> Response:
        """LEX-3052 r1: a node's signed StandBy image link, with no credential.

        The phone's notification service fetches a slide's thumbnail with no Forge
        credential. The node that signed the link checks it and serves only that
        rendition; this facade only routes the request there, carrying no identity.

        Without ``instance_id`` the link is for this node's own Forge (LEX-3052 r2):
        that is how Thor's facade relays a link to a member node, whose ``/api/v1/forge``
        is its own facade too. It never fans out to other nodes.
        """
        params = [("expires", str(expires)), ("signature", signature)]
        path = f"/notifications/{notification_id}/standby-image"
        if instance_id is None:
            if embedded_forge_app is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "This node runs no Forge")
            remote = await _request_embedded(
                embedded_forge_app, method="GET", path=path, params=params
            )
        else:
            instance = await service.get_enabled_forge(instance_id)
            if instance is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, f"Target not found: {instance_id}")
            remote = await _request_remote(
                instance,
                request,
                method="GET",
                path=path,
                params=params,
                embedded_app=embedded_forge_app,
                node_relay=True,
            )
        _ensure_remote_success(remote)
        return Response(
            content=remote.content,
            media_type=remote.headers.get("content-type"),
            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )

    @router.get("/notifications/{notification_id}/deliveries")
    async def list_notification_deliveries(
        request: Request,
        notification_id: str = Path(description="Notification id"),
        principal: Principal = Depends(extract_principal),
    ) -> list[dict[str, Any]]:
        """Delivery rows from the node that holds the notification."""
        selected = request.query_params.get("instance_id")
        instances = (
            [await _resolve_target_instance(service, principal, selected)]
            if selected
            else await _visible_instances(service, principal)
        )
        path = f"/notifications/{quote(notification_id, safe='')}/deliveries"
        for instance in instances:
            remote = await _request_remote(
                instance, request, method="GET", path=path, embedded_app=embedded_forge_app
            )
            if remote.status_code in {status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND}:
                continue
            _ensure_remote_success(remote)
            return _tag_items(_remote_json(remote), instance)
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Notification not found: {notification_id}")

    @router.get("/sessions/{session_id}/notifications")
    async def list_session_notifications(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> list[dict[str, Any]]:
        instance, _ = await _find_session_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        remote = await _proxy_to(
            instance, request, method="GET", path=f"/sessions/{session_id}/notifications"
        )
        return _tag_notifications(_remote_json(remote), instance)

    @router.post("/sessions/{session_id}/notifications", status_code=status.HTTP_201_CREATED)
    async def submit_session_notification(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        body: dict[str, Any] = Body(...),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """Direct submit on the owning node; 201 when new, 200 when deduplicated.

        A 507 ``storage_full`` comes back whole: its detail says the notification was
        sent text-only and names it, so the sender does not send it again (LEX-3065)."""
        instance, _ = await _find_session_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        remote = await _request_remote(
            instance,
            request,
            method="POST",
            path=f"/sessions/{session_id}/notifications",
            params=_forward_params(request, drop=_FLEET_SELECTORS),
            json_body=body,
            embedded_app=embedded_forge_app,
            # A submit with url attachments copies them before it answers.
            timeout=notification_attachment_timeout_seconds,
        )
        if remote.status_code >= 400 and _answer_code(remote) == "storage_full":
            raise HTTPException(remote.status_code, remote.json()["detail"])
        _ensure_remote_success(remote)
        payload = _tag_notification(_remote_json(remote), instance)
        return JSONResponse(payload, status_code=remote.status_code)

    # -- Push devices -----------------------------------------------------------
    #
    # The Guild has no device registry of its own: every node Forge pushes to the
    # devices registered with *it*, so a device must be registered on every visible
    # node. These routes fan out to all of them and succeed only when all agree.

    async def _device_fan_out(
        request: Request,
        principal: Principal,
        *,
        method: str,
        path: str,
        body: Any = None,
        params: list[tuple[str, str]] | None = None,
    ) -> tuple[list[RegisteredInstance], dict[str, httpx.Response], set[str]]:
        instances = await _visible_instances(service, principal)
        if not instances:
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY, "No Forge instance is visible to handle devices"
            )
        responses, unavailable = await _fan_out(
            instances,
            request,
            method=method,
            path=path,
            params_for=lambda _instance: list(params or []),
            json_for=(lambda _instance: body) if body is not None else None,
        )
        return instances, responses, unavailable

    async def _proxy_to_push_gateway(
        request: Request, principal: Principal, *, method: str, path: str, body: Any = None
    ) -> Response:
        """Send a push-gateway call to the node the registry marks as the Guild's push
        gateway (``config.push_gateway: true``), or to the node ``instance_id`` selects;
        409 when the registry marks none or several."""
        if request.query_params.get("instance_id"):
            gateways = [await _notification_target(request, principal)]
        else:
            gateways = [
                instance
                for instance in await _visible_instances(service, principal)
                if (instance.config or {}).get(PUSH_GATEWAY_CONFIG_KEY) is True
            ]
        if len(gateways) != 1:
            found = ", ".join(sorted(instance.id for instance in gateways)) or "none"
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "Live Activity, push-to-start and widget tokens go to the Guild's push gateway, "
                "the one Forge whose registry entry has config.push_gateway: true "
                f"(found: {found}). Only alert tokens can be registered here until then",
            )
        [gateway] = gateways
        remote = await _proxy_to(gateway, request, method=method, path=path, body=body)
        if remote.status_code == status.HTTP_204_NO_CONTENT or not remote.content:
            return Response(status_code=remote.status_code)
        payload = _remote_json(remote)
        if isinstance(payload, dict):
            payload = _with_instance(payload, gateway, rebase_chat_endpoint=False)
        return JSONResponse(payload, status_code=remote.status_code)

    @router.post("/devices", status_code=status.HTTP_201_CREATED)
    async def register_device(
        request: Request,
        body: dict[str, Any] = Body(...),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """Register a push device on every visible Forge node.

        Idempotent on (owner, token) per node, so a failed registration is simply
        retried. 201 with one node's device record when every node accepted; a node's
        4xx refusal propagates, anything else (unreachable, 5xx) is 502, and the
        detail names each instance that did not accept. A token of another ``kind``
        than ``alert`` serves only the push gateway and registers on its node alone.
        """
        if body.get("kind", ALERT_TOKEN_KIND) != ALERT_TOKEN_KIND:
            # Live Activity, push-to-start and widget tokens serve only the push
            # gateway, which runs on one node: they register there alone.
            return await _proxy_to_push_gateway(
                request, principal, method="POST", path="/devices", body=body
            )
        instances, responses, unavailable = await _device_fan_out(
            request, principal, method="POST", path="/devices", body=body
        )
        _raise_device_failures(
            "registration",
            instances,
            responses,
            unavailable,
            accepted=lambda result: result.status_code == status.HTTP_201_CREATED,
        )
        return JSONResponse(
            _remote_json(responses[instances[0].id]), status_code=status.HTTP_201_CREATED
        )

    @router.get("/devices")
    async def list_devices(
        request: Request, principal: Principal = Depends(extract_principal)
    ) -> list[dict[str, Any]]:
        """The caller's push devices across every visible node, one row per token and kind.

        Nodes may share a device store, so a token can come back from several;
        the first node's row wins. An unreachable or refusing node fails the call
        (unlike the feed, a partial list would read as "device not registered").
        """
        instances, responses, unavailable = await _device_fan_out(
            request, principal, method="GET", path="/devices"
        )
        _raise_device_failures(
            "listing",
            instances,
            responses,
            unavailable,
            accepted=lambda result: result.status_code == status.HTTP_200_OK,
        )
        devices: dict[str, dict[str, Any]] = {}
        for instance in instances:
            payload = _remote_json(responses[instance.id])
            if not isinstance(payload, list):
                raise HTTPException(
                    status.HTTP_502_BAD_GATEWAY,
                    f"Unexpected device list from Forge instance {instance.id}",
                )
            for device in payload:
                if not isinstance(device, dict) or not isinstance(device.get("token"), str):
                    raise HTTPException(
                        status.HTTP_502_BAD_GATEWAY,
                        f"Unexpected device row from Forge instance {instance.id}",
                    )
                devices.setdefault(
                    f"{device['token']}\0{device.get('kind', ALERT_TOKEN_KIND)}", device
                )
        return list(devices.values())

    @router.delete("/devices/{token}", status_code=status.HTTP_204_NO_CONTENT)
    async def unregister_device(
        request: Request,
        token: str = Path(description="The push token to unregister"),
        kind: str | None = Query(default=None, description="Remove only this token kind"),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """Unregister a push device on every visible Forge node.

        A node that no longer knows the token (404) counts as done. Any other
        failure is reported with the instances that did not remove it. ``kind``
        removes one kind only; a gateway-only kind is removed on the gateway node.
        """
        path = f"/devices/{quote(token, safe='')}"
        if kind is not None and kind != ALERT_TOKEN_KIND:
            return await _proxy_to_push_gateway(request, principal, method="DELETE", path=path)
        instances, responses, unavailable = await _device_fan_out(
            request,
            principal,
            method="DELETE",
            path=path,
            params=[("kind", kind)] if kind is not None else [],
        )
        _raise_device_failures(
            "unregistration",
            instances,
            responses,
            unavailable,
            accepted=lambda result: (
                result.status_code in {status.HTTP_204_NO_CONTENT, status.HTTP_404_NOT_FOUND}
            ),
        )
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.get("/external-sessions")
    async def list_external_sessions(
        request: Request,
        principal: Principal = Depends(extract_principal),
    ) -> list[dict[str, Any]]:
        """Aggregate discoverable external CLI sessions across instances.

        Returns 503 only when every visible instance reports discovery as
        unavailable, so the UI can hide the import affordance.
        """
        instances = await _visible_instances(service, principal)
        params = _query_params(request)
        results = await asyncio.gather(
            *[
                _request_remote(
                    instance,
                    request,
                    method="GET",
                    path="/external-sessions",
                    params=params,
                    embedded_app=embedded_forge_app,
                )
                for instance in instances
            ],
            return_exceptions=True,
        )

        merged: list[dict[str, Any]] = []
        succeeded = False
        for instance, result in zip(instances, results, strict=False):
            if isinstance(result, Exception):
                continue
            if result.status_code >= 400:
                continue
            payload = result.json()
            if not isinstance(payload, list):
                continue
            succeeded = True
            merged.extend(
                _with_instance(item, instance) for item in payload if isinstance(item, dict)
            )

        if not succeeded:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="External session discovery not available",
            )

        merged.sort(
            key=lambda item: _normalize_timestamp(item.get("updated_at") or item.get("updatedAt")),
            reverse=True,
        )
        return merged

    @router.post("/sessions/import", status_code=status.HTTP_201_CREATED)
    async def import_external_session(
        request: Request,
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        requested_instance_id = body.get("instance_id") or body.get("instanceId")
        target_tags = body.get("target_tags") or body.get("targetTags")
        target_match = body.get("target_match") or body.get("targetMatch") or "all"
        instance = await _resolve_target_instance(
            service,
            principal,
            str(requested_instance_id) if requested_instance_id else None,
            tags=list(target_tags) if target_tags else None,
            match=str(target_match),
        )
        response = await _request_remote(
            instance,
            request,
            method="POST",
            path="/sessions/import",
            json_body=_strip_instance_hints(body),
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        if not isinstance(payload, dict):
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Unexpected response from target Volundr instance",
            )
        return _with_instance(payload, instance)

    async def _start_session_on_owner(
        request: Request,
        session_id: str,
        principal: Principal,
        path_suffix: str,
    ) -> dict[str, Any]:
        instance, _ = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
        )
        try:
            json_body = await request.json()
        except Exception:
            json_body = None
        response = await _request_remote(
            instance,
            request,
            method="POST",
            path=f"/sessions/{session_id}/{path_suffix}",
            json_body=json_body if isinstance(json_body, dict) else None,
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return _with_instance(payload, instance) if isinstance(payload, dict) else {}

    @router.post("/sessions/{session_id}/start")
    async def start_session(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        return await _start_session_on_owner(request, session_id, principal, "start")

    @router.post("/sessions/{session_id}/resume")
    async def resume_session(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        return await _start_session_on_owner(request, session_id, principal, "resume")

    @router.post("/sessions/{session_id}/history/import")
    async def import_session_history(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        return await _start_session_on_owner(request, session_id, principal, "history/import")

    @router.post("/sessions/{session_id}/log", status_code=status.HTTP_201_CREATED)
    async def append_log(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance = await _find_trace_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        response = await _request_remote(
            instance,
            request,
            method="POST",
            path=f"/sessions/{session_id}/log",
            json_body=body,
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    @router.get("/sessions/{session_id}/log/head")
    async def get_log_head(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance = await _find_trace_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path=f"/sessions/{session_id}/log/head",
            params=_query_params(request),
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    @router.get("/sessions/{session_id}/log/page")
    async def get_log_page(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance = await _find_trace_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path=f"/sessions/{session_id}/log/page",
            params=_query_params(request),
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    @router.get("/sessions/{session_id}/log")
    async def get_log(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> Any:
        instance = await _find_trace_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path=f"/sessions/{session_id}/log",
            params=_query_params(request),
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        # The backing replay endpoint returns a JSON LIST of log entries
        # (response_model=list[SessionLogEntryResponse]). Pass it through
        # verbatim: coercing a non-dict to {"entries": []} silently dropped the
        # ENTIRE transcript, so the web's durable-log replay rendered nothing
        # ("session looks dead / no final message") even with hundreds of
        # frames stored (latest_seq high, replay empty).
        return response.json()

    @router.websocket("/sessions/{session_id}/replay")
    async def replay_session(websocket: WebSocket, session_id: str) -> None:
        principal = await extract_principal(websocket)
        # Browsers cannot set Authorization on a WebSocket, so the bearer may
        # have arrived as ?token=/?access_token=. Carry it as a header on the
        # owner probes and the bridged socket, or every owner answers 401.
        headers = _forward_websocket_headers(websocket)
        try:
            instance, _ = await _find_session_owner(
                service,
                principal,
                websocket,
                session_id,
                embedded_app=embedded_forge_app,
                extra_headers=headers,
            )
        except HTTPException:
            await websocket.close(code=1008)
            return
        await forward_replay(
            websocket,
            instance,
            session_id,
            headers=headers,
            embedded_app=embedded_forge_app,
        )

    @router.post("/sessions/{session_id}/activity", status_code=status.HTTP_204_NO_CONTENT)
    async def report_activity(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        # Skuld brokers post activity heartbeats (incl. the cli_session_id used
        # for restart resume) to the public /api/v1/forge prefix; without this
        # proxy they 404 at the aggregate and the session never becomes
        # resumable in the full host profile.
        instance, _ = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
        )
        response = await _request_remote(
            instance,
            request,
            method="POST",
            path=f"/sessions/{session_id}/activity",
            json_body=body,
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.post("/sessions/{session_id}/usage", status_code=status.HTTP_201_CREATED)
    async def report_usage(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        # Token-usage reports take the same broker ingestion path as activity.
        instance, _ = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
        )
        response = await _request_remote(
            instance,
            request,
            method="POST",
            path=f"/sessions/{session_id}/usage",
            json_body=body,
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return _with_instance(payload, instance) if isinstance(payload, dict) else {}

    @router.post("/sessions/{session_id}/stop")
    async def stop_session(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance, _ = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
        )
        response = await _request_remote(
            instance,
            request,
            method="POST",
            path=f"/sessions/{session_id}/stop",
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return _with_instance(payload, instance) if isinstance(payload, dict) else {}

    @router.patch("/sessions/{session_id}/resources")
    async def resize_session(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        """Resize a session's CPU and memory on the node that runs it (see Forge's route)."""
        instance, _ = await _find_session_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        body = await request.body()
        response = await _request_remote(
            instance,
            request,
            method="PATCH",
            path=f"/sessions/{session_id}/resources",
            content_body=body,
            extra_headers={"content-type": "application/json"},
            # The kubelet may take as long as the caller's wait_seconds asks for.
            timeout=_resize_timeout(body),
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return _with_instance(payload, instance) if isinstance(payload, dict) else {}

    @router.post("/sessions/{session_id}/mcp/reconnect")
    async def reconnect_session_mcp(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        """Reconnect a session's MCP servers in place (see Forge's route)."""
        instance, _ = await _find_session_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        response = await _request_remote(
            instance,
            request,
            method="POST",
            path=f"/sessions/{session_id}/mcp/reconnect",
            content_body=await request.body(),
            extra_headers={"content-type": "application/json"},
            # The engine dials each server in turn (Skuld's mcp_reconnect_timeout_s each).
            timeout=_MCP_RECONNECT_ANSWER_SECONDS,
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return _with_instance(payload, instance) if isinstance(payload, dict) else {}

    @router.get("/sessions/{session_id}/mcp")
    async def get_session_mcp(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        """The state of a session's MCP servers as last found (see Forge's route)."""
        instance, _ = await _find_session_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path=f"/sessions/{session_id}/mcp",
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return _with_instance(payload, instance) if isinstance(payload, dict) else {}

    @router.get("/sessions/{session_id}/status")
    async def get_session_status(
        request: Request,
        session_id: str,
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance, _ = await _find_session_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path=f"/sessions/{session_id}/status",
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = _remote_json(response)
        if not isinstance(payload, dict):
            raise HTTPException(502, "Unexpected Forge status response")
        return {**payload, "host": instance.id}

    # -- Message bookmarks (LEX-3516): per reader, on the Forge that owns the session ----

    async def _bookmark_request(
        instance: RegisteredInstance,
        request: Request,
        principal: Principal,
        *,
        method: str,
        path: str,
        params: list[tuple[str, str]] | None = None,
    ) -> httpx.Response:
        """One bookmark call to a Forge as the caller; a transport failure is a 502/504.

        Every call asserts the reader (``X-Forge-Bookmark-Reader``); a Forge whose own
        principal differs refuses before it reads or writes anything.
        """
        headers: dict[str, Any] = {BOOKMARK_READER_HEADER: encode_reader(principal.user_id)}
        if _uses_embedded_transport(instance):
            # A Forge in this process gets the identity this facade resolved (a
            # devUserId caller included); a remote one only the bearer.
            identity = EmbeddedIdentity.of(principal)
            headers.update(identity.headers)
            params = [*(params or []), *identity.params]
        try:
            return await _request_remote(
                instance,
                request,
                method=method,
                path=path,
                params=params or None,
                extra_headers=headers,
                embedded_app=embedded_forge_app,
            )
        except httpx.TimeoutException as exc:
            raise HTTPException(
                status.HTTP_504_GATEWAY_TIMEOUT,
                f"Forge instance {instance.id} did not answer the bookmark request in time",
            ) from exc
        except httpx.RequestError as exc:
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY,
                f"Forge instance {instance.id} could not be reached ({type(exc).__name__})",
            ) from exc

    def _relayed(response: Response, principal: Principal, payload: Any) -> Any:
        """A bookmark answer this facade sends on: JSON it can send, naming its reader."""
        try:
            json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (ValueError, TypeError, RecursionError) as exc:
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY, "Forge returned a bookmark answer it cannot send on"
            ) from exc
        response.headers[BOOKMARK_READER_HEADER] = encode_reader(principal.user_id)
        return payload

    async def _bookmark_owner_call(
        request: Request, principal: Principal, session_id: str, *, method: str, path: str
    ) -> tuple[RegisteredInstance, Any]:
        _asserted_reader_matches(request, principal)
        instance, _ = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
            embedded_identity=EmbeddedIdentity.of(principal),
        )
        answer = await _bookmark_request(instance, request, principal, method=method, path=path)
        _ensure_remote_success(answer)
        _require_reader(answer, principal, instance)
        return instance, _remote_json(answer)

    async def _bookmark_delete(
        request: Request, principal: Principal, session_id: str, path: str
    ) -> tuple[RegisteredInstance, Any]:
        """DELETE on whichever node holds the session, without needing read access to it.

        Finding the owner through ``GET /sessions/{id}`` needs read access, which a reader
        who lost it no longer has. A Forge's bookmark DELETE needs only the session to
        exist (404 otherwise), so the nodes are asked in turn, the remembered owner first.
        """
        _asserted_reader_matches(request, principal)
        selected = request.query_params.get("instance_id")
        if selected:
            candidates = [await _resolve_target_instance(service, principal, selected)]
        elif _local_session_scope(request):
            candidates = [await _local_session_instance(service, principal, request)]
        else:
            candidates = await _visible_instances(service, principal)
            remembered = session_owners.owner_of(session_id) if session_owners else None
            candidates.sort(key=lambda instance: instance.id != remembered)
        unanswered: list[str] = []
        for instance in candidates:
            try:
                answer = await _bookmark_request(
                    instance, request, principal, method="DELETE", path=path
                )
            except HTTPException as exc:
                if exc.status_code < 500:
                    raise
                unanswered.append(instance.id)
                continue
            if answer.status_code == status.HTTP_404_NOT_FOUND:
                continue  # not this node's session (or an older Forge without the route)
            if _refused_reader(answer):
                unanswered.append(instance.id)  # it cannot act as the caller at all
                continue
            _ensure_remote_success(answer)
            _require_reader(answer, principal, instance)
            if session_owners is not None:
                session_owners.learn([(session_id, instance.id)])
            return instance, _remote_json(answer)
        if unanswered:
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY,
                f"Session {session_id} was not found on the Forges that acted as the caller; "
                f"{', '.join(unanswered)} did not answer or could not act as the caller",
            )
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Session not found: {session_id}")

    @router.put("/sessions/{session_id}/bookmarks/{turn_id}")
    async def put_session_bookmark(
        request: Request,
        response: Response,
        session_id: str = Path(description="Volundr session identifier"),
        turn_id: str = Path(description="The message's conversation row id"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        """Bookmark a message for the caller, on the session's own Forge (idempotent)."""
        instance, payload = await _bookmark_owner_call(
            request,
            principal,
            session_id,
            method="PUT",
            path=f"/sessions/{session_id}/bookmarks/{quote(turn_id, safe='')}",
        )
        return _relayed(response, principal, _with_instance(payload, instance))

    @router.delete("/sessions/{session_id}/bookmarks/{turn_id}")
    async def delete_session_bookmark(
        request: Request,
        response: Response,
        session_id: str = Path(description="Volundr session identifier"),
        turn_id: str = Path(description="The bookmark's turn_id"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        """Remove the caller's bookmark on a message (idempotent; ``removed`` says if any).

        Works for a reader who has since lost read access to the session.
        """
        instance, payload = await _bookmark_delete(
            request,
            principal,
            session_id,
            f"/sessions/{session_id}/bookmarks/{quote(turn_id, safe='')}",
        )
        return _relayed(response, principal, _with_instance(payload, instance))

    @router.get("/sessions/{session_id}/bookmarks")
    async def list_session_bookmarks(
        request: Request,
        response: Response,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        """The caller's bookmarks in one session, newest first."""
        instance, payload = await _bookmark_owner_call(
            request, principal, session_id, method="GET", path=f"/sessions/{session_id}/bookmarks"
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Unexpected Forge bookmark response")
        return _relayed(
            response,
            principal,
            {
                **_with_instance(payload, instance),
                "items": [_with_instance(item, instance) for item in payload["items"]],
            },
        )

    async def _session_member_call(
        request: Request,
        session_id: UUID,
        principal: Principal,
        *,
        method: str,
        suffix: str,
        body: dict[str, Any] | None = None,
        params: list[tuple[str, str]] | None = None,
        expect_list: bool = False,
    ) -> Response:
        """A call about a session's people, on the node that holds the session.

        The node is found through the caller's own standing in the session
        (``/participants/me``), which answers an owner, an admin, a participant and an
        invitee who has not accepted yet: none of the last three can read the session
        itself, so the ordinary owner lookup would never find it for them. Forge's answer
        comes back as it is, with its status (201 for an invitation, 204 for a removal).
        """
        instance, _ = await _find_runtime_owner(
            service,
            principal,
            request,
            f"/sessions/{session_id}/participants/me",
            f"Session not found: {session_id}",
            embedded_app=embedded_forge_app,
            local_scope=_local_session_scope(request),
        )
        response = await _request_remote(
            instance,
            request,
            method=method,
            path=f"/sessions/{session_id}{suffix}",
            json_body=body,
            params=params,
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        if response.status_code == status.HTTP_204_NO_CONTENT:
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        payload = _remote_json(response)
        if expect_list and not isinstance(payload, list):
            raise HTTPException(502, f"Unexpected Forge response from {suffix}")
        return JSONResponse(content=payload, status_code=response.status_code)

    @router.get("/sessions/{session_id}/people")
    async def list_session_people(
        request: Request,
        session_id: UUID,
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """The people on the session's project, from the node that holds the session.

        A session with no project is the owner's 409, passed through with its reason."""
        return await _session_member_call(
            request, session_id, principal, method="GET", suffix="/people", expect_list=True
        )

    @router.get("/sessions/{session_id}/members")
    async def list_session_members(
        request: Request,
        session_id: UUID,
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """The agents and people of a session or team, from the node that holds it."""
        return await _session_member_call(
            request, session_id, principal, method="GET", suffix="/members"
        )

    @router.get("/sessions/{session_id}/participants")
    async def list_session_participants(
        request: Request,
        session_id: UUID,
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """Everyone with a grant in this chat (the owner, admins and participants)."""
        return await _session_member_call(
            request,
            session_id,
            principal,
            method="GET",
            suffix="/participants",
            expect_list=True,
        )

    @router.get("/sessions/{session_id}/participants/me")
    async def my_session_participation(
        request: Request,
        session_id: UUID,
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """The caller's own standing in the chat: room role and grant."""
        return await _session_member_call(
            request, session_id, principal, method="GET", suffix="/participants/me"
        )

    @router.post("/sessions/{session_id}/participants", status_code=status.HTTP_201_CREATED)
    async def invite_session_participant(
        request: Request,
        session_id: UUID,
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """Invite a person of the org into this chat (the owner or an admin)."""
        return await _session_member_call(
            request, session_id, principal, method="POST", suffix="/participants", body=body
        )

    @router.post("/sessions/{session_id}/participants/accept")
    async def accept_session_invitation(
        request: Request,
        session_id: UUID,
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """The invitee joins the chat."""
        return await _session_member_call(
            request, session_id, principal, method="POST", suffix="/participants/accept"
        )

    @router.delete(
        "/sessions/{session_id}/participants/{user_id}", status_code=status.HTTP_204_NO_CONTENT
    )
    async def remove_session_participant(
        request: Request,
        session_id: UUID,
        user_id: str,
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """Remove someone from the chat; an invitee declines and a participant leaves."""
        return await _session_member_call(
            request,
            session_id,
            principal,
            method="DELETE",
            suffix=f"/participants/{quote(user_id, safe='')}",
        )

    @router.get("/sessions/{session_id}/participant-candidates")
    async def session_participant_candidates(
        request: Request,
        session_id: UUID,
        q: str = Query(""),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """People of the org who could be invited into this chat (the owner or an admin)."""
        return await _session_member_call(
            request,
            session_id,
            principal,
            method="GET",
            suffix="/participant-candidates",
            params=[("q", q)],
            expect_list=True,
        )

    @router.post("/sessions/{session_id}/person-questions")
    async def ask_session_person(
        request: Request,
        session_id: UUID,
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """A question to one person of the session's project, on the session's owning node.

        Forge's answer comes back as is: 201 or 200, 409 for a session with no project and
        422 for a person who is not on it."""
        instance, _ = await _find_session_owner(
            service, principal, request, str(session_id), embedded_app=embedded_forge_app
        )
        response = await _request_remote(
            instance,
            request,
            method="POST",
            path=f"/sessions/{session_id}/person-questions",
            json_body=body,
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        return JSONResponse(content=_remote_json(response), status_code=response.status_code)

    @router.post("/sessions/{session_id}/person-questions/{question_id}/answer")
    async def answer_session_person_question(
        request: Request,
        session_id: UUID,
        question_id: str = Path(pattern=r"^[0-9a-f-]{36}$"),
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """Who answered a question put to a person, on the session's owning node."""
        instance, _ = await _find_session_owner(
            service, principal, request, str(session_id), embedded_app=embedded_forge_app
        )
        response = await _request_remote(
            instance,
            request,
            method="POST",
            path=f"/sessions/{session_id}/person-questions/{question_id}/answer",
            json_body=body,
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        return JSONResponse(content=_remote_json(response), status_code=response.status_code)

    @router.get("/sessions/{session_id}/runtime-version")
    async def get_session_runtime_version(
        request: Request,
        session_id: str,
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance, _ = await _find_session_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path=f"/sessions/{session_id}/runtime-version",
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        return response.json()

    @router.get("/sessions/{session_id}/read-state")
    async def get_session_read_state(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance, _ = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
            transcript=True,
        )
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path=f"/sessions/{session_id}/read-state",
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        return response.json()

    @router.patch("/sessions/{session_id}/read-state")
    async def change_session_read_state(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        body: dict[str, Any] = Body(...),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance, _ = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
            transcript=True,
        )
        response = await _request_remote(
            instance,
            request,
            method="PATCH",
            path=f"/sessions/{session_id}/read-state",
            json_body=body,
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        return response.json()

    @router.patch("/sessions/{session_id}/archive")
    async def archive_session(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance, _ = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
        )
        response = await _request_remote(
            instance,
            request,
            method="PATCH",
            path=f"/sessions/{session_id}/archive",
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return _with_instance(payload, instance) if isinstance(payload, dict) else {}

    @router.patch("/sessions/{session_id}/restore")
    async def restore_session(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance, _ = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
        )
        response = await _request_remote(
            instance,
            request,
            method="PATCH",
            path=f"/sessions/{session_id}/restore",
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return _with_instance(payload, instance) if isinstance(payload, dict) else {}

    @router.get("/sessions/{session_id}/project")
    async def get_session_project(
        request: Request,
        session_id: UUID,
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance, _ = await _find_session_owner(
            service, principal, request, str(session_id), embedded_app=embedded_forge_app
        )
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path=f"/sessions/{session_id}/project",
            embedded_app=embedded_forge_app,
        )
        if response.status_code == 404:
            raise HTTPException(
                501, "Update this session's Forge host to enable project assignment"
            )
        _ensure_remote_success(response)
        return _with_instance(response.json(), instance)

    @router.put("/sessions/{session_id}/project")
    async def assign_session_project(
        request: Request,
        session_id: UUID,
        data: SessionProjectAssignment,
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        owner, _ = await _find_session_owner(
            service, principal, request, str(session_id), embedded_app=embedded_forge_app
        )
        # Check support/revision before making a metadata replica on a worker host.
        current = await _request_remote(
            owner,
            request,
            method="GET",
            path=f"/sessions/{session_id}/project",
            embedded_app=embedded_forge_app,
        )
        if current.status_code == 404:
            raise HTTPException(
                501, "Update this session's Forge host to enable project assignment"
            )
        _ensure_remote_success(current)
        if current.json().get("revision") != data.expected_revision:
            raise HTTPException(409, "Session project changed; reload before assigning")
        if data.project_id is not None:
            await _ensure_project_on_instance(
                request,
                principal,
                str(data.project_id),
                owner,
                hint=data.project_instance_id,
            )
        forwarded: dict[str, Any] = {
            "project_id": str(data.project_id) if data.project_id is not None else None,
            "expected_revision": data.expected_revision,
        }
        if data.role is not None:
            forwarded["role"] = data.role
        if "parent" in data.model_fields_set:
            forwarded["parent"] = await _normalize_parent(request, principal, data.parent, owner)
        response = await _request_remote(
            owner,
            request,
            method="PUT",
            path=f"/sessions/{session_id}/project",
            json_body=forwarded,
            embedded_app=embedded_forge_app,
        )
        if response.status_code == 422 and set(forwarded) - {"project_id", "expected_revision"}:
            raise HTTPException(
                501, "Update this session's Forge host to set project roles and coordinators"
            )
        _ensure_remote_success(response)
        return _with_instance(response.json(), owner)

    @router.put("/sessions/{session_id}/description")
    async def update_session_description(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        """Set or clear the agent-maintained descriptions on the owning host.

        The body passes through untouched: an explicit ``null`` (clear) must stay
        distinguishable from an omitted key (unchanged).
        """
        instance, _ = await _find_session_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        response = await _request_remote(
            instance,
            request,
            method="PUT",
            path=f"/sessions/{session_id}/description",
            json_body=body,
            embedded_app=embedded_forge_app,
        )
        if _route_missing(response):
            raise HTTPException(501, "Update this session's Forge host to enable descriptions")
        _ensure_remote_success(response)
        payload = response.json()
        return _with_instance(payload, instance) if isinstance(payload, dict) else {}

    icon_not_supported = "Update this session's Forge host to enable session icons"

    @router.put("/sessions/{session_id}/icon")
    async def set_session_icon(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """Set the session's icon on its owning host; the image passes through unchanged.

        Bounded before it is buffered (the contract's 2 MiB); the owner validates,
        re-encodes and answers, and its answer (422 and 413 included) comes back as is.
        """
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > ICON_MAX_INPUT_BYTES:
            raise HTTPException(
                status.HTTP_413_CONTENT_TOO_LARGE,
                f"icon exceeds {ICON_MAX_INPUT_BYTES} bytes (2 MiB); send a smaller image",
            )
        chunks: list[bytes] = []
        received = 0
        async for chunk in request.stream():
            received += len(chunk)
            if received > ICON_MAX_INPUT_BYTES:
                raise HTTPException(
                    status.HTTP_413_CONTENT_TOO_LARGE,
                    f"icon exceeds {ICON_MAX_INPUT_BYTES} bytes (2 MiB); send a smaller image",
                )
            chunks.append(chunk)
        instance, _ = await _find_session_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        content_type = request.headers.get("content-type")
        response = await _request_remote(
            instance,
            request,
            method="PUT",
            path=f"/sessions/{session_id}/icon",
            content_body=b"".join(chunks),
            extra_headers={"content-type": content_type} if content_type else None,
            embedded_app=embedded_forge_app,
        )
        if _route_missing(response):
            raise HTTPException(501, icon_not_supported)
        return Response(
            content=response.content,
            status_code=response.status_code,
            media_type=response.headers.get("content-type"),
        )

    @router.delete("/sessions/{session_id}/icon", status_code=status.HTTP_204_NO_CONTENT)
    async def clear_session_icon(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """Remove the session's icon on its owning host."""
        instance, _ = await _find_session_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        response = await _request_remote(
            instance,
            request,
            method="DELETE",
            path=f"/sessions/{session_id}/icon",
            embedded_app=embedded_forge_app,
        )
        if _route_missing(response):
            raise HTTPException(501, icon_not_supported)
        _ensure_remote_success(response)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.get("/sessions/{session_id}/icon")
    async def get_session_icon(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """The session's icon PNG from its owning host (``?size=512|256|128``).

        ``If-None-Match`` is forwarded, so a current ETag is answered 304 by the owner;
        ``ETag`` and ``Cache-Control`` come back with the image.
        """
        instance, _ = await _find_session_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        if_none_match = request.headers.get("if-none-match")
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path=f"/sessions/{session_id}/icon",
            params=_query_params(request),
            extra_headers={"if-none-match": if_none_match} if if_none_match else None,
            embedded_app=embedded_forge_app,
        )
        if _route_missing(response):
            raise HTTPException(501, icon_not_supported)
        headers = {
            name: value
            for name in ("etag", "cache-control")
            if (value := response.headers.get(name)) is not None
        }
        if response.status_code == status.HTTP_304_NOT_MODIFIED:
            return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
        _ensure_remote_success(response)
        return Response(
            content=response.content,
            media_type=ICON_MEDIA_TYPE,
            headers={**headers, "x-content-type-options": "nosniff"},
        )

    async def _forward_forge_mcp(
        request: Request, principal: Principal, session_id: str, method: str, body=None
    ) -> dict[str, Any]:
        if presents_scoped_credential(request.scope):
            # Checked here, in every identity mode: forwarding drops the query
            # string, so the Forge behind would see an anonymous operator.
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "A scoped credential cannot read or change Forge MCP grants",
            )
        instance, _ = await _find_session_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        response = await _request_remote(
            instance,
            request,
            method=method,
            path=f"/sessions/{session_id}/forge-mcp",
            json_body=body,
            embedded_app=embedded_forge_app,
        )
        if _route_missing(response):
            raise HTTPException(501, "Update this session's Forge host to manage Forge MCP grants")
        _ensure_remote_success(response)
        return _with_instance(response.json(), instance)

    @router.get("/sessions/{session_id}/forge-mcp")
    async def get_session_forge_mcp(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        """A session's Forge MCP grants by source, from its owning host."""
        return await _forward_forge_mcp(request, principal, session_id, "GET")

    @router.put("/sessions/{session_id}/forge-mcp")
    async def set_session_forge_mcp(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        body: dict[str, Any] = Body(...),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        """Replace a session's Forge MCP grants on its owning host.

        Operators only: the owning Forge refuses scoped credentials and audits changes.
        """
        return await _forward_forge_mcp(request, principal, session_id, "PUT", body)

    @router.post("/sessions/{session_id}/forge-session-credential", include_in_schema=False)
    async def issue_session_forge_credential(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        body: dict[str, Any] = Body(...),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """A VM session broker's own Forge credential, from this node's Forge only.

        The guest's launch wrapper calls its own Forge through its callback link.
        The token is a secret, so it is served only by this node's embedded Forge:
        the request never leaves the node (no Guild owner lookup, which would send
        the caller's bearer to other nodes), and a session this Forge does not own
        gets its 404.
        """
        if presents_scoped_credential(request.scope):
            # Checked here, in every identity mode: forwarding drops the query
            # string, so the Forge behind would see an anonymous operator.
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "A scoped credential cannot fetch a session credential",
            )
        instance = await _local_session_instance(
            service, principal, request, honour_selection=False
        )
        response = await _request_remote(
            instance,
            request,
            method="POST",
            path=f"/sessions/{session_id}/forge-session-credential",
            json_body=body,
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        headers = {"Cache-Control": "no-store"}
        if response.status_code == status.HTTP_204_NO_CONTENT:
            return Response(status_code=status.HTTP_204_NO_CONTENT, headers=headers)
        return Response(
            content=response.content,
            status_code=response.status_code,
            media_type="application/json",
            headers=headers,
        )

    async def _forward_native_controls(
        request: Request, principal: Principal, session_id: str, method: str, suffix: str = ""
    ) -> JSONResponse:
        """A session's native-control cards on its owning host (LEX-1936).

        The owning Forge decides who may see or dismiss them (owner or admin, never a
        session credential) and audits each dismissal; its answer is passed through.
        """
        instance, _ = await _find_session_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        response = await _request_remote(
            instance,
            request,
            method=method,
            path=f"/sessions/{session_id}/native-controls{suffix}",
            embedded_app=embedded_forge_app,
        )
        if _route_missing(response):
            raise HTTPException(501, "Update this session's Forge host to handle native controls")
        _ensure_remote_success(response)
        return JSONResponse(content=response.json(), status_code=response.status_code)

    @router.get("/sessions/{session_id}/native-controls")
    async def list_session_native_controls(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> JSONResponse:
        """The native-control cards a session's broker holds, from its owning host."""
        return await _forward_native_controls(request, principal, session_id, "GET")

    @router.post("/sessions/{session_id}/native-controls/reconcile")
    async def reconcile_session_native_questions(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> JSONResponse:
        """Reconcile a session's open questions with its CLI session file (LEX-1979)."""
        return await _forward_native_controls(request, principal, session_id, "POST", "/reconcile")

    @router.post("/sessions/{session_id}/native-controls/{request_id}/dismiss")
    async def dismiss_session_native_control(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        request_id: str = Path(description="The card's request_id"),
        principal: Principal = Depends(extract_principal),
    ) -> JSONResponse:
        """Dismiss a stale native-control card on the session's owning host (audited there)."""
        return await _forward_native_controls(
            request, principal, session_id, "POST", f"/{quote(request_id, safe='')}/dismiss"
        )

    @router.put("/sessions/{session_id}")
    async def update_session(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        # Rename/update (contract §2.1: PUT /sessions/{id} with {name|model|…}).
        # The aggregate owns /api/v1/forge but only registered GET/DELETE on this
        # path, so web + iOS renames 405'd — same gap class as activity/log/start.
        instance, _ = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
        )
        response = await _request_remote(
            instance,
            request,
            method="PUT",
            path=f"/sessions/{session_id}",
            json_body=body,
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return _with_instance(payload, instance) if isinstance(payload, dict) else {}

    @router.delete("/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def delete_session(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        instance, _ = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
        )
        response = await _request_remote(
            instance,
            request,
            method="DELETE",
            path=f"/sessions/{session_id}",
            params=_query_params(request),
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.get("/sessions/{session_id}/conversation")
    async def get_conversation(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        # The owner's page goes out as the bytes it sent, never parsed here: a full
        # transcript with inline images runs to tens of MB, and parsing and re-encoding
        # it took Guild past its memory limit, so every Forge route failed while it
        # restarted (36 MB conversation, 2026-12-06).
        t0 = time.perf_counter()
        instance, _ = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
            transcript=True,
        )
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path=f"/sessions/{session_id}/conversation",
            params=_query_params(request),
            embedded_app=embedded_forge_app,
        )
        _ensure_history_success(response)
        return _passthrough_json(response, headers={FORGE_READ_MS_HEADER: _read_ms(t0)})

    @router.get("/sessions/{session_id}/attachments")
    async def get_session_attachments(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        """Proxy the owner's attachments index (LEX-1259), resolved like the conversation."""
        instance, _ = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
            transcript=True,
        )
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path=f"/sessions/{session_id}/attachments",
            params=_query_params(request),
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    @router.get("/sessions/{session_id}/conversation/turns/{turn_id}")
    async def get_conversation_item(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        turn_id: str = Path(description="Stable conversation row identity"),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        instance, _ = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
            transcript=True,
        )
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path=f"/sessions/{session_id}/conversation/turns/{quote(turn_id, safe='')}",
            embedded_app=embedded_forge_app,
        )
        _ensure_history_success(response)
        # One full row can hold MBs of inline images: relay it unparsed, like a page.
        return _passthrough_json(response)

    @router.get("/sessions/{session_id}/tool-result/{tool_use_id}")
    async def get_tool_result(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        tool_use_id: str = Path(description="tool_use_id of the result to fetch"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance, _ = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
            transcript=True,
        )
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path=(f"/sessions/{session_id}/tool-result/{quote(tool_use_id, safe='')}"),
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    @router.get("/sessions/{session_id}/tool-result/{tool_use_id}/preview")
    async def get_tool_result_preview(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        tool_use_id: str = Path(description="tool_use_id of the image result"),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """Byte-proxy a scaled-down JPEG tool-result preview from the owning instance.

        Unlike the sibling JSON routes this forwards raw image bytes; 404/501 from
        the owner pass through via ``_ensure_remote_success`` so the client can
        fall back to the full tool-result fetch.
        """
        instance, _ = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
            transcript=True,
        )
        response = await _request_remote(
            instance,
            request,
            method="GET",
            params=_query_params(request),
            path=(f"/sessions/{session_id}/tool-result/{quote(tool_use_id, safe='')}/preview"),
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        headers = {
            name: value
            for name in ("cache-control", "etag", "x-preview-max-edge", "x-preview-edge")
            if (value := response.headers.get(name))
        }
        return Response(
            content=response.content,
            media_type=response.headers.get("content-type", "image/jpeg"),
            headers=headers,
        )

    @router.get("/sessions/{session_id}/help/requests")
    async def get_help_requests(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance, _ = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
        )
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path=f"/sessions/{session_id}/help/requests",
            params=_query_params(request),
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return payload if isinstance(payload, dict) else {"requests": []}

    @router.post("/sessions/{session_id}/help/requests/{request_id}/answer")
    async def answer_help_request(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        request_id: str = Path(description="Help request identifier"),
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance, _ = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
        )
        response = await _request_remote(
            instance,
            request,
            method="POST",
            path=f"/sessions/{session_id}/help/requests/{quote(request_id, safe='')}/answer",
            json_body=body,
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    @router.post("/sessions/{session_id}/room/{operation}")
    async def post_session_room(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        operation: str = Path(description="Room operation on the session's broker"),
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        instance, _ = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
        )
        response = await _request_remote(
            instance,
            request,
            method="POST",
            path=f"/sessions/{session_id}/room/{operation}",
            json_body=body,
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return JSONResponse(
            content=payload if isinstance(payload, dict) else {}, status_code=response.status_code
        )

    session_owners = (
        SessionOwners(session_owner_ttl_seconds) if session_owner_ttl_seconds is not None else None
    )
    #: Each node's projects-domain id ("thor", "mini-m6"), which session coordination stores
    #: for a parent: Guild id -> (projects id, or None for an older Forge without
    #: /instance; monotonic expiry). Refreshed in the background, never on a read.
    projects_ids: dict[str, tuple[str | None, float]] = {}
    projects_id_refreshing: set[str] = set()
    projects_id_failing: set[str] = set()

    projects_ids_shared: set[tuple[str, str, str]] = set()

    def _report_shared_projects_id(projects_id: str, first: str, second: str) -> None:
        """Said once per pair: these Forges cannot be told apart by their parent links."""
        if (projects_id, first, second) in projects_ids_shared:
            return
        projects_ids_shared.add((projects_id, first, second))
        logger.error(
            "Forge instances %s and %s both call themselves %r in projects, so parents under "
            "that name carry no guild_instance_id. Set guild.instanceId or "
            "projects.instance_id on each.",
            first,
            second,
            projects_id,
        )

    async def _refresh_projects_id(request: Request, instance: RegisteredInstance) -> None:
        embedded = _uses_embedded_transport(instance)
        try:
            response = await _request_remote(
                instance,
                request,
                method="GET",
                path="/instance",
                embedded_app=embedded_forge_app,
                node_relay=not embedded,
                timeout=OWNER_HINT_TIMEOUT_SECONDS,
            )
            if response.status_code == status.HTTP_404_NOT_FOUND:
                value = None  # an older Forge without /instance: nothing to map
            else:
                _ensure_remote_success(response)
                payload = response.json()
                raw = payload.get("instance_id") if isinstance(payload, dict) else None
                value = raw if isinstance(raw, str) and raw else None
        except (httpx.RequestError, HTTPException, ValueError) as exc:
            # Not cached: the next read schedules another try. Said once per outage.
            if instance.id not in projects_id_failing:
                projects_id_failing.add(instance.id)
                logger.warning(
                    "Cannot read Forge instance %s's projects id; its sessions' parents "
                    "carry no guild_instance_id until it answers: %s",
                    instance.id,
                    describe_remote_failure(exc),
                )
            return
        finally:
            projects_id_refreshing.discard(instance.id)
        projects_id_failing.discard(instance.id)
        projects_ids[instance.id] = (value, time.monotonic() + session_owner_ttl_seconds)

    def _projects_id_map(request: Request, instances: list[RegisteredInstance]) -> dict[str, str]:
        """Projects-domain id -> Guild id for the caller's nodes, from what is known now.

        Unknown or stale nodes are refreshed in the background (one try at a time per
        node), so a read never waits on another node's identity.
        """
        if session_owner_ttl_seconds is None:
            return {}
        now = time.monotonic()
        mapping: dict[str, str] = {}
        shared: set[str] = set()
        for instance in instances:
            projects_id, expires = projects_ids.get(instance.id, (None, 0.0))
            if expires <= now and instance.id not in projects_id_refreshing:
                projects_id_refreshing.add(instance.id)
                background_tasks.add(
                    task := asyncio.create_task(_refresh_projects_id(request, instance))
                )
                task.add_done_callback(_refresh_done)
            if projects_id is None:
                continue
            if mapping.setdefault(projects_id, instance.id) != instance.id:
                shared.add(projects_id)
                _report_shared_projects_id(projects_id, mapping[projects_id], instance.id)
        return {name: guild_id for name, guild_id in mapping.items() if name not in shared}

    def _with_parent_guild_ids(
        request: Request, instances: list[RegisteredInstance], items: list[dict[str, Any]]
    ) -> None:
        """Add ``guild_instance_id`` to each item's parent; the stored id stays as it is.

        Absent means not known (yet): an id this caller's nodes do not name.
        """
        parents = [
            parent
            for item in items
            if isinstance(item.get("coordination"), dict)
            and isinstance(parent := item["coordination"].get("parent"), dict)
            and isinstance(parent.get("instance_id"), str)
            and "guild_instance_id" not in parent
        ]
        if not parents:
            return
        guild_ids = {instance.id for instance in instances}
        mapping = _projects_id_map(request, instances)
        for parent in parents:
            stored = parent["instance_id"]
            guild_id = stored if stored in guild_ids else mapping.get(stored)
            if guild_id is not None:
                parent["guild_instance_id"] = guild_id

    background_tasks: set[asyncio.Task[None]] = set()

    def _refresh_done(task: asyncio.Task[None]) -> None:
        """A background refresh never fails unseen: anything unexpected is an error."""
        background_tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logger.error(
                "Reading a Forge instance's projects id failed unexpectedly",
                exc_info=(type(error), error, error.__traceback__),
            )

    #: Nodes known to lack a notification route: (route, instance id) -> monotonic recheck
    #: time. Per route, so one route missing never hides another the node does serve.
    feedless_until: dict[tuple[str, str], float] = {}

    def _split_feedless(
        path: str, instances: list[RegisteredInstance]
    ) -> tuple[list[RegisteredInstance], set[str], float]:
        """The nodes to ask for ``path``, those remembered without it, and now."""
        now = time.monotonic()
        known = {i.id for i in instances if feedless_until.get((path, i.id), 0.0) > now}
        return [i for i in instances if i.id not in known], known, now

    def _remember_feedless(path: str, instance_id: str, now: float) -> None:
        if feedless_recheck_seconds is None:
            return
        feedless_until[(path, instance_id)] = now + feedless_recheck_seconds
        logger.info(
            "Forge instance %s has no %s route; asked again in %ss",
            instance_id,
            path,
            feedless_recheck_seconds,
        )

    def _no_feed_anywhere(feedless: set[str]) -> HTTPException:
        """Every node asked lacks the route: not an outage, so say so (404)."""
        return HTTPException(
            status.HTTP_404_NOT_FOUND,
            "No notifications feed on Forge instance(s) "
            f"{', '.join(sorted(feedless))} (an older Forge without the feed)",
            headers={FEEDLESS_INSTANCES_HEADER: ",".join(sorted(feedless))},
        )

    async def _guild_owner_of(session_id: str) -> str | None:
        """Which node of this host's Guild owns a session, for a clear refusal; None if unknown."""
        if guild_membership is None:
            return None
        try:
            async with httpx.AsyncClient(timeout=OWNER_HINT_TIMEOUT_SECONDS) as client:
                response = await client.get(
                    build_remote_url(
                        guild_membership.guild_url, "/api/v1/forge", f"/sessions/{session_id}"
                    ),
                    headers={OWNER_PROBE_HEADER: "1"},
                )
        except httpx.RequestError:
            return None
        if response.status_code != status.HTTP_200_OK:
            return None  # Refused or not found: no claim about where it is.
        try:
            payload = response.json()
        except ValueError:
            return None
        if not isinstance(payload, dict) or not payload.get("instance_id"):
            return None
        name, instance_id = payload.get("instance_name"), payload["instance_id"]
        return f"owned by {name or instance_id} ({instance_id}) in this Guild"

    async def _find_session_owner(  # the node-aware lookup for this router's routes
        service: InstanceService,
        principal: Principal,
        request: Request,
        session_id: str,
        **kwargs: Any,
    ) -> tuple[RegisteredInstance, dict[str, Any]]:
        remembered = await _remembered_owner(service, principal, request, session_id)
        if remembered is None:
            return await _search_session_owner(principal, request, session_id, **kwargs)
        owner, visible = remembered
        try:
            instance, payload = await _find_session_owner_anywhere(
                service, principal, request, session_id, candidates=[owner], **kwargs
            )
        except HTTPException as exc:
            session_owners.forget(session_id, owner.id)
            others = [instance for instance in visible if instance is not owner]
            if not others:  # a lone node: the usual search asks it, with the owner hint
                return await _search_session_owner(principal, request, session_id, **kwargs)
            # The others decide; when none has it, the remembered node's answer stands
            # (its own 404, or the failure that keeps "not found" from being claimed).
            try:
                return await _search_session_owner(
                    principal, request, session_id, candidates=others, **kwargs
                )
            except HTTPException as elsewhere:
                if elsewhere.status_code != status.HTTP_404_NOT_FOUND:
                    raise
                if exc.status_code == status.HTTP_404_NOT_FOUND:
                    raise elsewhere from exc  # not here, not there: with the owner hint
                raise exc from elsewhere
        session_owners.learn([(session_id, instance.id)])
        _with_parent_guild_ids(request, visible, [payload])
        return instance, payload

    async def _search_session_owner(
        principal: Principal, request: Request, session_id: str, **kwargs: Any
    ) -> tuple[RegisteredInstance, dict[str, Any]]:
        """Ask every node (or ``candidates``); a 404 names the owner when the Guild knows it.

        Not learned from: the first node to answer may not be the only one holding the id.
        """
        try:
            instance, payload = await _find_session_owner_anywhere(
                service, principal, request, session_id, **kwargs
            )
        except HTTPException as exc:
            if exc.status_code != status.HTTP_404_NOT_FOUND:
                raise
            if request.headers.get(OWNER_PROBE_HEADER):
                raise  # another facade is asking: report this node's answer, never ask back
            owner = await _guild_owner_of(session_id)
            if owner is None:
                raise
            how = (
                "A session credential reads only its own node: message it with send_message "
                "(relayed through the Guild), or read it through the Guild with your own identity."
                if _is_session_principal(principal)
                else f"Read it through the Guild ({guild_membership.guild_url})."
            )
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                f"Session {session_id} is not on this node; it is {owner}. {how}",
                headers=exc.headers,
            ) from exc
        if session_owners is not None:
            _with_parent_guild_ids(request, await _visible_instances(service, principal), [payload])
        return instance, payload

    async def _remembered_owner(
        service: InstanceService, principal: Principal, request: Request, session_id: str
    ) -> tuple[RegisteredInstance, list[RegisteredInstance]] | None:
        """The node remembered owning a session, if the caller may reach it, with the
        nodes the caller sees."""
        if session_owners is None or "instance_id" in request.query_params:
            return None
        if _local_session_scope(request):
            return None
        owner = session_owners.owner_of(session_id)
        if owner is None:
            return None
        visible = await _visible_instances(service, principal)
        found = next((instance for instance in visible if instance.id == owner), None)
        return (found, visible) if found is not None else None

    async def _guild_session_listing(
        request: Request,
        principal: Principal,
        listed: list[RegisteredInstance],
        params: list[tuple[str, str]],
    ) -> tuple[list[dict[str, Any]], list[SourceFailure]]:
        """The other nodes' sessions for a session's Guild-scope listing (LEX-1738).

        A session credential stays on its own node, so the other nodes are read without
        it, exactly as an anonymous caller would read them: the members of this host's
        registry, and the Guild this host belongs to, all at once. A node that refuses
        or does not answer is reported as a source failure; the session's own node
        already answered.
        """
        registry = await service.list_visible(
            principal, kind=InstanceKind.VOLUNDR, enabled_only=True
        )
        listed_ids = {instance.id for instance in listed}
        others = [
            instance
            for instance in registry
            if instance.id not in listed_ids and not _uses_embedded_transport(instance)
        ]

        async def read_node(instance: RegisteredInstance) -> list[dict[str, Any]]:
            response = await _request_remote(
                instance,
                request,
                method="GET",
                path="/sessions",
                params=params,
                node_relay=True,
                timeout=OWNER_HINT_TIMEOUT_SECONDS,
            )
            return [_with_instance(item, instance) for item in _session_list_payload(response)]

        async def read_guild(guild_url: str) -> list[dict[str, Any]]:
            async with httpx.AsyncClient(timeout=OWNER_HINT_TIMEOUT_SECONDS) as client:
                response = await client.get(
                    build_remote_url(guild_url, "/api/v1/forge", "/sessions"), params=params
                )
            return _session_list_payload(response)

        sources: list[tuple[str, str]] = [(instance.id, instance.name) for instance in others]
        reads = [read_node(instance) for instance in others]
        if guild_membership is not None:
            sources.append(("guild", guild_membership.guild_url))
            reads.append(read_guild(guild_membership.guild_url))
        results = await asyncio.gather(*reads, return_exceptions=True)
        items: list[dict[str, Any]] = []
        failures: list[SourceFailure] = []
        for (source_id, name), result in zip(sources, results, strict=True):
            if isinstance(result, httpx.RequestError | HTTPException | ValueError):
                failures.append(
                    source_failure(
                        instance_id=source_id, name=name, error=describe_remote_failure(result)
                    )
                )
                continue
            if isinstance(result, BaseException):
                raise result
            items += result
        return items, failures

    async def _sender_attestation(request: Request, principal: Principal) -> dict[str, Any]:
        """Who a session principal is, from its own (local) node, for a relay."""
        local = await _local_session_instance(service, principal, request, honour_selection=False)
        response = await _request_remote(
            local,
            request,
            method="GET",
            path=f"/sessions/{principal.bound_session_id}",
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        sender = response.json()
        return {
            "session_id": principal.bound_session_id,
            "session_name": sender.get("name") or "",
            "instance_name": local.name,
        }

    def _relay_answer(response: httpx.Response, session_id: str) -> JSONResponse:
        """The owning node's answer to a relay, with the reason when it refuses."""
        if response.status_code in {status.HTTP_401_UNAUTHORIZED}:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                RELAY_LOGIN_REQUIRED_DETAIL.format(session_id=session_id),
            )
        _ensure_remote_success(response)
        payload = response.json()
        return JSONResponse(
            content=payload if isinstance(payload, dict) else {},
            status_code=response.status_code,
        )

    def _logged_message(
        principal: Principal, session_id: str, body: dict[str, Any], *, relayed: bool = False
    ) -> tuple[LoggedMessage | None, dict[str, Any]]:
        """The entry for a message at this door, and the body with a request id of its own.

        Every place the message passes then speaks of it by the same id. Nothing changes
        while the log is off.
        """
        log: MessageLog | None = getattr(
            getattr(embedded_forge_app, "state", None), "message_log", None
        )
        if log is None:
            return None, body
        body = {**body, "request_id": body.get("request_id") or str(uuid4())}
        entry = _message_log_entry(principal, session_id, body, relayed=relayed)
        if entry is None:
            return None, body
        return log.relayed_message(entry) if relayed else log.message(entry), body

    async def _leaving(
        logged: LoggedMessage | None, session_host: str, session: object = None
    ) -> None:
        """Just before a message goes to another machine."""
        if logged is None:
            return
        name = session.get("name") if isinstance(session, dict) else None
        logged.describe(session_host=session_host, session_name=name)
        await logged.leaving()

    async def _relay_session_message(
        request: Request,
        principal: Principal,
        session_id: str,
        body: dict[str, Any],
        logged: LoggedMessage | None,
    ) -> JSONResponse:
        """A session's message to a session on another node (LEX-1710).

        This node verified the session credential; the message goes to the owning
        node's relay route without it, with the sender attested in the body. That node
        builds the peer message envelope and allows it for any session the sender's
        owner owns. A target no node of this Guild knows goes to the Guild this host
        belongs to (``guild.url``).
        """
        attested = await _sender_attestation(request, principal)
        if logged is not None:
            with contextlib.suppress(ValueError):  # a name the other node will refuse
                logged.describe(sender=_attested_sender(attested))
        relay_body = {"content": body.get("content", ""), "sender": attested}
        # The envelope fields a caller may add. The sender is attested above, from this
        # node's own session record, never taken from the body.
        for key in ("request_id", "in_reply_to", "urgent", "peer"):
            if key in body and body[key] not in (None, ""):
                relay_body[key] = body[key]
        forged = sorted(
            {"sender", "recipient", "relayed_by", "sent_at", "message_id"} & body.keys()
        )
        if forged:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"{', '.join(forged)} is stamped from your session credential and cannot be "
                "set in the request",
            )
        path = f"/sessions/{session_id}/messages/relayed"
        # ``instance_id`` names the target's node here, not this one.
        local = await _local_session_instance(service, principal, request, honour_selection=False)
        # The owner's registry, not the session's local-only view: the relay carries
        # no session credential to these nodes, only the attested sender.
        registry = await service.list_visible(
            principal, kind=InstanceKind.VOLUNDR, enabled_only=True
        )
        remotes = [
            instance
            for instance in registry
            if instance.id != local.id and not _uses_embedded_transport(instance)
        ]
        selected = request.query_params.get("instance_id")
        if selected:
            # The caller named the owning node: ask it alone. A node this registry does not
            # list goes to the Guild this host belongs to; without one, say so.
            remotes = [instance for instance in remotes if instance.id == selected]
            if not remotes and guild_membership is None:
                raise HTTPException(
                    status.HTTP_404_NOT_FOUND,
                    f"Instance {selected} is not a node of this Guild (instance_id names the "
                    "node that owns the session, from list_sessions)",
                )
        for instance in remotes:
            probe = await _request_remote(
                instance,
                request,
                method="GET",
                path=f"/sessions/{session_id}",
                node_relay=True,
                timeout=5.0,
            )
            if probe.status_code == status.HTTP_401_UNAUTHORIZED:
                raise HTTPException(
                    status.HTTP_403_FORBIDDEN,
                    RELAY_LOGIN_REQUIRED_DETAIL.format(session_id=session_id),
                )
            if probe.status_code != status.HTTP_200_OK:
                continue
            if logged is not None:
                await _leaving(logged, instance.name, _json_or_none(probe))
            response = await _request_remote(
                instance,
                request,
                method="POST",
                path=path,
                json_body=relay_body,
                node_relay=True,
                timeout=RELAY_TIMEOUT_SECONDS,
            )
            return _relay_answer(response, session_id)
        if guild_membership is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                f"Session not found: {session_id} (not on this node, and this host belongs "
                "to no Guild: set guild.url to reach sessions on other nodes)",
            )
        await _leaving(logged, guild_membership.guild_url)
        try:
            async with httpx.AsyncClient(timeout=RELAY_TIMEOUT_SECONDS) as client:
                response = await client.post(
                    build_remote_url(guild_membership.guild_url, "/api/v1/forge", path),
                    json=relay_body,
                    # The Guild knows every node: it routes to the named one, or says it is
                    # not a node of the Guild.
                    params={"instance_id": selected} if selected else None,
                )
        except httpx.RequestError as exc:
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY,
                f"The Guild at {guild_membership.guild_url} could not be reached: "
                f"{type(exc).__name__}",
            ) from exc
        return _relay_answer(response, session_id)

    @router.post("/sessions/{session_id}/messages/relayed")
    async def relay_message(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """A relayed session message from a member node: to the node owning the session.

        The owning node checks the target belongs to the same owner and delivers (LEX-1710).
        """
        if _is_session_principal(principal):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "A session sends through POST /sessions/{id}/messages on its own node",
            )
        logged, body = _logged_message(principal, session_id, body, relayed=True)
        return await send_logged(
            logged, _pass_relay_on(request, session_id, body, principal, logged)
        )

    async def _pass_relay_on(
        request: Request,
        session_id: str,
        body: dict[str, Any],
        principal: Principal,
        logged: LoggedMessage | None,
    ) -> Response:
        instance, target = await _find_session_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        if not _uses_embedded_transport(instance):
            await _leaving(logged, instance.name, target)
        with _passed_on(logged):
            response = await _request_remote(
                instance,
                request,
                method="POST",
                path=f"/sessions/{session_id}/messages/relayed",
                json_body=body,
                embedded_app=embedded_forge_app,
                node_relay=not _uses_embedded_transport(instance),
                timeout=RELAY_TIMEOUT_SECONDS,
            )
        return _relay_answer(response, session_id)

    @router.post("/sessions/{session_id}/messages")
    async def send_message(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        logged, body = _logged_message(principal, session_id, body)
        return await send_logged(
            logged, _send_message(request, session_id, body, principal, logged)
        )

    async def _send_message(
        request: Request,
        session_id: str,
        body: dict[str, Any],
        principal: Principal,
        logged: LoggedMessage | None,
    ) -> Response:
        """Send it to the session's node. ``logged`` when the message log is on."""
        if _is_session_principal(principal) and not request.query_params.get("instance_id"):
            local = await _local_session_instance(service, principal, request)
            probe = await _request_remote(
                local,
                request,
                method="GET",
                path=f"/sessions/{session_id}",
                embedded_app=embedded_forge_app,
                timeout=5.0,
            )
            if probe.status_code == status.HTTP_404_NOT_FOUND:
                return await _relay_session_message(request, principal, session_id, body, logged)
        elif _is_session_principal(principal):
            try:
                selected = await _resolve_target_instance(
                    service, principal, request.query_params["instance_id"]
                )
            except HTTPException as exc:
                # A node this host's registry does not list (the hub, seen from a member):
                # the Guild this host belongs to knows it (LEX-1738).
                if exc.status_code != status.HTTP_404_NOT_FOUND or guild_membership is None:
                    raise
                return await _relay_session_message(request, principal, session_id, body, logged)
            if not _uses_embedded_transport(selected):
                return await _relay_session_message(request, principal, session_id, body, logged)
        instance, target = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
        )
        if not _uses_embedded_transport(instance):
            await _leaving(logged, instance.name, target)
        with _passed_on(logged):
            response = await _request_remote(
                instance,
                request,
                method="POST",
                path=f"/sessions/{session_id}/messages",
                json_body=body,
                # The in-process Forge records a sending session's node from this (LEX-1910).
                extra_headers=(
                    {SENDER_NODE_HEADER: instance.name}
                    if _uses_embedded_transport(instance)
                    else None
                ),
                embedded_app=embedded_forge_app,
            )
        _ensure_message_delivered(response)
        payload = response.json()
        return JSONResponse(
            content=payload if isinstance(payload, dict) else {}, status_code=response.status_code
        )

    @router.api_route("/sessions/{session_id}/message-deliveries/{request_id}", methods=["GET"])
    @router.api_route(
        "/sessions/{session_id}/message-deliveries/{request_id}/{operation}", methods=["POST"]
    )
    async def message_delivery(
        request: Request,
        session_id: str,
        request_id: str = Path(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9._:-]+$"),
        operation: str | None = None,
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        if request.method == "POST" and operation not in ("claim", "settle"):
            raise HTTPException(404, "Unknown delivery operation")
        instance, _ = await _find_session_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        # GET has no operation path segment. Never treat an unrelated query
        # parameter as part of a forwarded URL.
        suffix = f"/{operation}" if request.method == "POST" else ""
        response = await _request_remote(
            instance,
            request,
            method=request.method,
            path=f"/sessions/{session_id}/message-deliveries/{request_id}{suffix}",
            json_body=body if request.method == "POST" else None,
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        return JSONResponse(content=response.json(), status_code=response.status_code)

    # One handler serves every secret-request route; each route and method gets its own
    # operation id so the OpenAPI document stays valid.
    @router.api_route(
        "/sessions/{session_id}/secret-requests",
        methods=["GET"],
        operation_id="list_session_secret_requests",
    )
    @router.api_route(
        "/sessions/{session_id}/secret-requests",
        methods=["POST"],
        operation_id="create_session_secret_request",
    )
    @router.api_route(
        "/sessions/{session_id}/secret-requests/{request_id}",
        methods=["GET"],
        operation_id="get_session_secret_request",
    )
    @router.api_route(
        "/sessions/{session_id}/secret-requests/{request_id}/{operation}",
        methods=["POST"],
        operation_id="operate_session_secret_request",
    )
    async def secret_request(
        request: Request,
        session_id: str,
        request_id: UUID | None = None,
        operation: str | None = None,
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """Secret requests, on the session's owning node.

        The body goes through as bytes and is never parsed here, so a malformed fulfil
        body cannot be echoed back in a 422. Forge's answer comes back as is: its status
        (409 for an ended session, 403 for a scoped token on fulfil) and the claim's
        ``Cache-Control: no-store``.
        """
        if operation is not None and operation not in SECRET_REQUEST_OPERATIONS:
            raise HTTPException(404, "Unknown secret request operation")
        instance, _ = await _find_session_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        path = f"/sessions/{session_id}/secret-requests"
        if request_id is not None:
            path += f"/{request_id}"
        if operation is not None:
            path += f"/{operation}"
        is_post = request.method == "POST"
        upstream = await _request_remote(
            instance,
            request,
            method=request.method,
            path=path,
            content_body=await request.body() if is_post else None,
            params=None if is_post else _query_params(request),
            extra_headers={"content-type": "application/json"} if is_post else None,
            embedded_app=embedded_forge_app,
        )
        headers: dict[str, str] = {}
        if cache := upstream.headers.get("cache-control"):
            headers["cache-control"] = cache
        return Response(
            content=upstream.content,
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type"),
            headers=headers,
        )

    @router.post("/sessions/playability", operation_id="check_session_playability")
    async def check_playability(
        request: Request,
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """Whether each persona can be played on its model's harness, on the Forge a session
        create would be placed on (the same instance resolution as ``POST /sessions``).

        Forge's answer and status go through unchanged; nothing is created.
        """
        requested_instance_id = body.get("instance_id") or body.get("instanceId")
        instance = await _resolve_target_instance(
            service,
            principal,
            str(requested_instance_id) if requested_instance_id else None,
            request=request,
            embedded_app=embedded_forge_app,
        )
        upstream = await _request_remote(
            instance,
            request,
            method="POST",
            path="/sessions/playability",
            json_body=body,
            params=None,
            embedded_app=embedded_forge_app,
        )
        return Response(
            content=upstream.content,
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type"),
        )

    @router.post("/sessions/{session_id}/mesh-identity", operation_id="issue_session_mesh_identity")
    async def mesh_identity(
        request: Request,
        session_id: str,
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """A session's mesh certificate, issued by the Forge node that owns the session.

        The body goes through as bytes, and so do Forge's status and its ``Cache-Control:
        no-store``: the certificate is for the one session that asked and is never cached.
        """
        instance, _ = await _find_session_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        upstream = await _request_remote(
            instance,
            request,
            method="POST",
            path=f"/sessions/{session_id}/mesh-identity",
            content_body=await request.body(),
            params=None,
            extra_headers={"content-type": "application/json"},
            embedded_app=embedded_forge_app,
        )
        headers: dict[str, str] = {}
        if cache := upstream.headers.get("cache-control"):
            headers["cache-control"] = cache
        return Response(
            content=upstream.content,
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type"),
            headers=headers,
        )

    @router.post(
        "/sessions/{session_id}/voice/client-secrets",
        operation_id="mint_session_voice_client_secret",
    )
    async def voice_client_secret(
        request: Request,
        session_id: str,
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """A session's realtime voice credential, minted by the Forge node that owns the session.

        The session's Skuld broker asks with its own Forge session credential for one voice call
        (``skuld.voice``). The body goes through as bytes, and so do Forge's status (409 no key,
        422 no minter, 502 the provider refused) and its ``Cache-Control: no-store``: the secret
        is for one call and is never cached.
        """
        instance, _ = await _find_session_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        upstream = await _request_remote(
            instance,
            request,
            method="POST",
            path=f"/sessions/{session_id}/voice/client-secrets",
            content_body=await request.body(),
            params=None,
            extra_headers={"content-type": "application/json"},
            embedded_app=embedded_forge_app,
        )
        headers: dict[str, str] = {}
        if cache := upstream.headers.get("cache-control"):
            headers["cache-control"] = cache
        return Response(
            content=upstream.content,
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type"),
            headers=headers,
        )

    @router.get("/sessions/{session_id}/memory-context", operation_id="get_session_memory_context")
    async def memory_context(
        request: Request,
        session_id: str,
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """A session's memory layers, from the Forge node that owns the session.

        Asked by the memory gateway with the session's own Forge credential. Forge's status
        and its ``Cache-Control: no-store`` go through unchanged.
        """
        instance, _ = await _find_session_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        upstream = await _request_remote(
            instance,
            request,
            method="GET",
            path=f"/sessions/{session_id}/memory-context",
            params=None,
            embedded_app=embedded_forge_app,
        )
        headers: dict[str, str] = {}
        if cache := upstream.headers.get("cache-control"):
            headers["cache-control"] = cache
        return Response(
            content=upstream.content,
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type"),
            headers=headers,
        )

    @router.post(
        "/sessions/{session_id}/memory/proposals", operation_id="post_session_memory_proposal"
    )
    async def memory_proposal_waiting(
        request: Request,
        session_id: str,
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """Tell the deciders of a session's project that its proposal waits, on the Forge
        node that owns the session. The memory gateway calls it with the session's own
        credential; Forge's answer goes through unchanged."""
        instance, _ = await _find_session_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        upstream = await _request_remote(
            instance,
            request,
            method="POST",
            path=f"/sessions/{session_id}/memory/proposals",
            json_body=await request.json(),
            params=None,
            embedded_app=embedded_forge_app,
        )
        return Response(
            content=upstream.content,
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type"),
        )

    @router.get("/memory/runs/{run_id}", operation_id="get_memory_run_owner")
    async def memory_run_owner(
        request: Request,
        run_id: str,
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """Who owns a workflow run, asked of every Forge node that may hold its sessions.

        The memory gateway asks with the person's own login. A node that has no session of
        the run (or none the caller owns) answers 404; any other refusal or failure is
        passed on, never read as "not there". Nodes that know the run give one answer: the
        owner and the union of the session ids.
        """
        instances = await _visible_instances(service, principal)
        results = await asyncio.gather(
            *[
                _request_remote(
                    instance,
                    request,
                    method="GET",
                    path=f"/memory/runs/{run_id}",
                    params=None,
                    embedded_app=embedded_forge_app,
                )
                for instance in instances
            ]
        )
        found: list[dict[str, Any]] = []
        for upstream in results:
            if upstream.status_code == status.HTTP_404_NOT_FOUND:
                continue
            _ensure_remote_success(upstream)
            found.append(upstream.json())
        if not found:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Run not found: {run_id}")
        return JSONResponse(
            {
                **found[0],
                "session_ids": sorted({sid for item in found for sid in item["session_ids"]}),
            },
            headers={"cache-control": "no-store"},
        )

    @router.post("/memory/ended", operation_id="get_memory_layers_ended")
    async def memory_layers_ended(
        request: Request,
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """When sessions and runs ended, asked of every Forge node.

        Only the memory gateway's service credential is admitted, by each node. The gateway
        deletes a layer once Forge says it is ``gone`` or ended long enough, so the answer is
        complete or there is none: every visible node must answer, and one that cannot fails
        the call rather than leaving its sessions to read as ``gone``.
        """
        body = await request.body()
        try:
            document = json.loads(body) if body else {}
        except ValueError as exc:
            raise HTTPException(422, "The request must be valid JSON") from exc
        if not isinstance(document, dict):
            raise HTTPException(422, "The request must be a JSON object")
        instances = await _visible_instances(service, principal)
        if not instances:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "No Forge node is visible to this caller, so nothing can be said about "
                "sessions or runs",
            )
        results = await asyncio.gather(
            *[
                _request_remote(
                    instance,
                    request,
                    method="POST",
                    path="/memory/ended",
                    json_body=document,
                    params=None,
                    embedded_app=embedded_forge_app,
                )
                for instance in instances
            ]
        )
        answers: list[dict[str, Any]] = []
        for upstream in results:
            _ensure_remote_success(upstream)
            answers.append(upstream.json())
        return JSONResponse(
            {
                kind: {
                    key: _merge_layer_ends([answer[kind][key] for answer in answers])
                    for key in answers[0][kind]
                }
                for kind in ("sessions", "runs")
            },
            headers={"cache-control": "no-store"},
        )

    @router.get("/sessions/{session_id}/logs")
    async def get_logs(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance, _ = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
        )
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path=f"/sessions/{session_id}/logs",
            params=_query_params(request),
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return payload if isinstance(payload, dict) else {"lines": []}

    @router.get("/sessions/{session_id}/logs/aggregate")
    async def get_aggregated_logs(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance, _ = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
        )
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path=f"/sessions/{session_id}/logs/aggregate",
            params=_query_params(request),
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return payload if isinstance(payload, dict) else {"lines": []}

    @router.get("/sessions/{session_id}/trace")
    async def get_session_trace(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance = await _find_trace_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
        )
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path=f"/sessions/{session_id}/trace",
            params=_query_params(request),
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return payload if isinstance(payload, dict) else {"spans": [], "lanes": []}

    @router.get("/sessions/{session_id}/trace/summary")
    async def get_session_trace_summary(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance = await _find_trace_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
        )
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path=f"/sessions/{session_id}/trace/summary",
            params=_query_params(request),
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    async def _proxy_session_file_api(
        request: Request,
        principal: Principal,
        session_id: str,
        *,
        method: str,
        path: str,
        carries_file: bool = False,
    ) -> httpx.Response:
        """A session file call on the owning node. *carries_file* (an upload) times it
        with ``session_file_stream`` instead of the short default (LEX-3349)."""
        instance, _ = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
        )
        timing: dict[str, Any] = (
            {
                "timeout": session_file_read_timeout_seconds,
                "connect_timeout": session_file_connect_timeout_seconds,
            }
            if carries_file
            else {}
        )
        extra_headers: dict[str, str] = {}
        for name in ("content-type", "accept"):
            value = request.headers.get(name)
            if value:
                extra_headers[name] = value
        body = await request.body()
        return await _request_remote(
            instance,
            request,
            method=method,
            path=path,
            params=_query_params(request),
            content_body=body if body else None,
            extra_headers=extra_headers,
            embedded_app=embedded_forge_app,
            **timing,
        )

    async def _stream_session_file(
        request: Request,
        principal: Principal,
        session_id: str,
        *,
        path: str,
        success_headers: Callable[[Mapping[str, str]], dict[str, str]],
    ) -> Response:
        """GET a session file from the owning node, streamed as it arrives (LEX-3349).

        The embedded Forge runs with this request's own ``receive``/``send`` (no copy in
        memory; its error answers reach the caller as it wrote them). A remote node is
        read with an httpx stream: an error answer maps as ``_ensure_remote_success``
        does, a 2xx is relayed with *success_headers* of the node's headers.
        """
        instance, _ = await _find_session_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        accept = {"accept": value} if (value := request.headers.get("accept")) else {}
        query = urlencode(_query_params(request)).encode()
        if _uses_embedded_transport(instance):
            if embedded_forge_app is None:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail="Embedded Forge target is not available in this process",
                )

            def adjust(status_code: int, raw: list[tuple[bytes, bytes]]) -> RawHeaders:
                if status_code >= 400:
                    return raw
                # Latin-1 maps every byte to one character and back: a header value
                # (a non-ASCII filename in content-disposition) goes on byte for byte.
                given = {
                    name.decode("latin-1").lower(): value.decode("latin-1") for name, value in raw
                }
                kept = {**body_headers(given), **success_headers(given)}
                return [
                    (name.encode("latin-1"), value.encode("latin-1"))
                    for name, value in kept.items()
                ]

            return EmbeddedPassthroughResponse(
                embedded_forge_app,
                method="GET",
                path=f"/api/v1/forge{path}",
                query_string=query,
                headers={**_forward_local_headers(request), **accept},
                client=request.scope.get("client"),
                on_start=adjust,
            )
        if presented_session_claims(request) is not None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=LOCAL_NODE_ONLY_DETAIL.format(instance_id=instance.id),
            )
        try:
            url = build_remote_url(instance.base_url, "/api/v1/forge", path)
            # httpx's read timeout is the gap between chunks: no total limit.
            client = await build_guild_httpx_client(
                instance,
                dial_url=instance.base_url,
                timeout_seconds=session_file_read_timeout_seconds,
                connect_timeout_seconds=session_file_connect_timeout_seconds,
            )
        except (ValueError, GuildTransportError) as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        try:
            upstream = await open_stream(
                client,
                "GET",
                url,
                params=_query_params(request),
                headers={**_forward_headers(request), **accept, **IDENTITY_ENCODING},
            )
            if not upstream.is_success:
                await read_and_close(upstream, client)
        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=502, detail=f"the node did not answer ({type(exc).__name__})"
            ) from exc
        if not upstream.is_success:
            # An error maps as everywhere else; any other answer (a redirect: the
            # client never follows one, see build_guild_httpx_client) is not the file.
            _ensure_remote_success(upstream)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"node {instance.id} answered {upstream.status_code} instead of the file",
            )
        return await relay_stream(
            upstream,
            client,
            label=f"{path} from node {instance.id}",
            headers={**body_headers(upstream.headers), **success_headers(upstream.headers)},
            media_type=upstream.headers.get("content-type", "application/octet-stream"),
        )

    @router.get("/sessions/{session_id}/files")
    async def list_session_files(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        response = await _proxy_session_file_api(
            request,
            principal,
            session_id,
            method="GET",
            path=f"/sessions/{session_id}/files",
        )
        _ensure_remote_success(response)
        payload = response.json()
        return payload if isinstance(payload, dict) else {"entries": []}

    @router.get("/sessions/{session_id}/files/download")
    async def download_session_file(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        return await _stream_session_file(
            request,
            principal,
            session_id,
            path=f"/sessions/{session_id}/files/download",
            success_headers=_download_headers,
        )

    @router.post("/sessions/{session_id}/files/resolve")
    async def resolve_session_file_link(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        """LEX-2110: resolve a host path the session wrote, on the session's own node."""
        response = await _proxy_session_file_api(
            request,
            principal,
            session_id,
            method="POST",
            path=f"/sessions/{session_id}/files/resolve",
        )
        _ensure_remote_success(response)
        payload = response.json()
        if not isinstance(payload, dict):
            raise HTTPException(502, "session node answered files/resolve with no record")
        return payload

    @router.post("/sessions/{session_id}/open-url/{request_id}/result")
    async def post_open_url_result(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        request_id: str = Path(
            pattern=OPEN_URL_REQUEST_ID_PATTERN, description="open-url request id (ou_…)"
        ),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """LEX-3033: the app's open-url result, on the session's own node.

        The node's 200, and its 400/409/410 (which carry the request's state), reach the
        caller whole; any other error as usual."""
        response = await _proxy_session_file_api(
            request,
            principal,
            session_id,
            method="POST",
            path=f"/sessions/{session_id}/open-url/{request_id}/result",
        )
        if response.status_code in _OPEN_URL_RESULT_STATUSES:
            return JSONResponse(response.json(), status_code=response.status_code)
        _ensure_remote_success(response)
        raise HTTPException(502, "session node answered open-url result unexpectedly")

    @router.get("/sessions/{session_id}/files/presented/{file_id}")
    async def download_presented_file(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        file_id: str = Path(description="Opaque presented-file id (present-file command)"),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        return await _stream_session_file(
            request,
            principal,
            session_id,
            path=f"/sessions/{session_id}/files/presented/{file_id}",
            success_headers=_presented_file_headers,
        )

    @router.put("/sessions/{session_id}/files/presented/{file_id}")
    async def store_presented_file(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        file_id: str = Path(pattern=PRESENTED_FILE_ID_PATTERN, description="present-file id"),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """The broker's durable copy of a presented file (control-plane F2), on the owning node.

        The bytes, their content type and the file-name header pass through unchanged, and
        Forge's answer comes back as is (404, 409 and 413 included), so the broker can tell
        a final refusal from a retryable one. The session credential stays local
        (``_request_remote`` refuses to forward it to another node).
        """
        # Bounded as it streams: Forge's own cap, if the operator set one (0: no limit),
        # refused at the edge. The body is forwarded as it arrives, never held whole.
        cap = presented_file_max_bytes
        declared = request.headers.get("content-length")
        if cap and declared and declared.isdigit() and int(declared) > cap:
            raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, _PRESENTED_TOO_LARGE)
        instance, _ = await _find_session_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )

        async def body() -> AsyncIterator[bytes]:
            received = 0
            async for chunk in request.stream():
                received += len(chunk)
                if cap and received > cap:
                    raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, _PRESENTED_TOO_LARGE)
                yield chunk

        passthrough = {
            name: value
            for name in (
                "content-type",
                "content-length",
                PRESENTED_FILE_NAME_HEADER,
                "retry-after",
            )
            if (value := request.headers.get(name)) is not None
        }
        upstream = await _request_remote(
            instance,
            request,
            method="PUT",
            path=f"/sessions/{session_id}/files/presented/{file_id}",
            content_stream=body(),
            extra_headers=passthrough,
            embedded_app=embedded_forge_app,
        )
        return Response(
            content=upstream.content,
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type"),
        )

    @router.post("/sessions/{session_id}/files/upload")
    async def upload_session_files(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        response = await _proxy_session_file_api(
            request,
            principal,
            session_id,
            method="POST",
            path=f"/sessions/{session_id}/files/upload",
            carries_file=True,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return payload if isinstance(payload, dict) else {"entries": []}

    @router.put("/sessions/{session_id}/files/upload")
    async def write_session_file(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        response = await _proxy_session_file_api(
            request,
            principal,
            session_id,
            method="PUT",
            path=f"/sessions/{session_id}/files/upload",
            carries_file=True,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    @router.post("/sessions/{session_id}/files/mkdir")
    async def mkdir_session_file(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        response = await _proxy_session_file_api(
            request,
            principal,
            session_id,
            method="POST",
            path=f"/sessions/{session_id}/files/mkdir",
        )
        _ensure_remote_success(response)
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    @router.delete("/sessions/{session_id}/files")
    async def delete_session_file(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        response = await _proxy_session_file_api(
            request,
            principal,
            session_id,
            method="DELETE",
            path=f"/sessions/{session_id}/files",
        )
        _ensure_remote_success(response)
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    @router.get("/chronicles/{session_id}/timeline")
    async def get_chronicle(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
        limit: int | None = Query(default=None),
    ) -> Any:
        instance, _ = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
        )
        params: list[tuple[str, str]] = []
        if limit is not None:
            params.append(("limit", str(limit)))
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path=f"/chronicles/{session_id}/timeline",
            params=params,
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        return response.json()

    # A side chat forks a session as Lexi does: read the session's chronicle,
    # then reforge it into a child on the same host. Both were missing from the
    # aggregate, so the fork 404'd here though each Forge serves them.
    @router.get("/sessions/{session_id}/chronicle")
    async def get_session_chronicle(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance, _ = await _find_session_owner(
            service,
            principal,
            request,
            session_id,
            embedded_app=embedded_forge_app,
        )
        response = await _request_remote(
            instance,
            request,
            method="GET",
            path=f"/sessions/{session_id}/chronicle",
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    @router.post("/chronicles/{chronicle_id}/reforge")
    async def reforge_chronicle(
        request: Request,
        chronicle_id: str = Path(description="Chronicle identifier"),
        instance_id: str | None = Query(
            default=None,
            description="The Forge holding the chronicle: the session it was read from",
        ),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        # A chronicle id names no owner the aggregate can look up, so the caller
        # names the Forge it read the chronicle from.
        instance = await _resolve_target_instance(service, principal, instance_id)
        response = await _request_remote(
            instance,
            request,
            method="POST",
            path=f"/chronicles/{chronicle_id}/reforge",
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return _with_instance(payload, instance) if isinstance(payload, dict) else {}

    # --- Skuld broker telemetry ingestion -----------------------------------
    # The in-instance Skuld broker POSTs trace spans, session events, and
    # chronicle-timeline entries back to the Forge API. These were missing
    # from the aggregate (same gap class as the activity/usage routes above),
    # so every session logged 404/405 noise. Session-keyed routes resolve the
    # owning instance; span/event telemetry carries no session id in the
    # path, so it forwards to the default backing instance (correct for
    # single-instance/mini deployments — the only place a broker reports to).

    async def _forward_to_default(
        request: Request,
        principal: Principal,
        *,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> httpx.Response:
        instance = await _resolve_target_instance(service, principal, None)
        return await _request_remote(
            instance,
            request,
            method=method,
            path=path,
            json_body=body,
            embedded_app=embedded_forge_app,
        )

    @router.post("/chronicles/{session_id}/timeline", status_code=status.HTTP_201_CREATED)
    async def post_chronicle_timeline(
        request: Request,
        session_id: str = Path(description="Volundr session identifier"),
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        instance, _ = await _find_session_owner(
            service, principal, request, session_id, embedded_app=embedded_forge_app
        )
        response = await _request_remote(
            instance,
            request,
            method="POST",
            path=f"/chronicles/{session_id}/timeline",
            json_body=body,
            embedded_app=embedded_forge_app,
        )
        _ensure_remote_success(response)
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    @router.post("/spans/start", status_code=status.HTTP_201_CREATED)
    async def span_start(
        request: Request,
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        response = await _forward_to_default(
            request, principal, method="POST", path="/spans/start", body=body
        )
        _ensure_remote_success(response)
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    @router.post("/spans/complete", status_code=status.HTTP_201_CREATED)
    async def span_complete(
        request: Request,
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        response = await _forward_to_default(
            request, principal, method="POST", path="/spans/complete", body=body
        )
        _ensure_remote_success(response)
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    @router.post("/spans/{span_id}/finish")
    async def span_finish(
        request: Request,
        span_id: str = Path(description="Trace span identifier"),
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        response = await _forward_to_default(
            request, principal, method="POST", path=f"/spans/{span_id}/finish", body=body
        )
        _ensure_remote_success(response)
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    @router.post("/events", status_code=status.HTTP_201_CREATED)
    async def post_event(
        request: Request,
        body: dict[str, Any] = Body(default_factory=dict),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        response = await _forward_to_default(
            request, principal, method="POST", path="/events", body=body
        )
        _ensure_remote_success(response)
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    return router
