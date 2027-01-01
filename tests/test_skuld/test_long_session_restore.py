"""A restart rebuilds a long session whose log is mostly tool output.

On 2027-01-01, 16 of 48 running Forge sessions were ``history_incomplete``. One
(``d8c63ccf``) had only 6,300 log entries, but its restore read was 128 MB: 117 MB of it
was 76 tool results, each stored three times. The broker now reads the settled turns and
the open turn's frames, with large results as placeholders, and loads a result's text when
somebody asks for it.

Forge's real log route and a real broker; only the database is in memory.
"""

from __future__ import annotations

import importlib
import json
import random
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from niuu import cap_telemetry
from niuu.domain.text_projection import REPAIR_KIND, repair_legacy_turn, repair_marker
from niuu.domain.transcript_rebuild import rebuild_turns
from niuu.domain.transcript_reducer import CLI_REJECTION_PREFIX, reduce_frames
from skuld.conversation_models import ConversationTurn, turn_record
from skuld.conversation_shallow import (
    elide_turns,
    is_elided_block,
    strip_tool_result_bodies,
    strip_tool_result_body,
)
from skuld.history_hydration import (
    HistoryBudgetExceededError,
    HistoryReadTimeoutError,
    fetch_durable_history,
    merge_history_turns,
)
from tests.test_adapters.test_rest_session_log import InMemoryLog, allow_log_access
from tests.test_skuld.test_native_history_hydration import _broker as _native_broker
from tests.test_volundr.test_shallow_transcript import (
    _LOGS,
    _Frames,
    _legacy_with_native_frames,
    _open_turn,
    _plain,
)
from volundr.adapters.inbound.rest_session_log import create_session_log_router
from volundr.domain.services.session_archive import SessionArchiveService

_BUDGET = 64 * 1024
_OUTPUT = "line of tool output\n" * 1000  # 20 kB; a dozen of them overrun the budget


@pytest.fixture(autouse=True)
def _clean_counters():
    cap_telemetry.reset_cap_hits()
    yield
    cap_telemetry.reset_cap_hits()


class _Log(InMemoryLog):
    """Forge's log, counting what each query hands out."""

    def __init__(self, rows):
        super().__init__()
        self._rows = {(row.session_id, row.seq): row for row in rows}
        self.kinds_read: list[tuple[int, str]] = []

    async def read_after_kinds(self, session_id, after_seq=0, limit=1000, **filters):
        page = await super().read_after_kinds(session_id, after_seq, limit, **filters)
        self.kinds_read += [(row.seq, row.kind) for row in page]
        return page


@asynccontextmanager
async def _forge(rows, *, drop_params=()):
    """Forge serving *rows*; ``client.downloaded`` counts the log bytes it answered with."""
    log = _Log(rows)
    app = FastAPI()
    app.include_router(create_session_log_router(log, session_service=allow_log_access(app)))
    asgi = httpx.ASGITransport(app=app)

    async def handle(request):
        for name in drop_params:
            request.url = request.url.copy_remove_param(name)
        answer = await asgi.handle_async_request(request)
        body = await answer.aread()
        if request.url.path.endswith("/log"):
            client.downloaded += len(body)
        return httpx.Response(answer.status_code, headers=answer.headers, content=body)

    client = httpx.AsyncClient(
        base_url="http://forge.test", transport=httpx.MockTransport(handle), timeout=5
    )
    client.downloaded = 0
    client.log = log
    async with client:
        yield client


def _broker(tmp_path, log, client, **settings):
    broker = _native_broker(tmp_path, session_id=str(log.sid), **settings)
    broker._http_client = client
    broker._session_http_client = client
    return broker


async def _fetch(client, log, **overrides):
    budget = {
        "head": log.seq,
        "timeout_seconds": 5,
        "page_size": 1000,
        "max_frames": 100_000,
        "max_bytes": 64 * 1024 * 1024,
        **overrides,
    }
    return await fetch_durable_history(
        client,
        session_id=str(log.sid),
        path=f"/api/v1/forge/sessions/{log.sid}/log",
        **budget,
    )


def _expected(rows) -> list[dict]:
    """The full rebuild, with each large tool result's text left in the log."""
    return strip_tool_result_bodies(rebuild_turns(rows).turns)


