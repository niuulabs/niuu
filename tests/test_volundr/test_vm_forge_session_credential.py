"""VM sessions (LEX-3383): the guest broker fetches its own Forge session credential.

Covers the runtime capability (``delivers_forge_session_token``) and its delegation
through ``VmPodManager`` / ``ProfiledVmRuntime``, minting at a VM-backed start, the
issuing service and route, and the guest launch program run for real against a
stub Forge.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import subprocess
import sys
import textwrap
import threading
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import jwt
import pytest

from niuu.adapters.memory_credential_store import MemoryCredentialStore
from niuu.domain.services.token_scope import FORGE_SESSION_MESSAGE_SCOPE
from niuu.forge_mcp.models import ForgeMcpGrant
from niuu.ports.session_proxy import SessionProxyTarget
from tests.support.forge_session import (
    OWNER,
    PREFIX,
    TENANT,
    DeliveringPodManager,
    bearer,
    build_forge_app,
    token_service,
)
from tests.test_adapters.test_vm_pod_manager import ReadyProvider, Repository
from volundr.adapters.outbound.forge_session_pull import (
    broker_launch_program,
    forge_session_credential_url,
    parse_state,
)
from volundr.adapters.outbound.profiled_vm_runtime import ProfiledVmRuntime
from volundr.adapters.outbound.vm_pod_manager import VmPodManager, launch_mark
from volundr.domain.compute import (
    LIVE_SLOT_STATES,
    ComputeLeaseBusyError,
    MachineBootstrap,
    SlotState,
)
from volundr.domain.models import Principal, SessionStatus
from volundr.domain.services.compute_leases import ComputeLeaseService
from volundr.domain.services.forge_session_launch import (
    ForgeSessionCredentialRefusedError,
    ForgeSessionCredentialUnavailableError,
    launch_id_of,
)
from volundr.domain.vm_runtime import ForgeSessionVmRuntime, VmRuntime


class Runtime(VmRuntime):
    """A guest runtime recording each session bootstrap's spec."""

    def __init__(self, *, delivers: bool) -> None:
        self._delivers = delivers
        self.specs = []
        self.launches: list[str | None] = []
        self.started: list[MachineBootstrap] = []
        self.entered = 0
        self.hold: asyncio.Event | None = None
        #: A real runtime talks to the guest in prepare: it yields, so an expired
        #: provisioning deadline (asyncio.timeout(0)) fires there.
        self.prepare_delay = 0.0

    @property
    def delivers_forge_session_token(self) -> bool:
        return self._delivers

    def machine_bootstrap(self, defaults):
        return defaults

    def session_bootstrap(self, session, spec, machine):
        self.specs.append(spec)
        return MachineBootstrap(commands=(("true",),))

    def bootstrap(self, session, spec, defaults):
        return self.session_bootstrap(session, spec, defaults)

    async def warm(self, lease, bootstrap):
        return None

    async def prepare(self, lease, bootstrap):
        if self.prepare_delay:
            await asyncio.sleep(self.prepare_delay)

    def for_forge_launch(self, lease, bootstrap, launch_id):
        self.launches.append(launch_id)
        return bootstrap.model_copy(update={"commands": (("launch", str(launch_id)),)})

    async def start(self, lease, bootstrap):
        self.entered += 1
        if self.hold is not None:
            await self.hold.wait()
        self.started.append(bootstrap)

    async def target(self, lease, bootstrap):
        return SessionProxyTarget("http://127.0.0.1:9000", "127.0.0.1", 9000)

    async def ready(self, lease, bootstrap):
        return True

    async def stop(self, lease, bootstrap):
        return None

    async def delete_preserved(self, session_id):
        return None

    async def close(self):
        return None


class BusyRepository(Repository):
    """Like Postgres: a second operation on a held allocation is refused, not queued."""

    @asynccontextmanager
    async def operation(self, lease_id):
        if self.locked is not None:
            raise ComputeLeaseBusyError("Allocation operation is already in progress")
        self.locked = lease_id
        try:
            yield
        finally:
            self.locked = None


def vm_manager(runtime: VmRuntime | None, repository: Repository | None = None) -> VmPodManager:
    manager = VmPodManager(
        profile="small", pool_id="pool", max_machines=1, poll_interval_seconds=0.001
    )
    if runtime is None:
        return manager
    repository = repository or Repository()
    service = ComputeLeaseService(
        repository,
        ReadyProvider(),
        pool_id="pool",
        max_machines=1,
        bootstrap=MachineBootstrap(),
        bootstrap_store=MemoryCredentialStore(),
    )
    manager.configure_compute(
        service, repository, runtime, MachineBootstrap(), pool_id="pool", max_machines=1
    )
    return manager


class TestDeliveryCapability:
    def test_a_runtime_does_not_deliver_unless_it_says_so(self) -> None:
        runtime = AsyncMock(spec=VmRuntime)
        assert VmRuntime.delivers_forge_session_token.fget(runtime) is False

    def test_manager_follows_its_runtime(self) -> None:
        assert vm_manager(None).delivers_forge_session_token is False
        assert vm_manager(Runtime(delivers=False)).delivers_forge_session_token is False
        assert vm_manager(Runtime(delivers=True)).delivers_forge_session_token is True

    def test_every_execution_runtime_must_deliver(self) -> None:
        manager = vm_manager(Runtime(delivers=True))
        manager._execution_runtimes = {"a": Runtime(delivers=True)}
        assert manager.delivers_forge_session_token is True
        manager._execution_runtimes = {"a": Runtime(delivers=True), "b": Runtime(delivers=False)}
        assert manager.delivers_forge_session_token is False

    def test_profiles_that_fetch_and_profiles_that_are_handed_theirs_do_not_mix(self) -> None:
        """One start either mints for the guest to fetch or hands it over, never both."""

        class Handed(Runtime, ForgeSessionVmRuntime):
            """A runtime Forge writes the credential into."""

        handed = Handed(delivers=True)
        mixed = ProfiledVmRuntime(default=Runtime(delivers=True), profiles={"gpu": handed})
        with pytest.raises(ValueError, match="the same way"):
            _ = mixed.fetches_forge_session_token

    def test_profiled_runtime_delivers_only_when_every_profile_does(self) -> None:
        yes, no = Runtime(delivers=True), Runtime(delivers=False)
        assert ProfiledVmRuntime(default=yes, profiles={"gpu": yes}).delivers_forge_session_token
        assert not ProfiledVmRuntime(default=yes, profiles={"gpu": no}).delivers_forge_session_token
        assert not ProfiledVmRuntime(default=no).delivers_forge_session_token


async def age_slot(manager, session, **update):
    """Make the session's slot one that has run for a day (BUSY, deadline long past)."""
    _, repository, _ = manager._configured()
    lease = await repository.active_for_session("pool", session.id)
    async with repository.operation(lease.id):
        await repository.save_slot(
            lease.binding.model_copy(
                update={
                    "state": SlotState.BUSY,
                    "start_deadline": datetime.now(UTC) - timedelta(days=1),
                    **update,
                }
            )
        )
    return repository, lease.binding.id


