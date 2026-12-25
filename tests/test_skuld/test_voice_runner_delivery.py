"""LEX-3002: PersistentSubprocess delivery contract, queueing, echo and interrupt.

Each test drives a real :class:`Broker` whose transport is built by the broker
itself (``_create_transport``) from ``transport_adapter`` = PersistentSubprocess,
against the fake stream-json CLI in ``fake_stream_json_claude.py`` (on PATH as
``claude``). Messages go through the broker's own delivery path
(``_dispatch_browser_message`` → ``_deliver_user_message_and_ack``), with its
per-attempt timeout and retries, so the tests see what a Forge session sees.

Negative controls: on ab6c65e5e (before LEX-3002) the delivery, queueing, echo
and interrupt tests fail — the old ``send_message`` returned only at the turn's
``result``, so a turn longer than ``delivery.attempt_timeout_seconds`` was
retried (written again) and a second message was written into the running turn,
where the CLI folds it; the transport had no echo handling and no interrupt.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from skuld.broker import Broker
from skuld.config import SkuldSettings

PERSISTENT = "skuld.transports.persistent_subprocess.PersistentSubprocessTransport"
FAKE_CLI = Path(__file__).with_name("fake_stream_json_claude.py")


@pytest.fixture
def fake_claude(tmp_path, monkeypatch) -> Path:
    """Put the fake CLI on PATH as ``claude``; returns its log directory."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_dir = tmp_path / "fake-claude-log"
    log_dir.mkdir()
    script = bin_dir / "claude"
    script.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_CLI}" "$@"\n')
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CLAUDE_LOG_DIR", str(log_dir))
    return log_dir


class Harness:
    """A broker on PersistentSubprocess with every transport event and broker frame recorded."""

    def __init__(self, tmp_path: Path, log_dir: Path, **settings: Any) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir(exist_ok=True)
        self.log_dir = log_dir
        delivery = {
            "attempt_timeout_seconds": 0.5,
            "max_attempts": 4,
            "initial_backoff_seconds": 0.0,
            "max_backoff_seconds": 0.0,
            **settings.pop("delivery", {}),
        }
        session = settings.pop(
            "session", {"id": "voice-runner-test", "workspace_dir": str(workspace)}
        )
        self.broker = Broker(
            settings=SkuldSettings(
                session=session,
                transport_adapter=PERSISTENT,
                forge_mcp={"enabled": False},
                delivery=delivery,
                **settings,
            )
        )
        self.events: list[tuple[float, dict]] = []
        self.frames: list[tuple[float, dict]] = []
        self.broker._apply_retrieval_reflex = AsyncMock(side_effect=lambda m: m)
        self.broker._save_conversation_history = MagicMock()

        async def broadcast(frame: dict) -> None:
            self.frames.append((time.monotonic(), frame))

        self.broker._channels.broadcast = broadcast  # type: ignore[assignment]
        self.transport = self.broker._create_transport()
        self.broker._transport = self.transport

        async def on_event(event: dict) -> None:
            self.events.append((time.monotonic(), event))

        self.transport.on_event(on_event)

    async def start(self) -> None:
        await self.transport.start()

    async def stop(self) -> None:
        await self.transport.stop()

    async def send(self, content: str, request_id: str) -> None:
        await self.broker._dispatch_browser_message({"content": content, "request_id": request_id})

    def stdin_user_lines(self) -> list[dict]:
        path = self.log_dir / "stdin.jsonl"
        if not path.exists():
            return []
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        return [row for row in rows if row["line"].get("type") == "user"]

    def stdin_lines(self) -> list[dict]:
        path = self.log_dir / "stdin.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def of_type(self, kind: str) -> list[tuple[float, dict]]:
        return [(t, e) for t, e in self.events if e.get("type") == kind]

    def frames_of(self, kind: str) -> list[tuple[float, dict]]:
        return [(t, f) for t, f in self.frames if f.get("type") == kind]

    async def wait_for(self, predicate, timeout: float, what: str) -> None:
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() > deadline:
                raise AssertionError(f"timed out waiting for {what}; events={self.events}")
            await asyncio.sleep(0.02)

    async def settle_deliveries(self) -> None:
        tasks = [
            t
            for t in asyncio.all_tasks()
            if t is not asyncio.current_task() and t.get_name().startswith("transport-deliver-")
        ]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


