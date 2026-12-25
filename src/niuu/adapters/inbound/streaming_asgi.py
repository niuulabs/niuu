"""An in-process ASGI transport for httpx that streams the response.

``httpx.ASGITransport`` collects the app's whole response body before it returns, so a
facade that proxies a large file to the embedded Forge holds the entire file in memory.
This transport hands each chunk over as the app sends it, one at a time (the app waits
while the caller is behind), and ends the app's run when the response is closed.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Any

import httpx
from starlette.types import ASGIApp, Message

_DONE = object()


class StreamingASGITransport(httpx.AsyncBaseTransport):
    """Run ``app`` in this process and stream its response."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": request.method,
            "headers": [(k.lower(), v) for k, v in request.headers.raw],
            "scheme": request.url.scheme,
            "path": request.url.path,
            "raw_path": request.url.raw_path.split(b"?")[0],
            "query_string": request.url.query,
            "server": (request.url.host, request.url.port),
            "client": ("127.0.0.1", 0),
            "root_path": "",
        }
        body = request.stream.__aiter__()  # type: ignore[union-attr]
        request_done = False
        response_done = asyncio.Event()
        queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=1)

        async def receive() -> Message:
            nonlocal request_done
            if request_done:
                await response_done.wait()
                return {"type": "http.disconnect"}
            try:
                chunk = await body.__anext__()
            except StopAsyncIteration:
                request_done = True
                return {"type": "http.request", "body": b"", "more_body": False}
            return {"type": "http.request", "body": chunk, "more_body": True}

        async def send(message: Message) -> None:
            if message["type"] in ("http.response.start", "http.response.body"):
                await queue.put(message)

        async def run() -> None:
            try:
                try:
                    await self._app(scope, receive, send)
                except Exception as exc:  # handed to the caller, who is waiting on the queue
                    await queue.put(exc)
                # Never reached when the response was closed early (the run is cancelled):
                # nobody is reading, and a full queue would hold the cancellation up.
                await queue.put(_DONE)
            finally:
                response_done.set()

        task = asyncio.create_task(run())

        async def close() -> None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

        first = await queue.get()
        if isinstance(first, Exception):
            await close()
            raise first
        if first is _DONE or first["type"] != "http.response.start":
            await close()
            raise RuntimeError("the ASGI app answered without starting a response")

        class _Stream(httpx.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                while True:
                    item = await queue.get()
                    if item is _DONE:
                        return
                    if isinstance(item, Exception):
                        raise item
                    if chunk := item.get("body", b""):
                        yield chunk

            async def aclose(self) -> None:
                await close()

        return httpx.Response(
            status_code=first["status"],
            headers=first.get("headers", []),
            stream=_Stream(),
        )
