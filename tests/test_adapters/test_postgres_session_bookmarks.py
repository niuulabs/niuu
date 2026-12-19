"""Row mapping and statement flow of the bookmark adapter (its SQL runs on real PG in the
integration suite, ``tests/integration/volundr/test_session_bookmarks_pg.py``)."""

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import asyncpg
import pytest

from niuu.domain.bookmark_cursor import BookmarkCursor
from volundr.adapters.outbound.postgres_session_bookmarks import (
    PostgresSessionBookmarkRepository,
)
from volundr.domain.session_bookmarks import (
    BookmarkChangedError,
    BookmarkSessionGoneError,
    BookmarkSnapshot,
    BookmarkTarget,
)

SID = uuid4()
NOW = datetime(2026, 12, 19, 10, tzinfo=UTC)


def row(**extra):
    base = {
        "id": 3,
        "session_id": SID,
        "turn_id": "t-1",
        "seq": 9,
        "role": "assistant",
        "sender": None,
        "excerpt": "hi",
        "excerpt_truncated": False,
        "message_at": NOW,
        "created_at": NOW,
    }
    return {**base, **extra}


def target(excerpt: str = "hi", sender=None) -> BookmarkTarget:
    return BookmarkTarget(
        turn_id="t-1",
        source_turn_id="stored-1",
        snapshot=BookmarkSnapshot(
            role="user",
            sender=sender if sender is not None else {"kind": "user"},
            excerpt=excerpt,
            excerpt_truncated=False,
        ),
    )


@pytest.fixture
def conn():
    return MagicMock(fetchrow=AsyncMock(), execute=AsyncMock())


@pytest.fixture
def pool(conn):
    @asynccontextmanager
    async def acquire():
        yield conn

    @asynccontextmanager
    async def transaction():
        yield

    conn.transaction = transaction
    return MagicMock(acquire=acquire, fetch=AsyncMock(), execute=AsyncMock())


async def test_a_new_bookmark_is_inserted_then_its_seq_refreshed(pool, conn):
    conn.fetchrow.side_effect = [None, {"id": 3}, row(sender=json.dumps({"kind": "user"}))]
    bookmark, created = await PostgresSessionBookmarkRepository(pool).add(SID, "reader", target())
    assert created and bookmark.sender == {"kind": "user"} and bookmark.seq == 9
    insert = conn.fetchrow.await_args_list[1].args
    assert insert[1:5] == (SID, "reader", "t-1", "stored-1")
    refresh = conn.execute.await_args.args
    assert "seq_checked_through" in refresh[0] and refresh[1:] == (SID, "reader", "t-1")


async def test_r1_item11_nul_is_scrubbed_before_insert(pool, conn):
    conn.fetchrow.side_effect = [None, {"id": 3}, row(seq=None)]
    await PostgresSessionBookmarkRepository(pool).add(
        SID, "reader", target(excerpt="a\x00b", sender={"kind": "user", "name": "x\x00y"})
    )
    insert = conn.fetchrow.await_args_list[1].args
    assert "\x00" not in insert[6] and "\\u0000" not in insert[6]
    assert "\x00" not in insert[7]


async def test_r1_item13_a_repeat_with_a_seq_runs_no_insert_and_no_refresh(pool, conn):
    conn.fetchrow.side_effect = [row(seq=9)]
    bookmark, created = await PostgresSessionBookmarkRepository(pool).add(SID, "reader", target())
    assert not created and bookmark.seq == 9
    assert conn.fetchrow.await_count == 1 and conn.execute.await_count == 0


async def test_r1_item9_a_repeat_without_seq_refreshes_it(pool, conn):
    conn.fetchrow.side_effect = [row(seq=None), row(seq=11)]
    bookmark, created = await PostgresSessionBookmarkRepository(pool).add(SID, "reader", target())
    assert not created and bookmark.seq == 11
    assert conn.fetchrow.await_count == 2 and conn.execute.await_count == 1


async def test_a_concurrent_insert_returns_the_stored_row(pool, conn):
    conn.fetchrow.side_effect = [None, None, row()]
    _, created = await PostgresSessionBookmarkRepository(pool).add(SID, "reader", target())
    assert not created


async def test_removed_while_added_is_typed(pool, conn):
    conn.fetchrow.side_effect = [None, None, None]
    with pytest.raises(BookmarkChangedError):
        await PostgresSessionBookmarkRepository(pool).add(SID, "reader", target())


async def test_add_for_a_deleted_session_is_typed(pool, conn):
    conn.fetchrow.side_effect = [None, asyncpg.ForeignKeyViolationError("fk")]
    with pytest.raises(BookmarkSessionGoneError):
        await PostgresSessionBookmarkRepository(pool).add(SID, "reader", target())


async def test_remove_reports_whether_a_row_went(pool):
    pool.execute.side_effect = ["DELETE 1", "DELETE 0"]
    repo = PostgresSessionBookmarkRepository(pool)
    assert await repo.remove(SID, "reader", "t-1") is True
    assert await repo.remove(SID, "reader", "t-1") is False
    assert pool.execute.await_args.args[1:] == (SID, "reader", "t-1")


async def test_lists_map_session_facts_and_bind_the_keyset(pool):
    pool.fetch.side_effect = [
        [row()],
        [
            row(
                session_name="s",
                agent_name="",
                coordination=json.dumps({"project_id": "p-1", "role": "worker"}),
            ),
            row(id=2, session_name="s", agent_name="Grace", coordination=None),
            row(id=1, session_name="s", agent_name=None, coordination={"role": "x"}),
        ],
    ]
    repo = PostgresSessionBookmarkRepository(pool)
    assert [b.message_at for b in await repo.list_for_session(SID, "reader")] == [NOW]
    # Each list first fills seqs the log now has, scoped to what it lists.
    assert pool.execute.await_args.args[1:] == (SID, "reader")
    position = BookmarkCursor.of(NOW, 4)
    listed = await repo.list_for_user("reader", before=position, limit=5)
    assert listed[0].project == {"id": "p-1", "role": "worker"} and listed[0].agent_name is None
    assert listed[1].agent_name == "Grace" and listed[1].project is None
    assert listed[2].project is None and listed[0].message_at == NOW
    assert pool.fetch.await_args.args[1:] == ("reader", NOW, 4, 5)
    assert pool.execute.await_args.args[1:] == ("reader",)