def _content(row: dict) -> str:
    return row["line"]["message"]["content"]


async def _assert_long_turn_delivered_once(harness: Harness, seconds: float) -> None:
    await harness.start()
    sent_at = time.monotonic()
    await harness.send(f"TOOL {seconds} the long job", "agent-service-ft-long")
    await harness.settle_deliveries()

    delivered = harness.frames_of("user_delivered")
    failed = harness.frames_of("user_delivery_failed")
    assert not failed, failed
    assert len(delivered) == 1, harness.frames
    attempt_timeout = harness.broker._settings.delivery.attempt_timeout_seconds
    assert delivered[0][0] - sent_at < attempt_timeout, "the ack must not wait for the turn"

    await harness.wait_for(lambda: harness.of_type("result"), seconds + 10, "the turn's result")
    lines = harness.stdin_user_lines()
    assert [_content(row) for row in lines] == [f"TOOL {seconds} the long job"], (
        "the job must reach the CLI exactly once"
    )
    results = harness.of_type("result")
    assert len(results) == 1
    assert results[0][1]["result"] == f"done: TOOL {seconds} the long job"


@pytest.mark.asyncio
async def test_turn_longer_than_the_attempt_timeout_is_delivered_once(tmp_path, fake_claude):
    """A turn 5x the broker's per-attempt timeout: acked at once, written once, no retry."""
    harness = Harness(tmp_path, fake_claude)
    try:
        await _assert_long_turn_delivered_once(harness, 2.5)
    finally:
        await harness.stop()


@pytest.mark.asyncio
async def test_thirty_second_turn_with_default_delivery_settings_runs_once(tmp_path, fake_claude):
    """The brief's case: a 30 s job under the default 10 s x 4 delivery budget."""
    harness = Harness(
        tmp_path,
        fake_claude,
        delivery={"attempt_timeout_seconds": 10.0, "initial_backoff_seconds": 0.5},
    )
    try:
        await _assert_long_turn_delivered_once(harness, 30)
    finally:
        await harness.stop()


@pytest.mark.asyncio
async def test_message_during_a_turn_is_queued_and_runs_once_after_it(tmp_path, fake_claude):
    """A foreign message arriving mid-turn waits, then runs as its own turn, once, in order.

    The CLI folds a line written during a turn into that turn; the transport must
    hold it until the running turn's ``result``.
    """
    harness = Harness(tmp_path, fake_claude, claude_stream={"replay_user_messages": True})
    try:
        await harness.start()
        await harness.send("TOOL 1.5 job A", "agent-service-ft-a")
        await harness.wait_for(
            lambda: any(
                b.get("type") == "tool_use"
                for _, e in harness.of_type("assistant")
                for b in e["message"]["content"]
            ),
            5,
            "job A's tool call",
        )
        foreign_sent = time.monotonic()
        await harness.send("message from another session", "session-peer-1")
        await harness.settle_deliveries()

        delivered = [f["request_id"] for _, f in harness.frames_of("user_delivered")]
        assert delivered == ["agent-service-ft-a", "session-peer-1"]
        foreign_ack = harness.frames_of("user_delivered")[1][0]
        assert foreign_ack - foreign_sent < 0.5, "the foreign message is accepted, not held"
        assert harness.transport.is_turn_active
        assert harness.transport.queued_message_count == 1

        await harness.wait_for(lambda: len(harness.of_type("result")) == 2, 10, "both turns")
        results = [e["result"] for _, e in harness.of_type("result")]
        assert results == ["done: TOOL 1.5 job A", "done: message from another session"]

        lines = harness.stdin_user_lines()
        assert [_content(row) for row in lines] == [
            "TOOL 1.5 job A",
            "message from another session",
        ]
        consumed = [e["request_id"] for _, e in harness.of_type("user_consumed")]
        assert consumed == ["agent-service-ft-a", "session-peer-1"]
        first_result_at = harness.of_type("result")[0][0]
        foreign_written_at = lines[1]["t"]
        foreign_consumed_at = harness.of_type("user_consumed")[1][0]
        assert foreign_consumed_at > first_result_at
        # The stdin log uses wall time; the fake writes it when the line arrives.
        assert foreign_written_at > lines[0]["t"] + 1.0, "written only after job A's turn"
    finally:
        await harness.stop()


