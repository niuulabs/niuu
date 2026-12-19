"""Message bookmarks through the Niuu host (LEX-3516): owner proxy, identity, fleet list."""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import respx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from httpx import ConnectError, Response

from identity.adapters.identity import AllowAllIdentityAdapter
from niuu.adapters.inbound.rest_volundr import _event_visible, create_volundr_router
from niuu.domain.bookmark_cursor import BookmarkCursor
from niuu.domain.models import Principal
from tests.conftest import (
    InMemorySessionRepository,
    MockPodManager,
    make_session_participant_service,
)
from tests.support.guild_instances import StubInstanceService, make_instance
from tests.test_domain.test_session_bookmarks import InMemoryBookmarks
from volundr.adapters.inbound.rest import create_router
from volundr.domain.models import GitSource, Session, SessionStatus
from volundr.domain.services.session import SessionService
from volundr.domain.services.session_bookmarks import SessionBookmarkService

SID = "b2a2aee6-f8ca-41ea-ae3a-bd9fa392c8e1"
A = "https://forge-a.example.test"
B = "https://forge-b.example.test"
READER = {"X-Forge-Bookmark-Reader": "user-a"}
T0 = datetime(2026, 12, 19, 10, tzinfo=UTC)


def _client(instances, embedded: FastAPI | None = None) -> TestClient:
    app = FastAPI()
    app.state.identity = AllowAllIdentityAdapter(user_repository=AsyncMock())
    app.include_router(
        create_volundr_router(StubInstanceService(instances), embedded_forge_app=embedded)
    )
    return TestClient(app)


def _headers(user: str = "user-a") -> dict[str, str]:
    return {
        "authorization": "Bearer test-token",
        "x-auth-user-id": user,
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
        "created_at": (T0 + timedelta(minutes=minute)).isoformat().replace("+00:00", "Z"),
        "session_name": "s",
        "agent_name": None,
        "project": None,
    }


def _position(item: dict) -> str:
    created = datetime.fromisoformat(item["created_at"].replace("Z", "+00:00"))
    return BookmarkCursor.of(created, item["id"]).token()


def _page(*items: dict, more: bool = False) -> Response:
    return Response(
        200,
        json={"items": list(items), "next_before": _position(items[-1]) if more else None},
        headers=READER,
    )


def _cursor(token: str) -> dict:
    return json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))


def _owner_routes(base: str = A) -> None:
    respx.get(f"{base}/api/v1/forge/sessions/{SID}").mock(
        return_value=Response(200, json={"id": SID, "name": "s"})
    )


@respx.mock
def test_put_delete_and_list_go_to_the_remote_owner_with_the_callers_token():
    owner = make_instance("owner", base_url=A)
    other = make_instance("other", base_url=B)
    _owner_routes()
    respx.get(f"{B}/api/v1/forge/sessions/{SID}").mock(
        return_value=Response(404, json={"detail": "Session not found"})
    )
    put = respx.put(f"{A}/api/v1/forge/sessions/{SID}/bookmarks/turn%201").mock(
        return_value=Response(200, json=_bookmark(1, 0), headers=READER)
    )
    delete = respx.delete(f"{A}/api/v1/forge/sessions/{SID}/bookmarks/turn-1").mock(
        return_value=Response(
            200, json={"session_id": SID, "turn_id": "turn-1", "removed": True}, headers=READER
        )
    )
    respx.get(f"{A}/api/v1/forge/sessions/{SID}/bookmarks").mock(
        return_value=Response(
            200, json={"session_id": SID, "items": [_bookmark(1, 0)]}, headers=READER
        )
    )
    client = _client([owner, other])

    added = client.put(f"/api/v1/forge/sessions/{SID}/bookmarks/turn%201", headers=_headers())
    assert added.status_code == 200 and added.json()["instance_id"] == "owner"
    assert put.calls[0].request.headers["authorization"] == "Bearer test-token"
    assert "x-auth-user-id" not in put.calls[0].request.headers
    removed = client.delete(f"/api/v1/forge/sessions/{SID}/bookmarks/turn-1", headers=_headers())
    assert removed.json()["removed"] is True and delete.called
    listed = client.get(f"/api/v1/forge/sessions/{SID}/bookmarks", headers=_headers()).json()
    assert listed["instance_id"] == "owner" and listed["items"][0]["instance_id"] == "owner"


