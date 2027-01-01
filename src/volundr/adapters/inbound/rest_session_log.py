"""REST adapter for the durable session event log (full-fidelity transcript).

Three endpoints:
  * ``POST /sessions/{id}/log``       — append frames (producer: skuld), idempotent
  * ``GET  /sessions/{id}/log``       — cursor replay (consumers: web, iOS)
  * ``GET  /sessions/{id}/log/page``  — replay with raw cursor progress metadata

The log is the transcript source of truth. Producers append every frame with a
monotonic per-session ``seq``; consumers replay from ``?after=<seq>`` so a client
attaching at any time — including mid-turn or on a fresh device — reconstructs the
full conversation, with nothing dropped.

## Unified visibility contract (SRD FR-7 / INV-10)

The cold read applies the SAME internal-visibility gate as the live broadcast and
the paced replay: internal ``tool_use``/``tool_result`` blocks are filtered out by
the SHARED :func:`skuld.channels.filter_internal_blocks` predicate, with the SAME
default (``show_internal`` HIDDEN unless asked) and the SAME toggle semantics
(``?show_internal=true`` here == the ``set_internal_visibility`` wire-message on the
streaming paths). With internals hidden, the dropped frame set is identical across
live, replay, and this cold read for the same data. The raw-frame envelope (seq,
kind, role, request_id, payload, ts) is preserved verbatim for frames that pass the
gate; only the ``payload`` is filtered (and a frame whose payload is wholly internal
is dropped entirely, exactly as on the streaming paths).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field

from niuu.domain.services.token_scope import (
    FORGE_NOTIFY_SCOPE,
    FORGE_SESSION_READ_SCOPE,
    require_scope,
)
from niuu.domain.transcript_rebuild import collapse_terminal_runs as collapse_terminal_runs_of
from niuu.domain.transcript_reducer import is_per_connect_ephemeral, is_read_path_excluded
from skuld.channels import filter_internal_blocks
from skuld.log_tool_output import ToolOutput, only_tool, project_tool_output
from volundr.adapters.inbound.forge_session_auth import require_bound_session
from volundr.domain.artifact_ports import ArtifactStoreUnavailableError
from volundr.domain.models import SessionLogEntry
from volundr.domain.notifications import NotificationStoreUnavailableError
from volundr.domain.ports import SessionEventLogRepository
from volundr.domain.services.session import SessionAccessDeniedError, SessionService
from volundr.domain.session_read_state import is_final_output
from volundr.domain.session_usage import observation

if TYPE_CHECKING:
    from volundr.domain.models import Session
    from volundr.domain.services.artifacts import ArtifactService
    from volundr.domain.services.notifications import NotificationService
    from volundr.domain.services.resident_runtime import ResidentRuntimeService

logger = logging.getLogger(__name__)

MAX_LOG_BATCH = 1000
DEFAULT_REPLAY_LIMIT = 1000
MAX_REPLAY_LIMIT = 5000
MAX_KIND_LENGTH = 64

# INV-3c conflict sentinel. ``append`` is ON CONFLICT DO NOTHING, so a frame that
# re-uses a stored seq with a DISTINCT payload is silently swallowed. The ingest
# path detects that case (off the hot insert) and surfaces it LOUDLY: a warning,
# a ``conflicts`` response field, AND a queryable ``log_conflict`` sentinel frame
# appended at the tail — mirroring the ``log_gap`` overflow sentinel so any reader
# replaying the log can DETECT the collision instead of inferring nothing happened.
LOG_CONFLICT_KIND = "log_conflict"
LOG_CONFLICT_REASON = "distinct_payload_same_seq"

# Unified read-path visibility default (SRD FR-7 / INV-10): internal blocks are
# HIDDEN by default on every read path. Kept in lock-step with the live
# ``WebSocketChannel(show_internal=False)`` default and ``ReplayConfig`` — the
# composition root passes ``settings.replay.default_show_internal`` so all three
# read paths share ONE configured default.
DEFAULT_SHOW_INTERNAL = False


def _project_rows(rows: list[SessionLogEntry], tool_output: ToolOutput) -> list[SessionLogEntry]:
    return [
        replace(row, payload=project_tool_output(row.kind, row.payload, tool_output))
        for row in rows
    ]


def _gate_entries(entries: list[SessionLogEntry], *, show_internal: bool) -> list[SessionLogEntry]:
    """Apply the shared internal-visibility filter to a batch of raw frames.

    Reuses the exact ``filter_internal_blocks`` predicate the live broadcast and
    the paced replay use, threading the per-stream ``open_block_type`` so a
    ``content_block_delta``/``content_block_stop`` belonging to an internal block
    is dropped identically. A frame whose payload is wholly internal is dropped;
    a frame with mixed content keeps its non-internal blocks. The raw envelope is
    otherwise preserved verbatim.
    """
    if show_internal:
        return entries
    gated: list[SessionLogEntry] = []
    open_block_type: str | None = None
    for entry in entries:
        filtered, open_block_type = filter_internal_blocks(
            entry.payload, open_block_type=open_block_type
        )
        if filtered is None:
            continue
        gated.append(entry if filtered is entry.payload else replace(entry, payload=filtered))
    return gated


async def _append_conflict_sentinel(
    log_repository: SessionEventLogRepository,
    *,
    session_id: UUID,
    conflicting_seqs: list[int],
    ts: datetime,
) -> None:
    """Append a queryable ``log_conflict`` sentinel at the tail (INV-3c).

    Mirrors the ``log_gap`` overflow sentinel: a detectable marker frame (NOT
    content — the shared reducer ignores ``log_conflict``) so a reader replaying
    the durable log can SEE that a distinct payload collided with an already-owned
    seq, instead of the collision vanishing into ON CONFLICT DO NOTHING. The
    sentinel rides at ``latest_seq + 1`` — its own fresh seq, so it never collides.
    """
    head = await log_repository.latest_seq(session_id)
    sentinel = SessionLogEntry(
        session_id=session_id,
        seq=head + 1,
        kind=LOG_CONFLICT_KIND,
        payload={
            "type": LOG_CONFLICT_KIND,
            "reason": LOG_CONFLICT_REASON,
            "conflicting_seqs": conflicting_seqs,
        },
        ts=ts,
        role=None,
        request_id=None,
    )
    await log_repository.append([sentinel])


class LogEntryIngest(BaseModel):
    """A single full-fidelity frame submitted by the producer."""

    seq: int = Field(..., ge=0, description="Monotonic per-session sequence number")
    kind: str = Field(
        ...,
        min_length=1,
        max_length=MAX_KIND_LENGTH,
        description="Wire frame type (assistant, content_block_delta, tool_use, ...)",
    )
    payload: dict = Field(default_factory=dict, description="Raw frame, preserved verbatim")
    role: str | None = Field(default=None, max_length=32)
    request_id: str | None = Field(default=None, description="Turn correlation id")
    ts: datetime | None = Field(default=None, description="Frame timestamp (defaults to now)")


class LogBatchRequest(BaseModel):
    """Batch of frames to append (producer retries are idempotent on seq)."""

    entries: list[LogEntryIngest] = Field(..., min_length=1, max_length=MAX_LOG_BATCH)


class LogAppendResponse(BaseModel):
    """Result of an append: how many submitted and the new cursor head."""

    submitted: int = Field(description="Number of entries submitted")
    latest_seq: int = Field(description="Highest seq now stored for the session")
    conflicts: list[int] = Field(
        default_factory=list,
        description=(
            "Seqs whose stored frame DIFFERS from the submitted payload (INV-3c). "
            "Non-empty means a distinct payload re-used an already-owned seq and was "
            "swallowed by ON CONFLICT DO NOTHING; a queryable 'log_conflict' sentinel "
            "frame is also appended at the tail so a replaying reader can detect it."
        ),
    )


class LogHeadResponse(BaseModel):
    """Cursor head for a session's log (highest seq stored)."""

    latest_seq: int = Field(description="Highest seq stored for the session, 0 if none")


