"""The PostgreSQL adapter stores a spec's owner and keeps defaults to that owner."""

from __future__ import annotations

from unittest.mock import AsyncMock
from uuid import uuid4

from volundr.adapters.outbound.postgres_launch_specs import PostgresLaunchSpecRepository
from volundr.domain.models import LaunchScope, LaunchSpec


async def test_create_writes_the_owner() -> None:
    pool = AsyncMock()
    spec = LaunchSpec(
        id=uuid4(), name="mine", scope=LaunchScope.USER, owner_id="alice", tenant_id="acme"
    )

    await PostgresLaunchSpecRepository(pool).create(spec)

    query, *values = pool.execute.await_args.args
    assert "owner_id, tenant_id" in query
    assert f"${len(values)})" in query
    assert values[-2:] == ["alice", "acme"]


async def test_update_leaves_the_owner_alone() -> None:
    pool = AsyncMock()
    spec = LaunchSpec(id=uuid4(), name="mine", scope=LaunchScope.USER, owner_id="alice")

    await PostgresLaunchSpecRepository(pool).update(spec)

    assert "owner_id" not in pool.execute.await_args.args[0]


async def test_clear_default_is_limited_to_one_owner() -> None:
    pool = AsyncMock()

    await PostgresLaunchSpecRepository(pool).clear_default("claude", "alice", "acme")

    query, *values = pool.execute.await_args.args
    assert "owner_id = $2 AND tenant_id = $3" in query
    assert values == ["claude", "alice", "acme"]
