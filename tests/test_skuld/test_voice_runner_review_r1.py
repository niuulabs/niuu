"""LEX-3002 review round 1: queued delivery under failing callbacks, respawns and interrupts.

Each test reproduces a finding of the r1 review of 85769b5f8 and fails there
(negative control); the reviewers' probes are the starting point. They run the
real transport against the fake stream-json CLI (``fake_stream_json_claude.py``),
or a stubbed process where noted.

* H1: an event callback that raises must not kill the reader or the writer.
* M1: an interrupt names its turn and never cancels the next one; every
  ``result`` names the message whose turn it ended.
* M2: an interrupt Claude acknowledges without a ``result`` ends the turn after
  ``interrupt_result_timeout_s``, loudly, and the queue moves on.
* M3: the reader of a process that died never cleans up its successor's queue.
* M4: the broker does not mark a queued message active before its turn starts.
* M5: Chronicle's stop summary is the summary's own answer.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from skuld.chronicle import ChronicleMixin
from skuld.transports.persistent_subprocess import PersistentSubprocessTransport
from tests.test_skuld.test_persistent_subprocess import _make_proc, _system_line
from tests.test_skuld.test_voice_runner_delivery import (  # noqa: F401 (fixture)
    Harness,
    fake_claude,
)


async def _wait(predicate, timeout: float = 10.0) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            return False
        await asyncio.sleep(0.02)
    return True


def _transport(workspace, **kwargs) -> PersistentSubprocessTransport:
    workspace.mkdir(exist_ok=True)
    return PersistentSubprocessTransport(
        str(workspace), queued_delivery=True, replay_user_messages=True, **kwargs
    )


def _of(events: list[dict], kind: str) -> list[dict]:
    return [e for e in events if e.get("type") == kind]


def _not_completed(events: list[dict]) -> list[dict]:
    return [e for e in events if e.get("code") == "message_not_completed"]


# ---- H1 -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_callback_raising_on_user_consumed_leaves_the_queue_running(
    tmp_path,
    fake_claude,  # noqa: F811
) -> None:
    """H1: the broker's handler raises on an echo; both messages still finish."""
    transport = _transport(tmp_path / "ws")
    events: list[dict] = []

    async def on_event(event: dict) -> None:
        events.append(event)
        if event.get("type") == "user_consumed":
            raise RuntimeError("broker hiccup")

    transport.on_event(on_event)
    await transport.start()
    try:
        await transport.send_message("first", msg_id="m-a", request_id="r-a")
        await transport.send_message("second", msg_id="m-b", request_id="r-b")
        assert await _wait(lambda: len(_of(events, "result")) == 2, 5), events
        assert [r["result"] for r in _of(events, "result")] == ["done: first", "done: second"]
        assert not _not_completed(events)
        assert transport.is_alive
    finally:
        await transport.stop()


@pytest.mark.asyncio
async def test_a_callback_raising_on_a_failure_report_leaves_the_writer_running(
    tmp_path,
) -> None:
    """H1: reporting an unwritable message raises in the callback; the next is still reported."""
    proc = _make_proc([_system_line("s")])
    transport = PersistentSubprocessTransport(str(tmp_path), queued_delivery=True)
    reports: list[dict] = []

    async def on_event(event: dict) -> None:
        if event.get("code") == "message_not_completed":
            reports.append(event)
            raise RuntimeError("broker hiccup")

    transport.on_event(on_event)
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=proc)):
        await transport.start()
        proc.stdin.closed = True
        await transport.send_message("lost 1", msg_id="m-1", request_id="r-1")
        assert await _wait(lambda: len(reports) == 1, 2)
        await transport.send_message("lost 2", msg_id="m-2", request_id="r-2")
        assert await _wait(lambda: len(reports) == 2, 2), "the writer died on the first report"
        assert [r["messages"] for r in reports] == [
            [{"msg_id": "m-1", "request_id": "r-1"}],
            [{"msg_id": "m-2", "request_id": "r-2"}],
        ]
        proc.stdin.closed = False
        await transport.stop()


