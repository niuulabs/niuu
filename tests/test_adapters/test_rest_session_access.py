"""Every route that reads or changes a session's content checks the caller first."""

from __future__ import annotations

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from identity.adapters.cedar import CedarAuthorizationAdapter
from niuu.domain.models import Principal
from tests.conftest import (
    InMemorySessionRepository,
    MockPodManager,
    make_session_participant_service,
)
from volundr.adapters.inbound.rest import create_router
from volundr.adapters.inbound.rest_git import create_git_router
from volundr.adapters.inbound.rest_local_git import create_local_git_router
from volundr.domain.models import Session, SessionStatus
from volundr.domain.services import SessionService

OWNER = "owner-1"
OTHER_DEVELOPER = "developer-2"
VIEWER = "viewer-3"

_ROLES = {
    OWNER: ["volundr:developer"],
    OTHER_DEVELOPER: ["volundr:developer"],
    VIEWER: ["volundr:viewer"],
}

READ_ROUTES = [
    ("get", "transcript"),
    ("get", "transcript/download"),
    ("get", "archive"),
    ("get", "logs"),
    ("get", "logs/aggregate"),
    ("get", "files"),
    ("get", "files/download"),
    ("get", "pr"),
    ("get", "diff/files"),
    ("get", "diff?path=a.txt"),
    ("get", "commits"),
]

WRITE_ROUTES = [
    ("post", "files/upload"),
    ("put", "files/upload"),
    ("post", "files/mkdir"),
    ("delete", "files"),
]


async def _principal_from_header(request: Request) -> Principal:
    user_id = request.headers["x-test-user"]
    return Principal(
        user_id=user_id,
        email=f"{user_id}@example.test",
        tenant_id="default",
        roles=_ROLES[user_id],
    )


@pytest.fixture
def git_workflow() -> AsyncMock:
    workflow = AsyncMock()
    workflow.create_pr_from_session.side_effect = ValueError("no repository")
    return workflow


@pytest.fixture
def git_workspace() -> AsyncMock:
    workspace = AsyncMock()
    workspace.diff_files.return_value = []
    workspace.file_diff.return_value = None
    workspace.commit_log.return_value = []
    workspace.pr_status.return_value = None
    return workspace


@pytest.fixture
async def session() -> Session:
    return Session(
        id=uuid4(),
        name="owned",
        model="model",
        owner_id=OWNER,
        tenant_id="default",
        status=SessionStatus.STOPPED,
    )


@pytest.fixture
async def client(monkeypatch, session, git_workflow, git_workspace) -> TestClient:
    monkeypatch.setattr(
        "volundr.adapters.inbound.auth.extract_principal",
        _principal_from_header,
    )
    repository = InMemorySessionRepository()
    await repository.create(session)
    service = SessionService(
        repository=repository,
        pod_manager=MockPodManager(),
        validate_repos=False,
        authorization=CedarAuthorizationAdapter(),
    )
    app = FastAPI()
    app.state.identity = AsyncMock()
    app.include_router(
        create_router(
            service,
            session_participant_service=make_session_participant_service(service),
        )
    )
    app.include_router(
        create_local_git_router(git_workspace, repository, session_service=service),
    )
    app.include_router(create_git_router(git_workflow, session_service=service))
    return TestClient(app, raise_server_exceptions=False)


def _call(client: TestClient, session: Session, method: str, route: str, user: str):
    return client.request(
        method.upper(),
        f"/api/v1/forge/sessions/{session.id}/{route}",
        headers={"x-test-user": user},
    )


@pytest.mark.parametrize(("method", "route"), READ_ROUTES + WRITE_ROUTES)
def test_another_developer_is_refused(client, session, method, route):
    response = _call(client, session, method, route, OTHER_DEVELOPER)

    assert response.status_code == 403


@pytest.mark.parametrize(("method", "route"), READ_ROUTES + WRITE_ROUTES)
def test_the_owner_is_not_refused(client, session, method, route):
    response = _call(client, session, method, route, OWNER)

    assert response.status_code not in (401, 403)


@pytest.mark.parametrize(("method", "route"), READ_ROUTES)
def test_a_viewer_may_read(client, session, method, route):
    response = _call(client, session, method, route, VIEWER)

    assert response.status_code not in (401, 403)


@pytest.mark.parametrize(("method", "route"), WRITE_ROUTES)
def test_a_viewer_may_not_write(client, session, method, route):
    response = _call(client, session, method, route, VIEWER)

    assert response.status_code == 403


def _open_pull_request(client: TestClient, session_id: str, user: str):
    return client.post(
        "/api/v1/forge/repos/prs",
        json={"session_id": session_id, "title": "Change"},
        headers={"x-test-user": user},
    )


def test_another_developer_cannot_open_a_pull_request(client, session, git_workflow):
    response = _open_pull_request(client, str(session.id), OTHER_DEVELOPER)

    assert response.status_code == 403
    git_workflow.create_pr_from_session.assert_not_called()


def test_the_owner_can_open_a_pull_request(client, session, git_workflow):
    _open_pull_request(client, str(session.id), OWNER)

    git_workflow.create_pr_from_session.assert_awaited_once()
