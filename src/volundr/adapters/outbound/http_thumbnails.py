"""Attachment thumbnails rendered by the renderer service (:mod:`volundr.thumbnail_service`).

Forge's own process never opens the untrusted bytes: it sends them to a pod without
secrets or outbound network and gets an image back. The answer comes from the side that
handled untrusted input, so its size, type and dimensions are checked here too.

A renderer that cannot be reached raises the transport's own error: the worker keeps the
claim and tries again after its lease, so a restarting renderer costs a delay, not the
thumbnail.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx

from niuu.domain.notifications import AttachmentKind
from volundr.domain.notification_ports import AttachmentThumbnailRenderer
from volundr.domain.notifications import (
    RenderedThumbnail,
    ThumbnailOutcome,
    ThumbnailRenderError,
)

logger = logging.getLogger(__name__)

THUMBNAIL_MIMES = frozenset({"image/jpeg", "image/png"})
UPLOAD_CHUNK_BYTES = 256 * 1024
#: Longest refusal read back; the reason itself is one line.
MAX_REFUSAL_BYTES = 64 * 1024


class HttpThumbnailRenderer(AttachmentThumbnailRenderer):
    """Renders through ``url``; the other settings travel with each request."""

    def __init__(
        self,
        *,
        url: str,
        timeout_seconds: float,
        startup_timeout_seconds: float,
        max_edge: int,
        max_bytes: int,
        viewport_width: int,
        viewport_height: int,
        jpeg_quality: int,
        min_jpeg_quality: int,
        jpeg_quality_step: int,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not url:
            raise ValueError("notifications.attachments.thumbnails.kwargs.url must be set")
        self._url = url.rstrip("/")
        self._budget = startup_timeout_seconds + timeout_seconds
        self._max_edge = max(max_edge, viewport_width, viewport_height)
        self._max_bytes = max_bytes
        self._transport = transport
        self._limits: dict[str, Any] = {
            "timeout_seconds": timeout_seconds,
            "startup_timeout_seconds": startup_timeout_seconds,
            "max_edge": max_edge,
            "max_bytes": max_bytes,
            "viewport_width": viewport_width,
            "viewport_height": viewport_height,
            "jpeg_quality": jpeg_quality,
            "min_jpeg_quality": min_jpeg_quality,
            "jpeg_quality_step": jpeg_quality_step,
        }
        self._reachable: bool | None = None
        self._tools: dict[str, object] = {}

    def describe(self) -> dict[str, object]:
        return {**self._tools, "url": self._url, "reachable": self._reachable}

    async def warm_up(self) -> None:
        """Ask the service what it can render with; it warms itself up at its own start."""
        try:
            async with self._client() as client:
                response = await client.get("/health")
                response.raise_for_status()
                self._tools = dict(response.json())
        except (httpx.HTTPError, ValueError) as exc:
            self._reachable = False
            logger.error("The thumbnail renderer at %s does not answer: %s", self._url, exc)
            return
        self._reachable = True

    async def render(self, kind: AttachmentKind, source: Path) -> RenderedThumbnail:
        try:
            async with asyncio.timeout(self._budget):
                thumb = await self._request(kind, source)
        except TimeoutError:
            raise ThumbnailRenderError(
                f"the {kind.value} thumbnail took longer than startup_timeout_seconds + "
                f"render_timeout_seconds={self._budget:g}",
                outcome=ThumbnailOutcome.FAILED,
                reason_code="timed_out",
            ) from None
        except httpx.TransportError:
            self._reachable = False
            raise
        if not self._reachable:
            await self.warm_up()
        return thumb

    def _client(self) -> httpx.AsyncClient:
        # No proxy settings from the environment: this is a call inside the cluster.
        return httpx.AsyncClient(
            base_url=self._url, timeout=self._budget, transport=self._transport, trust_env=False
        )

    async def _request(self, kind: AttachmentKind, source: Path) -> RenderedThumbnail:
        async with (
            self._client() as client,
            client.stream(
                "POST", f"/render/{kind.value}", params=self._limits, content=_chunks(source)
            ) as response,
        ):
            refused = response.status_code == 422
            if not refused:
                response.raise_for_status()
            body = await self._read(kind, response, MAX_REFUSAL_BYTES if refused else None)
        if refused:
            raise _refusal(kind, body)
        return self._thumbnail(kind, response.headers, body)

    async def _read(
        self, kind: AttachmentKind, response: httpx.Response, limit: int | None
    ) -> bytes:
        limit = self._max_bytes if limit is None else limit
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body += chunk
            if len(body) > limit:
                raise _bad_answer(kind, f"more than {limit} bytes")
        return bytes(body)

    def _thumbnail(
        self, kind: AttachmentKind, headers: httpx.Headers, content: bytes
    ) -> RenderedThumbnail:
        mime = headers.get("content-type", "")
        if mime not in THUMBNAIL_MIMES:
            raise _bad_answer(kind, f"content type {mime[:80]!r}")
        try:
            width = int(headers["x-thumbnail-width"])
            height = int(headers["x-thumbnail-height"])
        except (KeyError, ValueError):
            raise _bad_answer(kind, "no width and height") from None
        if not (0 < width <= self._max_edge and 0 < height <= self._max_edge):
            raise _bad_answer(kind, f"{width}x{height} pixels")
        return RenderedThumbnail(mime=mime, width=width, height=height, content=content)


async def _chunks(source: Path) -> AsyncIterator[bytes]:
    with source.open("rb") as file:
        while chunk := await asyncio.to_thread(file.read, UPLOAD_CHUNK_BYTES):
            yield chunk


def _refusal(kind: AttachmentKind, body: bytes) -> ThumbnailRenderError:
    try:
        answer = json.loads(body)
        return ThumbnailRenderError(
            str(answer["reason"]),
            outcome=ThumbnailOutcome(answer["outcome"]),
            reason_code=str(answer["code"]),
        )
    except (ValueError, KeyError, TypeError):
        return _bad_answer(kind, f"an unreadable refusal: {body[:200]!r}")


def _bad_answer(kind: AttachmentKind, what: str) -> ThumbnailRenderError:
    return ThumbnailRenderError(
        f"the {kind.value} renderer service answered with {what}",
        outcome=ThumbnailOutcome.FAILED,
        reason_code="render_failed",
    )
