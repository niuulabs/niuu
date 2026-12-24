"""Which of an owner's Forges can run a launch that needs certain tags and tools.

Each Forge describes itself (``GET /api/v1/forge/machines``): its registered machines and
their free slots, its MCP server catalogue and the sessions it can still take. A launch
states what it needs; this module picks a Forge, or says what is missing and where each
part exists. Tags match as everywhere else (``niuu.domain.tags``): what a Forge's own tags
do not cover must be carried by ONE of its machines, and a server's ``host_tags`` by that
same machine.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from niuu.domain.tags import MATCH_ALL, MATCH_ANY, matches_tags, residual_selector, validate_match
from volundr.domain.session_size import SessionSize, SlotSize


class NoMachineError(ValueError):
    """No Forge can take the launch now; the message says why."""


@dataclass(frozen=True)
class Machine:
    name: str
    tags: tuple[str, ...] = ()
    #: ``None`` when the Forge cannot say (a pool that creates machines on demand).
    slots: int | None = None
    slots_free: int | None = None
    #: What one session gets; ``None``: as much as it asks for, or the Forge cannot say.
    session: SlotSize | None = None
    #: Whether it takes sessions now (a drained or unreachable machine does not).
    accepting: bool = True

    def takes(self, size: SessionSize) -> bool:
        return self.session is None or self.session.takes(size)


def _session_size(item: Mapping[str, Any]) -> SlotSize | None:
    """One machine's ``session_limits`` and totals; a Forge before this release sends none."""
    limits = item.get("session_limits")
    if limits is None:
        return None
    cpu, memory = limits["cpu"], limits["memory_mib"]
    return SlotSize(
        machine=str(item["name"]),
        cpu=None if cpu == "no limit" else cpu,
        memory_mib=None if memory == "no limit" else memory,
        machine_cpus=item.get("cpus"),
        machine_memory_mib=item.get("memory_mib"),
    )


@dataclass(frozen=True)
class ForgeMachines:
    """One Forge, as a launch is placed on it."""

    forge_id: str
    name: str
    tags: tuple[str, ...] = ()
    machines: tuple[Machine, ...] = ()
    #: Catalogue server name to the host tags its sessions' machine must carry.
    mcp_servers: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    #: ``None`` for a Forge with no fixed cap.
    free_sessions: int | None = None

    @classmethod
    def from_payload(
        cls, payload: Mapping[str, Any], *, forge_id: str, name: str, tags: Sequence[str]
    ) -> ForgeMachines:
        """From one Forge's ``GET /machines`` answer; ``ValueError`` when it is not one."""
        try:
            return cls(
                forge_id=forge_id,
                name=name,
                tags=tuple(tags),
                machines=tuple(
                    Machine(
                        name=str(item["name"]),
                        tags=tuple(item["tags"]),
                        slots=item["slots"],
                        slots_free=item["slots_free"],
                        session=_session_size(item),
                        accepting=item.get("accepting", True),
                    )
                    for item in payload["machines"]
                ),
                mcp_servers={
                    str(item["name"]): tuple(item["host_tags"]) for item in payload["mcp_servers"]
                },
                free_sessions=payload["free_sessions"],
            )
        except (KeyError, TypeError) as exc:
            raise ValueError(f"not a machine list ({type(exc).__name__}: {exc})") from exc


@dataclass(frozen=True)
class Need:
    tags: tuple[str, ...] = ()
    match: str = MATCH_ALL
    mcp_servers: tuple[str, ...] = ()
    #: Narrows the machines a launch with tags or tools may take; alone it moves nothing.
    size: SessionSize = SessionSize()

    def __bool__(self) -> bool:
        return bool(self.tags or self.mcp_servers)

    def __str__(self) -> str:
        parts = []
        if self.tags:
            joined = (" or " if self.match == MATCH_ANY else " and ").join(sorted(self.tags))
            parts.append(f"tags {joined}")
        if self.mcp_servers:
            parts.append(f"MCP servers {', '.join(sorted(self.mcp_servers))}")
        if self.size:
            parts.append(str(self.size))
        return " with ".join(parts) or "nothing in particular"


@dataclass(frozen=True)
class Placement:
    forge: ForgeMachines
    #: What that Forge must still satisfy with a machine; ``None`` for nothing.
    host_selector: dict[str, Any] | None


@dataclass(frozen=True)
class _Fit:
    placement: Placement
    free: int | None
    #: The machines that have everything, whether or not they have a free slot.
    machines: tuple[Machine, ...]

    @property
    def full(self) -> bool:
        return self.free == 0


