"""The StandBy rendition of a notification image (LEX-3052): Pillow, the service and
the image route's ``?variant=standby``."""

from __future__ import annotations

import io
import random

import pytest
from PIL import Image

from identity.adapters.identity import EnvoyHeaderAuthenticationAdapter
from niuu.domain.notifications import notification_image_url
from tests.test_adapters.test_rest_notification_images import (
    FILE_ID,
    PREFIX,
    WORKER_SETTINGS,
    Env,
    headers,
)
from tests.test_domain.test_notification_images import FakeProcessor
from volundr.adapters.outbound.pillow_notification_images import PillowNotificationImageProcessor
from volundr.domain.notifications import NotificationImageContent, NotificationImageError
from volundr.domain.services.notification_images import NotificationImageWorker


def _png(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _processor(**overrides) -> PillowNotificationImageProcessor:
    values = {
        "thumbnail_max_side": 320,
        "thumbnail_jpeg_quality": 85,
        "standby_max_side": 600,
        "standby_max_bytes": 100_000,
    }
    values.update(overrides)
    return PillowNotificationImageProcessor(**values)


def _noise(width: int, height: int, mode: str = "RGB") -> Image.Image:
    rng = random.Random(7)
    channels = len(mode)
    data = bytes(rng.randrange(256) for _ in range(width * height * channels))
    return Image.frombytes(mode, (width, height), data)


class TestPillowStandby:
    def test_a_wide_image_becomes_a_600px_png(self):
        out = _processor().standby(_png(Image.new("RGB", (1920, 1080), (20, 120, 200))))
        assert out.mime == "image/png" and len(out.content) < 100_000
        with Image.open(io.BytesIO(out.content)) as image:
            assert image.format == "PNG" and image.size == (600, 338)

    def test_a_portrait_image_is_bounded_on_its_long_side(self):
        out = _processor().standby(_png(Image.new("RGBA", (1170, 2532), (0, 0, 0, 128))))
        with Image.open(io.BytesIO(out.content)) as image:
            assert max(image.size) == 600 and image.mode == "RGBA"

    def test_a_small_image_is_not_enlarged(self):
        out = _processor().standby(_png(Image.new("RGB", (200, 100))))
        with Image.open(io.BytesIO(out.content)) as image:
            assert image.size == (200, 100)

    def test_over_its_byte_budget_it_becomes_a_palette_png(self):
        noisy = _png(_noise(600, 400))
        full = _processor(standby_max_bytes=10_000_000).standby(noisy)
        budget = len(full.content) - 1
        out = _processor(standby_max_bytes=budget).standby(noisy)
        assert len(out.content) <= budget
        with Image.open(io.BytesIO(out.content)) as image:
            assert image.mode == "P"

    def test_still_over_raises_naming_the_setting(self):
        with pytest.raises(NotificationImageError, match="standby_max_bytes"):
            _processor(standby_max_bytes=100).standby(_png(_noise(300, 300)))

    def test_undecodable_or_huge_originals_raise(self):
        with pytest.raises(NotificationImageError, match="not a decodable"):
            _processor().standby(b"not an image")
        with pytest.raises(NotificationImageError, match="pixels"):
            _processor(max_pixels=100).standby(_png(Image.new("RGB", (20, 20))))

    def test_settings_are_checked(self):
        with pytest.raises(ValueError):
            _processor(standby_max_side=0)
        with pytest.raises(ValueError):
            _processor(standby_max_bytes=0)


class FailingProcessor(FakeProcessor):
    def standby(self, original: bytes) -> NotificationImageContent:
        raise NotificationImageError("too big for StandBy")


def _renderer(env: Env, processor: FakeProcessor) -> NotificationImageWorker:
    return NotificationImageWorker(
        env.store.images,
        env.store.feed,
        None,  # type: ignore[arg-type] - only rendering is used
        processor,
        WORKER_SETTINGS,
        broadcaster=None,
    )


class TestRoute:
    async def test_the_standby_variant_is_rendered_from_the_original(self):
        env = Env(identity=EnvoyHeaderAuthenticationAdapter())
        env.service._image_renderer = _renderer(env, FakeProcessor())
        nid = await env.notify("owner-a", "tenant-a", "r", {"file_id": FILE_ID})
        await env.copy_images()

        url = notification_image_url(nid, variant="standby")
        response = env.client.get(url, headers=headers())
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/png"
        assert response.content == b"standby:original-png"

    async def test_a_rendition_that_cannot_be_made_is_422(self):
        env = Env(identity=EnvoyHeaderAuthenticationAdapter())
        env.service._image_renderer = _renderer(env, FailingProcessor())
        nid = await env.notify("owner-a", "tenant-a", "r", {"file_id": FILE_ID})
        await env.copy_images()
        response = env.client.get(
            f"{PREFIX}/notifications/{nid}/image", params={"variant": "standby"}, headers=headers()
        )
        assert response.status_code == 422 and "too big" in response.text

    async def test_a_forge_without_a_renderer_says_so(self):
        env = Env(identity=EnvoyHeaderAuthenticationAdapter())
        nid = await env.notify("owner-a", "tenant-a", "r", {"file_id": FILE_ID})
        await env.copy_images()
        response = env.client.get(
            f"{PREFIX}/notifications/{nid}/image", params={"variant": "standby"}, headers=headers()
        )
        assert response.status_code == 422 and "renders no StandBy" in response.text

    async def test_no_stored_image_is_404(self):
        env = Env(identity=EnvoyHeaderAuthenticationAdapter())
        env.service._image_renderer = _renderer(env, FakeProcessor())
        nid = await env.notify("owner-a", "tenant-a", "p", {"file_id": FILE_ID})
        response = env.client.get(
            f"{PREFIX}/notifications/{nid}/image", params={"variant": "standby"}, headers=headers()
        )
        assert response.status_code == 404


def test_the_url_helper_names_the_variant():
    assert notification_image_url("n-1", variant="standby", instance_id="i") == (
        "/api/v1/forge/notifications/n-1/image?variant=standby&instance_id=i"
    )
    assert notification_image_url("n-1", thumbnail=True) == (
        "/api/v1/forge/notifications/n-1/image?variant=thumb"
    )
    with pytest.raises(ValueError):
        notification_image_url("n-1", thumbnail=True, variant="standby")
