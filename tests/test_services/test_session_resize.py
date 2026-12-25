"""Resizing a session's CPU and memory: the service, its stored size and the REST route."""

from __future__ import annotations

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from identity.adapters.identity import AllowAllIdentityAdapter
from tests.conftest import (
    InMemorySessionRepository,
    MockPodManager,
    make_session_participant_service,
)
from volundr.adapters.inbound.rest import create_router
from volundr.domain.models import Principal, Session, SessionStatus
from volundr.domain.ports import SessionContext, SessionContribution, SessionContributor
from volundr.domain.services import StatsService
from volundr.domain.services.session import (
    SessionAccessDeniedError,
    SessionNotFoundError,
    SessionService,
    SessionStateError,
)
from volundr.domain.session_resize import (
    RESOURCE_CONFIG_KEY,
    ResizeNotSupportedError,
    ResizeRefusedError,
    ResizeRequest,
    ResizeResult,
    ResizeState,
)


def _applied(**requested: str) -> ResizeResult:
    return ResizeResult(
        state=ResizeState.APPLIED,
        container="skuld",
        previous={"memory": "4Gi"},
        requested=requested,
        allocated=requested,
        message="The container runs at the new size",
    )


class ResizingPodManager(MockPodManager):
    def __init__(self) -> None:
        super().__init__()
        self.resize_calls: list[tuple[Session, ResizeRequest]] = []
        self.result = _applied(memory="8Gi")
        self.error: Exception | None = None

    async def resize(self, session: Session, request: ResizeRequest) -> ResizeResult:
        self.resize_calls.append((session, request))
        if self.error is not None:
            raise self.error
        return self.result


class SeesResources(SessionContributor):
    def __init__(self) -> None:
        self.seen: list[dict] = []

    @property
    def name(self) -> str:
        return "sees-resources"

    async def contribute(self, session: Session, context: SessionContext) -> SessionContribution:
        self.seen.append(dict(context.resource_config or {}))
        return SessionContribution()


async def _world(status: SessionStatus = SessionStatus.RUNNING, **service: object):
    repository = InMemorySessionRepository()
    pods = ResizingPodManager()
    session = await repository.create(Session(name="worker", owner_id="user-1", status=status))
    return SessionService(repository, pods, **service), repository, pods, session


async def test_a_running_session_is_resized_in_its_pod_and_keeps_the_size() -> None:
    service, repository, pods, session = await _world()
    result = await service.resize_session(session.id, ResizeRequest(memory="8Gi"))
    assert result.state is ResizeState.APPLIED
    assert pods.resize_calls == [(session, ResizeRequest(memory="8Gi"))]
    assert "again" in result.message
    stored = await repository.get(session.id)
    assert stored.workload_config[RESOURCE_CONFIG_KEY] == {"memory": "8Gi"}
    assert stored.status is SessionStatus.RUNNING  # nothing restarted


async def test_a_later_resize_keeps_what_it_did_not_change() -> None:
    service, repository, pods, session = await _world()
    await service.resize_session(session.id, ResizeRequest(memory="8Gi"))
    pods.result = _applied(cpu="4")
    await service.resize_session(session.id, ResizeRequest(cpu="4"))
    stored = await repository.get(session.id)
    assert stored.workload_config[RESOURCE_CONFIG_KEY] == {"memory": "8Gi", "cpu": "4"}


@pytest.mark.parametrize(
    "error",
    [
        ResizeRefusedError("Kubernetes reports the resize Deferred", state="deferred"),
        ResizeRefusedError("This lowers memory: send allow_decrease"),
        ResizeNotSupportedError("This runtime cannot resize"),
    ],
)
async def test_a_refused_resize_keeps_nothing(error: Exception) -> None:
    service, repository, pods, session = await _world()
    pods.error = error
    with pytest.raises(type(error)):
        await service.resize_session(session.id, ResizeRequest(memory="8Gi"))
    stored = await repository.get(session.id)
    assert RESOURCE_CONFIG_KEY not in stored.workload_config


@pytest.mark.parametrize("status", [SessionStatus.STOPPED, SessionStatus.CREATED])
async def test_a_session_that_is_not_running_only_keeps_the_size(status: SessionStatus) -> None:
    service, repository, pods, session = await _world(status)
    result = await service.resize_session(session.id, ResizeRequest(memory="8Gi", cpu="2"))
    assert result.state is ResizeState.STORED
    assert result.requested == {"memory": "8Gi", "cpu": "2"}
    assert pods.resize_calls == []
    stored = await repository.get(session.id)
    assert stored.workload_config[RESOURCE_CONFIG_KEY] == {"memory": "8Gi", "cpu": "2"}


@pytest.mark.parametrize(
    "status", [SessionStatus.STARTING, SessionStatus.PROVISIONING, SessionStatus.STOPPING]
)
async def test_a_session_between_states_is_refused(status: SessionStatus) -> None:
    service, _, pods, session = await _world(status)
    with pytest.raises(SessionStateError):
        await service.resize_session(session.id, ResizeRequest(memory="8Gi"))
    assert pods.resize_calls == []


async def test_a_runtime_without_pods_says_so() -> None:
    repository = InMemorySessionRepository()
    session = await repository.create(
        Session(name="mac", owner_id="user-1", status=SessionStatus.RUNNING)
    )
    service = SessionService(repository, MockPodManager())
    with pytest.raises(ResizeNotSupportedError, match="MockPodManager cannot resize"):
        await service.resize_session(session.id, ResizeRequest(memory="8Gi"))


