"""ComputeHostService: pairing, join, operator actions and checks."""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest

from niuu.domain.models import Principal
from niuu.domain.services.token_scope import COMPUTE_HOST_JOIN_SCOPE, VALKYRIE_BUILD_TOKEN_USE
from tests.compute_host_fakes import (
    HOST_KEY,
    POOL,
    Connector,
    HostPool,
    HostRepository,
    Inspector,
    Issuer,
    SlotLedger,
    make_execution,
    make_host,
    other_host_key,
)
from volundr.domain.compute import (
    ComputeLease,
    ComputeSlot,
    HostSelector,
    LeaseState,
    Machine,
    MachineState,
    SlotState,
)
from volundr.domain.compute_hosts import LINUX_ONLY, HostHealth, HostPlatform, HostService
from volundr.domain.services.compute_hosts import (
    ComputeHostAccessError,
    ComputeHostError,
    ComputeHostService,
    ComputeHostStateError,
    PairingCodeRejectedError,
    code_hash,
    key_fingerprint,
    suggest_slots,
    validate_host_public_key,
)
from volundr.domain.vm_runtime import SlotLimits

LINUX = {"platform": "linux"}
ADMIN = Principal(user_id="admin", email="a@x", tenant_id="tenant", roles=["volundr:admin"])
USER = Principal(user_id="user", email="u@x", tenant_id="tenant", roles=["volundr:developer"])


def _service(
    *hosts,
    issuer=None,
    inspector=None,
    connector=None,
    ledger=None,
    executions=None,
    pin=None,
    pool=None,
):
    repository = HostRepository(*hosts)
    if pool is not None:
        pool.repository = repository
    connector = connector or Connector()
    inspector = inspector or Inspector()
    service = ComputeHostService(
        pool_id=POOL,
        repository=repository,
        compute_repository=ledger or SlotLedger(),
        compute_pool=pool or HostPool(repository),
        connectors={"direct-ssh": connector},
        inspector=inspector,
        executions=executions
        if executions is not None
        else {
            "host@1": make_execution(),
            "docker@1": make_execution(
                execution="docker@1", requires_root_daemon=True, label="Container (Docker)"
            ),
            "openshell@1": make_execution(
                execution="openshell@1", supports_slots=False, slot_limits=None
            ),
        },
        token_issuer=issuer or Issuer(),
        join_url="https://forge.example",
        join_pin=pin,
        pairing_code_ttl_seconds=600,
        check_interval_seconds=300,
        pending_check_interval_seconds=5,
        reserved_cpu=4,
        reserved_memory_mib=8192,
    )
    return service, repository, connector, inspector


def _lease(allocation_id, *, slots, state=None):
    return ComputeLease(
        id=allocation_id,
        pool_id=POOL,
        profile="bm",
        request_fingerprint="test",
        state=state or LeaseState.IDLE,
        slots=slots,
        machine=Machine(
            allocation_id=allocation_id,
            resource_id="hrimfaxi",
            state=MachineState.RUNNING,
            slots=slots,
        ),
    )


def _binding(allocation_id, slot=0, state=SlotState.BUSY):
    return ComputeSlot(
        id=uuid4(),
        allocation_id=allocation_id,
        slot=slot,
        pool_id=POOL,
        session_id=uuid4(),
        tenant_id="tenant",
        owner_id="owner",
        state=state,
    )


class TestHelpers:
    def test_public_key_is_validated_and_comment_dropped(self):
        assert validate_host_public_key(HOST_KEY + " root@host") == HOST_KEY

    @pytest.mark.parametrize(
        "key",
        [
            "ssh-rsa AAAA",
            "ssh-ed25519",
            "ssh-ed25519 not-base64!!",
            "ssh-ed25519 " + base64.b64encode(b"short").decode(),
        ],
    )
    def test_public_key_refusals(self, key):
        with pytest.raises(ComputeHostError):
            validate_host_public_key(key)

    def test_fingerprint_is_openssh_sha256(self):
        assert key_fingerprint(HOST_KEY).startswith("SHA256:")
        assert not key_fingerprint(HOST_KEY).endswith("=")

    def test_suggestion_takes_the_tighter_limit_and_shows_arithmetic(self):
        limits = SlotLimits(uid_base=61000, cpu=4, memory_mib=16384, pids=None)
        slots, lines = suggest_slots(
            {"cpus": 48, "memory_mib": 131072},
            limits,
            reserved_cpu=4,
            reserved_memory_mib=8192,
        )
        assert slots == 7  # memory: (131072 - 8192) // 16384
        assert lines == (
            "CPU (48 − 4) ÷ 4 = 11",
            "memory (131072 − 8192) MiB ÷ 16384 MiB = 7",
        )

    def test_no_suggestion_without_limits_or_facts(self):
        assert suggest_slots({}, None, reserved_cpu=0, reserved_memory_mib=0) is None
        limits = SlotLimits(uid_base=61000, cpu=None, memory_mib=None, pids=10)
        assert suggest_slots({"cpus": 8}, limits, reserved_cpu=0, reserved_memory_mib=0) is None

    def test_suggestion_never_goes_negative(self):
        limits = SlotLimits(uid_base=61000, cpu=8, memory_mib=None, pids=None)
        slots, _ = suggest_slots({"cpus": 4}, limits, reserved_cpu=6, reserved_memory_mib=0)
        assert slots == 0


