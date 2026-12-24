"""A stored connection may only name an adapter class that was approved."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from niuu.adapters.memory_credential_store import MemoryCredentialStore
from niuu.adapters.notifications.integrations import (
    IntegrationSinkResolver,
    NotificationChannelFactory,
)
from niuu.domain.connection_adapters import (
    BUILTIN_CONNECTION_ADAPTERS,
    ConnectionAdapters,
    UnapprovedAdapterError,
)
from niuu.domain.models import IntegrationConnection, IntegrationType, SecretType
from niuu.ports.channel_resolver import NotificationChannelUnavailableError
from niuu.ports.notifications import NotificationSinkUnavailableError
from niuu.utils import import_class
from ting.adapters.tracker_factory import TrackerAdapterFactory
from tracker.factory import TrackerFactory
from volundr.adapters.inbound.auth import extract_principal
from volundr.adapters.inbound.rest_integrations import create_integrations_router
from volundr.adapters.outbound.memory_integrations import InMemoryIntegrationRepository
from volundr.domain.models import Principal
from volundr.domain.services.integration_registry import IntegrationRegistry
from volundr.domain.services.user_integration import UserIntegrationService

OWNER = "u1"


class Recorder:
    """Stands for any importable class that nobody declared."""

    built: list[dict] = []

    def __init__(self, **kwargs) -> None:
        type(self).built.append(kwargs)


UNDECLARED = f"{__name__}.Recorder"


@pytest.fixture(autouse=True)
def _reset_recorder():
    Recorder.built = []


def _connection(
    adapter: str, integration_type: IntegrationType, slug: str = "custom"
) -> IntegrationConnection:
    now = datetime.now(UTC)
    return IntegrationConnection(
        id=str(uuid4()),
        owner_id=OWNER,
        integration_type=integration_type,
        adapter=adapter,
        credential_name="key",
        config={},
        enabled=True,
        created_at=now,
        updated_at=now,
        slug=slug,
    )


async def _stores(connection: IntegrationConnection):
    repository = InMemoryIntegrationRepository()
    await repository.save_connection(connection)
    credentials = MemoryCredentialStore()
    await credentials.store("user", OWNER, "key", SecretType.API_KEY, {"api_key": "v"})
    return repository, credentials


@pytest.mark.parametrize("adapter", sorted(BUILTIN_CONNECTION_ADAPTERS))
def test_every_shipped_adapter_exists_and_is_approved(adapter):
    assert ConnectionAdapters().require(adapter) == adapter
    assert isinstance(import_class(adapter), type)


def test_a_declared_adapter_is_approved():
    assert ConnectionAdapters([UNDECLARED]).require(UNDECLARED) == UNDECLARED


def test_an_undeclared_adapter_is_refused():
    with pytest.raises(UnapprovedAdapterError, match="integration catalog"):
        ConnectionAdapters().require(UNDECLARED)


def test_the_create_route_refuses_an_undeclared_adapter():
    repository = InMemoryIntegrationRepository()
    credentials = MemoryCredentialStore()
    app = FastAPI()
    app.include_router(
        create_integrations_router(
            repository, TrackerFactory(credentials), registry=IntegrationRegistry([])
        )
    )
    app.dependency_overrides[extract_principal] = lambda: Principal(
        user_id=OWNER, email="u1@example.test", tenant_id="t1", roles=["volundr:developer"]
    )

    response = TestClient(app).post(
        "/api/v1/integrations",
        json={
            "integration_type": "issue_tracker",
            "slug": "custom",
            "adapter": UNDECLARED,
            "credential_name": "key",
        },
    )

    assert response.status_code == 422
    assert response.json()["detail"].startswith("Adapter ")


async def test_the_provider_factory_does_not_load_it():
    connection = _connection(UNDECLARED, IntegrationType.SOURCE_CONTROL)
    repository, credentials = await _stores(connection)
    service = UserIntegrationService(
        shared_git_providers=[],
        integration_repo=repository,
        integration_registry=IntegrationRegistry([]),
        credential_store=credentials,
    )

    with pytest.raises(UnapprovedAdapterError):
        await service.get_git_providers(OWNER)

    assert Recorder.built == []


async def test_the_tracker_factory_does_not_load_it():
    connection = _connection(UNDECLARED, IntegrationType.ISSUE_TRACKER)
    _, credentials = await _stores(connection)

    with pytest.raises(UnapprovedAdapterError):
        await TrackerFactory(credentials).create(connection)

    assert Recorder.built == []


async def test_the_dispatcher_tracker_factory_reports_and_does_not_load_it():
    connection = _connection(UNDECLARED, IntegrationType.ISSUE_TRACKER)
    repository, credentials = await _stores(connection)

    resolution = await TrackerAdapterFactory(repository, credentials).for_owner_with_resolution(
        OWNER
    )

    assert [failure.code for failure in resolution.failures] == ["adapterUnavailable"]
    assert Recorder.built == []


async def test_the_channel_factory_does_not_load_it():
    connection = _connection(UNDECLARED, IntegrationType.MESSAGING)
    repository, credentials = await _stores(connection)

    with pytest.raises(NotificationChannelUnavailableError, match="not one this platform"):
        await NotificationChannelFactory(repository, credentials).for_owner(OWNER)

    assert Recorder.built == []


async def test_the_sink_resolver_does_not_load_it():
    connection = _connection(UNDECLARED, IntegrationType.MESSAGING)
    repository, credentials = await _stores(connection)
    resolver = IntegrationSinkResolver(repository, credentials)

    with pytest.raises(NotificationSinkUnavailableError, match="not one this platform"):
        await resolver.for_connection(OWNER, str(connection.id))

    assert Recorder.built == []
