"""A launch that names a launch spec this Forge does not define is refused."""

from __future__ import annotations

import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.conftest import (
    InMemorySessionRepository,
    MockPodManager,
    make_session_participant_service,
)
from volundr.adapters.inbound.rest import create_router
from volundr.adapters.outbound.config_launch_specs import ConfigLaunchSpecProvider
from volundr.config import LaunchSpecConfig
from volundr.domain.models import Session, SessionStatus
from volundr.domain.services.session import SessionService


def _provider() -> ConfigLaunchSpecProvider:
    return ConfigLaunchSpecProvider([LaunchSpecConfig(name="standard", is_default=True)])


@pytest.fixture
def repository() -> InMemorySessionRepository:
    return InMemorySessionRepository()


@pytest.fixture
def client(repository: InMemorySessionRepository) -> TestClient:
    service = SessionService(repository, MockPodManager(), launch_spec_provider=_provider())
    app = FastAPI()
    app.include_router(
        create_router(
            session_service=service,
            session_participant_service=make_session_participant_service(service),
        )
    )
    return TestClient(app)


async def test_create_refuses_the_name_and_leaves_no_session(
    client: TestClient, repository: InMemorySessionRepository
) -> None:
    response = client.post(
        "/api/v1/forge/sessions", json={"name": "typo", "launch_spec": "standrad"}
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "Launch spec 'standrad' is not defined on this Forge"
    assert await repository.list() == []


async def test_start_refuses_the_name_and_leaves_the_session_stopped(
    client: TestClient, repository: InMemorySessionRepository
) -> None:
    session = await repository.create(
        Session(name="stopped", status=SessionStatus.STOPPED, model="m")
    )

    response = client.post(
        f"/api/v1/forge/sessions/{session.id}/start", json={"launch_spec": "gone"}
    )

    assert response.status_code == 422
    assert (await repository.get(session.id)).status is SessionStatus.STOPPED


def test_a_spec_with_setup_scripts_is_named_at_startup(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        ConfigLaunchSpecProvider(
            [
                LaunchSpecConfig(name="scripted", setup_scripts=["make deps"]),
                LaunchSpecConfig(name="plain"),
            ]
        )

    assert "'scripted' sets setup_scripts" in caplog.text
    assert "plain" not in caplog.text
