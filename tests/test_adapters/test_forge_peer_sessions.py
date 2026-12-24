"""A session finds and messages its owner's sessions on another Forge, with real routes."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI

from identity.adapters.authorization import AllowAllAuthorizationAdapter
from niuu.adapters.forge_request_signature import ForgeRequestSigner, ForgeRequestVerifier
from niuu.adapters.inbound.rest_guild_peering import create_guild_peering_router
from niuu.adapters.outbound.forge_peering_http import GuildPeerClient
from niuu.domain.forge_peering import FORGE_REQUEST_PATH
from niuu.domain.models import InstanceKind, InstanceVisibility, RegisteredInstance
from niuu.domain.services.guild_peering import GuildForgeTrust
from niuu.domain.services.instances import InstanceService
from niuu.forge_mcp.rest_client import RestForgeClient
from niuu.ports.forge_peering import ForgeKeyReader, ForgeRequestNonces
from niuu.ports.session_proxy import SessionProxyTarget
from niuu.room_access import ROOM_ROLE_HEADER
from tests.support.forge_session import OWNER, PREFIX, TENANT, ForgeApp, build_forge_app
from volundr.adapters.inbound.forge_peer_forwarding import (
    UNAVAILABLE_INSTANCES_HEADER,
    PeerForwarder,
)
from volundr.adapters.inbound.rest_forge_peer import create_forge_peer_router
from volundr.domain.models import SessionStatus
from volundr.domain.services.peer_launch import PeerLaunches

HOME, AWAY, OLDER = str(uuid4()), str(uuid4()), str(uuid4())
NAMES = {HOME: "home", AWAY: "away", OLDER: "older"}


class Nonces(ForgeRequestNonces):
    def __init__(self) -> None:
        self.seen: set[tuple] = set()

    async def claim(self, *, audience, signer, nonce, expires_at, forget_before) -> bool:
        key = (audience, signer, nonce)
        fresh = key not in self.seen
        self.seen.add(key)
        return fresh


class Registry:
    def __init__(self, ids) -> None:
        now = datetime.now(UTC)
        self.rows = {
            forge_id: RegisteredInstance(
                id=forge_id,
                kind=InstanceKind.VOLUNDR,
                slug=NAMES[forge_id],
                name=NAMES[forge_id],
                base_url=f"https://{NAMES[forge_id]}.test",
                visibility=InstanceVisibility.SYSTEM,
                owner_id=None,
                tenant_id=None,
                enabled=True,
                is_default=False,
                config={"peer_tenants": [TENANT]},
                created_at=now,
                updated_at=now,
            )
            for forge_id in ids
        }

    async def get_instance(self, instance_id):
        return self.rows.get(instance_id)

    async def list_instances(self, kind=None):
        return list(self.rows.values())


class Keys(ForgeKeyReader):
    def __init__(self, signers: dict[str, ForgeRequestSigner]) -> None:
        self.signers = signers

    async def read(self, instance):
        return self.signers[instance.id].public_key


class Network(httpx.AsyncBaseTransport):
    """The Guild reaching each Forge by its host name."""

    def __init__(self, apps: dict[str, FastAPI]) -> None:
        self.apps = apps
        self.bodies: list[bytes] = []
        self.headers: list[httpx.Headers] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(await request.aread())
        self.headers.append(request.headers)
        app = self.apps[request.url.host.split(".")[0]]
        return await httpx.ASGITransport(app=app).handle_async_request(request)


@dataclass
class Fleet:
    home: ForgeApp
    away: ForgeApp
    network: Network
    broker: list[dict[str, Any]] = field(default_factory=list)
    #: Per Forge, the (user, tenant) memberships it holds from those users' own sign-ins.
    members: dict[str, set[tuple[str, str]]] = field(default_factory=dict)


def over(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def membership(held: set[tuple[str, str]]):
    async def is_member(user_id: str, tenant_id: str) -> bool:
        return (user_id, tenant_id) in held

    return is_member


def fleet(*, older: bool = False, projects: bool = False) -> Fleet:
    """Two Forges with peering on, plus (``older``) one that has not been upgraded."""
    guild = FastAPI()
    forges = {
        forge_id: build_forge_app(projects=projects, project_instance_id=NAMES[forge_id])
        for forge_id in (HOME, AWAY)
    }
    signers = {i: ForgeRequestSigner(i, Ed25519PrivateKey.generate()) for i in forges}
    network = Network({"home": forges[HOME].app, "away": forges[AWAY].app, "older": FastAPI()})
    registry = Registry([HOME, AWAY, *([OLDER] if older else [])])
    trust = GuildForgeTrust(
        registry,
        InstanceService(registry, authorization=AllowAllAuthorizationAdapter()),
        Keys(signers),
    )
    guild.include_router(
        create_guild_peering_router(
            trust, nonces=Nonces(), max_age_seconds=30, timeout_seconds=5, transport=network
        )
    )
    members = {forge_id: {(OWNER, TENANT)} for forge_id in forges}
    for forge_id, forge in forges.items():
        client = GuildPeerClient(
            "http://test",
            signers[forge_id],
            timeout_seconds=5,
            http_client=lambda: over(guild),
        )
        forge.app.state.peer_forwarder = PeerForwarder(
            client,
            forge_name=NAMES[forge_id],
            discovery_timeout_seconds=5,
            launches=PeerLaunches(
                get_session=forge.session_service.get_session,
                projects=forge.projects,
                forge_id=forge_id,
            ),
        )
        forge.app.include_router(
            create_forge_peer_router(
                forge_id=forge_id,
                public_key=signers[forge_id].public_key,
                verifier=ForgeRequestVerifier(
                    directory=client,
                    nonces=Nonces(),
                    path=FORGE_REQUEST_PATH,
                    audience=forge_id,
                    target=forge_id,
                    max_age_seconds=30,
                ),
                get_session=forge.session_service.get_session,
                is_member=membership(members[forge_id]),
            )
        )
    return Fleet(home=forges[HOME], away=forges[AWAY], network=network, members=members)


async def caller(forge: ForgeApp, name: str = "coordinator", *grants: str):
    """A started session on ``forge`` with its credential's Authorization header."""
    extra = {"workload_config": {"forge_mcp": {"grants": list(grants)}}} if grants else {}
    session = await forge.session(name, **extra)
    issued = await forge.start(session)
    return session, {"Authorization": f"Bearer {issued.token}"}


