"""MCP servers a session asks for by name, from the operator's catalogue (``mcp_servers``)."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any
from urllib.parse import quote

from credentials.models import MCPServerConfig
from credentials.ports import MCPServerProvider
from niuu.domain.oauth_credentials import mcp_token_path
from volundr.domain.models import Session
from volundr.domain.session_runtimes import HOST_SELECTOR_KEY

#: Where a session's requested server names live in its workload config, so that a restart
#: gives the session the same servers.
MCP_SERVERS_KEY = "mcp_servers"
#: Headers a catalogue server reached over the network gets on every request, so that it
#: can attribute work to the niuu session that made the request.
SESSION_ID_HEADER = "X-Niuu-Session-Id"
SESSION_NAME_HEADER = "X-Niuu-Session-Name"


class ProgramNotInCatalogueError(ValueError):
    """A launch spec brings its own program; only the operator's catalogue may name one."""


def refuse_own_programs(servers: Iterable[dict[str, Any]]) -> None:
    """Refuse servers that name a program to install, or whom to show the session's identity.

    What a Forge installs and where a session signs in as itself, its operator decides.

    Raises:
        ProgramNotInCatalogueError: for the first server that does.
    """
    for server in servers:
        if "program" in server:
            raise ProgramNotInCatalogueError(
                f"MCP server {server.get('name')!r} brings its own program. Only this Forge's "
                "mcp_servers catalogue may name one; give the server's catalogue name alone"
            )
        if "workload_audience" in server:
            raise ProgramNotInCatalogueError(
                f"MCP server {server.get('name')!r} asks for the session's own identity. Only "
                "this Forge's mcp_servers catalogue may; give the server's catalogue name alone"
            )


class MCPServerHostError(ValueError):
    """A session asks for a server whose host tags its placement cannot satisfy."""


def with_server_host_tags(
    workload_config: dict[str, Any], servers: Iterable[MCPServerConfig]
) -> dict[str, Any]:
    """*workload_config* whose host selector also needs every host tag of *servers*.

    The tags join the selector the launch brought (``all`` with its own tags); an ``any``
    selector of several tags cannot take them and is refused, as is a malformed one.
    """
    needed = sorted({tag for server in servers for tag in server.host_tags})
    if not needed:
        return workload_config
    users = ", ".join(sorted(server.name for server in servers if server.host_tags))
    raw = workload_config.get(HOST_SELECTOR_KEY)
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise MCPServerHostError(f'{HOST_SELECTOR_KEY} must be {{"tags": [...], "match": ...}}')
    tags = list(raw.get("tags") or [])
    if raw.get("match", "all") == "any" and len(tags) > 1:
        raise MCPServerHostError(
            f"MCP servers {users} run only on hosts tagged {needed}, which a host selector "
            f"that matches any of {tags} cannot add; target the hosts with match all"
        )
    return {
        **workload_config,
        HOST_SELECTOR_KEY: {"tags": sorted({*tags, *needed}), "match": "all"},
    }


class UnknownMCPServerError(ValueError):
    """A session asks for an MCP server the catalogue does not have."""


def requested_mcp_servers(workload_config: dict[str, Any]) -> list[str]:
    """The catalogue names a session asks for."""
    raw = workload_config.get(MCP_SERVERS_KEY)
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(name, str) and name for name in raw):
        raise ValueError(f"workload_config.{MCP_SERVERS_KEY} must be a list of MCP server names")
    return list(dict.fromkeys(raw))


def catalogue_entries(
    names: Iterable[str], provider: MCPServerProvider | None
) -> list[dict[str, Any]]:
    """The session entries of *names*; an unknown name raises, naming what there is."""
    return [session_entry(server) for server in catalogue_servers(names, provider)]


def catalogue_servers(
    names: Iterable[str], provider: MCPServerProvider | None
) -> list[MCPServerConfig]:
    """The catalogue's servers called *names*; an unknown name raises, naming what there is."""
    return [_server(name, provider) for name in names]


def default_servers(
    requested: Iterable[str], provider: MCPServerProvider | None
) -> list[MCPServerConfig]:
    """The servers every session gets, without the ones in *requested*."""
    if provider is None:
        return []
    asked = set(requested)
    return [server for server in provider.list() if server.default and server.name not in asked]


def with_server_instructions(
    system_prompt: str, servers: Iterable[Any], provider: MCPServerProvider | None
) -> str:
    """*system_prompt* followed by the instructions of each catalogue server in *servers*.

    *servers* are the session's own entries. One that only shares a catalogue server's name
    and reaches something else gets none.
    """
    if provider is None:
        return system_prompt
    parts = [system_prompt]
    for entry in servers:
        server = provider.get(str(entry.get("name") or "")) if isinstance(entry, dict) else None
        if server is None or not server.instructions:
            continue
        if any((entry.get(k) or None) != (getattr(server, k) or None) for k in ("url", "command")):
            continue
        parts.append(server.instructions)
    return "\n\n".join(part for part in parts if part)


def token_file(server: MCPServerConfig) -> str:
    """Where a session finds the token it sends to *server* (``server.credential``)."""
    return mcp_token_path(f"catalogue:{server.name}")


def _server(name: str, provider: MCPServerProvider | None) -> MCPServerConfig:
    server = provider.get(name) if provider is not None else None
    if server is not None:
        return server
    known = ", ".join(sorted(s.name for s in provider.list())) if provider is not None else ""
    raise UnknownMCPServerError(
        f"MCP server {name!r} is not in this Forge's mcp_servers catalogue "
        f"(it has: {known or 'none'})"
    )


def session_entry(server: MCPServerConfig, *, required: bool = True) -> dict[str, Any]:
    """A catalogue server as Skuld takes it.

    One asked for by name is *required*: the session does not start without it. One every
    session gets by default is not.
    """
    entry: dict[str, Any] = {"name": server.name, "type": server.type, "required": required}
    for key in ("command", "url", "description", "program", "env"):
        value = getattr(server, key)
        if value:
            entry[key] = value
    if server.credential:
        entry["credential_file"] = token_file(server)
    if server.workload_audience:
        entry["workload_audience"] = server.workload_audience
    if server.args:
        entry["args"] = list(server.args)
    for key in ("default_tools_approval_mode", "startup_timeout_sec", "tool_timeout_sec"):
        value = getattr(server, key)
        if value is not None:
            entry[key] = value
    if server.always_load:
        entry["always_load"] = True
    if server.tools_when_capped:
        entry["tools_when_capped"] = list(server.tools_when_capped)
    return entry


def with_session_headers(entry: dict[str, Any], session: Session) -> dict[str, Any]:
    """*entry* sending the session's id and name to its ``url``; a server with none is as is.

    Both values are percent-encoded (UTF-8), so any session name is a valid header value
    (no line breaks or non-ASCII characters reach a request) and no ``${VAR}`` in it is
    expanded by an engine. A header the entry already sends, in any case, is kept.
    """
    if not entry.get("url"):
        return entry
    headers = dict(entry.get("headers") or {})
    sent = {name.lower() for name in headers}
    for name, value in ((SESSION_ID_HEADER, str(session.id)), (SESSION_NAME_HEADER, session.name)):
        if name.lower() not in sent:
            headers[name] = quote(value, safe="")
    return {**entry, "headers": headers}