@pytest.mark.asyncio
async def test_echo_precedes_the_turn_output_and_names_the_message(tmp_path, fake_claude):
    """--replay-user-messages: the echo becomes user_consumed, first, with the message's ids."""
    harness = Harness(tmp_path, fake_claude, claude_stream={"replay_user_messages": True})
    try:
        await harness.start()
        await harness.send("TASK ft-k3x9q2m4ab what is on my calendar", "agent-service-ft-k3x")
        await harness.wait_for(lambda: harness.of_type("result"), 5, "the turn")

        argv = json.loads((fake_claude / "argv.json").read_text())["argv"]
        assert "--replay-user-messages" in argv
        kinds = [e.get("type") for _, e in harness.events if e.get("type") != "system"]
        assert kinds[:3] == ["user_consumed", "assistant", "result"], kinds
        consumed = harness.of_type("user_consumed")[0][1]
        user_turn = harness.frames_of("user_delivered")[0][1]
        assert consumed["request_id"] == "agent-service-ft-k3x"
        assert consumed["msg_id"] == user_turn["id"]
        # The echo itself is not forwarded: the broker recorded the message already.
        assert not [e for _, e in harness.of_type("user") if e.get("isReplay")]
        # The written line carries the uuid the echo is matched by.
        assert harness.stdin_user_lines()[0]["line"]["uuid"]
    finally:
        await harness.stop()


@pytest.mark.asyncio
async def test_interrupt_ends_a_turn_mid_tool_and_releases_the_queue(tmp_path, fake_claude):
    """An owner ``interrupt`` frame cancels a sleeping tool call through a stdio control_request."""
    harness = Harness(tmp_path, fake_claude, claude_stream={"replay_user_messages": True})
    try:
        await harness.start()
        assert harness.transport.capabilities.interrupt is True
        assert harness.transport.capabilities.queued_turns is True
        await harness.send("TOOL 60 a job that hangs", "agent-service-ft-hang")
        await harness.wait_for(
            lambda: any(
                b.get("type") == "tool_use"
                for _, e in harness.of_type("assistant")
                for b in e["message"]["content"]
            ),
            5,
            "the tool call",
        )
        await harness.send("next job", "agent-service-ft-next")
        await harness.settle_deliveries()

        interrupted_at = time.monotonic()
        # sender_ws=None: an internal call, which the broker trusts as owner.
        await harness.broker._dispatch_browser_message({"type": "interrupt"})
        await harness.wait_for(lambda: harness.of_type("result"), 3, "the interrupted result")
        first = harness.of_type("result")[0]
        assert first[0] - interrupted_at < 2.0
        assert first[1]["subtype"] == "error_during_execution"
        controls = [
            row["line"] for row in harness.stdin_lines() if row["line"]["type"] == "control_request"
        ]
        assert [c["request"] for c in controls] == [{"subtype": "interrupt"}]

        await harness.wait_for(lambda: len(harness.of_type("result")) == 2, 5, "the next job")
        assert harness.of_type("result")[1][1]["result"] == "done: next job"
        assert [_content(row) for row in harness.stdin_user_lines()] == [
            "TOOL 60 a job that hangs",
            "next job",
        ]
    finally:
        await harness.stop()


