"""LEX-3349: the session gateway and the Guild facade stream a session's files.

On a Forge whose sessions run on remote runners, the session gateway
(``/s/{id}/api/...``) is the hop that dials the runner over the slow link. It used to
read the whole body before answering, so Forge's own wait for headers became a
whole-file time limit. The Guild facade in front of Forge buffered the same way.
"""

from __future__ import annotations

import asyncio
import gzip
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
    UpstreamStreamResponse,
    close_stream,
    open_stream,
    relay_stream,
    stream_timeout,
)
from niuu.app import SkuldPortRegistry, register_session_proxy_routes
from niuu.config import NiuuSettings, SessionFileStreamConfig
from tests.support.guild_instances import StubInstanceService
from tests.support.guild_instances import make_instance as _instance
from tests.support.slow_http import (
    SlowBody,
    drive_asgi,
    refusing_port,
    slow_server,
    synthetic_chunks,
)

FID = "pf_" + "c" * 32
SID = "00000000-0000-4000-8000-000000000001"
MB = 1024 * 1024
OWNER = {"x-auth-user-id": "dev-user", "x-auth-tenant": "tenant-a"}


async def _allow(*_args) -> bool:
    return True


def _gateway(tmp_path, port: int, *, file_read: float = 1.0) -> FastAPI:
    reg = SkuldPortRegistry(state_file=tmp_path / "forge-state.json", dev_identity=True)
    reg.set_ownership_guard(_allow)
    reg.register("sess", port)
    app = FastAPI()
    register_session_proxy_routes(
        app,
        reg,
        session_file_stream=SessionFileStreamConfig(
            connect_timeout_seconds=1.0, read_timeout_seconds=file_read
        ),
    )
    return app


def _remote_owner(monkeypatch, port: int):
    remote = _instance("node", base_url=f"http://127.0.0.1:{port}", is_default=True)

    async def owner(*_args, **_kwargs):
        return remote, {}

    monkeypatch.setattr(rest_volundr, "_find_session_owner_anywhere", owner)
    return remote


# ----------------------------------------------------------------------- the gateway


async def test_gateway_streams_a_slow_get_past_its_read_timeout(tmp_path) -> None:
    """20 chunks 50 ms apart against a 1 s gap limit: the file streams, never buffered."""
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


async def test_gateway_mid_body_stall_truncates_with_one_warning(tmp_path, caplog):
    chunks = synthetic_chunks(48 * 1024, 16 * 1024)
    async with slow_server(SlowBody(chunks=chunks, stall_after=1)) as server:
        with caplog.at_level(logging.WARNING):
            out = await drive_asgi(
                _gateway(tmp_path, server.port, file_read=0.4),
                f"/s/sess/api/files/presented/{FID}",
            )
        await asyncio.wait_for(server.peer_closed.wait(), timeout=2)

    assert out.status == 200
    assert not out.completed
    assert out.body == chunks[0]
    assert len([r for r in caplog.records if "broke after" in r.getMessage()]) == 1


async def test_gateway_no_answer_in_time_is_still_504(tmp_path, monkeypatch, caplog) -> None:
    monkeypatch.setattr(session_proxy, "PROXY_READ_TIMEOUT_SECONDS", 0.4)
    async with slow_server(SlowBody(chunks=[b"x"], stall_before_headers=2.0)) as server:
        with caplog.at_level(logging.WARNING):
            out = await drive_asgi(_gateway(tmp_path, server.port), "/s/sess/api/files")
    assert out.status == 504
    assert out.headers["x-niuu-broker-unavailable"] == "timeout"
    assert any("no answer within 0.4 s" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    ("exc", "named"),
    [
        (httpx.ConnectTimeout("x"), "could not connect within 10 s"),
        (httpx.PoolTimeout("x"), "no free connection within 10 s"),
        (httpx.WriteTimeout("x"), "could not send within 60 s"),
        (httpx.ReadTimeout("x"), "no answer within 60 s"),
    ],
)
def test_the_504_log_names_the_limit_that_fired(exc, named) -> None:
    """Review r2: a connect timeout on a file route was logged as the 60 s read limit."""
    timeout = stream_timeout(connect_seconds=10, read_seconds=60)
    assert session_proxy._fired_limit(exc, timeout) == named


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


