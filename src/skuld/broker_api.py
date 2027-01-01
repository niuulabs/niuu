"""FastAPI composition and HTTP route handlers for the Skuld broker."""

import asyncio
import hashlib
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import socket
import time
import uuid
from collections import deque
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import anyio
import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from niuu.adapters.identity_headers import parse_roles_header
from niuu.build_identity import build_identity
from niuu.cap_telemetry import health_counts
from niuu.domain.broker_contract import BROKER_CONTRACT
from niuu.domain.conversation_timeline import resolve_timeline_turn
from niuu.domain.history_paging import InvalidHistoryCursorError
from niuu.domain.json_text import json_text_safe
from niuu.domain.message_author import MessageAuthor
from niuu.domain.notifications import IDEMPOTENCY_KEY_PATTERN, MAX_ATTACHMENTS
from niuu.domain.presented_files import (
    PRESENTED_ARTIFACT_KEY_FIELD,
    PRESENTED_ARTIFACT_KEY_PATTERN,
    PRESENTED_FILE_LIVE_CACHE,
    PRESENTED_FILES_QUOTA_STATUS,
    PRESENTED_VERSION_LABEL_FIELD,
    presented_artifact_provider_key,
    presented_file_safety_headers,
    presented_version_label,
)
from niuu.domain.presented_placement import ANCHOR_KEY, NAMES_KEY, presenting_call_anchor
from niuu.domain.text_projection import projection_revision
from niuu.domain.tool_output import is_tool_output_placeholder, lacks_tool_output
from niuu.forge_mcp.models import ForgeApiError
from niuu.room_access import (
    ROOM_CALLER_SESSION_HEADER,
    ROOM_ROLE_HEADER,
    ROOM_ROLE_RANK,
    required_role_for_route,
)
from skuld.control_errors import NativeControlDismissError, NativeControlsUnsupportedError
from skuld.conversation_models import ConversationTurn, turn_record
from skuld.conversation_read import conversation_rows, wait_history_quiet
from skuld.conversation_shallow import SHALLOW_DETAIL, elide_turn, is_elided_input
from skuld.conversation_snapshot import ConversationSnapshotTooLargeError, prepare_history_page
from skuld.durable_tool_output import DurableToolOutput, ToolOutputUnavailableError
from skuld.event_log import FORGE_SESSIONS_PATH
from skuld.file_routes import register_file_routes
from skuld.forge_mcp.host import BrokerForgeMcpHost, keyed_attachment_file_id
from skuld.forge_mcp.routes import register_forge_mcp_routes
from skuld.harness_control import HarnessControl, HarnessControlError
from skuld.host_path_links import (
    LINK_CAPABILITIES,
    LinkPathError,
    LinkRoots,
    ResolvedLink,
    display_path,
    link_file_id,
    open_link,
    resolve_link,
)
from skuld.mcp_reconnect import McpReconnectError, McpReconnector
from skuld.memory_mcp.routes import register_memory_mcp_routes
from skuld.native_question_index import NativeTranscriptUnavailableError
from skuld.open_url import OpenUrlBook, register_open_url_routes
from skuld.path_security import (
    UnsafePathError,
    resolve_contained_path,
    resolve_path_in_roots,
)
from skuld.presented_durable import (
    SIDECARS,
    PresentedFileQuotaRefusedError,
    durable_record,
    is_refused,
    pending_record,
    pending_uploads,
    presented_versions,
    retry_presented_upload,
    upload_presented_file,
    write_pending_record,
)
from skuld.preview import PreviewMiddleware
from skuld.question_reconcile import RECONCILE_OWNER, NativeQuestionsUnsupportedError
from skuld.room_role_port import RoomRoleResolutionError
from skuld.voice.channel import register_voice_routes
from skuld.websocket_auth import author_from_headers
from skuld.workflow_steps import WorkflowOfferRefusedError, WorkflowStepNotHostedError
from volundr.log_aggregate import aggregate_workspace_logs

logger = logging.getLogger("skuld.broker")
_BUILD_IDENTITY = build_identity()
_broker_getter: Callable[[], Any] | None = None
_log_buffer: deque[dict] = deque()


class _BrokerProxy:
    """Resolve the replaceable broker singleton at each route access."""

    def __getattr__(self, name: str) -> Any:
        if _broker_getter is None:
            raise RuntimeError("Skuld broker API is not bound")
        return getattr(_broker_getter(), name)


broker = _BrokerProxy()
harness_control = HarnessControl(lambda: _broker_getter())
mcp_reconnector = McpReconnector()


