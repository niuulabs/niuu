"""Tests for the PostgresSessionEventLog adapter."""

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
import pytest

from volundr.adapters.outbound.pg_session_event_log import PostgresSessionEventLog
from volundr.domain.models import SessionLogEntry


def _make_entry(**overrides) -> SessionLogEntry:
    defaults = {
        "session_id": uuid4(),
        "seq": 1,
        "kind": "assistant",
        "payload": {"type": "assistant", "content": [{"type": "text", "text": "hi"}]},
        "ts": datetime.now(UTC),
        "role": "assistant",
        "request_id": "forge-web-1",
    }
    defaults.update(overrides)
    return SessionLogEntry(**defaults)


class TestAppend:
    async def test_append_uses_executemany_with_conflict_clause(self):
        pool = AsyncMock()
        log = PostgresSessionEventLog(pool)
        sid = uuid4()
        entries = [_make_entry(session_id=sid, seq=i) for i in range(3)]

        submitted = await log.append(entries)

        assert submitted == 3
        pool.executemany.assert_called_once()
        sql, args = pool.executemany.call_args[0]
        assert "INSERT INTO session_event_log" in sql
        assert "ON CONFLICT (session_id, seq) DO NOTHING" in sql
        assert len(args) == 3
        # payload is serialized to a JSON string for the JSONB column
        assert isinstance(args[0][5], str)

    async def test_append_empty_is_noop(self):
        pool = AsyncMock()
        log = PostgresSessionEventLog(pool)

        submitted = await log.append([])

        assert submitted == 0
        pool.executemany.assert_not_called()


class TestNulSanitization:
    """PostgreSQL text/JSONB cannot store U+0000 or lone surrogates; the payload
    AND the text columns must be sanitized (U+FFFD) so a poisoned frame never
    wedges the whole executemany batch (the real bug)."""

    NUL = chr(0)
    SUR = chr(0xD800)
    R = "�"

    @staticmethod
    async def _row_args(**entry_overrides) -> tuple:
        pool = AsyncMock()
        log = PostgresSessionEventLog(pool)
        await log.append([_make_entry(**entry_overrides)])
        return pool.executemany.call_args[0][1][0]  # first row's arg tuple

    async def _payload(self, payload: dict) -> dict:
        args = await self._row_args(payload=payload)
        return json.loads(args[5])

    async def test_nul_in_string_value_replaced(self):
        decoded = await self._payload({"text": f"crash{self.NUL}dump"})
        assert decoded == {"text": f"crash{self.R}dump"}

    async def test_nul_nested_in_dict_and_list_replaced(self):
        decoded = await self._payload(
            {
                "outer": {"inner": f"a{self.NUL}b"},
                "items": [f"x{self.NUL}y", {"deep": f"p{self.NUL}q"}],
            }
        )
        assert decoded["outer"]["inner"] == f"a{self.R}b"
        assert decoded["items"] == [f"x{self.R}y", {"deep": f"p{self.R}q"}]

    async def test_nul_in_dict_key_replaced(self):
        decoded = await self._payload({f"ke{self.NUL}y": "value"})
        assert decoded == {f"ke{self.R}y": "value"}

    async def test_lone_surrogate_replaced(self):
        decoded = await self._payload({"text": f"p{self.SUR}q"})
        assert decoded == {"text": f"p{self.R}q"}

    async def test_text_columns_kind_role_request_id_sanitized(self):
        # The plain text columns ($3/$4/$5) also 500 on a NUL — scrub them too.
        args = await self._row_args(
            kind=f"assi{self.NUL}stant",
            role=f"u{self.SUR}ser",
            request_id=f"req{self.NUL}id",
        )
        assert args[2] == f"assi{self.R}stant"  # kind
        assert args[3] == f"u{self.R}ser"  # role
        assert args[4] == f"req{self.R}id"  # request_id

    async def test_valid_unicode_preserved(self):
        decoded = await self._payload({"text": "café — 日本語 😀"})
        assert decoded == {"text": "café — 日本語 😀"}

    async def test_no_nul_payload_unchanged_byte_for_byte(self):
        payload = {"type": "assistant", "content": [{"type": "text", "text": "hi"}]}
        args = await self._row_args(payload=payload)
        assert args[5] == json.dumps(payload)

    async def test_append_retries_scrubbed_when_insert_still_raises(self):
        # Defensive layer: a still-thrown UntranslatableCharacterError must NOT
        # 500 + drop the batch — append retries with a force-scrubbed payload.
        pool = AsyncMock()
        pool.executemany = AsyncMock(
            side_effect=[asyncpg.exceptions.UntranslatableCharacterError("boom"), None]
        )
        log = PostgresSessionEventLog(pool)

        submitted = await log.append([_make_entry(payload={"text": "ok"})])

        assert submitted == 1
        assert pool.executemany.await_count == 2  # initial + scrubbed retry


