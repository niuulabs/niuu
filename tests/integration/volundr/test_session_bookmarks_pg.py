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

MESSAGE_AT = datetime(2026, 12, 19, 9, 2, 3, 456789, tzinfo=UTC)


def snapshot(
    turn_id: str, *, source: str | None = None, text: str = "hello", sender=None
) -> BookmarkTarget:
    return BookmarkTarget(
        turn_id=turn_id,
        source_turn_id=source or turn_id,
        snapshot=BookmarkSnapshot(
            role="user",
            sender=sender or {"kind": "user"},
            excerpt=text,
            excerpt_truncated=False,
            message_at=MESSAGE_AT,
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
    assert first.sender == {"kind": "user"} and first.message_at == MESSAGE_AT
    again, created = await bookmarks.add(
        session.id, "reader-a", snapshot("t-1", source="stored-1", text="new")
    )
    assert not created and again == first  # the existing bookmark is kept unchanged
    assert await bookmarks.remove(session.id, "reader-a", "t-1") is True
    assert await bookmarks.remove(session.id, "reader-a", "t-1") is False


async def test_r1_item9_a_seq_written_later_is_listed_and_kept(txn_pool):
    sessions = PostgresSessionRepository(txn_pool)
    bookmarks = PostgresSessionBookmarkRepository(txn_pool)
    log = PostgresSessionEventLog(txn_pool)
    session = await make_session(sessions)
    early, _ = await bookmarks.add(session.id, "reader-a", snapshot("t-1", source="late"))
    assert early.seq is None  # the log row is not written yet
    await log.append([stored_turn(session.id, 21, "late")])
    assert (await bookmarks.list_for_session(session.id, "reader-a"))[0].seq == 21
    stored = await txn_pool.fetchrow(
        "SELECT seq, seq_checked_through FROM session_bookmarks "
        "WHERE session_id=$1 AND turn_id='t-1'",
        session.id,
    )
    assert (stored["seq"], stored["seq_checked_through"]) == (21, 21)  # the list kept it
    repeat, created = await bookmarks.add(session.id, "reader-a", snapshot("t-1", source="late"))
    assert not created and repeat.seq == 21


async def test_r2_item12_a_missing_seq_is_searched_only_in_new_log_rows(txn_pool):
    sessions = PostgresSessionRepository(txn_pool)
    bookmarks = PostgresSessionBookmarkRepository(txn_pool)
    log = PostgresSessionEventLog(txn_pool)
    session = await make_session(sessions)
    await log.append([stored_turn(session.id, 5, "other")])
    await bookmarks.add(session.id, "reader-a", snapshot("t-1", source="never"))
    await bookmarks.list_for_user("reader-a", before=None, limit=None)
    checked = await txn_pool.fetchval(
        "SELECT seq_checked_through FROM session_bookmarks WHERE session_id=$1", session.id
    )
    assert checked == 5  # the next list searches only rows after seq 5
    # A row for the source below the checked mark is not searched again (it was already).
    await txn_pool.execute(
        "UPDATE session_bookmarks SET seq_checked_through = 99 WHERE session_id=$1", session.id
    )
    await log.append([stored_turn(session.id, 50, "never")])
    listed = await bookmarks.list_for_session(session.id, "reader-a")
    assert listed[0].seq is None
    await log.append([stored_turn(session.id, 120, "never")])
    assert (await bookmarks.list_for_session(session.id, "reader-a"))[0].seq == 120


async def test_r2_item13_a_repeat_put_with_a_seq_does_not_look_it_up_again(txn_pool):
    sessions = PostgresSessionRepository(txn_pool)
    bookmarks = PostgresSessionBookmarkRepository(txn_pool)
    log = PostgresSessionEventLog(txn_pool)
    session = await make_session(sessions)
    await log.append([stored_turn(session.id, 9, "src")])
    first, _ = await bookmarks.add(session.id, "reader-a", snapshot("t", source="src"))
    assert first.seq == 9
    # Rewrite the log under it: a repeat that looked the seq up again would see 30.
    await txn_pool.execute(
        "DELETE FROM session_event_log WHERE session_id=$1 AND seq=9", session.id
    )
    await log.append([stored_turn(session.id, 30, "src")])
    repeat, created = await bookmarks.add(session.id, "reader-a", snapshot("t", source="src"))
    assert not created and repeat.seq == 9
    listed = await bookmarks.list_for_user("reader-a", before=None, limit=None)
    assert [b.seq for b in listed if b.session_id == session.id] == [9]


async def test_r1_item12_same_source_in_two_sessions_takes_each_sessions_seq(txn_pool):
    sessions = PostgresSessionRepository(txn_pool)
    bookmarks = PostgresSessionBookmarkRepository(txn_pool)
    log = PostgresSessionEventLog(txn_pool)
    one, two = await make_session(sessions), await make_session(sessions)
    await log.append([stored_turn(one.id, 3, "same")])
    await log.append([stored_turn(two.id, 8, "same")])
    a, _ = await bookmarks.add(one.id, "reader-a", snapshot("row", source="same"))
    b, _ = await bookmarks.add(two.id, "reader-a", snapshot("row", source="same"))
    assert (a.seq, b.seq) == (3, 8)


async def test_r1_item12_removing_one_readers_bookmark_keeps_the_others(txn_pool):
    sessions = PostgresSessionRepository(txn_pool)
    bookmarks = PostgresSessionBookmarkRepository(txn_pool)
    one, two = await make_session(sessions), await make_session(sessions)
    for session in (one, two):
        for user in ("reader-a", "reader-b"):
            await bookmarks.add(session.id, user, snapshot("shared"))
    assert await bookmarks.remove(one.id, "reader-a", "shared")
    left = await txn_pool.fetch(
        "SELECT session_id, user_id FROM session_bookmarks WHERE session_id = ANY($1::uuid[])",
        [one.id, two.id],
    )
    assert {(r["session_id"], r["user_id"]) for r in left} == {
        (one.id, "reader-b"),
        (two.id, "reader-a"),
        (two.id, "reader-b"),
    }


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
    assert page[1].agent_name == "Grace" and page[1].message_at == MESSAGE_AT
    assert page[1].project == {"id": str(project), "role": "worker"}
    assert page[0].agent_name is None and page[0].project is None
    rest = await bookmarks.list_for_user("reader-a", before=page[-1].cursor, limit=None)
    assert [b.turn_id for b in rest] == ["a"]
    only_b = await bookmarks.list_for_user("reader-b", before=None, limit=None)
    assert [(b.session_name, b.turn_id) for b in only_b] == [("one", "a")]


async def test_r1_item5_order_and_keyset_are_created_at_then_id(txn_pool):
    sessions = PostgresSessionRepository(txn_pool)
    bookmarks = PostgresSessionBookmarkRepository(txn_pool)
    session = await make_session(sessions)
    for turn in ("x", "y", "z"):
        await bookmarks.add(session.id, "reader-a", snapshot(turn))
    # Make ids disagree with times: x newest by time though inserted first.
    await txn_pool.execute(
        "UPDATE session_bookmarks SET created_at = created_at + interval '1 hour' "
        "WHERE session_id=$1 AND turn_id='x'",
        session.id,
    )
    listed = await bookmarks.list_for_user("reader-a", before=None, limit=None)
    assert [b.turn_id for b in listed if b.session_id == session.id] == ["x", "z", "y"]
    after_x = await bookmarks.list_for_user("reader-a", before=listed[0].cursor, limit=1)
    assert [b.turn_id for b in after_x] == ["z"]


async def test_r1_item11_nul_text_is_stored_scrubbed(txn_pool):
    sessions = PostgresSessionRepository(txn_pool)
    bookmarks = PostgresSessionBookmarkRepository(txn_pool)
    session = await make_session(sessions)
    stored, _ = await bookmarks.add(
        session.id,
        "reader-a",
        snapshot("t", text="a\x00b", sender={"kind": "agent", "name": "x\x00y"}),
    )
    assert "\x00" not in stored.excerpt and "\x00" not in stored.sender["name"]


async def test_bookmarks_go_with_their_session(txn_pool):
    sessions = PostgresSessionRepository(txn_pool)
    bookmarks = PostgresSessionBookmarkRepository(txn_pool)
    session = await make_session(sessions)
    await bookmarks.add(session.id, "reader-a", snapshot("t-1"))
    assert await sessions.delete(session.id)
    assert await bookmarks.list_for_user("reader-a", before=None, limit=None) == []
    with pytest.raises(BookmarkSessionGoneError):
        await bookmarks.add(session.id, "reader-a", snapshot("t-1"))
