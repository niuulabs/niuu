"""Which Forges of a Guild may sign for their sessions, and what each owner can reach."""

from __future__ import annotations

from uuid import UUID

from niuu.domain.forge_peering import (
    GuildForge,
    SessionClaim,
    TrustedForge,
    peer_tenants,
)
from niuu.domain.models import (
    InstanceKind,
    InstanceVisibility,
    Principal,
    RegisteredInstance,
)
from niuu.domain.services.forge_session_token import FORGE_SESSION_ROLES
from niuu.domain.services.instances import InstanceService
from niuu.ports.forge_peering import ForgeKeyDirectory, ForgeKeyReader
from niuu.ports.instances import InstanceRepository


class GuildForgeTrust(ForgeKeyDirectory):
    """The Guild's answer to who may sign, read from its registry at the time of asking.

    Nothing is remembered: disabling, removing or editing a registry entry revokes it
    on the next request.
    """

    def __init__(
        self,
        repository: InstanceRepository,
        instances: InstanceService,
        keys: ForgeKeyReader,
    ) -> None:
        self._repository = repository
        self._instances = instances
        self._keys = keys

    async def trusted_forge(self, forge_id: str) -> TrustedForge | None:
        try:
            UUID(forge_id)
        except ValueError:
            return None  # Registry ids are UUIDs; anything else names no Forge.
        instance = await self._repository.get_instance(forge_id)
        if instance is None or not self._serves(instance):
            return None
        tenants = peer_tenants(instance.config)
        if not tenants:
            return None
        return TrustedForge(
            forge_id=instance.id,
            name=instance.name,
            public_key=await self._keys.read(instance),
            tenants=tenants,
            owner_id=(
                instance.owner_id if instance.visibility is InstanceVisibility.USER else None
            ),
        )

    async def reachable(self, claim: SessionClaim) -> list[RegisteredInstance]:
        """The Forges the session's owner sees in the registry, as the Guild would list them."""
        principal = Principal(
            user_id=claim.owner_id,
            email=claim.email,
            tenant_id=claim.tenant_id,
            roles=list(FORGE_SESSION_ROLES),
        )
        return await self._instances.list_visible(
            principal, kind=InstanceKind.VOLUNDR, enabled_only=True
        )

    async def directory(self, claim: SessionClaim) -> list[GuildForge]:
        return [
            GuildForge(
                forge_id=instance.id,
                name=instance.name,
                slug=instance.slug,
                tags=tuple(instance.tags),
            )
            for instance in await self.reachable(claim)
        ]

    @staticmethod
    def _serves(instance: RegisteredInstance) -> bool:
        return instance.enabled and instance.kind is InstanceKind.VOLUNDR
