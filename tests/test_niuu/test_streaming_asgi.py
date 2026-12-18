"""The streaming in-process transport hands a response over as the app sends it."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse

from niuu.adapters.inbound.streaming_asgi import StreamingASGITransport


def _app(state: dict) -> FastAPI:
    app = FastAPI()

    @app.get("/big")
    async def big() -> StreamingResponse:
        async def body():
            try:
                for i in range(1000):
                    state["sent"] = i + 1
                    yield b"x" * 1024
            finally:
                state["finished"] = True

        return StreamingResponse(body(), media_type="application/octet-stream")

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("app failed")

    return app


async def test_the_body_arrives_chunk_by_chunk_with_the_app_held_back() -> None:
    state: dict = {}
    transport = StreamingASGITransport(_app(state))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        async with client.stream("GET", "/big") as response:
            iterator = response.aiter_bytes()
            first = await anext(iterator)
            assert first
            await asyncio.sleep(0.05)
            # The app waits for the reader: it has not run to the end into a buffer.
            assert state["sent"] < 1000
        # Closing the response ends the app's run: it sends nothing more.
        stopped_at = state["sent"]
        await asyncio.sleep(0.05)
        assert state["sent"] == stopped_at


async def test_the_whole_body_is_delivered_when_read_to_the_end() -> None:
    state: dict = {}
    transport = StreamingASGITransport(_app(state))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        response = await client.get("/big")
    assert len(response.content) == 1000 * 1024
    assert state["sent"] == 1000


async def test_an_app_error_before_the_response_reaches_the_caller() -> None:
    transport = StreamingASGITransport(_app({}))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        with pytest.raises(RuntimeError, match="app failed"):
            await client.get("/boom")
