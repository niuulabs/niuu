"""Regression tests for the co-hosted Niuu shared API surface."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

import cli.shared_host as niuu_main
from niuu.config import GitConfig
from niuu.domain.models import Principal
from volundr.config import Settings


class _DummyGitRegistry:
    providers: tuple[object, ...] = ()

    async def close(self) -> None:
        return None


class _DummyPATValidator:
    async def is_valid(self, _raw_token: str) -> bool:
        return True


class _DummyTenantService:
    def __init__(self, *_args, **_kwargs) -> None:
        pass

    async def ensure_default_tenant(self) -> None:
        return None


@asynccontextmanager
async def _fake_database_pool(_config) -> AsyncIterator[object]:
    yield object()


async def _idle_reconcile(_service) -> None:
    await asyncio.Event().wait()


@pytest.mark.parametrize("mini,enabled", [(False, True), (True, False), (True, True)])
def test_create_app_mounts_shared_identity_features_and_personas(
    monkeypatch, mini, enabled
) -> None:
    # Factory is synchronous; the loop is replaced so no background I/O occurs.
    from unittest.mock import MagicMock

    refresh_factory = MagicMock()
    monkeypatch.setattr(niuu_main, "create_oauth_token_refresh_service", refresh_factory)
    logging_configs: list[object] = []
    monkeypatch.setattr(niuu_main, "configure_logging", logging_configs.append)
    monkeypatch.setattr(niuu_main, "refresh_oauth_tokens_loop", _idle_reconcile)
    monkeypatch.setattr(niuu_main, "create_git_registry", lambda _cfg: _DummyGitRegistry())
    monkeypatch.setattr(niuu_main, "database_pool", _fake_database_pool)
    monkeypatch.setattr(niuu_main, "create_storage_adapter", lambda _settings: object())
    monkeypatch.setattr(
        niuu_main,
        "create_identity_adapter",
        lambda *_args, **_kwargs: object(),
    )
    monkeypatch.setattr(
        niuu_main,
        "create_pat_validator",
        lambda *_args, **_kwargs: _DummyPATValidator(),
    )
    monkeypatch.setattr(niuu_main, "create_credential_store", lambda _settings: object())

    async def _no_registered_clients() -> None:
        return None

    oauth_client_registry = SimpleNamespace(
        load=_no_registered_clients, get=lambda _slug, _app="default": None
    )
    monkeypatch.setattr(
        niuu_main,
        "create_oauth_client_registry",
        lambda _settings, **kwargs: oauth_client_registry,
    )
    monkeypatch.setattr(
        niuu_main, "with_oauth_device_runner", lambda runner, _clients, _registry: runner
    )
    monkeypatch.setattr(niuu_main, "release_credential_store", lambda _settings: None)
    monkeypatch.setattr(niuu_main, "TenantService", _DummyTenantService)
    monkeypatch.setattr(
        niuu_main,
        "PostgresIntegrationRepository",
        lambda pool: ("integrations", pool),
    )
    monkeypatch.setattr(niuu_main, "PostgresMappingRepository", lambda pool: ("mappings", pool))
    monkeypatch.setattr(niuu_main, "ConfigMCPServerProvider", lambda _servers: object())
    monkeypatch.setattr(niuu_main, "InMemorySecretManager", object)
    monkeypatch.setattr(
        niuu_main,
        "CredentialService",
        lambda **_kwargs: object(),
    )
    monkeypatch.setattr(niuu_main, "SecretMountStrategyRegistry", object)
    monkeypatch.setattr(
        niuu_main,
        "IntegrationRegistry",
        lambda _definitions: SimpleNamespace(list_definitions=lambda: []),
    )
    monkeypatch.setattr(niuu_main, "definitions_from_config", lambda _definitions: [])
    monkeypatch.setattr(niuu_main, "TrackerFactory", lambda _store, _adapters: object())
    monkeypatch.setattr(
        niuu_main,
        "TrackerService",
        lambda *_args, **_kwargs: object(),
    )
    monkeypatch.setattr(niuu_main, "seed_configured_integrations", AsyncMock())
    monkeypatch.setattr(niuu_main, "has_seeded_linear_integration", lambda _settings: True)
    monkeypatch.setattr(
        niuu_main,
        "PostgresCredentialEnrollmentRepository",
        lambda pool: ("credential-enrollments", pool),
    )
    monkeypatch.setattr(
        niuu_main,
        "_create_credential_enrollment_runner",
        lambda _settings: object(),
    )
    monkeypatch.setattr(niuu_main, "reconcile_credential_enrollments_loop", _idle_reconcile)

    repo_services: list[tuple[object, object, object]] = []
    real_repo_service = niuu_main.RepoService

    def _spy_repo_service(git_registry, user_integration=None, provenance_verifier=None):
        repo_services.append((git_registry, user_integration, provenance_verifier))
        return real_repo_service(
            git_registry,
            user_integration=user_integration,
            provenance_verifier=provenance_verifier,
        )

    monkeypatch.setattr(niuu_main, "RepoService", _spy_repo_service)

    enrollment_services: list[object] = []
    real_router = niuu_main.create_canonical_integrations_router

    def _spy_router(*args, **kwargs):
        enrollment_services.append(kwargs.get("credential_enrollment_service"))
        return real_router(*args, **kwargs)

    monkeypatch.setattr(niuu_main, "create_canonical_integrations_router", _spy_router)

    oauth_router_registries: list[object] = []
    real_oauth_router = niuu_main.create_canonical_oauth_router

    def _spy_oauth_router(*args, **kwargs):
        oauth_router_registries.append(kwargs.get("oauth_clients"))
        return real_oauth_router(*args, **kwargs)

    monkeypatch.setattr(niuu_main, "create_canonical_oauth_router", _spy_oauth_router)

    app = niuu_main.create_app(
        git_config=GitConfig(),
        settings=Settings(
            local_mounts={"mini_mode": mini},
            oauth={"mini_mode_refresh_enabled": enabled},
            auth_discovery={
                "issuer": "https://issuer.example.com",
                "cli_client_id": "volundr-cli",
                "scopes": "openid profile email",
            },
        ),
    )

    # Without it the shared services' own log lines (exchange refusals) were dropped.
    assert logging_configs == [app.state.settings.logging]

    with TestClient(app) as client:
        response = client.get("/api/v1/identity/auth/config")
        assert response.status_code == 200
        assert refresh_factory.call_count == int(mini and enabled)
        assert response.json()["issuer"] == "https://issuer.example.com"
        # /api/v1/niuu/repos lists the person's own accounts, not only config
        assert repo_services and repo_services[0][1] is not None
        # Provenance verification is on by default, so the host wires a verifier.
        assert repo_services[0][2] is not None

        paths = set(client.get("/openapi.json").json()["paths"])
        assert "/api/v1/realms" in paths
        assert app.state.realm_service is not None
        assert client.get("/api/v1/realms").status_code == 401
        assert "/api/v1/niuu/repos" in paths
        assert "/api/v1/identity/auth/config" in paths
        assert "/api/v1/features" in paths
        assert "/api/v1/personas" in paths
        assert client.get("/api/v1/ravn/personas").status_code == 401
        assert "/api/v1/tokens" in paths
        assert "/api/v1/credentials/settings" in paths
        assert "/api/v1/credentials/user" in paths
        assert "/api/v1/niuu/credentials/settings" in paths
        assert "/api/v1/niuu/credentials/user" in paths
        assert "/api/v1/integrations/settings" in paths
        assert "/api/v1/integrations" in paths
        assert "/internal/api/v1/integrations" in paths
        # Codex device login: mounted on both the public and internal surfaces,
        # each carrying the enrollment service. Without it the route answers 503.
        assert "/api/v1/integrations/enrollments" in paths
        assert "/internal/api/v1/integrations/enrollments" in paths
        assert enrollment_services and all(s is not None for s in enrollment_services)
        assert oauth_router_registries == [oauth_client_registry]
        assert "/api/v1/integrations/catalog" in paths
        assert "/api/v1/tracker/status" in paths
        assert "/api/v1/tracker/issues" in paths
        assert "/api/v1/tracker/repo-mappings" in paths
        assert "/api/v1/niuu/instances" not in paths
        assert "/api/v1/forge/sessions" not in paths
        app.dependency_overrides[niuu_main.extract_principal] = lambda: Principal(
            user_id="user-1",
            email="user@example.com",
            tenant_id="tenant-1",
            roles=["volundr:developer"],
        )
        app.state.realm_service.list_realms = AsyncMock(return_value=[])
        response = client.get("/api/v1/realms")
        assert response.status_code == 200
        assert response.json() == []
        app.state.realm_service.list_realms.assert_awaited_once_with("tenant-1")


async def test_realm_pool_is_the_shared_pool_by_default() -> None:
    shared = object()

    async with niuu_main._realm_database_pool(Settings(), shared) as pool:
        assert pool is shared


async def test_realm_pool_opens_the_configured_database(monkeypatch) -> None:
    opened: list[str] = []

    @asynccontextmanager
    async def record_pool(config) -> AsyncIterator[object]:
        opened.append(config.name)
        yield "forge-pool"

    monkeypatch.setattr(niuu_main, "database_pool", record_pool)
    settings = Settings()
    settings.niuu.realm_database = "volundr"

    async with niuu_main._realm_database_pool(settings, object()) as pool:
        assert pool == "forge-pool"

    assert opened == ["volundr"]
