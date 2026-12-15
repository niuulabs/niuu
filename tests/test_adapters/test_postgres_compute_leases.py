"""SQL adapter unit tests; real transaction invariants have CI integration tests."""

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from volundr.adapters.outbound.postgres_compute_leases import PostgresComputeLeaseRepository
from volundr.domain.compute import ComputeCapacityError, ComputeLease, ComputeLeaseBusyError


def lease():
    return ComputeLease(
        id=uuid4(),
        pool_id="pool",
        session_id=uuid4(),
        tenant_id="tenant",
        owner_id="owner",
        profile="small",
        request_fingerprint="test-digest",
    )


@pytest.fixture
def setup():
    conn = AsyncMock()
    conn.transaction = MagicMock()
    conn.transaction.return_value.__aenter__ = AsyncMock()
    conn.transaction.return_value.__aexit__ = AsyncMock(return_value=False)
    pool = AsyncMock()
    pool.acquire = MagicMock()
    pool.acquire.return_value.__aenter__ = AsyncMock(return_value=conn)
    pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)
    return PostgresComputeLeaseRepository(pool), pool, conn


async def test_reserve_counts_all_unreleased_claims_and_matches_identity(setup):
    repo, pool, conn = setup
    request = lease()
    conn.fetchval.side_effect = [None, None, 0]
    assert await repo.reserve(request, 1) == request
    assert "INSERT INTO compute_leases" in conn.execute.call_args.args[0]
    conn.fetchval.side_effect = [request.model_dump_json()]
    assert await repo.reserve(request, 1) == request
    conn.fetchval.side_effect = [request.model_dump_json()]
    with pytest.raises(ValueError, match="different compute claim"):
        await repo.reserve(request.model_copy(update={"tenant_id": "other"}), 1)
    conn.fetchval.side_effect = [None, None, 1]
    with pytest.raises(ComputeCapacityError):
        await repo.reserve(request, 1)
    with pytest.raises(ValueError):
        await repo.reserve(request, 0)


async def test_read_and_list(setup):
    repo, pool, _ = setup
    request = lease()
    pool.fetchval.return_value = request.model_dump_json()
    assert await repo.get(request.id) == request
    pool.fetchval.return_value = None
    assert await repo.get(request.id) is None
    pool.fetch.return_value = [{"data": request.model_dump_json()}]
    assert await repo.list("pool") == [request]


async def test_operation_owns_same_connection_for_updates_and_unlocks_on_failure(setup):
    repo, _, conn = setup
    request = lease()
    conn.fetchval.side_effect = [True, request.model_dump_json()]
    conn.execute.return_value = "UPDATE 1"
    with pytest.raises(RuntimeError, match="provider failed"):
        async with repo.operation(request.id):
            assert await repo.get(request.id) == request
            await repo.save(request)
            with pytest.raises(RuntimeError, match="nested"):
                async with repo.operation(uuid4()):
                    pass
            raise RuntimeError("provider failed")
    assert "pg_advisory_unlock" in conn.execute.call_args.args[0]
    with pytest.raises(RuntimeError, match="ownership"):
        await repo.save(request)


async def test_busy_and_disappeared_lease_fail(setup):
    repo, _, conn = setup
    request = lease()
    conn.fetchval.return_value = False
    with pytest.raises(ComputeLeaseBusyError):
        async with repo.operation(request.id):
            pass
    conn.fetchval.return_value = True
    conn.execute.return_value = "UPDATE 0"
    async with repo.operation(request.id):
        with pytest.raises(LookupError):
            await repo.save(request)


