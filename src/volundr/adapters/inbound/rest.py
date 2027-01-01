"""FastAPI REST adapter for session management."""

import asyncio
import contextlib
import hashlib
import io
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path as FilePath
from typing import Any, Literal, cast
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response, status
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from niuu.adapters.inbound.auth import vouched_session
from niuu.adapters.inbound.logged_send import send_logged
from niuu.adapters.inbound.session_file_stream import (
    IDENTITY_ENCODING,
    body_headers,
    open_stream,
    read_and_close,
    relay_stream,
    stream_timeout,
)
from niuu.cap_telemetry import record_degraded
from niuu.domain.bookmark_cursor import (
    BOOKMARK_READER_MISMATCH,
    BookmarkReaderError,
    decode_reader,
    encode_reader,
)
from niuu.domain.broker_contract import BROKER_CONTRACT, contract_state
from niuu.domain.conversation_timeline import resolve_timeline_turn
from niuu.domain.credential_names import CredentialName
from niuu.domain.forge_peering import VouchedSession
from niuu.domain.guild_membership import GuildMembership
from niuu.domain.history_paging import InvalidHistoryCursorError
from niuu.domain.json_text import json_text_safe
from niuu.domain.message_log import MessageEntry, SenderProof, keeps_text
from niuu.domain.message_sender import (
    SENDER_NODE_HEADER,
    SenderError,
    is_owner_by_voice,
    parse_claimed_sender,
    sender_for_request_id,
    session_sender,
    text_for_model,
    user_sender,
)
from niuu.domain.notifications import notification_visible_to
from niuu.domain.open_url import OPEN_URL_REQUEST_ID_PATTERN
from niuu.domain.peer_envelope import (
    STAMPED_BODY_KEYS,
    RelayedSpeech,
    build_relayed_message,
    build_session_message,
)
from niuu.domain.peer_message import PEER_MESSAGE_FRAME, PeerAddress, PeerKind, PeerMessageError
from niuu.domain.presented_files import (
    PRESENTED_FILE_DURABLE_CACHE,
    PRESENTED_FILE_LIVE_CACHE,
    presented_file_safety_headers,
)
from niuu.domain.services.message_log import LoggedMessage, MessageLog
from niuu.domain.services.token_scope import (
    FORGE_NOTIFY_SCOPE,
    FORGE_SESSION_LIFECYCLE_SCOPE,
    FORGE_SESSION_MESSAGE_SCOPE,
    FORGE_SESSION_READ_SCOPE,
    FORGE_SESSION_TOKEN_USE,
    require_scope,
)
from niuu.domain.session_description import (
    DESCRIPTION_MAX_CHARS,
    SHORT_DESCRIPTION_MAX_CHARS,
    SessionDescriptionPatch,
)
from niuu.domain.session_endpoint import BROKER_UNAVAILABLE_HEADER, public_session_endpoint
from niuu.domain.session_icon import (
    ICON_CACHE_CONTROL,
    ICON_MAX_INPUT_BYTES,
    ICON_MEDIA_TYPE,
    ICON_SIZE,
    ICON_SIZES,
    icon_etag_header,
    if_none_match_hits,
)
from niuu.domain.session_voice import (
    SESSION_VOICE_ENDPOINT_KIND,
    SESSION_VOICE_PROTOCOL,
    voice_endpoint_from_chat,
)
from niuu.domain.text_projection import projection_revision
from niuu.domain.transcript_rebuild import mark_running_turn
from niuu.forge_mcp.models import ForgeMcpGrant
from niuu.room_access import ROOM_CALLER_SESSION_HEADER, ROOM_ROLE_HEADER
from skuld.conversation_shallow import SHALLOW_DETAIL, elide_turn, elide_turns, is_elided_input
from skuld.conversation_snapshot import (
    ConversationSnapshotTooLargeError,
    prepare_history_page,
    prepare_recent_snapshot,
)
from skuld.delivery_errors import NATIVE_CONTROL_PENDING_CODE
from skuld.tool_result_preview import (
    PREVIEW_EDGE_LIMIT,
    PREVIEW_MAX_EDGE,
    PREVIEW_MIN_EDGE,
    PreviewCache,
    PreviewUnavailableError,
    extract_image_bytes,
    generate_preview_jpeg,
    warm_previews_from_turns,
)
from volundr.adapters.inbound.auth import extract_principal, require_role
from volundr.adapters.inbound.conversation_voice import VOICE_DETAIL, voice_page
from volundr.adapters.inbound.durable_transcripts import DurableTranscripts
from volundr.adapters.inbound.forge_session_auth import (
    presents_scoped_credential,
    require_bound_session,
)
from volundr.adapters.inbound.launch_target import LaunchTarget, require_own_target
from volundr.adapters.inbound.rest_guild import own_instance
from volundr.adapters.inbound.rest_project_integrations import create_project_integrations_router
from volundr.adapters.inbound.rest_project_memory import create_project_memory_router
from volundr.adapters.inbound.rest_project_results import project_result
from volundr.adapters.inbound.rest_project_team import bearer_of, create_project_team_router
from volundr.adapters.inbound.rest_projects import (
    create_projects_router,
    create_session_projects_router,
)
from volundr.adapters.inbound.session_access import authorize_session
from volundr.adapters.inbound.session_message import (
    SESSION_DEAD_CLOSE_CODE,
    SESSION_STARTING_CLOSE_CODE,
    BrokerExchange,
    exchange_message,
)
from volundr.config import PermissionAutoApprovalConfig
from volundr.domain.execution_catalog import (
    ExecutionCatalogError,
    ExecutionCatalogNotFoundError,
    ExecutionPlanMismatchError,
    ExecutionSelectionError,
    HostPlacementError,
)
from volundr.domain.history_import import (
    HistoryImportConflictError,
    HistoryImportError,
    HistoryImportSessionNotFoundError,
    HistoryImportValidationError,
)
from volundr.domain.launch_env import LAUNCH_ENV_KEY
from volundr.domain.message_delivery import (
    MessageDelivery,
    MessageDeliveryConflictError,
    MessageDeliveryRepository,
)
from volundr.domain.models import (
    Chronicle,
    ChronicleStatus,
    CleanupTarget,
    DevicePlatform,
    DeviceToken,
    EventType,
    ExternalSessionRecord,
    GitProviderType,
    GitSource,
    LocalMountSource,
    ModelProvider,
    Principal,
    RealtimeEvent,
    Session,
    SessionActivityState,
    SessionContext,
    SessionSource,
    SessionStatus,
    TimelineEventType,
    UsageTokenCounts,
    WorkloadTypeRemovedError,
    WorkspaceStatus,
    require_workload_type_available,
)
from volundr.domain.notifications import NotificationNotFoundError
from volundr.domain.pinned_persona import pinned_persona_document
from volundr.domain.ports import (
    DeviceTokenRepository,
    EventBroadcaster,
    GitAuthError,
    GitRepoNotFoundError,
    PersonaNotPlayableError,
    PersonaPlayabilityPort,
    PricingProvider,
)
from volundr.domain.presented_files import PresentedFileStore, is_presented_file_id
from volundr.domain.project_memory import (
    MemoryDirectoryUnavailableError,
    MemoryMountClashError,
    ProjectMemoryError,
)
from volundr.domain.projects import SessionCoordination
from volundr.domain.push import (
    EnvironmentAssumed,
    PushEnvironment,
    PushTokenKind,
    UnsupportedTokenKindError,
    token_fingerprint,
)
from volundr.domain.questions import (
    MAX_DEVICE_ID_CHARS,
    MAX_DEVICE_LABEL_CHARS,
    AnsweredBy,
    NotAQuestionError,
    QuestionAnsweredError,
    QuestionClosedError,
)
from volundr.domain.services import (
    ChronicleAccessDeniedError,
    ChronicleNotFoundError,
    ChronicleService,
    ExternalSessionAlreadyImportedError,
    ExternalSessionNotFoundError,
    ExternalSessionPathNotAllowedError,
    ExternalSessionProviderNotFoundError,
    ExternalSessionService,
    ExternalSessionWorkspaceError,
    ForgeService,
    LaunchSpecNotFoundError,
    ProviderInfo,
    RepoService,
    RepoValidationError,
    SessionAccessDeniedError,
    SessionArchiveNotAvailableError,
    SessionCapacityError,
    SessionEventStream,
    SessionNotFoundError,
    SessionNotRunningError,
    SessionService,
    SessionStateError,
    StatsService,
    TokenService,
)
from volundr.domain.services.attachments_index import KINDS as ATTACHMENT_KINDS
from volundr.domain.services.attachments_index import filter_attachments
from volundr.domain.services.durable_turn_tail import last_settled_turn_id
from volundr.domain.services.forge import HostedUnitNotFoundError, NoActiveEndpointError
from volundr.domain.services.forge_session_launch import (
    FORGE_MCP_KEY,
    ForgeMcpGrantChangeRefusedError,
    ForgeMcpGrantEscalationError,
    ForgeSessionCredentialRefusedError,
    ForgeSessionCredentialUnavailableError,
)
from volundr.domain.services.notifications import QuestionStoreUnavailableError
from volundr.domain.services.permission_auto_approval import evaluate_permission_auto_approval
from volundr.domain.services.session_archive import LOG_STATE_KEY
from volundr.domain.services.session_bookmarks import SessionBookmarkService
from volundr.domain.services.session_mcp_reconnect import (
    BrokerCall,
    McpBrokerError,
    SessionMcpReconnectService,
)
from volundr.domain.services.session_mcp_servers import MCP_SERVERS_KEY
from volundr.domain.services.session_participants import SessionParticipantService
from volundr.domain.session_bookmarks import (
    BIGINT_MAX,
    BOOKMARK_READER_HEADER,
    BookmarkChangedError,
    BookmarkCursor,
    BookmarkCursorError,
    BookmarkEmptyError,
    BookmarkIdError,
    BookmarkInProgressError,
    BookmarkSessionGoneError,
    BookmarkTargetError,
    SessionBookmark,
    SessionBookmarkPage,
)
from volundr.domain.session_broker import (
    DEFAULT_OPENSHELL_INTERNAL_GATEWAY_URL,
    OPEN_URL_FORWARD_STATUSES,
    OPEN_URL_PASSTHROUGH_STATUSES,
    OPEN_URL_ROUTE,
    OPEN_URL_UNSUPPORTED_DETAIL,
    OPENSHELL_SERVICE_HOST_SUFFIX,
    PRESENTED_FILE_FORWARD_STATUSES,
    PRESENTED_FILE_ROUTE,
    RESOLVE_PATH_UNSUPPORTED_CODE,
    RESOLVE_PATH_UNSUPPORTED_DETAIL,
    ROUTE_NOT_FOUND,
    SESSION_LINK_RESOLVE_ROUTE,
    SESSION_LINK_RESOLVE_STATUSES,
    broker_target_request,
    broker_target_websocket,
    server_side_http_proxy_target,
    session_proxy_url,
)
from volundr.domain.session_icons import SessionIconError, SessionIconProcessor
from volundr.domain.session_launch_facts import LAUNCH_FACTS_KEY, voice_channel_launched
from volundr.domain.session_participants import ParticipantStatus, SessionParticipant
from volundr.domain.session_read_state import (
    SessionReadState,
    SessionReadStateChange,
    SessionReadStateConflictError,
)
from volundr.domain.session_resize import (
    ResizeNotSupportedError,
    ResizeRefusedError,
    ResizeRequest,
)
from volundr.domain.session_runtimes import SessionRuntimeOffer
from volundr.domain.session_startup import SessionStartup
from volundr.domain.team import TEAM_KEY, TEAM_MEMBER_KEY
from volundr.domain.voice_runner import InvalidLaunchSpecError
from volundr.domain.workflow_session import (
    WORKFLOW_MEMBER_KEY,
    WORKFLOW_RUN_ID_KEY,
    WORKFLOW_STEP_HOST_KEY,
    session_persona_name,
)
from volundr.log_aggregate import aggregate_workspace_logs
from volundr.session_archive import load_workspace_transcript

logger = logging.getLogger(__name__)

#: The frame of a session's message, built once its recipient is known.
PeerFrame = Callable[[Session], dict[str, Any]]

# How long send_session_message holds the WS open waiting for the broker's
# correlated delivery ACK before reporting a message it recorded as "pending" (the
# broker's bounded retry then drives it to delivered/failed). A message nothing recorded
# is never "pending": Forge refuses it, and the refusal keeps a late broker from sending it.
SEND_MESSAGE_ACK_GRACE_SECONDS = 3.0
# How often a message is offered again while its session's broker is coming up.
SEND_MESSAGE_RETRY_SECONDS = 0.25
# How long the closing handshake may take once the answer is known or the time is up.
SEND_MESSAGE_CLOSE_SECONDS = 1.0
#: ``x-forge-error-code`` of a 409 that says a message was not delivered. The same
#: ``request_id`` may be sent again after each of them.
SESSION_STARTING_CODE = "session_starting"
SESSION_STOPPING_CODE = "session_stopping"
SESSION_UNREACHABLE_CODE = "session_unreachable"
MESSAGE_NOT_TAKEN_CODE = "message_not_taken"
#: A 503: the text may have reached a broker that keeps no record of it.
MESSAGE_UNCONFIRMED_CODE = "message_unconfirmed"
#: A 503: Forge could not record the outcome; the same ``request_id`` is safe to send again.
MESSAGE_CLAIM_UNAVAILABLE_CODE = "message_claim_unavailable"
# Bound on a Forge → broker native-control call (list or dismiss, LEX-1936): both are
# in-memory on the broker except one menu observation (Skuld's menu render wait).
NATIVE_CONTROL_CALL_TIMEOUT_SECONDS = 20.0

# Default disk root for generated tool-result image previews (the mini-mode
# host's ~/.niuu tree). volundr.main passes Settings.preview_cache_dir instead;
# tests inject their own PreviewCache or a tmp preview_cache_dir.
DEFAULT_PREVIEW_CACHE_DIR = FilePath("~/.niuu/preview-cache").expanduser()

# A tool_use_id's result is immutable — a regenerated preview is byte-equivalent —
# so previews are safely long-lived cacheable at every layer (incl. URLSession).
FORGE_READ_MS_HEADER = "X-Forge-Read-Ms"
"""Server time (ms) spent on a read, so a caller can tell Forge time from its own."""


def _broker_error_detail(response: httpx.Response) -> str:
    """The ``detail`` of a broker error answer, or its status text when it has none."""
    try:
        payload = response.json()
    except ValueError:
        return response.reason_phrase or f"HTTP {response.status_code}"
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if isinstance(detail, str) and detail:
        return detail
    return response.reason_phrase or f"HTTP {response.status_code}"


def _read_ms(started: float) -> str:
    return f"{(time.perf_counter() - started) * 1000.0:.1f}"


def _session_activity_key(item: Any) -> str:
    """Sort key for newest activity first; a room-only row has no activity time."""
    return getattr(item, "last_active", None) or ""


def _session_summary(item: Any, node: str | None) -> dict[str, Any]:
    """The compact row of ``GET /sessions?fields=summary`` (LEX-1677)."""
    coordination = getattr(item, "coordination", None)
    read_state = getattr(item, "read_state", None)
    return {
        "id": str(item.id),
        "name": item.name,
        "status": item.status.value if hasattr(item.status, "value") else item.status,
        "activity_state": getattr(item, "activity_state", None),
        "startup": getattr(item, "startup", None),
        "short_description": getattr(item, "short_description", None),
        "icon_etag": getattr(item, "icon_etag", None),
        "project": (
            {"id": str(coordination.project_id), "role": coordination.role}
            if coordination is not None
            else None
        ),
        "last_activity_at": getattr(item, "last_active", None),
        "worked_seconds_24h": getattr(item, "worked_seconds_24h", None),
        "unread": read_state.is_unread if read_state is not None else None,
        "node": node,
    }


_PREVIEW_RESPONSE_HEADERS = {"Cache-Control": "public, max-age=31536000, immutable"}
PREVIEW_MAX_EDGE_HEADER = "X-Preview-Max-Edge"
"""The longest-edge bound the preview was generated for (the request's ``max_edge``)."""
PREVIEW_EDGE_HEADER = "X-Preview-Edge"
"""The served JPEG's actual longest edge; smaller than the bound for a small source."""


def _jpeg_longest_edge(data: bytes) -> int:
    """Longest edge of a cached/generated preview (Pillow reads only the header)."""
    from PIL import Image

    with Image.open(io.BytesIO(data)) as img:
        return max(img.size)


def _execution_catalog_http_error(
    exc: ExecutionCatalogError | ExecutionSelectionError,
) -> HTTPException:
    """Map only explicit execution-catalog failures to stable public responses."""
    if isinstance(exc, HostPlacementError):
        return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc))
    if isinstance(exc, (ExecutionSelectionError, ExecutionCatalogNotFoundError)):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid compute execution selection",
        )
    if isinstance(exc, ExecutionPlanMismatchError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Compute execution selection conflicts with its durable allocation",
        )
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Compute execution catalog is unavailable",
    )


def _refused_session_launch(error: Exception) -> HTTPException:
    """A 409 for a create/start Forge cannot do, its reason in the journal too (LEX-1858).

    The reason was only in the response, so a burst of refusals left no trace of whether
    the host's slot cap or a session's state was the cause.
    """
    if isinstance(error, SessionCapacityError):
        capacity = error.capacity
        logger.warning(
            "Session launch refused (409, slot cap): %d of %d running; %s",
            capacity.active,
            capacity.limit,
            error,
        )
    else:
        logger.warning("Session launch refused (409, session state): %s", error)
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error))


def _public_session_endpoint(
    endpoint: str | None,
    session_id: str = "",
    *,
    public_host: str = "127.0.0.1",
) -> str | None:
    """Normalize loopback session endpoints for browser-facing clients."""
    return public_session_endpoint(
        endpoint,
        session_id=session_id,
        public_host=public_host,
    )


def _public_workload_url(session: Session, *keys: str) -> str | None:
    """Expose one explicitly configured HTTP(S) workload URL without leaking config."""
    value = next(
        (
            str(session.workload_config.get(key) or "").strip()
            for key in keys
            if str(session.workload_config.get(key) or "").strip()
        ),
        "",
    )
    if not value:
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        return None
    return value


def _server_side_ws_connect_overrides(
    ws_url: str,
    *,
    gateway_url: str = DEFAULT_OPENSHELL_INTERNAL_GATEWAY_URL,
) -> dict[str, object]:
    try:
        parsed = urlsplit(ws_url)
    except ValueError:
        return {}
    if not parsed.hostname or not parsed.hostname.endswith(OPENSHELL_SERVICE_HOST_SUFFIX):
        return {}
    try:
        gateway = urlsplit(gateway_url)
    except ValueError:
        return {}
    if not gateway.hostname:
        return {}
    return {
        "host": gateway.hostname,
        "port": gateway.port or (443 if gateway.scheme == "https" else 80),
        "proxy": None,
    }


def _sanitize_log(value: object) -> str:
    """Sanitize a value for safe log output (prevent log injection)."""
    return str(value).replace("\n", "\\n").replace("\r", "\\r")


def _workspace_bulk_delete_session_ids(body: dict) -> list[str]:
    """Accept both snake_case and camelCase workspace bulk-delete payloads."""
    session_ids = body.get("session_ids")
    if session_ids is None:
        session_ids = body.get("sessionIds", [])
    return session_ids


def _workspace_dir_from_code_endpoint(code_endpoint: str | None) -> FilePath | None:
    """Resolve a local workspace path from a file:// code endpoint when possible."""
    if not code_endpoint:
        return None
    try:
        parsed = urlsplit(code_endpoint)
    except ValueError:
        return None
    if parsed.scheme != "file" or not parsed.path:
        return None
    path = FilePath(parsed.path)
    return path if path.exists() else None


def _workspace_dir_from_session(session: Session) -> FilePath | None:
    """Resolve a local workspace path from session metadata when possible."""
    workspace_dir = _workspace_dir_from_code_endpoint(session.code_endpoint)
    if workspace_dir is not None:
        return workspace_dir
    if isinstance(session.source, LocalMountSource) and session.source.local_path:
        path = FilePath(session.source.local_path)
        return path if path.exists() else None
    return None


# FAULT-C durable cache: `session_id -> (event_log_seq, durable_turn_count, durable_tail_id)`.
# The FAULT-C reconciliation needs the durable turn count to detect a desynced (short) live body,
# but rebuilding the whole durable transcript on every poll is ~4s on a big session (profiled).
# The count is stable while the event log hasn't grown, so we key the cached values on MAX(seq):
# a hit at the same seq skips the rebuild entirely; a new seq (or a short live body) falls back
# to the exact rebuild. `durable_tail_id` is the id of the rebuild's last non-in-progress turn —
# the SEGMENTATION-vs-DESYNC discriminator (see the tail-id gate at the decision site).
# Paging metadata a `tail=N` conversation response drops (LEX-1345): a tail is the newest
# turns, not a window into the projection, so cursors and offsets would be misleading.
_TAIL_DROPPED_KEYS = frozenset(
    {
        "history_protocol",
        "history_tail",
        "window_offset",
        "window_end",
        "requested_window_offset",
        "requested_window_end",
        "page_kind",
        "page_complete",
        "continuation_cursor",
        "has_more_before",
        "older_cursor",
        "refresh_cursor",
        "recent_window",
        "total_turns",
        "projection_revision",
    }
)

_DURABLE_COUNT_CACHE: dict[str, tuple[int, int, str | None]] = {}
_DURABLE_COUNT_CACHE_MAX = 512


def _durable_count_cache_put(session_id: str, seq: int, count: int, tail_id: str | None) -> None:
    if (
        len(_DURABLE_COUNT_CACHE) >= _DURABLE_COUNT_CACHE_MAX
        and session_id not in _DURABLE_COUNT_CACHE
    ):
        # Crude bound: drop an arbitrary existing entry (FIFO-ish via iteration order).
        _DURABLE_COUNT_CACHE.pop(next(iter(_DURABLE_COUNT_CACHE)), None)
    _DURABLE_COUNT_CACHE[session_id] = (seq, count, tail_id)


# The FAULT-C tail-id discriminator lives with the durable turn-tail fold that feeds it.
_last_settled_turn_id = last_settled_turn_id

# FAULT-C pairs `session_id -> (durable_tail_id, live_tail_id)` that the exact rebuild already
# judged NOT a desync. The incremental fold can disagree with the rebuild on the tail (a
# `present_file` delivery is a durable-only standalone turn); without this the disagreement
# would re-run the exact rebuild on every poll while the log grows, which is what this gate
# exists to avoid. A new turn on either side changes the pair and is judged again.
_FAULT_C_CLEARED: dict[str, tuple[str | None, str | None]] = {}


def _fault_c_cleared_put(session_id: str, pair: tuple[str | None, str | None]) -> None:
    if len(_FAULT_C_CLEARED) >= _DURABLE_COUNT_CACHE_MAX and session_id not in _FAULT_C_CLEARED:
        _FAULT_C_CLEARED.pop(next(iter(_FAULT_C_CLEARED)), None)
    _FAULT_C_CLEARED[session_id] = pair


# Sessions with an in-flight background durable-count warm (dedup so a burst of cold polls spawns
# at most ONE rebuild per session).
_DURABLE_WARMING: set[str] = set()


async def _warm_durable_count(
    forge: ForgeService,
    session_id: UUID,
    seq: int,
    sid_str: str,
) -> None:
    """Background: fold the durable turn count and settled tail into the count cache at ``seq``
    so the next conversation poll can detect a desync WITHOUT blocking the (cold) open.

    The fold is incremental (``ForgeService.durable_turn_tail``): it reads only the frames after
    the session's last settled turn, never a rebuild of the session. A running session's log
    grows on every poll, and rebuilding it here each time OOMKilled Forge (2026-11-21)."""
    try:
        summary = await forge.durable_turn_tail(session_id)
        if summary is not None:
            _durable_count_cache_put(sid_str, seq, summary.turns, summary.tail_id)
    except Exception as exc:  # a background task has no caller to raise to
        # The open already served the live body; the desync check is skipped until a poll
        # warms it. Loud and counted, so a fold that keeps failing is seen, not discovered.
        record_degraded(
            "volundr.conversation.fault_c_warm",
            f"session {sid_str}: folding the durable turn count failed ({exc!r}); the live "
            "conversation is served without the FAULT-C desync check",
        )
    finally:
        _DURABLE_WARMING.discard(sid_str)


class _ToolResultNotLiveError(Exception):
    """The live broker answered that it does not hold this tool_result."""


#: The 404 detail a broker with the per-id endpoint gives for an unknown id
#: (``skuld.broker_api.get_tool_result``). A broker without the endpoint answers the
#: framework's bare "Not Found" instead.
_BROKER_TOOL_RESULT_MISSING = "tool_result not found:"


def _broker_lacks_tool_result(response: httpx.Response) -> bool:
    """Whether a 404 is the broker's own "no such tool_result", not a missing route."""
    try:
        body = response.json()
    except ValueError:
        return False
    detail = body.get("detail") if isinstance(body, dict) else None
    return isinstance(detail, str) and detail.startswith(_BROKER_TOOL_RESULT_MISSING)


class BrokerHistoryIncompleteError(ValueError):
    """A live broker answered that its conversation lacks the durable history.

    Its conversation read carries ``history_incomplete`` after a restart that could not
    rebuild the conversation from the event log; the route then serves the durable log.
    """


def _broker_history_error(response: httpx.Response) -> HTTPException:
    """A broker's refusal of a history page, as Forge passes it on."""
    try:
        detail = response.json().get("detail", "History unavailable")
    except (ValueError, AttributeError):
        detail = "History unavailable"
    return HTTPException(response.status_code, detail)


def _live_transcript_is_renderable(payload: object) -> bool:
    """True if a live-pod conversation result is worth returning verbatim.

    BUG-2: a tmux session whose WS crashed mid-turn keeps an alive pod that answers
    /conversation/history with HTTP 200 but an empty / seed-only body — returning that
    verbatim renders a "dead" session. This gate lets such a body fall through to the
    durable-log rebuild WITHOUT discarding a healthy STILL-STREAMING first turn (which is
    legitimately seed-only but `is_active` / has a `last_activity` hint).
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("turns"), list):
        return False
    turns = payload["turns"]
    if payload.get("is_active") or (payload.get("last_activity") or ""):
        return True  # streaming / thinking — keep verbatim
    if not turns:
        return False
    has_assistant = any(isinstance(t, dict) and t.get("role") == "assistant" for t in turns)
    if not has_assistant and len(turns) <= 1:
        return False  # seed-only, not active -> rebuild from the durable log
    return True


def _live_body_has_in_progress_turn(payload: object) -> bool:
    """True if the live conversation body carries a still-running in_progress turn.

    The FAULT C count-vs-durable reconciliation must NOT run while the live body holds
    an in_progress turn, or it can drop the live streaming turn in favour of a durable
    rebuild that merely happens to count more turns. The broker's `is_active` /
    `last_activity` streaming hints are NOT a reliable proxy: a tool_use-only assistant
    block (the entire tool-execution window) leaves those flags empty while
    `_serialize_in_progress_turn()` still emits the running turn. So gate on the turn
    payload itself — the last turn marked `in_progress` (or `metadata.status ==
    'in_progress'`) — rather than the buffer flags.
    """
    if not isinstance(payload, dict):
        return False
    turns = payload.get("turns")
    if not isinstance(turns, list) or not turns:
        return False
    last = turns[-1]
    if not isinstance(last, dict):
        return False
    if last.get("in_progress") is True:
        return True
    metadata = last.get("metadata")
    return isinstance(metadata, dict) and metadata.get("status") == "in_progress"


def _live_body_runs_a_turn(live: dict) -> bool:
    """The broker's own word on a running turn: a page's flag, else the turns themselves."""
    return bool(live.get("history_has_in_progress")) or _live_body_has_in_progress_turn(live)


_LIVE_STATE_KEYS = (
    "is_active",
    "last_activity",
    "activity_state",
    "activity_state_since",
    "turn_started_at",
)


def _durable_transcript(transcript: dict, live: dict | None = None) -> dict:
    """The durable ``transcript`` as a client reads it, on behalf of the broker that sent ``live``.

    A broker whose own turns are behind the log still knows what the session is doing and
    which turn runs; the log knows neither. ``head_seq`` is the position both have reached:
    the page holds every frame up to it, and the broker never answers with a lower one. With
    no broker the page states none of this.
    """
    payload = {key: value for key, value in transcript.items() if key != LOG_STATE_KEY}
    if live is None:
        return payload
    payload.update({key: live[key] for key in _LIVE_STATE_KEYS if key in live})
    log_state = transcript.get(LOG_STATE_KEY)
    if log_state is None:
        return payload  # a stored document, not the log: it has no position
    if type(live.get("head_seq")) is int:
        payload["head_seq"] = min(live["head_seq"], log_state["head_seq"])
    if log_state["open_turn"] and _live_body_runs_a_turn(live):
        payload["turns"] = mark_running_turn(payload["turns"])
    return payload


_session_proxy_url = session_proxy_url
_server_side_http_proxy_target = server_side_http_proxy_target


def _fallback_workspace_logs(
    session: Session,
    *,
    lines: int,
    level: str,
    participants: set[str] | None,
    query: str,
) -> dict | None:
    """Read logs directly from a local file:// workspace when available."""
    workspace_dir = _workspace_dir_from_session(session)
    if workspace_dir is None:
        return None
    payload = aggregate_workspace_logs(
        workspace_dir,
        lines=lines,
        level=level,
        participants=participants,
        query=query,
    )
    payload["session_id"] = str(session.id)
    return payload


def _fallback_workspace_transcript(session: Session) -> dict | None:
    """Read the persisted transcript directly from a local file:// workspace."""
    workspace_dir = _workspace_dir_from_session(session)
    if workspace_dir is None:
        return None
    return load_workspace_transcript(workspace_dir, str(session.id))


_RFC1123_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


class ForgeMcpSessionOptions(BaseModel):
    """Forge MCP options for a new session."""

    model_config = ConfigDict(extra="forbid")

    grants: list[ForgeMcpGrant] = Field(
        default_factory=list,
        description=(
            "Operator grants for the session's Forge MCP: 'message' (steer other "
            "sessions) and 'lifecycle' (create/start/stop sessions). Reading sessions "
            "and notifying need no grant. They persist across restarts."
        ),
    )


class SessionResizeRequest(BaseModel):
    """Request body for ``PATCH /sessions/{id}/resources``."""

    model_config = ConfigDict(extra="forbid")

    memory: str | None = Field(
        default=None,
        description="New memory for the session's container, with its unit: 8Gi, 512Mi.",
    )
    cpu: str | None = Field(default=None, description="New CPU: cores (2, 1.5) or 500m.")
    allow_decrease: bool = Field(
        default=False,
        description=(
            "Allow a size below the current one. A memory decrease is still refused unless "
            "the container's measured use fits the new size."
        ),
    )
    allow_restart: bool = Field(
        default=False,
        description="Allow a resize whose container resizePolicy restarts the container.",
    )
    wait_seconds: float = Field(
        default=10.0,
        ge=0,
        description="How long to wait for the kubelet to take the change; 0 answers at once.",
    )

    @model_validator(mode="after")
    def _names_something(self) -> "SessionResizeRequest":
        if self.memory is None and self.cpu is None:
            raise ValueError("name a memory or cpu to change")
        return self


class McpReconnectRequest(BaseModel):
    """Request body for ``POST /sessions/{id}/mcp/reconnect``."""

    model_config = ConfigDict(extra="forbid")

    servers: list[str] | None = Field(
        default=None,
        description="MCP servers to reconnect by name; every server of the session when absent.",
    )


class McpServerState(BaseModel):
    """One MCP server: a status word, a short reason, when and how it was found."""

    name: str
    status: str = Field(
        description=(
            "connected, failed, needs_auth, disabled, not_found, pending (still dialling), "
            "queued (reconnects when the next turn starts) or unknown (not checked yet)"
        )
    )
    reason: str = ""
    checked_at: str | None = Field(default=None, description="When it was found (ISO 8601)")
    source: str | None = Field(
        default=None,
        description=(
            "How it was found: reconnect (the engine answered), token_check (the session's "
            "token was refused), credential_refresh (the sign-in could not be renewed) or "
            "request (no such server). Never a live reading."
        ),
    )


class McpServersResponse(BaseModel):
    servers: list[McpServerState]


class SessionResizeResponse(BaseModel):
    """The pod's own answer to a resize."""

    state: str = Field(description="applied, in_progress, or stored (the session is not running)")
    container: str
    previous: dict[str, str] = Field(default_factory=dict, description="Size before the resize")
    requested: dict[str, str] = Field(default_factory=dict, description="Size asked for")
    allocated: dict[str, str] = Field(
        default_factory=dict, description="Size the kubelet reports the container has now"
    )
    restarted: bool = Field(description="Whether the container restarted during the resize")
    message: str


class ForgeMcpGrantsUpdate(BaseModel):
    """Request body for ``PUT /sessions/{id}/forge-mcp``."""

    model_config = ConfigDict(extra="forbid")

    grants: list[ForgeMcpGrant] = Field(
        description=(
            "The session's own Forge MCP grants, replacing the stored ones: 'message' "
            "and/or 'lifecycle'. [] removes them. They apply at the next start."
        ),
    )


class RuntimeReadinessResponse(BaseModel):
    state: str = Field(
        description="'warm': a prepared machine is free, the session starts in seconds; "
        "'boot': a machine boots first (minutes); 'full': no capacity for a new session"
    )
    warm: int = Field(description="Free prepared machines that can take this runtime now")
    remedy: str | None = Field(default=None, description="Where capacity is raised when full")


class SessionRuntimeResponse(BaseModel):
    runtime: str = Field(
        description="What every session on this host runs as: 'container', 'openshell' or 'host'"
    )
    grants: list[str] = Field(
        description="Extra access ('sudo', 'docker') this runtime can give a session; send "
        "the chosen ones as workload_config.runtime_grants"
    )
    readiness: RuntimeReadinessResponse

    @classmethod
    def from_offer(cls, offer: SessionRuntimeOffer) -> "SessionRuntimeResponse":
        return cls(
            runtime=offer.runtime.value,
            grants=[grant.value for grant in offer.grants],
            readiness=RuntimeReadinessResponse(
                state=offer.readiness.state.value,
                warm=offer.readiness.warm,
                remedy=offer.readiness.remedy,
            ),
        )


class SessionRuntimesResponse(BaseModel):
    runtimes: list[SessionRuntimeResponse] = Field(
        description="The one runtime this host runs sessions as; empty when it does not declare one"
    )


class ForgeMcpGrantsResponse(BaseModel):
    """A session's Forge MCP grants by source, and what its next credential carries."""

    session_id: UUID
    grants: list[ForgeMcpGrant] = Field(
        description="Stored on the session (create request, launch specs, operator)."
    )
    default_grants: list[ForgeMcpGrant] = Field(description="The node's forge_mcp.default_grants.")
    role: str | None = Field(description="The session's project role, if it is filed.")
    role_grants: list[ForgeMcpGrant] = Field(description="forge_mcp.role_grants for that role.")
    effective_grants: list[ForgeMcpGrant] = Field(
        description="The union: what the next start's credential carries."
    )
    applies_at: str = Field(
        default="next_start",
        description="Grants change only when a start mints a new session credential.",
    )


class PlayabilityMember(BaseModel):
    """One member to check: its persona document and the model its session would run."""

    member: str = Field(default="", max_length=255)
    model: str = Field(min_length=1, max_length=255)
    persona_definition: dict[str, Any]


class PlayabilityRequest(BaseModel):
    members: list[PlayabilityMember] = Field(min_length=1)


class PlayabilityVerdict(BaseModel):
    member: str
    model: str
    definition: str
    transport: str
    playable: bool
    reasons: list[str]


class PlayabilityResponse(BaseModel):
    members: list[PlayabilityVerdict]


class ForgeSessionCredentialRequest(BaseModel):
    """Request body for ``POST /sessions/{id}/forge-session-credential``."""

    model_config = ConfigDict(extra="forbid")

    launch_id: str = Field(
        min_length=1,
        max_length=64,
        description=(
            "The launch the requesting broker was started for. Anything but the "
            "session's current launch is refused (409) before a credential is minted."
        ),
    )
    broker_accepts_token: bool = Field(
        description=(
            "Whether the broker that will run this launch reads forge_mcp.token. "
            "false: Forge logs that the session runs without its own credential and "
            "issues none."
        ),
    )


