"""Message bookmarks through the Niuu host (LEX-3516): owner proxy and fleet list."""

from __future__ import annotations

import base64
import json
from unittest.mock import AsyncMock

import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ConnectError, Response

from identity.adapters.identity import AllowAllIdentityAdapter
from niuu.adapters.inbound.rest_volundr import create_volundr_router
from tests.support.guild_instances import StubInstanceService, make_instance

SID = "b2a2aee6-f8ca-41ea-ae3a-bd9fa392c8e1"
A = "https://forge-a.example.test"
B = "https://forge-b.example.test"


def _client(instances) -> TestClient:
    app = FastAPI()
    app.state.identity = AllowAllIdentityAdapter(user_repository=AsyncMock())
    app.include_router(create_volundr_router(StubInstanceService(instances)))
    return TestClient(app)


def _headers() -> dict[str, str]:
    return {
        "authorization": "Bearer test-token",
        "x-auth-user-id": "user-a",
        "x-auth-tenant": "tenant-a",
    }


def _bookmark(ident: int, minute: int, session_id: str = SID) -> dict:
    return {
        "id": ident,
        "session_id": session_id,
        "turn_id": f"turn-{ident}",
        "seq": ident * 10,
        "role": "assistant",
        "sender": None,
        "excerpt": "text",
        "excerpt_truncated": False,
        "message_at": None,
        "created_at": f"2026-12-19T10:{minute:02d}:00Z",
        "session_name": "s",
        "agent_name": None,
        "project": None,
    }


def _cursor(token: str) -> dict:
    return json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))


@respx.mock
def test_put_delete_and_list_go_to_the_remote_owner_with_the_callers_token():
    owner = make_instance("owner", base_url=A)
    other = make_instance("other", base_url=B)
    respx.get(f"{A}/api/v1/forge/sessions/{SID}").mock(
        return_value=Response(200, json={"id": SID, "name": "s"})
    )
    respx.get(f"{B}/api/v1/forge/sessions/{SID}").mock(
        return_value=Response(404, json={"detail": "Session not found"})
    )
    put = respx.put(f"{A}/api/v1/forge/sessions/{SID}/bookmarks/turn%201").mock(
        return_value=Response(200, json=_bookmark(1, 0))
    )
    delete = respx.delete(f"{A}/api/v1/forge/sessions/{SID}/bookmarks/turn-1").mock(
        return_value=Response(200, json={"session_id": SID, "turn_id": "turn-1", "removed": True})
    )
    listing = respx.get(f"{A}/api/v1/forge/sessions/{SID}/bookmarks").mock(
        return_value=Response(200, json={"session_id": SID, "items": [_bookmark(1, 0)]})
    )
    client = _client([owner, other])

    added = client.put(f"/api/v1/forge/sessions/{SID}/bookmarks/turn%201", headers=_headers())
    assert added.status_code == 200 and added.json()["instance_id"] == "owner"
    assert put.calls[0].request.headers["authorization"] == "Bearer test-token"
    assert "x-auth-user-id" not in put.calls[0].request.headers
    removed = client.delete(f"/api/v1/forge/sessions/{SID}/bookmarks/turn-1", headers=_headers())
    assert removed.json() == {
        "session_id": SID,
        "turn_id": "turn-1",
        "removed": True,
        "instance_id": "owner",
        "instance_name": "Instance owner",
        "instance_slug": "owner",
    }
    assert delete.called
    listed = client.get(f"/api/v1/forge/sessions/{SID}/bookmarks", headers=_headers()).json()
    assert listed["instance_id"] == "owner" and listed["items"][0]["instance_id"] == "owner"
    assert listing.called


@respx.mock
def test_owner_errors_are_the_owners_answer():
    owner = make_instance("owner", base_url=A)
    respx.get(f"{A}/api/v1/forge/sessions/{SID}").mock(return_value=Response(200, json={"id": SID}))
    respx.put(f"{A}/api/v1/forge/sessions/{SID}/bookmarks/gone").mock(
        return_value=Response(404, json={"detail": "History item no longer exists"})
    )
    respx.get(f"{A}/api/v1/forge/sessions/{SID}/bookmarks").mock(
        return_value=Response(200, json=["not", "a", "listing"])
    )
    client = _client([owner])
    response = client.put(f"/api/v1/forge/sessions/{SID}/bookmarks/gone", headers=_headers())
    assert response.status_code == 404
    bad = client.get(f"/api/v1/forge/sessions/{SID}/bookmarks", headers=_headers())
    assert bad.status_code == 502


