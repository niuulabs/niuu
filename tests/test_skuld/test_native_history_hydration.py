"""Native imports remain visible after broker restart, reconnect, and new turns."""

import asyncio
import importlib
import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI, WebSocketDisconnect

from niuu import cap_telemetry
from niuu.domain.transcript_rebuild import REBUILD_KINDS
from niuu.ports.cli.transport import TransportCapabilities
from skuld.broker import Broker, ConversationTurn
from skuld.config import SkuldSettings
from skuld.conversation_models import turn_record
from skuld.history_hydration import (
    HistoryBudgetExceededError,
    fetch_durable_state_frames,
    merge_history_turns,
    read_durable_head,
)
from tests.test_adapters.test_rest_session_log import InMemoryLog, allow_log_access
from tests.test_skuld.workflow_support import MEMBER_MESH, MEMBER_STEPS, PERSONA
from volundr.adapters.inbound.rest_session_log import create_session_log_router
from volundr.domain.log_projection import project_payload

_SID = "native-recovered-session"
_FORGE_SID = "5f0c8a52-9d1e-4b7a-8c3f-2a6e1d4b9c70"  # Forge's routes take a UUID
_TS = "2026-09-08T07:43:04+00:00"


def _row(seq, kind, payload):
    return {"session_id": _SID, "seq": seq, "kind": kind, "payload": payload, "ts": _TS}


def _history():
    return [
        _row(7, "user", {"type": "user", "uuid": "native-user-1", "content": "Review Forge"}),
        _row(
            8,
            "assistant",
            {"type": "assistant", "content": [{"type": "text", "text": "Original work"}]},
        ),
        _row(9, "result", {"type": "result", "result": "", "stop_reason": "end_turn"}),
    ]


def _broker(tmp_path, persona=None, session_id=_SID, **settings):
    broker = Broker(
        SkuldSettings(
            session={
                "id": session_id,
                "workspace_dir": str(tmp_path),
                "resume_session_id": "native-thread",
                "persona": persona,
            },
            volundr_api_url="http://forge.test",
            transport="subprocess",
            **settings,
        )
    )
    broker._transport = MagicMock()
    broker._transport.is_alive = True
    broker._transport.capabilities = TransportCapabilities()
    broker._report_activity_state = AsyncMock()
    broker._report_usage = AsyncMock()
    broker._report_timeline_event = AsyncMock()
    broker._on_result_publish_mesh = AsyncMock()
    broker._report_session_start = AsyncMock()
    return broker


def _client(rows=None, *, head=10, pages=None, fail_after=None, delay=0):
    rows = _history() if rows is None else rows
    seen = []

    async def handle(request):
        assert request.headers["authorization"] == "Bearer test-history-token"
        if delay:
            await asyncio.sleep(delay)
        if request.url.path.endswith("/head"):
            return httpx.Response(200, json={"latest_seq": head})
        after = int(request.url.params["after"])
        assert request.url.params["show_internal"] == "true"
        if fail_after is not None and after >= fail_after:
            return httpx.Response(503)
        # Both restart reads use Forge's kind filter; an empty page is the end.
        kinds = request.url.params.get_list("kind")
        assert kinds, "a restart read must name the kinds it folds"
        limit = int(request.url.params["limit"])
        kept = [row for row in rows if row["seq"] > after and row["kind"] in kinds]
        payload_keys = frozenset(request.url.params.get_list("payload_key"))
        if payload_keys:
            # Forge's projection: only the named keys, rows carrying none left out.
            projected = [
                {**row, "payload": project_payload(row["payload"], payload_keys)} for row in kept
            ]
            kept = [row for row in projected if row["payload"] is not None]
        if request.url.params.get("collapse_terminal_runs") != "true":
            return httpx.Response(200, json=kept[:limit])  # the state read
        # The conversation read: only the kinds the rebuild folds, terminal runs collapsed.
        assert set(kinds) >= REBUILD_KINDS
        seen.append(after)
        page = pages.get(after, []) if pages is not None else kept[:limit]
        return httpx.Response(200, json=page)

    return httpx.AsyncClient(
        base_url="http://forge.test",
        headers={"Authorization": "Bearer test-history-token"},
        transport=httpx.MockTransport(handle),
    ), seen