@pytest.mark.parametrize("served_for", [None, "dev-user"])
@pytest.mark.parametrize("method", ["PUT", "DELETE", "GET"])
@respx.mock
def test_r1_item1_an_owner_that_did_not_act_as_the_caller_is_refused(method, served_for):
    _owner_routes()
    url = f"{A}/api/v1/forge/sessions/{SID}/bookmarks" + ("" if method == "GET" else "/t")
    body = {"session_id": SID, "items": []} if method == "GET" else _bookmark(1, 0)
    respx.route(method=method, url=url).mock(
        return_value=Response(
            200,
            json=body,
            headers={"X-Forge-Bookmark-Reader": served_for} if served_for else {},
        )
    )
    path = f"/api/v1/forge/sessions/{SID}/bookmarks" + ("" if method == "GET" else "/t")
    response = _client([make_instance("owner", base_url=A)]).request(
        method, path, headers=_headers()
    )
    assert response.status_code == 502
    assert "did not act as the caller" in response.json()["detail"]


@respx.mock
def test_owner_errors_are_the_owners_answer():
    _owner_routes()
    respx.put(f"{A}/api/v1/forge/sessions/{SID}/bookmarks/gone").mock(
        return_value=Response(404, json={"detail": "History item no longer exists"}, headers=READER)
    )
    respx.get(f"{A}/api/v1/forge/sessions/{SID}/bookmarks").mock(
        return_value=Response(200, json=["not", "a", "listing"], headers=READER)
    )
    client = _client([make_instance("owner", base_url=A)])
    put = client.put(f"/api/v1/forge/sessions/{SID}/bookmarks/gone", headers=_headers())
    assert put.status_code == 404
    listed = client.get(f"/api/v1/forge/sessions/{SID}/bookmarks", headers=_headers())
    assert listed.status_code == 502


@respx.mock
def test_an_owner_unreachable_at_discovery_is_not_a_500():
    respx.get(f"{A}/api/v1/forge/sessions/{SID}").mock(side_effect=ConnectError("down"))
    response = _client([make_instance("owner", base_url=A)]).put(
        f"/api/v1/forge/sessions/{SID}/bookmarks/turn-1", headers=_headers()
    )
    assert response.status_code in {502, 503, 504}


@pytest.mark.parametrize(
    ("error", "status_code"),
    [(ConnectError("gone"), 502), (httpx.ReadTimeout("slow"), 504)],
)
@pytest.mark.parametrize("method", ["PUT", "DELETE", "GET"])
@respx.mock
def test_r1_item6_owner_gone_after_discovery_is_a_gateway_error(method, error, status_code):
    _owner_routes()
    url = f"{A}/api/v1/forge/sessions/{SID}/bookmarks" + ("" if method == "GET" else "/t")
    respx.route(method=method, url=url).mock(side_effect=error)
    path = f"/api/v1/forge/sessions/{SID}/bookmarks" + ("" if method == "GET" else "/t")
    response = _client([make_instance("owner", base_url=A)]).request(
        method, path, headers=_headers()
    )
    assert response.status_code == status_code


# -- the embedded Forge, a real bookmark router behind the facade -----------------------


def _embedded_forge() -> tuple[FastAPI, Session]:
    repo = InMemorySessionRepository()
    session = Session(
        id=uuid4(),
        name="shared",
        model="model",
        status=SessionStatus.STOPPED,
        source=GitSource(repo="https://example.test/repo", branch="main"),
    )
    asyncio.run(repo.create(session))
    service = SessionService(repo, MockPodManager())
    turns = [{"id": "m-1", "role": "assistant", "content": "Synthetic reply", "metadata": {}}]
    app = FastAPI()
    app.state.identity = AllowAllIdentityAdapter(user_repository=AsyncMock())
    app.state.settings = SimpleNamespace()
    app.include_router(
        create_router(
            service,
            session_participant_service=make_session_participant_service(service),
            durable_transcripts=SimpleNamespace(
                full=AsyncMock(return_value={"turns": turns}),
                shallow=AsyncMock(return_value={"turns": turns}),
            ),
            bookmark_service=SessionBookmarkService(
                InMemoryBookmarks(), broadcaster=None, excerpt_chars=280
            ),
        )
    )
    return app, session


