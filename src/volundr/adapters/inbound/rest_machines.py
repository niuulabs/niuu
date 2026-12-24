"""``GET /machines``: what this Forge can run a session on, and with which tools.

One shape for a person's client, a session (``list_machines``) and another Forge choosing
where a launch goes (``volundr.domain.services.machine_placement``).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from credentials.ports import MCPServerProvider
from niuu.adapters.inbound.auth import extract_principal
from niuu.domain.guild_membership import GuildMembership
from niuu.domain.models import Principal
from niuu.domain.services.token_scope import FORGE_SESSION_READ_SCOPE, require_scope
from volundr.domain.compute_hosts import normalize_tags
from volundr.domain.ports import PodManager
from volundr.domain.services.compute_hosts import ComputeHostService
from volundr.domain.services.compute_pool import ComputePoolService

#: The host facts that say what a machine can do.
_MACHINE_FACTS = ("platform", "os", "arch", "cpus", "memory_mib", "gpus")


def create_machines_router(
    *,
    pod_manager: PodManager,
    mcp_provider: MCPServerProvider,
    host_service: ComputeHostService | None = None,
    pool_service: ComputePoolService | None = None,
    guild_membership: GuildMembership | None = None,
    prefix: str = "/api/v1/forge",
) -> APIRouter:
    router = APIRouter(prefix=prefix, tags=["Machines"])

    async def registered(service: ComputeHostService) -> list[dict[str, Any]]:
        machines = []
        for host in await service.hosts():
            used = {binding.slot for binding in await service.live_sessions(host)}
            free = max(0, host.slots - len(used)) if host.slots and host.accepting else 0
            machines.append(
                {
                    "name": host.name,
                    "tags": list(host.tags),
                    "state": host.display_state().value,
                    "slots": host.slots,
                    "slots_free": free,
                    "session_limits": service.slot_size(host).limits(),
                    "accepting": host.accepting,
                    **{key: host.facts[key] for key in _MACHINE_FACTS if key in host.facts},
                }
            )
        return machines

    async def pooled(service: ComputePoolService) -> list[dict[str, Any]]:
        """A pool that creates its machines: the tag sets it offers; room is unknown."""
        slots = await pod_manager.slot_sizes()
        return [
            {
                "name": "pool",
                "tags": list(normalize_tags(tags)),
                "state": "on_demand",
                "slots": None,
                "slots_free": None,
                "session_limits": slots[0].limits() if slots else None,
            }
            for tags in await service.provider.tag_sets()
        ]

    @router.get("/machines", dependencies=[Depends(require_scope(FORGE_SESSION_READ_SCOPE))])
    async def list_machines(_: Principal = Depends(extract_principal)) -> dict[str, Any]:
        """This Forge's machines, MCP server catalogue and free session slots."""
        if host_service is not None:
            machines = await registered(host_service)
        elif pool_service is not None:
            machines = await pooled(pool_service)
        else:
            machines = []
        capacity = await pod_manager.capacity()
        own = guild_membership.instance if guild_membership is not None else None
        return {
            "instance_id": own.id if own is not None else None,
            "instance_name": own.name if own is not None else None,
            "machines": machines,
            "mcp_servers": [
                {
                    "name": server.name,
                    "description": server.description,
                    "host_tags": list(server.host_tags),
                    "credential": server.credential,
                }
                for server in mcp_provider.list()
            ],
            "free_sessions": capacity.available if capacity is not None else None,
        }

    return router
