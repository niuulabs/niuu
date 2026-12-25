"""LEX-3033 through Forge: ``POST /sessions/{id}/open-url/{request_id}/result`` reaches the
session's broker with the caller's room role, its 200/400/409/410 bodies (the request's
state) reach the app whole, and the Guild facade does the same on the owning node."""

from __future__ import annotations

from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from identity.adapters.identity import AllowAllIdentityAdapter
from niuu.adapters.inbound.rest_volundr import create_volundr_router
from tests.test_niuu.test_rest_volundr import StubInstanceService, _instance
from tests.test_volundr.test_presented_files_durable import _forge_client
from tests.test_volundr.test_session_link_resolve import _live_session
from volundr.adapters.outbound.local_presented_files import LocalPresentedFileStore

RID = "ou_" + "c" * 32
RESULT = {"outcome": "opened", "device": "iphone", "device_name": "Damien's iPhone"}
OPENED = {
    "request_id": RID,
    "status": "opened",
    "device": "iphone",
    "device_name": "Damien's iPhone",
    "resolved_at": "2026-12-07T12:00:30Z",
    "expires_at": "2026-12-07T12:10:00Z",
}
BROKER = f"http://broker.test:8080/api/open-url/{RID}/result"


def _path(session_id) -> str:
    return f"/api/v1/forge/sessions/{session_id}/open-url/{RID}/result"


@respx.mock
async def test_forge_forwards_the_result_and_answers_the_brokers_state(tmp_path):
    client, repository = _forge_client(LocalPresentedFileStore(root=str(tmp_path)))
    session = await _live_session(repository)
    route = respx.post(BROKER).mock(return_value=httpx.Response(200, json=OPENED))
    resp = client.post(_path(session.id), json=RESULT)
    assert resp.status_code == 200, resp.text
    assert resp.json() == OPENED
    sent = route.calls.last.request
    assert sent.read() == (
        b'{"outcome":"opened","device":"iphone","device_name":"Damien\'s iPhone"}'
    )
    assert sent.headers["x-niuu-room-role"] == "owner"


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (409, {**OPENED, "detail": "this open-url request was already opened on iphone"}),
        (
            410,
            {
                "request_id": RID,
                "status": "expired",
                "resolved_at": "2026-12-07T12:10:00Z",
                "expires_at": "2026-12-07T12:10:00Z",
                "detail": "this open-url request has expired",
            },
        ),
        (400, {"detail": "device must be iphone, mac or ipad", "code": "device"}),
    ],
)
@respx.mock
async def test_conflict_expiry_and_refusals_reach_the_app_whole(tmp_path, status, body):
    client, repository = _forge_client(LocalPresentedFileStore(root=str(tmp_path)))
    session = await _live_session(repository)
    respx.post(BROKER).mock(return_value=httpx.Response(status, json=body))
    resp = client.post(_path(session.id), json=RESULT)
    assert resp.status_code == status
    assert resp.json() == body


@respx.mock
async def test_an_unknown_request_is_404_with_the_brokers_detail(tmp_path):
    client, repository = _forge_client(LocalPresentedFileStore(root=str(tmp_path)))
    session = await _live_session(repository)
    respx.post(BROKER).mock(
        return_value=httpx.Response(404, json={"detail": "unknown open-url request"})
    )
    resp = client.post(_path(session.id), json=RESULT)
    assert resp.status_code == 404
    assert resp.json()["detail"] == "unknown open-url request"


@respx.mock
async def test_a_broker_without_the_route_is_501(tmp_path):
    client, repository = _forge_client(LocalPresentedFileStore(root=str(tmp_path)))
    session = await _live_session(repository)
    respx.post(BROKER).mock(return_value=httpx.Response(404, json={"detail": "Not Found"}))
    resp = client.post(_path(session.id), json=RESULT)
    assert resp.status_code == 501
    assert "no open-url routes" in resp.json()["detail"]


@respx.mock
async def test_a_broker_failure_outside_the_contract_is_502(tmp_path):
    client, repository = _forge_client(LocalPresentedFileStore(root=str(tmp_path)))
    session = await _live_session(repository)
    respx.post(BROKER).mock(return_value=httpx.Response(500, text="boom"))
    assert client.post(_path(session.id), json=RESULT).status_code == 502


