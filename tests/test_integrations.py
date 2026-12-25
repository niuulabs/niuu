"""Tests for integration management (NIU-107)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from niuu.adapters.http_integrations import (
    HTTPIntegrationRepository,
    UnsupportedIntegrationQueryError,
)
from niuu.domain.connection_adapters import ConnectionAdapters
from tracker.ports import IssueTrackerProvider
from volundr.adapters.inbound.rest_integrations import (
    CredentialEnrollmentResponse,
    create_integrations_router,
)
from volundr.adapters.outbound.jira import JiraAdapter
from volundr.adapters.outbound.memory_integrations import InMemoryIntegrationRepository
from volundr.domain.models import (
    CredentialEnrollment,
    CredentialEnrollmentState,
    IntegrationConnection,
    Principal,
    TrackerIssue,
)
from volundr.domain.ports import CredentialStorePort
from volundr.domain.services.credential_enrollment import (
    CredentialEnrollmentError,
    CredentialEnrollmentService,
)
from volundr.domain.services.integration_registry import (
    IntegrationRegistry,
    definitions_from_config,
)
from volundr.domain.services.tracker import TrackerService
from volundr.domain.services.tracker_factory import TrackerFactory

# --- Fixtures ---


@pytest.fixture
def integration_repo() -> InMemoryIntegrationRepository:
    return InMemoryIntegrationRepository()


@pytest.fixture
def mock_credential_store() -> AsyncMock:
    store = AsyncMock(spec=CredentialStorePort)
    store.get_value = AsyncMock(return_value={"api_key": "test-key"})
    return store


@pytest.fixture
def tracker_factory(mock_credential_store: AsyncMock) -> TrackerFactory:
    return TrackerFactory(mock_credential_store)


@pytest.fixture
def sample_connection() -> IntegrationConnection:
    now = datetime.now(UTC)
    return IntegrationConnection(
        id="conn-1",
        owner_id="user-1",
        integration_type="issue_tracker",
        adapter="volundr.adapters.outbound.linear.LinearAdapter",
        credential_name="linear-key",
        config={},
        enabled=True,
        created_at=now,
        updated_at=now,
    )


@pytest.fixture
def sample_connection_disabled() -> IntegrationConnection:
    now = datetime.now(UTC)
    return IntegrationConnection(
        id="conn-2",
        owner_id="user-1",
        integration_type="issue_tracker",
        adapter="volundr.adapters.outbound.jira.JiraAdapter",
        credential_name="jira-key",
        config={"site_url": "https://test.atlassian.net"},
        enabled=False,
        created_at=now,
        updated_at=now,
    )


# --- InMemoryIntegrationRepository tests ---


class TestInMemoryIntegrationRepository:
    """Tests for the in-memory IntegrationRepository."""

    async def test_save_and_get(
        self,
        integration_repo: InMemoryIntegrationRepository,
        sample_connection: IntegrationConnection,
    ):
        saved = await integration_repo.save_connection(sample_connection)
        assert saved.id == "conn-1"

        retrieved = await integration_repo.get_connection("conn-1")
        assert retrieved is not None
        assert retrieved.adapter == sample_connection.adapter

    async def test_get_not_found(
        self,
        integration_repo: InMemoryIntegrationRepository,
    ):
        result = await integration_repo.get_connection("nonexistent")
        assert result is None

    async def test_list_connections(
        self,
        integration_repo: InMemoryIntegrationRepository,
        sample_connection: IntegrationConnection,
        sample_connection_disabled: IntegrationConnection,
    ):
        await integration_repo.save_connection(sample_connection)
        await integration_repo.save_connection(sample_connection_disabled)

        connections = await integration_repo.list_connections("user-1")
        assert len(connections) == 2

    async def test_list_connections_by_type(
        self,
        integration_repo: InMemoryIntegrationRepository,
        sample_connection: IntegrationConnection,
    ):
        await integration_repo.save_connection(sample_connection)

        connections = await integration_repo.list_connections(
            "user-1",
            "issue_tracker",
        )
        assert len(connections) == 1

    async def test_list_connections_wrong_user(
        self,
        integration_repo: InMemoryIntegrationRepository,
        sample_connection: IntegrationConnection,
    ):
        await integration_repo.save_connection(sample_connection)

        connections = await integration_repo.list_connections("other-user")
        assert len(connections) == 0

    async def test_delete_connection(
        self,
        integration_repo: InMemoryIntegrationRepository,
        sample_connection: IntegrationConnection,
    ):
        await integration_repo.save_connection(sample_connection)
        await integration_repo.delete_connection("conn-1")

        result = await integration_repo.get_connection("conn-1")
        assert result is None

    async def test_delete_nonexistent(
        self,
        integration_repo: InMemoryIntegrationRepository,
    ):
        # Should not raise
        await integration_repo.delete_connection("nonexistent")


# --- TrackerFactory tests ---


class TestTrackerFactory:
    """Tests for the TrackerFactory."""

    async def test_create_adapter(
        self,
        tracker_factory: TrackerFactory,
        sample_connection: IntegrationConnection,
    ):
        adapter = await tracker_factory.create(sample_connection)
        assert adapter.provider_name == "linear"

    async def test_create_credential_not_found(
        self,
        mock_credential_store: AsyncMock,
    ):
        mock_credential_store.get_value = AsyncMock(return_value=None)
        factory = TrackerFactory(mock_credential_store)

        now = datetime.now(UTC)
        conn = IntegrationConnection(
            id="conn-1",
            owner_id="user-1",
            integration_type="issue_tracker",
            adapter="volundr.adapters.outbound.linear.LinearAdapter",
            credential_name="missing-key",
            config={},
            enabled=True,
            created_at=now,
            updated_at=now,
        )

        with pytest.raises(ValueError, match="not found"):
            await factory.create(conn)

    @pytest.mark.parametrize(
        ("adapter", "config", "provider_name"),
        [
            ("ting.adapters.linear.LinearTrackerAdapter", {"team_id": "t1"}, "linear"),
            (
                "ting.adapters.jira.JiraTrackerAdapter",
                {
                    "site_url": "https://acme.atlassian.net",
                    "email": "me@acme.test",
                    "api_token": "test-token",
                },
                "jira",
            ),
        ],
    )
    async def test_ting_tracker_class_resolves_to_the_shared_provider(
        self,
        tracker_factory: TrackerFactory,
        sample_connection: IntegrationConnection,
        adapter: str,
        config: dict[str, str],
        provider_name: str,
    ):
        conn = replace(sample_connection, adapter=adapter, config=config)

        provider = await tracker_factory.create(conn)

        assert isinstance(provider, IssueTrackerProvider)
        assert provider.provider_name == provider_name

    async def test_third_party_adapter_is_built_from_its_own_class(
        self,
        mock_credential_store: AsyncMock,
        sample_connection: IntegrationConnection,
    ):
        tracker_factory = TrackerFactory(
            mock_credential_store, ConnectionAdapters(["acme.trackers.AcmeTracker"])
        )
        conn = replace(sample_connection, adapter="acme.trackers.AcmeTracker")
        acme_class = MagicMock()

        with patch("tracker.factory._import_class", return_value=acme_class) as import_class:
            provider = await tracker_factory.create(conn)

        import_class.assert_called_once_with("acme.trackers.AcmeTracker")
        assert provider is acme_class.return_value


# --- TrackerService with factory tests ---


class TestTrackerServiceWithFactory:
    """Tests for TrackerService integration repo support."""

    async def test_fallback_to_default_provider(self):
        """When no user connections exist, fall back to default."""
        from tests.test_tracker import (
            InMemoryIssueTracker,
            InMemoryMappingRepository,
        )

        tracker = InMemoryIssueTracker()
        tracker.add_issue(
            TrackerIssue(
                id="i1",
                identifier="T-1",
                title="Test",
                status="Open",
                url="https://example.com",
            )
        )
        mapping_repo = InMemoryMappingRepository()
        integration_repo = InMemoryIntegrationRepository()
        mock_factory = AsyncMock(spec=TrackerFactory)

        service = TrackerService(
            tracker,
            mapping_repo,
            integration_repo=integration_repo,
            tracker_factory=mock_factory,
        )

        # No user connections, should use default
        result = await service.search_issues("Test", user_id="user-1")
        assert len(result) == 1
        assert result[0].identifier == "T-1"
        mock_factory.create.assert_not_called()

    async def test_uses_user_connection_when_available(self):
        """When user has an active connection, use it."""
        from tests.test_tracker import InMemoryMappingRepository

        mapping_repo = InMemoryMappingRepository()
        integration_repo = InMemoryIntegrationRepository()

        now = datetime.now(UTC)
        conn = IntegrationConnection(
            id="conn-1",
            owner_id="user-1",
            integration_type="issue_tracker",
            adapter="volundr.adapters.outbound.linear.LinearAdapter",
            credential_name="key",
            config={},
            enabled=True,
            created_at=now,
            updated_at=now,
        )
        await integration_repo.save_connection(conn)

        mock_tracker = AsyncMock()
        mock_tracker.search_issues = AsyncMock(
            return_value=[
                TrackerIssue(
                    id="i2",
                    identifier="U-1",
                    title="User Issue",
                    status="Open",
                    url="https://example.com",
                ),
            ]
        )

        mock_factory = AsyncMock(spec=TrackerFactory)
        mock_factory.create = AsyncMock(return_value=mock_tracker)

        service = TrackerService(
            None,
            mapping_repo,
            integration_repo=integration_repo,
            tracker_factory=mock_factory,
        )

        result = await service.search_issues("User", user_id="user-1")
        assert len(result) == 1
        assert result[0].identifier == "U-1"
        mock_factory.create.assert_called_once()


# --- JiraAdapter unit tests (no network) ---


class TestJiraAdapterUnit:
    """Unit tests for JiraAdapter (no network calls)."""

    def test_provider_name(self):
        adapter = JiraAdapter(
            api_token="token",
            email="test@test.com",
            site_url="https://test.atlassian.net",
        )
        assert adapter.provider_name == "jira"

    def test_issue_to_tracker(self):
        issue = {
            "id": "10001",
            "key": "PROJ-42",
            "self": "https://test.atlassian.net/rest/api/3/issue/10001",
            "fields": {
                "summary": "Fix login bug",
                "status": {"name": "In Progress"},
                "assignee": {"displayName": "Alice"},
                "labels": ["bug", "urgent"],
                "priority": {"name": "High"},
            },
        }
        result = JiraAdapter._issue_to_tracker(issue)
        assert result.id == "10001"
        assert result.identifier == "PROJ-42"
        assert result.title == "Fix login bug"
        assert result.status == "In Progress"
        assert result.assignee == "Alice"
        assert result.labels == ["bug", "urgent"]
        assert result.priority == 2

    def test_issue_to_tracker_missing_fields(self):
        issue = {
            "id": "10002",
            "key": "PROJ-43",
            "self": "https://test.atlassian.net/rest/api/3/issue/10002",
            "fields": {
                "summary": "Something",
                "status": None,
                "assignee": None,
                "labels": [],
                "priority": None,
            },
        }
        result = JiraAdapter._issue_to_tracker(issue)
        assert result.status == "Unknown"
        assert result.assignee is None
        assert result.labels == []
        assert result.priority == 0


# --- Integration REST endpoint tests ---


@pytest.fixture
def mock_principal():
    return Principal(
        user_id="user-1",
        email="test@test.com",
        tenant_id="default",
        roles=["volundr:admin"],
    )


@pytest.fixture
def integration_client(
    integration_repo: InMemoryIntegrationRepository,
    tracker_factory: TrackerFactory,
    mock_principal: Principal,
) -> TestClient:
    app = FastAPI()

    # Mock auth dependency
    async def mock_extract_principal():
        return mock_principal

    app.include_router(create_integrations_router(integration_repo, tracker_factory))

    # Override the dependency
    from volundr.adapters.inbound.auth import extract_principal

    app.dependency_overrides[extract_principal] = mock_extract_principal

    return TestClient(app)


class TestIntegrationEndpoints:
    """Tests for integration REST endpoints."""

    def test_list_empty(self, integration_client: TestClient):
        response = integration_client.get("/api/v1/integrations")
        assert response.status_code == 200
        assert response.json() == []

    def test_list_preserves_boolean_config_values(
        self,
        integration_client: TestClient,
        integration_repo: InMemoryIntegrationRepository,
    ):
        now = datetime.now(UTC)
        connection = IntegrationConnection(
            id="conn-bool",
            owner_id="user-1",
            integration_type="messaging",
            adapter="ting.adapters.telegram_notification.TelegramNotificationAdapter",
            credential_name="telegram-main",
            config={"notify_only": True},
            enabled=True,
            created_at=now,
            updated_at=now,
            slug="telegram",
        )
        import asyncio

        asyncio.run(integration_repo.save_connection(connection))

        response = integration_client.get("/api/v1/integrations")
        assert response.status_code == 200
        data = response.json()
        assert len(data) == 1
        assert data[0]["config"]["notify_only"] is True

    def test_create_integration(self, integration_client: TestClient):
        response = integration_client.post(
            "/api/v1/integrations",
            json={
                "integration_type": "issue_tracker",
                "adapter": "volundr.adapters.outbound.linear.LinearAdapter",
                "credential_name": "linear-key",
                "config": {},
                "enabled": True,
            },
        )
        assert response.status_code == 201
        data = response.json()
        assert data["integration_type"] == "issue_tracker"
        assert data["adapter"] == "volundr.adapters.outbound.linear.LinearAdapter"
        assert data["credential_name"] == "linear-key"
        assert data["integrationType"] == "issue_tracker"
        assert data["credentialName"] == "linear-key"
        assert data["enabled"] is True
        assert "id" in data
        assert "created_at" in data
        assert data["createdAt"] == data["created_at"]
        assert data["updatedAt"] == data["updated_at"]

    def test_create_integration_accepts_camel_case_legacy_payload(
        self,
        integration_client: TestClient,
    ):
        response = integration_client.post(
            "/api/v1/integrations",
            json={
                "integrationType": "issue_tracker",
                "type": "issue_tracker",
                "adapter": "volundr.adapters.outbound.linear.LinearAdapter",
                "credentialName": "linear-key",
                "config": {},
                "enabled": True,
            },
        )
        assert response.status_code == 201
        data = response.json()
        assert data["integration_type"] == "issue_tracker"
        assert data["credential_name"] == "linear-key"

    def test_create_and_list(self, integration_client: TestClient):
        integration_client.post(
            "/api/v1/integrations",
            json={
                "integration_type": "issue_tracker",
                "adapter": "volundr.adapters.outbound.linear.LinearAdapter",
                "credential_name": "key",
            },
        )
        response = integration_client.get("/api/v1/integrations")
        assert response.status_code == 200
        data = response.json()
        assert len(data) == 1
        assert data[0]["integrationType"] == data[0]["integration_type"]
        assert data[0]["credentialName"] == data[0]["credential_name"]

    def test_delete_integration(self, integration_client: TestClient):
        create_resp = integration_client.post(
            "/api/v1/integrations",
            json={
                "integration_type": "issue_tracker",
                "adapter": "volundr.adapters.outbound.linear.LinearAdapter",
                "credential_name": "key",
            },
        )
        conn_id = create_resp.json()["id"]

        delete_resp = integration_client.delete(
            f"/api/v1/integrations/{conn_id}",
        )
        assert delete_resp.status_code == 204

        list_resp = integration_client.get("/api/v1/integrations")
        assert len(list_resp.json()) == 0

    def test_delete_not_found(self, integration_client: TestClient):
        response = integration_client.delete(
            "/api/v1/integrations/nonexistent",
        )
        assert response.status_code == 404

    def test_update_integration(self, integration_client: TestClient):
        create_resp = integration_client.post(
            "/api/v1/integrations",
            json={
                "integration_type": "issue_tracker",
                "adapter": "volundr.adapters.outbound.linear.LinearAdapter",
                "credential_name": "key",
                "enabled": True,
            },
        )
        conn_id = create_resp.json()["id"]

        update_resp = integration_client.put(
            f"/api/v1/integrations/{conn_id}",
            json={"enabled": False},
        )
        assert update_resp.status_code == 200
        assert update_resp.json()["enabled"] is False

    def test_update_integration_accepts_camel_case_legacy_payload(
        self,
        integration_client: TestClient,
    ):
        create_resp = integration_client.post(
            "/api/v1/integrations",
            json={
                "integration_type": "issue_tracker",
                "adapter": "volundr.adapters.outbound.linear.LinearAdapter",
                "credential_name": "key",
                "enabled": True,
            },
        )
        conn_id = create_resp.json()["id"]

        update_resp = integration_client.put(
            f"/api/v1/integrations/{conn_id}",
            json={"credentialName": "renamed-key"},
        )
        assert update_resp.status_code == 200
        assert update_resp.json()["credential_name"] == "renamed-key"

    def test_update_not_found(self, integration_client: TestClient):
        response = integration_client.put(
            "/api/v1/integrations/nonexistent",
            json={"enabled": False},
        )
        assert response.status_code == 404

    @pytest.mark.parametrize("fails", [False, True])
    def test_test_integration(
        self, integration_client: TestClient, tracker_factory: TrackerFactory, monkeypatch, fails
    ):
        check = AsyncMock(
            return_value=SimpleNamespace(
                connected=True, provider="linear", workspace=None, user=None
            ),
            side_effect=RuntimeError("connection failed") if fails else None,
        )
        close = AsyncMock()
        monkeypatch.setattr(
            tracker_factory,
            "create",
            AsyncMock(return_value=SimpleNamespace(check_connection=check, close=close)),
        )
        create_resp = integration_client.post(
            "/api/v1/integrations",
            json={
                "integration_type": "issue_tracker",
                "adapter": "volundr.adapters.outbound.linear.LinearAdapter",
                "credential_name": "key",
            },
        )
        conn_id = create_resp.json()["id"]

        response = integration_client.post(
            f"/api/v1/integrations/{conn_id}/test",
        )
        assert response.status_code == 200
        data = response.json()
        assert data["success"] is not fails
        assert "provider" in data
        close.assert_awaited_once()

    def test_test_not_found(self, integration_client: TestClient):
        response = integration_client.post(
            "/api/v1/integrations/nonexistent/test",
        )
        assert response.status_code == 404

    def test_list_after_seeded_connection(
        self,
        integration_client: TestClient,
        integration_repo: InMemoryIntegrationRepository,
        sample_connection: IntegrationConnection,
    ):
        import asyncio

        asyncio.run(integration_repo.save_connection(sample_connection))

        response = integration_client.get("/api/v1/integrations")
        assert response.status_code == 200
        assert response.json()[0]["id"] == sample_connection.id

    def test_test_endpoint_after_seeded_connection(
        self,
        integration_client: TestClient,
        integration_repo: InMemoryIntegrationRepository,
        sample_connection: IntegrationConnection,
        respx_mock,
    ):
        import asyncio

        asyncio.run(integration_repo.save_connection(sample_connection))
        respx_mock.post().mock(return_value=httpx.Response(401, json={"error": "fixture"}))

        response = integration_client.post(
            f"/api/v1/integrations/{sample_connection.id}/test",
        )
        assert response.status_code == 200
        assert "success" in response.json()

    def test_catalog_returns_catalog_entries_with_mcp_and_oauth_metadata(
        self,
        integration_repo: InMemoryIntegrationRepository,
        tracker_factory: TrackerFactory,
        mock_principal: Principal,
    ):
        registry = IntegrationRegistry(
            definitions_from_config(
                [
                    {
                        "slug": "linear",
                        "name": "Linear",
                        "description": "Issue tracking with Linear",
                        "integration_type": "issue_tracker",
                        "adapter": "volundr.adapters.outbound.linear.LinearAdapter",
                        "icon": "linear",
                        "credential_schema": {"type": "object"},
                        "config_schema": {"type": "object"},
                        "auth_type": "oauth2_authorization_code",
                        "mcp_server": {
                            "name": "linear-mcp",
                            "command": "npx",
                            "args": ["@linear/mcp-server"],
                            "env_from_credentials": {"LINEAR_API_KEY": "token"},
                        },
                        "oauth": {
                            "authorize_url": "https://linear.app/oauth/authorize",
                            "token_url": "https://api.linear.app/oauth/token",
                            "scopes": ["read", "write"],
                        },
                    }
                ]
            )
        )
        app = FastAPI()

        async def mock_extract_principal():
            return mock_principal

        app.include_router(
            create_integrations_router(
                integration_repo,
                tracker_factory,
                registry=registry,
            )
        )

        from volundr.adapters.inbound.auth import extract_principal

        app.dependency_overrides[extract_principal] = mock_extract_principal
        client = TestClient(app)

        response = client.get("/api/v1/integrations/catalog")
        assert response.status_code == 200
        data = response.json()
        assert data == [
            {
                "id": "linear",
                "slug": "linear",
                "name": "Linear",
                "description": "Issue tracking with Linear",
                "integration_type": "issue_tracker",
                "adapter": "volundr.adapters.outbound.linear.LinearAdapter",
                "icon": "linear",
                "credential_schema": {"type": "object"},
                "config_schema": {"type": "object"},
                "mcp_server": {
                    "name": "linear-mcp",
                    "command": "npx",
                    "args": ["@linear/mcp-server"],
                    "env_from_credentials": {"LINEAR_API_KEY": "token"},
                },
                "auth_type": "oauth2_authorization_code",
                "oauth_scopes": ["read", "write"],
                "oauth_client_secret_required": False,
                "credential_enrollment": None,
                "sign_in_available": False,
                "sign_in_needs_app": False,
                "model_vendor": "",
                "team_install": "",
                "team_only": False,
            }
        ]

    def test_catalog_returns_empty_without_registry(
        self,
        integration_client: TestClient,
    ):
        response = integration_client.get("/api/v1/integrations/catalog")
        assert response.status_code == 200
        assert response.json() == []

    def test_device_enrollment_endpoint_returns_secret_free_challenge(
        self,
        integration_repo: InMemoryIntegrationRepository,
        tracker_factory: TrackerFactory,
        mock_principal: Principal,
    ):
        now = datetime.now(UTC)
        enrollment = CredentialEnrollment(
            id=uuid4(),
            connection_id=str(uuid4()),
            owner_id=mock_principal.user_id,
            tenant_id=mock_principal.tenant_id,
            provider_slug="codex",
            credential_name="codex-credentials",
            method="codex_device",
            state=CredentialEnrollmentState.AWAITING_USER,
            runner_ref={"sandbox_id": "private-runner-ref"},
            verification_uri="https://auth.openai.com/codex/device",
            user_code="ABCD-EFGH",
            expires_at=now + timedelta(minutes=15),
            error_code="",
            created_at=now,
            updated_at=now,
        )
        enrollment_service = AsyncMock(spec=CredentialEnrollmentService)
        enrollment_service.start.return_value = enrollment
        app = FastAPI()

        async def mock_extract_principal():
            return mock_principal

        app.include_router(
            create_integrations_router(
                integration_repo,
                tracker_factory,
                credential_enrollment_service=enrollment_service,
            )
        )
        from volundr.adapters.inbound.auth import extract_principal

        app.dependency_overrides[extract_principal] = mock_extract_principal

        response = TestClient(app).post(
            "/api/v1/integrations/enrollments",
            json={"slug": "codex", "credentialName": "codex-credentials"},
        )

        assert response.status_code == 201
        assert response.json()["verificationUri"] == enrollment.verification_uri
        assert response.json()["userCode"] == "ABCD-EFGH"
        assert "runner_ref" not in response.json()
        enrollment_service.start.assert_awaited_once_with(
            principal=mock_principal,
            slug="codex",
            credential_name="codex-credentials",
            connection_id="",
            oauth_app="",
        )

    def test_device_enrollment_lookup_hides_foreign_or_missing_attempts(
        self,
        integration_repo: InMemoryIntegrationRepository,
        tracker_factory: TrackerFactory,
        mock_principal: Principal,
    ):
        enrollment_service = AsyncMock(spec=CredentialEnrollmentService)
        enrollment_service.get.side_effect = CredentialEnrollmentError(
            "Credential enrollment not found"
        )
        app = FastAPI()

        async def mock_extract_principal():
            return mock_principal

        app.include_router(
            create_integrations_router(
                integration_repo,
                tracker_factory,
                credential_enrollment_service=enrollment_service,
            )
        )
        from volundr.adapters.inbound.auth import extract_principal

        app.dependency_overrides[extract_principal] = mock_extract_principal

        response = TestClient(app).get(f"/api/v1/integrations/enrollments/{uuid4()}")

        assert response.status_code == 404


class TestIntegrationTestEndpointBranches:
    """Tests for non-tracker integration test endpoint branches."""

    async def test_source_control_with_valid_credential(
        self,
        integration_repo: InMemoryIntegrationRepository,
        tracker_factory: TrackerFactory,
        mock_principal: Principal,
    ):
        credential_store = AsyncMock()
        credential_store.get_value.return_value = {"token": "ghp_xxx"}

        app = FastAPI()

        async def mock_extract_principal():
            return mock_principal

        router = create_integrations_router(
            integration_repo,
            tracker_factory,
            credential_store=credential_store,
        )
        app.include_router(router)

        from volundr.adapters.inbound.auth import extract_principal

        app.dependency_overrides[extract_principal] = mock_extract_principal
        client = TestClient(app)

        now = datetime.now(UTC)
        conn = IntegrationConnection(
            id="sc-1",
            owner_id="user-1",
            integration_type="source_control",
            adapter="volundr.adapters.outbound.github.GitHubProvider",
            credential_name="gh-token",
            config={},
            enabled=True,
            created_at=now,
            updated_at=now,
        )
        await integration_repo.save_connection(conn)

        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://api.github.com/user").mock(
                return_value=httpx.Response(200, json={"login": "octocat"})
            )
            mock.get("https://api.github.com/user/repos").mock(
                return_value=httpx.Response(
                    200,
                    json=[{"full_name": "niuulabs/volundr"}, {"full_name": "niuulabs/skuld"}],
                    headers={"link": '<https://api.github.com/user/repos?page=2>; rel="next"'},
                )
            )
            resp = client.post("/api/v1/integrations/sc-1/test")
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["user"] == "octocat"
        assert body["repositories"] == ["niuulabs/volundr", "niuulabs/skuld"]
        assert body["detail"] == "2+ repositories reachable"

        with respx.mock() as mock:
            mock.get("https://api.github.com/user").mock(return_value=httpx.Response(401))
            resp = client.post("/api/v1/integrations/sc-1/test")
        assert resp.json()["success"] is False
        assert "rejected" in resp.json()["error"]

        with respx.mock() as mock:
            mock.get("https://api.github.com/user").mock(
                return_value=httpx.Response(200, json={"login": "octocat"})
            )
            mock.get("https://api.github.com/user/repos").mock(return_value=httpx.Response(403))
            resp = client.post("/api/v1/integrations/sc-1/test")
        assert resp.json()["success"] is False
        assert "listing repositories failed" in resp.json()["error"]

        credential_store.get_value.return_value = {"nope": "x"}
        resp = client.post("/api/v1/integrations/sc-1/test")
        assert resp.json()["error"] == "Credential has no token field"

    async def test_gitlab_probe_lists_projects(
        self,
        integration_repo: InMemoryIntegrationRepository,
        tracker_factory: TrackerFactory,
        mock_principal: Principal,
    ):
        credential_store = AsyncMock()
        credential_store.get_value.return_value = {"token": "glpat"}
        app = FastAPI()

        async def mock_extract_principal():
            return mock_principal

        app.include_router(
            create_integrations_router(
                integration_repo, tracker_factory, credential_store=credential_store
            )
        )
        from volundr.adapters.inbound.auth import extract_principal

        app.dependency_overrides[extract_principal] = mock_extract_principal
        client = TestClient(app)
        now = datetime.now(UTC)
        await integration_repo.save_connection(
            IntegrationConnection(
                id="gl-1",
                owner_id="user-1",
                integration_type="source_control",
                adapter="volundr.adapters.outbound.gitlab.GitLabProvider",
                credential_name="gl-token",
                config={"base_url": "https://gitlab.example.com/"},
                enabled=True,
                created_at=now,
                updated_at=now,
                slug="gitlab",
            )
        )
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://gitlab.example.com/api/v4/user").mock(
                return_value=httpx.Response(200, json={"username": "jozef"})
            )
            mock.get(url__startswith="https://gitlab.example.com/api/v4/projects").mock(
                return_value=httpx.Response(200, json=[{"path_with_namespace": "niuu/volundr"}])
            )
            resp = client.post("/api/v1/integrations/gl-1/test")
        body = resp.json()
        assert body["success"] is True
        assert body["user"] == "jozef"
        assert body["repositories"] == ["niuu/volundr"]
        assert body["detail"] == "1 repositories reachable"

    async def test_ai_provider_key_probe(
        self,
        integration_repo: InMemoryIntegrationRepository,
        tracker_factory: TrackerFactory,
        mock_principal: Principal,
    ):
        from volundr.config import _default_integration_definitions

        registry = IntegrationRegistry(
            definitions_from_config([d.model_dump() for d in _default_integration_definitions()])
        )
        credential_store = AsyncMock()
        credential_store.get_value.return_value = {"api_key": "sk-ant"}
        app = FastAPI()

        async def mock_extract_principal():
            return mock_principal

        app.include_router(
            create_integrations_router(
                integration_repo,
                tracker_factory,
                registry=registry,
                credential_store=credential_store,
            )
        )
        from volundr.adapters.inbound.auth import extract_principal

        app.dependency_overrides[extract_principal] = mock_extract_principal
        client = TestClient(app)
        now = datetime.now(UTC)
        for slug in ("anthropic", "claude-code"):
            await integration_repo.save_connection(
                IntegrationConnection(
                    id=f"ai-{slug}",
                    owner_id="user-1",
                    integration_type="ai_provider",
                    adapter="",
                    credential_name=f"{slug}-cred",
                    config={},
                    enabled=True,
                    created_at=now,
                    updated_at=now,
                    slug=slug,
                )
            )

        with respx.mock(assert_all_called=True) as mock:
            route = mock.get("https://api.anthropic.com/v1/models").mock(
                return_value=httpx.Response(200, json={"data": [{"id": "a"}, {"id": "b"}]})
            )
            resp = client.post("/api/v1/integrations/ai-anthropic/test")
        assert resp.json()["success"] is True
        assert resp.json()["detail"] == "Key works · 2 models available"
        request = route.calls[0].request
        assert request.headers["x-api-key"] == "sk-ant"
        assert request.headers["anthropic-version"] == "2023-06-01"

        with respx.mock() as mock:
            mock.get("https://api.anthropic.com/v1/models").mock(return_value=httpx.Response(401))
            resp = client.post("/api/v1/integrations/ai-anthropic/test")
        assert resp.json()["success"] is False
        assert "rejected this key" in resp.json()["error"]

        with respx.mock() as mock:
            mock.get("https://api.anthropic.com/v1/models").mock(return_value=httpx.Response(500))
            resp = client.post("/api/v1/integrations/ai-anthropic/test")
        assert "HTTP 500" in resp.json()["error"]

        # Subscription sign-ins have no cheap probe; existence is what we can say.
        credential_store.get_value.return_value = {"token": "oat"}
        resp = client.post("/api/v1/integrations/ai-claude-code/test")
        assert resp.json() == {
            "success": True,
            "provider": "claude-code",
            "workspace": None,
            "user": None,
            "detail": "Credential stored",
            "repositories": [],
            "error": None,
        }

        credential_store.get_value.return_value = {"token": "x"}
        resp = client.post("/api/v1/integrations/ai-anthropic/test")
        assert resp.json()["error"] == "Credential has no api_key field"

    async def test_ai_provider_with_missing_credential(
        self,
        integration_repo: InMemoryIntegrationRepository,
        tracker_factory: TrackerFactory,
        mock_principal: Principal,
    ):
        credential_store = AsyncMock()
        credential_store.get_value.return_value = None

        app = FastAPI()

        async def mock_extract_principal():
            return mock_principal

        router = create_integrations_router(
            integration_repo,
            tracker_factory,
            credential_store=credential_store,
        )
        app.include_router(router)

        from volundr.adapters.inbound.auth import extract_principal

        app.dependency_overrides[extract_principal] = mock_extract_principal
        client = TestClient(app)

        now = datetime.now(UTC)
        conn = IntegrationConnection(
            id="ai-1",
            owner_id="user-1",
            integration_type="ai_provider",
            adapter="volundr.adapters.outbound.anthropic.AnthropicProvider",
            credential_name="anthropic-key",
            config={},
            enabled=True,
            created_at=now,
            updated_at=now,
        )
        await integration_repo.save_connection(conn)

        resp = client.post("/api/v1/integrations/ai-1/test")
        assert resp.status_code == 200
        assert resp.json()["success"] is False
        assert resp.json()["error"] == "Credential not found"

    async def test_source_control_without_credential_store(
        self,
        integration_repo: InMemoryIntegrationRepository,
        tracker_factory: TrackerFactory,
        mock_principal: Principal,
    ):
        app = FastAPI()

        async def mock_extract_principal():
            return mock_principal

        router = create_integrations_router(
            integration_repo,
            tracker_factory,
        )
        app.include_router(router)

        from volundr.adapters.inbound.auth import extract_principal

        app.dependency_overrides[extract_principal] = mock_extract_principal
        client = TestClient(app)

        now = datetime.now(UTC)
        conn = IntegrationConnection(
            id="sc-2",
            owner_id="user-1",
            integration_type="source_control",
            adapter="volundr.adapters.outbound.github.GitHubProvider",
            credential_name="gh-token",
            config={},
            enabled=True,
            created_at=now,
            updated_at=now,
        )
        await integration_repo.save_connection(conn)

        resp = client.post("/api/v1/integrations/sc-2/test")
        assert resp.status_code == 200
        assert resp.json()["success"] is False
        assert resp.json()["error"] == "Credential store not configured"

    async def test_messaging_type_not_supported(
        self,
        integration_repo: InMemoryIntegrationRepository,
        tracker_factory: TrackerFactory,
        mock_principal: Principal,
    ):
        app = FastAPI()

        async def mock_extract_principal():
            return mock_principal

        router = create_integrations_router(
            integration_repo,
            tracker_factory,
        )
        app.include_router(router)

        from volundr.adapters.inbound.auth import extract_principal

        app.dependency_overrides[extract_principal] = mock_extract_principal
        client = TestClient(app)

        now = datetime.now(UTC)
        conn = IntegrationConnection(
            id="msg-1",
            owner_id="user-1",
            integration_type="messaging",
            adapter="some.MessagingAdapter",
            credential_name="slack-key",
            config={},
            enabled=True,
            created_at=now,
            updated_at=now,
        )
        await integration_repo.save_connection(conn)

        resp = client.post("/api/v1/integrations/msg-1/test")
        assert resp.status_code == 200
        assert resp.json()["success"] is False
        assert "not supported" in resp.json()["error"]

    async def test_issue_tracker_test_returns_serialized_exception(
        self,
        integration_repo: InMemoryIntegrationRepository,
        mock_principal: Principal,
    ):
        app = FastAPI()
        tracker_factory = AsyncMock(spec=TrackerFactory)
        tracker_factory.create.side_effect = RuntimeError("tracker exploded")

        async def mock_extract_principal():
            return mock_principal

        router = create_integrations_router(
            integration_repo,
            tracker_factory,
        )
        app.include_router(router)

        from volundr.adapters.inbound.auth import extract_principal

        app.dependency_overrides[extract_principal] = mock_extract_principal
        client = TestClient(app)

        now = datetime.now(UTC)
        conn = IntegrationConnection(
            id="it-1",
            owner_id="user-1",
            integration_type="issue_tracker",
            adapter="volundr.adapters.outbound.linear.LinearAdapter",
            credential_name="linear-key",
            config={},
            enabled=True,
            created_at=now,
            updated_at=now,
        )
        await integration_repo.save_connection(conn)

        resp = client.post("/api/v1/integrations/it-1/test")
        assert resp.status_code == 200
        assert resp.json()["success"] is False
        assert resp.json()["error"] == "tracker exploded"


class TestHTTPIntegrationRepositoryContract:
    """Owner-scoped HTTP repositories fail explicitly for global queries."""

    async def test_global_query_raises_typed_unsupported_error(self) -> None:
        repository = HTTPIntegrationRepository("http://integrations.example")
        try:
            with pytest.raises(UnsupportedIntegrationQueryError, match="owner-scoped"):
                await repository.list_connections_global()
        finally:
            await repository.close()


# --- IntegrationConnection model tests ---


class TestIntegrationConnectionModel:
    """Tests for IntegrationConnection dataclass."""

    def test_frozen(self):
        now = datetime.now(UTC)
        conn = IntegrationConnection(
            id="c1",
            owner_id="u1",
            integration_type="issue_tracker",
            adapter="some.Adapter",
            credential_name="cred",
            config={},
            enabled=True,
            created_at=now,
            updated_at=now,
        )
        assert conn.id == "c1"
        assert conn.owner_id == "u1"
        assert conn.enabled is True

    def test_config_dict(self):
        now = datetime.now(UTC)
        conn = IntegrationConnection(
            id="c1",
            owner_id="u1",
            integration_type="issue_tracker",
            adapter="some.Adapter",
            credential_name="cred",
            config={"site_url": "https://test.com"},
            enabled=True,
            created_at=now,
            updated_at=now,
        )
        assert conn.config["site_url"] == "https://test.com"


@pytest.mark.parametrize(
    ("method", "takes_code"),
    [
        ("claude_setup", True),
        ("antigravity_login", True),
        ("codex_device", False),
        ("grok_device", False),
    ],
)
def test_enrollment_response_asks_for_a_code_only_for_paste_code_sign_ins(method, takes_code):
    now = datetime.now(UTC)
    enrollment = CredentialEnrollment(
        id=uuid4(),
        connection_id=str(uuid4()),
        owner_id="user-1",
        tenant_id="tenant-1",
        provider_slug="antigravity",
        credential_name="antigravity-credentials",
        method=method,
        state=CredentialEnrollmentState.AWAITING_USER,
        runner_ref={},
        verification_uri="https://accounts.google.com/o/oauth2/auth?state=test-only",
        user_code="",
        expires_at=now + timedelta(minutes=15),
        error_code="",
        created_at=now,
        updated_at=now,
    )

    response = CredentialEnrollmentResponse.from_domain(enrollment)

    assert response.input_required is takes_code