def _add_tool_call(log, call, output, **block):
    """One tool call as a Codex session stores it: its result three times over."""
    use = {"type": "tool_use", "id": call, "name": "Bash", "input": {"command": "make"}}
    result = {"type": "tool_result", "tool_use_id": call, "content": output, **block}
    log.add("assistant", {"message": {"content": [use]}, "content": [use]})
    log.add("user", {"message": {"content": [result]}, "content": [result]})
    log.add("content_block_start", {"index": 1, "content_block": result})
    log.add("content_block_stop", {"index": 1})


def _tool_heavy(output=_OUTPUT, *, turns=4, calls=3, open_turn=True) -> _Frames:
    log = _Frames()
    for n in range(turns):
        start = log.seq
        log.user(f"U{n}")
        for i in range(calls):
            _add_tool_call(log, f"call-{n}-{i}", output)
        log.add("assistant", {"message": {"content": [{"type": "text", "text": f"Done {n}"}]}})
        log.settle(start)
    if open_turn:
        log.user("U-open")
        _add_tool_call(log, "call-open", output)
    return log


def _stored_size(log) -> int:
    return sum(len(json.dumps(row.payload)) for row in log.rows)


# ── the restore ──────────────────────────────────────────────────────


async def test_a_log_far_over_the_budget_restores_every_turn(tmp_path):
    log = _tool_heavy()
    assert _stored_size(log) > 10 * _BUDGET
    async with _forge(log.rows) as client:
        broker = _broker(tmp_path, log, client, history_hydration_max_bytes=_BUDGET)
        await broker._hydrate_conversation_history()

    assert broker._history_incomplete is False
    assert cap_telemetry.cap_hit_counts() == {}
    assert cap_telemetry.degraded_counts() == {}
    restored = [turn_record(turn) for turn in broker._conversation_turns]
    full = rebuild_turns(log.rows).turns
    assert [
        {key: turn[key] for key in ("id", "role", "content", "metadata")} for turn in restored
    ] == [{key: turn[key] for key in ("id", "role", "content", "metadata")} for turn in full]
    assert [turn["parts"] for turn in restored] == [turn["parts"] for turn in _expected(log.rows)]


async def test_the_read_does_not_grow_with_tool_output():
    small, large = _tool_heavy("x" * 2000), _tool_heavy("x" * 200_000)
    sizes = []
    for log in (small, large):
        async with _forge(log.rows) as client:
            await _fetch(client, log)
            sizes.append(client.downloaded)
    assert sizes[1] - sizes[0] < 1000  # longer byte counts, and nothing else


@pytest.mark.parametrize("build", _LOGS)
@pytest.mark.parametrize("page", [1, 3, 50])
async def test_the_restored_turns_are_the_full_rebuild(build, page):
    log = build()
    async with _forge(log.rows) as client:
        client.log._rows = {k: r for k, r in client.log._rows.items() if r.kind != "log_gap"}
        rows = list(client.log._rows.values())
        restored = await _fetch(client, log, page_size=page)
    # A log that needs a text repair keeps its texts; every other one leaves them behind.
    assert strip_tool_result_bodies(restored) == _expected(rows)


@pytest.mark.parametrize("seed", range(20))
async def test_random_logs_restore_to_the_full_rebuild(seed):
    rng = random.Random(seed)
    log = _Frames()
    for n in range(rng.randint(1, 8)):
        step = rng.choice(["exchange", "timed", "work", "call", "user", "ack", "note", "error"])
        if step in ("exchange", "timed"):
            log.exchange(n, timed=step == "timed", calls=rng.randint(1, 3))
        elif step == "work":
            log.work(f"loose-{n}", timed=rng.random() < 0.5)
        elif step == "call":
            _add_tool_call(log, f"call-{n}", rng.choice(["ok", _OUTPUT]))
        elif step == "user":
            log.user(f"loose-user-{n}", timed=rng.random() < 0.5)
        elif step == "ack":
            log.add("user_active", {"id": f"U{rng.randint(0, 8)}"})
        elif step == "note":
            log.turn({"id": f"note-{n}", "role": "assistant", "content": "post", "parts": []})
        else:
            log.add("error", {"message": "boom"})
    async with _forge(log.rows) as client:
        restored = await _fetch(client, log, page_size=rng.randint(1, 5))
    assert restored == _expected(log.rows)


async def test_a_frozen_head_bounds_both_reads():
    log = _tool_heavy(open_turn=False)
    head = log.seq
    log.exchange(9)
    async with _forge(log.rows) as client:
        assert await _fetch(client, log, head=head) == _expected(log.rows[:head])