# ---- M1 -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_interrupt_for_a_finished_turn_does_not_cancel_the_next(
    tmp_path,
    fake_claude,  # noqa: F811
) -> None:
    """M1 (the reviewer's probe): S2 interrupts A just as A's result lands; B is not hit."""
    transport = _transport(tmp_path / "ws")
    events: list[dict] = []
    interrupts: list[asyncio.Task] = []

    async def on_event(event: dict) -> None:
        events.append(event)
        if event.get("type") == "result" and not interrupts:
            # S2's interrupt for A is handled just after A's result.
            interrupts.append(
                asyncio.ensure_future(_later(0.05, transport.interrupt(request_id="r-a")))
            )

    transport.on_event(on_event)
    await transport.start()
    try:
        await transport.send_message("TOOL 0.2 job-a", msg_id="m-a", request_id="r-a")
        await transport.send_message("TOOL 1.0 job-b", msg_id="m-b", request_id="r-b")
        assert await _wait(lambda: len(_of(events, "result")) == 2, 10), events
        await asyncio.gather(*interrupts)
        results = _of(events, "result")
        assert [(r["subtype"], r["request_id"], r["msg_id"]) for r in results] == [
            ("success", "r-a", "m-a"),
            ("success", "r-b", "m-b"),
        ]
        assert _of(events, "interrupt_ignored") == [
            {
                "type": "interrupt_ignored",
                "reason": "the turn it names is not running",
                "request_id": "r-a",
            }
        ]
    finally:
        await transport.stop()


async def _later(delay: float, coro) -> None:
    await asyncio.sleep(delay)
    await coro


@pytest.mark.asyncio
async def test_a_targeted_interrupt_ends_its_own_turn_and_the_result_names_it(
    tmp_path,
    fake_claude,  # noqa: F811
) -> None:
    """M1: an interrupt naming the running turn cancels it; the result carries its ids."""
    transport = _transport(tmp_path / "ws")
    events: list[dict] = []

    async def on_event(event: dict) -> None:
        events.append(event)

    transport.on_event(on_event)
    await transport.start()
    try:
        await transport.send_message("TOOL 60 hangs", msg_id="m-a", request_id="r-a")
        await transport.send_message("next", msg_id="m-b", request_id="r-b")
        assert await _wait(lambda: _of(events, "assistant"), 5)
        # An interrupt naming the queued message is not the running turn's.
        await transport.send_control("interrupt", request_id="r-b")
        await transport.send_control("interrupt", msg_id="m-a", request_id="r-a")
        assert await _wait(lambda: len(_of(events, "result")) == 2, 5), events
        results = _of(events, "result")
        assert [(r["subtype"], r["request_id"]) for r in results] == [
            ("error_during_execution", "r-a"),
            ("success", "r-b"),
        ]
        assert [e["request_id"] for e in _of(events, "interrupt_ignored")] == ["r-b"]
    finally:
        await transport.stop()


@pytest.mark.asyncio
async def test_a_turn_without_an_echo_is_consumed_before_its_result(tmp_path) -> None:
    """M1: no echo came (an older CLI); user_consumed still precedes the named result."""
    proc = _make_proc([_system_line("s")])
    transport = PersistentSubprocessTransport(
        str(tmp_path), queued_delivery=True, replay_user_messages=True
    )
    events: list[dict] = []

    async def on_event(event: dict) -> None:
        events.append(event)

    transport.on_event(on_event)
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=proc)):
        await transport.start()
        await transport.send_message("hi", msg_id="m-1", request_id="r-1")
        assert await _wait(lambda: bytes(proc.stdin.buf), 2)
        proc.stdout.push(b'{"type": "result", "subtype": "success", "result": "ok"}\n')
        assert await _wait(lambda: _of(events, "result"), 2)
        kinds = [e["type"] for e in events if e["type"] in ("user_consumed", "result")]
        assert kinds == ["user_consumed", "result"]
        assert _of(events, "result")[0]["request_id"] == "r-1"
        await transport.stop()