async def running(forge: ForgeApp, name: str, owner: str = OWNER):
    session = await forge.session(name, owner)
    await forge.sessions.update(
        session.model_copy(
            update={
                "status": SessionStatus.RUNNING,
                "chat_endpoint": f"wss://broker.test/s/{session.id}/session",
            }
        )
    )
    return session


@pytest.fixture
def broker(monkeypatch) -> list[dict[str, Any]]:
    """A session broker that acknowledges every message; records how it was dialled."""
    calls: list[dict[str, Any]] = []

    class Socket:
        def __init__(self, url, **kwargs) -> None:
            self.call = {"url": url, "headers": kwargs.get("additional_headers", {})}
            calls.append(self.call)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def send(self, raw: str) -> None:
            self.call["frame"] = json.loads(raw)

        async def recv(self) -> str:
            return json.dumps(
                {"type": "user_delivered", "request_id": self.call["frame"]["request_id"]}
            )

    monkeypatch.setattr("websockets.asyncio.client.connect", Socket)
    return calls


async def test_the_listing_covers_every_forge_and_names_the_one_it_cannot_ask() -> None:
    world = fleet(older=True)
    me, auth = await caller(world.home)
    worker = await running(world.away, "worker")
    await running(world.away, "not-mine", owner="someone-else")

    async with over(world.home.app) as client:
        response = await client.get(f"{PREFIX}/sessions?scope=guild", headers=auth)

    assert response.status_code == 200
    listed = {item["id"]: item for item in response.json()}
    assert set(listed) == {str(me.id), str(worker.id)}
    assert listed[str(worker.id)]["instance_id"] == AWAY
    assert listed[str(worker.id)]["instance_name"] == "away"
    assert listed[str(me.id)]["instance_name"] == "home"
    assert response.headers[UNAVAILABLE_INSTANCES_HEADER] == OLDER
    assert response.headers["X-Forge-Session-Scope"] == "guild"

    listing = await RestForgeClient(
        http_client=lambda: _ready(over(world.home.app)), headers=auth, timeout_s=5
    ).list_sessions_listing({"scope": "guild"})
    assert [name.split(" ")[0] for name in listing.unavailable] == ["older"]
    assert "does not accept signed requests" in listing.unavailable[0]


async def _ready(client: httpx.AsyncClient) -> httpx.AsyncClient:
    return client


async def test_a_session_on_another_forge_is_found_without_naming_the_forge() -> None:
    world = fleet()
    _me, auth = await caller(world.home)
    worker = await running(world.away, "worker")

    async with over(world.home.app) as client:
        found = await client.get(f"{PREFIX}/sessions/{worker.id}", headers=auth)
        named = await client.get(f"{PREFIX}/sessions/{worker.id}?instance_id={AWAY}", headers=auth)

    assert (found.status_code, found.json()["name"]) == (200, "worker")
    assert named.status_code == 200


async def test_an_unknown_session_says_which_forge_could_not_be_asked() -> None:
    async with over((world := fleet()).home.app) as client:
        _me, auth = await caller(world.home)
        absent = await client.get(f"{PREFIX}/sessions/{uuid4()}", headers=auth)
    assert absent.status_code == 404
    assert "any Forge" in absent.json()["detail"]

    world = fleet(older=True)
    _me, auth = await caller(world.home)
    async with over(world.home.app) as client:
        partial = await client.get(f"{PREFIX}/sessions/{uuid4()}", headers=auth)
    assert partial.status_code == 502
    assert "older" in partial.json()["detail"]


