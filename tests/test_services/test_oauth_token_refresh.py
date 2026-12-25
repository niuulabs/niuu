"""Device-flow token refresh: the provider token endpoint is an explicitly mocked boundary."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import respx

from volundr.adapters.outbound.memory_integrations import InMemoryIntegrationRepository
from volundr.config import _default_integration_definitions
from volundr.domain.models import IntegrationConnection, IntegrationType, SecretType
from volundr.domain.services.client_credentials import ClientCredentialsMinter
from volundr.domain.services.integration_registry import (
    IntegrationRegistry,
    definitions_from_config,
)
from volundr.domain.services.oauth_clients import (
    SOURCE_CONFIGURED,
    OAuthClient,
    OAuthClientRegistry,
)
from volundr.domain.services.oauth_token_refresh import (
    REFRESH_FAILED_ERROR_CODE,
    OAuthTokenRefreshService,
    refresh_oauth_tokens_loop,
)

GITHUB_TOKEN_URL = "https://github.com/login/oauth/access_token"
GITLAB_TOKEN_URL = "https://gitlab.com/oauth/token"
JIRA_TOKEN_URL = "https://auth.atlassian.com/oauth/token"


class _CredentialStore:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str, str], dict] = {}

    async def get(self, owner_type, owner_id, name):
        item = self.items.get((owner_type, owner_id, name))
        if item is None:
            return None
        return SimpleNamespace(secret_type=item["secret_type"], metadata=item["metadata"])

    async def get_value(self, owner_type, owner_id, name):
        item = self.items.get((owner_type, owner_id, name))
        return dict(item["data"]) if item is not None else None

    async def list(self, owner_type, owner_id, secret_type=None):
        return [
            SimpleNamespace(name=name, secret_type=item["secret_type"], metadata=item["metadata"])
            for (kind, owner, name), item in self.items.items()
            if kind == owner_type and owner == owner_id
        ]

    async def store(self, owner_type, owner_id, name, secret_type, data, metadata=None):
        self.items[(owner_type, owner_id, name)] = {
            "secret_type": secret_type,
            "data": dict(data),
            "metadata": dict(metadata or {}),
        }
        return await self.get(owner_type, owner_id, name)


def _registry() -> IntegrationRegistry:
    return IntegrationRegistry(
        definitions_from_config([d.model_dump() for d in _default_integration_definitions()])
    )


def _connection(slug: str, name: str, *, owner: str = "user-1", enabled: bool = True):
    now = datetime.now(UTC)
    return IntegrationConnection(
        id=f"{slug}-{name}",
        owner_id=owner,
        integration_type=IntegrationType.SOURCE_CONTROL
        if slug in {"github", "gitlab"}
        else IntegrationType.AI_PROVIDER,
        adapter="x",
        credential_name=name,
        config={},
        enabled=enabled,
        created_at=now,
        updated_at=now,
        slug=slug,
    )


@pytest.fixture
def store() -> _CredentialStore:
    return _CredentialStore()


@pytest.fixture
def repo() -> InMemoryIntegrationRepository:
    return InMemoryIntegrationRepository()


def _clients(store, ids: dict[str, str], secrets: dict[str, str]) -> OAuthClientRegistry:
    return OAuthClientRegistry(
        credential_store=store,
        integration_registry=_registry(),
        configured={
            slug: OAuthClient(
                slug=slug,
                client_id=client_id,
                client_secret=secrets.get(slug, ""),
                source=SOURCE_CONFIGURED,
            )
            for slug, client_id in ids.items()
        },
    )


def _service(repo, store, **kwargs) -> OAuthTokenRefreshService:
    ids = kwargs.pop("client_ids", {"github": "Iv1.app", "gitlab": "glpub"})
    secrets = kwargs.pop("client_secrets", {})
    return OAuthTokenRefreshService(
        integration_repository=repo,
        integration_registry=_registry(),
        credential_store=store,
        clients=_clients(store, ids, secrets),
        client_credentials_minter=ClientCredentialsMinter(request_timeout=5.0),
        **kwargs,
    )


async def _seed(repo, store, slug, name, *, expires_in: timedelta, **extra):
    await repo.save_connection(_connection(slug, name, **extra))
    await store.store(
        "user",
        "user-1",
        name,
        SecretType.OAUTH_TOKEN,
        {
            "token": "old-token",
            "refresh_token": "old-refresh",
            "expires_at": (datetime.now(UTC) + expires_in).isoformat(),
        },
        {"source": "credential_enrollment", "auth_state": "active"},
    )


@pytest.mark.asyncio
@respx.mock
async def test_refreshes_a_token_that_is_about_to_expire(repo, store) -> None:
    await _seed(repo, store, "gitlab", "gitlab-signin", expires_in=timedelta(minutes=3))
    route = respx.post(GITLAB_TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "new-token",
                "refresh_token": "new-refresh",
                "expires_in": 7200,
            },
        )
    )

    report = await _service(repo, store).refresh_due()

    assert report.refreshed == ["gitlab/user-1/gitlab-signin"]
    assert report.failed == []
    sent = dict(httpx.QueryParams(route.calls.last.request.content.decode()))
    assert sent == {
        "grant_type": "refresh_token",
        "refresh_token": "old-refresh",
        "client_id": "glpub",
    }
    item = store.items[("user", "user-1", "gitlab-signin")]
    assert item["data"]["token"] == "new-token"
    assert item["data"]["refresh_token"] == "new-refresh"
    expires = datetime.fromisoformat(item["data"]["expires_at"])
    assert timedelta(hours=1, minutes=55) < expires - datetime.now(UTC) <= timedelta(hours=2)
    assert item["metadata"]["auth_state"] == "active"
    assert item["metadata"]["auth_expires_at"] == item["data"]["expires_at"]
    assert item["metadata"]["source"] == "credential_enrollment"


@pytest.mark.asyncio
@respx.mock
async def test_github_refresh_carries_the_app_secret_when_configured(repo, store) -> None:
    await _seed(repo, store, "github", "github-signin", expires_in=timedelta(minutes=1))
    route = respx.post(GITHUB_TOKEN_URL).mock(
        return_value=httpx.Response(200, json={"access_token": "gh-new", "expires_in": 28800})
    )

    report = await _service(repo, store, client_secrets={"github": "shh"}).refresh_due()

    assert report.refreshed == ["github/user-1/github-signin"]
    sent = dict(httpx.QueryParams(route.calls.last.request.content.decode()))
    assert sent["client_secret"] == "shh"
    assert route.calls.last.request.headers["accept"] == "application/json"
    item = store.items[("user", "user-1", "github-signin")]
    # GitHub answers without a new refresh token; the old one stays usable.
    assert item["data"]["refresh_token"] == "old-refresh"


@pytest.mark.asyncio
@respx.mock
async def test_jira_refresh_uses_json_and_updates_the_access_token_field(repo, store) -> None:
    await repo.save_connection(_connection("jira", "jira-signin"))
    await store.store(
        "user",
        "user-1",
        "jira-signin",
        SecretType.OAUTH_TOKEN,
        {
            "access_token": "old-access",
            "refresh_token": "old-refresh",
            "expires_at": (datetime.now(UTC) + timedelta(minutes=1)).isoformat(),
        },
        {"source": "oauth2", "auth_state": "active"},
    )
    route = respx.post(JIRA_TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "new-access",
                "refresh_token": "new-refresh",
                "expires_in": 3600,
            },
        )
    )

    report = await _service(
        repo,
        store,
        client_ids={"jira": "jira-client"},
        client_secrets={"jira": "jira-secret"},
    ).refresh_due()

    assert report.refreshed == ["jira/user-1/jira-signin"]
    assert route.calls.last.request.headers["content-type"] == "application/json"
    assert route.calls.last.request.content
    item = store.items[("user", "user-1", "jira-signin")]
    assert item["data"]["access_token"] == "new-access"
    assert item["data"]["refresh_token"] == "new-refresh"


@pytest.mark.asyncio
@respx.mock
async def test_refreshes_with_the_accounts_own_application(repo, store) -> None:
    await _seed(repo, store, "gitlab", "gitlab-work", expires_in=timedelta(minutes=1))
    work = await repo.get_connection("gitlab-gitlab-work")
    await repo.save_connection(replace(work, config={"oauth_app": "work-org"}))
    service = _service(repo, store)
    await service._clients.register(
        "gitlab", "glwork", app="work-org", base_url="https://git.example.com"
    )
    route = respx.post("https://git.example.com/oauth/token").mock(
        return_value=httpx.Response(200, json={"access_token": "t", "expires_in": 7200})
    )

    report = await service.refresh_due()

    assert report.refreshed == ["gitlab/user-1/gitlab-work"]
    sent = dict(httpx.QueryParams(route.calls.last.request.content.decode()))
    assert sent["client_id"] == "glwork"


@pytest.mark.asyncio
@respx.mock
async def test_skips_tokens_that_are_not_due_or_cannot_refresh(repo, store) -> None:
    await _seed(repo, store, "gitlab", "fresh", expires_in=timedelta(hours=1))
    await _seed(repo, store, "gitlab", "disabled", expires_in=timedelta(minutes=1), enabled=False)
    await _seed(repo, store, "anthropic", "claude-signin", expires_in=timedelta(minutes=1))
    await repo.save_connection(_connection("github", "github-pat"))
    await store.store("user", "user-1", "github-pat", SecretType.API_KEY, {"token": "ghp"}, {})
    route = respx.post(GITLAB_TOKEN_URL)

    report = await _service(repo, store).refresh_due()

    assert report.refreshed == []
    assert report.failed == []
    assert not route.called


@pytest.mark.asyncio
@respx.mock
async def test_a_rejected_refresh_flips_the_connection_to_sign_in_needed(repo, store) -> None:
    await _seed(repo, store, "gitlab", "gitlab-signin", expires_in=timedelta(minutes=1))
    respx.post(GITLAB_TOKEN_URL).mock(
        return_value=httpx.Response(
            400, json={"error": "invalid_grant", "error_description": "revoked"}
        )
    )

    report = await _service(repo, store).refresh_due()

    assert report.failed == ["gitlab/user-1/gitlab-signin"]
    item = store.items[("user", "user-1", "gitlab-signin")]
    assert item["data"]["token"] == "old-token"
    assert item["metadata"]["auth_state"] == "auth_required"
    assert item["metadata"]["auth_error_code"] == REFRESH_FAILED_ERROR_CODE


@pytest.mark.asyncio
@respx.mock
async def test_a_missing_client_id_is_a_failure_not_a_silent_skip(repo, store) -> None:
    await _seed(repo, store, "gitlab", "gitlab-signin", expires_in=timedelta(minutes=1))
    route = respx.post(GITLAB_TOKEN_URL)

    report = await _service(repo, store, client_ids={"github": "Iv1.app"}).refresh_due()

    assert report.failed == ["gitlab/user-1/gitlab-signin"]
    assert not route.called
    item = store.items[("user", "user-1", "gitlab-signin")]
    assert item["metadata"]["auth_state"] == "auth_required"


@pytest.mark.asyncio
async def test_loop_runs_until_cancelled_and_survives_an_iteration_error() -> None:
    service = AsyncMock()
    service.refresh_due.side_effect = [
        RuntimeError("boom"),
        SimpleNamespace(refreshed=["a"], failed=[]),
        SimpleNamespace(refreshed=[], failed=[]),
    ]
    real_sleep = asyncio.sleep
    naps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        naps.append(seconds)
        await real_sleep(0)

    with patch("volundr.domain.services.oauth_token_refresh.asyncio.sleep", new=fake_sleep):
        task = asyncio.create_task(refresh_oauth_tokens_loop(service, interval_seconds=7))
        for _ in range(50):
            await real_sleep(0)
            if service.refresh_due.call_count >= 3:
                break
        task.cancel()
        await task  # the loop swallows its own cancellation and returns

    assert service.refresh_due.call_count >= 3
    assert naps[:2] == [7, 7]


async def test_legacy_refresher_never_reads_engine_managed_tokens(repo, store):
    await _seed(repo, store, "gitlab", "gitlab-signin", expires_in=timedelta(seconds=0))
    store.items[("user", "user-1", "gitlab-signin")]["metadata"]["renewal_owner"] = (
        "openbao_oauthapp"
    )
    store.get_value = AsyncMock(side_effect=AssertionError("Engine owns renewal"))
    report = await _service(repo, store).refresh_due()
    assert report.refreshed == report.failed == []
    store.get_value.assert_not_called()


def _team_jira_connection(project_id: str = "proj-1") -> IntegrationConnection:
    now = datetime.now(UTC)
    return IntegrationConnection(
        id="jira-team",
        owner_id=f"project:{project_id}",
        integration_type=IntegrationType.ISSUE_TRACKER,
        adapter="x",
        credential_name="jira-team-cred",
        config={"cloud_id": "cloud-1"},
        enabled=True,
        created_at=now,
        updated_at=now,
        slug="jira",
        project_id=project_id,
    )


async def _seed_team_jira(repo, store, *, expires_in: timedelta | None, access_token="old-access"):
    await repo.save_connection(_team_jira_connection())
    data = {"client_id": "svc-id", "client_secret": "svc-secret"}
    if access_token:
        data["access_token"] = access_token
    if expires_in is not None:
        data["expires_at"] = (datetime.now(UTC) + expires_in).isoformat()
    await store.store(
        "project", "proj-1", "jira-team-cred", SecretType.API_KEY, data, {"auth_state": "active"}
    )


@pytest.mark.asyncio
@respx.mock
async def test_a_team_service_account_token_is_reminted_before_it_expires(repo, store) -> None:
    await _seed_team_jira(repo, store, expires_in=timedelta(minutes=2))
    route = respx.post(JIRA_TOKEN_URL).mock(
        return_value=httpx.Response(200, json={"access_token": "new-access", "expires_in": 3600})
    )

    report = await _service(repo, store).refresh_due()

    assert report.refreshed == ["jira/project:proj-1/jira-team-cred"]
    sent = json.loads(route.calls.last.request.content)
    assert sent["grant_type"] == "client_credentials"
    assert sent["client_id"] == "svc-id"
    assert sent["audience"] == "api.atlassian.com"
    item = store.items[("project", "proj-1", "jira-team-cred")]
    assert item["data"]["access_token"] == "new-access"
    assert item["data"]["client_secret"] == "svc-secret"
    assert datetime.fromisoformat(item["data"]["expires_at"]) > datetime.now(UTC) + timedelta(
        minutes=50
    )
    assert item["metadata"]["auth_state"] == "active"


@pytest.mark.asyncio
@respx.mock
async def test_a_team_service_account_without_a_minted_token_is_minted(repo, store) -> None:
    await _seed_team_jira(repo, store, expires_in=None, access_token="")
    respx.post(JIRA_TOKEN_URL).mock(
        return_value=httpx.Response(200, json={"access_token": "first", "expires_in": 3600})
    )

    report = await _service(repo, store).refresh_due()

    assert report.refreshed == ["jira/project:proj-1/jira-team-cred"]
    assert store.items[("project", "proj-1", "jira-team-cred")]["data"]["access_token"] == "first"


@pytest.mark.asyncio
@respx.mock
async def test_a_team_service_account_token_that_is_fresh_is_left_alone(repo, store) -> None:
    await _seed_team_jira(repo, store, expires_in=timedelta(hours=1))
    route = respx.post(JIRA_TOKEN_URL)

    report = await _service(repo, store).refresh_due()

    assert report.refreshed == []
    assert report.failed == []
    assert not route.called


@pytest.mark.asyncio
@respx.mock
async def test_a_rejected_mint_flips_the_team_connection_to_sign_in_needed(repo, store) -> None:
    await _seed_team_jira(repo, store, expires_in=timedelta(minutes=1))
    respx.post(JIRA_TOKEN_URL).mock(
        return_value=httpx.Response(401, json={"error": "access_denied"})
    )

    report = await _service(repo, store).refresh_due()

    assert report.failed == ["jira/project:proj-1/jira-team-cred"]
    item = store.items[("project", "proj-1", "jira-team-cred")]
    assert item["data"]["access_token"] == "old-access"
    assert item["metadata"]["auth_state"] == "auth_required"
    assert item["metadata"]["auth_error_code"] == REFRESH_FAILED_ERROR_CODE


# ---------------------------------------------------------------------------------------------
# refresh_connection: an MCP reconnect renews one sign-in now, due or not


@pytest.mark.asyncio
@respx.mock
async def test_a_reconnect_renews_a_sign_in_that_is_not_due_yet(repo, store) -> None:
    await _seed(repo, store, "gitlab", "gitlab-signin", expires_in=timedelta(hours=1))
    respx.post(GITLAB_TOKEN_URL).mock(
        return_value=httpx.Response(200, json={"access_token": "new-token", "expires_in": 7200})
    )
    connection = await repo.get_connection("gitlab-gitlab-signin")

    assert await _service(repo, store).refresh_connection(connection) is None

    assert store.items[("user", "user-1", "gitlab-signin")]["data"]["token"] == "new-token"


@pytest.mark.asyncio
@respx.mock
async def test_a_refused_renewal_says_so_and_flips_the_connection(repo, store) -> None:
    await _seed(repo, store, "gitlab", "gitlab-signin", expires_in=timedelta(hours=1))
    respx.post(GITLAB_TOKEN_URL).mock(
        return_value=httpx.Response(400, json={"error": "invalid_grant"})
    )
    connection = await repo.get_connection("gitlab-gitlab-signin")

    reason = await _service(repo, store).refresh_connection(connection)

    assert reason == "the provider refused the refresh"
    item = store.items[("user", "user-1", "gitlab-signin")]
    assert item["metadata"]["auth_state"] == "auth_required"


@pytest.mark.asyncio
async def test_a_sign_in_with_nothing_to_renew_is_left_alone(repo, store) -> None:
    service = _service(repo, store)
    # No definition for the slug, or one without OAuth: nothing to do.
    assert await service.refresh_connection(_connection("nosuch", "x")) is None
    assert await service.refresh_connection(_connection("anthropic", "x")) is None
    # A definition with OAuth but no stored token, or no refresh token.
    assert await service.refresh_connection(_connection("gitlab", "missing")) == (
        "the sign-in has no token"
    )
    await store.store("user", "user-1", "plain", SecretType.OAUTH_TOKEN, {"token": "t"}, {})
    assert await service.refresh_connection(_connection("gitlab", "plain")) is None


@pytest.mark.asyncio
async def test_an_engine_renewed_sign_in_is_read_through_the_engine(repo, store) -> None:
    await _seed(repo, store, "gitlab", "gitlab-signin", expires_in=timedelta(seconds=0))
    store.items[("user", "user-1", "gitlab-signin")]["metadata"]["renewal_owner"] = (
        "openbao_oauthapp"
    )
    connection = await repo.get_connection("gitlab-gitlab-signin")
    service = _service(repo, store)

    assert await service.refresh_connection(connection) is None

    store.get_value = AsyncMock(side_effect=RuntimeError("grant revoked"))
    assert await service.refresh_connection(connection) == (
        "the sign-in could not be renewed (RuntimeError)"
    )
    store.get_value = AsyncMock(return_value=None)
    assert await service.refresh_connection(connection) == "the sign-in has no token"