# ---- M2 -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_interrupt_acknowledged_without_a_result_ends_the_turn(
    tmp_path,
    fake_claude,  # noqa: F811
    monkeypatch,
) -> None:
    """M2: Claude answers the interrupt but sends no result; the watchdog ends the turn."""
    monkeypatch.setenv("FAKE_CLAUDE_SILENT_INTERRUPT", "1")
    transport = _transport(tmp_path / "ws", interrupt_result_timeout_s=0.5)
    events: list[dict] = []

    async def on_event(event: dict) -> None:
        events.append(event)

    transport.on_event(on_event)
    await transport.start()
    try:
        await transport.send_message("TOOL 60 hangs", msg_id="m-a", request_id="r-a")
        await transport.send_message("next", msg_id="m-b", request_id="r-b")
        assert await _wait(lambda: _of(events, "assistant"), 5)
        first = transport._process
        await transport.interrupt(request_id="r-a")
        assert await _wait(lambda: _of(events, "result"), 5), events
        # Claude was replaced, so a late result of the dropped turn is never read.
        assert transport._process is not first and first.returncode is not None
        reported = _not_completed(events)
        assert [r["messages"] for r in reported] == [[{"msg_id": "m-a", "request_id": "r-a"}]]
        assert "claude_stream.interrupt_result_timeout_s=0.5" in reported[0]["content"]
        assert transport.interrupt_watchdog_hits == 1
        assert [(r["result"], r["request_id"]) for r in _of(events, "result")] == [
            ("done: next", "r-b")
        ]
    finally:
        await transport.stop()


# ---- M3 -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_respawn_from_a_result_callback_runs_the_new_message(
    tmp_path,
    fake_claude,  # noqa: F811
) -> None:
    """M3 (the reviewer's probe): Claude dies right after A's result, B respawns it and runs."""
    transport = _transport(tmp_path / "ws")
    events: list[dict] = []
    sent_b = False

    async def on_event(event: dict) -> None:
        nonlocal sent_b
        events.append(event)
        if event.get("type") == "result" and not sent_b:
            sent_b = True
            transport._process.kill()
            await transport._process.wait()
            await transport.send_message("job-b", msg_id="m-b", request_id="r-b")
            await asyncio.sleep(0.3)

    transport.on_event(on_event)
    await transport.start()
    try:
        await transport.send_message("job-a", msg_id="m-a", request_id="r-a")
        assert await _wait(lambda: len(_of(events, "result")) == 2, 10), events
        assert [r["result"] for r in _of(events, "result")] == ["done: job-a", "done: job-b"]
        assert not _not_completed(events)
        assert transport.is_alive
    finally:
        await transport.stop()


@pytest.mark.asyncio
async def test_the_old_reader_never_discards_the_new_process_queue(
    tmp_path,
    fake_claude,  # noqa: F811
) -> None:
    """M3 (Codex): Claude dies mid-turn while its reader is in a callback; B goes to the new one.

    The dead turn is reported once; B, accepted after the respawn, runs there and
    is never reported as lost.
    """
    transport = _transport(tmp_path / "ws")
    events: list[dict] = []
    killed = False

    async def on_event(event: dict) -> None:
        nonlocal killed
        events.append(event)
        if event.get("type") == "user_consumed" and not killed:
            killed = True
            transport._process.kill()
            await transport._process.wait()
            await transport.send_message("job-b", msg_id="m-b", request_id="r-b")
            await asyncio.sleep(0.3)

    transport.on_event(on_event)
    await transport.start()
    try:
        await transport.send_message("TOOL 30 job-a", msg_id="m-a", request_id="r-a")
        assert await _wait(lambda: _of(events, "result"), 10), events
        assert [r["result"] for r in _of(events, "result")] == ["done: job-b"]
        assert [r["messages"] for r in _not_completed(events)] == [
            [{"msg_id": "m-a", "request_id": "r-a"}]
        ]
        await asyncio.sleep(0.3)
        assert len(_not_completed(events)) == 1
        assert transport.is_alive
    finally:
        await transport.stop()


@pytest.mark.asyncio
async def test_a_crashed_reader_stops_the_stubbed_process(tmp_path) -> None:
    """H1: the reader crash path stops the process, so it is no longer alive."""
    proc = _make_proc([_system_line("s"), b'{"type": "system", "subtype": "init"}\n'])
    transport = PersistentSubprocessTransport(str(tmp_path), queued_delivery=True)
    with (
        patch("asyncio.create_subprocess_exec", AsyncMock(return_value=proc)),
        patch.object(transport, "_capture_init_commands", side_effect=RuntimeError("bug")),
        patch("skuld.transports.persistent_subprocess._stop_process", AsyncMock()) as stop_process,
    ):
        await transport.start()
        assert await _wait(lambda: transport._reader_task.done(), 2)
        stop_process.assert_awaited_with(proc)
        assert isinstance(transport._reader_error, RuntimeError)
    await transport.stop()


