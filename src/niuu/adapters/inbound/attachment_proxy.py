"""Streaming a node's notification attachment through the Guild facade (LEX-3057).

An attachment may be 50 MiB, and the app seeks in PDFs and media with ``Range``. The
facade therefore never holds the file: it streams the node's answer back as it
arrives and passes the conditional and range headers both ways, so ``206``,
``304`` and ``416`` reach the client exactly as the node answered them.

* An **embedded** node (same process) is called as an ASGI app directly, with the
  facade's own ``send``: no copy in memory, and every header the node sets.
* A **remote** node is read with an httpx stream; only the headers below come back.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from typing import Any

import httpx
from fastapi import HTTPException, status
from starlette.responses import Response, StreamingResponse
from starlette.types import ASGIApp

from niuu.adapters.inbound.session_file_stream import EmbeddedPassthroughResponse

#: Request headers forwarded to the node beside the identity headers.
FORWARDED_REQUEST_HEADERS = ("range", "if-range", "if-none-match")

#: Response headers a remote node's answer keeps.
PASSED_RESPONSE_HEADERS = (
    "content-type",
    "content-length",
    "content-range",
    "accept-ranges",
    "content-encoding",
    "cache-control",
    "etag",
    "last-modified",
    "content-disposition",
    "x-content-type-options",
    "content-security-policy",
)

#: A node's answers that are the file (or the client's own cache) rather than an error.
_STREAMED_STATUSES = frozenset({200, 206, 304, 416})


def forwarded_request_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """The range and conditional headers of the client's request."""
    return {name: value for name in FORWARDED_REQUEST_HEADERS if (value := headers.get(name))}


class EmbeddedAttachmentResponse(EmbeddedPassthroughResponse):
    """Runs the embedded node's route with the facade's ``send``: a pure pass-through."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        path: str,
        headers: Mapping[str, str],
        client: Any = None,
    ) -> None:
        super().__init__(app, method="GET", path=path, headers=headers, client=client)


async def stream_remote_attachment(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: Mapping[str, str],
) -> Response:
    """GET ``url`` as a stream and answer with it; a node's refusal is re-raised as is.

    The upstream response and ``client`` are closed by whoever ends first: a failed
    send, a refusal, or the body generator's ``finally`` (a finished, failed or
    abandoned stream alike).
    """
    request = client.build_request("GET", url, headers=dict(headers))
    try:
        upstream = await client.send(request, stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, f"the node did not answer ({type(exc).__name__})"
        ) from exc
    except BaseException:
        await client.aclose()
        raise
    if upstream.status_code not in _STREAMED_STATUSES:
        try:
            await upstream.aread()
        finally:
            await upstream.aclose()
            await client.aclose()
        raise HTTPException(upstream.status_code, _detail(upstream))
    passed = {
        name: value for name in PASSED_RESPONSE_HEADERS if (value := upstream.headers.get(name))
    }
    return StreamingResponse(
        _body(upstream, client), status_code=upstream.status_code, headers=passed
    )


async def _body(upstream: httpx.Response, client: httpx.AsyncClient) -> AsyncIterator[bytes]:
    try:
        async for chunk in upstream.aiter_raw():
            yield chunk
    finally:
        try:
            await upstream.aclose()
        finally:
            await client.aclose()


def _detail(response: httpx.Response) -> Any:
    try:
        payload = response.json()
    except ValueError:
        return response.text[:1000] or f"HTTP {response.status_code}"
    if isinstance(payload, dict) and "detail" in payload:
        return payload["detail"]
    return payload