class TestMint:
    async def test_mints_a_roleless_scoped_single_use_code(self):
        issuer = Issuer()
        service, repository, _, _ = _service(issuer=issuer)

        minted = await service.mint(
            ADMIN, execution="host@1", connector="direct-ssh", tags=["gpu", "gpu"], slots=None
        )

        [call] = issuer.issued
        assert call["principal"].roles == []
        assert call["token_use"] == VALKYRIE_BUILD_TOKEN_USE
        assert call["claims"] == {"scopes": [COMPUTE_HOST_JOIN_SCOPE]}
        stored = repository.codes[code_hash(minted.code)]
        assert stored.tags == ("gpu",)
        assert stored.profile == "bm"
        assert stored.expires_at <= datetime.now(UTC) + timedelta(seconds=600)
        assert minted.command.startswith("curl -fsSL -H ")
        assert "https://forge.example/api/v1/forge/compute/hosts/join.sh | sudo sh" in (
            minted.command
        )
        assert minted.code in minted.command
        assert minted.command_wget.startswith("wget -qO- --header=")
        assert await service.pairing_codes() == [stored]

    async def test_a_pinned_join_command_uses_curl_with_the_pin_and_offers_no_wget(self):
        service, _, _, _ = _service(pin="sha256//pinned+key/A=")

        minted = await service.mint(
            ADMIN, execution="host@1", connector="direct-ssh", tags=[], slots=None
        )

        assert service.join_pin == "sha256//pinned+key/A="
        assert minted.command.startswith(
            "curl -fsSL -k --pinnedpubkey sha256//pinned+key/A= -H 'Authorization: Bearer "
        )
        assert minted.command.endswith(
            "https://forge.example/api/v1/forge/compute/hosts/join.sh | sudo sh"
        )
        assert minted.command_wget is None

    async def test_an_unpinned_join_has_no_pin_and_no_insecure_flag(self):
        service, _, _, _ = _service()

        minted = await service.mint(
            ADMIN, execution="host@1", connector="direct-ssh", tags=[], slots=None
        )

        assert service.join_pin is None
        assert " -k " not in minted.command
        assert "pinnedpubkey" not in minted.command

    async def test_code_expiry_is_the_shorter_of_token_and_ttl(self):
        service, repository, _, _ = _service(issuer=Issuer(ttl_seconds=30))
        minted = await service.mint(
            ADMIN, execution="host@1", connector="direct-ssh", tags=[], slots=2
        )
        assert minted.pairing.expires_at <= datetime.now(UTC) + timedelta(seconds=31)

    async def test_only_admins_mint(self):
        service, *_ = _service()
        with pytest.raises(ComputeHostAccessError):
            await service.mint(USER, execution="host@1", connector="direct-ssh", tags=[], slots=1)

    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"execution": "nope@1"}, "Unknown execution"),
            ({"execution": "docker@1"}, "root daemon"),
            ({"connector": "tunnel"}, "Unknown connector"),
            ({"slots": 0}, "at least one"),
            ({"execution": "openshell@1", "slots": 2}, "exclusive"),
            ({"tags": ["two words"]}, "whitespace"),
        ],
    )
    async def test_refusals(self, kwargs, message):
        service, *_ = _service()
        request = {"execution": "host@1", "connector": "direct-ssh", "tags": [], "slots": 2}
        request.update(kwargs)
        with pytest.raises(ComputeHostError, match=message):
            await service.mint(ADMIN, **request)

    async def test_revoke(self):
        service, repository, _, _ = _service()
        minted = await service.mint(
            ADMIN, execution="host@1", connector="direct-ssh", tags=[], slots=1
        )
        with pytest.raises(ComputeHostAccessError):
            await service.revoke(USER, minted.pairing.id)
        await service.revoke(ADMIN, minted.pairing.id)
        assert await service.pairing_codes() == []
        with pytest.raises(ComputeHostStateError):
            await service.revoke(ADMIN, minted.pairing.id)
        with pytest.raises(PairingCodeRejectedError):
            await service.usable_code(minted.code)


