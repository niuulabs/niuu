"""PATCH /sessions/{id}/resources through the Guild facade reaches the node that runs it."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from identity.adapters.identity import AllowAllIdentityAdapter
from niuu.adapters.inbound.rest_volundr import _resize_timeout, create_volundr_router
from tests.support.forge_session import OWNER, TENANT, build_forge_app
from tests.test_niuu.test_rest_volundr import StubInstanceService, _instance
from volundr.domain.models import SessionStatus
from volundr.domain.session_resize import (
    ResizeNotSupportedError,
    ResizeRefusedError,
    ResizeRequest,
    ResizeResult,
    ResizeState,
)

HEADERS = {"x-auth-user-id": OWNER, "x-auth-tenant": TENANT}


@pytest.fixture
async def guild():
    forge = build_forge_app()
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
    return TestClient(app), forge, session


def _url(session) -> str:
    return f"/api/v1/forge/sessions/{session.id}/resources"


async def test_the_facade_sends_the_resize_to_the_session_and_answers_with_its_state(guild):
    client, forge, session = guild
    forge.pod_manager.resize = AsyncMock(
        return_value=ResizeResult(
            state=ResizeState.APPLIED,
            container="skuld",
            requested={"memory": "8Gi"},
            allocated={"memory": "8Gi"},
        )
    )
    response = client.patch(
        _url(session), json={"memory": "8Gi", "allow_decrease": True}, headers=HEADERS
    )
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "applied"
    assert response.json()["allocated"] == {"memory": "8Gi"}
    (sent_session, sent), _ = forge.pod_manager.resize.await_args
    assert sent_session.id == session.id
    assert sent == ResizeRequest(memory="8Gi", allow_decrease=True)


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (ResizeRefusedError("the resize is Infeasible", state="infeasible"), 409),
        (ResizeNotSupportedError("a Mac-host session has no pod"), 422),
    ],
)
async def test_a_refusal_comes_back_with_its_reason(guild, error, code):
    client, forge, session = guild
    forge.pod_manager.resize = AsyncMock(side_effect=error)
    response = client.patch(_url(session), json={"memory": "900Gi"}, headers=HEADERS)
    assert response.status_code == code
    assert str(error) in response.json()["detail"]


async def test_a_runtime_without_pods_says_so_through_the_facade(guild):
    client, _, session = guild
    response = client.patch(_url(session), json={"memory": "8Gi"}, headers=HEADERS)
    assert response.status_code == 422
    assert "cannot resize a running session" in response.json()["detail"]


async def test_a_request_with_no_size_is_refused(guild):
    client, _, session = guild
    assert client.patch(_url(session), json={}, headers=HEADERS).status_code == 422


@pytest.mark.parametrize(
    ("body", "seconds"),
    [
        (b'{"memory": "8Gi", "wait_seconds": 60}', 80.0),
        (b'{"memory": "8Gi"}', 30.0),
        (b"", 30.0),
        (b"not json", 30.0),
        (b'{"wait_seconds": -5}', 20.0),
    ],
)
def test_the_facade_waits_as_long_as_the_caller_asked_the_node_to(body, seconds):
    assert _resize_timeout(body) == seconds