class TestVmStartMints:
    async def _start(self, runtime: Runtime, grants: list[str] | None = None):
        forge = build_forge_app(pod_manager=vm_manager(runtime))
        session = await forge.session()
        if grants is not None:
            stored = await forge.sessions.get(session.id)
            await forge.sessions.update(
                stored.model_copy(update={"workload_config": {"forge_mcp": {"grants": grants}}}),
                opens_launch=True,
            )
        await forge.session_service.start_session(session.id)
        task = forge.session_service._provisioning_tasks.get(session.id)
        if task is not None:
            await task
        return forge, session

    async def test_a_delivering_vm_runtime_gets_the_launch_credential(self) -> None:
        runtime = Runtime(delivers=True)
        forge, session = await self._start(runtime, ["message"])
        credential = runtime.specs[-1].forge_session
        assert credential is not None
        assert credential.grants == (ForgeMcpGrant.MESSAGE,)
        claims = forge.tokens.verify(credential.token)
        assert claims.session_id == str(session.id)
        assert FORGE_SESSION_MESSAGE_SCOPE in claims.scopes

    async def test_no_grants_mints_a_credential_with_none(self) -> None:
        runtime = Runtime(delivers=True)
        await self._start(runtime)
        assert runtime.specs[-1].forge_session.grants == ()

    async def test_a_runtime_that_cannot_deliver_gets_nothing(self) -> None:
        runtime = Runtime(delivers=False)
        await self._start(runtime, ["message"])
        assert runtime.specs[-1].forge_session is None

    async def test_each_start_tells_the_runtime_its_launch_unpersisted(self) -> None:
        runtime = Runtime(delivers=True)
        forge, session = await self._start(runtime)
        launch = runtime.specs[-1].forge_session.launch_id
        assert runtime.launches == [launch]
        # The runtime starts with this launch; the persisted bootstrap never has it.
        assert runtime.started[-1].commands == (("launch", launch),)
        service, repository, _ = forge.pod_manager._configured()
        lease = await repository.active_for_session("pool", session.id)
        assert (await service.bootstrap_for(lease)).commands == (("true",),)

    async def test_a_restart_with_the_lease_still_active_carries_the_new_launch(self) -> None:
        runtime = Runtime(delivers=True)
        forge, session = await self._start(runtime)
        first = runtime.launches[-1]
        await forge.set_status(session.id, SessionStatus.STOPPED)
        await forge.session_service.start_session(session.id)
        task = forge.session_service._provisioning_tasks.get(session.id)
        if task is not None:
            await task
        second = runtime.launches[-1]
        assert second != first
        assert second == launch_id_of((await forge.sessions.get(session.id)).workload_config)

    async def test_tokens_off_passes_no_launch(self) -> None:
        runtime = Runtime(delivers=True)
        forge = build_forge_app(pod_manager=vm_manager(runtime), tokens=False)
        session = await forge.session()
        await forge.session_service.start_session(session.id)
        task = forge.session_service._provisioning_tasks.get(session.id)
        if task is not None:
            await task
        assert runtime.launches == [None]
        # Recovering the same start makes no Forge call either.
        stored = await forge.sessions.get(session.id)
        assert launch_id_of(stored.workload_config) is not None
        assert forge.pod_manager._recovery_launch(stored) is None

    async def test_recovery_replays_the_sessions_current_launch(self) -> None:
        runtime = Runtime(delivers=True)
        forge, session = await self._start(runtime)
        stored = await forge.sessions.get(session.id)
        manager = forge.pod_manager
        assert manager._recovery_launch(stored) == launch_id_of(stored.workload_config)
        assert vm_manager(Runtime(delivers=False))._recovery_launch(stored) is None
        # A launch an earlier Forge started records no decision: recovery fetches nothing.
        config = dict(stored.workload_config)
        config["forge_mcp"] = {
            k: v for k, v in config["forge_mcp"].items() if k != "launch_credential"
        }
        earlier = stored.model_copy(update={"workload_config": config})
        assert manager._recovery_launch(earlier) is None

    async def test_the_launch_records_whether_it_gets_a_credential(self) -> None:
        forge = build_forge_app()
        owned, ownerless = await forge.session(), await forge.session(name="nobody", owner="")
        for session in (owned, ownerless):
            await forge.session_service.start_session(session.id)
            task = forge.session_service._provisioning_tasks.get(session.id)
            if task is not None:
                await task
        stored = [await forge.sessions.get(s.id) for s in (owned, ownerless)]
        assert [s.workload_config["forge_mcp"]["launch_credential"] for s in stored] == [
            True,
            False,
        ]

    async def test_an_interrupted_restart_is_recovered_not_reported_running(self) -> None:
        """Forge stops after the restart persisted its launch, before the runtime started."""
        runtime = Runtime(delivers=True)
        forge, session = await self._start(runtime)
        manager = forge.pod_manager
        runtime.hold = asyncio.Event()
        await forge.set_status(session.id, SessionStatus.STOPPED)
        await forge.session_service.start_session(session.id)
        restart = forge.session_service._provisioning_tasks[session.id]
        for _ in range(500):
            if runtime.entered == 2:
                break
            await asyncio.sleep(0.001)
        assert runtime.entered == 2
        restart.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await restart
        stored = await forge.sessions.get(session.id)
        new_launch = launch_id_of(stored.workload_config)

        assert await manager.status(stored) is SessionStatus.PROVISIONING
        recovery = next(iter(manager._recoveries.values()))
        runtime.hold.set()
        await recovery
        assert runtime.launches[-1] == new_launch
        assert await manager.status(stored) is SessionStatus.RUNNING

    async def test_a_restart_interrupted_before_the_lease_reopens_is_recovered(self) -> None:
        """Forge stops right after start_session() persisted the new launch (review r1, r2).

        The lease has run for a day (deadline long past) and is still marked started,
        for the previous launch: status() recovers it for the current launch with a
        fresh deadline, never reports the old broker RUNNING, never FAILs it.
        """
        runtime = Runtime(delivers=True)
        runtime.prepare_delay = 0.01
        forge, session = await self._start(runtime)
        manager = forge.pod_manager
        first_launch = runtime.launches[-1]
        # The first start is over: its readiness poll would recover the new launch first.
        while (await forge.sessions.get(session.id)).status is not SessionStatus.RUNNING:
            await asyncio.sleep(0.001)
        repository, slot_id = await age_slot(manager, session)
        await forge.set_status(session.id, SessionStatus.STOPPED)
        await forge.session_service.start_session(session.id)
        restart = forge.session_service._provisioning_tasks[session.id]
        restart.cancel()  # before it reaches the pod manager
        with contextlib.suppress(asyncio.CancelledError):
            await restart
        stored = await forge.sessions.get(session.id)
        new_launch = launch_id_of(stored.workload_config)
        assert new_launch != first_launch and runtime.launches == [first_launch]

        assert await manager.status(stored) is SessionStatus.PROVISIONING
        await next(iter(manager._recoveries.values()))
        slot = await repository.get_slot(slot_id)
        assert slot.state is not SlotState.FAILED, slot.error
        assert runtime.launches[-1] == new_launch
        assert await manager.status(stored) is SessionStatus.RUNNING

    async def test_a_reopened_lease_is_recovered_for_the_stored_launch_not_a_snapshot(
        self,
    ) -> None:
        """The restart reopened the lease, then died; a poller holds the old snapshot (r2 1b)."""
        runtime = Runtime(delivers=True)
        forge, session = await self._start(runtime)
        manager = forge.pod_manager
        before_restart = await forge.sessions.get(session.id)
        runtime.hold = asyncio.Event()
        await forge.set_status(session.id, SessionStatus.STOPPED)
        await forge.session_service.start_session(session.id)
        restart = forge.session_service._provisioning_tasks[session.id]
        for _ in range(500):
            if runtime.entered == 2:  # reopened, its runtime start under way
                break
            await asyncio.sleep(0.001)
        assert runtime.entered == 2
        restart.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await restart
        runtime.hold = None
        new_launch = await current_launch(forge, session)

        assert await manager.status(before_restart) is SessionStatus.PROVISIONING
        await next(iter(manager._recoveries.values()))
        assert runtime.launches[-1] == new_launch  # never the superseded launch
        assert launch_id_of(before_restart.workload_config) not in runtime.launches[1:]
        assert await manager.status(before_restart) is SessionStatus.RUNNING

    async def test_a_recycled_allocation_is_never_recovered_with_another_sessions_launch(
        self,
    ) -> None:
        """A's lease was stopped and recycled to B between lookup and reconcile (r2 1a)."""
        runtime = Runtime(delivers=True)
        forge, session = await self._start(runtime)
        manager = forge.pod_manager
        service, repository, _ = manager._configured()
        lease = await repository.active_for_session("pool", session.id)
        other = await forge.session("B")
        async with repository.operation(lease.id):
            await repository.save_slot(
                lease.binding.model_copy(update={"state": SlotState.RELEASED})
            )
            await repository.bind(
                lease.allocation,
                lease.binding.model_copy(
                    update={"id": uuid4(), "session_id": other.id, "runtime_started": False}
                ),
            )
        starts = len(runtime.started)

        async def lookup(_pool_id, _session_id):
            return lease  # A's lookup ran just before the allocation was recycled

        repository.active_for_session = lookup  # reconcile() then reads it as B's
        stale_a = await forge.sessions.get(session.id)
        stale_a = stale_a.model_copy(update={"status": SessionStatus.RUNNING})
        assert await manager.status(stale_a) is SessionStatus.STOPPED
        assert manager._recoveries == {}
        # And under the lock: a recovery queued for A finds B's allocation and leaves it.
        await manager._recover_launch(lease.id, lease.binding.id)
        assert len(runtime.started) == starts

    async def test_a_lease_started_before_launch_markers_stays_running(self) -> None:
        """Upgrade of a live Forge: a started lease with no marker is the current launch (1d)."""
        runtime = Runtime(delivers=True)
        runtime.prepare_delay = 0.01
        forge, session = await self._start(runtime)
        manager = forge.pod_manager
        repository, slot_id = await age_slot(manager, session)
        repository.launch_marks.pop(slot_id)  # as a lease an earlier Forge started
        starts = len(runtime.started)
        stored = await forge.sessions.get(session.id)

        assert await manager.status(stored) is SessionStatus.RUNNING
        await asyncio.gather(*manager._recoveries.values())
        assert len(runtime.started) == starts
        slot = await repository.get_slot(slot_id)
        assert slot.state is SlotState.BUSY and slot.error is None
        assert repository.launch_marks[slot_id] == launch_mark(
            session.id, launch_id_of(stored.workload_config)
        )
        assert await manager.status(stored) is SessionStatus.RUNNING
        assert manager._recoveries == {} and len(runtime.started) == starts

    async def test_the_ledger_and_snapshot_never_hold_the_launch_id(self) -> None:
        """Only a fingerprint is kept, and a recycled allocation carries none (r2 item 3)."""
        from volundr.domain.compute import ComputePoolPolicy
        from volundr.domain.services.compute_pool import ComputePoolService

        runtime = Runtime(delivers=True)
        forge, session = await self._start(runtime)
        manager = forge.pod_manager
        service, repository, _ = manager._configured()
        launch = await current_launch(forge, session)
        lease = await repository.active_for_session("pool", session.id)
        pool = ComputePoolService(
            repository,
            service,
            ReadyProvider(),
            runtime,
            pool_id="pool",
            defaults=ComputePoolPolicy(profile="small", max_machines=1),
            bootstrap=MachineBootstrap(),
        )

        snapshot = json.dumps(await pool.snapshot(), default=str)
        assert launch not in snapshot
        assert launch not in lease.model_dump_json()
        assert repository.launch_marks[lease.binding.id] == launch_mark(session.id, launch)
        assert launch not in repository.launch_marks[lease.binding.id]

        # The next session on the machine has a slot binding of its own, with no marker.
        other = await forge.session("B")
        async with repository.operation(lease.id):
            await repository.save_slot(
                lease.binding.model_copy(update={"state": SlotState.RELEASED})
            )
            bound = await repository.bind(
                lease.allocation,
                lease.binding.model_copy(update={"id": uuid4(), "session_id": other.id}),
            )
        assert await repository.runtime_launch_mark(bound.binding.id) is None

    async def test_a_status_poll_during_a_restart_never_fails_the_restart(self) -> None:
        """A poll while start_session() awaits its broadcaster (r2 1e).

        The poll's recovery holds the allocation while the ordinary start reaches it:
        the start waits for the allocation instead of failing the session.
        """
        runtime = Runtime(delivers=True)
        release_broadcast = asyncio.Event()
        broadcasting = asyncio.Event()

        class SlowBroadcaster:
            async def publish_session_created(self, session):
                return None

            async def publish_session_updated(self, session):
                if session.status is SessionStatus.STARTING and runtime.started:
                    broadcasting.set()
                    await release_broadcast.wait()

            def __getattr__(self, name):
                async def ignore(*_args, **_kwargs):
                    return None

                return ignore

        forge = build_forge_app(
            pod_manager=vm_manager(runtime, BusyRepository()), broadcaster=SlowBroadcaster()
        )
        session = await forge.session()
        await forge.session_service.start_session(session.id)
        await forge.session_service._provisioning_tasks[session.id]
        manager = forge.pod_manager
        _, repository, _ = manager._configured()
        await forge.set_status(session.id, SessionStatus.STOPPED)

        start = asyncio.create_task(forge.session_service.start_session(session.id))
        await broadcasting.wait()
        runtime.hold = asyncio.Event()
        polled = await manager.status(await forge.sessions.get(session.id))
        assert polled is SessionStatus.PROVISIONING
        recovery = next(iter(manager._recoveries.values()))
        for _ in range(500):  # the recovery holds the allocation, starting the runtime
            if repository.locked is not None and runtime.entered == 2:
                break
            await asyncio.sleep(0.001)
        release_broadcast.set()
        await start
        provisioning = forge.session_service._provisioning_tasks[session.id]
        await asyncio.sleep(0.05)  # the ordinary start meets the held allocation
        runtime.hold.set()
        await recovery
        await provisioning

        final = await forge.sessions.get(session.id)
        assert final.status is not SessionStatus.FAILED, final.error
        lease = await repository.active_for_session("pool", session.id)
        assert lease is not None and lease.binding.state in LIVE_SLOT_STATES
        assert await manager.status(final) is SessionStatus.RUNNING

    async def test_a_status_check_holding_a_pre_restart_snapshot_recovers_nothing(
        self,
    ) -> None:
        """A snapshot from before a restart must not pull the runtime back (review r2, live)."""
        runtime = Runtime(delivers=True)
        forge, session = await self._start(runtime)
        manager = forge.pod_manager
        before_restart = await forge.sessions.get(session.id)
        await forge.set_status(session.id, SessionStatus.STOPPED)
        await forge.session_service.start_session(session.id)
        await forge.session_service._provisioning_tasks[session.id]
        launches = list(runtime.launches)
        current = await current_launch(forge, session)
        assert launches[-1] == current != launch_id_of(before_restart.workload_config)

        assert await manager.status(before_restart) is SessionStatus.RUNNING
        assert manager._recoveries == {}
        assert runtime.launches == launches

    async def test_reopening_a_long_running_lease_gets_a_fresh_deadline(self) -> None:
        """A BUSY lease's provisioning deadline has long passed (review r1)."""
        runtime = Runtime(delivers=True)
        forge, session = await self._start(runtime)
        manager = forge.pod_manager
        repository, slot_id = await age_slot(manager, session)
        await forge.set_status(session.id, SessionStatus.STOPPED)

        await forge.session_service.start_session(session.id)
        await forge.session_service._provisioning_tasks[session.id]

        stored = await forge.sessions.get(session.id)
        assert stored.status is not SessionStatus.FAILED and stored.error is None, stored.error
        assert runtime.launches[-1] == launch_id_of(stored.workload_config)
        assert len(runtime.started) == 2
        assert await manager.status(stored) is SessionStatus.RUNNING
        reopened = await repository.get_slot(slot_id)
        assert reopened.start_deadline > datetime.now(UTC)

    async def test_a_launch_its_machine_lost_is_started_again_for_the_current_launch(self) -> None:
        """A machine restart: the replay names the session's launch, so its guest can fetch."""
        runtime = Runtime(delivers=True)
        forge, session = await self._start(runtime)
        manager = forge.pod_manager
        stored = await forge.sessions.get(session.id)
        assert await manager.status(stored) is SessionStatus.RUNNING
        lost = True

        async def ready(_lease, _bootstrap):
            return not lost

        async def launch_lost(_lease, _bootstrap):
            return lost

        runtime.ready, runtime.launch_lost = ready, launch_lost
        assert await manager.status(stored) is SessionStatus.PROVISIONING
        lost = False
        await asyncio.gather(*manager._recoveries.values())
        launch = launch_id_of(stored.workload_config)
        assert runtime.launches == [launch, launch]
        assert await manager.status(stored) is SessionStatus.RUNNING

    def test_a_runtime_that_does_not_deliver_takes_no_launch(self) -> None:
        runtime = AsyncMock(spec=VmRuntime)
        bootstrap = MachineBootstrap()
        assert VmRuntime.for_forge_launch(runtime, None, bootstrap, None) is bootstrap
        with pytest.raises(NotImplementedError):
            VmRuntime.for_forge_launch(runtime, None, bootstrap, "a" * 32)

    def test_profiled_runtime_routes_the_launch_by_profile(self) -> None:
        default, gpu = Runtime(delivers=True), Runtime(delivers=True)
        profiled = ProfiledVmRuntime(default=default, profiles={"gpu": gpu})
        lease = type("Lease", (), {"profile": "gpu"})()
        profiled.for_forge_launch(lease, MachineBootstrap(), "l")
        assert gpu.launches == ["l"] and default.launches == []


