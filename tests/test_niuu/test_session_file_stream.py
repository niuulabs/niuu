"""LEX-3349: the session gateway and the Guild facade stream a session's files.

On a Forge whose sessions run on remote runners, the session gateway
(``/s/{id}/api/...``) is the hop that dials the runner over the slow link. It used to
read the whole body before answering, so Forge's own wait for headers became a
whole-file time limit. The Guild facade in front of Forge buffered the same way.
"""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse, StreamingResponse

import niuu.adapters.inbound.rest_volundr as rest_volundr
import niuu.session_proxy as session_proxy
from identity.adapters.identity import AllowAllIdentityAdapter
from niuu.adapters.inbound.rest_volundr import create_volundr_router
from niuu.adapters.inbound.session_file_stream import (
    EmbeddedPassthroughResponse,
    stream_timeout,
)
from niuu.app import SkuldPortRegistry, register_session_proxy_routes
from tests.support.slow_http import SlowBody, drive_asgi, slow_server, synthetic_chunks
from tests.test_niuu.test_rest_volundr import StubInstanceService, _instance

FID = "pf_" + "c" * 32
SID = "00000000-0000-4000-8000-000000000001"
MB = 1024 * 1024
OWNER = {"x-auth-user-id": "dev-user", "x-auth-tenant": "tenant-a"}


async def _allow(*_args) -> bool:
    return True


def _gateway(tmp_path, port: int) -> FastAPI:
    reg = SkuldPortRegistry(state_file=tmp_path / "forge-state.json", dev_identity=True)
    reg.set_ownership_guard(_allow)
    reg.register("sess", port)
    app = FastAPI()
    register_session_proxy_routes(app, reg)
    return app


# ----------------------------------------------------------------------- the gateway


