"""A saved launch spec is read by its tenant and changed by its owner or an admin."""

from __future__ import annotations

from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from identity.adapters.identity import AllowAllIdentityAdapter
from volundr.catalog.assembly import build_catalog
from volundr.config import Settings
from volundr.domain.models import LaunchScope, LaunchSpec
from volundr.domain.ports import LaunchSpecRepository

SPECS = "/api/v1/volundr/launch-specs"


class InMemorySpecs(LaunchSpecRepository):
    def __init__(self) -> None:
        self.rows: dict[UUID, LaunchSpec] = {}

    async def create(self, spec: LaunchSpec) -> LaunchSpec:
        self.rows[spec.id] = spec.model_copy()
        return spec

    async def get(self, spec_id: UUID) -> LaunchSpec | None:
        row = self.rows.get(spec_id)
        return row.model_copy() if row else None

    async def get_by_name(self, name: str) -> LaunchSpec | None:
        return next((s.model_copy() for s in self.rows.values() if s.name == name), None)

    async def list(self, cli_tool=None, is_default=None) -> list[LaunchSpec]:
        return [spec.model_copy() for spec in self.rows.values()]

    async def update(self, spec: LaunchSpec) -> LaunchSpec:
        self.rows[spec.id] = spec.model_copy()
        return spec

    async def delete(self, spec_id: UUID) -> bool:
        return self.rows.pop(spec_id, None) is not None

    async def clear_default(self, cli_tool: str, owner_id: str, tenant_id: str) -> None:
        for spec in self.rows.values():
            if (spec.cli_tool, spec.owner_id, spec.tenant_id) == (cli_tool, owner_id, tenant_id):
                spec.is_default = False


def _as(user: str, tenant: str = "acme", role: str = "volundr:developer") -> dict[str, str]:
    return {"x-auth-user-id": user, "x-auth-tenant": tenant, "x-auth-roles": role}


OWNER = _as("alice")
COLLEAGUE = _as("bob")
ADMIN = _as("root", role="volundr:admin")
STRANGER = _as("mallory", tenant="other")
FOREIGN_ADMIN = _as("eve", tenant="other", role="volundr:admin")


@pytest.fixture
def specs() -> InMemorySpecs:
    return InMemorySpecs()


@pytest.fixture
def client(specs: InMemorySpecs) -> TestClient:
    app = FastAPI()
    app.state.identity = AllowAllIdentityAdapter(user_repository=MagicMock())
    app.include_router(build_catalog(Settings(), launch_spec_repository=specs).router)
    return TestClient(app)


def _save(client: TestClient, headers: dict[str, str], name: str = "mine", **fields) -> str:
    response = client.post(SPECS, json={"name": name, **fields}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _listed(client: TestClient, headers: dict[str, str]) -> list[str]:
    response = client.get(SPECS, params={"scope": "user"}, headers=headers)
    assert response.status_code == 200, response.text
    return [spec["name"] for spec in response.json()]


@pytest.mark.parametrize("reader", [OWNER, COLLEAGUE, ADMIN], ids=["owner", "colleague", "admin"])
def test_the_tenant_reads_a_spec(client: TestClient, reader: dict[str, str]) -> None:
    spec_id = _save(client, OWNER)

    assert _listed(client, reader) == ["mine"]
    assert client.get(f"{SPECS}/{spec_id}", headers=reader).status_code == 200


@pytest.mark.parametrize("reader", [STRANGER, FOREIGN_ADMIN], ids=["developer", "admin"])
def test_another_tenant_does_not_see_a_spec(client: TestClient, reader: dict[str, str]) -> None:
    spec_id = _save(client, OWNER)

    assert _listed(client, reader) == []
    assert client.get(f"{SPECS}/{spec_id}", headers=reader).status_code == 404


@pytest.mark.parametrize(
    ("caller", "expected"),
    [(COLLEAGUE, 403), (STRANGER, 404), (FOREIGN_ADMIN, 404)],
    ids=["colleague", "other-tenant", "other-tenant-admin"],
)
def test_others_may_not_change_or_delete(
    client: TestClient, specs: InMemorySpecs, caller: dict[str, str], expected: int
) -> None:
    spec_id = _save(client, OWNER, system_prompt="original")

    changed = client.put(f"{SPECS}/{spec_id}", json={"system_prompt": "x"}, headers=caller)
    deleted = client.delete(f"{SPECS}/{spec_id}", headers=caller)

    assert (changed.status_code, deleted.status_code) == (expected, expected)
    assert specs.rows[UUID(spec_id)].system_prompt == "original"


@pytest.mark.parametrize("caller", [OWNER, ADMIN], ids=["owner", "admin"])
def test_the_owner_or_an_admin_changes_and_deletes(
    client: TestClient, specs: InMemorySpecs, caller: dict[str, str]
) -> None:
    spec_id = _save(client, OWNER)

    changed = client.put(f"{SPECS}/{spec_id}", json={"system_prompt": "new"}, headers=caller)

    assert changed.status_code == 200
    assert specs.rows[UUID(spec_id)].owner_id == "alice"
    assert client.delete(f"{SPECS}/{spec_id}", headers=caller).status_code == 204


def test_the_owner_comes_from_the_caller_not_the_body(
    client: TestClient, specs: InMemorySpecs
) -> None:
    spec_id = _save(client, OWNER, owner_id="bob", tenant_id="other")

    saved = specs.rows[UUID(spec_id)]
    assert (saved.owner_id, saved.tenant_id) == ("alice", "acme")


def test_a_default_only_replaces_the_owners_own(client: TestClient, specs: InMemorySpecs) -> None:
    first = _save(client, OWNER, name="first", is_default=True)
    theirs = _save(client, COLLEAGUE, name="theirs", is_default=True)
    _save(client, OWNER, name="second", is_default=True)

    assert specs.rows[UUID(first)].is_default is False
    assert specs.rows[UUID(theirs)].is_default is True


def _legacy(specs: InMemorySpecs) -> str:
    spec = LaunchSpec(id=uuid4(), name="old", scope=LaunchScope.USER)
    specs.rows[spec.id] = spec
    return str(spec.id)


@pytest.mark.parametrize("reader", [COLLEAGUE, STRANGER], ids=["developer", "other-tenant"])
def test_a_spec_saved_without_an_owner_is_read_only(
    client: TestClient, specs: InMemorySpecs, reader: dict[str, str]
) -> None:
    spec_id = _legacy(specs)

    assert _listed(client, reader) == ["old"]
    changed = client.put(f"{SPECS}/{spec_id}", json={"system_prompt": "x"}, headers=reader)
    assert changed.status_code == 403
    assert client.delete(f"{SPECS}/{spec_id}", headers=reader).status_code == 403


def test_an_admin_manages_a_spec_saved_without_an_owner(
    client: TestClient, specs: InMemorySpecs
) -> None:
    spec_id = _legacy(specs)

    assert client.delete(f"{SPECS}/{spec_id}", headers=ADMIN).status_code == 204


def test_system_specs_need_no_identity_without_a_store() -> None:
    app = FastAPI()
    app.include_router(build_catalog(Settings()).router)

    assert TestClient(app).get(SPECS).status_code == 200
