"""The message log in a real PostgreSQL: locked, gone, full, and what its own log says (P-35)."""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio

from niuu.domain.message_log import NO_OUTCOME, LogQuery, MessageEntry, MessageOutcome
from niuu.domain.message_sender import session_sender
from tests.support.message_log import make_log
from tests.test_volundr.test_message_while_starting import OWNER, Forge, _serve
from volundr.adapters.inbound import rest
from volundr.adapters.outbound import pg_message_log
from volundr.adapters.outbound.pg_message_delivery import PostgresMessageDelivery
from volundr.adapters.outbound.pg_message_log import (
    PostgresMessageLog,
    PostgresMessageLogReader,
)
from volundr.adapters.outbound.startup_schema import apply_startup_migrations
from volundr.domain.models import SessionStatus

pytestmark = pytest.mark.integration
MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"
FILES = [MIGRATIONS / f"000137_message_log.{way}.sql" for way in ("up", "down")]
LIMIT = 0.5
#: Long enough to tell work that waits for a broken log from a slow machine.
WIDE_LIMIT = 1.5
SECRET = "the words of the message"
#: What breaks the log while everything else in the database works.
BREAK = {
    "locked": "BEGIN; LOCK TABLE message_log IN ACCESS EXCLUSIVE MODE",
    "gone": "ALTER TABLE message_log RENAME TO away",
    "full": """CREATE FUNCTION disk_full() RETURNS trigger LANGUAGE plpgsql AS
        $$ BEGIN RAISE EXCEPTION 'no space left on device' USING ERRCODE = '53100'; END $$;
        CREATE TRIGGER disk_full BEFORE INSERT ON message_log
        FOR EACH STATEMENT EXECUTE FUNCTION disk_full()""",
}


@pytest_asyncio.fixture
async def pool():
    dsn = os.environ.get("FORGE_HISTORY_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set FORGE_HISTORY_TEST_DATABASE_URL for isolated PostgreSQL checks")
    name = "forge_message_log_test_" + uuid4().hex
    admin = await asyncpg.connect(dsn)
    await admin.execute(f'CREATE DATABASE "{name}"')
    made = await asyncpg.create_pool(
        urlunsplit(urlsplit(dsn)._replace(path=f"/{name}")), min_size=2, max_size=8
    )
    try:
        await made.execute("CREATE TABLE sessions (id UUID PRIMARY KEY)")
        await made.execute((MIGRATIONS / "000070_message_delivery_claims.up.sql").read_text())
        async with made.acquire() as conn:
            await apply_startup_migrations(conn, FILES[:1])
        yield made
    finally:
        made.terminate()
        await admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
        await admin.close()


@pytest.fixture
def store(pool) -> PostgresMessageLog:
    return PostgresMessageLog(pool, write_timeout_seconds=LIMIT)


def entry(**more) -> MessageEntry:
    sender = session_sender(session_id=str(uuid4()), name="voice", host="Thor")
    given = {"sender": sender, "sender_proof": "credential", "request_id": "r1", "body": SECRET}
    return MessageEntry(uuid4(), **(given | more))


async def rows(pool) -> list[asyncpg.Record]:
    return await pool.fetch(
        """SELECT m.*, t.body FROM message_log m
           LEFT JOIN message_log_texts t ON t.entry_id = m.id ORDER BY m.sent_at"""
    )


async def test_an_entry_and_its_outcome(pool, store) -> None:
    sent = entry(session_name="target", session_owner="owner")
    await store.add("msg_1", sent, NO_OUTCOME)
    (row,) = await rows(pool)
    assert (row["outcome"], row["outcome_at"], row["body"]) == ("unknown", None, SECRET)
    assert row["sender_session_id"] == sent.sender_session_id
    await store.settle("msg_1", MessageOutcome("refused", 409, "session_stopping"))
    (row,) = await rows(pool)
    assert (row["outcome"], row["answer_status"]) == ("refused", 409)
    assert row["outcome_at"] >= row["sent_at"]


