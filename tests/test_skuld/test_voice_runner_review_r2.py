"""LEX-3002 review round 2 (lead fix): watchdog recovery, stop during it, operator visibility.

Each test reproduces a finding of the r2 review of 680edd62d and fails there
(negative control). The reviewer's probes are ported here, with slow fake turns
("TOOL 1 ..."): instant turns hide the race.

* M1: during watchdog recovery nothing reaches the wedged process; queued work
  runs on the replacement with its own result, and the interrupted message gets
  exactly one terminal frame, also when the old process's late result arrives.
* M2: ``stop()`` during a recovery leaves no Claude running and reports every
  accepted message.
* L1: the watchdog's hits reach the broker's health payload.
* L2: Skuld itself keeps ``claude_stream.mcp_config_file`` inside the workspace.
* L3: without the echo, ``user_consumed`` comes from the reader, before the
  turn's first frame.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import skuld.transports.persistent_subprocess as ps
from skuld.broker import Broker
from skuld.config import SkuldSettings
from skuld.transports import mcp_config
from tests.test_skuld.test_voice_runner_delivery import fake_claude  # noqa: F401 (fixture)
from tests.test_skuld.test_voice_runner_review_r1 import _not_completed, _of, _transport, _wait


def _terminal_for(events: list[dict], request_id: str) -> list[dict]:
    """Frames that end a message: its result, or a report naming it."""
    frames = [e for e in _of(events, "result") if e.get("request_id") == request_id]
    frames += [
        e
        for e in _not_completed(events)
        if any(m.get("request_id") == request_id for m in e.get("messages") or [])
    ]
    return frames


def _watchdog_reports(events: list[dict]) -> list[dict]:
    return [e for e in _not_completed(events) if "interrupt_result_timeout_s" in e["content"]]


# ---- M1 -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_message_accepted_during_the_watchdog_report_runs_on_the_replacement(
    tmp_path,
    fake_claude,  # noqa: F811
    monkeypatch,
) -> None:
    """Probe 1: C arrives while the broker handles A's report; B and C run on the new Claude."""
    monkeypatch.setenv("FAKE_CLAUDE_SILENT_INTERRUPT", "1")
    transport = _transport(tmp_path / "ws", interrupt_result_timeout_s=0.3)
    events: list[dict] = []

    async def on_event(event: dict) -> None:
        events.append(event)
        if event in _watchdog_reports(events):
            # A user message arrives on the WS while the broker persists the report.
            await transport.send_message("TOOL 1 third", msg_id="m-c", request_id="r-c")
            await asyncio.sleep(0.3)

    transport.on_event(on_event)
    await transport.start()
    try:
        first = transport._process
        await transport.send_message("TOOL 60 hangs", msg_id="m-a", request_id="r-a")
        await transport.send_message("TOOL 1 next", msg_id="m-b", request_id="r-b")
        assert await _wait(lambda: _of(events, "assistant"), 5)
        await transport.interrupt(request_id="r-a")
        assert await _wait(lambda: len(_of(events, "result")) >= 2, 10), events
        results = _of(events, "result")
        assert [(r["request_id"], r["subtype"]) for r in results] == [
            ("r-b", "success"),
            ("r-c", "success"),
        ]
        assert len(_terminal_for(events, "r-a")) == 1
        assert [r["messages"] for r in _not_completed(events)] == [
            [{"msg_id": "m-a", "request_id": "r-a"}]
        ]
        assert first.returncode is not None and transport._process is not first
        assert transport.interrupt_watchdog_hits == 1
    finally:
        await transport.stop()


@pytest.mark.asyncio
async def test_the_wedged_process_never_receives_the_next_message(
    tmp_path,
    fake_claude,  # noqa: F811
    monkeypatch,
) -> None:
    """M1: once the watchdog fired, no user line is written to the old process.

    A message accepted while the broker handles A's report wakes the writer;
    B and C must both go to the replacement (the fake logs each line's pid).
    """
    monkeypatch.setenv("FAKE_CLAUDE_SILENT_INTERRUPT", "1")
    transport = _transport(tmp_path / "ws", interrupt_result_timeout_s=0.3)
    events: list[dict] = []

    async def on_event(event: dict) -> None:
        events.append(event)
        if event in _watchdog_reports(events):
            await transport.send_message("TOOL 1 third", msg_id="m-c", request_id="r-c")
            await asyncio.sleep(0.3)  # the broker is slow to persist the report

    transport.on_event(on_event)
    await transport.start()
    try:
        await transport.send_message("TOOL 60 hangs", msg_id="m-a", request_id="r-a")
        await transport.send_message("TOOL 1 next", msg_id="m-b", request_id="r-b")
        assert await _wait(lambda: _of(events, "assistant"), 5)
        await transport.interrupt(request_id="r-a")
        assert await _wait(lambda: len(_of(events, "result")) >= 2, 10), events
        rows = [json.loads(line) for line in (fake_claude / "stdin.jsonl").read_text().splitlines()]
        pid_of = {
            row["line"]["message"]["content"]: row["pid"]
            for row in rows
            if row["line"]["type"] == "user"
        }
        assert pid_of["TOOL 1 next"] != pid_of["TOOL 60 hangs"], "B was written to the old Claude"
        assert pid_of["TOOL 1 third"] == pid_of["TOOL 1 next"]
        users = [row["line"]["message"]["content"] for row in rows if row["line"]["type"] == "user"]
        assert users == ["TOOL 60 hangs", "TOOL 1 next", "TOOL 1 third"]
    finally:
        await transport.stop()


