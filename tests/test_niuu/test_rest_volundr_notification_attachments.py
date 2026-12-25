"""Guild facade for notification attachments (LEX-3057): node-routed URLs and the proxy."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.testclient import TestClient
from httpx import Response as HttpxResponse

from identity.adapters.identity import AllowAllIdentityAdapter
from niuu.adapters.inbound.attachment_proxy import stream_remote_attachment
from niuu.adapters.inbound.rest_volundr import create_volundr_router
from tests.test_niuu.test_rest_volundr import StubInstanceService, _headers
from tests.test_niuu.test_rest_volundr_notifications import LOCAL, REMOTE, URL, _item, _page


def _client(instances, *, embedded_forge_app=None, attachment_timeout: float = 90.0):
    app = FastAPI()
    app.state.identity = AllowAllIdentityAdapter(user_repository=AsyncMock())
    app.include_router(
        create_volundr_router(
            StubInstanceService(instances),
            embedded_forge_app=embedded_forge_app,
            notification_attachment_timeout_seconds=attachment_timeout,
        )
    )
    return TestClient(app)


LOCAL_NID = "33333333-3333-4333-8333-333333333333"
REMOTE_NID = "44444444-4444-4444-8444-444444444444"
MD = b"# digest"


def _attachment(nid: str, index: int) -> dict[str, Any]:
    return {
        "index": index,
        "role": "primary" if index == 0 else "supporting",
        "kind": "markdown",
        "name": "digest.md",
        "mime": "text/markdown",
        "size": len(MD),
        "label": None,
        "alt": None,
        "content_url": f"/api/v1/forge/notifications/{nid}/attachments/{index}",
        "thumb_url": None,
        "poster": None,
        "state": "ready",
        "expires_at": None,
    }


def _with_attachments(item: dict, nid: str) -> dict:
    return {**item, "id": nid, "attachments": [_attachment(nid, 0), _attachment(nid, 1)]}


LOCAL_FEED = [_with_attachments(_item(1, 1), LOCAL_NID), {**_item(2, 3), "attachments": []}]
REMOTE_FEED = [_with_attachments(_item(10, 2), REMOTE_NID)]


PDF = b"%PDF-1.7\n" + bytes(range(256)) * 4
ETAG = '"' + "a" * 64 + '"'


def _embedded(tmp_path: Path | None = None, staged: list | None = None) -> FastAPI:
    """A node: the real FileResponse (ranges), its 304, and the staging route."""
    app = FastAPI()
    if tmp_path is not None:
        (tmp_path / "doc.pdf").write_bytes(PDF)

    @app.get("/api/v1/forge/notifications")
    async def feed(request: Request):
        return _page(LOCAL_FEED, request.query_params, default_limit=10)

    @app.get("/api/v1/forge/notifications/{notification_id}/attachments/{index}")
    async def attachment(request: Request, notification_id: str, index: int):
        if notification_id != LOCAL_NID:
            return JSONResponse({"detail": "Notification not found"}, status_code=404)
        headers = {
            "cache-control": "private, max-age=86400, immutable",
            "x-content-type-options": "nosniff",
            "etag": ETAG,
        }
        if request.headers.get("if-none-match") == ETAG:
            return Response(status_code=304, headers=headers)
        if index == 1:
            return FileResponse(tmp_path / "doc.pdf", media_type="application/pdf", headers=headers)
        return Response(
            content=MD,
            media_type="text/markdown; charset=utf-8",
            headers={**headers, "content-security-policy": "sandbox", "etag": '"abc"'},
        )

    @app.get("/api/v1/forge/sessions/{session_id}")
    async def session(session_id: str):
        if session_id != "local-s":
            return JSONResponse({"detail": "missing"}, status_code=404)
        return {"id": session_id}

    @app.post("/api/v1/forge/sessions/{session_id}/notifications/attachments")
    async def stage(session_id: str, request: Request):
        body = await request.json()
        (staged if staged is not None else []).append((session_id, body))
        if body["attachments"][0].get("file_id") == "pf_" + "0" * 32:
            return JSONResponse(
                {"detail": {"code": "storage_full", "message": "full"}}, status_code=507
            )
        return {"enabled": True, "attachments": [{"index": 0, "file_id": "pf_" + "1" * 32}]}

    return app


@respx.mock
def test_fleet_items_route_attachment_urls_to_the_owning_node():
    respx.get("http://remote/api/v1/forge/notifications").mock(
        side_effect=lambda request: HttpxResponse(
            200, json=_page(REMOTE_FEED, request.url.params, default_limit=10)
        )
    )
    client = _client([LOCAL, REMOTE], embedded_forge_app=_embedded())
    items = client.get(URL, params={"all_instances": "true"}, headers=_headers()).json()["items"]
    by_id = {item["id"]: item for item in items}
    assert [a["content_url"] for a in by_id[REMOTE_NID]["attachments"]] == [
        f"/api/v1/forge/notifications/{REMOTE_NID}/attachments/0?instance_id=remote",
        f"/api/v1/forge/notifications/{REMOTE_NID}/attachments/1?instance_id=remote",
    ]
    assert by_id[LOCAL_NID]["attachments"][0]["content_url"].endswith("/0?instance_id=local")
    assert by_id[LOCAL_NID]["attachments"][0]["kind"] == "markdown"


def test_attachment_proxy_keeps_the_safety_headers():
    client = _client([LOCAL, REMOTE], embedded_forge_app=_embedded())
    response = client.get(f"{URL}/{LOCAL_NID}/attachments/0", headers=_headers())
    assert response.status_code == 200 and response.content == MD
    assert response.headers["content-security-policy"] == "sandbox"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["etag"] == '"abc"'
    assert response.headers["cache-control"] == "private, max-age=86400, immutable"


def test_embedded_node_ranges_and_304_pass_through(tmp_path):
    """r1 item 1: Range, If-Range and If-None-Match reach the node; 206/304 come back."""
    client = _client([LOCAL, REMOTE], embedded_forge_app=_embedded(tmp_path))
    url = f"{URL}/{LOCAL_NID}/attachments/1"
    whole = client.get(url, headers=_headers())
    assert whole.status_code == 200 and whole.content == PDF
    assert whole.headers["accept-ranges"] == "bytes"
    assert whole.headers["content-length"] == str(len(PDF))
    part = client.get(url, headers={**_headers(), "range": "bytes=8-15"})
    assert part.status_code == 206 and part.content == PDF[8:16]
    assert part.headers["content-range"] == f"bytes 8-15/{len(PDF)}"
    assert part.headers["content-length"] == "8"
    unchanged = client.get(url, headers={**_headers(), "if-none-match": ETAG})
    assert unchanged.status_code == 304 and unchanged.content == b""
    assert unchanged.headers["etag"] == ETAG
    assert client.get(f"{URL}/{REMOTE_NID}/attachments/0", headers=_headers()).status_code == 404


def test_embedded_node_streams_without_buffering(tmp_path, monkeypatch):
    """The facade never reads the body itself: no httpx client is made for it."""
    import httpx

    def refuse(*args, **kwargs):
        raise AssertionError("an embedded attachment must not go through httpx")

    client = _client([LOCAL], embedded_forge_app=_embedded(tmp_path))
    monkeypatch.setattr(httpx, "ASGITransport", refuse)
    response = client.get(f"{URL}/{LOCAL_NID}/attachments/1", headers=_headers())
    assert response.content == PDF


@respx.mock
def test_remote_node_streams_ranges_and_304():
    route = respx.get(f"http://remote{URL}/{REMOTE_NID}/attachments/1")
    client = _client([LOCAL, REMOTE], embedded_forge_app=_embedded())
    route.respond(
        206,
        content=PDF[8:16],
        headers={
            "content-type": "application/pdf",
            "content-range": f"bytes 8-15/{len(PDF)}",
            "accept-ranges": "bytes",
            "etag": ETAG,
            "x-content-type-options": "nosniff",
            "x-internal": "dropped",
        },
    )
    params = {"instance_id": "remote"}
    part = client.get(
        f"{URL}/{REMOTE_NID}/attachments/1",
        params=params,
        headers={**_headers(), "range": "bytes=8-15", "if-range": ETAG},
    )
    assert part.status_code == 206 and part.content == PDF[8:16]
    assert part.headers["content-range"] == f"bytes 8-15/{len(PDF)}"
    assert part.headers["content-length"] == "8"
    assert "x-internal" not in part.headers
    sent = route.calls[-1].request
    assert (sent.headers["range"], sent.headers["if-range"]) == ("bytes=8-15", ETAG)
    assert sent.headers["authorization"] == "Bearer test-token"
    assert "x-auth-user-id" not in sent.headers  # never assert identity to a remote node
    route.respond(304, headers={"etag": ETAG})
    unchanged = client.get(
        f"{URL}/{REMOTE_NID}/attachments/1",
        params=params,
        headers={**_headers(), "if-none-match": ETAG},
    )
    assert unchanged.status_code == 304 and unchanged.headers["etag"] == ETAG
    assert route.calls[-1].request.headers["if-none-match"] == ETAG


@respx.mock
def test_attachment_proxy_follows_instance_id_and_preserves_refusals():
    remote = respx.get(f"http://remote{URL}/{REMOTE_NID}/attachments/1")
    client = _client([LOCAL, REMOTE], embedded_forge_app=_embedded())
    remote.respond(200, content=MD, headers={"content-type": "application/pdf"})
    ok = client.get(
        f"{URL}/{REMOTE_NID}/attachments/1", params={"instance_id": "remote"}, headers=_headers()
    )
    assert ok.status_code == 200 and ok.content == MD
    for status in (401, 404):
        remote.respond(status, json={"detail": "nope"})
        refused = client.get(
            f"{URL}/{REMOTE_NID}/attachments/1",
            params={"instance_id": "remote"},
            headers=_headers(),
        )
        assert refused.status_code == status
        assert refused.json()["detail"] == "nope"
    remote.side_effect = httpx.ConnectError("down")
    down = client.get(
        f"{URL}/{REMOTE_NID}/attachments/1", params={"instance_id": "remote"}, headers=_headers()
    )
    assert down.status_code == 502
    assert client.get(f"{URL}/{LOCAL_NID}/attachments/-1", headers=_headers()).status_code == 422


def test_staging_goes_to_the_session_owner_and_keeps_refusals():
    """r1 item 1: a broker behind the facade can stage."""
    staged: list = []
    client = _client([LOCAL], embedded_forge_app=_embedded(staged=staged))
    url = "/api/v1/forge/sessions/local-s/notifications/attachments"
    ok = client.post(url, json={"attachments": [{"url": "https://x.io/a.pdf"}]}, headers=_headers())
    assert ok.status_code == 200 and ok.json()["attachments"][0]["file_id"] == "pf_" + "1" * 32
    assert staged[0] == ("local-s", {"attachments": [{"url": "https://x.io/a.pdf"}]})
    full = client.post(
        url, json={"attachments": [{"file_id": "pf_" + "0" * 32}]}, headers=_headers()
    )
    assert full.status_code == 507
    assert full.json()["detail"] == {"code": "storage_full", "message": "full"}


@respx.mock
def test_staging_and_submit_on_a_remote_node_get_the_attachment_timeout():
    respx.get("http://remote/api/v1/forge/sessions/s9").mock(
        return_value=httpx.Response(200, json={"id": "s9"})
    )
    staged = respx.post("http://remote/api/v1/forge/sessions/s9/notifications/attachments").mock(
        return_value=httpx.Response(200, json={"enabled": False, "attachments": []})
    )
    submitted = respx.post("http://remote/api/v1/forge/sessions/s9/notifications").mock(
        return_value=httpx.Response(201, json={"id": "n1", "seq": 1})
    )
    client = _client([LOCAL, REMOTE], embedded_forge_app=_embedded(), attachment_timeout=77.0)
    body = {"attachments": [{"file_id": "pf_" + "2" * 32}]}
    answer = client.post(
        "/api/v1/forge/sessions/s9/notifications/attachments", json=body, headers=_headers()
    )
    assert answer.json() == {"enabled": False, "attachments": []}
    assert staged.calls[0].request.extensions["timeout"]["read"] == 77.0
    client.post(
        "/api/v1/forge/sessions/s9/notifications",
        json={"kind": "info", "title": "x", "idempotency_key": "k"},
        headers=_headers(),
    )
    assert submitted.calls[0].request.extensions["timeout"]["read"] == 77.0


@respx.mock
def test_staging_on_a_remote_node_maps_timeouts_to_504_and_errors_to_502():
    """r2 item 11 (Opus L10): the staging route answers like the GET route."""
    respx.get("http://remote/api/v1/forge/sessions/s9").mock(
        return_value=httpx.Response(200, json={"id": "s9"})
    )
    staged = respx.post("http://remote/api/v1/forge/sessions/s9/notifications/attachments")
    client = _client([LOCAL, REMOTE], embedded_forge_app=_embedded(), attachment_timeout=77.0)
    url = "/api/v1/forge/sessions/s9/notifications/attachments"
    body = {"attachments": [{"file_id": "pf_" + "2" * 32}]}
    staged.side_effect = httpx.ReadTimeout("slow")
    slow = client.post(url, json=body, headers=_headers())
    assert slow.status_code == 504
    assert "guild_notification_attachment_timeout_seconds" in slow.json()["detail"]
    staged.side_effect = httpx.ConnectError("down")
    down = client.post(url, json=body, headers=_headers())
    assert down.status_code == 502 and "ConnectError" in down.json()["detail"]


class _Body(httpx.AsyncByteStream):
    def __init__(self, fail: bool) -> None:
        self.fail = fail
        self.closed = False

    async def __aiter__(self):
        yield b"%PDF-"
        if self.fail:
            raise httpx.ReadError("the node restarted mid-body")
        yield b"1.7"

    async def aclose(self) -> None:
        self.closed = True


async def _drain(response) -> bytes:
    out = b""
    async for chunk in response.body_iterator:
        out += chunk
    return out


async def test_a_remote_stream_closes_upstream_and_client_whatever_ends_it():
    """r2 item 5 (Opus L1): cleanup lives in the body generator, not a background task."""
    for fail in (False, True):
        body = _Body(fail)
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r, b=body: httpx.Response(200, stream=b))
        )
        response = await stream_remote_attachment(client, "http://remote/x", headers={})
        assert response.background is None
        if fail:
            with pytest.raises(httpx.ReadError):
                await _drain(response)
        else:
            assert await _drain(response) == b"%PDF-1.7"
        assert body.closed and client.is_closed

    # Abandoned part way (the client went away): closing the generator cleans up.
    body = _Body(False)
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, stream=body))
    )
    response = await stream_remote_attachment(client, "http://remote/x", headers={})
    iterator = response.body_iterator
    assert await iterator.__anext__() == b"%PDF-"
    await iterator.aclose()
    assert body.closed and client.is_closed


async def test_a_cancelled_send_closes_the_client():
    async def cancelled(request):
        raise asyncio.CancelledError

    client = httpx.AsyncClient(transport=httpx.MockTransport(cancelled))
    with pytest.raises(asyncio.CancelledError):
        await stream_remote_attachment(client, "http://remote/x", headers={})
    assert client.is_closed


# -- thumbnails (LEX-3062) ----------------------------------------------------------

THUMB = b"\xff\xd8\xff\xe0thumb"
THUMB_ETAG = '"' + "b" * 64 + '"'


def _with_thumb(nid: str) -> dict:
    ready = {
        **_attachment(nid, 0),
        "thumb_url": f"/api/v1/forge/notifications/{nid}/attachments/0/thumb",
        "poster": {"w": 768, "h": 1024},
    }
    return {**_item(10, 2), "id": nid, "attachments": [ready, _attachment(nid, 1)]}


def _thumb_node() -> FastAPI:
    app = _embedded()

    @app.get("/api/v1/forge/notifications/{notification_id}/attachments/{index}/thumb")
    async def thumb(request: Request, notification_id: str, index: int):
        if notification_id != LOCAL_NID or index != 0:
            return JSONResponse({"detail": "no thumbnail"}, status_code=404)
        headers = {
            "cache-control": "private, max-age=86400, immutable",
            "x-content-type-options": "nosniff",
            "content-security-policy": "sandbox",
            "etag": THUMB_ETAG,
        }
        if request.headers.get("if-none-match") == THUMB_ETAG:
            return Response(status_code=304, headers=headers)
        return Response(content=THUMB, media_type="image/jpeg", headers=headers)

    return app


@respx.mock
def test_a_ready_thumb_url_is_routed_to_the_owning_node_and_null_stays_null():
    respx.get("http://remote/api/v1/forge/notifications").mock(
        side_effect=lambda request: HttpxResponse(
            200, json=_page([_with_thumb(REMOTE_NID)], request.url.params, default_limit=10)
        )
    )
    client = _client([LOCAL, REMOTE], embedded_forge_app=_embedded())
    items = client.get(URL, params={"all_instances": "true"}, headers=_headers()).json()["items"]
    remote = next(item for item in items if item["id"] == REMOTE_NID)
    assert [a["thumb_url"] for a in remote["attachments"]] == [
        f"/api/v1/forge/notifications/{REMOTE_NID}/attachments/0/thumb?instance_id=remote",
        None,
    ]
    assert remote["attachments"][0]["poster"] == {"w": 768, "h": 1024}


def test_thumb_proxy_on_an_embedded_node_keeps_headers_304_and_404():
    client = _client([LOCAL, REMOTE], embedded_forge_app=_thumb_node())
    url = f"{URL}/{LOCAL_NID}/attachments/0/thumb"
    response = client.get(url, headers=_headers())
    assert response.status_code == 200 and response.content == THUMB
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "private, max-age=86400, immutable"
    assert response.headers["etag"] == THUMB_ETAG
    unchanged = client.get(url, headers={**_headers(), "if-none-match": THUMB_ETAG})
    assert unchanged.status_code == 304 and unchanged.content == b""
    missing = client.get(f"{URL}/{LOCAL_NID}/attachments/1/thumb", headers=_headers())
    assert missing.status_code == 404


@respx.mock
def test_thumb_proxy_follows_instance_id_to_a_remote_node():
    route = respx.get(f"http://remote{URL}/{REMOTE_NID}/attachments/0/thumb")
    route.respond(200, content=THUMB, headers={"content-type": "image/jpeg", "etag": THUMB_ETAG})
    client = _client([LOCAL, REMOTE], embedded_forge_app=_embedded())
    response = client.get(
        f"{URL}/{REMOTE_NID}/attachments/0/thumb",
        params={"instance_id": "remote"},
        headers={**_headers(), "if-none-match": '"other"'},
    )
    assert response.status_code == 200 and response.content == THUMB
    sent = route.calls[-1].request
    assert sent.headers["if-none-match"] == '"other"'
    assert sent.headers["authorization"] == "Bearer test-token"
    route.respond(404, json={"detail": "no thumbnail"})
    assert (
        client.get(
            f"{URL}/{REMOTE_NID}/attachments/0/thumb",
            params={"instance_id": "remote"},
            headers=_headers(),
        ).status_code
        == 404
    )


@respx.mock
def test_a_text_only_submit_keeps_its_storage_full_detail_and_other_refusals_flatten():
    """LEX-3065: the node sent the notification text-only (store full); the sender must
    see storage_full and the id it was sent under, so it does not send it again."""
    respx.get("http://remote/api/v1/forge/sessions/s9").mock(
        return_value=httpx.Response(200, json={"id": "s9"})
    )
    detail = {
        "code": "storage_full",
        "message": "storage_full: … sent without its attachments",
        "notification_id": "n1",
        "sent_text_only": True,
    }
    submitted = respx.post("http://remote/api/v1/forge/sessions/s9/notifications").mock(
        side_effect=[
            httpx.Response(507, json={"detail": detail}),
            httpx.Response(
                413, json={"detail": {"code": "attachment_too_large", "message": "big"}}
            ),
        ]
    )
    client = _client([LOCAL, REMOTE], embedded_forge_app=_embedded())
    body = {"kind": "info", "title": "x", "idempotency_key": "k"}
    url = "/api/v1/forge/sessions/s9/notifications"
    full = client.post(url, json=body, headers=_headers())
    assert full.status_code == 507
    assert full.json()["detail"] == detail
    other = client.post(url, json=body, headers=_headers())
    assert other.status_code == 413
    assert isinstance(other.json()["detail"], str)  # as before: flattened
    assert submitted.call_count == 2
