"""Reconnecting a session's MCP servers: sign-ins renewed first, then the session's Skuld.

A sign-in the provider refuses is reported as an expired credential naming the integration
and where to sign in again, and that server is not reconnected; every other server is
reconnected by the session's Skuld. Every server asked for gets one row.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from identity.adapters.identity import AllowAllIdentityAdapter
from niuu.adapters.inbound.rest_volundr import create_volundr_router
from tests.support.forge_session import OWNER, TENANT, build_forge_app
from tests.test_niuu.test_rest_volundr import StubInstanceService, _instance
from volundr.adapters.outbound.memory_integrations import InMemoryIntegrationRepository
from volundr.config import _default_integration_definitions
from volundr.domain.models import IntegrationConnection, IntegrationType, Session, SessionStatus
from volundr.domain.services.integration_registry import (
    IntegrationRegistry,
    definitions_from_config,
)
from volundr.domain.services.session_mcp_reconnect import (
    McpBrokerError,
    SessionMcpReconnectService,
)

AT = "2026-12-19T13:00:00+00:00"
HEADERS = {"x-auth-user-id": OWNER, "x-auth-tenant": TENANT}


def _registry() -> IntegrationRegistry:
    return IntegrationRegistry(
        definitions_from_config([d.model_dump() for d in _default_integration_definitions()])
    )


def _connection(id_: str, slug: str, **config: Any) -> IntegrationConnection:
    now = datetime.now(UTC)
    return IntegrationConnection(
        id=id_,
        owner_id=OWNER,
        integration_type=IntegrationType.ISSUE_TRACKER,
        adapter="x",
        credential_name=f"{slug}-cred",
        config=config,
        enabled=True,
        created_at=now,
        updated_at=now,
        slug=slug,
    )


class _Broker:
    """The session's Skuld: remembers what it was asked and answers like it."""

    def __init__(self, servers: list[str]) -> None:
        self.servers = servers
        self.calls: list[tuple[str, tuple[str, ...], dict[str, Any] | None]] = []

    async def __call__(self, session, method, segments, body):
        self.calls.append((method, segments, body))
        if segments == ("mcp", "status"):
            return {
                "servers": [{"name": n, "status": "unknown", "reason": ""} for n in self.servers]
            }
        return {
            "servers": [
                {
                    "name": n,
                    "status": "connected",
                    "reason": "",
                    "checked_at": AT,
                    "source": "reconnect",
                }
                for n in body["servers"]
            ]
        }


async def _service(refused: dict[str, str] | None = None, servers=None):
    repo = InMemoryIntegrationRepository()
    for connection in (
        _connection("c-linear", "linear"),
        _connection("c-own", "mcp", mcp_url="https://mcp.example/mcp", name="Shop MCP"),
        _connection("c-github", "github"),  # no MCP server: never refreshed
    ):
        await repo.save_connection(connection)
    refresher = AsyncMock()
    refresher.refresh_connection.side_effect = lambda c: (refused or {}).get(c.id)
    broker = _Broker(servers or ["linear", "mcp-c-own", "forge"])
    service = SessionMcpReconnectService(
        integrations=repo, registry=_registry(), refresher=refresher, broker=broker
    )
    session = Session(
        name="s",
        owner_id=OWNER,
        tenant_id=TENANT,
        workload_config={"integration_ids": ["c-linear", "c-own", "c-github", "c-gone"]},
    )
    return service, session, refresher, broker


async def test_every_server_is_renewed_then_reconnected() -> None:
    service, session, refresher, broker = await _service()
    rows = await service.reconnect(session, None)
    assert [(r["name"], r["status"]) for r in rows] == [
        ("linear", "connected"),
        ("mcp-c-own", "connected"),
        ("forge", "connected"),
    ]
    assert sorted(c.args[0].id for c in refresher.refresh_connection.await_args_list) == [
        "c-linear",
        "c-own",
    ]
    assert broker.calls[-1] == (
        "POST",
        ("mcp", "reconnect"),
        {"servers": ["linear", "mcp-c-own", "forge"]},
    )


