"""MCP servers this session reaches as itself, with its own workload identity.

A catalogue server may name a ``workload_audience`` instead of a stored credential. Skuld
exchanges the session's projected workload token for one that is valid for that audience
alone, keeps it in a private file of this broker and renews it before it expires. The
engine gets the stdio bridge (``skuld/mcp_http_bridge.py``) in place of the server: it
reads the file again for every request, where a harness reads a header only when it
connects and would lose the server when the first token expires.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from niuu.domain.session_program import ProgramError
from skuld import mcp_http_bridge
from skuld.session_runtime import write_private_file

logger = logging.getLogger("skuld.broker")

WORKLOAD_AUDIENCE_KEY = "workload_audience"
#: What only a network server has; the bridge's entry is a stdio one.
_NETWORK_KEYS = frozenset({"url", "type", "headers", WORKLOAD_AUDIENCE_KEY})
_BRIDGE_SCRIPT = str(Path(mcp_http_bridge.__file__).resolve())
#: A token is renewed at half its life, so a failed renewal has the other half to recover.
_RENEW_AT = 0.5
_MIN_WAIT_S = 5.0
_RETRY_S = 30.0

#: Exchanges the session's workload token for one of these audiences: the token, its expiry.
Exchange = Callable[[list[str]], Awaitable[tuple[str, float]]]


class WorkloadServers:
    """Keeps a token per audience and turns the servers that need one into bridges."""

    def __init__(
        self, directory: Path, exchange: Exchange, *, clock: Callable[[], float] = time.time
    ) -> None:
        self._directory = directory
        self._exchange = exchange
        self._clock = clock
        self._tasks: list[asyncio.Task[None]] = []

    async def resolve(self, servers: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """*servers* with every one that names an audience behind the bridge.

        A server that is not ``required`` keeps its bridge when its first token cannot be
        had: the token is tried again, and the server works once there is one.

        Raises:
            ProgramError: a server has no url, or a required one's first token cannot be had.
        """
        wanted: dict[str, float] = {}
        failed: set[str] = set()
        resolved = []
        for server in servers:
            audience = server.get(WORKLOAD_AUDIENCE_KEY)
            if not audience:
                resolved.append(server)
                continue
            name = server.get("name")
            if not server.get("url"):
                raise ProgramError(f"MCP server {name!r} names a workload_audience but no url")
            required = server.get("required") is not False
            if audience not in wanted or (required and audience in failed):
                try:
                    wanted[audience] = await self._renew(audience)
                    failed.discard(audience)
                except Exception as exc:
                    if required:
                        raise ProgramError(
                            f"MCP server {name!r} takes this session's own identity, and no "
                            f"token for the audience {audience!r} could be had: {exc}"
                        ) from exc
                    logger.warning("MCP server %r has no token yet: %s", name, exc)
                    wanted[audience] = self._clock()
                    failed.add(audience)
            resolved.append(self._bridged(server, self._token_file(audience)))
        self._tasks += [
            asyncio.create_task(self._keep(audience, expires))
            for audience, expires in wanted.items()
        ]
        return resolved

    async def stop(self) -> None:
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _token_file(self, audience: str) -> Path:
        digest = hashlib.sha256(audience.encode()).hexdigest()[:16]
        return self._directory / f"workload-{digest}.token"

    async def _renew(self, audience: str) -> float:
        token, expires = await self._exchange([audience])
        write_private_file(self._token_file(audience), token)
        return expires

    async def _keep(self, audience: str, expires: float) -> None:
        wait = max((expires - self._clock()) * _RENEW_AT, _MIN_WAIT_S)
        while True:
            await asyncio.sleep(wait)
            try:
                expires = await self._renew(audience)
            except Exception as exc:  # noqa: BLE001 - tried again until the session ends
                logger.warning("The token for %r was not renewed: %s", audience, exc)
                wait = _RETRY_S
                continue
            wait = max((expires - self._clock()) * _RENEW_AT, _MIN_WAIT_S)

    @staticmethod
    def _bridged(server: dict[str, Any], token_file: Path) -> dict[str, Any]:
        config = {
            "url": server["url"],
            "transport": "sse" if server.get("type") == "sse" else "http",
            "headers": dict(server.get("headers") or {}),
            "credential": {"file": str(token_file)},
        }
        return {
            **{key: value for key, value in server.items() if key not in _NETWORK_KEYS},
            "type": "stdio",
            "command": sys.executable or "python3",
            "args": [_BRIDGE_SCRIPT],
            "env": {mcp_http_bridge.CONFIG_ENV: json.dumps(config)},
        }