async def test_the_session_must_exist_and_the_id_must_be_an_open_url_id(tmp_path):
    client, repository = _forge_client(LocalPresentedFileStore(root=str(tmp_path)))
    assert client.post(_path(uuid4()), json=RESULT).status_code == 404
    session = await _live_session(repository)
    bad = f"/api/v1/forge/sessions/{session.id}/open-url/pf_{'c' * 32}/result"
    assert client.post(bad, json=RESULT).status_code == 422


async def test_the_result_checks_access_to_the_session(tmp_path, monkeypatch):
    from volundr.domain.services import SessionService
    from volundr.domain.services.session import SessionAccessDeniedError

    client, repository = _forge_client(LocalPresentedFileStore(root=str(tmp_path)))
    session = await _live_session(repository)
    seen: list[str] = []

    async def deny(self, session_, principal, action):
        seen.append(action)
        raise SessionAccessDeniedError(session_.id, "someone-else")

    monkeypatch.setattr(SessionService, "_check_access", deny)
    assert client.post(_path(session.id), json=RESULT).status_code == 403
    assert seen == ["update"]


def test_feature_flags_advertise_open_url(tmp_path):
    client, _ = _forge_client(LocalPresentedFileStore(root=str(tmp_path)))
    client.app.state.storage = type("S", (), {"supports_home_volumes": False})()
    capabilities = client.get("/api/v1/forge/feature-flags").json()["capabilities"]
    assert capabilities["open_url"] is True


# ------------------------------------------------------------------ the Guild facade

SID = "00000000-0000-4000-8000-000000000001"
HEADERS = {"x-auth-user-id": "u1", "x-auth-tenant": "t1"}


def _facade(
    status: int, payload: dict, node_capabilities: dict | None = None
) -> tuple[TestClient, list]:
    from fastapi.responses import JSONResponse

    node = FastAPI()
    seen: list = []

    @node.get("/api/v1/forge/feature-flags")
    async def flags():
        return {"capabilities": node_capabilities or {}}

    @node.post("/api/v1/forge/sessions/{sid}/open-url/{rid}/result")
    async def result(sid: str, rid: str, body: dict):
        seen.append((sid, rid, body))
        return JSONResponse(payload, status_code=status)

    @node.get("/api/v1/forge/sessions/{sid}")
    async def session_row(sid: str):
        return {"id": sid, "name": "s", "owner_id": "u1", "tenant_id": "t1"}

    local = _instance(
        "local",
        base_url="embedded://n",
        tenant_id="t1",
        is_default=True,
        config={"transport": "embedded"},
    )
    app = FastAPI()
    app.state.identity = AllowAllIdentityAdapter(user_repository=AsyncMock())
    app.include_router(create_volundr_router(StubInstanceService([local]), embedded_forge_app=node))
    return TestClient(app), seen


@pytest.mark.parametrize(
    ("status", "payload"),
    [
        (200, OPENED),
        (409, {**OPENED, "detail": "already opened on iphone"}),
        (410, {"request_id": RID, "status": "expired", "detail": "expired"}),
        (400, {"detail": "outcome must be opened or declined", "code": "outcome"}),
    ],
)
def test_the_facade_forwards_the_result_and_its_state(status, payload):
    client, seen = _facade(status, payload)
    resp = client.post(
        f"/api/v1/forge/sessions/{SID}/open-url/{RID}/result", json=RESULT, headers=HEADERS
    )
    assert resp.status_code == status, resp.text
    assert resp.json() == payload
    assert seen == [(SID, RID, RESULT)]


def test_the_facade_passes_other_errors_as_errors():
    client, _ = _facade(404, {"detail": "unknown open-url request"})
    resp = client.post(
        f"/api/v1/forge/sessions/{SID}/open-url/{RID}/result", json=RESULT, headers=HEADERS
    )
    assert resp.status_code == 404
    assert resp.json()["detail"] == "unknown open-url request"


@pytest.mark.parametrize(("node", "advertised"), [({"open_url": True}, True), ({}, False)])
def test_r1_m5_the_facade_mirrors_the_nodes_open_url_capability(node, advertised):
    client, _ = _facade(200, OPENED, node_capabilities=node)
    caps = client.get("/api/v1/forge/feature-flags", headers=HEADERS).json()["capabilities"]
    assert caps["open_url"] is advertised