async def test_raw_frames_of_settled_turns_are_not_read():
    log = _tool_heavy()
    boundary = max(
        row.seq
        for row in log.rows
        if row.kind == "conversation.turn" and row.payload["turn"]["role"] == "assistant"
    )
    async with _forge(log.rows) as client:
        await _fetch(client, log)
        settled = {kind for seq, kind in client.log.kinds_read if seq <= boundary}
    assert settled == {"conversation.turn", "result"}


async def test_an_older_forge_gives_the_same_turns_with_their_text():
    """It ignores the option and sends the rows as stored: larger, never different."""
    log = _tool_heavy()
    async with _forge(log.rows, drop_params=["tool_output"]) as client:
        assert await _fetch(client, log) == rebuild_turns(log.rows).turns


async def test_both_reads_share_one_budget():
    log = _tool_heavy("ok")
    async with _forge(log.rows) as client:
        await _fetch(client, log)
        whole = client.downloaded
        await _fetch(client, log, max_bytes=whole + 100)
        with pytest.raises(HistoryBudgetExceededError, match="history_hydration_max_bytes"):
            await _fetch(client, log, max_bytes=whole - 1)
    assert cap_telemetry.cap_hit_counts() == {"history_hydration_max_bytes": 1}


async def test_both_reads_share_one_deadline():
    log = _tool_heavy("ok")
    async with _forge(log.rows) as client:
        with pytest.raises(HistoryReadTimeoutError, match="history_hydration_timeout_seconds"):
            await _fetch(client, log, timeout_seconds=1e-6)
    assert cap_telemetry.cap_hit_counts() == {"history_hydration_timeout_seconds": 1}


# ── repairs need the exact text ──────────────────────────────────────


async def test_a_turn_repaired_from_native_frames_is_restored_exactly():
    log = _legacy_with_native_frames()
    async with _forge(log.rows) as client:
        assert await _fetch(client, log) == rebuild_turns(log.rows).turns


async def test_a_stored_repair_is_applied_to_the_exact_turn():
    """Its digest covers the tool results, so a placeholder would void the repair."""
    native = _legacy_with_native_frames()
    [end] = native.rows[-2:-1]
    del native.rows[-2:]
    _add_tool_call(native, "c2", _OUTPUT)
    native.add("result", end.payload)
    [candidate] = reduce_frames(native.rows).turns
    results = [part for part in candidate["parts"] if part["type"] != "text"]
    original = {**candidate, "content": "Checking.\nDone.", "parts": results, "metadata": {}}
    repaired = repair_legacy_turn(original, candidate, source_head=native.seq)
    assert repaired is not None
    log = _Frames(native.sid)
    for _ in range(native.seq):
        log.add("system", {})
    log.turn(original)
    log.add(REPAIR_KIND, repair_marker([repaired]))
    async with _forge(log.rows) as client:
        restored = await _fetch(client, log)
    assert restored == rebuild_turns(log.rows).turns
    assert "text" in [part["type"] for part in restored[0]["parts"]]


# ── results that are more than output ────────────────────────────────


def _declined(text=CLI_REJECTION_PREFIX + " " + "because " * 400) -> _Frames:
    log = _Frames()
    ask = {"type": "tool_use", "id": "ask", "name": "AskUserQuestion", "input": {"questions": []}}
    log.add("user", {"uuid": "U0", "message": {"content": "go"}})
    log.add("assistant", {"message": {"content": [ask]}})
    answer = {"type": "tool_result", "tool_use_id": "ask", "content": text, "is_error": True}
    log.add("user", {"message": {"content": [answer]}})
    return log


async def test_a_question_declined_in_the_terminal_stays_declined():
    """Claude's decline is recognised by its text, so that text is never left out."""
    log = _declined()
    async with _forge(log.rows) as client:
        restored = await _fetch(client, log)
    assert restored == rebuild_turns(log.rows).turns
    assert restored[-1]["parts"][-1]["metadata"]["dismissed"] is True


def test_a_stripped_result_keeps_everything_but_its_text():
    part = {
        "type": "tool_result",
        "tool_use_id": "t",
        "content": _OUTPUT,
        "is_error": True,
        "metadata": {"dismissed": True},
        "ended_at": "2027-01-01T05:00:00+00:00",
        "conversation_timeline": {"schema": 1, "seq": 3},
    }
    stripped = strip_tool_result_body(part)
    assert is_elided_block(stripped)
    assert stripped["byte_size"] == len(_OUTPUT)
    assert {**stripped, "content": _OUTPUT}.items() >= part.items()
    assert strip_tool_result_body(stripped) == stripped
    small = {**part, "content": "ok"}
    assert strip_tool_result_body(small) is small