async def test_a_text_that_comes_with_the_answer(pool, store) -> None:
    await store.add("msg_1", entry(body=None, session_host="Spark"), NO_OUTCOME)
    await store.settle("msg_1", MessageOutcome("delivered", 200), body=SECRET)
    (row,) = await rows(pool)
    assert (row["outcome"], row["body"], row["session_host"]) == ("delivered", SECRET, "Spark")


async def test_what_postgres_cannot_store_is_cleaned_not_refused(pool, store) -> None:
    odd = "a\x00b\ud800" + "x" * 100_000
    sender = {"kind": "agent", "sub_kind": "automation", "name": odd}
    await store.add("msg_1", entry(body=odd, sender=sender, session_name=odd), NO_OUTCOME)
    (row,) = await rows(pool)
    assert len(row["body"]) == len(odd) and row["body"].startswith("a\ufffdb\ufffd")


async def test_a_text_is_in_no_statement_and_in_no_error(pool, store) -> None:
    """PostgreSQL logs statements, their values and the rows it refuses."""
    if not os.environ.get("PGLOG"):
        pytest.skip("Set PGLOG to the PostgreSQL server's log file")
    log = Path(os.environ["PGLOG"])
    await pool.execute(
        f"""ALTER DATABASE "{await pool.fetchval("SELECT current_database()")}"
            SET log_min_duration_statement = 0"""
    )
    await pool.expire_connections()
    before = log.stat().st_size
    await store.add("msg_1", entry(), NO_OUTCOME)
    with pytest.raises(asyncpg.UniqueViolationError):
        await store.add("msg_1", entry(), NO_OUTCOME)
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await store.settle("msg_none", NO_OUTCOME, body=SECRET)
    await asyncio.sleep(0.2)
    with log.open() as said:
        said.seek(before)
        found = said.read()
    assert "INSERT INTO message_log" in found and "msg_none" in found
    assert SECRET not in found


@pytest.mark.parametrize("how", BREAK)
async def test_a_broken_log_stops_no_message_and_nothing_else(pool, how, caplog) -> None:
    """Thirty at once, with the real receipts in the same pool."""
    caplog.set_level(logging.ERROR)
    store = PostgresMessageLog(pool, write_timeout_seconds=WIDE_LIMIT)
    log = make_log(store, write_timeout_seconds=WIDE_LIMIT)
    forge = Forge(deliveries=PostgresMessageDelivery(pool), message_log=log)
    session, broker = await forge.session(SessionStatus.RUNNING)
    await pool.execute("INSERT INTO sessions VALUES ($1)", session.id)
    breaker = await pool.acquire()
    clock = asyncio.get_running_loop().time
    with (
        patch.object(rest, "extract_principal", new=AsyncMock(return_value=OWNER)),
        patch.object(rest, "SEND_MESSAGE_ACK_GRACE_SECONDS", 3.0),
    ):
        async with _serve(forge.app, forge.port), _serve(broker.app, broker.port):
            await breaker.execute(BREAK[how])
            began = clock()
            sending = asyncio.gather(*(forge.send(session, SECRET) for _ in range(30)))
            await asyncio.sleep(0.1)
            asked = clock()
            assert await pool.fetchval("SELECT 1") == 1  # Forge's other work goes on
            assert clock() - asked < WIDE_LIMIT / 2
            answers = await sending
            took = clock() - began
    await pool.release(breaker)
    assert [a[:2] for a in answers] == [(200, "delivered")] * 30
    assert len(broker.ran) == 30
    assert took < WIDE_LIMIT + 2.0
    assert log.health()["gaps"] == 30
    assert SECRET not in caplog.text


async def test_a_time_out_leaves_nothing_behind(pool, store) -> None:
    """Neither a waiting statement nor a lost place in the pool."""
    log = make_log(store, write_timeout_seconds=LIMIT, pause_seconds=0.0)
    async with pool.acquire() as breaker:
        async with breaker.transaction():
            await breaker.execute("LOCK TABLE message_log IN ACCESS EXCLUSIVE MODE")
            for _ in range(3):
                await asyncio.gather(*(log.message(entry()).leaving() for _ in range(4)))
            await asyncio.sleep(LIMIT)
            waiting = await breaker.fetchval(
                """SELECT count(*) FROM pg_stat_activity
                   WHERE datname = current_database() AND wait_event_type = 'Lock'"""
            )
            assert waiting == 0
    assert log.health()["gaps"] == 12
    held = [await asyncio.wait_for(pool.acquire(), 2) for _ in range(8)]
    for conn in held:
        await pool.release(conn)
    assert await rows(pool) == []