# ---- M4 -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_queued_message_goes_active_at_its_own_turn_start(
    tmp_path,
    fake_claude,  # noqa: F811
) -> None:
    """M4: B, queued during A, is not flipped active by A's output, only by its own echo."""
    harness = Harness(tmp_path, fake_claude, claude_stream={"replay_user_messages": True})
    broker = harness.broker
    seen: list[tuple[float, dict]] = []

    async def on_event(event: dict) -> None:
        seen.append((asyncio.get_running_loop().time(), event))
        harness.events.append((asyncio.get_running_loop().time(), event))
        await broker._handle_cli_event(event)

    harness.transport.on_event(on_event)
    try:
        await harness.start()
        await harness.send("TOOL 1.0 job A", "r-a")
        assert await _wait(lambda: any(e.get("type") == "assistant" for _, e in seen), 5)
        await harness.send("job B", "r-b")
        await harness.settle_deliveries()
        b_id = next(
            f["id"] for _, f in harness.frames_of("user_delivered") if f["request_id"] == "r-b"
        )
        assert await _wait(lambda: len([e for _, e in seen if e.get("type") == "result"]) == 2, 10)
        a_result_frames = [
            i for i, (_, f) in enumerate(harness.frames) if f.get("type") == "result"
        ]
        b_active = [
            i
            for i, (_, f) in enumerate(harness.frames)
            if f.get("type") == "user_active" and f.get("id") == b_id
        ]
        b_consumed = [
            i
            for i, (_, f) in enumerate(harness.frames)
            if f.get("type") == "user_consumed" and f.get("request_id") == "r-b"
        ]
        assert b_consumed and b_active, harness.frames
        assert b_active[0] > b_consumed[0], "B went active before its turn started"
        assert b_active[0] > a_result_frames[0]
    finally:
        await harness.stop()


# ---- M5 -------------------------------------------------------------------


class _ChronicleHost(ChronicleMixin):
    def __init__(self, transport) -> None:
        self._transport = transport
        self._artifacts = MagicMock(files_changed=["a.py"])


@pytest.mark.asyncio
async def test_run_turn_returns_its_own_result_behind_a_running_turn(
    tmp_path,
    fake_claude,  # noqa: F811
) -> None:
    """M5: a turn queued behind a running one returns its own result, not the last one."""
    transport = _transport(tmp_path / "ws")
    await transport.start()
    try:
        await transport.send_message("earlier work", msg_id="m-a", request_id="r-a")
        assert await _wait(lambda: transport.last_result is not None, 5)
        await transport.send_message("TOOL 0.5 still running", msg_id="m-b", request_id="r-b")
        result = await asyncio.wait_for(transport.run_turn("the summary prompt"), 10)
        assert result["result"] == "done: the summary prompt"
    finally:
        await transport.stop()


@pytest.mark.asyncio
async def test_the_stop_summary_waits_for_the_summary_turn() -> None:
    """M5: Chronicle reads the summary turn's result, never the previous turn's."""
    transport = MagicMock()
    transport.is_alive = True
    transport.human_input_only = False
    transport.capabilities = MagicMock(queued_turns=True)
    transport.last_result = {"result": '{"summary": "the previous turn"}'}
    transport.send_message = AsyncMock()
    transport.run_turn = AsyncMock(return_value={"result": '{"summary": "the summary"}'})
    summary = await _ChronicleHost(transport)._generate_summary()
    assert summary["summary"] == "the summary"
    transport.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_broker_passes_the_interrupt_target_from_the_frame(
    tmp_path,
    fake_claude,  # noqa: F811
) -> None:
    """M1: ``target_request_id`` on the owner's interrupt frame reaches the transport."""
    harness = Harness(tmp_path, fake_claude, claude_stream={"replay_user_messages": True})
    try:
        await harness.start()
        await harness.send("TOOL 60 the job", "r-job")
        await harness.wait_for(lambda: harness.of_type("assistant"), 5, "the tool call")
        await harness.broker._dispatch_browser_message(
            {"type": "interrupt", "target_request_id": "r-other"}
        )
        assert [e["request_id"] for _, e in harness.of_type("interrupt_ignored")] == ["r-other"]
        assert not harness.of_type("result")
        await harness.broker._dispatch_browser_message(
            {"type": "interrupt", "target_request_id": "r-job"}
        )
        await harness.wait_for(lambda: harness.of_type("result"), 3, "the interrupted turn")
        result = harness.of_type("result")[0][1]
        assert (result["subtype"], result["request_id"]) == ("error_during_execution", "r-job")
    finally:
        await harness.stop()