class TestJoin:
    async def _minted(self, service, **kwargs):
        request = {"execution": "host@1", "connector": "direct-ssh", "tags": ["gpu"], "slots": 2}
        request.update(kwargs)
        return await service.mint(ADMIN, **request)

    async def test_registers_what_the_code_was_minted_for(self):
        service, repository, connector, _ = _service()
        minted = await self._minted(service)

        joined = await service.join(
            minted.code,
            name="glad",
            public_key=HOST_KEY + " root@glad",
            address="192.168.90.35",
            facts={"platform": "linux", "cpus": 48, "memory_mib": 196608, "secret": "dropped"},
        )

        host = joined.host
        assert (host.name, host.tags, host.slots, host.execution) == ("glad", ("gpu",), 2, "host@1")
        assert host.health is HostHealth.PENDING
        assert host.connection == {"address": "192.168.90.35", "port": 22}
        assert host.facts == {"platform": "linux", "cpus": 48, "memory_mib": 196608}
        assert host.registered_by == "admin"
        assert joined.ssh_user == "root"
        assert joined.forge_public_key == "ssh-ed25519 FORGEKEY forge"
        assert joined.authorized_key_options == "restrict,port-forwarding"
        assert repository.hosts[host.id] == host
        with pytest.raises(PairingCodeRejectedError):
            await service.usable_code(minted.code)

    async def test_a_code_is_used_once(self):
        service, *_ = _service()
        minted = await self._minted(service)
        await service.join(
            minted.code, name="a", public_key=HOST_KEY, address="10.0.0.2", facts=LINUX
        )
        with pytest.raises(PairingCodeRejectedError):
            await service.join(
                minted.code, name="b", public_key=other_host_key(1), address="10.0.0.3", facts=LINUX
            )

    async def test_conflict_keeps_the_code_and_revokes_the_connection(self):
        existing = make_host(name="glad")
        service, repository, connector, _ = _service(existing)
        minted = await self._minted(service)
        with pytest.raises(ComputeHostStateError):
            await service.join(
                minted.code,
                name="glad",
                public_key=other_host_key(3),
                address="10.0.0.4",
                facts=LINUX,
            )
        assert len(connector.revoked) == 1
        assert await service.usable_code(minted.code)

    @pytest.mark.parametrize(
        ("name", "key", "address", "error"),
        [
            ("bad name", HOST_KEY, "10.0.0.1", ComputeHostError),
            ("ok", "ssh-rsa AAAA", "10.0.0.1", ComputeHostError),
            ("ok", HOST_KEY, "", ComputeHostError),
        ],
    )
    async def test_refusals(self, name, key, address, error):
        service, *_ = _service()
        minted = await self._minted(service)
        with pytest.raises(error):
            await service.join(minted.code, name=name, public_key=key, address=address, facts=LINUX)

    async def test_unknown_code(self):
        service, *_ = _service()
        with pytest.raises(PairingCodeRejectedError):
            await service.join(
                "forged", name="x", public_key=HOST_KEY, address="1.2.3.4", facts=LINUX
            )

    async def test_lost_race_revokes_the_connection(self):
        service, repository, connector, _ = _service()
        minted = await self._minted(service)

        async def consumed(*_):
            return None

        repository.consume_and_register = consumed
        with pytest.raises(PairingCodeRejectedError):
            await service.join(
                minted.code, name="x", public_key=HOST_KEY, address="1.2.3.4", facts=LINUX
            )
        assert len(connector.revoked) == 1


