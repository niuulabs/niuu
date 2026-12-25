"""Signed requests between the Forges of one Guild: what is served and what is refused."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import Depends, FastAPI, Request

from identity.adapters.authorization import AllowAllAuthorizationAdapter
from niuu.adapters.forge_request_signature import (
    AUTH_FAILED,
    ForgeRequestSigner,
    ForgeRequestVerifier,
)
from niuu.adapters.inbound.auth import extract_principal
from niuu.adapters.inbound.rest_guild_peering import create_guild_peering_router
from niuu.adapters.outbound.forge_peering_http import GuildPeerClient
from niuu.adapters.pat_revocation_middleware import _signed_route
from niuu.config_models import GuildMembershipConfig
from niuu.domain.forge_peering import (
    FORGE_KEY_PATH,
    FORGE_REQUEST_PATH,
    GUILD_DIRECTORY_PATH,
    GUILD_FORGE_PATH,
    GUILD_RELAY_PATH,
    PEER_HEADER,
    ForgePeerUnavailableError,
    ForgeRequestAuthError,
    PeerOperation,
    SessionClaim,
    TrustedForge,
)
from niuu.domain.models import (
    InstanceKind,
    InstanceVisibility,
    Principal,
    RegisteredInstance,
)
from niuu.domain.node_auth import NODE_ID_HEADER, SIGNATURE_HEADER, TIMESTAMP_HEADER
from niuu.domain.services.forge_session_policy import (
    PEER_ROUTES,
    ROUTE_POLICIES,
    Binding,
)
from niuu.domain.services.guild_peering import GuildForgeTrust
from niuu.domain.services.instances import (
    InstanceAccessError,
    InstanceService,
    InstanceValidationError,
)
from niuu.domain.services.token_scope import (
    FORGE_SESSION_LIFECYCLE_SCOPE,
    FORGE_SESSION_READ_SCOPE,
)
from niuu.ports.forge_peering import ForgeKeyDirectory, ForgeKeyReader, ForgeRequestNonces
from volundr.adapters.inbound.rest_forge_peer import create_forge_peer_router
from volundr.composition_builders import build_forge_peering
from volundr.domain.services.forge_peer_key import ForgePeerKeyError, ForgePeerKeyService

HOME, AWAY = str(uuid4()), str(uuid4())
TENANT, OWNER = "tenant-a", "owner-a"


class MemoryNonces(ForgeRequestNonces):
    def __init__(self) -> None:
        self.seen: set[tuple[str, str, str]] = set()

    async def claim(self, *, audience, signer, nonce, expires_at, forget_before) -> bool:
        key = (audience, signer, nonce)
        if key in self.seen:
            return False
        self.seen.add(key)
        return True


class Directory(ForgeKeyDirectory):
    def __init__(self, *forges: TrustedForge) -> None:
        self.forges = {forge.forge_id: forge for forge in forges}

    async def trusted_forge(self, forge_id: str) -> TrustedForge | None:
        return self.forges.get(forge_id)


def make_signer(forge_id: str = HOME) -> ForgeRequestSigner:
    return ForgeRequestSigner(forge_id, Ed25519PrivateKey.generate())


def trusted(signer: ForgeRequestSigner, **changes) -> TrustedForge:
    forge = TrustedForge(
        forge_id=signer.forge_id,
        name="Home",
        public_key=signer.public_key,
        tenants=(TENANT,),
        owner_id=None,
    )
    return replace(forge, **changes)


def claim(**changes) -> SessionClaim:
    values = {
        "session_id": str(uuid4()),
        "session_name": "coordinator",
        "owner_id": OWNER,
        "tenant_id": TENANT,
        "email": "owner@example.com",
        "scopes": (FORGE_SESSION_READ_SCOPE,),
    }
    return SessionClaim(**{**values, **changes})


def operation(session_id: str | None = None, **changes) -> PeerOperation:
    path = "/api/v1/forge/sessions" + (f"/{session_id}" if session_id else "")
    return PeerOperation(**{"method": "GET", "path": path, **changes})


def signed(signer: ForgeRequestSigner, **changes) -> tuple[dict[str, str], bytes]:
    values = {"path": FORGE_REQUEST_PATH, "target": AWAY, "session": claim()}
    return signer.sign(**{**values, "request": operation(), **changes})


def verifier(directory: ForgeKeyDirectory, nonces=None, **changes) -> ForgeRequestVerifier:
    values = {
        "directory": directory,
        "nonces": nonces or MemoryNonces(),
        "path": FORGE_REQUEST_PATH,
        "audience": AWAY,
        "target": AWAY,
        "max_age_seconds": 30.0,
    }
    return ForgeRequestVerifier(**{**values, **changes})


# --- the signature ---------------------------------------------------------------------


async def test_a_trusted_forge_is_admitted_once() -> None:
    signer = make_signer()
    check = verifier(Directory(trusted(signer)))
    headers, body = signed(signer)

    verified = await check.verify(headers, body)

    assert verified.signer.forge_id == HOME
    assert verified.envelope.session.owner_id == OWNER
    with pytest.raises(ForgeRequestAuthError, match=AUTH_FAILED):
        await check.verify(headers, body)  # replay


async def test_refuses_another_key_under_a_trusted_forge_id() -> None:
    signer = make_signer()
    impostor = make_signer()  # same id, its own key
    headers, body = signed(impostor)

    with pytest.raises(ForgeRequestAuthError):
        await verifier(Directory(trusted(signer))).verify(headers, body)


async def test_refuses_an_altered_body() -> None:
    signer = make_signer()
    headers, body = signed(signer)
    altered = json.loads(body)
    altered["session"]["owner_id"] = "someone-else"

    with pytest.raises(ForgeRequestAuthError):
        await verifier(Directory(trusted(signer))).verify(headers, json.dumps(altered).encode())


async def test_refuses_an_expired_request(monkeypatch) -> None:
    signer = make_signer()
    headers, body = signed(signer)
    later = int(headers[TIMESTAMP_HEADER]) / 1000 + 31
    monkeypatch.setattr("niuu.adapters.forge_request_signature.time.time", lambda: later)

    with pytest.raises(ForgeRequestAuthError):
        await verifier(Directory(trusted(signer))).verify(headers, body)


async def test_refuses_a_request_for_another_host_or_route() -> None:
    signer = make_signer()
    directory = Directory(trusted(signer))
    headers, body = signed(signer, target=str(uuid4()))
    with pytest.raises(ForgeRequestAuthError):
        await verifier(directory).verify(headers, body)

    # Signed for the Guild's directory route, presented as a Forge request.
    headers, body = signed(signer, path=GUILD_DIRECTORY_PATH)
    with pytest.raises(ForgeRequestAuthError):
        await verifier(directory).verify(headers, body)


@pytest.mark.parametrize("header", [NODE_ID_HEADER, TIMESTAMP_HEADER, SIGNATURE_HEADER])
async def test_refuses_an_unsigned_request(header) -> None:
    signer = make_signer()
    headers, body = signed(signer)
    del headers[header]

    with pytest.raises(ForgeRequestAuthError):
        await verifier(Directory(trusted(signer))).verify(headers, body)


@pytest.mark.parametrize(
    "changes",
    [{"tenants": ("tenant-b",)}, {"owner_id": "another-owner"}],
    ids=["tenant", "owner"],
)
async def test_refuses_a_session_the_forge_is_not_trusted_for(changes) -> None:
    signer = make_signer()
    headers, body = signed(signer)

    with pytest.raises(ForgeRequestAuthError):
        await verifier(Directory(trusted(signer, **changes))).verify(headers, body)


async def test_refuses_a_revoked_or_unknown_forge() -> None:
    signer = make_signer()
    headers, body = signed(signer)

    with pytest.raises(ForgeRequestAuthError):
        await verifier(Directory()).verify(headers, body)


# --- the receiving Forge and the Guild, end to end ------------------------------------


async def nobody(user_id: str, tenant_id: str) -> bool:
    """These routes name sessions that carry their owner; no launch is made."""
    return False


def receiving_forge(directory: ForgeKeyDirectory, sessions: dict, nonces=None) -> FastAPI:
    """A Forge with peering on, and one read route that reports who it was called as."""
    app = FastAPI()

    async def get_session(session_id: UUID):
        return sessions.get(str(session_id))

    app.include_router(
        create_forge_peer_router(
            forge_id=AWAY,
            public_key="unused",
            verifier=verifier(directory, nonces),
            get_session=get_session,
            is_member=nobody,
        )
    )

    @app.get("/api/v1/forge/sessions/{session_id}")
    async def read(request: Request, principal: Principal = Depends(extract_principal)):
        return {
            "user": principal.user_id,
            "tenant": principal.tenant_id,
            "roles": principal.roles,
            "scopes": list(principal.scopes),
            "bound": principal.bound_session_id,
        }

    return app


def client_of(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def target_session(**changes) -> dict:
    session = SimpleNamespace(**{"owner_id": OWNER, "tenant_id": TENANT, **changes})
    return {str(uuid4()): session}


async def call(app: FastAPI, signer, session: SessionClaim, request: PeerOperation):
    headers, body = signed(signer, session=session, request=request)
    async with client_of(app) as client:
        return await client.post(FORGE_REQUEST_PATH, headers=headers, content=body)


async def test_serves_a_read_as_the_sessions_own_owner() -> None:
    signer, sessions = make_signer(), target_session()
    session_id = next(iter(sessions))
    caller = claim()
    app = receiving_forge(Directory(trusted(signer)), sessions)

    response = await call(app, signer, caller, operation(session_id))

    assert response.status_code == 200
    assert response.headers[PEER_HEADER] == AWAY
    assert response.json() == {
        "user": OWNER,
        "tenant": TENANT,
        "roles": ["volundr:developer"],
        "scopes": [FORGE_SESSION_READ_SCOPE],
        "bound": caller.session_id,
    }


async def test_a_plain_request_cannot_claim_to_be_vouched() -> None:
    signer, sessions = make_signer(), target_session()
    app = receiving_forge(Directory(trusted(signer)), sessions)
    app.state.identity = None

    async with client_of(app) as client:
        response = await client.get(
            f"/api/v1/forge/sessions/{next(iter(sessions))}",
            headers={"vouched_session": "anything"},
        )

    assert response.status_code != 200


@pytest.mark.parametrize(
    ("changes", "expected"),
    [({"owner_id": "another-owner"}, 403), ({"tenant_id": "tenant-b"}, 403)],
    ids=["other owner", "other tenant"],
)
async def test_refuses_another_owners_session(changes, expected) -> None:
    signer, sessions = make_signer(), target_session(**changes)
    app = receiving_forge(Directory(trusted(signer)), sessions)

    response = await call(app, signer, claim(), operation(next(iter(sessions))))

    assert response.status_code == expected


async def test_refuses_a_missing_session_and_a_session_it_holds_itself() -> None:
    signer, sessions = make_signer(), target_session()
    local_id = next(iter(sessions))
    app = receiving_forge(Directory(trusted(signer)), sessions)

    missing = await call(app, signer, claim(), operation(str(uuid4())))
    impersonated = await call(app, signer, claim(session_id=local_id), operation(local_id))

    assert missing.status_code == 404
    assert impersonated.status_code == 403


@pytest.mark.parametrize(
    "request_",
    [
        ("DELETE", "/api/v1/forge/sessions/{id}"),
        ("POST", "/api/v1/forge/sessions/{id}/activity"),
        ("GET", "/api/v1/forge/sessions/{id}/secret-requests"),
        ("GET", "/api/v1/forge/sessions/{id}/log/../secret-requests"),
        ("GET", "/api/v1/forge/admin/settings"),
    ],
    ids=["not allowed", "own only", "own read", "dot segments", "admin"],
)
async def test_refuses_routes_closed_across_forges(request_) -> None:
    method, path = request_
    signer, sessions = make_signer(), target_session()
    app = receiving_forge(Directory(trusted(signer)), sessions)
    scopes = (FORGE_SESSION_READ_SCOPE, FORGE_SESSION_LIFECYCLE_SCOPE)
    wanted = SimpleNamespace(method=method, path=path.format(id=next(iter(sessions))))
    if method == "DELETE":
        request = PeerOperation.model_construct(
            method=wanted.method, path=wanted.path, query=(), body=None
        )
        headers, body = signed(signer, session=claim(scopes=scopes), request=request)
        async with client_of(app) as client:
            response = await client.post(FORGE_REQUEST_PATH, headers=headers, content=body)
        assert response.status_code == 401  # not a method a signed request can carry
        return

    response = await call(
        app, signer, claim(scopes=scopes), operation(method=wanted.method, path=wanted.path)
    )

    assert response.status_code == 403


async def test_refuses_without_the_scope_the_session_lacks_at_home() -> None:
    signer, sessions = make_signer(), target_session()
    app = receiving_forge(Directory(trusted(signer)), sessions)

    response = await call(app, signer, claim(scopes=()), operation(next(iter(sessions))))

    assert response.status_code == 403


def test_no_route_bound_to_the_session_itself_is_open_across_forges() -> None:
    by_route = {(p.method, p.template): p for p in ROUTE_POLICIES}
    assert PEER_ROUTES <= by_route.keys()
    assert all(by_route[route].binding is not Binding.OWN for route in PEER_ROUTES)


def instance(forge_id: str, name: str, base_url: str, **changes) -> RegisteredInstance:
    values = {
        "id": forge_id,
        "kind": InstanceKind.VOLUNDR,
        "slug": name,
        "name": name,
        "base_url": base_url,
        "visibility": InstanceVisibility.SYSTEM,
        "owner_id": None,
        "tenant_id": None,
        "enabled": True,
        "is_default": False,
        "config": {"peer_tenants": [TENANT]},
        "created_at": datetime.now(UTC),
        "updated_at": datetime.now(UTC),
    }
    return RegisteredInstance(**{**values, **changes})


class Registry:
    def __init__(self, *instances: RegisteredInstance) -> None:
        self.rows = {row.id: row for row in instances}

    async def get_instance(self, instance_id):
        return self.rows.get(instance_id)

    async def list_instances(self, kind=None):
        return [row for row in self.rows.values() if kind is None or row.kind is kind]

    async def save_instance(self, row):
        self.rows[row.id] = row
        return row


class Keys(ForgeKeyReader):
    def __init__(self, keys: dict[str, str]) -> None:
        self.keys = keys

    async def read(self, row):
        if row.id not in self.keys:
            raise ForgePeerUnavailableError(f"{row.name} publishes no signing key")
        return self.keys[row.id]


@dataclass
class Guild:
    client: GuildPeerClient
    signer: ForgeRequestSigner
    registry: Registry
    sessions: dict


def guild_with_two_forges(*, away_app: FastAPI | None = None) -> Guild:
    signer, sessions = make_signer(), target_session()
    registry = Registry(
        instance(HOME, "home", "https://home.test"),
        instance(AWAY, "away", "https://away.test"),
    )
    away_signer = make_signer(AWAY)
    repository_service = InstanceService(registry, authorization=AllowAllAuthorizationAdapter())
    keys = Keys({HOME: signer.public_key, AWAY: away_signer.public_key})
    trust = GuildForgeTrust(registry, repository_service, keys)
    guild = FastAPI()

    def over(app: FastAPI):
        return lambda: client_of(app)

    client = GuildPeerClient("http://test", signer, timeout_seconds=5, http_client=over(guild))
    away = away_app or receiving_forge(
        GuildPeerClient("http://test", away_signer, timeout_seconds=5, http_client=over(guild)),
        sessions,
    )
    guild.include_router(
        create_guild_peering_router(
            trust,
            nonces=MemoryNonces(),
            max_age_seconds=30,
            timeout_seconds=5,
            transport=httpx.ASGITransport(app=away),
        )
    )
    return Guild(client=client, signer=signer, registry=registry, sessions=sessions)


async def test_a_session_reads_one_on_another_forge_through_the_guild() -> None:
    guild = guild_with_two_forges()

    answer = await guild.client.send(AWAY, claim(), operation(next(iter(guild.sessions))))

    assert answer.from_target
    assert answer.status_code == 200
    assert json.loads(answer.content)["user"] == OWNER


async def test_disabling_or_untrusting_a_forge_revokes_it_at_once() -> None:
    guild = guild_with_two_forges()
    session_id = next(iter(guild.sessions))
    home = guild.registry.rows[HOME]

    for revoked in (replace(home, enabled=False), replace(home, config={})):
        guild.registry.rows[HOME] = revoked
        answer = await guild.client.send(AWAY, claim(), operation(session_id))
        assert (answer.status_code, answer.from_target) == (401, False)


async def test_a_forge_that_cannot_take_signed_requests_is_named() -> None:
    older = FastAPI()  # an older Forge: the route does not exist
    guild = guild_with_two_forges(away_app=older)

    answer = await guild.client.send(AWAY, claim(), operation(next(iter(guild.sessions))))

    assert (answer.status_code, answer.from_target) == (502, False)
    assert "Forge away does not accept signed requests" in answer.detail()


async def test_an_older_guild_is_named() -> None:
    client = GuildPeerClient(
        "http://test",
        make_signer(),
        timeout_seconds=5,
        http_client=lambda: client_of(FastAPI()),
    )

    with pytest.raises(ForgePeerUnavailableError, match="does not serve cross-Forge requests"):
        await client.directory(claim())


async def test_the_directory_lists_only_what_the_owner_can_reach() -> None:
    guild = guild_with_two_forges()
    someone_elses = instance(
        str(uuid4()),
        "private",
        "https://private.test",
        visibility=InstanceVisibility.USER,
        owner_id="another-owner",
    )
    guild.registry.rows[someone_elses.id] = someone_elses

    forges = await guild.client.directory(claim())
    refused = await guild.client.send(someone_elses.id, claim(), operation())

    assert {forge.forge_id for forge in forges} == {HOME, AWAY}
    assert (refused.status_code, refused.from_target) == (404, False)


async def test_the_guild_tells_only_a_trusted_forge_who_may_sign() -> None:
    guild = guild_with_two_forges()

    home = await guild.client.trusted_forge(HOME)

    assert home.public_key == guild.signer.public_key
    assert home.tenants == (TENANT,)
    assert await guild.client.trusted_forge(str(uuid4())) is None
    assert await guild.client.trusted_forge("not-a-uuid") is None

    stranger = GuildPeerClient(
        "http://test",
        make_signer(HOME),  # the right id, not the key the Forge publishes
        timeout_seconds=5,
        http_client=guild.client._http_client,
    )
    with pytest.raises(ForgePeerUnavailableError, match=AUTH_FAILED):
        await stranger.trusted_forge(AWAY)


# --- who may be trusted ----------------------------------------------------------------


def principal(*roles: str) -> Principal:
    return Principal(OWNER, "owner@example.com", TENANT, list(roles))


async def test_only_an_admin_decides_which_forge_may_sign() -> None:
    mine = instance(
        HOME,
        "mine",
        "https://mine.test",
        visibility=InstanceVisibility.USER,
        owner_id=OWNER,
        tenant_id=TENANT,
    )
    service = InstanceService(Registry(mine), authorization=AllowAllAuthorizationAdapter())
    developer = principal("volundr:developer")

    with pytest.raises(InstanceAccessError):  # would move where its key is read from
        await service.update_instance(developer, HOME, base_url="https://elsewhere.test")
    with pytest.raises(InstanceAccessError):
        await service.create_instance(
            developer,
            kind=InstanceKind.VOLUNDR,
            slug="new",
            name="new",
            base_url="https://new.test",
            visibility=InstanceVisibility.USER,
            config={"peer_tenants": [TENANT]},
        )
    with pytest.raises(InstanceValidationError):
        await service.update_instance(
            principal("volundr:admin"), HOME, config={"peer_tenants": "tenant-a"}
        )


def test_peering_needs_a_guild() -> None:
    with pytest.raises(ValueError, match="guild.peering.enabled needs guild.url"):
        GuildMembershipConfig(peering={"enabled": True})


# --- the Forge's own key ---------------------------------------------------------------


class Store:
    def __init__(self, data: dict | None = None) -> None:
        self.values = {} if data is None else {("forge", HOME, "peer-signing-key"): data}
        self.writes = 0

    async def get_value(self, owner_type, owner_id, name):
        return self.values.get((owner_type, owner_id, name))

    async def store(self, owner_type, owner_id, name, secret_type, data, metadata=None):
        self.values[(owner_type, owner_id, name)] = data
        self.writes += 1


class Lock:
    def hold(self, *key):
        class Held:
            async def __aenter__(self):
                return None

            async def __aexit__(self, *exc):
                return False

        return Held()


async def test_the_forge_makes_its_key_once() -> None:
    store = Store()
    service = ForgePeerKeyService(store, Lock())

    first = await service.ensure(HOME)
    second = await service.ensure(HOME)

    assert store.writes == 1
    assert first.public_key().public_bytes_raw() == second.public_key().public_bytes_raw()


async def test_an_unusable_stored_key_stops_the_forge() -> None:
    with pytest.raises(ForgePeerKeyError):
        await ForgePeerKeyService(Store({"private_key": "not a key"}), Lock()).ensure(HOME)


# --- the edge --------------------------------------------------------------------------


def test_the_guild_asks_no_bearer_of_signed_routes_only() -> None:
    forge = f"/api/v1/niuu/guild/peer/forges/{HOME}"

    assert _signed_route("POST", GUILD_RELAY_PATH)
    assert _signed_route("POST", GUILD_DIRECTORY_PATH)
    assert _signed_route("POST", forge)
    assert not _signed_route("GET", GUILD_RELAY_PATH)
    assert not _signed_route("GET", forge)
    assert not _signed_route("POST", "/api/v1/niuu/guild/peer/forges")
    assert not _signed_route("POST", "/api/v1/niuu/instances")


CHARTS = Path(__file__).parents[2] / "charts"
_JWT = {
    "envoy.enabled": "true",
    "envoy.jwt.enabled": "true",
    "envoy.jwt.issuer": "https://issuer.test",
    "envoy.jwt.audience": "forge",
    "guild.url": "https://guild.test",
}


def jwt_bypasses(chart: str, **values: str) -> list[tuple[str, str]]:
    """``(method, regex)`` of every anchored bypass for a peering route."""
    command = ["helm", "template", "test", str(CHARTS / chart)]
    for key, value in {**_JWT, **values}.items():
        command.extend(["--set", f"{key}={value}"])
    documents = yaml.safe_load_all(subprocess.check_output(command))
    envoy = next(
        yaml.safe_load(d["data"]["envoy.yaml"])
        for d in documents
        if d and d["kind"] == "ConfigMap" and "envoy.yaml" in d["data"]
    )
    filters = envoy["static_resources"]["listeners"][0]["filter_chains"][0]["filters"][0]
    jwt = next(
        f["typed_config"]
        for f in filters["typed_config"]["http_filters"]
        if f["name"] == "envoy.filters.http.jwt_authn"
    )
    return [
        (rule["match"]["headers"][0]["exact_match"], rule["match"]["safe_regex"]["regex"])
        for rule in jwt["rules"]
        if "requires" not in rule and "/peer/" in str(rule["match"])
    ]


_FORGE_VALUES = {
    "bifrost.url": "http://bifrost.test",
    "guild.instanceId": AWAY,
    "guild.instanceName": "away",
    "guild.instanceSlug": "away",
}


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm is not installed")
def test_the_forge_chart_opens_exactly_the_signed_routes() -> None:
    on = jwt_bypasses("volundr", **_FORGE_VALUES, **{"guild.peering.enabled": "true"})

    assert on == [("POST", f"^{FORGE_REQUEST_PATH}$"), ("GET", f"^{FORGE_KEY_PATH}$")]
    assert jwt_bypasses("volundr", **_FORGE_VALUES) == []


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm is not installed")
def test_the_guild_chart_opens_exactly_the_signed_routes() -> None:
    on = jwt_bypasses("guild", **{"guild.peering.enabled": "true"})

    assert [method for method, _ in on] == ["POST"]
    regex = on[0][1]
    assert re.fullmatch(regex, GUILD_RELAY_PATH)
    assert re.fullmatch(regex, GUILD_DIRECTORY_PATH)
    assert re.fullmatch(regex, GUILD_FORGE_PATH.format(forge_id=HOME))
    assert not re.fullmatch(regex, "/api/v1/niuu/guild/peer/forges")
    assert jwt_bypasses("guild") == []


# --- composition -----------------------------------------------------------------------


def peering_settings(**guild) -> SimpleNamespace:
    return SimpleNamespace(guild=GuildMembershipConfig(**guild))


_MEMBER = {
    "url": "https://guild.test",
    "instance_id": HOME,
    "instance_name": "home",
    "instance_slug": "home",
}


async def test_a_forge_builds_peering_only_when_it_is_on() -> None:
    off = peering_settings(**_MEMBER)
    on = peering_settings(**_MEMBER, peering={"enabled": True})
    nameless = peering_settings(url="https://guild.test", peering={"enabled": True})
    parts = {"store": Store(), "lock": Lock(), "nonces": MemoryNonces()}

    assert await build_forge_peering(off, off.guild.membership(), **parts) is None
    built = await build_forge_peering(on, on.guild.membership(), **parts)
    assert built.signer.forge_id == HOME == built.client.forge_id
    with pytest.raises(ValueError, match="needs guild.url, guild.instanceId"):
        await build_forge_peering(nameless, nameless.guild.membership(), **parts)


async def test_a_replay_arriving_as_the_original_expires_is_refused(monkeypatch) -> None:
    """The copy passes the age check, then its own claim drops the original's record."""
    signer = make_signer()
    headers, body = signed(signer)
    sent_at = int(headers[TIMESTAMP_HEADER]) / 1000
    clock = [sent_at]
    monkeypatch.setattr("niuu.adapters.forge_request_signature.time.time", lambda: clock[0])

    class SlowDirectory(Directory):
        async def trusted_forge(self, forge_id):
            clock[0] += delay
            return await super().trusted_forge(forge_id)

    class ForgettingNonces(MemoryNonces):
        async def claim(self, **kwargs):
            self.seen.clear()  # the worst case: the original's record is already gone
            return await super().claim(**kwargs)

    delay = 0.0
    check = verifier(SlowDirectory(trusted(signer)), ForgettingNonces())
    await check.verify(headers, body)

    clock[0], delay = sent_at + 29.9, 1.0
    with pytest.raises(ForgeRequestAuthError):
        await check.verify(headers, body)


