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
from niuu.domain.bookmark_cursor import BookmarkCursor, encode_reader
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
READER = {"X-Forge-Bookmark-Reader": encode_reader("user-a")}
T0 = datetime(2026, 12, 19, 10, tzinfo=UTC)
FAR = BookmarkCursor.of(datetime(2030, 1, 1, tzinfo=UTC), 1).token()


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


@pytest.mark.parametrize("served_for", [None, encode_reader("dev-user"), "dev-user"])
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
    # DELETE asks the nodes in turn (r2 item 5): a node that does not answer is named, 502.
    status_code = 502 if method == "DELETE" else status_code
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
                InMemoryBookmarks(), broadcaster=None, excerpt_chars=280, scan_batch=1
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
    cursor = _cursor(body["next_before"])
    assert cursor["nodes"] == {"a": _position(_bookmark(9, 50)), "down": None}
    assert (cursor["last"], cursor["last_node"]) == (_position(_bookmark(4, 40)), "b")

    route_a.mock(return_value=_page(_bookmark(8, 20)))
    page = client.get(
        "/api/v1/forge/bookmarks",
        params={**fleet, "before": body["next_before"]},
        headers=_headers(),
    ).json()
    # a is asked below the last row sent (b's 10:40; a sorts after b at equal positions).
    below_last = BookmarkCursor.parse(_position(_bookmark(4, 40))).just_above().token()
    assert route_a.calls[-1].request.url.params["before"] == below_last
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
            headers={"X-Forge-Bookmark-Reader": encode_reader("dev-user")},
        )
    )
    client = _client([make_instance("a", base_url=A), make_instance("b", base_url=B)])
    body = client.get(
        "/api/v1/forge/bookmarks",
        params={"all_instances": "true", "limit": "1"},
        headers=_headers(),
    ).json()
    assert [i["id"] for i in body["items"]] == [9] and body["unavailable"] == ["b"]
    assert set(_cursor(body["next_before"])["nodes"]) == {"a"}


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
        params={"limit": 5, "before": FAR},
        headers=_headers(),
    ).json()
    assert body["instance_id"] == "a" and body["items"][0]["instance_id"] == "a"
    assert dict(route.calls[0].request.url.params) == {"limit": "5", "before": FAR}
    route.mock(return_value=Response(200, json={"oops": True}, headers=READER))
    assert client.get("/api/v1/forge/bookmarks", headers=_headers()).status_code == 502


# -- the merged event stream ------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "data", "visible"),
    [
        ("session_bookmark", {"owner_id": "user-a", "tenant_id": "tenant-a"}, True),
        # r2 item 3: a bookmark hint must name the subscriber's tenant.
        ("session_bookmark", {"owner_id": "user-a"}, False),
        ("session_bookmark", {"owner_id": "user-a", "tenant_id": ""}, False),
        ("session_read_state", {"owner_id": "user-a"}, True),
        ("session_read_state", {"owner_id": "user-a", "tenant_id": "tenant-a"}, True),
        ("session_bookmark", {"owner_id": "user-b", "tenant_id": "tenant-a"}, False),
        ("session_read_state", {"owner_id": "user-b"}, False),
        ("session_bookmark", {"owner_id": "user-a", "tenant_id": "tenant-b"}, False),
        ("session_read_state", {"owner_id": "user-a", "tenant_id": "tenant-b"}, False),
        ("session_bookmark", {}, False),
        ("session_bookmark", "not-a-dict", False),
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


# -- r2: identity before any write, facade chains, discovery, fleet robustness ----------


def _forward_to(app: FastAPI):
    """A respx side effect that serves a request with an in-process ASGI app."""

    async def forward(request: httpx.Request) -> Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://node") as client:
            answer = await client.request(
                request.method,
                request.url.path,
                params=request.url.params,
                headers={k: v for k, v in request.headers.items() if k != "host"},
                content=request.content,
            )
        return Response(answer.status_code, headers=answer.headers, content=answer.content)

    return forward


def _forge(*, owner: str | None = None, only_owner: bool = False, dev_reader_allowed=False):
    repo = InMemorySessionRepository()
    session = Session(
        id=uuid4(),
        name="shared",
        model="model",
        status=SessionStatus.STOPPED,
        source=GitSource(repo="https://example.test/repo", branch="main"),
        owner_id=owner,
        tenant_id="tenant-a",
    )
    asyncio.run(repo.create(session))
    authz = None
    if only_owner:
        authz = SimpleNamespace(
            is_allowed=AsyncMock(
                side_effect=lambda principal, action, resource: (
                    principal.user_id == resource.attr["owner_id"]
                )
            ),
            filter_allowed=AsyncMock(side_effect=lambda p, a, r: r),
        )
    broadcaster = SimpleNamespace(publish=AsyncMock())
    service = SessionService(repo, MockPodManager(), authorization=authz, broadcaster=broadcaster)
    turns = [{"id": "m-1", "role": "assistant", "content": "Synthetic reply", "metadata": {}}]
    bookmarks = InMemoryBookmarks()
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
                bookmarks, broadcaster=broadcaster, excerpt_chars=280, scan_batch=1
            ),
            bookmark_dev_reader_allowed=dev_reader_allowed,
        )
    )
    return SimpleNamespace(
        app=app, session=session, bookmarks=bookmarks, broadcaster=broadcaster, authz=authz
    )