# ── merging with the local cache ─────────────────────────────────────


async def test_the_local_cache_keeps_the_text_it_has(tmp_path):
    log = _tool_heavy()
    full = rebuild_turns(log.rows).turns
    async with _forge(log.rows) as client:
        broker = _broker(tmp_path, log, client, history_hydration_max_bytes=_BUDGET)
        broker._conversation_turns = [ConversationTurn(**turn) for turn in full[:4]]
        await broker._hydrate_conversation_history()
    assert broker._history_incomplete is False
    parts = [turn.parts for turn in broker._conversation_turns]
    assert parts[:4] == [turn["parts"] for turn in full[:4]]
    assert parts[4:] == [turn["parts"] for turn in _expected(log.rows)[4:]]


async def test_a_second_restart_agrees_with_the_first(tmp_path):
    log = _tool_heavy()
    async with _forge(log.rows) as client:
        first = _broker(tmp_path, log, client, history_hydration_max_bytes=_BUDGET)
        await first._hydrate_conversation_history()
        second = _broker(tmp_path, log, client, history_hydration_max_bytes=_BUDGET)
        second._load_conversation_history()
        await second._hydrate_conversation_history()
    assert second._history_incomplete is False
    assert second._conversation_turns == first._conversation_turns


def _turn_with(*parts) -> dict:
    return {"id": "a", "role": "assistant", "content": "", "parts": list(parts), "metadata": {}}


def _tool_result(content, call="t") -> dict:
    return {"type": "tool_result", "tool_use_id": call, "content": content, "is_error": False}


def test_merging_fills_a_placeholder_from_either_side():
    whole = _tool_result(_OUTPUT)
    bare = strip_tool_result_body(whole)
    newer = {"type": "text", "text": "more"}
    assert merge_history_turns([_turn_with(bare)], [_turn_with(whole, newer)])[0]["parts"] == [
        whole,
        newer,
    ]
    assert merge_history_turns([_turn_with(whole, newer)], [_turn_with(bare)])[0]["parts"] == [
        whole,
        newer,
    ]


def test_merging_still_refuses_a_different_result():
    bare = strip_tool_result_body(_tool_result(_OUTPUT))
    with pytest.raises(ValueError, match="conflicting content"):
        merge_history_turns([_turn_with(bare)], [_turn_with(_tool_result("y" * 9000))])


# ── loading a result's text on demand ────────────────────────────────


@asynccontextmanager
async def _restored(tmp_path, monkeypatch, log, **settings):
    async with _forge(log.rows) as client:
        broker = _broker(tmp_path, log, client, **settings)
        await broker._hydrate_conversation_history()
        assert broker._history_incomplete is False
        module = importlib.import_module("skuld.broker")
        monkeypatch.setattr(module, "broker", broker)
        client.downloaded = 0
        yield broker, client, module


async def test_an_expanded_result_is_read_from_the_log(tmp_path, monkeypatch):
    log = _tool_heavy()
    async with _restored(tmp_path, monkeypatch, log, history_hydration_max_bytes=_BUDGET) as (
        _,
        client,
        module,
    ):
        for call in ("call-0-1", "call-open"):
            assert await module.get_tool_result(call) == {
                "tool_use_id": call,
                "content": _OUTPUT,
                "is_error": False,
                "input": {"command": "make"},
            }
        assert client.downloaded < 5 * len(_OUTPUT)  # the one result, not its whole turn
        with pytest.raises(HTTPException) as missing:
            await module.get_tool_result("no-such-call")
    assert missing.value.status_code == 404


async def test_a_result_forge_cannot_serve_is_an_error_not_an_empty_result(tmp_path, monkeypatch):
    log = _tool_heavy()
    async with _restored(tmp_path, monkeypatch, log) as (broker, _, module):

        async def down(_request):
            return httpx.Response(503)

        async with httpx.AsyncClient(
            base_url="http://forge.test", transport=httpx.MockTransport(down)
        ) as client:
            broker._http_client = broker._session_http_client = client
            with pytest.raises(HTTPException) as refused:
                await module.get_tool_result("call-0-1")
            with pytest.raises(HTTPException) as unread:
                await module.get_conversation_history()
    assert refused.value.status_code == unread.value.status_code == 503
    assert "call-0-1" in str(refused.value.detail)


