"""Real-PG: screenshots leave the event-log row, are stored once, and read back intact.

A long CAD turn carried ~70 base64 screenshots in one ``conversation.turn`` row (16 MB
of JSON) plus the same images in its hook and user frames; parsing that insert took
Postgres past its memory limit. The row must now hold only references, the images
must be stored once per session, and every reader must see the original payload.
"""

from __future__ import annotations

import base64
import json
import os
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from volundr.adapters.outbound.pg_session_event_log import PostgresSessionEventLog
from volundr.adapters.outbound.postgres_artifacts import PostgresArtifactPublicationRepository
from volundr.config import EventLogBlobsConfig
from volundr.domain.artifact_ports import LogCursor
from volundr.domain.models import SessionLogEntry

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

PNG = base64.b64encode(b"\x89PNG\r\n" + os.urandom(64 * 1024)).decode()
BLOBS = EventLogBlobsConfig()


def _frames(sid):
    now = datetime.now(UTC)
    tool_result = json.dumps(
        [{"source": {"data": PNG, "media_type": "image/png"}, "type": "image"}]
    )
    turn = {
        "type": "conversation.turn",
        "turn": {
            "id": "t1",
            "role": "assistant",
            "content": "done",
            "parts": [{"type": "tool_result", "tool_use_id": "u1", "content": tool_result}],
        },
    }
    hook = {
        "type": "claude_hook",
        "hook_event_name": "PostToolUse",
        "payload": {"tool_response": [{"type": "image", "source": {"data": PNG}}]},
    }
    user = {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "content": tool_result}]},
    }
    return [
        SessionLogEntry(session_id=sid, seq=1, kind="claude_hook", payload=hook, ts=now),
        SessionLogEntry(session_id=sid, seq=2, kind="user", payload=user, ts=now),
        SessionLogEntry(session_id=sid, seq=3, kind="conversation.turn", payload=turn, ts=now),
    ]


async def test_images_are_stored_once_and_read_back_unchanged(txn_pool):
    log = PostgresSessionEventLog(txn_pool, blobs=BLOBS)
    sid = uuid4()
    frames = _frames(sid)

    assert await log.append(frames) == 3

    stored = await txn_pool.fetch(
        "SELECT seq, payload::text AS payload, blob_refs FROM session_event_log "
        "WHERE session_id = $1 ORDER BY seq",
        sid,
    )
    assert all(PNG not in row["payload"] for row in stored)
    assert all(len(row["blob_refs"]) == 1 for row in stored)
    blobs = await txn_pool.fetch(
        "SELECT encoding, octet_length(data) AS size FROM session_event_blobs WHERE session_id=$1",
        sid,
    )
    assert [(b["encoding"], b["size"]) for b in blobs] == [("base64", len(base64.b64decode(PNG)))]

    read = await log.read_after(sid)
    assert [e.payload for e in read] == [f.payload for f in frames]
    assert [e.payload for e in await log.read_seqs(sid, [3])] == [frames[2].payload]
    kinds = await log.read_after_kinds(sid, kinds=frozenset({"conversation.turn"}))
    assert [e.payload for e in kinds] == [frames[2].payload]


async def test_a_projected_kind_read_returns_only_the_named_keys(txn_pool):
    """The broker's author read: the image in a ``user`` frame never leaves Postgres."""
    log = PostgresSessionEventLog(txn_pool, blobs=BLOBS)
    sid = uuid4()
    frames = _frames(sid)
    author = {"user_id": "u-ada", "display_name": "Ada"}
    authored = SessionLogEntry(
        session_id=sid,
        seq=4,
        kind="user",
        payload={"type": "user", "author": author, "content": "hi", "note": None},
        ts=datetime.now(UTC),
    )
    await log.append([*frames, authored])

    rows = await log.read_after_kinds(
        sid, kinds=frozenset({"user"}), payload_keys=frozenset({"author", "note"})
    )
    turn_ends = await log.read_after_kinds(
        sid, kinds=frozenset({"user", "claude_hook"}), payload_keys=frozenset({"type"})
    )

    assert [(e.seq, e.payload) for e in rows] == [(4, {"author": author})]
    assert [(e.seq, e.payload) for e in turn_ends] == [
        (1, {"type": "claude_hook"}),
        (2, {"type": "user"}),
        (4, {"type": "user"}),
    ]


async def test_identical_retry_is_a_no_op_and_not_a_conflict(txn_pool):
    log = PostgresSessionEventLog(txn_pool, blobs=BLOBS)
    sid = uuid4()
    frames = _frames(sid)
    await log.append(frames)

    await log.append(frames)

    assert await log.detect_conflicts(frames) == []
    count = await txn_pool.fetchval(
        "SELECT COUNT(*) FROM session_event_blobs WHERE session_id = $1", sid
    )
    assert count == 1


async def test_artifact_backfill_scan_sees_restored_payloads(txn_pool):
    log = PostgresSessionEventLog(txn_pool, blobs=BLOBS)
    sid = uuid4()
    frames = _frames(sid)
    frames[2].payload["turn"]["metadata"] = {"kind": "artifact_report"}
    await log.append(frames)

    repo = PostgresArtifactPublicationRepository(txn_pool)
    scanned = await repo.scan_log(
        LogCursor(session_id=None, seq=0), limit=10, since=None, until=None, session_id=sid
    )

    assert [e.payload for e in scanned] == [frames[2].payload]


async def test_tool_lookup_reads_only_the_rows_naming_the_tool(txn_pool):
    log = PostgresSessionEventLog(txn_pool, blobs=BLOBS)
    sid = uuid4()
    now = datetime.now(UTC)
    use = {"type": "tool_use", "id": "u1", "name": "screenshot", "input": {}}
    other = {
        "type": "assistant",
        "message": {"content": [{"type": "tool_use", "id": "u2", "name": "x", "input": {}}]},
    }
    frames = _frames(sid) + [
        SessionLogEntry(
            session_id=sid,
            seq=4,
            kind="assistant",
            payload={"type": "assistant", "message": {"content": [use]}},
            ts=now,
        ),
        SessionLogEntry(session_id=sid, seq=5, kind="assistant", payload=other, ts=now),
    ]
    await log.append(frames)

    found = await log.read_tool_frames(sid, "u1")

    # The turn (seq 3) holds the result and seq 4 the use. The hook, the user frame
    # (its tool_result carries no tool_use_id) and seq 5 (another tool) do not.
    assert [f.seq for f in found] == [3, 4]
    assert found[0].payload == frames[2].payload  # images restored
    assert await log.read_tool_frames(sid, "nope") == []