async def test_the_migration_there_and_back_and_there(pool) -> None:
    """An old release knows nothing of it, so the way back keeps the entries."""
    store = PostgresMessageLog(pool, write_timeout_seconds=LIMIT)
    await store.add("msg_1", entry(), NO_OUTCOME)
    older = [MIGRATIONS / "000070_message_delivery_claims.up.sql"]
    async with pool.acquire() as conn:
        await apply_startup_migrations(conn, older)
        await apply_startup_migrations(conn, older + FILES[:1])
        assert len(await rows(pool)) == 1
        await conn.execute(FILES[1].read_text())
        await conn.execute(FILES[0].read_text())
    assert await rows(pool) == []


def reader(pool, *, page: int = 50, seconds: float = 5.0) -> PostgresMessageLogReader:
    return PostgresMessageLogReader(pool, page_entries=page, timeout_seconds=seconds)


async def ids(pool, **query) -> list[str]:
    return [kept.id for kept in (await reader(pool).read(LogQuery(**query))).entries]


async def aged(pool, entry_id: str, days: float) -> None:
    await pool.execute(
        "UPDATE message_log SET sent_at = sent_at - $2::interval WHERE id = $1",
        entry_id,
        timedelta(days=days),
    )


async def test_each_field_alone_and_together(pool, store) -> None:
    ios, voice = uuid4(), str(uuid4())
    by_voice = session_sender(session_id=voice, name="Lexi_Voice", host="Thor")
    await store.add(
        "m1",
        MessageEntry(
            ios, by_voice, "credential", "r", body="The 100% blue bird", session_name="iOS"
        ),
        NO_OUTCOME,
    )
    await store.add(
        "m2",
        MessageEntry(uuid4(), {"kind": "user"}, "named", "r", session_name="ios-two"),
        NO_OUTCOME,
    )
    await store.add("m3", entry(body="a red bird"), NO_OUTCOME)
    await aged(pool, "m3", 40)
    assert await ids(pool) == ["m2", "m1", "m3"]
    assert await ids(pool, sender="lexi_v") == ["m1"]
    # "_" and "%" stand for themselves.
    assert await ids(pool, sender="l_xi") == await ids(pool, words=("1%d",)) == []
    assert await ids(pool, sender=voice.upper()) == ["m1"]
    assert await ids(pool, sender="user") == ["m2"]
    assert await ids(pool, recipient="ios") == ["m2", "m1"]
    assert await ids(pool, recipient=str(ios)) == ["m1"]
    assert await ids(pool, words=("BIRD",)) == ["m1", "m3"]
    assert await ids(pool, words=("bird", "100%")) == ["m1"]
    assert await ids(pool, words=("bird",), recipient="ios", sender="voice") == ["m1"]
    now = await pool.fetchval("SELECT now()")
    assert await ids(pool, since=now - timedelta(days=1)) == ["m2", "m1"]
    assert await ids(pool, until=now - timedelta(days=1)) == ["m3"]
    assert (await reader(pool).read(LogQuery())).first_at < now - timedelta(days=39)