async def test_a_forge_that_cannot_look_up_one_tool_says_so(tmp_path, monkeypatch):
    log = _tool_heavy()
    async with _forge(log.rows, drop_params=["tool_use_id"]) as client:
        async with _restored(tmp_path, monkeypatch, log) as (broker, _, module):
            broker._http_client = broker._session_http_client = client
            with pytest.raises(HTTPException) as refused:
                await module.get_tool_result("call-0-1")
    assert refused.value.status_code == 503
    assert "Upgrade Forge" in str(refused.value.detail)


async def test_a_full_read_carries_every_result_and_a_shallow_one_loads_nothing(
    tmp_path, monkeypatch
):
    log = _tool_heavy()
    full = rebuild_turns(log.rows).turns
    async with _restored(tmp_path, monkeypatch, log) as (broker, client, module):
        shallow = await module.get_conversation_history(detail="shallow")
        assert client.downloaded == 0
        # A client sees the same placeholders whether or not the broker restarted.
        assert [t["parts"] for t in shallow["turns"]] == [t["parts"] for t in elide_turns(full)]
        for _ in range(2):
            whole = await module.get_conversation_history()
            assert [turn["parts"] for turn in whole["turns"]] == [turn["parts"] for turn in full]
        once = client.downloaded
        await module.get_conversation_history()
        assert client.downloaded == once
        # What was loaded for a reader is not written back into the conversation.
        assert any(is_elided_block(p) for t in broker._conversation_turns for p in t.parts)


async def test_a_socket_replay_with_placeholders_says_it_is_shallow():
    from skuld.conversation_snapshot import prepare_conversation_snapshot

    turns = _expected(_tool_heavy(turns=1).rows)
    frame = prepare_conversation_snapshot({"turns": turns}, max_bytes=1 << 20)
    assert frame["detail"] == "shallow"
    assert "detail" not in prepare_conversation_snapshot({"turns": []}, max_bytes=1 << 20)


async def test_a_stopped_session_is_read_whole_after_a_restart(tmp_path, monkeypatch):
    """Forge prefers a session's archive to its log, but not one that left texts out."""
    log = _tool_heavy()
    async with _restored(tmp_path, monkeypatch, log) as (broker, _, _):
        broker._archive_store = MagicMock()
        await broker._write_workspace_archive()
    archived = broker._archive_store.write_archive.call_args.kwargs["transcript_payload"]
    full = {"turns": rebuild_turns(log.rows).turns}

    def forge(log_transcript):
        service = SessionArchiveService(MagicMock(), MagicMock(), MagicMock())
        service._workspace_dir_candidates = AsyncMock(return_value=(None, []))
        service._archive_store.load_transcript.return_value = archived
        service._load_event_log_transcript = AsyncMock(return_value=log_transcript)
        return service

    assert await forge(full).get_transcript(log.sid) == full
    # With the log gone, the archive is all there is: the prose, and what was left out.
    assert await forge(None).get_transcript(log.sid) == archived


async def test_a_sent_file_is_still_downloadable(tmp_path, monkeypatch):
    path = tmp_path / "report.txt"
    path.write_text("the report")
    file_uuid = "0e9c1f6e-3f0f-4f7e-9a53-0d7c3b2f4a11"
    sent = {"attachments": [{"file_uuid": file_uuid, "path": str(path)}], "note": "n" * 2000}
    log = _Frames()
    log.add("user", {"uuid": "U0", "message": {"content": "send it"}})
    use = {
        "type": "tool_use",
        "id": "send",
        "name": "SendUserFile",
        "input": {"files": [str(path)]},
    }
    log.add("assistant", {"message": {"content": [use]}})
    log.add("user", {"message": {"content": [_tool_result(json.dumps(sent), "send")]}})
    log.add("result", {"subtype": "success", "result": ""})
    async with _restored(tmp_path, monkeypatch, log) as (_, _, module):
        answer = await module.download_send_user_file("send", file_uuid)
    assert SimpleNamespace(path=str(answer.path)) == SimpleNamespace(path=str(path))


async def test_open_and_plain_logs_need_no_on_demand_read(tmp_path, monkeypatch):
    """Nothing large, nothing to load: a full read costs Forge nothing."""
    log = _tool_heavy("ok")
    async with _restored(tmp_path, monkeypatch, log) as (_, client, module):
        await module.get_conversation_history()
        assert client.downloaded == 0


def test_the_helper_logs_hold_large_results():
    assert all(
        _expected(build().rows) != rebuild_turns(build().rows).turns
        for build in (_plain, _open_turn)
    )