class ForgeSessionCredentialResponse(BaseModel):
    """A session's credential for its current launch. ``token`` is a secret."""

    token: str = Field(description="The scoped forge_session bearer token.")
    grants: list[ForgeMcpGrant] = Field(description="The grants the token carries.")
    launch_id: str = Field(description="The launch the token is bound to.")
    expires_at: int = Field(description="Backstop expiry (Unix seconds).")


class SessionCreate(LaunchTarget):
    """Request model for creating a session."""

    coordination: SessionCoordination | None = None
    dispatch_id: UUID | None = None

    name: str = Field(
        ...,
        min_length=1,
        max_length=63,
        description="Session name (RFC 1123 label: lowercase alphanumeric and hyphens, "
        "must start and end with alphanumeric, max 63 characters)",
    )

    @field_validator("name")
    @classmethod
    def validate_rfc1123(cls, v: str) -> str:
        """Validate session name is a valid RFC 1123 DNS label."""
        v = v.strip()
        if not v:
            raise ValueError("Session name must not be empty")
        if len(v) > 63:
            raise ValueError("Session name must be at most 63 characters (RFC 1123 hostname limit)")
        if v != v.lower():
            raise ValueError(
                "Session name must be lowercase — uppercase characters are not allowed"
            )
        if " " in v:
            raise ValueError("Session name must not contain spaces — use hyphens instead")
        if v.startswith("-"):
            raise ValueError("Session name must start with a letter or digit, not a hyphen")
        if v.endswith("-"):
            raise ValueError("Session name must end with a letter or digit, not a hyphen")
        if not _RFC1123_RE.match(v):
            raise ValueError(
                "Session name may only contain lowercase letters (a-z), digits (0-9), "
                "and hyphens (-)"
            )
        return v

    model: str = Field(
        default="",
        max_length=100,
        description="LLM model identifier (e.g. claude-sonnet-4-6)",
    )
    persona_name: str = Field(
        default="",
        max_length=255,
        description="Persona from the authenticated user's Ravn persona catalog",
    )
    persona_definition: dict | None = Field(
        default=None,
        description=(
            "The exact pinned portable persona document to play (schema_version, id, "
            "revision, definition), used verbatim instead of a catalog lookup by name. "
            "Its content digest is checked against the document: an optional 'digest' "
            "(sha256:<hex>) must match it, and a content-addressed revision "
            "('content-<hex>') must match its content; a mismatch is refused with 422. "
            "Mutually exclusive with persona_name."
        ),
    )
    workflow_step_host: bool = Field(
        default=False,
        description=(
            "Mark the session as a workflow step host: its Skuld enables the workflow step "
            "API and the workflow_step_close tool."
        ),
    )
    workflow_run_id: UUID | None = Field(
        default=None,
        description=(
            "The workflow run this session works for; recorded in the session metadata so the "
            "run can find the session again. Requires workflow_member, or workflow_run_room."
        ),
    )
    workflow_run_room: bool = Field(
        default=False,
        description=(
            "Make the session its workflow run's room: a Skuld with no agent or harness of its "
            "own that hosts the run's thread. Every member session of the run is nested under "
            "it and shares its replies, tool work and outcomes into it. Requires "
            "workflow_run_id; no workflow_member, persona or step host."
        ),
    )
    workflow_member: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        description=(
            "The workflow stage member (persona id) this session serves. Requires workflow_run_id."
        ),
    )
    workflow_persona_alias: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        description=(
            "The alias the workflow gives the member's pinned persona: an offer carries one "
            "contract per alias and the member finds its own by this. Required with "
            "workflow_step_host."
        ),
    )
    workflow_event_filters: dict[str, str] | None = Field(
        default=None,
        description=(
            "The member's eventFilters from the workflow: each key must equal the value found "
            "in the offered inputs' payload, else the member passes the offer. An empty mapping "
            "takes every offer of the member's topics. Required with workflow_step_host, "
            "because only the workflow knows whether the member has filters."
        ),
    )
    workflow_topics: list[str] | None = Field(
        default=None,
        description=(
            "Every topic the workflow routes to the member (its stages' consumesEventTypes). "
            "The member subscribes to them on top of its persona's own topics, so an offer of a "
            "stage the workflow gives it reaches it. Only with workflow_step_host."
        ),
    )
    workflow_orchestration: Literal["engine", "session"] | None = Field(
        default=None,
        description=(
            "Who decides the run's next step: engine (Ting's engine) or session (a coordinator "
            "agent in the run's root). Required with workflow_step_host and with "
            "workflow_run_room; every session of a run is told the same."
        ),
    )
    hosts_members: bool = Field(
        default=False,
        description=(
            "Make the session the unit root of a workflow run: it is created and held, not "
            "started, so the run's member sessions can be created hosted by it. Starting it "
            "(POST /sessions/{id}/start) starts the unit with every member together; "
            "members cannot be added after that."
        ),
    )
    hosted_by: UUID | None = Field(
        default=None,
        description=(
            "The unit root (created with hosts_members) that runs this session as a member "
            "of its unit. The member is created and held, not started: it has no pod of its "
            "own and starts with its unit. Refused with 409 once the unit has started, and "
            "when the unit is another owner's or another run's. The member keeps its own "
            "transcript, credential and outcome."
        ),
    )
    source: SessionSource = Field(
        default_factory=GitSource,
        description="Workspace source (git repo or local mount)",
    )
    definition: str | None = Field(
        default=None,
        max_length=100,
        description="Session definition key (e.g. 'skuldClaude', 'skuldCodex')",
    )
    launch_spec: str | None = Field(
        default=None,
        max_length=255,
        description="Launch spec name (system) to apply",
    )
    launch_spec_id: UUID | None = Field(
        default=None,
        description="User launch spec id for runtime configuration",
    )
    workspace_id: UUID | None = Field(
        default=None,
        description="Existing workspace PVC to reuse",
    )
    terminal_restricted: bool = Field(
        default=False,
        description="Whether to restrict terminal access",
    )
    credential_names: list[CredentialName] = Field(
        default_factory=list,
        description="Credential names to inject into the pod",
    )
    integration_ids: list[str] = Field(
        default_factory=list,
        description="Integration connection IDs to activate",
    )
    resource_config: dict = Field(
        default_factory=dict,
        description="Resource allocation overrides (cpu, memory, gpu)",
    )
    system_prompt: str = Field(
        default="",
        max_length=100_000,
        description="System prompt appended to Claude's default instructions",
    )
    initial_prompt: str = Field(
        default="",
        max_length=100_000,
        description="Initial user message sent when the CLI starts",
    )
    initial_prompt_sender: str | dict | None = Field(
        default=None,
        description=(
            "Who wrote initial_prompt (LEX-1910): 'user', 'voice_call', 'automation', "
            "'unknown' or a sender object. A session creating a session is recorded as "
            "that session and must omit it."
        ),
    )
    issue_id: str | None = Field(
        default=None,
        max_length=255,
        description="Issue tracker ID to link to the session",
    )
    issue_url: str | None = Field(
        default=None,
        max_length=2048,
        description="URL of the linked issue in the tracker",
    )
    workload_type: str = Field(
        default="session",
        max_length=100,
        description="Workload type: 'session' (default)",
    )
    workload_config: dict = Field(
        default_factory=dict,
        description="Workload-specific configuration (e.g. personas, mesh, mimir settings)",
    )
    mcp_servers: list[str] = Field(
        default_factory=list,
        description=(
            "Names of MCP servers to give the session, from this Forge's catalogue "
            "(GET /api/v1/forge/mcp-servers). An unknown name is refused"
        ),
    )
    forge_mcp: ForgeMcpSessionOptions | None = Field(
        default=None,
        description="Forge MCP grants for the session (see ForgeMcpSessionOptions).",
    )
    short_description: str | None = Field(
        default=None,
        description=(
            "Seed the one-line description of what the session is doing (whitespace "
            f"collapsed, truncated to {SHORT_DESCRIPTION_MAX_CHARS} characters)."
        ),
    )
    description: str | None = Field(
        default=None,
        description=(
            "Seed the fuller status, markdown allowed (stripped, truncated to "
            f"{DESCRIPTION_MAX_CHARS} characters)."
        ),
    )

    @field_validator("workload_type")
    @classmethod
    def _workload_type_still_exists(cls, value: str) -> str:
        return require_workload_type_available(value)

    @field_validator("workload_config")
    @classmethod
    def _no_forge_mcp_in_workload_config(cls, value: dict) -> dict:
        if FORGE_MCP_KEY in value:
            raise ValueError(
                "set Forge MCP grants with the top-level forge_mcp field, not workload_config"
            )
        return value

    @field_validator("workload_config")
    @classmethod
    def _no_mcp_servers_in_workload_config(cls, value: dict) -> dict:
        if MCP_SERVERS_KEY in value:
            raise ValueError(
                "name MCP servers with the top-level mcp_servers field, not workload_config"
            )
        return value

    @field_validator("workload_config")
    @classmethod
    def _no_launch_facts_in_workload_config(cls, value: dict) -> dict:
        if LAUNCH_FACTS_KEY in value:
            raise ValueError(
                f"{LAUNCH_FACTS_KEY} is recorded by the session's launch and cannot be "
                "set in workload_config"
            )
        return value

    @field_validator("persona_definition")
    @classmethod
    def _persona_definition_matches_its_digest(cls, value: dict | None) -> dict | None:
        if value is None:
            return value
        return pinned_persona_document(value)

    @model_validator(mode="after")
    def _persona_and_workflow_identity_agree(self) -> "SessionCreate":
        if self.persona_name.strip() and self.persona_definition is not None:
            raise ValueError(
                "persona_name and persona_definition are mutually exclusive: send the persona "
                "to look up by name, or the exact pinned document to play, not both"
            )
        if self.hosted_by is not None and (self.hosts_members or self.workflow_run_room):
            raise ValueError(
                "a session hosted by a unit cannot itself be a unit root or a run's room: "
                "hosted_by is sent without hosts_members or workflow_run_room"
            )
        if self.workflow_run_room:
            if self.workflow_run_id is None:
                raise ValueError("workflow_run_room needs the workflow_run_id of its run")
            if (
                self.workflow_member is not None
                or self.workflow_step_host
                or self.persona_definition is not None
                or self.persona_name.strip()
                or self.workflow_persona_alias is not None
                or self.workflow_event_filters is not None
            ):
                raise ValueError(
                    "a workflow run's room runs no agent: send no workflow_member, persona, "
                    "workflow_persona_alias, workflow_event_filters or workflow_step_host with "
                    "workflow_run_room"
                )
            if self.workflow_orchestration is None:
                raise ValueError(
                    "workflow_run_room needs workflow_orchestration (engine or session): the "
                    "run's root tells its members who decides the next step"
                )
            return self
        if (self.workflow_run_id is None) != (self.workflow_member is None):
            raise ValueError("workflow_run_id and workflow_member must be sent together")
        if self.workflow_step_host:
            self._require_step_host_fields()
            return self
        if (
            self.workflow_persona_alias is not None
            or self.workflow_event_filters is not None
            or self.workflow_topics is not None
            or self.workflow_orchestration is not None
        ):
            raise ValueError(
                "workflow_persona_alias, workflow_event_filters, workflow_topics and "
                "workflow_orchestration belong to a workflow step host: send them with "
                "workflow_step_host"
            )
        return self

    def _require_step_host_fields(self) -> None:
        """A step host is refused unless it carries everything Skuld needs to take its steps."""
        needed = {
            "workflow_run_id and workflow_member": self.workflow_run_id is not None,
            "workflow_persona_alias": self.workflow_persona_alias is not None,
            "workflow_event_filters (an empty mapping takes every offer)": (
                self.workflow_event_filters is not None
            ),
            "workflow_orchestration": self.workflow_orchestration is not None,
            "hosted_by (the run's root, whose mesh peer the member takes offers from)": (
                self.hosted_by is not None
            ),
        }
        missing = [name for name, present in needed.items() if not present]
        if missing:
            raise ValueError(
                f"workflow_step_host needs {', '.join(missing)}: Skuld refuses to start a "
                "run's member without them"
            )

    @model_validator(mode="before")
    @classmethod
    def _alias_session_definition(cls, data: object) -> object:
        """Accept ``session_definition`` as a backwards-compatible alias for ``definition``."""
        if not isinstance(data, dict):
            return data
        if data.get("definition"):
            return data
        alias_value = data.get("session_definition")
        if alias_value:
            merged = dict(data)
            merged["definition"] = alias_value
            return merged
        return data

    model_config = {
        "json_schema_extra": {
            "example": {
                "name": "fix-auth-bug",
                "model": "claude-sonnet-4-6",
                "source": {
                    "type": "git",
                    "repo": "github.com/acme/backend",
                    "branch": "main",
                },
                "launch_spec": "standard-claude",
            },
        },
    }


class PermissionAutoApprovalCheck(BaseModel):
    """Request model for checking one permission request against server policy."""

    request_id: str | None = Field(default=None, max_length=255)
    tool_name: str = Field(default="", max_length=255)
    description: str = Field(default="", max_length=4096)
    command: str | None = Field(default=None, max_length=100_000)
    input: dict[str, Any] = Field(default_factory=dict)


class PermissionAutoApprovalResponse(BaseModel):
    """Server-side decision for a permission request auto approval."""

    can_auto_approve: bool
    reason: str
    command: str | None = None
    delay_seconds: int
    matched_pattern: str | None = None


class SessionUpdate(BaseModel):
    """Request model for updating a session."""

    name: str | None = Field(
        default=None,
        min_length=1,
        max_length=63,
        description="New session name (RFC 1123 label)",
    )

    @field_validator("name")
    @classmethod
    def validate_rfc1123(cls, v: str | None) -> str | None:
        """Validate session name is a valid RFC 1123 DNS label."""
        if v is None:
            return v
        return SessionCreate.validate_rfc1123(v)

    model: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="New LLM model identifier",
    )
    reasoning_effort: str | None = Field(
        default=None,
        min_length=1,
        max_length=32,
        description=(
            "Native effort the session launches at from now on (workload_config.reasoningEffort); "
            "it must be one of the model's effort levels. It does not change a running CLI."
        ),
    )
    launch_env: dict[str, str | int] | None = Field(
        default=None,
        description=(
            "Environment the session's CLI starts with from now on (workload_config.launch_env), "
            "replacing the stored map; {} clears it. Names must be allowlisted in "
            "session_launch_env and values meet their rule. It does not change a running CLI."
        ),
    )
    branch: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        description="New git branch to checkout",
    )
    tracker_issue_id: str | None = Field(
        default=None,
        description="Issue tracker identifier to link",
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "name": "fix-auth-bug-v2",
                "model": "claude-sonnet-4-6",
                "branch": "fix/auth-bypass",
                "tracker_issue_id": "PROJ-1234",
            },
        },
    }


class SessionIconResponse(BaseModel):
    """What ``PUT /sessions/{id}/icon`` answers: the stored icon's ETag and side."""

    icon_etag: str = Field(description="Content hash of the stored 512x512 PNG")
    size: int = Field(description="Side of the stored icon, in pixels")


class SessionDescriptionUpdate(SessionDescriptionPatch):
    """Request body for ``PUT /sessions/{id}/description``.

    Partial: a key that is sent replaces the stored value and ``null`` clears it;
    an omitted key is left unchanged. ``short_description`` is folded to one line
    and truncated to 140 characters, ``description`` stripped and truncated to
    4,000; a blank value is stored as ``null``.
    """

    model_config = {
        "extra": "forbid",
        "json_schema_extra": {
            "example": {
                "short_description": "Adding session descriptions to Forge; tests next",
                "description": "## Status\n- migration done\n- REST route in review",
            },
        },
    }


class SessionStart(BaseModel):
    """Request model for (re)starting a session."""

    launch_spec: str | None = Field(
        default=None,
        max_length=255,
        description="Launch spec name to use when starting",
    )

    integration_ids: list[str] | None = Field(
        default=None,
        description="Integration connection IDs to use on restart; omitted preserves the selection",
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "launch_spec": "standard-claude",
            },
        },
    }


class RelayedMessageSender(BaseModel):
    """The session that sent a relayed message, as its home node attests it (LEX-1710)."""

    session_id: UUID
    session_name: str = Field(default="", max_length=200)
    instance_name: str = Field(min_length=1, max_length=200)


class RelayedSessionMessage(BaseModel):
    """A session-to-session message relayed from another Guild node (LEX-1710).

    ``peer`` is a room host's claim about who spoke (``PeerEnvelope`` body block); the
    owning node stamps the host as ``relayed_by`` from ``sender``.
    """

    content: str = Field(min_length=1)
    request_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9._:-]{1,200}$")
    in_reply_to: str = Field(default="", max_length=200)
    urgent: bool = False
    peer: dict[str, Any] | None = None
    sender: RelayedMessageSender


def _sender_frame(content: str, request_id: str, sender: dict[str, Any]) -> dict[str, Any]:
    """The broker frame for a posted message (LEX-1910).

    ``content`` is what the model receives: the sender's header line first when the
    sender is not the user. ``display_content`` is the message as sent, which a broker
    that reads ``sender`` records on the turn; a broker that predates it ignores both
    keys and still hands the model the header.

    A voice call is the owner speaking (LEX-2013), so it needs no warning from a broker
    that predates ``sender``: its message goes unheaded and the broker writes the
    header in its own words. A broker checks a written header against its own
    wording and refuses a mismatch, so writing the voice header here would refuse
    every voice message at a broker launched before that wording changed.
    """
    if is_owner_by_voice(sender):
        return {"type": "user", "content": content, "request_id": request_id, "sender": sender}
    frame: dict[str, Any] = {
        "type": "user",
        "content": text_for_model(sender, content),
        "request_id": request_id,
        "sender": sender,
    }
    if frame["content"] != content:
        frame["display_content"] = content
    return frame


def relay_refusal(sender: RelayedMessageSender, target: Session) -> str | None:
    """Why a relayed message may not reach ``target``, or ``None`` when it may.

    A session may message anything its owner owns, on any node of the Guild (decided
    2026-11-08). The relay arrives with the owner's credential and the route checks the
    target belongs to that owner, so the only refusal left here is a session messaging
    itself.
    """
    if sender.session_id == target.id:
        return f"Session {target.id} cannot message itself"
    return None


class SessionImportRequest(BaseModel):
    """Request model for importing an external CLI session."""

    provider: str = Field(
        min_length=1,
        max_length=100,
        description="External session provider key (e.g. 'claude-code', 'codex')",
    )
    external_id: str = Field(
        min_length=1,
        max_length=255,
        description="Native session/thread identifier to import",
    )
    name: str | None = Field(
        default=None,
        max_length=255,
        description="Optional session name; derived from the harness when omitted",
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "provider": "claude-code",
                "external_id": "2e877b9f-4b8a-4d46-8f00-03f6163addd5",
                "name": "imported-debug-session",
            },
        },
    }


class ExternalSessionResponse(BaseModel):
    """Response model for a discoverable external CLI session."""

    provider: str = Field(description="Provider key that discovered the session")
    harness: str = Field(description="CLI harness owning the session (claude, codex)")
    external_id: str = Field(description="Native session/thread identifier")
    workspace_path: str = Field(description="Working directory the session ran in")
    title: str = Field(description="Short human-readable summary")
    model: str = Field(description="Model the session used, when known")
    created_at: str | None = Field(description="ISO 8601 start timestamp, when known")
    updated_at: str | None = Field(description="ISO 8601 last-activity timestamp")
    live: bool = Field(description="Whether the session appears to be actively running")
    workspace_exists: bool = Field(description="Whether the workspace still exists on disk")
    workspace_allowed: bool = Field(
        description="Whether the workspace passes the allowed mount prefix policy",
    )
    imported_session_id: UUID | None = Field(
        description="Volundr session id when already imported",
    )
    importable: bool = Field(
        description=(
            "Whether the session can be imported right now (workspace present, "
            "allowed by policy, and not already imported)"
        ),
    )

    @classmethod
    def from_record(cls, record: ExternalSessionRecord) -> "ExternalSessionResponse":
        """Create response from domain model."""
        return cls(
            provider=record.provider,
            harness=record.harness,
            external_id=record.external_id,
            workspace_path=record.workspace_path,
            title=record.title,
            model=record.model,
            created_at=record.created_at.isoformat() if record.created_at else None,
            updated_at=record.updated_at.isoformat() if record.updated_at else None,
            live=record.live,
            workspace_exists=record.workspace_exists,
            workspace_allowed=record.workspace_allowed,
            imported_session_id=record.imported_session_id,
            importable=(
                record.workspace_exists
                and record.workspace_allowed
                and record.imported_session_id is None
            ),
        )


class DeleteSessionBody(BaseModel):
    """Optional request body for session deletion with cleanup targets."""

    cleanup: list[CleanupTarget] = Field(
        default_factory=list,
        description="Resources to permanently delete alongside the session",
    )


class ActivityReport(BaseModel):
    """Request model for reporting session activity state."""

    state: str = Field(description="Activity state (active/idle/tool_executing/awaiting_input)")
    state_since: datetime | None = Field(
        default=None,
        description=(
            "ISO8601 UTC timestamp of when the session entered this state. "
            "Optional for backward-compat with older brokers that omit it."
        ),
    )
    turn_started_at: datetime | None = Field(
        default=None,
        description=(
            "ISO8601 UTC timestamp of when the CURRENT turn started (the user's "
            "prompt landing). Stable across intra-turn state flips; null when no "
            "turn is in flight. Optional (older brokers omit it → null persisted, "
            "clients fall back to state_since)."
        ),
    )
    metadata: dict = Field(default_factory=dict, description="Activity metadata")

    @field_validator("metadata", mode="before")
    @classmethod
    def _coerce_metadata(cls, value: object) -> dict:
        """Tolerate a null / JSON-string / non-dict ``metadata`` instead of 422-ing the
        whole heartbeat. A 30s activity heartbeat that gets rejected freezes the session's
        ui_status/last_active for every client (FORGE tmux-reconnect bug), so we coerce a
        malformed-but-recoverable metadata to ``{}`` rather than drop the state update."""
        if value is None:
            return {}
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except (ValueError, TypeError):
                return {}
            return parsed if isinstance(parsed, dict) else {}
        return value if isinstance(value, dict) else {}


class DeviceRegistration(BaseModel):
    """Request model for registering a push token.

    One registration per ``(token, kind)``: an app install registers its alert
    token, the update token of each running Live Activity (with ``activity_id``),
    its push-to-start token and its widget token.
    """

    platform: str = Field(description="Device platform (ios/android/web)")
    token: str = Field(min_length=1, max_length=512, description="Push token / endpoint")
    app_bundle_id: str | None = Field(default=None, description="APNs topic (bundle id) to target")
    kind: PushTokenKind = Field(
        default=PushTokenKind.ALERT,
        description=(
            "alert, live_activity, live_activity_start, widget, widget_fallback (a widget "
            "token the app read itself; stored and counted, never pushed to), or voip (the "
            "PushKit token, rung only with a call request)"
        ),
    )
    environment: str | None = Field(
        default=None,
        max_length=40,
        description=(
            "The APNs environment of the token: sandbox for a development-signed install, "
            "production otherwise ('development', the entitlement's own word, means sandbox). "
            "Omitted or unknown, the token is stored as the registry's default (production "
            "for the device_tokens table), with a warning that the push status counts"
        ),
    )
    activity_id: str | None = Field(
        default=None,
        max_length=200,
        description="The Live Activity a live_activity token updates",
    )
    install_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description=(
            "The app install the token belongs to (stable per install). Every token of an "
            "install is one device the owner sees and switches off under their "
            "integrations. Required for every kind but alert; an alert token without one "
            "is its own device"
        ),
    )


#: Environment names a registration may use, with Apple's entitlement word for sandbox.
_ENVIRONMENT_ALIASES = {
    "sandbox": PushEnvironment.SANDBOX,
    "development": PushEnvironment.SANDBOX,
    "production": PushEnvironment.PRODUCTION,
}


def _registered_environment(
    value: str | None,
    kind: PushTokenKind,
    owner_id: str,
    on_assumed: Callable[[EnvironmentAssumed], None] | None,
) -> PushEnvironment | None:
    """The APNs environment to store for a registration.

    A missing or unknown value is not refused (the token would be lost): it is stored as
    the registry's default (production for the device_tokens table), logged as a warning
    and counted on the push gateway's status, so a build that forgets it is visible.
    """
    if value is not None and value.strip().lower() in _ENVIRONMENT_ALIASES:
        return _ENVIRONMENT_ALIASES[value.strip().lower()]
    reason: EnvironmentAssumed = "missing" if value is None else "unknown"
    logger.warning(
        "Push registration of a %s token for owner %s has %s environment (%r); stored as the "
        "registry's default (production). The app should send sandbox or production.",
        _sanitize_log(kind.value),
        _sanitize_log(owner_id),
        "no" if value is None else "an unknown",
        _sanitize_log(value or ""),
    )
    if on_assumed is not None:
        on_assumed(reason)
    return None


class DeviceResponse(BaseModel):
    """Response model for a registered push device."""

    id: UUID
    platform: str
    token: str
    app_bundle_id: str | None = None
    kind: str
    environment: str | None = None
    activity_id: str | None = None
    install_id: str | None = None
    device_id: str | None = None
    created_at: str
    updated_at: str

    @classmethod
    def from_device(cls, device: DeviceToken) -> "DeviceResponse":
        return cls(
            id=device.id,
            platform=device.platform.value,
            token=device.token,
            app_bundle_id=device.app_bundle_id,
            kind=device.kind.value,
            environment=device.environment.value if device.environment else None,
            activity_id=device.activity_id,
            install_id=device.install_id,
            device_id=device.connection_id,
            created_at=device.created_at.isoformat(),
            updated_at=device.updated_at.isoformat(),
        )


class SessionTeam(BaseModel):
    """What a team's root records about its team."""

    task_to: Literal["lead", "everyone"] | None = Field(
        default=None,
        description="Who receives the opening task; null when the team started without one",
    )


class SessionTeamMember(BaseModel):
    """What a team's member records about itself."""

    lead: bool = Field(description="True for the one member that leads the team")


class SessionVoiceEndpoint(BaseModel):
    """Where a session's realtime voice channel is served, and the wire it speaks."""

    kind: str = Field(
        description=f"Always {SESSION_VOICE_ENDPOINT_KIND!r}: the endpoint's kind",
    )
    protocol: str = Field(
        description=f"The wire the endpoint speaks ({SESSION_VOICE_PROTOCOL})",
    )
    url: str = Field(
        description=(
            "The channel's address, beside the session's chat endpoint (http or https, or "
            "relative to the Forge); the app opens the WebSocket on it and calls REST under "
            "its /api"
        ),
    )


def _session_voice_endpoint(
    session: Session, chat_endpoint: str | None
) -> SessionVoiceEndpoint | None:
    """The session's voice endpoint: only while it runs a launch that serves the channel."""
    if session.status != SessionStatus.RUNNING:
        return None
    if not voice_channel_launched(session.workload_config):
        return None
    url = voice_endpoint_from_chat(chat_endpoint)
    if url is None:
        return None
    return SessionVoiceEndpoint(
        kind=SESSION_VOICE_ENDPOINT_KIND, protocol=SESSION_VOICE_PROTOCOL, url=url
    )


def _session_team(session: Session) -> SessionTeam | None:
    marker = session.workload_config.get(TEAM_KEY)
    if not isinstance(marker, dict):
        return None
    return SessionTeam(task_to=marker.get("task_to"))


def _session_team_member(session: Session) -> SessionTeamMember | None:
    marker = session.workload_config.get(TEAM_MEMBER_KEY)
    if not isinstance(marker, dict):
        return None
    return SessionTeamMember(lead=marker.get("lead") is True)


def _launch_env(session: Session) -> dict[str, str]:
    stored = (session.workload_config or {}).get(LAUNCH_ENV_KEY)
    if not isinstance(stored, dict):
        return {}
    return {str(name): str(value) for name, value in stored.items()}


def _launch_effort(session: Session) -> str | None:
    """The stored launch effort, or None when the session launches at the model default."""
    effort = str((session.workload_config or {}).get("reasoningEffort") or "").strip()
    return effort or None


class SessionResponse(BaseModel):
    """Response model for a session."""

    read_state: SessionReadState | None = None

    coordination: SessionCoordination | None = None

    id: UUID = Field(description="Unique session identifier")
    name: str = Field(description="Human-readable session name")
    model: str = Field(
        description=(
            "LLM model in effect: the one the runtime last reported, else the launch model"
        )
    )
    launch_model: str = Field(
        default="",
        description=(
            "Model the session launches with on its next start or restart (the stored "
            "launch record that PUT /sessions/{id} sets); `model` is the one in effect now"
        ),
    )
    launch_effort: str | None = Field(
        default=None,
        description=(
            "Native effort the next start or restart launches at "
            "(workload_config.reasoningEffort, set by PUT /sessions/{id} reasoning_effort); "
            "null when the model's default is used"
        ),
    )
    launch_env: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Environment the next start or restart gives the session's CLI "
            "(workload_config.launch_env, set by PUT /sessions/{id} launch_env)"
        ),
    )
    session_definition: str | None = Field(
        default=None,
        description=(
            "Session definition the session was launched with (e.g. skuldClaudeInteractive): "
            "which agent runtime it runs, also when it names no model"
        ),
    )
    persona_name: str = Field(default="", description="Persona attached at launch")
    workflow_run_id: str | None = Field(
        default=None,
        description="The workflow run this session works for, if it is a workflow step session",
    )
    workflow_member: str | None = Field(
        default=None,
        description="The workflow stage member this session serves, if it is a step session",
    )
    workflow_step_host: bool = Field(
        default=False,
        description="Whether the session hosts workflow steps (step API and close tool on)",
    )
    hosted_by: UUID | None = Field(
        default=None,
        description="The unit root this session runs in (null for a session of its own)",
    )
    team: SessionTeam | None = Field(
        default=None,
        description="Set on a team's root: how its opening task is addressed",
    )
    team_member: SessionTeamMember | None = Field(
        default=None,
        description="Set on a team's member: whether it leads the team",
    )
    people_count: int = Field(
        ge=1,
        description="People in the session: its owner and its active participant grants",
    )
    source: SessionSource = Field(description="Workspace source config")
    status: SessionStatus = Field(description="Current lifecycle status")
    chat_endpoint: str | None = Field(
        description="Skuld chat proxy URL (null when not running)",
    )
    code_endpoint: str | None = Field(
        description="Editor IDE URL (null when not running)",
    )
    voice_endpoint: SessionVoiceEndpoint | None = Field(
        default=None,
        description=(
            "The session's realtime voice channel (lexi-agent-service-v1); null when the "
            "session is not running or does not run one"
        ),
    )
    a2a_card_url: str | None = Field(
        default=None,
        serialization_alias="a2aCardUrl",
        description="Standard Agent Card URL when this workflow session is A2A-addressable",
    )
    a2a_endpoint_url: str | None = Field(
        default=None,
        serialization_alias="a2aEndpointUrl",
        description="Preferred A2A protocol endpoint when explicitly published by the workload",
    )
    environment_id: str | None = Field(
        default=None,
        serialization_alias="environmentId",
        description="Environment containing the addressable workflow session",
    )
    a2a_visibility: str = Field(
        default="user",
        serialization_alias="a2aVisibility",
        description="Explicit Agent Directory visibility scope",
    )
    created_at: str = Field(description="ISO 8601 creation timestamp")
    updated_at: str = Field(description="ISO 8601 last update timestamp")
    last_active: str = Field(description="ISO 8601 last activity timestamp")
    worked_seconds_24h: int | None = Field(
        default=None,
        description=(
            "Seconds Forge worked on this session in the last 24 hours: the union of its "
            "assistant turns in that window (LEX-1465). Set on GET /sessions; null when "
            "this Forge records no turn spans."
        ),
    )
    message_count: int = Field(description="Total chat messages exchanged")
    tokens_used: int = Field(description="Total tokens consumed")
    context: SessionContext = Field(default_factory=SessionContext)
    pod_name: str | None = Field(
        description="Kubernetes pod name (null when not running)",
    )
    error: str | None = Field(
        description="Failure reason or non-terminal runtime status detail",
    )
    tracker_issue_id: str | None = Field(
        default=None,
        description="Linked issue tracker identifier",
    )
    issue_tracker_url: str | None = Field(
        default=None,
        description="Web URL for the linked issue in the tracker",
    )
    launch_spec_id: UUID | None = Field(
        default=None,
        description="User launch spec used to configure this session",
    )
    archived_at: str | None = Field(
        default=None,
        description="ISO 8601 archive timestamp",
    )
    owner_id: str | None = Field(
        default=None,
        description="User ID of the session owner",
    )
    actor_id: str | None = Field(
        default=None,
        description="Workload that created the session on the owner's behalf, if any",
    )
    tenant_id: str | None = Field(
        default=None,
        description="Tenant ID for multi-tenant isolation",
    )
    instance_id: str | None = Field(
        default=None,
        description="This Forge node's id in its Guild registry (null when not joined)",
    )
    instance_name: str | None = Field(
        default=None,
        description="This Forge node's name in its Guild registry",
    )
    instance_slug: str | None = Field(
        default=None,
        description="This Forge node's slug in its Guild registry",
    )
    activity_state: str | None = Field(
        default=None,
        description=(
            "Current activity state "
            "(provisioning/active/idle/tool_executing/awaiting_input/stopped/error)"
        ),
    )
    activity_state_since: str | None = Field(
        default=None,
        description=(
            "ISO 8601 UTC timestamp of when the session entered its current "
            "activity_state (null if never reported). Lets clients render an "
            "accurate elapsed time for the current state."
        ),
    )
    turn_started_at: str | None = Field(
        default=None,
        description=(
            "ISO 8601 UTC timestamp of when the CURRENT turn started (the user's "
            "prompt landing). Stable across intra-turn active/tool_executing "
            "flips; null when no turn is in flight. Clients anchor the RUNNING "
            "elapsed to this (falling back to activity_state_since when null)."
        ),
    )
    activity_metadata: dict = Field(
        default_factory=dict,
        description="Metadata from the latest activity report",
    )
    startup: SessionStartup | None = Field(
        default=None,
        description=(
            "Stages of the latest launch as the runtime backend reported them (pod "
            "conditions and events, VM state), with when each began and ended; null "
            "for a session never started since stages were recorded"
        ),
    )
    needs_attention: bool = Field(
        default=False,
        description=(
            "True when the session is blocked waiting on the user "
            "(activity_state == awaiting_input). Lets clients and the iOS widget "
            "highlight 'needs you' sessions without re-deriving the rule."
        ),
    )
    workload_type: str = Field(
        default="session",
        description="Workload type used to launch the session",
    )
    origin: str = Field(
        default="volundr",
        description="Where the session originated (volundr, claude, codex)",
    )
    external_session_id: str | None = Field(
        default=None,
        description="Native CLI session id for imported sessions",
    )
    cli_session_id: str | None = Field(
        default=None,
        description="Captured CLI/agent conversation id; present once the session is resumable",
    )
    short_description: str | None = Field(
        default=None,
        description="Agent-maintained one-line summary of what the session is doing; null if unset",
    )
    description: str | None = Field(
        default=None,
        description="Agent-maintained fuller status (markdown); null if unset",
    )
    short_description_updated_at: str | None = Field(
        default=None,
        description="ISO 8601 time short_description last changed; null if never set",
    )
    description_updated_at: str | None = Field(
        default=None,
        description="ISO 8601 time description last changed; null if never set",
    )
    icon_etag: str | None = Field(
        default=None,
        description=(
            "ETag of the session's registered icon (GET /sessions/{id}/icon); null when it "
            "has none. Refetch the icon only when this changes."
        ),
    )
    last_work_at: str | None = Field(
        default=None,
        description=(
            "ISO 8601 source time of the newest work row (assistant output, result, "
            "content blocks, tool and turn hooks); null when none is known. Never the "
            "heartbeat (G10, F12d)."
        ),
    )
    tool_open: bool = Field(
        default=False,
        description="True while a tool call is open (a PreToolUse without its PostToolUse)",
    )
    open_controls: list[dict] | None = Field(
        default=None,
        description=(
            "Open human gates as [{request_id, kind, opened_at, tool_use_id?}] from the "
            "broker's control state; tool_use_id is the CLI's id for the call when known "
            "(LEX-1979); null means unknown, never 'none open'"
        ),
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
                "name": "fix-auth-bug",
                "model": "claude-sonnet-4-6",
                "source": {
                    "type": "git",
                    "repo": "github.com/acme/backend",
                    "branch": "main",
                },
                "status": "running",
                "chat_endpoint": "https://s-abc.volundr.dev/chat",
                "code_endpoint": "https://s-abc.volundr.dev/code",
                "created_at": "2025-01-15T10:30:00Z",
                "updated_at": "2025-01-15T11:45:00Z",
                "last_active": "2025-01-15T11:45:00Z",
                "message_count": 42,
                "tokens_used": 125000,
                "pod_name": "session-a1b2c3d4",
                "error": None,
            },
        },
    }

    @classmethod
    def from_session(
        cls,
        session: Session,
        *,
        people_count: int,
        public_host: str = "127.0.0.1",
    ) -> "SessionResponse":
        """Create response from domain model.

        ``people_count`` is the owner plus the session's active participant grants, which
        the domain model does not hold: the caller reads it from the grants, for a whole
        listing in one query.
        """
        chat_endpoint = _public_session_endpoint(
            session.chat_endpoint,
            str(session.id),
            public_host=public_host,
        )
        return cls(
            read_state=session.read_state,
            id=session.id,
            coordination=session.coordination,
            name=session.name,
            model=session.effective_model,
            launch_model=session.model,
            launch_effort=_launch_effort(session),
            launch_env=_launch_env(session),
            session_definition=session.session_definition,
            persona_name=session_persona_name(session.workload_config),
            workflow_run_id=session.workload_config.get(WORKFLOW_RUN_ID_KEY),
            workflow_member=session.workload_config.get(WORKFLOW_MEMBER_KEY),
            workflow_step_host=session.workload_config.get(WORKFLOW_STEP_HOST_KEY) is True,
            hosted_by=session.hosted_by,
            team=_session_team(session),
            team_member=_session_team_member(session),
            people_count=people_count,
            source=session.source,
            status=session.status,
            chat_endpoint=chat_endpoint,
            code_endpoint=session.code_endpoint,
            voice_endpoint=_session_voice_endpoint(session, chat_endpoint),
            a2a_card_url=_public_workload_url(
                session,
                "a2aCardUrl",
                "a2a_card_url",
            ),
            a2a_endpoint_url=_public_workload_url(
                session,
                "a2aEndpointUrl",
                "a2a_endpoint_url",
            ),
            environment_id=(
                str(
                    session.workload_config.get("environmentId")
                    or session.workload_config.get("environment_id")
                    or ""
                ).strip()
                or None
            ),
            a2a_visibility=(
                str(
                    session.workload_config.get("a2aVisibility")
                    or session.workload_config.get("a2a_visibility")
                    or "user"
                ).strip()
                or "user"
            ),
            created_at=session.created_at.isoformat(),
            updated_at=session.updated_at.isoformat(),
            last_active=(
                session.last_active.isoformat()
                if session.last_active
                else session.created_at.isoformat()
            ),
            message_count=session.message_count,
            tokens_used=session.tokens_used,
            context=session.context,
            pod_name=session.pod_name,
            error=session.error,
            tracker_issue_id=session.tracker_issue_id,
            issue_tracker_url=session.issue_tracker_url,
            launch_spec_id=session.launch_spec_id,
            archived_at=(session.archived_at.isoformat() if session.archived_at else None),
            owner_id=session.owner_id,
            actor_id=session.actor_id,
            tenant_id=session.tenant_id,
            activity_state=(session.activity_state.value if session.activity_state else None),
            activity_state_since=(
                session.activity_state_since.isoformat() if session.activity_state_since else None
            ),
            turn_started_at=(
                session.turn_started_at.isoformat() if session.turn_started_at else None
            ),
            activity_metadata=session.activity_metadata,
            startup=session.startup,
            needs_attention=session.needs_attention,
            workload_type=session.workload_type,
            origin=session.origin,
            external_session_id=session.external_session_id,
            cli_session_id=session.cli_session_id,
            short_description=session.short_description,
            description=session.description,
            short_description_updated_at=(
                session.short_description_updated_at.isoformat()
                if session.short_description_updated_at
                else None
            ),
            description_updated_at=(
                session.description_updated_at.isoformat()
                if session.description_updated_at
                else None
            ),
            icon_etag=session.icon_etag,
            last_work_at=(session.last_work_at.isoformat() if session.last_work_at else None),
            tool_open=session.tool_open,
            open_controls=session.open_controls,
        )