def _local():
    return make_instance(
        "local", base_url="embedded://forge", config={"transport": "embedded"}, is_default=True
    )


def test_r1_item1_two_readers_through_the_facade_stay_apart():
    embedded, session = _embedded_forge()
    client = _client([_local()], embedded)
    base = f"/api/v1/forge/sessions/{session.id}/bookmarks"
    alice, bob = _headers("alice"), _headers("bob")

    assert client.put(f"{base}/m-1", headers=alice).status_code == 200
    assert client.get(base, headers=bob).json()["items"] == []
    assert client.get("/api/v1/forge/bookmarks", headers=bob).json()["items"] == []
    fleet = client.get("/api/v1/forge/bookmarks?all_instances=true", headers=bob).json()
    assert fleet["items"] == [] and fleet["unavailable"] == []
    assert client.delete(f"{base}/m-1", headers=bob).json()["removed"] is False
    assert [i["turn_id"] for i in client.get(base, headers=alice).json()["items"]] == ["m-1"]
    mine = client.get("/api/v1/forge/bookmarks?all_instances=true", headers=alice).json()
    assert [i["turn_id"] for i in mine["items"]] == ["m-1"]


def test_r1_item1_a_dev_user_id_caller_keeps_its_identity_on_the_embedded_forge():
    embedded, session = _embedded_forge()
    client = _client([_local()], embedded)
    base = f"/api/v1/forge/sessions/{session.id}/bookmarks"
    tenant = "devTenantId=tenant-a"
    assert client.put(f"{base}/m-1?devUserId=carol&{tenant}").status_code == 200
    carol = client.get(f"{base}?devUserId=carol&{tenant}").json()["items"]
    assert [i["turn_id"] for i in carol] == ["m-1"]
    assert client.get(f"{base}?devUserId=dave&{tenant}").json()["items"] == []


@respx.mock
def test_r1_item1_only_limit_and_before_reach_a_node():
    route = respx.get(f"{A}/api/v1/forge/bookmarks").mock(return_value=_page(_bookmark(3, 1)))
    client = _client([make_instance("a", base_url=A, is_default=True)])
    params = {"limit": "5", "devUserId": "mallory", "devTenantId": "x", "foo": "1"}
    client.get("/api/v1/forge/bookmarks", params=params, headers=_headers())
    client.get(
        "/api/v1/forge/bookmarks", params={**params, "all_instances": "true"}, headers=_headers()
    )
    assert len(route.calls) == 2
    for call in route.calls:
        assert dict(call.request.url.params) == {"limit": "5"}


# -- the fleet list ----------------------------------------------------------------------


@respx.mock
def test_fleet_list_merges_newest_first_and_lists_a_down_node():
    a = make_instance("a", base_url=A)
    b = make_instance("b", base_url=B)
    down = make_instance("down", base_url="https://forge-down.example.test")
    old = make_instance("old", base_url="https://forge-old.example.test")
    route_a = respx.get(f"{A}/api/v1/forge/bookmarks").mock(
        return_value=_page(_bookmark(9, 50), _bookmark(8, 20), more=True)
    )
    respx.get(f"{B}/api/v1/forge/bookmarks").mock(return_value=_page(_bookmark(4, 40)))
    respx.get("https://forge-down.example.test/api/v1/forge/bookmarks").mock(
        side_effect=ConnectError("down")
    )
    respx.get("https://forge-old.example.test/api/v1/forge/bookmarks").mock(
        return_value=Response(404, json={"detail": "Not Found"})
    )
    client = _client([a, b, down, old])
    fleet = {"all_instances": "true", "limit": "2"}

    response = client.get("/api/v1/forge/bookmarks", params=fleet, headers=_headers())

    assert response.status_code == 200
    body = response.json()
    assert [(i["instance_id"], i["id"]) for i in body["items"]] == [("a", 9), ("b", 4)]
    assert body["items"][0]["instance_name"] == "Instance a"
    assert body["unavailable"] == ["down"] and body["unsupported"] == ["old"]
    assert response.headers["X-Forge-Unavailable-Instances"] == "down"
    assert _cursor(body["next_before"]) == {"a": _position(_bookmark(9, 50)), "down": None}

    route_a.mock(return_value=_page(_bookmark(8, 20)))
    page = client.get(
        "/api/v1/forge/bookmarks",
        params={**fleet, "before": body["next_before"]},
        headers=_headers(),
    ).json()
    assert route_a.calls[-1].request.url.params["before"] == _position(_bookmark(9, 50))
    assert [i["id"] for i in page["items"]] == [8]
    # Only the unanswering node is left: paging ends instead of looping on empty pages.
    assert page["unavailable"] == ["down"] and page["next_before"] is None


