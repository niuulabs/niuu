"""An unsafe credential name is refused at the API with a 422."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from identity.adapters.cedar import CedarAuthorizationAdapter
from niuu.domain.models import IntegrationConnection, IntegrationType
from tracker.factory import TrackerFactory
from volundr.adapters.inbound.auth import extract_principal
from volundr.adapters.inbound.rest import SessionCreate
from volundr.adapters.inbound.rest_codex_credentials import CodexTokenRequest
from volundr.adapters.inbound.rest_credentials import create_credentials_router
from volundr.adapters.inbound.rest_integrations import create_integrations_router
from volundr.adapters.inbound.rest_oauth import AuthorizeRequest
from volundr.adapters.outbound.memory_credential_store import MemoryCredentialStore
from volundr.adapters.outbound.memory_integrations import InMemoryIntegrationRepository
from volundr.domain.models import IntegrationDefinition, Principal
from volundr.domain.services.credential import CredentialService
from volundr.domain.services.integration_registry import IntegrationRegistry
from volundr.domain.services.mount_strategies import SecretMountStrategyRegistry

PRINCIPAL = Principal(
    user_id="u1",
    email="u1@example.test",
    tenant_id="t1",
    roles=["volundr:admin"],
)
UNSAFE = "folder/name"


def _credentials_client() -> TestClient:
    identity = AsyncMock()
    identity.validate_token.return_value = PRINCIPAL
    service = CredentialService(
        MemoryCredentialStore(),
        SecretMountStrategyRegistry(),
        authorization=CedarAuthorizationAdapter(),
    )
    app = FastAPI()
    app.state.identity = identity
    app.include_router(create_credentials_router(service))
    return TestClient(app)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "user/%2E%2E"),
        ("delete", "user/%2E%2E"),
        ("delete", "tenant/%2E%2E"),
        ("get", "user/quo%22te"),
    ],
    ids=["read-user", "delete-user", "delete-tenant", "read-quoted"],
)
def test_credentials_api_refuses_the_name(method, path):
    response = _credentials_client().request(
        method.upper(),
        f"/api/v1/credentials/{path}",
        headers={"Authorization": "Bearer t"},
    )

    assert response.status_code == 422


def _integrations_client(repository) -> TestClient:
    store = MemoryCredentialStore()
    registry = IntegrationRegistry(
        [
            IntegrationDefinition(
                slug="acme",
                name="Acme",
                description="",
                integration_type=IntegrationType.ISSUE_TRACKER,
                adapter="acme.Adapter",
            )
        ]
    )
    app = FastAPI()
    app.include_router(
        create_integrations_router(
            repository,
            TrackerFactory(store),
            credential_store=store,
            registry=registry,
        )
    )
    app.dependency_overrides[extract_principal] = lambda: PRINCIPAL
    return TestClient(app)


def _connection(credential_name: str) -> IntegrationConnection:
    now = datetime.now(UTC)
    return IntegrationConnection(
        id=str(uuid4()),
        owner_id=PRINCIPAL.user_id,
        integration_type=IntegrationType.ISSUE_TRACKER,
        adapter="acme.Adapter",
        credential_name=credential_name,
        config={},
        enabled=True,
        created_at=now,
        updated_at=now,
        slug="acme",
    )


@pytest.mark.parametrize(
    "body",
    [
        {"slug": "acme", "credential_name": UNSAFE},
        {"slug": "acme", "credential": {"name": UNSAFE, "data": {"token": "v"}}},
    ],
)
def test_creating_a_connection_refuses_the_name(body):
    repository = InMemoryIntegrationRepository()

    response = _integrations_client(repository).post("/api/v1/integrations", json=body)

    assert response.status_code == 422
    assert "name" in str(response.json())


async def test_renaming_a_connection_credential_refuses_the_name():
    repository = InMemoryIntegrationRepository()
    connection = await repository.save_connection(_connection("plain"))

    response = _integrations_client(repository).put(
        f"/api/v1/integrations/{connection.id}",
        json={"credential_name": UNSAFE},
    )

    assert response.status_code == 422


async def test_a_name_saved_before_the_rule_is_reported_on_its_own_row():
    repository = InMemoryIntegrationRepository()
    await repository.save_connection(_connection(UNSAFE))
    await repository.save_connection(_connection("plain"))

    response = _integrations_client(repository).get("/api/v1/integrations")

    assert response.status_code == 200
    codes = sorted(str(row["credential_error_code"]) for row in response.json())
    assert codes == ["None", "invalid_credential_name"]


@pytest.mark.parametrize(
    ("model", "payload"),
    [
        (SessionCreate, {"name": "s", "model": "m", "credential_names": [UNSAFE]}),
        (CodexTokenRequest, {"credential_name": UNSAFE}),
        (AuthorizeRequest, {"credential_name": UNSAFE}),
    ],
)
def test_request_models_refuse_the_name(model, payload):
    with pytest.raises(ValueError, match="Invalid credential name"):
        model.model_validate(payload)


def test_an_empty_authorize_name_still_means_the_default():
    assert AuthorizeRequest.model_validate({"credential_name": ""}).credential_name == ""
