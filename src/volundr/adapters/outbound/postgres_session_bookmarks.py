"""PostgreSQL adapter for per-user session message bookmarks (LEX-3516)."""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import asyncpg

from volundr.adapters.outbound._jsonb import dumps_jsonb, scrub_text
from volundr.domain.ports import SessionBookmarkRepository
from volundr.domain.session_bookmarks import (
    BookmarkChangedError,
    BookmarkCursor,
    BookmarkSessionGoneError,
    BookmarkTarget,
    SessionBookmark,
    SessionBookmarkListing,
)

_COLUMNS = (
    "b.id, b.session_id, b.turn_id, b.seq, b.role, b.sender, "
    "b.excerpt, b.excerpt_truncated, b.message_at, b.created_at"
)
# A bookmark stored before its message's conversation.turn row reached the durable log
# has no seq yet. This fills it from the log rows written since it was last looked for
# (``seq_checked_through``), so a row whose log entry never comes costs an index range
# over new rows only, not a scan of the whole session log on every list.
_REFRESH_SEQ = """UPDATE session_bookmarks b SET
    seq = (SELECT MIN(l.seq) FROM session_event_log l
           WHERE l.session_id = b.session_id AND l.seq > b.seq_checked_through
             AND l.kind = 'conversation.turn' AND l.payload->'turn'->>'id' = b.source_turn_id),
    seq_checked_through = COALESCE(
        (SELECT MAX(l.seq) FROM session_event_log l WHERE l.session_id = b.session_id),
        b.seq_checked_through)
    WHERE b.seq IS NULL AND {scope}"""
_KEY = "b.session_id = $1 AND b.user_id = $2 AND b.turn_id = $3"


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
        """Store a bookmark once; a repeat only fills a ``seq`` the log now has."""
        snapshot = target.snapshot
        key = (session_id, user_id, target.turn_id)
        async with self._pool.acquire() as conn, conn.transaction():
            existing = await conn.fetchrow(
                f"SELECT {_COLUMNS} FROM session_bookmarks b WHERE {_KEY} FOR UPDATE", *key
            )
            if existing is not None and existing["seq"] is not None:
                return SessionBookmark(**_bookmark_fields(existing)), False
            created = False
            if existing is None:
                try:
                    inserted = await conn.fetchrow(
                        """INSERT INTO session_bookmarks AS b
                            (session_id, user_id, turn_id, source_turn_id, role, sender,
                             excerpt, excerpt_truncated, message_at)
                        VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8, $9)
                        ON CONFLICT (session_id, user_id, turn_id) DO NOTHING
                        RETURNING b.id""",
                        *key,
                        target.source_turn_id,
                        snapshot.role,
                        dumps_jsonb(snapshot.sender) if snapshot.sender is not None else None,
                        scrub_text(snapshot.excerpt),
                        snapshot.excerpt_truncated,
                        snapshot.message_at,
                    )
                except asyncpg.ForeignKeyViolationError as exc:
                    raise BookmarkSessionGoneError(f"Session not found: {session_id}") from exc
                created = inserted is not None
            await conn.execute(_REFRESH_SEQ.format(scope=_KEY), *key)
            stored = await conn.fetchrow(
                f"SELECT {_COLUMNS} FROM session_bookmarks b WHERE {_KEY}", *key
            )
            if stored is None:
                raise BookmarkChangedError("The bookmark was removed while it was added; retry")
            return SessionBookmark(**_bookmark_fields(stored)), created

    async def remove(self, session_id: UUID, user_id: str, turn_id: str) -> bool:
        result = await self._pool.execute(
            "DELETE FROM session_bookmarks WHERE session_id=$1 AND user_id=$2 AND turn_id=$3",
            session_id,
            user_id,
            turn_id,
        )
        return result == "DELETE 1"

    async def list_for_session(self, session_id: UUID, user_id: str) -> list[SessionBookmark]:
        await self._pool.execute(
            _REFRESH_SEQ.format(scope="b.session_id = $1 AND b.user_id = $2"),
            session_id,
            user_id,
        )
        rows = await self._pool.fetch(
            f"""SELECT {_COLUMNS} FROM session_bookmarks b
            WHERE b.session_id=$1 AND b.user_id=$2
            ORDER BY b.created_at DESC, b.id DESC""",
            session_id,
            user_id,
        )
        return [SessionBookmark(**_bookmark_fields(row)) for row in rows]

    async def list_for_user(
        self, user_id: str, *, before: BookmarkCursor | None, limit: int | None
    ) -> list[SessionBookmarkListing]:
        await self._pool.execute(_REFRESH_SEQ.format(scope="b.user_id = $1"), user_id)
        rows = await self._pool.fetch(
            f"""SELECT {_COLUMNS}, s.name AS session_name,
                s.workload_config->>'persona' AS agent_name, s.coordination
            FROM session_bookmarks b JOIN sessions s ON s.id = b.session_id
            WHERE b.user_id=$1
              AND ($2::timestamptz IS NULL OR (b.created_at, b.id) < ($2, $3::bigint))
            ORDER BY b.created_at DESC, b.id DESC
            LIMIT $4""",
            user_id,
            before.created_at if before is not None else None,
            before.id if before is not None else None,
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