class TestOperatorActions:
    async def test_tags_and_name_change_any_time(self):
        host = make_host(allocation_id=uuid4())
        service, repository, _, _ = _service(host)
        updated = await service.update(ADMIN, host.id, tags=["b", "a"], name="renamed")
        assert (updated.tags, updated.name) == (("a", "b"), "renamed")
        assert repository.hosts[host.id].allocation_id == host.allocation_id

    async def test_slots_lower_only_out_of_service_and_within_capacity(self):
        held = make_host(allocation_id=uuid4())
        free = make_host(name="free", host_public_key=other_host_key(5))
        service, *_ = _service(held, free)
        with pytest.raises(ComputeHostStateError, match="Drain"):
            await service.update(ADMIN, held.id, slots=2)
        with pytest.raises(ComputeHostError, match="do not fit"):
            await service.update(ADMIN, free.id, slots=8)  # 7 fit
        assert (await service.update(ADMIN, free.id, slots=7)).slots == 7

    async def test_a_held_host_grows_beside_its_sessions(self):
        allocation = uuid4()
        host = make_host(allocation_id=allocation)
        lease = _lease(allocation, slots=4)
        live = [_binding(allocation, slot=n) for n in range(4)]
        ledger = SlotLedger({allocation: live}, leases=[lease])
        service, repository, *_ = _service(host, ledger=ledger)
        updated = await service.update(ADMIN, host.id, slots=6)
        assert updated.slots == repository.hosts[host.id].slots == 6
        assert repository.hosts[host.id].allocation_id == allocation
        grown = ledger.leases[allocation]
        assert (grown.slots, grown.machine.slots, grown.state) == (6, 6, lease.state)
        # The running sessions keep their slots; nothing is bound or released.
        assert await ledger.slots(allocation) == live
        assert ledger.locked == []

    async def test_a_held_host_grows_only_within_capacity(self):
        allocation = uuid4()
        host = make_host(allocation_id=allocation)
        ledger = SlotLedger(leases=[_lease(allocation, slots=4)])
        service, repository, *_ = _service(host, ledger=ledger)
        with pytest.raises(ComputeHostError, match="do not fit"):
            await service.update(ADMIN, host.id, slots=8)  # 7 fit
        assert (repository.hosts[host.id].slots, ledger.leases[allocation].slots) == (4, 4)

    async def test_a_busy_allocation_is_retried_and_a_retry_grows_it(self):
        allocation = uuid4()
        host = make_host(allocation_id=allocation)
        ledger = SlotLedger(leases=[_lease(allocation, slots=4)])
        ledger.busy.add(allocation)
        service, repository, *_ = _service(host, ledger=ledger)
        with pytest.raises(ComputeHostStateError, match="again"):
            await service.update(ADMIN, host.id, slots=6)
        # The host is saved first: it never has fewer slots than its allocation offers.
        assert (repository.hosts[host.id].slots, ledger.leases[allocation].slots) == (6, 4)
        ledger.busy.clear()
        await service.update(ADMIN, host.id, slots=6)
        assert ledger.leases[allocation].slots == 6

    async def test_a_same_count_or_ending_allocation_is_left_alone(self):
        allocation, ending = uuid4(), uuid4()
        host = make_host(allocation_id=allocation)
        other = make_host(name="other", host_public_key=other_host_key(5), allocation_id=ending)
        ledger = SlotLedger(
            leases=[
                _lease(allocation, slots=4),
                _lease(ending, slots=4, state=LeaseState.DRAINING),
            ]
        )
        ledger.busy.add(allocation)  # a same-count save takes no lock, so it never waits
        service, *_ = _service(host, other, ledger=ledger)
        assert (await service.update(ADMIN, host.id, slots=4, tags=["a"])).tags == ("a",)
        await service.update(ADMIN, other.id, slots=6)
        assert ledger.leases[ending].slots == 4

    async def test_update_refusals(self):
        host = make_host()
        service, *_ = _service(host)
        with pytest.raises(ComputeHostAccessError):
            await service.update(USER, host.id, tags=["a"])
        with pytest.raises(ComputeHostError):
            await service.update(ADMIN, host.id, tags=[""])
        with pytest.raises(ComputeHostError):
            await service.update(ADMIN, host.id, name="no spaces")
        with pytest.raises(LookupError):
            await service.update(ADMIN, uuid4(), tags=[])
        assert await service.update(ADMIN, host.id) == host

    async def test_drain_an_unheld_host_takes_it_out_at_once(self):
        host = make_host()
        service, repository, _, _ = _service(host)
        drained = await service.drain(ADMIN, host.id, remove=False)
        assert drained.service is HostService.OUT
        resumed = await service.resume(ADMIN, host.id)
        assert (resumed.service, resumed.health) == (HostService.ACTIVE, HostHealth.HEALTHY)

    async def test_drain_a_held_host_waits_for_its_allocation(self):
        host = make_host(allocation_id=uuid4())
        service, repository, _, _ = _service(host)
        assert (await service.drain(ADMIN, host.id, remove=False)).service is HostService.DRAINING
        assert (await service.resume(ADMIN, host.id)).service is HostService.ACTIVE
        assert (await service.drain(ADMIN, host.id, remove=True)).service is HostService.REMOVING
        assert (await service.drain(ADMIN, host.id, remove=False)).service is HostService.REMOVING
        with pytest.raises(ComputeHostStateError):
            await service.resume(ADMIN, host.id)

    async def test_drain_and_remove_an_unheld_host_removes_it(self):
        host = make_host()
        service, repository, connector, inspector = _service(host)
        await service.drain(ADMIN, host.id, remove=True)
        assert host.id not in repository.hosts
        assert inspector.left == [host.id]
        assert connector.revoked == [host.id]

    async def test_remove_refuses_while_sessions_run(self):
        allocation = uuid4()
        host = make_host(allocation_id=allocation)
        ledger = SlotLedger({allocation: [_binding(allocation)]})
        service, *_ = _service(host, ledger=ledger)
        with pytest.raises(ComputeHostStateError, match="Sessions still run"):
            await service.remove(ADMIN, host.id)

    async def test_remove_an_idle_held_host_ends_the_hold(self):
        allocation = uuid4()
        host = make_host(allocation_id=allocation)
        ledger = SlotLedger({allocation: [_binding(allocation, state=SlotState.RELEASED)]})
        service, repository, _, _ = _service(host, ledger=ledger)
        assert await service.remove(ADMIN, host.id) is True
        assert repository.hosts == {}

    async def test_remove_an_unreachable_host_says_to_run_leave(self):
        host = make_host()
        inspector = Inspector()
        inspector.leave_error = RuntimeError("ssh 255")
        service, repository, _, _ = _service(host, inspector=inspector)
        with patch("volundr.domain.services.compute_hosts.get_observability") as observe:
            assert await service.remove(ADMIN, host.id) is False
        observe.return_value.count.assert_called_once()
        assert repository.hosts == {}

    async def test_reprepare_ends_the_idle_hold_then_checks(self):
        allocation = uuid4()
        host = make_host(allocation_id=allocation, health=HostHealth.QUARANTINED)
        ledger = SlotLedger({allocation: [_binding(allocation, state=SlotState.RELEASED)]})
        pool = HostPool()
        service, repository, _, inspector = _service(host, ledger=ledger, pool=pool)
        reprepared = await service.reprepare(ADMIN, host.id)
        assert pool.disposed == [allocation]
        assert reprepared.allocation_id is None
        assert (reprepared.service, reprepared.health) == (HostService.ACTIVE, HostHealth.HEALTHY)
        assert inspector.audits == [(host.id, (), False)]

    async def test_reprepare_an_unheld_host_only_checks_it(self):
        host = make_host(service=HostService.OUT)
        pool = HostPool()
        service, _, _, inspector = _service(host, pool=pool)
        reprepared = await service.reprepare(ADMIN, host.id)
        assert pool.disposed == []
        assert reprepared.service is HostService.OUT
        assert len(inspector.audits) == 1

    async def test_reprepare_refuses_while_sessions_run(self):
        allocation = uuid4()
        host = make_host(allocation_id=allocation)
        ledger = SlotLedger({allocation: [_binding(allocation)]})
        pool = HostPool()
        service, *_ = _service(host, ledger=ledger, pool=pool)
        with pytest.raises(ComputeHostStateError, match="drain it"):
            await service.reprepare(ADMIN, host.id)
        assert pool.disposed == []

    async def test_reprepare_refuses_a_host_being_removed(self):
        host = make_host(allocation_id=uuid4(), service=HostService.REMOVING)
        service, *_ = _service(host)
        with pytest.raises(ComputeHostStateError, match="being removed"):
            await service.reprepare(ADMIN, host.id)

    @pytest.mark.parametrize(
        ("error", "reason"),
        [
            (ValueError("Stop the session"), "placed on this host meanwhile"),
            (RuntimeError("ssh 255"), "could not end the host's current preparation: Runtime"),
        ],
    )
    async def test_reprepare_reports_a_disposal_that_fails(self, error, reason):
        host = make_host(allocation_id=uuid4())
        pool = HostPool()
        pool.error = error
        service, *_ = _service(host, pool=pool)
        with pytest.raises(ComputeHostStateError, match=reason):
            await service.reprepare(ADMIN, host.id)

    async def test_admin_only(self):
        host = make_host()
        service, *_ = _service(host)
        for call in (
            service.drain(USER, host.id, remove=False),
            service.resume(USER, host.id),
            service.reprepare(USER, host.id),
            service.remove(USER, host.id),
            service.check_now(USER, host.id),
        ):
            with pytest.raises(ComputeHostAccessError):
                await call