class SessionStatusResponse(BaseModel):
    """Cheap persisted usage status; no broker, transcript, or provider call on read."""

    context: SessionContext = Field(default_factory=SessionContext)
    last_turn: UsageTokenCounts = Field(default_factory=UsageTokenCounts)
    totals: UsageTokenCounts = Field(default_factory=UsageTokenCounts)
    compactions: int | None = Field(
        default=None,
        ge=0,
        strict=True,
        description="Observed native compaction boundaries; null when the count is unknown",
    )
    model: str | None = None
    engine: str | None = None
    host: str | None = None
    started_at: datetime | None = None
    uptime_s: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    cost_estimate: float | None = Field(
        default=None,
        ge=0,
        strict=True,
        allow_inf_nan=False,
        description=(
            "Reported native cost in USD; null when unavailable, "
            "possibly partial when totals_complete is false"
        ),
    )
    usage_available: bool | None = Field(
        default=None,
        strict=True,
        description="Whether current context is measured; null means no usage evidence yet",
    )
    usage_reason: str | None = None
    totals_complete: bool | None = Field(
        default=None,
        strict=True,
        description=(
            "Whether observed accounting covers the runtime history; false means "
            "totals, compactions and available cost are observed lower bounds"
        ),
    )

    @classmethod
    def from_session(
        cls,
        session: Session,
        *,
        host: str | None = None,
        now: datetime | None = None,
    ) -> "SessionStatusResponse":
        usage = session.session_usage or {}

        def counts(name: str) -> UsageTokenCounts:
            measured = usage.get(name) or {}
            return UsageTokenCounts.model_validate(
                {key: measured.get(key) for key in ("input", "cache_read", "cache_write", "output")}
            )

        result = cls(
            context=session.context,
            last_turn=counts("last_turn"),
            totals=counts("totals"),
            compactions=usage.get("compactions"),
            model=session.effective_model or None,
            engine=usage.get("engine"),
            host=host,
            started_at=usage.get("started_at"),
            cost_estimate=usage.get("cost_estimate"),
            usage_available=usage.get("usage_available"),
            usage_reason=usage.get("usage_reason"),
            totals_complete=usage.get("totals_complete"),
        )
        # A stopped session has no measured end time here. Do not let its uptime
        # grow after stop, or infer a start/end from unrelated row update times.
        live = session.status in {
            SessionStatus.STARTING,
            SessionStatus.PROVISIONING,
            SessionStatus.RUNNING,
        }
        if live and result.started_at is not None and result.started_at.tzinfo is not None:
            elapsed = ((now or datetime.now(UTC)) - result.started_at).total_seconds()
            if elapsed >= 0:
                result.uptime_s = elapsed
        return result


class SessionRoomInfo(BaseModel):
    """The caller's own durable grant on a session they participate in."""

    role: str = Field(description="viewer/approver")
    participant_status: str = Field(description="invited/active/revoked")
    expires_at: str | None = Field(default=None, description="ISO 8601 grant expiry, if any")


class SessionRoomCoordination(BaseModel):
    """The project a shared session belongs to: its id and the session's role only.

    ``SessionCoordination`` also carries the parent reference, objective,
    context revision and labels; a room participant gets none of them.
    """

    project_id: UUID = Field(description="Project the session belongs to")
    role: str = Field(description="The session's role inside the project")


class SessionRoomSummary(BaseModel):
    """Room-visibility shape for a session the caller participates in but does
    not own. Carries what a participant needs to list the session under its
    project, render it and attach to its room: identity, status, owner, the
    project it belongs to (``coordination``: project id and role only), the
    model, last activity, whether it needs a person, and ``chat_endpoint``.

    ``chat_endpoint`` is the same proxied session URL the owner is given; the
    session proxy and the Skuld broker enforce the caller's room role on it, so
    holding the URL grants nothing. Deliberately excludes everything else
    ``SessionResponse`` exposes: repo, branch, local_path, code_endpoint,
    pod_name, error, activity_metadata, source, and external ids stay
    owner/admin-only — Cedar authorizes this shape through ``read_room``, never
    ``read`` (see ForgeService.list_participant_only_sessions). ``room.role``
    only decides what the web client renders; the actual attach/message gating
    still runs server-side (session proxy + Skuld broker).
    """

    kind: Literal["room_summary"] = "room_summary"
    id: UUID = Field(description="Unique session identifier")
    name: str = Field(description="Human-readable session name")
    status: SessionStatus = Field(description="Current lifecycle status")
    owner_id: str | None = Field(default=None, description="User ID of the session owner")
    owner_name: str | None = Field(
        default=None,
        description="Who shared the session: the owner's display name, when the directory has one",
    )
    room: SessionRoomInfo
    coordination: SessionRoomCoordination | None = Field(
        default=None,
        description="Project the session belongs to (project id and role); null when it has none",
    )
    model: str = Field(description="LLM model identifier")
    chat_endpoint: str | None = Field(
        default=None,
        description=(
            "Skuld chat proxy URL (null when not running); the room role is enforced "
            "by the proxy, not by holding this URL"
        ),
    )
    last_active: str = Field(description="ISO 8601 last activity timestamp")
    activity_state: str | None = Field(
        default=None,
        description=(
            "Current activity state "
            "(provisioning/active/idle/tool_executing/awaiting_input/stopped/error)"
        ),
    )
    needs_attention: bool = Field(
        default=False,
        description="True when the session is blocked waiting on a person (awaiting_input)",
    )


class SessionEndpoints(BaseModel):
    """Response model for session endpoints after start."""

    chat_endpoint: str = Field(description="Skuld chat proxy URL")
    code_endpoint: str = Field(description="Editor IDE URL")


class ProviderResponse(BaseModel):
    """Response model for a configured git provider."""

    name: str = Field(description="Provider name (e.g. GitHub)")
    type: GitProviderType = Field(description="Git provider type")
    orgs: list[str] = Field(description="Configured organizations")

    @classmethod
    def from_provider_info(cls, info: ProviderInfo) -> "ProviderResponse":
        """Create response from domain model."""
        return cls(name=info.name, type=info.type, orgs=list(info.orgs))


class RepoResponse(BaseModel):
    """Response model for a repository."""

    provider: GitProviderType = Field(description="Git provider type")
    org: str = Field(description="Organization or group name")
    name: str = Field(description="Repository name")
    url: str = Field(description="Web URL for the repository")
    default_branch: str = Field(description="Default branch name")
    branches: list[str] = Field(description="Available branch names")


class HelpAnswerRequest(BaseModel):
    """Request body answering a session peer's pending help request."""

    answer: str
    source: str = "external"


class QuestionAnswerRequest(BaseModel):
    """Body of ``POST /notifications/{id}/answer`` (LEX-1932)."""

    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(
        pattern=r"^[A-Za-z0-9._:-]{1,200}$",
        description="The answer's message id at the asking session; the same id is a retry.",
    )
    device_id: str = Field(
        min_length=1,
        max_length=MAX_DEVICE_ID_CHARS,
        pattern=r"^[^\x00]+$",
        description="The answering install's opaque id (the app keeps one per install).",
    )
    device_label: str = Field(
        min_length=1,
        max_length=MAX_DEVICE_LABEL_CHARS,
        pattern=r"^[^\x00]*\S[^\x00]*$",
        description='What the app shows: "iPhone", "iPad", "Mac".',
    )
    content: str = Field(
        min_length=1,
        pattern=r"\S",
        description="The message the asking session receives, as the app writes it.",
    )
    answers: list[dict[str, Any]] | None = Field(
        default=None, description="The structured answer per ask item, kept as sent."
    )


class _BrokerNotServingError(Exception):
    """The session proxy says the broker is not serving (``x-niuu-broker-unavailable``)."""

    def __str__(self) -> str:
        return f"broker not serving ({self.args[0]})"


class ErrorResponse(BaseModel):
    """Response model for errors."""

    detail: str = Field(description="Human-readable error message")


class BrokerChronicleReport(BaseModel):
    """Request model for broker-reported chronicle data at session shutdown."""

    summary: str | None = Field(
        default=None,
        description="AI-generated summary of work accomplished",
    )
    key_changes: list[str] | None = Field(
        default=None,
        description="List of key changes made during the session",
    )
    unfinished_work: str | None = Field(
        default=None,
        description="Incomplete work for the next session",
    )
    duration_seconds: int | None = Field(
        default=None,
        ge=0,
        description="Session duration in seconds",
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "summary": "Fixed JWT validation bypass in auth middleware",
                "key_changes": [
                    "Fixed token expiry check in jwt_validator.py",
                    "Added regression test for expired tokens",
                ],
                "unfinished_work": "Refresh token rotation not yet implemented",
                "duration_seconds": 1800,
            },
        },
    }


class ChronicleCreate(BaseModel):
    """Request model for creating a chronicle from a session."""

    session_id: UUID = Field(
        description="Session ID to create a chronicle entry for",
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "session_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
            },
        },
    }


class ChronicleUpdate(BaseModel):
    """Request model for updating a chronicle."""

    summary: str | None = Field(
        default=None,
        description="Updated summary of work accomplished",
    )
    key_changes: list[str] | None = Field(
        default=None,
        description="Updated list of key changes",
    )
    unfinished_work: str | None = Field(
        default=None,
        description="Updated description of incomplete work",
    )
    tags: list[str] | None = Field(
        default=None,
        description="Updated tags for categorization",
    )
    status: ChronicleStatus | None = Field(
        default=None,
        description="New chronicle status (draft or complete)",
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "summary": "Fixed JWT validation bypass in auth middleware",
                "key_changes": ["Fixed token expiry check", "Added regression test"],
                "tags": ["bugfix", "security"],
                "status": "complete",
            },
        },
    }


class ChronicleResponse(BaseModel):
    """Response model for a chronicle."""

    id: UUID = Field(description="Unique chronicle identifier")
    session_id: UUID | None = Field(
        description="Session that produced this chronicle",
    )
    status: ChronicleStatus = Field(description="Draft or complete")
    project: str = Field(description="Project name from the repository")
    repo: str = Field(description="Git repository URL")
    branch: str = Field(description="Git branch used during the session")
    model: str = Field(description="LLM model used during the session")
    config_snapshot: dict = Field(
        description="Session configuration snapshot",
    )
    summary: str | None = Field(
        description="AI-generated summary of work accomplished",
    )
    key_changes: list[str] = Field(
        description="Significant changes made during the session",
    )
    unfinished_work: str | None = Field(
        description="Incomplete work for the next session",
    )
    token_usage: int = Field(description="Total tokens consumed")
    cost: float | None = Field(description="Estimated cost in USD")
    duration_seconds: int | None = Field(
        description="Wall-clock session duration in seconds",
    )
    tags: list[str] = Field(description="User-defined tags")
    parent_chronicle_id: UUID | None = Field(
        description="Parent chronicle for reforge chains",
    )
    created_at: str = Field(description="ISO 8601 creation timestamp")
    updated_at: str = Field(description="ISO 8601 last update timestamp")

    model_config = {
        "json_schema_extra": {
            "example": {
                "id": "b2c3d4e5-f6a7-8901-bcde-f12345678901",
                "session_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
                "status": "complete",
                "project": "backend",
                "repo": "github.com/acme/backend",
                "branch": "fix/auth-bug",
                "model": "claude-sonnet-4-6",
                "config_snapshot": {},
                "summary": "Fixed JWT validation bypass",
                "key_changes": [
                    "Fixed token expiry check",
                    "Added regression test",
                ],
                "unfinished_work": None,
                "token_usage": 125000,
                "cost": 0.47,
                "duration_seconds": 1800,
                "tags": ["bugfix", "security"],
                "parent_chronicle_id": None,
                "created_at": "2025-01-15T10:30:00Z",
                "updated_at": "2025-01-15T11:00:00Z",
            },
        },
    }

    @classmethod
    def from_chronicle(cls, chronicle: Chronicle) -> "ChronicleResponse":
        """Create response from domain model."""
        return cls(
            id=chronicle.id,
            session_id=chronicle.session_id,
            status=chronicle.status,
            project=chronicle.project,
            repo=chronicle.repo,
            branch=chronicle.branch,
            model=chronicle.model,
            config_snapshot=chronicle.config_snapshot,
            summary=chronicle.summary,
            key_changes=chronicle.key_changes,
            unfinished_work=chronicle.unfinished_work,
            token_usage=chronicle.token_usage,
            cost=float(chronicle.cost) if chronicle.cost is not None else None,
            duration_seconds=chronicle.duration_seconds,
            tags=chronicle.tags,
            parent_chronicle_id=chronicle.parent_chronicle_id,
            created_at=chronicle.created_at.isoformat(),
            updated_at=chronicle.updated_at.isoformat(),
        )


class TimelineEventResponse(BaseModel):
    """Response model for a single timeline event."""

    t: int = Field(description="Seconds elapsed since session start")
    type: str = Field(description="Event type (session, message, file, etc.)")
    label: str = Field(description="Display text for the event")
    tokens: int | None = Field(
        default=None,
        description="Tokens consumed (message events)",
    )
    action: str | None = Field(
        default=None,
        description="File action (created, modified, deleted)",
    )
    ins: int | None = Field(
        default=None,
        description="Lines inserted (file events)",
    )
    del_: int | None = Field(
        default=None,
        alias="del",
        description="Lines deleted (file events)",
    )
    hash: str | None = Field(
        default=None,
        description="Short commit hash (git events)",
    )
    exit: int | None = Field(
        default=None,
        description="Exit code (terminal events)",
    )

    model_config = {"populate_by_name": True}


class TimelineFileResponse(BaseModel):
    """Response model for a file summary in the timeline."""

    path: str = Field(description="File path relative to the workspace")
    status: str = Field(description="Change status: new, mod, or del")
    ins: int = Field(description="Total lines inserted")
    del_: int = Field(alias="del", description="Total lines deleted")

    model_config = {"populate_by_name": True}


class TimelineCommitResponse(BaseModel):
    """Response model for a commit summary in the timeline."""

    hash: str = Field(description="Short commit hash")
    msg: str = Field(description="Commit message")
    time: str = Field(description="Wall clock time (e.g. 14:35)")


class TimelineResponseModel(BaseModel):
    """Response model for the full timeline."""

    events: list[TimelineEventResponse] = Field(
        description="Ordered list of timeline events",
    )
    files: list[TimelineFileResponse] = Field(
        description="Aggregated file change summaries",
    )
    commits: list[TimelineCommitResponse] = Field(
        description="Commit summaries",
    )
    token_burn: list[int] = Field(
        description="Token usage per time bucket",
    )


class TimelineEventCreate(BaseModel):
    """Request model for adding a timeline event."""

    t: int = Field(..., ge=0, description="Seconds elapsed since session start")
    type: str = Field(
        ...,
        pattern="^(session|message|file|git|terminal|error)$",
        description="Event type",
    )
    label: str = Field(..., min_length=1, description="Display text")
    tokens: int | None = Field(
        default=None,
        ge=0,
        description="Tokens consumed (message events)",
    )
    action: str | None = Field(
        default=None,
        pattern="^(created|modified|deleted)$",
        description="File action (created, modified, deleted)",
    )
    ins: int | None = Field(
        default=None,
        ge=0,
        description="Lines inserted (file events)",
    )
    del_: int | None = Field(
        default=None,
        ge=0,
        alias="del",
        description="Lines deleted (file events)",
    )
    hash: str | None = Field(
        default=None,
        max_length=40,
        description="Short commit hash (git events)",
    )
    exit_code: int | None = Field(
        default=None,
        alias="exit",
        description="Exit code (terminal events)",
    )

    model_config = {"populate_by_name": True}


class StatsResponse(BaseModel):
    """Response model for aggregate statistics. "Today" is the current UTC day."""

    active_sessions: int = Field(default=0, description="Currently running sessions")
    total_sessions: int = Field(default=0, description="Total sessions (all statuses)")
    sessions_today: int = Field(default=0, description="Sessions created today (UTC)")
    tokens_today: int = Field(default=0, description="Tokens consumed today (UTC)")
    local_tokens: int = Field(default=0, description="Tokens from local models today (UTC)")
    cloud_tokens: int = Field(default=0, description="Tokens from cloud models today (UTC)")
    cost_today: float = Field(default=0.0, description="Total cloud cost today (UTC) in USD")
    instance_id: str | None = Field(
        default=None,
        description="This Forge node's id in its Guild registry (null when not joined)",
    )
    instance_name: str | None = Field(
        default=None,
        description="This Forge node's name in its Guild registry",
    )
    instance_slug: str | None = Field(
        default=None,
        description="This Forge node's slug in its Guild registry",
    )
    sparklines: dict[str, list[float]] = Field(
        default_factory=dict,
        description=(
            "Historical KPI samples for lightweight dashboard sparklines; "
            "sessionsToday holds one count per UTC day, oldest first, ending today"
        ),
    )


class TokenUsageReport(BaseModel):
    """Request model for reporting token usage."""

    tokens: int = Field(
        ...,
        gt=0,
        description="Number of tokens used",
    )
    provider: str = Field(
        ...,
        pattern="^(cloud|local)$",
        description="Model provider (cloud or local)",
    )
    model: str = Field(
        ...,
        min_length=1,
        max_length=100,
        description="Model identifier",
    )
    message_count: int = Field(
        default=1,
        ge=1,
        description="Number of messages in this usage report",
    )
    cost: float | None = Field(
        default=None,
        ge=0,
        description="Pre-calculated cost in USD (from CLI)",
    )


class TokenUsageResponse(BaseModel):
    """Response model for token usage record."""

    id: str = Field(description="Usage record identifier")
    session_id: str = Field(description="Session the usage belongs to")
    recorded_at: str = Field(description="ISO 8601 timestamp of recording")
    tokens: int = Field(description="Number of tokens used")
    provider: str = Field(description="Model provider (cloud or local)")
    model: str = Field(description="Model identifier")
    cost: float | None = Field(description="Cost in USD (null for local)")


class WorkspaceResponse(BaseModel):
    """Response model for a workspace."""

    id: UUID = Field(description="Unique workspace identifier")
    session_id: UUID = Field(description="Session this workspace belongs to")
    user_id: str = Field(description="Owner user ID")
    tenant_id: str = Field(description="Tenant ID")
    pvc_name: str = Field(description="Kubernetes PVC name")
    status: str = Field(description="Workspace status (active, archived)")
    size_gb: int = Field(description="Allocated storage in GB")
    created_at: str = Field(description="ISO 8601 creation timestamp")
    archived_at: str | None = Field(
        description="ISO 8601 archive timestamp",
    )
    deleted_at: str | None = Field(
        description="ISO 8601 deletion timestamp",
    )
    session_name: str | None = Field(None, description="Name of the associated session")
    source_url: str | None = Field(None, description="Git repository URL if applicable")
    source_ref: str | None = Field(None, description="Git branch/ref if applicable")

    @classmethod
    def from_workspace(cls, ws, session=None) -> "WorkspaceResponse":
        # Prefer workspace-stored metadata; fall back to session lookup.
        session_name = ws.name
        source_url = ws.source_url
        source_ref = ws.source_ref
        if session is not None:
            if not session_name:
                session_name = session.name
            if not source_url and hasattr(session.source, "repo"):
                source_url = session.source.repo
            if not source_ref and hasattr(session.source, "branch"):
                source_ref = session.source.branch
        return cls(
            id=ws.id,
            session_id=ws.session_id,
            user_id=ws.user_id,
            tenant_id=ws.tenant_id,
            pvc_name=ws.pvc_name,
            status=ws.status.value if hasattr(ws.status, "value") else ws.status,
            size_gb=ws.size_gb,
            created_at=ws.created_at.isoformat() if ws.created_at else "",
            archived_at=ws.archived_at.isoformat() if ws.archived_at else None,
            deleted_at=ws.deleted_at.isoformat() if ws.deleted_at else None,
            session_name=session_name,
            source_url=source_url,
            source_ref=source_ref,
        )


def _inline_disposition(filename: str) -> str:
    """``inline`` with the file's name, RFC 6266 style (as Starlette's FileResponse)."""
    quoted = quote(filename)
    if quoted != filename:
        return f"inline; filename*=utf-8''{quoted}"
    return f'inline; filename="{filename}"'


def _implicit_dev_reader(request: Request) -> bool:
    """An allow-all identity about to resolve a caller who named no one to its dev user."""
    from identity.adapters.identity import AllowAllIdentityAdapter

    if not isinstance(getattr(request.app.state, "identity", None), AllowAllIdentityAdapter):
        return False
    named = request.headers.get("x-auth-user-id", "").strip()
    return not named and not request.query_params.get("devUserId", "").strip()


