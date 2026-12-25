"""Reconnect a running session's MCP servers in place, renewing their sign-ins first.

A session's integration MCP servers send a token Forge keeps alive. When one stops working
(an expired token, a restarted server), the reconnect:

1. renews the sign-in of each integration that brings one of the servers asked for
   (``OAuthTokenRefreshService.refresh_connection``), so a stale token that can still be
   renewed is fixed by the reconnect itself;
2. asks the session's Skuld (``POST /api/mcp/reconnect``) to reconnect the servers whose
   sign-in is fine: Skuld checks the token it was given and has the engine reconnect;
3. answers one row per server: ``{name, status, reason, checked_at, source}``. A sign-in the
   provider refused is ``failed`` with "credential expired: sign in to <integration> again
   (Integrations settings)", and that server is not reconnected, since it would only fail.

Nothing restarts the session or loses its conversation. The status of the servers is the
last one Skuld found (``GET /api/mcp/status``), each row saying when and how it was found.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from niuu.ports.integrations import IntegrationRepository
from volundr.domain.models import IntegrationConnection, Session
from volundr.domain.services.integration_registry import IntegrationRegistry
from volundr.domain.services.oauth_token_refresh import OAuthTokenRefreshService

#: ``(session, method, path segments under the broker's /api, json body)`` → the broker's
#: JSON answer. Raises :class:`McpBrokerError` for an answer that is not a success.
BrokerCall = Callable[[Session, str, tuple[str, ...], dict[str, Any] | None], Awaitable[Any]]

INTEGRATIONS_SETTINGS = "Integrations settings"


class McpBrokerError(Exception):
    """The session's Skuld refused or could not be reached; ``status`` is the HTTP status."""

    def __init__(self, status: int, message: str) -> None:
        self.status = status
        super().__init__(message)


@dataclass(frozen=True)
class _Refused:
    integration: str
    reason: str


class SessionMcpReconnectService:
    """Renew the sign-ins of a session's MCP servers, then have its Skuld reconnect them."""

    def __init__(
        self,
        *,
        integrations: IntegrationRepository,
        registry: IntegrationRegistry,
        refresher: OAuthTokenRefreshService,
        broker: BrokerCall,
    ) -> None:
        self._integrations = integrations
        self._registry = registry
        self._refresher = refresher
        self._broker = broker

    async def reconnect(self, session: Session, servers: list[str] | None) -> list[dict[str, Any]]:
        """One row per server asked for (every server of the session when None), in order."""
        refused = await self._renew_sign_ins(session, servers)
        now = datetime.now(UTC).isoformat()
        rows: dict[str, dict[str, Any]] = {
            name: {
                "name": name,
                "status": "failed",
                "reason": (
                    f"credential expired: sign in to {r.integration} again "
                    f"({INTEGRATIONS_SETTINGS})"
                ),
                "checked_at": now,
                "source": "credential_refresh",
            }
            for name, r in refused.items()
        }
        if servers is None:
            status = await self._broker(session, "GET", ("mcp", "status"), None)
            asked = [str(row["name"]) for row in _rows(status)]
        else:
            asked = list(dict.fromkeys(servers))
        rest = [name for name in asked if name not in refused]
        if rest:
            answer = await self._broker(session, "POST", ("mcp", "reconnect"), {"servers": rest})
            for row in _rows(answer):
                rows[str(row["name"])] = row
        return [rows[name] for name in asked if name in rows]

    async def status(self, session: Session) -> list[dict[str, Any]]:
        """The last state Skuld found per server, with when and how; never a live reading."""
        return _rows(await self._broker(session, "GET", ("mcp", "status"), None))

    async def _renew_sign_ins(
        self, session: Session, servers: list[str] | None
    ) -> dict[str, _Refused]:
        """Renew the integrations behind the servers asked for; the refused ones by server."""
        refused: dict[str, _Refused] = {}
        for connection in await self._connections(session):
            spec = self._registry.mcp_spec(connection)
            if spec is None or not spec.token_field:
                continue
            if servers is not None and spec.name not in servers:
                continue
            reason = await self._refresher.refresh_connection(connection)
            if reason is not None:
                refused[spec.name] = _Refused(self._label(connection, spec.name), reason)
        return refused

    async def _connections(self, session: Session) -> list[IntegrationConnection]:
        ids = session.workload_config.get("integration_ids") or []
        found = []
        for connection_id in ids:
            connection = await self._integrations.get_connection(str(connection_id))
            if connection is not None:
                found.append(connection)
        return found

    def _label(self, connection: IntegrationConnection, server: str) -> str:
        """The name the Integrations settings show the connection under."""
        if connection.slug == "mcp":
            return str(connection.config.get("name") or server)
        definition = self._registry.get_definition(connection.slug)
        return definition.name if definition is not None else server


def _rows(answer: Any) -> list[dict[str, Any]]:
    rows = answer.get("servers") if isinstance(answer, dict) else None
    if not isinstance(rows, list) or not all(isinstance(r, dict) and r.get("name") for r in rows):
        raise McpBrokerError(502, "The session's Skuld answered without a server list")
    return rows