class TestChecks:
    async def test_clean_check_is_healthy_and_records_facts(self):
        host = make_host(health=HostHealth.PENDING)
        service, repository, _, inspector = _service(host)
        checked = await service.check_now(ADMIN, host.id)
        assert checked.health is HostHealth.HEALTHY
        assert checked.findings == ()
        assert checked.last_checked_at is not None
        assert inspector.audits == [(host.id, (), False)]

    async def test_every_check_prunes_the_hosts_image_cache_before_the_audit(self):
        # With or without sessions: a host quarantined for its free space runs none, and
        # the audit's disk floor must see what the prune freed.
        host = make_host(health=HostHealth.QUARANTINED)
        service, _, _, inspector = _service(host)
        checked = await service.check(host)
        assert inspector.pruned == [host.id]
        assert inspector.order == ["prune", "audit"]
        assert checked.health is HostHealth.HEALTHY

    async def test_a_prune_that_cannot_run_quarantines_the_host_naming_why(self):
        host = make_host()
        inspector = Inspector(findings=["only 900 MiB free on /, below the floor of 20480 MiB"])
        inspector.prune_error = RuntimeError("PermissionError: /proc/77/mountinfo")
        service, *_ = _service(host, inspector=inspector)
        checked = await service.check(host)
        assert checked.health is HostHealth.QUARANTINED
        assert checked.findings == (
            "Forge could not prune the host's image cache: "
            "RuntimeError: PermissionError: /proc/77/mountinfo",
            "only 900 MiB free on /, below the floor of 20480 MiB",
        )
        # The audit still ran: the host's other findings are recorded with it.
        assert inspector.order == ["audit"]

    async def test_live_slots_are_audited_around(self):
        allocation = uuid4()
        host = make_host(allocation_id=allocation)
        ledger = SlotLedger({allocation: [_binding(allocation, 1), _binding(allocation, 3)]})
        service, _, _, inspector = _service(host, ledger=ledger)
        await service.check(host)
        assert inspector.audits[0][1] == (1, 3)

    async def test_findings_quarantine_loudly(self, caplog):
        host = make_host()
        service, *_ = _service(
            host, inspector=Inspector(findings=["user niuu-slot-4 still exists"])
        )
        with patch("volundr.domain.services.compute_hosts.get_observability") as observe:
            checked = await service.check(host)
        assert checked.health is HostHealth.QUARANTINED
        assert checked.findings == ("user niuu-slot-4 still exists",)
        observe.return_value.count.assert_called_once_with(
            "volundr.compute.host.quarantined", attributes={"pool": POOL}
        )
        assert "quarantined" in caplog.text

    async def test_too_many_slots_for_the_measured_host_is_a_finding(self):
        host = make_host(slots=8)  # 7 fit
        service, *_ = _service(host)
        checked = await service.check(host)
        assert checked.health is HostHealth.QUARANTINED
        assert "8 slots do not fit this host" in checked.findings[0]

    async def test_unreachable_host(self):
        host = make_host()
        service, *_ = _service(host, inspector=Inspector(error=OSError("refused")))
        with patch("volundr.domain.services.compute_hosts.get_observability") as observe:
            checked = await service.check(host)
        assert checked.health is HostHealth.UNREACHABLE
        assert checked.findings == ("Forge could not reach the host: OSError: refused",)
        assert checked.facts == host.facts
        observe.return_value.count.assert_called_once_with(
            "volundr.compute.host.unreachable", attributes={"pool": POOL}
        )

    async def test_an_audit_out_of_time_is_a_finding_of_a_host_that_answered(self):
        host = make_host()
        inspector = Inspector()
        inspector.prune_error = RuntimeError("busy")
        inspector.audit_error = TimeoutError("no result within 120 s")
        service, *_ = _service(host, inspector=inspector)
        checked = await service.check(host)
        # Not unreachable, and not healthy either: nothing about its slots was proven.
        assert checked.health is HostHealth.QUARANTINED
        assert checked.accepting is False
        assert checked.findings == (
            "Forge could not prune the host's image cache: RuntimeError: busy",
            "Forge could not finish the host's audit: TimeoutError: no result within 120 s",
        )
        # The facts it answered with are kept.
        assert checked.facts["cpus"] == 32

    async def test_an_audit_that_loses_the_host_is_unreachable(self):
        host = make_host()
        inspector = Inspector()
        inspector.audit_error = RuntimeError("connection closed")
        service, *_ = _service(host, inspector=inspector)
        checked = await service.check(host)
        assert checked.health is HostHealth.UNREACHABLE
        assert checked.findings == (
            "Forge could not reach the host: RuntimeError: connection closed",
        )

    async def test_a_repeated_state_is_not_counted_again(self):
        host = make_host(health=HostHealth.UNREACHABLE)
        service, *_ = _service(host, inspector=Inspector(error=RuntimeError()))
        with patch("volundr.domain.services.compute_hosts.get_observability") as observe:
            checked = await service.check(host)
        assert checked.findings == ("Forge could not reach the host: RuntimeError",)
        observe.return_value.count.assert_not_called()

    async def test_a_host_follows_the_revision_that_replaced_the_one_it_joined_with(self, caplog):
        # The built-in catalog's revision follows its content: a Forge release retires it.
        host = make_host(execution="host@1", last_checked_at=datetime.now(UTC))
        successor = make_execution(execution="host@2", profile="host")
        service, repository, _, inspector = _service(host, executions={"host@2": successor})

        with patch("volundr.domain.services.compute_hosts.get_observability") as observe:
            await service.maintain()

        stored = repository.hosts[host.id]
        assert (stored.execution, stored.profile) == ("host@2", "host")
        observe.return_value.count.assert_called_once_with(
            "volundr.compute.host.execution_followed", attributes={"pool": POOL}
        )
        assert "now runs host@2: its execution host@1 is no longer offered" in caplog.text
        assert (await service.check(stored)).health is HostHealth.HEALTHY
        assert inspector.audits[-1][0] == host.id

    @pytest.mark.parametrize(
        "offered",
        [{"docker@1"}, {"host@2", "host@3"}],
        ids=["no-successor", "two-successors"],
    )
    async def test_a_host_without_one_successor_stays_and_is_quarantined(self, offered):
        host = make_host(execution="host@1", health=HostHealth.PENDING)
        executions = {name: make_execution(execution=name) for name in offered}
        service, repository, _, inspector = _service(host, executions=executions)

        await service.maintain()

        stored = repository.hosts[host.id]
        assert stored.execution == "host@1"
        assert stored.health is HostHealth.QUARANTINED
        assert stored.findings == (
            f"its execution host@1 is no longer offered ({', '.join(sorted(offered))}); "
            "remove the host and join it again",
        )
        assert inspector.audits == []

    async def test_a_host_whose_execution_is_gone_can_still_be_removed(self):
        host = make_host(execution="host@1")
        inspector = Inspector()
        inspector.leave_error = RuntimeError("host hrimfaxi runs execution host@1, ...")
        service, repository, _, _ = _service(
            host, inspector=inspector, executions={"docker@1": make_execution()}
        )

        assert await service.remove(ADMIN, host.id) is False
        assert host.id not in repository.hosts

    async def test_maintain_checks_due_hosts_and_finishes_removals(self):
        now = datetime.now(UTC)
        pending = make_host(
            name="pending", health=HostHealth.PENDING, host_public_key=other_host_key(1)
        )
        fresh = make_host(name="fresh", last_checked_at=now, host_public_key=other_host_key(2))
        stale = make_host(
            name="stale",
            last_checked_at=now - timedelta(hours=1),
            host_public_key=other_host_key(3),
        )
        removing = make_host(
            name="removing", service=HostService.REMOVING, host_public_key=other_host_key(4)
        )
        service, repository, connector, inspector = _service(pending, fresh, stale, removing)

        await service.maintain()

        assert sorted(audit[0] for audit in inspector.audits) == sorted([pending.id, stale.id])
        assert removing.id not in repository.hosts
        assert connector.revoked == [removing.id]

    async def test_run_records_and_counts_a_failed_pass(self):
        service, repository, *_ = _service()

        async def broken(_pool):
            raise ValueError("database down")

        repository.list = broken
        sleeps = 0

        async def stop_after_one(_seconds):
            nonlocal sleeps
            sleeps += 1
            raise SystemExit

        with (
            patch("volundr.domain.services.compute_hosts.asyncio.sleep", stop_after_one),
            patch("volundr.domain.services.compute_hosts.get_observability") as observe,
            pytest.raises(SystemExit),
        ):
            await service.run()
        assert service.last_error == "Host checks failed; see the Forge log"
        observe.return_value.count.assert_called_once()

    async def test_suggestion_for_a_host(self):
        host = make_host(facts={"platform": "linux", "cpus": 20, "memory_mib": 40960})
        service, *_ = _service(host)
        assert service.suggestion(host)[0] == 2  # memory (40960 − 8192) // 16384
        assert service.suggestion(make_host(execution="gone@1")) is None

    async def test_service_needs_an_execution(self):
        with pytest.raises(ValueError):
            _service(executions={})

    async def test_unknown_connector_on_removal_is_loud(self):
        host = make_host(connector="gone")
        service, *_ = _service(host)
        with pytest.raises(ComputeHostError, match="no longer configured"):
            await service.remove(ADMIN, host.id)