class SessionLogEntryResponse(BaseModel):
    """A single replayed frame."""

    session_id: UUID
    seq: int
    kind: str
    role: str | None = None
    request_id: str | None = None
    payload: dict
    ts: str

    @classmethod
    def from_entry(cls, entry: SessionLogEntry) -> SessionLogEntryResponse:
        return cls(
            session_id=entry.session_id,
            seq=entry.seq,
            kind=entry.kind,
            role=entry.role,
            request_id=entry.request_id,
            payload=entry.payload,
            ts=entry.ts.isoformat(),
        )


class SessionLogPageResponse(BaseModel):
    """Public entries plus the cursor position of the raw batch that was scanned."""

    model_config = ConfigDict(populate_by_name=True)

    entries: list[SessionLogEntryResponse]
    scanned_through: int = Field(alias="scannedThrough")
    has_more: bool = Field(alias="hasMore")


async def _project_notifications(
    notification_service: NotificationService,
    log_repository: SessionEventLogRepository,
    session: Session,
    entries: list[SessionLogEntry],
    conflicts: list[int],
) -> None:
    """Project the batch's notification turns and final replies (contract §3).

    Runs after the idempotent insert and conflict detection, before the append is
    acknowledged, so a producer retry re-runs it without creating duplicates. It
    reads back the STORED rows: a conflicted seq (a distinct payload re-using a
    stored seq) is excluded, so a colliding frame can never project its payload.
    The submitted payloads only pick which seqs are worth reading back.
    """
    excluded = set(conflicts)
    seqs = [
        entry.seq
        for entry in entries
        if entry.seq not in excluded and notification_service.is_projectable(entry.payload)
    ]
    if not seqs:
        return
    stored = await log_repository.read_seqs(session.id, seqs)
    await notification_service.project_log_entries(session, stored)