async def test_empty_cache_hydrates_native_prefix_without_reemitting_events(tmp_path):
    broker = _broker(tmp_path)
    client, seen = _client()
    async with client:
        broker._http_client = client
        await broker._hydrate_conversation_history()

    assert [turn.content for turn in broker._conversation_turns] == [
        "Review Forge",
        "Original work",
    ]
    assert all(turn.created_at == _TS for turn in broker._conversation_turns)
    assert broker._event_log_buffer == []
    cached = json.loads(broker._conversation_history_path().read_text())
    assert cached["turns"] == [turn_record(turn) for turn in broker._conversation_turns]
    assert seen == [0, 9]  # the filtered import marker at head is not visible
    assert broker._history_incomplete is False


async def test_the_conversation_is_read_in_kind_filtered_pages_up_to_an_empty_one(tmp_path):
    broker = _broker(tmp_path, history_hydration_page_size=2)
    client, seen = _client()
    async with client:
        broker._http_client = client
        await broker._hydrate_conversation_history()

    assert seen == [0, 8, 9]
    assert len(broker._conversation_turns) == 2
    assert broker._history_incomplete is False


async def test_a_restart_reads_a_long_interactive_log_within_its_byte_budget(tmp_path):
    """Pane repaints are most of an interactive log; Forge sends only the ones that count.

    A design session's restart read 52 MiB of terminal frames against a 64 MiB budget and
    came back with only the human turns (2026-11-28). Over Forge's real log route the
    same restart reads the conversation inside a budget far below the log's size.
    """
    screen = {"type": "terminal_frame", "rows": ["x" * 400] * 20}
    user, assistant, result = _history()
    repaints = [{"seq": seq, "kind": "terminal_frame", "payload": screen} for seq in range(9, 49)]
    app = FastAPI()
    repo = InMemoryLog()
    app.include_router(create_session_log_router(repo, session_service=allow_log_access(app)))
    async with httpx.AsyncClient(
        base_url="http://forge.test", transport=httpx.ASGITransport(app=app)
    ) as client:
        stored = await client.post(
            f"/api/v1/forge/sessions/{_FORGE_SID}/log",
            json={
                "entries": [
                    *(
                        {"seq": row["seq"], "kind": row["kind"], "payload": row["payload"]}
                        for row in (user, assistant)
                    ),
                    *repaints,
                    {"seq": 49, "kind": result["kind"], "payload": result["payload"]},
                ]
            },
        )
        assert stored.status_code == 201
        broker = _broker(tmp_path, session_id=_FORGE_SID, history_hydration_max_bytes=64 * 1024)
        broker._http_client = client
        await broker._hydrate_conversation_history()

    assert len(json.dumps(repaints)) > 64 * 1024
    assert [turn.content for turn in broker._conversation_turns] == [
        "Review Forge",
        "Original work",
    ]
    assert broker._history_incomplete is False


async def test_frozen_head_excludes_new_frames_after_read_started(tmp_path):
    broker = _broker(tmp_path)
    client, _ = _client(rows=[*_history(), _row(12, "user", {"type": "user", "content": "Later"})])
    async with client:
        broker._http_client = client
        await broker._hydrate_conversation_history()
    assert [turn.content for turn in broker._conversation_turns] == [
        "Review Forge",
        "Original work",
    ]


async def test_hydration_preserves_newer_local_tail_and_participant_fields(tmp_path):
    broker = _broker(tmp_path)
    client, _ = _client()
    async with client:
        broker._http_client = client
        await broker._hydrate_conversation_history()
        broker._conversation_turns[1].participant_id = "astra"
        broker._conversation_turns[1].metadata["local_annotation"] = "keep"
        local_tail = ConversationTurn(id="unsaved-user", role="user", content="Continue the work")
        broker._conversation_turns.append(local_tail)
        await broker._hydrate_conversation_history()

    assert [turn.content for turn in broker._conversation_turns] == [
        "Review Forge",
        "Original work",
        "Continue the work",
    ]
    assert broker._conversation_turns[1].participant_id == "astra"
    assert broker._conversation_turns[1].metadata["local_annotation"] == "keep"
    assert broker._conversation_turns[-1] == local_tail
    restarted = _broker(tmp_path)
    restarted._load_conversation_history()
    assert restarted._conversation_turns == broker._conversation_turns


