"""Streaming a session's file answer through a proxy hop (LEX-3349).

A presented file or a download can be tens of megabytes, and a session on a lossy
link sends it at a few tens of KB/s. A proxy that read the whole body before
answering turned the next hop's wait for headers into a whole-file time limit (a
30 s read timeout became "nothing over ~0.7 MB arrives"). Every hop therefore
streams: the caller gets the first bytes as they arrive and no hop holds the file.

* :class:`UpstreamStreamResponse` relays an httpx response opened with
  ``stream=True``. It always closes that response and its client, whether the
  body finished, failed or the caller went away. A transfer that breaks after the
  answer started is logged once and re-raised, so the server aborts the
  connection: the caller sees a truncated transfer, never a short 200.
* :class:`EmbeddedPassthroughResponse` runs a same-process ASGI app with the
  caller's own ``receive``/``send`` (no copy in memory), with an optional hook
  that adjusts the answer's headers.
* :func:`stream_timeout` is the httpx timeout for a streamed body: a connect
  limit and a limit on the gap between chunks, no total.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable, Mapping
from typing import Any

import httpx
from starlette.responses import Response, StreamingResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger(__name__)

#: Connection-level headers that describe one hop and never pass to the next.
HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)

#: Asking the next hop for the body as stored, so ``content-length`` describes the
#: bytes relayed (no hop re-encodes a file it only passes on).
IDENTITY_ENCODING = {"accept-encoding": "identity"}


def stream_timeout(*, connect_seconds: float, read_seconds: float) -> httpx.Timeout:
    """Connect within *connect_seconds*; then at most *read_seconds* between chunks.

    httpx has no total limit: a slow body that keeps arriving is never cut off.
    Writes (an upload's body) get the same gap limit as reads, the pool the connect
    limit."""
    return httpx.Timeout(
        connect=connect_seconds, read=read_seconds, write=read_seconds, pool=connect_seconds
    )


def body_headers(upstream: httpx.Response) -> dict[str, str]:
    """``content-length`` and ``content-encoding`` of a raw-relayed body, as sent."""
    return {
        name: value
        for name in ("content-length", "content-encoding")
        if (value := upstream.headers.get(name))
    }


def end_to_end_headers(upstream: httpx.Response) -> dict[str, str]:
    """Every header of *upstream* except the hop-by-hop ones."""
    return {
        name: value
        for name, value in upstream.headers.items()
        if name.lower() not in HOP_BY_HOP_HEADERS
    }


async def open_stream(client: httpx.AsyncClient, request: httpx.Request) -> httpx.Response:
    """Send *request* with ``stream=True``; *client* is closed if that fails."""
    try:
        return await client.send(request, stream=True)
    except BaseException:
        await client.aclose()
        raise


async def close_stream(upstream: httpx.Response, client: httpx.AsyncClient) -> None:
    """Close *upstream* and then *client*, the client even if the first close fails."""
    try:
        await upstream.aclose()
    finally:
        await client.aclose()


async def read_and_close(upstream: httpx.Response, client: httpx.AsyncClient) -> None:
    """Read a (small) error answer whole, then close both."""
    try:
        await upstream.aread()
    finally:
        await close_stream(upstream, client)


class UpstreamStreamResponse(StreamingResponse):
    """Relay an httpx response opened with ``stream=True``, closing it in every case.

    *label* names the transfer in the one warning logged when it breaks midway.
    """

    def __init__(
        self,
        upstream: httpx.Response,
        client: httpx.AsyncClient,
        *,
        label: str,
        headers: Mapping[str, str] | None = None,
        media_type: str | None = None,
        status_code: int | None = None,
    ) -> None:
        self._upstream = upstream
        self._client = client
        self._label = label
        super().__init__(
            self._relay(),
            status_code=upstream.status_code if status_code is None else status_code,
            headers=headers,
            media_type=media_type,
        )

    async def _relay(self) -> AsyncIterator[bytes]:
        relayed = 0
        try:
            async for chunk in self._upstream.aiter_raw():
                relayed += len(chunk)
                yield chunk
        except httpx.HTTPError as exc:
            expected = self._upstream.headers.get("content-length", "unknown")
            logger.warning(
                "Streamed %s broke after %d of %s bytes: %s; the caller sees a truncated transfer",
                self._label,
                relayed,
                expected,
                type(exc).__name__,
            )
            raise

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await close_stream(self._upstream, self._client)


StartHook = Callable[[int, list[tuple[bytes, bytes]]], list[tuple[bytes, bytes]]]


class EmbeddedPassthroughResponse(Response):
    """Run a same-process ASGI app's route with the caller's ``receive``/``send``.

    Nothing is copied into memory and the caller's disconnect reaches the app.
    *on_start* may replace the answer's headers: it gets the status and the raw
    header list and returns the list to send.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        method: str,
        path: str,
        query_string: bytes = b"",
        headers: Mapping[str, str],
        client: Any = None,
        on_start: StartHook | None = None,
    ) -> None:
        # Response.__init__ is not called: this response writes nothing of its own.
        self._app = app
        self._on_start = on_start
        self._scope: Scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "server": ("embedded.local", 80),
            "client": client,
            "root_path": "",
            "path": path,
            "raw_path": path.encode(),
            "query_string": query_string,
            "headers": [(b"host", b"embedded.local")]
            + [(name.lower().encode(), value.encode()) for name, value in headers.items()],
            "extensions": {},
        }
        self.background = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        on_start = self._on_start
        if on_start is None:
            await self._app(self._scope, receive, send)
            return

        async def adjusted(message: Message) -> None:
            if message["type"] == "http.response.start":
                message = {
                    **message,
                    "headers": on_start(message["status"], list(message.get("headers", []))),
                }
            await send(message)

        await self._app(self._scope, receive, adjusted)