def bind_broker(getter: Callable[[], Any], log_buffer: deque[dict]) -> None:
    """Bind route handlers to the broker singleton and its live log buffer."""
    global _broker_getter, _log_buffer
    _broker_getter = getter
    _log_buffer = log_buffer

    cfg = getter()._settings.ws_auth
    if cfg.enforce_ownership:
        app.state.identity = getter()._ws_identity
        from niuu.adapters.pat_revocation_middleware import PATRevocationMiddleware

        app.add_middleware(
            PATRevocationMiddleware, websocket_check_interval=cfg.websocket_check_interval
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager."""
    from niuu.observability import (
        configure_observability,
        instrument_httpx_client,
        shutdown_observability,
    )

    # Telegram embeds the bot credential in every Bot API URL. Suppress httpx's
    # request-level INFO records so the credential never enters a log record;
    # retain value redaction for Skuld/uvicorn-owned access-token messages.
    _redact_filter = _TokenRedactFilter()
    filtered_loggers = [
        logging.getLogger(name) for name in ("uvicorn", "uvicorn.access", "uvicorn.error")
    ]
    httpx_logger = logging.getLogger("httpx")
    filtered_loggers.append(httpx_logger)
    for filtered_logger in filtered_loggers:
        filtered_logger.addFilter(_redact_filter)
    previous_httpx_level = httpx_logger.level
    httpx_logger.setLevel(logging.WARNING)

    telemetry = configure_observability(
        broker._settings.observability,
        resource_attributes={
            "service.namespace": "skuld",
            "service.instance.id": broker.session_id,
            "niuu.session.id": broker.session_id,
        },
        component="skuld",
        default_service_name="skuld",
    )
    instrument_httpx_client(telemetry)
    # This broker process was spawned for one session, by a Volundr request
    # that (per CoreSessionContributor) set TRACEPARENT/TRACESTATE in this
    # process's own env — the same mechanism Claude Code itself uses to
    # parent its spans. broker._settings.trace_context reads that back as
    # typed settings (config-first.md), not a bare os.environ read.
    # Attaching it here closes the chain end to end: Ravn -> Bifrost ->
    # Volundr -> Skuld -> Claude Code, all one trace. See
    # attach_ambient_context's docstring for the long-lived-session trade-off
    # this accepts.
    trace_context = broker._settings.trace_context
    inbound_carrier = {
        key: value
        for key, value in (
            ("traceparent", trace_context.traceparent),
            ("tracestate", trace_context.tracestate),
        )
        if value
    }
    if inbound_carrier:
        telemetry.attach_ambient_context(inbound_carrier)
    try:
        await broker.startup()
        yield
    finally:
        try:
            await broker.shutdown()
        finally:
            shutdown_observability()
            httpx_logger.setLevel(previous_httpx_level)
            for filtered_logger in filtered_loggers:
                filtered_logger.removeFilter(_redact_filter)


app = FastAPI(
    title="Skuld Broker",
    description="WebSocket broker for Claude Code CLI",
    version="0.3.0",
    lifespan=lifespan,
)

# Add CORS middleware — browser UI (hlidskjalf) is served from a different
# origin than the per-session Skuld pod, so cross-origin requests to /api/*
# need explicit CORS headers.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def require_loopback_secret(request: Request) -> None:
    """Admit only callers holding this broker start's loopback secret.

    Guards the routes a session's helpers call on the agent's behalf — present-file,
    session messaging, Claude hooks and the Forge MCP — so neither another host
    (the broker may bind 0.0.0.0) nor a spoofed tool can drive them.
    """
    if broker._session_runtime.accepts(request.headers.get("authorization")):
        return
    logger.warning(
        "Rejected %s %s: missing or invalid broker loopback token",
        request.method,
        request.url.path.replace("\n", " "),
    )
    raise HTTPException(
        status_code=401,
        detail="missing or invalid broker loopback token",
        headers={"WWW-Authenticate": "Bearer"},
    )


_LOOPBACK_GUARD = [Depends(require_loopback_secret)]


def _is_loopback_http_client(request: Request) -> bool:
    """Return whether the HTTP peer connected from a loopback address.

    Mirrors ``skuld.websocket_auth._is_loopback_ws_client`` for the HTTP
    request object.
    """
    client = getattr(request, "client", None)
    host = getattr(client, "host", None)
    return host in ("127.0.0.1", "::1", "localhost")


def _resolve_http_principal(request: Request, cfg) -> tuple[str, str, list[str]] | None:
    """Resolve identity projected by a trusted authentication proxy, for HTTP.

    Mirrors ``skuld.websocket_auth._resolve_ws_principal`` for a FastAPI
    ``Request`` — ``Request.headers`` is already case-insensitive, so this
    reads it directly rather than building a lowercase dict.
    """
    user_id = request.headers.get(cfg.user_id_header, "").strip()
    if not user_id:
        return None
    tenant_id = request.headers.get(cfg.tenant_header, "").strip()
    roles = parse_roles_header(request.headers.get(cfg.roles_header, ""))
    return user_id, tenant_id, list(roles)


async def _effective_room_role(request: Request) -> str | None:
    """Return the ONE canonical room role for this HTTP request.

    Every place in this module that needs a caller's room role — the
    ``_enforce_room_role`` middleware below, and every route handler that
    makes its own role-gated decision (room/message, room/direct, gate
    resolve, help answers) — calls this SAME function, so a request can
    never be admitted by the middleware under one role and then handled
    under a different one (that mismatch is what silently rewrote Ting's
    ``source: "ting"`` to ``room_viewer`` and 403'd replies to a waiting
    peer even though the middleware had already let the same request
    through as owner). "remote" mode's resolved role is cached briefly by
    the ``RemoteAuthorizationAdapter`` itself (``room_role_remote.kwargs
    .cache_ttl_seconds``), so a route handler's second call in the same
    request is a cache hit, not a second Forge round trip.

    A valid ``x-niuu-room-role`` header always wins outright — it is the
    session-proxy-verified stamp. Otherwise this defers entirely to
    ``ws_auth.room_role_source`` (see ``skuld.config.WsAuthConfig`` and
    ``skuld.websocket_lifecycle._resolve_room_role``, which mirrors this
    exactly so the WebSocket and HTTP legs of the same session never
    disagree):

    - "deployment" (the default — Kubernetes, OpenShell, VM, and any backend
      other than a proxy-fronted process): this pod's own auth boundary
      (ext_authz / enforce_ownership / the deployment's Gateway) already
      gates every caller who reaches this pod at all, and participants are
      not supported on these backends (invites are refused with 409), so a
      missing header simply means owner — identical to this pod's behavior
      before session_participants existed. VM invites are allowed: every
      browser request reaches a VM broker through Forge's session proxy,
      which always stamps the header; only Forge's own tunnel and the guest
      itself reach it without one. This is NOT gated on
      ``enforce_ownership``: a non-enforced Kubernetes deployment's nginx
      sidecar always sets x-forwarded-for on every request it proxies
      (charts/skuld/templates/nginx-configmap.yaml), so a loopback-based
      heuristic can never distinguish the genuine owner from anyone else on
      that backend — "deployment" mode does not try to.
    - "proxy" (rendered only for the process backend, by the local process
      launcher — volundr.adapters.outbound.local_process): the session proxy
      (niuu.session_proxy) resolves and stamps the header itself from
      session_participants grants, so trust it — a missing header means
      viewer, except a loopback caller carrying no x-forwarded-for (same-pod
      tooling a reverse proxy could never present as: tmux_interactive.py's
      present-file/hooks calls, Ravn/Ting service clients dialing
      localhost).
    - "remote" (Kubernetes/OpenShell/VM pods deliberately opted in — see
      ``PodManagerConfig.room_role_source``): asks Forge for this caller's
      grant via ``broker._room_role_resolver``
      (``skuld.room_role_remote.RemoteAuthorizationAdapter``). Returns
      ``None`` (a real "no grant" answer, never a default role) when the
      caller has no verified identity headers or no active grant. Raises
      ``RoomRoleResolutionError`` when Forge cannot be reached — callers must
      treat that as a deny, per ``.claude/rules/no-fallbacks.md``.
    """
    room_role = request.headers.get(ROOM_ROLE_HEADER, "").strip().lower()
    if room_role in ROOM_ROLE_RANK:
        return room_role
    cfg = broker._settings.ws_auth
    if cfg.room_role_source == "deployment":
        return "owner"
    if cfg.room_role_source == "remote":
        identity = _resolve_http_principal(request, cfg)
        if identity is None:
            # Same-pod tooling exception "proxy" mode already carries
            # (hooks, present-file, in-pod Ravn/Ting service clients dialing
            # localhost): a genuine loopback caller presenting no verified
            # identity headers AND no x-forwarded-for cannot be a browser routed
            # through the deployment's Gateway — only in-pod callers can present
            # as loopback with no XFF.
            if _is_loopback_http_client(request) and not request.headers.get("x-forwarded-for"):
                return "owner"
            return None
        user_id, tenant_id, roles = identity
        if broker._room_role_resolver is None:
            raise RoomRoleResolutionError(
                "ws_auth.room_role_source is 'remote' but no room_role_remote adapter "
                "was constructed — this should be unreachable (WsAuthConfig validates "
                "this at load time); check skuld broker startup logs."
            )
        return await broker._room_role_resolver.resolve_role(
            session_id=broker.session_id, user_id=user_id, tenant_id=tenant_id, roles=roles
        )
    if _is_loopback_http_client(request) and not request.headers.get("x-forwarded-for"):
        return "owner"
    return "viewer"


@app.middleware("http")
async def _enforce_room_role(request: Request, call_next):
    """Defense-in-depth room-role gate for every ``/api/*`` route.

    The session proxy (niuu.session_proxy) already enforces
    ``niuu.room_access.required_role_for_route`` before it ever dials this
    pod, using the SAME table — but this pod can also be reached directly
    (the generic proxy passthrough resolves only the coarse "may attach"
    guard before consulting the table, and a deployment backend routes the
    browser straight to this pod, bypassing the proxy's header stamping
    entirely). A viewer must not gain the run of every broker route just
    because one enforcement layer was skipped or misconfigured. See
    ``_effective_room_role`` for how a missing header is resolved.
    """
    # CORS preflight carries no credentials and must reach CORSMiddleware
    # unimpeded (added before this middleware, so it runs on the INSIDE —
    # this one is the outermost and sees the request first); gating it here
    # would break preflight for every legitimate browser client.
    if not request.url.path.startswith("/api/") or request.method == "OPTIONS":
        return await call_next(request)
    try:
        effective_role = await _effective_room_role(request)
    except RoomRoleResolutionError as exc:
        logger.error("Room role resolution failed: %s", exc)
        return JSONResponse({"detail": "Room role resolution unavailable"}, status_code=503)
    # Cached for the route handler (see _room_role_from_state): resolving a
    # second time mid-request could legitimately get a DIFFERENT answer once
    # "remote" mode's short cache TTL expires between the two calls, which
    # would otherwise desync a route handler's own role-gated decision from
    # what this middleware already enforced (or crash on a raw "remote"
    # RoomRoleResolutionError the handler never expected to see). Guarded on
    # hasattr: a real Starlette Request always has .state; only a bare test
    # double calling this middleware function directly might not.
    if hasattr(request, "state"):
        request.state.room_role = effective_role
    if effective_role is None:
        return JSONResponse(
            {"detail": "No active session_participants grant for this session"},
            status_code=403,
        )
    required_role = required_role_for_route(request.method, request.url.path.removeprefix("/api/"))
    if ROOM_ROLE_RANK[effective_role] < ROOM_ROLE_RANK[required_role]:
        return JSONResponse(
            {"detail": f"This route requires the {required_role} room role"},
            status_code=403,
        )
    return await call_next(request)


async def _room_role_from_state(request: Request) -> str:
    """Return the role _enforce_room_role already resolved for this request.

    Every role-gated route handler below calls this instead of resolving
    ``_effective_room_role`` a second time, so a request can never be
    admitted by the middleware under one role and then handled under a
    different one — the SAME guarantee ``_effective_room_role``'s own
    docstring describes, now actually held across the two calls instead of
    just the two functions. Falls back to a fresh resolution only when
    ``request.state`` was never populated (a unit test calling a route
    handler directly, bypassing the middleware) — real traffic always has
    ``_enforce_room_role`` run first, so this is a fallback for tests, not a
    routine path in production.
    """
    state = getattr(request, "state", None)
    role = getattr(state, "room_role", None)
    if role is not None:
        return role
    return await _effective_room_role(request)


@app.get("/health")
async def health() -> dict:
    """Health check endpoint."""
    startup = broker.startup_status()
    return {
        "status": "unhealthy" if startup["startup_state"] == "failed" else "healthy",
        "session_id": broker.session_id,
        **startup,
        **_BUILD_IDENTITY,
        "caps": health_counts(),
        "broker_contract": BROKER_CONTRACT,
        # Questions closed without an answer, per stage and reason, and the reconcile's
        # own failures, since this broker started (LEX-1979 f).
        "question_counts": dict(sorted(broker.question_reconcile_counts.items())),
        # Transport cap hits, e.g. interrupt_watchdog_hits (LEX-3002).
        "transport_counters": broker.transport_counters(),
    }


@app.get("/ready")
async def ready(response: Response) -> dict:
    """Readiness check endpoint."""
    startup = broker.startup_status()
    if not startup["ready"]:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return {"session_id": broker.session_id, **startup}


@app.websocket("/session")
async def websocket_endpoint(websocket: WebSocket) -> None:
    """WebSocket endpoint for browser chat."""
    await broker.handle_websocket(websocket)


@app.websocket("/ws/cli/{session_id}")
async def cli_websocket_endpoint(websocket: WebSocket, session_id: str) -> None:
    """WebSocket endpoint for Claude Code CLI (via --sdk-url)."""
    await broker.handle_cli_websocket(websocket, session_id)


# --- Broker Log API ---


@app.get("/api/logs")
async def get_broker_logs(
    lines: int = Query(default=100, ge=1, le=2000),
    level: str = Query(default="DEBUG"),
) -> dict:
    """Return recent broker log entries from the in-memory ring buffer."""
    min_level = getattr(logging, level.upper(), logging.DEBUG)
    filtered = [entry for entry in _log_buffer if logging.getLevelName(entry["level"]) >= min_level]
    tail = list(filtered)[-lines:]
    return {
        "session_id": broker.session_id,
        "total": len(_log_buffer),
        "returned": len(tail),
        "lines": tail,
    }


@app.get("/api/logs/aggregate")
async def get_aggregate_logs(
    lines: int = Query(default=100, ge=1, le=2000),
    level: str = Query(default="DEBUG"),
    participants: str | None = Query(default=None),
    query: str = Query(default=""),
) -> dict:
    """Return interleaved broker, flock, and service logs from the session workspace."""
    requested_participants = (
        {item.strip() for item in participants.split(",") if item.strip()} if participants else None
    )
    payload = aggregate_workspace_logs(
        broker.workspace_dir,
        lines=lines,
        level=level,
        participants=requested_participants,
        query=query,
    )
    if not any(item.get("id") == "skuld" for item in payload.get("available_participants", [])):
        min_level = getattr(logging, level.upper(), logging.DEBUG)
        query_lower = query.casefold()
        broker_lines = []
        for index, entry in enumerate(_log_buffer):
            entry_level = str(entry.get("level") or "INFO").upper()
            entry_level_no = getattr(logging, entry_level, logging.INFO)
            message = str(entry.get("message") or "")
            source = str(entry.get("logger") or "skuld")
            if entry_level_no < min_level:
                continue
            if requested_participants and "skuld" not in requested_participants:
                continue
            if query_lower and not (
                query_lower in "skuld"
                or query_lower in source.casefold()
                or query_lower in message.casefold()
            ):
                continue
            created = entry.get("timestamp")
            timestamp = (
                datetime.fromtimestamp(float(created), tz=UTC)
                if isinstance(created, (int, float))
                else datetime.now(UTC)
            )
            broker_lines.append(
                {
                    "id": f"skuld-buffer-{index}",
                    "timestamp": timestamp.isoformat(),
                    "level": entry_level,
                    "participant": "skuld",
                    "participant_label": "Skuld",
                    "participant_kind": "broker",
                    "source": source,
                    "message": message,
                    "sequence": index,
                    "stream": "memory",
                }
            )

        if _log_buffer:
            payload.setdefault("available_participants", []).insert(
                0,
                {"id": "skuld", "label": "Skuld", "kind": "broker"},
            )
        if broker_lines:
            all_lines = [*payload.get("lines", []), *broker_lines]
            all_lines.sort(key=lambda item: (str(item.get("timestamp") or ""), item.get("id", "")))
            payload["lines"] = all_lines[-lines:]
            payload["returned"] = len(payload["lines"])
            payload["filtered"] = int(payload.get("filtered") or 0) + len(broker_lines)
        payload["total"] = int(payload.get("total") or 0) + len(_log_buffer)
    payload["session_id"] = broker.session_id
    return payload


# --- Conversation History API ---


@app.get("/api/conversation/history")
async def get_conversation_history(
    detail: str = "full",
    history_protocol: int = 0,
    limit: int = 0,
    max_bytes: int = 0,
    cursor: str | None = None,
    turn_id: str | None = None,
    part_paging: bool = False,
) -> dict:
    """Return the conversation history with activity state.

    ``history_protocol=2`` pages drop older whole turns to fit the byte budget and
    never cut a turn; ``part_paging`` pages within a turn larger than the budget
    (``docs/forge/openclaw-session-orchestrator-guide.md``, "Bounded history pages").

    ``detail=shallow`` elides heavy ``tool_result`` content to lazy-load
    placeholders (see ``conversation_shallow``); the client fetches an
    individual result on demand via ``/api/conversation/tool-result/{id}``.
    """
    if history_protocol == 2:
        try:
            await wait_history_quiet(broker)
        except TimeoutError as exc:
            raise HTTPException(
                503, {"code": "history_busy", "recovery": "retry"}, headers={"Retry-After": "1"}
            ) from exc
    shallow = detail == SHALLOW_DETAIL
    is_active = (
        broker._transport is not None
        and broker._transport.is_alive
        and bool(broker._pending_assistant_content or broker._pending_reasoning_text)
    )
    # Build a short activity description for the UI
    last_activity = ""
    if is_active:
        if broker._pending_assistant_content:
            # Last ~100 chars of what the assistant is writing
            last_activity = broker._pending_assistant_content[-100:]
        elif broker._pending_reasoning_text:
            last_activity = "Thinking..."

    t_build = time.perf_counter()
    turns = conversation_rows(broker, omit_empty_participants=True)
    revision = projection_revision(turns)
    settled = [
        t
        for t in turns
        if not t.get("in_progress") and (t.get("metadata") or {}).get("status") != "in_progress"
    ]
    history_state = {
        "history_has_in_progress": len(settled) != len(turns),
        "history_settled_tail_id": settled[-1].get("id") if settled else None,
    }
    if turn_id is not None:
        target = resolve_timeline_turn(turns, turn_id)
        if target is None:
            raise HTTPException(404, "History item no longer exists in this projection")
        turns = [target]
    if not shallow and history_protocol != 2:
        turns = await _with_tool_output(turns)
    last_activity = json_text_safe(last_activity)
    build_ms = (time.perf_counter() - t_build) * 1000.0

    elide_ms = 0.0
    if shallow and history_protocol != 2:
        t_elide = time.perf_counter()
        turns = [elide_turn(d) for d in turns]
        elide_ms = (time.perf_counter() - t_elide) * 1000.0

    prep = {
        "layer": "skuld",
        "shallow": shallow,
        "turns": len(turns),
        "build_ms": round(build_ms, 1),
        "elide_ms": round(elide_ms, 1),
    }
    logger.info(
        "[perf] conversation prep shallow=%s turns=%d build=%.1fms elide=%.1fms",
        shallow,
        len(turns),
        build_ms,
        elide_ms,
    )
    result = {
        "turns": turns,
        "projection_revision": revision,
        "head_seq": broker._event_log_seq,
        "is_active": is_active,
        "last_activity": last_activity,
        "_prep": prep,
        # Seed the first paint after a reconnect with the authoritative activity
        # state + when it was entered, so a client doesn't have to wait for the
        # next SSE/activity report to know whether the session is active/idle/etc.
        "activity_state": broker._activity_state,
        "activity_state_since": broker._state_since_iso(broker._activity_state_since),
        # The stable turn anchor for the running elapsed (null ⇔ no turn in
        # flight). Mirrors the /activity report so a reconnect's first paint can
        # anchor "running Ns" to the prompt instant, not the coarse _since.
        "turn_started_at": (
            broker._state_since_iso(broker._turn_started_at)
            if broker._turn_started_at is not None
            else None
        ),
    }
    if broker._history_incomplete:
        # A restart could not rebuild the conversation from the durable log; these turns
        # are only what this process saw. Forge serves the durable history instead.
        result["history_incomplete"] = True
    if history_protocol != 2:
        if cursor:
            raise HTTPException(400, "cursor requires history_protocol=2")
        if part_paging:
            raise HTTPException(400, "part_paging requires history_protocol=2")
        return json_text_safe(result)
    if turn_id is not None or limit < 0 or max_bytes < 0:
        raise HTTPException(400, "Invalid history page request")
    try:
        return prepare_history_page(
            {**result, **history_state, "history_source": "gateway"},
            session_id=broker.session_id,
            max_turns=min(
                limit or broker._settings.conversation_recent_max_turns,
                broker._settings.conversation_recent_max_turns,
            ),
            max_bytes=min(
                max_bytes or broker._settings.conversation_recent_max_bytes,
                broker._settings.conversation_recent_max_bytes,
            ),
            cursor=cursor,
            part_paging=part_paging,
        )
    except InvalidHistoryCursorError as exc:
        raise HTTPException(
            409, {"code": "history_cursor_invalid", "recovery": "recent", "history_protocol": 2}
        ) from exc
    except ConversationSnapshotTooLargeError as exc:
        raise HTTPException(413, {"code": "history_page_too_large", "recovery": "retry"}) from exc
    except ValueError as exc:
        raise HTTPException(400, "Malformed history cursor") from exc


async def _with_tool_output(turns: list[dict]) -> list[dict]:
    """*turns* with the tool result texts a restart left in the durable log."""
    if not lacks_tool_output(turns):
        return turns
    try:
        return await _durable_tool_output().fill(turns)
    except ToolOutputUnavailableError as exc:
        raise HTTPException(503, str(exc)) from exc


async def _whole_tool_result(result: dict) -> dict:
    """*result* with its text, read from the durable log if a restart left it there."""
    if not is_tool_output_placeholder(result):
        return result
    try:
        return await _durable_tool_output().result(result)
    except ToolOutputUnavailableError as exc:
        raise HTTPException(503, str(exc)) from exc


def _durable_tool_output() -> DurableToolOutput:
    """Where the placeholders of this conversation are resolved.

    The local history file can hold some from an earlier restart while this one could not
    read the log, so there may be nothing to resolve them with.
    """
    if broker._durable_tool_output is None:
        raise ToolOutputUnavailableError(
            "This conversation's tool results are in the durable log, which this session did "
            "not restore from when it started"
        )
    return broker._durable_tool_output


@app.get("/api/conversation/tool-result/{tool_use_id}")
async def get_tool_result(tool_use_id: str) -> dict:
    """Return one full tool_result block by its tool_use_id.

    The lazy-load target for a shallow conversation: when a client expands an
    elided tool_result placeholder it fetches the full content here. Scans the
    completed turns and the in-flight turn for the matching block (the same
    authoritative data the conversation endpoint serves). 404 when no such
    tool_result exists in this session.
    """

    # P1 input elision (2026-07-12): the response also carries the matching tool_use's FULL
    # ``input`` so an elided-input card expands from the same lazy fetch. Use and result live
    # in DIFFERENT turns (assistant emits the use; the result rides the next user event), so
    # collect both across all sources. An input-only hit (tool still running) answers 200 with
    # empty content instead of 404 — the expand shows the input immediately.
    found_result: dict | None = None
    found_input = None

    sources = [turn.parts for turn in broker._conversation_turns]
    sources.append(list(broker._live_tool_details.get(tool_use_id, {}).values()))
    in_progress = broker._serialize_in_progress_turn()
    if in_progress is not None:
        sources.append(in_progress.get("parts", []))

    for parts in sources:
        for block in parts:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("id") == tool_use_id:
                candidate = block.get("input")
                if candidate is not None and not is_elided_input(candidate):
                    found_input = candidate
            elif block.get("type") == "tool_result" and block.get("tool_use_id") == tool_use_id:
                found_result = block
        if found_result is not None and found_input is not None:
            break

    if found_result is not None:
        found_result = await _whole_tool_result(found_result)
    if found_result is not None or found_input is not None:
        out = {
            "tool_use_id": tool_use_id,
            "content": (found_result or {}).get("content", ""),
            "is_error": bool((found_result or {}).get("is_error", False)),
        }
        if found_input is not None:
            out["input"] = found_input
        return out

    raise HTTPException(status_code=404, detail=f"tool_result not found: {tool_use_id}")


@app.get("/api/conversation/tool-result/{tool_use_id}/files/{file_uuid}")
async def download_send_user_file(tool_use_id: str, file_uuid: str) -> FileResponse:
    """Serve a file from a matched native ``SendUserFile`` call/result pair."""
    try:
        canonical_uuid = str(uuid.UUID(file_uuid))
    except (ValueError, AttributeError):
        raise HTTPException(status_code=404, detail="SendUserFile attachment not found") from None
    if canonical_uuid != file_uuid.lower():
        raise HTTPException(status_code=404, detail="SendUserFile attachment not found")

    sources = [turn.parts for turn in broker._conversation_turns]
    in_progress = broker._serialize_in_progress_turn()
    if in_progress is not None:
        sources.append(in_progress.get("parts", []))

    call: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    for parts in sources:
        for block in parts:
            if not isinstance(block, dict):
                continue
            if (
                block.get("type") == "tool_use"
                and block.get("id") == tool_use_id
                and str(block.get("name") or "").lower() == "senduserfile"
            ):
                call = block
            elif (
                block.get("type") == "tool_result"
                and block.get("tool_use_id") == tool_use_id
                and not bool(block.get("is_error", False))
            ):
                result = block

    if call is None or result is None:
        raise HTTPException(status_code=404, detail="SendUserFile attachment not found")

    payload = (await _whole_tool_result(result)).get("content", {})
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            payload = {}
    attachments = payload.get("attachments", []) if isinstance(payload, dict) else []
    attachment = next(
        (
            item
            for item in attachments
            if isinstance(item, dict) and str(item.get("file_uuid") or "").lower() == canonical_uuid
        ),
        None,
    )
    if attachment is None:
        raise HTTPException(status_code=404, detail="SendUserFile attachment not found")

    raw_path = attachment.get("path")
    if not isinstance(raw_path, str) or not raw_path:
        raise HTTPException(status_code=404, detail="SendUserFile attachment not found")

    call_input = call.get("input") if isinstance(call.get("input"), dict) else {}
    requested = call_input.get("files", [])
    if not isinstance(requested, list) or raw_path not in requested:
        raise HTTPException(status_code=404, detail="SendUserFile attachment not found")

    try:
        resolved = Path(raw_path).expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        raise HTTPException(status_code=410, detail="file no longer available") from None
    if not resolved.is_file():
        raise HTTPException(status_code=410, detail="file no longer available")
    cap = broker._settings.max_presented_file_bytes
    if cap > 0 and resolved.stat().st_size > cap:
        raise HTTPException(status_code=413, detail="file exceeds max_presented_file_bytes")

    media_type = str(attachment.get("media_type") or "").strip()
    if not media_type:
        media_type = mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
    # The media type is the agent's own claim: never let it run on the origin (judge R16-1).
    return FileResponse(
        resolved,
        filename=resolved.name,
        media_type=media_type,
        headers=presented_file_safety_headers(media_type),
    )


# --- Capabilities API ---


class _SlashCommandRequest(BaseModel):
    """Request body for sending a slash command to the active transport."""

    command: str
    arguments: str = ""
    pane_id: str = ""


@app.get("/api/capabilities")
async def get_capabilities() -> dict:
    """Return transport capabilities so the frontend knows which controls to render."""
    if not broker._transport:
        raise HTTPException(status_code=503, detail="Transport not initialized")
    payload = asdict(broker._transport.capabilities)
    payload["room_prompt_resend"] = broker._room_bridge is not None
    payload.update(LINK_CAPABILITIES)
    return payload


@app.get("/api/plan")
async def get_plan() -> dict:
    """Claude's current plan/task list (from its TodoWrite tool), or empty if none."""
    plan = broker._current_plan
    if plan is None:
        return {"tasks": [], "counts": {"total": 0}}
    return {"tasks": plan.get("tasks", []), "counts": plan.get("counts", {})}


@app.get("/api/runtime-options")
async def get_runtime_options(refresh: bool = False) -> dict:
    """Native, session-scoped model/effort/tier catalog; never the TUI menu."""
    if not broker._transport:
        raise HTTPException(status_code=503, detail="Transport not initialized")
    if not broker._transport.capabilities.runtime_options:
        raise HTTPException(status_code=409, detail="Runtime options not supported")
    try:
        return await broker._transport.get_runtime_options(refresh=refresh)
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


class _RuntimeOptionsRequest(BaseModel):
    options: dict[str, Any]
    request_id: str | None = None


@app.post("/api/runtime-options")
async def set_runtime_options(body: _RuntimeOptionsRequest) -> dict:
    """Acknowledge next-turn settings, not a changed in-flight model or completed turn."""
    if not broker._transport:
        raise HTTPException(status_code=503, detail="Transport not initialized")
    if not broker._transport.capabilities.runtime_options:
        raise HTTPException(status_code=409, detail="Runtime options not supported")
    try:
        return await broker.handle_runtime_options(body.options, request_id=body.request_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/agents")
async def get_agents(include_finished: bool = False) -> dict:
    """Return active agents, optionally including recently completed subagents."""
    broker._reap_dead_teammates()
    agents = [broker._enrich_agent_row(agent) for agent in broker._running_agents.values()]
    if include_finished:
        agents.extend(broker._finished_agents)
    return {"agents": agents}


@app.get("/api/slash-commands")
async def get_slash_commands(refresh: bool = Query(True)) -> dict[str, Any]:
    """Return slash commands available in the active CLI session."""
    if not broker._transport:
        raise HTTPException(status_code=503, detail="Transport not initialized")
    commands = await broker.discover_slash_commands(refresh=refresh)
    return {"commands": commands, "count": len(commands)}


@app.post("/api/slash-commands/send")
async def send_slash_command(body: _SlashCommandRequest) -> dict[str, str]:
    """Dispatch a supported native action; `sent` is acceptance, not turn completion."""
    if not broker._transport:
        raise HTTPException(status_code=503, detail="Transport not initialized")
    command_text = "/" + body.command.strip().lstrip("/") + " " + body.arguments
    from skuld.effort import effort_argument

    argument = effort_argument(command_text)
    if argument is not None:
        try:
            await broker.handle_effort(argument)
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"status": "sent", "command": "/effort"}
    if not broker._transport.capabilities.slash_commands:
        raise HTTPException(status_code=501, detail="Slash commands not supported")
    command = body.command.strip()
    if not command:
        raise HTTPException(status_code=400, detail="Command is required")
    try:
        await broker._transport.send_control(
            "slash_command",
            command=command,
            arguments=body.arguments,
            pane_id=body.pane_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (RuntimeError, TimeoutError) as exc:
        # A timeout may have crossed the native boundary. Never retry a command
        # automatically (fork/review/compact may already have been accepted).
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    name = command.split(maxsplit=1)[0]
    if not name.startswith("/"):
        name = f"/{name}"
    return {"status": "sent", "command": name}


@app.post("/api/agy/hooks", dependencies=_LOOPBACK_GUARD)
async def receive_agy_hook(body: dict[str, Any]) -> dict[str, Any]:
    """Answer one Antigravity CLI command hook (posted by the agy hook bridge).

    The returned JSON is what agy reads from the hook's stdout, e.g. a PreToolUse
    decision, so it is the transport's answer and nothing else.
    """
    event = body.get("event")
    payload = body.get("payload")
    if not isinstance(event, str) or not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="expected {event: str, payload: object}")
    try:
        return await broker.handle_agy_hook(event, payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


class _McpReconnectRequest(BaseModel):
    servers: list[str] | None = Field(
        default=None, description="Servers to reconnect by name; every server when absent."
    )


@app.post("/api/mcp/reconnect")
async def reconnect_mcp(body: _McpReconnectRequest) -> dict[str, Any]:
    """Reconnect the session's MCP servers in place; one row per server, nothing silent.

    Each row is ``{name, status, reason, checked_at, source}`` (see ``skuld.mcp_reconnect``).
    """
    try:
        rows = await mcp_reconnector.reconnect(
            broker._transport, broker._effective_mcp_servers(), body.servers
        )
    except McpReconnectError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"servers": rows}


@app.get("/api/mcp/status")
async def mcp_status() -> dict[str, Any]:
    """The last state found per MCP server, with when and how; never a live reading."""
    return {"servers": mcp_reconnector.status(broker._effective_mcp_servers())}


@app.post("/api/claude/hooks", dependencies=_LOOPBACK_GUARD)
async def receive_claude_hook(payload: dict[str, Any]) -> dict[str, bool]:
    """Receive Claude Code HTTP hook callbacks for interactive tmux sessions."""
    await broker.handle_claude_hook(payload)
    return {"ok": True}


register_file_routes(app, lambda: broker)


@app.get("/api/preview/ports")
async def get_preview_ports() -> dict:
    """The ports this session listens on, for its Live preview pane.

    ``enabled: false`` when live preview is off for this session.
    """
    watcher = broker.preview_watcher
    if watcher is None:
        return {"enabled": False, "ports": []}
    return {"enabled": True, **watcher.snapshot()}


# Outermost: an app's own traffic on /preview/... never meets the broker's CORS
# handling or room-role gate (skuld.preview).
app.add_middleware(PreviewMiddleware, forwarder_provider=lambda: broker.preview_forwarder)
register_forge_mcp_routes(app, lambda: broker, dependencies=_LOOPBACK_GUARD)
register_memory_mcp_routes(app, lambda: broker, dependencies=_LOOPBACK_GUARD)
# The session voice channel at /voice: owner-only, answered 404 while it is off.
register_voice_routes(app, lambda: broker._voice_channel)

# open-url (LEX-3033): the shim's create/status routes hold the loopback token; the app's
# result arrives through Forge's proxy and is owner-gated by the room-role middleware. A
# result carrying the session's own loopback token is refused: the session's tools hold
# it, and the record must be the user's act, not the agent's.
open_url_book = OpenUrlBook(lambda: broker)
register_open_url_routes(
    app,
    open_url_book,
    dependencies=_LOOPBACK_GUARD,
    server_wait_seconds=lambda: broker._settings.open_url.server_wait_seconds,
    holds_session_token=lambda request: broker._session_runtime.accepts(
        request.headers.get("authorization")
    ),
)

# --------------------------------------------------------------------------- present-file
#
# The `present-file <path>` command (engine-agnostic PATH shim) lets a Forge agent hand the user a
# file from its session workspace or home. The broker stages a copy under a broker-owned directory
# on the persistence mount, mints an opaque file_id, and emits a self-contained `conversation.turn`
# (durable through PASS-1 rebuild and live broadcast). Both source and staging paths are resolved
# beneath their explicit roots, and the blob is served by opaque id rather than a client path. This
# is the in-app analogue of the harness SendUserFile tool.

_PRESENTED_ID_RE = re.compile(r"^pf_[0-9a-f]{32}$")
_ARTIFACT_KEY_RE = re.compile(PRESENTED_ARTIFACT_KEY_PATTERN)
# file_id -> staged realpath. Rebuilt from the self-describing staging dir on startup.
_presented_registry: dict[str, str] = {}
# Background durable-upload retries (F2), held so they are not garbage-collected.
_presented_upload_tasks: set[asyncio.Task] = set()


_PRESENTED_DIR_MODE = 0o700


def _presented_staging_dir() -> Path:
    """Broker-owned staging root, OUTSIDE the workspace (keeps the git tree pristine) and
    persistent (survives broker restart).

    Cluster sessions stage under ``{home}/.forge-presented`` on the session home mount. Local
    sessions have no such mount, so Forge configures ``presented_files_dir`` explicitly; that
    directory is created on demand.
    """
    configured = broker._settings.presented_files_dir
    if configured:
        root = Path(configured).expanduser()
        root.mkdir(mode=_PRESENTED_DIR_MODE, parents=True, exist_ok=True)
        return root.resolve(strict=True)
    home = Path(broker._settings.home_path)
    if not home.is_dir():
        raise FileNotFoundError(
            f"the session home {home} does not exist, and present-file stages under "
            f"{home}/.forge-presented: set home_dir (SKULD__HOME_DIR) to the session's "
            "home, or presented_files_dir to a staging directory"
        )
    return resolve_contained_path(home.resolve(strict=True), ".forge-presented")


def _rebuild_presented_registry() -> None:
    """Repopulate the file_id -> staged-path registry from the self-describing staging dir
    ({staging}/{file_id}/{basename}) so present-file cards keep resolving after a broker restart."""
    _presented_registry.clear()
    try:
        root = _presented_staging_dir()
        if not root.is_dir():
            return
        for entry in root.iterdir():
            if entry.is_symlink() or not entry.is_dir():
                continue
            if not _PRESENTED_ID_RE.fullmatch(entry.name):
                continue
            try:
                safe_entry = resolve_contained_path(root, entry.name, strict=True)
            except UnsafePathError:
                continue
            # The staged bytes are always ``content``; skip sidecars such as the
            # durable receipt (F2) so a rebuild never serves one in their place.
            files = sorted(
                item
                for item in safe_entry.iterdir()
                if item.is_file()
                and not item.is_symlink()
                and item.name not in SIDECARS
                and not item.name.startswith(".")
            )
            preferred = [item for item in files if item.name == "content"]
            if preferred or files:
                _presented_registry[entry.name] = str((preferred or files)[0])
    except (OSError, UnsafePathError) as exc:
        # The broker keeps serving; every present-file raises the same reason.
        logger.error("present-file: registry rebuild failed: %s", exc)


def _schedule_presented_retry(file_id: str, staged: Path, *, name: str, mime: str) -> None:
    task = asyncio.create_task(
        retry_presented_upload(broker, file_id, staged, name=name, mime=mime),
        name=f"present-file-durable-{file_id}",
    )
    _presented_upload_tasks.add(task)
    task.add_done_callback(_presented_upload_tasks.discard)


def _resume_presented_uploads() -> int:
    """Re-queue durable uploads that had not landed when the broker last stopped (F2).

    Call from the running event loop, after the registry rebuild."""
    if not broker.volundr_api_url or not broker.session_id:
        return 0
    try:
        root = _presented_staging_dir()
    except (OSError, UnsafePathError) as exc:
        logger.error("present-file: cannot scan staging for uploads: %s", exc)
        return 0
    pending = [item for item in pending_uploads(root) if _PRESENTED_ID_RE.fullmatch(item[0])]
    if not pending:
        return 0
    logger.info("present-file: resuming %d durable uploads", len(pending))

    async def resume_one_by_one() -> None:
        # One at a time: a restart with many files must not read them all into memory
        # at once, or send Forge a burst of uploads.
        for file_id, staged, name, mime in pending:
            await retry_presented_upload(
                broker, file_id, staged, name=name, mime=mime, immediate=True
            )

    task = asyncio.create_task(resume_one_by_one(), name="present-file-durable-resume")
    _presented_upload_tasks.add(task)
    task.add_done_callback(_presented_upload_tasks.discard)
    return len(pending)


def _staging_refusal(card: bool, status: int, code: str, message: str) -> HTTPException:
    """A present-file refusal: plain text as it always was, coded for ``card: false``.

    The ``forge-notify`` shim (the only ``card: false`` caller) reports ``code`` so a
    script can tell a full store from a file that is too large (LEX-3058).
    """
    if card:
        return HTTPException(status, message)
    return HTTPException(status, {"code": code, "message": message})


def _keyed_stage_request(body: dict, card: bool) -> tuple[str, int] | None:
    """``(idempotency_key, index)`` when a ``card: false`` stage names them, else ``None``."""
    key = body.get("idempotency_key")
    if key is None:
        return None
    if card:
        raise HTTPException(400, "idempotency_key goes with card: false only")
    if not isinstance(key, str) or not re.fullmatch(IDEMPOTENCY_KEY_PATTERN, key):
        raise _staging_refusal(
            card,
            400,
            "invalid_idempotency_key",
            f"idempotency_key must match {IDEMPOTENCY_KEY_PATTERN}",
        )
    index = body.get("index")
    if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < MAX_ATTACHMENTS:
        raise _staging_refusal(
            card,
            400,
            "invalid_index",
            f"index (the attachment's position) must be 0-{MAX_ATTACHMENTS - 1} "
            "with an idempotency_key",
        )
    return key, index


def _file_sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


async def _keyed_notification(key: str) -> dict | None:
    """What Forge has for a forge-notify key (duplicate or pending), or ``None``."""
    if not broker._settings.forge_mcp.enabled:
        return None
    host = broker._forge_mcp_toolbox().host
    if not isinstance(host, BrokerForgeMcpHost):
        return None
    try:
        return await host.keyed_send(key)
    except ForgeApiError as exc:
        raise _staging_refusal(
            False, exc.status or 503, exc.code or "forge_unreachable", str(exc.detail)
        ) from None


async def _reuse_keyed_stage(
    file_id: str, source: Path, key: str, index: int, *, name: str, mime: str
) -> dict | None:
    """The copy an earlier stage of this key and index left, when it holds these bytes.

    ``None`` when nothing usable was staged under ``file_id`` yet (never staged, or
    Forge refused the copy, which is then staged again), so the caller stages it. A
    copy is reused as it stands otherwise, durable or not (its upload keeps retrying,
    and notify waits for it). Different bytes answer ``{"duplicate": result}`` when Forge
    already has the key's notification, and are refused otherwise: one key is one
    notification, and its attachment ``index`` is already that copy.
    """
    dest_dir = _presented_staging_dir() / file_id
    staged = dest_dir / "content"
    if staged.is_symlink() or not staged.is_file():
        return None
    if is_refused(staged):
        # Forge refused this copy once (quota, a rotated token): it is not on Forge,
        # so stage it again under the same id instead of reusing a dead copy.
        shutil.rmtree(dest_dir, ignore_errors=True)
        _presented_registry.pop(file_id, None)
        return None
    same = await anyio.to_thread.run_sync(lambda: _file_sha256(staged) == _file_sha256(source))
    if not same:
        earlier = await _keyed_notification(key)
        if earlier is not None:
            # Forge already has this key's notification: a re-run with rebuilt bytes is
            # a duplicate, never a reason for a second notification.
            return {"duplicate": earlier}
        raise _staging_refusal(
            False,
            409,
            "idempotency_key_conflict",
            f"attachment {index} of this idempotency_key was already staged with other "
            "content (as " + file_id + "); one key is one notification, so send a "
            "different one with a new key",
        )
    _presented_registry[file_id] = str(staged)
    recorded = pending_record(staged) or {"name": name, "mime": mime}
    receipt = durable_record(staged)
    result: dict = {
        "file_id": file_id,
        "name": recorded["name"],
        "size": staged.stat().st_size,
        "mime": recorded["mime"],
    }
    if receipt and receipt.get("url"):
        result["url"] = receipt["url"]
    result["durable"] = receipt is not None
    result["reused"] = True
    logger.info("present-file: reused %s for a keyed retry, no card", file_id)
    return result


@app.post("/api/present-file", dependencies=_LOOPBACK_GUARD)
async def present_file(body: dict) -> dict:
    """Stage a host file, emit a durable present_file turn, and return its id/metadata.

    Loopback, in-session agent only (the `present-file` shim curls this). Body:
    ``{ "path": "<absolute host path>", "caption"?: str, "title"?: str,
    "artifact_key"?: str, "card"?: bool }``. With an ``artifact_key`` the file is the next
    version of that artifact (see :func:`present_host_file`).

    ``card: false`` (the ``forge-notify --attach`` shim, LEX-3058) stages the file and
    hands Forge its durable copy exactly the same way, but emits no transcript card:
    the notification that attaches the ``file_id`` is what the user sees.

    ``card: false`` may name the notification's ``idempotency_key`` and the attachment's
    ``index``: the file then gets the id that key and index always get, and a retry
    that stages the same bytes again reuses the copy already staged (``reused: true``)
    instead of making another one. Other bytes under the same key and index answer
    ``{"duplicate": <notify result>}`` when Forge already has that key's notification, and
    are refused otherwise (409 ``idempotency_key_conflict``).
    """
    card = (body or {}).get("card", True)
    if not isinstance(card, bool):
        raise HTTPException(400, "card must be true or false")
    keyed = _keyed_stage_request(body or {}, card)
    raw_path = str((body or {}).get("path") or "").strip()
    if not raw_path:
        raise _staging_refusal(card, 400, "path_required", "path is required")
    return await present_host_file(
        raw_path,
        caption=str((body or {}).get("caption") or "").strip() or None,
        title=str((body or {}).get("title") or "").strip() or None,
        artifact_key=_artifact_key((body or {}).get(PRESENTED_ARTIFACT_KEY_FIELD)),
        card=card,
        keyed=keyed,
    )


def _artifact_key(raw: object) -> str | None:
    """A present-file request's artifact key, or ``None``; a malformed one is a 400."""
    key = str(raw or "").strip()
    if not key:
        return None
    if _ARTIFACT_KEY_RE.fullmatch(key) is None:
        raise HTTPException(
            400,
            "artifact_key must be letters, digits, '.', '_' or '-', starting with a letter "
            "or digit (e.g. plan, spec, research-report)",
        )
    return key


async def present_peer_file(message: dict) -> dict:
    """A flock member's present-file, asked over the mesh (``type: present_file``).

    Members share this session's workspace volume but mount it at their own path, so
    ``path`` is relative to the workspace. The reply carries what the shim's caller
    gets, or ``{"status": "error", "error": ...}`` naming what to fix."""
    raw_path = str(message.get("path") or "").strip()
    try:
        if not raw_path or os.path.isabs(raw_path):
            raise HTTPException(
                400, "path must be relative to the session workspace (e.g. docs/plan.md)"
            )
        result = await present_host_file(
            os.path.join(broker.workspace_dir, raw_path),
            caption=str(message.get("caption") or "").strip() or None,
            title=str(message.get("title") or "").strip() or None,
            artifact_key=_artifact_key(message.get(PRESENTED_ARTIFACT_KEY_FIELD)),
            # The member shares the workspace, never this broker's home (its credentials).
            allow_home=False,
        )
    except HTTPException as exc:
        return {"status": "error", "error": str(exc.detail), "http_status": exc.status_code}
    return {"status": "complete", **result}


async def present_host_file(
    raw_path: str,
    *,
    caption: str | None,
    title: str | None,
    artifact_key: str | None,
    allow_home: bool = True,
    card: bool = True,
    keyed: tuple[str, int] | None = None,
) -> dict:
    """Stage ``raw_path`` (under the workspace, or home when ``allow_home``), make it
    durable, append its turn.

    A keyed file is the next version of that artifact: Forge records it under the
    session-scoped key with the file's id as the revision, and this broker labels it
    ``v<n>`` from the copies it has staged under the key. ``card=False`` (forge-notify)
    stages without a transcript card, under the id ``keyed`` gives when set. Raises
    ``HTTPException``."""
    workspace_root = os.path.realpath(os.path.abspath(broker.workspace_dir))
    home_root = os.path.realpath(os.path.abspath(broker._settings.home_path))
    candidate_source = os.path.realpath(os.path.abspath(os.path.expanduser(raw_path)))
    workspace_prefix = workspace_root.rstrip(os.sep) + os.sep
    home_prefix = home_root.rstrip(os.sep) + os.sep
    if candidate_source == workspace_root:
        safe_source = Path(workspace_root)
    elif candidate_source.startswith(workspace_prefix):
        safe_source = Path(candidate_source)
    elif allow_home and candidate_source == home_root:
        safe_source = Path(home_root)
    elif allow_home and candidate_source.startswith(home_prefix):
        safe_source = Path(candidate_source)
    elif not allow_home:
        raise HTTPException(
            400,
            "path is outside the session workspace: a flock member presents files it "
            f"wrote under the shared workspace ({workspace_root}).",
        )
    else:
        # LEX-1515: say which roots are allowed and how to get a scratch file in.
        raise _staging_refusal(
            card,
            400,
            "path_outside_roots",
            "path is outside the session roots: present-file accepts files under the "
            f"session workspace ({workspace_root}) or home ({home_root}). Copy scratch "
            "files there first, e.g. mkdir -p ~/tmp && cp /tmp/report.pdf ~/tmp/ "
            "(/tmp is outside both, on macOS and Linux).",
        )
    if not safe_source.exists():
        raise _staging_refusal(card, 404, "file_not_found", "no such file")
    if not safe_source.is_file():
        raise _staging_refusal(card, 400, "not_a_file", "not a regular file")
    size = safe_source.stat().st_size
    cap = broker._settings.max_presented_file_bytes
    if cap > 0 and size > cap:
        raise _staging_refusal(card, 413, "file_too_large", "file exceeds max_presented_file_bytes")

    name = title or safe_source.name
    source_path = _session_path(safe_source, workspace_root, home_root)
    mime = mimetypes.guess_type(safe_source.name)[0] or "application/octet-stream"
    version_label: str | None = None
    if keyed is None:
        file_id = "pf_" + uuid.uuid4().hex
    else:
        file_id = keyed_attachment_file_id(str(broker.session_id), *keyed)
        reused = await _reuse_keyed_stage(file_id, safe_source, *keyed, name=name, mime=mime)
        if reused is not None:
            return reused

    # Stage a COPY so a later /tmp GC or edit cannot change/lose what the user tapped.
    try:
        staging = _presented_staging_dir()
        dest_dir = staging / file_id
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = resolve_contained_path(dest_dir, "content", allow_root=False)
        partial = resolve_contained_path(dest_dir, ".content.partial", allow_root=False)
        # Counting and recording run with no await between them, so two presents of
        # one key never take the same number.
        if artifact_key is not None:
            version_label = presented_version_label(presented_versions(staging, artifact_key) + 1)
        # The pending record first, then the copy under a temporary name made visible
        # by one rename: a restart resumes every complete copy, never a partial one.
        write_pending_record(dest, name=name, mime=mime, artifact_key=artifact_key)
        # Off the event loop: a large file's copy must not stall every other request.
        await asyncio.to_thread(shutil.copyfile, safe_source, partial)
        os.replace(partial, dest)
    except (OSError, UnsafePathError) as exc:
        logger.error("present-file: staging copy failed: %s", exc)
        raise _staging_refusal(card, 500, "stage_failed", f"could not stage file: {exc}") from None
    _presented_registry[file_id] = str(dest)

    # F2: hand Forge a durable copy so the file outlives this broker; its URL goes in
    # the turn. A failure never fails present-file: it is retried in the background.
    try:
        receipt = await upload_presented_file(
            broker,
            file_id,
            dest,
            name=name,
            mime=mime,
            timeout=broker._settings.presented_durable.inline_upload_timeout_seconds,
        )
    except PresentedFileQuotaRefusedError as exc:
        # LEX-1514: the host has no room for another durable copy. Fail present-file
        # loudly (the shim exits non-zero with this text) instead of presenting a file
        # that disappears when the session stops.
        _presented_registry.pop(file_id, None)
        shutil.rmtree(dest_dir, ignore_errors=True)
        raise _staging_refusal(
            card, PRESENTED_FILES_QUOTA_STATUS, "storage_full", str(exc)
        ) from None
    if receipt is None and broker.volundr_api_url:
        _schedule_presented_retry(file_id, dest, name=name, mime=mime)
    url = (receipt or {}).get("url") or None
    result: dict = {"file_id": file_id, "name": name, "size": size, "mime": mime}
    if url:
        result["url"] = url
    result["durable"] = receipt is not None
    if not card:
        logger.info("present-file: staged %s (%d bytes) as %s, no card", repr(name), size, file_id)
        return result

    files = list(dict.fromkeys([os.path.basename(os.path.expanduser(raw_path)), safe_source.name]))
    turn = _build_present_file_turn(
        file_id,
        name,
        mime,
        size,
        caption,
        url=url,
        names={"files": [item for item in files if item], "title": title},
        # A flock member's call is not in this broker's open turn: nothing to anchor to.
        anchor=_present_file_anchor(files, title) if allow_home else None,
        artifact_key=artifact_key,
        version_label=version_label,
        source_path=source_path,
    )
    broker._append_turn(turn)
    await broker._channels.broadcast({"type": "conversation.turn", "turn": turn_record(turn)})
    if broker._work_sharer is not None:
        # A run's member: the run's room lists the file with the run's deliverables.
        await broker._work_sharer.presented(dict(turn.parts[0]["input"]))
    logger.info(
        "present-file: staged %s (%d bytes) as %s",
        repr(name),
        size,
        file_id,
    )
    if artifact_key is not None:
        # What a reviewer names this version by: Forge's artifact and revision ids.
        result[PRESENTED_ARTIFACT_KEY_FIELD] = artifact_key
        result["provider_key"] = presented_artifact_provider_key(broker.session_id, artifact_key)
        result["revision_id"] = file_id
        result[PRESENTED_VERSION_LABEL_FIELD] = version_label
    return result


def _session_path(source: Path, workspace_root: str, home_root: str) -> str:
    """Name a presented file by its place in the session, as the session's files are
    browsed: ``/workspace/<path>`` or ``/home/<path>``. Clients match the file's links in
    the conversation to its durable copy by it, after the session's files are gone."""
    resolved = str(source)
    # One root may sit inside the other (a project in the home, say): the deeper one names it.
    roots = sorted(
        (("/workspace", workspace_root), ("/home", home_root)),
        key=lambda item: len(item[1]),
        reverse=True,
    )
    for prefix, root in roots:
        if resolved == root:
            return prefix
        if resolved.startswith(root.rstrip(os.sep) + os.sep):
            return f"{prefix}/{os.path.relpath(resolved, root)}"
    raise ValueError(f"presented file {resolved!r} is outside the session roots")


def _present_file_anchor(files: list[str], title: str | None) -> dict | None:
    """Where in the agent's open turn this card is presented (LEX-2929), or ``None``.

    The card is recorded now, before the agent's turn ends and is recorded; the anchor
    (the open tool call that presented it, and the log seq the card's row is about to
    take) lets every read place the card after that call instead of above the whole turn.
    """
    durable = broker._settings.event_log_enabled and bool(broker.volundr_api_url)
    return presenting_call_anchor(
        broker._pending_assistant_parts,
        files=[item for item in files if item],
        title=title,
        seq=broker._event_log_seq + 1 if durable else None,
    )


def _build_present_file_turn(
    file_id: str,
    name: str,
    mime: str,
    size: int,
    caption: str | None,
    *,
    url: str | None = None,
    artifact_key: str | None = None,
    version_label: str | None = None,
    source_path: str | None = None,
    names: dict | None = None,
    anchor: dict | None = None,
) -> ConversationTurn:
    """Build a turn shared by live memory, durable log, and broadcast paths."""
    tool_input: dict = {"file_id": file_id, "name": name, "mime": mime, "size": size}
    if source_path:
        tool_input["path"] = source_path
    if caption:
        tool_input["caption"] = caption
    if url:
        tool_input["url"] = url
    if artifact_key:
        tool_input[PRESENTED_ARTIFACT_KEY_FIELD] = artifact_key
        tool_input[PRESENTED_VERSION_LABEL_FIELD] = version_label
    part = {"id": file_id, "name": "present_file", "type": "tool_use", "input": tool_input}
    return ConversationTurn(
        id=str(uuid.uuid4()),
        role="assistant",
        parts=[part],
        content=caption or name,
        metadata={
            "cost": None,
            "model": None,
            "usage": {},
            "present_file": True,
            **({NAMES_KEY: names} if names else {}),
            **({ANCHOR_KEY: anchor} if anchor else {}),
        },
    )


# --- Host-path links (LEX-2110) ---
#
# A link in a session's text names a host file as written (``~/agent/x.md``, an absolute
# path, a workspace-relative one). ``POST /api/files/resolve`` decodes it on this host and
# answers with a presented-file-shaped record. The file is served DIRECTLY from its place
# by the presented-file route: nothing is staged, no turn is emitted and nothing is
# uploaded to Forge, so opening a link never adds it to the session's documents.

#: Keys link file ids, so an id cannot be computed from a path. Per broker process:
#: ids die with the broker, like the in-memory map below.
_LINK_ID_KEY = secrets.token_bytes(hashlib.sha256().digest_size)
#: file_id -> the link it was minted for, and path -> its current id. One entry per
#: resolved path: a newer version of a file replaces the old id, so the map is bounded
#: by the files a session's owner opened. After a broker restart the app resolves the
#: link again (it resolves on every tap).
_linked_registry: dict[str, ResolvedLink] = {}
_linked_ids_by_path: dict[str, str] = {}


def _link_roots() -> LinkRoots:
    return LinkRoots(
        home=broker._settings.home_path,
        workspace=broker.workspace_dir,
        host=socket.gethostname(),
        max_bytes=broker._settings.max_presented_file_bytes,
    )


def _clear_link_registry() -> None:
    _linked_registry.clear()
    _linked_ids_by_path.clear()


def _forget_link(file_id: str) -> None:
    link = _linked_registry.pop(file_id, None)
    if link is not None and _linked_ids_by_path.get(str(link.path)) == file_id:
        _linked_ids_by_path.pop(str(link.path), None)


class _ResolveLinkRequest(BaseModel):
    """Body of ``POST /api/files/resolve``: the path exactly as the session wrote it."""

    path: str


@app.post("/api/files/resolve")
async def resolve_file_link(body: _ResolveLinkRequest) -> dict:
    """Resolve a host path a session wrote into a record ``GET /api/files/presented`` serves.

    200 ``{file_id, name, size, mime, path, display_path, host, source: "link"}``; 403 outside
    the session roots or secret-shaped; 404 no such file; 413 over the size cap; 422 not
    decodable. Owner-only: ``room_access`` lists it for no lower role.
    """
    roots = _link_roots()
    try:
        link = resolve_link(body.path, roots)
    except LinkPathError as exc:
        raise HTTPException(exc.status, exc.detail) from None
    file_id = link_file_id(_LINK_ID_KEY, str(broker.session_id or ""), link)
    previous = _linked_ids_by_path.get(str(link.path))
    if previous is not None and previous != file_id:
        _linked_registry.pop(previous, None)
    _linked_registry[file_id] = link
    _linked_ids_by_path[str(link.path)] = file_id
    name = link.path.name
    return {
        "file_id": file_id,
        "name": name,
        "size": link.size,
        "mime": mimetypes.guess_type(name)[0] or "application/octet-stream",
        "path": str(link.path),
        "display_path": display_path(link.path, roots.home),
        "host": roots.host,
        "source": "link",
    }


class LinkedFileShrankError(RuntimeError):
    """The linked file got shorter while it was being sent (content-length was promised)."""


async def _read_descriptor(fd: int, size: int):
    """Yield at most *size* bytes of an open file. The read runs in a worker thread that a
    cancellation waits for, so the descriptor is never closed under a running read."""
    remaining = size
    while remaining > 0:
        chunk = await anyio.to_thread.run_sync(os.read, fd, min(shutil.COPY_BUFSIZE, remaining))
        if not chunk:
            raise LinkedFileShrankError(
                f"linked file shrank while being served: {remaining} of {size} bytes missing"
            )
        remaining -= len(chunk)
        yield chunk


class _DescriptorResponse(StreamingResponse):
    """Stream an open file and close it when the response ends, however it ends: sent,
    failed, or the client gone before the first chunk (the body generator may never run)."""

    def __init__(self, fd: int, size: int, **kwargs: Any) -> None:
        self._fd: int | None = fd
        super().__init__(_read_descriptor(fd, size), **kwargs)

    def close_descriptor(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        os.close(fd)

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.close_descriptor()


async def _serve_linked_file(request: Request, file_id: str, link: ResolvedLink) -> Response:
    """Serve a resolved link to the session owner, from the descriptor that was checked.

    Viewers may open presented files but never links: a link reads the owner's host.
    The file is opened once and judged through that descriptor (``open_link``), so a
    file swapped after the check is never what is sent."""
    if await _room_role_from_state(request) != "owner":
        raise HTTPException(403, "linked files open only for the session owner")
    try:
        fd = open_link(link, _link_roots())
    except LinkPathError as exc:
        if exc.status == 410:
            _forget_link(file_id)
        raise HTTPException(exc.status, exc.detail) from None
    name = link.path.name
    media_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
    return _DescriptorResponse(
        fd,
        link.size,
        media_type=media_type,
        headers={
            "content-length": str(link.size),
            "content-disposition": _inline_disposition(name),
            "cache-control": PRESENTED_FILE_LIVE_CACHE,
            **presented_file_safety_headers(media_type),
        },
    )


def _inline_disposition(name: str) -> str:
    """``inline`` with the file name, as FileResponse would write it."""
    quoted = quote(name)
    if quoted != name:
        return f"inline; filename*=utf-8''{quoted}"
    return f'inline; filename="{name}"'


@app.get("/api/files/presented/{file_id}")
async def download_presented_file(file_id: str, request: Request) -> Response:
    """Serve a staged presented file by OPAQUE id (never a client path → traversal-safe)."""
    if not _PRESENTED_ID_RE.fullmatch(file_id):
        raise HTTPException(400, "invalid file_id")
    path = _presented_registry.get(file_id)
    if path is None and file_id in _linked_registry:
        return await _serve_linked_file(request, file_id, _linked_registry[file_id])
    if path is None:
        _rebuild_presented_registry()
        path = _presented_registry.get(file_id)
    if path is None:
        raise HTTPException(404, "unknown file_id")
    try:
        safe_path = resolve_path_in_roots(path, (_presented_staging_dir(),))
    except UnsafePathError:
        raise HTTPException(410, "file no longer available") from None
    if safe_path.is_symlink() or not safe_path.is_file():
        raise HTTPException(410, "file no longer available")
    # The name and type recorded at staging (the staged bytes are always called ``content``).
    recorded = pending_record(safe_path) or {}
    name = recorded.get("name") or safe_path.name
    media_type = recorded.get("mime") or mimetypes.guess_type(name)[0] or "application/octet-stream"
    # Agent-supplied: rendered inline like Forge's durable copy, never run on the origin
    # (judge R16-1). Every proxy in front of the broker inherits the policy.
    return FileResponse(
        path=safe_path,
        filename=name,
        media_type=media_type,
        content_disposition_type="inline",
        headers={
            "cache-control": PRESENTED_FILE_LIVE_CACHE,
            **presented_file_safety_headers(media_type),
        },
    )


class _SendMessageRequest(BaseModel):
    """Request body for session-to-session messaging."""

    session_id: str
    content: str


class _RoomMessageRequest(BaseModel):
    """Request body for a human message entering a room session."""

    content: str
    source: str = "external"
    participant_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    deliver_to_transport: bool = Field(
        default=True,
        description=(
            "Also hand the message to the broker's own CLI transport. Set false "
            "for room commentary addressed to no member, which would otherwise "
            "lazy-start a transport that has nothing to answer."
        ),
    )


class _DirectedRoomMessageRequest(BaseModel):
    """Request body for a directed human message entering a room session."""

    target_peer_id: str
    content: str
    source: str = "external"
    participant_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class _RoomNoticeRequest(BaseModel):
    """A notice for the room this session hosts: shown as its Coordinator, sent to no one."""

    content: str = Field(min_length=1)
    #: Keys the notice, so one posted again is shown once.
    notice_id: str = Field(min_length=1, max_length=200)
    metadata: dict[str, Any] = Field(default_factory=dict)


class _RoomOfferRequest(BaseModel):
    """A workflow run's offer, as its engine signed it, for the run's root to publish."""

    #: The ``step.offered`` payload exactly as the engine signed it.
    offer: dict[str, Any]
    #: The engine's attestation of ``offer`` (absent only where the mesh does not sign).
    attestation: dict[str, Any] | None = None


class _SessionRoomMessageRequest(BaseModel):
    """A member session speaking in a room this session hosts (stamped by Forge)."""

    room_id: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1)


class _ResendPromptRequest(BaseModel):
    """Request body for resending the configured initial prompt into a room."""

    source: str = "external"
    metadata: dict[str, Any] = Field(default_factory=dict)


class _RoomWorkflowEventRequest(BaseModel):
    """A deterministic event injected into the active workflow mesh."""

    event_type: str = Field(min_length=1)
    content: str = Field(min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)
    request_id: str = Field(min_length=1, max_length=200)
    source: str = "ting"


class _RoomJoinRequest(BaseModel):
    """Request body for joining a live room, as a person or an agent from another session."""

    participant_id: str
    display_name: str = ""
    environment_id: str
    room_id: str = ""
    capabilities: list[str] = Field(default_factory=list)
    surfaces: list[str] = Field(default_factory=lambda: ["skuld.room"])
    participant_type: str = "human"
    session_id: str = ""
    subscribes_to: list[str] = Field(default_factory=list)
    notice_context: str = ""


class _RoomHeartbeatRequest(BaseModel):
    """Request body for a joined participant's heartbeat/state updates."""

    participant_id: str
    status: str | None = None
    wakefulness: str | None = None
    attention_state: str | None = None


class _RoomLeaveRequest(BaseModel):
    """Request body for leaving a live Environment room."""

    participant_id: str
    reason: str = "left"


class _RoomCloseRequest(BaseModel):
    """Request body for closing a live Environment huddle."""

    room_id: str
    reason: str = "closed"
    summary: str = ""


@app.post("/api/message", dependencies=_LOOPBACK_GUARD)
async def send_message_to_session(body: _SendMessageRequest) -> dict:
    """Send a message to another session via Volundr's WS proxy.

    The broker injects its own auth token so the calling session
    never sees credentials.
    """
    if not broker.volundr_api_url:
        raise HTTPException(503, "Volundr API URL not configured")

    client = await broker._get_http_client()
    url = f"{FORGE_SESSIONS_PATH}/{body.session_id}/messages"
    try:
        resp = await client.post(url, json={"content": body.content})
        resp.raise_for_status()
    except httpx.HTTPStatusError as e:
        raise HTTPException(e.response.status_code, f"Volundr error: {e.response.text[:500]}")
    except httpx.RequestError as e:
        raise HTTPException(502, f"Failed to reach Volundr: {e}")

    return {"status": "sent", "target_session_id": body.session_id}


# Client-controllable metadata keys that let a sub-owner caller impersonate
# another participant or forge continuation state. ``participant_id`` picks
# WHICH registered room participant a directed message is attributed to
# (handle_directed_room_message reads it from metadata, not a separate
# argument — see broker.py). ``reply_context`` can override the SERVER's own
# tracked continuation state: niuu.collaboration.room.route_directed_message
# starts from its stored pending reply_context and then applies the caller's
# metadata OVER it, so a client-supplied reply_context silently replaces
# genuine case-continuation data. ``source`` inside metadata is stripped for
# the same reason as the top-level source field. Only the owner's own client
# may set any of these.
_SUB_OWNER_STRIPPED_METADATA_KEYS = frozenset({"participant_id", "reply_context", "source"})


def _sanitize_room_metadata(role: str, metadata: dict[str, Any]) -> dict[str, Any]:
    """Strip client-controllable identity/continuation fields for callers below owner."""
    if role == "owner":
        return dict(metadata)
    return {k: v for k, v in metadata.items() if k not in _SUB_OWNER_STRIPPED_METADATA_KEYS}


def _room_identity_fields(
    role: str, participant_id: str | None, source: str
) -> tuple[str | None, str]:
    """Derive (participant_id, source) a caller below owner may not choose.

    ``participant_id`` picks WHICH registered room participant a message is
    attributed to (broker.handle_human_room_message looks it up and, when
    found, records the message under that participant's identity in the
    huddle log). ``source`` is free text stamped into the transcript and
    trace attribution. A viewer or approver posting through this HTTP route
    must not be able to choose either: naming another participant's id would
    post AS that peer (e.g. a Ravn) with the broker's own credentials, and an
    arbitrary source string (e.g. "telegram") would misattribute the message
    to a channel the caller never came from. The session owner keeps full
    control of both fields — this only narrows sub-owner callers.
    """
    if role == "owner":
        return participant_id, source
    return None, f"room_{role}"


def _request_author(request: Request) -> MessageAuthor | None:
    """The verified person behind this request, for the message's author.

    Read only from the headers the session proxy stamps (like the room role): never from
    the body, so a caller below owner cannot name someone else as the author.
    """
    cfg = broker._settings.ws_auth
    return author_from_headers(
        request.headers,
        user_id_header=cfg.user_id_header,
        display_name_header=cfg.display_name_header,
    )


@app.post("/api/room/message")
async def send_room_message(request: Request, body: _RoomMessageRequest) -> dict:
    """Inject a human-originated message into the active room session."""
    role = await _room_role_from_state(request)
    participant_id, source = _room_identity_fields(role, body.participant_id, body.source)
    metadata = _sanitize_room_metadata(role, body.metadata)
    try:
        message_id = await broker.handle_human_room_message(
            body.content,
            source=source,
            participant_id=participant_id,
            metadata=metadata,
            deliver_to_transport=body.deliver_to_transport,
            author=_request_author(request),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))
    except LookupError as exc:
        raise HTTPException(404, str(exc))

    return {"status": "sent", "message_id": message_id}


@app.post("/api/room/direct")
async def send_directed_room_message(request: Request, body: _DirectedRoomMessageRequest) -> dict:
    """Inject a human-originated directed room message."""
    role = await _room_role_from_state(request)
    participant_id, source = _room_identity_fields(role, body.participant_id, body.source)
    if not broker._reply_context_consumption_allowed(body.target_peer_id, role):
        raise HTTPException(
            403,
            "This participant is awaiting an operator reply; only the session "
            "owner or an approver may answer it",
        )
    metadata = _sanitize_room_metadata(role, body.metadata)
    if participant_id:
        metadata = {**metadata, "participant_id": participant_id}
    try:
        message_id = await broker.handle_directed_room_message(
            body.target_peer_id,
            body.content,
            source=source,
            metadata=metadata,
            author=_request_author(request),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))
    except LookupError as exc:
        raise HTTPException(404, str(exc))

    return {"status": "sent", "message_id": message_id}


class _HarnessRestartRequest(BaseModel):
    launch_id: str = Field(
        min_length=1,
        description="The launch whose credential the new process must read.",
    )


@app.post("/api/harness/stop")
async def stop_harness() -> dict:
    """Stop this member's harness and broker work; the process stays up and idle.

    For a member of a workflow run's unit (its pod or sandbox cannot stop one member from
    outside). Idempotent. Unlisted in the room-role table, so owner only.
    """
    try:
        await harness_control.stop()
    except HarnessControlError as exc:
        raise HTTPException(exc.status, {"error": exc.code, "message": str(exc)}) from exc
    return {"status": "stopped"}


@app.post("/api/harness/restart")
async def restart_harness(body: _HarnessRestartRequest) -> dict:
    """Stop this member's harness and replace the process, re-reading its credential.

    409 ``credential_stale`` until the credential file carries ``launch_id``; the caller
    asks again. The process is replaced after this answer is sent.
    """
    try:
        await harness_control.restart(body.launch_id)
    except HarnessControlError as exc:
        raise HTTPException(exc.status, {"error": exc.code, "message": str(exc)}) from exc
    return {"status": "restarting"}


@app.post("/api/room/notice")
async def post_room_notice(body: _RoomNoticeRequest) -> dict:
    """Post a notice in this session's room (owner only: unlisted in the room-role table)."""
    try:
        await broker.post_room_notice(
            body.content, notice_id=body.notice_id, metadata=body.metadata
        )
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    return {"status": "posted", "notice_id": body.notice_id}


@app.post("/api/room/offer")
async def post_room_offer(body: _RoomOfferRequest) -> dict:
    """Publish a workflow offer on the run's mesh (owner only: unlisted in the room-role table).

    The run's engine signs the offer and hands it to the run's root here; the root checks the
    signature and publishes it verbatim, so every member that consumes its topic receives it.
    The same offer posted again is the same event.
    """
    try:
        return await broker.publish_workflow_offer(body.offer, body.attestation)
    except WorkflowStepNotHostedError as exc:
        raise HTTPException(404, str(exc)) from exc
    except WorkflowOfferRefusedError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@app.post("/api/room/session-message")
async def send_session_room_message(request: Request, body: _SessionRoomMessageRequest) -> dict:
    """Record a message a member session says in a room this session hosts.

    Forge stamps the calling session from its verified credential
    (``ROOM_CALLER_SESSION_HEADER``); the message is recorded as said by that session only
    when it is seated in the named room.
    """
    caller = request.headers.get(ROOM_CALLER_SESSION_HEADER, "").strip()
    if not caller:
        raise HTTPException(
            403,
            "A room message from a session must come through Forge with the calling session's "
            "credential; no calling session was stamped on this request",
        )
    try:
        message_id = await broker.handle_session_room_message(caller, body.room_id, body.content)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))
    except PermissionError as exc:
        raise HTTPException(403, str(exc))
    return {"status": "sent", "message_id": message_id, "room_id": body.room_id}


@app.post("/api/room/resend-prompt")
async def resend_room_initial_prompt(body: _ResendPromptRequest) -> dict:
    """Resend the configured initial prompt into the active room/flock session."""
    try:
        message_id = await broker.handle_resend_initial_prompt(
            source=body.source,
            metadata=body.metadata,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))

    return {"status": "sent", "message_id": message_id}


@app.post("/api/room/workflow-events")
async def publish_room_workflow_event(body: _RoomWorkflowEventRequest) -> dict:
    """Publish a typed continuation into the mesh with a stable event identity."""
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,200}", body.request_id):
        raise HTTPException(400, "Invalid request_id")
    try:
        event_id = await broker.handle_publish_mesh_event(
            body.event_type,
            body.content,
            source=body.source,
            payload=body.payload,
            request_id=body.request_id,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc
    return {"status": "published", "event_id": event_id, "event_type": body.event_type}


@app.post("/api/room/join")
async def join_room(body: _RoomJoinRequest) -> dict:
    """Join a person or an agent from another session to this room."""
    try:
        participant = await broker.join_environment(
            participant_id=body.participant_id,
            display_name=body.display_name,
            environment_id=body.environment_id,
            room_id=body.room_id,
            capabilities=body.capabilities or None,
            surfaces=body.surfaces or None,
            participant_type=body.participant_type,
            session_id=body.session_id,
            subscribes_to=body.subscribes_to or None,
            notice_context=body.notice_context,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))
    except PermissionError as exc:
        raise HTTPException(403, str(exc))

    return {"status": "joined", "participant": participant}


@app.post("/api/room/heartbeat")
async def heartbeat_room(body: _RoomHeartbeatRequest) -> dict:
    """Update a joined participant's presence in this room."""
    try:
        participant = await broker.heartbeat_environment(
            participant_id=body.participant_id,
            status=body.status,
            wakefulness=body.wakefulness,
            attention_state=body.attention_state,
        )
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))
    except LookupError as exc:
        raise HTTPException(404, str(exc))

    return {"status": "ok", "participant": participant}


@app.post("/api/room/leave")
async def leave_room(body: _RoomLeaveRequest) -> dict:
    """End a joined participant's membership of this room."""
    try:
        await broker.leave_environment(
            participant_id=body.participant_id,
            reason=body.reason,
        )
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    except PermissionError as exc:
        raise HTTPException(403, str(exc))

    return {"status": "left", "participant_id": body.participant_id}


@app.post("/api/room/close")
async def close_room(body: _RoomCloseRequest) -> dict:
    """Close a live Environment huddle, publishing its transcript for archival."""
    try:
        closed = await broker.close_environment_huddle(
            room_id=body.room_id,
            reason=body.reason,
            summary=body.summary,
        )
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))
    return {"status": "closed", **closed}


@app.get("/api/room/participants")
async def get_room_participants(environment_id: str | None = Query(default=None)) -> dict:
    """Return the current participants in the active room session.

    ``connected_people`` is apart from ``participants`` on purpose: the verified people with a
    live browser connection, ``[{"user_id", "display_name"}]``. They are not seated in the
    room, so nothing that routes to its participants sees them.
    """
    return {
        "participants": broker.get_room_participants(environment_id=environment_id),
        "connected_people": broker.connected_people(),
    }


class _HelpAnswerRequest(BaseModel):
    """Request body answering a peer's pending help request."""

    answer: str
    source: str = "external"


@app.get("/api/help/requests")
async def get_help_requests() -> dict:
    """Return peer help requests (genuine agent questions) for this session."""
    return {"requests": broker.list_help_requests()}


@app.post("/api/help/requests/{request_id}/answer")
async def answer_help_request(request: Request, request_id: str, body: _HelpAnswerRequest) -> dict:
    """Answer a pending help request; the answer routes to the asking peer."""
    role = await _room_role_from_state(request)
    source = body.source if role == "owner" else f"room_{role}"
    try:
        message_id = await broker.answer_help_request(
            request_id,
            body.answer,
            source=source,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"status": "answered", "message_id": message_id}


class _NativeControlDismissRequest(BaseModel):
    """Who dismisses a native-control card; Forge sets it to the verified caller."""

    dismissed_by: str = Field(default="", max_length=256)


@app.get("/api/native-controls")
async def list_native_controls(request: Request) -> dict:
    """Open native-control cards: age, menu state (live/gone/unknown) and counters."""
    if await _room_role_from_state(request) != "owner":
        raise HTTPException(403, "Only the session owner may inspect native controls")
    try:
        return broker.list_native_controls()
    except NativeControlsUnsupportedError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.post("/api/native-controls/{request_id}/dismiss")
async def dismiss_native_control(
    request: Request, request_id: str, body: _NativeControlDismissRequest
) -> dict:
    """Dismiss one native-control card without answering it (owner only, audited).

    The escape hatch for a card the automatic checks keep open. A verified identity
    header names the operator; otherwise the body's ``dismissed_by`` (Forge sets it
    from the caller it authenticated), else "session owner".
    """
    if await _room_role_from_state(request) != "owner":
        raise HTTPException(403, "Only the session owner may dismiss a native control")
    identity = _resolve_http_principal(request, broker._settings.ws_auth)
    dismissed_by = (identity[0] if identity else "") or body.dismissed_by.strip()
    try:
        control = await broker.dismiss_native_control(
            request_id, dismissed_by=dismissed_by or "session owner"
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except (NativeControlsUnsupportedError, NativeControlDismissError) as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"status": "dismissed", "control": control}


@app.post("/api/native-controls/reconcile")
async def reconcile_native_questions(request: Request) -> dict:
    """Check every open question against the CLI's session file now (owner only, LEX-1979).

    Closes each question the CLI has answered, never showed, or no longer shows, and
    keeps one whose menu is on screen. Each close is audited and reaches every client.
    """
    if await _room_role_from_state(request) != "owner":
        raise HTTPException(403, "Only the session owner may reconcile native questions")
    try:
        return await broker.reconcile_open_questions(trigger=RECONCILE_OWNER)
    except (NativeQuestionsUnsupportedError, NativeTranscriptUnavailableError) as exc:
        raise HTTPException(409, str(exc)) from exc


@app.get("/api/communication/routes")
async def get_communication_routes() -> dict:
    """Return active external communication routes for the live session."""
    return {"routes": broker.get_communication_routes()}


class _TokenRedactFilter(logging.Filter):
    """Redact bearer and channel credentials from log messages."""

    _patterns = (
        (re.compile(r"access_token=[^\s\"&]+"), "access_token=[REDACTED]"),
        (
            re.compile(r"(https?://api\.telegram\.org/bot)[^/\s\"]+"),
            r"\1[REDACTED]",
        ),
    )

    def _redact(self, value: object) -> object:
        original = value if isinstance(value, str) else str(value)
        redacted = original
        for pattern, replacement in self._patterns:
            redacted = pattern.sub(replacement, redacted)
        return redacted if redacted != original or isinstance(value, str) else value

    def filter(self, record: logging.LogRecord) -> bool:
        if hasattr(record, "msg"):
            record.msg = self._redact(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(self._redact(arg) for arg in record.args)
        elif isinstance(record.args, dict):
            record.args = {key: self._redact(value) for key, value in record.args.items()}
        return True


@app.get("/api/control-state")
async def get_control_state() -> dict:
    """Expose live controls and retained, explicitly non-answerable recovery cards."""
    return {
        "questions": [
            *broker._unrestored_questions.values(),
            *broker._pending_ask_user_questions.values(),
        ],
        "permissions": [
            *broker._unrestored_permissions.values(),
            *broker._pending_permission_requests.values(),
        ],
    }
