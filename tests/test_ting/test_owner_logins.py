"""Ting acts for a person only with a login that is theirs."""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import jwt
import pytest
import respx
from starlette.requests import Request

from niuu.domain.models import Principal
from ting.adapters.guild_instances import GuildInstanceRegistryClient
from ting.adapters.inbound.auth import extract_bearer_token
from ting.adapters.owner_logins import OwnerLogins, OwnerTokenMissingError
from ting.adapters.volundr_factory import VolundrAdapterFactory

GUILD = "https://guild.test"
TING_ACTS_FOR = "own-user"
OTHER = "other-user"


class _ServiceAuth:
    def headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer service-jwt"}


class _Store:
    """User credentials only, keyed by owner and name."""

    def __init__(self, tokens: dict[str, str] | None = None) -> None:
        self._tokens = tokens or {}

    async def get_value(self, scope: str, owner_id: str, name: str) -> dict[str, str] | None:
        if scope != "user" or name != "ting-access-token" or owner_id not in self._tokens:
            return None
        return {"token": self._tokens[owner_id]}


def _request_with(token: str) -> None:
    extract_bearer_token(
        Request({"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())]})
    )


@pytest.fixture(autouse=True)
def _no_request_token():
    extract_bearer_token(Request({"type": "http", "headers": [], "query_string": b""}))


def _logins(
    tokens: dict[str, str] | None = None, *, own: str | None = TING_ACTS_FOR
) -> OwnerLogins:
    return OwnerLogins(_Store(tokens), "ting-access-token", AsyncMock(return_value=own))


@pytest.mark.asyncio
async def test_tings_own_login_serves_only_the_person_it_acts_for() -> None:
    assert await _logins().token_for(TING_ACTS_FOR) is None


@pytest.mark.asyncio
async def test_another_person_is_served_with_their_stored_token() -> None:
    assert await _logins({OTHER: "their-token"}).token_for(OTHER) == "their-token"


@pytest.mark.asyncio
async def test_another_person_without_a_token_is_refused() -> None:
    with pytest.raises(OwnerTokenMissingError, match="ting-access-token"):
        await _logins().token_for(OTHER)


@pytest.mark.asyncio
async def test_a_persons_own_request_token_is_used() -> None:
    theirs = jwt.encode({"sub": OTHER}, "k" * 32)
    _request_with(theirs)

    assert await _logins().token_for(OTHER) == theirs


@pytest.mark.asyncio
async def test_someone_elses_request_token_does_not_act_for_them() -> None:
    _request_with(jwt.encode({"sub": "an-admin"}, "k" * 32))

    with pytest.raises(OwnerTokenMissingError):
        await _logins().token_for(OTHER)


@pytest.mark.asyncio
async def test_tings_own_person_keeps_tings_login_during_their_request() -> None:
    _request_with(jwt.encode({"sub": TING_ACTS_FOR}, "k" * 32))

    assert await _logins().token_for(TING_ACTS_FOR) is None


@pytest.mark.asyncio
@respx.mock
async def test_the_guild_still_sees_a_persons_own_request_token() -> None:
    theirs = jwt.encode({"sub": TING_ACTS_FOR}, "k" * 32)
    _request_with(theirs)
    listed = respx.get(f"{GUILD}/api/v1/niuu/instances").mock(
        return_value=httpx.Response(200, json=[])
    )
    client = _guild({})

    try:
        await client.list_volundr_targets(
            Principal(user_id=TING_ACTS_FOR, email="", tenant_id="default", roles=[])
        )
    finally:
        await client.close()

    assert listed.calls[0].request.headers["authorization"] == f"Bearer {theirs}"


@pytest.mark.asyncio
async def test_without_a_login_of_its_own_ting_presents_nothing() -> None:
    assert await _logins(own=None).token_for(OTHER) is None


def _guild(tokens: dict[str, str]) -> GuildInstanceRegistryClient:
    return GuildInstanceRegistryClient(
        GUILD,
        auth=_ServiceAuth(),
        owner_credentials=_Store(tokens),
        owner_credential_name="ting-access-token",
    )


def _answer_as_whoever_asks() -> respx.Route:
    """The Guild behind its proxy: it sees the login presented, not the headers claimed."""
    people = {"Bearer service-jwt": TING_ACTS_FOR, "Bearer their-token": OTHER}

    def answer(request: httpx.Request) -> httpx.Response:
        who = people[request.headers["authorization"]]
        return httpx.Response(200, json={"user_id": who, "member_of": [], "unrecorded": []})

    return respx.post(f"{GUILD}/api/v1/forge/projects/memberships").mock(side_effect=answer)


@pytest.mark.asyncio
@respx.mock
async def test_the_guild_answers_for_another_person_asked_with_their_token() -> None:
    _answer_as_whoever_asks()
    client = _guild({OTHER: "their-token"})

    try:
        known = await client.memberships(OTHER, [])
    finally:
        await client.close()

    assert known.user_id == OTHER


def _instance() -> dict:
    return {
        "id": "forge-1",
        "kind": "volundr",
        "slug": "forge-1",
        "name": "Forge One",
        "baseUrl": "https://forge.test",
        "visibility": "system",
        "enabled": True,
        "isDefault": True,
        "config": {},
        "createdAt": "2026-06-14T00:00:00+00:00",
        "updatedAt": "2026-06-14T00:00:00+00:00",
    }


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(
    ("owner", "presented"),
    [(TING_ACTS_FOR, "Bearer service-jwt"), (OTHER, "Bearer their-token")],
)
async def test_guild_and_forge_are_reached_with_the_owners_login(
    owner: str, presented: str
) -> None:
    _answer_as_whoever_asks()
    listed = respx.get(f"{GUILD}/api/v1/niuu/instances").mock(
        return_value=httpx.Response(200, json=[_instance()])
    )
    projects = respx.get("https://forge.test/api/v1/forge/projects").mock(
        return_value=httpx.Response(200, json=[])
    )
    guild = _guild({OTHER: "their-token"})
    factory = VolundrAdapterFactory(
        guild, _Store(), target_auth=_ServiceAuth(), owner_logins=guild.owner_logins
    )

    try:
        forge = await factory.primary_for_owner(owner)
        await forge.list_member_project_ids()
    finally:
        await guild.close()

    assert listed.calls[0].request.headers["authorization"] == presented
    assert projects.calls[0].request.headers["authorization"] == presented


@pytest.mark.asyncio
@respx.mock
async def test_nothing_is_asked_for_a_person_ting_cannot_act_for() -> None:
    _answer_as_whoever_asks()
    listed = respx.get(f"{GUILD}/api/v1/niuu/instances")
    guild = _guild({})
    factory = VolundrAdapterFactory(guild, _Store(), owner_logins=guild.owner_logins)

    try:
        with pytest.raises(OwnerTokenMissingError):
            await factory.for_owner(OTHER)
        with pytest.raises(OwnerTokenMissingError):
            await factory.for_principal(
                Principal(user_id=OTHER, email="", tenant_id="default", roles=[])
            )
    finally:
        await guild.close()

    assert not listed.called