R = "https://forge-r.example.test"


@respx.mock
def test_r2_item1_a_remote_allow_all_forge_refuses_before_it_writes():
    # The worst case: a remote allow-all Forge in auth_mode none maps every bearer to
    # dev-user. Niuu asserts its caller; the Forge refuses before touching storage.
    remote = _forge(dev_reader_allowed=True)
    respx.route(host="forge-r.example.test").mock(side_effect=_forward_to(remote.app))
    client = _client([make_instance("r", base_url=R)])
    base = f"/api/v1/forge/sessions/{remote.session.id}/bookmarks"

    alice = client.put(f"{base}/m-1", headers=_headers("alice"))
    assert alice.status_code == 409
    assert remote.bookmarks.rows == {} and remote.broadcaster.publish.await_count == 0

    # dev-user's own bookmark on that node, made there directly.
    TestClient(remote.app).put(f"{base}/m-1")
    rows, events = dict(remote.bookmarks.rows), remote.broadcaster.publish.await_count
    bob = client.delete(f"{base}/m-1", headers=_headers("bob"))
    assert bob.status_code == 502
    assert remote.bookmarks.rows == rows and remote.broadcaster.publish.await_count == events
    listed = client.get(base, headers=_headers("bob"))
    assert listed.status_code == 409
    fleet = client.get("/api/v1/forge/bookmarks?all_instances=true", headers=_headers("bob"))
    assert fleet.json()["items"] == [] and fleet.json()["unavailable"] == ["r"]
    assert fleet.json()["next_before"] is None  # refused: not asked again


class _TokenIdentity:
    """A token identity for the inner facade: each bearer names one user."""

    def __init__(self, users: dict[str, str]) -> None:
        self.users = users

    async def validate_token(self, token: str) -> Principal:
        user = self.users[token.removeprefix("Bearer ").strip()]
        return Principal(user_id=user, email="", tenant_id="tenant-a", roles=[])

    async def get_or_provision_user(self, principal):
        return None


INNER = "https://inner-niuu.example.test"


