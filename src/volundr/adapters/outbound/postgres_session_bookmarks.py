"""PostgreSQL adapter for per-user session message bookmarks (LEX-3516)."""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import asyncpg

from volundr.domain.ports import SessionBookmarkRepository
from volundr.domain.session_bookmarks import (
    BookmarkSessionGoneError,
    BookmarkTarget,
    SessionBookmark,
    SessionBookmarkListing,
)

_COLUMNS = (
    "b.id, b.session_id, b.turn_id, b.seq, b.role, b.sender, b.excerpt, "
    "b.excerpt_truncated, b.message_at, b.created_at"
)


def _bookmark_fields(row: asyncpg.Record) -> dict[str, Any]:
    sender = row["sender"]
    if isinstance(sender, str):
        sender = json.loads(sender)
    return {
        "id": row["id"],
        "session_id": row["session_id"],
        "turn_id": row["turn_id"],
        "seq": row["seq"],
        "role": row["role"],
        "sender": sender,
        "excerpt": row["excerpt"],
        "excerpt_truncated": row["excerpt_truncated"],
        "message_at": row["message_at"],
        "created_at": row["created_at"],
    }


def _project(raw: Any) -> dict[str, str] | None:
    if raw is None:
        return None
    coordination = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(coordination, dict) or not coordination.get("project_id"):
        return None
    return {"id": str(coordination["project_id"]), "role": str(coordination.get("role") or "")}


class PostgresSessionBookmarkRepository(SessionBookmarkRepository):
    """Raw-SQL bookmarks; rows cascade away with their session."""

    def __init__(self, pool: asyncpg.Pool):
        self._pool = pool

    async def add(
        self, session_id: UUID, user_id: str, target: BookmarkTarget
    ) -> tuple[SessionBookmark, bool]:
        # The no-op DO UPDATE returns an existing row unchanged; xmax = 0 marks an insert.
        # ``seq`` is the message's own conversation.turn row in the durable log, the
        # cursor read state reports as latest_output_seq.
        snapshot = target.snapshot
        try:
            row = await self._pool.fetchrow(
                f"""INSERT INTO session_bookmarks AS b
                    (session_id, user_id, turn_id, seq, role, sender, excerpt,
                     excerpt_truncated, message_at)
                VALUES ($1, $2, $3,
                    (SELECT MIN(l.seq) FROM session_event_log l
                     WHERE l.session_id = $1 AND l.kind = 'conversation.turn'
                       AND l.payload->'turn'->>'id' = $4),
                    $5, $6::jsonb, $7, $8, $9)
                ON CONFLICT (session_id, user_id, turn_id)
                    DO UPDATE SET user_id = EXCLUDED.user_id
                RETURNING {_COLUMNS}, (b.xmax = 0) AS created""",
                session_id,
                user_id,
                target.turn_id,
                target.source_turn_id,
                snapshot.role,
                json.dumps(snapshot.sender) if snapshot.sender is not None else None,
                snapshot.excerpt,
                snapshot.excerpt_truncated,
                snapshot.message_at,
            )
        except asyncpg.ForeignKeyViolationError as exc:
            raise BookmarkSessionGoneError(f"Session not found: {session_id}") from exc
        return SessionBookmark(**_bookmark_fields(row)), bool(row["created"])

    async def remove(self, session_id: UUID, user_id: str, turn_id: str) -> bool:
        result = await self._pool.execute(
            "DELETE FROM session_bookmarks WHERE session_id=$1 AND user_id=$2 AND turn_id=$3",
            session_id,
            user_id,
            turn_id,
        )
        return result == "DELETE 1"

    async def list_for_session(self, session_id: UUID, user_id: str) -> list[SessionBookmark]:
        rows = await self._pool.fetch(
            f"""SELECT {_COLUMNS} FROM session_bookmarks b
            WHERE b.session_id=$1 AND b.user_id=$2
            ORDER BY b.id DESC""",
            session_id,
            user_id,
        )
        return [SessionBookmark(**_bookmark_fields(row)) for row in rows]

    async def list_for_user(
        self, user_id: str, *, before: int | None, limit: int | None
    ) -> list[SessionBookmarkListing]:
        rows = await self._pool.fetch(
            f"""SELECT {_COLUMNS}, s.name AS session_name,
                s.workload_config->>'persona' AS agent_name, s.coordination
            FROM session_bookmarks b JOIN sessions s ON s.id = b.session_id
            WHERE b.user_id=$1 AND ($2::bigint IS NULL OR b.id < $2)
            ORDER BY b.id DESC
            LIMIT $3""",
            user_id,
            before,
            limit,
        )
        return [
            SessionBookmarkListing(
                **_bookmark_fields(row),
                session_name=row["session_name"],
                agent_name=row["agent_name"] or None,
                project=_project(row["coordination"]),
            )
            for row in rows
        ]
