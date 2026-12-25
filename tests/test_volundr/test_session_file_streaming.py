"""LEX-3349: Forge streams a live session's presented files and downloads.

A session on a lossy link sends a file at a few tens of KB/s. Forge used to read the
whole body before answering, so the caller's own wait for headers became a whole-file
time limit (a 1.3 MB file at 25 KB/s never arrived). These tests dial a real slow
socket: httpx enforces its timeouts only in the real transport.
"""

from __future__ import annotations

import asyncio
import logging
from uuid import uuid4

import pytest
from fastapi import FastAPI

from tests.conftest import (
    InMemorySessionRepository,
    MockPodManager,
    make_session_participant_service,
)
from tests.support.slow_http import (
    SlowBody,
    asgi_server,
    drive_asgi,
    refusing_port,
    slow_server,
    synthetic_chunks,
)
from volundr.adapters.inbound.rest import create_router
from volundr.config import LocalMountsConfig
from volundr.domain.models import GitSource, Session, SessionStatus
from volundr.domain.presented_files import presented_file_path
from volundr.domain.services import SessionService

FILE_ID = "pf_" + "b" * 32
MB = 1024 * 1024


def _forge(*, read_timeout: float = 1.0, connect_timeout: float = 1.0):
    repository = InMemorySessionRepository()
    session_service = SessionService(
        repository=repository,
        pod_manager=MockPodManager(wait_for_ready_result=SessionStatus.RUNNING),
        validate_repos=False,
    )
    app = FastAPI()
    app.include_router(
        create_router(
            session_service,
            session_participant_service=make_session_participant_service(session_service),
            session_file_connect_timeout=connect_timeout,
            session_file_read_timeout=read_timeout,
        )
    )

    class _SettingsStub:
        local_mounts = LocalMountsConfig()

    app.state.settings = _SettingsStub()
    app.state.admin_settings = {}
    return app, repository


async def _live_session(repository, port: int, *, chat_path: str = "/session") -> Session:
    session = Session(
        id=uuid4(),
        name="live",
        model="test",
        source=GitSource(repo="https://example.test/repo", branch="main"),
        status=SessionStatus.RUNNING,
        chat_endpoint=f"ws://127.0.0.1:{port}{chat_path}",
        code_endpoint=f"http://127.0.0.1:{port}/",
    )
    await repository.create(session)
    return session


def _download_path(session_id) -> str:
    return f"/api/v1/forge/sessions/{session_id}/files/download"