async def test_messages_reach_the_other_forge_and_replies_come_back(broker) -> None:
    world = fleet()
    me, auth = await caller(world.home, "coordinator", "message")
    worker, worker_auth = await caller(world.away, "worker", "message")
    await world.away.sessions.update(
        (await world.away.sessions.get(worker.id)).model_copy(
            update={"status": SessionStatus.RUNNING, "chat_endpoint": "wss://w.test/session"}
        )
    )
    await world.home.sessions.update(
        (await world.home.sessions.get(me.id)).model_copy(
            update={"status": SessionStatus.RUNNING, "chat_endpoint": "wss://c.test/session"}
        )
    )
    async with over(world.home.app) as client:
        sent = await client.post(
            f"{PREFIX}/sessions/{worker.id}/messages", json={"content": "go"}, headers=auth
        )
    assert sent.status_code == 200, sent.text
    envelope = broker[-1]["frame"]["envelope"]
    assert envelope["sender"] == {
        "kind": "session",
        "id": str(me.id),
        "name": "coordinator",
        "node": "home",
    }
    assert envelope["reply"]["target"] == str(me.id)
    assert "Authorization" not in broker[-1]["headers"]  # no credential crossed

    async with over(world.away.app) as client:
        reply = await client.post(
            f"{PREFIX}/sessions/{me.id}/messages",
            json={"content": "done", "in_reply_to": envelope["message_id"]},
            headers=worker_auth,
        )
    assert reply.status_code == 200, reply.text
    assert broker[-1]["frame"]["envelope"]["sender"]["id"] == str(worker.id)

    token = auth["Authorization"].removeprefix("Bearer ")
    assert all(token.encode() not in body for body in world.network.bodies)
    assert all("authorization" not in headers for headers in world.network.headers)


async def test_messaging_still_needs_the_grant(broker) -> None:
    world = fleet()
    _me, auth = await caller(world.home)  # no message grant
    worker = await running(world.away, "worker")

    async with over(world.home.app) as client:
        refused = await client.post(
            f"{PREFIX}/sessions/{worker.id}/messages", json={"content": "go"}, headers=auth
        )

    assert refused.status_code == 403
    assert broker == [] and world.network.bodies == []


async def test_another_owners_session_stays_closed_across_forges(broker) -> None:
    world = fleet()
    _me, auth = await caller(world.home, "coordinator", "message")
    theirs = await running(world.away, "theirs", owner="someone-else")

    async with over(world.home.app) as client:
        read = await client.get(f"{PREFIX}/sessions/{theirs.id}", headers=auth)
        sent = await client.post(
            f"{PREFIX}/sessions/{theirs.id}/messages", json={"content": "go"}, headers=auth
        )

    assert (read.status_code, sent.status_code) == (403, 403)
    assert broker == []


async def test_what_is_not_open_across_forges_says_so() -> None:
    world = fleet()
    _me, auth = await caller(world.home, "coordinator", "lifecycle")
    worker = await running(world.away, "worker")

    async with over(world.home.app) as client:
        path = f"{PREFIX}/sessions/{worker.id}/mcp/reconnect"
        local_only = await client.post(path, json={}, headers=auth)
        named = await client.post(f"{path}?instance_id={AWAY}", json={}, headers=auth)

    assert local_only.status_code == 404
    assert "own Forge" in local_only.json()["detail"]
    assert named.status_code == 422
    assert world.network.bodies == []


async def test_without_peering_nothing_leaves_the_forge() -> None:
    world = fleet()
    me, auth = await caller(world.home)
    worker = await running(world.away, "worker")
    del world.home.app.state.peer_forwarder

    async with over(world.home.app) as client:
        listing = await client.get(f"{PREFIX}/sessions?scope=guild", headers=auth)
        read = await client.get(f"{PREFIX}/sessions/{worker.id}", headers=auth)

    assert [UUID(item["id"]) for item in listing.json()] == [me.id]
    assert read.status_code == 404
    assert world.network.bodies == []


async def test_the_receiving_forge_dials_its_broker_inside_the_cluster(broker) -> None:
    """A remote sender brings no bearer for the public chat endpoint."""
    world = fleet()
    _me, auth = await caller(world.home, "coordinator", "message")
    worker = await running(world.away, "worker")

    async def in_cluster(session):
        return SessionProxyTarget(
            service_url="http://pod.sessions.svc:8080",
            connect_host="10.0.0.5",
            connect_port=8080,
        )

    world.away.pod_manager.server_broker_target = in_cluster

    async with over(world.home.app) as client:
        sent = await client.post(
            f"{PREFIX}/sessions/{worker.id}/messages", json={"content": "go"}, headers=auth
        )

    assert sent.status_code == 200, sent.text
    assert broker[-1]["url"].startswith("ws://pod.sessions.svc:8080/session")
    assert broker[-1]["headers"] == {ROOM_ROLE_HEADER: "owner"}


async def test_a_forge_that_stays_silent_is_named_not_waited_for() -> None:
    world = fleet()
    me, auth = await caller(world.home)

    async def never(request):
        await asyncio.sleep(3600)

    world.network.handle_async_request = never
    world.home.app.state.peer_forwarder._discovery_timeout_seconds = 0.05

    async with over(world.home.app) as client:
        listing = await client.get(f"{PREFIX}/sessions?scope=guild", headers=auth)

    assert [item["id"] for item in listing.json()] == [str(me.id)]
    assert listing.headers[UNAVAILABLE_INSTANCES_HEADER] == AWAY