def _register_bookmark_routes(
    router: APIRouter,
    bookmarks: SessionBookmarkService,
    *,
    forge: ForgeService,
    optional_principal: Callable[..., Awaitable[Principal | None]],
    get_conversation: Callable[..., Awaitable[dict]],
    dev_reader_allowed: bool,
) -> None:
    """Per-reader message bookmarks (LEX-3516), scoped like ``/read-state``.

    A message is a row of ``GET /sessions/{id}/conversation``, named by that row's
    ``id`` (the turn id every Lexi client holds per rendered message). Bookmarks are the
    authenticated reader's own: no route takes a reader id, and every answer names the
    reader it was served for in ``X-Forge-Bookmark-Reader`` so a proxy can verify it
    acted as its caller. Changes publish the ``session_bookmark`` hint on
    ``GET /sessions/stream`` to that reader only.
    """

    async def identified(request: Request, response: Response) -> Principal:
        """The reader, established before any bookmark is read or written.

        Refused (nothing read or written, nothing published):

        * no reader identity (401);
        * the implicit development fallback: an allow-all identity that resolved a caller
          who named no one (no ``x-auth-user-id``, no ``devUserId``) to its dev user,
          unless this Forge runs ``auth_mode: none``, where that single development
          reader is the operator's explicit choice (403);
        * a reader asserted in ``X-Forge-Bookmark-Reader`` (Niuu sends its caller) that
          is not the principal this Forge resolved (409, ``bookmark_reader_mismatch``).
        """
        principal = await optional_principal(request, strict=True)
        if principal is None:
            raise HTTPException(status_code=401, detail="Reader identity is required")
        if not dev_reader_allowed and _implicit_dev_reader(request):
            raise HTTPException(
                status_code=403,
                detail=(
                    "No reader identity: this Forge resolves an unidentified caller to its "
                    "development user, which cannot own bookmarks unless auth_mode is 'none'"
                ),
            )
        asserted = request.headers.get(BOOKMARK_READER_HEADER)
        if asserted is not None:
            try:
                expected = decode_reader(asserted)
            except BookmarkReaderError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            if expected != principal.user_id:
                raise HTTPException(
                    status_code=409,
                    detail="This Forge resolved the caller as a different reader than asserted",
                    headers={"x-forge-error-code": BOOKMARK_READER_MISMATCH},
                )
        response.headers[BOOKMARK_READER_HEADER] = encode_reader(principal.user_id)
        return principal

    async def existing(session_id: UUID) -> Session:
        session = await forge.get_session(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail=f"Session not found: {session_id}")
        return session

    async def readable_session(request: Request, response: Response, session_id: UUID):
        principal = await identified(request, response)
        session = await existing(session_id)
        try:
            await forge.ensure_access(session, principal, "read")
        except SessionAccessDeniedError:
            raise HTTPException(status_code=403, detail="Access denied") from None
        return principal, session

    def checked_turn_id(turn_id: str) -> str:
        if "\x00" in turn_id:
            raise HTTPException(status_code=422, detail="turn_id must not contain NUL")
        return turn_id

    async def conversation_row(
        request: Request, response: Response, session: Session, turn_id: str
    ) -> dict:
        """The conversation row ``turn_id`` names (a completion id resolves to its row).

        A stopped session is read from the shallow per-seq cache; a running one asks its
        broker for that one row. Missing: 404 from the conversation reader.
        """
        reading = {
            "request": request,
            "response": response,
            "session_id": session.id,
            "detail": "shallow",
            "limit": 0,
            "before": 0,
            "after": -1,
            "max_bytes": 0,
            "after_id": None,
            "history_protocol": 0,
            "cursor": None,
            "part_paging": False,
            "tail": 0,
            "since_turn": None,
        }
        if session.chat_endpoint:
            return (await get_conversation(**reading, turn_id=turn_id))["turn"]
        listing = await get_conversation(**reading, turn_id=None)
        turns = listing.get("turns") if isinstance(listing, dict) else None
        turn = resolve_timeline_turn(turns if isinstance(turns, list) else [], turn_id)
        if turn is None:
            raise HTTPException(404, "History item no longer exists in this projection")
        return turn

    @router.put(
        "/sessions/{session_id}/bookmarks/{turn_id}",
        response_model=SessionBookmark,
        tags=["Sessions"],
        responses={
            404: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
        },
    )
    async def put_session_bookmark(
        request: Request,
        response: Response,
        session_id: UUID = Path(description="Unique session identifier"),
        turn_id: str = Path(min_length=1, description="The message's conversation row id"),
    ) -> SessionBookmark:
        """Bookmark one message for the authenticated reader. Idempotent.

        The snapshot (role, sender, excerpt, the message's own time, its log ``seq``)
        is read here from the session's conversation, so the caller sends no body. An
        id the conversation does not hold, or a row that is not a user or assistant
        message, is 404; a message still being written is 409; a row with no text (a
        tool-only step) is 422. Bookmarking an already bookmarked message returns the
        existing bookmark (filling ``seq`` if the log has it now). The returned
        ``turn_id`` is the row's id (a completion id resolves to its row's id).

        ```
        curl -X PUT -H "Authorization: Bearer $TOKEN" \\
          "$FORGE/api/v1/forge/sessions/$SESSION/bookmarks/$TURN_ID"
        ```
        """
        principal, session = await readable_session(request, response, session_id)
        turn = await conversation_row(request, response, session, checked_turn_id(turn_id))
        try:
            return await bookmarks.add(session_id, principal, turn)
        except (BookmarkInProgressError, BookmarkChangedError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        except (BookmarkEmptyError, BookmarkIdError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        except (BookmarkTargetError, BookmarkSessionGoneError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None

    @router.delete(
        "/sessions/{session_id}/bookmarks/{turn_id}",
        tags=["Sessions"],
        responses={404: {"model": ErrorResponse}},
    )
    async def delete_session_bookmark(
        request: Request,
        response: Response,
        session_id: UUID = Path(description="Unique session identifier"),
        turn_id: str = Path(min_length=1, description="The bookmark's turn_id"),
    ) -> dict[str, Any]:
        """Remove the reader's bookmark on one message. Idempotent.

        Removing one's own bookmark needs no read access to the session any more (a
        reader who lost it can still clean up). The stored ``turn_id`` always works,
        whatever the transcript says now; a completion id the reader may still resolve
        removes the row it resolves to, as PUT stored it. ``removed`` says whether a
        bookmark existed, and ``turn_id`` is the one removed. 404 only when the session
        does not exist.

        ```
        curl -X DELETE -H "Authorization: Bearer $TOKEN" \\
          "$FORGE/api/v1/forge/sessions/$SESSION/bookmarks/$TURN_ID"
        ```
        """
        principal = await identified(request, response)
        session = await existing(session_id)
        removed = await bookmarks.remove(session_id, principal, [checked_turn_id(turn_id)])
        if removed is None:
            alias = await _alias_of(request, response, session, principal, turn_id)
            if alias is not None:
                removed = await bookmarks.remove(session_id, principal, [alias])
        return {
            "session_id": str(session_id),
            "turn_id": removed or turn_id,
            "removed": removed is not None,
        }

    async def _alias_of(
        request: Request, response: Response, session: Session, principal: Principal, turn_id: str
    ) -> str | None:
        """The row a completion id resolves to, when the reader may still read the session."""
        try:
            await forge.ensure_access(session, principal, "read")
            row_id = str((await conversation_row(request, response, session, turn_id))["id"])
        except SessionAccessDeniedError:
            return None  # not readable now: only the stored id can match
        except HTTPException as exc:
            if exc.status_code in (403, 404):
                return None  # not in the transcript now (or not readable)
            raise  # a transient failure (503): no claim that nothing was bookmarked
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail="The transcript could not be read to resolve this id; retry",
            ) from exc
        checked_turn_id(row_id)
        return row_id if row_id != turn_id else None

    @router.get(
        "/sessions/{session_id}/bookmarks",
        tags=["Sessions"],
        responses={404: {"model": ErrorResponse}},
    )
    async def list_session_bookmarks(
        request: Request,
        response: Response,
        session_id: UUID = Path(description="Unique session identifier"),
    ) -> dict[str, Any]:
        """The reader's bookmarks in one session, newest first.

        ```
        curl -H "Authorization: Bearer $TOKEN" \\
          "$FORGE/api/v1/forge/sessions/$SESSION/bookmarks"
        ```
        """
        principal, _ = await readable_session(request, response, session_id)
        items = await bookmarks.list_for_session(session_id, principal.user_id)
        return {
            "session_id": str(session_id),
            "items": [item.model_dump(mode="json") for item in items],
        }

    @router.get("/bookmarks", response_model=SessionBookmarkPage, tags=["Sessions"])
    async def list_bookmarks(
        request: Request,
        response: Response,
        before: str | None = Query(
            None, description="Return bookmarks older than this position (from next_before)"
        ),
        limit: int | None = Query(
            None,
            ge=1,
            lt=BIGINT_MAX,
            description="Page size; omitted returns every remaining bookmark",
        ),
    ) -> SessionBookmarkPage:
        """The reader's bookmarks across this Forge's sessions, newest first.

        Only sessions the reader may read now are listed. Each row carries the
        session's name, persona (``agent_name``) and project. The Niuu host's
        ``GET /bookmarks?all_instances=true`` merges every Forge's list.

        ```
        curl -H "Authorization: Bearer $TOKEN" "$FORGE/api/v1/forge/bookmarks?limit=50"
        ```
        """
        principal = await identified(request, response)
        try:
            position = BookmarkCursor.parse(before) if before is not None else None
        except BookmarkCursorError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

        async def readable(session_ids: set[UUID]) -> set[UUID]:
            sessions = await forge.get_many_sessions(list(session_ids))
            allowed: set[UUID] = set()
            for session_id, session in sessions.items():
                try:
                    await forge.ensure_access(session, principal, "read")
                except SessionAccessDeniedError:
                    continue
                allowed.add(session_id)
            return allowed

        return await bookmarks.list_for_user(
            principal.user_id, before=position, limit=limit, readable=readable
        )


def create_router(
    session_service: SessionService,
    stats_service: StatsService | None = None,
    token_service: TokenService | None = None,
    pricing_provider: PricingProvider | None = None,
    broadcaster: EventBroadcaster | None = None,
    repo_service: RepoService | None = None,
    chronicle_service: ChronicleService | None = None,
    archive_service=None,
    *,
    external_session_service: ExternalSessionService | None = None,
    device_repository: DeviceTokenRepository | None = None,
    on_device_registered: Callable[[str], Awaitable[object]] | None = None,
    on_environment_assumed: Callable[[EnvironmentAssumed], None] | None = None,
    prefix: str = "/api/v1/forge",
    server_public_host: str = "127.0.0.1",
    openshell_internal_gateway_url: str = DEFAULT_OPENSHELL_INTERNAL_GATEWAY_URL,
    preview_cache: PreviewCache | None = None,
    preview_cache_dir: FilePath | str = DEFAULT_PREVIEW_CACHE_DIR,
    preview_default_edge: int = PREVIEW_MAX_EDGE,
    preview_min_edge: int = PREVIEW_MIN_EDGE,
    preview_edge_limit: int = PREVIEW_EDGE_LIMIT,
    durable_transcripts: DurableTranscripts | None = None,
    project_service=None,
    project_integration_service=None,
    project_team_service=None,
    project_memory_service=None,
    runtime_build: dict | None = None,
    session_status_host: str | None = None,
    runtime_health_timeout: float = 3.0,
    session_file_connect_timeout: float = 10.0,
    session_file_read_timeout: float = 60.0,
    history_max_turns: int = 15,
    history_max_bytes: int = 256 * 1024,
    session_participant_service: SessionParticipantService,
    presented_file_store: PresentedFileStore | None = None,
    guild_membership: GuildMembership | None = None,
    persona_playability: PersonaPlayabilityPort | None = None,
    mcp_reconnect_factory: Callable[..., SessionMcpReconnectService] | None = None,
    mcp_broker_timeout: float = 600.0,
    session_icon_processor: SessionIconProcessor | None = None,
    bookmark_service: SessionBookmarkService | None = None,
    bookmark_dev_reader_allowed: bool = False,
    message_deliveries: MessageDeliveryRepository | None = None,
    brokers_claim_messages: bool = False,
    message_broker_wait_seconds: float = 8.0,
    message_log: MessageLog | None = None,
) -> APIRouter:
    """Create FastAPI router with session, stats, token, repo, and SSE endpoints.

    With *guild_membership*, every session and the stats carry this node's
    ``instance_*`` fields, as the Guild facade puts them on each aggregated item,
    so a client reading the node directly can tell whose they are.
    """
    router = APIRouter(prefix=prefix)
    if session_icon_processor is None:
        from volundr.adapters.outbound.pillow_session_icons import PillowSessionIconProcessor

        session_icon_processor = PillowSessionIconProcessor()
    if preview_cache is None:
        preview_cache = PreviewCache(preview_cache_dir, max_edge=preview_default_edge)
    if not preview_min_edge <= preview_cache.max_edge <= preview_edge_limit:
        raise ValueError(
            f"tool_result_preview.default_edge {preview_cache.max_edge} must lie within "
            f"min_edge {preview_min_edge} and max_edge {preview_edge_limit}"
        )
    if durable_transcripts is None:
        durable_transcripts = DurableTranscripts()
    event_stream = None
    if broadcaster is not None:
        if stats_service is None:
            raise ValueError(
                "The session event stream computes stats_updated per subscriber; "
                "pass stats_service together with broadcaster"
            )
        event_stream = SessionEventStream(broadcaster, session_service, stats_service)

    own_instance_fields = (
        guild_membership.instance.fields()
        if guild_membership is not None and guild_membership.instance is not None
        else {}
    )

    async def _session_responses(sessions: list[Session]) -> list[SessionResponse]:
        """The responses for *sessions*, their people counted in one query for the lot."""
        counts = await session_participant_service.people_counts([s.id for s in sessions])
        responses = [
            SessionResponse.from_session(
                s, people_count=counts[s.id], public_host=server_public_host
            )
            for s in sessions
        ]
        if not own_instance_fields:
            return responses
        return [response.model_copy(update=own_instance_fields) for response in responses]

    async def _session_response(session: Session) -> SessionResponse:
        return (await _session_responses([session]))[0]

    def _http_proxy_target(url: str) -> tuple[str, dict[str, str]]:
        return _server_side_http_proxy_target(
            url,
            gateway_url=openshell_internal_gateway_url,
        )

    async def _broker_request(
        session: Session, base_url: str, *path_segments: str, in_cluster: bool = False
    ) -> tuple[str, dict[str, str]]:
        """The URL and routing headers that reach ``path_segments`` on the session's broker.

        A pod manager that names its broker target (VM sessions, whose chat endpoint is
        Forge's own session proxy) is dialled there; every other session is reached at
        its chat endpoint ``base_url``. ``in_cluster`` is for a read with no user
        credential to present at that endpoint (a session on another Forge).
        """
        target = await (
            forge.get_server_broker_target(session)
            if in_cluster
            else forge.get_broker_target(session)
        )
        if target is not None:
            return broker_target_request(target, *path_segments)
        return _http_proxy_target(_session_proxy_url(base_url, *path_segments))

    @router.get("/version", tags=["Forge"])
    async def forge_version() -> dict:
        """Identify the running Forge API build (git sha / branch) so an operator
        can confirm which version is live. Existing Skuld brokers may still run an older
        build; inspect /sessions/{id}/runtime-version for their loaded identity."""
        from niuu.build_info import build_info

        return {"service": "forge-api", **build_info()}

    forge = ForgeService(
        session_service,
        stats_service=stats_service,
        token_service=token_service,
        pricing_provider=pricing_provider,
        repo_service=repo_service,
        chronicle_service=chronicle_service,
        archive_service=archive_service,
        project_service=project_service,
        session_participant_service=session_participant_service,
        persona_playability=persona_playability,
    )

    def _require_bound_workload_session(request: Request, session_id: UUID) -> None:
        require_bound_session(request, session_id)

    async def _optional_principal(request: Request, *, strict: bool = False) -> Principal | None:
        """Extract principal if identity is configured, else return None.

        Allows dev mode (no IDP) to work without auth headers while
        production deployments enforce tenant/ownership scoping.

        ``strict`` is for endpoints where an unidentified reader is meaningless
        (e.g. per-reader inbox state): even a dev-mode deployment with no IDP
        configured must still 401 rather than silently pick a reader.

        When a principal is found, also ensures the user row exists
        via the identity adapter's JIT provisioning.
        """
        identity = getattr(request.app.state, "identity", None)
        if identity is None:
            if strict:
                raise HTTPException(status_code=401, detail="Reader identity is required")
            return None

        from volundr.adapters.inbound.auth import extract_principal

        principal = await extract_principal(request)
        if vouched_session(request) is not None:
            # Another Forge's word about its session never creates a user here or
            # changes their tenant role; only their own sign-in does.
            return principal

        from niuu.ports.identity import UserProvisioningError

        try:
            await identity.get_or_provision_user(principal)
        except UserProvisioningError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="User provisioning unavailable",
                headers={"Retry-After": "5"},
            ) from exc

        return principal

    def _strict_identity_enabled(request: Request) -> bool:
        identity = getattr(request.app.state, "identity", None)
        if identity is None:
            return False
        from volundr.adapters.outbound.identity import AllowAllIdentityAdapter

        return not isinstance(identity, AllowAllIdentityAdapter)

    @contextlib.contextmanager
    def _chronicle_errors():
        """Map chronicle scoping and authorization failures onto HTTP statuses.

        History outside the caller's scope is reported as not found, so its
        existence is not disclosed; history the caller can see but may not
        change is forbidden.
        """
        try:
            yield
        except PermissionError as exc:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
        except (ChronicleAccessDeniedError, SessionAccessDeniedError) as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
        except (ChronicleNotFoundError, SessionNotFoundError) as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
            ) from exc

    async def _check_room_access(
        session: Session, principal: Principal | None, action: str
    ) -> None:
        """Authorize a room-scoped action (``read_room``/``resolve_gate``).

        Delegates to ``SessionParticipantService`` so an ACTIVE, unexpired
        participant grant (not just the owner/admin) is honoured.
        ``session_participant_service`` is a required dependency of this
        router (see ``create_router``'s signature) — there is no degraded
        owner/admin-only path when it is missing, because that would
        silently narrow every room grant back to ownership alone the moment
        the wiring drifted, which is exactly the failure mode this service
        exists to prevent.
        """
        await session_participant_service.check_room_access(session, principal, action)

    async def _authorize_transcript_read(request: Request, session_id: UUID) -> None:
        """``_ensure_transcript_access`` by id, before any cached answer is served."""
        principal = await _optional_principal(request)
        try:
            await forge.ensure_transcript_reader(session_id, principal)
        except SessionNotFoundError:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, f"Session not found: {session_id}"
            ) from None
        except PermissionError as exc:
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED, "Authentication is required to read this session"
            ) from exc
        except SessionAccessDeniedError as exc:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, f"Access denied to session {session_id}"
            ) from exc

    async def _ensure_transcript_access(session: Session, principal: Principal | None) -> None:
        """Authorize reading a session's conversation: "read", or "read_room".

        See ``ForgeService.ensure_transcript_access``: the transcript, tool results,
        attachments and presented files are open to the people in the session's room
        as well as to whoever reads the whole session.
        """
        try:
            await forge.ensure_transcript_access(session, principal)
        except PermissionError as exc:
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED, "Authentication is required to read this session"
            ) from exc
        except SessionAccessDeniedError as exc:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, f"Access denied to session {session.id}"
            ) from exc

    if project_service is not None:

        async def project_principal(request: Request):
            return await _optional_principal(request)

        router.include_router(
            create_projects_router(project_service, project_principal, guild_membership)
        )
        router.include_router(
            create_session_projects_router(project_service, project_principal, guild_membership)
        )
        if project_team_service is not None:
            router.include_router(
                create_project_team_router(project_service, project_team_service, project_principal)
            )
        if project_integration_service is not None:
            router.include_router(
                create_project_integrations_router(project_integration_service, project_principal)
            )
        if project_memory_service is not None:
            router.include_router(
                create_project_memory_router(project_memory_service, project_principal)
            )

    @router.get("/session-runtimes", tags=["Sessions"], response_model=SessionRuntimesResponse)
    async def get_session_runtimes() -> SessionRuntimesResponse:
        """What this host runs every session as, with current warm readiness."""
        offers = await session_service.session_runtimes()
        return SessionRuntimesResponse(
            runtimes=[SessionRuntimeResponse.from_offer(offer) for offer in offers]
        )

    @router.get("/feature-flags", tags=["Features"])
    async def get_feature_flags(request: Request) -> dict:
        """Return feature flags derived from server configuration.

        Lets the frontend adapt its UI based on what the backend supports
        (e.g. local mounts are only meaningful in k3s / CLI mode).
        """
        settings = request.app.state.settings
        admin = request.app.state.admin_settings
        storage = request.app.state.storage
        # True exactly when the notification feed routes are served on this host.
        notifications = getattr(request.app.state, "notification_service", None) is not None
        session_tokens = getattr(request.app.state, "forge_session_tokens", None)
        return {
            "local_mounts_enabled": settings.local_mounts.enabled,
            "file_manager_enabled": admin.get("storage", {}).get("file_manager_enabled", True),
            "home_volumes_supported": storage.supports_home_volumes,
            "mini_mode": settings.local_mounts.mini_mode,
            "local_mounts_allowed_prefixes": settings.local_mounts.allowed_prefixes,
            "capabilities": {
                "local_session_scope": True,
                "notifications": notifications,
                "forge_session_tokens": session_tokens is not None,
                "forge_session_token_key": session_tokens.key_source if session_tokens else None,
                "forge_mcp_http": getattr(request.app.state, "forge_mcp_http", False),
                # LEX-1677: GET /sessions/{id}/conversation?detail=voice&limit=N
                "voice_conversation": True,
                # LEX-1677: GET /sessions?fields=summary (and limit)
                "summary_sessions": True,
                # POST /devices takes every token kind, each naming its install_id: this
                # node runs the push gateway. Other nodes take alert tokens only.
                "push_installs": len(getattr(device_repository, "token_kinds", ())) > 1,
                # POST /devices takes voip (PushKit) tokens, which this node rings with
                # a resident's call.request (POST /push/call).
                "push_voip": PushTokenKind.VOIP in getattr(device_repository, "token_kinds", ()),
                # LEX-2110: POST /sessions/{id}/files/resolve (alias: present_by_path)
                "resolve_path": True,
                "present_by_path": True,
                # LEX-3033: POST /sessions/{id}/open-url/{request_id}/result
                "open_url": True,
            },
            "notifications_enabled": notifications,
            "projects_enabled": project_service is not None,
            "project_assignment_enabled": project_service is not None,
            # 2: name-only projects, optional repository, brief, and assignment
            # with role/parent/detach. Every version-1 request is still accepted.
            "project_contract_version": 2 if project_service is not None else 0,
            "project_lightweight": project_service is not None,
            "project_instance_id": project_service.instance_id if project_service else None,
            # GET /sessions/{id}/attachments: every document/image of a session in one call.
            "attachments_index": True,
            # PUT /sessions/{id}/description + short_description/description on records.
            "session_descriptions": True,
            # PUT/DELETE/GET /sessions/{id}/icon + icon_etag on session records.
            "session_icons": True,
        }

    @router.get("/repos/branches", response_model=list[str], tags=["Repositories"])
    async def list_branches(request: Request, repo_url: str = Query(...)) -> list[str]:
        """Legacy Volundr compatibility route for repository branch listings."""
        if repo_service is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Repo service not available",
            )

        user_id = request.headers.get("x-auth-user-id")

        try:
            return await repo_service.list_branches(repo_url, user_id=user_id)
        except GitAuthError as e:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=str(e),
            )
        except GitRepoNotFoundError as e:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(e),
            )
        except httpx.HTTPError as e:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Could not fetch branches from the Git provider; try again shortly.",
            ) from e
        except ValueError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(e),
            )

    def _workspace_forge(request: Request) -> ForgeService:
        """Bind the shared Forge facade to the request-scoped workspace service."""
        return forge.with_workspace_service(request.app.state.workspace_service)

    def _coordination_filtered(
        sessions: list[Session],
        *,
        project_id: UUID | None,
        role: str | None,
        parent_session_id: UUID | None,
        parent_instance_id: str | None,
    ) -> list[Session]:
        if project_id is not None:
            sessions = [
                s for s in sessions if s.coordination and s.coordination.project_id == project_id
            ]
        if role is not None:
            sessions = [s for s in sessions if s.coordination and s.coordination.role == role]
        if parent_session_id is not None or parent_instance_id is not None:
            sessions = [
                s
                for s in sessions
                if s.coordination
                and s.coordination.parent
                and (
                    parent_session_id is None
                    or s.coordination.parent.session_id == parent_session_id
                )
                and (
                    parent_instance_id is None
                    or s.coordination.parent.instance_id == parent_instance_id
                )
            ]
        return sessions

    def _room_summary(
        session: Session, room: SessionRoomInfo, owner_names: dict[str, str] | None = None
    ) -> SessionRoomSummary:
        # An invitation not yet accepted names the session, its owner and the offered role;
        # the room's content (project, endpoint, activity) is for those who joined.
        joined = room.participant_status != ParticipantStatus.INVITED.value
        coordination = session.coordination
        return SessionRoomSummary(
            id=session.id,
            name=session.name,
            status=session.status,
            owner_id=session.owner_id,
            owner_name=(owner_names or {}).get(session.owner_id or ""),
            room=room,
            coordination=(
                SessionRoomCoordination(project_id=coordination.project_id, role=coordination.role)
                if coordination is not None and joined
                else None
            ),
            model=session.effective_model,
            chat_endpoint=(
                _public_session_endpoint(
                    session.chat_endpoint,
                    str(session.id),
                    public_host=server_public_host,
                )
                if joined
                else None
            ),
            last_active=(session.last_active or session.created_at).isoformat(),
            activity_state=(
                session.activity_state.value if session.activity_state and joined else None
            ),
            needs_attention=session.needs_attention and joined,
        )

    def _grant_room(grant: SessionParticipant) -> SessionRoomInfo:
        return SessionRoomInfo(
            role=grant.role.value,
            participant_status=grant.status.value,
            expires_at=grant.expires_at.isoformat() if grant.expires_at else None,
        )

    @router.get(
        "/sessions",
        response_model=None,
        tags=["Sessions"],
        dependencies=[Depends(require_scope(FORGE_SESSION_READ_SCOPE))],
    )
    async def list_sessions(
        request: Request,
        response: Response,
        scope: Literal["local", "guild"] = Query(
            default="local", description="Standalone Forge always serves its own local sessions"
        ),
        status_filter: SessionStatus | None = Query(
            default=None, alias="status", description="Filter by session status"
        ),
        include_archived: bool = Query(
            default=False, description="Include archived sessions in results"
        ),
        project_id: UUID | None = Query(default=None),
        role: str | None = Query(default=None),
        parent_session_id: UUID | None = Query(default=None),
        parent_instance_id: str | None = Query(default=None),
        limit: int | None = Query(
            default=None,
            ge=1,
            description="Only the N sessions with the newest activity (LEX-1677). "
            "Omitted: every session, in the existing order.",
        ),
        fields: Literal["full", "summary"] = Query(
            default="full",
            description="'summary' returns {id, name, status, activity_state, "
            "short_description, icon_etag, project, last_activity_at, unread, node} per session, "
            "newest activity first.",
        ),
        changed_since: int | None = Query(
            default=None,
            ge=0,
            description="A cursor from a previous changed_since read (0 for the first). "
            "Returns {cursor, ids, sessions}: ids names every session this listing "
            "holds now, sessions only those written since the cursor (room summaries "
            "always), and cursor is the one to send next.",
        ),
    ) -> list[SessionResponse | SessionRoomSummary] | list[dict] | dict:
        """List all sessions. Archived sessions are excluded by default.

        A session the caller owns (or is tenant-admin/viewer for) renders as
        the full ``SessionResponse``. A session the caller only actively
        participates in (an invited, accepted session_participants grant)
        renders as the smaller ``SessionRoomSummary`` instead — it is
        authorized through Cedar's ``read_room``, never ``read``, so it must
        never carry what ``read`` alone unlocks (repo/branch/local_path,
        pod_name, error, activity_metadata, external ids).
        """
        response.headers["X-Forge-Session-Scope"] = "local"
        started = time.perf_counter()
        if changed_since is not None and (limit is not None or fields != "full"):
            raise HTTPException(400, "changed_since lists the whole inventory: drop limit/fields")
        principal = await _optional_principal(request)
        if principal is None and _strict_identity_enabled(request):
            if changed_since is not None:
                return {"cursor": str(changed_since), "ids": [], "sessions": []}
            return []
        # Read before the list, so a write the list sees but this misses is sent again
        # next time (its transaction id is at or above the returned cursor).
        changes = (
            await forge.session_changes_since(changed_since, principal)
            if changed_since is not None
            else None
        )
        sessions = await forge.list_sessions(
            status=status_filter,
            include_archived=include_archived,
            principal=principal,
        )
        sessions = _coordination_filtered(
            sessions,
            project_id=project_id,
            role=role,
            parent_session_id=parent_session_id,
            parent_instance_id=parent_instance_id,
        )
        listed = [s.id for s in sessions]
        owned_ids = frozenset(listed)
        if changes is not None:
            sessions = [s for s in sessions if s.id in changes.ids]
        sessions = await forge.with_read_states(sessions, principal)
        result: list[SessionResponse | SessionRoomSummary] = [*await _session_responses(sessions)]

        room_pairs = await forge.list_participant_only_sessions(
            status=status_filter,
            include_archived=include_archived,
            principal=principal,
            exclude_ids=owned_ids,
        )
        room_sessions = _coordination_filtered(
            [s for s, _grant in room_pairs],
            project_id=project_id,
            role=role,
            parent_session_id=parent_session_id,
            parent_instance_id=parent_instance_id,
        )
        room_session_ids = {s.id for s in room_sessions}
        owner_names = await session_participant_service.display_names(
            {s.owner_id for s, _ in room_pairs if s.id in room_session_ids and s.owner_id}
        )
        result.extend(
            _room_summary(s, _grant_room(g), owner_names)
            for s, g in room_pairs
            if s.id in room_session_ids
        )
        if limit is not None or fields == "summary":
            result.sort(key=_session_activity_key, reverse=True)
        if limit is not None:
            result = result[:limit]
        worked = await forge.worked_seconds_24h(
            [item.id for item in result if isinstance(item, SessionResponse)]
        )
        if worked is not None:
            result = [
                item.model_copy(update={"worked_seconds_24h": worked.get(item.id, 0)})
                if isinstance(item, SessionResponse)
                else item
                for item in result
            ]
        response.headers[FORGE_READ_MS_HEADER] = _read_ms(started)
        if changes is not None:
            # Room summaries ride along every time: they are few, and a grant change
            # is not a session write, so the cursor cannot see it.
            return {
                "cursor": str(changes.cursor),
                "ids": [str(i) for i in listed]
                + [str(s.id) for s, _grant in room_pairs if s.id in room_session_ids],
                "sessions": result,
            }
        if fields == "summary":
            node = project_service.instance_id if project_service is not None else None
            return [_session_summary(item, node) for item in result]
        return result

    @router.get(
        "/sessions/stream",
        responses={503: {"model": ErrorResponse}},
        tags=["Sessions"],
    )
    async def stream_sessions(
        request: Request,
        scope: Literal["local"] = Query(
            default="local",
            description=(
                "A standalone Forge streams only its own sessions. Guild aggregation "
                "is served by the Niuu host's /api/v1/forge/sessions/stream."
            ),
        ),
    ) -> StreamingResponse:
        """Stream real-time session updates via Server-Sent Events (SSE).

        This endpoint provides a real-time stream of session events including:
        - session_created: When a new session is created
        - session_updated: When a session is updated (status, activity, etc.)
        - session_deleted: When a session is deleted
        - stats_updated: Periodic stats updates (every 30s)
        - heartbeat: Keep-alive signal (every 30s)
        - session_notification: A new notification (sent only to its owner or an admin)

        Session events are scoped like ``GET /sessions``: a caller receives
        events for its own sessions, or for its tenant's sessions as a tenant
        admin. ``stats_updated`` carries the figures ``GET /stats`` returns to
        the same caller.

        Events are formatted as SSE:
        ```
        event: session_updated
        data: {"id": "...", "status": "running", ...}

        ```
        """
        if event_stream is None:
            logger.warning("SSE stream requested but broadcaster is None")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Event streaming not available",
            )

        principal = await _optional_principal(request)
        try:
            event_stream.authorize(principal)
        except PermissionError as exc:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc

        client_host = request.client.host if request.client else "unknown"
        logger.info("SSE stream: client connected from %s", client_host)
        # Notifications are owner-scoped: only the owner (or an admin of its tenant)
        # receives one. With no identity adapter at all (bare dev app) nothing is
        # scoped; with one, an unidentified client gets no notification events.
        open_stream = getattr(request.app.state, "identity", None) is None
        viewer = None if open_stream else principal

        def _visible(event: RealtimeEvent) -> bool:
            if event.type is not EventType.SESSION_NOTIFICATION or open_stream:
                return True
            if viewer is None:
                return False
            return notification_visible_to(
                user_id=viewer.user_id,
                roles=viewer.roles,
                tenant_id=viewer.tenant_id,
                owner_id=event.data.get("owner_id"),
                notification_tenant_id=event.data.get("tenant_id"),
                recipient_copy=event.data.get("copy_of") is not None,
            )

        async def event_generator():
            event_count = 0
            try:
                async for event in event_stream.subscribe(principal):
                    # Check if client disconnected
                    if await request.is_disconnected():
                        logger.info(
                            "SSE stream: client %s disconnected after %d events",
                            client_host,
                            event_count,
                        )
                        break
                    if not _visible(event):
                        continue

                    # Format as SSE
                    event_data = json.dumps(event.data)
                    event_count += 1
                    logger.info(
                        "SSE stream: sending event #%d type=%s to client %s",
                        event_count,
                        event.type.value,
                        client_host,
                    )
                    yield f"event: {event.type.value}\ndata: {event_data}\n\n"
            except asyncio.CancelledError:
                logger.info(
                    "SSE stream: connection cancelled for client %s after %d events",
                    client_host,
                    event_count,
                )

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                "X-Forge-Session-Scope": "local",
            },
        )

    @router.post(
        "/sessions/archive-stopped",
        response_model=list[str],
        tags=["Sessions"],
    )
    async def archive_stopped_sessions() -> list[str]:
        """Bulk archive all stopped sessions."""
        archived_ids = await forge.archive_stopped_sessions()
        return [str(uid) for uid in archived_ids]

    @router.get(
        "/external-sessions",
        response_model=list[ExternalSessionResponse],
        responses={
            404: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        tags=["Sessions"],
    )
    async def list_external_sessions(
        provider: str | None = Query(
            default=None,
            description="Restrict discovery to a single provider key",
        ),
    ) -> list[ExternalSessionResponse]:
        """List CLI sessions discoverable on the host (Claude Code, Codex).

        Sessions already imported into Volundr carry their Volundr session
        id in ``imported_session_id``. Live sessions are flagged via a
        recent-activity heuristic on the harness's session store.
        """
        if external_session_service is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="External session discovery not available",
            )
        try:
            records = await external_session_service.list_external_sessions(provider=provider)
        except ExternalSessionProviderNotFoundError as e:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(e),
            )
        return [ExternalSessionResponse.from_record(record) for record in records]

    @router.post(
        "/sessions/import",
        response_model=SessionResponse,
        status_code=status.HTTP_201_CREATED,
        responses={
            404: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        tags=["Sessions"],
    )
    async def import_external_session(
        request: Request,
        data: SessionImportRequest,
    ) -> SessionResponse:
        """Import an external CLI session as a stopped Volundr session.

        The imported session keeps pointing at its original working
        directory and resumes the native CLI session when started.
        """
        if external_session_service is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="External session discovery not available",
            )
        principal = await _optional_principal(request)
        try:
            session = await external_session_service.import_session(
                provider=data.provider,
                external_id=data.external_id,
                name=data.name,
                principal=principal,
            )
        except (ExternalSessionProviderNotFoundError, ExternalSessionNotFoundError) as e:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(e),
            )
        except ExternalSessionAlreadyImportedError as e:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(e),
            )
        except ExternalSessionPathNotAllowedError as e:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=str(e),
            )
        except ExternalSessionWorkspaceError as e:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(e),
            )
        except HistoryImportValidationError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
        except HistoryImportError as e:
            raise HTTPException(status_code=503, detail=str(e)) from e
        return await _session_response(session)

    @router.post("/sessions/{session_id}/history/import", tags=["Sessions"])
    async def import_session_history(request: Request, session_id: UUID) -> dict:
        """Backfill a recovered native session before starting it.

        Uses the session's stored provider and native ID. Existing conversation
        data or an active writer causes a conflict; identical retries are safe.
        """
        if external_session_service is None:
            raise HTTPException(status_code=503, detail="External session discovery not available")
        principal = await _optional_principal(request)
        try:
            return await external_session_service.backfill_session(session_id, principal)
        except (SessionAccessDeniedError, ExternalSessionPathNotAllowedError) as e:
            raise HTTPException(status_code=403, detail=str(e)) from e
        except (
            HistoryImportSessionNotFoundError,
            ExternalSessionProviderNotFoundError,
            ExternalSessionNotFoundError,
        ) as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        except HistoryImportConflictError as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        except (HistoryImportValidationError, ExternalSessionWorkspaceError) as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
        except HistoryImportError as e:
            raise HTTPException(status_code=503, detail=str(e)) from e

    @router.post(
        "/sessions",
        response_model=SessionResponse,
        status_code=status.HTTP_201_CREATED,
        responses={
            422: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        tags=["Sessions"],
    )
    async def create_session(
        request: Request,
        data: SessionCreate,
        _build_scope: None = Depends(
            require_scope("forge:session:create", FORGE_SESSION_LIFECYCLE_SCOPE)
        ),
    ) -> SessionResponse:
        """Create and start a new session.

        Creates the session record then immediately starts its pods.
        If launch_spec is set, the launch spec provides defaults for
        repo/branch/model and is passed to the pod manager to build task_args.

        A Valkyrie build token must carry the ``forge:session:create`` scope;
        ordinary human PATs and workload tokens are unaffected.
        """
        principal = await _optional_principal(request)
        require_own_target(guild_membership, data)
        vouched = vouched_session(request)
        snapshot = vouched.launch.project if vouched and vouched.launch else None
        if (
            snapshot is not None
            and project_service is not None
            and data.coordination is not None
            and str(data.coordination.project_id) == snapshot.id
        ):
            await project_result(project_service.hold_copy(snapshot, principal))
        if project_team_service is not None and data.coordination is not None:
            # On a copy of the project, the launch sees the team as its home has it. Only a
            # person's own login can ask the Guild for that.
            copy = await project_team_service.copy_of(data.coordination.project_id)
            if copy is not None and not (principal and principal.token_use):
                await project_team_service.refresh_for_read(copy, bearer_of(request))
        # Always, prompt or not: the first prompt can be derived later, and
        # the body's value must never reach the session unchecked.
        data = data.model_copy(
            update={
                "initial_prompt_sender": await _named_sender(
                    request, principal, data.initial_prompt_sender
                )
            }
        )
        try:
            started = await project_result(
                forge.create_and_start_session(data, principal=principal)
            )
        except ForgeMcpGrantEscalationError as e:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
        except HostedUnitNotFoundError as e:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
        except (
            RepoValidationError,
            PersonaNotPlayableError,
            LaunchSpecNotFoundError,
            InvalidLaunchSpecError,
        ) as e:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(e),
            )
        except SessionCapacityError as e:
            raise _refused_session_launch(e)
        except WorkloadTypeRemovedError as e:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(e),
            )
        except SessionStateError as e:
            raise _refused_session_launch(e)
        except MemoryMountClashError as e:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
        except MemoryDirectoryUnavailableError as e:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e))
        except ProjectMemoryError as e:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e))
        except (ExecutionCatalogError, ExecutionSelectionError) as e:
            raise _execution_catalog_http_error(e) from e
        return await _session_response(started)

    @router.post(
        "/sessions/playability",
        response_model=PlayabilityResponse,
        responses={422: {"model": ErrorResponse}},
        tags=["Sessions"],
    )
    async def check_playability(request: Request, data: PlayabilityRequest) -> PlayabilityResponse:
        """Whether each persona can be played on the harness its model's session would run.

        Runs the projection Skuld runs at startup, against the session definition the model
        picks and that definition's broker settings. Nothing is created: a workflow launch
        asks this for every member before its run starts.
        """
        await _optional_principal(request)
        try:
            verdicts = [
                (member, forge.check_playable(member.model, member.persona_definition))
                for member in data.members
            ]
        except PersonaNotPlayableError as e:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e)
            ) from e
        return PlayabilityResponse(
            members=[
                PlayabilityVerdict(
                    member=member.member,
                    model=verdict.model,
                    definition=verdict.definition,
                    transport=verdict.transport,
                    playable=verdict.playable,
                    reasons=list(verdict.reasons),
                )
                for member, verdict in verdicts
            ]
        )

    @router.get(
        "/sessions/{session_id}",
        dependencies=[Depends(require_scope(FORGE_SESSION_READ_SCOPE))],
        response_model=SessionResponse,
        responses={404: {"model": ErrorResponse}},
        tags=["Sessions"],
    )
    async def get_session(
        request: Request, session_id: UUID = Path(description="Unique session identifier")
    ) -> SessionResponse:
        """Get a session by ID."""
        session = await forge.get_session(session_id)
        if session is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )

        principal = await _optional_principal(request)
        try:
            await forge.ensure_access(session, principal, "read")
        except SessionAccessDeniedError:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied to session {session_id}",
            )

        session = (await forge.with_read_states([session], principal))[0]
        return await _session_response(session)

    @router.get(
        "/sessions/{session_id}/status",
        dependencies=[Depends(require_scope(FORGE_SESSION_READ_SCOPE))],
        response_model=SessionStatusResponse,
        responses={403: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
        tags=["Sessions"],
    )
    async def get_session_status(request: Request, session_id: UUID) -> SessionStatusResponse:
        """Read persisted usage with the same owner/tenant policy as the session."""
        session = await forge.get_session(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Session not found")
        principal = await _optional_principal(request)
        try:
            await forge.ensure_access(session, principal, "read")
        except SessionAccessDeniedError:
            raise HTTPException(status_code=403, detail="Access denied") from None
        return SessionStatusResponse.from_session(session, host=session_status_host)

    @router.get(
        "/sessions/{session_id}/room",
        response_model=SessionRoomSummary,
        responses={403: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
        tags=["Sessions"],
    )
    async def get_session_room(
        request: Request, session_id: UUID = Path(description="Unique session identifier")
    ) -> SessionRoomSummary:
        """Room-scoped session view for a participant who does not own the session.

        ``GET /sessions/{id}`` requires "read" (owner/admin/tenant-viewer
        only) and 403s a participant. This is the room-scoped equivalent,
        authorized by "read_room" instead — the same action that lets a
        participant open the room's websocket, gates, and transcript. The
        owner/admin may call it too; Cedar grants them read_room as well.
        """
        session = await forge.get_session(session_id)
        if session is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )
        principal = await _optional_principal(request)
        try:
            await _check_room_access(session, principal, "read_room")
        except PermissionError:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication is required to open this room",
            )
        except SessionAccessDeniedError:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied to session {session_id}",
            )

        grant = None
        if principal is not None:
            grant = await session_participant_service.get_own_grant(session_id, principal.user_id)
        if grant is not None and grant.is_active:
            return _room_summary(
                session,
                _grant_room(grant),
                await session_participant_service.display_names(
                    {session.owner_id} if session.owner_id else set()
                ),
            )
        # No active grant: read_room passed some other way (owner/admin),
        # which Cedar only ever grants that role without a room_* attribute
        # match.
        return _room_summary(session, SessionRoomInfo(role="owner", participant_status="active"))

    @router.get("/sessions/{session_id}/runtime-version", tags=["Sessions"])
    async def get_runtime_version(request: Request, session_id: UUID) -> dict:
        """Inspect the loaded gateway, without restarting it or trusting stored activity.

        ``contract`` says whether the loaded broker meets this release's broker contract
        (``niuu.domain.broker_contract``): ``met``, ``below`` (restart it onto this
        release), ``not_running`` (its next start is current) or ``unknown`` (no probe).
        """
        session = await forge.get_session(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Session not found")
        principal = await _optional_principal(request)
        try:
            await forge.ensure_access(session, principal, "read")
        except SessionAccessDeniedError:
            raise HTTPException(status_code=403, detail="Access denied") from None
        result = {
            "available": runtime_build,
            "current": None,
            "state": "unavailable",
            "contract": {"required": BROKER_CONTRACT, "state": "unknown"},
        }
        if not session.chat_endpoint:
            result["state"] = "not_running"
            result["contract"]["state"] = "not_running"
            return result
        live_session, base_url = await forge.get_session_proxy_target(session_id)
        try:
            url, headers = await _broker_request(live_session, base_url, "health")
            if auth := request.headers.get("authorization"):
                headers["Authorization"] = auth
            async with httpx.AsyncClient(timeout=runtime_health_timeout) as client:
                response = await client.get(url, headers=headers)
                response.raise_for_status()
                health = response.json()
            if not isinstance(health, dict) or health.get("session_id") != str(session_id):
                raise HTTPException(
                    status_code=502, detail="Gateway identity does not match session"
                )
            result["current"] = {
                key: health.get(key)
                for key in ("revision", "build", "source_sha256", "dirty", "broker_contract")
            }
            result["contract"] = {
                "required": BROKER_CONTRACT,
                "state": contract_state(health.get("broker_contract")),
            }
            current_hash = health.get("source_sha256")
            available_hash = (runtime_build or {}).get("source_sha256")
            if current_hash and available_hash:
                result["state"] = "current" if current_hash == available_hash else "different"
            else:
                result["state"] = "unknown"
        except (httpx.HTTPError, ValueError):
            # A failed probe is explicitly unknown, never evidence that a gateway stopped.
            result["state"] = "unavailable"
        return result

    @router.get(
        "/sessions/{session_id}/read-state", response_model=SessionReadState, tags=["Sessions"]
    )
    async def get_session_read_state(request: Request, session_id: UUID) -> SessionReadState:
        principal = await _optional_principal(request, strict=True)
        if principal is None:
            raise HTTPException(status_code=401, detail="Reader identity is required")
        try:
            return await forge.get_read_state(session_id, principal)
        except SessionNotFoundError:
            raise HTTPException(status_code=404, detail="Session not found") from None
        except SessionAccessDeniedError:
            raise HTTPException(status_code=403, detail="Access denied") from None

    @router.patch(
        "/sessions/{session_id}/read-state", response_model=SessionReadState, tags=["Sessions"]
    )
    async def change_session_read_state(
        request: Request,
        session_id: UUID,
        change: SessionReadStateChange,
    ) -> SessionReadState:
        principal = await _optional_principal(request, strict=True)
        if principal is None:
            raise HTTPException(status_code=401, detail="Reader identity is required")
        try:
            return await forge.change_read_state(session_id, change, principal)
        except SessionNotFoundError:
            raise HTTPException(status_code=404, detail="Session not found") from None
        except SessionAccessDeniedError:
            raise HTTPException(status_code=403, detail="Access denied") from None
        except SessionReadStateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

    @router.post(
        "/sessions/{session_id}/permissions/auto-approval/evaluate",
        response_model=PermissionAutoApprovalResponse,
        responses={404: {"model": ErrorResponse}},
        tags=["Sessions"],
    )
    async def evaluate_session_permission_auto_approval(
        request: Request,
        data: PermissionAutoApprovalCheck,
        session_id: UUID = Path(description="Unique session identifier"),
    ) -> PermissionAutoApprovalResponse:
        """Evaluate whether a permission request may be auto-approved by policy."""
        session = await forge.get_session(session_id)
        if session is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )

        principal = await _optional_principal(request)
        try:
            await forge.ensure_access(session, principal, "read")
        except SessionAccessDeniedError:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied to session {session_id}",
            )

        app_settings = getattr(request.app.state, "settings", None)
        policy = getattr(app_settings, "permission_auto_approval", None)
        if not isinstance(policy, PermissionAutoApprovalConfig):
            policy = PermissionAutoApprovalConfig()

        decision = evaluate_permission_auto_approval(
            command=data.command,
            input=data.input,
            policy=policy,
        )
        return PermissionAutoApprovalResponse(
            can_auto_approve=decision.can_auto_approve,
            reason=decision.reason,
            command=decision.command,
            delay_seconds=decision.delay_seconds,
            matched_pattern=decision.matched_pattern,
        )

    @router.put(
        "/sessions/{session_id}",
        response_model=SessionResponse,
        responses={404: {"model": ErrorResponse}},
        tags=["Sessions"],
    )
    async def update_session(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
        data: SessionUpdate = ...,
    ) -> SessionResponse:
        """Update a session."""
        principal = await _optional_principal(request)
        try:
            session = await forge.update_session(
                session_id=session_id,
                name=data.name,
                model=data.model,
                reasoning_effort=data.reasoning_effort,
                launch_env=data.launch_env,
                branch=data.branch,
                tracker_issue_id=data.tracker_issue_id,
                principal=principal,
            )
            return await _session_response(session)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        except SessionAccessDeniedError:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied to session {session_id}",
            )
        except SessionNotFoundError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )

    @router.put(
        "/sessions/{session_id}/description",
        dependencies=[Depends(require_scope(FORGE_NOTIFY_SCOPE))],
        response_model=SessionResponse,
        responses={403: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
        tags=["Sessions"],
    )
    async def update_session_description(
        request: Request,
        data: SessionDescriptionUpdate,
        session_id: UUID = Path(description="Unique session identifier"),
    ) -> SessionResponse:
        """Set or clear a session's short and long descriptions.

        Open to operators and to the session's own token (its agent keeps the
        description current). Changes reach clients as ``session_updated`` on the
        fleet event stream.
        """
        _require_bound_workload_session(request, session_id)
        principal = await _optional_principal(request)
        try:
            session = await forge.update_description(session_id, data, principal=principal)
        except SessionAccessDeniedError:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied to session {session_id}",
            )
        except SessionNotFoundError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )
        return await _session_response(session)

    async def _read_icon_body(request: Request) -> bytes:
        """The request body, refused with 413 as soon as it passes the icon limit."""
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
        return b"".join(chunks)

    async def _authorized_for_icon(request: Request, session_id: UUID):
        """Check the write before the body is read and decoded (same rule as descriptions)."""
        principal = await _optional_principal(request)
        session = await forge.get_session(session_id)
        if session is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )
        try:
            await forge.ensure_access(session, principal, "update")
        except SessionAccessDeniedError:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied to session {session_id}",
            )
        return principal

    async def _store_icon(session_id: UUID, icon, principal) -> Session:
        try:
            return await forge.set_icon(session_id, icon, principal=principal)
        except SessionAccessDeniedError:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied to session {session_id}",
            )
        except SessionNotFoundError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )

    @router.put(
        "/sessions/{session_id}/icon",
        dependencies=[Depends(require_scope(FORGE_NOTIFY_SCOPE))],
        response_model=SessionIconResponse,
        responses={
            403: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            413: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
        },
        tags=["Sessions"],
    )
    async def set_session_icon(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
    ) -> SessionIconResponse:
        """Set or replace the session's icon (body: a square PNG, JPEG or HEIC image).

        64 to 2048 px on a side and at most 2 MiB; Forge re-encodes it to a 512x512 PNG
        with no metadata. Open to operators and to the session's own token. A change
        reaches clients as ``session_updated`` (``icon_etag``) on the fleet stream.
        """
        _require_bound_workload_session(request, session_id)
        principal = await _authorized_for_icon(request, session_id)
        data = await _read_icon_body(request)
        try:
            icon = await asyncio.to_thread(session_icon_processor.process, data)
        except SessionIconError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from None
        session = await _store_icon(session_id, icon, principal)
        logger.info(
            "session icon set: session=%s etag=%s", _sanitize_log(session_id), session.icon_etag
        )
        return SessionIconResponse(icon_etag=icon.etag, size=ICON_SIZE)

    @router.delete(
        "/sessions/{session_id}/icon",
        dependencies=[Depends(require_scope(FORGE_NOTIFY_SCOPE))],
        status_code=status.HTTP_204_NO_CONTENT,
        responses={403: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
        tags=["Sessions"],
    )
    async def clear_session_icon(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
    ) -> Response:
        """Remove the session's icon. Clearing a session that has none is a no-op."""
        _require_bound_workload_session(request, session_id)
        principal = await _authorized_for_icon(request, session_id)
        await _store_icon(session_id, None, principal)
        logger.info("session icon cleared: session=%s", _sanitize_log(session_id))
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.get(
        "/sessions/{session_id}/icon",
        dependencies=[Depends(require_scope(FORGE_SESSION_READ_SCOPE))],
        response_class=Response,
        responses={
            200: {"content": {ICON_MEDIA_TYPE: {}}},
            304: {"description": "The If-None-Match ETag is current"},
            404: {"model": ErrorResponse},
        },
        tags=["Sessions"],
    )
    async def get_session_icon(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
        size: int = Query(
            default=ICON_SIZE,
            description="Side in pixels: " + ", ".join(str(side) for side in ICON_SIZES),
        ),
    ) -> Response:
        """The session's icon as a square PNG; 404 when it has none."""
        if size not in ICON_SIZES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="size must be one of " + ", ".join(str(side) for side in ICON_SIZES),
            )
        principal = await _optional_principal(request)
        try:
            stored = await forge.get_icon(session_id, size, principal=principal)
        except SessionAccessDeniedError:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied to session {session_id}",
            )
        except SessionNotFoundError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )
        if stored is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session {session_id} has no icon",
            )
        etag, png = stored
        headers = {
            "ETag": icon_etag_header(etag),
            "Cache-Control": ICON_CACHE_CONTROL,
            "X-Content-Type-Options": "nosniff",
        }
        if if_none_match_hits(request.headers.get("if-none-match"), etag):
            return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
        return Response(content=png, media_type=ICON_MEDIA_TYPE, headers=headers)

    def _forge_mcp_grants_response(session_id: UUID, view) -> ForgeMcpGrantsResponse:
        return ForgeMcpGrantsResponse(
            session_id=session_id,
            grants=sorted(view.stored),
            default_grants=sorted(view.default),
            role=view.role,
            role_grants=sorted(view.by_role),
            effective_grants=sorted(view.effective),
        )

    async def _forge_mcp_grants_call(request: Request, session_id: UUID, call):
        if presents_scoped_credential(request.scope):
            # Checked on the presented bearers, in every carrier: an allow-all
            # identity adapter discards their claims, so the principal cannot tell.
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="A scoped credential cannot read or change Forge MCP grants",
            )
        principal = await _optional_principal(request)
        try:
            _, view = await call(principal)
        except ForgeMcpGrantChangeRefusedError as e:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
        except SessionAccessDeniedError:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied to session {session_id}",
            )
        except SessionNotFoundError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )
        return _forge_mcp_grants_response(session_id, view)

    @router.get(
        "/sessions/{session_id}/forge-mcp",
        response_model=ForgeMcpGrantsResponse,
        responses={403: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
        tags=["Sessions"],
    )
    async def get_session_forge_mcp(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
    ) -> ForgeMcpGrantsResponse:
        """A session's Forge MCP grants by source. Operators only."""
        return await _forge_mcp_grants_call(
            request,
            session_id,
            lambda principal: forge.get_forge_mcp_grants(session_id, principal=principal),
        )

    @router.put(
        "/sessions/{session_id}/forge-mcp",
        response_model=ForgeMcpGrantsResponse,
        responses={403: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
        tags=["Sessions"],
    )
    async def set_session_forge_mcp(
        request: Request,
        data: ForgeMcpGrantsUpdate,
        session_id: UUID = Path(description="Unique session identifier"),
    ) -> ForgeMcpGrantsResponse:
        """Replace a session's stored Forge MCP grants; the next start applies them.

        Operators only: any session or other scoped credential gets 403, so a session
        can never widen its own grants or a peer's. Each change is audited
        (``volundr.session.forge_mcp_grants_changed``). The running launch keeps its
        credential; restart the session to apply.
        """
        return await _forge_mcp_grants_call(
            request,
            session_id,
            lambda principal: forge.set_forge_mcp_grants(
                session_id, data.grants, principal=principal
            ),
        )

    @router.post(
        "/sessions/{session_id}/forge-session-credential",
        response_model=ForgeSessionCredentialResponse,
        responses={
            204: {"description": "No credential of its own: the broker runs on the node's."},
            403: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
        },
        tags=["Sessions"],
        include_in_schema=False,
    )
    async def issue_session_forge_credential(
        request: Request,
        data: ForgeSessionCredentialRequest,
        session_id: UUID = Path(description="Unique session identifier"),
    ) -> Response:
        """The session's scoped credential for its current launch (VM session brokers).

        A VM guest's launch wrapper calls this over the node's Forge callback link
        and hands the token to Skuld in its process environment only, so the token
        never passes through the runtime's audited commands or persisted bootstrap.
        Operator credentials only: a session or other scoped credential gets 403,
        in every identity mode (checked on the presented bearer itself, since an
        allow-all identity adapter discards its claims). A request for any launch
        but the session's current one gets 409 and no credential.
        """
        if presents_scoped_credential(request.scope):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="A scoped credential cannot fetch a session credential",
            )
        principal = await _optional_principal(request)
        try:
            issued = await forge.issue_forge_session_credential(
                session_id,
                principal=principal,
                launch_id=data.launch_id,
                broker_accepts_token=data.broker_accepts_token,
            )
        except ForgeSessionCredentialRefusedError as e:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
        except SessionAccessDeniedError:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied to session {session_id}",
            )
        except SessionNotFoundError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )
        except ForgeSessionCredentialUnavailableError as e:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
        headers = {"Cache-Control": "no-store"}
        if issued is None:
            return Response(status_code=status.HTTP_204_NO_CONTENT, headers=headers)
        body = ForgeSessionCredentialResponse(
            token=issued.token,
            grants=sorted(issued.grants),
            launch_id=issued.launch_id,
            expires_at=issued.expires_at,
        )
        return JSONResponse(content=body.model_dump(mode="json"), headers=headers)

    @router.delete(
        "/sessions/{session_id}",
        status_code=status.HTTP_204_NO_CONTENT,
        responses={
            404: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        tags=["Sessions"],
    )
    async def delete_session(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
        body: DeleteSessionBody | None = None,
    ) -> None:
        """Delete a session with optional resource cleanup."""
        principal = await _optional_principal(request)
        cleanup_targets = body.cleanup if body else []
        try:
            deleted = await forge.delete_session(
                session_id,
                principal=principal,
                cleanup_targets=cleanup_targets,
            )
        except SessionAccessDeniedError:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied to session {session_id}",
            )
        except SessionStateError as exc:
            # A unit root that still hosts members: delete the members first.
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except RuntimeError as exc:
            # The session's compute could not be removed; the session is kept.
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=str(exc),
            ) from exc
        if not deleted:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )

    @router.post(
        "/sessions/{session_id}/start",
        dependencies=[Depends(require_scope(FORGE_SESSION_LIFECYCLE_SCOPE))],
        response_model=SessionResponse,
        responses={
            404: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        tags=["Sessions"],
    )
    @router.post(
        "/sessions/{session_id}/resume",
        dependencies=[Depends(require_scope(FORGE_SESSION_LIFECYCLE_SCOPE))],
        response_model=SessionResponse,
        responses={
            404: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        tags=["Sessions"],
    )
    async def start_session(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
        data: SessionStart | None = None,
    ) -> SessionResponse:
        """Restart a session's pods.

        Used to relaunch a stopped or failed session. An optional
        launch_spec in the body overrides the default launch spec.
        ``/resume`` is an alias for ``/start``; imported sessions resume
        their native CLI session via the recorded external session id.
        """
        launch_spec = data.launch_spec if data else None
        principal = await _optional_principal(request)
        try:
            session = await forge.start_session(
                session_id,
                launch_spec=launch_spec,
                principal=principal,
                integration_ids=data.integration_ids if data else None,
            )
            return await _session_response(session)
        except ForgeMcpGrantEscalationError as e:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
        except InvalidLaunchSpecError as e:
            # A launch shape this Forge cannot give (voiceRunner on a backend that
            # drops its restrictions, or as the registry launch_spec), as on create.
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e)
            ) from e
        except SessionAccessDeniedError:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied to session {session_id}",
            )
        except SessionNotFoundError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )
        except SessionCapacityError as e:
            raise _refused_session_launch(e)
        except LaunchSpecNotFoundError as e:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(e),
            )
        except WorkloadTypeRemovedError as e:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(e),
            )
        except SessionStateError as e:
            raise _refused_session_launch(e)
        except MemoryMountClashError as e:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
        except MemoryDirectoryUnavailableError as e:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e))
        except ProjectMemoryError as e:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e))
        except (ExecutionCatalogError, ExecutionSelectionError) as e:
            raise _execution_catalog_http_error(e) from e

    @router.post(
        "/sessions/{session_id}/stop",
        dependencies=[Depends(require_scope(FORGE_SESSION_LIFECYCLE_SCOPE))],
        response_model=SessionResponse,
        responses={
            404: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
        },
        tags=["Sessions"],
    )
    async def stop_session(
        request: Request, session_id: UUID = Path(description="Unique session identifier")
    ) -> SessionResponse:
        """Stop a session's pods."""
        principal = await _optional_principal(request)
        try:
            session = await forge.stop_session(session_id, principal=principal)
            return await _session_response(session)
        except SessionAccessDeniedError:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied to session {session_id}",
            )
        except SessionNotFoundError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )
        except SessionStateError as e:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(e),
            )

    @router.patch(
        "/sessions/{session_id}/resources",
        dependencies=[Depends(require_scope(FORGE_SESSION_LIFECYCLE_SCOPE))],
        response_model=SessionResizeResponse,
        responses={
            403: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
        },
        tags=["Sessions"],
    )
    async def resize_session(
        request: Request,
        data: SessionResizeRequest,
        session_id: UUID = Path(description="Unique session identifier"),
    ) -> SessionResizeResponse:
        """Change a session's CPU and memory, in place while it runs.

        A running session's container is resized through Kubernetes' pod resize: the pod and
        the session keep running, and the answer is the pod's own state (``applied``, or
        ``in_progress`` when the kubelet had not finished). The new size is kept on the
        session, so a later start has it. A session that is not running only keeps it
        (``stored``). A node that cannot fit the size (``deferred``, ``infeasible``), a
        decrease without ``allow_decrease`` and a runtime with no pod to resize are refused
        with the reason, and the pod is left as it was.
        """
        principal = await _optional_principal(request)
        try:
            result = await forge.resize_session(
                session_id,
                ResizeRequest(
                    memory=data.memory,
                    cpu=data.cpu,
                    allow_decrease=data.allow_decrease,
                    allow_restart=data.allow_restart,
                    wait_seconds=data.wait_seconds,
                ),
                principal=principal,
            )
        except SessionAccessDeniedError:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied to session {session_id}",
            )
        except SessionNotFoundError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )
        except SessionStateError as e:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
        except ResizeNotSupportedError as e:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e))
        except ResizeRefusedError as e:
            # The pod's own refusals (the node cannot take it) conflict with its state; a
            # request that cannot be done as sent is unprocessable.
            code = (
                status.HTTP_409_CONFLICT
                if e.state in ("deferred", "infeasible")
                else status.HTTP_422_UNPROCESSABLE_CONTENT
            )
            raise HTTPException(status_code=code, detail=str(e))
        return SessionResizeResponse(**result.as_dict())

    async def _mcp_broker_call(
        session: Session, method: str, segments: tuple[str, ...], body: dict[str, Any] | None
    ) -> Any:
        """Call ``/api/<segments>`` on the session's Skuld; a refusal is McpBrokerError."""
        if not session.chat_endpoint:
            raise McpBrokerError(409, "The session is not running, so it has no MCP servers")
        live_session, base_url = await forge.get_session_proxy_target(session.id)
        url, headers = await _broker_request(live_session, base_url, "api", *segments)
        # Called only after _mcp_session checked the caller's access, as the room route
        # stamps owner after its ownership check: the broker reads the role from this.
        headers[ROOM_ROLE_HEADER] = "owner"
        try:
            # The engine may dial and retry each server (mcp_reconnect_timeout_s per server).
            async with httpx.AsyncClient(timeout=mcp_broker_timeout) as client:
                response = await client.request(method, url, headers=headers, json=body)
        except httpx.TimeoutException as exc:
            raise McpBrokerError(
                504,
                f"The session's Skuld did not answer within {mcp_broker_timeout:g}s "
                "(mcp_broker_timeout); the reconnect may still finish, read GET .../mcp",
            ) from exc
        except httpx.HTTPError as exc:
            raise McpBrokerError(
                502, f"The session's Skuld could not be reached ({type(exc).__name__})"
            ) from exc
        if response.status_code >= 400:
            try:
                detail = response.json().get("detail")
            except ValueError:
                detail = None
            code = response.status_code if response.status_code in (400, 409, 501) else 502
            raise McpBrokerError(code, str(detail or f"Skuld answered {response.status_code}"))
        return response.json()

    mcp_reconnect = (
        mcp_reconnect_factory(broker=cast(BrokerCall, _mcp_broker_call))
        if mcp_reconnect_factory is not None
        else None
    )

    async def _mcp_session(request: Request, session_id: UUID, action: str) -> Session:
        if mcp_reconnect is None:
            raise HTTPException(
                status_code=status.HTTP_501_NOT_IMPLEMENTED,
                detail="This Forge was started without MCP reconnect (no integrations service)",
            )
        session = await forge.get_session(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail=f"Session not found: {session_id}")
        try:
            await forge.ensure_access(session, await _optional_principal(request), action)
        except SessionAccessDeniedError:
            raise HTTPException(
                status_code=403, detail=f"Access denied to session {session_id}"
            ) from None
        return session

    @router.post(
        "/sessions/{session_id}/mcp/reconnect",
        dependencies=[Depends(require_scope(FORGE_SESSION_LIFECYCLE_SCOPE))],
        response_model=McpServersResponse,
        responses={
            403: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
            501: {"model": ErrorResponse},
            502: {"model": ErrorResponse},
        },
        tags=["Sessions"],
    )
    async def reconnect_session_mcp(
        request: Request,
        data: McpReconnectRequest,
        session_id: UUID = Path(description="Unique session identifier"),
    ) -> McpServersResponse:
        """Reconnect a running session's MCP servers in place, keeping its conversation.

        Each integration's sign-in is renewed first; one the provider refuses is reported
        ``failed`` ("credential expired: sign in to <integration> again") and not
        reconnected. The rest are reconnected by the session's engine. The answer has one row
        per server, nothing left out. A session in a turn (Claude Code in a terminal) is
        refused with 409: reconnect after the turn ends.
        """
        session = await _mcp_session(request, session_id, "update")
        assert mcp_reconnect is not None
        try:
            rows = await mcp_reconnect.reconnect(session, data.servers)
        except McpBrokerError as e:
            raise HTTPException(status_code=e.status, detail=str(e)) from None
        return McpServersResponse(servers=[McpServerState(**row) for row in rows])

    @router.get(
        "/sessions/{session_id}/mcp",
        response_model=McpServersResponse,
        responses={403: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
        tags=["Sessions"],
    )
    async def get_session_mcp(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
    ) -> McpServersResponse:
        """The state of a running session's MCP servers as last found, with when and how.

        Never a live reading: each row is what the last reconnect (or token check) found, and
        ``unknown`` for a server not checked since the session started.
        """
        session = await _mcp_session(request, session_id, "read")
        assert mcp_reconnect is not None
        try:
            rows = await mcp_reconnect.status(session)
        except McpBrokerError as e:
            raise HTTPException(status_code=e.status, detail=str(e)) from None
        return McpServersResponse(servers=[McpServerState(**row) for row in rows])

    @router.post(
        "/sessions/{session_id}/activity",
        dependencies=[Depends(require_scope(FORGE_NOTIFY_SCOPE))],
        status_code=status.HTTP_204_NO_CONTENT,
        responses={404: {"model": ErrorResponse}, 422: {"model": ErrorResponse}},
        tags=["Sessions"],
    )
    async def report_activity(
        request: Request,
        data: ActivityReport,
        session_id: UUID = Path(description="Unique session identifier"),
    ) -> None:
        """Report a session activity state change from Skuld.

        Updates the session's activity_state and broadcasts a
        session_activity SSE event for downstream consumers (e.g. Ting).
        """
        _require_bound_workload_session(request, session_id)
        # Authorization: caller must own the session
        principal = await _optional_principal(request)
        session = await forge.get_session(session_id)
        if session is not None and principal is not None:
            try:
                await forge.ensure_access(session, principal, "report_activity")
            except SessionAccessDeniedError:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Not authorized to report activity for session {session_id}",
                )

        try:
            activity_state = SessionActivityState(data.state)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Invalid activity state: {data.state}",
            )

        logger.info(
            "Activity report: session=%s state=%s metadata=%s",
            _sanitize_log(session_id),
            _sanitize_log(data.state),
            _sanitize_log(data.metadata),
        )
        try:
            updated = await forge.update_activity(
                session_id,
                activity_state,
                data.metadata,
                state_since=data.state_since,
                turn_started_at=data.turn_started_at,
            )
            logger.info(
                "Activity updated: session=%s state=%s broadcaster=%s",
                _sanitize_log(session_id),
                updated.activity_state,
                forge.has_broadcaster,
            )
        except SessionNotFoundError:
            logger.warning("Activity report for unknown session: %s", _sanitize_log(session_id))
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )
        except Exception as e:
            # FAULT A defence: previously this swallowed the error and the endpoint
            # still returned 204, so a real persistence failure masqueraded as
            # success and the broker never learned delivery failed. Surface a 500
            # so the broker can retry. (After the facade fix this path should never
            # trigger in practice.)
            logger.exception("Activity update failed for session %s", _sanitize_log(session_id))
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Activity update failed for session {session_id}",
            ) from e

    @router.post(
        "/devices",
        response_model=DeviceResponse,
        status_code=status.HTTP_201_CREATED,
        responses={401: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
        tags=["Devices"],
    )
    async def register_device(request: Request, data: DeviceRegistration) -> DeviceResponse:
        """Register a push token for the authenticated user.

        The iOS app and its widget extension call this so Forge can push to them.
        Idempotent on (token, kind): a token registered again is refreshed, and it
        moves to the caller when another user registered it before. With
        ``push.enabled`` (without the gateway) it also gives the owner the
        "Needs-input pushes" rule; when that fails the registration answers 500 so
        the app registers again. Every token kind but alert names its ``install_id``,
        and only the push gateway's node takes them (``capabilities.push_installs``);
        anything else answers 422.
        """
        if device_repository is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Device registration not available",
            )
        principal = await _optional_principal(request)
        if principal is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required to register a device",
            )
        try:
            platform = DevicePlatform(data.platform)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Invalid device platform: {data.platform}",
            )
        device = DeviceToken(
            owner_id=principal.user_id,
            platform=platform,
            token=data.token,
            app_bundle_id=data.app_bundle_id,
            kind=data.kind,
            environment=_registered_environment(
                data.environment, data.kind, principal.user_id, on_environment_assumed
            ),
            # Only a Live Activity update token belongs to one activity.
            activity_id=data.activity_id if data.kind is PushTokenKind.LIVE_ACTIVITY else None,
            install_id=data.install_id,
        )
        try:
            stored = await device_repository.upsert(device)
        except UnsupportedTokenKindError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
            ) from exc
        # A fingerprint, never the token: lets two registrations be compared (LEX-1186).
        logger.info(
            "Registered a %s push token %s (%s) for owner %s",
            stored.kind.value,
            token_fingerprint(stored.token),
            stored.environment or "registry default",
            _sanitize_log(principal.user_id),
        )
        if on_device_registered is not None:
            await on_device_registered(principal.user_id)
        return DeviceResponse.from_device(stored)

    @router.get(
        "/devices",
        response_model=list[DeviceResponse],
        responses={401: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
        tags=["Devices"],
    )
    async def list_devices(request: Request) -> list[DeviceResponse]:
        """List the authenticated user's registered push devices."""
        if device_repository is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Device registration not available",
            )
        principal = await _optional_principal(request)
        if principal is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required",
            )
        devices = await device_repository.list_for_owner(principal.user_id)
        return [DeviceResponse.from_device(d) for d in devices]

    @router.delete(
        "/devices/{token}",
        status_code=status.HTTP_204_NO_CONTENT,
        responses={401: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
        tags=["Devices"],
    )
    async def unregister_device(
        request: Request,
        token: str = Path(description="The push token to unregister"),
        kind: PushTokenKind | None = Query(
            default=None, description="Only this kind's registration; omitted removes every kind"
        ),
    ) -> None:
        """Unregister a push token for the authenticated user."""
        if device_repository is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Device registration not available",
            )
        principal = await _optional_principal(request)
        if principal is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required",
            )
        await device_repository.delete(principal.user_id, token, kind=kind)

    @router.patch(
        "/sessions/{session_id}/archive",
        response_model=SessionResponse,
        responses={
            404: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
        },
        tags=["Sessions"],
    )
    async def archive_session(
        request: Request, session_id: UUID = Path(description="Unique session identifier")
    ) -> SessionResponse:
        """Archive a session. Stops pod if running."""
        principal = await _optional_principal(request)
        try:
            session = await forge.archive_session(
                session_id,
                principal=principal,
            )
            return await _session_response(session)
        except SessionAccessDeniedError:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied to session {session_id}",
            )
        except SessionNotFoundError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )
        except SessionStateError as e:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(e),
            )

    @router.patch(
        "/sessions/{session_id}/restore",
        response_model=SessionResponse,
        responses={
            404: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
        },
        tags=["Sessions"],
    )
    async def restore_session(
        request: Request, session_id: UUID = Path(description="Unique session identifier")
    ) -> SessionResponse:
        """Restore an archived session to stopped state."""
        principal = await _optional_principal(request)
        try:
            session = await forge.restore_session(
                session_id,
                principal=principal,
            )
            return await _session_response(session)
        except SessionAccessDeniedError:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied to session {session_id}",
            )
        except SessionNotFoundError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )
        except SessionStateError as e:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(e),
            )

    @router.get("/stats", response_model=StatsResponse, tags=["Models & Stats"])
    async def get_stats(
        request: Request,
        instance_id: str | None = Query(
            default=None,
            description=(
                "Guild instance id, as the Guild facade takes it; must be this node's own "
                "(another Forge's id is a 404)"
            ),
        ),
    ) -> StatsResponse:
        """Get aggregate statistics over the sessions the caller may list.

        Scoped like ``GET /sessions``: the caller's own sessions, or its
        tenant's sessions as a tenant admin.
        """
        if instance_id is not None:
            own_instance(guild_membership, instance_id)
        principal = await _optional_principal(request)
        try:
            stats = await forge.get_stats(principal)
        except PermissionError as exc:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=str(exc),
            )
        return StatsResponse(
            active_sessions=stats.active_sessions,
            total_sessions=stats.total_sessions,
            sessions_today=stats.sessions_today,
            tokens_today=stats.tokens_today,
            local_tokens=stats.local_tokens,
            cloud_tokens=stats.cloud_tokens,
            cost_today=float(stats.cost_today),
            sparklines=stats.sparklines or {},
            **own_instance_fields,
        )

    @router.post(
        "/sessions/{session_id}/usage",
        dependencies=[Depends(require_scope(FORGE_NOTIFY_SCOPE))],
        response_model=TokenUsageResponse,
        status_code=status.HTTP_201_CREATED,
        responses={
            404: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        tags=["Sessions"],
    )
    async def report_token_usage(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
        data: TokenUsageReport = ...,
    ) -> TokenUsageResponse:
        """Report token usage for a session."""
        _require_bound_workload_session(request, session_id)
        if token_service is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Token service not available",
            )

        # Authorization: caller must own the session
        principal = await _optional_principal(request)
        session = await forge.get_session(session_id)
        if session is not None and principal is not None:
            try:
                await forge.ensure_access(session, principal, "report_usage")
            except SessionAccessDeniedError:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Not authorized to report usage for session {session_id}",
                )

        provider = ModelProvider(data.provider)

        try:
            record = await forge.record_usage(
                session_id=session_id,
                tokens=data.tokens,
                provider=provider,
                model=data.model,
                message_count=data.message_count,
                cost=data.cost,
            )
            return TokenUsageResponse(
                id=str(record.id),
                session_id=str(record.session_id),
                recorded_at=record.recorded_at.isoformat(),
                tokens=record.tokens,
                provider=record.provider.value,
                model=record.model,
                cost=float(record.cost) if record.cost is not None else None,
            )
        except SessionNotFoundError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )
        except SessionNotRunningError as e:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(e),
            )

    @router.get(
        "/sessions/{session_id}/logs",
        responses={
            404: {"model": ErrorResponse},
            502: {"model": ErrorResponse},
        },
        tags=["Sessions"],
    )
    async def get_session_logs(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
        lines: int = Query(
            default=100,
            ge=1,
            le=2000,
            description="Number of log lines to retrieve",
        ),
        level: str = Query(
            default="DEBUG",
            description="Minimum log level (DEBUG, INFO, WARNING, ERROR)",
        ),
    ) -> dict:
        """Proxy log retrieval from a running session pod.

        Fetches logs from the Skuld broker's in-memory log buffer via its
        ``GET /api/logs`` endpoint.
        """
        await authorize_session(request, session_service, session_id, "read")
        try:
            live_session, base_url = await forge.get_session_proxy_target(session_id)
            proxy_url, routing_headers = await _broker_request(
                live_session, base_url, "api", "logs"
            )
        except LookupError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session {session_id} has no active endpoint",
            )

        try:
            headers = {}
            auth = request.headers.get("authorization")
            if auth:
                headers["Authorization"] = auth
            headers.update(routing_headers)
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(
                    proxy_url,
                    params={"lines": lines, "level": level},
                    headers=headers,
                )
                response.raise_for_status()
                return response.json()
        except httpx.HTTPStatusError as e:
            logger.warning("Log proxy failed for session %s: %s", _sanitize_log(session_id), e)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Failed to fetch logs from session pod: {e.response.status_code}",
            )
        except httpx.RequestError as e:
            logger.warning(
                "Log proxy connection failed for session %s: %s",
                _sanitize_log(session_id),
                e,
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Could not connect to session pod: {e}",
            )

    @router.get(
        "/sessions/{session_id}/logs/aggregate",
        responses={
            404: {"model": ErrorResponse},
            502: {"model": ErrorResponse},
        },
        tags=["Sessions"],
    )
    async def get_session_logs_aggregate(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
        lines: int = Query(
            default=200,
            ge=1,
            le=5000,
            description="Number of interleaved log lines to retrieve",
        ),
        level: str = Query(
            default="DEBUG",
            description="Minimum log level (DEBUG, INFO, WARNING, ERROR)",
        ),
        participants: str | None = Query(
            default=None,
            description="Comma-separated participant ids to include",
        ),
        query: str = Query(
            default="",
            description="Case-insensitive text filter applied to participant, source, and message",
        ),
    ) -> dict:
        """Return aggregated logs from a live session or stopped-session workspace."""
        await authorize_session(request, session_service, session_id, "read")
        session = await forge.get_session(session_id)
        if session is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )

        try:
            if session.chat_endpoint:
                live_session, base_url = await forge.get_session_proxy_target(session_id)
                headers = {}
                auth = request.headers.get("authorization")
                if auth:
                    headers["Authorization"] = auth
                proxy_url, routing_headers = await _broker_request(
                    live_session, base_url, "api", "logs", "aggregate"
                )
                headers.update(routing_headers)
                async with httpx.AsyncClient(timeout=10.0) as client:
                    response = await client.get(
                        proxy_url,
                        params={
                            "lines": lines,
                            "level": level,
                            "participants": participants,
                            "query": query,
                        },
                        headers=headers,
                    )
                    response.raise_for_status()
                    return response.json()
        except (ValueError, httpx.HTTPStatusError, httpx.RequestError) as e:
            logger.info(
                "Falling back to workspace logs for session %s: %s",
                _sanitize_log(session_id),
                _sanitize_log(e),
            )

        try:
            requested_participants = (
                {item.strip() for item in participants.split(",") if item.strip()}
                if participants
                else None
            )
            return await forge.get_aggregated_logs(
                session_id,
                lines=lines,
                level=level,
                participants=requested_participants,
                query=query,
            )
        except RuntimeError as e:
            fallback = _fallback_workspace_logs(
                session,
                lines=lines,
                level=level,
                participants=requested_participants,
                query=query,
            )
            if fallback is not None:
                return fallback
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=str(e) or "Session archive service not available",
            ) from None

    async def _caller_room_role(
        request: Request, session_id: UUID, *, session: Session | None = None
    ) -> str:
        """The caller's room role on *session_id* (the session proxy's own resolution).

        403 when the caller has none: no room role means no access to the session."""
        if session is None:
            session = await forge.get_session(session_id)
        if session is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Session not found: {session_id}")
        principal = await _optional_principal(request)
        role = await session_participant_service.effective_room_role(session, principal)
        if role is None:
            raise HTTPException(403, f"Access denied to session {session_id}")
        return role

    #: Streamed downloads and uploads (LEX-3349): a connect limit and a limit on the
    #: gap between chunks, never on the whole transfer.
    session_file_timeout = stream_timeout(
        connect_seconds=session_file_connect_timeout, read_seconds=session_file_read_timeout
    )

    async def _session_api_target(
        session_id: UUID, path_segments: tuple[str, ...]
    ) -> tuple[str, dict[str, str]]:
        """The URL and routing headers that reach the broker's ``/api/<path>``."""
        try:
            live_session, base_url = await forge.get_session_proxy_target(session_id)
            proxy_url, routing_headers = await _broker_request(
                live_session, base_url, "api", *path_segments
            )
        except LookupError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            ) from None
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session {session_id} has no active endpoint",
            ) from None
        return proxy_url, routing_headers

    def _session_api_headers(request: Request, room_role: str | None) -> dict[str, str]:
        headers: dict[str, str] = {}
        for name in ("authorization", "content-type", "accept"):
            value = request.headers.get(name)
            if value:
                headers[name] = value
        if room_role is not None:
            headers[ROOM_ROLE_HEADER] = room_role
        return headers

    def _session_api_refusal(
        session_id: UUID,
        response: httpx.Response,
        path_segments: tuple[str, ...],
        forward_statuses: frozenset[int],
    ) -> HTTPException:
        """A broker's error answer as the caller sees it: forwarded, or 502."""
        if response.status_code in forward_statuses:
            return HTTPException(
                status_code=response.status_code,
                detail=_broker_error_detail(response),
            )
        logger.warning(
            "Session API proxy failed for session %s path=%s status=%d",
            _sanitize_log(session_id),
            _sanitize_log("/".join(path_segments)),
            response.status_code,
        )
        return HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to fetch session API: {response.status_code}",
        )

    def _session_pod_unreachable(
        session_id: UUID, path_segments: tuple[str, ...], error: httpx.RequestError
    ) -> HTTPException:
        logger.warning(
            "Session API proxy connection failed for session %s path=%s: %s",
            _sanitize_log(session_id),
            _sanitize_log("/".join(path_segments)),
            _sanitize_log(error),
        )
        return HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Could not connect to session pod: {error}",
        )

    async def _stream_session_api(
        request: Request,
        session_id: UUID,
        *path_segments: str,
        forward_statuses: frozenset[int] = frozenset(),
        room_role: str | None = None,
    ) -> tuple[httpx.Response, httpx.AsyncClient]:
        """GET the broker's ``/api/<path>`` as a stream (LEX-3349).

        Returns the open 2xx response and its client, for :class:`UpstreamStreamResponse`
        to relay and close. An error answer maps exactly as in ``_proxy_session_api``;
        both are closed before it is raised."""
        proxy_url, routing_headers = await _session_api_target(session_id, path_segments)
        headers = {
            **_session_api_headers(request, room_role),
            **IDENTITY_ENCODING,
            **routing_headers,
        }
        client = httpx.AsyncClient(timeout=session_file_timeout, follow_redirects=True)
        try:
            upstream = await open_stream(
                client,
                "GET",
                proxy_url,
                params=list(request.query_params.multi_items()),
                headers=headers,
            )
        except httpx.RequestError as e:
            raise _session_pod_unreachable(session_id, path_segments, e) from None
        if upstream.is_success:
            return upstream, client
        try:
            await read_and_close(upstream, client)
        except httpx.RequestError as e:
            raise _session_pod_unreachable(session_id, path_segments, e) from None
        raise _session_api_refusal(session_id, upstream, path_segments, forward_statuses) from None

    async def _proxy_session_api(
        request: Request,
        session_id: UUID,
        *path_segments: str,
        timeout: float | httpx.Timeout = 30.0,
        forward_statuses: frozenset[int] = frozenset(),
        passthrough_statuses: frozenset[int] = frozenset(),
        room_role: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """Call the session broker's ``/api/<path>``; an error answer becomes 502, except
        the statuses in *forward_statuses*, which reach the caller with the broker's detail,
        and those in *passthrough_statuses*, whose response is returned for the caller to
        relay whole (a structured error body).

        *room_role* is the caller's resolved room role, stamped for the broker's own role
        gate: Forge dials the broker on loopback, where a missing header reads as owner."""
        proxy_url, routing_headers = await _session_api_target(session_id, path_segments)
        headers = _session_api_headers(request, room_role)
        headers.update(extra_headers or {})
        body = await request.body()
        try:
            headers.update(routing_headers)
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
                response = await client.request(
                    request.method,
                    proxy_url,
                    params=list(request.query_params.multi_items()),
                    headers=headers,
                    content=body if body else None,
                )
                response.raise_for_status()
                return response
        except httpx.HTTPStatusError as e:
            if e.response.status_code in passthrough_statuses:
                return e.response
            raise _session_api_refusal(
                session_id, e.response, path_segments, forward_statuses
            ) from None
        except httpx.RequestError as e:
            raise _session_pod_unreachable(session_id, path_segments, e) from None

    @router.get("/sessions/{session_id}/files", tags=["Sessions"])
    async def list_session_files(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
    ) -> dict:
        """List files in a live session through the owning Skuld broker."""
        await authorize_session(request, session_service, session_id, "read")
        response = await _proxy_session_api(request, session_id, "files")
        payload = response.json()
        return payload if isinstance(payload, dict) else {"entries": []}

    @router.get("/sessions/{session_id}/files/download", tags=["Sessions"])
    async def download_session_file(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
    ) -> Response:
        """Download a file from a live session through the owning Skuld broker.

        Streamed as it arrives (LEX-3349): no total time limit, no copy in memory."""
        await authorize_session(request, session_service, session_id, "read")
        upstream, client = await _stream_session_api(request, session_id, "files", "download")
        headers = body_headers(upstream.headers)
        disposition = upstream.headers.get("content-disposition")
        if disposition:
            headers["content-disposition"] = disposition
        return await relay_stream(
            upstream,
            client,
            label=f"download of session {_sanitize_log(session_id)}",
            media_type=upstream.headers.get("content-type", "application/octet-stream"),
            headers=headers,
        )

    @router.get("/sessions/{session_id}/files/presented/{file_id}", tags=["Sessions"])
    async def download_presented_file(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
        file_id: str = Path(description="Opaque presented-file id (present-file command)"),
    ) -> Response:
        """Download a presented file (present-file command) by opaque id.

        Forge's durable copy (F2) is served first, so the file still opens after the
        session stops; otherwise the owning broker's staged copy, while it runs. Both
        are authorized like the conversation ("read", or "read_room" for the people in
        the session's room).
        """
        await _authorize_transcript_read(request, session_id)
        if presented_file_store is not None and is_presented_file_id(file_id):
            stored = await presented_file_store.get(session_id, file_id)
            if stored is not None:
                # The store opens the bytes inside its own root; this route never
                # touches a path.
                record, chunks = stored
                return StreamingResponse(
                    chunks,
                    media_type=record.mime,
                    # The file is agent-supplied: render it, never run it on Forge's
                    # origin (HTML or SVG script, sniffed types).
                    headers={
                        "content-length": str(record.size),
                        "content-disposition": _inline_disposition(record.name),
                        "cache-control": PRESENTED_FILE_DURABLE_CACHE,
                        **presented_file_safety_headers(record.mime),
                    },
                )
        # The live broker serves present-file copies to any room member and resolved
        # links (LEX-2110) to the owner only: it judges by the role Forge resolves here.
        room_role = await _caller_room_role(request, session_id)
        # Streamed as it arrives (LEX-3349): a session on a slow link sends a large file
        # for minutes, and the caller gets the bytes as they come.
        upstream, client = await _stream_session_api(
            request,
            session_id,
            *PRESENTED_FILE_ROUTE,
            file_id,
            forward_statuses=PRESENTED_FILE_FORWARD_STATUSES,
            room_role=room_role,
        )
        # The live broker's staged copy is just as agent-supplied: the same safety policy.
        media_type = upstream.headers.get("content-type", "application/octet-stream")
        headers = {
            **body_headers(upstream.headers),
            "cache-control": PRESENTED_FILE_LIVE_CACHE,
            **presented_file_safety_headers(media_type),
        }
        disposition = upstream.headers.get("content-disposition")
        if disposition:
            headers["content-disposition"] = disposition
        return await relay_stream(
            upstream,
            client,
            label=f"presented file {_sanitize_log(file_id)} of session {_sanitize_log(session_id)}",
            media_type=media_type,
            headers=headers,
        )

    @router.post("/sessions/{session_id}/files/resolve", tags=["Sessions"])
    async def resolve_session_file_link(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
    ) -> dict:
        """Resolve a host path the session wrote (LEX-2110) on the session's own host.

        Body ``{"path": "<as written>"}``. The answer's ``file_id`` opens through
        ``GET /sessions/{id}/files/presented/{file_id}``; the broker's 403, 404, 413 and
        422 answers reach the caller unchanged. A broker that predates the route answers
        501, never a 404 that would read as "no such file".
        """
        session = await forge.get_session(session_id)
        if session is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Session not found: {session_id}")
        principal = await _optional_principal(request)
        try:
            # A link reads the owner's host: the same authority as changing the session.
            await forge.ensure_access(session, principal, "update")
        except SessionAccessDeniedError as exc:
            raise HTTPException(403, f"Access denied to session {session_id}") from exc
        room_role = await _caller_room_role(request, session_id, session=session)
        try:
            response = await _proxy_session_api(
                request,
                session_id,
                *SESSION_LINK_RESOLVE_ROUTE,
                forward_statuses=SESSION_LINK_RESOLVE_STATUSES,
                room_role=room_role,
            )
        except HTTPException as exc:
            if exc.status_code == status.HTTP_404_NOT_FOUND and exc.detail == ROUTE_NOT_FOUND:
                raise HTTPException(
                    status.HTTP_501_NOT_IMPLEMENTED,
                    RESOLVE_PATH_UNSUPPORTED_DETAIL,
                    headers={"x-forge-error-code": RESOLVE_PATH_UNSUPPORTED_CODE},
                ) from None
            raise
        payload = response.json()
        if not isinstance(payload, dict):
            raise HTTPException(502, "session broker answered files/resolve with no record")
        return payload

    @router.post("/sessions/{session_id}/open-url/{request_id}/result", tags=["Sessions"])
    async def post_open_url_result(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
        request_id: str = Path(
            pattern=OPEN_URL_REQUEST_ID_PATTERN, description="open-url request id (ou_…)"
        ),
    ) -> Response:
        """Record what the user's device did with a session's open-url card (LEX-3033).

        Body ``{"outcome": "opened"|"declined", "device": "iphone"|"mac"|"ipad",
        "device_name"?: str}``. The first result wins (200 with the request's state);
        a later one answers 409 and an expired request 410, both with the state the
        request kept, so the app can show "Opened on <device>". Unknown id 404, a bad
        body 400 with a ``code``.
        """
        session = await forge.get_session(session_id)
        if session is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Session not found: {session_id}")
        principal = await _optional_principal(request)
        try:
            # Acting on the session's card: the same authority as changing the session.
            await forge.ensure_access(session, principal, "update")
        except SessionAccessDeniedError as exc:
            raise HTTPException(403, f"Access denied to session {session_id}") from exc
        room_role = await _caller_room_role(request, session_id, session=session)
        try:
            response = await _proxy_session_api(
                request,
                session_id,
                *OPEN_URL_ROUTE,
                request_id,
                "result",
                forward_statuses=OPEN_URL_FORWARD_STATUSES,
                passthrough_statuses=OPEN_URL_PASSTHROUGH_STATUSES,
                room_role=room_role,
            )
        except HTTPException as exc:
            if exc.status_code == status.HTTP_404_NOT_FOUND and exc.detail == ROUTE_NOT_FOUND:
                raise HTTPException(
                    status.HTTP_501_NOT_IMPLEMENTED,
                    OPEN_URL_UNSUPPORTED_DETAIL,
                ) from None
            raise
        return JSONResponse(response.json(), status_code=response.status_code)

    @router.post("/sessions/{session_id}/files/upload", tags=["Sessions"])
    async def upload_session_files(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
    ) -> dict:
        """Upload one or more files to a live session through the owning Skuld broker."""
        await authorize_session(request, session_service, session_id, "update")
        response = await _proxy_session_api(
            request, session_id, "files", "upload", timeout=session_file_timeout
        )
        payload = response.json()
        return payload if isinstance(payload, dict) else {"entries": []}

    @router.put("/sessions/{session_id}/files/upload", tags=["Sessions"])
    async def write_session_file(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
    ) -> dict:
        """Write a file body to a live session through the owning Skuld broker."""
        await authorize_session(request, session_service, session_id, "update")
        response = await _proxy_session_api(
            request, session_id, "files", "upload", timeout=session_file_timeout
        )
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    @router.post("/sessions/{session_id}/files/mkdir", tags=["Sessions"])
    async def mkdir_session_file(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
    ) -> dict:
        """Create a directory in a live session through the owning Skuld broker."""
        await authorize_session(request, session_service, session_id, "update")
        response = await _proxy_session_api(request, session_id, "files", "mkdir")
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    @router.delete("/sessions/{session_id}/files", tags=["Sessions"])
    async def delete_session_file(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
    ) -> dict:
        """Delete a file in a live session through the owning Skuld broker."""
        await authorize_session(request, session_service, session_id, "update")
        response = await _proxy_session_api(request, session_id, "files")
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    @router.post(
        "/sessions/{session_id}/room/{operation}",
        dependencies=[Depends(require_scope(FORGE_SESSION_MESSAGE_SCOPE))],
        tags=["Sessions"],
        responses={
            403: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            502: {"model": ErrorResponse},
        },
    )
    async def post_session_room(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
        operation: Literal[
            "direct", "join", "leave", "workflow-events", "session-message", "notice", "offer"
        ] = Path(description="Room operation on the session's broker"),
    ) -> Response:
        """Reach a session's room through Forge, which can always route to its broker.

        A session's advertised origin may serve browsers only, and on a cluster
        the Forge host does not serve session paths, so services come through here.
        ``notice`` posts a notice as the room's Coordinator (a workflow run's steps, gates
        and end, from Ting); ``offer`` hands a workflow run's root the engine's signed step
        offer to publish on the run's mesh. A session-bound credential may post neither.
        """
        principal = await extract_principal(request)
        if operation in ("notice", "offer") and principal.token_use == FORGE_SESSION_TOKEN_USE:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"A session cannot post a {operation} in a room; only its owner's services do"
                ),
            )
        session = await forge.get_session(session_id)
        if session is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )
        if session.owner_id != principal.user_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to reach this session's room",
            )
        # Stamped only after the ownership check above, as the gate route stamps
        # approver: the broker reads its caller's room role from this header.
        stamped = {ROOM_ROLE_HEADER: "owner"}
        if principal.token_use == FORGE_SESSION_TOKEN_USE and principal.bound_session_id:
            # The verified calling session, for the room's membership check. It is never
            # taken from the request: the proxy forwards no caller header but these.
            stamped[ROOM_CALLER_SESSION_HEADER] = principal.bound_session_id
        response = await _proxy_session_api(
            request, session_id, "room", operation, extra_headers=stamped
        )
        return Response(
            content=response.content,
            status_code=response.status_code,
            media_type=response.headers.get("content-type"),
        )

    @router.post(
        "/sessions/{session_id}/messages",
        dependencies=[Depends(require_scope(FORGE_SESSION_MESSAGE_SCOPE))],
        tags=["Sessions"],
        responses={
            404: {"model": ErrorResponse},
            502: {"model": ErrorResponse},
        },
    )
    async def send_session_message(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
        body: dict = ...,
    ) -> Response:
        """Send a message to a running session via its WebSocket.

        The message records its sender (LEX-1910): a session credential is that
        session; otherwise the body's ``sender`` (``user``, ``voice_call``,
        ``automation``, ``unknown`` or an object). With no ``sender``, a request id
        a Lexi client mints is the user's and anything else is an unknown sender.

        INV-7 delivery contract: the response distinguishes delivered from
        not-delivered. 200 ``status=delivered`` means the transport accepted the
        message; 202 ``status=pending`` means the broker recorded it and its bounded
        retry is still driving delivery (NOT a confirmed send); a terminal transport
        rejection raises 502. A message no broker recorded is 409 "not delivered", with
        ``x-forge-error-code`` ``session_starting`` (after waiting for the broker),
        ``session_stopping``, ``session_unreachable`` or ``message_not_taken``: it is never
        delivered later, and the same ``request_id`` may be sent again. 503
        ``message_unconfirmed``: a broker that keeps no delivery record gave no sign.
        While the agent waits on a native control (a terminal permission menu or question)
        nothing is typed and the answer is 409 ``detail.code=native_control_pending``
        naming the card (``control_request_id``). ``unconfirmed`` is never returned as success.
        """
        content = body.get("content", "")
        if not isinstance(content, str) or not content.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="content is required",
            )

        # Keep the caller's identity across a timeout/retry. The broker atomically
        # claims it in durable storage before dispatching to the native process.

        req_id = body.get("request_id") or str(uuid4())
        if not isinstance(req_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,200}", req_id):
            raise HTTPException(status_code=400, detail="Invalid request_id")

        principal = await extract_principal(request)
        by_session = principal.token_use == FORGE_SESSION_TOKEN_USE
        peer_frame: PeerFrame | None = None
        unnamed = sender_for_request_id(req_id)
        if by_session:
            unnamed = session_sender(session_id=principal.bound_session_id, name="", host="")
        elif "peer" in body:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="peer is for a session credential relaying a room message",
            )
        vouched = vouched_session(request)
        try:
            named = await _looked_up(
                MessageEntry(
                    session_id, unnamed, "credential" if by_session else "inferred", req_id
                ),
                _speaking_session(principal, body, vouched=vouched)
                if by_session
                else _named_sender(request, principal, body.get("sender")),
            )
        except HTTPException as exc:
            if exc.status_code == status.HTTP_403_FORBIDDEN:
                await _log_refusal(session_id, unnamed, "credential", req_id, exc.status_code)
            raise
        if by_session:
            peer_frame = _peer_frame(named, content, req_id, body)
            named = _address_sender(named, gateway_node=request.headers.get(SENDER_NODE_HEADER, ""))
        proof: SenderProof = "named" if named is not None else "inferred"
        return await _deliver_session_message(
            request,
            principal,
            session_id,
            content=content,
            req_id=req_id,
            sender=named or sender_for_request_id(req_id),
            sender_proof="credential" if by_session else proof,
            peer_frame=peer_frame,
        )

    @router.post(
        "/notifications/{notification_id}/answer",
        dependencies=[Depends(require_scope(FORGE_SESSION_MESSAGE_SCOPE))],
        tags=["Notifications"],
        responses={
            404: {"model": ErrorResponse},
            409: {"description": "question_answered (with the first answer) or question_closed"},
            422: {"model": ErrorResponse},
            502: {"model": ErrorResponse},
        },
    )
    async def answer_question(
        request: Request,
        body: QuestionAnswerRequest,
        notification_id: UUID = Path(description="The question's notification id"),
    ) -> Response:
        """Answer a notice question once, for every device (LEX-1932).

        The first answer is recorded, the question's notification is resolved
        ("Answered on <device_label>") and ``content`` is delivered to the asking
        session as a message with ``request_id`` (the delivery contract of
        ``POST /sessions/{id}/messages``). Repeating the same ``request_id`` delivers
        that answer again, idempotently. A different answer is refused with 409
        ``question_answered`` carrying the first; a resolved or withdrawn question
        with 409 ``question_closed``. The response's ``question`` is its state.
        """
        principal = await extract_principal(request)
        if principal.token_use == FORGE_SESSION_TOKEN_USE:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="A question is answered by its user, not by a session",
            )
        service = getattr(request.app.state, "notification_service", None)
        if service is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Notifications are not enabled on this Forge",
            )
        device = AnsweredBy(device_id=body.device_id, device_label=body.device_label)

        async def deliverable(notification: Any) -> None:
            # Refused before anything is recorded: an answer that could never reach the
            # asking session must not close the question for every device.
            try:
                asker, _ = await forge.get_session_proxy_target(notification.session_id)
            except LookupError:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"The asking session {notification.session_id} no longer exists",
                ) from None
            except ValueError:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"The asking session {notification.session_id} is not running; "
                        "nothing was recorded, answer again once it runs"
                    ),
                ) from None
            if asker.owner_id and asker.owner_id != principal.user_id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Not authorized to message the asking session",
                )

        try:
            notification, record, _ = await service.answer_question(
                principal,
                notification_id,
                request_id=body.request_id,
                device=device,
                content=body.content,
                answers=body.answers,
                before_claim=deliverable,
            )
        except NotificationNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except NotAQuestionError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
            ) from exc
        except QuestionStoreUnavailableError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
            ) from exc
        except QuestionAnsweredError as exc:
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT,
                content={
                    "detail": {
                        "code": "question_answered",
                        "message": "This question is already answered; the first answer stands",
                        "question": exc.record.wire(service.question_ref(notification_id)),
                    }
                },
            )
        except QuestionClosedError as exc:
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT,
                content={
                    "detail": {
                        "code": "question_closed",
                        "message": str(exc),
                        "question": (
                            exc.record.wire(service.question_ref(notification_id))
                            if exc.record is not None
                            else None
                        ),
                    }
                },
            )
        question = record.wire(service.question_ref(notification_id))
        if notification.session_id is None or record.answer is None or not record.answer.content:
            raise ValueError("answer_question returned a question without an answer to deliver")
        try:
            # The recorded answer, so a retry delivers exactly what every device was told.
            delivered = await _deliver_session_message(
                request,
                principal,
                notification.session_id,
                content=record.answer.content,
                req_id=body.request_id,
                sender=user_sender(),
                sender_proof="answer",
            )
        except HTTPException as exc:
            # Recorded but not delivered: the same request_id delivers it again.
            logger.error(
                "Answer to question %s is recorded but not delivered to session %s (%s): "
                "the answering device must retry with request_id %s",
                _sanitize_log(notification_id),
                _sanitize_log(notification.session_id),
                _sanitize_log(exc.detail),
                _sanitize_log(body.request_id),
            )
            # Either way the broker may have it; the detail says how to go on.
            unconfirmed = (exc.headers or {}).get("x-forge-error-code") in (
                MESSAGE_UNCONFIRMED_CODE,
                MESSAGE_CLAIM_UNAVAILABLE_CODE,
            )
            raise HTTPException(
                status_code=exc.status_code,
                detail={
                    "code": "answer_unconfirmed" if unconfirmed else "answer_not_delivered",
                    "message": f"The answer is recorded. {exc.detail}"
                    if unconfirmed
                    else (
                        f"The answer is recorded but not delivered ({exc.detail}); "
                        "retry with the same request_id"
                    ),
                    "question": question,
                },
                headers=exc.headers,
            ) from exc
        payload = json.loads(bytes(delivered.body)) if delivered.body else {}
        return JSONResponse(
            status_code=delivered.status_code,
            content={**(payload if isinstance(payload, dict) else {}), "question": question},
        )

    async def _named_sender(
        request: Request, principal: Principal | None, claimed: object
    ) -> dict[str, Any] | None:
        """Who is writing to a session, set from the path and never from the text.

        A session credential is that session, one on another Forge (vouched) included:
        that sender is what its Forge signed. Otherwise the sender the caller names, or
        ``None`` when it names none.
        """
        if principal is not None and principal.token_use == FORGE_SESSION_TOKEN_USE:
            if claimed is not None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="A session's messages are sent as that session; omit sender",
                )
            vouched = vouched_session(request)
            if vouched is not None:
                return session_sender(
                    session_id=vouched.claim.session_id,
                    name=vouched.claim.session_name,
                    host=vouched.forge_name,
                    relayed=True,
                )
            caller = await forge.get_session(UUID(principal.bound_session_id))
            if caller is None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Sending session not found: {principal.bound_session_id}",
                )
            return session_sender(
                session_id=str(caller.id),
                name=caller.name or "",
                host=request.headers.get(SENDER_NODE_HEADER, ""),
            )
        if claimed is None:
            return None
        try:
            return parse_claimed_sender(claimed)
        except SenderError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    def _session_address(session: Session) -> PeerAddress:
        return PeerAddress(
            kind=PeerKind.SESSION,
            id=str(session.id),
            name=session.name,
            node=session_status_host or "",
        )

    def _address_sender(address: PeerAddress, *, gateway_node: str = "") -> dict[str, Any]:
        """A session's address as the sender a message's answer and its log entry name.

        ``gateway_node`` is the node the Guild gateway names, for a Forge with no host
        name of its own; the envelope the recipient reads never carries it.
        """
        return session_sender(
            session_id=address.id, name=address.name, host=address.node or gateway_node
        )

    async def _speaking_session(
        principal: Principal, body: dict, *, vouched: VouchedSession | None
    ) -> PeerAddress:
        """The session behind a session credential, from the credential and its live row.

        The sender is never read from the body, and a body that names one is refused. For
        a session on another Forge (``vouched``) the sender is what that Forge signed.
        """
        forged = sorted(STAMPED_BODY_KEYS & body.keys())
        if forged:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"{', '.join(forged)} is stamped by Forge from your session credential "
                    "and cannot be set in the request"
                ),
            )
        if not principal.bound_session_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="A session credential names the session it is bound to",
            )
        if vouched is not None:
            return PeerAddress(
                kind=PeerKind.SESSION,
                id=vouched.claim.session_id,
                name=vouched.claim.session_name,
                node=vouched.forge_name,
            )
        caller = await forge.get_session(UUID(principal.bound_session_id))
        if caller is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Sending session not found: {principal.bound_session_id}",
            )
        return _session_address(caller)

    def _peer_frame(
        speaker: PeerAddress, content: str, req_id: str, body: dict[str, Any]
    ) -> PeerFrame:
        """The peer envelope a session's message travels in, once its recipient is known.

        ``body`` may add ``in_reply_to``, ``urgent`` and ``peer`` (a room message the
        session relays, whose speech it only quotes).
        """
        in_reply_to = body.get("in_reply_to") or ""
        urgent = body.get("urgent", False)
        if not isinstance(in_reply_to, str) or not isinstance(urgent, bool):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="in_reply_to must be a string and urgent true or false",
            )
        speech = body.get("peer")

        def _frame(session: Session) -> dict[str, Any]:
            recipient = _session_address(session)
            try:
                if speech is not None:
                    message = build_relayed_message(
                        relayed_by=speaker,
                        recipient=recipient,
                        speech=RelayedSpeech.from_body(speech),
                        content=content,
                        request_id=req_id,
                        in_reply_to=in_reply_to,
                        urgent=urgent,
                    )
                else:
                    message = build_session_message(
                        sender=speaker,
                        recipient=recipient,
                        content=content,
                        request_id=req_id,
                        in_reply_to=in_reply_to,
                        urgent=urgent,
                    )
            except PeerMessageError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
                ) from exc
            return {"type": PEER_MESSAGE_FRAME, "envelope": message.to_wire(), "request_id": req_id}

        return _frame

    async def _message_socket(request: Request, session: Session) -> tuple[str, dict[str, object]]:
        """The session's socket as the caller, asking for no history.

        Raises ``ValueError`` when the pod manager cannot name the broker's target now."""
        import ssl

        # An instruction sender needs delivery ACKs, not the whole conversation.
        # Old proxies only forward history=recent, still avoiding full replay;
        # protocol2 gateways honor none and omit history entirely. Never resend.
        negotiation = (
            ("history", "recent"),
            ("history_protocol", "2"),
            ("history_delivery", "none"),
        )
        connect_kwargs: dict[str, object] = {
            "open_timeout": 10,
            "close_timeout": SEND_MESSAGE_CLOSE_SECONDS,
        }
        headers: dict[str, str] = {}
        # The caller's bearer rides in the Authorization header, as for the history
        # proxy: Envoy reads JWTs from that header (and only a `token` query
        # parameter), so `?access_token=` reached a standalone Forge's /s route
        # unauthenticated and the broker socket was refused with 401.
        auth = request.headers.get("authorization", "")
        if auth.startswith("Bearer ") and auth.removeprefix("Bearer ").strip():
            headers["Authorization"] = auth
        # A sender on another Forge brings no bearer to present at a public chat endpoint:
        # reach the broker inside the cluster, as Forge's own background work does.
        target = await (
            forge.get_server_broker_target(session)
            if vouched_session(request) is not None
            else forge.get_broker_target(session)
        )
        if target is not None:
            # The chat endpoint of a VM or registered-host session is Forge's own public
            # /s/{id}/session route. Dialling it leaves through the ingress and re-enters
            # Forge's edge, which admits no session-bound credential there, so a message
            # from another session was refused with 403. Reach the broker as the session
            # proxy and the room route do; the caller was verified as the owner above.
            ws_url, overrides = broker_target_websocket(target, "/session", urlencode(negotiation))
            connect_kwargs.update(overrides)
            headers[ROOM_ROLE_HEADER] = "owner"
        else:
            endpoint = urlsplit(session.chat_endpoint)
            query = [
                (k, v)
                for k, v in parse_qsl(endpoint.query, keep_blank_values=True)
                if k not in {"history", "history_protocol", "history_delivery"}
            ]
            query.extend(negotiation)
            ws_url = urlunsplit(endpoint._replace(query=urlencode(query)))
            if ws_url.startswith("wss://"):
                ssl_ctx = ssl.create_default_context()
                ssl_ctx.check_hostname = False
                ssl_ctx.verify_mode = ssl.CERT_NONE
                connect_kwargs["ssl"] = ssl_ctx
            connect_kwargs.update(
                _server_side_ws_connect_overrides(
                    ws_url,
                    gateway_url=openshell_internal_gateway_url,
                )
            )
        if headers:
            connect_kwargs["additional_headers"] = headers
        return ws_url, connect_kwargs

    async def _log_refusal(
        session_id: UUID,
        sender: dict[str, Any],
        sender_proof: SenderProof,
        request_id: str,
        status_code: int,
    ) -> None:
        """An entry without text for a message that was turned away before its delivery."""
        if message_log is None:
            return
        entry = MessageEntry(session_id, sender, sender_proof, request_id)
        await message_log.message(entry).answered(status_code)

    async def _looked_up[T](entry: MessageEntry, lookup: Awaitable[T]) -> T:
        """The first lookup for a message; when it breaks, that has an entry or a gap too.
        A refusal is its caller's to log."""
        if message_log is None:
            return await lookup
        logged = message_log.message(entry)
        try:
            return await lookup
        except HTTPException:
            raise
        except asyncio.CancelledError:
            logged.cancelled()
            raise
        except Exception:
            await logged.failed()
            raise

    async def _deliver_session_message(
        request: Request,
        principal: Principal,
        session_id: UUID,
        *,
        content: str,
        req_id: str,
        sender: dict[str, Any],
        sender_proof: SenderProof,
        peer_frame: PeerFrame | None = None,
    ) -> Response:
        """``_send_to_session``, with an entry in the message log when that is on.

        ``peer_frame`` puts a session's message in its peer envelope; without it the
        content is ``sender``'s user turn (LEX-1910)."""
        logged = None
        if message_log is not None:
            text = content if keeps_text(sender) else None
            logged = message_log.message(
                MessageEntry(session_id, sender, sender_proof, req_id, body=text)
            )
        return await send_logged(
            logged,
            _send_to_session(
                request,
                principal,
                session_id,
                content=content,
                req_id=req_id,
                sender=sender,
                logged=logged,
                peer_frame=peer_frame,
            ),
        )

    async def _send_to_session(
        request: Request,
        principal: Principal,
        session_id: UUID,
        *,
        content: str,
        req_id: str,
        sender: dict[str, Any],
        logged: LoggedMessage | None,
        peer_frame: PeerFrame | None,
    ) -> Response:
        from websockets.asyncio.client import connect
        from websockets.exceptions import InvalidStatus

        frame = None if peer_frame is not None else _sender_frame(content, req_id, sender)
        # A broker claims user turns only. It drops a repeated peer envelope by its
        # message id instead, so there is no delivery record to read or refuse for one.
        deliveries = message_deliveries if peer_frame is None else None
        # The broker claims the text it is handed, a sender's header line included.
        claimed_text = content if frame is None else frame["content"]
        payload_hash = hashlib.sha256(claimed_text.encode("utf-8")).hexdigest()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + message_broker_wait_seconds

        def _refusal(status_code: int, code: str, detail: str) -> HTTPException:
            # The id is in the text: every relay on the way passes the detail on.
            return HTTPException(
                status_code=status_code,
                detail=f"{detail} (request_id {req_id})",
                headers={"x-forge-error-code": code},
            )

        def _conflict(exc: MessageDeliveryConflictError) -> HTTPException:
            return _refusal(status.HTTP_409_CONFLICT, "request_id_conflict", str(exc))

        async def _refused(reason: str) -> MessageDelivery | None:
            """Take the ``request_id`` as failed; the record of a broker that was first."""
            if deliveries is None or not claims:
                return None  # a broker that claims nothing is not held by a refusal
            try:
                return await deliveries.refuse(session_id, req_id, payload_hash, reason)
            except MessageDeliveryConflictError as exc:
                raise _conflict(exc) from exc
            except Exception as exc:
                logger.exception("Could not record that a message was not delivered")
                raise _refusal(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    MESSAGE_CLAIM_UNAVAILABLE_CODE,
                    "Forge could not record the delivery outcome. Delivery is unconfirmed; "
                    "retry with the same request_id.",
                ) from exc

        def _recorded(record: MessageDelivery) -> Response:
            """The answer when a broker holds this ``request_id``: its record decides."""
            if record.status == "failed":
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=f"Session did not accept the message {req_id}: "
                    f"{record.error or 'failed'}",
                )
            return JSONResponse(
                status_code=status.HTTP_200_OK
                if record.status == "delivered"
                else status.HTTP_202_ACCEPTED,
                content={
                    "status": record.status,
                    "session_id": str(session_id),
                    "request_id": req_id,
                    "sender": sender,
                    "delivery": record.status,
                },
            )

        async def _not_delivered(code: str, reason: str) -> Response:
            """Say "not delivered", after making sure that it stays true.

            Forge takes the ``request_id`` as refused, so a broker that reads the message
            later finds it taken. A broker that was first has the last word instead.
            """
            if not claims:
                # Its broker is not held by a refusal, so this speaks of this attempt only.
                raise _refusal(
                    status.HTTP_409_CONFLICT, code, f"This attempt was not delivered: {reason}"
                )
            detail = f"Message not delivered: {reason}"
            record = await _refused(detail)
            if record is not None:
                return _recorded(record)
            logger.warning(
                "Message %s to session %s not delivered (%s)",
                _sanitize_log(req_id),
                _sanitize_log(session_id),
                code,
            )
            raise _refusal(status.HTTP_409_CONFLICT, code, detail)

        first = True
        said_starting = False
        entered = logged is None
        claims = False
        while True:
            # Read again on every pass: a session that was starting may be stopping now.
            try:
                session, _ = await forge.get_session_proxy_target(session_id)
            except LookupError:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Session not found: {session_id}",
                )
            except ValueError as exc:
                if logged is not None and first and isinstance(exc, NoActiveEndpointError):
                    stopped = exc.session
                    if stopped.owner_id in (None, "", principal.user_id):
                        logged.describe(session_name=stopped.name, session_owner=stopped.owner_id)
                        logged.refuse_with_text("no_active_endpoint")
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Session {session_id} has no active endpoint",
                )
            if session.owner_id and session.owner_id != principal.user_id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=("Not authorized to message this session: it belongs to another owner"),
                )
            # Only a broker that claims before it dispatches is held by a refusal. A flock
            # session's messages go to its room, which claims nothing.
            claims = (
                brokers_claim_messages and peer_frame is None and session.workload_type == "session"
            )
            if peer_frame is not None:
                frame = peer_frame(session)
            if logged is not None and not entered:
                entered = True
                logged.describe(session_name=session.name, session_owner=session.owner_id)
                began = loop.time()
                await logged.leaving()
                deadline += loop.time() - began  # the entry's time is not the broker's
                continue  # the session may have begun to stop meanwhile
            if first and deliveries is not None:
                try:
                    await deliveries.reopen(session_id, req_id, payload_hash)
                except MessageDeliveryConflictError as exc:
                    raise _conflict(exc) from exc
            first = False
            if session.status == SessionStatus.STOPPING:
                # Its broker still answers, and takes the text down with it.
                return await _not_delivered(
                    SESSION_STOPPING_CODE,
                    f"session {session_id} is stopping. Start it and send again with the "
                    "same request_id.",
                )

            try:
                ws_url, connect_kwargs = await _message_socket(request, session)
            except ValueError as exc:
                exchange = BrokerExchange(not_sent=exc)
            else:
                exchange = await exchange_message(
                    connect,
                    ws_url,
                    connect_kwargs,
                    frame,
                    grace_seconds=SEND_MESSAGE_ACK_GRACE_SECONDS,
                    deadline=deadline,
                )
            if exchange.not_sent is None:
                break
            failure = exchange.not_sent
            refused = failure.response.status_code if isinstance(failure, InvalidStatus) else None
            if refused in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN):
                # The broker answered and refused the credential: the session is
                # live, so this is no reason to reconcile it or call it unreachable.
                logger.error(
                    "Session %s broker refused Forge's message socket with HTTP %d",
                    _sanitize_log(session_id),
                    refused,
                )
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=(
                        f"Session {session_id}'s broker refused the connection with HTTP "
                        f"{refused}; the message was not delivered. The session is running: "
                        "this is a Forge-to-broker authentication fault, not a dead session."
                    ),
                )
            said_starting = exchange.close_code == SESSION_STARTING_CLOSE_CODE or (
                # A try the deadline cut short says nothing: what the last one heard still holds.
                said_starting and isinstance(failure, TimeoutError)
            )
            starting = said_starting or session.status in (
                SessionStatus.STARTING,
                SessionStatus.PROVISIONING,
            )
            if exchange.close_code != SESSION_DEAD_CLOSE_CODE and starting:
                if loop.time() < deadline:
                    await asyncio.sleep(SEND_MESSAGE_RETRY_SECONDS)
                    continue
                return await _not_delivered(
                    SESSION_STARTING_CODE,
                    f"the broker of session {session_id} was not up within "
                    f"{message_broker_wait_seconds:g} s (message_broker_wait_seconds). Send "
                    "it again with the same request_id.",
                )
            # The endpoint looked live (chat_endpoint set) but the broker is gone.
            # Reconcile the row so its stale RUNNING/endpoint self-heals.
            reconciled = await forge.reconcile_session(session_id)
            return await _not_delivered(
                SESSION_UNREACHABLE_CODE,
                f"session {session_id} is no longer reachable; reconciled to "
                f"{reconciled.status.value if reconciled else 'unknown'} ({exchange.not_sent})",
            )

        # INV-7: only the broker's own answer is "delivered", and only a message the broker
        # recorded is "pending". No sign of it at all is a refusal, never a guess.
        delivery = exchange.outcome
        if deliveries is not None and (delivery is not None or exchange.taken):
            # Brokers broadcast by request_id, so this can be about an earlier attempt or
            # other content: a failure counts only when no claim says otherwise.
            kind = delivery.get("type") if delivery is not None else None
            if kind == "user_delivery_failed":
                record = await _refused(str(delivery.get("error") or "delivery failed"))
                if record is not None and record.status != "failed":
                    return _recorded(record)
            elif kind != "error":
                try:
                    await deliveries.get(session_id, req_id, payload_hash)
                except MessageDeliveryConflictError as exc:
                    raise _conflict(exc) from exc
        if deliveries is not None and delivery is None and not exchange.taken:
            if not claims:
                raise _refusal(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    MESSAGE_UNCONFIRMED_CODE,
                    f"Session {session_id} gave no sign of the message, and its broker keeps no "
                    "delivery record: check the conversation before sending it again.",
                )
            now = await forge.get_session(session_id)
            stopping = now is None or now.status not in (
                SessionStatus.STARTING,
                SessionStatus.PROVISIONING,
                SessionStatus.RUNNING,
            )
            return await _not_delivered(
                SESSION_STOPPING_CODE if stopping else MESSAGE_NOT_TAKEN_CODE,
                f"session {session_id} "
                + ("stopped before it took the message" if stopping else "did not take it in time")
                + ". Send it again with the same request_id.",
            )

        if isinstance(delivery, dict) and delivery.get("type") == "error":
            code = delivery.get("code")
            error_status = {
                "request_id_conflict": status.HTTP_409_CONFLICT,
                "message_claim_unavailable": status.HTTP_503_SERVICE_UNAVAILABLE,
            }.get(code, status.HTTP_502_BAD_GATEWAY)
            return JSONResponse(
                status_code=error_status,
                content={
                    "status": "failed",
                    "delivery": "failed",
                    "request_id": req_id,
                    "sender": sender,
                    "session_id": str(session_id),
                    "code": code,
                    "message": delivery.get("content") or "Message was not accepted",
                },
            )

        # Refused because a native control (permission menu, question) is open: the
        # broker typed nothing. 409 with the card that blocks it, never 202 (LEX-1936).
        if (
            isinstance(delivery, dict)
            and delivery.get("type") == "user_delivery_failed"
            and delivery.get("code") == NATIVE_CONTROL_PENDING_CODE
        ):
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT,
                content={
                    "status": "failed",
                    "delivery": "failed",
                    "session_id": str(session_id),
                    "request_id": req_id,
                    "sender": sender,
                    "detail": {
                        "code": NATIVE_CONTROL_PENDING_CODE,
                        "message": delivery.get("error")
                        or "The session is waiting on a native control",
                        "control_request_id": delivery.get("control_request_id") or None,
                        "control_kind": delivery.get("control_kind"),
                        "control_opened_at": delivery.get("control_opened_at"),
                        "menu_state": delivery.get("menu_state"),
                    },
                },
            )

        # Terminal failure: the broker exhausted its bounded retry and the transport
        # rejected the message. Surface as an error — never a 200 "sent" (INV-7).
        if isinstance(delivery, dict) and delivery.get("type") == "user_delivery_failed":
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=(
                    f"Session did not accept the message {req_id}: "
                    f"{delivery.get('error') or 'delivery failed'}"
                ),
            )

        # No ACK within the grace: the broker RECORDED the message and its retry loop
        # is still driving delivery. This is NOT a confirmed send — report 202 pending
        # so the caller can tell it is in flight, not delivered (INV-7).
        if not isinstance(delivery, dict) or delivery.get("type") == "user_delivery_pending":
            return JSONResponse(
                status_code=status.HTTP_202_ACCEPTED,
                content={
                    "status": "pending",
                    "session_id": str(session_id),
                    "request_id": req_id,
                    "sender": sender,
                    "delivery": "pending",
                },
            )

        # Transport accepted the message (delivered, or delivered-but-blocked on an open
        # question). 200 + delivery="delivered" is the only success contract.
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={
                "status": "delivered",
                "session_id": str(session_id),
                "request_id": req_id,
                "sender": sender,
                "delivery": str(delivery.get("status") or "delivered"),
            },
        )

    @router.post(
        "/sessions/{session_id}/messages/relayed",
        tags=["Sessions"],
        responses={
            403: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            502: {"model": ErrorResponse},
        },
    )
    async def relay_session_message(
        request: Request,
        data: RelayedSessionMessage,
        session_id: UUID = Path(description="The session the message is for"),
    ) -> Response:
        """Deliver a session-to-session message relayed from another Guild node.

        The sender's home node has verified the sender's session credential and
        attests who it is; this node allows the message when the target belongs to the
        same owner (anything an owner owns is reachable, on any node), then delivers it
        as a peer message envelope like ``POST /sessions/{id}/messages``, with the same
        delivered / pending / failed answer. A session credential cannot call this route:
        a session sends from its own node, which relays.
        """
        principal = await extract_principal(request)
        if principal.token_use == FORGE_SESSION_TOKEN_USE:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="A session sends through POST /sessions/{id}/messages on its own node",
            )
        attested = data.sender
        req_id = data.request_id or str(uuid4())
        unfit: SenderError | None = None
        try:
            sender = session_sender(
                session_id=str(attested.session_id),
                name=attested.session_name,
                host=attested.instance_name,
                relayed=True,
            )
        except SenderError as exc:
            unfit = exc
            sender = session_sender(session_id=str(attested.session_id), name="", host="")
        target = await _looked_up(
            MessageEntry(session_id, sender, "relay", req_id), forge.get_session(session_id)
        )
        refusal = None if target is None else relay_refusal(attested, target)
        if target is None:
            await _log_refusal(session_id, sender, "relay", req_id, status.HTTP_404_NOT_FOUND)
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )
        if refusal is not None:
            await _log_refusal(session_id, sender, "relay", req_id, status.HTTP_403_FORBIDDEN)
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=refusal)
        if unfit is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(unfit)
            ) from unfit
        logger.info(
            "Relayed message from session %s on %s to %s",
            _sanitize_log(attested.session_id),
            _sanitize_log(attested.instance_name),
            _sanitize_log(session_id),
        )
        return await _deliver_session_message(
            request,
            principal,
            session_id,
            content=data.content,
            req_id=req_id,
            sender=sender,
            sender_proof="relay",
            peer_frame=_peer_frame(
                PeerAddress(
                    kind=PeerKind.SESSION,
                    id=str(attested.session_id),
                    name=attested.session_name,
                    node=attested.instance_name,
                ),
                data.content,
                req_id,
                {"in_reply_to": data.in_reply_to, "urgent": data.urgent, "peer": data.peer},
            ),
        )

    @router.get(
        "/sessions/{session_id}/conversation",
        dependencies=[Depends(require_scope(FORGE_SESSION_READ_SCOPE))],
        tags=["Sessions"],
        responses={
            404: {"model": ErrorResponse},
            502: {"model": ErrorResponse},
        },
    )
    async def get_conversation(
        request: Request,
        response: Response,
        session_id: UUID = Path(description="Unique session identifier"),
        detail: str = Query(
            "full",
            description=(
                "'shallow' elides heavy tool_result content to lazy-load "
                "placeholders; fetch a full result via "
                "/sessions/{id}/tool-result/{tool_use_id}. 'voice' (LEX-1677) returns "
                "only the newest `limit` turns' user/agent text as messages "
                "{role, text, created_at, turn_id}, read from the end of the source."
            ),
        ),
        limit: int = Query(
            0,
            ge=0,
            description="Window to the last N turns (0 = all). The response carries total_turns "
            "+ window_offset; fetch older turns with `before`.",
        ),
        before: int = Query(
            0,
            ge=0,
            description="Skip N turns from the end before applying `limit` (Show-earlier paging).",
        ),
        after: int = Query(
            -1,
            ge=-1,
            description=(
                "P2 incremental fetch (2026-07-12): return only turns with ABSOLUTE index > "
                "`after` (-1 = disabled). Sessions are append-only, so a client that cached the "
                "settled prefix asks for `after=<lastCachedIndex>` and pays only for new turns. "
                "Takes precedence over limit/before; window_offset = after+1 keeps absolute "
                "indices derivable."
            ),
        ),
        max_bytes: int = Query(
            0,
            ge=0,
            description="Optional recent-activity byte budget; 0 returns the complete page. "
            "The budget only drops older WHOLE turns: every returned turn is complete. A single "
            "turn larger than the budget is returned whole, or paged by part ranges with "
            "`part_paging=1` (LEX-1937).",
        ),
        after_id: str | None = Query(
            None,
            description=(
                "Seam identity echo for `after` (2026-07-12): the id the client holds for the "
                "turn AT index `after`. If the server's turn at that index has a different id, "
                "the client's cached index space no longer matches (transcript re-segmented or "
                "rewritten) — the response then carries empty turns with window_offset=-1, which "
                "the client's seam guard rejects, triggering a clean windowed refetch instead of "
                "appending re-served turns as phantom messages."
            ),
        ),
        history_protocol: int = Query(0),
        cursor: str | None = Query(None),
        turn_id: str | None = Query(None),
        part_paging: bool = Query(
            False,
            description=(
                "history_protocol=2 only (LEX-1937): page WITHIN a turn larger than the byte "
                "budget instead of returning it whole. Such a page holds one turn whose "
                "`part_window` {offset, end, total} names the complete parts it carries; its "
                "`older_cursor` continues with the turn's preceding parts. `content` rides "
                "only the fragment that holds the turn's last part."
            ),
        ),
        tail: int = Query(
            0,
            ge=0,
            description=(
                "LEX-1345: return only the newest N turns, read from the end of the source "
                "(0 = disabled). A running session's broker builds just that page, and a "
                "stopped session's durable-log rebuild reads only the log tail. The response "
                "echoes `tail`; it is not a paging window (no cursors or window_offset), and "
                "`total_turns` is present only when the source counted the whole transcript. "
                "Overrides `history_protocol` and `limit` (send `history_protocol=2&limit=N` "
                "too so a server without `tail` answers with its recent page); cannot be "
                "combined with `cursor`, `before`, `after`, `after_id` or `turn_id`."
            ),
        ),
        since_turn: str | None = Query(
            None,
            description=(
                "detail=voice only: return only messages after this turn id. "
                "`since_turn_found: false` means the turn is older than the page read, "
                "so messages between it and the page may be missing."
            ),
        ),
    ) -> dict:
        """Return conversation history from a live session or stopped-session workspace.

        When ``detail=shallow`` the heavy ``tool_result`` payloads are elided to
        placeholders on BOTH the live-pod path (the broker elides at the source)
        and the durable-log rebuild fallback (elided here), so the shape is
        identical regardless of which path served the transcript.
        """
        if detail == VOICE_DETAIL:
            if tail or cursor or before or after >= 0 or after_id or turn_id:
                raise HTTPException(400, "detail=voice cannot be combined with paging parameters")
            if history_protocol or max_bytes:
                raise HTTPException(400, "detail=voice takes only limit and since_turn")
            if not 1 <= limit <= history_max_turns:
                raise HTTPException(
                    422,
                    f"detail=voice needs limit between 1 and {history_max_turns} "
                    "(conversation_recent_max_turns)",
                )
            started = time.perf_counter()
            page = await get_conversation(
                request,
                response,
                session_id,
                detail=SHALLOW_DETAIL,
                limit=0,
                before=0,
                after=-1,
                max_bytes=0,
                after_id=None,
                history_protocol=0,
                cursor=None,
                turn_id=None,
                part_paging=False,
                tail=limit,
                since_turn=None,
            )
            out = voice_page(page, session_id=str(session_id), limit=limit, since_turn=since_turn)
            response.headers[FORGE_READ_MS_HEADER] = _read_ms(started)
            return out
        if since_turn is not None:
            raise HTTPException(400, "since_turn requires detail=voice")
        if tail and (cursor or before or after >= 0 or after_id or turn_id):
            raise HTTPException(400, "tail cannot be combined with paging parameters")
        if tail:
            # `tail` wins over a protocol-2 recent-page request sent alongside it: a client
            # adds `history_protocol=2&limit=N` so a server without `tail` still answers
            # with its (fast) recent page instead of the whole transcript.
            history_protocol = 0
            limit = 0
        if cursor and history_protocol != 2:
            raise HTTPException(400, "cursor requires history_protocol=2")
        if part_paging and history_protocol != 2:
            raise HTTPException(400, "part_paging requires history_protocol=2")
        if history_protocol == 2 and (before or after >= 0 or after_id or turn_id):
            raise HTTPException(
                400, "Protocol2 cursors cannot be mixed with legacy seek parameters"
            )
        if history_protocol == 2:
            limit = min(limit or history_max_turns, history_max_turns)
            max_bytes = min(max_bytes or history_max_bytes, history_max_bytes)
        shallow = detail == SHALLOW_DETAIL
        # A protocol-2 page elides its turns whatever `detail` says (prepare_history_page).
        elided_page = shallow or history_protocol == 2
        timings: dict[str, float] = {}

        def _maybe_elide(payload: dict, fetch_ms: float | None = None) -> dict:
            """WINDOW (when limit>0) + elide (when shallow) + attach a server-side perf summary.

            Windowing slices the turns to the LAST `limit` (skipping `before` from the end for
            Show-earlier paging) and reports `total_turns` + `window_offset` so the client can show
            "N earlier" and page older — this is the big TRANSIT win (a 1.7MB/82-turn open becomes
            ~300KB/15 turns). The perf `_prep` block + `[perf]` log make prep-vs-transit visible."""
            if not isinstance(payload, dict) or not isinstance(payload.get("turns"), list):
                return payload
            if tail:
                return _tail_page(payload, fetch_ms)
            all_turns = payload["turns"]
            if turn_id is not None:
                turn = resolve_timeline_turn(all_turns, turn_id)
                if turn is None:
                    raise HTTPException(404, "History item no longer exists in this projection")
                return {
                    "turn": json_text_safe(elide_turn(turn) if shallow else turn),
                    "projection_revision": payload.get("projection_revision")
                    or projection_revision(all_turns),
                }
            if history_protocol == 2:
                if payload.get("history_protocol") == 2:
                    # The gateway applied the cursor to the COMPLETE projection.
                    # Re-slicing this page would corrupt offsets/fingerprints.
                    return payload
                try:
                    return prepare_history_page(
                        {
                            **payload,
                            "head_seq": payload.get("head_seq"),
                            "history_source": "legacy_gateway"
                            if fetch_ms is not None
                            else "archive",
                        },
                        session_id=str(session_id),
                        max_turns=limit,
                        max_bytes=max_bytes,
                        cursor=cursor,
                        part_paging=part_paging,
                    )
                except InvalidHistoryCursorError as exc:
                    raise HTTPException(
                        409,
                        {
                            "code": "history_cursor_invalid",
                            "recovery": "recent",
                            "history_protocol": 2,
                        },
                    ) from exc
                except ConversationSnapshotTooLargeError as exc:
                    raise HTTPException(
                        413, {"code": "history_page_too_large", "recovery": "retry"}
                    ) from exc
                except ValueError as exc:
                    raise HTTPException(400, "Malformed history cursor") from exc
            # Compute over the complete prefix BEFORE pagination/shallow elision.
            payload = {
                **payload,
                "projection_revision": projection_revision(all_turns),
            }
            total = len(all_turns)
            if after >= 0:
                # P2 incremental window: everything past the client's cached prefix. An `after`
                # at/beyond the end returns an empty list with the true total — the no-op poll.
                start = min(after + 1, total)
                turns = all_turns[start:]
                window_offset = start
                if after_id and after < total:
                    anchor = all_turns[after]
                    anchor_id = (
                        str(anchor.get("id") or "").strip() if isinstance(anchor, dict) else ""
                    )
                    if anchor_id and anchor_id != after_id:
                        # Seam identity mismatch: the turn at the client's cached seam is not
                        # the turn the client cached (re-segmentation / rewrite). Return an
                        # explicitly-invalid window; the client's `window_offset == seam`
                        # guard rejects it and falls back to a clean windowed refetch.
                        logger.info(
                            "[seam] after_id mismatch session=%s after=%d held=%s server=%s",
                            _sanitize_log(session_id),
                            int(after),
                            _sanitize_log(after_id),
                            _sanitize_log(anchor_id),
                        )
                        turns = []
                        window_offset = -1
            elif limit > 0:
                end = max(0, total - before)
                start = max(0, end - limit)
                turns = all_turns[start:end]
                window_offset = start  # older turns available before this window
            else:
                turns = all_turns
                window_offset = 0
            turns = json_text_safe(turns)
            reelide_ms = 0.0
            if shallow:
                t = time.perf_counter()
                turns = elide_turns(turns)
                reelide_ms = (time.perf_counter() - t) * 1000.0
            prep = dict(payload.get("_prep") or {})
            prep.update(timings)
            if fetch_ms is not None:
                prep["volundr_fetch_ms"] = round(fetch_ms, 1)
            prep["volundr_reelide_ms"] = round(reelide_ms, 1)
            out = {
                **payload,
                "turns": turns,
                "total_turns": total,
                "window_offset": window_offset,
                "_prep": prep,
            }
            if max_bytes and turns and window_offset >= 0:
                out = prepare_recent_snapshot(out, max_bytes=max_bytes, max_turns=len(turns))
            logger.info(
                "[perf] conversation session=%s shallow=%s fetch=%sms reelide=%.1fms "
                "broker_build=%sms broker_elide=%sms turns=%s",
                _sanitize_log(session_id),
                shallow,
                (f"{fetch_ms:.1f}" if fetch_ms is not None else "-"),
                reelide_ms,
                prep.get("build_ms", "-"),
                prep.get("elide_ms", "-"),
                prep.get("turns", len(out.get("turns", []))),
            )
            return out

        def _tail_page(payload: dict, fetch_ms: float | None) -> dict:
            """The newest ``tail`` turns of any source, with its paging metadata dropped.

            A protocol-2 broker page is already the window (its ``total_turns`` counts the
            whole live transcript); any other source is sliced here. A durable tail rebuild
            (``history_tail``) never counted the turns before its window, so it reports no
            total."""
            windowed = payload.get("history_protocol") == 2
            source_turns = payload["turns"]
            total = payload.get("total_turns") if windowed else len(source_turns)
            if payload.get("history_tail"):
                total = None
            turns = json_text_safe(source_turns[-tail:])
            if shallow:
                turns = elide_turns(turns)
            prep = dict(payload.get("_prep") or {})
            prep.update(timings)
            if fetch_ms is not None:
                prep["volundr_fetch_ms"] = round(fetch_ms, 1)
            out = {key: value for key, value in payload.items() if key not in _TAIL_DROPPED_KEYS}
            out.update(turns=turns, tail=tail, _prep=prep)
            if total is not None:
                out["total_turns"] = total
            logger.info(
                "[perf] conversation tail session=%s tail=%s windowed=%s fetch=%sms turns=%d",
                _sanitize_log(session_id),
                _sanitize_log(tail),
                _sanitize_log(windowed),
                (f"{fetch_ms:.1f}" if fetch_ms is not None else "-"),
                len(turns),
            )
            return out

        t_sess = time.perf_counter()
        session = await forge.get_session(session_id)
        timings["session_lookup_ms"] = round((time.perf_counter() - t_sess) * 1000.0, 1)
        if session is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )

        principal = await _optional_principal(request)
        await _ensure_transcript_access(session, principal)

        # The answer of a broker whose turns are incomplete: the log's turns are served with
        # the live state it reports.
        incomplete_live: dict | None = None
        # The broker's answer when it holds no turns, kept while the durable rebuild is tried.
        empty_live: tuple[dict, float] | None = None
        try:
            if session.chat_endpoint:
                t_tgt = time.perf_counter()
                live_session, base_url = await forge.get_session_proxy_target(session_id)
                timings["proxy_target_ms"] = round((time.perf_counter() - t_tgt) * 1000.0, 1)

                headers = {}
                auth = request.headers.get("authorization")
                if auth:
                    headers["Authorization"] = auth

                t_fetch = time.perf_counter()
                vouched = vouched_session(request) is not None
                proxy_url, routing_headers = await _broker_request(
                    live_session, base_url, "api", "conversation", "history", in_cluster=vouched
                )
                if vouched:
                    routing_headers[ROOM_ROLE_HEADER] = "owner"
                headers.update(routing_headers)
                # WEDGE GRACE (2026-07-12): a huge session's broker can stall for seconds
                # mid-append (it synchronously rewrites its whole conversation snapshot — a
                # 496MB file on lexi-frontend-presentation), and a 10s read timeout here sent
                # the client to the durable fallback, flipping the served turn space under a
                # cached client. Give a busy-but-alive broker 20s to answer; a DEAD pod still
                # fails fast (3s connect).
                params: dict[str, str | int] = {"detail": detail}
                if tail:
                    # The broker builds only the recent page (it caps the turn count at its
                    # own recent window). An older broker ignores these and answers with the
                    # whole transcript, which `_tail_page` slices.
                    params.update(
                        history_protocol=2,
                        limit=min(tail, history_max_turns),
                        max_bytes=history_max_bytes,
                    )
                if history_protocol == 2:
                    params.update(history_protocol=2, limit=limit, max_bytes=max_bytes)
                    if part_paging:
                        params["part_paging"] = 1
                    if cursor:
                        params["cursor"] = cursor
                if turn_id is not None:
                    params["turn_id"] = turn_id
                refused: HTTPException | None = None
                async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=3.0)) as client:
                    response = await client.get(
                        proxy_url,
                        headers=headers,
                        params=params,
                    )
                    if cursor and response.status_code == status.HTTP_409_CONFLICT:
                        # The broker does not know this cursor. It is the durable log's when
                        # the log serves this session's first page, so ask for that page: the
                        # source it picks is the one that answers the cursor.
                        refused = _broker_history_error(response)
                        del params["cursor"]
                        response = await client.get(proxy_url, headers=headers, params=params)
                        if response.status_code != 200:
                            raise refused
                    if history_protocol == 2 and response.status_code != 200:
                        unavailable = response.headers.get(BROKER_UNAVAILABLE_HEADER)
                        if unavailable and not cursor:
                            # The broker is not serving (starting, restarting, gone): a
                            # first page keeps no turn space yet, so the durable log
                            # serves it, as it does an unpaged read.
                            raise _BrokerNotServingError(unavailable)
                        if unavailable:
                            # A cursor belongs to the broker's turn space: no other
                            # source may answer it. Typed, so the client retries.
                            raise HTTPException(
                                status.HTTP_503_SERVICE_UNAVAILABLE,
                                {"code": "history_busy", "recovery": "retry"},
                                headers={"Retry-After": "1"},
                            )
                        # A typed stale/busy response must not silently select a
                        # different history source and pretend its cursor worked.
                        raise _broker_history_error(response)
                    response.raise_for_status()
                    live = response.json()
                    # Broker round-trip: build + (source) elide + serialize + localhost transfer +
                    # JSON parse. For an old broker that ignores `detail` this is the FULL payload.
                    fetch_ms = (time.perf_counter() - t_fetch) * 1000.0
                    if isinstance(live, dict) and live.get("history_incomplete"):
                        # The broker restarted without rebuilding its conversation from the
                        # durable log, so its turns are only what it saw since. The durable
                        # log is the whole history: every client is served that one.
                        incomplete_live = live
                        raise BrokerHistoryIncompleteError(
                            "the session's broker restarted without its full history"
                        )
                    if isinstance(live, dict) and (
                        _live_transcript_is_renderable(live)
                        or live.get("history_protocol") == 2
                        or (turn_id is not None and live.get("turns"))
                    ):
                        # FAULT C: a resumed/restarted broker can be desynced from
                        # the durable log and serve FEWER turns than the durable
                        # rebuild (partial history for a running session). Only when
                        # the live body has NO in_progress/streaming turn do we
                        # compare turn counts and prefer the durable rebuild iff it
                        # has STRICTLY MORE turns. We gate PRIMARILY on the actual
                        # turn payload (last turn `in_progress` /
                        # `metadata.status == 'in_progress'`) — the broker's
                        # is_active / last_activity buffer flags are NOT a reliable
                        # proxy: a tool_use-only assistant block (the entire
                        # tool-execution window) leaves those flags empty while the
                        # body still carries the live in_progress turn, so the proxy
                        # alone would wrongly run reconciliation and could drop it.
                        # We ALSO keep the streaming-flag guard so a body that
                        # signals active streaming is never reconciled.
                        is_streaming = bool(
                            isinstance(live, dict)
                            and (live.get("is_active") or (live.get("last_activity") or ""))
                        )
                        if not (
                            is_streaming or _live_body_runs_a_turn(live) or turn_id is not None
                        ):
                            live_turns = live.get("turns") if isinstance(live, dict) else None
                            live_count = len(live_turns) if isinstance(live_turns, list) else 0
                            if live.get("history_protocol") == 2:
                                live_count = live["total_turns"]
                            # CHEAP GATE + OPTIMISTIC OPEN: detecting a desync (broker serving
                            # fewer turns than the durable log) needs the durable turn count, but
                            # rebuilding the whole transcript for it is ~4s on a big session. Cache
                            # the count keyed on MAX(seq): a warm hit answers instantly; a COLD miss
                            # serves the live body NOW and warms the count in the BACKGROUND, so the
                            # open never blocks on the rebuild. A real desync (rare; only after a
                            # broker resume) self-heals on the next reconcile poll once warm.
                            sid_str = str(session_id)
                            seq = await forge.durable_latest_seq(session_id)
                            cached = _DURABLE_COUNT_CACHE.get(sid_str)
                            warm = cached is not None and seq > 0 and cached[0] == seq
                            durable_count = cached[1] if warm and cached else None
                            durable_tail = cached[2] if warm and cached else None
                            live_tail = (
                                live.get("history_settled_tail_id")
                                if live.get("history_protocol") == 2
                                else _last_settled_turn_id(live_turns)
                            )
                            if durable_count is None:
                                # COLD: serve live immediately; warm the count off the request path.
                                timings["fault_c_optimistic"] = 1.0
                                if seq > 0 and sid_str not in _DURABLE_WARMING:
                                    _DURABLE_WARMING.add(sid_str)
                                    asyncio.create_task(
                                        _warm_durable_count(forge, session_id, seq, sid_str)
                                    )
                            elif (
                                durable_count > live_count
                                and durable_tail != live_tail
                                and _FAULT_C_CLEARED.get(sid_str) != (durable_tail, live_tail)
                            ):
                                # WARM + desync: rebuild to return the fuller durable body (rare).
                                #
                                # TAIL-ID GATE (2026-07-12, the flip-flop fix): a higher durable
                                # count alone is NOT a desync. The rebuild can legitimately SEGMENT
                                # the same content into more turns than the live body (verified:
                                # `present_file` deliveries were durable-only standalone turns, 31
                                # vs 25 on the same session) — preferring durable then FLIPS the
                                # served index space on every idle↔active transition, which a
                                # windowed client renders as a full reshuffle and an incremental
                                # (`after=`) client renders as PHANTOM re-appended turns. A broker
                                # that is genuinely BEHIND (resumed from a stale snapshot, crashed
                                # tail) ends on a DIFFERENT last settled turn — so only a tail-id
                                # mismatch, not a count surplus, selects the durable body.
                                t_dur = time.perf_counter()
                                try:
                                    durable = await (
                                        durable_transcripts.shallow(forge, session_id)
                                        if elided_page
                                        else durable_transcripts.full(forge, session_id)
                                    )
                                except (RuntimeError, ValueError):
                                    durable = None
                                timings["fault_c_rebuild_ms"] = round(
                                    (time.perf_counter() - t_dur) * 1000.0, 1
                                )
                                durable_turns = (
                                    durable.get("turns") if isinstance(durable, dict) else None
                                )
                                rebuilt = (
                                    len(durable_turns) if isinstance(durable_turns, list) else 0
                                )
                                rebuilt_tail = _last_settled_turn_id(durable_turns)
                                _durable_count_cache_put(sid_str, seq, rebuilt, rebuilt_tail)
                                if (
                                    durable is not None
                                    and rebuilt > live_count
                                    and rebuilt_tail != live_tail
                                ):
                                    logger.info(
                                        "Live conversation for session %s is short "
                                        "(%d turns, tail=%s) vs durable rebuild "
                                        "(%d turns, tail=%s); preferring durable "
                                        "(FAULT C desync)",
                                        _sanitize_log(session_id),
                                        live_count,
                                        _sanitize_log(live_tail),
                                        rebuilt,
                                        _sanitize_log(rebuilt_tail),
                                    )
                                    return _maybe_elide(_durable_transcript(durable, live))
                                if durable is not None:
                                    # The rebuild says the live body is not behind: do not
                                    # rebuild again for this pair of tails.
                                    _fault_c_cleared_put(sid_str, (durable_tail, live_tail))
                            else:
                                # Warm + live complete (durable not ahead, or same settled
                                # tail = segmentation-only difference) — no rebuild, serve live.
                                timings["fault_c_cached"] = 1.0
                        if refused is not None:
                            raise refused  # the broker's own history, and a stale cursor
                        # A freshly-restarted broker already elided at the source;
                        # re-eliding here is idempotent (placeholders have no
                        # content) and lets a long-running broker that predates
                        # this code serve shallow without a disruptive restart.
                        return _maybe_elide(live, fetch_ms=fetch_ms)
                    # BUG-2: an alive-but-empty / seed-only pod (e.g. a tmux session whose
                    # WS crashed mid-turn) returns HTTP 200 with nothing renderable. Don't
                    # short-circuit on it — fall through to the durable-log rebuild below.
                    logger.info(
                        "Live conversation for session %s is empty/seed-only; "
                        "falling through to durable-log rebuild",
                        _sanitize_log(session_id),
                    )
                    if isinstance(live, dict) and live.get("turns") == []:
                        empty_live = (live, fetch_ms)
        except (
            ValueError,
            httpx.HTTPStatusError,
            httpx.RequestError,
            _BrokerNotServingError,
        ) as e:
            logger.info(
                "Falling back to workspace transcript for session %s: %s",
                _sanitize_log(session_id),
                _sanitize_log(e),
            )

        try:
            # tail=N reads only the end of the log (bounded windows), so it is not cached.
            if tail:
                durable = await forge.get_transcript(session_id, tail_turns=tail)
                return _maybe_elide(_durable_transcript(durable, incomplete_live))
            # Reads that answer elided turns (every client poll) come from the incremental
            # shallow fold, never from a rebuild of the whole log. Full reads share one rebuild.
            if elided_page and turn_id is None:
                durable = await durable_transcripts.shallow(forge, session_id)
            else:
                durable = await durable_transcripts.full(forge, session_id)
            return _maybe_elide(_durable_transcript(durable, incomplete_live))
        except RuntimeError as e:
            fallback = _fallback_workspace_transcript(session)
            if fallback is not None:
                return _maybe_elide(fallback)
            if isinstance(e, SessionArchiveNotAvailableError) and empty_live is not None:
                # The broker holds no turns and no durable source holds anything (a new
                # session, e.g. a VM session whose workspace lives in its guest): the
                # empty transcript is the answer, not an outage. A seed-only body with
                # nothing durable still closes with 503 — that user turn went unrecorded.
                logger.info(
                    "No durable transcript for session %s; serving the live broker's "
                    "empty transcript",
                    _sanitize_log(session_id),
                )
                return _maybe_elide(empty_live[0], fetch_ms=empty_live[1])
            if (
                isinstance(e, SessionArchiveNotAvailableError)
                and session.status == SessionStatus.CREATED
            ):
                # Never started, so no history is missing: a 503 here made clients retry forever.
                return _maybe_elide(
                    {"turns": [], "is_active": False, "last_activity": "", "head_seq": 0}
                )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=str(e) or "Session archive service not available",
            ) from None
        except ValueError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(e),
            )

    @router.get(
        "/sessions/{session_id}/attachments",
        dependencies=[Depends(require_scope(FORGE_SESSION_READ_SCOPE))],
        tags=["Sessions"],
        responses={
            400: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
    )
    async def get_session_attachments(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
        kind: str | None = Query(None, description="'document' or 'image'; omit for both"),
    ) -> dict:
        """Every document and image the session delivered, whole session, no paging.

        Built from the same durable rebuild the conversation route falls back to, cached
        on the event log's head seq: one rebuild on a cold session, a dictionary hit
        afterwards. Ordered by turn then block; identity is ``tool_use_id``.
        """
        if kind is not None and kind not in ATTACHMENT_KINDS:
            raise HTTPException(400, "kind must be 'document' or 'image'")
        session = await forge.get_session(session_id)
        if session is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )
        await _ensure_transcript_access(session, await _optional_principal(request))
        started = time.perf_counter()
        try:
            index = await forge.get_attachments(session_id)
        except RuntimeError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=str(exc) or "Session archive service not available",
            ) from None
        items = filter_attachments(index["items"], kind)
        logger.info(
            "[perf] attachments session=%s kind=%s items=%d turns=%d ms=%.1f",
            _sanitize_log(session_id),
            _sanitize_log(kind or "all"),
            len(items),
            index.get("total_turns", 0),
            (time.perf_counter() - started) * 1000.0,
        )
        return {
            "session_id": index["session_id"],
            "revision": index["revision"],
            "complete": index["complete"],
            "items": items,
        }

    @router.get(
        "/sessions/{session_id}/conversation/turns/{turn_id}",
        tags=["Sessions"],
        dependencies=[Depends(require_scope(FORGE_SESSION_READ_SCOPE))],
    )
    async def get_conversation_item(
        request: Request, response: Response, session_id: UUID, turn_id: str
    ) -> dict:
        """Explicit full-item expansion, never used for automatic history recovery.

        Also reports where the turn sits (``index`` of ``total_turns``) in the complete
        shallow listing, the same absolute index space the windowed read pages through, so
        a client can open the transcript at it (``after=index-1``). A live broker may answer
        the item request with only that turn, so the position is never taken from the item
        response itself. ``index`` is null when the turn is outside the current listing.
        """
        item = await get_conversation(
            request=request,
            response=response,
            session_id=session_id,
            detail="full",
            limit=0,
            before=0,
            after=-1,
            max_bytes=0,
            after_id=None,
            history_protocol=0,
            cursor=None,
            turn_id=turn_id,
            part_paging=False,
            tail=0,
            since_turn=None,
        )
        listing = await get_conversation(
            request=request,
            response=response,
            session_id=session_id,
            detail="shallow",
            limit=0,
            before=0,
            after=-1,
            max_bytes=0,
            after_id=None,
            history_protocol=0,
            cursor=None,
            turn_id=None,
            part_paging=False,
            tail=0,
            since_turn=None,
        )
        turns = listing.get("turns") if isinstance(listing, dict) else None
        turns = turns if isinstance(turns, list) else []
        resolved_id = item["turn"]["id"]
        index = next(
            (i for i, t in enumerate(turns) if isinstance(t, dict) and t.get("id") == resolved_id),
            None,
        )
        return {**item, "index": index, "total_turns": len(turns), "requested_turn_id": turn_id}

    if bookmark_service is not None:
        _register_bookmark_routes(
            router,
            bookmark_service,
            forge=forge,
            optional_principal=_optional_principal,
            get_conversation=get_conversation,
            dev_reader_allowed=bookmark_dev_reader_allowed,
        )

    async def _fetch_full_tool_result(
        request: Request,
        session: Session,
        session_id: UUID,
        tool_use_id: str,
    ) -> tuple[dict | None, list | None]:
        """Resolve one FULL tool_result block through three sources, in order:

        1. the live pod's per-id lazy-load endpoint (``api/conversation/tool-result/{id}``):
           new brokers only; a 200 short-circuits and returns ``(result, None)``;
        2. the live pod's FULL conversation-history (``api/conversation/history?detail=full``):
           the recovery path for an OLD broker that predates the per-id endpoint. An old
           broker ignores ``detail`` and serves every tool_result inline, so its history
           carries the large image results a durable rebuild can MISS. This is load-bearing:
           on the lexi-frontend-presentation session the per-id endpoint 404s and the durable
           rebuild misses 69/70 image ids, yet all are present full-base64 in the history;
        3. the durable-log rebuild (``forge.get_transcript``) -> workspace fallback: for
           stopped/seed-only sessions with no reachable pod.

        Returns ``(result, warm_turns)`` where ``result`` is the
        ``{tool_use_id, content, is_error}`` dict (or None when absent) and ``warm_turns`` is
        the turn list the caller's preview warm-pass should reuse: the live-history turns
        (source 2) or the rebuilt durable turns (source 3), whichever it fell through to. It
        is None ONLY when the per-id endpoint (source 1) answered directly (nothing to warm).
        """

        def _scan(turns: list) -> dict | None:
            # P1 input elision (2026-07-12): the response also carries the matching tool_use's
            # FULL ``input`` so an elided-input card can expand from the same lazy fetch. The
            # use and result blocks live in DIFFERENT turns (assistant emits the use; the
            # result rides the next user event), so collect both across the whole scan. An
            # input-only hit (tool still running, result not yet emitted) now answers 200 with
            # empty content instead of 404 — the expand shows the input immediately.
            found_result: dict | None = None
            found_input = None
            for turn in turns:
                parts = turn.get("parts") if isinstance(turn, dict) else None
                for block in parts or []:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "tool_use" and block.get("id") == tool_use_id:
                        candidate = block.get("input")
                        if candidate is not None and not is_elided_input(candidate):
                            found_input = candidate
                    elif (
                        block.get("type") == "tool_result"
                        and block.get("tool_use_id") == tool_use_id
                    ):
                        found_result = block
                if found_result is not None and found_input is not None:
                    break
            if found_result is None and found_input is None:
                return None
            out = {
                "tool_use_id": tool_use_id,
                "content": (found_result or {}).get("content", ""),
                "is_error": bool((found_result or {}).get("is_error", False)),
            }
            if found_input is not None:
                out["input"] = found_input
            return out

        # Live-history turns recovered from an old broker (source 2). Handed back as the warm-pass
        # source even when the specific id was not found there, since they are still a richer source
        # than the durable rebuild (which may be a rebuild-miss for big images).
        live_turns: list | None = None

        if session.chat_endpoint:
            try:
                live_session, base_url = await forge.get_session_proxy_target(session_id)
                headers = {}
                auth = request.headers.get("authorization")
                if auth:
                    headers["Authorization"] = auth
                tool_result_url, routing_headers = await _broker_request(
                    live_session, base_url, "api", "conversation", "tool-result", tool_use_id
                )
                headers.update(routing_headers)
                # Generous timeout: source 2 pulls the WHOLE inline transcript from an old
                # broker (tens of MB for an image-heavy session), which the tight 10s
                # conversation timeout can clip. Paid once per session (single-flight + warm).
                async with httpx.AsyncClient(timeout=45.0) as client:
                    # (1) Fast path: the per-id lazy-load endpoint (new brokers only).
                    response = await client.get(
                        tool_result_url,
                        headers=headers,
                    )
                    if response.status_code != status.HTTP_404_NOT_FOUND:
                        response.raise_for_status()
                        payload = response.json()
                        if isinstance(payload, dict):
                            return payload, None
                    if _broker_lacks_tool_result(response):
                        # The broker has the per-id endpoint and simply does not hold this
                        # result (a restart dropped it from memory). Its history cannot have
                        # it either: go to the durable log, never the whole live history.
                        raise _ToolResultNotLiveError(tool_use_id)
                    # (2) 404: an OLD broker that never had the per-id endpoint. Its FULL
                    # conversation-history still carries every tool_result inline (it ignores
                    # `detail`), and it is the ONLY live source for the large image results a
                    # durable rebuild misses. Scan it, and hand the turns back so the caller's
                    # warm-pass fills the whole session from this one fetch.
                    history_url, history_routing_headers = await _broker_request(
                        live_session, base_url, "api", "conversation", "history"
                    )
                    history_headers = {**headers, **history_routing_headers}
                    history = await client.get(
                        history_url, headers=history_headers, params={"detail": "full"}
                    )
                    if history.status_code != status.HTTP_404_NOT_FOUND:
                        history.raise_for_status()
                        body = history.json()
                        turns = body.get("turns") if isinstance(body, dict) else None
                        if isinstance(turns, list):
                            live_turns = turns
                            found = _scan(turns)
                            if found is not None:
                                return found, turns
            except _ToolResultNotLiveError:
                pass
            except (ValueError, httpx.HTTPStatusError, httpx.RequestError) as e:
                logger.info(
                    "Live tool-result fetch failed for session %s; trying durable log: %s",
                    _sanitize_log(session_id),
                    _sanitize_log(e),
                )

        # (3) The durable log: only the rows that hold this tool call, never a rebuild of the
        # whole transcript (hundreds of MB on a big session). A session with no event log
        # (seq 0: an archive or workspace transcript) still reads that stored transcript.
        if await forge.durable_latest_seq(session_id) > 0:
            turns = await forge.find_tool_turns(session_id, tool_use_id)
        else:
            try:
                transcript = await durable_transcripts.full(forge, session_id)
            except (RuntimeError, ValueError):
                transcript = _fallback_workspace_transcript(session) or {"turns": []}
            turns = transcript.get("turns", []) if isinstance(transcript, dict) else []
        found = _scan(turns)
        if found is not None:
            return found, turns
        # Not in the durable log either. Prefer the live-history turns for the warm-pass when we
        # have them (they carry the big inline images the durable rebuild dropped).
        if live_turns is not None:
            return None, live_turns
        return None, turns

    @router.get(
        "/sessions/{session_id}/tool-result/{tool_use_id}",
        tags=["Sessions"],
        responses={
            404: {"model": ErrorResponse},
            502: {"model": ErrorResponse},
        },
    )
    async def get_tool_result(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
        tool_use_id: str = Path(description="tool_use_id of the result to fetch"),
    ) -> dict:
        """Return one full tool_result block by tool_use_id.

        The lazy-load target for a shallow conversation: when a client expands an
        elided placeholder it fetches the full content here. Proxies the live
        session pod; falls back to scanning the durable transcript for
        stopped/seed-only sessions. 404 when the result is absent. Authorized like the
        conversation ("read", or "read_room" for the people in the session's room).
        """
        session = await forge.get_session(session_id)
        if session is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )
        await _ensure_transcript_access(session, await _optional_principal(request))
        found, _ = await _fetch_full_tool_result(request, session, session_id, tool_use_id)
        if found is not None:
            return found
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"tool_result not found: {tool_use_id}",
        )

    @router.get(
        "/sessions/{session_id}/tool-result/{tool_use_id}/preview",
        tags=["Sessions"],
        responses={
            404: {"model": ErrorResponse},
            501: {"model": ErrorResponse},
            502: {"model": ErrorResponse},
        },
    )
    async def get_tool_result_preview(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
        tool_use_id: str = Path(description="tool_use_id of the image result"),
        image_index: int = Query(default=0, ge=0, description="Image within a multi-image result"),
        max_edge: int | None = Query(
            default=None,
            description=(
                "Longest edge in pixels, within the host's tool_result_preview "
                "min_edge..max_edge (320-1600 by default). Omitted: default_edge (400)."
            ),
        ),
    ) -> Response:
        """Return a scaled-down JPEG preview of an image tool_result.

        ``?max_edge=`` asks for a larger or smaller preview; out of bounds is 422.
        ``X-Preview-Max-Edge`` names the bound served and ``X-Preview-Edge`` the
        JPEG's actual longest edge (smaller when the source image is). Each edge is
        cached separately. Every request, a cached one too, is authorized like the
        conversation ("read", or "read_room" for the people in the session's room).

        Generated on FIRST request (full envelope resolved via the same
        live-pod → durable-fallback chain as ``get_tool_result``, then
        Pillow-downscaled to a ~400px longest edge) and cached on disk keyed by
        tool_use_id — later connects serve it in milliseconds. When the miss was
        served by a durable-transcript rebuild, that one rebuild warms previews
        for EVERY image tool_result in the session. 404 when the result is
        absent or not an image (the client falls back to the full fetch);
        501 when Pillow is unavailable.
        """
        edge = preview_cache.max_edge if max_edge is None else max_edge
        if not preview_min_edge <= edge <= preview_edge_limit:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    f"max_edge must be between {preview_min_edge} and "
                    f"{preview_edge_limit} pixels (got {edge}); omit it for "
                    f"{preview_cache.max_edge}"
                ),
            )
        await _authorize_transcript_read(request, session_id)
        sid = str(session_id)
        # Keep existing first-image cache keys compatible with native clients.
        cache_key = tool_use_id if image_index == 0 else f"{tool_use_id}:image:{image_index}"

        def _jpeg_response(data: bytes) -> Response:
            return Response(
                content=data,
                media_type="image/jpeg",
                headers={
                    **_PREVIEW_RESPONSE_HEADERS,
                    PREVIEW_MAX_EDGE_HEADER: str(edge),
                    PREVIEW_EDGE_HEADER: str(_jpeg_longest_edge(data)),
                },
            )

        cached = preview_cache.get(sid, cache_key, edge)
        if cached is not None:
            return _jpeg_response(cached)
        if preview_cache.is_non_image(sid, cache_key):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"tool_result is not an image: {tool_use_id}",
            )

        session = await forge.get_session(session_id)
        if session is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )

        # Single-flight per session: the client fires 3-4 preview requests in
        # parallel, and each old-broker cache miss costs a multi-second durable
        # rebuild — the first holder pays it once (and warms the whole session);
        # the waiters wake into cache hits.
        async with preview_cache.session_lock(sid):
            cached = preview_cache.get(sid, cache_key, edge)
            if cached is not None:
                return _jpeg_response(cached)

            found, durable_turns = await _fetch_full_tool_result(
                request, session, session_id, tool_use_id
            )
            try:
                if durable_turns is not None:
                    # WARM PASS: reuse the single expensive durable rebuild for
                    # every image in the session (Pillow work off the event loop).
                    warmed = await asyncio.to_thread(
                        warm_previews_from_turns, preview_cache, sid, durable_turns
                    )
                    if warmed:
                        logger.info(
                            "Warmed %d tool-result preview(s) for session %s",
                            warmed,
                            _sanitize_log(session_id),
                        )
                    # The warm pass fills the default edge; another edge is
                    # generated below from the same rebuilt result.
                    cached = preview_cache.get(sid, cache_key, edge)
                    if cached is not None:
                        return _jpeg_response(cached)

                if found is None:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=f"tool_result not found: {tool_use_id}",
                    )

                try:
                    extracted = extract_image_bytes(found.get("content"), image_index=image_index)
                except ValueError:
                    logger.warning(
                        "Corrupt image base64 in tool_result %s (session %s)",
                        _sanitize_log(tool_use_id),
                        _sanitize_log(session_id),
                    )
                    extracted = None
                if extracted is None:
                    preview_cache.mark_non_image(sid, cache_key)
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=f"tool_result is not an image: {tool_use_id}",
                    )
                try:
                    jpeg = await asyncio.to_thread(
                        generate_preview_jpeg,
                        extracted[0],
                        max_edge=edge,
                    )
                except ValueError:
                    logger.warning(
                        "Undecodable image tool_result %s (session %s)",
                        _sanitize_log(tool_use_id),
                        _sanitize_log(session_id),
                    )
                    preview_cache.mark_non_image(sid, cache_key)
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=f"tool_result image is undecodable: {tool_use_id}",
                    ) from None
            except PreviewUnavailableError:
                raise HTTPException(
                    status_code=status.HTTP_501_NOT_IMPLEMENTED,
                    detail="Preview generation unavailable: Pillow is not installed",
                ) from None
            preview_cache.put(sid, cache_key, jpeg, edge)
            return _jpeg_response(jpeg)

    async def _native_controls_target(request: Request, session_id: UUID) -> tuple[Principal, str]:
        """Owner or admin of a live session; never a session credential (LEX-1936).

        Inspecting or dismissing another agent's terminal controls is the operator's
        decision, so a ``forge_session`` token is refused here even with grants (the
        routes are also absent from the session-token allow-list).
        """
        principal = await extract_principal(request)
        if principal.token_use == FORGE_SESSION_TOKEN_USE:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Native controls are handled by the session's owner, not by a session",
            )
        try:
            session, base_url = await forge.get_session_proxy_target(session_id)
        except LookupError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            ) from None
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Session {session_id} is not running",
            ) from None
        try:
            await forge.ensure_access(session, principal, "update")
        except SessionAccessDeniedError:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the session owner or an admin may handle its native controls",
            ) from None
        return principal, base_url

    async def _native_controls_call(
        request: Request,
        session_id: UUID,
        base_url: str,
        method: str,
        *parts: str,
        json_body: dict[str, Any] | None = None,
    ) -> Response:
        headers = {ROOM_ROLE_HEADER: "owner"}
        auth = request.headers.get("authorization")
        if auth:
            headers["Authorization"] = auth
        proxy_url, routing_headers = _http_proxy_target(
            _session_proxy_url(base_url, "api", "native-controls", *parts)
        )
        headers.update(routing_headers)
        try:
            async with httpx.AsyncClient(timeout=NATIVE_CONTROL_CALL_TIMEOUT_SECONDS) as client:
                response = await client.request(method, proxy_url, headers=headers, json=json_body)
        except httpx.RequestError as e:
            reconciled = await forge.reconcile_session(session_id)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Session {session_id} is no longer reachable; reconciled to "
                    f"{reconciled.status.value if reconciled else 'unknown'}: {e}"
                ),
            ) from e
        try:
            content = response.json()
        except ValueError:
            content = {"detail": response.text}
        return JSONResponse(status_code=response.status_code, content=content)

    @router.get(
        "/sessions/{session_id}/native-controls",
        tags=["Sessions"],
        responses={403: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
    )
    async def list_native_controls(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
    ) -> Response:
        """Open native-control cards of a live session: age and menu state (LEX-1936)."""
        _, base_url = await _native_controls_target(request, session_id)
        return await _native_controls_call(request, session_id, base_url, "GET")

    @router.post(
        "/sessions/{session_id}/native-controls/{request_id}/dismiss",
        tags=["Sessions"],
        responses={
            403: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
        },
    )
    async def dismiss_native_control(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
        request_id: str = Path(description="The native control card's request_id"),
    ) -> Response:
        """Dismiss a native-control card the automatic checks keep open (audited).

        Owner or admin only. The card closes for every client with
        ``dismiss_reason=dismissed_by_operator``. A question card whose menu is on screen
        is closed the CLI's way first: Esc (Cancel on the review page), then the card
        closes once the menu is gone, so the next message goes through. If Esc does not
        close the menu, the broker answers 409 and the card stays.
        """
        principal, base_url = await _native_controls_target(request, session_id)
        logger.warning(
            "AUDIT native control %s on session %s: dismissal requested by %s",
            _sanitize_log(request_id),
            session_id,
            _sanitize_log(principal.user_id),
        )
        return await _native_controls_call(
            request,
            session_id,
            base_url,
            "POST",
            request_id,
            "dismiss",
            json_body={"dismissed_by": principal.user_id},
        )

    @router.post(
        "/sessions/{session_id}/native-controls/reconcile",
        tags=["Sessions"],
        responses={
            403: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
        },
    )
    async def reconcile_native_questions(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
    ) -> Response:
        """Check a live session's open questions against its CLI session file now (LEX-1979).

        Owner or admin only. Closes each question the CLI answered, never showed, or no
        longer shows (audited, and pushed to every client); keeps one whose menu is on
        screen. Answers ``{checked, closed, kept}``; 409 when the transport keeps no
        session file or it cannot be read.
        """
        principal, base_url = await _native_controls_target(request, session_id)
        logger.warning(
            "AUDIT session %s: question reconcile requested by %s",
            session_id,
            _sanitize_log(principal.user_id),
        )
        return await _native_controls_call(request, session_id, base_url, "POST", "reconcile")

    @router.get(
        "/sessions/{session_id}/help/requests",
        tags=["Sessions"],
        responses={
            404: {"model": ErrorResponse},
            502: {"model": ErrorResponse},
        },
    )
    async def get_session_help_requests(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
    ) -> dict:
        """Return pending peer help requests (agent questions) for a live session."""
        session = await forge.get_session(session_id)
        if session is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )
        principal = await _optional_principal(request)
        try:
            await forge.ensure_access(session, principal, "read")
        except SessionAccessDeniedError:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied to session {session_id}",
            )
        if not session.chat_endpoint:
            return {"requests": []}
        try:
            live_session, base_url = await forge.get_session_proxy_target(session_id)
            headers = {}
            auth = request.headers.get("authorization")
            if auth:
                headers["Authorization"] = auth
            proxy_url, routing_headers = await _broker_request(
                live_session, base_url, "api", "help", "requests"
            )
            headers.update(routing_headers)
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(proxy_url, headers=headers)
                response.raise_for_status()
                return response.json()
        except httpx.HTTPStatusError as e:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Failed to fetch help requests from session pod: {e}",
            )
        except (ValueError, httpx.RequestError):
            return {"requests": []}

    @router.post(
        "/sessions/{session_id}/help/requests/{request_id}/answer",
        tags=["Sessions"],
        responses={
            400: {"model": ErrorResponse},
            403: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            502: {"model": ErrorResponse},
        },
    )
    async def answer_session_help_request(
        request: Request,
        body: HelpAnswerRequest,
        session_id: UUID = Path(description="Unique session identifier"),
        request_id: str = Path(description="Help request identifier"),
    ) -> dict:
        """Answer a pending peer help request in a live session."""
        principal = await extract_principal(request)
        try:
            session, base_url = await forge.get_session_proxy_target(session_id)
        except LookupError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session {session_id} has no active endpoint",
            )
        if session.owner_id and session.owner_id != principal.user_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to answer help requests for this session",
            )

        headers = {}
        auth = request.headers.get("authorization")
        if auth:
            headers["Authorization"] = auth
        try:
            proxy_url, routing_headers = await _broker_request(
                session, base_url, "api", "help", "requests", request_id, "answer"
            )
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session {session_id} has no active endpoint",
            )
        try:
            headers.update(routing_headers)
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.post(
                    proxy_url,
                    headers=headers,
                    json=body.model_dump(),
                )
                response.raise_for_status()
                return response.json()
        except httpx.HTTPStatusError as e:
            raise HTTPException(status_code=e.response.status_code, detail=e.response.text[:500])
        except httpx.RequestError as e:
            reconciled = await forge.reconcile_session(session_id)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Session {session_id} is no longer reachable; "
                    f"reconciled to {reconciled.status.value if reconciled else 'unknown'}. "
                    f"Help request not answered: {e}"
                ),
            )

    @router.get(
        "/sessions/{session_id}/transcript",
        dependencies=[Depends(require_scope(FORGE_SESSION_READ_SCOPE))],
        tags=["Sessions"],
        responses={
            404: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
    )
    async def get_session_transcript(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
    ) -> dict:
        """Return the persisted session transcript directly from workspace storage."""
        await _authorize_transcript_read(request, session_id)
        try:
            return _durable_transcript(await durable_transcripts.full(forge, session_id))
        except LookupError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )
        except SessionArchiveNotAvailableError as e:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(e),
            )
        except RuntimeError as e:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=str(e),
            )

    @router.get(
        "/sessions/{session_id}/transcript/download",
        dependencies=[Depends(require_scope(FORGE_SESSION_READ_SCOPE))],
        tags=["Sessions"],
        responses={
            400: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
    )
    async def download_session_transcript(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
        format: str = Query(default="md", pattern="^(md|json)$"),
    ) -> FileResponse:
        """Download the persisted transcript as Markdown or JSON."""
        await _authorize_transcript_read(request, session_id)
        try:
            path = await forge.get_transcript_download_path(session_id, format)
        except LookupError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )
        except SessionArchiveNotAvailableError as e:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(e),
            )
        except ValueError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(e),
            )
        except RuntimeError as e:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=str(e),
            )

        media_type = "text/markdown; charset=utf-8" if format == "md" else "application/json"
        filename = f"session-{session_id}-transcript.{format}"
        expected_artifact = f"transcript.{format}"
        if path.name != expected_artifact:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Resolved transcript artifact has an unexpected name",
            )
        download_root = os.path.realpath(os.path.abspath(os.fspath(path.parent)))
        checked_path = os.path.realpath(os.path.abspath(os.fspath(path)), strict=True)
        download_prefix = download_root.rstrip(os.sep) + os.sep
        if checked_path == download_root:
            safe_download_path = download_root
        elif checked_path.startswith(download_prefix):
            safe_download_path = checked_path
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Resolved transcript artifact escapes its archive directory",
            )
        return FileResponse(safe_download_path, media_type=media_type, filename=filename)

    @router.get(
        "/sessions/{session_id}/archive",
        tags=["Sessions"],
        responses={
            404: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
    )
    async def get_session_archive_manifest(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
    ) -> dict:
        """Return the workspace-backed archive manifest for a session."""
        await authorize_session(request, session_service, session_id, "read")
        try:
            return await forge.get_archive_manifest(session_id)
        except LookupError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )
        except SessionArchiveNotAvailableError as e:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(e),
            )
        except RuntimeError as e:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=str(e),
            )

    # --- Chronicle ingestion from broker ---

    @router.post(
        "/sessions/{session_id}/chronicle",
        response_model=ChronicleResponse,
        status_code=status.HTTP_201_CREATED,
        responses={
            401: {"model": ErrorResponse},
            403: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        tags=["Chronicles"],
    )
    async def report_chronicle(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
        data: BrokerChronicleReport = ...,
    ) -> ChronicleResponse:
        """Ingest chronicle data reported by the Skuld broker at shutdown.

        Creates a new DRAFT chronicle or enriches an existing one.
        Mirrors the ``/sessions/{id}/usage`` pattern for token reporting.
        The caller must be allowed ``report_chronicle`` on the session's history.
        """
        principal = await _optional_principal(request)
        with _chronicle_errors():
            chronicle = await forge.create_or_update_chronicle_from_broker(
                session_id=session_id,
                principal=principal,
                summary=data.summary,
                key_changes=data.key_changes,
                unfinished_work=data.unfinished_work,
                duration_seconds=data.duration_seconds,
            )
        return ChronicleResponse.from_chronicle(chronicle)

    # --- Chronicle endpoints ---
    #
    # Chronicles are scoped like GET /sessions: a caller sees its own history,
    # or its tenant's as a tenant admin. History outside that scope is 404;
    # history the caller sees but may not change is 403.

    @router.get(
        "/chronicles",
        response_model=list[ChronicleResponse],
        responses={401: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
        tags=["Chronicles"],
    )
    async def list_chronicles(
        request: Request,
        project: str | None = Query(
            default=None,
            description="Filter by project name",
        ),
        repo: str | None = Query(
            default=None,
            description="Filter by repository URL",
        ),
        model_name: str | None = Query(
            default=None,
            description="Filter by LLM model name",
        ),
        tags: str | None = Query(
            default=None,
            description="Comma-separated tags to filter by",
        ),
        limit: int = Query(
            default=50,
            ge=1,
            le=200,
            description="Maximum number of results to return",
        ),
        offset: int = Query(
            default=0,
            ge=0,
            description="Number of results to skip for pagination",
        ),
    ) -> list[ChronicleResponse]:
        """List the chronicles the caller may read, with optional filters."""
        tag_list = [t.strip() for t in tags.split(",")] if tags else None
        principal = await _optional_principal(request)
        with _chronicle_errors():
            chronicles = await forge.list_chronicles(
                principal=principal,
                project=project,
                repo=repo,
                model=model_name,
                tags=tag_list,
                limit=limit,
                offset=offset,
            )
        return [ChronicleResponse.from_chronicle(c) for c in chronicles]

    @router.post(
        "/chronicles",
        response_model=ChronicleResponse,
        status_code=status.HTTP_201_CREATED,
        responses={
            401: {"model": ErrorResponse},
            403: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        tags=["Chronicles"],
    )
    async def create_chronicle(request: Request, data: ChronicleCreate) -> ChronicleResponse:
        """Create a chronicle from a session's current state."""
        principal = await _optional_principal(request)
        with _chronicle_errors():
            chronicle = await forge.create_chronicle(data.session_id, principal=principal)
        return ChronicleResponse.from_chronicle(chronicle)

    @router.get(
        "/chronicles/{chronicle_id}",
        response_model=ChronicleResponse,
        responses={
            401: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        tags=["Chronicles"],
    )
    async def get_chronicle(
        request: Request,
        chronicle_id: UUID = Path(description="Unique chronicle identifier"),
    ) -> ChronicleResponse:
        """Get a chronicle by ID."""
        principal = await _optional_principal(request)
        with _chronicle_errors():
            chronicle = await forge.get_chronicle(chronicle_id, principal=principal)
        if chronicle is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Chronicle not found: {chronicle_id}",
            )
        return ChronicleResponse.from_chronicle(chronicle)

    @router.patch(
        "/chronicles/{chronicle_id}",
        response_model=ChronicleResponse,
        responses={
            401: {"model": ErrorResponse},
            403: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        tags=["Chronicles"],
    )
    async def update_chronicle(
        request: Request,
        chronicle_id: UUID = Path(description="Unique chronicle identifier"),
        data: ChronicleUpdate = ...,
    ) -> ChronicleResponse:
        """Update a chronicle's mutable fields."""
        principal = await _optional_principal(request)
        with _chronicle_errors():
            chronicle = await forge.update_chronicle(
                chronicle_id,
                principal=principal,
                summary=data.summary,
                key_changes=data.key_changes,
                unfinished_work=data.unfinished_work,
                tags=data.tags,
                status=data.status,
            )
        return ChronicleResponse.from_chronicle(chronicle)

    @router.delete(
        "/chronicles/{chronicle_id}",
        status_code=status.HTTP_204_NO_CONTENT,
        responses={
            401: {"model": ErrorResponse},
            403: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        tags=["Chronicles"],
    )
    async def delete_chronicle(
        request: Request,
        chronicle_id: UUID = Path(description="Unique chronicle identifier"),
    ) -> None:
        """Delete a chronicle."""
        principal = await _optional_principal(request)
        with _chronicle_errors():
            await forge.delete_chronicle(chronicle_id, principal=principal)

    @router.post(
        "/chronicles/{chronicle_id}/reforge",
        response_model=SessionResponse,
        responses={
            401: {"model": ErrorResponse},
            403: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        tags=["Chronicles"],
    )
    async def reforge_chronicle(
        request: Request,
        chronicle_id: UUID = Path(description="Unique chronicle identifier"),
    ) -> SessionResponse:
        """Relaunch a session from a chronicle entry, owned by the caller."""
        principal = await _optional_principal(request)
        try:
            with _chronicle_errors():
                session = await forge.reforge_chronicle(chronicle_id, principal=principal)
        except RepoValidationError as e:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(e),
            ) from e
        except SessionCapacityError as e:
            raise _refused_session_launch(e) from e
        return await _session_response(session)

    @router.get(
        "/chronicles/{chronicle_id}/chain",
        response_model=list[ChronicleResponse],
        responses={401: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
        tags=["Chronicles"],
    )
    async def get_chronicle_chain(
        request: Request,
        chronicle_id: UUID = Path(description="Unique chronicle identifier"),
    ) -> list[ChronicleResponse]:
        """Get the reforge chain for a chronicle, limited to what the caller may read."""
        principal = await _optional_principal(request)
        with _chronicle_errors():
            chain = await forge.get_chronicle_chain(chronicle_id, principal=principal)
        return [ChronicleResponse.from_chronicle(c) for c in chain]

    @router.get(
        "/sessions/{session_id}/chronicle",
        response_model=ChronicleResponse,
        responses={
            401: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        tags=["Chronicles"],
    )
    async def get_session_chronicle(
        request: Request,
        session_id: UUID = Path(description="Unique session identifier"),
    ) -> ChronicleResponse:
        """Get the most recent chronicle for a session."""
        principal = await _optional_principal(request)
        with _chronicle_errors():
            chronicle = await forge.get_session_chronicle(session_id, principal=principal)
        if chronicle is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No chronicle found for session: {session_id}",
            )
        return ChronicleResponse.from_chronicle(chronicle)

    # --- Timeline endpoints ---

    @router.get(
        "/chronicles/{session_id}/timeline",
        response_model=TimelineResponseModel,
        responses={
            401: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        tags=["Timeline"],
    )
    async def get_timeline(
        request: Request,
        session_id: UUID = Path(description="Session identifier for timeline lookup"),
    ) -> TimelineResponseModel:
        """Get the event timeline for a session's chronicle."""
        principal = await _optional_principal(request)
        with _chronicle_errors():
            timeline = await forge.get_timeline(session_id, principal=principal)
        if timeline is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No chronicle data for session: {session_id}",
            )
        return TimelineResponseModel(
            events=[
                TimelineEventResponse(
                    t=ev.t,
                    type=ev.type.value,
                    label=ev.label,
                    tokens=ev.tokens,
                    action=ev.action,
                    ins=ev.ins,
                    **{"del": ev.del_},
                    hash=ev.hash,
                    exit=ev.exit_code,
                )
                for ev in timeline.events
            ],
            files=[
                TimelineFileResponse(
                    path=f.path,
                    status=f.status,
                    ins=f.ins,
                    **{"del": f.del_},
                )
                for f in timeline.files
            ],
            commits=[
                TimelineCommitResponse(hash=c.hash, msg=c.msg, time=c.time)
                for c in timeline.commits
            ],
            token_burn=timeline.token_burn,
        )

    @router.post(
        "/chronicles/{session_id}/timeline",
        response_model=TimelineEventResponse,
        status_code=status.HTTP_201_CREATED,
        responses={
            401: {"model": ErrorResponse},
            403: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        tags=["Timeline"],
    )
    async def add_timeline_event(
        request: Request,
        session_id: UUID = Path(description="Session identifier for timeline lookup"),
        data: TimelineEventCreate = ...,
    ) -> TimelineEventResponse:
        """Add a timeline event for a session's chronicle, creating one if needed.

        The caller must be allowed ``report_timeline`` on the session's history;
        nothing is written before that is established.
        """
        principal = await _optional_principal(request)
        with _chronicle_errors():
            stored = await forge.add_timeline_event(
                session_id,
                principal=principal,
                t=data.t,
                type=TimelineEventType(data.type),
                label=data.label,
                tokens=data.tokens,
                action=data.action,
                ins=data.ins,
                del_=data.del_,
                hash=data.hash,
                exit_code=data.exit_code,
            )

        return TimelineEventResponse(
            t=stored.t,
            type=stored.type.value,
            label=stored.label,
            tokens=stored.tokens,
            action=stored.action,
            ins=stored.ins,
            **{"del": stored.del_},
            hash=stored.hash,
            exit=stored.exit_code,
        )

    # --- Diff proxy endpoint (called by web UI) ---

    @router.get(
        "/chronicles/{session_id}/diff",
        responses={
            400: {"model": ErrorResponse},
            401: {"model": ErrorResponse},
            403: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            502: {"model": ErrorResponse},
        },
        tags=["Chronicles"],
    )
    async def get_chronicle_diff(
        request: Request,
        session_id: UUID = Path(description="Session identifier for diff lookup"),
        file: str = Query(
            ...,
            description="File path relative to workspace",
        ),
        base: str = Query(
            default="last-commit",
            description="Diff base: last-commit or default-branch",
        ),
    ) -> dict:
        """Get git diff for a file in a session workspace via Skuld.

        The caller must be allowed to ``read`` the session.
        """
        if base not in ("last-commit", "default-branch"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Invalid base parameter: {base}. Must be 'last-commit' or 'default-branch'"
                ),
            )

        principal = await _optional_principal(request)
        with _chronicle_errors():
            await forge.get_authorized_session(session_id, principal=principal, action="read")

        try:
            live_session, base_url = await forge.get_session_proxy_target(session_id)
            proxy_url, routing_headers = await _broker_request(
                live_session, base_url, "api", "diff"
            )
        except LookupError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session not found: {session_id}",
            )
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session {session_id} has no active endpoint",
            )

        # Forward auth header so the proxy can reach Skuld through envoy
        proxy_headers: dict[str, str] = {}
        auth_header = request.headers.get("authorization")
        if auth_header:
            proxy_headers["Authorization"] = auth_header

        try:
            proxy_headers.update(routing_headers)
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.get(
                    proxy_url,
                    params={"file": file, "base": base},
                    headers=proxy_headers,
                )
                response.raise_for_status()
                return response.json()
        except httpx.HTTPStatusError as e:
            logger.warning(
                "Diff proxy failed for session %s: %s",
                _sanitize_log(session_id),
                e,
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=(f"Failed to fetch diff from session pod: {e.response.status_code}"),
            )
        except httpx.RequestError as e:
            logger.warning(
                "Diff proxy connection failed for session %s: %s",
                _sanitize_log(session_id),
                e,
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Could not connect to session pod: {e}",
            )

    # ── Workspace endpoints ─────────────────────────────────────────

    @router.get(
        "/workspaces",
        response_model=list[WorkspaceResponse],
        tags=["Workspaces"],
    )
    async def list_workspaces(
        request: Request,
        status_filter: str | None = Query(
            None,
            alias="status",
            description="Filter by workspace status (active, archived)",
        ),
    ):
        """List the current user's workspaces."""
        principal = await _optional_principal(request)
        if principal is None:
            return []
        workspace_forge = _workspace_forge(request)
        ws_status = WorkspaceStatus(status_filter) if status_filter else None
        workspaces = await workspace_forge.list_workspaces(
            user_id=principal.user_id,
            status=ws_status,
        )
        sessions_map = await workspace_forge.get_sessions_for_workspaces(workspaces)
        return [
            WorkspaceResponse.from_workspace(ws, sessions_map.get(ws.session_id))
            for ws in workspaces
        ]

    @router.delete(
        "/workspaces/{session_id}",
        status_code=status.HTTP_204_NO_CONTENT,
        tags=["Workspaces"],
    )
    async def delete_workspace(
        request: Request,
        session_id: UUID = Path(description="Session identifier whose workspace to delete"),
    ):
        """Delete a workspace PVC by session ID."""
        principal = await _optional_principal(request)
        workspace_forge = _workspace_forge(request)
        # Verify ownership before deleting
        workspaces = await workspace_forge.list_workspaces(
            user_id=principal.user_id if principal else "",
        )
        if not any(str(ws.session_id) == str(session_id) for ws in workspaces):
            raise HTTPException(status_code=404, detail="Workspace not found")
        deleted = await workspace_forge.delete_workspace_by_session(str(session_id))
        if not deleted:
            raise HTTPException(status_code=404, detail="Workspace not found")

    @router.get(
        "/admin/workspaces",
        response_model=list[WorkspaceResponse],
        tags=["Admin"],
    )
    async def list_all_workspaces(
        request: Request,
        user_id: str | None = Query(
            None,
            description="Filter by user ID (IDP sub claim)",
        ),
        status_filter: str | None = Query(
            None,
            alias="status",
            description="Filter by workspace status (active, archived)",
        ),
        _: Principal = Depends(require_role("volundr:admin")),
    ):
        """List all workspaces (admin only)."""
        workspace_forge = _workspace_forge(request)
        ws_status = WorkspaceStatus(status_filter) if status_filter else None
        if user_id:
            workspaces = await workspace_forge.list_workspaces(user_id=user_id, status=ws_status)
        else:
            workspaces = await workspace_forge.list_all_workspaces(ws_status)
        sessions_map = await workspace_forge.get_sessions_for_workspaces(workspaces)
        return [
            WorkspaceResponse.from_workspace(ws, sessions_map.get(ws.session_id))
            for ws in workspaces
        ]

    @router.post(
        "/workspaces/bulk-delete",
        status_code=status.HTTP_200_OK,
        tags=["Workspaces"],
    )
    async def bulk_delete_workspaces(
        request: Request,
        body: dict,
    ):
        """Delete multiple workspaces by session IDs."""
        principal = await _optional_principal(request)
        session_ids = _workspace_bulk_delete_session_ids(body)
        if not session_ids:
            return {"deleted": 0, "failed": []}

        workspace_forge = _workspace_forge(request)
        user_workspaces = await workspace_forge.list_workspaces(
            user_id=principal.user_id if principal else "",
        )
        owned_session_ids = {str(ws.session_id) for ws in user_workspaces}

        deleted = 0
        failed = []
        for sid in session_ids:
            if str(sid) not in owned_session_ids:
                failed.append({"session_id": sid, "error": "Not found or not owned"})
                continue
            try:
                ok = await workspace_forge.delete_workspace_by_session(str(sid))
                if ok:
                    deleted += 1
                else:
                    failed.append({"session_id": sid, "error": "Not found"})
            except Exception:
                logger.error("Failed to delete workspace for session %s", _sanitize_log(sid))
                failed.append({"session_id": sid, "error": "Internal error"})
        return {"deleted": deleted, "failed": failed}

    @router.post(
        "/admin/workspaces/bulk-delete",
        status_code=status.HTTP_200_OK,
        tags=["Admin"],
    )
    async def admin_bulk_delete_workspaces(
        request: Request,
        body: dict,
        _: Principal = Depends(require_role("volundr:admin")),
    ):
        """Delete multiple workspaces by session IDs (admin)."""
        session_ids = _workspace_bulk_delete_session_ids(body)
        if not session_ids:
            return {"deleted": 0, "failed": []}

        workspace_forge = _workspace_forge(request)
        deleted = 0
        failed = []
        for sid in session_ids:
            try:
                ok = await workspace_forge.delete_workspace_by_session(str(sid))
                if ok:
                    deleted += 1
                else:
                    failed.append({"session_id": sid, "error": "Not found"})
            except Exception:
                logger.error("Failed to delete workspace for session %s", _sanitize_log(sid))
                failed.append({"session_id": sid, "error": "Internal error"})
        return {"deleted": deleted, "failed": failed}

    return router
