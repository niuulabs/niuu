"""Tests for registry-backed Volundr aggregate REST endpoints."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from httpx import ConnectError, ConnectTimeout, Response
from starlette.responses import Response as StarletteResponse

from identity.adapters.identity import AllowAllIdentityAdapter
from niuu.adapters.inbound.rest_volundr import create_volundr_router
from niuu.domain.models import Principal, RegisteredInstance
from tests.support.guild_instances import StubInstanceService, make_instance

# Shared with the other facade tests through tests.support (LEX-3349).
_instance = make_instance


def _client(
    instances: list[RegisteredInstance],
    *,
    embedded_forge_app: FastAPI | None = None,
) -> TestClient:
    app = FastAPI()
    app.state.identity = AllowAllIdentityAdapter(user_repository=AsyncMock())
    app.include_router(  # type: ignore[arg-type]
        create_volundr_router(
            StubInstanceService(instances),
            embedded_forge_app=embedded_forge_app,
        )
    )
    return TestClient(app)


def _headers() -> dict[str, str]:
    return {
        "authorization": "Bearer test-token",
        "x-auth-user-id": "user-a",
        "x-auth-tenant": "tenant-a",
    }


DELIVERY_OPERATIONS = (
    "refs/resolve",
    "forge/reviews",
    "forge/branches",
    "workspaces/allocate",
    "workspaces/verify",
    "workspaces/integration/inspect",
    "workspaces/integration/inspect-chain",
    "evidence/policy",
    "evidence/validate",
    "workspaces/integrate",
    "forge/inspect",
    "forge/merge",
    "forge/reconcile",
)


def test_delivery_operation_dispatches_to_embedded_target_without_mutating_evidence() -> None:
    embedded = FastAPI()
    observed: dict[str, Any] = {}
    response_body = b'{"valid":true,"evidence":{"signature":"signed"}}'

    @embedded.post("/api/v1/forge/delivery/evidence/validate")
    async def validate_evidence(request: Request) -> StarletteResponse:
        observed["body"] = await request.body()
        observed["query"] = str(request.url.query)
        observed["authorization"] = request.headers.get("authorization")
        observed["user_id"] = request.headers.get("x-auth-user-id")
        return StarletteResponse(content=response_body, media_type="application/json")

    client = _client(
        [
            _instance(
                "local",
                base_url="embedded://local-forge",
                tags=["delivery"],
                config={"transport": "embedded"},
            )
        ],
        embedded_forge_app=embedded,
    )
    request_body = (
        b'{"evidence":{"payload":{"candidate_sha":"aaaaaaaa"},'
        b'"signature":"signed"},"policy_id":"strict"}'
    )

    response = client.post(
        "/api/v1/forge/delivery/evidence/validate?target_tags=delivery&target_match=all",
        headers={**_headers(), "content-type": "application/json"},
        content=request_body,
    )

    assert response.status_code == 200
    assert response.content == response_body
    assert observed == {
        "body": request_body,
        "query": "",
        "authorization": "Bearer test-token",
        "user_id": "user-a",
    }


@pytest.mark.parametrize("operation", DELIVERY_OPERATIONS)
@respx.mock
def test_delivery_typed_operations_proxy_to_selected_remote_instance(operation: str) -> None:
    client = _client(
        [
            _instance("default", base_url="http://default", is_default=True),
            _instance("target", base_url="http://target"),
        ]
    )
    status_code = 201 if operation == "workspaces/allocate" else 200
    upstream_body = b'{"evidence":{"signature":"upstream-signed"}}'
    route = respx.post(f"http://target/api/v1/forge/delivery/{operation}").mock(
        return_value=Response(
            status_code,
            content=upstream_body,
            headers={"content-type": "application/json"},
        )
    )

    response = client.post(
        f"/api/v1/forge/delivery/{operation}?instance_id=target",
        headers=_headers(),
        json={"operation": operation},
    )

    assert response.status_code == status_code
    assert response.content == upstream_body
    assert route.called
    request = route.calls.last.request
    assert request.url.query == b""
    assert request.headers["authorization"] == "Bearer test-token"
    # A remote Guild instance never sees a client-supplied x-auth-* header.
    assert "x-auth-user-id" not in request.headers


def test_request_remote_returns_502_on_a_tls_pin_mismatch(monkeypatch) -> None:
    """_request_remote's own guild_transport enforcement (build_guild_httpx_client
    raising GuildTransportError) maps to a 502 — the upstream is never
    contacted at all when the pin fails."""
    monkeypatch.setattr(
        "niuu.adapters.outbound.guild_transport.fetch_leaf_certificate_der",
        lambda *a, **k: b"not the pinned certificate",
    )
    pinned_fingerprint = hashlib.sha256(b"the actual expected certificate").hexdigest()
    client = _client(
        [
            _instance(
                "target",
                base_url="https://target",
                config={"tls_fingerprint": pinned_fingerprint},
            )
        ]
    )

    response = client.post(
        "/api/v1/forge/delivery/refs/resolve?instance_id=target",
        headers=_headers(),
        json={"operation": "refs/resolve"},
    )

    assert response.status_code == 502
    assert "does not match" in response.json()["detail"]


@respx.mock
def test_delivery_proxy_preserves_upstream_authorization_failure() -> None:
    client = _client([_instance("target", base_url="http://target")])
    route = respx.post("http://target/api/v1/forge/delivery/refs/resolve").mock(
        return_value=Response(
            403,
            content=b'{"detail":"Delivery operation denied"}',
            headers={"content-type": "application/json"},
        )
    )

    response = client.post(
        "/api/v1/forge/delivery/refs/resolve?instance_id=target",
        headers=_headers(),
        json={"repository": "org/repo", "ref": "main"},
    )

    assert response.status_code == 403
    assert response.json() == {"detail": "Delivery operation denied"}
    assert route.called


@respx.mock
def test_delivery_proxy_rejects_inaccessible_instance_and_unknown_operation() -> None:
    client = _client([_instance("hidden", base_url="http://hidden", tenant_id="other")])

    inaccessible = client.post(
        "/api/v1/forge/delivery/refs/resolve?instance_id=hidden",
        headers=_headers(),
        json={"repository": "org/repo", "ref": "main"},
    )
    unknown = client.post(
        "/api/v1/forge/delivery/admin/reload?instance_id=hidden",
        headers=_headers(),
        json={},
    )

    assert inaccessible.status_code == 404
    assert inaccessible.json()["detail"] == "Target not found: hidden"
    assert unknown.status_code == 404
    assert unknown.json()["detail"] == "Unknown delivery operation"
    assert len(respx.calls) == 0


def test_list_sessions_can_dispatch_to_embedded_local_target() -> None:
    embedded = FastAPI()

    @embedded.get("/api/v1/forge/sessions")
    async def list_local_sessions() -> list[dict[str, Any]]:
        return [{"id": "local-s1", "name": "Local", "status": "running"}]

    client = _client(
        [
            _instance(
                "local",
                base_url="embedded://local-forge",
                is_default=True,
                config={"transport": "embedded"},
            )
        ],
        embedded_forge_app=embedded,
    )

    response = client.get("/api/v1/forge/sessions", headers=_headers())

    assert response.status_code == 200
    assert response.json() == [
        {
            "id": "local-s1",
            "name": "Local",
            "status": "running",
            "instance_id": "local",
            "instance_name": "Instance local",
            "instance_slug": "local",
        }
    ]


def test_resident_control_dispatches_through_embedded_target() -> None:
    embedded = FastAPI()
    runtime = {
        "id": "resident-1",
        "name": "Local NemoClaw",
        "backend": "local",
        "engine": "openclaw",
    }

    @embedded.get("/api/v1/forge/resident-profiles")
    async def profiles() -> list[dict[str, Any]]:
        return [{"id": "nemoclaw-local", "backend": "local", "engine": "openclaw"}]

    @embedded.get("/api/v1/forge/resident-runtimes")
    async def runtimes() -> list[dict[str, Any]]:
        return [runtime]

    @embedded.post("/api/v1/forge/resident-runtimes", status_code=201)
    async def create_runtime(body: dict[str, Any]) -> dict[str, Any]:
        assert body["profile_id"] == "nemoclaw-local"
        assert "instance_id" not in body
        return runtime

    @embedded.get("/api/v1/forge/resident-runtimes/{runtime_id}")
    async def get_runtime(runtime_id: str) -> dict[str, Any]:
        assert runtime_id == runtime["id"]
        return runtime

    @embedded.post("/api/v1/forge/resident-runtimes/{runtime_id}/restart")
    async def restart_runtime(runtime_id: str) -> dict[str, Any]:
        return {**runtime, "id": runtime_id, "observed_state": "active"}

    @embedded.get("/api/v1/forge/resident-runtimes/{runtime_id}/sessions")
    async def list_native_sessions(runtime_id: str) -> list[dict[str, Any]]:
        return [{"id": "session-1", "resident_id": runtime_id}]

    @embedded.post("/api/v1/forge/resident-runtimes/{runtime_id}/sessions", status_code=201)
    async def create_native_session(runtime_id: str) -> dict[str, Any]:
        return {"id": "session-2", "resident_id": runtime_id}

    client = _client(
        [
            _instance(
                "local",
                base_url="embedded://local-forge",
                is_default=True,
                config={"transport": "embedded"},
            )
        ],
        embedded_forge_app=embedded,
    )

    profiles_response = client.get("/api/v1/forge/resident-profiles", headers=_headers())
    assert profiles_response.status_code == 200
    assert profiles_response.json()[0]["instance_id"] == "local"
    assert client.get("/api/v1/forge/resident-runtimes", headers=_headers()).status_code == 200
    created = client.post(
        "/api/v1/forge/resident-runtimes",
        headers=_headers(),
        json={"profile_id": "nemoclaw-local", "name": "Nemo", "instance_id": "local"},
    )
    assert created.status_code == 201
    assert created.json()["instance_id"] == "local"
    assert (
        client.post(
            "/api/v1/forge/resident-runtimes/resident-1/restart",
            headers=_headers(),
        ).status_code
        == 200
    )
    sessions = client.get(
        "/api/v1/forge/resident-runtimes/resident-1/sessions",
        headers=_headers(),
    )
    assert sessions.json()[0]["instance_id"] == "local"
    created_session = client.post(
        "/api/v1/forge/resident-runtimes/resident-1/sessions",
        headers=_headers(),
        json={"title": "New session"},
    )
    assert created_session.status_code == 201
    assert created_session.json()["instance_id"] == "local"


def test_resident_a2a_card_and_jsonrpc_relay_to_the_owning_target() -> None:
    embedded = FastAPI()
    runtime = {"id": "resident-1", "name": "Muninn", "backend": "helmrelease", "engine": "ravn"}
    seen: dict[str, Any] = {}

    @embedded.get("/api/v1/forge/resident-runtimes/{runtime_id}")
    async def get_runtime(runtime_id: str) -> dict[str, Any]:
        return runtime

    @embedded.get("/api/v1/forge/resident-runtimes/{runtime_id}/a2a/.well-known/agent-card.json")
    async def card(runtime_id: str) -> StarletteResponse:
        return StarletteResponse(
            content=b'{"name":"Muninn"}',
            media_type="application/json",
            headers={"Cache-Control": "private, max-age=60"},
        )

    @embedded.post("/api/v1/forge/resident-runtimes/{runtime_id}/a2a")
    async def jsonrpc(runtime_id: str, request: Request) -> StarletteResponse:
        seen["body"] = await request.body()
        seen["version"] = request.headers.get("a2a-version")
        return StarletteResponse(
            content=b'{"jsonrpc":"2.0","id":1,"result":{"task":{"id":"t"}}}',
            media_type="application/json",
        )

    client = _client(
        [
            _instance(
                "local",
                base_url="embedded://local-forge",
                is_default=True,
                config={"transport": "embedded"},
            )
        ],
        embedded_forge_app=embedded,
    )

    card_response = client.get(
        "/api/v1/forge/resident-runtimes/resident-1/a2a/.well-known/agent-card.json",
        headers=_headers(),
    )
    rpc_body = b'{"jsonrpc":"2.0","id":1,"method":"GetTask","params":{"id":"t"}}'
    rpc_response = client.post(
        "/api/v1/forge/resident-runtimes/resident-1/a2a",
        headers={**_headers(), "A2A-Version": "1.0", "Content-Type": "application/json"},
        content=rpc_body,
    )

    assert card_response.status_code == 200
    assert card_response.json() == {"name": "Muninn"}
    assert card_response.headers["cache-control"] == "private, max-age=60"
    assert rpc_response.status_code == 200
    assert rpc_response.json()["result"] == {"task": {"id": "t"}}
    assert seen == {"body": rpc_body, "version": "1.0"}


def test_upstream_error_detail_is_forwarded_without_a_second_wrapper() -> None:
    """A Forge 409 arrives as its own message, not as a JSON body inside detail."""
    from fastapi import HTTPException

    from niuu.adapters.inbound.rest_volundr import _ensure_remote_success

    body = {"detail": "No session slot is free: 4 of 4 sessions are running on this host."}
    response = httpx.Response(409, json=body, request=httpx.Request("POST", "http://forge/x"))
    with pytest.raises(HTTPException) as info:
        _ensure_remote_success(response)
    assert info.value.status_code == 409
    assert info.value.detail == body["detail"]

    plain = httpx.Response(502, text="Bad Gateway", request=httpx.Request("GET", "http://f/y"))
    with pytest.raises(HTTPException) as info:
        _ensure_remote_success(plain)
    assert info.value.detail == "Bad Gateway"

    empty = httpx.Response(503, request=httpx.Request("GET", "http://f/z"))
    with pytest.raises(HTTPException) as info:
        _ensure_remote_success(empty)
    assert info.value.detail == "Service Unavailable"

    _ensure_remote_success(httpx.Response(200, request=httpx.Request("GET", "http://f/ok")))


def test_embedded_target_fails_loud_without_local_app() -> None:
    client = _client(
        [
            _instance(
                "local",
                base_url="embedded://local-forge",
                config={"transport": "embedded"},
            )
        ]
    )

    response = client.post(
        "/api/v1/forge/sessions",
        headers=_headers(),
        json={"workspace": "repo-a"},
    )

    assert response.status_code == 502
    assert response.json()["detail"] == "Embedded Forge target is not available in this process"


@respx.mock
def test_list_sessions_merges_visible_instances_and_forwards_auth() -> None:
    client = _client(
        [
            _instance("tenant-a-volundr", base_url="http://volundr-a"),
            _instance("tenant-b-volundr", base_url="http://volundr-b", tenant_id="tenant-b"),
        ]
    )
    sessions_route = respx.get("http://volundr-a/api/v1/forge/sessions").mock(
        return_value=Response(
            200,
            json=[{"id": "s1", "name": "Session 1", "status": "running", "last_active": 5}],
        )
    )

    response = client.get("/api/v1/forge/sessions", headers=_headers())

    assert response.status_code == 200
    assert response.json() == [
        {
            "id": "s1",
            "name": "Session 1",
            "status": "running",
            "last_active": 5,
            "instance_id": "tenant-a-volundr",
            "instance_name": "Instance tenant-a-volundr",
            "instance_slug": "tenant-a-volundr",
        }
    ]
    assert sessions_route.calls.last.request.headers["authorization"] == "Bearer test-token"
    assert "x-auth-tenant" not in sessions_route.calls.last.request.headers


@respx.mock
def test_get_session_searches_visible_instances() -> None:
    client = _client(
        [
            _instance("alpha", base_url="http://alpha"),
            _instance("beta", base_url="http://beta"),
        ]
    )
    respx.get("http://alpha/api/v1/forge/sessions/s2").mock(return_value=Response(404))
    respx.get("http://beta/api/v1/forge/sessions/s2").mock(
        return_value=Response(200, json={"id": "s2", "name": "Session 2", "status": "running"})
    )

    response = client.get("/api/v1/forge/sessions/s2", headers=_headers())

    assert response.status_code == 200
    payload: dict[str, Any] = response.json()
    assert payload["id"] == "s2"
    assert payload["instance_id"] == "beta"
    assert payload["instance_name"] == "Instance beta"


@pytest.mark.parametrize("resource", ["sessions", "resident-runtimes"])
@respx.mock
def test_owner_lookup_finds_resource_despite_unreachable_instance(resource: str) -> None:
    client = _client(
        [
            _instance("offline", base_url="http://offline"),
            _instance("noatun", base_url="http://noatun"),
        ]
    )
    respx.get(f"http://offline/api/v1/forge/{resource}/s2").mock(
        side_effect=ConnectTimeout("offline")
    )
    respx.get(f"http://noatun/api/v1/forge/{resource}/s2").mock(
        return_value=Response(200, json={"id": "s2", "status": "running"})
    )
    response = client.get(f"/api/v1/forge/{resource}/s2", headers=_headers())
    assert response.status_code == 200
    assert response.json()["instance_id"] == "noatun"


@respx.mock
def test_incomplete_owner_lookup_is_not_reported_as_missing() -> None:
    client = _client(
        [
            _instance("offline", base_url="http://offline"),
            _instance("noatun", base_url="http://noatun"),
        ]
    )
    respx.get("http://offline/api/v1/forge/sessions/s2").mock(side_effect=ConnectTimeout("offline"))
    respx.get("http://noatun/api/v1/forge/sessions/s2").mock(return_value=Response(404))
    response = client.get("/api/v1/forge/sessions/s2", headers=_headers())
    assert response.status_code == 502


async def test_owner_lookup_cancels_stalled_probes_after_finding_owner(monkeypatch) -> None:
    import asyncio

    from fastapi import Request

    from niuu.adapters.inbound import rest_volundr

    cancelled = asyncio.Event()

    async def probe(instance, request, **kwargs):
        if instance.id == "offline":
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        return Response(200, json={"id": "s2"})

    monkeypatch.setattr(rest_volundr, "_request_remote", probe)
    service = StubInstanceService(
        [
            _instance("offline", base_url="http://offline"),
            _instance("noatun", base_url="http://noatun"),
        ]
    )
    principal = Principal(user_id="user-a", email="", tenant_id="tenant-a", roles=[])
    owner, _ = await asyncio.wait_for(
        rest_volundr._find_session_owner(
            service, principal, Request({"type": "http", "query_string": b"", "headers": []}), "s2"
        ),
        timeout=1,
    )
    assert owner.id == "noatun"
    assert cancelled.is_set()


@respx.mock
def test_get_session_rebases_target_relative_chat_endpoint() -> None:
    client = _client([_instance("noatun", base_url="https://niuu.noatun.asgard.niuu.world")])
    respx.get("https://niuu.noatun.asgard.niuu.world/api/v1/forge/sessions/s2").mock(
        return_value=Response(
            200,
            json={
                "id": "s2",
                "status": "running",
                "chat_endpoint": "/s/s2/session",
            },
        )
    )

    response = client.get("/api/v1/forge/sessions/s2", headers=_headers())

    assert response.status_code == 200
    assert response.json()["chat_endpoint"] == ("wss://niuu.noatun.asgard.niuu.world/s/s2/session")


_STARTUP = {
    "started_at": "2026-11-06T12:00:00Z",
    "handed_off_at": "2026-11-06T12:00:01Z",
    "stages": [
        {
            "key": "schedule",
            "label": "Scheduling",
            "state": "done",
            "detail": "On node hnoss",
            "started_at": "2026-11-06T12:00:00Z",
            "finished_at": "2026-11-06T12:00:02Z",
        },
        {
            "key": "containers",
            "label": "Starting containers",
            "state": "active",
            "detail": "Pulling image skuld:1",
            "started_at": "2026-11-06T12:00:02Z",
            "finished_at": None,
        },
    ],
    "progress_error": None,
}


@respx.mock
def test_a_remote_forges_launch_stages_reach_the_session_listing_and_read_unchanged() -> None:
    client = _client([_instance("noatun", base_url="http://noatun")])
    session = {"id": "s7", "name": "Starting", "status": "starting", "startup": _STARTUP}
    respx.get("http://noatun/api/v1/forge/sessions").mock(
        return_value=Response(200, json=[session])
    )
    respx.get("http://noatun/api/v1/forge/sessions/s7").mock(
        return_value=Response(200, json=session)
    )

    listed = client.get("/api/v1/forge/sessions", headers=_headers())
    read = client.get("/api/v1/forge/sessions/s7", headers=_headers())

    assert listed.status_code == read.status_code == 200
    assert listed.json()[0]["startup"] == _STARTUP
    assert read.json()["startup"] == _STARTUP
    assert read.json()["instance_id"] == "noatun"


@respx.mock
def test_a_session_without_a_recorded_launch_stays_null_through_the_facade() -> None:
    client = _client([_instance("noatun", base_url="http://noatun")])
    respx.get("http://noatun/api/v1/forge/sessions/s8").mock(
        return_value=Response(200, json={"id": "s8", "status": "running", "startup": None})
    )

    read = client.get("/api/v1/forge/sessions/s8", headers=_headers())

    assert read.status_code == 200
    assert read.json()["startup"] is None


@respx.mock
def test_list_sessions_ignores_errors_and_sorts_last_active_descending() -> None:
    client = _client(
        [
            _instance("alpha", base_url="http://alpha"),
            _instance("beta", base_url="http://beta"),
            _instance("gamma", base_url="http://gamma"),
        ]
    )
    respx.get("http://alpha/api/v1/forge/sessions?status=running").mock(
        return_value=Response(
            200,
            json=[{"id": "s1", "name": "Alpha", "status": "running", "last_active": "10"}],
        )
    )
    respx.get("http://beta/api/v1/forge/sessions?status=running").mock(
        return_value=Response(
            200,
            json=[
                {"id": "s2", "name": "Beta", "status": "running", "lastActive": 25},
                "invalid-item",
            ],
        )
    )
    respx.get("http://gamma/api/v1/forge/sessions?status=running").mock(return_value=Response(503))

    response = client.get(
        "/api/v1/forge/sessions?status=running",
        headers=_headers(),
    )

    assert response.status_code == 200
    assert [item["id"] for item in response.json()] == ["s2", "s1"]
    # A failed instance's contribution is dropped from the merged list, but
    # not silently — it is named, additively, on the response so a caller
    # can tell "nothing reported" apart from "one node was unreachable".
    failures = json.loads(response.headers["X-Niuu-Source-Failures"])
    assert failures == [
        {
            "instanceId": "gamma",
            "name": "Instance gamma",
            "status": "unreachable",
            "error": "HTTP 503",
        }
    ]


@pytest.mark.parametrize("archived", [False, True])
@respx.mock
def test_selected_host_uses_its_own_registry_and_preserves_filters(archived: bool) -> None:
    """Two real router layers with independent registry IDs, as on Thor/Build Bro."""
    embedded = FastAPI()

    @embedded.get("/api/v1/forge/sessions")
    async def local_sessions(status: str | None = None) -> list[dict[str, Any]]:
        return [{"id": "bro-session", "status": status or "running"}]

    remote = _client(
        [_instance("bro-local-id", base_url="embedded://local", config={"transport": "embedded"})],
        embedded_forge_app=embedded,
    )
    outer = _client(
        [
            _instance("thor-bro-id", base_url="http://build-bro"),
            _instance("unreachable", base_url="http://unreachable"),
        ]
    )

    def downstream(request):
        response = remote.get(request.url.raw_path.decode(), headers=_headers())
        return Response(response.status_code, json=response.json())

    route = respx.get("http://build-bro/api/v1/forge/sessions").mock(side_effect=downstream)
    suffix = "&status=archived" if archived else ""
    response = outer.get(
        "/api/v1/forge/sessions?instance_id=thor-bro-id&tag=a&tag=b" + suffix,
        headers=_headers(),
    )
    assert response.status_code == 200
    assert response.json()[0]["id"] == "bro-session"
    assert response.json()[0]["instance_id"] == "thor-bro-id"
    assert response.json()[0]["status"] == ("archived" if archived else "running")
    assert len(route.calls) == 1
    assert "instance_id" not in route.calls.last.request.url.params
    assert route.calls.last.request.url.params.get_list("tag") == ["a", "b"]
    assert len(respx.calls) == 1  # An unrelated unavailable host is never contacted.


@pytest.mark.parametrize("status_code", [403, 404, 503])
@respx.mock
def test_selected_session_inventory_preserves_remote_http_failures(status_code: int) -> None:
    client = _client([_instance("bro", base_url="http://bro")])
    respx.get("http://bro/api/v1/forge/sessions").respond(
        status_code, json={"detail": "Target is unavailable"}
    )
    response = client.get("/api/v1/forge/sessions?instance_id=bro", headers=_headers())
    assert response.status_code == status_code
    assert "Target is unavailable" in response.json()["detail"]


@respx.mock
def test_selected_session_inventory_reports_transport_failure() -> None:
    client = _client([_instance("bro", base_url="http://bro")])
    respx.get("http://bro/api/v1/forge/sessions").mock(side_effect=ConnectError("Offline"))
    response = client.get("/api/v1/forge/sessions?instance_id=bro", headers=_headers())
    assert response.status_code == 502
    assert "unavailable" in response.json()["detail"]


@pytest.mark.parametrize("payload", [{}, ["invalid"], [{"status": "running"}]])
@respx.mock
def test_selected_session_inventory_rejects_malformed_responses(payload: Any) -> None:
    client = _client([_instance("bro", base_url="http://bro")])
    respx.get("http://bro/api/v1/forge/sessions").respond(200, json=payload)
    response = client.get("/api/v1/forge/sessions?instance_id=bro", headers=_headers())
    assert response.status_code == 502


@respx.mock
def test_selected_session_inventory_rejects_html_response() -> None:
    client = _client([_instance("bro", base_url="http://bro")])
    respx.get("http://bro/api/v1/forge/sessions").respond(200, text="<html>Login</html>")
    response = client.get("/api/v1/forge/sessions?instance_id=bro", headers=_headers())
    assert response.status_code == 502


def test_selected_session_inventory_reports_missing_embedded_app() -> None:
    client = _client(
        [_instance("local", base_url="embedded://local", config={"transport": "embedded"})]
    )
    response = client.get("/api/v1/forge/sessions?instance_id=local", headers=_headers())
    assert response.status_code == 502
    assert "Embedded Forge" in response.json()["detail"]


@respx.mock
def test_selected_session_inventory_rejects_hidden_target_without_contacting_it() -> None:
    client = _client([_instance("private", base_url="http://private", tenant_id="other")])
    response = client.get("/api/v1/forge/sessions?instance_id=private", headers=_headers())
    assert response.status_code == 404
    assert len(respx.calls) == 0


@respx.mock
def test_get_session_returns_404_when_no_visible_instance_owns_it() -> None:
    client = _client(
        [
            _instance("alpha", base_url="http://alpha"),
            _instance("beta", base_url="http://beta"),
        ]
    )
    respx.get("http://alpha/api/v1/forge/sessions/missing").mock(return_value=Response(404))
    respx.get("http://beta/api/v1/forge/sessions/missing").mock(return_value=Response(404))

    response = client.get("/api/v1/forge/sessions/missing", headers=_headers())

    assert response.status_code == 404
    assert response.json()["detail"] == "Session not found: missing"


@respx.mock
def test_a_session_its_node_refuses_is_that_refusal_not_a_404() -> None:
    """Only the node that holds a session can refuse it, so the caller hears the refusal.

    A 404 told an invited person's web client that the session was gone, and the client
    falls back to the room view only on a refusal.
    """
    client = _client(
        [
            _instance("alpha", base_url="http://alpha"),
            _instance("beta", base_url="http://beta"),
        ]
    )
    respx.get("http://alpha/api/v1/forge/sessions/shared").mock(return_value=Response(404))
    respx.get("http://beta/api/v1/forge/sessions/shared").mock(
        return_value=Response(403, json={"detail": "Access denied to session shared"})
    )

    response = client.get("/api/v1/forge/sessions/shared", headers=_headers())

    assert response.status_code == 403
    assert response.json()["detail"] == "Access denied to session shared"


_SHARED = "b2a2aee6-f8ca-41ea-ae3a-bd9fa392c8e1"
_TRANSCRIPT_READS = [
    ("/conversation", {"turns": [{"id": "t1"}]}),
    ("/conversation/turns/t1", {"id": "t1"}),
    ("/tool-result/tu1", {"tool_use_id": "tu1", "content": []}),
    ("/attachments", {"items": []}),
    ("/read-state", {"is_unread": False}),
]


@respx.mock
@pytest.mark.parametrize(("suffix", "answer"), _TRANSCRIPT_READS)
def test_an_invitee_reads_the_transcript_on_the_node_that_refuses_them_the_session(
    suffix: str, answer: dict
) -> None:
    """The node refuses an invitee the session ("read") but opens its transcript on
    "read_room": the facade must take them to that node, not answer "not found"."""
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get(f"http://alpha/api/v1/forge/sessions/{_SHARED}").mock(
        return_value=Response(403, json={"detail": "Access denied"})
    )
    route = respx.get(f"http://alpha/api/v1/forge/sessions/{_SHARED}{suffix}").mock(
        return_value=Response(200, json=answer)
    )

    response = client.get(f"/api/v1/forge/sessions/{_SHARED}{suffix}", headers=_headers())

    assert response.status_code == 200
    body = response.json()
    body.pop("_prep", None)  # the facade's own timings on a conversation page
    assert body == answer
    assert route.calls.last.request.headers["authorization"] == "Bearer test-token"


@respx.mock
def test_an_invitees_read_state_change_goes_to_the_node_that_refuses_them_the_session() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get(f"http://alpha/api/v1/forge/sessions/{_SHARED}").mock(
        return_value=Response(403, json={"detail": "Access denied"})
    )
    route = respx.patch(f"http://alpha/api/v1/forge/sessions/{_SHARED}/read-state").mock(
        return_value=Response(200, json={"is_unread": False})
    )

    response = client.patch(
        f"/api/v1/forge/sessions/{_SHARED}/read-state",
        headers=_headers(),
        json={"state": "read", "expected_revision": 1, "through_seq": 3},
    )

    assert response.status_code == 200
    assert route.called


@respx.mock
def test_the_transcript_node_decides_and_its_refusal_reaches_the_caller() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get(f"http://alpha/api/v1/forge/sessions/{_SHARED}").mock(
        return_value=Response(403, json={"detail": "Access denied"})
    )
    respx.get(f"http://alpha/api/v1/forge/sessions/{_SHARED}/conversation").mock(
        return_value=Response(403, json={"detail": f"Access denied to session {_SHARED}"})
    )

    response = client.get(f"/api/v1/forge/sessions/{_SHARED}/conversation", headers=_headers())

    assert response.status_code == 403


@respx.mock
def test_a_node_that_serves_the_session_wins_over_one_that_refuses_it() -> None:
    client = _client(
        [
            _instance("alpha", base_url="http://alpha"),
            _instance("beta", base_url="http://beta"),
        ]
    )
    respx.get(f"http://alpha/api/v1/forge/sessions/{_SHARED}").mock(
        return_value=Response(403, json={"detail": "Access denied"})
    )
    respx.get(f"http://beta/api/v1/forge/sessions/{_SHARED}").mock(
        return_value=Response(200, json={"id": _SHARED})
    )
    refusing = respx.get(f"http://alpha/api/v1/forge/sessions/{_SHARED}/conversation").mock(
        return_value=Response(403)
    )
    serving = respx.get(f"http://beta/api/v1/forge/sessions/{_SHARED}/conversation").mock(
        return_value=Response(200, json={"turns": []})
    )

    response = client.get(f"/api/v1/forge/sessions/{_SHARED}/conversation", headers=_headers())

    assert response.status_code == 200
    assert serving.called and not refusing.called


def test_get_session_rejects_invalid_remote_base_urls() -> None:
    client = _client([_instance("alpha", base_url="ftp://alpha")])

    response = client.get("/api/v1/forge/sessions/s2", headers=_headers())

    assert response.status_code == 502
    assert "http or https" in response.json()["detail"]


@respx.mock
def test_create_session_uses_requested_instance_and_strips_instance_hints() -> None:
    client = _client(
        [
            _instance("default", base_url="http://default", is_default=True),
            _instance("target", base_url="http://target"),
        ]
    )
    route = respx.post("http://target/api/v1/forge/sessions").mock(
        return_value=Response(200, json={"id": "s3", "name": "Created"})
    )

    response = client.post(
        "/api/v1/forge/sessions",
        headers=_headers(),
        json={
            "instance_id": "target",
            "instanceName": "ignored",
            "instance_name": "ignored-again",
            "workspace": "repo-a",
        },
    )

    assert response.status_code == 201
    assert response.json()["instance_id"] == "target"
    assert route.calls.last.request.read() == b'{"workspace":"repo-a"}'


@respx.mock
def test_create_session_syncs_custom_persona_to_selected_target() -> None:
    embedded = FastAPI()
    embedded.state.persona_registry = SimpleNamespace(
        get_persona=AsyncMock(
            return_value=SimpleNamespace(
                has_override=True,
                payload={"name": "custom-reviewer", "system_prompt_template": "Review"},
            )
        )
    )
    client = _client(
        [_instance("target", base_url="http://target", is_default=True)],
        embedded_forge_app=embedded,
    )
    respx.get("http://target/api/v1/personas/custom-reviewer").mock(return_value=Response(404))
    sync = respx.post("http://target/api/v1/personas").mock(
        return_value=Response(201, json={"name": "custom-reviewer"})
    )
    launch = respx.post("http://target/api/v1/forge/sessions").mock(
        return_value=Response(201, json={"id": "s-persona"})
    )

    response = client.post(
        "/api/v1/forge/sessions",
        headers=_headers(),
        json={"name": "review-session", "persona_name": "custom-reviewer"},
    )

    assert response.status_code == 201
    assert sync.called
    assert launch.called
    embedded.state.persona_registry.get_persona.assert_awaited_once_with(
        "user-a", "custom-reviewer"
    )


@respx.mock
def test_create_session_targets_instance_by_tags() -> None:
    client = _client(
        [
            _instance("cpu", base_url="http://cpu", is_default=True, tags=["us-west"]),
            _instance("gpu", base_url="http://gpu", tags=["gpu", "us-west"]),
        ]
    )
    # The cpu Forge falls short on its own tags, so the facade asks it for host tags.
    respx.get("http://cpu/api/v1/forge/compute/hosts/tag-sets").mock(return_value=Response(404))
    route = respx.post("http://gpu/api/v1/forge/sessions").mock(
        return_value=Response(200, json={"id": "s9", "name": "Created"})
    )

    response = client.post(
        "/api/v1/forge/sessions",
        headers=_headers(),
        json={"target_tags": ["gpu"], "workspace": "repo-a"},
    )

    assert response.status_code == 201
    assert response.json()["instance_id"] == "gpu"
    # The targeting hints are stripped before forwarding to the backend.
    assert route.calls.last.request.read() == b'{"workspace":"repo-a"}'


@respx.mock
def test_create_session_fails_loud_when_no_instance_matches_tags() -> None:
    client = _client([_instance("cpu", base_url="http://cpu", is_default=True, tags=["us-west"])])
    respx.get("http://cpu/api/v1/forge/compute/hosts/tag-sets").mock(return_value=Response(404))

    response = client.post(
        "/api/v1/forge/sessions",
        headers=_headers(),
        json={"target_tags": ["gpu"], "workspace": "repo-a"},
    )

    assert response.status_code == 503
    assert "gpu" in response.json()["detail"]


@respx.mock
def test_create_session_uses_default_instance_and_handles_missing_registry_or_bad_payload() -> None:
    client = _client([_instance("default", base_url="http://default", is_default=True)])
    respx.post("http://default/api/v1/forge/sessions").mock(
        return_value=Response(200, json=["bad"])
    )

    invalid_payload = client.post(
        "/api/v1/forge/sessions",
        headers=_headers(),
        json={"workspace": "repo-a"},
    )
    assert invalid_payload.status_code == 502

    missing_target = client.post(
        "/api/v1/forge/sessions",
        headers=_headers(),
        json={"instanceId": "missing"},
    )
    assert missing_target.status_code == 404

    empty_registry = _client([])
    unavailable = empty_registry.post(
        "/api/v1/forge/sessions",
        headers=_headers(),
        json={"workspace": "repo-a"},
    )
    assert unavailable.status_code == 503


@respx.mock
def test_get_stats_aggregates_totals_and_merges_sparklines() -> None:
    client = _client(
        [
            _instance("alpha", base_url="http://alpha"),
            _instance("beta", base_url="http://beta"),
        ]
    )
    respx.get("http://alpha/api/v1/forge/stats").mock(
        return_value=Response(
            200,
            json={
                "active_sessions": 2,
                "totalSessions": 5,
                "sessions_today": 1,
                "tokens_today": 10,
                "localTokens": 3,
                "cloud_tokens": 7,
                "costToday": 1.25,
                "sparklines": {"tokens": [1, 2], "cost": [0.5, 0.75], "sessionsToday": [1, 0]},
            },
        )
    )
    respx.get("http://beta/api/v1/forge/stats").mock(
        return_value=Response(
            200,
            json={
                "activeSessions": 4,
                "total_sessions": 6,
                "sessionsToday": 2,
                "tokensToday": 20,
                "local_tokens": 5,
                "cloudTokens": 9,
                "cost_today": 2.5,
                "sparklines": {"tokens": [3, 4, 5], "sessionsToday": [0, 2, 1]},
            },
        )
    )

    response = client.get("/api/v1/forge/stats", headers=_headers())

    assert response.status_code == 200
    assert response.json() == {
        "active_sessions": 6,
        "total_sessions": 11,
        "sessions_today": 3,
        "tokens_today": 30,
        "local_tokens": 8,
        "cloud_tokens": 16,
        "cost_today": 3.75,
        "sparklines": {
            "tokens": [4.0, 6.0, 5.0],
            "cost": [0.5, 0.75],
            "sessionsToday": [1.0, 2.0, 1.0],
        },
    }


@pytest.mark.parametrize(
    "endpoint,remote_path",
    [("stats", "/api/v1/forge/stats"), ("cluster/resources", "/api/v1/volundr/resources")],
)
@respx.mock
def test_dashboard_reads_target_only_and_preserve_remote_failures(
    endpoint: str, remote_path: str
) -> None:
    client = _client(
        [
            _instance("alpha", base_url="http://alpha"),
            _instance("offline", base_url="http://offline"),
        ]
    )
    route = respx.get(f"http://alpha{remote_path}").mock(
        return_value=Response(200, json={"tokens_today": 42, "nodes": []})
    )
    response = client.get(f"/api/v1/forge/{endpoint}?instance_id=alpha", headers=_headers())
    assert response.status_code == 200
    assert len(respx.calls) == 1
    if endpoint == "stats":
        assert response.json()["tokens_today"] == 42
        assert response.json()["instance_id"] == "alpha"
    else:
        assert response.json()["instances"][0]["id"] == "alpha"
    route.mock(return_value=Response(503, text="Host unavailable"))
    response = client.get(f"/api/v1/forge/{endpoint}?instance_id=alpha", headers=_headers())
    assert response.status_code == 503
    assert response.json()["detail"] == "Host unavailable"
    route.mock(return_value=Response(200, json=[]))
    assert (
        client.get(f"/api/v1/forge/{endpoint}?instance_id=alpha", headers=_headers()).status_code
        == 502
    )


@pytest.mark.parametrize("endpoint", ["stats", "cluster/resources"])
@respx.mock
def test_dashboard_target_must_be_visible(endpoint: str) -> None:
    client = _client([_instance("private", base_url="http://private", tenant_id="other")])
    response = client.get(f"/api/v1/forge/{endpoint}?instance_id=private", headers=_headers())
    assert response.status_code == 404
    assert len(respx.calls) == 0


@respx.mock
def test_get_cluster_resources_returns_camel_and_snake_resource_keys() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get("http://alpha/api/v1/volundr/resources").mock(
        return_value=Response(
            200,
            json={
                "resource_types": [
                    {
                        "name": "gpu",
                        "resource_key": "nvidia.com/gpu",
                        "display_name": "GPU",
                        "unit": "count",
                    }
                ],
                "nodes": [
                    {
                        "name": "node-a",
                        "labels": {},
                        "allocatable": {"nvidia.com/gpu": "1"},
                        "allocated": {},
                        "available": {"nvidia.com/gpu": "1"},
                    }
                ],
            },
        )
    )

    response = client.get("/api/v1/forge/cluster/resources", headers=_headers())

    assert response.status_code == 200
    payload = response.json()
    assert payload["resource_types"] == payload["resourceTypes"]
    assert payload["resourceTypes"][0]["resource_key"] == "nvidia.com/gpu"
    assert payload["resourceTypes"][0]["resourceKey"] == "nvidia.com/gpu"
    assert payload["resourceTypes"][0]["display_name"] == "GPU"
    assert payload["resourceTypes"][0]["displayName"] == "GPU"
    assert payload["instances"][0]["slug"] == "alpha"
    assert payload["nodes"][0]["name"] == "alpha/node-a"
    assert payload["nodes"][0]["instance_slug"] == "alpha"


@respx.mock
def test_list_mcp_servers_proxies_to_default_instance_credentials_surface() -> None:
    client = _client(
        [
            _instance("default", base_url="http://default", is_default=True),
            _instance("gpu", base_url="http://gpu", tags=["gpu"]),
        ]
    )
    route = respx.get("http://default/api/v1/credentials/mcp-servers").mock(
        return_value=Response(
            200,
            json=[
                {
                    "name": "linear",
                    "type": "stdio",
                    "command": "npx",
                    "args": ["-y", "@linear/mcp-server"],
                    "description": "Linear",
                }
            ],
        )
    )

    response = client.get("/api/v1/forge/mcp-servers", headers=_headers())

    assert response.status_code == 200
    assert response.json()[0]["name"] == "linear"
    assert route.called
    assert route.calls.last.request.headers["authorization"] == "Bearer test-token"


@respx.mock
def test_list_mcp_servers_can_target_instance_by_tags() -> None:
    client = _client(
        [
            _instance("cpu", base_url="http://cpu", is_default=True, tags=["cpu"]),
            _instance("gpu", base_url="http://gpu", tags=["gpu"]),
        ]
    )
    route = respx.get("http://gpu/api/v1/credentials/mcp-servers").mock(
        return_value=Response(200, json=[{"name": "mimir", "type": "sse"}])
    )

    response = client.get(
        "/api/v1/forge/mcp-servers?target_tags=gpu",
        headers=_headers(),
    )

    assert response.status_code == 200
    assert response.json() == [{"name": "mimir", "type": "sse"}]
    assert route.called


@respx.mock
def test_get_mcp_server_proxies_to_credentials_surface() -> None:
    client = _client([_instance("default", base_url="http://default", is_default=True)])
    route = respx.get("http://default/api/v1/credentials/mcp-servers/linear").mock(
        return_value=Response(
            200,
            json={
                "name": "linear",
                "type": "stdio",
                "command": "npx",
                "args": ["-y", "@linear/mcp-server"],
            },
        )
    )

    response = client.get("/api/v1/forge/mcp-servers/linear", headers=_headers())

    assert response.status_code == 200
    assert response.json()["name"] == "linear"
    assert route.called


@pytest.mark.parametrize(
    ("method", "path", "remote_path", "remote_response", "expected_status", "expected_body"),
    [
        ("post", "/sessions/s2/stop", "/sessions/s2/stop", {"ok": True}, 200, {"ok": True}),
        (
            "post",
            "/sessions/s2/start",
            "/sessions/s2/start",
            {"status": "starting"},
            200,
            {"status": "starting"},
        ),
        (
            "post",
            "/sessions/s2/resume",
            "/sessions/s2/resume",
            {"status": "starting"},
            200,
            {"status": "starting"},
        ),
        (
            "patch",
            "/sessions/s2/archive",
            "/sessions/s2/archive",
            {"archived": True},
            200,
            {"archived": True},
        ),
        (
            "patch",
            "/sessions/s2/restore",
            "/sessions/s2/restore",
            {"restored": True},
            200,
            {"restored": True},
        ),
        ("delete", "/sessions/s2?force=1", "/sessions/s2?force=1", None, 204, None),
        (
            "get",
            "/sessions/s2/conversation",
            "/sessions/s2/conversation",
            {"turns": [{"id": "turn-1"}]},
            200,
            {"turns": [{"id": "turn-1"}]},
        ),
        (
            "post",
            "/sessions/s2/messages",
            "/sessions/s2/messages",
            {"accepted": True},
            200,
            {"accepted": True},
        ),
        (
            "get",
            "/sessions/s2/logs?limit=5",
            "/sessions/s2/logs?limit=5",
            {"lines": ["a"]},
            200,
            {"lines": ["a"]},
        ),
        (
            "get",
            "/sessions/s2/logs/aggregate?tail=1",
            "/sessions/s2/logs/aggregate?tail=1",
            {"lines": ["agg"]},
            200,
            {"lines": ["agg"]},
        ),
        (
            "get",
            "/sessions/s2/help/requests",
            "/sessions/s2/help/requests",
            {"requests": [{"id": "help-1"}]},
            200,
            {"requests": [{"id": "help-1"}]},
        ),
        (
            "get",
            "/sessions/s2/trace",
            "/sessions/s2/trace",
            {"spans": [{"id": "span-1"}], "lanes": [{"key": "skuld"}]},
            200,
            {"spans": [{"id": "span-1"}], "lanes": [{"key": "skuld"}]},
        ),
        (
            "get",
            "/sessions/s2/trace/summary",
            "/sessions/s2/trace/summary",
            {"turn_count": 1, "tool_call_count": 2},
            200,
            {"turn_count": 1, "tool_call_count": 2},
        ),
        (
            "get",
            "/chronicles/s2/timeline?limit=3",
            "/chronicles/s2/timeline?limit=3",
            [{"message": "chronicle"}],
            200,
            [{"message": "chronicle"}],
        ),
    ],
)
@respx.mock
def test_proxy_routes_forward_to_session_owner(
    method: str,
    path: str,
    remote_path: str,
    remote_response: dict[str, Any] | list[dict[str, Any]] | None,
    expected_status: int,
    expected_body: dict[str, Any] | list[dict[str, Any]] | None,
) -> None:
    client = _client(
        [
            _instance("alpha", base_url="http://alpha"),
            _instance("beta", base_url="http://beta"),
        ]
    )
    respx.get("http://alpha/api/v1/forge/sessions/s2").mock(return_value=Response(404))
    respx.get("http://beta/api/v1/forge/sessions/s2").mock(
        return_value=Response(200, json={"id": "s2", "name": "Session 2"})
    )
    route = respx.route(
        method=method.upper(),
        url=f"http://beta/api/v1/forge{remote_path}",
    ).mock(
        return_value=Response(200, json=remote_response)
        if remote_response is not None
        else Response(204)
    )
    request_kwargs: dict[str, Any] = {"headers": _headers()}
    if method == "post" and path.endswith("/messages"):
        request_kwargs["json"] = {"text": "hello"}

    response = getattr(client, method)(
        f"/api/v1/forge{path}",
        **request_kwargs,
    )

    assert response.status_code == expected_status
    if expected_body is not None:
        payload = response.json()
        if isinstance(expected_body, dict):
            for key, value in expected_body.items():
                assert payload[key] == value
            if path.endswith(("/stop", "/archive", "/restore")):
                assert payload["instance_id"] == "beta"
                assert payload["instance_name"] == "Instance beta"
        else:
            assert payload == expected_body
    else:
        assert response.content == b""
    assert route.called


@pytest.mark.parametrize(
    ("suffix", "payload"),
    [
        ("trace", {"spans": [{"id": "span-1"}], "lanes": []}),
        ("trace/summary", {"turn_count": 1, "tool_call_count": 0}),
    ],
)
@respx.mock
def test_trace_routes_fall_back_to_resident_owner(suffix: str, payload: dict[str, Any]) -> None:
    client = _client(
        [
            _instance("alpha", base_url="http://alpha"),
            _instance("beta", base_url="http://beta"),
        ]
    )
    for base_url in ("http://alpha", "http://beta"):
        respx.get(f"{base_url}/api/v1/forge/sessions/resident-1").mock(return_value=Response(404))
    respx.get("http://alpha/api/v1/forge/resident-runtimes/resident-1").mock(
        return_value=Response(404)
    )
    respx.get("http://beta/api/v1/forge/resident-runtimes/resident-1").mock(
        return_value=Response(200, json={"id": "resident-1", "name": "Hermes"})
    )
    route = respx.get(f"http://beta/api/v1/forge/sessions/resident-1/{suffix}").mock(
        return_value=Response(200, json=payload)
    )

    response = client.get(
        f"/api/v1/forge/sessions/resident-1/{suffix}",
        headers=_headers(),
    )

    assert response.status_code == 200
    assert response.json() == payload
    assert route.called


@respx.mock
def test_room_operations_proxy_to_the_session_owner() -> None:
    client = _client([_instance("beta", base_url="http://beta")])
    respx.get("http://beta/api/v1/forge/sessions/s2").mock(
        return_value=Response(200, json={"id": "s2", "name": "Session 2"})
    )
    route = respx.post("http://beta/api/v1/forge/sessions/s2/room/direct").mock(
        return_value=Response(200, json={"status": "sent"})
    )

    response = client.post(
        "/api/v1/forge/sessions/s2/room/direct",
        headers=_headers(),
        json={"target_peer_id": "flock-coordinator", "content": "start"},
    )

    assert response.status_code == 200
    assert response.json() == {"status": "sent"}
    assert route.called


@respx.mock
def test_answer_help_request_proxies_to_the_session_owner() -> None:
    client = _client([_instance("beta", base_url="http://beta")])
    respx.get("http://beta/api/v1/forge/sessions/s2").mock(
        return_value=Response(200, json={"id": "s2", "name": "Session 2"})
    )
    route = respx.post("http://beta/api/v1/forge/sessions/s2/help/requests/help%201/answer").mock(
        return_value=Response(200, json={"status": "answered"})
    )

    response = client.post(
        "/api/v1/forge/sessions/s2/help/requests/help%201/answer",
        headers=_headers(),
        json={"answer": "Yes"},
    )

    assert response.status_code == 200
    assert response.json() == {"status": "answered"}
    assert route.called


@respx.mock
def test_update_session_proxies_put_rename_to_owner_with_body() -> None:
    # PUT /sessions/{id} (rename/update, contract §2.1) — the aggregate only
    # registered GET/DELETE on this path, so web + iOS renames 405'd.
    client = _client([_instance("beta", base_url="http://beta")])
    respx.get("http://beta/api/v1/forge/sessions/s2").mock(
        return_value=Response(200, json={"id": "s2", "name": "old-name"})
    )
    route = respx.put("http://beta/api/v1/forge/sessions/s2").mock(
        return_value=Response(200, json={"id": "s2", "name": "new-name"})
    )

    response = client.put(
        "/api/v1/forge/sessions/s2",
        headers=_headers(),
        json={"name": "new-name"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["name"] == "new-name"
    assert payload["instance_id"] == "beta"
    assert route.called
    import json as _json

    assert _json.loads(route.calls.last.request.content) == {"name": "new-name"}


@respx.mock
def test_update_session_description_passes_explicit_null_through_to_owner() -> None:
    client = _client([_instance("beta", base_url="http://beta")])
    respx.get("http://beta/api/v1/forge/sessions/s2").mock(
        return_value=Response(200, json={"id": "s2", "name": "Session 2"})
    )
    stored = {"id": "s2", "short_description": "Done: shipped", "description": None}
    route = respx.put("http://beta/api/v1/forge/sessions/s2/description").mock(
        return_value=Response(200, json=stored)
    )

    response = client.put(
        "/api/v1/forge/sessions/s2/description",
        headers=_headers(),
        json={"short_description": "Done: shipped", "description": None},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["instance_id"] == "beta"
    assert {key: payload[key] for key in stored} == stored
    import json as _json

    assert _json.loads(route.calls.last.request.content) == {
        "short_description": "Done: shipped",
        "description": None,
    }


@pytest.mark.parametrize(
    ("remote", "status"),
    [
        (Response(405, json={"detail": "Method Not Allowed"}), 501),
        (Response(404, json={"detail": "Not Found"}), 501),
        (Response(404, text="gone"), 404),
        (Response(404, json={"detail": "Session not found: s2"}), 404),
        (Response(403, json={"detail": "bound to another session"}), 403),
    ],
)
@respx.mock
def test_update_session_description_on_an_older_owner_is_501(remote, status) -> None:
    client = _client([_instance("beta", base_url="http://beta")])
    respx.get("http://beta/api/v1/forge/sessions/s2").mock(
        return_value=Response(200, json={"id": "s2", "name": "Session 2"})
    )
    respx.put("http://beta/api/v1/forge/sessions/s2/description").mock(return_value=remote)

    response = client.put(
        "/api/v1/forge/sessions/s2/description", headers=_headers(), json={"description": "x"}
    )

    assert response.status_code == status


@respx.mock
def test_proxy_routes_fall_back_to_empty_payloads_when_remote_returns_non_dict_content() -> None:
    client = _client([_instance("beta", base_url="http://beta")])
    respx.get("http://beta/api/v1/forge/sessions/s2").mock(
        return_value=Response(200, json={"id": "s2", "name": "Session 2"})
    )
    respx.get("http://beta/api/v1/forge/sessions/s2/logs").mock(
        return_value=Response(200, json=["bad"])
    )
    respx.get("http://beta/api/v1/forge/sessions/s2/logs/aggregate").mock(
        return_value=Response(200, json=["bad"])
    )
    respx.post("http://beta/api/v1/forge/sessions/s2/messages").mock(
        return_value=Response(200, json=["bad"])
    )

    assert client.get("/api/v1/forge/sessions/s2/logs", headers=_headers()).json() == {"lines": []}
    assert client.get(
        "/api/v1/forge/sessions/s2/logs/aggregate",
        headers=_headers(),
    ).json() == {"lines": []}
    assert (
        client.post(
            "/api/v1/forge/sessions/s2/messages",
            headers=_headers(),
            json={"text": "hello"},
        ).json()
        == {}
    )


@respx.mock
def test_conversation_relays_the_owners_body_as_sent() -> None:
    """Guild does not parse a transcript (it can be tens of MB), so it does not
    reshape one either: the owner's body reaches the caller unchanged."""
    client = _client([_instance("beta", base_url="http://beta")])
    respx.get("http://beta/api/v1/forge/sessions/s2").mock(
        return_value=Response(200, json={"id": "s2", "name": "Session 2"})
    )
    respx.get("http://beta/api/v1/forge/sessions/s2/conversation").mock(
        return_value=Response(200, json=["bad"])
    )

    response = client.get("/api/v1/forge/sessions/s2/conversation", headers=_headers())

    assert response.json() == ["bad"]