async def test_gateway_streams_a_slow_get_past_its_read_timeout(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(session_proxy, "PROXY_READ_TIMEOUT_SECONDS", 0.3)
    chunks = synthetic_chunks(MB, MB // 20)
    async with slow_server(SlowBody(chunks=chunks, gap=0.05)) as server:
        first_while_sending: list[bool] = []

        def on_chunk(count: int) -> None:
            if count == 1:
                first_while_sending.append(not server.finished_sending.is_set())

        out = await drive_asgi(
            _gateway(tmp_path, server.port),
            f"/s/sess/api/files/presented/{FID}",
            on_chunk=on_chunk,
        )

    assert out.error is None, out.error
    assert out.status == 200
    assert out.completed
    assert out.body == b"".join(chunks)
    assert out.headers["content-length"] == str(MB)
    assert first_while_sending == [True]
    assert len(out.chunks) > 1


async def test_gateway_mid_body_stall_truncates_with_one_warning(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(session_proxy, "PROXY_READ_TIMEOUT_SECONDS", 0.2)
    chunks = synthetic_chunks(48 * 1024, 16 * 1024)
    async with slow_server(SlowBody(chunks=chunks, stall_after=1)) as server:
        with caplog.at_level(logging.WARNING):
            out = await drive_asgi(
                _gateway(tmp_path, server.port), f"/s/sess/api/files/presented/{FID}"
            )
        await asyncio.wait_for(server.peer_closed.wait(), timeout=2)

    assert out.status == 200
    assert not out.completed
    assert out.body == chunks[0]
    assert len([r for r in caplog.records if "broke after" in r.getMessage()]) == 1


async def test_gateway_no_answer_in_time_is_still_504(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(session_proxy, "PROXY_READ_TIMEOUT_SECONDS", 0.2)
    async with slow_server(SlowBody(chunks=[b"x"], stall_before_headers=1.0)) as server:
        out = await drive_asgi(_gateway(tmp_path, server.port), "/s/sess/api/files")
    assert out.status == 504
    assert out.headers["x-niuu-broker-unavailable"] == "timeout"


async def test_gateway_broker_5xx_is_still_relayed_whole(tmp_path) -> None:
    body = SlowBody(
        chunks=[b'{"detail": "broker broke"}'],
        status=503,
        headers={"content-type": "application/json"},
    )
    async with slow_server(body) as server:
        out = await drive_asgi(_gateway(tmp_path, server.port), "/s/sess/api/files")
    assert out.status == 503
    assert out.body == b'{"detail": "broker broke"}'


async def test_gateway_caller_leaving_closes_the_broker_stream(tmp_path) -> None:
    chunks = synthetic_chunks(MB, MB // 32)
    async with slow_server(SlowBody(chunks=chunks, gap=0.05)) as server:
        out = await drive_asgi(
            _gateway(tmp_path, server.port),
            f"/s/sess/api/files/presented/{FID}",
            disconnect_after_chunks=2,
        )
        await asyncio.wait_for(server.peer_closed.wait(), timeout=2)
        assert not server.finished_sending.is_set()
    assert not out.completed


# ------------------------------------------------------------------------ the facade


def _facade(node: FastAPI | None, *, instance=None, read_timeout: float = 0.5) -> FastAPI:
    local = instance or _instance(
        "local",
        base_url="embedded://local-forge",
        is_default=True,
        config={"transport": "embedded"},
    )
    app = FastAPI()
    app.state.identity = AllowAllIdentityAdapter(user_repository=AsyncMock())
    app.include_router(
        create_volundr_router(
            StubInstanceService([local]),
            embedded_forge_app=node,
            session_file_connect_timeout_seconds=1.0,
            session_file_read_timeout_seconds=read_timeout,
        )
    )
    return app


def _slow_node(chunks: list[bytes], gap: float, state: dict) -> FastAPI:
    node = FastAPI()

    @node.get("/api/v1/forge/sessions/{sid}")
    async def session_row(sid: str):
        return {"id": sid, "name": "s", "owner_id": "dev-user", "tenant_id": "tenant-a"}

    @node.get("/api/v1/forge/sessions/{sid}/files/presented/{fid}")
    async def presented(sid: str, fid: str):
        if fid != FID:
            return JSONResponse({"detail": f"No presented file {fid}"}, status_code=404)

        async def body():
            try:
                for chunk in chunks:
                    yield chunk
                    state["sent"] = state.get("sent", 0) + 1
                    await asyncio.sleep(gap)
                state["finished"] = True
            finally:
                state["closed"] = True

        return StreamingResponse(
            body(),
            media_type="text/html",
            headers={"cache-control": "public, max-age=31536000"},
        )

    @node.get("/api/v1/forge/sessions/{sid}/files/download")
    async def download(sid: str, path: str):
        return StreamingResponse(
            iter(chunks),
            media_type="application/octet-stream",
            headers={"content-disposition": f'attachment; filename="{path}"'},
        )

    return node


async def test_facade_streams_the_embedded_forge_and_keeps_the_safety_policy() -> None:
    chunks = synthetic_chunks(512 * 1024, 32 * 1024)
    state: dict = {}
    first_while_sending: list[bool] = []

    def on_chunk(count: int) -> None:
        if count == 1:
            first_while_sending.append(not state.get("finished"))

    out = await drive_asgi(
        _facade(_slow_node(chunks, 0.01, state)),
        f"/api/v1/forge/sessions/{SID}/files/presented/{FID}",
        headers=OWNER,
        on_chunk=on_chunk,
    )
    assert out.error is None, out.error
    assert out.status == 200
    assert out.body == b"".join(chunks)
    assert first_while_sending == [True]
    assert len(out.chunks) == len(chunks)
    # Agent-supplied HTML: sandboxed, nosniff, and an untrusted cache policy is replaced.
    assert out.headers["content-security-policy"] == "sandbox"
    assert out.headers["x-content-type-options"] == "nosniff"
    assert out.headers["cache-control"] == "private, no-store"


async def test_facade_passes_the_embedded_forges_refusal_through() -> None:
    out = await drive_asgi(
        _facade(_slow_node([b"x"], 0, {})),
        f"/api/v1/forge/sessions/{SID}/files/presented/pf_{'d' * 32}",
        headers=OWNER,
    )
    assert out.status == 404
    assert b"No presented file" in out.body
    assert "content-security-policy" not in out.headers


async def test_facade_download_keeps_query_and_disposition() -> None:
    out = await drive_asgi(
        _facade(_slow_node([b"abc", b"def"], 0, {})),
        f"/api/v1/forge/sessions/{SID}/files/download",
        query=b"path=a.bin&instance_id=local",
        headers=OWNER,
    )
    assert out.status == 200
    assert out.body == b"abcdef"
    assert out.headers["content-disposition"] == 'attachment; filename="a.bin"'


async def test_facade_caller_leaving_stops_the_embedded_forge() -> None:
    chunks = synthetic_chunks(256 * 1024, 8 * 1024)
    state: dict = {}
    out = await drive_asgi(
        _facade(_slow_node(chunks, 0.02, state)),
        f"/api/v1/forge/sessions/{SID}/files/presented/{FID}",
        headers=OWNER,
        disconnect_after_chunks=2,
    )
    for _ in range(100):
        if state.get("closed"):
            break
        await asyncio.sleep(0.01)
    assert not out.completed
    assert state.get("closed") and not state.get("finished")


async def test_facade_streams_a_remote_node(monkeypatch) -> None:
    chunks = synthetic_chunks(MB, MB // 20)
    body = SlowBody(
        chunks=chunks,
        gap=0.05,
        headers={"content-type": "application/pdf", "cache-control": "private, no-store"},
    )
    async with slow_server(body) as server:
        remote = _instance("node", base_url=f"http://127.0.0.1:{server.port}", is_default=True)

        async def owner(*_args, **_kwargs):
            return remote, {}

        monkeypatch.setattr(rest_volundr, "_find_session_owner_anywhere", owner)
        out = await drive_asgi(
            _facade(None, instance=remote, read_timeout=0.3),
            f"/api/v1/forge/sessions/{SID}/files/presented/{FID}",
            headers=OWNER,
        )
    assert out.error is None, out.error
    assert out.status == 200
    assert out.body == b"".join(chunks)
    assert out.headers["content-length"] == str(MB)
    assert out.headers["x-content-type-options"] == "nosniff"
    assert len(out.chunks) > 1
    assert f"/api/v1/forge/sessions/{SID}/files/presented/{FID}" in server.requests[0]


async def test_facade_maps_a_remote_nodes_refusal(monkeypatch) -> None:
    body = SlowBody(
        chunks=[b'{"detail": "No presented file"}'],
        status=404,
        headers={"content-type": "application/json"},
    )
    async with slow_server(body) as server:
        remote = _instance("node", base_url=f"http://127.0.0.1:{server.port}", is_default=True)

        async def owner(*_args, **_kwargs):
            return remote, {}

        monkeypatch.setattr(rest_volundr, "_find_session_owner_anywhere", owner)
        out = await drive_asgi(
            _facade(None, instance=remote),
            f"/api/v1/forge/sessions/{SID}/files/presented/{FID}",
            headers=OWNER,
        )
    assert out.status == 404
    assert out.body == b'{"detail":"No presented file"}'


async def test_facade_remote_node_down_is_502(monkeypatch) -> None:
    async with slow_server(SlowBody(chunks=[b""])) as server:
        port = server.port
    remote = _instance("node", base_url=f"http://127.0.0.1:{port}", is_default=True)

    async def owner(*_args, **_kwargs):
        return remote, {}

    monkeypatch.setattr(rest_volundr, "_find_session_owner_anywhere", owner)
    out = await drive_asgi(
        _facade(None, instance=remote),
        f"/api/v1/forge/sessions/{SID}/files/download",
        query=b"path=x",
        headers=OWNER,
    )
    assert out.status == 502


# ----------------------------------------------------------------------- the helpers


def test_stream_timeout_bounds_the_gap_not_the_total() -> None:
    timeout = stream_timeout(connect_seconds=10, read_seconds=60)
    assert (timeout.connect, timeout.read, timeout.write, timeout.pool) == (10, 60, 60, 10)


async def test_embedded_passthrough_without_a_hook_is_the_app_itself() -> None:
    node = FastAPI()

    @node.get("/x")
    async def x():
        return {"ok": True}

    out = await drive_asgi(
        EmbeddedPassthroughResponse(node, method="GET", path="/x", headers={}), "/ignored"
    )
    assert out.status == 200
    assert out.body == b'{"ok":true}'


@pytest.mark.parametrize("status", [200, 206])
async def test_a_broken_relay_names_the_bytes_it_relayed(status, caplog) -> None:
    from niuu.adapters.inbound.session_file_stream import UpstreamStreamResponse

    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"abc"
            raise httpx.ReadError("gone")

        async def aclose(self) -> None:
            self.closed = True

    stream = Broken()
    upstream = httpx.Response(status, headers={"content-length": "9"}, stream=stream)
    client = httpx.AsyncClient()
    response = UpstreamStreamResponse(upstream, client, label="test file")
    with caplog.at_level(logging.WARNING):
        out = await drive_asgi(response, "/")
    assert out.status == status
    assert out.body == b"abc"
    assert isinstance(out.error, httpx.ReadError)
    assert stream.closed and client.is_closed
    (record,) = [r for r in caplog.records if "broke after" in r.getMessage()]
    assert "test file broke after 3 of 9 bytes" in record.getMessage()
