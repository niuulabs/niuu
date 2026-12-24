"""The message log in Forge's own database, over Forge's own connections."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime, timedelta

import asyncpg

from niuu.domain.message_log import KeptEntry, LogPage, LogQuery, MessageEntry, MessageOutcome
from niuu.ports.message_log import MessageLogReader, MessageLogStore
from volundr.adapters.outbound._jsonb import dumps_jsonb, scrub_text


@asynccontextmanager
async def _transaction(
    pool: asyncpg.Pool, limit_seconds: float, begin: str = "BEGIN"
) -> AsyncIterator[asyncpg.Connection]:
    """Any fault, a cancelled use included, throws the connection away.

    Cleaning up a broken one would take time that nobody bounds; the pool opens a new one.
    PostgreSQL does not notice that a caller is gone while a statement waits for a lock, so
    each statement ends by itself, and so does handing the connection back.
    """
    limit = max(int(limit_seconds * 1000), 1)
    conn = await pool.acquire()
    try:
        await conn.execute(
            f"{begin}; SET LOCAL lock_timeout = {limit}; SET LOCAL statement_timeout = {limit}"
        )
        yield conn
        await conn.execute("COMMIT")
    except (asyncpg.LockNotAvailableError, asyncpg.QueryCanceledError) as exc:
        conn.terminate()
        raise TimeoutError(type(exc).__name__) from None
    except BaseException:
        conn.terminate()
        raise
    finally:
        await pool.release(conn, timeout=limit_seconds)


class PostgresMessageLog(MessageLogStore):
    def __init__(self, pool: asyncpg.Pool, *, write_timeout_seconds: float) -> None:
        self._pool = pool
        self._write_timeout = write_timeout_seconds

    def _transaction(self) -> AbstractAsyncContextManager[asyncpg.Connection]:
        return _transaction(self._pool, self._write_timeout)

    async def add(self, entry_id: str, entry: MessageEntry, outcome: MessageOutcome) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                """INSERT INTO message_log
                       (id, request_id, session_id, session_name, session_owner, session_host,
                        sender, sender_session_id, sender_proof, outcome, answer_status, reason,
                        outcome_at)
                   VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8, $9, $10, $11, $12,
                           CASE WHEN $11::integer IS NULL THEN NULL ELSE clock_timestamp() END)""",
                entry_id,
                entry.request_id,
                entry.session_id,
                scrub_text(entry.session_name),
                scrub_text(entry.session_owner),
                scrub_text(entry.session_host),
                dumps_jsonb(entry.sender),
                entry.sender_session_id,
                entry.sender_proof,
                outcome.outcome,
                outcome.answer_status,
                scrub_text(outcome.reason),
            )
            await self._add_text(conn, entry_id, entry.body)

    async def settle(
        self,
        entry_id: str,
        outcome: MessageOutcome,
        *,
        body: str | None = None,
        here: bool = False,
    ) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                """UPDATE message_log
                   SET outcome = $2, answer_status = $3, reason = $4,
                       outcome_at = clock_timestamp(),
                       session_host = CASE WHEN $5 THEN NULL ELSE session_host END
                   WHERE id = $1""",
                entry_id,
                outcome.outcome,
                outcome.answer_status,
                scrub_text(outcome.reason),
                here,
            )
            await self._add_text(conn, entry_id, body)

    @staticmethod
    async def _add_text(conn: asyncpg.Connection, entry_id: str, body: str | None) -> None:
        """With COPY, because PostgreSQL can log the values of any other statement."""
        if body is None:
            return
        await conn.copy_records_to_table(
            "message_log_texts",
            columns=["entry_id", "body"],
            records=[(entry_id, scrub_text(body))],
        )


#: One day at a time, newest first: a search that is cut off can then say how far it came.
_STRETCH = timedelta(days=1)

# OFFSET 0 keeps the words out of the text table: PostgreSQL would otherwise, for some days,
# choose to look through every text of the log instead of that day's.
_READ = """
SELECT m.*, t.body, d.status AS later
FROM message_log m
LEFT JOIN LATERAL (
    SELECT body FROM message_log_texts WHERE entry_id = m.id OFFSET 0
) t ON true
LEFT JOIN session_message_deliveries d
  ON m.outcome = 'pending' AND m.session_host IS NULL AND d.status <> 'pending'
 AND d.session_id = m.session_id AND d.request_id = m.request_id