@pytest.mark.parametrize(
    "bad",
    [
        Response(200, text="<html>login</html>", headers=READER),
        Response(200, json={"oops": True}, headers=READER),
        Response(200, json={"items": ["x"], "next_before": None}, headers=READER),
        Response(200, json={"items": [None], "next_before": None}, headers=READER),
        Response(
            200,
            json={"items": [{**_bookmark(1, 1), "id": "x"}], "next_before": None},
            headers=READER,
        ),
        Response(200, json={"items": [_bookmark(1, 1)]}, headers=READER),
        Response(200, json={"items": [], "next_before": "5:5"}, headers=READER),
        Response(500, json={"detail": "boom"}),
    ],
)
@respx.mock
def test_r1_item4_a_malformed_node_is_unavailable_and_others_still_answer(bad):
    respx.get(f"{A}/api/v1/forge/bookmarks").mock(return_value=_page(_bookmark(9, 50)))
    respx.get(f"{B}/api/v1/forge/bookmarks").mock(return_value=bad)
    client = _client([make_instance("a", base_url=A), make_instance("b", base_url=B)])
    response = client.get(
        "/api/v1/forge/bookmarks",
        params={"all_instances": "true", "limit": "2"},
        headers=_headers(),
    )
    assert response.status_code == 200
    body = response.json()
    assert [i["id"] for i in body["items"]] == [9] and body["unavailable"] == ["b"]
    # a is exhausted and only the failed node is left: paging ends; a refresh asks b again.
    assert body["next_before"] is None


@respx.mock
def test_r1_item1_a_node_serving_someone_else_is_unavailable_and_not_retried():
    respx.get(f"{A}/api/v1/forge/bookmarks").mock(return_value=_page(_bookmark(9, 50), more=True))
    respx.get(f"{B}/api/v1/forge/bookmarks").mock(
        return_value=Response(
            200,
            json={"items": [_bookmark(4, 59)], "next_before": None},
            headers={"X-Forge-Bookmark-Reader": "dev-user"},
        )
    )
    client = _client([make_instance("a", base_url=A), make_instance("b", base_url=B)])
    body = client.get(
        "/api/v1/forge/bookmarks",
        params={"all_instances": "true", "limit": "1"},
        headers=_headers(),
    ).json()
    assert [i["id"] for i in body["items"]] == [9] and body["unavailable"] == ["b"]
    assert set(_cursor(body["next_before"])) == {"a"}


@respx.mock
def test_r1_item5_a_bookmark_added_after_page_one_does_not_jump_into_page_two():
    a = make_instance("a", base_url=A)
    b = make_instance("b", base_url=B)
    respx.get(f"{A}/api/v1/forge/bookmarks").mock(return_value=_page(_bookmark(9, 50), more=True))
    route_b = respx.get(f"{B}/api/v1/forge/bookmarks").mock(return_value=_page(_bookmark(4, 30)))
    client = _client([a, b])
    fleet = {"all_instances": "true", "limit": "1"}
    first = client.get("/api/v1/forge/bookmarks", params=fleet, headers=_headers()).json()
    assert [i["id"] for i in first["items"]] == [9]
    client.get(
        "/api/v1/forge/bookmarks",
        params={**fleet, "before": first["next_before"]},
        headers=_headers(),
    )
    # Page two asks b only for what it held when page one was read, not its newest.
    asked = BookmarkCursor.parse(route_b.calls[-1].request.url.params["before"])
    assert asked == BookmarkCursor.parse(_position(_bookmark(4, 30))).just_above()


