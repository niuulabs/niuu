"""Real PostgreSQL contract for message bookmarks (LEX-3516), on CI's migrated test DB."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from volundr.adapters.outbound.pg_session_event_log import PostgresSessionEventLog
from volundr.adapters.outbound.postgres import PostgresSessionRepository
from volundr.adapters.outbound.postgres_session_bookmarks import (
    PostgresSessionBookmarkRepository,
)
from volundr.domain.models import GitSource, Session, SessionLogEntry, SessionStatus
from volundr.domain.projects import SessionCoordination
from volundr.domain.session_bookmarks import (
    BookmarkSessionGoneError,
    BookmarkSnapshot,
    BookmarkTarget,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]


def snapshot(turn_id: str, *, source: str | None = None, text: str = "hello") -> BookmarkTarget:
    return BookmarkTarget(
        turn_id=turn_id,
        source_turn_id=source or turn_id,
        snapshot=BookmarkSnapshot(
            role="user",
            sender={"kind": "user"},
            excerpt=text,
            excerpt_truncated=False,
            message_at=None,
        ),
    )


def stored_turn(session_id, seq: int, turn_id: str) -> SessionLogEntry:
    return SessionLogEntry(
        session_id=session_id,
        seq=seq,
        kind="conversation.turn",
        role="assistant",
        ts=datetime.now(UTC),
        payload={
            "type": "conversation.turn",
            "turn": {"id": turn_id, "role": "assistant", "content": "done"},
        },
    )


async def make_session(repo: PostgresSessionRepository, **extra) -> Session:
    session = Session(
        id=uuid4(),
        name=extra.pop("name", "bookmark-contract"),
        model="test",
        source=GitSource(repo="https://example.test/repo", branch="main"),
        status=SessionStatus.STOPPED,
        **extra,
    )
    await repo.create(session)
    return session


async def test_add_is_idempotent_and_remove_reports_change(txn_pool):
    sessions = PostgresSessionRepository(txn_pool)
    bookmarks = PostgresSessionBookmarkRepository(txn_pool)
    session = await make_session(sessions)

    await PostgresSessionEventLog(txn_pool).append(
        [stored_turn(session.id, 4, "other"), stored_turn(session.id, 9, "stored-1")]
    )

    first, created = await bookmarks.add(session.id, "reader-a", snapshot("t-1", source="stored-1"))
    assert created and first.turn_id == "t-1" and first.seq == 9  # its conversation.turn row
    assert first.sender == {"kind": "user"}
    again, created = await bookmarks.add(
        session.id, "reader-a", snapshot("t-1", source="stored-1", text="new")
    )
    assert not created and again == first  # the existing bookmark is kept unchanged
    assert await bookmarks.remove(session.id, "reader-a", "t-1") is True
    assert await bookmarks.remove(session.id, "reader-a", "t-1") is False
    readded, created = await bookmarks.add(session.id, "reader-a", snapshot("t-1"))
    assert created and readded.id > first.id and readded.seq is None  # no stored row "t-1"


async def test_lists_are_newest_first_per_reader_and_paged(txn_pool):
    sessions = PostgresSessionRepository(txn_pool)
    bookmarks = PostgresSessionBookmarkRepository(txn_pool)
    project = uuid4()
    one = await make_session(
        sessions,
        name="one",
        workload_config={"persona": "Grace"},
        coordination=SessionCoordination(project_id=project, role="worker"),
    )
    two = await make_session(sessions, name="two")
    for turn in ("a", "b"):
        await bookmarks.add(one.id, "reader-a", snapshot(turn))
    await bookmarks.add(two.id, "reader-a", snapshot("c"))
    await bookmarks.add(one.id, "reader-b", snapshot("a"))

    in_one = await bookmarks.list_for_session(one.id, "reader-a")
    assert [b.turn_id for b in in_one] == ["b", "a"]
    assert [b.turn_id for b in await bookmarks.list_for_session(one.id, "reader-b")] == ["a"]

    page = await bookmarks.list_for_user("reader-a", before=None, limit=2)
    assert [(b.session_name, b.turn_id) for b in page] == [("two", "c"), ("one", "b")]
    assert page[1].agent_name == "Grace"
    assert page[1].project == {"id": str(project), "role": "worker"}
    assert page[0].agent_name is None and page[0].project is None
    rest = await bookmarks.list_for_user("reader-a", before=page[-1].id, limit=None)
    assert [b.turn_id for b in rest] == ["a"]
    only_b = await bookmarks.list_for_user("reader-b", before=None, limit=None)
    assert [(b.session_name, b.turn_id) for b in only_b] == [("one", "a")]


async def test_bookmarks_go_with_their_session(txn_pool):
    sessions = PostgresSessionRepository(txn_pool)
    bookmarks = PostgresSessionBookmarkRepository(txn_pool)
    session = await make_session(sessions)
    await bookmarks.add(session.id, "reader-a", snapshot("t-1"))
    assert await sessions.delete(session.id)
    assert await bookmarks.list_for_user("reader-a", before=None, limit=None) == []
    with pytest.raises(BookmarkSessionGoneError):
        await bookmarks.add(session.id, "reader-a", snapshot("t-1"))