@pytest.mark.asyncio
async def test_a_late_result_of_the_dropped_turn_is_never_a_second_terminal_frame(
    tmp_path,
    fake_claude,  # noqa: F811
    monkeypatch,
) -> None:
    """M1: the old Claude sends A's result while the broker still handles A's report.

    Nobody may read it: it would be a second terminal frame for A (or end B).
    """
    monkeypatch.setenv("FAKE_CLAUDE_LATE_INTERRUPT_S", "0.3")
    transport = _transport(tmp_path / "ws", interrupt_result_timeout_s=0.2)
    events: list[dict] = []

    async def on_event(event: dict) -> None:
        events.append(event)
        if event in _watchdog_reports(events):
            await asyncio.sleep(0.6)  # the late result arrives meanwhile

    transport.on_event(on_event)
    await transport.start()
    try:
        await transport.send_message("TOOL 60 hangs", msg_id="m-a", request_id="r-a")
        await transport.send_message("TOOL 1 next", msg_id="m-b", request_id="r-b")
        assert await _wait(lambda: _of(events, "assistant"), 5)
        await transport.interrupt(request_id="r-a")
        assert await _wait(
            lambda: (
                any(r.get("request_id") == "r-b" for r in _of(events, "result"))
                or len(_not_completed(events)) > 1
            ),
            10,
        ), events
        await asyncio.sleep(0.3)
        assert [(r.get("request_id"), r["subtype"]) for r in _of(events, "result")] == [
            ("r-b", "success")
        ]
        assert len(_terminal_for(events, "r-a")) == 1
        assert [r["messages"] for r in _not_completed(events)] == [
            [{"msg_id": "m-a", "request_id": "r-a"}]
        ]
    finally:
        await transport.stop()


@pytest.mark.asyncio
async def test_probe_a_late_result_read_after_the_watchdog_leaves_b_running(
    tmp_path,
    fake_claude,  # noqa: F811
    monkeypatch,
) -> None:
    """Probe 3: a late result handed on as if read by the reader never ends A twice or B."""
    monkeypatch.setenv("FAKE_CLAUDE_SILENT_INTERRUPT", "1")
    transport = _transport(tmp_path / "ws", interrupt_result_timeout_s=0.3)
    events: list[dict] = []
    injected = False

    async def on_event(event: dict) -> None:
        nonlocal injected
        events.append(event)
        if event.get("code") == "message_not_completed" and not injected:
            injected = True
            data = {"type": "result", "subtype": "error_during_execution", "is_error": True}
            ended = await transport._start_turn_end(dict(data))
            await transport._emit(dict(data))
            transport._finish_turn_end(ended, data)
            await asyncio.sleep(0.2)

    transport.on_event(on_event)
    await transport.start()
    try:
        await transport.send_message("TOOL 60 hangs", msg_id="m-a", request_id="r-a")
        await transport.send_message("TOOL 1 next", msg_id="m-b", request_id="r-b")
        assert await _wait(lambda: _of(events, "assistant"), 5)
        await transport.interrupt(request_id="r-a")
        assert await _wait(
            lambda: any(r.get("request_id") == "r-b" for r in _of(events, "result")), 10
        ), events
        assert any(
            r.get("request_id") == "r-b" and r["subtype"] == "success"
            for r in _of(events, "result")
        )
        assert len(_terminal_for(events, "r-a")) == 1
    finally:
        await transport.stop()