MAC = {"platform": "darwin", "cpus": 10, "memory_mib": 32768}
BOTH = frozenset(HostPlatform)


def _mac_service(
    *hosts,
    execution_platforms=BOTH,
    connector_platforms=BOTH,
    inspector=None,
    slot_platforms=frozenset({HostPlatform.LINUX}),
):
    return _service(
        *hosts,
        inspector=inspector,
        connector=Connector(platforms=connector_platforms),
        executions={
            "host@1": make_execution(platforms=execution_platforms, slot_platforms=slot_platforms)
        },
    )


#: An execution whose darwin runtime runs shared slots (``darwin_shared_slots``).
SHARED = frozenset(HostPlatform)


class TestSlotSizes:
    async def test_only_machines_the_session_may_be_placed_on(self):
        service, *_ = _service(
            make_host(name="fits", tags=("gpu",)),
            make_host(name="other-profile", profile="vm", tags=("gpu",)),
            make_host(name="no-slot-count", slots=None, tags=("gpu",)),
            make_host(name="untagged"),
            make_host(name="drained", service=HostService.DRAINING, tags=("gpu",)),
        )

        sizes = await service.slot_sizes(profile="bm", selector=HostSelector(tags=("gpu",)))

        assert [size.machine for size in sizes] == ["fits"]

    async def test_a_machine_that_is_away_still_limits_when_it_is_the_only_one(self):
        service, *_ = _service(make_host(name="drained", service=HostService.DRAINING))

        sizes = await service.slot_sizes(profile="bm")

        assert [(size.machine, size.memory_mib) for size in sizes] == [("drained", 16384)]