@respx.mock
def test_external_sessions_aggregates_visible_instances() -> None:
    client = _client(
        [
            _instance("alpha", base_url="http://alpha"),
            _instance("beta", base_url="http://beta"),
        ]
    )
    respx.get("http://alpha/api/v1/forge/external-sessions").mock(
        return_value=Response(
            200,
            json=[
                {
                    "provider": "claude-code",
                    "external_id": "ext-old",
                    "updated_at": "2026-06-01T10:00:00Z",
                }
            ],
        )
    )
    respx.get("http://beta/api/v1/forge/external-sessions").mock(
        return_value=Response(
            200,
            json=[
                {
                    "provider": "codex",
                    "external_id": "ext-new",
                    "updated_at": "2026-06-09T10:00:00Z",
                }
            ],
        )
    )

    response = client.get("/api/v1/forge/external-sessions", headers=_headers())

    assert response.status_code == 200
    payload = response.json()
    assert [item["external_id"] for item in payload] == ["ext-new", "ext-old"]
    assert payload[0]["instance_id"] == "beta"
    assert payload[1]["instance_id"] == "alpha"


@respx.mock
def test_external_sessions_returns_503_when_no_instance_supports_discovery() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get("http://alpha/api/v1/forge/external-sessions").mock(return_value=Response(503))

    response = client.get("/api/v1/forge/external-sessions", headers=_headers())

    assert response.status_code == 503


