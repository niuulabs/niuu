"""A credential name is one plain path segment in every store and injector."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from niuu.adapters.infisical_credential_store import InfisicalCredentialStore
from niuu.adapters.memory_credential_store import MemoryCredentialStore
from niuu.adapters.openbao_credential_store import OpenBaoCredentialStore
from niuu.domain.credential_names import InvalidCredentialNameError, require_credential_name
from niuu.domain.models import SecretType
from volundr.adapters.outbound.file_credential_store import FileCredentialStore
from volundr.domain.models import CredentialMapping

REFUSED = [
    ".",
    "..",
    "folder/name",
    "back\\slash",
    "per%cent",
    "question?mark",
    "hash#mark",
    'quo"te',
    "new\nline",
]

ACCEPTED = [
    "github-setup",
    "mcp-0b0e",
    "team-core-1a2b",
    "My work account",
    "dot.in.name",
    "..hidden",
    "x" * 253,
]


@pytest.mark.parametrize("name", [*REFUSED, ""])
def test_unsafe_names_are_refused(name):
    with pytest.raises(InvalidCredentialNameError):
        require_credential_name(name)


@pytest.mark.parametrize("name", ACCEPTED)
def test_plain_names_are_accepted(name):
    assert require_credential_name(name) == name


@pytest.fixture
def openbao() -> OpenBaoCredentialStore:
    store = OpenBaoCredentialStore(token="t")
    store._client = AsyncMock()
    return store


@pytest.fixture
def infisical() -> InfisicalCredentialStore:
    store = InfisicalCredentialStore(client_id="id", client_secret="s", project_id="p")
    store._client = AsyncMock()
    return store


@pytest.fixture(params=["openbao", "infisical", "memory", "file"])
def store(request, tmp_path):
    if request.param == "memory":
        return MemoryCredentialStore()
    if request.param == "file":
        return FileCredentialStore(base_dir=str(tmp_path / "store"))
    return request.getfixturevalue(request.param)


async def _store(store, name: str) -> None:
    await store.store("user", "u1", name, SecretType.GENERIC, {"token": "v"})


@pytest.mark.parametrize("name", REFUSED)
@pytest.mark.parametrize("operation", ["store", "get", "get_value", "delete"])
async def test_every_store_operation_refuses_an_unsafe_name(store, operation, name):
    with pytest.raises(InvalidCredentialNameError):
        if operation == "store":
            await _store(store, name)
        else:
            await getattr(store, operation)("user", "u1", name)

    client = getattr(store, "_client", None)
    if client is not None:
        assert client.mock_calls == []


async def test_a_connection_without_a_credential_has_nothing_to_read(store):
    assert await store.get("user", "u1", "") is None
    assert await store.get_value("user", "u1", "") is None
    await store.delete("user", "u1", "")


async def test_nothing_is_stored_without_a_name(store):
    with pytest.raises(InvalidCredentialNameError):
        await _store(store, "")


@pytest.mark.parametrize("name", [*REFUSED, ""])
def test_an_injection_mapping_refuses_an_unsafe_name(name):
    with pytest.raises(InvalidCredentialNameError):
        CredentialMapping(credential_name=name, env_mappings=MagicMock())