def _scoped(token_use: str = "", scopes: tuple[str, ...] = ()) -> Principal:
    return Principal(
        user_id=OWNER,
        email="",
        tenant_id=TENANT,
        roles=["volundr:developer"],
        token_use=token_use,
        scopes=scopes,
    )


async def current_launch(forge, session) -> str:
    return launch_id_of((await forge.sessions.get(session.id)).workload_config)


async def issue(forge, session, principal=None, *, launch=None, accepts=True):
    return await forge.session_service.issue_forge_session_credential(
        session.id,
        principal,
        launch_id=launch or await current_launch(forge, session),
        broker_accepts_token=accepts,
    )


class TestIssueService:
    async def _started(self, grants: list[str] | None = None, **kwargs):
        forge = build_forge_app(**kwargs)
        session = await forge.session()
        if grants is not None:
            stored = await forge.sessions.get(session.id)
            await forge.sessions.update(
                stored.model_copy(update={"workload_config": {"forge_mcp": {"grants": grants}}}),
                opens_launch=True,
            )
        await forge.start(session)
        return forge, session

    async def test_issues_the_current_launch_with_its_grants(self, caplog) -> None:
        forge, session = await self._started(["message"])
        launch = forge.pod_manager.start_calls[-1][1].forge_session.launch_id
        with caplog.at_level(logging.DEBUG):
            issued = await issue(forge, session, launch=launch)
        assert issued.launch_id == launch and issued.grants == (ForgeMcpGrant.MESSAGE,)
        assert forge.tokens.verify(issued.token).launch_id == launch
        assert issued.token not in caplog.text
        assert "grants: message" in caplog.text

    async def test_no_grants_issues_none(self) -> None:
        forge, session = await self._started()
        assert (await issue(forge, session)).grants == ()

    async def test_grants_changed_after_start_wait_for_the_next_start(self) -> None:
        """A reissue carries the launch's snapshot, never the row's pending grants."""
        from tests.test_volundr.test_forge_mcp_grants import InMemoryAudit

        forge, session = await self._started(audit_repository=InMemoryAudit())
        await forge.session_service.set_forge_mcp_grants(session.id, ["message", "lifecycle"], None)
        assert (await issue(forge, session)).grants == ()
        await forge.set_status(session.id, SessionStatus.STOPPED)
        await forge.start(session)
        reissued = await issue(forge, session)
        assert set(reissued.grants) == {ForgeMcpGrant.MESSAGE, ForgeMcpGrant.LIFECYCLE}

    async def test_a_replayed_launch_after_a_restart_gets_nothing(self) -> None:
        forge, session = await self._started(["message"])
        first = await current_launch(forge, session)
        await forge.set_status(session.id, SessionStatus.STOPPED)
        await forge.start(session)
        with pytest.raises(ForgeSessionCredentialUnavailableError, match="not the session's"):
            await issue(forge, session, launch=first)

    async def test_a_launch_started_before_the_snapshot_must_restart(self) -> None:
        forge, session = await self._started(["message"])
        stored = await forge.sessions.get(session.id)
        config = dict(stored.workload_config)
        config["forge_mcp"] = {
            key: value for key, value in config["forge_mcp"].items() if key != "launch_grants"
        }
        await forge.sessions.update(
            stored.model_copy(update={"workload_config": config}), opens_launch=True
        )
        with pytest.raises(
            ForgeSessionCredentialUnavailableError, match="stop and start the session"
        ):
            await issue(forge, session)

    async def test_an_older_broker_gets_nothing_and_one_warning(self, caplog) -> None:
        forge, session = await self._started(["message"])
        with caplog.at_level(logging.WARNING):
            issued = await issue(forge, session, accepts=False)
        assert issued is None
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "upgrade Skuld on the node to apply grants" in warnings[0].getMessage()

    @pytest.mark.parametrize(
        "principal",
        [
            _scoped("forge_session"),
            _scoped("valkyrie_build"),
            # A scoped PAT carries scopes but no token_use.
            _scoped(scopes=("forge:session:create",)),
        ],
    )
    async def test_a_scoped_credential_is_refused(self, principal) -> None:
        forge, session = await self._started()
        with pytest.raises(ForgeSessionCredentialRefusedError):
            await issue(forge, session, principal)

    @pytest.mark.parametrize("state", [SessionStatus.STOPPED, SessionStatus.ARCHIVED])
    async def test_a_stopped_session_gets_none(self, state) -> None:
        forge, session = await self._started()
        await forge.set_status(session.id, state)
        with pytest.raises(ForgeSessionCredentialUnavailableError, match=state.value):
            await issue(forge, session)

    async def test_never_started_has_no_launch(self) -> None:
        forge = build_forge_app()
        session = await forge.session()
        with pytest.raises(ForgeSessionCredentialUnavailableError, match="no current launch"):
            await issue(forge, session, launch="a" * 32)

    async def test_tokens_off_means_no_credential_of_its_own(self, caplog) -> None:
        forge = build_forge_app(tokens=False)
        session = await forge.session()
        await forge.session_service.start_session(session.id)
        task = forge.session_service._provisioning_tasks.get(session.id)
        if task is not None:
            await task
        with caplog.at_level(logging.INFO):
            assert await issue(forge, session) is None
        assert "session_tokens.enabled is false" in caplog.text

    async def test_a_launch_started_without_a_credential_never_gets_one(self, caplog) -> None:
        """Tokens re-enabled after the start: that launch still gets none (review r1)."""
        forge = build_forge_app(tokens=False)
        session = await forge.session()
        await forge.session_service.start_session(session.id)
        task = forge.session_service._provisioning_tasks.get(session.id)
        if task is not None:
            await task
        stored = await forge.sessions.get(session.id)
        assert stored.workload_config["forge_mcp"]["launch_credential"] is False
        # A later Forge process has session tokens on.
        tokens = token_service()
        minted = []
        original_mint = tokens.mint
        tokens.mint = lambda **kwargs: minted.append(kwargs) or original_mint(**kwargs)
        forge.session_service._forge_session_tokens = tokens

        with caplog.at_level(logging.INFO):
            assert await issue(forge, session) is None
        assert minted == []
        assert "started without a Forge credential of its own" in caplog.text
        # The next start applies the current setting.
        await forge.set_status(session.id, SessionStatus.STOPPED)
        await forge.session_service.start_session(session.id)
        await forge.session_service._provisioning_tasks[session.id]
        assert (await issue(forge, session)) is not None and len(minted) == 2

    async def test_a_manager_that_does_not_deliver(self) -> None:
        forge = build_forge_app(pod_manager=vm_manager(Runtime(delivers=False)))
        session = await forge.session()
        with pytest.raises(ForgeSessionCredentialUnavailableError, match="pod manager"):
            await issue(forge, session, launch="a" * 32)

    async def test_restart_revokes_the_issued_token(self) -> None:
        forge, session = await self._started(["message"])
        issued = await issue(forge, session)
        status = forge.client.get(f"{PREFIX}/sessions/{session.id}", headers=bearer(issued.token))
        assert status.status_code == 200
        await forge.set_status(session.id, SessionStatus.STOPPED)
        await forge.start(session)
        stale = forge.client.get(f"{PREFIX}/sessions/{session.id}", headers=bearer(issued.token))
        assert stale.status_code == 401


