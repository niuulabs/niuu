"""Per-user message bookmarks (LEX-3516): storage plus the reader-scoped change hint.

Callers authorize the session first (the REST layer does, like read state). Every
change that alters a reader's bookmarks publishes ``session_bookmark`` on the session
event stream, delivered only to that reader. The event is an invalidation hint, like
``session_read_state``: it names the session and turn but carries no state, and a
client answers it by re-reading that session's bookmarks. Hints for overlapping
changes may arrive in either order; the re-read after the last one is always current.
A repeated add or remove changes nothing and publishes nothing.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from volundr.domain.models import EventType, Principal, RealtimeEvent
from volundr.domain.ports import EventBroadcaster, SessionBookmarkRepository
from volundr.domain.session_bookmarks import (
    BIGINT_MAX,
    BookmarkCursor,
    SessionBookmark,
    SessionBookmarkListing,
    SessionBookmarkPage,
    bookmark_target,
)

#: Which of these sessions the reader may read now (a lost session hides its bookmarks).
ReadableSessions = Callable[[set[UUID]], Awaitable[set[UUID]]]


class SessionBookmarkService:
    def __init__(
        self,
        repository: SessionBookmarkRepository,
        *,
        broadcaster: EventBroadcaster | None,
        excerpt_chars: int,
        scan_batch: int,
    ) -> None:
        if excerpt_chars < 1:
            raise ValueError("bookmark_excerpt_chars must be at least 1")
        if scan_batch < 1:
            raise ValueError("bookmark_list_scan_batch must be at least 1")
        self._repository = repository
        self._broadcaster = broadcaster
        self._excerpt_chars = excerpt_chars
        self._scan_batch = scan_batch

    async def add(
        self, session_id: UUID, reader: Principal, turn: dict[str, Any]
    ) -> SessionBookmark:
        """Bookmark the conversation row ``turn`` (already resolved for this session)."""
        target = bookmark_target(turn, excerpt_chars=self._excerpt_chars)
        bookmark, created = await self._repository.add(session_id, reader.user_id, target)
        if created:
            await self._publish(session_id, reader, bookmark.turn_id)
        return bookmark

    async def remove(self, session_id: UUID, reader: Principal, turn_ids: list[str]) -> str | None:
        """Remove the first of ``turn_ids`` the reader has bookmarked; return it, or None."""
        for turn_id in turn_ids:
            if await self._repository.remove(session_id, reader.user_id, turn_id):
                await self._publish(session_id, reader, turn_id)
                return turn_id
        return None

    async def list_for_session(self, session_id: UUID, user_id: str) -> list[SessionBookmark]:
        return await self._repository.list_for_session(session_id, user_id)

    async def list_for_user(
        self,
        user_id: str,
        *,
        before: BookmarkCursor | None,
        limit: int | None,
        readable: ReadableSessions,
    ) -> SessionBookmarkPage:
        """One newest-first page of the bookmarks on sessions the reader may read now.

        Rows on sessions the reader can no longer read are skipped before the page is
        counted, so a page is full unless the list is exhausted.
        """
        if limit is not None and not 1 <= limit < BIGINT_MAX:
            raise ValueError(f"limit must be between 1 and {BIGINT_MAX - 1}")
        page: list[SessionBookmarkListing] = []
        position = before
        # One decision per session per request, asked only for sessions not seen yet.
        decided: dict[UUID, bool] = {}
        while True:
            # Every batch reads at least a full page plus one, and at least
            # bookmark_list_scan_batch rows, however few slots are left: a run of rows on
            # sessions the reader lost costs one query per batch, not one per row.
            want = max(limit + 1, self._scan_batch) if limit is not None else None
            rows = await self._repository.list_for_user(user_id, before=position, limit=want)
            unknown = {row.session_id for row in rows} - decided.keys()
            if unknown:
                allowed = await readable(unknown)
                decided.update({session_id: session_id in allowed for session_id in unknown})
            page.extend(row for row in rows if decided[row.session_id])
            if want is None or len(rows) < want or len(page) > limit:
                break
            position = rows[-1].cursor
        if limit is None or len(page) <= limit:
            return SessionBookmarkPage(items=page, next_before=None)
        page = page[:limit]
        return SessionBookmarkPage(items=page, next_before=page[-1].cursor.token())

    async def _publish(self, session_id: UUID, reader: Principal, turn_id: str) -> None:
        if self._broadcaster is None:
            return
        await self._broadcaster.publish(
            RealtimeEvent(
                type=EventType.SESSION_BOOKMARK,
                data={
                    "session_id": str(session_id),
                    # READER audience: ``owner_id`` is the reader, never the session owner.
                    "owner_id": reader.user_id,
                    "tenant_id": reader.tenant_id or "",
                    "turn_id": turn_id,
                },
                timestamp=datetime.now(UTC),
            )
        )