async def test_a_refused_sign_in_names_the_integration_and_is_not_reconnected() -> None:
    service, session, _, broker = await _service(
        {"c-linear": "the provider refused the refresh", "c-own": "the sign-in has no token"}
    )
    rows = await service.reconnect(session, None)
    by_name = {r["name"]: r for r in rows}
    assert by_name["linear"]["status"] == "failed"
    assert by_name["linear"]["reason"] == (
        "credential expired: sign in to Linear again (Integrations settings)"
    )
    assert by_name["linear"]["source"] == "credential_refresh"
    assert by_name["mcp-c-own"]["reason"] == (
        "credential expired: sign in to Shop MCP again (Integrations settings)"
    )
    assert by_name["forge"]["status"] == "connected"
    assert broker.calls[-1][2] == {"servers": ["forge"]}


async def test_named_servers_only_renew_their_own_sign_in() -> None:
    service, session, refresher, broker = await _service({"c-linear": "refused"})
    rows = await service.reconnect(session, ["linear", "linear"])
    assert [(r["name"], r["status"]) for r in rows] == [("linear", "failed")]
    assert [c.args[0].id for c in refresher.refresh_connection.await_args_list] == ["c-linear"]
    # Nothing left for the engine: Skuld is not asked.
    assert broker.calls == []


async def test_the_status_is_skulds_and_a_bad_answer_is_an_error() -> None:
    service, session, _, broker = await _service()
    assert [r["name"] for r in await service.status(session)] == ["linear", "mcp-c-own", "forge"]

    async def nonsense(*args):
        return {"servers": [{"status": "connected"}]}

    service._broker = nonsense
    with pytest.raises(McpBrokerError, match="without a server list"):
        await service.status(session)


# ---------------------------------------------------------------------------------------------
# The routes


@pytest.fixture
async def forge(monkeypatch):
    broker = _Broker(["linear", "forge"])
    calls: list[httpx.Request] = []
    answers: dict[str, httpx.Response] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path in answers:
            return answers[request.url.path]
        if request.url.path.endswith("/mcp/status"):
            return httpx.Response(200, json={"servers": [{"name": "linear", "status": "unknown"}]})
        return httpx.Response(
            200,
            json={
                "servers": [
                    {
                        "name": "linear",
                        "status": "connected",
                        "checked_at": AT,
                        "source": "reconnect",
                    }
                ]
            },
        )

    real_client = httpx.AsyncClient

    def client(**kwargs):
        kwargs.pop("transport", None)
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr("volundr.adapters.inbound.rest.httpx.AsyncClient", client)
    refresher = AsyncMock()
    refresher.refresh_connection.return_value = None

    def factory(*, broker):
        return SessionMcpReconnectService(
            integrations=InMemoryIntegrationRepository(),
            registry=_registry(),
            refresher=refresher,
            broker=broker,
        )

    app = build_forge_app(router_kwargs={"mcp_reconnect_factory": factory})
    session = await app.session("worker", chat_endpoint="ws://worker.local:8080/session")
    await app.set_status(session.id, SessionStatus.RUNNING)
    return app, session, calls, answers, broker


async def test_the_route_reconnects_through_the_sessions_skuld(forge) -> None:
    app, session, calls, _, _ = forge
    url = f"/api/v1/forge/sessions/{session.id}/mcp/reconnect"
    response = app.client.post(url, json={"servers": ["linear"]}, headers=HEADERS)
    assert response.status_code == 200, response.text
    assert response.json()["servers"][0] == {
        "name": "linear",
        "status": "connected",
        "reason": "",
        "checked_at": AT,
        "source": "reconnect",
    }
    sent = calls[-1]
    assert sent.url.path == "/api/mcp/reconnect"
    assert sent.headers["x-niuu-room-role"] == "owner"
    status = app.client.get(f"/api/v1/forge/sessions/{session.id}/mcp", headers=HEADERS)
    assert status.status_code == 200
    assert status.json()["servers"][0]["status"] == "unknown"