def _unverified_jwt(claims: dict) -> str:
    """A bearer as a scoped caller presents it; allow-all identity never verifies it."""
    return jwt.encode({"sub": OWNER, **claims}, "synthetic-signing-key-0123456789abcdef", "HS256")


class TestIssueRoute:
    def _path(self, session_id) -> str:
        return f"{PREFIX}/sessions/{session_id}/forge-session-credential"

    async def _body(self, forge, session, accepts=True) -> dict:
        return {"launch_id": await current_launch(forge, session), "broker_accepts_token": accepts}

    async def test_returns_the_credential_uncached(self, caplog) -> None:
        forge = build_forge_app()
        session = await forge.session()
        await forge.start(session, workload_config={"forge_mcp": {"grants": ["message"]}})
        with caplog.at_level(logging.DEBUG):
            response = forge.client.post(
                self._path(session.id), json=await self._body(forge, session)
            )
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        body = response.json()
        assert body["grants"] == ["message"]
        assert forge.tokens.verify(body["token"]).session_id == str(session.id)
        assert body["token"] not in caplog.text
        # The issued credential is accepted by Forge.
        other = await forge.session(name="peer")
        peer = forge.client.get(f"{PREFIX}/sessions/{other.id}", headers=bearer(body["token"]))
        assert peer.status_code == 200

    async def test_older_broker_is_204(self) -> None:
        forge = build_forge_app()
        session = await forge.session()
        await forge.start(session)
        response = forge.client.post(
            self._path(session.id), json=await self._body(forge, session, accepts=False)
        )
        assert response.status_code == 204 and response.content == b""
        assert response.headers["cache-control"] == "no-store"

    async def test_a_session_credential_cannot_fetch_one(self) -> None:
        forge = build_forge_app()
        session = await forge.session()
        own = await forge.start(session)
        response = forge.client.post(
            self._path(session.id),
            json=await self._body(forge, session),
            headers=bearer(own.token),
        )
        assert response.status_code == 403

    @pytest.mark.parametrize(
        "claims",
        [
            {"token_use": "valkyrie_build", "scopes": ["forge:session:create"]},
            {"type": "pat", "scope": "forge:session:create"},
        ],
    )
    async def test_scoped_bearers_are_refused_in_allow_all_mode(self, claims) -> None:
        forge = build_forge_app()
        session = await forge.session()
        await forge.start(session)
        token = _unverified_jwt(claims)
        carriers = ((bearer(token), None), ({}, {"token": token}), ({}, {"access_token": token}))
        for headers, params in carriers:
            response = forge.client.post(
                self._path(session.id),
                json=await self._body(forge, session),
                headers=headers,
                params=params,
            )
            assert response.status_code == 403
            assert "scoped credential" in response.json()["detail"]
        # Anonymous local operator access (allow-all) still gets it.
        anonymous = forge.client.post(self._path(session.id), json=await self._body(forge, session))
        assert anonymous.status_code == 200

    async def test_a_previous_launch_is_409(self) -> None:
        forge = build_forge_app()
        session = await forge.session()
        await forge.start(session)
        previous = await self._body(forge, session)
        await forge.set_status(session.id, SessionStatus.STOPPED)
        await forge.start(session)
        replayed = forge.client.post(self._path(session.id), json=previous)
        assert replayed.status_code == 409 and "not the session's" in replayed.json()["detail"]
        assert "token" not in replayed.json()

    async def test_unknown_session_and_stopped_session(self) -> None:
        forge = build_forge_app()
        body = {"launch_id": "a" * 32, "broker_accepts_token": True}
        missing = forge.client.post(self._path(uuid4()), json=body)
        assert missing.status_code == 404
        session = await forge.session()
        await forge.start(session)
        await forge.set_status(session.id, SessionStatus.STOPPED)
        stopped = forge.client.post(self._path(session.id), json=await self._body(forge, session))
        assert stopped.status_code == 409 and "stopped" in stopped.json()["detail"]

    async def test_the_body_is_required(self) -> None:
        forge = build_forge_app()
        session = await forge.session()
        assert forge.client.post(self._path(session.id), json={}).status_code == 422
        no_launch = {"broker_accepts_token": True}
        assert forge.client.post(self._path(session.id), json=no_launch).status_code == 422

    def test_route_is_not_in_the_api_schema(self) -> None:
        forge = build_forge_app(pod_manager=DeliveringPodManager())
        assert "forge-session-credential" not in json.dumps(forge.app.openapi())