def _fit(forge: ForgeMachines, need: Need) -> _Fit | None:
    """How ``forge`` satisfies ``need``; ``None`` when it does not have everything."""
    if any(server not in forge.mcp_servers for server in need.mcp_servers):
        return None
    server_tags = {tag for server in need.mcp_servers for tag in forge.mcp_servers[server]}
    residual = residual_selector(forge.tags, need.tags, need.match)
    host_selector = {"tags": list(residual[0]), "match": residual[1]} if residual else None
    if residual is None and not server_tags:
        return _Fit(Placement(forge, None), forge.free_sessions, ())
    fitting = tuple(
        machine
        for machine in forge.machines
        if server_tags <= set(machine.tags)
        and (residual is None or matches_tags(machine.tags, residual[0], residual[1]))
    )
    if not fitting:
        return None
    # The chosen Forge places the session on any of these, and refuses a size one of them
    # cannot give; the same rule here, so a Forge that would refuse is not chosen.
    takers = [m for m in fitting if m.accepting and m.slots != 0] or fitting
    if not all(machine.takes(need.size) for machine in takers):
        return None
    if any(machine.slots_free is None for machine in fitting):
        free = None
    else:
        free = sum(machine.slots_free for machine in fitting)
    # The Forge's own session cap binds whatever its machines still have.
    if forge.free_sessions is not None:
        free = forge.free_sessions if free is None else min(free, forge.free_sessions)
    return _Fit(Placement(forge, host_selector), free, fitting)


def choose(
    forges: Sequence[ForgeMachines],
    need: Need,
    *,
    own_forge_id: str,
    unavailable: Sequence[str] = (),
) -> Placement:
    """The Forge for this launch: the caller's own if it can, else the one with most room.

    Raises:
        NoMachineError: naming what is missing or full, and where each part exists.
    """
    validate_match(need.match)
    if (
        need.match == MATCH_ANY
        and len(need.tags) > 1
        and any(forge.mcp_servers.get(s) for forge in forges for s in need.mcp_servers)
    ):
        raise NoMachineError(
            "An MCP server that runs only on certain machines cannot be combined with "
            "tags matched as any; ask for them with match all"
        )
    fits = [fit for forge in forges if (fit := _fit(forge, need)) is not None]
    ready = [fit for fit in fits if not fit.full]
    if ready:
        ready.sort(
            key=lambda fit: (
                fit.placement.forge.forge_id != own_forge_id,
                -(fit.free or 0),
                fit.placement.forge.name,
            )
        )
        return ready[0].placement
    raise NoMachineError(_why_not(forges, need, fits, unavailable))


def _why_not(
    forges: Sequence[ForgeMachines],
    need: Need,
    full: Sequence[_Fit],
    unavailable: Sequence[str],
) -> str:
    lines = [f"No machine can take this session now: it needs {need}."]
    if full:
        for fit in full:
            forge = fit.placement.forge
            if fit.machines and forge.free_sessions != 0:
                lines.extend(
                    f"Full: {m.name} on {forge.name}, 0 of {m.slots} slots free."
                    for m in fit.machines
                )
            else:
                lines.append(f"Full: {forge.name} has no free session slot.")
    elif need and forges:
        for server in sorted(need.mcp_servers):
            offering = sorted(f.name for f in forges if server in f.mcp_servers)
            lines.append(
                f"MCP server {server}: offered by {', '.join(offering)}."
                if offering
                else f"MCP server {server}: no Forge offers it."
            )
        wanted = set(need.tags) | {
            tag for f in forges for s in need.mcp_servers for tag in f.mcp_servers.get(s, ())
        }
        for tag in sorted(wanted):
            holders = sorted(
                [f"Forge {f.name}" for f in forges if tag in f.tags]
                + [f"{m.name} on {f.name}" for f in forges for m in f.machines if tag in m.tags]
            )
            lines.append(
                f"Tag {tag}: carried by {', '.join(holders)}."
                if holders
                else f"Tag {tag}: nothing carries it."
            )
        too_small = [
            f"{m.name} on {f.name} gives a session at most {m.session.describe()}."
            for f in forges
            for m in f.machines
            if m.session is not None and wanted & set(m.tags) and not m.takes(need.size)
        ]
        lines.extend(too_small)
        lines.append(
            "A Forge is used only when every machine the session could land on can give "
            "its size; name a tag that only such machines carry."
            if too_small
            else "No single machine has all of it."
        )
    if unavailable:
        lines.append(f"Not considered, could not be asked: {'; '.join(unavailable)}.")
    return " ".join(lines)