async def _project_notifications_before_ack(
    notification_service: NotificationService,
    log_repository: SessionEventLogRepository,
    session: Session,
    entries: list[SessionLogEntry],
    conflicts: list[int],
) -> None:
    """Project the batch's notifications; the append is acknowledged only if this succeeds.

    The frames are already stored and the append is idempotent, so any failure
    leaves the batch unacknowledged and the producer retries it, which projects
    again. A store outage answers 503; any other failure is a defect in the
    notification path and propagates as a 500. Skuld retries both (5xx is
    transient to it), so a defect holds the session's log back until it is fixed
    rather than silently dropping the session's notifications.
    """
    try:
        await _project_notifications(
            notification_service, log_repository, session, entries, conflicts
        )
    except NotificationStoreUnavailableError as exc:
        logger.warning(
            "notification projection unavailable for session %s; asking producer to retry: %s",
            session.id,
            exc,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Notification store unavailable; retry the batch",
        ) from exc


async def _project_artifacts_before_ack(
    artifact_service: ArtifactService,
    log_repository: SessionEventLogRepository,
    session: Session,
    entries: list[SessionLogEntry],
    conflicts: list[int],
    *,
    seen_at: datetime,
) -> None:
    """Record the batch's artifact publications (F1) from the STORED rows.

    Like notifications, the append is acknowledged only if this succeeds: a store
    outage answers 503 and any other failure propagates as a 500. The frames are
    already stored and recording is idempotent, so the producer's retry records them
    then; a defect holds the session's log back rather than silently dropping its
    publications.
    """
    excluded = set(conflicts)
    seqs = [
        entry.seq
        for entry in entries
        if entry.seq not in excluded and artifact_service.is_projectable(entry.payload)
    ]
    if not seqs:
        return
    try:
        stored = await log_repository.read_seqs(session.id, seqs)
        await artifact_service.project_log_entries(session, stored, seen_at=seen_at)
    except ArtifactStoreUnavailableError as exc:
        logger.warning(
            "artifact projection unavailable for session %s; asking producer to retry: %s",
            session.id,
            exc,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Artifact store unavailable; retry the batch",
        ) from exc


