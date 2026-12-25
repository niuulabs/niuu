"""The agent registry as a JSON file (LEX-3052): who titles a StandBy slide.

The file is the Lexi agent registry (``agents.json``): ``{"agents": [{"handle",
"displayName", "session", "host", "role", "aliases"}, …]}``. A session run by a
registered agent is shown under the agent's id (``handle``, the app's icon key) and
display name.

Configured as a dynamic adapter (``push.gateway.live_activity.standby.agent_directory``):
``adapter: volundr.adapters.outbound.json_agent_directory.JsonAgentDirectory`` with
``path``. At startup the file must read and parse cleanly, or the gateway does not
start. Afterwards it is read again whenever it changes on disk, and a change that
cannot be read or parsed never stops push delivery: the last good registry stays in
use, the problem is logged at error once per change and counted in :meth:`health`.
A reload is all or nothing (LEX-3052 r2): one bad entry refuses the whole change, so
a hand edit that breaks an excluded agent's entry can never drop that agent from the
privacy rules. There is always a last good registry: a bad one at startup is fatal.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from volundr.domain.push_ports import AgentDirectory
from volundr.domain.standby import AgentIdentity

logger = logging.getLogger(__name__)

_SETTING = "push.gateway.live_activity.standby.agent_directory.path"


def _text(entry: dict[str, Any], key: str) -> str:
    value = entry.get(key)
    return value.strip() if isinstance(value, str) else ""


def _agent(entry: Any, index: int, source: str) -> AgentIdentity:
    if not isinstance(entry, dict):
        raise ValueError(f"{source}: agents[{index}] is not an object")
    handle, session = _text(entry, "handle"), _text(entry, "session")
    display = _text(entry, "displayName")
    aliases = entry.get("aliases") or []
    if not isinstance(aliases, list):
        raise ValueError(f"{source}: agents[{index}].aliases is not a list")
    alias_names = tuple(alias.strip() for alias in aliases if isinstance(alias, str))
    name = display or (alias_names[0] if alias_names else "")
    if not handle or not session or not name:
        raise ValueError(
            f"{source}: agents[{index}] needs handle, session and displayName (or an alias)"
        )
    return AgentIdentity(
        agent_id=handle,
        display_name=name,
        session=session,
        host=_text(entry, "host") or None,
        role=_text(entry, "role"),
        aliases=alias_names,
    )


def parse_agents(
    data: Any, *, source: str
) -> tuple[dict[str, tuple[AgentIdentity, ...]], list[str]]:
    """The registry's agents by session name, and the problems of the entries left out.

    An entry that is malformed, or a second agent on the same session and host, is
    left out and named in the problems. A file without an ``agents`` list raises
    ``ValueError``: there is nothing to keep from it.
    """
    entries = data.get("agents") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise ValueError(f"{source} has no 'agents' list ({_SETTING})")
    by_session: dict[str, list[AgentIdentity]] = {}
    problems: list[str] = []
    for index, entry in enumerate(entries):
        try:
            agent = _agent(entry, index, source)
        except ValueError as exc:
            problems.append(str(exc))
            continue
        same = by_session.setdefault(agent.session, [])
        host = (agent.host or "").lower()
        clash = next((other for other in same if (other.host or "").lower() == host), None)
        if clash is not None:
            problems.append(
                f"{source}: session {agent.session!r} on host {agent.host or 'any'!r} belongs "
                f"to both {clash.agent_id!r} and {agent.agent_id!r}; {agent.agent_id!r} is "
                "left out"
            )
            continue
        same.append(agent)
    # Entries naming a host first: they are the more specific match.
    return (
        {
            session: tuple(sorted(agents, key=lambda agent: agent.host is None))
            for session, agents in by_session.items()
        },
        problems,
    )


class JsonAgentDirectory(AgentDirectory):
    """Reads ``path`` at construction (strictly) and again whenever its modification
    time changes (keeping the last good registry when it cannot)."""

    def __init__(self, path: str) -> None:
        if not path or not path.strip():
            raise ValueError(f"{_SETTING} is empty")
        self._path = Path(path.strip()).expanduser()
        self._stamp: int | None = None
        self._agents: dict[str, tuple[AgentIdentity, ...]] = {}
        self._reload_failures = 0
        self._last_error = ""
        stamp, data = self._read()
        agents, problems = parse_agents(data, source=str(self._path))
        if problems:
            raise ValueError("; ".join(problems) + f" (fix the registry or {_SETTING})")
        self._agents, self._stamp = agents, stamp

    def _read(self) -> tuple[int, Any]:
        try:
            stamp = os.stat(self._path).st_mtime_ns
            return stamp, json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(
                f"The agent registry {self._path} cannot be read ({type(exc).__name__}): "
                f"fix it, or remove {_SETTING} to title every slide by its session"
            ) from None

    def _reload(self) -> None:
        try:
            stamp = os.stat(self._path).st_mtime_ns
        except OSError as exc:
            self._failed(None, f"{self._path} cannot be read ({type(exc).__name__})")
            return
        if stamp == self._stamp:
            return
        try:
            _, data = self._read()
            agents, problems = parse_agents(data, source=str(self._path))
        except ValueError as exc:
            self._failed(stamp, str(exc))
            return
        if problems:
            # All or nothing: a partial registry could drop an excluded agent.
            self._failed(stamp, "; ".join(problems) + " (the whole change is refused)")
            return
        self._agents, self._stamp = agents, stamp
        self._last_error = ""

    def _failed(self, stamp: int | None, error: str) -> None:
        """Keep the last good registry; say so once per change of the file."""
        if stamp is not None:
            self._stamp = stamp  # Not read again until it changes once more.
        if error == self._last_error and stamp is None:
            return
        self._reload_failures += 1
        self._last_error = error
        logger.error(
            "The agent registry could not be reloaded, the last good one stays in use: %s",
            error,
        )

    def agents(self, session_name: str) -> tuple[AgentIdentity, ...]:
        self._reload()
        return self._agents.get(session_name, ())

    def health(self) -> dict[str, object]:
        return {
            "path": str(self._path),
            "sessions": len(self._agents),
            "reload_failures": self._reload_failures,
            "last_error": self._last_error,
        }
