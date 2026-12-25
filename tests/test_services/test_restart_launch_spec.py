"""A restart applies the launch spec the session was launched with."""

from __future__ import annotations

from uuid import UUID

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from tests.conftest import (
    InMemorySessionRepository,
    MockPodManager,
    make_session_participant_service,
)
from volundr.adapters.inbound.rest import create_router
from volundr.adapters.outbound.config_launch_specs import ConfigLaunchSpecProvider
from volundr.adapters.outbound.contributors.launch_spec import LaunchSpecContributor
from volundr.config import LaunchSpecConfig
from volundr.domain.models import GitSource, Session, SessionStatus
from volundr.domain.ports import SessionContext, SessionContribution, SessionContributor
from volundr.domain.services.launch_spec import LaunchSpecNotFoundError
from volundr.domain.services.session import SessionService
from volundr.domain.session_launch_spec import LAUNCH_SPEC_KEY, launch_spec_of


def _spec(name: str, **extra) -> LaunchSpecConfig:
    return LaunchSpecConfig(name=name, env_vars={"SPEC": name}, **extra)


class _Seen(SessionContributor):
    """Records the workload config contributors are shown."""

    name = "seen"

    def __init__(self) -> None:
        self.configs: list[dict] = []

    async def contribute(self, session: Session, context: SessionContext) -> SessionContribution:
        self.configs.append(dict(context.workload_config))
        return SessionContribution()


class _Specs(ConfigLaunchSpecProvider):
    def remove(self, name: str) -> None:
        """What an operator's config change does to a spec."""
        del self._specs[name]


class _Forge:
    def __init__(self, *specs: LaunchSpecConfig) -> None:
        self.sessions = InMemorySessionRepository()
        self.pods = MockPodManager()
        self.seen = _Seen()
        self.specs = _Specs(list(specs))
        self.service = SessionService(
            self.sessions,
            self.pods,
            launch_spec_provider=self.specs,
            provisioning_initial_delay=0,
            contributors=[LaunchSpecContributor(launch_spec_provider=self.specs), self.seen],
        )

    async def create(self) -> Session:
        return await self.service.create_session(name="s", model="m", source=GitSource())

    async def run(self, session: Session, **kwargs) -> str:
        """Start the session, stop it again, and say which spec was applied."""
        await self.service.start_session(session.id, **kwargs)
        await self.service._provisioning_tasks[session.id]
        applied = self.pods.start_calls[-1][1].values["envVars"][0]["value"]
        stored = await self.sessions.get(session.id)
        await self.sessions.update(stored.model_copy(update={"status": SessionStatus.STOPPED}))
        return applied


@pytest.fixture
def forge() -> _Forge:
    return _Forge(_spec("standard", is_default=True), _spec("max"), _spec("low"))


async def test_a_restart_applies_the_spec_of_the_launch(forge: _Forge) -> None:
    session = await forge.create()

    assert await forge.run(session, launch_spec="max") == "max"
    assert await forge.run(session) == "max"


async def test_a_named_spec_on_a_later_start_wins_and_is_kept(forge: _Forge) -> None:
    session = await forge.create()

    await forge.run(session, launch_spec="max")

    assert await forge.run(session, launch_spec="low") == "low"
    assert await forge.run(session) == "low"


async def test_a_launch_that_names_none_records_none(forge: _Forge) -> None:
    session = await forge.create()

    assert await forge.run(session) == "standard"
    assert launch_spec_of((await forge.sessions.get(session.id)).workload_config) is None


async def test_a_removed_spec_refuses_the_restart_and_changes_nothing(forge: _Forge) -> None:
    session = await forge.create()
    await forge.run(session, launch_spec="max")
    forge.specs.remove("max")
    stopped = await forge.sessions.get(session.id)

    with pytest.raises(LaunchSpecNotFoundError, match="'max' is not defined"):
        await forge.service.start_session(session.id)

    assert await forge.sessions.get(session.id) == stopped
    assert await forge.run(session, launch_spec="standard") == "standard"


async def test_contributors_never_see_the_record(forge: _Forge) -> None:
    session = await forge.create()

    await forge.run(session, launch_spec="max")
    await forge.run(session)

    assert forge.seen.configs
    assert all(LAUNCH_SPEC_KEY not in config for config in forge.seen.configs)


async def test_over_rest_a_caller_cannot_plant_the_record_and_a_gone_spec_is_422(
    forge: _Forge,
) -> None:
    app = FastAPI()
    app.include_router(
        create_router(
            session_service=forge.service,
            session_participant_service=make_session_participant_service(forge.service),
        )
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://forge") as client:
        planted = await client.post(
            "/api/v1/forge/sessions",
            json={"name": "planted", "workload_config": {LAUNCH_SPEC_KEY: "max"}},
        )
        assert planted.status_code == 201
        session_id = UUID(planted.json()["id"])
        await forge.service._provisioning_tasks[session_id]
        assert launch_spec_of((await forge.sessions.get(session_id)).workload_config) is None

        session = await forge.create()
        await forge.run(session, launch_spec="max")
        forge.specs.remove("max")
        restart = await client.post(f"/api/v1/forge/sessions/{session.id}/start")

    assert restart.status_code == 422
    assert restart.json()["detail"] == "Launch spec 'max' is not defined on this Forge"