class TestMacHosts:
    async def test_one_session_gets_what_the_slot_allows_on_each_platform(self):
        service, *_ = _mac_service(slot_platforms=SHARED)
        _, mac = await self._join(service, slots=1)

        size = service.slot_size(mac)

        assert (size.machine, size.cpu, size.memory_mib) == ("mini", None, None)
        assert size.machine_memory_mib == MAC.get("memory_mib")
        assert await service.slot_sizes() == [size]

    async def _join(self, service, *, slots, facts=MAC):
        minted = await service.mint(
            ADMIN, execution="host@1", connector="direct-ssh", tags=[], slots=slots
        )
        joined = await service.join(
            minted.code, name="mini", public_key=HOST_KEY, address="10.0.0.7", facts=facts
        )
        return minted, joined.host

    @pytest.mark.parametrize("slots", [None, 1])
    async def test_a_mac_joins_with_one_slot(self, slots):
        service, *_ = _mac_service()
        _, host = await self._join(service, slots=slots)
        assert host.slots == 1
        assert host.platform is HostPlatform.DARWIN
        assert host.facts["platform"] == "darwin"

    async def test_a_mac_minted_for_more_slots_is_refused_before_anything_changes(self):
        service, repository, connector, _ = _mac_service()
        minted = await service.mint(
            ADMIN, execution="host@1", connector="direct-ssh", tags=[], slots=4
        )
        with pytest.raises(ComputeHostError, match="one session at a time") as refused:
            await service.join(
                minted.code, name="mini", public_key=HOST_KEY, address="10.0.0.7", facts=MAC
            )
        assert "minted for 4 slots" in str(refused.value)
        assert (repository.hosts, connector.admitted) == ({}, [])

    async def test_a_linux_host_keeps_the_codes_slots(self):
        service, *_ = _mac_service()
        _, host = await self._join(service, slots=4, facts={"platform": "linux", "cpus": 48})
        assert (host.slots, host.platform) == (4, HostPlatform.LINUX)

    async def test_a_mac_needs_a_runtime_that_runs_on_macos(self):
        service, repository, *_ = _mac_service(execution_platforms=LINUX_ONLY)
        with pytest.raises(ComputeHostError, match="does not run sessions on macOS hosts"):
            await self._join(service, slots=1)
        assert repository.hosts == {}

    async def test_a_mac_needs_a_connector_that_sets_up_macos(self):
        service, *_ = _mac_service(connector_platforms=LINUX_ONLY)
        with pytest.raises(ComputeHostError, match="cannot set up macOS hosts"):
            await self._join(service, slots=1)

    @pytest.mark.parametrize("facts", [{}, {"platform": "windows"}])
    async def test_a_host_must_say_what_it_runs(self, facts):
        service, *_ = _mac_service()
        with pytest.raises(ComputeHostError, match="only Linux and macOS"):
            await self._join(service, slots=1, facts=facts)

    async def test_a_macs_slots_stay_one(self):
        mac = make_host(slots=1, facts=MAC)
        service, *_ = _mac_service(mac)
        with pytest.raises(
            ComputeHostError,
            match="only a user keeps two sessions on one Mac apart.*set slots to 1, not 2",
        ):
            await service.update(ADMIN, mac.id, slots=2)

    async def test_a_mac_set_to_more_slots_is_quarantined(self):
        mac = make_host(slots=2, facts=MAC)
        service, *_ = _mac_service(mac, inspector=Inspector(facts=MAC))
        checked = await service.check(mac)
        assert checked.health is HostHealth.QUARANTINED
        assert "set to 2 slots: set it to 1" in checked.findings[0]

    async def test_refusals_name_the_setting_that_shares_a_macs_slots(self):
        mac = make_host(slots=1, facts=MAC)
        service, *_ = _mac_service(mac)
        with pytest.raises(ComputeHostError, match="computeHosts.darwin.sharedSlots"):
            await service.update(ADMIN, mac.id, slots=4)

    async def test_with_shared_slots_a_mac_joins_with_the_codes_slots(self):
        service, *_ = _mac_service(slot_platforms=SHARED)
        _, host = await self._join(service, slots=3)
        assert (host.slots, host.platform) == (3, HostPlatform.DARWIN)

    async def test_with_shared_slots_a_mac_joins_with_its_slots_left_open(self):
        service, *_ = _mac_service(slot_platforms=SHARED)
        _, host = await self._join(service, slots=None)
        assert host.slots is None

    async def test_with_shared_slots_a_macs_slots_can_change(self):
        # (16 − 4) ÷ 4 CPUs and (65536 − 8192) ÷ 16384 MiB: three slots fit.
        mac = make_host(slots=1, facts={**MAC, "cpus": 16, "memory_mib": 65536})
        service, *_ = _mac_service(mac, slot_platforms=SHARED)
        updated = await service.update(ADMIN, mac.id, slots=3)
        assert updated.slots == 3

    async def test_a_macs_slots_are_not_sized_from_the_linux_slot_limits(self):
        # Its sessions have no limits: the Linux arithmetic (one slot here) does not apply.
        mac = make_host(slots=1, facts=MAC)
        service, *_ = _mac_service(mac, slot_platforms=SHARED)
        assert (await service.update(ADMIN, mac.id, slots=6)).slots == 6
        assert service.suggestion(mac) is None

    async def test_with_shared_slots_a_mac_with_more_slots_is_not_quarantined(self):
        mac = make_host(slots=1, facts=MAC)
        service, *_ = _mac_service(mac, inspector=Inspector(facts=MAC), slot_platforms=SHARED)
        checked = await service.check(mac)
        assert checked.health is HostHealth.HEALTHY

    async def test_a_host_that_changed_platform_is_quarantined_and_keeps_its_own(self):
        host = make_host()  # joined as linux
        service, *_ = _service(host, inspector=Inspector(facts=MAC))
        checked = await service.check(host)
        assert checked.health is HostHealth.QUARANTINED
        assert "now reports platform 'darwin', but it joined as linux" in checked.findings[0]
        assert checked.facts["platform"] == "linux"

    async def test_a_host_without_a_platform_is_quarantined_without_being_reached(self):
        host = make_host(facts={"cpus": 8})
        inspector = Inspector()
        service, *_ = _service(host, inspector=inspector)
        with patch("volundr.domain.services.compute_hosts.get_observability") as observe:
            checked = await service.check(host)
        assert checked.health is HostHealth.QUARANTINED
        assert "no known platform fact" in checked.findings[0]
        assert "join it again" in checked.findings[0]
        assert inspector.audits == []
        observe.return_value.count.assert_called_once_with(
            "volundr.compute.host.quarantined", attributes={"pool": POOL}
        )