@respx.mock
def test_import_session_routes_to_default_instance() -> None:
    client = _client(
        [
            _instance("alpha", base_url="http://alpha", is_default=True),
            _instance("beta", base_url="http://beta"),
        ]
    )
    route = respx.post("http://alpha/api/v1/forge/sessions/import").mock(
        return_value=Response(
            201,
            json={"id": "imported-1", "origin": "claude"},
        )
    )

    response = client.post(
        "/api/v1/forge/sessions/import",
        headers=_headers(),
        json={"provider": "claude-code", "external_id": "ext-1"},
    )

    assert response.status_code == 201
    payload = response.json()
    assert payload["id"] == "imported-1"
    assert payload["instance_id"] == "alpha"
    assert route.called


@respx.mock
def test_feature_flags_proxies_to_default_instance() -> None:
    client = _client([_instance("alpha", base_url="http://alpha", is_default=True)])
    respx.get("http://alpha/api/v1/forge/feature-flags").mock(
        return_value=Response(
            200,
            json={"mini_mode": True, "local_mounts_allowed_prefixes": []},
        )
    )

    response = client.get("/api/v1/forge/feature-flags", headers=_headers())

    assert response.status_code == 200
    assert response.json()["mini_mode"] is True
    capabilities = response.json()["capabilities"]
    assert capabilities["message_delivery"] is True
    assert capabilities["chronicles"] is False
    assert capabilities["session_events"] is False


@respx.mock
def test_send_preserves_pending_http_status_and_client_request_identity() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get("http://alpha/api/v1/forge/sessions/s1").mock(
        return_value=Response(200, json={"id": "s1"})
    )
    payload = {"request_id": "client-1", "status": "pending", "delivery": "pending"}
    route = respx.post("http://alpha/api/v1/forge/sessions/s1/messages").mock(
        return_value=Response(202, json=payload)
    )
    response = client.post(
        "/api/v1/forge/sessions/s1/messages",
        headers=_headers(),
        json={"content": "hello", "request_id": "client-1"},
    )
    assert response.status_code == 202
    assert response.json() == payload

    assert json.loads(route.calls.last.request.content)["request_id"] == "client-1"


@respx.mock
@pytest.mark.parametrize("operation", [None, "claim", "settle"])
def test_delivery_state_routes_reach_session_owner(operation) -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get("http://alpha/api/v1/forge/sessions/s1").mock(
        return_value=Response(200, json={"id": "s1"})
    )
    path = "/api/v1/forge/sessions/s1/message-deliveries/req-1"
    method = "GET" if operation is None else "POST"
    if operation:
        path += f"/{operation}"
    route = respx.request(method, f"http://alpha{path}").mock(
        return_value=Response(200, json={"request_id": "req-1", "status": "pending"})
    )
    response = client.request(method, path, headers=_headers(), json={} if operation else None)
    assert response.status_code == 200
    assert route.called
    assert response.json()["request_id"] == "req-1"