async def test_gateway_file_routes_wait_the_configured_gap_not_the_short_limit(
    tmp_path, monkeypatch
) -> None:
    """Review r1 (High): a gap longer than the gateway's short limit (30 s live, 0.4 s
    here) but shorter than ``session_file_stream.read_timeout_seconds`` (60 s live,
    1.5 s here) no longer cuts a session's file; every other call keeps the short limit."""
    monkeypatch.setattr(session_proxy, "PROXY_READ_TIMEOUT_SECONDS", 0.4)
    chunks = synthetic_chunks(4 * 1024, 1024)
    for path, query in ((f"files/presented/{FID}", b""), ("files/download", b"path=a")):
        async with slow_server(SlowBody(chunks=chunks, gap=0.8)) as server:
            gateway = _gateway(tmp_path, server.port, file_read=1.5)
            out = await drive_asgi(gateway, f"/s/sess/api/{path}", query=query)
        assert out.error is None, (path, out.error)
        assert out.completed, path
        assert out.body == b"".join(chunks)

    async with slow_server(SlowBody(chunks=chunks, gap=0.8)) as server:
        gateway = _gateway(tmp_path, server.port, file_read=1.5)
        listing = await drive_asgi(gateway, "/s/sess/api/files")
    assert listing.status == 200
    assert not listing.completed
    assert listing.body == chunks[0]


async def test_gateway_upload_waits_the_configured_gap(tmp_path, monkeypatch) -> None:
    """The broker answers an upload once the whole body arrived: that wait is the file
    gap limit; a small call (mkdir) keeps the short one."""
    monkeypatch.setattr(session_proxy, "PROXY_READ_TIMEOUT_SECONDS", 0.4)
    answer = SlowBody(
        chunks=[b'{"entries": []}'],
        stall_before_headers=0.8,
        headers={"content-type": "application/json"},
    )
    async with slow_server(answer) as server:
        gateway = _gateway(tmp_path, server.port, file_read=2.0)
        transport = httpx.ASGITransport(app=gateway)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw") as client:
            upload = await client.put(
                "/s/sess/api/files/upload", params={"path": "a.txt"}, content=b"synthetic"
            )
            mkdir = await client.post("/s/sess/api/files/mkdir", params={"path": "d"})
    assert upload.status_code == 200, upload.text
    assert mkdir.status_code == 504
    assert mkdir.headers["x-niuu-broker-unavailable"] == "timeout"


async def test_gateway_5xx_body_that_stalls_is_still_504(tmp_path, monkeypatch) -> None:
    """Review r1: a broker 5xx whose body never finishes was a 504 before streaming."""
    monkeypatch.setattr(session_proxy, "PROXY_READ_TIMEOUT_SECONDS", 0.4)
    body = SlowBody(chunks=[b'{"detail":', b' "late"}'], status=503, stall_after=1)
    async with slow_server(body) as server:
        out = await drive_asgi(_gateway(tmp_path, server.port), "/s/sess/api/files")
    assert out.status == 504
    assert out.headers["x-niuu-broker-unavailable"] == "timeout"


async def test_gateway_decoded_5xx_body_drops_the_wire_encoding(tmp_path) -> None:
    """Review r1: httpx decodes a gzip error body; its wire length and encoding must not
    describe the decoded bytes relayed."""
    plain = b'{"detail": "broker broke, at some length to compress"}'
    body = SlowBody(
        chunks=[gzip.compress(plain)],
        status=503,
        headers={"content-type": "application/json", "content-encoding": "gzip"},
    )
    async with slow_server(body) as server:
        out = await drive_asgi(_gateway(tmp_path, server.port), "/s/sess/api/files")
    assert out.status == 503
    assert out.body == plain
    assert "content-encoding" not in out.headers
    assert out.headers["content-length"] == str(len(plain))


