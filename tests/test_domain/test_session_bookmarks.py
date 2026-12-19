"""Message bookmarks (LEX-3516): snapshot, service events and the fleet merge."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from niuu.adapters.inbound.forge_bookmark_feed import NodeBookmarks, merge_bookmarks
from volundr.domain.models import EventType
from volundr.domain.ports import SessionBookmarkRepository
from volundr.domain.services.session_bookmarks import SessionBookmarkService
from volundr.domain.services.session_events import EVENT_AUDIENCE, EventAudience
from volundr.domain.session_bookmarks import (
    BookmarkInProgressError,
    BookmarkSnapshot,
    BookmarkTargetError,
    SessionBookmark,
    SessionBookmarkListing,
    bookmark_target,
)


def turn(**overrides):
    base = {
        "id": "turn-1",
        "role": "assistant",
        "content": "  The fix is in place.  ",
        "created_at": "2026-12-19T10:00:00+00:00",
        "metadata": {
            "conversation_timeline": {
                "schema": 1,
                "seq": 42,
                "observed_at": "2026-12-19T10:00:00+00:00",
            }
        },
    }
    return {**base, **overrides}


class InMemoryBookmarks(SessionBookmarkRepository):
    """Same contract as the Postgres adapter (its real-PG test checks that one)."""

    def __init__(self) -> None:
        self.rows: dict[tuple[UUID, str, str], SessionBookmark] = {}
        self.next_id = 1
        self.sessions: dict[UUID, str] = {}
        # The durable log's conversation.turn rows: stored turn id -> seq.
        self.log_seqs: dict[str, int] = {}

    async def add(self, session_id, user_id, target):
        key = (session_id, user_id, target.turn_id)
        if key in self.rows:
            return self.rows[key], False
        row = SessionBookmark(
            **target.snapshot.model_dump(),
            id=self.next_id,
            session_id=session_id,
            turn_id=target.turn_id,
            seq=self.log_seqs.get(target.source_turn_id),
            created_at=datetime(2026, 12, 19, tzinfo=UTC) + timedelta(seconds=self.next_id),
        )
        self.next_id += 1
        self.rows[key] = row
        return row, True

    async def remove(self, session_id, user_id, turn_id):
        return self.rows.pop((session_id, user_id, turn_id), None) is not None

    async def list_for_session(self, session_id, user_id):
        rows = [r for (s, u, _), r in self.rows.items() if s == session_id and u == user_id]
        return sorted(rows, key=lambda r: r.id, reverse=True)

    async def list_for_user(self, user_id, *, before, limit):
        rows = sorted(
            (r for (_, u, _), r in self.rows.items() if u == user_id),
            key=lambda r: r.id,
            reverse=True,
        )
        rows = [r for r in rows if before is None or r.id < before]
        rows = rows if limit is None else rows[:limit]
        return [
            SessionBookmarkListing(
                **r.model_dump(), session_name=self.sessions.get(r.session_id, "s")
            )
            for r in rows
        ]


class TestTarget:
    def test_assistant_row(self):
        target = bookmark_target(turn(), excerpt_chars=280)
        assert (target.turn_id, target.source_turn_id) == ("turn-1", "turn-1")
        assert target.snapshot == BookmarkSnapshot(
            role="assistant",
            sender=None,
            excerpt="The fix is in place.",
            excerpt_truncated=False,
            message_at=datetime(2026, 12, 19, 10, tzinfo=UTC),
        )

    def test_a_projected_fragment_names_its_stored_turn(self):
        stamp = {**turn()["metadata"]["conversation_timeline"], "source_turn_id": "stored-7"}
        target = bookmark_target(
            turn(id="fragment-1", metadata={"conversation_timeline": stamp}), excerpt_chars=9
        )
        assert (target.turn_id, target.source_turn_id) == ("fragment-1", "stored-7")

    def test_user_row_keeps_sender_and_marks_the_cut(self):
        snap = bookmark_target(
            turn(role="user", content="abcdef", sender={"kind": "user"}, metadata={}),
            excerpt_chars=4,
        ).snapshot
        assert (snap.excerpt, snap.excerpt_truncated) == ("abcd", True)
        assert snap.sender == {"kind": "user"}

    def test_bad_time_and_missing_content_are_empty_not_errors(self):
        snap = bookmark_target(turn(content=None, created_at="yesterday"), excerpt_chars=5).snapshot
        assert (snap.excerpt, snap.message_at) == ("", None)
        assert bookmark_target(turn(created_at=None), excerpt_chars=5).snapshot.message_at is None

    def test_refuses_non_messages_and_unfinished_ones(self):
        with pytest.raises(BookmarkTargetError, match="user and assistant"):
            bookmark_target(turn(role="system"), excerpt_chars=5)
        with pytest.raises(BookmarkInProgressError):
            bookmark_target(turn(in_progress=True), excerpt_chars=5)
        with pytest.raises(BookmarkTargetError, match="no id"):
            bookmark_target(turn(id=""), excerpt_chars=5)
        with pytest.raises(ValueError, match="bookmark_excerpt_chars"):
            bookmark_target(turn(), excerpt_chars=0)


class TestService:
    @pytest.fixture
    def parts(self):
        repo = InMemoryBookmarks()
        broadcaster = SimpleNamespace(publish=AsyncMock())
        service = SessionBookmarkService(repo, broadcaster=broadcaster, excerpt_chars=280)
        return service, repo, broadcaster

    async def test_add_and_remove_publish_once_each_to_the_reader(self, parts):
        service, repo, broadcaster = parts
        repo.log_seqs["turn-1"] = 42
        sid = uuid4()
        first = await service.add(sid, "reader-a", turn())
        assert first.seq == 42
        again = await service.add(sid, "reader-a", turn(content="changed"))
        assert again == first  # idempotent: the stored bookmark is unchanged
        assert broadcaster.publish.await_count == 1
        event = broadcaster.publish.await_args.args[0]
        assert event.type is EventType.SESSION_BOOKMARK
        assert event.data["owner_id"] == "reader-a"
        assert event.data["bookmarked"] is True
        assert event.data["bookmark"]["turn_id"] == "turn-1"
        assert await service.remove(sid, "reader-a", "turn-1") is True
        assert await service.remove(sid, "reader-a", "turn-1") is False
        assert broadcaster.publish.await_count == 2
        removed = broadcaster.publish.await_args.args[0].data
        assert removed == {
            "session_id": str(sid),
            "owner_id": "reader-a",
            "turn_id": "turn-1",
            "bookmarked": False,
            "bookmark": None,
        }

    async def test_reader_scoped_like_read_state(self):
        assert EVENT_AUDIENCE[EventType.SESSION_BOOKMARK] is EventAudience.READER

    async def test_pages_newest_first(self, parts):
        service, _, _ = parts
        sid = uuid4()
        for i in range(5):
            await service.add(sid, "reader-a", turn(id=f"t{i}"))
        await service.add(sid, "reader-b", turn(id="other"))
        page = await service.list_for_user("reader-a", before=None, limit=2)
        assert [r.turn_id for r in page.items] == ["t4", "t3"]
        assert page.next_before == page.items[-1].id
        page = await service.list_for_user("reader-a", before=page.next_before, limit=2)
        assert [r.turn_id for r in page.items] == ["t2", "t1"]
        page = await service.list_for_user("reader-a", before=page.next_before, limit=2)
        assert [r.turn_id for r in page.items] == ["t0"] and page.next_before is None
        everything = await service.list_for_user("reader-a", before=None, limit=None)
        assert len(everything.items) == 5 and everything.next_before is None
        assert [r.turn_id for r in await service.list_for_session(sid, "reader-b")] == ["other"]

    async def test_bad_paging_and_config_raise(self, parts):
        service, repo, _ = parts
        with pytest.raises(ValueError, match="limit"):
            await service.list_for_user("r", before=None, limit=0)
        with pytest.raises(ValueError, match="before"):
            await service.list_for_user("r", before=0, limit=None)
        with pytest.raises(ValueError, match="bookmark_excerpt_chars"):
            SessionBookmarkService(repo, broadcaster=None, excerpt_chars=0)

    async def test_without_a_broadcaster_nothing_is_published(self, parts):
        _, repo, _ = parts
        service = SessionBookmarkService(repo, broadcaster=None, excerpt_chars=10)
        sid = uuid4()
        await service.add(sid, "r", turn())
        assert await service.remove(sid, "r", "turn-1")


def row(instance, ident, minute):
    return {
        "instance_id": instance,
        "id": ident,
        "created_at": f"2026-12-19T10:{minute:02d}:00+00:00",
    }


class TestFleetMerge:
    def test_newest_first_with_per_node_cursors(self):
        pages = {
            "a": NodeBookmarks([row("a", 9, 50), row("a", 8, 30)], has_more=True),
            "b": NodeBookmarks([row("b", 4, 40), row("b", 3, 10)], has_more=False),
        }
        items, cursor = merge_bookmarks(pages, previous={}, retry=set(), limit=2)
        assert [(i["instance_id"], i["id"]) for i in items] == [("a", 9), ("b", 4)]
        assert cursor == {"a": 9, "b": 4}

    def test_an_exhausted_node_leaves_the_cursor(self):
        pages = {
            "a": NodeBookmarks([row("a", 9, 50)], has_more=False),
            "b": NodeBookmarks([], has_more=False),
        }
        items, cursor = merge_bookmarks(pages, previous={}, retry=set(), limit=5)
        assert [i["id"] for i in items] == [9] and cursor is None

    def test_a_node_with_nothing_taken_keeps_its_position(self):
        pages = {
            "a": NodeBookmarks([row("a", 9, 50)], has_more=True),
            "b": NodeBookmarks([row("b", 4, 10)], has_more=False),
        }
        _, cursor = merge_bookmarks(pages, previous={"b": 7, "a": None}, retry=set(), limit=1)
        assert cursor == {"a": 9, "b": 7}

    def test_unanswered_nodes_are_retried_from_where_they_were(self):
        pages = {"a": NodeBookmarks([row("a", 9, 50)], has_more=False)}
        items, cursor = merge_bookmarks(pages, previous={"down": 12}, retry={"down"}, limit=None)
        assert len(items) == 1 and cursor == {"down": 12}

    def test_unparseable_times_sort_last(self):
        pages = {
            "a": NodeBookmarks([{"instance_id": "a", "id": 1, "created_at": "?"}], False),
            "b": NodeBookmarks([{"instance_id": "b", "id": 2}], False),
            "c": NodeBookmarks([row("c", 3, 1)], False),
        }
        items, _ = merge_bookmarks(pages, previous={}, retry=set(), limit=None)
        assert items[0]["instance_id"] == "c"