@respx.mock
def test_delivery_get_query_cannot_change_the_forwarded_path() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get("http://alpha/api/v1/forge/sessions/s1").mock(
        return_value=Response(200, json={"id": "s1"})
    )
    path = "/api/v1/forge/sessions/s1/message-deliveries/req-1"
    route = respx.get(f"http://alpha{path}").mock(
        return_value=Response(200, json={"request_id": "req-1", "status": "pending"})
    )
    response = client.get(
        path, headers=_headers(), params={"operation": "../../../../feature-flags"}
    )
    assert response.status_code == 200
    assert route.called
    response = client.post(path + "/claim", headers=_headers(), content="not JSON")
    assert response.status_code == 422


SECRET_REQUEST_ID = "6f1c2d4e-8a9b-4c3d-9e0f-1a2b3c4d5e6f"


@respx.mock
@pytest.mark.parametrize(
    ("method", "suffix"),
    [
        ("GET", ""),
        ("POST", ""),
        ("GET", f"/{SECRET_REQUEST_ID}"),
        ("POST", f"/{SECRET_REQUEST_ID}/fulfill"),
        ("POST", f"/{SECRET_REQUEST_ID}/decline"),
        ("POST", f"/{SECRET_REQUEST_ID}/claim"),
        ("POST", f"/{SECRET_REQUEST_ID}/cancel"),
    ],
)
def test_secret_request_routes_reach_session_owner(method, suffix) -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get("http://alpha/api/v1/forge/sessions/s1").mock(
        return_value=Response(200, json={"id": "s1"})
    )
    path = f"/api/v1/forge/sessions/s1/secret-requests{suffix}"
    route = respx.request(method, f"http://alpha{path}").mock(
        return_value=Response(
            200, json={"id": SECRET_REQUEST_ID}, headers={"cache-control": "no-store"}
        )
    )
    body = b'{"value": "hunter2", "keep": "session"}' if method == "POST" else None
    response = client.request(method, path, headers=_headers(), content=body)
    assert response.status_code == 200
    assert response.json() == {"id": SECRET_REQUEST_ID}
    assert response.headers["cache-control"] == "no-store"
    if body is not None:
        assert route.calls.last.request.content == body


@respx.mock
def test_secret_request_list_forwards_its_filter_and_forge_refusals_pass_through() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get("http://alpha/api/v1/forge/sessions/s1").mock(
        return_value=Response(200, json={"id": "s1"})
    )
    listing = respx.get("http://alpha/api/v1/forge/sessions/s1/secret-requests").mock(
        return_value=Response(200, json=[])
    )
    ended = respx.post("http://alpha/api/v1/forge/sessions/s1/secret-requests").mock(
        return_value=Response(409, json={"detail": "session has ended"})
    )

    assert (
        client.get(
            "/api/v1/forge/sessions/s1/secret-requests",
            headers=_headers(),
            params={"status": "pending"},
        ).json()
        == []
    )
    assert listing.calls.last.request.url.params["status"] == "pending"

    response = client.post(
        "/api/v1/forge/sessions/s1/secret-requests",
        headers=_headers(),
        json={"name": "TOKEN", "purpose": "clone"},
    )
    assert ended.called
    assert response.status_code == 409
    assert response.json() == {"detail": "session has ended"}


@respx.mock
def test_secret_request_body_is_never_parsed_at_the_gateway() -> None:
    """A malformed fulfil body reaches Forge as bytes; the gateway never answers it with
    a 422 that would echo the typed value."""
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get("http://alpha/api/v1/forge/sessions/s1").mock(
        return_value=Response(200, json={"id": "s1"})
    )
    path = f"/api/v1/forge/sessions/s1/secret-requests/{SECRET_REQUEST_ID}/fulfill"
    route = respx.post(f"http://alpha{path}").mock(
        return_value=Response(422, json={"detail": "body must be a JSON object"})
    )
    response = client.post(path, headers=_headers(), content=b"hunter2 not json")
    assert route.calls.last.request.content == b"hunter2 not json"
    assert response.status_code == 422
    assert "hunter2" not in response.text


@respx.mock
def test_secret_request_unknown_operation_or_id_is_not_forwarded() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    owner = respx.get("http://alpha/api/v1/forge/sessions/s1").mock(
        return_value=Response(200, json={"id": "s1"})
    )
    base = "/api/v1/forge/sessions/s1/secret-requests"
    unknown = client.post(f"{base}/{SECRET_REQUEST_ID}/reveal", headers=_headers())
    assert unknown.status_code == 404
    not_an_id = client.get(f"{base}/..%2F..%2Ffeature-flags", headers=_headers())
    assert not_an_id.status_code in (404, 422)
    assert not owner.called


@respx.mock
def test_mesh_identity_reaches_the_session_owner_and_is_never_cached() -> None:
    """A mini-mode session asks the root for its mesh certificate; the owning Forge answers."""
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get("http://alpha/api/v1/forge/sessions/s1").mock(
        return_value=Response(200, json={"id": "s1"})
    )
    path = "/api/v1/forge/sessions/s1/mesh-identity"
    route = respx.post(f"http://alpha{path}").mock(
        return_value=Response(200, json={"certificate": "c"}, headers={"cache-control": "no-store"})
    )
    body = b'{"public_key": "k", "peer_id": "s1", "mesh_realm": "proof"}'
    response = client.post(path, headers=_headers(), content=body)
    assert response.status_code == 200
    assert response.json() == {"certificate": "c"}
    assert response.headers["cache-control"] == "no-store"
    assert route.calls.last.request.content == body


@respx.mock
def test_mesh_identity_refusals_pass_through_with_their_status() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get("http://alpha/api/v1/forge/sessions/s1").mock(
        return_value=Response(200, json={"id": "s1"})
    )
    respx.post("http://alpha/api/v1/forge/sessions/s1/mesh-identity").mock(
        return_value=Response(409, json={"detail": "peer id claimed"})
    )
    response = client.post(
        "/api/v1/forge/sessions/s1/mesh-identity", headers=_headers(), json={"peer_id": "p"}
    )
    assert response.status_code == 409
    assert response.json() == {"detail": "peer id claimed"}


@respx.mock
def test_voice_client_secret_reaches_the_session_owner_and_is_never_cached() -> None:
    """A session's broker mints its call's voice credential via the root; its Forge answers."""
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get("http://alpha/api/v1/forge/sessions/s1").mock(
        return_value=Response(200, json={"id": "s1"})
    )
    path = "/api/v1/forge/sessions/s1/voice/client-secrets"
    route = respx.post(f"http://alpha{path}").mock(
        return_value=Response(200, json={"token": "t"}, headers={"cache-control": "no-store"})
    )
    body = b'{"provider": "xai", "model": "grok-voice-3.0", "voice": "Ara"}'
    response = client.post(path, headers=_headers(), content=body)
    assert response.status_code == 200
    assert response.json() == {"token": "t"}
    assert response.headers["cache-control"] == "no-store"
    assert route.calls.last.request.content == body


@respx.mock
def test_voice_client_secret_refusals_pass_through_with_their_status() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get("http://alpha/api/v1/forge/sessions/s1").mock(
        return_value=Response(200, json={"id": "s1"})
    )
    respx.post("http://alpha/api/v1/forge/sessions/s1/voice/client-secrets").mock(
        return_value=Response(409, json={"detail": "no credential 'xai'"})
    )
    response = client.post(
        "/api/v1/forge/sessions/s1/voice/client-secrets",
        headers=_headers(),
        json={"provider": "xai"},
    )
    assert response.status_code == 409
    assert response.json() == {"detail": "no credential 'xai'"}


@respx.mock
def test_memory_context_reaches_the_session_owner_and_is_never_cached() -> None:
    """The memory gateway asks the root about a session; the Forge that owns it answers."""
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get("http://alpha/api/v1/forge/sessions/s1").mock(
        return_value=Response(200, json={"id": "s1"})
    )
    path = "/api/v1/forge/sessions/s1/memory-context"
    respx.get(f"http://alpha{path}").mock(
        return_value=Response(200, json={"session_id": "s1"}, headers={"cache-control": "no-store"})
    )
    response = client.get(path, headers=_headers())
    assert response.status_code == 200
    assert response.json() == {"session_id": "s1"}
    assert response.headers["cache-control"] == "no-store"


@respx.mock
def test_memory_context_refusals_pass_through_with_their_status() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get("http://alpha/api/v1/forge/sessions/s1").mock(
        return_value=Response(200, json={"id": "s1"})
    )
    respx.get("http://alpha/api/v1/forge/sessions/s1/memory-context").mock(
        return_value=Response(403, json={"detail": "not the session's own credential"})
    )
    response = client.get("/api/v1/forge/sessions/s1/memory-context", headers=_headers())
    assert response.status_code == 403
    assert response.json() == {"detail": "not the session's own credential"}


PROJECT_ID = "6f1d2c1e-5a3b-4c7d-9e8f-0a1b2c3d4e5f"
T1 = "2026-11-01T10:00:00Z"
T2 = "2026-11-02T10:00:00Z"


@respx.mock
def test_project_role_reaches_the_nodes_forge() -> None:
    """The memory gateway asks the root for a person's role; the project's Forge answers."""
    client = _client([_instance("alpha", base_url="http://alpha", is_default=True)])
    route = respx.get(f"http://alpha/api/v1/forge/projects/{PROJECT_ID}/role").mock(
        return_value=Response(200, json={"project_id": PROJECT_ID, "role": "approver"})
    )

    response = client.get(f"/api/v1/forge/projects/{PROJECT_ID}/role", headers=_headers())

    assert response.status_code == 200
    assert response.json() == {"project_id": PROJECT_ID, "role": "approver"}
    assert route.calls.last.request.headers["authorization"] == "Bearer test-token"


@respx.mock
def test_a_memory_proposal_notice_reaches_the_sessions_forge() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get("http://alpha/api/v1/forge/sessions/s1").mock(
        return_value=Response(200, json={"id": "s1"})
    )
    route = respx.post("http://alpha/api/v1/forge/sessions/s1/memory/proposals").mock(
        return_value=Response(200, json={"told": ["marc"], "reason": None})
    )
    body = {"proposal_id": "p-1", "project_id": PROJECT_ID, "title": "t"}
    response = client.post(
        "/api/v1/forge/sessions/s1/memory/proposals", json=body, headers=_headers()
    )
    assert response.status_code == 200
    assert response.json() == {"told": ["marc"], "reason": None}
    assert json.loads(route.calls.last.request.content) == body
    assert route.calls.last.request.headers["content-type"] == "application/json"


@pytest.mark.parametrize(
    ("method", "tail"),
    [
        ("GET", "memory"),
        ("POST", "memory"),
        ("PATCH", "memory/notes"),
        ("DELETE", "memory/notes"),
        ("POST", "memory/proposals/p-1/decided"),
    ],
)
@respx.mock
def test_project_memory_routes_reach_the_projects_forge(method, tail) -> None:
    client = _client([_instance("alpha", base_url="http://alpha", is_default=True)])
    route = respx.route(
        method=method, url=f"http://alpha/api/v1/forge/projects/{PROJECT_ID}/{tail}"
    ).mock(return_value=Response(200, json={}))
    response = client.request(
        method,
        f"/api/v1/forge/projects/{PROJECT_ID}/{tail}",
        headers=_headers(),
        json={} if method in ("POST", "PATCH") else None,
    )
    assert response.status_code == 200, response.text
    assert route.called


@respx.mock
def test_other_project_memory_operations_stay_unknown() -> None:
    client = _client([_instance("alpha", base_url="http://alpha", is_default=True)])
    for method, tail in (("PUT", "memory"), ("GET", "memory/proposals/p-1/decided")):
        response = client.request(
            method, f"/api/v1/forge/projects/{PROJECT_ID}/{tail}", headers=_headers()
        )
        assert response.status_code in (404, 405), (method, tail, response.status_code)


@respx.mock
def test_project_role_refusals_pass_through_with_their_status() -> None:
    client = _client([_instance("alpha", base_url="http://alpha", is_default=True)])
    respx.get(f"http://alpha/api/v1/forge/projects/{PROJECT_ID}/role").mock(
        return_value=Response(404, json={"detail": "Project not found"})
    )

    response = client.get(f"/api/v1/forge/projects/{PROJECT_ID}/role", headers=_headers())

    assert response.status_code == 404
    assert response.json() == {"detail": "Project not found"}


@respx.mock
def test_project_role_is_read_only() -> None:
    client = _client([_instance("alpha", base_url="http://alpha", is_default=True)])

    response = client.post(f"/api/v1/forge/projects/{PROJECT_ID}/role", headers=_headers())

    assert response.status_code == 404


@respx.mock
def test_memory_run_owner_is_answered_by_the_node_that_has_the_run() -> None:
    client = _client(
        [_instance("alpha", base_url="http://alpha"), _instance("beta", base_url="http://beta")]
    )
    owner = {"run_id": "run-1", "owner_id": "u", "tenant_id": "t", "session_ids": ["s1"]}
    respx.get("http://alpha/api/v1/forge/memory/runs/run-1").mock(
        return_value=Response(404, json={"detail": "Run not found: run-1"})
    )
    respx.get("http://beta/api/v1/forge/memory/runs/run-1").mock(
        return_value=Response(200, json=owner)
    )

    response = client.get("/api/v1/forge/memory/runs/run-1", headers=_headers())

    assert response.status_code == 200
    assert response.json() == owner
    assert response.headers["cache-control"] == "no-store"


@respx.mock
def test_memory_run_owner_joins_the_sessions_of_a_run_spread_over_nodes() -> None:
    client = _client(
        [_instance("alpha", base_url="http://alpha"), _instance("beta", base_url="http://beta")]
    )
    for node, sessions in (("alpha", ["s2", "s1"]), ("beta", ["s3"])):
        respx.get(f"http://{node}/api/v1/forge/memory/runs/run-1").mock(
            return_value=Response(
                200,
                json={
                    "run_id": "run-1",
                    "owner_id": "u",
                    "tenant_id": "t",
                    "session_ids": sessions,
                },
            )
        )

    response = client.get("/api/v1/forge/memory/runs/run-1", headers=_headers())

    assert response.json()["session_ids"] == ["s1", "s2", "s3"]


@respx.mock
def test_memory_run_owner_is_not_found_when_no_node_has_it() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get("http://alpha/api/v1/forge/memory/runs/run-1").mock(
        return_value=Response(404, json={"detail": "Run not found: run-1"})
    )

    response = client.get("/api/v1/forge/memory/runs/run-1", headers=_headers())

    assert response.status_code == 404


@respx.mock
def test_memory_run_owner_refusal_from_a_node_is_not_read_as_not_there() -> None:
    client = _client(
        [_instance("alpha", base_url="http://alpha"), _instance("beta", base_url="http://beta")]
    )
    respx.get("http://alpha/api/v1/forge/memory/runs/run-1").mock(
        return_value=Response(404, json={"detail": "Run not found: run-1"})
    )
    respx.get("http://beta/api/v1/forge/memory/runs/run-1").mock(
        return_value=Response(403, json={"detail": "a session credential"})
    )

    response = client.get("/api/v1/forge/memory/runs/run-1", headers=_headers())

    assert response.status_code == 403
    assert response.json() == {"detail": "a session credential"}


def _ended(sessions: dict, runs: dict) -> Response:
    def state(entry):
        return {"state": entry[0], "ended_at": entry[1]}

    return Response(
        200,
        json={
            "sessions": {key: state(value) for key, value in sessions.items()},
            "runs": {key: state(value) for key, value in runs.items()},
        },
    )


@respx.mock
def test_memory_ended_gives_one_answer_from_what_every_node_says() -> None:
    """A node that does not know a session says gone; it never outvotes the one that does."""
    client = _client(
        [_instance("alpha", base_url="http://alpha"), _instance("beta", base_url="http://beta")]
    )
    body = {"sessions": ["s1", "s2", "s3"], "runs": ["r1", "r2", "r3"]}
    alpha = respx.post("http://alpha/api/v1/forge/memory/ended").mock(
        return_value=_ended(
            {"s1": ("ended", T1), "s2": ("gone", None), "s3": ("gone", None)},
            {"r1": ("ended", T1), "r2": ("gone", None), "r3": ("ended", T1)},
        )
    )
    beta = respx.post("http://beta/api/v1/forge/memory/ended").mock(
        return_value=_ended(
            {"s1": ("gone", None), "s2": ("active", None), "s3": ("gone", None)},
            {"r1": ("ended", T2), "r2": ("gone", None), "r3": ("active", None)},
        )
    )

    response = client.post("/api/v1/forge/memory/ended", headers=_headers(), json=body)

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "sessions": {
            "s1": {"state": "ended", "ended_at": T1},
            "s2": {"state": "active", "ended_at": None},
            "s3": {"state": "gone", "ended_at": None},
        },
        "runs": {
            "r1": {"state": "ended", "ended_at": T2},
            "r2": {"state": "gone", "ended_at": None},
            "r3": {"state": "active", "ended_at": None},
        },
    }
    assert json.loads(alpha.calls.last.request.content) == body
    assert json.loads(beta.calls.last.request.content) == body


@respx.mock
def test_memory_ended_fails_when_a_node_cannot_answer() -> None:
    """Without that node's answer its sessions would read as gone, and their layers be deleted."""
    client = _client(
        [_instance("alpha", base_url="http://alpha"), _instance("beta", base_url="http://beta")]
    )
    respx.post("http://alpha/api/v1/forge/memory/ended").mock(
        return_value=_ended({"s1": ("gone", None)}, {})
    )
    respx.post("http://beta/api/v1/forge/memory/ended").mock(
        return_value=Response(503, json={"detail": "starting"})
    )

    response = client.post(
        "/api/v1/forge/memory/ended", headers=_headers(), json={"sessions": ["s1"]}
    )

    assert response.status_code == 503
    assert response.json() == {"detail": "starting"}


@respx.mock
def test_memory_ended_refusal_passes_through_with_its_status() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.post("http://alpha/api/v1/forge/memory/ended").mock(
        return_value=Response(403, json={"detail": "not the memory gateway"})
    )

    response = client.post("/api/v1/forge/memory/ended", headers=_headers(), json={})

    assert response.status_code == 403
    assert response.json() == {"detail": "not the memory gateway"}


def test_memory_ended_without_a_visible_node_is_a_503() -> None:
    client = _client([])

    response = client.post("/api/v1/forge/memory/ended", headers=_headers(), json={})

    assert response.status_code == 503


@pytest.mark.parametrize("content", [b"{", b"[]"])
def test_memory_ended_wants_a_json_object(content: bytes) -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])

    response = client.post("/api/v1/forge/memory/ended", headers=_headers(), content=content)

    assert response.status_code == 422


@respx.mock
def test_playability_is_answered_by_the_forge_a_session_create_would_use() -> None:
    """A mini-mode launch asks the root whether each member can play; the target Forge answers."""
    client = _client([_instance("alpha", base_url="http://alpha")])
    body = {"members": [{"member": "coder", "model": "m", "persona_definition": {"id": "coder"}}]}
    route = respx.post("http://alpha/api/v1/forge/sessions/playability").mock(
        return_value=Response(200, json={"members": [{"member": "coder", "playable": True}]})
    )

    response = client.post("/api/v1/forge/sessions/playability", headers=_headers(), json=body)

    assert response.status_code == 200
    assert response.json() == {"members": [{"member": "coder", "playable": True}]}
    assert json.loads(route.calls.last.request.content) == body


@respx.mock
def test_a_playability_refusal_passes_through_with_its_status() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.post("http://alpha/api/v1/forge/sessions/playability").mock(
        return_value=Response(422, json={"detail": "no checker configured"})
    )

    response = client.post(
        "/api/v1/forge/sessions/playability", headers=_headers(), json={"members": []}
    )

    assert response.status_code == 422
    assert response.json() == {"detail": "no checker configured"}