@pytest.mark.parametrize(
    "failure", ["network", "order", "foreign", "gap", "frames", "bytes", "timeout", "malformed"]
)
async def test_incomplete_hydration_preserves_existing_cache(tmp_path, failure, caplog):
    settings = {}
    options = {}
    rows = _history()
    if failure == "network":
        options["fail_after"] = 9
    elif failure == "order":
        options["rows"] = [rows[1], rows[0]]
    elif failure == "foreign":
        options["rows"] = [{**rows[0], "session_id": "another-session"}]
    elif failure == "gap":
        options["rows"] = [_row(7, "log_gap", {"type": "log_gap"})]
    elif failure == "frames":
        settings["history_hydration_max_frames"] = 1
    elif failure == "bytes":
        settings["history_hydration_max_bytes"] = 40
    elif failure == "timeout":
        settings["history_hydration_timeout_seconds"] = 0.001
        options["delay"] = 0.05
    elif failure == "malformed":
        options["pages"] = {0: {"unexpected": "object"}}
    broker = _broker(tmp_path, **settings)
    original = ConversationTurn(id="cached-turn", role="assistant", content="Keep this work")
    broker._conversation_turns = [original]
    broker._save_conversation_history()
    saved_bytes = broker._conversation_history_path().read_bytes()
    client, _ = _client(**options)
    async with client:
        broker._http_client = client
        await broker._hydrate_conversation_history()

    assert broker._conversation_turns == [original]
    assert broker._conversation_history_path().read_bytes() == saved_bytes
    assert broker._event_log_buffer == []
    assert "degraded [skuld.history." in caplog.text
    # Its reads now say the history is partial, so clients take Forge's durable one.
    assert broker._history_incomplete is True


async def test_unconfigured_resume_does_not_fetch_history(tmp_path):
    # With the peer inbox on, every session restores its inbox from the log; without it, a
    # fresh session that resumes nothing has nothing to fetch.
    broker = _broker(tmp_path, peer_inbox={"enabled": False})
    broker._settings.session.resume_session_id = ""
    broker._get_http_client = AsyncMock()
    await broker._hydrate_conversation_history()
    broker._get_http_client.assert_not_awaited()


async def test_step_host_fails_startup_when_durable_history_is_incomplete(tmp_path):
    broker = _broker(tmp_path, persona=PERSONA, mesh=MEMBER_MESH, workflow_steps=MEMBER_STEPS)
    broker._settings.session.resume_session_id = ""
    client, _ = _client(fail_after=0)
    async with client:
        broker._http_client = client
        with pytest.raises(RuntimeError, match="which step is open"):
            await broker._hydrate_conversation_history()


async def test_hydrated_prefix_survives_live_append_rest_and_websocket_snapshot(
    tmp_path, monkeypatch
):
    broker = _broker(tmp_path)
    client, _ = _client()
    async with client:
        broker._http_client = client
        await broker._hydrate_conversation_history()
    broker._event_log_seq = 10
    await broker._handle_cli_event(
        {"type": "user", "uuid": "new-user", "message": {"content": "Continue"}}
    )
    await broker._handle_cli_event(
        {"type": "result", "result": "New work", "stop_reason": "end_turn"}
    )

    module = importlib.import_module("skuld.broker")
    monkeypatch.setattr(module, "broker", broker)
    rest = await module.get_conversation_history()
    expected = ["Review Forge", "Original work", "Continue", "New work"]
    assert [turn["content"] for turn in rest["turns"]] == expected
    assert rest["projection_revision"] == "text-items-1:0"

    websocket = AsyncMock()
    websocket.headers = {}
    websocket.query_params = {}
    websocket.receive_json.side_effect = WebSocketDisconnect()
    await broker.handle_websocket(websocket)
    snapshots = [
        call.args[0]
        for call in websocket.send_json.call_args_list
        if call.args[0].get("type") == "conversation_history"
    ]
    assert len(snapshots) == 1
    assert [turn["content"] for turn in snapshots[0]["turns"]] == expected
    assert snapshots[0]["head_seq"] > 10
    assert snapshots[0]["projection_revision"] == rest["projection_revision"]
    assert all(row["seq"] > 10 for row in broker._event_log_buffer)


async def test_in_progress_snapshot_does_not_mutate_after_text_or_tool_refresh(tmp_path):
    broker = _broker(tmp_path)
    await broker._handle_cli_event(
        {
            "type": "content_block_start",
            "item_id": "message",
            "index": 0,
            "content_block": {"type": "text", "id": "message"},
        }
    )
    await broker._handle_cli_event(
        {
            "type": "content_block_delta",
            "item_id": "message",
            "delta": {"type": "text_delta", "text": "Before"},
        }
    )
    await broker._handle_cli_event(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "tool_use", "id": "tool", "name": "exec", "input": {}},
                ]
            },
        }
    )
    snapshot = broker._serialize_in_progress_turn()
    before = json.dumps(snapshot, sort_keys=True)
    await broker._handle_cli_event(
        {
            "type": "content_block_delta",
            "item_id": "message",
            "delta": {"type": "text_delta", "text": " after"},
        }
    )
    await broker._handle_cli_event(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "tool_use", "id": "tool", "name": "exec", "input": {"cmd": "true"}},
                ]
            },
        }
    )
    assert json.dumps(snapshot, sort_keys=True) == before
    current = broker._serialize_in_progress_turn()
    assert current["parts"][0]["text"] == "Before after"
    assert current["parts"][1]["input"] == {"cmd": "true"}


