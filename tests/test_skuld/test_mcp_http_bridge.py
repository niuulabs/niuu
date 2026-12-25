"""skuld/mcp_http_bridge.py: a stdio MCP server relaying to a network MCP server."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from skuld import mcp_http_bridge
from skuld.mcp_http_bridge import (
    BridgeConfigError,
    CredentialFileAuth,
    ToolFilter,
    load_config,
)

BRIDGE = str(Path(mcp_http_bridge.__file__).resolve())


@pytest.mark.parametrize(
    ("environ", "message"),
    [
        ({}, "not set"),
        ({"NIUU_MCP_BRIDGE": json.dumps({"command": "x", "url": "u"})}, "not both"),
        ({"NIUU_MCP_BRIDGE": json.dumps({"command": ""})}, "command"),
        ({"NIUU_MCP_BRIDGE": json.dumps({"command": "x", "args": [1]})}, "args"),
        (
            {"NIUU_MCP_BRIDGE": json.dumps({"command": "x", "always_load_meta": ""})},
            "always_load_meta",
        ),
        ({"NIUU_MCP_BRIDGE": json.dumps({"command": "x", "only_tools": []})}, "only_tools"),
        ({"NIUU_MCP_BRIDGE": json.dumps({"command": "x", "only_tools": [""]})}, "only_tools"),
        ({"NIUU_MCP_BRIDGE": "{"}, "not JSON"),
        ({"NIUU_MCP_BRIDGE": json.dumps({"transport": "http"})}, "url"),
        ({"NIUU_MCP_BRIDGE": json.dumps({"url": "u", "transport": "ws"})}, "transport"),
        (
            {"NIUU_MCP_BRIDGE": json.dumps({"url": "u", "transport": "http", "headers": {"a": 1}})},
            "headers",
        ),
        (
            {"NIUU_MCP_BRIDGE": json.dumps({"url": "u", "transport": "http", "credential": {}})},
            "credential",
        ),
    ],
)
def test_bad_config_is_refused(environ, message):
    with pytest.raises(BridgeConfigError, match=message):
        load_config(environ)


def test_credential_file_is_read_for_every_request(tmp_path):
    token = tmp_path / "token"
    token.write_text("one\n")
    auth = CredentialFileAuth({"file": str(token), "header": "Authorization", "prefix": "Bearer "})

    first = next(auth.auth_flow(httpx.Request("POST", "https://x.example/mcp")))
    token.write_text("two")
    second = next(auth.auth_flow(httpx.Request("POST", "https://x.example/mcp")))

    assert first.headers["Authorization"] == "Bearer one"
    assert second.headers["Authorization"] == "Bearer two"


def test_missing_credential_file_fails_the_request(tmp_path):
    auth = CredentialFileAuth({"file": str(tmp_path / "absent")})
    with pytest.raises(OSError):
        next(auth.auth_flow(httpx.Request("POST", "https://x.example/mcp")))


def test_exits_loudly_without_config():
    env = {k: v for k, v in os.environ.items() if k != "NIUU_MCP_BRIDGE"}

    done = subprocess.run([sys.executable, BRIDGE], env=env, capture_output=True, text=True)
    assert done.returncode == 2
    assert "NIUU_MCP_BRIDGE is not set" in done.stderr


@pytest.fixture()
def remote_server(tmp_path):
    """A real streamable-HTTP MCP server that echoes back the bearer token it saw."""
    app_server = FastMCP(
        "remote",
        stateless_http=False,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    seen: list[str] = []

    @app_server.tool()
    def shout(text: str) -> str:
        return text.upper()

    asgi = app_server.streamable_http_app()

    async def recording(scope, receive, send):
        if scope["type"] == "http":
            seen.append(dict(scope["headers"]).get(b"authorization", b"").decode())
        await asgi(scope, receive, send)

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(recording, host="127.0.0.1", port=port, log_level="error", lifespan="on")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("test MCP server did not start")
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}/mcp", seen
    server.should_exit = True
    thread.join(timeout=10)


async def test_relays_a_session_end_to_end_with_the_rotating_token(remote_server, tmp_path):
    url, seen = remote_server
    token = tmp_path / "token"
    token.write_text("secret-1")
    config = {
        "url": url,
        "transport": "http",
        "headers": {},
        "credential": {"file": str(token), "header": "Authorization", "prefix": "Bearer "},
    }
    params = StdioServerParameters(
        command=sys.executable, args=[BRIDGE], env={"NIUU_MCP_BRIDGE": json.dumps(config)}
    )

    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        tools = await session.list_tools()
        assert [tool.name for tool in tools.tools] == ["shout"]
        token.write_text("secret-2")
        result = await session.call_tool("shout", {"text": "hej"})

    assert result.content[0].text == "HEJ"
    assert "Bearer secret-1" in seen
    assert "Bearer secret-2" in seen


STDIO_SERVER = """
from mcp.server.fastmcp import FastMCP

server = FastMCP("cad")


@server.tool()
def extrude(depth: float) -> str:
    return f"extruded {depth}"


@server.tool()
def save(name: str) -> str:
    return f"saved {name}"


server.run()
"""


async def test_fronts_a_stdio_server_and_marks_its_tools_always_loaded(tmp_path):
    script = tmp_path / "cad_server.py"
    script.write_text(STDIO_SERVER)
    config = {
        "command": sys.executable,
        "args": [str(script)],
        "env": {},
        "always_load_meta": "antigravity/alwaysLoad",
    }
    params = StdioServerParameters(
        command=sys.executable, args=[BRIDGE], env={"NIUU_MCP_BRIDGE": json.dumps(config)}
    )

    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        tools = (await session.list_tools()).tools
        result = await session.call_tool("save", {"name": "cabin"})

    assert sorted(tool.name for tool in tools) == ["extrude", "save"]
    assert all(tool.meta == {"antigravity/alwaysLoad": True} for tool in tools)
    assert result.content[0].text == "saved cabin"


async def test_lists_only_the_named_tools_and_still_relays_calls(tmp_path):
    script = tmp_path / "cad_server.py"
    script.write_text(STDIO_SERVER)
    config = {"command": sys.executable, "args": [str(script)], "only_tools": ["save"]}
    params = StdioServerParameters(
        command=sys.executable, args=[BRIDGE], env={"NIUU_MCP_BRIDGE": json.dumps(config)}
    )

    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        tools = (await session.list_tools()).tools
        result = await session.call_tool("save", {"name": "cabin"})

    assert [tool.name for tool in tools] == ["save"]
    assert result.content[0].text == "saved cabin"


def _listing(names: list[str], cursor: str | None = None) -> SimpleNamespace:
    result: dict = {"tools": [{"name": n} for n in names]}
    if cursor:
        result["nextCursor"] = cursor
    return SimpleNamespace(message=SimpleNamespace(root=SimpleNamespace(result=result)))


def test_tool_filter_checks_the_names_across_pages():
    tool_filter = ToolFilter(["a", "c"])
    first, last = _listing(["a", "b"], cursor="2"), _listing(["c", "d"])
    tool_filter.apply(first)
    tool_filter.apply(last)
    assert first.message.root.result["tools"] == [{"name": "a"}]
    assert last.message.root.result["tools"] == [{"name": "c"}]


def test_tool_filter_fails_on_a_name_the_server_does_not_list():
    with pytest.raises(BridgeConfigError, match="does not list: gone"):
        ToolFilter(["a", "gone"]).apply(_listing(["a", "b"]))
