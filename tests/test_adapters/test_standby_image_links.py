"""LEX-3052 r1: the signed StandBy image link, fetched with no credential.

The phone's notification service stores a slide's thumbnail from the URL an alert
carries and holds no Forge credential, so the node signs a short-lived link to that
one rendition and checks it itself. Synthetic keys only.
"""

from __future__ import annotations

import os
import stat
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from identity.adapters.identity import EnvoyHeaderAuthenticationAdapter
from niuu.adapters.pat_revocation_middleware import PATRevocationMiddleware
from niuu.adapters.workload_identity.key_file import SigningKeyFileError, load_or_create_secret
from niuu.domain.notifications import notification_standby_link
from tests.test_adapters.test_rest_notification_images import FILE_ID, PREFIX, Env
from tests.test_adapters.test_rest_notifications import headers
from volundr.config import NotificationImagesConfig
from volundr.domain.notification_ports import NotificationImageRenderer
from volundr.domain.notifications import NotificationImageContent
from volundr.domain.standby_links import StandbyImageLinks, StandbyLinkError
from volundr.notification_composition import create_standby_image_links

KEY = b"k" * 32


class FakeRenderer(NotificationImageRenderer):
    def __init__(self) -> None:
        self.renders = 0

    async def standby(self, original: bytes) -> NotificationImageContent:
        self.renders += 1
        return NotificationImageContent(mime="image/png", content=b"standby:" + original)


NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


def _query(link: str) -> dict[str, str]:
    return {key: values[0] for key, values in parse_qs(urlsplit(link).query).items()}


class TestLinks:
    def test_a_link_verifies_until_it_expires(self):
        clock = Clock()
        links = StandbyImageLinks(KEY, ttl_seconds=900, clock=clock)
        nid = uuid4()
        query = _query(links.link(nid))
        expires, signature = int(query["expires"]), query["signature"]
        assert expires == int(NOW.timestamp()) + 900
        links.verify(nid, expires, signature)

        clock.now = NOW + timedelta(seconds=901)
        with pytest.raises(StandbyLinkError, match="expired"):
            links.verify(nid, expires, signature)

    @pytest.mark.parametrize("change", ["signature", "expires", "notification", "key"])
    def test_a_tampered_link_is_refused(self, change):
        links = StandbyImageLinks(KEY, ttl_seconds=900, clock=Clock())
        nid = uuid4()
        query = _query(links.link(nid))
        expires, signature = int(query["expires"]), query["signature"]
        checker = links
        if change == "signature":
            signature = signature[:-1] + ("A" if signature[-1] != "A" else "B")
        elif change == "expires":
            expires += 3600  # a longer life is not signed
        elif change == "notification":
            nid = uuid4()
        else:
            checker = StandbyImageLinks(b"o" * 32, ttl_seconds=900, clock=Clock())
        with pytest.raises(StandbyLinkError, match="not valid"):
            checker.verify(nid, expires, signature)

    def test_bounds(self):
        with pytest.raises(ValueError):
            StandbyImageLinks(b"short", ttl_seconds=900)
        with pytest.raises(ValueError):
            StandbyImageLinks(KEY, ttl_seconds=901)


class TestKeyFile:
    def test_created_once_private_and_kept(self, tmp_path):
        path = tmp_path / "keys" / "link.key"
        first = load_or_create_secret(path, size_bytes=32)
        assert len(first) == 32
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert load_or_create_secret(path, size_bytes=32) == first

    def test_a_readable_key_is_refused(self, tmp_path):
        path = tmp_path / "link.key"
        load_or_create_secret(path, size_bytes=32)
        os.chmod(path, 0o644)
        with pytest.raises(SigningKeyFileError, match="readable by other users"):
            load_or_create_secret(path, size_bytes=32)

    def test_a_damaged_key_is_refused(self, tmp_path):
        path = tmp_path / "link.key"
        path.write_text("not hex")
        os.chmod(path, 0o600)
        with pytest.raises(SigningKeyFileError, match="not readable hex"):
            load_or_create_secret(path, size_bytes=32)
        path.write_text("ab" * 4)
        with pytest.raises(SigningKeyFileError, match="shorter than 32"):
            load_or_create_secret(path, size_bytes=32)
        with pytest.raises(ValueError):
            load_or_create_secret(path, size_bytes=8)

    def test_composition_is_off_by_default(self, tmp_path):
        assert create_standby_image_links(NotificationImagesConfig()) is None
        config = NotificationImagesConfig(
            standby_links=True, standby_link_key_file=str(tmp_path / "link.key")
        )
        assert isinstance(create_standby_image_links(config), StandbyImageLinks)
        assert (tmp_path / "link.key").exists()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def env(clock) -> Env:
    return Env(
        identity=EnvoyHeaderAuthenticationAdapter(),  # refuses a caller with no identity
        renderer=FakeRenderer(),
        standby_links=StandbyImageLinks(KEY, ttl_seconds=900, clock=clock),
    )