async def test_policy_is_durable_and_pool_admission_uses_it(setup):
    from volundr.domain.compute import ComputePoolPolicy

    repo, pool, conn = setup
    policy = ComputePoolPolicy(profile="small", max_machines=3, warm_min=1)
    pool.fetchval.return_value = policy.model_dump_json()
    assert await repo.policy("pool", policy) == policy
    await repo.set_policy("pool", policy)
    assert "ON CONFLICT" in conn.execute.call_args.args[0]
    # Even if a caller has a stale higher cap, database policy wins.
    conn.fetchval.side_effect = [None, policy.model_dump_json(), 0, 3]
    with pytest.raises(ComputeCapacityError):
        await repo.reserve(lease(), 100)
    conn.fetchval.side_effect = [None, policy.model_copy(update={"paused": True}).model_dump_json()]
    with pytest.raises(ComputeCapacityError, match="paused"):
        await repo.reserve(lease(), 100)
    conn.fetchval.side_effect = [None, policy.model_dump_json(), 1]
    with pytest.raises(ComputeCapacityError, match="provisioning"):
        await repo.reserve(lease(), 100)
    conn.fetchval.side_effect = [None, policy.model_dump_json(), 0, 1]
    with pytest.raises(ComputeCapacityError, match="standby"):
        await repo.reserve(lease().model_copy(update={"session_id": None}), 100)


async def test_binding_requires_ownership_and_rechecks_idle_and_admission(setup):
    from volundr.domain.compute import ComputePoolPolicy, LeaseState

    repo, pool, conn = setup
    bound = lease().model_copy(update={"state": LeaseState.READY})
    idle = bound.model_copy(update={"session_id": None, "state": LeaseState.IDLE})
    policy = ComputePoolPolicy(profile="small", max_machines=2)
    with pytest.raises(RuntimeError, match="ownership"):
        await repo.bind(bound)
    conn.fetchval.side_effect = [True, policy.model_dump_json(), idle.model_dump_json(), None]
    conn.execute.return_value = "UPDATE 1"
    async with repo.operation(bound.id):
        assert await repo.bind(bound) == bound
    conn.fetchval.side_effect = [True, policy.model_copy(update={"drain": True}).model_dump_json()]
    async with repo.operation(bound.id):
        with pytest.raises(ComputeCapacityError, match="paused"):
            await repo.bind(bound)
    conn.fetchval.side_effect = [True, policy.model_dump_json(), bound.model_dump_json()]
    async with repo.operation(bound.id):
        with pytest.raises(ComputeLeaseBusyError, match="no longer idle"):
            await repo.bind(bound)
    conn.fetchval.side_effect = [
        True,
        policy.model_dump_json(),
        idle.model_dump_json(),
        bound.model_dump_json(),
    ]
    async with repo.operation(bound.id):
        with pytest.raises(ComputeLeaseBusyError, match="already owns"):
            await repo.bind(bound)
    await repo.quarantine(idle.model_copy(update={"state": LeaseState.QUARANTINED}))
    assert "compute_leases.state = 'released'" in pool.execute.call_args.args[0]


async def test_operations_hold_a_lock_pool_connection_not_a_forge_one():
    """A start holds its operation while the guest calls back into Forge (LEX-3383).

    With one connection in each pool, the callback's session read still gets a
    connection from the Forge pool while the operation holds the lock pool's.
    """
    import asyncio
    from contextlib import asynccontextmanager

    class OneConnectionPool:
        def __init__(self):
            self.slot = asyncio.Semaphore(1)
            self.conn = AsyncMock()
            self.conn.fetchval.return_value = True

        @asynccontextmanager
        async def _acquire(self):
            async with self.slot:
                yield self.conn

        def acquire(self):
            return self._acquire()

    forge_pool, lock_pool = OneConnectionPool(), OneConnectionPool()
    repo = PostgresComputeLeaseRepository(forge_pool, operation_pool=lock_pool)

    async def callback_reads_the_session():
        async with forge_pool.acquire():
            return "read"

    async with repo.operation(uuid4()):
        assert await asyncio.wait_for(callback_reads_the_session(), timeout=1) == "read"
    assert lock_pool.conn.fetchval.await_count == 1