# ---- M2 -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stop_during_the_watchdog_restart_leaves_no_claude(
    tmp_path,
    fake_claude,  # noqa: F811
    monkeypatch,
) -> None:
    """Probe 2: stop() while the watchdog replaces Claude; nothing survives, all reported."""
    monkeypatch.setenv("FAKE_CLAUDE_SILENT_INTERRUPT", "1")
    real_stop = ps._stop_process
    stopping: list[asyncio.subprocess.Process] = []

    async def slow_stop(proc, *args, **kwargs):
        stopping.append(proc)
        await asyncio.sleep(0.5)  # a wedged CLI that takes a while to die
        return await real_stop(proc, *args, **kwargs)

    monkeypatch.setattr(ps, "_stop_process", slow_stop)
    spawned: list[int] = []
    real_exec = asyncio.create_subprocess_exec

    async def counting_exec(*args, **kwargs):
        spawned.append(1)
        return await real_exec(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", counting_exec)
    transport = _transport(tmp_path / "ws", interrupt_result_timeout_s=0.3)
    events: list[dict] = []

    async def on_event(event: dict) -> None:
        events.append(event)

    transport.on_event(on_event)
    await transport.start()
    first = transport._process
    try:
        await transport.send_message("TOOL 60 hangs", msg_id="m-a", request_id="r-a")
        await transport.send_message("TOOL 1 queued", msg_id="m-b", request_id="r-b")
        assert await _wait(lambda: _of(events, "assistant"), 5)
        await transport.interrupt(request_id="r-a")
        assert await _wait(lambda: _not_completed(events), 3)
        assert await _wait(lambda: stopping, 2)  # the watchdog is inside _stop_process(old)
        await transport.stop()
        await asyncio.sleep(1.0)
        assert transport._process is None, "a Claude process was spawned after stop()"
        assert spawned == [1], "only the first Claude was ever spawned"
        assert first.returncode is not None
        assert [r["messages"] for r in _not_completed(events)] == [
            [{"msg_id": "m-a", "request_id": "r-a"}],
            [{"msg_id": "m-b", "request_id": "r-b"}],
        ]
        assert not transport._watchdogs
    finally:
        proc = transport._process
        if proc is not None and proc.returncode is None:
            proc.kill()


@pytest.mark.asyncio
async def test_stop_without_a_process_still_reports_queued_messages(tmp_path) -> None:
    """M2: the early-return path abandons accepted messages loudly too."""
    transport = ps.PersistentSubprocessTransport(str(tmp_path), queued_delivery=True)
    events: list[dict] = []

    async def on_event(event: dict) -> None:
        events.append(event)

    transport.on_event(on_event)
    transport._queue.append(
        ps._QueuedMessage(content="x", uuid="u", msg_id="m-q", request_id="r-q")
    )
    await transport.stop()
    assert [r["messages"] for r in _not_completed(events)] == [
        [{"msg_id": "m-q", "request_id": "r-q"}]
    ]


# ---- L1 -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_watchdog_hits_are_on_the_broker_health_payload(tmp_path, monkeypatch) -> None:
    import skuld.broker_api as api

    broker = Broker(
        settings=SkuldSettings(session={"id": "health", "workspace_dir": str(tmp_path)})
    )
    broker._transport = SimpleNamespace(interrupt_watchdog_hits=2)
    monkeypatch.setattr(api, "broker", broker)
    health = await api.health()
    assert health["transport_counters"] == {"interrupt_watchdog_hits": 2}


# ---- L2 -------------------------------------------------------------------


class TestWorkspaceConfigFile:
    def test_a_file_in_the_workspace_resolves(self, tmp_path: Path) -> None:
        (tmp_path / "lexi-runner.mcp.json").write_text("{}")
        assert (
            mcp_config.workspace_config_file(tmp_path, "lexi-runner.mcp.json")
            == (tmp_path / "lexi-runner.mcp.json").resolve()
        )

    @pytest.mark.parametrize("configured", ["/etc/hosts", "~/x.json", ".", "sub/..", "../x.json"])
    def test_paths_outside_or_not_a_file_are_refused(self, tmp_path: Path, configured) -> None:
        with pytest.raises(RuntimeError, match="claude_stream.mcp_config_file"):
            mcp_config.workspace_config_file(tmp_path, configured)

    def test_a_symlink_out_of_the_workspace_is_refused(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        outside = tmp_path / "host-claude.json"
        outside.write_text('{"mcpServers": {"host": {"command": "x"}}}')
        (workspace / "lexi-runner.mcp.json").symlink_to(outside)
        with pytest.raises(RuntimeError, match="outside the workspace"):
            mcp_config.workspace_config_file(workspace, "lexi-runner.mcp.json")

    def test_the_broker_refuses_an_absolute_config_file(self, tmp_path: Path) -> None:
        outside = tmp_path / "abs.mcp.json"
        outside.write_text(json.dumps({"mcpServers": {"x": {"command": "node"}}}))
        workspace = tmp_path / "ws"
        workspace.mkdir()
        broker = Broker(
            settings=SkuldSettings(
                session={"id": "cmd-build", "workspace_dir": str(workspace)},
                claude_stream={"mcp_config_file": str(outside)},
            )
        )
        with pytest.raises(RuntimeError, match="not relative"):
            broker._effective_mcp_server_names()


# ---- L3 -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_without_the_echo_the_reader_reports_the_turn_start(
    tmp_path,
    fake_claude,  # noqa: F811
) -> None:
    """L3: user_consumed is emitted by the reader, just before the turn's first frame."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    transport = ps.PersistentSubprocessTransport(str(workspace), queued_delivery=True)
    events: list[tuple[str, dict]] = []

    async def on_event(event: dict) -> None:
        events.append((asyncio.current_task().get_name(), event))

    transport.on_event(on_event)
    await transport.start()
    try:
        await transport.send_message("TOOL 0.2 job", msg_id="m-a", request_id="r-a")
        assert await _wait(lambda: any(e.get("type") == "result" for _, e in events), 5)
        kinds = [(task, e["type"]) for task, e in events if e.get("type") != "system"]
        assert kinds[0] == ("claude-stdout-reader", "user_consumed")
        assert [k for _, k in kinds][:2] == ["user_consumed", "assistant"]
    finally:
        await transport.stop()
