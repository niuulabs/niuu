"""Long base64 runs leave the event-log row and come back byte-for-byte on read."""

import base64
import json
import os
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from volundr.adapters.outbound._event_blobs import (
    ASCII,
    BASE64,
    TOKEN_PREFIX,
    EventBlob,
    MissingEventBlobError,
    externalize,
    hydrate,
    present_refs,
    run_pattern,
)
from volundr.adapters.outbound._jsonb import dumps_jsonb
from volundr.adapters.outbound.pg_session_event_log import PostgresSessionEventLog
from volundr.config import EventLogBlobsConfig
from volundr.domain.models import SessionLogEntry

MIN = 64
RUNS = run_pattern(MIN)
PNG = base64.b64encode(b"\x89PNG\r\n" + os.urandom(300)).decode()


def _roundtrip(payload: object) -> tuple[str, list[EventBlob], object]:
    text, blobs = externalize(dumps_jsonb(payload), RUNS)
    restored = hydrate(text, [b.sha256 for b in blobs], {b.sha256: b for b in blobs})
    return text, blobs, json.loads(restored)


class TestExternalize:
    def test_anthropic_image_block_is_moved_out_and_restored(self):
        payload = {
            "content": [{"type": "image", "source": {"data": PNG, "media_type": "image/png"}}]
        }
        text, blobs, restored = _roundtrip(payload)
        assert PNG not in text and TOKEN_PREFIX in text
        assert [b.encoding for b in blobs] == [BASE64]
        assert blobs[0].data == base64.b64decode(PNG)
        assert restored == payload

    def test_image_inside_stringified_tool_result_json(self):
        inner = json.dumps([{"source": {"data": PNG}, "type": "image"}])
        payload = {"turn": {"parts": [{"type": "tool_result", "content": inner}]}}
        text, blobs, restored = _roundtrip(payload)
        assert len(blobs) == 1 and PNG not in text
        assert restored == payload

    def test_data_url_keeps_its_header(self):
        payload = {"image_url": f"data:image/png;base64,{PNG}"}
        text, _, restored = _roundtrip(payload)
        assert "data:image/png;base64," + TOKEN_PREFIX in text
        assert restored == payload

    def test_same_image_three_times_is_one_blob(self):
        payload = {"a": PNG, "b": [PNG], "c": {"d": PNG}}
        text, blobs, restored = _roundtrip(payload)
        assert len(blobs) == 1 and text.count(TOKEN_PREFIX) == 3
        assert restored == payload

    def test_short_runs_and_prose_stay_inline(self):
        payload = {"id": "a" * (MIN - 1), "text": "words " * 200}
        text, blobs = externalize(dumps_jsonb(payload), RUNS)
        assert blobs == [] and json.loads(text) == payload

    def test_non_canonical_run_is_kept_as_exact_text(self):
        run = "A" * (MIN + 1)  # not a multiple of 4: not decodable base64
        _, blobs, restored = _roundtrip({"blob": run})
        assert [b.encoding for b in blobs] == [ASCII]
        assert restored == {"blob": run}

    def test_run_right_after_an_escape_is_left_alone(self):
        # "\n" followed by base64: replacing from the "n" would split the escape.
        payload = {"text": "line\n" + PNG}
        text, blobs = externalize(dumps_jsonb(payload), RUNS)
        assert blobs == [] and json.loads(text) == payload

    def test_non_positive_threshold_is_rejected(self):
        with pytest.raises(ValueError):
            run_pattern(0)

    def test_config_threshold_must_be_positive(self):
        with pytest.raises(ValueError):
            EventLogBlobsConfig(min_chars=0)


class TestHydrate:
    def test_literal_token_not_in_refs_is_content(self):
        literal = TOKEN_PREFIX + "0" * 64
        assert hydrate(
            json.dumps({"t": literal}), ["f" * 64], {"f" * 64: EventBlob("f" * 64, ASCII, b"x")}
        ) == json.dumps({"t": literal})

    def test_missing_referenced_blob_fails_loudly(self):
        sha = "a" * 64
        with pytest.raises(MissingEventBlobError, match="missing 1"):
            hydrate(json.dumps({"t": TOKEN_PREFIX + sha}), [sha], {})

    def test_unknown_encoding_fails_loudly(self):
        sha = "b" * 64
        with pytest.raises(MissingEventBlobError, match="unknown encoding"):
            hydrate(TOKEN_PREFIX + sha, [sha], {sha: EventBlob(sha, "zstd", b"")})

    def test_no_refs_returns_text_unchanged(self):
        assert hydrate("plain", None, {}) == "plain"


def _entry(sid, seq, payload):
    return SessionLogEntry(
        session_id=sid, seq=seq, kind="conversation.turn", payload=payload, ts=datetime.now(UTC)
    )


class TestAdapter:
    async def test_append_writes_blobs_before_rows_and_lists_refs(self):
        pool = AsyncMock()
        log = PostgresSessionEventLog(pool, blobs=EventLogBlobsConfig(min_chars=MIN))
        sid = uuid4()
        await log.append([_entry(sid, 1, {"img": PNG}), _entry(sid, 2, {"again": PNG})])

        (blob_sql, blob_args), (row_sql, row_args) = (
            call.args for call in pool.executemany.call_args_list
        )
        assert "INSERT INTO session_event_blobs" in blob_sql
        assert len(blob_args) == 1  # one image, two rows
        sha = blob_args[0][1]
        assert "INSERT INTO session_event_log" in row_sql
        assert [args[7] for args in row_args] == [[sha], [sha]]
        assert all(PNG not in args[5] for args in row_args)

    async def test_frame_without_images_writes_no_blobs(self):
        pool = AsyncMock()
        log = PostgresSessionEventLog(pool)
        await log.append([_entry(uuid4(), 1, {"text": "hi"})])
        pool.executemany.assert_called_once()
        assert pool.executemany.call_args.args[1][0][7] is None

    async def test_read_restores_the_original_payload(self):
        pool = AsyncMock()
        log = PostgresSessionEventLog(pool, blobs=EventLogBlobsConfig(min_chars=MIN))
        sid = uuid4()
        payload = {"turn": {"parts": [{"content": json.dumps([{"source": {"data": PNG}}])}]}}
        row_args, blob_args = log._entry_to_args(_entry(sid, 1, payload))
        stored = {
            "session_id": sid,
            "seq": 1,
            "kind": "conversation.turn",
            "role": None,
            "request_id": None,
            "payload": row_args[5],
            "ts": row_args[6],
            "blob_refs": row_args[7],
        }
        blob_rows = [
            {"session_id": s, "sha256": h, "encoding": e, "data": d} for s, h, e, d in blob_args
        ]
        pool.fetch.side_effect = [[stored], blob_rows]

        [entry] = await log.read_after(sid)

        assert entry.payload == payload
        blob_sql = pool.fetch.call_args_list[1].args[0]
        assert "FROM session_event_blobs" in blob_sql


def test_present_refs_keeps_only_the_tokens_a_projection_still_holds():
    kept, dropped, foreign = "a" * 64, "b" * 64, "c" * 64
    text = json.dumps({"author": f"{TOKEN_PREFIX}{kept}", "note": f"{TOKEN_PREFIX}{foreign}"})

    assert present_refs(text, [dropped, kept]) == [kept]
    assert present_refs(text, None) == []
