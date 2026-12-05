"""A stdio MCP server that relays every message to a network (HTTP or SSE) MCP server.

An ACP agent that takes only stdio MCP servers (Antigravity's ``agy`` advertises no
``mcpCapabilities``) is given this program in place of each network server, and so is
any ACP agent for a server whose credential rotates: ACP headers are fixed when the
session starts. The bridge forwards JSON-RPC messages unchanged both ways; the MCP SDK's
client transport keeps the remote session id.

Run it as a FILE (``python /path/to/mcp_http_bridge.py``), not ``-m skuld...``: importing
the ``skuld`` package costs seconds in the session image (see ``mcp_config``).

The server is described by one environment variable, so tokens never reach argv::

    NIUU_MCP_BRIDGE={"url": "...", "transport": "http"|"sse", "headers": {...},
                     "credential": {"file": "...", "header": "...", "prefix": "...",
                                    "oauth": false}}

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
    """``NIUU_MCP_BRIDGE`` is missing or does not describe a network MCP server."""


def load_config(environ: Mapping[str, str]) -> dict[str, Any]:
    """The bridged server from ``NIUU_MCP_BRIDGE``, checked."""
    text = environ.get(CONFIG_ENV)
    if not text:
        raise BridgeConfigError(f"{CONFIG_ENV} is not set")
    try:
        config = json.loads(text)
    except json.JSONDecodeError as exc:
        raise BridgeConfigError(f"{CONFIG_ENV} is not JSON: {exc}") from None
    if not isinstance(config, dict) or not isinstance(config.get("url"), str):
        raise BridgeConfigError(f"{CONFIG_ENV} needs a url")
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


async def _pump(source: MemoryObjectReceiveStream[Any], sink: MemoryObjectSendStream[Any]) -> None:
    async for item in source:
        if isinstance(item, Exception):
            raise item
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
                source: MemoryObjectReceiveStream[Any], sink: MemoryObjectSendStream[Any]
            ) -> None:
                await _pump(source, sink)
                group.cancel_scope.cancel()

            group.start_soon(run, local_read, remote_write)
            group.start_soon(run, remote_read, local_write)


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
        print(f"niuu MCP bridge: {config['url']}: {exc!r}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
