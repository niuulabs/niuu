"""Message bookmark routes on the owning Forge (LEX-3516): reader-scoped, like read state."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from niuu.domain.models import Principal
from tests.conftest import (
    InMemorySessionRepository,
    MockPodManager,
    make_session_participant_service,
)
from tests.test_domain.test_session_bookmarks import InMemoryBookmarks
from volundr.adapters.inbound.rest import create_router
from volundr.domain.models import GitSource, Session, SessionStatus
from volundr.domain.services.session import SessionService
from volundr.domain.services.session_bookmarks import SessionBookmarkService
from volundr.domain.session_bookmarks import BookmarkChangedError, BookmarkSessionGoneError

TIMELINE = {"schema": 1, "observed_at": "2026-12-19T10:00:00+00:00"}
TURNS = [
    {
        "id": "u-1",
        "role": "user",
        "content": "Please fix the login bug.",
        "created_at": "2026-12-19T09:59:00+00:00",
        "metadata": {"conversation_timeline": {**TIMELINE, "seq": 7}},
        "sender": {"kind": "user"},
    },
    {
        "id": "a-1",
        "role": "assistant",
        "content": "Fixed. " + "x" * 400,
        "created_at": "2026-12-19T10:00:00+00:00",
        "metadata": {
            "conversation_timeline": {
                **TIMELINE,
                "seq": 9,
                "source_turn_id": "stored-a-1",
                "source_turn_terminal": True,
            }
        },
    },
    {"id": "sys-1", "role": "system", "content": "Connected", "metadata": {}},
    {"id": "live-1", "role": "assistant", "content": "Working", "in_progress": True},
    {"id": "tools-1", "role": "assistant", "content": "", "parts": [{"type": "tool_use"}]},
]


def principal(user: str) -> Principal:
    return Principal(user_id=user, email=f"{user}@example.test", tenant_id="tenant", roles=[])


@pytest.fixture
def forge():
    repo = InMemorySessionRepository()
    session = Session(
        id=uuid4(),
        name="bookmarks",
        model="model",
        status=SessionStatus.STOPPED,
        source=GitSource(repo="https://example.test/repo", branch="main"),
        owner_id="reader-a",
        tenant_id="tenant",
    )
    asyncio.run(repo.create(session))
    authz = SimpleNamespace(
        is_allowed=AsyncMock(return_value=True),
        filter_allowed=AsyncMock(side_effect=lambda principal, action, resources: resources),
    )
    broadcaster = SimpleNamespace(publish=AsyncMock())
    service = SessionService(repo, MockPodManager(), authorization=authz, broadcaster=broadcaster)
    bookmarks = InMemoryBookmarks()
    bookmarks.log_seqs.update({"u-1": 7, "stored-a-1": 12})
    transcripts = SimpleNamespace(
        full=AsyncMock(return_value={"turns": TURNS}),
        shallow=AsyncMock(return_value={"turns": TURNS}),
    )
    app = FastAPI()
    app.state.identity = SimpleNamespace(get_or_provision_user=AsyncMock())
    app.state.settings = SimpleNamespace()
    app.include_router(
        create_router(
            service,
            session_participant_service=make_session_participant_service(service),
            durable_transcripts=transcripts,
            bookmark_service=SessionBookmarkService(
                bookmarks, broadcaster=broadcaster, excerpt_chars=280
            ),
        )
    )
    with patch(
        "volundr.adapters.inbound.auth.extract_principal",
        new=AsyncMock(return_value=principal("reader-a")),
    ) as identity:
        with TestClient(app) as client:
            yield SimpleNamespace(
                client=client,
                session=session,
                identity=identity,
                authz=authz,
                broadcaster=broadcaster,
                bookmarks=bookmarks,
                transcripts=transcripts,
                app=app,
            )


def path(f, turn_id: str = "") -> str:
    base = f"/api/v1/forge/sessions/{f.session.id}/bookmarks"
    return f"{base}/{turn_id}" if turn_id else base


def bookmark_events(f) -> list:
    return [
        call.args[0]
        for call in f.broadcaster.publish.await_args_list
        if call.args[0].type.value == "session_bookmark"
    ]


def test_put_fills_the_snapshot_from_the_conversation_and_is_idempotent(forge):
    response = forge.client.put(path(forge, "a-1"))
    assert response.status_code == 200
    assert response.headers["X-Forge-Bookmark-Reader"] == "reader-a"
    body = response.json()
    assert body["turn_id"] == "a-1" and body["seq"] == 12 and body["role"] == "assistant"
    assert body["excerpt"] == ("Fixed. " + "x" * 400)[:280] and body["excerpt_truncated"]
    assert body["message_at"] == "2026-12-19T10:00:00Z"
    assert body["session_id"] == str(forge.session.id)
    again = forge.client.put(path(forge, "a-1"))
    assert again.status_code == 200 and again.json() == body
    events = bookmark_events(forge)
    assert len(events) == 1  # the repeat changed nothing
    assert events[0].data == {
        "session_id": str(forge.session.id),
        "owner_id": "reader-a",
        "tenant_id": "tenant",
        "turn_id": "a-1",
    }


def test_r1_item13_a_stopped_session_reads_the_shallow_cache(forge):
    forge.client.put(path(forge, "a-1"))
    transcripts = forge.transcripts
    assert transcripts.shallow.await_count == 1 and transcripts.full.await_count == 0


def test_user_message_keeps_its_sender(forge):
    body = forge.client.put(path(forge, "u-1")).json()
    assert body["sender"] == {"kind": "user"} and body["seq"] == 7
    assert not body["excerpt_truncated"]


def test_list_newest_first_and_delete_is_idempotent_and_announced(forge):
    forge.client.put(path(forge, "u-1"))
    forge.client.put(path(forge, "a-1"))
    listed = forge.client.get(path(forge))
    assert [item["turn_id"] for item in listed.json()["items"]] == ["a-1", "u-1"]
    assert listed.headers["X-Forge-Bookmark-Reader"] == "reader-a"
    first = forge.client.delete(path(forge, "a-1"))
    assert first.status_code == 200 and first.json()["removed"] is True
    assert first.headers["X-Forge-Bookmark-Reader"] == "reader-a"
    second = forge.client.delete(path(forge, "a-1"))
    assert second.status_code == 200 and second.json()["removed"] is False
    assert [e.data["turn_id"] for e in bookmark_events(forge)] == ["u-1", "a-1", "a-1"]
    assert [i["turn_id"] for i in forge.client.get(path(forge)).json()["items"]] == ["u-1"]


def test_r1_item7_delete_resolves_a_completion_id_like_put(forge):
    added = forge.client.put(path(forge, "stored-a-1")).json()
    assert added["turn_id"] == "a-1"
    removed = forge.client.delete(path(forge, "stored-a-1")).json()
    assert removed == {"session_id": str(forge.session.id), "turn_id": "a-1", "removed": True}


def test_r1_item7_delete_by_stored_id_needs_no_transcript(forge):
    forge.client.put(path(forge, "a-1"))
    forge.transcripts.shallow.side_effect = RuntimeError("archive unavailable")
    forge.transcripts.full.side_effect = RuntimeError("archive unavailable")
    removed = forge.client.delete(path(forge, "a-1"))
    assert removed.status_code == 200 and removed.json()["removed"] is True
    # An unknown id with no transcript to resolve it is simply not bookmarked.
    other = forge.client.delete(path(forge, "never-bookmarked"))
    assert other.status_code == 200 and other.json()["removed"] is False


def test_foreign_or_non_message_rows_are_404_and_announce_nothing(forge):
    missing = forge.client.put(path(forge, "not-in-this-session"))
    assert missing.status_code == 404
    system = forge.client.put(path(forge, "sys-1"))
    assert system.status_code == 404 and "user and assistant" in system.json()["detail"]
    assert bookmark_events(forge) == []


def test_in_progress_message_is_409(forge):
    response = forge.client.put(path(forge, "live-1"))
    assert response.status_code == 409 and "in progress" in response.json()["detail"]
    assert bookmark_events(forge) == []


def test_r1_item14_a_tool_only_row_is_422(forge):
    response = forge.client.put(path(forge, "tools-1"))
    assert response.status_code == 422 and "no text" in response.json()["detail"]


def test_r1_item11_a_nul_turn_id_is_422(forge):
    assert forge.client.put(path(forge, "a%00b")).status_code == 422
    assert forge.client.delete(path(forge, "a%00b")).status_code == 422


@pytest.mark.parametrize(
    ("error", "status"),
    [(BookmarkSessionGoneError("gone"), 404), (BookmarkChangedError("removed"), 409)],
)
def test_races_with_delete_are_typed(forge, error, status):
    with patch.object(SessionBookmarkService, "add", new=AsyncMock(side_effect=error)):
        assert forge.client.put(path(forge, "a-1")).status_code == status


def test_r1_item1_readers_are_isolated(forge):
    forge.client.put(path(forge, "a-1"))
    forge.identity.return_value = principal("reader-b")
    assert forge.client.get(path(forge)).json()["items"] == []
    gone = forge.client.delete(path(forge, "a-1"))
    assert gone.json()["removed"] is False
    assert gone.headers["X-Forge-Bookmark-Reader"] == "reader-b"
    assert forge.client.get("/api/v1/forge/bookmarks").json()["items"] == []
    forge.identity.return_value = principal("reader-a")
    assert len(forge.client.get(path(forge)).json()["items"]) == 1


def test_r1_item2_lost_access_hides_the_list_but_delete_still_works(forge):
    forge.client.put(path(forge, "a-1"))
    forge.authz.is_allowed.return_value = False
    assert forge.client.get("/api/v1/forge/bookmarks").json()["items"] == []
    assert forge.client.get(path(forge)).status_code == 403
    removed = forge.client.delete(path(forge, "a-1"))
    assert removed.status_code == 200 and removed.json()["removed"] is True


def test_instance_list_pages_newest_first(forge):
    forge.bookmarks.sessions[forge.session.id] = "bookmarks"
    forge.client.put(path(forge, "u-1"))
    forge.client.put(path(forge, "a-1"))
    page = forge.client.get("/api/v1/forge/bookmarks", params={"limit": 1})
    assert page.headers["X-Forge-Bookmark-Reader"] == "reader-a"
    page = page.json()
    assert [i["turn_id"] for i in page["items"]] == ["a-1"]
    assert page["items"][0]["session_name"] == "bookmarks"
    assert page["items"][0]["message_at"] == "2026-12-19T10:00:00Z"
    rest = forge.client.get(
        "/api/v1/forge/bookmarks", params={"limit": 1, "before": page["next_before"]}
    ).json()
    assert [i["turn_id"] for i in rest["items"]] == ["u-1"] and rest["next_before"] is None


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": 2**63 - 1},
        {"before": "nope"},
        {"before": f"1:{2**63}"},
    ],
)
def test_r1_item11_paging_bounds_are_422(forge, params):
    assert forge.client.get("/api/v1/forge/bookmarks", params=params).status_code == 422


@pytest.mark.parametrize(
    ("method", "suffix"),
    [("put", "a-1"), ("delete", "a-1"), ("get", "")],
)
def test_missing_session_is_404(forge, method, suffix):
    other = f"/api/v1/forge/sessions/{uuid4()}/bookmarks" + (f"/{suffix}" if suffix else "")
    assert getattr(forge.client, method)(other).status_code == 404


@pytest.mark.parametrize(("method", "suffix"), [("put", "a-1"), ("get", "")])
def test_denied_access_is_403(forge, method, suffix):
    forge.authz.is_allowed.return_value = False
    assert getattr(forge.client, method)(path(forge, suffix)).status_code == 403


@pytest.mark.parametrize(
    ("method", "url"),
    [("put", "a-1"), ("delete", "a-1"), ("get", ""), ("get", None)],
)
def test_a_reader_identity_is_required(forge, method, url):
    forge.app.state.identity = None
    target = "/api/v1/forge/bookmarks" if url is None else path(forge, url)
    assert getattr(forge.client, method)(target).status_code == 401


def test_routes_are_absent_without_the_service():
    service = SessionService(InMemorySessionRepository(), MockPodManager())
    router = create_router(
        service, session_participant_service=make_session_participant_service(service)
    )
    assert not any("bookmarks" in getattr(route, "path", "") for route in router.routes)
