"""LEX-3002, opt-in: the voiceRunner transport against the real Claude CLI.

Run with ``FORGE_LIVE_CLI=1 pytest -m live_cli tests/test_skuld/test_voice_runner_live_cli.py``.
It makes a few short model turns (``LEX3002_LIVE_MODEL``, Haiku by default) on
whatever account ``claude`` resolves to, with a sleeping stdio MCP tool:

* a message sent during a running turn waits and runs as its own turn (the CLI
  would fold it into the running turn if it were written then);
* each turn starts with the echo (``user_consumed``) of its own message;
* ``interrupt`` without an ``initialize`` handshake ends a turn mid-tool.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest

from skuld.transports.persistent_subprocess import PersistentSubprocessTransport

pytestmark = [pytest.mark.e2e, pytest.mark.live_cli]

SLEEP_SERVER = Path(__file__).with_name("sleep_mcp_server.py")
MODEL = os.environ.get("LEX3002_LIVE_MODEL", "claude-haiku-5-5")


@pytest.fixture
def live_cli_enabled() -> None:
    if os.environ.get("FORGE_LIVE_CLI") != "1":
        pytest.skip("set FORGE_LIVE_CLI=1 to run the live Claude CLI proof")


async def _wait(events, predicate, timeout: float, what: str) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}: {[e for _, e in events][-8:]}")
        await asyncio.sleep(0.05)


def _tool_calls(events) -> int:
    return sum(
        1
        for _, e in events
        if e.get("type") == "assistant"
        for b in (e.get("message") or {}).get("content") or []
        if b.get("type") == "tool_use"
    )


async def test_queue_echo_and_interrupt_on_the_real_cli(tmp_path, live_cli_enabled) -> None:
    workspace = tmp_path / "runner"
    workspace.mkdir()
    (workspace / "runner.mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "t": {"type": "stdio", "command": sys.executable, "args": [str(SLEEP_SERVER)]}
                }
            }
        )
    )
    transport = PersistentSubprocessTransport(
        str(workspace),
        model=MODEL,
        reasoning_effort="low",
        setting_sources="project,local",
        replay_user_messages=True,
        read_only_mcp_only=True,
        allowed_mcp_tools=["mcp__t__sleep"],
        mcp_servers=[
            {"name": "t", "type": "stdio", "command": sys.executable, "args": [str(SLEEP_SERVER)]}
        ],
        queued_delivery=True,
    )
    events: list[tuple[float, dict]] = []

    async def on_event(event: dict) -> None:
        events.append((time.monotonic(), event))

    transport.on_event(on_event)

    def of(kind: str) -> list[tuple[float, dict]]:
        return [(t, e) for t, e in events if e.get("type") == kind]

    await transport.start()
    try:
        await transport.send_message(
            "Call the sleep tool with seconds=4. After it returns, reply with exactly ALPHA.",
            msg_id="m-a",
            request_id="agent-service-ft-a",
        )
        await _wait(events, lambda: _tool_calls(events) >= 1, 60, "the first tool call")
        await transport.send_message(
            "Reply with exactly BRAVO.", msg_id="m-b", request_id="session-peer"
        )
        assert transport.queued_message_count == 1
        await _wait(events, lambda: len(of("result")) >= 2, 90, "two turns")
        results = [e.get("result", "") for _, e in of("result")]
        assert "ALPHA" in results[0] and "BRAVO" not in results[0], results
        assert "BRAVO" in results[1], results
        consumed = of("user_consumed")
        assert [e["request_id"] for _, e in consumed] == ["agent-service-ft-a", "session-peer"]
        assert consumed[1][0] > of("result")[0][0]

        await transport.send_message(
            "Call the sleep tool with seconds=30. After it returns, reply with exactly CHARLIE.",
            msg_id="m-c",
            request_id="agent-service-ft-c",
        )
        await _wait(events, lambda: _tool_calls(events) >= 2, 60, "the second tool call")
        await asyncio.sleep(1.0)
        interrupted_at = time.monotonic()
        await transport.send_control("interrupt")
        await _wait(events, lambda: len(of("result")) >= 3, 10, "the interrupted turn")
        at, result = of("result")[2]
        assert result.get("subtype") == "error_during_execution", result
        assert at - interrupted_at < 5
    finally:
        await transport.stop()