async def test_gateway_keeps_a_coding_httpx_did_not_decode(tmp_path) -> None:
    """Review r2: only a coding httpx decoded loses its label. A br body (no Brotli
    decoder here) is relayed as received, still labelled br, with its own length."""
    from httpx._decoders import SUPPORTED_DECODERS

    assert "br" not in SUPPORTED_DECODERS  # this case is what the test is about
    opaque = bytes(range(40))
    body = SlowBody(
        chunks=[opaque],
        status=503,
        headers={"content-type": "application/json", "content-encoding": "br"},
    )
    async with slow_server(body) as server:
        out = await drive_asgi(_gateway(tmp_path, server.port), "/s/sess/api/files")
    assert out.status == 503
    assert out.body == opaque
    assert out.headers["content-encoding"] == "br"
    assert out.headers["content-length"] == str(len(opaque))


async def test_gateway_drops_headers_the_connection_header_names(tmp_path) -> None:
    body = SlowBody(
        chunks=[b"pdf"],
        headers={
            "content-type": "application/pdf",
            "connection": "x-hop-detail",
            "x-hop-detail": "this hop only",
            "x-kept": "yes",
        },
    )
    async with slow_server(body) as server:
        out = await drive_asgi(
            _gateway(tmp_path, server.port), f"/s/sess/api/files/presented/{FID}"
        )
    assert out.status == 200
    assert out.body == b"pdf"
    assert "x-hop-detail" not in out.headers
    assert "connection" not in out.headers
    assert out.headers["x-kept"] == "yes"