class TestReadAfter:
    async def test_read_after_queries_by_cursor_ordered(self):
        sid = uuid4()
        ts = datetime.now(UTC)
        pool = AsyncMock()
        pool.fetch.return_value = [
            {
                "session_id": sid,
                "seq": 5,
                "kind": "content_block_delta",
                "role": None,
                "request_id": "r1",
                "payload": {"delta": {"text": "x"}},
                "blob_refs": None,
                "ts": ts,
            }
        ]
        log = PostgresSessionEventLog(pool)

        entries = await log.read_after(sid, after_seq=4, limit=10)

        sql, *params = pool.fetch.call_args[0]
        assert "seq > $2" in sql
        assert "ORDER BY seq ASC" in sql
        assert params == [sid, 4, 10]
        assert len(entries) == 1
        assert entries[0].seq == 5
        assert entries[0].kind == "content_block_delta"
        assert entries[0].payload == {"delta": {"text": "x"}}

    async def test_read_after_decodes_json_string_payload(self):
        sid = uuid4()
        pool = AsyncMock()
        pool.fetch.return_value = [
            {
                "session_id": sid,
                "seq": 1,
                "kind": "tool_result",
                "role": "user",
                "request_id": None,
                "payload": '{"tool_use_id": "abc", "content": "ok"}',
                "blob_refs": None,
                "ts": datetime.now(UTC),
            }
        ]
        log = PostgresSessionEventLog(pool)

        entries = await log.read_after(sid)

        assert entries[0].payload == {"tool_use_id": "abc", "content": "ok"}

    async def test_read_after_excluding_filters_kinds_in_the_query(self):
        sid = uuid4()
        pool = AsyncMock()
        pool.fetch.return_value = []
        log = PostgresSessionEventLog(pool)

        await log.read_after_excluding(
            sid, after_seq=7, limit=20, exclude_kinds=frozenset({"terminal_frame", "claude_hook"})
        )

        sql, *params = pool.fetch.call_args[0]
        assert "kind <> ALL($4::text[])" in sql and "ORDER BY seq ASC" in sql
        assert params == [sid, 7, 20, ["claude_hook", "terminal_frame"]]

    async def test_read_after_kinds_keeps_only_those_kinds_in_the_query(self):
        sid = uuid4()
        pool = AsyncMock()
        pool.fetch.return_value = []
        log = PostgresSessionEventLog(pool)

        await log.read_after_kinds(
            sid, after_seq=3, limit=50, kinds=frozenset({"user", "peer_message"})
        )

        sql, *params = pool.fetch.call_args[0]
        assert "kind = ANY($4::text[])" in sql and "ORDER BY seq ASC" in sql
        assert params == [sid, 3, 50, ["peer_message", "user"]]

    async def test_read_after_kinds_projects_payload_keys_in_the_query(self):
        """Only the named keys leave Postgres; the blobs of the rest are not fetched."""
        sid = uuid4()
        kept_sha, dropped_sha = "a" * 64, "b" * 64
        payload = json.dumps({"author": {"user_id": f"niuu-blob:v1:{kept_sha}"}})
        pool = AsyncMock()
        pool.fetch.side_effect = [
            [
                {
                    "session_id": sid,
                    "seq": 4,
                    "kind": "user",
                    "role": None,
                    "request_id": None,
                    "ts": datetime.now(UTC),
                    "blob_refs": [dropped_sha, kept_sha],
                    "payload": payload,
                }
            ],
            [{"session_id": sid, "sha256": kept_sha, "encoding": "ascii", "data": b"u-ada"}],
        ]
        log = PostgresSessionEventLog(pool)

        rows = await log.read_after_kinds(
            sid,
            after_seq=3,
            limit=50,
            kinds=frozenset({"user", "user_confirmed"}),
            payload_keys=frozenset({"author"}),
        )

        sql, *params = pool.fetch.call_args_list[0][0]
        assert "jsonb_each(l.payload)" in sql and "e.key = ANY($5::text[])" in sql
        assert "WHERE payload IS NOT NULL" in sql and "ORDER BY seq ASC" in sql
        assert params == [sid, 3, 50, ["user", "user_confirmed"], ["author"]]
        _blob_sql, _sessions, hashes = pool.fetch.call_args_list[1][0]
        assert hashes == [kept_sha]
        assert [(row.seq, row.payload) for row in rows] == [(4, {"author": {"user_id": "u-ada"}})]

    @pytest.mark.parametrize(
        ("kinds", "keys", "indexed"),
        [
            ({"user", "user_confirmed"}, {"author"}, True),
            ({"user"}, {"author"}, True),
            # The index holds neither of these, so naming its predicate would drop rows.
            ({"user", "conversation.turn"}, {"author"}, False),
            ({"user"}, {"author", "type"}, False),
            ({"result"}, {"type"}, False),
        ],
    )
    async def test_only_a_read_of_human_authors_names_the_author_index(self, kinds, keys, indexed):
        pool = AsyncMock()
        pool.fetch.return_value = []

        await PostgresSessionEventLog(pool).read_after_kinds(
            uuid4(), kinds=frozenset(kinds), payload_keys=frozenset(keys)
        )

        sql = pool.fetch.call_args[0][0]
        assert ("l.kind IN ('user', 'user_confirmed') AND l.payload ? 'author'" in sql) is indexed


