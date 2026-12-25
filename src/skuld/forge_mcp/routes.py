"""Broker loopback routes the ``skuld.forge_mcp`` stdio server forwards to.

``GET /api/forge-mcp/tools`` lists the tools; ``POST /api/forge-mcp/tools/{name}``
runs one with the JSON body as its arguments and answers the MCP
``CallToolResult`` shape ``{content, structuredContent?, isError}``. Both require
the broker's loopback secret (see :mod:`skuld.session_runtime`).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.params import Depends

from niuu.forge_mcp.tools import UnknownToolError

logger = logging.getLogger("skuld.broker")

FORGE_MCP_TOOLS_PATH = "/api/forge-mcp/tools"
#: The ``forge-describe`` shim calls the ``describe_session`` tool through this route.
DESCRIBE_TOOL_PATH = f"{FORGE_MCP_TOOLS_PATH}/describe_session"
#: The ``request-secret`` shim calls the ``request_secret`` tool through this route.
REQUEST_SECRET_TOOL_PATH = f"{FORGE_MCP_TOOLS_PATH}/request_secret"
#: The ``forge-icon`` shim calls the ``set_session_icon`` tool through this route.
ICON_TOOL_PATH = f"{FORGE_MCP_TOOLS_PATH}/set_session_icon"
#: ``present-file --notify`` and ``forge-notify`` call the ``notify`` tool through this route.
NOTIFY_TOOL_PATH = f"{FORGE_MCP_TOOLS_PATH}/notify"
#: The same shims send here instead when staging a file was refused because the store
#: is full (507 ``storage_full``): the notification goes text-only (design §10).
NOTIFY_STORAGE_FULL_PATH = f"{NOTIFY_TOOL_PATH}/storage-full"


def register_forge_mcp_routes(
    app: FastAPI, broker_getter: Callable[[], Any], *, dependencies: Sequence[Depends]
) -> None:
    """Mount the Forge MCP routes on the broker app."""

    def _toolbox() -> Any:
        broker = broker_getter()
        if not broker._settings.forge_mcp.enabled:
            raise HTTPException(404, "the forge MCP is disabled for this session")
        return broker._forge_mcp_toolbox()

    @app.get(FORGE_MCP_TOOLS_PATH, dependencies=list(dependencies))
    async def list_forge_mcp_tools() -> dict[str, Any]:
        return {"tools": _toolbox().list_tools()}

    @app.post(NOTIFY_STORAGE_FULL_PATH, dependencies=list(dependencies))
    async def notify_storage_full(request: Request) -> dict[str, Any]:
        """``{"arguments": <notify arguments>, "detail": <the 507's text>}``."""
        toolbox = _toolbox()
        try:
            body = await request.json()
        except ValueError as exc:
            raise HTTPException(400, "the body must be a JSON object") from exc
        arguments = body.get("arguments") if isinstance(body, dict) else None
        detail = body.get("detail") if isinstance(body, dict) else None
        if not isinstance(arguments, dict) or not isinstance(detail, str) or not detail.strip():
            raise HTTPException(400, "send {arguments: {...}, detail: '<why storage refused>'}")
        result = await toolbox.notify_storage_full(arguments, detail=detail.strip())
        logger.info("forge-mcp: notify (storage full) -> %s", "error" if result.is_error else "ok")
        return result.to_mcp()

    @app.post(FORGE_MCP_TOOLS_PATH + "/{name}", dependencies=list(dependencies))
    async def call_forge_mcp_tool(name: str, request: Request) -> dict[str, Any]:
        toolbox = _toolbox()
        body = await request.body()
        arguments: Any = {}
        if body.strip():
            try:
                arguments = await request.json()
            except ValueError as exc:
                raise HTTPException(400, "tool arguments must be a JSON object") from exc
        if not isinstance(arguments, dict):
            raise HTTPException(400, "tool arguments must be a JSON object")
        try:
            result = await toolbox.call(name, arguments)
        except UnknownToolError:
            raise HTTPException(404, f"unknown tool: {name}") from None
        logger.info(
            "forge-mcp: %s -> %s", name.replace("\n", " "), "error" if result.is_error else "ok"
        )
        return result.to_mcp()
