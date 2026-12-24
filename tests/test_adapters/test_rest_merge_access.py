"""Merging writes to the Git host, so the platform's own credentials are for admins."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from identity.adapters.identity import AllowAllIdentityAdapter
from niuu.adapters.inbound.rest_repos import create_repos_router
from niuu.adapters.memory_credential_store import MemoryCredentialStore
from niuu.domain.services.repo import RepoService
from niuu.ports.git import GitProvider, GitWorkflowProvider
from volundr.adapters.inbound.rest_git import create_git_router
from volundr.domain.services.user_integration import UserIntegrationService

REPO = "https://github.com/acme/widgets"
FORGE_MERGE = "/api/v1/forge/repos/prs/7/merge"
SHARED_MERGE = "/api/v1/niuu/repos/prs/7/merge"


class _Host(GitProvider, GitWorkflowProvider):
    """A Git host that lists repositories and merges pull requests."""


def _provider() -> MagicMock:
    provider = MagicMock(spec=_Host)
    provider.supports.return_value = True
    provider.merge_pull_request = AsyncMock(return_value=True)
    return provider


def _as(role: str) -> dict[str, str]:
    return {"x-auth-user-id": "someone", "x-auth-roles": role}


def _client(*routers) -> TestClient:
    app = FastAPI()
    app.state.identity = AllowAllIdentityAdapter(user_repository=MagicMock())
    for router in routers:
        app.include_router(router)
    return TestClient(app)


@pytest.fixture
def platform() -> MagicMock:
    return _provider()


@pytest.fixture
def forge(platform: MagicMock) -> tuple[TestClient, MagicMock]:
    workflow = MagicMock()
    workflow.merge_pr = AsyncMock(return_value=True)
    return _client(create_git_router(workflow, session_service=MagicMock())), workflow


def _shared_client(platform: MagicMock, own: MagicMock | None) -> TestClient:
    integration_repo = MagicMock()
    integration_repo.list_connections = AsyncMock(return_value=[])
    user_integration = UserIntegrationService(
        shared_git_providers=[platform],
        integration_repo=integration_repo,
        integration_registry=MagicMock(),
        credential_store=MemoryCredentialStore(),
    )
    if own is not None:
        user_integration._instantiate_providers = AsyncMock(return_value=[own])
    registry = MagicMock()
    registry.get_provider.return_value = platform
    repos = RepoService(registry, user_integration=user_integration)
    return _client(create_repos_router(repos))


@pytest.mark.parametrize("role", ["volundr:developer", "volundr:viewer"])
def test_forge_merge_is_refused_without_admin(forge, role: str) -> None:
    client, workflow = forge

    response = client.post(FORGE_MERGE, params={"repo_url": REPO}, json={}, headers=_as(role))

    assert response.status_code == 403
    workflow.merge_pr.assert_not_awaited()


def test_forge_merge_is_allowed_to_an_admin(forge) -> None:
    client, workflow = forge

    response = client.post(
        FORGE_MERGE, params={"repo_url": REPO}, json={}, headers=_as("volundr:admin")
    )

    assert response.status_code == 200
    workflow.merge_pr.assert_awaited_once()


def test_shared_merge_is_refused_without_an_account_of_ones_own(platform: MagicMock) -> None:
    client = _shared_client(platform, own=None)

    response = client.post(
        SHARED_MERGE, params={"repo_url": REPO}, headers=_as("volundr:developer")
    )

    assert response.status_code == 403
    assert "Connect your own Git account" in response.json()["detail"]
    platform.merge_pull_request.assert_not_awaited()


def test_shared_merge_uses_the_callers_own_account(platform: MagicMock) -> None:
    own = _provider()
    client = _shared_client(platform, own=own)

    response = client.post(
        SHARED_MERGE, params={"repo_url": REPO}, headers=_as("volundr:developer")
    )

    assert response.status_code == 200
    own.merge_pull_request.assert_awaited_once()
    platform.merge_pull_request.assert_not_awaited()


def test_shared_merge_may_use_platform_credentials_as_admin(platform: MagicMock) -> None:
    client = _shared_client(platform, own=None)

    response = client.post(SHARED_MERGE, params={"repo_url": REPO}, headers=_as("volundr:admin"))

    assert response.status_code == 200
    platform.merge_pull_request.assert_awaited_once()