@respx.mock
def test_r2_item2_a_facade_behind_a_facade_keeps_the_reader():
    forge = _forge()
    inner = FastAPI()
    inner.state.identity = _TokenIdentity({"alice-token": "alice"})
    inner.include_router(
        create_volundr_router(StubInstanceService([_local()]), embedded_forge_app=forge.app)
    )
    respx.route(host="inner-niuu.example.test").mock(side_effect=_forward_to(inner))
    outer = _client([make_instance("inner", base_url=INNER)])
    alice = {**_headers("alice"), "authorization": "Bearer alice-token"}
    base = f"/api/v1/forge/sessions/{forge.session.id}/bookmarks"

    put = outer.put(f"{base}/m-1", headers=alice)
    assert put.status_code == 200, put.text
    assert put.headers["X-Forge-Bookmark-Reader"] == encode_reader("alice")
    listed = outer.get(base, headers=alice)
    assert listed.status_code == 200 and [i["turn_id"] for i in listed.json()["items"]] == ["m-1"]
    one = outer.get("/api/v1/forge/bookmarks?instance_id=inner", headers=alice)
    assert one.status_code == 200, one.text
    assert [i["turn_id"] for i in one.json()["items"]] == ["m-1"]
    fleet = outer.get("/api/v1/forge/bookmarks?all_instances=true", headers=alice)
    assert fleet.status_code == 200 and fleet.json()["unavailable"] == []
    assert [i["turn_id"] for i in fleet.json()["items"]] == ["m-1"]
    assert fleet.headers["X-Forge-Bookmark-Reader"] == encode_reader("alice")
    gone = outer.delete(f"{base}/m-1", headers=alice)
    assert gone.status_code == 200 and gone.json()["removed"] is True
    # The inner facade honours the outer one's assertion before acting.
    refused = outer.put(
        f"{base}/m-1",
        headers={**alice, "X-Forge-Bookmark-Reader": encode_reader("mallory")},
    )
    assert refused.status_code == 409 and forge.bookmarks.rows == {}


def test_r2_item4_owner_discovery_runs_as_the_caller_on_the_embedded_forge():
    forge = _forge(owner="carol", only_owner=True)
    client = _client([_local()], forge.app)
    base = f"/api/v1/forge/sessions/{forge.session.id}/bookmarks"
    carol = "devUserId=carol&devTenantId=tenant-a"
    assert client.put(f"{base}/m-1?{carol}").status_code == 200
    dave = client.put(f"{base}/m-1?devUserId=dave&devTenantId=tenant-a")
    # The node that holds the session refuses dave; a refusal is never "not here".
    assert dave.status_code == 403


def test_r2_item5_a_revoked_reader_deletes_through_the_facade():
    forge = _forge(owner="carol", only_owner=True)
    client = _client([_local()], forge.app)
    base = f"/api/v1/forge/sessions/{forge.session.id}/bookmarks"
    carol = "devUserId=carol&devTenantId=tenant-a"
    assert client.put(f"{base}/m-1?{carol}").status_code == 200
    forge.authz.is_allowed.side_effect = None
    forge.authz.is_allowed.return_value = False  # carol loses read access
    assert client.get(f"{base}?{carol}").status_code in {403, 404}
    removed = client.delete(f"{base}/m-1?{carol}")
    assert removed.status_code == 200 and removed.json()["removed"] is True
    missing = client.delete(f"/api/v1/forge/sessions/{uuid4()}/bookmarks/m-1?{carol}")
    assert missing.status_code == 404


@respx.mock
def test_r2_item6_an_embedded_node_that_raises_is_unavailable():
    broken = FastAPI()

    @broken.get("/api/v1/forge/bookmarks")
    async def explode():
        raise RuntimeError("database gone")

    respx.get(f"{A}/api/v1/forge/bookmarks").mock(return_value=_page(_bookmark(9, 50)))
    client = _client([_local(), make_instance("a", base_url=A)], broken)
    body = client.get(
        "/api/v1/forge/bookmarks", params={"all_instances": "true"}, headers=_headers()
    )
    assert body.status_code == 200
    assert [i["id"] for i in body.json()["items"]] == [9]
    assert body.json()["unavailable"] == ["local"]