# -- The guest launch program, run for real ------------------------------------

REPO_SRC = Path(__file__).resolve().parents[2] / "src"
FAKE_MAIN = textwrap.dedent(
    """
    import json, os, subprocess, sys
    token = os.environ.get("SKULD__FORGE_MCP__TOKEN")
    try:
        from skuld.config import SkuldSettings
        settings = SkuldSettings()
        port, mcp_enabled = settings.port, settings.forge_mcp.enabled
    except (ImportError, AttributeError):
        port = mcp_enabled = None
    # An agent Skuld spawns: an ordinary Python in the workspace, local packages work.
    agent = subprocess.run(
        [sys.executable, "-m", "localpkg"], cwd=os.getcwd(), capture_output=True, text=True
    )
    json.dump(
        {
            "module": sys.argv[0].endswith("__main__.py"),
            "token_matches": token == os.environ.get("EXPECTED_TOKEN"),
            "has_token": token is not None,
            "other_token_spellings": sorted(
                n for n in os.environ
                if n.upper() == "SKULD__FORGE_MCP__TOKEN" and n != "SKULD__FORGE_MCP__TOKEN"
            ),
            "grants": os.environ.get("SKULD__FORGE_MCP__GRANTS"),
            "shadowed": "shadow" in sys.modules,
            "in_workspace": os.getcwd() == os.environ["EXPECTED_WORKSPACE"],
            "safe_path_flag": bool(sys.flags.safe_path),
            "pythonsafepath_env": os.environ.get("PYTHONSAFEPATH"),
            "pythonpath": os.environ.get("PYTHONPATH"),
            "agent_local_import": agent.stdout.strip() == "local-ok",
            "settings_port": port,
            "settings_forge_mcp_enabled": mcp_enabled,
            "niuu_config_env": os.environ.get("NIUU_CONFIG"),
        },
        open(os.environ["RESULT_FILE"], "w"),
    )
    """
)
FAKE_SETTINGS = (
    "import os\n"
    "class SkuldSettings:\n"
    "    def __init__(self):\n"
    "        self.external_api_token = os.environ.get('SKULD__EXTERNAL_API_TOKEN', '')\n"
)
NEW_CONFIG = (
    "class ForgeMcpConfig:\n    model_fields = {'token': None, 'grants': None}\n" + FAKE_SETTINGS
)
OLD_CONFIG = "class ForgeMcpConfig:\n    model_fields = {'enabled': None}\n" + FAKE_SETTINGS
BROKEN_SETTINGS = (
    "class ForgeMcpConfig:\n    model_fields = {'token': None}\n"
    "class SkuldSettings:\n    def __init__(self):\n        raise ValueError('bad yaml')\n"
)
#: The real skuld package (config, the capability, SkuldSettings) with a fake __main__.
REAL_CONFIG = "real"
LAUNCH_ID = "a" * 32
#: What a checkout may plant to be imported by the launcher or Skuld.
SHADOWS = {"skuld/__init__.py": "import shadow\n", "shadow.py": ""}


