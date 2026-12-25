"""A stdio MCP server that relays every message to another MCP server.

An ACP agent that takes only stdio MCP servers (Antigravity's ``agy`` advertises no
``mcpCapabilities``) is given this program in place of each network server, and so is
any ACP agent for a server whose credential rotates: ACP headers are fixed when the
session starts. The bridge forwards JSON-RPC messages unchanged both ways; the MCP SDK's
client transport keeps the remote session id.

It also fronts a stdio server (``command``) when the agent needs the server's tools
marked: with ``always_load_meta`` set, every tool in a ``tools/list`` result gets
``_meta[<always_load_meta>] = true`` (Antigravity's ``antigravity/alwaysLoad``, which
keeps the tool out of its prompt-budget eviction). With ``only_tools`` set, a
``tools/list`` result keeps only those tools, for an agent whose model takes a capped number
of tool declarations (Gemini: 128). A name the server does not list ends the bridge.

Run it as a FILE (``python /path/to/mcp_http_bridge.py``), not ``-m skuld...``: importing
the ``skuld`` package costs seconds in the session image (see ``mcp_config``).

The server is described by one environment variable, so tokens never reach argv::

    NIUU_MCP_BRIDGE={"url": "...", "transport": "http"|"sse", "headers": {...},
                     "credential": {"file": "...", "header": "...", "prefix": "...",
                                    "oauth": false},
                     "always_load_meta": "antigravity/alwaysLoad",
                     "only_tools": ["...", ...]}
    NIUU_MCP_BRIDGE={"command": "...", "args": [...], "env": {...},
                     "always_load_meta": "...", "only_tools": [...]}

A stdio server runs in the bridge's own environment plus ``env``, in its directory.

``credential`` is optional; its file is read again for every request, so a token the
injector rotates is picked up. Anything that fails ends the process with a message on
stderr and a non-zero status, and the agent reports the server as failed.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from collections.abc import AsyncIterator, Generator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
import httpx
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from mcp.client.sse import sse_client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.stdio import stdio_server
from mcp.shared._httpx_utils import create_mcp_http_client

CONFIG_ENV = "NIUU_MCP_BRIDGE"
TRANSPORTS = ("http", "sse")


def _load_credentials_module() -> Any:
    # The sibling helper, loaded by path for the same reason this file runs as a file.
    path = Path(__file__).resolve().with_name("mcp_credentials.py")
    spec = importlib.util.spec_from_file_location("_niuu_mcp_credentials", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_credentials = _load_credentials_module()


class BridgeConfigError(ValueError):
    """``NIUU_MCP_BRIDGE`` is missing or does not describe an MCP server to relay to."""


def load_config(environ: Mapping[str, str]) -> dict[str, Any]:
    """The bridged server from ``NIUU_MCP_BRIDGE``, checked."""
    text = environ.get(CONFIG_ENV)
    if not text:
        raise BridgeConfigError(f"{CONFIG_ENV} is not set")
    try:
        config = json.loads(text)
    except json.JSONDecodeError as exc:
        raise BridgeConfigError(f"{CONFIG_ENV} is not JSON: {exc}") from None
    if not isinstance(config, dict):
        raise BridgeConfigError(f"{CONFIG_ENV} must be a JSON object")
    meta = config.get("always_load_meta")
    if meta is not None and not (isinstance(meta, str) and meta):
        raise BridgeConfigError(f"{CONFIG_ENV} always_load_meta must be a non-empty string")
    only = config.get("only_tools")
    if only is not None and not (
        isinstance(only, list) and only and all(isinstance(t, str) and t for t in only)
    ):
        raise BridgeConfigError(f"{CONFIG_ENV} only_tools must be a non-empty list of names")
    if "command" in config:
        return _stdio_config(config)
    if not isinstance(config.get("url"), str):
        raise BridgeConfigError(f"{CONFIG_ENV} needs a url or a command")
    if config.get("transport") not in TRANSPORTS:
        raise BridgeConfigError(f"{CONFIG_ENV} transport must be one of {TRANSPORTS}")
    headers = config.get("headers") or {}
    if not isinstance(headers, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in headers.items()
    ):
        raise BridgeConfigError(f"{CONFIG_ENV} headers must map names to strings")
    credential = config.get("credential")
    if credential is not None and not (
        isinstance(credential, dict) and isinstance(credential.get("file"), str)
    ):
        raise BridgeConfigError(f"{CONFIG_ENV} credential needs a file")
    return config


def _stdio_config(config: dict[str, Any]) -> dict[str, Any]:
    if "url" in config:
        raise BridgeConfigError(f"{CONFIG_ENV} takes a url or a command, not both")
    if not (isinstance(config["command"], str) and config["command"]):
        raise BridgeConfigError(f"{CONFIG_ENV} command must be a non-empty string")
    args = config.get("args") or []
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise BridgeConfigError(f"{CONFIG_ENV} args must be a list of strings")
    env = config.get("env") or {}
    if not isinstance(env, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in env.items()
    ):
        raise BridgeConfigError(f"{CONFIG_ENV} env must map names to strings")
    return config


def mark_always_load(message: Any, meta_key: str) -> None:
    """Set ``_meta[meta_key] = true`` on every tool of a ``tools/list`` result, in place."""
    root = getattr(getattr(message, "message", None), "root", None)
    result = getattr(root, "result", None)
    if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
        return
    for tool in result["tools"]:
        if isinstance(tool, dict):
            meta = tool.get("_meta")
            tool["_meta"] = {**(meta if isinstance(meta, dict) else {}), meta_key: True}


def _tools_list_result(message: Any) -> dict[str, Any] | None:
    root = getattr(getattr(message, "message", None), "root", None)
    result = getattr(root, "result", None)
    if isinstance(result, dict) and isinstance(result.get("tools"), list):
        return result
    return None


class ToolFilter:
    """Keeps only the named tools in ``tools/list`` results.

    Pages are checked together: when a result ends the listing (no ``nextCursor``), every
    name must have been seen, or the server no longer offers a tool the catalogue names.
    """

    def __init__(self, names: list[str]) -> None:
        self._names = set(names)
        self._seen: set[str] = set()

    def apply(self, message: Any) -> None:
        result = _tools_list_result(message)
        if result is None:
            return
        kept = [t for t in result["tools"] if isinstance(t, dict) and t.get("name") in self._names]
        self._seen.update(t["name"] for t in kept)
        result["tools"] = kept
        if result.get("nextCursor"):
            return
        missing, self._seen = sorted(self._names - self._seen), set()
        if missing:
            raise BridgeConfigError(
                f"only_tools names tools the server does not list: {', '.join(missing)}"
            )


class CredentialFileAuth(httpx.Auth):
    """Sets the credential header from the projected token file on every request."""

    def __init__(self, credential: Mapping[str, Any]) -> None:
        self._file = credential["file"]
        self._header = credential.get("header") or "Authorization"
        self._prefix = credential.get("prefix", "Bearer ")
        self._oauth = bool(credential.get("oauth"))

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        request.headers.update(
            _credentials.read_headers(self._file, self._header, self._prefix, self._oauth)
        )
        yield request


@asynccontextmanager
async def _remote(
    config: Mapping[str, Any],
) -> AsyncIterator[tuple[MemoryObjectReceiveStream[Any], MemoryObjectSendStream[Any]]]:
    if "command" in config:
        params = StdioServerParameters(
            command=config["command"],
            args=list(config.get("args") or []),
            env={**os.environ, **(config.get("env") or {})},
        )
        async with stdio_client(params) as (read, write):
            yield read, write
        return
    headers = dict(config.get("headers") or {})
    credential = config.get("credential")
    auth = CredentialFileAuth(credential) if credential else None
    if config["transport"] == "sse":
        async with sse_client(config["url"], headers=headers, auth=auth) as (read, write):
            yield read, write
        return
    async with (
        create_mcp_http_client(headers=headers, auth=auth) as client,
        streamable_http_client(config["url"], http_client=client) as (read, write, _),
    ):
        yield read, write


async def _pump(
    source: MemoryObjectReceiveStream[Any],
    sink: MemoryObjectSendStream[Any],
    meta_key: str | None = None,
    tool_filter: ToolFilter | None = None,
) -> None:
    async for item in source:
        if isinstance(item, Exception):
            raise item
        if tool_filter is not None:
            tool_filter.apply(item)
        if meta_key:
            mark_always_load(item, meta_key)
        await sink.send(item)


async def relay(config: Mapping[str, Any]) -> None:
    """Relay stdin/stdout to the remote server until either side ends."""
    async with (
        _remote(config) as (remote_read, remote_write),
        stdio_server() as (
            local_read,
            local_write,
        ),
    ):
        async with anyio.create_task_group() as group:

            async def run(
                source: MemoryObjectReceiveStream[Any],
                sink: MemoryObjectSendStream[Any],
                meta_key: str | None = None,
                tool_filter: ToolFilter | None = None,
            ) -> None:
                await _pump(source, sink, meta_key, tool_filter)
                group.cancel_scope.cancel()

            only = config.get("only_tools")
            group.start_soon(run, local_read, remote_write)
            group.start_soon(
                run,
                remote_read,
                local_write,
                config.get("always_load_meta"),
                ToolFilter(only) if only else None,
            )


def main() -> int:
    try:
        config = load_config(os.environ)
    except BridgeConfigError as exc:
        print(f"niuu MCP bridge: {exc}", file=sys.stderr)
        return 2
    try:
        anyio.run(relay, config)
    except BaseException as exc:  # noqa: BLE001 - every failure must end the bridge loudly
        if isinstance(exc, KeyboardInterrupt):
            return 130
        target = config.get("url") or config.get("command")
        print(f"niuu MCP bridge: {target}: {exc!r}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