@pytest.mark.parametrize(
    "unverified",
    [
        Response(200, text="<html>login</html>"),
        Response(200, json={"items": [], "next_before": None}),
        Response(
            200, json={"items": [], "next_before": None}, headers={"X-Forge-Bookmark-Reader": "!"}
        ),
        Response(
            200,
            content=json.dumps(
                {"items": [{**_bookmark(1, 1), "excerpt": "x" + chr(0xD800)}], "next_before": None}
            ),
            headers={**READER, "content-type": "application/json"},
        ),
    ],
)
@respx.mock
def test_r2_item6_an_unverifiable_or_unsendable_node_is_retried(unverified):
    respx.get(f"{A}/api/v1/forge/bookmarks").mock(return_value=_page(_bookmark(9, 50), more=True))
    respx.get(f"{B}/api/v1/forge/bookmarks").mock(return_value=unverified)
    client = _client([make_instance("a", base_url=A), make_instance("b", base_url=B)])
    body = client.get(
        "/api/v1/forge/bookmarks",
        params={"all_instances": "true", "limit": "1"},
        headers=_headers(),
    ).json()
    assert body["unavailable"] == ["b"]
    assert _cursor(body["next_before"])["nodes"]["b"] is None  # asked again next page


def _node(rows: list[dict]):
    """A fake Forge list that honours limit and before (rows newest first)."""

    def serve(request: httpx.Request) -> Response:
        params = request.url.params
        before = BookmarkCursor.parse(params["before"]) if "before" in params else None
        limit = int(params["limit"]) if "limit" in params else None
        available = [
            r for r in rows if before is None or BookmarkCursor.parse(_position(r)) < before
        ]
        page = available if limit is None else available[:limit]
        more = limit is not None and len(available) > limit
        return Response(
            200,
            json={"items": page, "next_before": _position(page[-1]) if more else None},
            headers=READER,
        )

    return serve


@respx.mock
def test_r2_item7_a_recovering_node_never_puts_a_newer_row_on_a_later_page():
    a_rows = [_bookmark(3, 50), _bookmark(2, 30), _bookmark(1, 20)]
    b_rows = [_bookmark(7, 40)]
    route_a = respx.get(f"{A}/api/v1/forge/bookmarks").mock(side_effect=_node(a_rows))
    route_b = respx.get(f"{B}/api/v1/forge/bookmarks").mock(side_effect=_node(b_rows))
    client = _client([make_instance("a", base_url=A), make_instance("b", base_url=B)])
    fleet = {"all_instances": "true", "limit": "1"}
    seen: list[str] = []

    first = client.get("/api/v1/forge/bookmarks", params=fleet, headers=_headers()).json()
    seen += [i["created_at"] for i in first["items"]]
    route_b.mock(side_effect=ConnectError("down"))
    second = client.get(
        "/api/v1/forge/bookmarks",
        params={**fleet, "before": first["next_before"]},
        headers=_headers(),
    ).json()
    seen += [i["created_at"] for i in second["items"]]
    route_b.mock(side_effect=_node(b_rows))  # recovered, still holding 10:40
    third = client.get(
        "/api/v1/forge/bookmarks",
        params={**fleet, "before": second["next_before"]},
        headers=_headers(),
    ).json()
    seen += [i["created_at"] for i in third["items"]]
    assert seen == sorted(seen, reverse=True)  # newest first across pages
    assert seen == ["2026-12-19T10:50:00Z", "2026-12-19T10:30:00Z", "2026-12-19T10:20:00Z"]
    assert route_a.called


@pytest.mark.parametrize(
    "params",
    [
        {"before": "²:1"},
        {"before": "1:" + "9" * 4301},
        {
            "all_instances": "true",
            "before": base64.urlsafe_b64encode(json.dumps({"nodes": {"a": "²:1"}}).encode())
            .decode()
            .rstrip("="),
        },
        {
            "all_instances": "true",
            "before": base64.urlsafe_b64encode(b'{"nodes":{"a":"1:1"}}').decode().rstrip("=")
            + "!!!!",
        },
    ],
)
def test_r2_item8_malformed_cursors_are_422(params):
    client = _client([make_instance("a", base_url=A, is_default=True)])
    response = client.get("/api/v1/forge/bookmarks", params=params, headers=_headers())
    assert response.status_code == 422