class TestRoute:
    async def _link(self, env: Env) -> tuple[str, str]:
        nid = await env.notify("owner-a", "tenant-a", "r", {"file_id": FILE_ID})
        await env.copy_images()
        items = env.client.get(f"{PREFIX}/notifications", headers=headers()).json()["items"]
        [item] = [item for item in items if item["id"] == nid]
        return nid, item["image"]["standby_url"]

    async def test_the_feed_link_fetches_with_no_credential(self, env):
        nid, link = await self._link(env)
        assert link.startswith(f"{PREFIX}/notifications/{nid}/standby-image?expires=")
        response = env.client.get(link)  # no Authorization, no identity headers
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/png"
        assert response.content.startswith(b"standby:")
        assert response.headers["cache-control"] == "private, no-store"

    async def test_a_tampered_or_expired_link_is_refused(self, env, clock):
        nid, link = await self._link(env)
        query = _query(link)
        forged = notification_standby_link(
            nid, expires=int(query["expires"]) + 60, signature=query["signature"]
        )
        assert env.client.get(forged).status_code == 403
        other = await env.notify("owner-a", "tenant-a", "other", {"file_id": FILE_ID})
        await env.copy_images()
        moved = notification_standby_link(
            other, expires=int(query["expires"]), signature=query["signature"]
        )
        assert env.client.get(moved).status_code == 403
        clock.now = NOW + timedelta(seconds=901)
        assert env.client.get(link).status_code == 403

    async def test_the_other_variants_still_need_a_principal(self, env):
        nid, _ = await self._link(env)
        for variant in ("original", "thumb", "standby"):
            response = env.client.get(
                f"{PREFIX}/notifications/{nid}/image", params={"variant": variant}
            )
            assert response.status_code == 401, variant

    @pytest.mark.parametrize(("entries", "renders"), [(0, 3), (4, 1)])
    async def test_a_held_link_is_rendered_once_with_the_cache(self, clock, entries, renders):
        """LEX-3052 r2 L4: fetching a link again serves the kept rendition."""
        renderer = FakeRenderer()
        cached = Env(
            identity=EnvoyHeaderAuthenticationAdapter(),
            renderer=renderer,
            standby_links=StandbyImageLinks(KEY, ttl_seconds=900, clock=clock),
            standby_cache_entries=entries,
        )
        _, link = await self._link(cached)
        bodies = {cached.client.get(link).content for _ in range(3)}
        assert len(bodies) == 1 and next(iter(bodies)).startswith(b"standby:")
        assert renderer.renders == renders

    async def test_a_node_without_links_serves_none(self):
        plain = Env(identity=EnvoyHeaderAuthenticationAdapter(), renderer=FakeRenderer())
        nid = await plain.notify("owner-a", "tenant-a", "r", {"file_id": FILE_ID})
        await plain.copy_images()
        link = StandbyImageLinks(KEY, ttl_seconds=900).link(UUID(nid))
        assert plain.client.get(link).status_code == 403

    async def test_an_unknown_notification_with_a_valid_link_is_404(self, env):
        nid = uuid4()
        link = env.service.standby_link(nid)
        assert env.client.get(link).status_code == 404


class TestMiddleware:
    """A guarded app (authenticate_http) lets the signed link's exact path through."""

    def _app(self) -> TestClient:
        app = FastAPI()
        app.state.identity = EnvoyHeaderAuthenticationAdapter()

        @app.get("/api/v1/forge/notifications/{nid}/standby-image")
        async def link(nid: str) -> dict[str, str]:
            return {"ok": nid}

        @app.get("/api/v1/forge/notifications/{nid}/image")
        async def image(nid: str) -> dict[str, str]:
            return {"ok": nid}

        app.add_middleware(PATRevocationMiddleware, authenticate_http=True)
        return TestClient(app)

    def test_only_the_link_path_is_exempt(self):
        client = self._app()
        nid = str(uuid4())
        assert client.get(f"/api/v1/forge/notifications/{nid}/standby-image").status_code == 200
        assert client.get(f"/api/v1/forge/notifications/{nid}/image").status_code == 401
        # Not a notification id: not the exempt path.
        assert client.get("/api/v1/forge/notifications/x/standby-image").status_code == 401
        assert client.post(f"/api/v1/forge/notifications/{nid}/standby-image").status_code in (
            401,
            405,
        )