async def test_startup_hydrates_before_creating_or_warming_transport(tmp_path, monkeypatch):
    broker = _broker(tmp_path)
    expected = ["Review Forge", "Original work"]

    def create_transport():
        assert [turn.content for turn in broker._conversation_turns] == expected
        return broker._transport

    async def warm():
        assert [turn.content for turn in broker._conversation_turns] == expected

    monkeypatch.setattr(broker, "_create_transport", create_transport)
    monkeypatch.setattr(broker, "_auto_start_transport", AsyncMock(side_effect=warm))
    for name in ("_ensure_session_trace_started", "_init_telegram_channel", "_init_event_log"):
        monkeypatch.setattr(broker, name, AsyncMock())
    client, _ = _client()
    async with client:
        broker._http_client = client
        await broker.startup()
        await asyncio.sleep(0)
    broker._auto_start_transport.assert_awaited_once()


def _turn(identity, content="work"):
    return {"id": identity, "role": "assistant", "content": content, "parts": [], "metadata": {}}


def test_merge_inserts_missing_durable_prefix_and_preserves_richer_local_turn():
    durable = [_turn("imported"), _turn("shared")]
    local = [_turn("shared", "work continued"), _turn("unsaved")]
    merged = merge_history_turns(durable, local)
    assert [turn["id"] for turn in merged] == ["imported", "shared", "unsaved"]
    assert merged[1]["content"] == "work continued"


@pytest.mark.parametrize(
    ("durable", "local"),
    [
        ([_turn("a")], [_turn("other")]),
        ([_turn("a"), _turn("b")], [_turn("b"), _turn("a")]),
        ([_turn("a"), _turn("b")], [_turn("a"), _turn("other"), _turn("b")]),
        ([_turn("a"), _turn("b")], [_turn("a"), _turn("other")]),
        ([_turn("a")], [_turn("a", "conflicting text")]),
    ],
)
def test_ambiguous_merge_is_rejected_without_mutating_either_history(durable, local):
    before = json.dumps([durable, local])
    with pytest.raises(ValueError):
        merge_history_turns(durable, local)
    assert json.dumps([durable, local]) == before


def _state_client(pages):
    """Forge answering the kind-filtered state read with *pages*, keyed by ``after``."""

    async def handle(request):
        assert request.url.params.get_list("kind")
        return httpx.Response(200, json=pages.get(int(request.url.params["after"]), []))

    return httpx.AsyncClient(base_url="http://forge.test", transport=httpx.MockTransport(handle))


async def _read_state(client, *, head=10, max_frames=100):
    return await fetch_durable_state_frames(
        client,
        session_id=_SID,
        path=f"/api/v1/forge/sessions/{_SID}/log",
        kinds=frozenset({"user", "result"}),
        head=head,
        timeout_seconds=5,
        page_size=1000,
        max_frames=max_frames,
        max_bytes=1 << 20,
    )


async def test_state_read_stops_at_the_frozen_head():
    rows = [_history()[0], _history()[2], _row(12, "user", {"type": "user"})]
    async with _state_client({0: rows}) as client:
        frames = await _read_state(client)

    assert [frame.seq for frame in frames] == [7, 9]


async def test_state_read_refuses_a_forge_without_the_kind_filter():
    async with _state_client({0: _history()}) as client:
        with pytest.raises(ValueError, match="predates the kind filter"):
            await _read_state(client)


async def _read_authors(client):
    return await fetch_durable_state_frames(
        client,
        session_id=_SID,
        path=f"/api/v1/forge/sessions/{_SID}/log",
        kinds=frozenset({"user"}),
        head=10,
        timeout_seconds=5,
        page_size=1000,
        max_frames=100,
        max_bytes=1 << 20,
        payload_keys=frozenset({"author"}),
    )