class StubForge:
    """A one-route Forge recording each request, answering from a script of replies."""

    def __init__(self, *replies: tuple[int, dict | bytes | None, dict | None]) -> None:
        self.requests: list[dict] = []
        self.replies = list(replies)
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers["Content-Length"])
                stub.requests.append(
                    {
                        "path": self.path,
                        "body": json.loads(self.rfile.read(length)),
                        "auth": self.headers.get("Authorization"),
                    }
                )
                status, body, headers = (
                    stub.replies.pop(0) if len(stub.replies) > 1 else stub.replies[0]
                )
                if isinstance(body, bytes):
                    payload = body
                else:
                    payload = json.dumps(body).encode() if body is not None else b""
                self.send_response(status)
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                if payload:
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                return None

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _write(root: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(content)


def run_program(
    tmp_path: Path,
    forge: StubForge,
    *,
    config: str | None,
    capability: bool = True,
    env=None,
    timeout_seconds: float = 5,
    pythonpath_extra: tuple[str, ...] = (),
):
    """Run the program as launch.sh does: ``python -P -c`` from the session dir."""
    root = tmp_path / "site"
    _write(root, {"skuld/__main__.py": FAKE_MAIN})
    if config == REAL_CONFIG:
        # Fake __main__ first, then the real package for skuld.config and its imports.
        _write(root, {"skuld/__init__.py": f"__path__.append({str(REPO_SRC / 'skuld')!r})\n"})
    else:
        _write(root, {"skuld/__init__.py": "", "skuld/transports/__init__.py": ""})
        if config is not None:
            _write(root, {"skuld/config.py": config})
        # An older Skuld has session_env (and forge_mcp.token), just not the capability.
        declared = "FORGE_SESSION_CREDENTIAL_ISOLATION = 1\n" if capability else ""
        _write(root, {"skuld/transports/session_env.py": declared})
    # The session dir the launcher runs in, and the checkout Skuld runs in: both
    # plant modules that must never be imported by the launcher or Skuld.
    base = tmp_path / "session"
    workspace = base / "workspace"
    _write(base, SHADOWS)
    _write(
        workspace,
        {**SHADOWS, "localpkg/__init__.py": "", "localpkg/__main__.py": "print('local-ok')\n"},
    )
    session_id = uuid4()
    state = base / "forge-credential.state"
    program = broker_launch_program(
        forge_url=forge.url,
        session_id=session_id,
        launch_id=LAUNCH_ID,
        state_path=str(state),
        workspace=str(workspace),
        timeout_seconds=timeout_seconds,
        retry_interval_seconds=0.05,
    )
    result = tmp_path / "result.json"
    environment = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": os.pathsep.join([*pythonpath_extra, str(root), str(REPO_SRC)]),
        "RESULT_FILE": str(result),
        "EXPECTED_TOKEN": "synthetic-issued-value",
        "EXPECTED_WORKSPACE": str(workspace),
        # A stale credential in the env file must never survive into Skuld.
        "SKULD__FORGE_MCP__TOKEN": "stale-value",
        "SKULD__FORGE_MCP__GRANTS": "lifecycle",
        # Proxies are ignored: the request goes straight to Forge.
        "http_proxy": "http://127.0.0.1:9",
        "HTTP_PROXY": "http://127.0.0.1:9",
        **(env or {}),
    }
    completed = subprocess.run(
        [sys.executable, "-P", "-c", program],
        env=environment,
        cwd=base,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    outcome = json.loads(result.read_text()) if result.exists() else None
    line = state.read_text() if state.exists() else ""
    return session_id, program, completed, outcome, line


@pytest.fixture
def stub():
    servers: list[StubForge] = []

    def make(*replies) -> StubForge:
        server = StubForge(*replies)
        servers.append(server)
        return server

    yield make
    for server in servers:
        server.close()


class TestLaunchProgram:
    ISSUED = {
        "token": "synthetic-issued-value",
        "grants": ["message"],
        "launch_id": LAUNCH_ID,
        "expires_at": 1,
    }

    def test_hands_the_credential_to_skuld_in_its_env_only(self, tmp_path, stub) -> None:
        forge = stub((200, self.ISSUED, None))
        session_id, program, completed, outcome, line = run_program(
            tmp_path, forge, config=NEW_CONFIG
        )
        assert completed.returncode == 0, completed.stderr
        assert outcome == {
            "module": True,
            "token_matches": True,
            "has_token": True,
            "other_token_spellings": [],
            "grants": "message",
            "shadowed": False,
            "in_workspace": True,
            "safe_path_flag": True,
            "pythonsafepath_env": None,
            "pythonpath": os.pathsep.join([str(tmp_path / "site"), str(REPO_SRC)]),
            "agent_local_import": True,
            "settings_port": None,
            "settings_forge_mcp_enabled": None,
            "niuu_config_env": None,
        }
        assert forge.requests == [
            {
                "path": f"/api/v1/forge/sessions/{session_id}/forge-session-credential",
                "body": {"launch_id": LAUNCH_ID, "broker_accepts_token": True},
                "auth": None,
            }
        ]
        assert parse_state(line) == ("ok", LAUNCH_ID, "message")
        assert "session credential received (grants: message)" in completed.stderr
        for text in (completed.stderr, completed.stdout, program, line):
            assert "synthetic-issued-value" not in text
        state = tmp_path / "session/forge-credential.state"
        assert oct(state.stat().st_mode & 0o777) == "0o600"

    @pytest.mark.parametrize("entries", [(".",), ("",), (".", "", "workspace")])
    def test_a_relative_or_empty_pythonpath_never_imports_the_checkout(
        self, tmp_path, stub, entries
    ) -> None:
        """Neither the launcher nor Skuld imports from the checkout; agents still can."""
        forge = stub((200, self.ISSUED, None))
        *_, completed, outcome, line = run_program(
            tmp_path, forge, config=NEW_CONFIG, pythonpath_extra=entries
        )
        assert completed.returncode == 0, completed.stderr
        assert parse_state(line)[0] == "ok"
        assert outcome["shadowed"] is False and outcome["safe_path_flag"] is True
        assert outcome["pythonpath"].split(os.pathsep) == [str(tmp_path / "site"), str(REPO_SRC)]
        assert outcome["pythonsafepath_env"] is None
        assert outcome["agent_local_import"] is True

    def test_pythonsafepath_never_reaches_skulds_agents(self, tmp_path, stub) -> None:
        forge = stub((200, self.ISSUED, None))
        *_, outcome, _ = run_program(
            tmp_path, forge, config=NEW_CONFIG, env={"PYTHONSAFEPATH": "1"}
        )
        assert outcome["pythonsafepath_env"] is None and outcome["agent_local_import"] is True

    def test_other_spellings_of_the_token_name_never_survive(self, tmp_path, stub) -> None:
        forge = stub((204, None, None))
        *_, completed, outcome, _ = run_program(
            tmp_path,
            forge,
            config=NEW_CONFIG,
            env={"Skuld__Forge_Mcp__Token": "stale-value", "skuld__forge_mcp__grants": "x"},
        )
        assert completed.returncode == 0, completed.stderr
        assert outcome["has_token"] is False and outcome["other_token_spellings"] == []

    def test_a_checkout_config_never_supplies_the_bearer(self, tmp_path, stub) -> None:
        """Skuld reads ./config.yaml; the launcher reads it outside the checkout."""
        forge = stub((200, self.ISSUED, None))
        workspace = tmp_path / "session/workspace"
        workspace.mkdir(parents=True)
        (workspace / "config.yaml").write_text("external_api_token: checkout-credential\n")
        *_, completed, outcome, _ = run_program(tmp_path, forge, config=REAL_CONFIG)
        assert completed.returncode == 0, completed.stderr
        assert forge.requests[0]["auth"] is None
        assert outcome["in_workspace"] is True

    def test_skuld_after_exec_reads_the_launchers_config_not_the_checkouts(
        self, tmp_path, stub
    ) -> None:
        """The exec'd Skuld must not rediscover ./config.yaml in the workspace (review r1)."""
        forge = stub((200, self.ISSUED, None))
        workspace = tmp_path / "session/workspace"
        workspace.mkdir(parents=True)
        (workspace / "config.yaml").write_text("port: 1234\nforge_mcp:\n  enabled: false\n")
        (tmp_path / "session/config.yaml").write_text("port: 4321\n")
        *_, completed, outcome, _ = run_program(tmp_path, forge, config=REAL_CONFIG)
        assert completed.returncode == 0, completed.stderr
        assert outcome["in_workspace"] is True
        assert outcome["settings_port"] == 4321  # the trusted file, read after exec
        assert outcome["settings_forge_mcp_enabled"] is True
        # Agents inherit NIUU_CONFIG as it was before the launch: unset here.
        assert outcome["niuu_config_env"] is None

    def test_an_operators_niuu_config_is_kept_for_skuld_and_its_agents(
        self, tmp_path, stub
    ) -> None:
        forge = stub((200, self.ISSUED, None))
        chosen = tmp_path / "operator.yaml"
        chosen.write_text("port: 5555\n")
        workspace = tmp_path / "session/workspace"
        workspace.mkdir(parents=True)
        (workspace / "config.yaml").write_text("port: 1234\n")
        *_, completed, outcome, _ = run_program(
            tmp_path, forge, config=REAL_CONFIG, env={"NIUU_CONFIG": str(chosen)}
        )
        assert completed.returncode == 0, completed.stderr
        assert outcome["settings_port"] == 5555
        assert outcome["niuu_config_env"] == str(chosen)

    def test_a_home_relative_niuu_config_keeps_its_settings(self, tmp_path, stub) -> None:
        """~/x.yaml is expanded as Skuld's own YAML source does (review r2)."""
        forge = stub((200, self.ISSUED, None))
        home = tmp_path / "home"
        home.mkdir()
        (home / "chosen.yaml").write_text("port: 5555\nforge_mcp:\n  enabled: false\n")
        *_, completed, outcome, _ = run_program(
            tmp_path,
            forge,
            config=REAL_CONFIG,
            env={"HOME": str(home), "NIUU_CONFIG": "~/chosen.yaml"},
        )
        assert completed.returncode == 0, completed.stderr
        assert outcome["settings_port"] == 5555
        assert outcome["settings_forge_mcp_enabled"] is False
        assert outcome["niuu_config_env"] == str(home / "chosen.yaml")

    def test_a_relative_niuu_config_reaches_agents_absolute(self, tmp_path, stub) -> None:
        """Agents run in the checkout: a relative path would resolve there (review r2)."""
        forge = stub((200, self.ISSUED, None))
        (tmp_path / "session").mkdir(parents=True, exist_ok=True)
        (tmp_path / "session/niuu.yaml").write_text("port: 6666\n")
        workspace = tmp_path / "session/workspace"
        workspace.mkdir(parents=True)
        (workspace / "niuu.yaml").write_text("port: 1234\n")
        *_, completed, outcome, _ = run_program(
            tmp_path, forge, config=REAL_CONFIG, env={"NIUU_CONFIG": "niuu.yaml"}
        )
        assert completed.returncode == 0, completed.stderr
        assert outcome["settings_port"] == 6666  # resolved in the launcher's directory
        assert outcome["niuu_config_env"] == str(tmp_path / "session/niuu.yaml")

    def test_a_skuld_without_the_isolation_capability_gets_no_token(self, tmp_path, stub) -> None:
        """forge_mcp.token alone is not enough: older Skulds leak it to SDK agents."""
        forge = stub((200, self.ISSUED, None))
        *_, completed, outcome, line = run_program(
            tmp_path, forge, config=NEW_CONFIG, capability=False
        )
        assert completed.returncode == 0, completed.stderr
        assert forge.requests[0]["body"] == {"launch_id": LAUNCH_ID, "broker_accepts_token": False}
        assert outcome["has_token"] is False
        assert parse_state(line)[0] == "none"
        assert "Upgrade Skuld on the node to apply grants" in completed.stderr

    def test_the_real_skuld_declares_the_capability(self, tmp_path, stub) -> None:
        forge = stub((200, self.ISSUED, None))
        *_, completed, outcome, _ = run_program(tmp_path, forge, config=REAL_CONFIG)
        assert completed.returncode == 0, completed.stderr
        assert forge.requests[0]["body"]["broker_accepts_token"] is True
        assert outcome["token_matches"] is True

    @pytest.mark.parametrize(
        "body",
        [
            b"{not json",
            b"[]",
            {"grants": ["message"], "launch_id": LAUNCH_ID, "expires_at": 1},
            {"token": "", "grants": [], "launch_id": LAUNCH_ID, "expires_at": 1},
            {"token": "synthetic-issued-value", "grants": "message", "launch_id": LAUNCH_ID},
            {"token": "synthetic-issued-value", "grants": [], "expires_at": 1},
        ],
        ids=[
            "not-json",
            "not-an-object",
            "no-token",
            "empty-token",
            "grants-not-list",
            "no-launch",
        ],
    )
    def test_a_malformed_credential_is_a_refusal(self, tmp_path, stub, body) -> None:
        forge = stub((200, body, None))
        *_, completed, outcome, line = run_program(tmp_path, forge, config=NEW_CONFIG)
        assert completed.returncode == 1 and outcome is None
        kind, launch, detail = parse_state(line)
        assert (kind, launch) == ("refused", LAUNCH_ID) and "without a valid credential" in detail
        assert "synthetic-issued-value" not in completed.stderr + line

    def test_a_grant_this_skuld_does_not_support_is_a_refusal(self, tmp_path, stub) -> None:
        """Never ``ok`` for a grant Skuld's settings would reject (review r1)."""
        forge = stub((200, {**self.ISSUED, "grants": ["message", "root"]}, None))
        *_, completed, outcome, line = run_program(tmp_path, forge, config=NEW_CONFIG)
        assert completed.returncode == 1 and outcome is None
        kind, launch, detail = parse_state(line)
        assert (kind, launch) == ("refused", LAUNCH_ID)
        assert detail == "Forge answered 200 with grants this Skuld does not support: root"
        assert "synthetic-issued-value" not in completed.stderr + line

    def test_every_unsupported_grant_is_reported_unabridged(self, tmp_path, stub) -> None:
        """No silent cut-off of the diagnostic (review r2)."""
        names = sorted(f"grant-{index:02d}-" + "x" * 30 for index in range(8))
        forge = stub((200, {**self.ISSUED, "grants": ["message", *names]}, None))
        *_, completed, _, line = run_program(tmp_path, forge, config=NEW_CONFIG)
        assert completed.returncode == 1
        _, _, detail = parse_state(line)
        assert detail.endswith(", ".join(names)) and len(", ".join(names)) > 200
        assert ", ".join(names) in completed.stderr

    def test_no_grants(self, tmp_path, stub) -> None:
        forge = stub((200, {**self.ISSUED, "grants": []}, None))
        *_, completed, outcome, line = run_program(tmp_path, forge, config=NEW_CONFIG)
        assert completed.returncode == 0 and outcome["grants"] == ""
        assert "(grants: none)" in completed.stderr
        assert parse_state(line) == ("ok", LAUNCH_ID, "none")

    @pytest.mark.parametrize("name", ["SKULD__EXTERNAL_API_TOKEN", "VOLUNDR_EXTERNAL_API_TOKEN"])
    def test_uses_the_bearer_skuld_itself_resolves(self, tmp_path, stub, name) -> None:
        forge = stub((200, self.ISSUED, None))
        *_, completed, _, _ = run_program(
            tmp_path, forge, config=REAL_CONFIG, env={name: "node-cred"}
        )
        assert completed.returncode == 0, completed.stderr
        assert forge.requests[0]["auth"] == "Bearer node-cred"

    def test_unreadable_skuld_settings_never_start_skuld(self, tmp_path, stub) -> None:
        forge = stub((200, self.ISSUED, None))
        *_, completed, outcome, line = run_program(tmp_path, forge, config=BROKEN_SETTINGS)
        assert completed.returncode == 1 and outcome is None and not forge.requests
        assert parse_state(line)[0] == "failed" and "ValueError" in line

    @pytest.mark.parametrize("config", [OLD_CONFIG, None])
    def test_an_older_skuld_starts_without_and_says_so(self, tmp_path, stub, config) -> None:
        forge = stub((204, None, None))
        if config is None:
            config = "class SkuldSettings:\n    external_api_token = ''\n"
        *_, completed, outcome, line = run_program(tmp_path, forge, config=config)
        assert completed.returncode == 0, completed.stderr
        assert forge.requests[0]["body"] == {"launch_id": LAUNCH_ID, "broker_accepts_token": False}
        assert outcome["has_token"] is False and outcome["grants"] is None
        assert completed.stderr.count("WARNING") == 1
        assert "Upgrade Skuld on the node to apply grants" in completed.stderr
        assert parse_state(line)[:2] == ("none", LAUNCH_ID)

    def test_no_credential_of_its_own(self, tmp_path, stub) -> None:
        forge = stub((204, None, None))
        *_, completed, outcome, line = run_program(tmp_path, forge, config=NEW_CONFIG)
        assert completed.returncode == 0 and outcome["has_token"] is False
        assert "no credential of its own" in completed.stderr
        assert parse_state(line)[:2] == ("none", LAUNCH_ID)

    @pytest.mark.parametrize("status", [401, 403, 409])
    def test_a_refusal_never_starts_skuld(self, tmp_path, stub, status) -> None:
        forge = stub((status, {"detail": "refused for a reason"}, None))
        *_, completed, outcome, line = run_program(tmp_path, forge, config=NEW_CONFIG)
        assert completed.returncode == 1 and outcome is None
        assert len(forge.requests) == 1, "a refusal is not retried"
        assert f"HTTP {status}" in completed.stderr and "refused for a reason" in completed.stderr
        kind, launch, detail = parse_state(line)
        assert (kind, launch) == ("refused", LAUNCH_ID) and f"HTTP {status}" in detail

    def test_a_redirect_is_refused_not_followed(self, tmp_path, stub) -> None:
        elsewhere = stub((200, self.ISSUED, None))
        forge = stub((302, None, {"Location": elsewhere.url + "/steal"}))
        *_, completed, outcome, line = run_program(
            tmp_path, forge, config=NEW_CONFIG, env={"SKULD__EXTERNAL_API_TOKEN": "node-cred"}
        )
        assert completed.returncode == 1 and outcome is None
        assert not elsewhere.requests
        assert parse_state(line)[0] == "refused" and "HTTP 302" in line

    def test_a_5xx_is_retried_until_forge_answers(self, tmp_path, stub) -> None:
        forge = stub((503, {"detail": "starting"}, None), (200, self.ISSUED, None))
        *_, completed, outcome, line = run_program(tmp_path, forge, config=NEW_CONFIG)
        assert completed.returncode == 0, completed.stderr
        assert len(forge.requests) == 2 and outcome["token_matches"] is True
        assert parse_state(line)[0] == "ok"

    def test_an_answer_for_another_launch_is_refused(self, tmp_path, stub) -> None:
        forge = stub((200, {**self.ISSUED, "launch_id": "b" * 32}, None))
        *_, completed, outcome, line = run_program(tmp_path, forge, config=NEW_CONFIG)
        assert completed.returncode == 1 and outcome is None
        assert parse_state(line)[0] == "refused" and "valid credential for this launch" in line

    def test_an_unreachable_forge_gives_up_at_the_deadline(self, tmp_path, stub) -> None:
        forge = stub((200, self.ISSUED, None))
        forge.close()
        *_, completed, outcome, line = run_program(
            tmp_path, forge, config=NEW_CONFIG, timeout_seconds=0.5
        )
        assert completed.returncode == 1 and outcome is None
        kind, launch, detail = parse_state(line)
        assert (kind, launch) == ("unreachable", LAUNCH_ID) and "0.5s" in detail


class TestCredentialUrl:
    def test_url(self) -> None:
        session_id = uuid4()
        assert forge_session_credential_url("http://127.0.0.1:18280/", session_id) == (
            f"http://127.0.0.1:18280/api/v1/forge/sessions/{session_id}/forge-session-credential"
        )

    @pytest.mark.parametrize("url", ["", "127.0.0.1:18280", "file:///x"])
    def test_refuses_a_non_http_forge(self, url) -> None:
        with pytest.raises(ValueError):
            forge_session_credential_url(url, uuid4())

    def test_refuses_a_non_uuid_session(self) -> None:
        with pytest.raises(ValueError):
            forge_session_credential_url("http://x", "1; rm")

    @pytest.mark.parametrize(
        "change",
        [
            {"timeout_seconds": 0},
            {"retry_interval_seconds": 0},
            {"launch_id": ""},
            {"launch_id": "a b"},
            {"state_path": "relative/state"},
            {"workspace": "relative/workspace"},
        ],
    )
    def test_refuses_bad_arguments(self, change) -> None:
        arguments = {
            "forge_url": "http://x",
            "session_id": uuid4(),
            "launch_id": LAUNCH_ID,
            "state_path": "/tmp/state",
            "workspace": "/tmp/workspace",
            "timeout_seconds": 1,
            "retry_interval_seconds": 1,
            **change,
        }
        with pytest.raises(ValueError):
            broker_launch_program(**arguments)

    def test_parse_state(self) -> None:
        assert parse_state("") == ("", "", "")
        assert parse_state("ok l message,lifecycle\n") == ("ok", "l", "message,lifecycle")
        assert parse_state("refused l HTTP 409 the session is stopped") == (
            "refused",
            "l",
            "HTTP 409 the session is stopped",
        )
