"""Guild instances for facade tests: a registered Forge and a stub registry."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from niuu.domain.models import InstanceKind, InstanceVisibility, Principal, RegisteredInstance


def make_instance(
    instance_id: str,
    *,
    base_url: str,
    tenant_id: str = "tenant-a",
    enabled: bool = True,
    is_default: bool = False,
    tags: list[str] | None = None,
    config: dict[str, Any] | None = None,
) -> RegisteredInstance:
    now = datetime.now(UTC)
    # These fixtures exist to exercise aggregate-routing behavior, not the
    # transport-security policy, so http:// fixtures opt into plaintext by
    # default; a test exercising that policy itself overrides
    # allow_plaintext explicitly (see test_guild_transport.py /
    # test_rest_ravn.py's dedicated transport-security tests).
    merged_config: dict[str, Any] = {"allow_plaintext": True, **(config or {})}
    return RegisteredInstance(
        id=instance_id,
        kind=InstanceKind.VOLUNDR,
        slug=instance_id,
        name=f"Instance {instance_id}",
        base_url=base_url,
        visibility=InstanceVisibility.TENANT,
        owner_id=None,
        tenant_id=tenant_id,
        enabled=enabled,
        is_default=is_default,
        config=merged_config,
        created_at=now,
        updated_at=now,
        tags=tags or [],
    )


class StubInstanceService:
    def __init__(self, instances: list[RegisteredInstance]) -> None:
        self.instances = instances

    async def get_enabled_forge(self, instance_id: str) -> RegisteredInstance | None:
        return next(
            (
                instance
                for instance in self.instances
                if instance.id == instance_id
                and instance.kind == InstanceKind.VOLUNDR
                and instance.enabled
            ),
            None,
        )

    async def list_visible(
        self,
        principal: Principal,
        *,
        kind: InstanceKind | None = None,
        enabled_only: bool = False,
        tags: list[str] | None = None,
        match: str = "all",
    ) -> list[RegisteredInstance]:
        def _matches(instance: RegisteredInstance) -> bool:
            if not tags:
                return True
            have = set(instance.tags)
            want = set(tags)
            return bool(have & want) if match == "any" else want <= have

        return [
            instance
            for instance in self.instances
            if (kind is None or instance.kind == kind)
            and (instance.enabled or not enabled_only)
            and instance.tenant_id == principal.tenant_id
            and _matches(instance)
        ]

    async def list_for_delivery(
        self, *, kind: InstanceKind | None = None
    ) -> list[RegisteredInstance]:
        return [
            instance
            for instance in self.instances
            if (kind is None or instance.kind == kind) and instance.enabled
        ]

    async def get_visible(
        self,
        principal: Principal,
        instance_id: str,
    ) -> RegisteredInstance | None:
        for instance in await self.list_visible(principal, kind=InstanceKind.VOLUNDR):
            if instance.id == instance_id:
                return instance
        return None
