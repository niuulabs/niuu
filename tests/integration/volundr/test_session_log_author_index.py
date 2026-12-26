"""Real-PG: the author read of a restarting broker goes through its own index.

Postgres uses a partial index only when the query states the index's predicate, so the
migration and the adapter must agree word for word. Nothing else fails when they drift
apart: the read is only slow again, which made a long session refuse its peers' messages.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from volundr.adapters.outbound.pg_session_event_log import PostgresSessionEventLog
from volundr.domain.models import SessionLogEntry

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

ADA = {"user_id": "u-ada", "display_name": "Ada"}


class _RecordingPool:
    """The pool, keeping the statement the adapter really sent."""

    def __init__(self, pool) -> None:
        self._pool = pool
        self.sql = ""

    async def fetch(self, sql, *args):
        self.sql = sql
        return await self._pool.fetch(sql, *args)


async def _append(pool, sid, frames) -> None:
    now = datetime.now(UTC)
    await PostgresSessionEventLog(pool).append(
        [
            SessionLogEntry(session_id=sid, seq=seq, kind=kind, payload=payload, ts=now)
            for seq, (kind, payload) in enumerate(frames, start=1)
        ]
    )


async def test_the_author_read_returns_every_authored_human_message(txn_pool):
    sid, other = uuid4(), uuid4()
    await _append(
        txn_pool,
        sid,
        [
            ("user", {"type": "user", "author": ADA, "content": "hi"}),
            ("user", {"type": "user", "content": "a tool result"}),
            ("user", {"type": "user", "author": None}),
            ("user_confirmed", {"type": "user_confirmed", "author": ADA}),
            ("conversation.turn", {"type": "conversation.turn", "author": ADA}),
            ("user", {"type": "user", "author": ADA}),
        ],
    )
    await _append(txn_pool, other, [("user", {"type": "user", "author": ADA})])
    log = PostgresSessionEventLog(txn_pool)
    human, author = frozenset({"user", "user_confirmed"}), frozenset({"author"})

    rows = await log.read_after_kinds(sid, kinds=human, payload_keys=author)
    page = await log.read_after_kinds(sid, after_seq=1, limit=1, kinds=human, payload_keys=author)
    confirmed = await log.read_after_kinds(
        sid, kinds=frozenset({"user_confirmed"}), payload_keys=author
    )
    turns = await log.read_after_kinds(
        sid, kinds=human | {"conversation.turn"}, payload_keys=author
    )

    assert [(r.seq, r.payload) for r in rows] == [(seq, {"author": ADA}) for seq in (1, 4, 6)]
    assert [r.seq for r in page] == [4]
    assert [r.seq for r in confirmed] == [4]
    assert [r.seq for r in turns] == [1, 4, 5, 6]


async def test_the_author_read_uses_its_index_in_a_generic_plan(txn_pool):
    """A pooled connection soon plans without the parameter values: the index must still fit."""
    sid = uuid4()
    await _append(txn_pool, sid, [("user", {"type": "user", "author": ADA})])
    pool = _RecordingPool(txn_pool)
    await PostgresSessionEventLog(pool).read_after_kinds(
        sid, kinds=frozenset({"user", "user_confirmed"}), payload_keys=frozenset({"author"})
    )

    await txn_pool.execute(f"PREPARE author_read(uuid, bigint, int, text[], text[]) AS {pool.sql}")
    # Tiny tables are scanned whole; the question is whether the index can serve the read.
    await txn_pool.execute("SET LOCAL enable_seqscan = off")
    await txn_pool.execute("SET LOCAL plan_cache_mode = force_generic_plan")
    plan = await txn_pool.fetch(
        "EXPLAIN (FORMAT JSON) EXECUTE author_read("
        f"'{sid}', 0, 1000, '{{user,user_confirmed}}', '{{author}}')"
    )
    await txn_pool.execute("DEALLOCATE author_read")

    assert "idx_session_event_log_author" in json.dumps([row[0] for row in plan])
