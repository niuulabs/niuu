"""Reconnect a session's MCP servers in place, and remember what each reconnect found.

``POST /api/mcp/reconnect`` checks each server's credential first, the way its header helper
reads it (``skuld.mcp_credentials``): a server whose token is missing or expired is reported
``failed`` with that reason and the engine is not asked, since a reconnect would only fail
the same way. The rest go to the engine (``CLITransport.reconnect_mcp_servers``), which
answers for each one. Every server asked for gets one row, so nothing is silent.

``GET /api/mcp/status`` answers the last rows, each with when it was checked and how
(``reconnect``: the engine answered; ``token_check``: the credential was refused first).
It never claims to be live: Claude Code in a terminal has no way to read its MCP state
other than its ``/mcp`` menu.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

from niuu.ports.cli import CLITransport, McpServerOutcome
from skuld.mcp_credentials import read_headers


class McpReconnectError(Exception):
    """A reconnect that cannot run at all; ``status`` is the HTTP status to answer with."""

    def __init__(self, status: int, message: str) -> None:
        self.status = status
        super().__init__(message)


@dataclass(frozen=True)
class McpServerRow:
    """One server's state: a status word, a short reason, when and how it was found."""

    name: str
    status: str
    reason: str
    checked_at: str
    source: str

    def as_dict(self) -> dict[str, str]:
        return asdict(self)


def credential_problem(server: dict[str, Any]) -> str | None:
    """Why *server*'s credential cannot be sent, or None when it can (or it has none)."""
    env = server.get("credential_env")
    if env:
        return None if os.environ.get(str(env)) else "credential not delivered to the session"
    path = server.get("credential_file")
    if not path:
        return None
    try:
        read_headers(
            str(path),
            str(server.get("auth_header") or "Authorization"),
            str(server.get("auth_prefix") or "Bearer "),
            oauth=server.get("credential_format") == "oauth",
        )
    except OSError:
        return "credential not delivered to the session"
    except ValueError as exc:
        return "credential expired" if "expired" in str(exc) else "credential missing or malformed"
    except (KeyError, TypeError):
        return "credential missing or malformed"
    return None


class McpReconnector:
    """The broker's MCP reconnect and the last state it found per server."""

    def __init__(self) -> None:
        self._rows: dict[str, McpServerRow] = {}

    def status(self, servers: Iterable[dict[str, Any]]) -> list[dict[str, str]]:
        """Every configured server, with its last row or ``unknown`` when none was taken."""
        rows = []
        for server in servers:
            name = str(server.get("name") or "")
            row = self._rows.get(name)
            if row is None:
                rows.append({"name": name, "status": "unknown", "reason": "not checked yet"})
            else:
                rows.append(row.as_dict())
        return rows

    async def reconnect(
        self,
        transport: CLITransport | None,
        servers: list[dict[str, Any]],
        names: list[str] | None,
    ) -> list[dict[str, str]]:
        """Reconnect *names* (every server when None); one row per name, in order.

        Raises:
            McpReconnectError: when there is no engine, it cannot reconnect, it is in a turn
                (409), or the request names no server.
        """
        if transport is None:
            raise McpReconnectError(503, "The session's engine is not running")
        if not transport.capabilities.mcp_reconnect:
            raise McpReconnectError(
                501, f"{type(transport).__name__} cannot reconnect MCP servers in place"
            )
        by_name = {str(s.get("name") or ""): s for s in servers if s.get("name")}
        asked = list(dict.fromkeys(names if names is not None else by_name))
        if not asked:
            raise McpReconnectError(400, "This session has no MCP servers to reconnect")
        now = datetime.now(UTC).isoformat()
        rows: dict[str, McpServerRow] = {}
        to_engine: list[str] = []
        for name in asked:
            server = by_name.get(name)
            if server is None:
                rows[name] = McpServerRow(
                    name, "not_found", "this session has no MCP server by that name", now, "request"
                )
                continue
            problem = credential_problem(server)
            if problem is not None:
                rows[name] = McpServerRow(name, "failed", problem, now, "token_check")
                continue
            to_engine.append(name)
        if to_engine:
            try:
                outcomes = await transport.reconnect_mcp_servers(to_engine)
            except ValueError as exc:
                raise McpReconnectError(409, str(exc)) from exc
            except NotImplementedError as exc:
                raise McpReconnectError(501, str(exc)) from exc
            checked = datetime.now(UTC).isoformat()
            for outcome in _one_per_name(to_engine, outcomes):
                rows[outcome.name] = McpServerRow(
                    outcome.name, outcome.status, outcome.reason, checked, "reconnect"
                )
        for name, row in rows.items():
            if name in by_name:
                self._rows[name] = row
        return [rows[name].as_dict() for name in asked]


def _one_per_name(names: list[str], outcomes: list[McpServerOutcome]) -> list[McpServerOutcome]:
    """The engine's outcomes, checked to be exactly one per name asked."""
    got = [outcome.name for outcome in outcomes]
    if sorted(got) != sorted(names):
        raise RuntimeError(f"The engine answered for {got}, not for {names}")
    return outcomes
