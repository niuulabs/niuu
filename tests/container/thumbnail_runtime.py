"""Render a PDF, an HTML and a Markdown thumbnail in the installed runtime image.

As the runtime user and through the service and its client, the way the chart runs it:
Chromium without its own sandbox, which cannot start in a pod.
"""

import asyncio
import os
import tempfile
from pathlib import Path

from PIL import Image

work = Path(tempfile.mkdtemp())
os.environ["THUMBNAIL_WORK_DIR"] = str(work / "renderer")
os.environ["THUMBNAIL_CHROMIUM_SANDBOX"] = "false"

import httpx  # noqa: E402

from niuu.domain.notifications import AttachmentKind  # noqa: E402
from volundr.adapters.outbound.http_thumbnails import HttpThumbnailRenderer  # noqa: E402
from volundr.config import NotificationThumbnailsConfig  # noqa: E402
from volundr.notification_composition import create_thumbnail_renderer  # noqa: E402
from volundr.thumbnail_service import app  # noqa: E402


async def main() -> None:
    pdf = work / "page.pdf"
    Image.new("RGB", (600, 800), "navy").save(pdf)
    html = work / "page.html"
    html.write_text("<body style='background:#c00'><h1>Forge</h1></body>", encoding="utf-8")
    markdown = work / "page.md"
    markdown.write_text("# Forge\n\n| a | b |\n|---|---|\n| 1 | 2 |\n", encoding="utf-8")
    async with app.router.lifespan_context(app):
        assert app.state.renderer.warmed_up, app.state.renderer.describe()
        renderer = create_thumbnail_renderer(
            NotificationThumbnailsConfig(
                adapter="volundr.adapters.outbound.http_thumbnails.HttpThumbnailRenderer",
                kwargs={"url": "http://renderer", "transport": httpx.ASGITransport(app=app)},
                render_timeout_seconds=30,
                startup_timeout_seconds=20,
            )
        )
        assert isinstance(renderer, HttpThumbnailRenderer)
        await renderer.warm_up()
        print(renderer.describe())
        for kind, source in (
            (AttachmentKind.PDF, pdf),
            (AttachmentKind.HTML, html),
            (AttachmentKind.MARKDOWN, markdown),
        ):
            thumb = await renderer.render(kind, source)
            print(kind.value, thumb.mime, f"{thumb.width}x{thumb.height}", len(thumb.content))
            assert min(thumb.width, thumb.height) > 500


asyncio.run(main())
