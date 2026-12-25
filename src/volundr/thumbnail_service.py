"""The thumbnail renderer as a service of its own (``uvicorn volundr.thumbnail_service:app``).

Attachments are untrusted, and in Kubernetes Chromium's own sandbox cannot start (the
runtime's default seccomp profile refuses user namespaces). So the Helm chart runs the
renderer in a pod that holds nothing worth taking: no secrets, no service account token
and no outbound network. Forge sends it one file at a time through
:class:`volundr.adapters.outbound.http_thumbnails.HttpThumbnailRenderer`.

``POST /render/{kind}`` takes the file as its body and the limits of the render as query
parameters (:class:`RenderLimits`), and answers the thumbnail, or 422 with the reason
there is none. It has no authentication: only Forge's pods may reach it (NetworkPolicy).
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from niuu.domain.notifications import AttachmentKind
from volundr.adapters.outbound.subprocess_thumbnails import SubprocessThumbnailRenderer
from volundr.config import DEFAULT_THUMBNAIL_RENDERER_KWARGS, NotificationThumbnailsConfig
from volundr.domain.notifications import ThumbnailRenderError

WORK_DIR_ENV = "THUMBNAIL_WORK_DIR"
SANDBOX_ENV = "THUMBNAIL_CHROMIUM_SANDBOX"


class RenderLimits(BaseModel):
    """What shapes one render; Forge's ``notifications.attachments.thumbnails`` fields."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    timeout_seconds: float
    startup_timeout_seconds: float
    max_edge: int
    max_bytes: int
    viewport_width: int
    viewport_height: int
    jpeg_quality: int
    min_jpeg_quality: int
    jpeg_quality_step: int


def _default_limits() -> RenderLimits:
    config = NotificationThumbnailsConfig()
    return RenderLimits(
        timeout_seconds=config.render_timeout_seconds,
        **{
            name: getattr(config, name)
            for name in RenderLimits.model_fields
            if name != "timeout_seconds"
        },
    )


@lru_cache(maxsize=4)
def _renderer(limits: RenderLimits) -> SubprocessThumbnailRenderer:
    kwargs = {
        **DEFAULT_THUMBNAIL_RENDERER_KWARGS,
        "work_dir": os.environ.get(WORK_DIR_ENV) or DEFAULT_THUMBNAIL_RENDERER_KWARGS["work_dir"],
        "chromium_sandbox": os.environ.get(SANDBOX_ENV, "true").lower() != "false",
    }
    return SubprocessThumbnailRenderer(**limits.model_dump(), **kwargs)


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    app.state.renderer = _renderer(_default_limits())
    await app.state.renderer.warm_up()
    yield


app = FastAPI(title="Niuu thumbnail renderer", lifespan=_lifespan, openapi_url=None)


@app.get("/health")
async def health(request: Request) -> dict[str, object]:
    return request.app.state.renderer.describe()


@app.post("/render/{kind}")
async def render(
    kind: AttachmentKind, limits: Annotated[RenderLimits, Query()], request: Request
) -> Response:
    with tempfile.TemporaryDirectory(prefix="thumbnail-source-") as directory:
        source = Path(directory) / "source"
        with source.open("wb") as file:
            async for chunk in request.stream():
                file.write(chunk)
        try:
            thumb = await _renderer(limits).render(kind, source)
        except ThumbnailRenderError as exc:
            return JSONResponse(
                {"reason": str(exc), "outcome": exc.outcome.value, "code": exc.reason_code},
                status_code=422,
            )
    return Response(
        thumb.content,
        media_type=thumb.mime,
        headers={"x-thumbnail-width": str(thumb.width), "x-thumbnail-height": str(thumb.height)},
    )