async def test_a_slow_presented_file_streams_whole_past_the_read_timeout() -> None:
    """2 MB in 40 chunks 50 ms apart: 2 s in all, twice the 1 s read timeout.

    It arrives whole, in many chunks, and the first chunk reaches the caller while the
    session is still sending: the proxy never holds the whole body."""
    app, repository = _forge(read_timeout=1.0)
    chunks = synthetic_chunks(2 * MB, 2 * MB // 40)
    async with slow_server(SlowBody(chunks=chunks, gap=0.05)) as server:
        session = await _live_session(repository, server.port)
        first_seen_while_sending: list[bool] = []

        def on_chunk(count: int) -> None:
            if count == 1:
                first_seen_while_sending.append(not server.finished_sending.is_set())

        out = await drive_asgi(app, presented_file_path(session.id, FILE_ID), on_chunk=on_chunk)

    assert out.error is None, out.error
    assert out.status == 200
    assert out.completed
    assert out.body == b"".join(chunks)
    assert out.headers["content-length"] == str(2 * MB)
    assert out.headers["content-type"] == "application/pdf"
    assert out.headers["cache-control"] == "private, no-store"
    assert out.headers["x-content-type-options"] == "nosniff"
    assert first_seen_while_sending == [True]
    assert len(out.chunks) > 1
    assert out.chunk_times[-1] - out.chunk_times[0] > 1.0
    # Forge asks the hop for the body as stored, so content-length describes it.
    assert "accept-encoding: identity" in server.requests[0].lower()


async def test_a_slow_download_streams_with_its_disposition() -> None:
    app, repository = _forge(read_timeout=1.0)
    chunks = synthetic_chunks(MB, MB // 16)
    body = SlowBody(
        chunks=chunks,
        gap=0.05,
        headers={
            "content-type": "application/octet-stream",
            "content-disposition": 'attachment; filename="big.bin"',
        },
    )
    async with slow_server(body) as server:
        session = await _live_session(repository, server.port)
        out = await drive_asgi(app, _download_path(session.id), query=b"path=big.bin")

    assert out.error is None, out.error
    assert out.status == 200
    assert out.body == b"".join(chunks)
    assert out.headers["content-disposition"] == 'attachment; filename="big.bin"'
    assert len(out.chunks) > 1
    assert "path=big.bin" in server.requests[0]


async def test_no_answer_within_the_read_timeout_is_a_502() -> None:
    app, repository = _forge(read_timeout=0.4)
    async with slow_server(SlowBody(chunks=[b"late"], stall_before_headers=2.0)) as server:
        session = await _live_session(repository, server.port)
        out = await drive_asgi(app, presented_file_path(session.id, FILE_ID))

    assert out.status == 502
    assert b"Could not connect to session pod" in out.body


async def test_a_gap_mid_body_longer_than_the_read_timeout_truncates_loudly(caplog) -> None:
    """Headers already went out: the transfer ends without its last body message (the
    server logs the error and aborts the connection) and one warning names it; never a
    short 200."""
    app, repository = _forge(read_timeout=0.4)
    chunks = synthetic_chunks(64 * 1024, 16 * 1024)
    async with slow_server(SlowBody(chunks=chunks, stall_after=2)) as server:
        session = await _live_session(repository, server.port)
        with caplog.at_level(logging.WARNING):
            out = await drive_asgi(app, presented_file_path(session.id, FILE_ID))
        await asyncio.wait_for(server.peer_closed.wait(), timeout=2)

    assert out.status == 200
    assert out.body == b"".join(chunks[:2])
    assert not out.completed
    assert out.error is not None
    broke = [r for r in caplog.records if "broke after" in r.getMessage()]
    assert len(broke) == 1
    assert broke[0].levelno == logging.WARNING
    assert f"of {64 * 1024} bytes" in broke[0].getMessage()


@pytest.mark.parametrize("spec_version", ["2.3", "2.4"])
async def test_a_caller_that_leaves_mid_stream_closes_the_upstream(spec_version) -> None:
    app, repository = _forge(read_timeout=5.0)
    chunks = synthetic_chunks(MB, MB // 32)
    async with slow_server(SlowBody(chunks=chunks, gap=0.05)) as server:
        session = await _live_session(repository, server.port)
        out = await drive_asgi(
            app,
            presented_file_path(session.id, FILE_ID),
            disconnect_after_chunks=2,
            spec_version=spec_version,
        )
        # The session sees Forge hang up long before it would have finished sending.
        await asyncio.wait_for(server.peer_closed.wait(), timeout=2)
        assert not server.finished_sending.is_set()

    assert out.status == 200
    assert not out.completed
    assert server.chunks_sent < len(chunks)


# ------------------------------------------------------------- status mapping unchanged


async def test_unknown_session_is_404() -> None:
    app, _ = _forge()
    out = await drive_asgi(app, presented_file_path(uuid4(), FILE_ID))
    assert out.status == 404


async def test_session_pod_down_is_502() -> None:
    app, repository = _forge()
    with refusing_port() as port:
        session = await _live_session(repository, port)
        out = await drive_asgi(app, presented_file_path(session.id, FILE_ID))
        download = await drive_asgi(app, _download_path(session.id), query=b"path=x")
    assert out.status == 502
    assert b"Could not connect to session pod" in out.body
    assert download.status == 502


@pytest.mark.parametrize(
    "raw_disposition",
    [b'attachment; filename="caf\xe9.bin"', 'attachment; filename="café.bin"'.encode()],
)
async def test_a_non_ascii_filename_goes_on_byte_for_byte(raw_disposition) -> None:
    """Review r1: a Latin-1 filename made the response fail with both httpx objects
    still open (a 500); it now reaches the caller exactly as the session sent it."""
    app, repository = _forge()
    body = SlowBody(
        chunks=[b"bin"],
        headers={
            "content-type": "application/octet-stream",
            "content-disposition": raw_disposition.decode("latin-1"),
        },
    )
    async with slow_server(body) as server:
        session = await _live_session(repository, server.port)
        out = await drive_asgi(app, _download_path(session.id), query=b"path=x")
        await asyncio.wait_for(server.peer_closed.wait(), timeout=2)
    assert out.error is None, out.error
    assert out.status == 200
    assert out.body == b"bin"
    assert (b"content-disposition", raw_disposition) in out.raw_headers


async def test_the_brokers_404_for_the_file_is_forwarded() -> None:
    app, repository = _forge()
    body = SlowBody(
        chunks=[b'{"detail": "No presented file pf_x"}'],
        status=404,
        headers={"content-type": "application/json"},
    )
    async with slow_server(body) as server:
        session = await _live_session(repository, server.port)
        out = await drive_asgi(app, presented_file_path(session.id, FILE_ID))
    assert out.status == 404
    assert b"No presented file pf_x" in out.body


async def test_a_broker_error_on_a_download_is_a_502() -> None:
    app, repository = _forge()
    body = SlowBody(chunks=[b"boom"], status=500, headers={"content-type": "text/plain"})
    async with slow_server(body) as server:
        session = await _live_session(repository, server.port)
        out = await drive_asgi(app, _download_path(session.id), query=b"path=x")
    assert out.status == 502
    assert b"Failed to fetch session API: 500" in out.body


def test_the_timeouts_are_configuration() -> None:
    from volundr.config import Settings

    settings = Settings()
    assert settings.session_file_stream.connect_timeout_seconds == 10.0
    assert settings.session_file_stream.read_timeout_seconds == 60.0


# ----------------------------------------------------------------------------- uploads


@pytest.mark.parametrize(("read_timeout", "expected"), [(0.4, 502), (4.0, 200)])
async def test_an_upload_waits_for_the_answer_as_long_as_the_read_timeout(
    read_timeout, expected
) -> None:
    """The session gateway answers an upload only once the whole body reached the
    session, so the wait for that answer is the configured read timeout, not 30 s."""
    from fastapi.testclient import TestClient

    app, repository = _forge(read_timeout=read_timeout)
    answer = SlowBody(
        chunks=[b'{"entries": []}'],
        stall_before_headers=1.2,
        headers={"content-type": "application/json"},
    )
    async with slow_server(answer) as server:
        session = await _live_session(repository, server.port)
        url = f"/api/v1/forge/sessions/{session.id}/files/upload"
        response = await asyncio.to_thread(
            TestClient(app).put, url, params={"path": "a.txt"}, content=b"synthetic"
        )
    assert response.status_code == expected, response.text


# ------------------------------------------------------------- every hop, end to end


async def test_a_gap_past_the_gateways_old_limit_crosses_every_hop(tmp_path, monkeypatch):
    """Review r1 (High), end to end over real sockets: Guild facade (remote node) ->
    Forge -> session gateway -> a broker that pauses between chunks.

    Scaled down: the gateway's short limit (30 s live) is 0.4 s, and every hop's
    ``session_file_stream.read_timeout_seconds`` (60 s live) is 1.5 s. A 0.8 s pause is
    past the first and inside the second, the case that failed at the gateway at
    30.22 s in review: the file now arrives whole through all three hops."""
    from unittest.mock import AsyncMock

    import niuu.adapters.inbound.rest_volundr as rest_volundr
    import niuu.session_proxy as session_proxy
    from identity.adapters.identity import AllowAllIdentityAdapter
    from niuu.adapters.inbound.rest_volundr import create_volundr_router
    from niuu.config import SessionFileStreamConfig
    from niuu.session_proxy import SkuldPortRegistry, register_session_proxy_routes
    from tests.support.guild_instances import StubInstanceService, make_instance

    monkeypatch.setattr(session_proxy, "PROXY_READ_TIMEOUT_SECONDS", 0.4)
    gap_limit = 1.5
    chunks = synthetic_chunks(6 * 1024, 1024)

    async def allow(*_args) -> bool:
        return True

    async with slow_server(SlowBody(chunks=chunks, gap=0.8)) as broker:
        registry = SkuldPortRegistry(state_file=tmp_path / "forge-state.json", dev_identity=True)
        registry.set_ownership_guard(allow)
        registry.register("sess", broker.port)
        gateway = FastAPI()
        register_session_proxy_routes(
            gateway,
            registry,
            session_file_stream=SessionFileStreamConfig(
                connect_timeout_seconds=1.0, read_timeout_seconds=gap_limit
            ),
        )
        forge, repository = _forge(read_timeout=gap_limit)
        async with asgi_server(gateway) as gateway_port, asgi_server(forge) as forge_port:
            session = await _live_session(repository, gateway_port, chat_path="/s/sess/session")
            node = make_instance("node", base_url=f"http://127.0.0.1:{forge_port}", is_default=True)

            async def owner(*_args, **_kwargs):
                return node, {}

            monkeypatch.setattr(rest_volundr, "_find_session_owner_anywhere", owner)
            facade = FastAPI()
            facade.state.identity = AllowAllIdentityAdapter(user_repository=AsyncMock())
            facade.include_router(
                create_volundr_router(
                    StubInstanceService([node]),
                    session_file_connect_timeout_seconds=1.0,
                    session_file_read_timeout_seconds=gap_limit,
                )
            )
            started = asyncio.get_running_loop().time()
            out = await drive_asgi(
                facade,
                presented_file_path(session.id, FILE_ID),
                headers={"x-auth-user-id": "dev-user", "x-auth-tenant": "tenant-a"},
            )
            elapsed = asyncio.get_running_loop().time() - started

    assert out.error is None, out.error
    assert out.status == 200
    assert out.completed
    assert out.body == b"".join(chunks)
    assert out.headers["content-length"] == str(len(b"".join(chunks)))
    # Five pauses of 0.8 s: far past the short limit, never one gap past the long one.
    assert elapsed > 5 * 0.8
    assert f"/s/sess/api/files/presented/{FILE_ID}" not in broker.requests[0]
    assert f"/api/files/presented/{FILE_ID}" in broker.requests[0]