@respx.mock
def test_activity_report_proxies_to_owner_with_body() -> None:
    """Broker activity heartbeats (incl. cli_session_id for resume) must reach
    the owning instance through the aggregate, not 404 at the gateway."""
    client = _client([_instance("beta", base_url="http://beta")])
    respx.get("http://beta/api/v1/forge/sessions/s2").mock(
        return_value=Response(200, json={"id": "s2"})
    )
    route = respx.post("http://beta/api/v1/forge/sessions/s2/activity").mock(
        return_value=Response(204)
    )

    response = client.post(
        "/api/v1/forge/sessions/s2/activity",
        headers=_headers(),
        json={"state": "active", "metadata": {"cli_session_id": "sess-1"}},
    )

    assert response.status_code == 204
    assert route.called
    import json as _json

    sent = _json.loads(route.calls.last.request.content)
    assert sent["metadata"]["cli_session_id"] == "sess-1"


@respx.mock
def test_usage_report_proxies_to_owner() -> None:
    client = _client([_instance("beta", base_url="http://beta")])
    respx.get("http://beta/api/v1/forge/sessions/s2").mock(
        return_value=Response(200, json={"id": "s2"})
    )
    route = respx.post("http://beta/api/v1/forge/sessions/s2/usage").mock(
        return_value=Response(201, json={"recorded": True})
    )

    response = client.post(
        "/api/v1/forge/sessions/s2/usage",
        headers=_headers(),
        json={"tokens": 1200, "model": "claude-opus-4-8"},
    )

    assert response.status_code == 201
    assert response.json()["recorded"] is True
    assert route.called


@respx.mock
def test_chronicle_timeline_post_proxies_to_owner() -> None:
    client = _client([_instance("beta", base_url="http://beta")])
    respx.get("http://beta/api/v1/forge/sessions/s2").mock(
        return_value=Response(200, json={"id": "s2"})
    )
    route = respx.post("http://beta/api/v1/forge/chronicles/s2/timeline").mock(
        return_value=Response(201, json={"recorded": True})
    )

    response = client.post(
        "/api/v1/forge/chronicles/s2/timeline",
        headers=_headers(),
        json={"event": "message_user"},
    )

    assert response.status_code == 201
    assert route.called


@respx.mock
def test_session_chronicle_get_proxies_to_owner() -> None:
    # A side chat reads the session's chronicle before reforging it.
    client = _client([_instance("beta", base_url="http://beta")])
    respx.get("http://beta/api/v1/forge/sessions/s2").mock(
        return_value=Response(200, json={"id": "s2"})
    )
    route = respx.get("http://beta/api/v1/forge/sessions/s2/chronicle").mock(
        return_value=Response(200, json={"id": "chron-2", "session_id": "s2"})
    )

    response = client.get("/api/v1/forge/sessions/s2/chronicle", headers=_headers())

    assert response.status_code == 200
    assert response.json()["id"] == "chron-2"
    assert route.called


@respx.mock
def test_session_chronicle_get_passes_the_owners_404_through() -> None:
    client = _client([_instance("beta", base_url="http://beta")])
    respx.get("http://beta/api/v1/forge/sessions/s2").mock(
        return_value=Response(200, json={"id": "s2"})
    )
    respx.get("http://beta/api/v1/forge/sessions/s2/chronicle").mock(
        return_value=Response(404, json={"detail": "No chronicle for session s2"})
    )

    response = client.get("/api/v1/forge/sessions/s2/chronicle", headers=_headers())

    assert response.status_code == 404


@respx.mock
def test_reforge_proxies_to_the_named_instance_and_stamps_the_child() -> None:
    client = _client(
        [
            _instance("alpha", base_url="http://alpha", is_default=True),
            _instance("beta", base_url="http://beta"),
        ]
    )
    route = respx.post("http://beta/api/v1/forge/chronicles/chron-2/reforge").mock(
        return_value=Response(200, json={"id": "child", "name": "demo (reforged)"})
    )

    response = client.post(
        "/api/v1/forge/chronicles/chron-2/reforge?instance_id=beta",
        headers=_headers(),
    )

    assert response.status_code == 200
    assert response.json()["id"] == "child"
    assert response.json()["instance_id"] == "beta"
    assert route.called


@respx.mock
def test_reforge_on_an_unknown_instance_is_404() -> None:
    client = _client([_instance("beta", base_url="http://beta")])

    response = client.post(
        "/api/v1/forge/chronicles/chron-2/reforge?instance_id=missing",
        headers=_headers(),
    )

    assert response.status_code == 404


@respx.mock
def test_span_and_event_telemetry_forward_to_default_instance() -> None:
    client = _client([_instance("alpha", base_url="http://alpha", is_default=True)])
    start = respx.post("http://alpha/api/v1/forge/spans/start").mock(
        return_value=Response(201, json={"span_id": "sp-1"})
    )
    complete = respx.post("http://alpha/api/v1/forge/spans/complete").mock(
        return_value=Response(201, json={"ok": True})
    )
    finish = respx.post("http://alpha/api/v1/forge/spans/sp-1/finish").mock(
        return_value=Response(200, json={"ok": True})
    )
    events = respx.post("http://alpha/api/v1/forge/events").mock(
        return_value=Response(201, json={"ok": True})
    )

    assert client.post("/api/v1/forge/spans/start", headers=_headers(), json={}).status_code == 201
    assert (
        client.post("/api/v1/forge/spans/complete", headers=_headers(), json={}).status_code == 201
    )
    assert (
        client.post("/api/v1/forge/spans/sp-1/finish", headers=_headers(), json={}).status_code
        == 200
    )
    assert client.post("/api/v1/forge/events", headers=_headers(), json={}).status_code == 201
    assert start.called and complete.called and finish.called and events.called


def test_sse_stream_embedded_without_broadcaster_returns_503() -> None:
    embedded = FastAPI()
    client = _client(
        [
            _instance(
                "local",
                base_url="embedded://local-forge",
                is_default=True,
                config={"transport": "embedded"},
            )
        ],
        embedded_forge_app=embedded,
    )

    response = client.get("/api/v1/forge/sessions/stream", headers=_headers())

    assert response.status_code == 503


@pytest.mark.parametrize(
    "query, expected",
    [("?all_instances=true", ["local", "bro"]), ("?instance_id=bro", ["bro"]), ("", ["local"])],
)
@respx.mock
def test_session_stream_scopes_visible_hosts_and_stamps_owning_instance(
    monkeypatch, query, expected
):
    from niuu.adapters.inbound import rest_volundr

    embedded = FastAPI()
    subscribers = []

    async def subscribe(principal):
        subscribers.append(principal.user_id)
        yield SimpleNamespace(
            type=SimpleNamespace(value="session_activity"),
            data={"session_id": "local-session", "state": "idle"},
        )

    embedded.state.session_event_stream = SimpleNamespace(
        authorize=lambda principal: None, subscribe=subscribe
    )
    remote = respx.get("http://bro/api/v1/forge/sessions/stream").mock(
        return_value=Response(
            200,
            text='event: session_activity\ndata: {"session_id":"bro-session","state":"active"}\n\n',
        )
    )
    captured = []

    async def finite_merge(sources, **_kwargs):
        captured.extend(sources)
        for source in sources.values():
            reader = source()
            try:
                name, data = await anext(reader)
                yield f"{name}:{data['instance_id']}:{data['session_id']}\n".encode()
            finally:
                await reader.aclose()

    monkeypatch.setattr(rest_volundr, "merge_events", finite_merge)
    client = _client(
        [
            _instance(
                "local",
                base_url="embedded://local",
                is_default=True,
                config={"transport": "embedded"},
            ),
            _instance("bro", base_url="http://bro"),
            _instance("private", base_url="http://private", tenant_id="other"),
            _instance("disabled", base_url="http://disabled", enabled=False),
        ],
        embedded_forge_app=embedded,
    )
    response = client.get("/api/v1/forge/sessions/stream" + query, headers=_headers())
    assert response.status_code == 200
    assert captured == expected
    for host in expected:
        assert f"session_activity:{host}:{host}-session" in response.text
    # The embedded Forge is subscribed as the caller, so it can scope events.
    assert subscribers == (["user-a"] if "local" in expected else [])
    if "bro" in expected:
        assert remote.calls[0].request.url.query == b""  # No recursive fleet fan-out.
        assert remote.calls[0].request.headers["authorization"] == "Bearer test-token"
        assert "x-auth-user-id" not in remote.calls[0].request.headers


@respx.mock
def test_event_log_proxies_forward_to_owner() -> None:
    """Broker log ingest + cursor replay route through the aggregate."""
    client = _client([_instance("beta", base_url="http://beta")])
    respx.get("http://beta/api/v1/forge/sessions/s2").mock(
        return_value=Response(200, json={"id": "s2"})
    )
    ingest = respx.post("http://beta/api/v1/forge/sessions/s2/log").mock(
        return_value=Response(201, json={"appended": 2})
    )
    head = respx.get("http://beta/api/v1/forge/sessions/s2/log/head").mock(
        return_value=Response(200, json={"latest_seq": 41})
    )

    assert (
        client.post(
            "/api/v1/forge/sessions/s2/log",
            headers=_headers(),
            json={"entries": [{"seq": 40}, {"seq": 41}]},
        ).status_code
        == 201
    )
    assert (
        client.get("/api/v1/forge/sessions/s2/log/head", headers=_headers()).json()["latest_seq"]
        == 41
    )
    assert ingest.called and head.called


@respx.mock
def test_event_log_proxies_reach_a_resident_runtime_owner() -> None:
    """A resident broker keeps its event log under its runtime id, not a session id."""
    client = _client([_instance("beta", base_url="http://beta")])
    respx.get("http://beta/api/v1/forge/sessions/r1").mock(
        return_value=Response(404, json={"detail": "not found"})
    )
    respx.get("http://beta/api/v1/forge/resident-runtimes/r1").mock(
        return_value=Response(200, json={"id": "r1"})
    )
    head = respx.get("http://beta/api/v1/forge/sessions/r1/log/head").mock(
        return_value=Response(200, json={"latest_seq": 7})
    )

    response = client.get("/api/v1/forge/sessions/r1/log/head", headers=_headers())

    assert response.status_code == 200
    assert response.json()["latest_seq"] == 7
    assert head.called


@respx.mock
def test_event_log_replay_passes_list_through_verbatim() -> None:
    """The replay endpoint returns a LIST — coercing it to a dict previously
    discarded the entire transcript."""
    client = _client([_instance("beta", base_url="http://beta")])
    respx.get("http://beta/api/v1/forge/sessions/s2").mock(
        return_value=Response(200, json={"id": "s2"})
    )
    respx.get("http://beta/api/v1/forge/sessions/s2/log").mock(
        return_value=Response(
            200,
            json=[{"seq": 1, "kind": "assistant"}, {"seq": 2, "kind": "result"}],
        )
    )

    payload = client.get(
        "/api/v1/forge/sessions/s2/log",
        headers=_headers(),
        params={"after": 0},
    ).json()

    assert isinstance(payload, list)
    assert [entry["seq"] for entry in payload] == [1, 2]


@respx.mock
def test_event_log_page_forwards_cursor_visibility_and_authorization() -> None:
    client = _client([_instance("beta", base_url="http://beta")])
    respx.get("http://beta/api/v1/forge/sessions/s2").mock(
        return_value=Response(200, json={"id": "s2"})
    )
    page = respx.get(
        "http://beta/api/v1/forge/sessions/s2/log/page",
        params={"after": "3", "limit": "25", "show_internal": "false"},
    ).mock(
        return_value=Response(
            200,
            json={"entries": [], "scannedThrough": 28, "hasMore": True},
        )
    )

    response = client.get(
        "/api/v1/forge/sessions/s2/log/page",
        headers=_headers(),
        params={"after": 3, "limit": 25, "show_internal": "false"},
    )

    assert response.status_code == 200
    assert response.json() == {"entries": [], "scannedThrough": 28, "hasMore": True}
    assert page.called
    assert page.calls[0].request.headers["authorization"] == "Bearer test-token"


@respx.mock
def test_event_log_page_preserves_upstream_authorization_failure() -> None:
    client = _client([_instance("beta", base_url="http://beta")])
    respx.get("http://beta/api/v1/forge/sessions/s2").mock(
        return_value=Response(200, json={"id": "s2"})
    )
    respx.get("http://beta/api/v1/forge/sessions/s2/log/page").mock(
        return_value=Response(403, json={"detail": "Session log access denied"})
    )

    response = client.get(
        "/api/v1/forge/sessions/s2/log/page",
        headers=_headers(),
        params={"after": 0, "limit": 25, "show_internal": "false"},
    )

    assert response.status_code == 403
    assert response.json() == {"detail": "Session log access denied"}


@pytest.mark.parametrize("method", ["GET", "DELETE"])
@respx.mock
def test_home_storage_routes_only_to_selected_visible_cluster(method):
    instances = [
        _instance("a", base_url="https://a.test"),
        _instance("b", base_url="https://b.test"),
    ]
    route = respx.route(
        method=method, url="https://b.test/api/v1/forge/storage/home?path=tmp%2Fcache"
    ).mock(return_value=Response(200, json={"status": "ready"}))
    response = _client(instances).request(
        method, "/api/v1/forge/storage/home?instance_id=b&path=tmp%2Fcache", headers=_headers()
    )
    assert response.status_code == 200
    assert route.called
    assert route.calls[0].request.headers["authorization"] == "Bearer test-token"
    assert (
        _client(instances)
        .request(method, "/api/v1/forge/storage/home?instance_id=hidden", headers=_headers())
        .status_code
        == 404
    )


@respx.mock
def test_feature_flags_select_requested_instance() -> None:
    client = _client(
        [
            _instance("alpha", base_url="http://alpha", is_default=True),
            _instance("beta", base_url="http://beta"),
        ]
    )
    route = respx.get("http://beta/api/v1/forge/feature-flags").mock(
        return_value=Response(200, json={"mini_mode": False, "local_mounts_enabled": False})
    )
    response = client.get("/api/v1/forge/feature-flags?instance_id=beta", headers=_headers())
    assert response.status_code == 200
    assert response.json()["mini_mode"] is False
    assert route.called


@respx.mock
def test_live_preview_settings_come_from_the_requested_instance() -> None:
    client = _client(
        [
            _instance("alpha", base_url="http://alpha", is_default=True),
            _instance("beta", base_url="http://beta"),
        ]
    )
    settings = {
        "enabled": True,
        "origin_template": "https://{port}--{session_id}.preview.beta.example",
    }
    beta = respx.get("http://beta/api/v1/forge/settings/live-preview").mock(
        return_value=Response(200, json=settings)
    )
    alpha = respx.get("http://alpha/api/v1/forge/settings/live-preview").mock(
        return_value=Response(200, json={"enabled": False, "origin_template": ""})
    )

    response = client.get(
        "/api/v1/forge/settings/live-preview?instance_id=beta", headers=_headers()
    )

    assert response.status_code == 200
    assert response.json() == settings
    assert beta.called and not alpha.called


@respx.mock
def test_live_preview_settings_default_to_the_default_instance() -> None:
    client = _client([_instance("alpha", base_url="http://alpha", is_default=True)])
    respx.get("http://alpha/api/v1/forge/settings/live-preview").mock(
        return_value=Response(200, json={"enabled": False, "origin_template": ""})
    )

    response = client.get("/api/v1/forge/settings/live-preview", headers=_headers())

    assert response.json() == {"enabled": False, "origin_template": ""}


@respx.mock
def test_live_preview_settings_surface_a_node_failure() -> None:
    client = _client([_instance("alpha", base_url="http://alpha", is_default=True)])
    respx.get("http://alpha/api/v1/forge/settings/live-preview").mock(
        return_value=Response(503, json={"detail": "down"})
    )

    response = client.get("/api/v1/forge/settings/live-preview", headers=_headers())

    assert response.status_code >= 500


@respx.mock
def test_session_runtimes_come_from_the_requested_instance() -> None:
    client = _client(
        [
            _instance("alpha", base_url="http://alpha", is_default=True),
            _instance("vms", base_url="http://vms"),
        ]
    )
    offered = {
        "runtimes": [
            {
                "runtime": "container",
                "grants": [],
                "readiness": {"state": "warm", "warm": 1, "remedy": None},
            }
        ]
    }
    vms = respx.get("http://vms/api/v1/forge/session-runtimes").mock(
        return_value=Response(200, json=offered)
    )
    alpha = respx.get("http://alpha/api/v1/forge/session-runtimes").mock(
        return_value=Response(200, json={"runtimes": []})
    )

    response = client.get("/api/v1/forge/session-runtimes?instance_id=vms", headers=_headers())

    assert response.status_code == 200
    assert response.json() == offered
    assert vms.called and not alpha.called


@respx.mock
def test_session_runtimes_surface_a_node_failure() -> None:
    client = _client([_instance("alpha", base_url="http://alpha", is_default=True)])
    respx.get("http://alpha/api/v1/forge/session-runtimes").mock(
        return_value=Response(503, json={"detail": "down"})
    )

    response = client.get("/api/v1/forge/session-runtimes", headers=_headers())

    assert response.status_code >= 500


def test_session_runtimes_reject_an_invisible_instance() -> None:
    client = _client([_instance("private", base_url="http://private", tenant_id="other")])

    response = client.get("/api/v1/forge/session-runtimes?instance_id=private", headers=_headers())

    assert response.status_code == 404


def test_live_preview_settings_reject_an_invisible_instance() -> None:
    client = _client([_instance("private", base_url="http://private", tenant_id="other")])

    response = client.get(
        "/api/v1/forge/settings/live-preview?instance_id=private", headers=_headers()
    )

    assert response.status_code == 404


def test_feature_flags_reject_invisible_instance() -> None:
    client = _client([_instance("private", base_url="http://private", tenant_id="other")])
    response = client.get("/api/v1/forge/feature-flags?instance_id=private", headers=_headers())
    assert response.status_code == 404


@respx.mock
def test_tool_result_preview_byte_proxies_jpeg_from_owner() -> None:
    """The aggregate preview route forwards RAW image bytes (not JSON) from the
    owning instance, preserving content-type and the immutable cache-control the
    volundr tier stamps — the phone's URLSession caches on it."""
    client = _client([_instance("beta", base_url="http://beta")])
    respx.get("http://beta/api/v1/forge/sessions/s2").mock(
        return_value=Response(200, json={"id": "s2", "name": "Session 2"})
    )
    jpeg_bytes = b"\xff\xd8\xff\xe0fake-jpeg-payload\xff\xd9"
    route = respx.get("http://beta/api/v1/forge/sessions/s2/tool-result/tu-img/preview").mock(
        return_value=Response(
            200,
            content=jpeg_bytes,
            headers={
                "content-type": "image/jpeg",
                "cache-control": "public, max-age=31536000, immutable",
                "x-preview-max-edge": "1200",
                "x-preview-edge": "1200",
            },
        )
    )

    response = client.get(
        "/api/v1/forge/sessions/s2/tool-result/tu-img/preview",
        headers=_headers(),
        params={"image_index": 1, "max_edge": 1200},
    )

    assert response.status_code == 200
    assert response.content == jpeg_bytes
    assert response.headers["content-type"] == "image/jpeg"
    assert "immutable" in response.headers["cache-control"]
    assert route.called
    assert route.calls[0].request.url.params["image_index"] == "1"
    assert route.calls[0].request.url.params["max_edge"] == "1200"
    assert response.headers["x-preview-max-edge"] == "1200"
    assert response.headers["x-preview-edge"] == "1200"


@respx.mock
def test_tool_result_preview_passes_owner_404_through() -> None:
    """A non-image tool_result 404s at the volundr tier; the aggregate must pass
    that through (NOT wrap it in a 502) so the client falls back to the full
    tool-result fetch."""
    client = _client([_instance("beta", base_url="http://beta")])
    respx.get("http://beta/api/v1/forge/sessions/s2").mock(
        return_value=Response(200, json={"id": "s2", "name": "Session 2"})
    )
    respx.get("http://beta/api/v1/forge/sessions/s2/tool-result/tu-text/preview").mock(
        return_value=Response(404, json={"detail": "tool_result is not an image"})
    )

    response = client.get(
        "/api/v1/forge/sessions/s2/tool-result/tu-text/preview",
        headers=_headers(),
    )

    assert response.status_code == 404