async def test_older_shows_each_entry_once_while_new_ones_arrive(pool, store) -> None:
    for number in range(11):
        await store.add(f"m{number:02}", entry(), NO_OUTCOME)
        await aged(pool, f"m{number:02}", (10 - number) // 4)
    # Three of the very same moment.
    await pool.execute("UPDATE message_log SET sent_at = now() - interval '5 h' WHERE id > 'm07'")
    seen, after, pages = [], None, 0
    while True:
        page = await reader(pool, page=3).read(LogQuery(after=after))
        await store.add(f"new{pages}", entry(), NO_OUTCOME)
        seen += [kept.id for kept in page.entries]
        pages += 1
        if not page.more:
            break
        after = (page.entries[-1].sent_at, page.entries[-1].id)
    assert pages == 4
    assert sorted(seen) == [f"m{number:02}" for number in range(11)]
    assert seen[:4] == ["m07", "m10", "m09", "m08"]


async def test_a_search_that_is_cut_off_says_how_far_it_came(pool, store) -> None:
    for number in range(3):
        await store.add(f"m{number}", entry(), NO_OUTCOME)
        await aged(pool, f"m{number}", number * 10)
    page = await reader(pool, seconds=1e-9).read(LogQuery(words=("nowhere",)))
    assert page.searched_back_to is not None and not page.entries
    for table in ("message_log", "message_log_texts"):
        async with pool.acquire() as breaker, breaker.transaction():
            await breaker.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
            page = await reader(pool, seconds=0.3).read(LogQuery())
            assert page.searched_back_to is not None
    assert (await reader(pool).read(LogQuery())).searched_back_to is None


async def test_the_databases_clock_says_what_the_newest_is(pool, store) -> None:
    await store.add("m1", entry(), NO_OUTCOME)

    class Behind(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) - timedelta(hours=1)

    with patch.object(pg_message_log, "datetime", Behind):
        assert await ids(pool) == ["m1"]


async def test_a_search_waits_for_a_connection_no_longer_than_for_anything_else(pool) -> None:
    held = [await pool.acquire() for _ in range(8)]
    began = asyncio.get_running_loop().time()
    page = await reader(pool, seconds=0.3).read(LogQuery())
    assert page.searched_back_to is not None
    assert asyncio.get_running_loop().time() - began < 1.0
    for conn in held:
        await pool.release(conn)


async def test_what_became_of_a_pending_message(pool, store) -> None:
    session_id, claim = uuid4(), uuid4()
    await pool.execute("INSERT INTO sessions VALUES ($1)", session_id)
    deliveries = PostgresMessageDelivery(pool)
    await deliveries.claim(session_id, "r1", "a" * 64, claim)
    sent = MessageEntry(session_id, {"kind": "user"}, "named", "r1")
    await store.add("m1", sent, MessageOutcome("pending", 202))

    async def later() -> str | None:
        return (await reader(pool).read(LogQuery())).entries[0].later

    assert await later() is None
    await deliveries.settle(session_id, "r1", claim, "delivered")
    assert await later() == "delivered"
    # The same numbers at another machine are another message.
    await pool.execute("UPDATE message_log SET session_host = 'Spark'")
    assert await later() is None
    # Unless its address led back here.
    await store.settle("m1", MessageOutcome("pending", 202), here=True)
    assert await later() == "delivered"
    await pool.execute("DELETE FROM sessions")  # the claim goes with it, the entry stays
    assert await later() is None
    assert (await ids(pool)) == ["m1"]


async def test_reading_holds_up_no_message(pool, store) -> None:
    """Readers wait for each other, so they never take more than one connection."""
    await store.add("m0", entry(), NO_OUTCOME)
    slow = reader(pool, seconds=1.0)
    async with pool.acquire() as breaker, breaker.transaction():
        await breaker.execute("LOCK TABLE message_log_texts IN ACCESS EXCLUSIVE MODE")
        reading = asyncio.gather(*(slow.read(LogQuery()) for _ in range(3)))
        await asyncio.sleep(0.2)
        assert pool.get_size() - pool.get_idle_size() == 2
        began = asyncio.get_running_loop().time()
        await store.add("m1", entry(body=None), NO_OUTCOME)
        assert asyncio.get_running_loop().time() - began < 0.5  # a reader holds on for 0.8 more
        await reading


async def test_who_waits_behind_other_searches_waits_no_longer_than_one(pool, store) -> None:
    await store.add("m0", entry(), NO_OUTCOME)
    slow = reader(pool, seconds=1.0)
    async with pool.acquire() as breaker, breaker.transaction():
        await breaker.execute("LOCK TABLE message_log_texts IN ACCESS EXCLUSIVE MODE")
        began = asyncio.get_running_loop().time()
        pages = await asyncio.gather(*(slow.read(LogQuery()) for _ in range(4)))
        assert asyncio.get_running_loop().time() - began < 2.0
    assert all(page.searched_back_to is not None for page in pages)
