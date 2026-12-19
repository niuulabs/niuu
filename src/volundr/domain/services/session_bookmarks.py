"""Per-user message bookmarks (LEX-3516): storage plus the reader-scoped live event.

Callers authorize the session first (the REST layer does, like read state). Every
change that alters a reader's bookmarks publishes ``session_bookmark`` on the session
event stream, delivered only to that reader, so their other devices update without
polling. A repeated add or remove changes nothing and publishes nothing.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from volundr.domain.models import EventType, RealtimeEvent
from volundr.domain.ports import EventBroadcaster, SessionBookmarkRepository
from volundr.domain.session_bookmarks import (
    SessionBookmark,
    SessionBookmarkPage,
    bookmark_target,
)


class SessionBookmarkService:
    def __init__(
        self,
        repository: SessionBookmarkRepository,
        *,
        broadcaster: EventBroadcaster | None,
        excerpt_chars: int,
    ) -> None:
        if excerpt_chars < 1:
            raise ValueError("bookmark_excerpt_chars must be at least 1")
        self._repository = repository
        self._broadcaster = broadcaster
        self._excerpt_chars = excerpt_chars

    async def add(self, session_id: UUID, user_id: str, turn: dict[str, Any]) -> SessionBookmark:
        """Bookmark the conversation row ``turn`` (already resolved for this session)."""
        target = bookmark_target(turn, excerpt_chars=self._excerpt_chars)
        bookmark, created = await self._repository.add(session_id, user_id, target)
        if created:
            await self._publish(
                session_id,
                user_id,
                bookmark.turn_id,
                bookmarked=True,
                bookmark=bookmark.model_dump(mode="json"),
            )
        return bookmark

    async def remove(self, session_id: UUID, user_id: str, turn_id: str) -> bool:
        removed = await self._repository.remove(session_id, user_id, turn_id)
        if removed:
            await self._publish(session_id, user_id, turn_id, bookmarked=False, bookmark=None)
        return removed

    async def list_for_session(self, session_id: UUID, user_id: str) -> list[SessionBookmark]:
        return await self._repository.list_for_session(session_id, user_id)

    async def list_for_user(
        self, user_id: str, *, before: int | None, limit: int | None
    ) -> SessionBookmarkPage:
        if limit is not None and limit < 1:
            raise ValueError("limit must be at least 1")
        if before is not None and before < 1:
            raise ValueError("before must be a positive bookmark id")
        # One extra row says whether an older page exists, without a second query.
        rows = await self._repository.list_for_user(
            user_id, before=before, limit=limit + 1 if limit is not None else None
        )
        if limit is None or len(rows) <= limit:
            return SessionBookmarkPage(items=rows, next_before=None)
        page = rows[:limit]
        return SessionBookmarkPage(items=page, next_before=page[-1].id)

    async def _publish(
        self,
        session_id: UUID,
        user_id: str,
        turn_id: str,
        *,
        bookmarked: bool,
        bookmark: dict[str, Any] | None,
    ) -> None:
        if self._broadcaster is None:
            return
        await self._broadcaster.publish(
            RealtimeEvent(
                type=EventType.SESSION_BOOKMARK,
                data={
                    "session_id": str(session_id),
                    # READER audience: ``owner_id`` is the reader, never the session owner.
                    "owner_id": user_id,
                    "turn_id": turn_id,
                    "bookmarked": bookmarked,
                    "bookmark": bookmark,
                },
                timestamp=datetime.now(UTC),
            )
        )
