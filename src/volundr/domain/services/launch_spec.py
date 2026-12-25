"""Domain service for launch specs.

Unifies the former profile / template / preset services. System-scope specs are
config-seeded and read-only (served from a LaunchSpecProvider); user-scope specs
are DB-stored and fully CRUD-managed (via a LaunchSpecRepository).

A user spec is read by its owner's tenant and changed or deleted by its owner or
an administrator of that tenant. A spec saved before owners were recorded is read
by everyone and changed or deleted only by an administrator.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from uuid import UUID, uuid4

from niuu.domain.models import Principal
from volundr.domain.models import LaunchScope, LaunchSpec
from volundr.domain.ports import LaunchSpecProvider, LaunchSpecRepository

logger = logging.getLogger(__name__)

ADMIN_ROLE = "volundr:admin"


class LaunchSpecNotFoundError(Exception):
    """Raised when a launch spec is not found."""


class LaunchSpecDuplicateNameError(Exception):
    """Raised when a user launch spec name already exists."""


def require_system_spec(provider: LaunchSpecProvider | None, name: str) -> LaunchSpec:
    """The system launch spec a launch names.

    Raises:
        LaunchSpecNotFoundError: this Forge defines no launch spec of that name.
    """
    spec = provider.get(name) if provider is not None else None
    if spec is None:
        raise LaunchSpecNotFoundError(f"Launch spec {name!r} is not defined on this Forge")
    return spec


class LaunchSpecAccessDeniedError(Exception):
    """Raised when the caller may read a user launch spec but not change it."""


def _visible(spec: LaunchSpec, principal: Principal) -> bool:
    return not spec.owner_id or spec.tenant_id == principal.tenant_id


def _require_change(spec: LaunchSpec, principal: Principal) -> None:
    if ADMIN_ROLE in principal.roles:
        return
    if spec.owner_id and spec.owner_id == principal.user_id:
        return
    raise LaunchSpecAccessDeniedError(
        f"Only its owner or an administrator may change launch spec {spec.name!r}"
    )


class LaunchSpecService:
    """Service for reading system launch specs and managing user launch specs."""

    def __init__(
        self,
        provider: LaunchSpecProvider,
        repository: LaunchSpecRepository | None = None,
    ):
        self._provider = provider
        self._repository = repository

    @property
    def has_store(self) -> bool:
        """Whether user specs exist here, so that callers need an identity."""
        return self._repository is not None

    def _require_repo(self) -> LaunchSpecRepository:
        if self._repository is None:
            raise LaunchSpecNotFoundError("User launch specs are not available (no store)")
        return self._repository

    # --- system (config) reads ---

    def get_system(self, name: str) -> LaunchSpec | None:
        return self._provider.get(name)

    def get_default(self, workload_type: str = "session") -> LaunchSpec | None:
        return self._provider.get_default(workload_type)

    def list_system(self, workload_type: str | None = None) -> list[LaunchSpec]:
        return self._provider.list(workload_type=workload_type)

    # --- user (DB) reads ---

    async def get_user(self, spec_id: UUID, principal: Principal) -> LaunchSpec:
        spec = await self._require_repo().get(spec_id)
        if spec is None or not _visible(spec, principal):
            raise LaunchSpecNotFoundError(f"Launch spec not found: {spec_id}")
        return spec

    async def list_user(
        self,
        principal: Principal,
        cli_tool: str | None = None,
        is_default: bool | None = None,
    ) -> list[LaunchSpec]:
        if self._repository is None:
            return []
        specs = await self._repository.list(cli_tool=cli_tool, is_default=is_default)
        return [spec for spec in specs if _visible(spec, principal)]

    # --- combined listing ---

    async def list_all(
        self,
        scope: LaunchScope | None = None,
        workload_type: str | None = None,
        cli_tool: str | None = None,
        is_default: bool | None = None,
        *,
        principal: Principal | None = None,
    ) -> list[LaunchSpec]:
        specs: list[LaunchSpec] = []
        if scope in (None, LaunchScope.SYSTEM):
            specs.extend(self._provider.list(workload_type=workload_type))
        if scope in (None, LaunchScope.USER) and self._repository is not None:
            if principal is None:
                raise LaunchSpecAccessDeniedError("User launch specs need an authenticated caller")
            specs.extend(await self.list_user(principal, cli_tool, is_default))
        return specs

    # --- user CRUD ---

    async def create(self, spec: LaunchSpec, principal: Principal) -> LaunchSpec:
        repo = self._require_repo()
        spec.scope = LaunchScope.USER
        spec.owner_id = principal.user_id
        spec.tenant_id = principal.tenant_id
        spec.id = spec.id or uuid4()
        existing = await repo.get_by_name(spec.name)
        if existing is not None:
            raise LaunchSpecDuplicateNameError(f"Launch spec already exists: {spec.name}")
        if spec.is_default:
            await repo.clear_default(spec.cli_tool, spec.owner_id, spec.tenant_id)
        created = await repo.create(spec)
        logger.info("Created launch spec: id=%s, name=%s", created.id, created.name)
        return created

    async def update(self, spec_id: UUID, updates: dict, principal: Principal) -> LaunchSpec:
        repo = self._require_repo()
        spec = await self.get_user(spec_id, principal)
        _require_change(spec, principal)

        new_name = updates.get("name")
        if new_name is not None and new_name != spec.name:
            if await repo.get_by_name(new_name) is not None:
                raise LaunchSpecDuplicateNameError(f"Launch spec already exists: {new_name}")

        if updates.get("is_default") is True and not spec.is_default:
            await repo.clear_default(
                updates.get("cli_tool", spec.cli_tool), spec.owner_id, spec.tenant_id
            )

        for key, value in updates.items():
            setattr(spec, key, value)
        spec.updated_at = datetime.now(UTC)
        updated = await repo.update(spec)
        logger.info("Updated launch spec: id=%s", updated.id)
        return updated

    async def delete(self, spec_id: UUID, principal: Principal) -> bool:
        _require_change(await self.get_user(spec_id, principal), principal)
        deleted = await self._require_repo().delete(spec_id)
        if not deleted:
            raise LaunchSpecNotFoundError(f"Launch spec not found: {spec_id}")
        logger.info("Deleted launch spec: id=%s", spec_id)
        return True