class EndpointConnector(Connector):
    """A connector with a connect endpoint, admitting its hosts as one user."""

    def endpoint_key_options(self, host, user):
        return 'restrict,permitlisten="127.0.0.1:20000"' if user == "niuu-connect" else None


class TestConnectEndpoint:
    async def test_a_registered_hosts_key_gets_its_connectors_line(self):
        host = make_host()
        service, *_ = _service(host, connector=EndpointConnector())
        key_type, key = HOST_KEY.split()
        answer = await service.endpoint_key(user="niuu-connect", key_type=key_type, key=key)
        assert answer.host_id == host.id
        assert answer.line == f'restrict,permitlisten="127.0.0.1:20000" {HOST_KEY}'

    async def test_nothing_for_a_user_the_connector_does_not_admit(self):
        service, *_ = _service(make_host(), connector=EndpointConnector())
        key_type, key = HOST_KEY.split()
        assert await service.endpoint_key(user="root", key_type=key_type, key=key) is None

    async def test_nothing_for_a_connector_without_an_endpoint(self):
        service, *_ = _service(make_host())
        key_type, key = HOST_KEY.split()
        assert await service.endpoint_key(user="niuu-connect", key_type=key_type, key=key) is None

    async def test_nothing_for_an_unknown_malformed_or_foreign_key(self):
        foreign = make_host(pool_id="other-pool", host_public_key=other_host_key(9))
        service, *_ = _service(foreign, connector=EndpointConnector())
        assert await service.endpoint_key(user="niuu-connect", key_type="ssh-rsa", key="x") is None
        key_type, key = other_host_key(8).split()
        assert await service.endpoint_key(user="niuu-connect", key_type=key_type, key=key) is None
        key_type, key = other_host_key(9).split()
        assert await service.endpoint_key(user="niuu-connect", key_type=key_type, key=key) is None

    async def test_a_removed_host_is_not_admitted_any_more(self):
        host = make_host()
        service, repository, *_ = _service(host, connector=EndpointConnector())
        await service.remove(ADMIN, host.id)
        key_type, key = HOST_KEY.split()
        assert host.id not in repository.hosts
        assert await service.endpoint_key(user="niuu-connect", key_type=key_type, key=key) is None


class TestDroppedConnections:
    async def test_a_dropped_tunnel_is_checked_at_once_and_goes_unreachable(self):
        now = datetime.now(UTC)
        host = make_host(last_checked_at=now)
        connector = Connector(connected=False)
        inspector = Inspector(error=RuntimeError("tunnel down"))
        service, repository, *_ = _service(host, connector=connector, inspector=inspector)

        with patch("volundr.domain.services.compute_hosts.get_observability"):
            await service.maintain()

        assert repository.hosts[host.id].health is HostHealth.UNREACHABLE
        assert "tunnel down" in repository.hosts[host.id].findings[0]

    async def test_a_connected_host_waits_for_its_interval(self):
        host = make_host(last_checked_at=datetime.now(UTC))
        service, _, _, inspector = _service(host)
        await service.maintain()
        assert inspector.audits == []

    async def test_an_unreachable_host_is_retried_on_its_own_interval(self):
        host = make_host(health=HostHealth.UNREACHABLE, last_checked_at=datetime.now(UTC))
        service, _, _, inspector = _service(host, connector=Connector(connected=False))
        await service.maintain()
        assert inspector.audits == []
