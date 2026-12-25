"""Streaming a session's file answer through a proxy hop (LEX-3349).

A presented file or a download can be tens of megabytes, and a session on a lossy
link sends it at a few tens of KB/s. A proxy that read the whole body before
answering turned the next hop's wait for headers into a whole-file time limit (a
30 s read timeout became "nothing over ~0.7 MB arrives"). Every hop therefore
streams: the caller gets the first bytes as they arrive and no hop holds the file.

* :class:`UpstreamStreamResponse` relays an httpx response opened with
  ``stream=True``. It always closes that response and its client, whether the
  body finished, failed or the caller went away. A transfer that breaks after the
  answer started logs one warning naming it and is re-raised, so the server logs
  the error and aborts the connection: the caller sees a truncated transfer,
  never a short 200.
* :class:`EmbeddedPassthroughResponse` runs a same-process ASGI app with the
  caller's own ``receive``/``send`` (no copy in memory), with an optional hook
  that adjusts the answer's headers.
* :func:`stream_timeout` is the httpx timeout for a streamed body: a connect
  limit and a limit on the gap between chunks, no total.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping
from typing import Any

import anyio
import httpx
from httpx._decoders import SUPPORTED_DECODERS  # what .content is decoded with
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


def body_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """``content-length`` and ``content-encoding`` of a raw-relayed body, as sent."""
    return {
        name: value
        for name in ("content-length", "content-encoding")
        if (value := headers.get(name))
    }


def _connection_tokens(headers: Mapping[str, str]) -> set[str]:
    """The header names a ``Connection`` header declares hop-by-hop (RFC 9110 7.6.1)."""
    value = headers.get("connection") or ""
    return {token.strip().lower() for token in value.split(",") if token.strip()}


def end_to_end_headers(upstream: httpx.Response) -> dict[str, str]:
    """Every header of *upstream* except the hop-by-hop ones, fixed or named by
    ``Connection``."""
    dropped = HOP_BY_HOP_HEADERS | _connection_tokens(upstream.headers)
    return {name: value for name, value in upstream.headers.items() if name.lower() not in dropped}


def decoded_body_headers(upstream: httpx.Response) -> dict[str, str]:
    """The end-to-end headers of a body httpx already read (``.content``).

    ``content-length`` described the bytes on the wire and goes (the response sets its
    own). ``content-encoding`` goes only when httpx decoded every coding it lists; a
    coding httpx cannot decode (br, zstd without their packages) is passed through
    as received, so it keeps its label."""
    codings = upstream.headers.get_list("content-encoding", split_commas=True)
    decoded = all(coding.strip().lower() in SUPPORTED_DECODERS for coding in codings)
    dropped = {"content-length", "content-encoding"} if decoded else {"content-length"}
    return {
        name: value
        for name, value in end_to_end_headers(upstream).items()
        if name.lower() not in dropped
    }


async def open_stream(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    **request_kwargs: Any,
) -> httpx.Response:
    """Build and send a request with ``stream=True``.

    *client* is closed if either step fails (an invalid URL included), so the caller
    owns it only once a response came back."""
    try:
        outgoing = client.build_request(method, url, **request_kwargs)
        return await client.send(outgoing, stream=True)
    except BaseException:
        await _finish_closing(client.aclose())
        raise


#: Close tasks still running after their caller was cancelled (held so none is
#: collected half-way).
_CLOSING: set[asyncio.Task[None]] = set()


async def _close_both(upstream: httpx.Response, client: httpx.AsyncClient) -> None:
    try:
        await upstream.aclose()
    finally:
        await client.aclose()


async def _finish_closing(close: Coroutine[Any, Any, None]) -> None:
    """Run *close* so that no cancellation stops it half-way (review r1).

    An anyio cancel scope (the server's disconnect handling) waits for it; a task
    cancelled outright (a server shutting down) leaves it to finish in its own task,
    held in ``_CLOSING`` until done."""
    closing = asyncio.ensure_future(close)
    _CLOSING.add(closing)
    closing.add_done_callback(_CLOSING.discard)
    with anyio.CancelScope(shield=True):
        await asyncio.shield(closing)


async def close_stream(upstream: httpx.Response, client: httpx.AsyncClient) -> None:
    """Close *upstream* and then *client*, the client even if the first close fails,
    and never stopped half-way by a cancellation."""
    await _finish_closing(_close_both(upstream, client))


async def read_and_close(upstream: httpx.Response, client: httpx.AsyncClient) -> None:
    """Read a (small) error answer whole, then close both."""
    try:
        await upstream.aread()
    finally:
        await close_stream(upstream, client)


async def relay_stream(
    upstream: httpx.Response,
    client: httpx.AsyncClient,
    **kwargs: Any,
) -> UpstreamStreamResponse:
    """An :class:`UpstreamStreamResponse` of *upstream*; both are closed if building
    it fails, since nothing else would."""
    try:
        return UpstreamStreamResponse(upstream, client, **kwargs)
    except BaseException:
        await close_stream(upstream, client)
        raise


class UpstreamStreamResponse(StreamingResponse):
    """Relay an httpx response opened with ``stream=True``, closing it in every case.

    *label* names the transfer in the warning logged when it breaks midway (the server
    then logs the re-raised error with its traceback and aborts the connection).
    Header values are sent as the upstream's bytes; build it with :func:`relay_stream`.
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
        )
        given = dict(headers or {})
        if media_type is not None and not any(n.lower() == "content-type" for n in given):
            given["content-type"] = media_type
        # Encoded back with the encoding httpx decoded the upstream's headers with, so
        # a value taken from them (a non-ASCII filename in content-disposition) goes on
        # byte for byte, never re-encoded nor refused.
        encoding = upstream.headers.encoding
        self.raw_headers = [
            (name.lower().encode("latin-1"), value.encode(encoding))
            for name, value in given.items()
        ]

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
                self._label.replace("\n", "\\n").replace("\r", "\\r"),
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