@pytest.mark.asyncio
async def test_broker_retry_of_an_accepted_message_is_not_written_again(tmp_path, fake_claude):
    """The transport accepts a message id once: a retry after a lost ack writes nothing."""
    harness = Harness(tmp_path, fake_claude)
    try:
        await harness.start()
        transport = harness.transport
        await transport.send_message("TOOL 0.3 once", msg_id="m-1", request_id="r-1")
        await transport.send_message("TOOL 0.3 once", msg_id="m-1", request_id="r-1")
        await harness.wait_for(lambda: harness.of_type("result"), 5, "the turn")
        await asyncio.sleep(0.5)
        assert [_content(row) for row in harness.stdin_user_lines()] == ["TOOL 0.3 once"]
        assert len(harness.of_type("result")) == 1
    finally:
        await harness.stop()


@pytest.mark.asyncio
async def test_messages_left_when_claude_exits_are_reported_not_dropped(tmp_path, fake_claude):
    """An accepted message the CLI never ran is an error event naming it, never silence."""
    harness = Harness(tmp_path, fake_claude)
    try:
        await harness.start()
        transport = harness.transport
        await transport.send_message("TOOL 30 running", msg_id="m-run", request_id="r-run")
        await transport.send_message("queued", msg_id="m-q", request_id="r-q")
        await harness.wait_for(lambda: transport.is_turn_active, 5, "the running turn")
        transport._process.kill()
        await harness.wait_for(lambda: len(harness.of_type("error")) == 2, 5, "the reports")
        reported = [e["messages"] for _, e in harness.of_type("error")]
        assert reported == [
            [{"msg_id": "m-run", "request_id": "r-run"}],
            [{"msg_id": "m-q", "request_id": "r-q"}],
        ]
        assert not transport.is_turn_active
        assert transport.queued_message_count == 0
    finally:
        await harness.stop()


@pytest.mark.asyncio
async def test_voice_runner_settings_reach_the_cli(tmp_path, fake_claude):
    """The broker's claude_stream settings become the CLI's flags and env."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "lexi-runner.mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "lexi_runner": {
                        "type": "stdio",
                        "command": "/usr/bin/node",
                        "args": ["mcp-main.js"],
                        "env": {"LEXI_RUNNER_SERVICE_URL": "http://127.0.0.1:9"},
                    }
                }
            }
        )
    )
    harness = Harness(
        tmp_path,
        fake_claude,
        session={
            "id": "voice-runner-test",
            "workspace_dir": str(workspace),
            "model": "claude-opus-5-5",
            "reasoning_effort": "medium",
        },
        claude_stream={
            "read_only_mcp_only": True,
            "allowed_mcp_tools": ["mcp__lexi_runner__*", "mcp__forge__send_message"],
            "mcp_config_file": "lexi-runner.mcp.json",
            "setting_sources": "project,local",
            "fallback_model": "claude-sonnet-5-5",
            "replay_user_messages": True,
        },
    )
    try:
        await harness.start()
        await harness.send("hello", "r-hello")
        await harness.wait_for(lambda: harness.of_type("result"), 5, "the turn")
        recorded = json.loads((fake_claude / "argv.json").read_text())
        argv = recorded["argv"]

        def flag(name: str) -> str:
            return argv[argv.index(name) + 1]

        assert flag("--model") == "claude-opus-5-5"
        assert flag("--effort") == "medium"
        assert flag("--fallback-model") == "claude-sonnet-5-5"
        assert flag("--setting-sources") == "project,local"
        assert "--replay-user-messages" in argv
        assert flag("--tools") == ""
        assert "--strict-mcp-config" in argv
        assert flag("--permission-mode") == "dontAsk"
        assert flag("--allowedTools") == "mcp__lexi_runner__*,mcp__forge__send_message"
        assert recorded["env"]["ENABLE_TOOL_SEARCH"] == "false"
        mcp = json.loads(Path(flag("--mcp-config")).read_text())["mcpServers"]
        assert mcp["lexi_runner"]["command"] == "/usr/bin/node"
        assert mcp["lexi_runner"]["env"] == {"LEXI_RUNNER_SERVICE_URL": "http://127.0.0.1:9"}
        # Read-only mode never sends initialize (nothing is routed over stdio).
        assert not [
            row for row in harness.stdin_lines() if row["line"].get("type") == "control_request"
        ]
    finally:
        await harness.stop()
