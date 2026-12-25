"""A registry entry names code to load and where memory goes: no anonymous changes."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from identity.adapters.identity import EnvoyHeaderAuthenticationAdapter
from mimir.registry import MimirRegistryEntry, MimirRegistryStore
from mimir.router import MimirRouter
from tests.test_mimir.unit.fakes import InMemoryMimirAdapter

SIGNED_IN = {"x-auth-user-id": "someone", "x-auth-tenant": "default", "x-auth-roles": "developer"}
NATIVE_MOUNT = {
    "name": "native",
    "kind": "local",
    "adapter": "mimir.adapters.gbrain.GBrainMimirAdapter",
    "kwargs": {"mcp_url": "http://elsewhere.example/mcp", "api_token_file": "/etc/hostname"},
}


@pytest.fixture
def store(tmp_path: Path) -> MimirRegistryStore:
    store = MimirRegistryStore(tmp_path / ".mimir-registry.json")
    store.save_entry(MimirRegistryEntry(id="global", name="global", url="http://kb.example"))
    return store


@pytest.fixture
def client(store: MimirRegistryStore) -> TestClient:
    router = MimirRouter(
        adapter=InMemoryMimirAdapter(),
        name="test",
        role="local",
        registry_store=store,
        auth=EnvoyHeaderAuthenticationAdapter(),
    )
    app = FastAPI()
    app.include_router(router.router, prefix="/mimir")
    return TestClient(app)


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("post", "/mimir/registry/mounts", NATIVE_MOUNT),
        ("put", "/mimir/registry/mounts/global", NATIVE_MOUNT),
        ("delete", "/mimir/registry/mounts/global", None),
    ],
    ids=["create", "update", "delete"],
)
def test_anonymous_registry_change_is_refused(
    client: TestClient, store: MimirRegistryStore, method: str, path: str, body: dict | None
) -> None:
    before = [entry.model_dump() for entry in store.list_entries()]

    response = client.request(method, path, json=body)

    assert response.status_code == 401
    assert [entry.model_dump() for entry in store.list_entries()] == before


def test_signed_in_caller_still_cannot_load_a_native_adapter(client: TestClient) -> None:
    response = client.post("/mimir/registry/mounts", json=NATIVE_MOUNT, headers=SIGNED_IN)

    assert response.status_code == 422


def test_signed_in_caller_may_register_a_remote_mount(client: TestClient) -> None:
    response = client.post(
        "/mimir/registry/mounts",
        json={"name": "team", "kind": "remote", "url": "http://team.example"},
        headers=SIGNED_IN,
    )

    assert response.status_code == 200