async def test_an_unreadable_size_is_refused_before_the_pod_is_asked() -> None:
    service, _, pods, session = await _world()
    with pytest.raises(ResizeRefusedError, match="Kubernetes quantity"):
        await service.resize_session(session.id, ResizeRequest(memory="lots"))
    with pytest.raises(ResizeRefusedError, match="memory or cpu"):
        await service.resize_session(session.id, ResizeRequest())
    assert pods.resize_calls == []


async def test_an_unknown_session_and_a_stranger() -> None:
    service, _, _, session = await _world()
    with pytest.raises(SessionNotFoundError):
        await service.resize_session(uuid4(), ResizeRequest(memory="8Gi"))
    guarded, _, pods, other = await _world(authorization=_Deny())
    stranger = Principal(user_id="x", email="", tenant_id="t", roles=[])
    with pytest.raises(SessionAccessDeniedError):
        await guarded.resize_session(other.id, ResizeRequest(memory="8Gi"), principal=stranger)
    assert pods.resize_calls == []


class _Deny:
    async def is_allowed(self, principal, action, resource) -> bool:
        assert action == "update"  # the same permission as changing the session
        return False


async def test_the_next_start_runs_at_the_size_the_session_was_resized_to() -> None:
    contributor = SeesResources()
    service, repository, pods, session = await _world(contributors=[contributor])
    await service.resize_session(session.id, ResizeRequest(memory="8Gi"))
    stopped = (await repository.get(session.id)).with_status(SessionStatus.STOPPED)
    await repository.update(stopped)
    await service.start_session(session.id)
    await service._provisioning_tasks[session.id]
    assert contributor.seen[-1] == {"memory": "8Gi"}
    # An explicit size at a start still wins, and is the one kept.
    again = (await repository.get(session.id)).with_status(SessionStatus.STOPPED)
    await repository.update(again)
    await service.start_session(session.id, resource_config={"memory": "2Gi"})
    await service._provisioning_tasks[session.id]
    assert contributor.seen[-1] == {"memory": "2Gi"}
    assert (await repository.get(session.id)).workload_config[RESOURCE_CONFIG_KEY] == {
        "memory": "2Gi"
    }


# ------------------------------------------------------------------------ REST


class _Client:
    def __init__(self) -> None:
        self.repository = InMemorySessionRepository()
        self.pods = ResizingPodManager()
        service = SessionService(self.repository, self.pods)
        app = FastAPI()
        app.state.identity = AllowAllIdentityAdapter(user_repository=AsyncMock())
        app.include_router(
            create_router(
                session_service=service,
                stats_service=StatsService(AsyncMock(), service),
                pricing_provider=AsyncMock(),
                device_repository=AsyncMock(),
                session_participant_service=make_session_participant_service(service),
            )
        )
        self.http = TestClient(app)

    async def running(self) -> Session:
        return await self.repository.create(
            Session(name="worker", owner_id="user-1", status=SessionStatus.RUNNING)
        )

    def patch(self, session_id, body: dict):
        return self.http.patch(f"/api/v1/forge/sessions/{session_id}/resources", json=body)


async def test_the_route_answers_with_the_pods_state() -> None:
    client = _Client()
    session = await client.running()
    response = client.patch(session.id, {"memory": "8Gi", "wait_seconds": 3})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["state"] == "applied" and body["container"] == "skuld"
    assert body["previous"] == {"memory": "4Gi"} and body["allocated"] == {"memory": "8Gi"}
    assert body["restarted"] is False
    sent = client.pods.resize_calls[0][1]
    assert (sent.memory, sent.cpu, sent.wait_seconds) == ("8Gi", None, 3.0)
    assert (sent.allow_decrease, sent.allow_restart) == (False, False)


async def test_the_route_passes_the_flags_on() -> None:
    client = _Client()
    session = await client.running()
    client.patch(session.id, {"memory": "2Gi", "allow_decrease": True, "allow_restart": True})
    sent = client.pods.resize_calls[0][1]
    assert sent.allow_decrease is True and sent.allow_restart is True


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (ResizeRefusedError("Kubernetes reports the resize Deferred", state="deferred"), 409),
        (ResizeRefusedError("Kubernetes reports the resize Infeasible", state="infeasible"), 409),
        (ResizeRefusedError("This lowers memory: send allow_decrease"), 422),
        (ResizeNotSupportedError("A Mac-host session has no pod to resize"), 422),
    ],
)
async def test_the_route_refuses_with_the_reason(error: Exception, code: int) -> None:
    client = _Client()
    session = await client.running()
    client.pods.error = error
    response = client.patch(session.id, {"memory": "8Gi"})
    assert response.status_code == code
    assert str(error) in response.json()["detail"]


async def test_the_route_refuses_what_it_cannot_do() -> None:
    client = _Client()
    session = await client.running()
    assert client.patch(uuid4(), {"memory": "8Gi"}).status_code == 404
    assert client.patch(session.id, {}).status_code == 422
    assert client.patch(session.id, {"memory": "8Gi", "restart": True}).status_code == 422
    assert client.patch(session.id, {"memory": "8Gi", "wait_seconds": -1}).status_code == 422
    stopping = await client.repository.create(
        Session(name="going", owner_id="user-1", status=SessionStatus.STOPPING)
    )
    assert client.patch(stopping.id, {"memory": "8Gi"}).status_code == 409
    assert client.pods.resize_calls == []