@respx.mock
def test_an_unreachable_owner_is_not_a_500():
    owner = make_instance("owner", base_url=A)
    respx.get(f"{A}/api/v1/forge/sessions/{SID}").mock(side_effect=ConnectError("down"))
    response = _client([owner]).put(
        f"/api/v1/forge/sessions/{SID}/bookmarks/turn-1", headers=_headers()
    )
    assert response.status_code in {502, 503, 504}


@respx.mock
def test_fleet_list_merges_newest_first_and_lists_a_down_node():
    a = make_instance("a", base_url=A)
    b = make_instance("b", base_url=B)
    down = make_instance("down", base_url="https://forge-down.example.test")
    old = make_instance("old", base_url="https://forge-old.example.test")
    route_a = respx.get(f"{A}/api/v1/forge/bookmarks").mock(
        return_value=Response(
            200, json={"items": [_bookmark(9, 50), _bookmark(8, 20)], "next_before": 8}
        )
    )
    respx.get(f"{B}/api/v1/forge/bookmarks").mock(
        return_value=Response(200, json={"items": [_bookmark(4, 40)], "next_before": None})
    )
    respx.get("https://forge-down.example.test/api/v1/forge/bookmarks").mock(
        side_effect=ConnectError("down")
    )
    respx.get("https://forge-old.example.test/api/v1/forge/bookmarks").mock(
        return_value=Response(404, json={"detail": "Not Found"})
    )
    client = _client([a, b, down, old])

    response = client.get(
        "/api/v1/forge/bookmarks",
        params={"all_instances": "true", "limit": "2"},
        headers=_headers(),
    )

    assert response.status_code == 200
    body = response.json()
    assert [(i["instance_id"], i["id"]) for i in body["items"]] == [("a", 9), ("b", 4)]
    assert body["items"][0]["instance_name"] == "Instance a"
    assert body["unavailable"] == ["down"] and body["unsupported"] == ["old"]
    assert response.headers["X-Forge-Unavailable-Instances"] == "down"
    assert route_a.calls[0].request.url.params["limit"] == "2"
    assert "all_instances" not in route_a.calls[0].request.url.params
    cursor = _cursor(body["next_before"])
    assert cursor == {"a": 9, "down": None}

    route_a.mock(
        return_value=Response(200, json={"items": [_bookmark(8, 20)], "next_before": None})
    )
    page = client.get(
        "/api/v1/forge/bookmarks",
        params={"all_instances": "true", "limit": "2", "before": body["next_before"]},
        headers=_headers(),
    ).json()
    assert route_a.calls[-1].request.url.params["before"] == "9"
    assert [i["id"] for i in page["items"]] == [8]
    assert page["unavailable"] == ["down"]
    assert _cursor(page["next_before"]) == {"down": None}


@respx.mock
def test_fleet_list_when_every_node_is_down_is_still_an_answer():
    a = make_instance("a", base_url=A)
    respx.get(f"{A}/api/v1/forge/bookmarks").mock(return_value=Response(503))
    body = _client([a]).get(
        "/api/v1/forge/bookmarks", params={"all_instances": "true"}, headers=_headers()
    )
    assert body.status_code == 200
    assert body.json()["items"] == [] and body.json()["unavailable"] == ["a"]


@respx.mock
def test_fleet_errors_a_node_would_repeat_are_returned():
    a = make_instance("a", base_url=A)
    respx.get(f"{A}/api/v1/forge/bookmarks").mock(
        return_value=Response(422, json={"detail": "limit must be at least 1"})
    )
    client = _client([a])
    response = client.get(
        "/api/v1/forge/bookmarks", params={"all_instances": "true"}, headers=_headers()
    )
    assert response.status_code == 422
    bad_cursor = client.get(
        "/api/v1/forge/bookmarks",
        params={"all_instances": "true", "before": "!!"},
        headers=_headers(),
    )
    assert bad_cursor.status_code == 422


@respx.mock
def test_one_node_list_without_all_instances():
    a = make_instance("a", base_url=A, is_default=True)
    route = respx.get(f"{A}/api/v1/forge/bookmarks").mock(
        return_value=Response(200, json={"items": [_bookmark(3, 1)], "next_before": None})
    )
    client = _client([a])
    body = client.get("/api/v1/forge/bookmarks", params={"limit": 5}, headers=_headers()).json()
    assert body["instance_id"] == "a" and body["items"][0]["instance_id"] == "a"
    assert route.calls[0].request.url.params["limit"] == "5"
    route.mock(return_value=Response(200, json={"oops": True}))
    assert client.get("/api/v1/forge/bookmarks", headers=_headers()).status_code == 502