@pytest.mark.parametrize("stamp", ["\u00b2", "9" * 400, "9" * 5000], ids=["digit", "long", "huge"])
async def test_odd_timestamps_are_refused_not_crashed_on(stamp) -> None:
    signer = make_signer()
    headers, body = signed(signer)
    headers[TIMESTAMP_HEADER] = stamp

    with pytest.raises(ForgeRequestAuthError):
        await verifier(Directory(trusted(signer))).verify(headers, body)


async def test_an_admin_cannot_trust_a_forge_for_another_tenant() -> None:
    mine = instance(HOME, "mine", "https://mine.test", config={"peer_tenants": ["tenant-b"]})
    service = InstanceService(Registry(mine), authorization=AllowAllAuthorizationAdapter())
    admin = principal("volundr:admin")

    with pytest.raises(InstanceAccessError, match="your own tenant"):
        await service.create_instance(
            admin,
            kind=InstanceKind.VOLUNDR,
            slug="new",
            name="new",
            base_url="https://new.test",
            visibility=InstanceVisibility.TENANT,
            config={"peer_tenants": ["tenant-b"]},
        )
    with pytest.raises(InstanceAccessError):  # moving an entry trusted for another tenant
        await service.update_instance(admin, HOME, base_url="https://elsewhere.test")
    with pytest.raises(InstanceAccessError):  # taking over its trust
        await service.update_instance(admin, HOME, config={"peer_tenants": [TENANT]})
