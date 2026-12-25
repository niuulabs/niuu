"""Retention for the workspace volumes of ended sessions."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from volundr.domain.models import SessionStatus, Workspace
from volundr.domain.ports import SessionRepository, StoragePort

logger = logging.getLogger(__name__)

#: Session states that end a session's use of its workspace (until a resume).
ENDED_STATUSES = frozenset({SessionStatus.STOPPED, SessionStatus.FAILED, SessionStatus.ARCHIVED})


@dataclass
class RetentionSweep:
    """What one sweep found and did."""

    deleted: list[str] = field(default_factory=list)
    due: int = 0
    failed: list[str] = field(default_factory=list)


class WorkspaceRetentionService:
    """Deletes workspace claims of sessions that ended more than a retention period ago."""

    def __init__(
        self,
        storage: StoragePort,
        sessions: SessionRepository,
        *,
        stopped_for: timedelta,
        orphaned_for: timedelta,
        max_deletions: int,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if max_deletions < 1:
            raise ValueError("max_deletions must be at least 1")
        self._storage = storage
        self._sessions = sessions
        self._stopped_for = stopped_for
        self._orphaned_for = orphaned_for
        self._max_deletions = max_deletions
        self._now = now

    async def sweep(self) -> RetentionSweep:
        workspaces = await self._storage.list_all_workspaces()
        if not workspaces:
            return RetentionSweep()
        sessions = await self._sessions.get_many([ws.session_id for ws in workspaces])
        now = self._now()
        due: list[tuple[datetime, Workspace, str]] = []
        for ws in workspaces:
            session = sessions.get(ws.session_id)
            if session is None:
                if ws.created_at is not None and now - ws.created_at >= self._orphaned_for:
                    due.append((ws.created_at, ws, "its session no longer exists"))
                continue
            if session.status not in ENDED_STATUSES:
                continue
            ended = max(session.updated_at, session.last_active or session.updated_at)
            if now - ended >= self._stopped_for:
                due.append((ended, ws, f"session {session.status.value} since {ended:%Y-%m-%d}"))

        result = RetentionSweep(due=len(due))
        # Oldest first, so a capped sweep works through the backlog in order.
        for _, ws, reason in sorted(due, key=lambda item: item[0])[: self._max_deletions]:
            session_id = str(ws.session_id)
            try:
                await self._storage.delete_workspace(session_id)
            except Exception:
                logger.exception("Retention: deleting workspace %s failed", ws.pvc_name)
                result.failed.append(ws.pvc_name)
                continue
            logger.info("Retention: deleted workspace %s (%s)", ws.pvc_name, reason)
            result.deleted.append(ws.pvc_name)
        return result