def test_r2_item11_a_non_ascii_reader_through_the_facade():
    forge = _forge()
    client = _client([_local()], forge.app)
    base = f"/api/v1/forge/sessions/{forge.session.id}/bookmarks"
    who = "devUserId=陳&devTenantId=tenant-a"
    put = client.put(f"{base}/m-1?{who}")
    assert put.status_code == 200 and put.headers["X-Forge-Bookmark-Reader"] == encode_reader("陳")
    assert [i["turn_id"] for i in client.get(f"{base}?{who}").json()["items"]] == ["m-1"]


@respx.mock
def test_r2_item13_a_selected_instance_serving_someone_else_is_502():
    respx.get(f"{A}/api/v1/forge/bookmarks").mock(
        return_value=Response(
            200,
            json={"items": [], "next_before": None},
            headers={"X-Forge-Bookmark-Reader": encode_reader("dev-user")},
        )
    )
    client = _client([make_instance("a", base_url=A, is_default=True)])
    assert client.get("/api/v1/forge/bookmarks", headers=_headers()).status_code == 502


@respx.mock
def test_r2_item13_the_stream_filters_and_strips_hints_at_both_call_sites(monkeypatch):
    from niuu.adapters.inbound import rest_volundr

    embedded = FastAPI()

    def event(name: str, **data):
        return SimpleNamespace(type=SimpleNamespace(value=name), data=data)

    old_format = {"bookmarked": True, "bookmark": {"excerpt": "secret"}}

    async def subscribe(principal):
        yield event(
            "session_bookmark",
            turn_id="mine",
            owner_id="user-a",
            tenant_id="tenant-a",
            **old_format,
        )
        yield event("session_bookmark", turn_id="tenantless", owner_id="user-a")
        yield event("session_bookmark", turn_id="theirs", owner_id="user-b", tenant_id="tenant-a")
        yield event("session_read_state", turn_id="read", owner_id="user-a")
        yield event("session_read_state", turn_id="read-theirs", owner_id="user-b")

    embedded.state.session_event_stream = SimpleNamespace(
        authorize=lambda principal: None, subscribe=subscribe
    )
    remote = make_instance("remote", base_url="http://remote")
    respx.get("http://remote/api/v1/forge/sessions/stream").mock(
        return_value=Response(
            200,
            text=(
                'event: session_bookmark\ndata: {"turn_id":"remote-mine","owner_id":"user-a",'
                '"tenant_id":"tenant-a","bookmark":{"excerpt":"secret"}}\n\n'
                'event: session_bookmark\ndata: {"turn_id":"remote-other-tenant",'
                '"owner_id":"user-a","tenant_id":"tenant-z"}\n\n'
            ),
        )
    )
    relayed: list[dict] = []

    async def finite_merge(sources, **_kwargs):
        for source in sources.values():
            async for name, data in source():
                relayed.append(data)
                yield f"{name}:{data['turn_id']}\n".encode()

    monkeypatch.setattr(rest_volundr, "merge_events", finite_merge)
    client = _client([_local(), remote], embedded)
    response = client.get(
        "/api/v1/forge/sessions/stream", params={"all_instances": "true"}, headers=_headers()
    )
    delivered = sorted(line for line in response.text.splitlines() if ":" in line)
    assert delivered == [
        "session_bookmark:mine",
        "session_bookmark:remote-mine",
        "session_read_state:read",
    ]
    bookmark_hints = [d for d in relayed if d["turn_id"] in ("mine", "remote-mine")]
    assert all("bookmark" not in d and "bookmarked" not in d for d in bookmark_hints)