# The ComputeLease an older controller (the release before LEX-3383's marker) reads
# every lease with: these fields and no other (extra="forbid"), so a rollback to it
# against the same database must parse whatever this version writes.
BASE_LEASE_FIELDS = (
    "bootstrap_owner bootstrap_ref created_at error execution_plan failures "
    "host_preparation_result host_preparation_started id idle_since machine owner_id "
    "pool_id profile profile_revision provider_binding provider_fingerprint "
    "provision_deadline request_fingerprint retry_after runtime_data_started "
    "runtime_started session_bootstrap_ref session_id state stop_requested tenant_id"
).split()


def _base_lease_model():
    from pydantic import ConfigDict, create_model

    fields = {
        name: (ComputeLease.model_fields[name].annotation, ComputeLease.model_fields[name])
        for name in BASE_LEASE_FIELDS
    }
    return create_model("BaseComputeLease", __config__=ConfigDict(extra="forbid"), **fields)


async def _saved_payloads(repo, conn, *leases_and_marks):
    """The JSON payload save() writes for each lease (after its marker, if any)."""
    payloads = []
    for item, mark in leases_and_marks:
        conn.fetchval.side_effect = [True]
        conn.execute.reset_mock()
        conn.execute.return_value = "UPDATE 1"
        async with repo.operation(item.id):
            await repo.save(item)
            if mark is not None:
                await repo.set_runtime_launch_mark(item.id, mark)
        update = next(
            call.args for call in conn.execute.call_args_list if "SET state" in call.args[0]
        )
        payloads.append(update[3])
        if mark is not None:
            marked = next(
                call.args
                for call in conn.execute.call_args_list
                if "SET runtime_launch_mark" in call.args[0]
            )
            assert marked[1:] == (item.id, mark)  # its own column, never the payload
    return payloads


async def test_an_older_controller_reads_every_lease_this_version_writes(setup):
    """Rollback swaps the release over the same database with no downgrade (review r2)."""
    from volundr.adapters.outbound.vm_pod_manager import launch_mark
    from volundr.domain.compute import LeaseState

    repo, _, conn = setup
    marked, unmarked = lease(), lease()
    released = lease().model_copy(update={"state": LeaseState.RELEASED, "session_id": None})
    payloads = await _saved_payloads(
        repo,
        conn,
        (marked, launch_mark(marked.session_id, "l" * 32)),
        (unmarked, None),
        (released, None),
    )
    base = _base_lease_model()
    for payload in payloads:
        assert base.model_validate_json(payload).id is not None
    assert set(ComputeLease.model_fields) == set(BASE_LEASE_FIELDS)


async def test_the_ledger_keeps_a_launch_fingerprint_never_the_launch_id(setup):
    from volundr.adapters.outbound.vm_pod_manager import launch_mark

    repo, _, conn = setup
    item = lease()
    launch = "0123456789abcdef0123456789abcdef"
    mark = launch_mark(item.session_id, launch)
    assert launch not in mark and mark.startswith(f"{item.session_id}:")
    payload = (await _saved_payloads(repo, conn, (item, mark)))[0]
    assert launch not in payload and "launch" not in payload


async def test_a_new_session_on_the_allocation_clears_its_marker(setup):
    """save() drops the marker whenever the session changes (return_idle, bind, quarantine)."""
    repo, _, conn = setup
    item = lease()
    await _saved_payloads(repo, conn, (item, None))
    sql = next(call.args[0] for call in conn.execute.call_args_list if "SET state" in call.args[0])
    assert (
        "runtime_launch_mark = CASE WHEN session_id IS NOT DISTINCT FROM $4\n"
        "                       THEN runtime_launch_mark END"
    ) in sql
    conn.execute.reset_mock()
    await repo.quarantine(item)
    assert "runtime_launch_mark = NULL" in repo._pool.execute.call_args.args[0]


async def test_the_marker_needs_the_allocation_operation(setup):
    repo, pool, _ = setup
    with pytest.raises(RuntimeError, match="ownership"):
        await repo.set_runtime_launch_mark(uuid4(), "m")
    pool.fetchval.return_value = "s:abc"
    assert await repo.runtime_launch_mark(uuid4()) == "s:abc"