@respx.mock
def test_native_history_import_routes_to_owner_with_auth() -> None:
    instance = _instance("owner", base_url="https://forge.example")
    session_id = "b2a2aee6-f8ca-41ea-ae3a-bd9fa392c8e1"
    respx.get(f"https://forge.example/api/v1/forge/sessions/{session_id}").mock(
        return_value=Response(200, json={"id": session_id, "status": "stopped"})
    )
    import_route = respx.post(
        f"https://forge.example/api/v1/forge/sessions/{session_id}/history/import"
    ).mock(return_value=Response(200, json={"session_id": session_id, "imported_frames": 19}))
    client = _client([instance])
    response = client.post(
        f"/api/v1/forge/sessions/{session_id}/history/import", headers=_headers()
    )
    assert response.status_code == 200
    assert response.json()["imported_frames"] == 19
    assert response.json()["instance_id"] == "owner"
    assert import_route.calls[0].request.headers["authorization"] == "Bearer test-token"


@respx.mock
def test_native_history_import_preserves_conflict_response() -> None:
    instance = _instance("owner", base_url="https://forge.example")
    session_id = "b2a2aee6-f8ca-41ea-ae3a-bd9fa392c8e1"
    respx.get(f"https://forge.example/api/v1/forge/sessions/{session_id}").mock(
        return_value=Response(200, json={"id": session_id, "status": "running"})
    )
    respx.post(f"https://forge.example/api/v1/forge/sessions/{session_id}/history/import").mock(
        return_value=Response(409, json={"detail": "Session must be stopped before import"})
    )
    response = _client([instance]).post(
        f"/api/v1/forge/sessions/{session_id}/history/import", headers=_headers()
    )
    assert response.status_code == 409
    assert "stopped" in response.json()["detail"]


@respx.mock
def test_a_participants_room_view_is_found_on_the_node_that_refuses_the_full_session() -> None:
    session_id = "b2a2aee6-f8ca-41ea-ae3a-bd9fa392c8e1"
    client = _client([_instance("alpha", base_url="http://alpha")])
    full = respx.get(f"http://alpha/api/v1/forge/sessions/{session_id}").mock(
        return_value=Response(403, json={"detail": "Access denied"})
    )
    summary = {
        "kind": "room_summary",
        "id": session_id,
        "name": "shared",
        "room": {"role": "approver", "participant_status": "active", "expires_at": None},
        "chat_endpoint": "/s/session/ws",
    }
    room = respx.get(f"http://alpha/api/v1/forge/sessions/{session_id}/room").mock(
        return_value=Response(200, json=summary)
    )

    response = client.get(f"/api/v1/forge/sessions/{session_id}/room", headers=_headers())

    assert response.status_code == 200
    body = response.json()
    assert body["kind"] == "room_summary"
    assert body["room"]["role"] == "approver"
    assert body["instance_id"] == "alpha"
    assert room.calls.last.request.headers["authorization"] == "Bearer test-token"
    assert not full.called


@respx.mock
def test_a_room_view_its_node_refuses_is_that_refusal() -> None:
    session_id = "b2a2aee6-f8ca-41ea-ae3a-bd9fa392c8e1"
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get(f"http://alpha/api/v1/forge/sessions/{session_id}/room").mock(
        return_value=Response(403, json={"detail": "Access denied"})
    )

    response = client.get(f"/api/v1/forge/sessions/{session_id}/room", headers=_headers())

    assert response.status_code == 403


@respx.mock
def test_a_room_view_no_node_holds_is_not_found() -> None:
    session_id = "b2a2aee6-f8ca-41ea-ae3a-bd9fa392c8e1"
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get(f"http://alpha/api/v1/forge/sessions/{session_id}/room").mock(
        return_value=Response(404, json={"detail": f"Session not found: {session_id}"})
    )

    response = client.get(f"/api/v1/forge/sessions/{session_id}/room", headers=_headers())

    assert response.status_code == 404


@respx.mock
def test_session_people_come_from_the_owning_node() -> None:
    session_id = "b2a2aee6-f8ca-41ea-ae3a-bd9fa392c8e1"
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get(f"http://alpha/api/v1/forge/sessions/{session_id}/participants/me").mock(
        return_value=Response(200, json={"id": session_id})
    )
    people = [{"user_id": "alice", "role": "owner", "can_answer_gates": True}]
    route = respx.get(f"http://alpha/api/v1/forge/sessions/{session_id}/people").mock(
        return_value=Response(200, json=people)
    )

    response = client.get(f"/api/v1/forge/sessions/{session_id}/people", headers=_headers())

    assert response.status_code == 200 and response.json() == people
    assert route.calls.last.request.headers["authorization"] == "Bearer test-token"


@respx.mock
def test_a_session_without_a_project_is_the_nodes_409_not_an_empty_list() -> None:
    session_id = "b2a2aee6-f8ca-41ea-ae3a-bd9fa392c8e1"
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get(f"http://alpha/api/v1/forge/sessions/{session_id}/participants/me").mock(
        return_value=Response(200, json={"id": session_id})
    )
    respx.get(f"http://alpha/api/v1/forge/sessions/{session_id}/people").mock(
        return_value=Response(409, json={"detail": "Session is not attached to a project"})
    )

    response = client.get(f"/api/v1/forge/sessions/{session_id}/people", headers=_headers())

    assert response.status_code == 409
    assert "not attached to a project" in response.json()["detail"]


@respx.mock
@pytest.mark.parametrize(
    ("suffix", "status_code", "body"),
    [
        ("person-questions", 201, {"question_id": "q-1", "notification_id": "n-1"}),
        ("person-questions", 200, {"question_id": "q-1", "notification_id": "n-1"}),
        ("person-questions", 422, {"detail": "not a member of this session's project"}),
        ("person-questions", 409, {"detail": "Session is not attached to a project"}),
        ("person-questions/q-1/answer", 200, {"question_id": "q-1", "resolved": True}),
        ("person-questions/q-1/answer", 404, {"detail": "No notification was recorded"}),
    ],
)
def test_person_questions_reach_the_session_owner_with_forges_answer(
    suffix, status_code, body
) -> None:
    session_id = "b2a2aee6-f8ca-41ea-ae3a-bd9fa392c8e1"
    suffix = suffix.replace("q-1", "b2a2aee6-f8ca-41ea-ae3a-bd9fa392c8e2")
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get(f"http://alpha/api/v1/forge/sessions/{session_id}").mock(
        return_value=Response(200, json={"id": session_id})
    )
    route = respx.post(f"http://alpha/api/v1/forge/sessions/{session_id}/{suffix}").mock(
        return_value=Response(status_code, json=body)
    )
    sent = {"user_id": "alice", "question": "Which key?", "request_id": "r"}

    response = client.post(
        f"/api/v1/forge/sessions/{session_id}/{suffix}", headers=_headers(), json=sent
    )

    assert response.status_code == status_code
    assert response.json() == body
    assert json.loads(route.calls.last.request.content) == sent


@respx.mock
def test_a_malformed_people_answer_is_a_bad_gateway() -> None:
    session_id = "b2a2aee6-f8ca-41ea-ae3a-bd9fa392c8e1"
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get(f"http://alpha/api/v1/forge/sessions/{session_id}/participants/me").mock(
        return_value=Response(200, json={"id": session_id})
    )
    respx.get(f"http://alpha/api/v1/forge/sessions/{session_id}/people").mock(
        return_value=Response(200, json={"people": []})
    )

    response = client.get(f"/api/v1/forge/sessions/{session_id}/people", headers=_headers())

    assert response.status_code == 502


@pytest.mark.parametrize("method,status_code", [("GET", 200), ("PATCH", 200), ("PATCH", 409)])
def test_read_state_is_forwarded_to_owning_instance(method, status_code):
    instance = _instance("local", base_url="https://forge.example.test", is_default=True)
    client = _client([instance])
    state = {
        "latest_output_seq": 20,
        "read_through_seq": 10,
        "revision": 1,
        "manually_unread": False,
        "is_unread": True,
    }
    body = {"state": "read", "through_seq": 10, "expected_revision": 0}
    with respx.mock:
        respx.get("https://forge.example.test/api/v1/forge/sessions/s1").mock(
            return_value=Response(200, json={"id": "s1", "name": "Session", "status": "running"})
        )
        route = respx.route(
            method=method, url="https://forge.example.test/api/v1/forge/sessions/s1/read-state"
        ).mock(
            return_value=Response(
                status_code, json=state if status_code == 200 else {"detail": "Read state changed"}
            )
        )
        response = client.request(
            method,
            "/api/v1/forge/sessions/s1/read-state",
            headers=_headers(),
            **({"json": body} if method == "PATCH" else {}),
        )
    assert response.status_code == status_code
    assert route.called
    assert route.calls[0].request.headers["authorization"] == "Bearer test-token"
    assert "x-auth-user-id" not in route.calls[0].request.headers
    if method == "PATCH":
        assert json.loads(route.calls[0].request.content) == body


SESSION_UUID = "a1b2c3d4-e5f6-7890-abcd-ef1234567890"


@respx.mock
def test_create_pr_is_opened_on_the_instance_that_owns_the_session() -> None:
    """A resident pointed at the Guild must reach the Forge holding the session."""
    client = _client(
        [
            _instance("alpha", base_url="http://alpha"),
            _instance("beta", base_url="http://beta"),
        ]
    )
    respx.get(f"http://alpha/api/v1/forge/sessions/{SESSION_UUID}").mock(return_value=Response(404))
    respx.get(f"http://beta/api/v1/forge/sessions/{SESSION_UUID}").mock(
        return_value=Response(200, json={"id": SESSION_UUID})
    )
    alpha_create = respx.post("http://alpha/api/v1/forge/repos/prs")
    beta_create = respx.post("http://beta/api/v1/forge/repos/prs").mock(
        return_value=Response(201, json={"number": 12, "url": "https://github.com/o/r/pull/12"})
    )

    response = client.post(
        "/api/v1/forge/repos/prs",
        headers=_headers(),
        json={
            "session_id": SESSION_UUID,
            "title": "feat: thing",
            "target_branch": "dev",
            "instance_id": "alpha-hint",
        },
    )

    assert response.status_code == 201
    assert response.json()["number"] == 12
    assert response.json()["instance_id"] == "beta"
    assert not alpha_create.called
    sent = json.loads(beta_create.calls.last.request.content)
    assert sent == {"session_id": SESSION_UUID, "title": "feat: thing", "target_branch": "dev"}
    assert beta_create.calls.last.request.headers["authorization"] == "Bearer test-token"


def test_create_pr_without_a_session_uuid_says_what_it_needs() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])

    missing = client.post("/api/v1/forge/repos/prs", headers=_headers(), json={"title": "x"})
    malformed = client.post(
        "/api/v1/forge/repos/prs", headers=_headers(), json={"session_id": "sess-123"}
    )

    assert missing.status_code == 422
    assert "create_pr needs the UUID of a Forge session" in missing.json()["detail"]
    assert malformed.status_code == 422
    assert "'sess-123'" in malformed.json()["detail"]


def test_create_pr_with_no_registered_instance_is_unavailable_not_missing() -> None:
    client = _client([])

    response = client.post(
        "/api/v1/forge/repos/prs", headers=_headers(), json={"session_id": SESSION_UUID}
    )

    assert response.status_code == 503
    assert response.json()["detail"] == "No enabled Volundr instances are registered for this user"


@respx.mock
def test_create_pr_for_a_session_no_visible_instance_owns_names_the_session() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get(f"http://alpha/api/v1/forge/sessions/{SESSION_UUID}").mock(return_value=Response(404))

    response = client.post(
        "/api/v1/forge/repos/prs", headers=_headers(), json={"session_id": SESSION_UUID}
    )

    assert response.status_code == 404
    assert response.json()["detail"].startswith(
        f"Session {SESSION_UUID} is not owned by any Forge instance visible to you"
    )