@respx.mock
def test_fleet_list_when_every_node_is_down_is_still_an_answer():
    respx.get(f"{A}/api/v1/forge/bookmarks").mock(return_value=Response(503))
    body = _client([make_instance("a", base_url=A)]).get(
        "/api/v1/forge/bookmarks", params={"all_instances": "true"}, headers=_headers()
    )
    assert body.status_code == 200
    assert body.json() == {
        "items": [],
        "next_before": None,
        "unavailable": ["a"],
        "unsupported": [],
    }


@respx.mock
def test_fleet_errors_a_node_would_repeat_are_returned():
    respx.get(f"{A}/api/v1/forge/bookmarks").mock(
        return_value=Response(422, json={"detail": "limit must be at least 1"})
    )
    client = _client([make_instance("a", base_url=A)])
    response = client.get(
        "/api/v1/forge/bookmarks", params={"all_instances": "true"}, headers=_headers()
    )
    assert response.status_code == 422


@pytest.mark.parametrize(
    "params",
    [
        {"all_instances": "true", "before": "!!"},
        {"all_instances": "true", "limit": str(2**63 - 1)},
        {"before": "nope"},
        {"limit": "0"},
    ],
)
def test_r1_item11_bad_paging_is_422_before_any_node_is_asked(params):
    client = _client([make_instance("a", base_url=A, is_default=True)])
    response = client.get("/api/v1/forge/bookmarks", params=params, headers=_headers())
    assert response.status_code == 422


@respx.mock
def test_one_node_list_without_all_instances():
    a = make_instance("a", base_url=A, is_default=True)
    route = respx.get(f"{A}/api/v1/forge/bookmarks").mock(return_value=_page(_bookmark(3, 1)))
    client = _client([a])
    body = client.get(
        "/api/v1/forge/bookmarks",
        params={"limit": 5, "before": "1:1"},
        headers=_headers(),
    ).json()
    assert body["instance_id"] == "a" and body["items"][0]["instance_id"] == "a"
    assert dict(route.calls[0].request.url.params) == {"limit": "5", "before": "1:1"}
    route.mock(return_value=Response(200, json={"oops": True}, headers=READER))
    assert client.get("/api/v1/forge/bookmarks", headers=_headers()).status_code == 502


# -- the merged event stream ------------------------------------------------------------


@pytest.mark.parametrize("name", ["session_bookmark", "session_read_state"])
@pytest.mark.parametrize(
    ("data", "visible"),
    [
        ({"owner_id": "user-a", "tenant_id": "tenant-a"}, True),
        ({"owner_id": "user-a"}, True),
        ({"owner_id": "user-b", "tenant_id": "tenant-a"}, False),
        ({"owner_id": "user-a", "tenant_id": "tenant-b"}, False),
        ({}, False),
        ("not-a-dict", False),
    ],
)
def test_r1_item3_the_stream_relays_reader_hints_to_their_reader_only(name, data, visible):
    principal = Principal(user_id="user-a", email="", tenant_id="tenant-a", roles=[])
    assert _event_visible(name, data, principal) is visible


def test_other_events_still_pass():
    principal = Principal(user_id="user-a", email="", tenant_id="tenant-a", roles=[])
    assert _event_visible("session_updated", {"owner_id": "user-b"}, principal)


def test_embedded_owner_errors_keep_their_status():
    embedded = FastAPI()

    @embedded.get(f"/api/v1/forge/sessions/{SID}")
    async def session():
        return {"id": SID}

    @embedded.put(f"/api/v1/forge/sessions/{SID}/bookmarks/x")
    async def put(request: Request):
        assert request.headers["x-auth-user-id"] == "user-a"
        return JSONResponse({"detail": "nope"}, status_code=409, headers=READER)

    response = _client([_local()], embedded).put(
        f"/api/v1/forge/sessions/{SID}/bookmarks/x", headers=_headers()
    )
    assert response.status_code == 409
