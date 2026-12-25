"""MCP servers a session reaches with its own workload identity."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from niuu.domain.session_program import ProgramError
from skuld import workload_servers
from skuld.broker import Broker
from skuld.config import SkuldSettings
from skuld.workload_servers import WorkloadServers

LEDGER = {
    "name": "ledger",
    "type": "http",
    "required": True,
    "url": "https://ledger.example/mcp",
    "headers": {"X-Niuu-Session-Id": "s1"},
    "description": "Projects",
    "tool_timeout_sec": 30.0,
    "workload_audience": "ledger",
}
EXCHANGE = "https://forge.example/api/v1/tokens/workload/exchange"


class Exchange:
    """Hands out token-1, token-2, ... or the failure it is told to raise."""

    def __init__(self, lifetime: float = 900) -> None:
        self.lifetime = lifetime
        self.asked: list[list[str]] = []
        self.failures: list[Exception] = []

    async def __call__(self, audiences: list[str]) -> tuple[str, float]:
        self.asked.append(audiences)
        if self.failures:
            raise self.failures.pop(0)
        return f"token-{len(self.asked)}", time.time() + self.lifetime


def bridge_config(server: dict[str, Any]) -> dict[str, Any]:
    return json.loads(server["env"]["NIUU_MCP_BRIDGE"])


async def test_the_engine_gets_a_bridge_and_never_the_token(tmp_path: Path) -> None:
    exchange = Exchange()
    keeper = WorkloadServers(tmp_path, exchange)
    other = {"name": "docs", "url": "https://docs.example/mcp"}

    ledger, second, docs = await keeper.resolve([LEDGER, {**LEDGER, "name": "again"}, other])
    await keeper.stop()

    assert docs == other
    assert exchange.asked == [["ledger"]]  # that audience alone, once
    assert {k: v for k, v in ledger.items() if k not in ("command", "args", "env")} == {
        "name": "ledger",
        "type": "stdio",
        "required": True,
        "description": "Projects",
        "tool_timeout_sec": 30.0,
    }
    config = bridge_config(ledger)
    token_file = Path(config["credential"]["file"])
    assert (config["url"], config["transport"]) == ("https://ledger.example/mcp", "http")
    assert config["headers"] == {"X-Niuu-Session-Id": "s1"}
    assert token_file.read_text() == "token-1"
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    assert "token-1" not in json.dumps([ledger, second])


async def test_nothing_is_exchanged_for_a_session_that_asks_for_no_such_server(tmp_path) -> None:
    exchange = Exchange()
    keeper = WorkloadServers(tmp_path, exchange)
    assert await keeper.resolve([{"name": "cad", "command": "cad"}]) == [
        {"name": "cad", "command": "cad"}
    ]
    assert exchange.asked == []
    await keeper.stop()


async def test_no_token_or_no_url_stops_the_start(tmp_path: Path) -> None:
    exchange = Exchange()
    exchange.failures = [RuntimeError("audience not allowed")]
    with pytest.raises(ProgramError, match="'ledger'.*audience not allowed"):
        await WorkloadServers(tmp_path, exchange).resolve([LEDGER])
    with pytest.raises(ProgramError, match="but no url"):
        await WorkloadServers(tmp_path, exchange).resolve(
            [{"name": "ledger", "workload_audience": "ledger"}]
        )


async def test_a_server_the_session_can_do_without_waits_for_its_token(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(workload_servers, "_MIN_WAIT_S", 0.01)
    optional = {**LEDGER, "required": False}
    exchange = Exchange()
    exchange.failures = [RuntimeError("away")]
    keeper = WorkloadServers(tmp_path, exchange)

    [ledger] = await keeper.resolve([optional])
    token_file = Path(bridge_config(ledger)["credential"]["file"])
    assert not token_file.exists()
    async with asyncio.timeout(5):
        while not token_file.exists():
            await asyncio.sleep(0.01)
    await keeper.stop()


async def test_a_required_server_stops_the_start_also_after_an_optional_one(tmp_path) -> None:
    exchange = Exchange()
    exchange.failures = [RuntimeError("away"), RuntimeError("still away")]
    with pytest.raises(ProgramError, match="still away"):
        await WorkloadServers(tmp_path, exchange).resolve(
            [{**LEDGER, "name": "first", "required": False}, LEDGER]
        )


async def test_a_token_is_renewed_and_a_failure_tried_again(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(workload_servers, "_MIN_WAIT_S", 0.01)
    monkeypatch.setattr(workload_servers, "_RETRY_S", 0.01)
    exchange = Exchange(lifetime=0)
    keeper = WorkloadServers(tmp_path, exchange)
    [ledger] = await keeper.resolve([LEDGER])
    exchange.failures = [RuntimeError("away")]
    token_file = Path(bridge_config(ledger)["credential"]["file"])

    async with asyncio.timeout(5):
        while token_file.read_text() in ("token-1", "token-2"):
            await asyncio.sleep(0.01)
    await keeper.stop()

    asked = len(exchange.asked)
    await asyncio.sleep(0.05)
    assert len(exchange.asked) == asked  # stopped


@pytest.fixture
def mcp_server() -> Iterator[tuple[str, list[str]]]:
    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return None

        def do_GET(self) -> None:
            self.send_response(405)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self) -> None:
            message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append(self.headers.get("Authorization", ""))
            if "id" not in message:
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            result: dict[str, Any] = {"tools": []}
            if message["method"] == "initialize":
                result = {
                    "protocolVersion": message["params"]["protocolVersion"],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "ledger", "version": "1"},
                }
            data = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/mcp", seen
    finally:
        server.shutdown()
        server.server_close()


async def test_an_open_connection_goes_on_with_the_renewed_token(tmp_path, mcp_server) -> None:
    url, seen = mcp_server
    keeper = WorkloadServers(tmp_path, Exchange())
    [ledger] = await keeper.resolve([{**LEDGER, "url": url}])
    params = StdioServerParameters(
        command=ledger["command"], args=ledger["args"], env={**os.environ, **ledger["env"]}
    )
    async with stdio_client(params) as streams, ClientSession(*streams) as session:
        await session.initialize()
        await session.list_tools()
        assert set(seen) == {"Bearer token-1"}
        seen.clear()
        await keeper._renew("ledger")
        await session.list_tools()
        assert seen == ["Bearer token-2"]
    await keeper.stop()


def _broker(tmp_path: Path, token_file: Path) -> Broker:
    (tmp_path / "ws").mkdir()
    return Broker(
        settings=SkuldSettings(
            session={"id": "ledger-session", "workspace_dir": str(tmp_path / "ws")},
            transport_adapter="skuld.transports.sdk.SDKTransport",
            forge_mcp={"enabled": False},
            home_dir=str(tmp_path / "home"),
            workload_identity={"token_file": str(token_file), "exchange_url": EXCHANGE},
            mcp_servers=[LEDGER],
        )
    )


async def test_the_broker_exchanges_the_projected_token_for_that_audience(tmp_path) -> None:
    proof = tmp_path / "proof"
    proof.write_text("proof")
    broker = _broker(tmp_path, proof)
    with respx.mock:
        route = respx.post(EXCHANGE).mock(
            return_value=httpx.Response(
                200, json={"token": "for-ledger", "expiresAt": time.time() + 900}
            )
        )
        await broker._install_session_programs()
    [ledger] = broker._effective_mcp_servers()
    await broker._workload_servers.stop()

    assert json.loads(route.calls.last.request.content) == {
        "token": "proof",
        "audiences": ["ledger"],
    }
    assert Path(bridge_config(ledger)["credential"]["file"]).read_text() == "for-ledger"
    assert broker._workload_jwt != "for-ledger"  # the broker's own credential is another


async def test_a_session_without_an_identity_says_so(tmp_path: Path) -> None:
    broker = _broker(tmp_path, tmp_path / "missing")
    with pytest.raises(ProgramError, match="given no workload identity"):
        await broker._install_session_programs()