@respx.mock
def test_create_pr_preserves_the_owning_instances_refusal() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get(f"http://alpha/api/v1/forge/sessions/{SESSION_UUID}").mock(
        return_value=Response(200, json={"id": SESSION_UUID})
    )
    respx.post("http://alpha/api/v1/forge/repos/prs").mock(
        return_value=Response(400, json={"detail": "Session has no repository configured"})
    )

    response = client.post(
        "/api/v1/forge/repos/prs", headers=_headers(), json={"session_id": SESSION_UUID}
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Session has no repository configured"


@respx.mock
def test_session_forge_mcp_grants_are_forwarded_to_the_owner() -> None:
    client = _client([_instance("beta", base_url="http://beta")])
    respx.get("http://beta/api/v1/forge/sessions/s2").mock(
        return_value=Response(200, json={"id": "s2", "name": "Session 2"})
    )
    view = {"session_id": "s2", "grants": ["message"], "effective_grants": ["message"]}
    put = respx.put("http://beta/api/v1/forge/sessions/s2/forge-mcp").mock(
        return_value=Response(200, json=view)
    )
    get = respx.get("http://beta/api/v1/forge/sessions/s2/forge-mcp").mock(
        return_value=Response(200, json=view)
    )

    changed = client.put(
        "/api/v1/forge/sessions/s2/forge-mcp", headers=_headers(), json={"grants": ["message"]}
    )
    read = client.get("/api/v1/forge/sessions/s2/forge-mcp", headers=_headers())

    assert changed.status_code == 200 and read.status_code == 200
    assert {key: changed.json()[key] for key in view} == view
    assert changed.json()["instance_id"] == "beta"
    assert read.json()["instance_id"] == "beta"
    import json as _json

    assert _json.loads(put.calls.last.request.content) == {"grants": ["message"]}
    assert get.called


@respx.mock
def test_session_forge_mcp_refusal_from_the_owner_is_returned() -> None:
    client = _client([_instance("beta", base_url="http://beta")])
    respx.get("http://beta/api/v1/forge/sessions/s2").mock(
        return_value=Response(200, json={"id": "s2", "name": "Session 2"})
    )
    respx.put("http://beta/api/v1/forge/sessions/s2/forge-mcp").mock(
        return_value=Response(403, json={"detail": "cannot change Forge MCP grants"})
    )

    response = client.put(
        "/api/v1/forge/sessions/s2/forge-mcp", headers=_headers(), json={"grants": ["message"]}
    )

    assert response.status_code == 403


@respx.mock
def test_list_sessions_limit_keeps_the_newest_across_nodes_and_forwards_fields() -> None:
    client = _client(
        [_instance("alpha", base_url="http://alpha"), _instance("beta", base_url="http://beta")]
    )
    alpha = respx.get("http://alpha/api/v1/forge/sessions").mock(
        return_value=Response(
            200,
            json=[
                {
                    "id": "a1",
                    "name": "A1",
                    "status": "running",
                    "last_activity_at": "2026-10-30T08:00:00Z",
                },
                {
                    "id": "a2",
                    "name": "A2",
                    "status": "stopped",
                    "last_activity_at": "2026-10-30T06:00:00Z",
                },
            ],
        )
    )
    respx.get("http://beta/api/v1/forge/sessions").mock(
        return_value=Response(
            200,
            json=[
                {
                    "id": "b1",
                    "name": "B1",
                    "status": "running",
                    "last_activity_at": "2026-10-30T07:00:00Z",
                }
            ],
        )
    )

    response = client.get(
        "/api/v1/forge/sessions", headers=_headers(), params={"limit": 2, "fields": "summary"}
    )

    assert response.status_code == 200
    assert [item["id"] for item in response.json()] == ["a1", "b1"]
    assert alpha.calls.last.request.url.params["limit"] == "2"
    assert alpha.calls.last.request.url.params["fields"] == "summary"
    assert float(response.headers["X-Forge-Read-Ms"]) >= 0


@respx.mock
def test_feature_flags_mirror_the_nodes_voice_reads() -> None:
    client = _client([_instance("alpha", base_url="http://alpha", is_default=True)])
    respx.get("http://alpha/api/v1/forge/feature-flags").mock(
        return_value=Response(
            200, json={"capabilities": {"voice_conversation": True, "summary_sessions": True}}
        )
    )
    old = _client([_instance("beta", base_url="http://beta", is_default=True)])
    respx.get("http://beta/api/v1/forge/feature-flags").mock(
        return_value=Response(200, json={"capabilities": {"notifications": True}})
    )

    new_caps = client.get("/api/v1/forge/feature-flags", headers=_headers()).json()["capabilities"]
    old_caps = old.get("/api/v1/forge/feature-flags", headers=_headers()).json()["capabilities"]

    assert new_caps["voice_conversation"] is True and new_caps["summary_sessions"] is True
    assert old_caps["voice_conversation"] is False and old_caps["summary_sessions"] is False


@respx.mock
def test_feature_flags_report_the_push_gateway_nodes_push_kinds() -> None:
    """The phone registers typed tokens (voip, Live Activity) where the facade says it
    can: POST /devices sends them to the registry's push gateway node, so its flags
    count, not those of the node the facade reads by default (ymir's Guild)."""
    guild_nodes = [
        _instance("local", base_url="http://local", is_default=True),
        _instance("ymir", base_url="http://ymir", config={"push_gateway": True}),
    ]
    client = _client(guild_nodes)
    respx.get("http://local/api/v1/forge/feature-flags").mock(
        return_value=Response(200, json={"capabilities": {"push_installs": False}})
    )
    respx.get("http://ymir/api/v1/forge/feature-flags").mock(
        return_value=Response(
            200, json={"capabilities": {"push_installs": True, "push_voip": True}}
        )
    )
    no_gateway = _client([_instance("valhalla", base_url="http://valhalla", is_default=True)])
    respx.get("http://valhalla/api/v1/forge/feature-flags").mock(
        return_value=Response(
            200, json={"capabilities": {"push_installs": True, "push_voip": True}}
        )
    )

    caps = client.get("/api/v1/forge/feature-flags", headers=_headers()).json()["capabilities"]
    lone = no_gateway.get("/api/v1/forge/feature-flags", headers=_headers()).json()["capabilities"]

    assert caps["push_installs"] is True and caps["push_voip"] is True
    # Without a registered push gateway the facade has nowhere to send typed tokens.
    assert lone["push_installs"] is False and lone["push_voip"] is False


@respx.mock
def test_feature_flags_without_a_reachable_push_gateway_report_no_typed_push() -> None:
    client = _client(
        [
            _instance("local", base_url="http://local", is_default=True),
            _instance("ymir", base_url="http://ymir", config={"push_gateway": True}),
        ]
    )
    respx.get("http://local/api/v1/forge/feature-flags").mock(
        return_value=Response(200, json={"capabilities": {}})
    )
    respx.get("http://ymir/api/v1/forge/feature-flags").mock(return_value=Response(503))

    caps = client.get("/api/v1/forge/feature-flags", headers=_headers()).json()["capabilities"]

    assert caps["push_installs"] is False and caps["push_voip"] is False


@respx.mock
def test_voice_conversation_passes_through_without_aggregate_timings() -> None:
    client = _client([_instance("beta", base_url="http://beta")])
    respx.get("http://beta/api/v1/forge/sessions/s2").mock(
        return_value=Response(200, json={"id": "s2", "name": "Session 2"})
    )
    voice = {"session_id": "s2", "detail": "voice", "limit": 2, "messages": []}
    route = respx.get("http://beta/api/v1/forge/sessions/s2/conversation").mock(
        return_value=Response(200, json=voice)
    )

    response = client.get(
        "/api/v1/forge/sessions/s2/conversation",
        headers=_headers(),
        params={"detail": "voice", "limit": 2, "since_turn": "t1"},
    )

    assert response.status_code == 200
    assert response.json() == voice
    assert route.calls.last.request.url.params["since_turn"] == "t1"
    assert float(response.headers["X-Forge-Read-Ms"]) >= 0


@respx.mock
def test_resolve_notification_is_forwarded_and_tagged() -> None:
    client = _client([_instance("alpha", base_url="http://alpha", is_default=True)])
    nid = "11111111-1111-1111-1111-111111111111"
    route = respx.put(f"http://alpha/api/v1/forge/notifications/{nid}/resolve").mock(
        return_value=Response(200, json={"id": "n1", "resolved": True, "resolution": "fixed"})
    )

    response = client.put(
        f"/api/v1/forge/notifications/{nid}/resolve",
        headers=_headers(),
        json={"resolution": "fixed"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["resolved"] is True
    assert response.json()["instance_id"] == "alpha"
    import json as _json

    assert _json.loads(route.calls.last.request.content) == {"resolution": "fixed"}


@respx.mock
def test_forge_health_is_forwarded_with_presented_file_usage() -> None:
    client = _client([_instance("alpha", base_url="http://alpha", is_default=True)])
    health = {
        "status": "healthy",
        "presented_files": {"used_bytes": 10, "max_total_bytes": 100, "quota_refusals": 1},
    }
    respx.get("http://alpha/api/v1/forge/health").mock(return_value=Response(200, json=health))

    response = client.get("/api/v1/forge/health", headers=_headers())

    assert response.status_code == 200
    assert response.json()["presented_files"] == health["presented_files"]
    assert response.json()["instance_id"] == "alpha"


# -- Host tag sets: a tag selector reaches through a Forge to its hosts ----------------

TAG_SETS = "/api/v1/forge/compute/hosts/tag-sets"


def _tag_sets(*sets: list[str]) -> Response:
    return Response(200, json={"tag_sets": list(sets)})


def _sent(route: Any) -> dict[str, Any]:
    return json.loads(route.calls.last.request.read())


@respx.mock
def test_session_lands_on_a_forge_whose_host_has_the_missing_tag() -> None:
    client = _client(
        [
            _instance("plain", base_url="http://plain", is_default=True, tags=["valhalla"]),
            _instance("hosts", base_url="http://hosts", tags=["valhalla"]),
        ]
    )
    respx.get(f"http://plain{TAG_SETS}").mock(return_value=Response(404))
    respx.get(f"http://hosts{TAG_SETS}").mock(return_value=_tag_sets(["gpu", "site:hnoss"]))
    route = respx.post("http://hosts/api/v1/forge/sessions").mock(
        return_value=Response(201, json={"id": "s1"})
    )

    response = client.post(
        "/api/v1/forge/sessions",
        headers=_headers(),
        json={"target_tags": ["valhalla", "gpu"], "workspace": "repo-a"},
    )

    assert response.status_code == 201
    assert response.json()["instance_id"] == "hosts"
    # Instance hints are stripped; what the instance tags do not cover goes on as the selector.
    assert _sent(route) == {
        "workspace": "repo-a",
        "workload_config": {"host_selector": {"tags": ["gpu"], "match": "all"}},
    }


@respx.mock
def test_tag_sets_of_different_hosts_are_never_combined() -> None:
    client = _client([_instance("hosts", base_url="http://hosts", is_default=True, tags=[])])
    respx.get(f"http://hosts{TAG_SETS}").mock(return_value=_tag_sets(["gpu"], ["arm64"]))

    response = client.post(
        "/api/v1/forge/sessions",
        headers=_headers(),
        json={"target_tags": ["gpu", "arm64"]},
    )

    assert response.status_code == 503
    assert "gpu" in response.json()["detail"]


@respx.mock
def test_one_host_with_every_tag_is_enough() -> None:
    client = _client([_instance("hosts", base_url="http://hosts", is_default=True, tags=[])])
    respx.get(f"http://hosts{TAG_SETS}").mock(
        return_value=_tag_sets(["gpu"], ["arm64"], ["arm64", "gpu"])
    )
    route = respx.post("http://hosts/api/v1/forge/sessions").mock(
        return_value=Response(201, json={"id": "s1"})
    )

    response = client.post(
        "/api/v1/forge/sessions",
        headers=_headers(),
        json={"target_tags": ["gpu", "arm64"]},
    )

    assert response.status_code == 201
    assert _sent(route)["workload_config"] == {
        "host_selector": {"tags": ["arm64", "gpu"], "match": "all"}
    }


@respx.mock
def test_any_selector_forwards_the_whole_set_unless_the_instance_already_matches() -> None:
    client = _client(
        [
            _instance("hosts", base_url="http://hosts", is_default=True, tags=["x"]),
            _instance("tagged", base_url="http://tagged", tags=["gpu"]),
        ]
    )
    respx.get(f"http://hosts{TAG_SETS}").mock(return_value=_tag_sets(["arm64"]))
    respx.get(f"http://tagged{TAG_SETS}").mock(return_value=Response(404))
    hosts_route = respx.post("http://hosts/api/v1/forge/sessions").mock(
        return_value=Response(201, json={"id": "s1"})
    )
    tagged_route = respx.post("http://tagged/api/v1/forge/sessions").mock(
        return_value=Response(201, json={"id": "s2"})
    )

    via_host = client.post(
        "/api/v1/forge/sessions",
        headers=_headers(),
        json={"target_tags": ["arm64", "tpu"], "target_match": "any"},
    )
    via_instance = client.post(
        "/api/v1/forge/sessions",
        headers=_headers(),
        json={"target_tags": ["gpu", "arm64"], "target_match": "any", "instance_id": "tagged"},
    )

    assert via_host.status_code == 201
    assert _sent(hosts_route)["workload_config"] == {
        "host_selector": {"tags": ["arm64", "tpu"], "match": "any"}
    }
    assert via_instance.status_code == 201
    # The instance tags already match "any": nothing is left for a host, so nothing is added.
    assert "workload_config" not in _sent(tagged_route)


@respx.mock
def test_no_residual_adds_no_host_selector() -> None:
    client = _client([_instance("gpu", base_url="http://gpu", is_default=True, tags=["gpu"])])
    route = respx.post("http://gpu/api/v1/forge/sessions").mock(
        return_value=Response(201, json={"id": "s1"})
    )

    response = client.post(
        "/api/v1/forge/sessions",
        headers=_headers(),
        json={"target_tags": ["gpu"], "workload_config": {"mimir": {}}},
    )

    assert response.status_code == 201
    # An instance that matches on its own tags is not asked for its hosts.
    assert _sent(route) == {"workload_config": {"mimir": {}}}


@respx.mock
def test_a_callers_host_selector_goes_to_the_forge_whose_host_carries_it() -> None:
    client = _client(
        [
            _instance("plain", base_url="http://plain", is_default=True, tags=["gpu"]),
            _instance("hosts", base_url="http://hosts"),
        ]
    )
    # A Forge's own tag does not answer a host selector: only one of its hosts does.
    respx.get(f"http://plain{TAG_SETS}").mock(return_value=Response(404))
    respx.get(f"http://hosts{TAG_SETS}").mock(return_value=_tag_sets(["gpu"]))
    route = respx.post("http://hosts/api/v1/forge/sessions").mock(
        return_value=Response(201, json={"id": "s1"})
    )
    selector = {"tags": ["gpu"], "match": "all"}

    response = client.post(
        "/api/v1/forge/sessions",
        headers=_headers(),
        json={"workload_config": {"host_selector": selector, "other": 1}},
    )

    assert response.status_code == 201
    assert response.json()["instance_id"] == "hosts"
    assert _sent(route)["workload_config"] == {"host_selector": selector, "other": 1}


@respx.mock
def test_a_host_selector_no_host_carries_is_refused_not_ignored() -> None:
    client = _client([_instance("hosts", base_url="http://hosts", is_default=True)])
    respx.get(f"http://hosts{TAG_SETS}").mock(return_value=_tag_sets(["arm64"]))

    response = client.post(
        "/api/v1/forge/sessions",
        headers=_headers(),
        json={"workload_config": {"host_selector": {"tags": ["gpu"]}}},
    )

    assert response.status_code == 503
    assert "has a host for workload_config.host_selector tags ['gpu']" in response.json()["detail"]


@respx.mock
@pytest.mark.parametrize("workload_config", [{"host_selector": {"tags": ["gpu"]}}, "not-an-object"])
def test_target_tags_with_a_callers_host_selector_is_422(workload_config: Any) -> None:
    client = _client([_instance("gpu", base_url="http://gpu", is_default=True, tags=["gpu"])])
    route = respx.post("http://gpu/api/v1/forge/sessions").mock(
        return_value=Response(201, json={"id": "s1"})
    )

    response = client.post(
        "/api/v1/forge/sessions",
        headers=_headers(),
        json={"target_tags": ["gpu"], "workload_config": workload_config},
    )

    assert response.status_code == 422
    assert not route.called


def test_unknown_target_match_is_422_not_read_as_all() -> None:
    client = _client([_instance("gpu", base_url="http://gpu", is_default=True, tags=["gpu"])])

    response = client.post(
        "/api/v1/forge/sessions",
        headers=_headers(),
        json={"target_tags": ["gpu"], "target_match": "some"},
    )

    assert response.status_code == 422
    assert "some" in response.json()["detail"]


@respx.mock
@pytest.mark.parametrize(
    "outcome",
    [
        Response(500, json={"detail": "boom"}),
        Response(200, content=b"not json"),
        Response(200, json={"tag_sets": "gpu"}),
        Response(200, json={"tag_sets": [["gpu", 1]]}),
        httpx.ConnectError("refused"),
    ],
)
def test_an_unreadable_forge_is_named_never_read_as_no_match(outcome: Any) -> None:
    client = _client(
        [
            _instance("broken", base_url="http://broken", is_default=True, tags=["valhalla"]),
            _instance("plain", base_url="http://plain", tags=["valhalla"]),
        ]
    )
    broken_read = respx.get(f"http://broken{TAG_SETS}")
    if isinstance(outcome, Exception):
        broken_read.mock(side_effect=outcome)
    else:
        broken_read.mock(return_value=outcome)
    respx.get(f"http://plain{TAG_SETS}").mock(return_value=Response(404))
    launch = respx.post("http://broken/api/v1/forge/sessions").mock(
        return_value=Response(201, json={"id": "s1"})
    )

    response = client.post(
        "/api/v1/forge/sessions",
        headers=_headers(),
        json={"target_tags": ["valhalla", "gpu"]},
    )

    assert response.status_code == 502
    detail = response.json()["detail"]
    assert "Instance broken" in detail
    assert "Instance plain" not in detail
    assert not launch.called


@respx.mock
def test_an_unreadable_forge_does_not_hide_a_match_elsewhere(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = _client(
        [
            _instance("broken", base_url="http://broken", is_default=True, tags=[]),
            _instance("gpu", base_url="http://gpu", tags=["gpu"]),
        ]
    )
    respx.get(f"http://broken{TAG_SETS}").mock(return_value=Response(503))
    route = respx.post("http://gpu/api/v1/forge/sessions").mock(
        return_value=Response(201, json={"id": "s1"})
    )

    with caplog.at_level("ERROR"):
        response = client.post(
            "/api/v1/forge/sessions", headers=_headers(), json={"target_tags": ["gpu"]}
        )

    assert response.status_code == 201
    assert route.called
    # The skipped Forge is reported, not dropped silently.
    assert any("Instance broken" in record.getMessage() for record in caplog.records)


@respx.mock
def test_routes_that_place_no_session_match_on_instance_tags_only() -> None:
    client = _client(
        [
            _instance("cpu", base_url="http://cpu", is_default=True, tags=[]),
            _instance("gpu", base_url="http://gpu", tags=["gpu"]),
        ]
    )
    # No tag-sets route is mocked: asking either Forge for its hosts would fail the test.
    route = respx.get("http://gpu/api/v1/credentials/mcp-servers").mock(
        return_value=Response(200, json=[])
    )

    response = client.get("/api/v1/forge/mcp-servers?target_tags=gpu", headers=_headers())

    assert response.status_code == 200
    assert route.called


def test_a_tag_selector_that_only_a_host_could_serve_is_no_match_off_the_session_path() -> None:
    client = _client([_instance("hosts", base_url="http://hosts", is_default=True, tags=[])])

    response = client.get("/api/v1/forge/mcp-servers?target_tags=gpu", headers=_headers())

    assert response.status_code == 503


# -- Compute host admin routes proxy to one Forge ---------------------------------------

HOST_ID = "11111111-1111-1111-1111-111111111111"
CODE_ID = "22222222-2222-2222-2222-222222222222"


@respx.mock
def test_compute_hosts_list_is_proxied_verbatim_to_the_chosen_instance() -> None:
    client = _client(
        [
            _instance("default", base_url="http://default", is_default=True),
            _instance("hosts", base_url="http://hosts"),
        ]
    )
    listing = {"pool_id": "valhalla-hosts", "hosts": [], "summary": {"hosts": 0}}
    route = respx.get("http://hosts/api/v1/forge/compute/hosts").mock(
        return_value=Response(200, json=listing)
    )

    response = client.get("/api/v1/forge/compute/hosts?instance_id=hosts", headers=_headers())

    assert response.status_code == 200
    assert response.json() == listing
    assert route.calls.last.request.headers["authorization"] == "Bearer test-token"
    # The facade's own selector is not forwarded to the Forge.
    assert "instance_id" not in str(route.calls.last.request.url)


@respx.mock
def test_compute_hosts_pairing_code_create_passes_body_and_created_status() -> None:
    client = _client([_instance("hosts", base_url="http://hosts", is_default=True)])
    created = {"id": CODE_ID, "code": "jwt", "command": "curl ... | sudo sh"}
    route = respx.post("http://hosts/api/v1/forge/compute/hosts/pairing-codes").mock(
        return_value=Response(201, json=created)
    )
    body = {"execution": "host@2026-11-07", "connector": "direct-ssh", "tags": ["a"], "slots": None}

    response = client.post(
        "/api/v1/forge/compute/hosts/pairing-codes", headers=_headers(), json=body
    )

    assert response.status_code == 201
    assert response.json() == created
    assert _sent(route) == body
    assert route.calls.last.request.headers["content-type"].startswith("application/json")


@respx.mock
def test_compute_hosts_pairing_code_revoke_passes_204() -> None:
    client = _client([_instance("hosts", base_url="http://hosts", is_default=True)])
    route = respx.delete(f"http://hosts/api/v1/forge/compute/hosts/pairing-codes/{CODE_ID}").mock(
        return_value=Response(204)
    )

    response = client.delete(
        f"/api/v1/forge/compute/hosts/pairing-codes/{CODE_ID}", headers=_headers()
    )

    assert response.status_code == 204
    assert route.called


@respx.mock
def test_compute_host_patch_and_delete_pass_through() -> None:
    client = _client([_instance("hosts", base_url="http://hosts", is_default=True)])
    patch = respx.patch(f"http://hosts/api/v1/forge/compute/hosts/{HOST_ID}").mock(
        return_value=Response(200, json={"id": HOST_ID, "tags": ["a"]})
    )
    delete = respx.delete(f"http://hosts/api/v1/forge/compute/hosts/{HOST_ID}").mock(
        return_value=Response(200, json={"removed": True, "host_cleanup_command": None})
    )

    edited = client.patch(
        f"/api/v1/forge/compute/hosts/{HOST_ID}", headers=_headers(), json={"tags": ["a"]}
    )
    removed = client.delete(f"/api/v1/forge/compute/hosts/{HOST_ID}", headers=_headers())

    assert edited.json() == {"id": HOST_ID, "tags": ["a"]}
    assert _sent(patch) == {"tags": ["a"]}
    assert removed.json() == {"removed": True, "host_cleanup_command": None}
    assert delete.called


@respx.mock
@pytest.mark.parametrize("action", ["drain", "resume", "check", "reprepare"])
def test_compute_host_actions_pass_through(action: str) -> None:
    client = _client([_instance("hosts", base_url="http://hosts", is_default=True)])
    route = respx.post(f"http://hosts/api/v1/forge/compute/hosts/{HOST_ID}/{action}").mock(
        return_value=Response(200, json={"id": HOST_ID, "state": "draining"})
    )
    body = {"remove": True} if action == "drain" else None

    response = client.post(
        f"/api/v1/forge/compute/hosts/{HOST_ID}/{action}", headers=_headers(), json=body
    )

    assert response.status_code == 200
    assert response.json() == {"id": HOST_ID, "state": "draining"}
    assert route.called
    if body:
        assert _sent(route) == body


@respx.mock
@pytest.mark.parametrize(
    ("status_code", "detail"),
    [(409, "sessions still run"), (422, "slots over capacity: 11 > 10"), (404, "Not Found")],
)
def test_compute_host_client_errors_pass_through_with_their_body(
    status_code: int, detail: str
) -> None:
    client = _client([_instance("hosts", base_url="http://hosts", is_default=True)])
    respx.delete(f"http://hosts/api/v1/forge/compute/hosts/{HOST_ID}").mock(
        return_value=Response(status_code, json={"detail": detail})
    )

    response = client.delete(f"/api/v1/forge/compute/hosts/{HOST_ID}", headers=_headers())

    assert response.status_code == status_code
    assert response.json() == {"detail": detail}


def test_compute_host_actions_refuse_an_unknown_action_and_a_bad_id() -> None:
    client = _client([_instance("hosts", base_url="http://hosts", is_default=True)])

    unknown = client.post(f"/api/v1/forge/compute/hosts/{HOST_ID}/explode", headers=_headers())
    bad_id = client.post("/api/v1/forge/compute/hosts/not-a-uuid/drain", headers=_headers())

    assert unknown.status_code == 422
    assert bad_id.status_code == 422


def test_compute_hosts_reject_an_invisible_instance() -> None:
    client = _client([_instance("private", base_url="http://private", tenant_id="other")])

    response = client.get("/api/v1/forge/compute/hosts?instance_id=private", headers=_headers())

    assert response.status_code == 404


SESSION = "b2a2aee6-f8ca-41ea-ae3a-bd9fa392c8e1"
NODE = f"http://alpha/api/v1/forge/sessions/{SESSION}"
GATEWAY = f"/api/v1/forge/sessions/{SESSION}"


def _holds_the_session(*, role: str | None = None) -> None:
    """The node answers the caller's own-standing probe, as it does for an invitee."""
    respx.get(f"{NODE}/participants/me").mock(
        return_value=Response(
            200, json={"session_id": SESSION, "user_id": "u", "room_role": role, "grant": None}
        )
    )


@respx.mock
def test_an_invitee_who_cannot_read_the_session_still_reaches_the_node_that_holds_it() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    _holds_the_session()
    full_read = respx.get(NODE).mock(return_value=Response(403, json={"detail": "Access denied"}))
    accept = respx.post(f"{NODE}/participants/accept").mock(
        return_value=Response(200, json={"status": "active", "role": "viewer"})
    )

    response = client.post(f"{GATEWAY}/participants/accept", headers=_headers())

    assert response.status_code == 200 and response.json()["status"] == "active"
    assert accept.calls.last.request.headers["authorization"] == "Bearer test-token"
    assert not full_read.called


@respx.mock
def test_an_invitation_is_forwarded_with_its_body_and_answered_201() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    _holds_the_session(role="owner")
    invite = respx.post(f"{NODE}/participants").mock(
        return_value=Response(201, json={"user_id": "ivan", "status": "invited"})
    )

    response = client.post(
        f"{GATEWAY}/participants", json={"user_id": "ivan", "role": "approver"}, headers=_headers()
    )

    assert response.status_code == 201 and response.json()["status"] == "invited"
    assert json.loads(invite.calls.last.request.content) == {"user_id": "ivan", "role": "approver"}


@respx.mock
def test_a_refused_invitation_keeps_the_nodes_status_and_reason() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    _holds_the_session(role="owner")
    respx.post(f"{NODE}/participants").mock(
        return_value=Response(422, json={"detail": "Cannot invite this user"})
    )

    response = client.post(
        f"{GATEWAY}/participants", json={"user_id": "x", "role": "viewer"}, headers=_headers()
    )

    assert response.status_code == 422
    assert "Cannot invite this user" in response.json()["detail"]


@respx.mock
def test_removing_a_participant_answers_204_and_encodes_the_user() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    _holds_the_session(role="owner")
    removal = respx.delete(f"{NODE}/participants/ivan%40example.test").mock(
        return_value=Response(204)
    )

    response = client.delete(f"{GATEWAY}/participants/ivan%40example.test", headers=_headers())

    assert response.status_code == 204 and removal.called


@respx.mock
def test_participants_and_candidates_are_lists_from_the_node() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    _holds_the_session(role="owner")
    respx.get(f"{NODE}/participants").mock(return_value=Response(200, json=[{"user_id": "ivan"}]))
    candidates = respx.get(f"{NODE}/participant-candidates").mock(
        return_value=Response(200, json=[{"user_id": "zed", "display_name": "Zed"}])
    )

    assert client.get(f"{GATEWAY}/participants", headers=_headers()).json() == [{"user_id": "ivan"}]
    found = client.get(f"{GATEWAY}/participant-candidates", params={"q": "ze"}, headers=_headers())

    assert found.json() == [{"user_id": "zed", "display_name": "Zed"}]
    assert candidates.calls.last.request.url.params["q"] == "ze"


@respx.mock
def test_a_participant_list_that_is_not_a_list_is_a_bad_gateway() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    _holds_the_session(role="owner")
    respx.get(f"{NODE}/participants").mock(return_value=Response(200, json={"x": 1}))

    assert client.get(f"{GATEWAY}/participants", headers=_headers()).status_code == 502


@respx.mock
def test_my_participation_is_the_nodes_answer() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    _holds_the_session(role="approver")

    response = client.get(f"{GATEWAY}/participants/me", headers=_headers())

    assert response.status_code == 200 and response.json()["room_role"] == "approver"


@respx.mock
def test_a_session_nobody_holds_for_this_caller_is_not_found() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get(f"{NODE}/participants/me").mock(
        return_value=Response(404, json={"detail": "Session not found"})
    )

    response = client.post(f"{GATEWAY}/participants/accept", headers=_headers())

    assert response.status_code == 404


def _team_body(**overrides: Any) -> dict[str, Any]:
    return {
        "name": "reviewers",
        "members": [
            {"model": "m", "persona_name": "reviewer", "lead": True},
            {"model": "m", "persona_name": "tester"},
        ],
        **overrides,
    }


def _team_answer() -> dict[str, Any]:
    return {
        "session": {"id": "root", "chat_endpoint": "/s/root"},
        "members": [{"id": "m1"}, {"id": "m2"}],
    }


@respx.mock
def test_create_team_goes_to_the_requested_instance_and_marks_every_session() -> None:
    client = _client(
        [
            _instance("default", base_url="http://default", is_default=True),
            _instance("target", base_url="http://target"),
        ]
    )
    route = respx.post("http://target/api/v1/forge/teams").mock(
        return_value=Response(201, json=_team_answer())
    )

    response = client.post(
        "/api/v1/forge/teams",
        headers=_headers(),
        json=_team_body(instance_id="target", instanceName="ignored", target_tags=None),
    )

    assert response.status_code == 201
    body = response.json()
    assert [body["session"]["instance_id"]] + [m["instance_id"] for m in body["members"]] == [
        "target",
        "target",
        "target",
    ]
    assert body["members"][1]["instance_name"] == "Instance target"
    assert body["session"]["chat_endpoint"].startswith("ws://target")
    sent = _sent(route)
    assert sent == _team_body()


@respx.mock
def test_create_team_targets_an_instance_by_tags_and_adds_the_hosts_selector() -> None:
    client = _client(
        [
            _instance("cpu", base_url="http://cpu", is_default=True, tags=["us-west"]),
            _instance("gpu", base_url="http://gpu", tags=["gpu", "us-west"]),
        ]
    )
    respx.get("http://cpu/api/v1/forge/compute/hosts/tag-sets").mock(return_value=Response(404))
    route = respx.post("http://gpu/api/v1/forge/teams").mock(
        return_value=Response(201, json=_team_answer())
    )

    response = client.post(
        "/api/v1/forge/teams",
        headers=_headers(),
        json=_team_body(target_tags=["gpu"]),
    )

    assert response.status_code == 201
    assert response.json()["session"]["instance_id"] == "gpu"
    assert "target_tags" not in _sent(route)
    assert "workload_config" not in _sent(route)


@respx.mock
def test_create_team_sends_the_host_part_of_target_tags_as_a_host_selector() -> None:
    client = _client(
        [
            _instance("forge", base_url="http://forge", is_default=True, tags=["eu"]),
        ]
    )
    respx.get("http://forge/api/v1/forge/compute/hosts/tag-sets").mock(
        return_value=Response(200, json={"tag_sets": [["arm64"]]})
    )
    route = respx.post("http://forge/api/v1/forge/teams").mock(
        return_value=Response(201, json=_team_answer())
    )

    response = client.post(
        "/api/v1/forge/teams",
        headers=_headers(),
        json=_team_body(target_tags=["eu", "arm64"]),
    )

    assert response.status_code == 201
    assert _sent(route)["workload_config"] == {"host_selector": {"tags": ["arm64"], "match": "all"}}


@respx.mock
def test_create_team_refuses_target_tags_with_a_callers_host_selector() -> None:
    client = _client([_instance("gpu", base_url="http://gpu", is_default=True, tags=["gpu"])])
    route = respx.post("http://gpu/api/v1/forge/teams").mock(
        return_value=Response(201, json=_team_answer())
    )

    response = client.post(
        "/api/v1/forge/teams",
        headers=_headers(),
        json=_team_body(target_tags=["gpu"], workload_config={"host_selector": {"tags": ["x"]}}),
    )

    assert response.status_code == 422
    assert not route.called


@respx.mock
def test_create_team_fails_loud_when_no_instance_matches_tags() -> None:
    client = _client([_instance("cpu", base_url="http://cpu", is_default=True, tags=["us-west"])])
    respx.get("http://cpu/api/v1/forge/compute/hosts/tag-sets").mock(return_value=Response(404))

    response = client.post(
        "/api/v1/forge/teams", headers=_headers(), json=_team_body(target_tags=["gpu"])
    )

    assert response.status_code == 503
    assert "gpu" in response.json()["detail"]


@respx.mock
def test_create_team_syncs_every_members_persona_to_the_target() -> None:
    embedded = FastAPI()
    embedded.state.persona_registry = SimpleNamespace(
        get_persona=AsyncMock(
            side_effect=lambda user, name: SimpleNamespace(
                has_override=True, payload={"name": name, "system_prompt_template": "x"}
            )
        )
    )
    client = _client(
        [_instance("target", base_url="http://target", is_default=True)],
        embedded_forge_app=embedded,
    )
    respx.get(url__regex=r"http://target/api/v1/personas/.+").mock(return_value=Response(404))
    sync = respx.post("http://target/api/v1/personas").mock(
        return_value=Response(201, json={"name": "x"})
    )
    launch = respx.post("http://target/api/v1/forge/teams").mock(
        return_value=Response(201, json=_team_answer())
    )

    response = client.post(
        "/api/v1/forge/teams",
        headers=_headers(),
        json=_team_body(
            members=[
                {"model": "m", "persona_name": "reviewer", "lead": True},
                {"model": "m", "personaName": "tester"},
                {"model": "m"},
            ]
        ),
    )

    assert response.status_code == 201
    assert [json.loads(call.request.read())["name"] for call in sync.calls] == [
        "reviewer",
        "tester",
    ]
    assert launch.called


@respx.mock
def test_create_team_with_an_unknown_persona_is_422_and_creates_nothing() -> None:
    embedded = FastAPI()
    embedded.state.persona_registry = SimpleNamespace(get_persona=AsyncMock(return_value=None))
    client = _client(
        [_instance("target", base_url="http://target", is_default=True)],
        embedded_forge_app=embedded,
    )
    launch = respx.post("http://target/api/v1/forge/teams").mock(
        return_value=Response(201, json=_team_answer())
    )

    response = client.post("/api/v1/forge/teams", headers=_headers(), json=_team_body())

    assert response.status_code == 422
    assert "Persona not found" in response.json()["detail"]
    assert not launch.called


@respx.mock
def test_create_team_passes_the_forges_refusal_through() -> None:
    client = _client([_instance("default", base_url="http://default", is_default=True)])
    respx.post("http://default/api/v1/forge/teams").mock(
        return_value=Response(422, json={"detail": "exactly one member must lead"})
    )

    response = client.post("/api/v1/forge/teams", headers=_headers(), json=_team_body())

    assert response.status_code == 422
    assert "exactly one member must lead" in response.json()["detail"]


@pytest.mark.parametrize("carrier", ["header", "token", "access_token"])
@pytest.mark.parametrize("method", ["GET", "PUT"])
@respx.mock(assert_all_mocked=True)
def test_session_forge_mcp_refuses_scoped_credentials_in_every_carrier(carrier, method) -> None:
    """Forwarding drops the query string, so the Guild checks every carrier itself."""
    import jwt

    client = _client([_instance("beta", base_url="http://beta")])
    claims = {"token_use": "forge_session", "scopes": ["forge:notify"], "workload_session_id": "s2"}
    token = jwt.encode({"sub": "u", **claims}, "synthetic-signing-key-0123456789abcdef", "HS256")
    headers = _headers()
    params = None
    if carrier == "header":
        headers = {**headers, "Authorization": f"Bearer {token}"}
    else:
        params = {carrier: token}
    response = client.request(
        method,
        "/api/v1/forge/sessions/s2/forge-mcp",
        headers=headers,
        params=params,
        json={"grants": ["message"]} if method == "PUT" else None,
    )
    assert response.status_code == 403
    assert not respx.calls


@respx.mock
@pytest.mark.parametrize(
    "answer",
    [
        ["bad"],
        {"session": {"id": "root"}},
        {"session": "root", "members": []},
        {"session": {"id": "root"}, "members": ["m1"]},
    ],
)
def test_create_team_with_an_unexpected_answer_is_a_bad_gateway(answer: Any) -> None:
    client = _client([_instance("default", base_url="http://default", is_default=True)])
    respx.post("http://default/api/v1/forge/teams").mock(return_value=Response(201, json=answer))

    response = client.post("/api/v1/forge/teams", headers=_headers(), json=_team_body())

    assert response.status_code == 502


@respx.mock
def test_session_members_are_the_nodes_answer() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    _holds_the_session(role="viewer")
    members = respx.get(f"{NODE}/members").mock(
        return_value=Response(
            200,
            json={
                "agents": [{"session_id": "m1", "lead": True}],
                "people": [{"user_id": "u", "role": "owner", "online": None}],
            },
        )
    )

    response = client.get(f"{GATEWAY}/members", headers=_headers())

    assert response.status_code == 200
    assert response.json()["agents"][0]["lead"] is True
    assert response.json()["people"][0]["role"] == "owner"
    assert members.called


@respx.mock
def test_session_members_keep_the_nodes_refusal() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    _holds_the_session(role="viewer")
    respx.get(f"{NODE}/members").mock(
        return_value=Response(502, json={"detail": "the room could not be read"})
    )

    response = client.get(f"{GATEWAY}/members", headers=_headers())

    assert response.status_code == 502


@respx.mock
def test_session_members_of_a_session_nobody_holds_are_not_found() -> None:
    client = _client([_instance("alpha", base_url="http://alpha")])
    respx.get(f"{NODE}/participants/me").mock(
        return_value=Response(404, json={"detail": "Session not found"})
    )

    assert client.get(f"{GATEWAY}/members", headers=_headers()).status_code == 404


@respx.mock
def test_people_search_without_a_session_asks_the_default_instance() -> None:
    client = _client(
        [
            _instance("default", base_url="http://default", is_default=True),
            _instance("other", base_url="http://other"),
        ]
    )
    people = respx.get("http://default/api/v1/forge/participant-candidates").mock(
        return_value=Response(200, json=[{"user_id": "zed", "display_name": "Zed"}])
    )

    response = client.get(
        "/api/v1/forge/participant-candidates", params={"q": "ze"}, headers=_headers()
    )

    assert response.status_code == 200
    assert response.json() == [{"user_id": "zed", "display_name": "Zed"}]
    assert dict(people.calls.last.request.url.params) == {"q": "ze"}


@respx.mock
def test_people_search_without_a_session_asks_the_named_instance() -> None:
    client = _client(
        [
            _instance("default", base_url="http://default", is_default=True),
            _instance("other", base_url="http://other"),
        ]
    )
    people = respx.get("http://other/api/v1/forge/participant-candidates").mock(
        return_value=Response(200, json=[])
    )

    response = client.get(
        "/api/v1/forge/participant-candidates",
        params={"instance_id": "other"},
        headers=_headers(),
    )

    assert response.status_code == 200 and response.json() == []
    # The selector is this gateway's own: the Forge is asked for the query alone.
    assert dict(people.calls.last.request.url.params) == {"q": ""}


@respx.mock
def test_people_search_without_a_session_on_an_unknown_instance_is_not_found() -> None:
    client = _client([_instance("default", base_url="http://default", is_default=True)])

    response = client.get(
        "/api/v1/forge/participant-candidates",
        params={"instance_id": "missing"},
        headers=_headers(),
    )

    assert response.status_code == 404


@respx.mock
def test_people_search_that_is_not_a_list_is_a_bad_gateway() -> None:
    client = _client([_instance("default", base_url="http://default", is_default=True)])
    respx.get("http://default/api/v1/forge/participant-candidates").mock(
        return_value=Response(200, json={"x": 1})
    )

    response = client.get("/api/v1/forge/participant-candidates", headers=_headers())

    assert response.status_code == 502


@respx.mock
def test_spoken_report_is_forwarded_to_the_named_node_and_tagged() -> None:
    client = _client(
        [
            _instance("alpha", base_url="http://alpha", is_default=True),
            _instance("beta", base_url="http://beta"),
        ]
    )
    nid = "11111111-1111-1111-1111-111111111111"
    route = respx.put(f"http://beta/api/v1/forge/notifications/{nid}/spoken").mock(
        return_value=Response(200, json={"id": nid, "spoken_at": "2026-12-09T14:02:00Z"})
    )

    response = client.put(
        f"/api/v1/forge/notifications/{nid}/spoken?instance_id=beta",
        headers=_headers(),
        json={"spoken_at": "2026-12-09T14:02:00Z"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["spoken_at"] == "2026-12-09T14:02:00Z"
    assert response.json()["instance_id"] == "beta"
    assert json.loads(route.calls.last.request.content) == {"spoken_at": "2026-12-09T14:02:00Z"}


@respx.mock
def test_spoken_report_refusals_pass_through() -> None:
    client = _client([_instance("alpha", base_url="http://alpha", is_default=True)])
    nid = "11111111-1111-1111-1111-111111111111"
    respx.put(f"http://alpha/api/v1/forge/notifications/{nid}/spoken").mock(
        return_value=Response(409, json={"detail": "carries no speak"})
    )

    response = client.put(f"/api/v1/forge/notifications/{nid}/spoken", headers=_headers())

    assert response.status_code == 409
    assert "carries no speak" in response.text


def _credential_client(answer: StarletteResponse) -> tuple[TestClient, list[dict[str, Any]]]:
    embedded = FastAPI()
    seen: list[dict[str, Any]] = []

    @embedded.get("/api/v1/forge/sessions/local-s1")
    async def get_local_session() -> dict[str, Any]:
        return {"id": "local-s1", "name": "Local", "status": "running"}

    @embedded.post("/api/v1/forge/sessions/local-s1/forge-session-credential")
    async def issue(request: Request) -> StarletteResponse:
        seen.append(await request.json())
        return answer

    client = _client(
        [
            _instance(
                "local",
                base_url="embedded://local-forge",
                is_default=True,
                config={"transport": "embedded"},
            )
        ],
        embedded_forge_app=embedded,
    )
    return client, seen


def test_session_credential_is_served_by_the_local_forge_uncached() -> None:
    from starlette.responses import JSONResponse

    client, seen = _credential_client(
        JSONResponse(
            {"token": "synthetic", "grants": ["message"], "launch_id": "l", "expires_at": 1}
        )
    )
    response = client.post(
        "/api/v1/forge/sessions/local-s1/forge-session-credential",
        headers=_headers(),
        json={"launch_id": "l", "broker_accepts_token": True},
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["grants"] == ["message"]
    assert seen == [{"launch_id": "l", "broker_accepts_token": True}]


def test_session_credential_204_and_refusals_pass_through() -> None:
    client, _ = _credential_client(StarletteResponse(status_code=204))
    none = client.post(
        "/api/v1/forge/sessions/local-s1/forge-session-credential",
        headers=_headers(),
        json={"launch_id": "l", "broker_accepts_token": False},
    )
    assert none.status_code == 204 and none.content == b""
    assert none.headers["cache-control"] == "no-store"
    client, _ = _credential_client(
        StarletteResponse(content=b'{"detail":"stopped"}', status_code=409)
    )
    refused = client.post(
        "/api/v1/forge/sessions/local-s1/forge-session-credential",
        headers=_headers(),
        json={"launch_id": "l", "broker_accepts_token": True},
    )
    assert refused.status_code == 409


@respx.mock(assert_all_mocked=True)
def test_session_credential_lookup_never_leaves_the_node() -> None:
    """No Guild owner probe: the caller's bearer never reaches another node."""
    embedded = FastAPI()
    client = _client(
        [
            _instance(
                "local",
                base_url="embedded://local-forge",
                is_default=True,
                config={"transport": "embedded"},
            ),
            _instance("beta", base_url="http://beta"),
        ],
        embedded_forge_app=embedded,
    )
    path = "/api/v1/forge/sessions/s2/forge-session-credential"
    posted = client.post(
        path, headers=_headers(), json={"launch_id": "l", "broker_accepts_token": True}
    )
    fetched = client.get(path, headers=_headers())
    assert posted.status_code == 404
    assert fetched.status_code in {404, 405}
    assert not respx.calls


@respx.mock(assert_all_mocked=True)
def test_session_credential_needs_a_local_forge() -> None:
    client = _client([_instance("beta", base_url="http://beta", is_default=True)])
    response = client.post(
        "/api/v1/forge/sessions/s2/forge-session-credential",
        headers=_headers(),
        json={"launch_id": "l", "broker_accepts_token": True},
    )
    assert response.status_code == 503
    assert not respx.calls


@pytest.mark.parametrize("carrier", ["header", "token", "access_token"])
@pytest.mark.parametrize(
    "claims",
    [
        {"token_use": "valkyrie_build", "scopes": ["forge:session:create"]},
        {"type": "pat", "scope": "forge:session:create"},
    ],
)
def test_session_credential_refuses_scoped_credentials_in_every_carrier(carrier, claims) -> None:
    """Forwarding drops the query string, so the gateway checks every carrier itself."""
    import jwt
    from starlette.responses import JSONResponse

    client, seen = _credential_client(
        JSONResponse({"token": "synthetic", "grants": [], "launch_id": "l", "expires_at": 1})
    )
    token = jwt.encode({"sub": "u", **claims}, "synthetic-signing-key-0123456789abcdef", "HS256")
    headers = _headers()
    params = None
    if carrier == "header":
        headers = {**headers, "Authorization": f"Bearer {token}"}
    else:
        params = {carrier: token}
    response = client.post(
        "/api/v1/forge/sessions/local-s1/forge-session-credential",
        headers=headers,
        params=params,
        json={"launch_id": "l", "broker_accepts_token": True},
    )
    assert response.status_code == 403
    assert seen == []