class TestLatestSeq:
    async def test_latest_seq_returns_max(self):
        pool = AsyncMock()
        pool.fetchval.return_value = 42
        log = PostgresSessionEventLog(pool)

        assert await log.latest_seq(uuid4()) == 42

    async def test_latest_seq_zero_when_empty(self):
        pool = AsyncMock()
        pool.fetchval.return_value = None
        log = PostgresSessionEventLog(pool)

        assert await log.latest_seq(uuid4()) == 0


class TestDetectConflicts:
    """INV-3c: a re-append of (session_id, seq) with a DISTINCT payload is a real
    bug ON CONFLICT DO NOTHING would silently swallow. detect_conflicts surfaces it
    on a cold path with ONE bounded SELECT; append stays untouched."""

    @staticmethod
    def _stored_row(entry: SessionLogEntry) -> dict:
        return {
            "session_id": entry.session_id,
            "seq": entry.seq,
            "kind": entry.kind,
            "role": entry.role,
            "request_id": entry.request_id,
            "payload": entry.payload,
            "blob_refs": None,
            "ts": entry.ts,
        }

    async def test_empty_entries_short_circuits_without_query(self):
        pool = AsyncMock()
        log = PostgresSessionEventLog(pool)

        assert await log.detect_conflicts([]) == []
        pool.fetch.assert_not_called()

    async def test_identical_reappend_is_not_a_conflict(self):
        sid = uuid4()
        candidate = _make_entry(session_id=sid, seq=7)
        pool = AsyncMock()
        pool.fetch.return_value = [self._stored_row(candidate)]
        log = PostgresSessionEventLog(pool)

        assert await log.detect_conflicts([candidate]) == []

    async def test_distinct_payload_same_seq_is_detected(self):
        sid = uuid4()
        stored = _make_entry(session_id=sid, seq=7, payload={"type": "assistant", "x": 1})
        candidate = _make_entry(session_id=sid, seq=7, payload={"type": "assistant", "x": 2})
        pool = AsyncMock()
        pool.fetch.return_value = [self._stored_row(stored)]
        log = PostgresSessionEventLog(pool)

        assert await log.detect_conflicts([candidate]) == [7]

    async def test_uses_single_bounded_any_select(self):
        sid = uuid4()
        candidate = _make_entry(session_id=sid, seq=3)
        pool = AsyncMock()
        pool.fetch.return_value = []
        log = PostgresSessionEventLog(pool)

        await log.detect_conflicts([candidate])

        pool.fetch.assert_called_once()
        sql, *params = pool.fetch.call_args[0]
        assert "seq = ANY($2::bigint[])" in sql
        assert params[0] == sid
        assert params[1] == [3]

    async def test_distinct_kind_or_request_id_is_detected(self):
        sid = uuid4()
        stored = _make_entry(session_id=sid, seq=4, request_id="req-a")
        candidate = _make_entry(session_id=sid, seq=4, request_id="req-b")
        pool = AsyncMock()
        pool.fetch.return_value = [self._stored_row(stored)]
        log = PostgresSessionEventLog(pool)

        assert await log.detect_conflicts([candidate]) == [4]

    async def test_unstored_seq_is_not_a_conflict(self):
        sid = uuid4()
        candidate = _make_entry(session_id=sid, seq=9)
        pool = AsyncMock()
        pool.fetch.return_value = []  # nothing stored yet at that seq
        log = PostgresSessionEventLog(pool)

        assert await log.detect_conflicts([candidate]) == []
