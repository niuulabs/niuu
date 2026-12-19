"""Row mapping of the bookmark adapter (its SQL runs against real PG in the integration suite)."""

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import asyncpg
import pytest

from volundr.adapters.outbound.postgres_session_bookmarks import (
    PostgresSessionBookmarkRepository,
)
from volundr.domain.session_bookmarks import (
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


def snap() -> BookmarkTarget:
    return BookmarkTarget(
        turn_id="t-1",
        source_turn_id="stored-1",
        snapshot=BookmarkSnapshot(
            role="user", sender={"kind": "user"}, excerpt="hi", excerpt_truncated=False
        ),
    )


@pytest.fixture
def pool():
    return MagicMock(fetchrow=AsyncMock(), fetch=AsyncMock(), execute=AsyncMock())


async def test_add_maps_the_row_and_the_insert_flag(pool):
    pool.fetchrow.return_value = row(sender=json.dumps({"kind": "user"}), created=True)
    bookmark, created = await PostgresSessionBookmarkRepository(pool).add(SID, "reader", snap())
    assert created and bookmark.sender == {"kind": "user"} and bookmark.id == 3
    args = pool.fetchrow.await_args.args
    assert args[1:5] == (SID, "reader", "t-1", "stored-1")
    assert json.loads(args[6]) == {"kind": "user"}


async def test_add_for_a_deleted_session_is_typed(pool):
    pool.fetchrow.side_effect = asyncpg.ForeignKeyViolationError("fk")
    with pytest.raises(BookmarkSessionGoneError):
        await PostgresSessionBookmarkRepository(pool).add(SID, "reader", snap())


async def test_remove_reports_whether_a_row_went(pool):
    pool.execute.side_effect = ["DELETE 1", "DELETE 0"]
    repo = PostgresSessionBookmarkRepository(pool)
    assert await repo.remove(SID, "reader", "t-1") is True
    assert await repo.remove(SID, "reader", "t-1") is False


async def test_lists_map_session_facts(pool):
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
    assert [b.turn_id for b in await repo.list_for_session(SID, "reader")] == ["t-1"]
    listed = await repo.list_for_user("reader", before=None, limit=5)
    assert listed[0].project == {"id": "p-1", "role": "worker"} and listed[0].agent_name is None
    assert listed[1].agent_name == "Grace" and listed[1].project is None
    assert listed[2].project is None
    assert pool.fetch.await_args.args[1:] == ("reader", None, 5)