@pytest.mark.parametrize(
    "raw_disposition",
    [
        b'attachment; filename="caf\xe9.pdf"',  # Latin-1
        'attachment; filename="café.pdf"'.encode(),  # UTF-8
    ],
)
async def test_gateway_relays_a_non_ascii_filename_byte_for_byte(tmp_path, raw_disposition):
    """Review r1: a non-ASCII content-disposition made building the response fail with
    both httpx objects open; it now goes on exactly as the broker sent it."""
    body = SlowBody(
        chunks=[b"pdf"],
        headers={"content-disposition": raw_disposition.decode("latin-1")},
    )
    async with slow_server(body) as server:
        out = await drive_asgi(
            _gateway(tmp_path, server.port), f"/s/sess/api/files/presented/{FID}"
        )
        await asyncio.wait_for(server.peer_closed.wait(), timeout=2)
    assert out.error is None, out.error
    assert out.status == 200
    assert (b"content-disposition", raw_disposition) in out.raw_headers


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
        remote = _remote_owner(monkeypatch, server.port)
        out = await drive_asgi(
            _facade(None, instance=remote, read_timeout=0.6),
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
        remote = _remote_owner(monkeypatch, server.port)
        out = await drive_asgi(
            _facade(None, instance=remote),
            f"/api/v1/forge/sessions/{SID}/files/presented/{FID}",
            headers=OWNER,
        )
    assert out.status == 404
    assert out.body == b'{"detail":"No presented file"}'


async def test_facade_remote_node_down_is_502(monkeypatch) -> None:
    with refusing_port() as port:
        remote = _remote_owner(monkeypatch, port)
        out = await drive_asgi(
            _facade(None, instance=remote),
            f"/api/v1/forge/sessions/{SID}/files/download",
            query=b"path=x",
            headers=OWNER,
        )
    assert out.status == 502


@pytest.mark.parametrize("status", [302, 307, 304])
async def test_facade_remote_redirect_is_a_502_not_a_relay(monkeypatch, status) -> None:
    """Review r1: a 3xx (the client never follows one) was consumed, then relayed."""
    body = SlowBody(chunks=[b""], status=status, headers={"location": "http://elsewhere/"})
    async with slow_server(body) as server:
        remote = _remote_owner(monkeypatch, server.port)
        out = await drive_asgi(
            _facade(None, instance=remote),
            f"/api/v1/forge/sessions/{SID}/files/presented/{FID}",
            headers=OWNER,
        )
        await asyncio.wait_for(server.peer_closed.wait(), timeout=2)
    assert out.error is None, out.error
    assert out.status == 502
    assert f"answered {status} instead of the file".encode() in out.body


async def test_facade_remote_mid_body_stall_truncates_with_one_warning(monkeypatch, caplog):
    chunks = synthetic_chunks(48 * 1024, 16 * 1024)
    async with slow_server(SlowBody(chunks=chunks, stall_after=1)) as server:
        remote = _remote_owner(monkeypatch, server.port)
        with caplog.at_level(logging.WARNING):
            out = await drive_asgi(
                _facade(None, instance=remote, read_timeout=0.4),
                f"/api/v1/forge/sessions/{SID}/files/presented/{FID}",
                headers=OWNER,
            )
        await asyncio.wait_for(server.peer_closed.wait(), timeout=2)
    assert out.status == 200
    assert not out.completed
    assert out.body == chunks[0]
    assert isinstance(out.error, httpx.ReadTimeout)
    assert len([r for r in caplog.records if "broke after" in r.getMessage()]) == 1


async def test_facade_embedded_break_truncates_the_transfer() -> None:
    """The embedded Forge's own relay breaking reaches the caller as a truncation."""
    node = FastAPI()

    @node.get("/api/v1/forge/sessions/{sid}")
    async def session_row(sid: str):
        return {"id": sid, "name": "s", "owner_id": "dev-user", "tenant_id": "tenant-a"}

    @node.get("/api/v1/forge/sessions/{sid}/files/presented/{fid}")
    async def presented(sid: str, fid: str):
        async def body():
            yield b"first"
            raise httpx.ReadError("the session's link dropped")

        return StreamingResponse(
            body(), media_type="application/pdf", headers={"content-length": "100"}
        )

    out = await drive_asgi(
        _facade(node), f"/api/v1/forge/sessions/{SID}/files/presented/{FID}", headers=OWNER
    )
    assert out.status == 200
    assert out.body == b"first"
    assert not out.completed
    assert isinstance(out.error, httpx.ReadError)


async def test_facade_embedded_keeps_a_latin1_filename() -> None:
    """Review r1: raw headers were decoded as UTF-8, which refused a Latin-1 byte."""
    out = await drive_asgi(
        _facade(_latin1_node()),
        f"/api/v1/forge/sessions/{SID}/files/download",
        query=b"path=x",
        headers=OWNER,
    )
    assert out.error is None, out.error
    assert out.status == 200
    assert (b"content-disposition", b'attachment; filename="caf\xe9.bin"') in out.raw_headers


def _latin1_node() -> FastAPI:
    node = FastAPI()

    @node.get("/api/v1/forge/sessions/{sid}")
    async def session_row(sid: str):
        return {"id": sid, "name": "s", "owner_id": "dev-user", "tenant_id": "tenant-a"}

    @node.get("/api/v1/forge/sessions/{sid}/files/download")
    async def download(sid: str, path: str):
        # Starlette writes header values as Latin-1: this is the byte 0xE9 on the wire.
        return StreamingResponse(
            iter([b"bin"]),
            media_type="application/octet-stream",
            headers={"content-disposition": 'attachment; filename="caf\xe9.bin"'},
        )

    return node


@pytest.mark.parametrize(("read_timeout", "answered"), [(0.4, False), (2.0, True)])
async def test_facade_remote_upload_waits_the_configured_gap(
    monkeypatch, read_timeout, answered
) -> None:
    """Review r1: a remote node's upload answer had the 30 s default, not the file gap."""
    answer = SlowBody(
        chunks=[b'{"entries": []}'],
        stall_before_headers=1.2,
        headers={"content-type": "application/json"},
    )
    async with slow_server(answer) as server:
        remote = _remote_owner(monkeypatch, server.port)
        facade = _facade(None, instance=remote, read_timeout=read_timeout)
        transport = httpx.ASGITransport(app=facade, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://guild") as client:
            response = await client.put(
                f"/api/v1/forge/sessions/{SID}/files/upload",
                params={"path": "a.txt"},
                content=b"synthetic",
                headers=OWNER,
            )
    assert (response.status_code == 200) is answered, response.text


# ----------------------------------------------------------------------- the helpers


def test_the_gateway_reads_the_shared_session_file_stream_key(tmp_path, monkeypatch) -> None:
    """One ``session_file_stream`` key in the platform config times every hop.

    Review r2: NIUU_CONFIG is set here only after ``niuu.config`` was imported (at
    the top of this module), as the CLI's ``--config``/``--home`` set it. The settings
    used to fix their file at import, so in mini mode the gateway read another file
    (or none) and kept the 60 s default while Forge used the configured value."""
    import niuu.config

    assert niuu.config.NiuuSettings is NiuuSettings  # imported before NIUU_CONFIG is set
    config = tmp_path / "config.yaml"
    config.write_text(
        "session_file_stream:\n"
        "  connect_timeout_seconds: 7\n"
        "  read_timeout_seconds: 95\n"
        "host:\n"
        "  cors_origins: [https://forge.example]\n"
    )
    monkeypatch.setenv("NIUU_CONFIG", str(config))
    from volundr.config import Settings

    settings = NiuuSettings()
    niuu = settings.session_file_stream
    forge = Settings().session_file_stream
    assert (niuu.connect_timeout_seconds, niuu.read_timeout_seconds) == (7, 95)
    assert (forge.connect_timeout_seconds, forge.read_timeout_seconds) == (7, 95)
    # The other sections of the same file arrive the same way.
    assert settings.host.cors_origins == ["https://forge.example"]


async def test_open_stream_closes_the_client_when_the_request_cannot_be_built() -> None:
    from niuu.adapters.inbound import session_file_stream

    client = httpx.AsyncClient()
    with pytest.raises(httpx.InvalidURL):
        await open_stream(client, "GET", "http://[::1/x")
    assert client.is_closed
    assert not session_file_stream._CLOSING  # the held close finished and let go


def _slow_closing_upstream(released: asyncio.Event) -> httpx.Response:
    class SlowClose(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b""

        async def aclose(self) -> None:
            await asyncio.sleep(0.2)
            released.set()

    return httpx.Response(200, stream=SlowClose())


async def test_close_stream_finishes_inside_a_cancelled_scope() -> None:
    """Review r1: the server's disconnect handling cancels the relay's scope mid-close;
    the client is still closed before the scope exits."""
    import anyio

    released = asyncio.Event()
    client = httpx.AsyncClient()
    async with anyio.create_task_group() as group:
        group.start_soon(close_stream, _slow_closing_upstream(released), client)
        await asyncio.sleep(0.05)
        group.cancel_scope.cancel()
    assert released.is_set()
    assert client.is_closed


async def test_close_stream_finishes_when_its_task_is_cancelled() -> None:
    """A task cancelled outright (a server shutting down) still closes the client."""
    released = asyncio.Event()
    client = httpx.AsyncClient()
    task = asyncio.create_task(close_stream(_slow_closing_upstream(released), client))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(released.wait(), timeout=2)
    for _ in range(50):
        if client.is_closed:
            break
        await asyncio.sleep(0.01)
    assert client.is_closed


async def test_relay_stream_closes_both_when_the_response_cannot_be_built() -> None:
    """Review r1: building the response could fail after the upstream was open."""
    closed: list[bool] = []

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b""

        async def aclose(self) -> None:
            closed.append(True)

    upstream = httpx.Response(200, headers={"x": "ascii"}, stream=Stream())
    client = httpx.AsyncClient()
    with pytest.raises(UnicodeEncodeError):
        # Our own value cannot be sent in the upstream's (ASCII) header encoding.
        await relay_stream(upstream, client, label="t", headers={"x-own": "\u2603"})
    assert closed == [True]
    assert client.is_closed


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