WHERE m.sent_at >= $1 AND (m.sent_at, m.id) < ($2, $3)
  AND ($4 = '' OR m.sender->>'name' ILIKE $5 OR lower(m.sender->>'id') = lower($4)
       OR coalesce(m.sender->>'sub_kind', m.sender->>'kind') = lower($4))
  AND ($6 = '' OR m.session_name ILIKE $7 OR m.session_id::text = lower($6))
  AND (cardinality($8::text[]) = 0 OR t.body ILIKE ALL ($8::text[]))
ORDER BY m.sent_at DESC, m.id DESC
LIMIT $9
"""


class PostgresMessageLogReader(MessageLogReader):
    """One search at a time, on one connection, so that reading never slows sending down."""

    def __init__(self, pool: asyncpg.Pool, *, page_entries: int, timeout_seconds: float) -> None:
        self._pool = pool
        self._page_entries = page_entries
        self._timeout = timeout_seconds
        self._turn = asyncio.Lock()

    async def read(self, query: LogQuery) -> LogPage:
        found: list[KeptEntry] = []
        first_at: datetime | None = None
        start, start_id = query.after or (query.until, "")
        try:
            async with (
                asyncio.timeout(self._timeout),
                self._turn,  # in the limit too: who waits behind others is told so
                _transaction(self._pool, self._timeout, "BEGIN READ ONLY") as conn,
            ):
                # A general plan fetches the day's texts even when no word is searched.
                await conn.execute("SET LOCAL plan_cache_mode = force_custom_plan")
                # The entries carry the database's time, so it says what "now" is.
                now = await conn.fetchval("SELECT clock_timestamp()")
                start = min(start or now, now)
                first_at = await conn.fetchval("SELECT min(sent_at) FROM message_log")
                while len(found) <= self._page_entries:
                    # Days without any entry are skipped, not walked through.
                    newest = await conn.fetchval(
                        "SELECT max(sent_at) FROM message_log WHERE (sent_at, id) < ($1, $2)",
                        start,
                        start_id,
                    )
                    if newest is None or (query.since is not None and newest < query.since):
                        break
                    low = max(newest - _STRETCH, query.since or newest - _STRETCH)
                    rows = await conn.fetch(
                        _READ,
                        low,
                        start,
                        start_id,
                        query.sender,
                        _part(query.sender),
                        query.recipient,
                        _part(query.recipient),
                        [_part(word) for word in query.words],
                        self._page_entries + 1 - len(found),
                    )
                    found += [_kept(row) for row in rows]
                    start, start_id = low, ""
        except TimeoutError:
            return self._page(found, first_at, searched_back_to=start or datetime.now(UTC))
        return self._page(found, first_at)

    def _page(self, found: list[KeptEntry], first_at: datetime | None, **more: datetime) -> LogPage:
        shown = tuple(found[: self._page_entries])
        return LogPage(shown, more=len(found) > len(shown), first_at=first_at, **more)


def _part(value: str) -> str:
    """An ILIKE pattern for ``value`` anywhere, taken literally."""
    for special in ("\\", "%", "_"):
        value = value.replace(special, "\\" + special)
    return f"%{value}%"


def _kept(row: asyncpg.Record) -> KeptEntry:
    return KeptEntry(
        id=row["id"],
        sent_at=row["sent_at"],
        entry=MessageEntry(
            session_id=row["session_id"],
            sender=json.loads(row["sender"]),
            sender_proof=row["sender_proof"],
            request_id=row["request_id"],
            body=row["body"],
            session_name=row["session_name"],
            session_owner=row["session_owner"],
            session_host=row["session_host"],
        ),
        outcome=MessageOutcome(row["outcome"], row["answer_status"], row["reason"]),
        outcome_at=row["outcome_at"],
        later=row["later"],
    )