async def test_projected_state_read_asks_for_the_keys_and_not_the_gaps():
    asked = []
    author = {"user_id": "u-ada", "display_name": "Ada"}

    async def handle(request):
        asked.append(request.url.params)
        if int(request.url.params["after"]):
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=[_row(7, "user", {"author": author})])

    async with httpx.AsyncClient(
        base_url="http://forge.test", transport=httpx.MockTransport(handle)
    ) as client:
        frames = await _read_authors(client)

    assert [(frame.seq, frame.payload) for frame in frames] == [(7, {"author": author})]
    assert asked[0].get_list("kind") == ["user"]
    assert asked[0].get_list("payload_key") == ["author"]


async def test_projected_state_read_refuses_a_forge_without_the_projection():
    async with _state_client({0: [_history()[0]]}) as client:
        with pytest.raises(ValueError, match="predates the projection"):
            await _read_authors(client)


async def test_state_read_past_its_frame_budget_raises_and_counts():
    cap_telemetry.reset_cap_hits()
    async with _state_client({0: [_history()[0], _history()[2]]}) as client:
        with pytest.raises(HistoryBudgetExceededError, match="raise history_hydration_max_frames"):
            await _read_state(client, max_frames=1)

    assert cap_telemetry.cap_hit_counts() == {"history_hydration_max_frames": 1}


async def test_state_read_refuses_a_page_that_is_not_a_list():
    async with _state_client({0: {"unexpected": "object"}}) as client:
        with pytest.raises(ValueError, match="must be an array"):
            await _read_state(client)


async def test_state_read_refuses_an_invalid_head():
    async def handle(request):
        return httpx.Response(200, json={"latest_seq": "ten"})

    async with httpx.AsyncClient(
        base_url="http://forge.test", transport=httpx.MockTransport(handle)
    ) as client:
        with pytest.raises(ValueError, match="invalid head"):
            await read_durable_head(client, path="/log", max_bytes=1024)


def _peer_row(seq, message_id, *, injected, body="x" * 2000):
    return _row(
        seq,
        "peer_message",
        {"type": "peer_message", "envelope": {"message_id": message_id, "body": body}},
    ) | {"payload": {"envelope": {"message_id": message_id, "body": body}, "injected": injected}}


def _latest_message(frame):
    return frame.payload["envelope"]["message_id"] if frame.kind == "peer_message" else None


async def _read_peers(client, *, max_bytes, latest_by=_latest_message, max_frames=100):
    return await fetch_durable_state_frames(
        client,
        session_id=_SID,
        path=f"/api/v1/forge/sessions/{_SID}/log",
        kinds=frozenset({"peer_message", "result"}),
        head=1000,
        timeout_seconds=5,
        page_size=1000,
        max_frames=max_frames,
        max_bytes=max_bytes,
        latest_by=latest_by,
    )


async def test_a_message_logged_again_at_every_change_counts_once_against_the_budget():
    rewrites = [_peer_row(10 + n, "m1", injected=n > 40) for n in range(60)]
    other = [_peer_row(100, "m2", injected=False)]
    rows = [*rewrites, *other, _history()[2] | {"seq": 101}]
    # Forge pages the log: five rows at a time, each page keyed by the cursor it follows.
    pages = {0: rows[:5]} | {rows[i - 1]["seq"]: rows[i : i + 5] for i in range(5, len(rows), 5)}
    async with _state_client(pages) as client:
        frames = await _read_peers(client, max_bytes=16 * 1024)

    assert [(f.seq, f.kind) for f in frames] == [
        (69, "peer_message"),
        (100, "peer_message"),
        (101, "result"),
    ]
    assert frames[0].payload["injected"] is True
    # 61 rewrites of 2 KB would be 120 KB read whole: the bytes read are not what is budgeted.
    async with _state_client(pages) as client:
        with pytest.raises(HistoryBudgetExceededError, match="history_hydration_max_bytes"):
            await _read_peers(client, max_bytes=16 * 1024, latest_by=None)


async def test_the_state_that_is_kept_still_has_a_budget_that_names_its_knob():
    page = [_peer_row(10 + n, f"m{n}", injected=True) for n in range(20)]
    async with _state_client({0: page}) as client:
        with pytest.raises(HistoryBudgetExceededError, match="raise history_hydration_max_bytes"):
            await _read_peers(client, max_bytes=16 * 1024)
        with pytest.raises(HistoryBudgetExceededError, match="raise history_hydration_max_frames"):
            await _read_peers(client, max_bytes=1 << 20, max_frames=5)