def create_session_log_router(
    log_repository: SessionEventLogRepository,
    session_service: SessionService | None = None,
    *,
    prefix: str = "/api/v1/forge",
    default_show_internal: bool = DEFAULT_SHOW_INTERNAL,
    notification_service: NotificationService | None = None,
    resident_runtime_service: ResidentRuntimeService | None = None,
    artifact_service: ArtifactService | None = None,
) -> APIRouter:
    """Create the FastAPI router for the durable session event log.

    ``default_show_internal`` is the unified read-path visibility default (SRD
    FR-7 / INV-10); the composition root threads ``ReplayConfig`` so cold-read,
    replay, and live all share ONE configured default.

    With a ``notification_service`` (and a ``session_service`` to resolve the
    session's owner), each append also projects notification turns and final
    replies into the notification feed before it is acknowledged.
    """
    router = APIRouter(prefix=prefix)

    async def _check_access(request: Request, session_id: UUID, action: str) -> Session | None:
        """Authorize a session, or the resident runtime whose broker owns this log."""
        if session_service is None:
            raise HTTPException(status_code=503, detail="Session authorization unavailable")
        from volundr.adapters.inbound.auth import (
            check_session_or_resident_access,
            extract_principal,
        )

        principal = await extract_principal(request)
        session = await session_service.get_session(session_id)
        if session is None:
            if resident_runtime_service is None:
                raise HTTPException(status_code=404, detail="Session not found")
            await check_session_or_resident_access(
                request,
                session_id,
                session_service=None,
                resident_runtime_service=resident_runtime_service,
                action=action,
                resource_name="the event log",
            )
            return None
        try:
            await session_service._check_access(session, principal, action)
        except SessionAccessDeniedError:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Not authorized to access the event log for session {session_id}",
            )
        return session

    @router.post(
        "/sessions/{session_id}/log",
        response_model=LogAppendResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["Events"],
        dependencies=[Depends(require_scope(FORGE_NOTIFY_SCOPE))],
    )
    async def append_log(
        request: Request,
        data: LogBatchRequest,
        session_id: UUID = Path(description="Session UUID to append frames for"),
    ) -> LogAppendResponse:
        """Append full-fidelity frames to the session's durable log (idempotent)."""
        require_bound_session(request, session_id)
        session = await _check_access(request, session_id, "emit_event")
        now = datetime.now(UTC)
        entries = [
            SessionLogEntry(
                session_id=session_id,
                seq=item.seq,
                kind=item.kind,
                payload=item.payload,
                ts=item.ts or now,
                role=item.role,
                request_id=item.request_id,
            )
            for item in data.entries
        ]
        submitted = await log_repository.append(entries)
        # INV-3c: the hot insert (ON CONFLICT DO NOTHING) silently swallows a
        # DISTINCT payload re-using an already-stored seq. Run the off-hot-path
        # detection AFTER append (so a brand-new seq this batch just wrote is NOT
        # flagged — its stored row now equals the candidate) and surface any real
        # collision LOUDLY instead of letting it vanish.
        conflicts = await log_repository.detect_conflicts(entries)
        if conflicts:
            safe_session_id = str(session_id).replace("\r", "").replace("\n", "")
            logger.warning(
                "session_event_log conflict: distinct payload re-used stored seq(s) "
                "%s for session %s — original frame retained (ON CONFLICT DO NOTHING)",
                conflicts,
                safe_session_id,
            )
            await _append_conflict_sentinel(
                log_repository, session_id=session_id, conflicting_seqs=conflicts, ts=now
            )
        # Notifications are projected from the stored rows before the ack.
        if notification_service is not None and session is not None:
            await _project_notifications_before_ack(
                notification_service, log_repository, session, entries, conflicts
            )
        if artifact_service is not None:
            await _project_artifacts_before_ack(
                artifact_service, log_repository, session, entries, conflicts, seen_at=now
            )
        # Projection is committed atomically with the durable insert; this is only a refresh hint.
        if session_service is not None and any(
            entry.seq not in conflicts and is_final_output(entry.payload) for entry in entries
        ):
            await session_service.notify_read_state_changed(session_id)
        if session_service is not None and any(
            entry.seq not in conflicts
            and observation(entry.payload, seq=entry.seq, at=entry.ts) is not None
            for entry in entries
        ):
            await session_service.notify_usage_changed(session_id)
        latest = await log_repository.latest_seq(session_id)
        return LogAppendResponse(submitted=submitted, latest_seq=latest, conflicts=conflicts)

    @router.get(
        "/sessions/{session_id}/log/head",
        response_model=LogHeadResponse,
        tags=["Events"],
        dependencies=[Depends(require_scope(FORGE_SESSION_READ_SCOPE))],
    )
    async def log_head(
        request: Request,
        session_id: UUID = Path(description="Session UUID to read the log cursor head for"),
    ) -> LogHeadResponse:
        """Return the highest seq stored — lets a producer resume after restart."""
        await _check_access(request, session_id, "read")
        latest = await log_repository.latest_seq(session_id)
        return LogHeadResponse(latest_seq=latest)

    @router.get(
        "/sessions/{session_id}/log/page",
        response_model=SessionLogPageResponse,
        tags=["Events"],
        dependencies=[Depends(require_scope(FORGE_SESSION_READ_SCOPE))],
    )
    async def replay_log_page(
        request: Request,
        session_id: UUID = Path(description="Session UUID to replay the log for"),
        after: int = Query(default=0, ge=0),
        limit: int = Query(default=DEFAULT_REPLAY_LIMIT, ge=1, le=MAX_REPLAY_LIMIT),
        show_internal: bool = Query(default=default_show_internal),
    ) -> SessionLogPageResponse:
        """Return a public page while preserving progress through filtered raw rows."""
        await _check_access(request, session_id, "read")
        raw_entries = await log_repository.read_after(
            session_id,
            after_seq=after,
            limit=limit,
        )
        streamable = [
            entry for entry in raw_entries if not is_read_path_excluded(entry.kind, entry.payload)
        ]
        gated = _gate_entries(streamable, show_internal=show_internal)
        return SessionLogPageResponse(
            entries=[SessionLogEntryResponse.from_entry(entry) for entry in gated],
            scanned_through=max((entry.seq for entry in raw_entries), default=after),
            has_more=len(raw_entries) == limit,
        )

    @router.get(
        "/sessions/{session_id}/log",
        response_model=list[SessionLogEntryResponse],
        tags=["Events"],
        dependencies=[Depends(require_scope(FORGE_SESSION_READ_SCOPE))],
    )
    async def replay_log(
        request: Request,
        session_id: UUID = Path(description="Session UUID to replay the log for"),
        after: int = Query(
            default=0,
            ge=0,
            description="Return frames with seq greater than this cursor",
        ),
        limit: int = Query(
            default=DEFAULT_REPLAY_LIMIT,
            ge=1,
            le=MAX_REPLAY_LIMIT,
            description="Maximum number of frames to return",
        ),
        show_internal: bool = Query(
            default=default_show_internal,
            description=(
                "Include internal tool_use/tool_result blocks. Default matches the "
                "unified live/replay default (hidden); set true to unhide — the same "
                "filter the live and replay paths apply (SRD FR-7 / INV-10)."
            ),
        ),
        include_seeds: bool = Query(
            default=False,
            description=(
                "Rebuild read, not a wire replay: also return the reducer seeds "
                "(conversation.turn and friends) that rebuild_turns folds. Room "
                "participant replies exist only as seeds. Requires show_internal=true."
            ),
        ),
        kind: list[str] = Query(
            default=[],
            description=(
                "State read, not a wire replay: return exactly the stored rows of these "
                "kinds (repeat the parameter for several), unfiltered, up to `limit`. An "
                "empty page means the log holds no more rows of those kinds after the "
                "cursor. A restarting broker reads the state it owns this way without "
                "paging through the whole conversation. Requires show_internal=true and "
                "cannot be combined with include_seeds."
            ),
        ),
        collapse_terminal_runs: bool = Query(
            default=False,
            description=(
                "Rebuild read, with `kind`: drop each terminal frame the next row of the page "
                "repaints over. The conversation rebuild keeps only the newest pane, so it "
                "folds the page to the same turns, and an interactive session's log is "
                "mostly such frames. The last row of a page is always returned."
            ),
        ),
        payload_key: list[str] = Query(
            default=[],
            description=(
                "State read, with `kind`: reduce each row's payload to these top-level "
                "keys (repeat the parameter for several; JSON nulls left out) and leave "
                "out rows that carry none of them. A restarting broker reads the author "
                "of its human messages this way: a `user` frame is mostly tool output, "
                "and a long session's would not fit its restart budget. Cannot be "
                "combined with collapse_terminal_runs, which reads whole frames."
            ),
        ),
        tool_output: ToolOutput = Query(
            default=ToolOutput.STORED,
            description=(
                "Rebuild read, with `kind`: how much tool output the rows carry. A result is "
                "stored several times; `once` leaves out the copies the conversation rebuild "
                "never reads, and `elided` also replaces each large result's text with a "
                "placeholder (read it with `tool_use_id`). The rows fold to the same turns. "
                "Cannot be combined with payload_key."
            ),
        ),
        tool_use_id: str | None = Query(
            default=None,
            min_length=1,
            description=(
                "Read one tool call: every stored row that holds its tool_use or tool_result, "
                "reduced to those blocks. The text behind an `elided` placeholder. Requires "
                "show_internal=true, ignores the cursor and limit, and cannot be combined "
                "with kind or include_seeds."
            ),
        ),
    ) -> list[SessionLogEntryResponse]:
        """Replay the session transcript from a cursor (full fidelity), gated by the
        same internal-visibility filter as the live and replay read paths."""
        await _check_access(request, session_id, "read")
        if include_seeds and not show_internal:
            # The visibility filter reads wire frames; it cannot gate a turn inside a seed.
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="include_seeds requires show_internal=true",
            )
        if collapse_terminal_runs and not kind:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="collapse_terminal_runs requires kind",
            )
        if payload_key and (not kind or collapse_terminal_runs):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="payload_key requires kind and no collapse_terminal_runs",
            )
        if tool_output is not ToolOutput.STORED and (not kind or payload_key):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="tool_output requires kind and no payload_key",
            )
        if tool_use_id is not None:
            if not show_internal or include_seeds or kind:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="tool_use_id requires show_internal=true, no kind and no include_seeds",
                )
            rows = await log_repository.read_tool_frames(session_id, tool_use_id)
            return [
                SessionLogEntryResponse.from_entry(
                    replace(row, payload=only_tool(row.kind, row.payload, tool_use_id))
                )
                for row in rows
            ]
        if kind:
            if not show_internal or include_seeds:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="kind requires show_internal=true and no include_seeds",
                )
            # Every row of the named kinds, as stored: a read-path filter dropping some
            # of them would make a short page look like the end of the log.
            rows = await log_repository.read_after_kinds(
                session_id,
                after_seq=after,
                limit=limit,
                kinds=frozenset(kind),
                payload_keys=frozenset(payload_key),
            )
            if collapse_terminal_runs:
                # The page keeps its last row, so a reader's cursor still advances by it.
                rows = collapse_terminal_runs_of(rows)
            if tool_output is not ToolOutput.STORED:
                # Off the event loop: it measures and previews every result of the page.
                rows = await asyncio.to_thread(_project_rows, rows, tool_output)
            return [SessionLogEntryResponse.from_entry(e) for e in rows]
        entries = await log_repository.read_after(session_id, after_seq=after, limit=limit)
        # Drop frames that were never on the canonical shared wire from the RAW
        # wire stream ALWAYS — independent of show_internal — so literal
        # frame-for-frame live==replay==cold equality holds (SRD INV-5). The shared
        # predicate covers BOTH synthetic reducer-seed rows (conversation.turn,
        # never broadcast) AND per-connect handshakes (system welcome + capabilities,
        # broadcast to ONE socket only — a connecting client gets its own fresh pair).
        # They remain in the durable log (read_after) and still authoritatively drive
        # the reduce/rebuild path, which is the one reader that asks for the seeds.
        excluded = is_per_connect_ephemeral if include_seeds else is_read_path_excluded
        streamable = [e for e in entries if not excluded(e.kind, e.payload)]
        gated = _gate_entries(streamable, show_internal=show_internal)
        return [SessionLogEntryResponse.from_entry(e) for e in gated]

    return router
