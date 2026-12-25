"""A session starts a worker on another Forge, and picks a machine by tags and tools."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from credentials.models import MCPServerConfig
from niuu.domain.models import IntegrationConnection, IntegrationType
from tests.support.forge_session import OWNER, PREFIX, TENANT
from tests.test_adapters.test_forge_peer_sessions import (
    AWAY,
    HOME,
    Fleet,
    caller,
    fleet,
    over,
)
from volundr.adapters.inbound.rest_machines import create_machines_router
from volundr.domain.execution_catalog import ExecutionPlanMismatchError, HostPlacementError
from volundr.domain.models import Principal, SessionStatus
from volundr.domain.projects import ForgeProject, ProjectRole, SessionCoordination
from volundr.domain.services.machine_placement import (
    ForgeMachines,
    Machine,
    Need,
    NoMachineError,
    choose,
)
from volundr.domain.session_connections import (
    resolved_connections_of,
    with_resolved_connections,
)
from volundr.domain.session_initial_prompt import initial_prompt_sender_of
from volundr.domain.session_runtimes import requested_host_selector
from volundr.domain.session_size import SessionSize, SlotSize, require_size


class Catalogue:
    def __init__(self, *servers: MCPServerConfig) -> None:
        self.servers = {server.name: server for server in servers}

    def list(self):
        return list(self.servers.values())

    def get(self, name):
        return self.servers.get(name)


class Hosts:
    """Registered machines, as the machines route reads them."""

    def __init__(self, *machines: tuple[str, list[str], int, int]) -> None:
        self.machines = machines
        #: Per machine, the slot's limits; a machine not named here has none.
        self.limits: dict[str, tuple[float, int]] = {}

    def slot_size(self, host) -> SlotSize:
        cpu, memory_mib = self.limits.get(host.name, (None, None))
        return SlotSize(
            host.name,
            tuple(host.tags),
            cpu=cpu,
            memory_mib=memory_mib,
            machine_cpus=8,
            machine_memory_mib=32768,
        )

    async def slot_sizes(self) -> list[SlotSize]:
        return [self.slot_size(host) for host in await self.hosts()]

    async def hosts(self):
        return [
            SimpleNamespace(
                name=name,
                tags=tuple(tags),
                slots=slots,
                accepting=True,
                display_state=lambda: SimpleNamespace(value="ready"),
                facts={"os": "linux", "gpus": 1},
                used=used,
            )
            for name, tags, slots, used in self.machines
        ]

    async def live_sessions(self, host):
        return [SimpleNamespace(slot=index) for index in range(host.used)]


class Placer:
    """The compute pool as the session service asks it: a plan-less, legacy pool."""

    def runs_on_compute(self, session) -> bool:
        return "host_selector" in session.workload_config

    async def has_legacy_allocation(self, session) -> bool:
        return False

    async def resolve_execution(self, session):
        return None

    async def execution_for(self, session):
        return None


def sized_as_the_machine_runtime_does(forge, hosts: Hosts) -> None:
    """The fake pod manager answers slot sizes as ``VmPodManager`` does."""

    async def slot_sizes(session=None):
        if session is None:
            return await hosts.slot_sizes()
        selector = requested_host_selector(session.workload_config)
        return [slot for slot in await hosts.slot_sizes() if selector.accepts(slot.tags)]

    forge.pod_manager.slot_sizes = slot_sizes


def machines_on(world: Fleet, forge, forge_id: str, hosts: Hosts | None, *servers) -> None:
    forge.pod_manager.places_on_hosts = hosts is not None
    if hosts is not None:
        forge.session_service._execution_resolver = Placer()
        sized_as_the_machine_runtime_does(forge, hosts)
    catalogue = Catalogue(*servers)
    forge.session_service._mcp_server_provider = catalogue
    forge.app.include_router(
        create_machines_router(
            pod_manager=forge.pod_manager, mcp_provider=catalogue, host_service=hosts
        )
    )


BLENDER = MCPServerConfig(name="blender", command="blender-mcp", host_tags=("blender",))
VIDEO = MCPServerConfig(name="video", type="http", url="https://video.test/mcp")


def world_with_machines(*, used: int = 0, projects: bool = True) -> Fleet:
    world = fleet(projects=projects)
    machines_on(world, world.home, HOME, None, VIDEO)
    world.away_hosts = Hosts(("rig", ["blender"], 3, used), ("mac", ["media"], 10, 0))
    machines_on(world, world.away, AWAY, world.away_hosts, BLENDER)
    return world


async def test_machines_of_every_forge_are_listed_with_their_tools() -> None:
    world = world_with_machines(used=2)
    _me, auth = await caller(world.home)

    async with over(world.home.app) as client:
        listing = await client.get(f"{PREFIX}/machines?scope=guild", headers=auth)
        local = await client.get(f"{PREFIX}/machines", headers=auth)

    forges = {forge["instance_name"]: forge for forge in listing.json()["forges"]}
    assert set(forges) == {"home", "away"}
    rig = forges["away"]["machines"][0]
    assert (rig["name"], rig["slots_free"], rig["gpus"]) == ("rig", 1, 1)
    assert forges["away"]["mcp_servers"][0]["host_tags"] == ["blender"]
    assert local.json()["machines"] == []


async def project_session(world: Fleet, *grants: str, role: ProjectRole = ProjectRole.OWNER):
    """A started coordinator session on the home Forge, in a project of the owner."""
    owner = Principal(user_id=OWNER, email="o@x", tenant_id=TENANT, roles=["volundr:developer"])
    project = await world.home.projects.register(ForgeProject(name="shots"), owner)
    if role is not ProjectRole.OWNER:
        member = await world.home.projects.members.get(project.id, OWNER)
        await world.home.projects.members.replace(
            project.id,
            [
                member.model_copy(update={"role": role}),
                member.model_copy(update={"user_id": "lead", "role": ProjectRole.OWNER}),
            ],
        )
    coordinator = await world.home.session(
        "coordinator",
        coordination=SessionCoordination(project_id=project.id, role="coordinator"),
        workload_config={"forge_mcp": {"grants": list(grants)}},
    )
    issued = await world.home.start(coordinator)
    return project, coordinator, {"Authorization": f"Bearer {issued.token}"}


def worker_body(project, coordinator, **extra):
    return {
        "name": "render",
        "coordination": {
            "project_id": str(project.id),
            "role": "worker",
            "parent": {"instance_id": HOME, "session_id": str(coordinator.id)},
        },
        **extra,
    }


@pytest.mark.parametrize(
    "need", [{"target_tags": ["blender"]}, {"mcp_servers": ["blender"]}], ids=["tags", "tool"]
)
async def test_a_worker_starts_where_the_machine_is_with_the_caller_as_parent(need) -> None:
    world = world_with_machines()
    project, coordinator, auth = await project_session(world, "lifecycle")

    async with over(world.home.app) as client:
        created = await client.post(
            f"{PREFIX}/sessions", json=worker_body(project, coordinator, **need), headers=auth
        )
        listed = await client.get(
            f"{PREFIX}/sessions?scope=guild&parent_session_id={coordinator.id}", headers=auth
        )

    assert created.status_code == 201, created.text
    worker = await world.away.sessions.get(UUID(created.json()["id"]))
    assert worker.owner_id == OWNER
    assert worker.coordination.parent.session_id == coordinator.id
    assert worker.coordination.parent.instance_id == "home"  # the project's name for it
    assert await world.home.sessions.get(worker.id) is None
    copy = await world.away.projects.repository.get(project.id)
    assert (copy.name, copy.home_instance_id) == ("shots", HOME)
    assert [item["id"] for item in listed.json()] == [str(worker.id)]


async def test_a_worker_s_first_prompt_names_the_session_and_forge_that_launched_it() -> None:
    world = world_with_machines()
    project, coordinator, auth = await project_session(world, "lifecycle")
    body = worker_body(
        project, coordinator, target_tags=["blender"], initial_prompt="Render the shot"
    )

    async with over(world.home.app) as client:
        created = await client.post(f"{PREFIX}/sessions", json=body, headers=auth)

    assert created.status_code == 201, created.text
    worker = await world.away.sessions.get(UUID(created.json()["id"]))
    sender = initial_prompt_sender_of(worker.workload_config)
    assert (sender["id"], sender["name"]) == (str(coordinator.id), "coordinator")
    assert "home" in sender.values()


async def test_the_copy_gives_the_role_the_owner_has_at_home() -> None:
    world = world_with_machines()
    project, coordinator, auth = await project_session(
        world, "lifecycle", role=ProjectRole.CONTRIBUTOR
    )

    async with over(world.home.app) as client:
        created = await client.post(
            f"{PREFIX}/sessions",
            json=worker_body(project, coordinator, target_tags=["media"]),
            headers=auth,
        )

    assert created.status_code == 201, created.text
    member = await world.away.projects.members.get(project.id, OWNER)
    assert member.role is ProjectRole.CONTRIBUTOR
    lead = await world.away.projects.members.get(project.id, "lead")
    assert lead.role is ProjectRole.OWNER


async def test_a_session_cannot_grant_across_forges_what_it_does_not_hold() -> None:
    world = world_with_machines()
    project, coordinator, auth = await project_session(world, "lifecycle")

    async with over(world.home.app) as client:
        refused = await client.post(
            f"{PREFIX}/sessions",
            json=worker_body(
                project, coordinator, target_tags=["media"], forge_mcp={"grants": ["message"]}
            ),
            headers=auth,
        )

    assert refused.status_code == 403
    assert "cannot grant what it does not hold" in refused.json()["detail"]


async def test_creating_needs_the_lifecycle_grant() -> None:
    world = world_with_machines()
    _me, auth = await caller(world.home)

    async with over(world.home.app) as client:
        refused = await client.post(
            f"{PREFIX}/sessions", json={"name": "x", "target_tags": ["media"]}, headers=auth
        )

    assert refused.status_code == 403
    assert world.network.bodies == []


async def test_nothing_fitting_says_what_is_missing_and_where_each_part_is() -> None:
    world = world_with_machines()
    _me, auth = await caller(world.home, "coordinator", "lifecycle")

    async with over(world.home.app) as client:
        apart = await client.post(
            f"{PREFIX}/sessions",
            json={"name": "x", "target_tags": ["media"], "mcp_servers": ["video"]},
            headers=auth,
        )
        unknown = await client.post(
            f"{PREFIX}/sessions", json={"name": "x", "target_tags": ["fpga"]}, headers=auth
        )

    assert apart.status_code == 409
    detail = apart.json()["detail"]
    assert "MCP server video: offered by home." in detail
    assert "Tag media: carried by mac on away." in detail
    assert "Tag fpga: nothing carries it." in unknown.json()["detail"]
    assert len(await world.home.sessions.list()) == 1
    assert await world.away.sessions.list() == []


async def test_full_machines_are_named_and_nothing_is_started() -> None:
    world = world_with_machines(used=3)
    _me, auth = await caller(world.home, "coordinator", "lifecycle")

    async with over(world.home.app) as client:
        full = await client.post(
            f"{PREFIX}/sessions", json={"name": "x", "target_tags": ["blender"]}, headers=auth
        )

    assert full.status_code == 409
    assert "Full: rig on away, 0 of 3 slots free." in full.json()["detail"]
    assert await world.away.sessions.list() == []


async def test_a_host_selector_without_a_forge_is_honoured() -> None:
    world = world_with_machines()
    _me, auth = await caller(world.home, "coordinator", "lifecycle")

    async with over(world.home.app) as client:
        created = await client.post(
            f"{PREFIX}/sessions",
            json={"name": "x", "workload_config": {"host_selector": {"tags": ["media"]}}},
            headers=auth,
        )

    assert created.status_code == 201, created.text
    worker = await world.away.sessions.get(UUID(created.json()["id"]))
    assert worker.workload_config["host_selector"]["tags"] == ["media"]


async def test_a_plain_launch_stays_on_the_session_s_own_forge() -> None:
    world = world_with_machines()
    _me, auth = await caller(world.home, "coordinator", "lifecycle")

    async with over(world.home.app) as client:
        created = await client.post(f"{PREFIX}/sessions", json={"name": "here"}, headers=auth)

    assert created.status_code == 201, created.text
    assert await world.home.sessions.get(UUID(created.json()["id"])) is not None
    assert world.network.bodies == []


async def test_stop_and_start_reach_a_worker_on_another_forge() -> None:
    world = world_with_machines()
    _me, auth = await caller(world.home, "coordinator", "lifecycle")

    async with over(world.home.app) as client:
        created = await client.post(
            f"{PREFIX}/sessions", json={"name": "x", "target_tags": ["media"]}, headers=auth
        )
        worker = created.json()["id"]
        await world.away.session_service._provisioning_tasks[UUID(worker)]
        stopped = await client.post(f"{PREFIX}/sessions/{worker}/stop", headers=auth)
        started = await client.post(f"{PREFIX}/sessions/{worker}/start", headers=auth)

    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["status"] == "stopped"
    assert started.status_code == 200, started.text


async def test_a_named_forge_that_cannot_take_launches_from_here_is_refused() -> None:
    world = fleet()
    machines_on(world, world.home, HOME, None)  # the other one has no machine list to give
    _me, auth = await caller(world.home, "coordinator", "lifecycle")

    async with over(world.home.app) as client:
        refused = await client.post(
            f"{PREFIX}/sessions", json={"name": "x", "instance_id": AWAY}, headers=auth
        )

    assert refused.status_code == 409
    assert "could not be asked: away:" in refused.json()["detail"]
    assert await world.away.sessions.list() == []


async def provisioned(forge, session_id: str):
    task = forge.session_service._provisioning_tasks.get(UUID(session_id))
    if task is not None:
        await task
    return await forge.sessions.get(UUID(session_id))


def connection(owner: str, project_id: str | None = None) -> IntegrationConnection:
    now = datetime.now(UTC)
    return IntegrationConnection(
        id="conn-1",
        owner_id=owner,
        integration_type=IntegrationType.SOURCE_CONTROL,
        adapter="x.Adapter",
        credential_name="git",
        config={},
        enabled=True,
        created_at=now,
        updated_at=now,
        slug="git",
        project_id=project_id,
    )


async def with_connections(
    world: Fleet, owner: str, project_id: str | None = None
) -> dict[str, str]:
    """A coordinator whose launch recorded one connection; both Forges can attach them."""
    coordinator, auth = await caller(world.home, "coordinator", "lifecycle")
    stored = await world.home.sessions.get(coordinator.id)
    await world.home.sessions.update(
        stored.model_copy(
            update={
                "workload_config": with_resolved_connections(
                    stored.workload_config, [connection(owner, project_id)]
                )
            }
        )
    )
    world.away.session_service._integration_repo = object()
    world.away.session_service._integration_adapters = {"git": "x.Adapter"}
    return auth


async def test_a_worker_takes_the_caller_s_connections_to_the_other_forge() -> None:
    world = world_with_machines(projects=False)
    auth = await with_connections(world, OWNER)

    async with over(world.home.app) as client:
        created = await client.post(
            f"{PREFIX}/sessions", json={"name": "x", "target_tags": ["media"]}, headers=auth
        )

    assert created.status_code == 201, created.text
    worker = await provisioned(world.away, created.json()["id"])
    recorded = resolved_connections_of(worker.workload_config)
    assert [(c.id, c.owner_id) for c in recorded] == [("conn-1", OWNER)]


@pytest.mark.parametrize(
    ("owner", "project_id"),
    [("someone-else", None), ("project:another-project", "another-project")],
    ids=["person", "project"],
)
async def test_a_connection_the_launch_has_no_claim_to_is_never_attached(
    owner: str, project_id: str | None
) -> None:
    world = world_with_machines(projects=False)
    auth = await with_connections(world, owner, project_id)

    async with over(world.home.app) as client:
        created = await client.post(
            f"{PREFIX}/sessions", json={"name": "x", "target_tags": ["media"]}, headers=auth
        )

    # Connections are attached while the session is provisioned, as for a local launch.
    worker = await provisioned(world.away, created.json()["id"])
    assert worker.status is SessionStatus.FAILED
    assert "a connection of another person or project" in worker.error
    assert world.away.pod_manager.start_calls == []


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"adapter": "subprocess.Popen"}, "integration catalogue does not have"),
        ({"slug": "unheard-of"}, "integration catalogue does not have"),
        ({"credential_name": "folder/git"}, "not a plain name"),
    ],
    ids=["adapter", "slug", "credential-path"],
)
async def test_the_signer_does_not_choose_code_or_credential_paths(change, reason) -> None:
    world = world_with_machines(projects=False)
    auth = await with_connections(world, OWNER)
    stored = (await world.home.sessions.list())[0]
    record = {**stored.workload_config["_resolved_connections"][0], **change}
    await world.home.sessions.update(
        stored.model_copy(
            update={
                "workload_config": {
                    **stored.workload_config,
                    "_resolved_connections": [record],
                }
            }
        )
    )

    async with over(world.home.app) as client:
        created = await client.post(
            f"{PREFIX}/sessions", json={"name": "x", "target_tags": ["media"]}, headers=auth
        )

    worker = await provisioned(world.away, created.json()["id"])
    assert worker.status is SessionStatus.FAILED
    assert reason in worker.error
    assert world.away.pod_manager.start_calls == []


async def test_a_forge_takes_no_launch_for_a_user_it_does_not_know() -> None:
    world = world_with_machines()
    world.members[AWAY].clear()  # never signed in there, whatever the signer says
    _me, auth = await caller(world.home, "coordinator", "lifecycle")

    async with over(world.home.app) as client:
        refused = await client.post(
            f"{PREFIX}/sessions", json={"name": "x", "target_tags": ["media"]}, headers=auth
        )

    assert refused.status_code == 403
    assert "does not know the session's owner" in refused.json()["detail"]
    assert await world.away.sessions.list() == []


async def test_a_viewer_of_the_project_is_refused_as_locally() -> None:
    world = world_with_machines()
    project, coordinator, auth = await project_session(world, "lifecycle", role=ProjectRole.VIEWER)

    async with over(world.home.app) as client:
        refused = await client.post(
            f"{PREFIX}/sessions",
            json=worker_body(project, coordinator, target_tags=["media"]),
            headers=auth,
        )

    assert refused.status_code == 403, refused.text
    assert await world.away.sessions.list() == []


async def test_a_retried_launch_finds_its_worker_even_when_the_machine_is_now_full() -> None:
    world = world_with_machines()
    project, coordinator, auth = await project_session(world, "lifecycle")
    body = worker_body(project, coordinator, target_tags=["blender"], dispatch_id=str(uuid4()))

    async with over(world.home.app) as client:
        first = await client.post(f"{PREFIX}/sessions", json=body, headers=auth)
        world.away_hosts.machines = (("rig", ["blender"], 3, 3),)
        retried = await client.post(f"{PREFIX}/sessions", json=body, headers=auth)

    assert first.status_code == 201, first.text
    assert retried.status_code == 201, retried.text
    assert retried.json()["id"] == first.json()["id"]
    assert len(await world.away.sessions.list()) == 1
    assert len(await world.home.sessions.list()) == 1


async def test_tools_this_forge_offers_need_no_guild() -> None:
    world = world_with_machines()
    _me, auth = await caller(world.home, "coordinator", "lifecycle")
    world.network.apps = {}  # the Guild cannot reach anything, and is not asked

    async def unreachable(*_args):
        raise AssertionError("the Guild was asked")

    world.home.app.state.peer_forwarder._client.directory = unreachable
    async with over(world.home.app) as client:
        created = await client.post(
            f"{PREFIX}/sessions", json={"name": "x", "mcp_servers": ["video"]}, headers=auth
        )

    assert created.status_code == 201, created.text


@pytest.mark.parametrize(
    "body",
    [
        {"instance_id": [1]},
        {"target_tags": ["media"], "workload_config": "abc"},
        {"dispatch_id": "no", "target_tags": ["media"]},
    ],
)
async def test_odd_launch_input_is_refused_not_a_server_error(body) -> None:
    world = world_with_machines()
    _me, auth = await caller(world.home, "coordinator", "lifecycle")

    async with over(world.home.app) as client:
        refused = await client.post(f"{PREFIX}/sessions", json={"name": "x", **body}, headers=auth)

    assert refused.status_code == 422, refused.text


async def test_the_facade_s_other_spellings_place_the_same_way() -> None:
    world = world_with_machines()
    _me, auth = await caller(world.home, "coordinator", "lifecycle")

    async with over(world.home.app) as client:
        created = await client.post(
            f"{PREFIX}/sessions", json={"name": "x", "targetTags": ["media"]}, headers=auth
        )

    assert created.status_code == 201, created.text
    assert await world.away.sessions.get(UUID(created.json()["id"])) is not None


def test_a_forge_at_its_own_session_cap_is_full_whatever_its_machines_have() -> None:
    forges = [
        forge("capped", Machine("a", ("gpu",), 8, 8), free=0),
        forge("open", Machine("b", ("gpu",), 2, 1)),
    ]

    assert choose(forges, Need(("gpu",)), own_forge_id="capped").forge.forge_id == "open"
    with pytest.raises(NoMachineError, match="Full: capped has no free session slot"):
        choose(forges[:1], Need(("gpu",)), own_forge_id="capped")


async def test_machines_say_what_one_session_gets() -> None:
    world = world_with_machines()
    world.away_hosts.limits["rig"] = (2, 8192)
    _me, auth = await caller(world.home)

    async with over(world.home.app) as client:
        listing = await client.get(f"{PREFIX}/machines?scope=guild", headers=auth)

    away = next(f for f in listing.json()["forges"] if f["instance_name"] == "away")
    limits = {m["name"]: m["session_limits"] for m in away["machines"]}
    assert limits == {
        "rig": {"cpu": 2, "memory_mib": 8192},
        "mac": {"cpu": "no limit", "memory_mib": "no limit"},
    }


@pytest.mark.parametrize(
    ("resources", "words"),
    [
        ({"memory": "16Gi"}, "16 GiB of memory"),
        ({"cpu": "3"}, "3 CPU"),
        ({"memory": "16"}, "16 GiB of memory"),
    ],
)
async def test_more_than_the_slot_gives_is_refused_by_the_forge_that_has_it(
    resources, words
) -> None:
    world = world_with_machines()
    world.away_hosts.limits["rig"] = (2, 8192)
    _me, auth = await caller(world.home, "coordinator", "lifecycle")

    async with over(world.home.app) as client:
        refused = await client.post(
            f"{PREFIX}/sessions",
            json={"name": "x", "target_tags": ["blender"], "resource_config": resources},
            headers=auth,
        )

    assert refused.status_code == 409, refused.text
    assert words in refused.json()["detail"]
    assert "rig on away gives a session at most 2 CPU and 8 GiB" in refused.json()["detail"]
    assert await world.away.sessions.list() == []


async def test_a_size_the_slot_gives_is_taken_to_the_other_forge() -> None:
    world = world_with_machines()
    world.away_hosts.limits["rig"] = (2, 8192)
    _me, auth = await caller(world.home, "coordinator", "lifecycle")

    async with over(world.home.app) as client:
        created = await client.post(
            f"{PREFIX}/sessions",
            json={
                "name": "x",
                "target_tags": ["blender"],
                "resource_config": {"cpu": "2", "memory": "8Gi"},
            },
            headers=auth,
        )

    assert created.status_code == 201, created.text
    worker = await provisioned(world.away, created.json()["id"])
    assert worker.workload_config["resource_config"] == {"cpu": "2", "memory": "8Gi"}


async def test_a_refused_size_leaves_no_session_behind_and_a_stored_one_cannot_grow() -> None:
    world = world_with_machines(projects=False)
    hosts = Hosts(("rig", ["blender"], 3, 0))
    hosts.limits["rig"] = (2, 8192)
    sized_as_the_machine_runtime_does(world.home, hosts)
    session = await world.home.session("worker")
    before = len(await world.home.sessions.list())

    async with over(world.home.app) as client:
        refused = await client.post(
            f"{PREFIX}/sessions",
            json={"name": "big", "resource_config": {"memory": "16Gi"}},
        )
        resized = await client.patch(
            f"{PREFIX}/sessions/{session.id}/resources", json={"memory": "16Gi"}
        )

    assert refused.status_code == 422, refused.text
    assert "rig gives a session at most 2 CPU and 8 GiB" in refused.json()["detail"]
    assert len(await world.home.sessions.list()) == before
    assert resized.status_code >= 400, resized.text
    assert "16 GiB" in resized.text
    kept = await world.home.sessions.get(session.id)
    assert "resource_config" not in kept.workload_config


async def test_a_resize_the_catalog_cannot_judge_is_refused_not_a_server_error() -> None:
    world = world_with_machines(projects=False)
    session = await world.home.session("worker")
    await world.home.sessions.update(
        (await world.home.sessions.get(session.id)).model_copy(
            update={"status": SessionStatus.STOPPED}
        )
    )
    world.home.pod_manager.ensure_size = AsyncMock(
        side_effect=ExecutionPlanMismatchError("the pinned execution changed")
    )

    async with over(world.home.app) as client:
        refused = await client.patch(
            f"{PREFIX}/sessions/{session.id}/resources", json={"memory": "4Gi"}
        )

    assert refused.status_code < 500, refused.text
    assert "the pinned execution changed" in refused.text


@pytest.mark.parametrize("own", [True, False])
def test_a_forge_that_would_refuse_the_size_is_not_chosen(own) -> None:
    mixed = forge(
        "mixed",
        Machine("small", ("gpu",), 4, 4, session=SlotSize("small", memory_mib=8192)),
        Machine("large", ("gpu",), 4, 4, session=SlotSize("large", memory_mib=65536)),
    )
    big = forge("big", Machine("bigger", ("gpu",), 1, 1, session=SlotSize("bigger")))
    need = Need(("gpu",), size=SessionSize.requested({"memory": "32Gi"}))

    chosen = choose([mixed, big], need, own_forge_id="mixed" if own else "big")

    assert chosen.forge.forge_id == "big"
    with pytest.raises(NoMachineError, match="small on mixed gives a session at most 8 GiB"):
        choose([mixed], need, own_forge_id="mixed")


def test_a_drained_machine_does_not_decide_the_size() -> None:
    forges = [
        forge(
            "one",
            Machine(
                "small",
                ("gpu",),
                4,
                0,
                session=SlotSize("small", memory_mib=8192),
                accepting=False,
            ),
            Machine("large", ("gpu",), 4, 4, session=SlotSize("large")),
        )
    ]
    need = Need(("gpu",), size=SessionSize.requested({"memory": "32Gi"}))

    assert choose(forges, need, own_forge_id="one").forge.forge_id == "one"


def test_an_unreadable_size_is_refused_and_a_bare_number_is_gib() -> None:
    assert SessionSize.requested({"memory": "2"}).memory_bytes == 2 * 1024**3
    assert not SessionSize.requested({"gpu": "1"})
    with pytest.raises(HostPlacementError):
        SessionSize.requested({"memory": "lots"})


def test_the_refusal_names_a_machine_that_could_give_it() -> None:
    linux = SlotSize("linux-box", memory_mib=8192, machine_memory_mib=32768)
    mac = SlotSize("mac-mini", machine_memory_mib=65536)

    with pytest.raises(HostPlacementError, match="mac-mini can: name a tag"):
        require_size(SessionSize.requested({"memory": "16Gi"}), [linux, mac])
    require_size(SessionSize.requested({"memory": "8Gi"}), [linux, mac])
    with pytest.raises(HostPlacementError, match="at most 64 GiB"):
        require_size(SessionSize.requested({"memory": "128Gi"}), [mac])


def forge(forge_id, *machines, tags=(), mcp=None, free=None) -> ForgeMachines:
    return ForgeMachines(
        forge_id=forge_id,
        name=forge_id,
        tags=tags,
        machines=machines,
        mcp_servers=mcp or {},
        free_sessions=free,
    )


def test_the_caller_s_forge_wins_then_the_one_with_most_room() -> None:
    forges = [
        forge("own", Machine("a", ("gpu",), 2, 1)),
        forge("big", Machine("b", ("gpu",), 8, 8)),
        forge("small", Machine("c", ("gpu",), 4, 2)),
    ]

    assert choose(forges, Need(("gpu",)), own_forge_id="own").forge.forge_id == "own"
    assert choose(forges, Need(("gpu",)), own_forge_id="none").forge.forge_id == "big"


def test_two_tags_must_be_on_one_machine() -> None:
    split = [forge("f", Machine("a", ("gpu",), 1, 1), Machine("b", ("arm64",), 1, 1))]

    with pytest.raises(NoMachineError, match="No single machine has all of it"):
        choose(split, Need(("gpu", "arm64")), own_forge_id="f")


def test_forge_tags_cover_their_part_and_the_machine_the_rest() -> None:
    placed = choose(
        [forge("f", Machine("a", ("gpu",), 1, 1), tags=("lab",))],
        Need(("lab", "gpu")),
        own_forge_id="f",
    )

    assert placed.host_selector == {"tags": ["gpu"], "match": "all"}


def test_what_could_not_be_asked_is_named_in_a_refusal() -> None:
    with pytest.raises(NoMachineError, match="could not be asked: edge: down"):
        choose([], Need(("gpu",)), own_forge_id=str(uuid4()), unavailable=["edge: down"])
