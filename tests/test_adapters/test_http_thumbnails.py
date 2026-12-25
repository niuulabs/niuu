"""The renderer service and its client: attachments rendered outside Forge's process."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from niuu.domain.notifications import AttachmentKind
from volundr import thumbnail_service
from volundr.adapters.outbound.http_thumbnails import HttpThumbnailRenderer
from volundr.config import NotificationThumbnailsConfig
from volundr.domain.notifications import (
    RenderedThumbnail,
    ThumbnailOutcome,
    ThumbnailRenderError,
)
from volundr.notification_composition import create_thumbnail_renderer

JPEG = {"content-type": "image/jpeg", "x-thumbnail-width": "10", "x-thumbnail-height": "20"}


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "source.html"
    path.write_bytes(b"<h1>Forge</h1>" * 50_000)  # several upload chunks
    return path


def _client(transport: httpx.AsyncBaseTransport, **overrides) -> HttpThumbnailRenderer:
    renderer = create_thumbnail_renderer(
        NotificationThumbnailsConfig(
            adapter="volundr.adapters.outbound.http_thumbnails.HttpThumbnailRenderer",
            kwargs={"url": "http://renderer:8083/", "transport": transport},
            **overrides,
        )
    )
    assert isinstance(renderer, HttpThumbnailRenderer)
    return renderer


def _answers(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


class _Engine:
    """Stands in for the subprocess renderer behind the service."""

    def __init__(self, result: RenderedThumbnail | ThumbnailRenderError) -> None:
        self.result = result
        self.seen: list[tuple[AttachmentKind, bytes]] = []
        self.paths: list[Path] = []

    async def render(self, kind: AttachmentKind, source: Path) -> RenderedThumbnail:
        self.seen.append((kind, source.read_bytes()))
        self.paths.append(source)
        if isinstance(self.result, ThumbnailRenderError):
            raise self.result
        return self.result


async def test_a_file_goes_through_the_service_with_this_forges_limits(monkeypatch, source):
    engine = _Engine(RenderedThumbnail(mime="image/png", width=30, height=40, content=b"png"))
    limits = []
    monkeypatch.setattr(
        thumbnail_service, "_renderer", lambda given: limits.append(given) or engine
    )
    client = _client(
        httpx.ASGITransport(app=thumbnail_service.app), render_timeout_seconds=7, max_edge=900
    )
    client._reachable = True

    thumb = await client.render(AttachmentKind.HTML, source)

    assert (thumb.mime, thumb.width, thumb.height, thumb.content) == ("image/png", 30, 40, b"png")
    assert engine.seen == [(AttachmentKind.HTML, source.read_bytes())]
    assert (limits[0].timeout_seconds, limits[0].max_edge) == (7, 900)
    assert not engine.paths[0].exists()  # nothing of the attachment stays behind


async def test_a_refusal_keeps_its_reason_outcome_and_code(monkeypatch, source):
    refusal = ThumbnailRenderError(
        "over the limit", outcome=ThumbnailOutcome.NONE, reason_code="too_large"
    )
    monkeypatch.setattr(thumbnail_service, "_renderer", lambda _: _Engine(refusal))
    client = _client(httpx.ASGITransport(app=thumbnail_service.app))

    with pytest.raises(ThumbnailRenderError, match="over the limit") as caught:
        await client.render(AttachmentKind.HTML, source)

    assert (caught.value.outcome, caught.value.reason_code) == (ThumbnailOutcome.NONE, "too_large")


@pytest.mark.parametrize(
    ("answer", "says"),
    [
        (httpx.Response(200, headers=JPEG, content=b"x" * 2000), "more than 1024 bytes"),
        (httpx.Response(200, headers={**JPEG, "content-type": "text/html"}), "content type"),
        (httpx.Response(200, headers={"content-type": "image/png"}), "no width and height"),
        (httpx.Response(200, headers={**JPEG, "x-thumbnail-width": "99999"}), "99999x20"),
        (httpx.Response(422, content=b"nonsense"), "unreadable refusal"),
        (httpx.Response(422, json={"reason": "r", "outcome": "?", "code": "c"}), "unreadable"),
    ],
)
async def test_an_answer_that_is_not_a_thumbnail_is_refused(source, answer, says):
    client = _client(_answers(lambda _: answer), max_bytes=1024)
    with pytest.raises(ThumbnailRenderError, match=says) as caught:
        await client.render(AttachmentKind.HTML, source)
    assert caught.value.reason_code == "render_failed"


async def test_a_renderer_that_hangs_times_out(source):
    async def hang(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(60)
        raise AssertionError("unreachable")

    client = _client(
        httpx.MockTransport(hang), render_timeout_seconds=0.05, startup_timeout_seconds=0.05
    )
    with pytest.raises(ThumbnailRenderError) as caught:
        await client.render(AttachmentKind.HTML, source)
    assert caught.value.reason_code == "timed_out"


async def test_an_unreachable_renderer_is_retried_later_and_shown_on_health(source):
    up = False

    def answer(request: httpx.Request) -> httpx.Response:
        if not up:
            raise httpx.ConnectError("refused", request=request)
        if request.url.path == "/health":
            return httpx.Response(200, json={"chromium": "/usr/bin/chromium-headless-shell"})
        return httpx.Response(200, headers=JPEG, content=b"jpeg")

    client = _client(_answers(answer))
    await client.warm_up()
    assert client.describe()["reachable"] is False
    # Not a ThumbnailRenderError: that would settle the thumbnail as failed for good.
    with pytest.raises(httpx.ConnectError):
        await client.render(AttachmentKind.PDF, source)

    up = True
    await client.render(AttachmentKind.PDF, source)
    assert client.describe() == {
        "chromium": "/usr/bin/chromium-headless-shell",
        "url": "http://renderer:8083",
        "reachable": True,
    }


async def test_the_service_warms_up_and_reports_its_tools(monkeypatch, tmp_path):
    monkeypatch.setenv(thumbnail_service.WORK_DIR_ENV, str(tmp_path / "work"))
    monkeypatch.setenv(thumbnail_service.SANDBOX_ENV, "false")
    monkeypatch.setattr(
        "volundr.adapters.outbound.subprocess_thumbnails.find_chromium", lambda _: ""
    )
    thumbnail_service._renderer.cache_clear()
    app = thumbnail_service.app
    try:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://renderer"
            ) as http,
        ):
            health = (await http.get("/health")).json()
            refused = await http.post("/render/html", params={"max_edge": 1})
    finally:
        thumbnail_service._renderer.cache_clear()
    assert (health["chromium"], health["chromium_sandbox"]) == (None, False)
    assert refused.status_code == 422
    assert (tmp_path / "work").is_dir()


def test_the_client_needs_an_address():
    with pytest.raises(ValueError, match="kwargs.url"):
        _client_without_url()


def _client_without_url() -> None:
    create_thumbnail_renderer(
        NotificationThumbnailsConfig(
            adapter="volundr.adapters.outbound.http_thumbnails.HttpThumbnailRenderer",
            kwargs={"url": ""},
        )
    )