@pytest.mark.parametrize(
    ("answer", "code", "detail"),
    [
        (httpx.Response(409, json={"detail": "Claude is working."}), 409, "Claude is working."),
        (httpx.Response(501, json={"detail": "cannot reconnect"}), 501, "cannot reconnect"),
        (httpx.Response(500, text="boom"), 502, "Skuld answered 500"),
    ],
)
async def test_a_refusal_from_skuld_comes_back_with_its_reason(forge, answer, code, detail):
    app, session, _, answers, _ = forge
    answers["/api/mcp/reconnect"] = answer
    response = app.client.post(
        f"/api/v1/forge/sessions/{session.id}/mcp/reconnect",
        json={"servers": ["x"]},
        headers=HEADERS,
    )
    assert response.status_code == code
    assert detail in response.json()["detail"]


async def test_a_session_that_is_not_running_or_unknown_is_refused(forge) -> None:
    app, _, _, _, _ = forge
    stopped = await app.session("stopped")
    response = app.client.post(
        f"/api/v1/forge/sessions/{stopped.id}/mcp/reconnect", json={}, headers=HEADERS
    )
    assert response.status_code == 409
    missing = app.client.get(
        "/api/v1/forge/sessions/00000000-0000-0000-0000-000000000000/mcp", headers=HEADERS
    )
    assert missing.status_code == 404


async def test_skuld_unreachable_or_slow_is_said(forge, monkeypatch) -> None:
    app, session, _, _, _ = forge
    # The fixture already replaced httpx.AsyncClient; build on the class itself.
    real_client = httpx._client.AsyncClient

    def failing(exc):
        def handler(request):
            raise exc

        return lambda **kwargs: real_client(transport=httpx.MockTransport(handler))

    url = f"/api/v1/forge/sessions/{session.id}/mcp/reconnect"
    monkeypatch.setattr(
        "volundr.adapters.inbound.rest.httpx.AsyncClient", failing(httpx.ConnectError("no"))
    )
    assert app.client.post(url, json={}, headers=HEADERS).status_code == 502
    monkeypatch.setattr(
        "volundr.adapters.inbound.rest.httpx.AsyncClient", failing(httpx.ReadTimeout("slow"))
    )
    slow = app.client.post(url, json={"servers": ["linear"]}, headers=HEADERS)
    assert slow.status_code == 504
    assert "mcp_broker_timeout" in slow.json()["detail"]


async def test_a_forge_without_integrations_says_it_cannot_reconnect() -> None:
    app = build_forge_app()
    session = await app.session("worker")
    response = app.client.post(
        f"/api/v1/forge/sessions/{session.id}/mcp/reconnect", json={}, headers=HEADERS
    )
    assert response.status_code == 501


# ---------------------------------------------------------------------------------------------
# Through the Guild facade


@pytest.fixture
async def guild():
    skuld = _Broker(["linear", "forge"])

    def factory(*, broker: object) -> SessionMcpReconnectService:
        # The session's Skuld is played by the fake, not reached over HTTP.
        return SessionMcpReconnectService(
            integrations=InMemoryIntegrationRepository(),
            registry=_registry(),
            refresher=AsyncMock(),
            broker=skuld,
        )

    forge = build_forge_app(router_kwargs={"mcp_reconnect_factory": factory})
    local = _instance(
        "local",
        base_url="embedded://local-forge",
        tenant_id=TENANT,
        is_default=True,
        config={"transport": "embedded"},
    )
    app = FastAPI()
    app.state.identity = AllowAllIdentityAdapter(user_repository=AsyncMock())
    app.include_router(
        create_volundr_router(StubInstanceService([local]), embedded_forge_app=forge.app)
    )
    session = await forge.session("worker")
    await forge.set_status(session.id, SessionStatus.RUNNING)
    return TestClient(app), session, skuld


async def test_the_facade_reconnects_and_reads_the_status_on_the_node(guild) -> None:
    client, session, broker = guild
    base = f"/api/v1/forge/sessions/{session.id}/mcp"
    response = client.post(f"{base}/reconnect", json={"servers": ["linear"]}, headers=HEADERS)
    assert response.status_code == 200, response.text
    assert [(r["name"], r["status"]) for r in response.json()["servers"]] == [
        ("linear", "connected")
    ]
    assert broker.calls[-1] == ("POST", ("mcp", "reconnect"), {"servers": ["linear"]})
    status = client.get(base, headers=HEADERS)
    assert status.status_code == 200, status.text
    assert [r["name"] for r in status.json()["servers"]] == ["linear", "forge"]
