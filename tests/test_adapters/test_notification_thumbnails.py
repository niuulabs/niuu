"""Attachment thumbnails end to end without a renderer process (LEX-3062, rich
notifications S6): the send records renderable attachments ``pending`` and wakes the
worker, the worker renders and settles them, the feed carries ``thumb_url`` and
``poster`` only once ready, and ``…/thumb`` serves the bytes to exactly those who may
read the notification (also after the session is deleted).

The renderer here is a fake; the real one (a killable subprocess) is covered in
``test_subprocess_thumbnails.py``.
"""

from __future__ import annotations

import asyncio
import hashlib
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from identity.adapters.identity import EnvoyHeaderAuthenticationAdapter
from niuu.domain.notifications import AttachmentKind, NotificationImageRef
from tests.conftest import InMemorySessionRepository, MockPodManager
from tests.support.notifications import InMemoryImageRow, InMemoryNotificationStore
from tests.test_adapters.test_rest_notifications import OwnerOnly, headers
from volundr.adapters.inbound.rest_notifications import create_notifications_router
from volundr.adapters.outbound.local_presented_files import LocalPresentedFileStore
from volundr.domain.models import Session
from volundr.domain.notification_ports import AttachmentThumbnailRenderer
from volundr.domain.notifications import (
    NotificationImageState,
    NotificationThumbState,
    RenderedThumbnail,
    ThumbnailOutcome,
    ThumbnailRenderError,
)
from volundr.domain.presented_files import PresentedFileQuota
from volundr.domain.services.notification_attachments import NotificationAttachmentResolver
from volundr.domain.services.notification_thumbnails import (
    NotificationThumbnailWorker,
    ThumbnailWorkerSettings,
)
from volundr.domain.services.notifications import NotificationService
from volundr.domain.services.session import SessionService

PREFIX = "/api/v1/forge"
MARKDOWN = b"# Afternoon digest\n\n- Pricing call moved to Thursday.\n"
PDF = b"%PDF-1.7\n1 0 obj << >> endobj\n%%EOF\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
HTML = b"<!doctype html><html><body><h1>Report</h1></body></html>"
TEXT = b"plain words, no thumbnail\n"
THUMB = b"\xff\xd8\xff\xe0" + b"jpeg-bytes" * 10


class FakeRenderer(AttachmentThumbnailRenderer):
    """Records each render; answers with a thumbnail or the error set for its kind."""

    def __init__(self) -> None:
        self.calls: list[tuple[AttachmentKind, bytes]] = []
        self.errors: dict[AttachmentKind, ThumbnailRenderError] = {}
        self.warm_ups = 0

    async def render(self, kind: AttachmentKind, source: Path) -> RenderedThumbnail:
        self.calls.append((kind, source.read_bytes()))
        if kind in self.errors:
            raise self.errors[kind]
        return RenderedThumbnail(mime="image/jpeg", width=768, height=1024, content=THUMB)

    def describe(self) -> dict[str, object]:
        return {"fake": True}

    async def warm_up(self) -> None:
        self.warm_ups += 1


class RecordingBroadcaster:
    def __init__(self) -> None:
        self.events: list = []

    async def publish(self, event) -> None:
        self.events.append(event)


class Env:
    def __init__(self, root: Path, *, thumbnails: bool = True, attachments: bool = True) -> None:
        self.store = InMemoryNotificationStore()
        self.sessions = InMemorySessionRepository()
        self.files = LocalPresentedFileStore(str(root))
        self.renderer = FakeRenderer()
        self.broadcaster = RecordingBroadcaster()
        resolver = NotificationAttachmentResolver(
            self.files,
            PresentedFileQuota(10 * 1024 * 1024),
            None,  # type: ignore[arg-type]  # no url attachments in these tests
            referenced=self.store.feed.referenced_attachment_digests,
            session_staging_bytes_per_hour=100 * 1024 * 1024,
            unreferenced_grace_seconds=86400.0,
            fetch_deadline_seconds=60.0,
        )
        self.worker = self.make_worker()
        self.service = NotificationService(
            self.store.feed,
            self.store.rule_repo,
            self.store.outbox,
            image_repository=self.store.images,
            image_scheduler=self.store.image_scheduler,
            broadcaster=self.broadcaster,  # type: ignore[arg-type]
            reply_ready_enabled=False,
            reply_title_chars=80,
            reply_body_chars=100,
            sinks=[],
            attachments_enabled=attachments,
            attachments=resolver,
            thumbnails=self.store.thumbs,
            thumbnail_scheduler=self.store.thumbnail_scheduler if thumbnails else None,
        )
        session_service = SessionService(self.sessions, MockPodManager(), authorization=OwnerOnly())
        app = FastAPI()
        app.state.identity = EnvoyHeaderAuthenticationAdapter()
        app.include_router(
            create_notifications_router(
                self.service,
                session_service,
                prefix=PREFIX,
                default_page_size=10,
                max_page_size=20,
                image_cache_max_age_seconds=60,
            )
        )
        self.client = TestClient(app)

    def make_worker(
        self, renderer: AttachmentThumbnailRenderer | None = None, **settings: float
    ) -> NotificationThumbnailWorker:
        values = {
            "poll_interval_seconds": 30.0,
            "lease_seconds": 60.0,
            "render_budget_seconds": 6.0,
            "max_concurrent_renders": 2,
            "max_attempts": 2,
            **settings,
        }
        return NotificationThumbnailWorker(
            self.store.thumbs,
            self.store.feed,
            renderer or self.renderer,
            self.files.get_pinned,
            ThumbnailWorkerSettings(**values),  # type: ignore[arg-type]
            broadcaster=self.broadcaster,  # type: ignore[arg-type]
        )

    def expire_leases(self) -> None:
        for row in self.store.thumb_rows.values():
            if row.lease_until is not None:
                row.lease_until -= timedelta(hours=1)

    def announced(self, nid: str) -> int:
        return sum(1 for event in self.broadcaster.events if event.data["id"] == nid)

    async def session(self, owner: str = "owner-a") -> Session:
        session = Session(name=f"{owner}-s", owner_id=owner, tenant_id="tenant-a")
        await self.sessions.create(session)
        return session

    async def present(self, session: Session, name: str, data: bytes) -> str:
        file_id = "pf_" + hashlib.sha256(f"{session.id}{name}".encode()).hexdigest()[:32]
        await self.files.put(session.id, file_id, name=name, mime="text/plain", data=data)
        return file_id

    async def send(self, session: Session, files: list[tuple[str, bytes]], key: str = "k1"):
        refs = [{"file_id": await self.present(session, name, data)} for name, data in files]
        response = self.client.post(
            f"{PREFIX}/sessions/{session.id}/notifications",
            json={
                "kind": "milestone",
                "title": "Digest",
                "idempotency_key": key,
                "attachments": refs,
            },
            headers=headers("owner-a"),
        )
        assert response.status_code == 201, response.text
        return response.json()

    def item(self, nid: str, user: str = "owner-a") -> dict:
        response = self.client.get(f"{PREFIX}/notifications", headers=headers(user))
        assert response.status_code == 200
        return next(item for item in response.json()["items"] if item["id"] == nid)

    def thumb(self, nid: str, index: int, user: str | None = "owner-a", **extra: str):
        url = f"{PREFIX}/notifications/{nid}/attachments/{index}/thumb"
        return self.client.get(url, headers={**(headers(user) if user else {}), **extra})


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path / "presented")


ALL_KINDS = [
    ("digest.md", MARKDOWN),
    ("notes.pdf", PDF),
    ("report.html", HTML),
    ("chart.png", PNG),
]


class TestSendRecordsPendingThumbnails:
    async def test_renderable_kinds_are_pending_and_the_worker_is_woken(self, env):
        session = await env.session()
        sent = await env.send(session, [*ALL_KINDS, ("words.txt", TEXT)])
        rows = {index: row.state for (_, index), row in env.store.thumb_rows.items()}
        assert rows == {
            0: NotificationThumbState.PENDING,
            1: NotificationThumbState.PENDING,
            2: NotificationThumbState.PENDING,
            3: NotificationThumbState.PENDING,
            4: NotificationThumbState.NONE,
        }
        assert env.store.thumbnail_scheduler.wakes == 1
        # The send answered at once: nothing was rendered yet.
        assert env.renderer.calls == []
        assert [a["thumb_url"] for a in sent["attachments"]] == [None] * 5

    async def test_a_send_without_renderable_attachments_does_not_wake_the_worker(self, env):
        session = await env.session()
        await env.send(session, [("words.txt", TEXT)])
        assert env.store.thumbnail_scheduler.wakes == 0

    async def test_thumbnails_off_records_none_and_thumb_is_404(self, tmp_path):
        env = Env(tmp_path / "presented", thumbnails=False)
        session = await env.session()
        sent = await env.send(session, [("chart.png", PNG)])
        assert [row.state for row in env.store.thumb_rows.values()] == [NotificationThumbState.NONE]
        assert env.store.thumbnail_scheduler.wakes == 0
        assert env.service.thumbnails_enabled is False
        assert env.thumb(sent["id"], 0).status_code == 404

    async def test_thumbnails_rendered_before_rendering_was_turned_off_stay_served(self, env):
        session = await env.session()
        before = await env.send(session, [("chart.png", PNG)], key="before")
        await env.worker.run_once()
        # Restarted with thumbnails.enabled off: the same reads, no scheduler.
        env.service._thumbnail_scheduler = None
        after = await env.send(session, [("other.png", PNG + b"x")], key="after")
        assert env.thumb(before["id"], 0).status_code == 200
        assert env.item(before["id"])["attachments"][0]["thumb_url"] is not None
        assert env.thumb(after["id"], 0).status_code == 404
        assert env.store.thumbnail_scheduler.wakes == 1

    async def test_attachments_off_keeps_the_old_shape_and_renders_nothing(self, tmp_path):
        env = Env(tmp_path / "presented", attachments=False)
        session = await env.session()
        response = env.client.post(
            f"{PREFIX}/sessions/{session.id}/notifications",
            json={
                "kind": "milestone",
                "title": "Digest",
                "idempotency_key": "k1",
                "attachments": [{"file_id": await env.present(session, "a.png", PNG)}],
            },
            headers=headers("owner-a"),
        )
        assert response.status_code == 201, response.text
        assert "attachments" not in response.json()
        assert env.store.thumb_rows == {}
        assert env.store.thumbnail_scheduler.wakes == 0
        assert env.service.thumbnails_enabled is False

    def test_a_scheduler_without_a_repository_is_a_wiring_defect(self, tmp_path):
        store = InMemoryNotificationStore()
        with pytest.raises(ValueError, match="needs the thumbnails repository"):
            NotificationService(
                store.feed,
                store.rule_repo,
                store.outbox,
                image_repository=store.images,
                image_scheduler=store.image_scheduler,
                reply_ready_enabled=False,
                reply_title_chars=80,
                reply_body_chars=100,
                sinks=[],
                thumbnail_scheduler=store.thumbnail_scheduler,
            )


class TestWorkerAndFeed:
    async def test_every_kind_renders_then_the_feed_carries_thumb_url_and_poster(self, env):
        session = await env.session()
        sent = await env.send(session, ALL_KINDS)
        nid = sent["id"]
        assert [a["thumb_url"] for a in env.item(nid)["attachments"]] == [None] * 4
        assert [a["poster"] for a in env.item(nid)["attachments"]] == [None] * 4
        assert await env.worker.run_once() == 4
        assert sorted(kind.value for kind, _ in env.renderer.calls) == [
            "html",
            "image",
            "markdown",
            "pdf",
        ]
        # The renderer read the pinned bytes of each attachment.
        assert sorted(data for _, data in env.renderer.calls) == sorted(d for _, d in ALL_KINDS)
        attachments = env.item(nid)["attachments"]
        assert [a["thumb_url"] for a in attachments] == [
            f"/api/v1/forge/notifications/{nid}/attachments/{i}/thumb" for i in range(4)
        ]
        assert [a["poster"] for a in attachments] == [{"w": 768, "h": 1024}] * 4
        assert env.worker.stats.rendered == 4
        assert env.worker.stats.claimed == 4
        # Nothing is left to render.
        assert await env.worker.run_once() == 0

    async def test_a_ready_thumbnail_announces_the_notification_again_once(self, env):
        session = await env.session()
        sent = await env.send(session, [("a.png", PNG), ("b.pdf", PDF)])
        before = len(env.broadcaster.events)
        await env.worker.run_once()
        again = env.broadcaster.events[before:]
        assert len(again) == 1
        assert again[0].data["id"] == sent["id"]
        assert [a["thumb_url"] is not None for a in again[0].data["attachments"]] == [True, True]

    async def test_a_failed_render_settles_failed_and_announces_nothing(self, env):
        env.renderer.errors[AttachmentKind.HTML] = ThumbnailRenderError(
            "the html renderer crashed (exit -11)",
            outcome=ThumbnailOutcome.FAILED,
            reason_code="render_failed",
        )
        session = await env.session()
        sent = await env.send(session, [("report.html", HTML)])
        before = len(env.broadcaster.events)
        await env.worker.run_once()
        [row] = env.store.thumb_rows.values()
        assert row.state is NotificationThumbState.FAILED
        assert "crashed" in row.error
        assert (env.worker.stats.failed, env.worker.stats.timed_out) == (1, 0)
        assert len(env.renderer.calls) == 1  # not retried: only a timeout is
        assert env.broadcaster.events[before:] == []
        # The send and the attachment itself are unaffected.
        item = env.item(sent["id"])
        assert item["attachments"][0]["state"] == "ready"
        assert item["attachments"][0]["thumb_url"] is None
        assert env.thumb(sent["id"], 0).status_code == 404

    async def test_a_thumbnail_too_large_settles_none_and_is_counted(self, env, caplog):
        env.renderer.errors[AttachmentKind.IMAGE] = ThumbnailRenderError(
            "the thumbnail is 900000 bytes … over max_bytes=524288",
            outcome=ThumbnailOutcome.NONE,
            reason_code="too_large",
        )
        session = await env.session()
        await env.send(session, [("a.png", PNG)])
        with caplog.at_level("ERROR"):
            await env.worker.run_once()
        [row] = env.store.thumb_rows.values()
        assert row.state is NotificationThumbState.NONE
        assert (env.worker.stats.none, env.worker.stats.too_large) == (1, 1)
        assert any("too_large" in record.getMessage() for record in caplog.records)

    async def test_an_unavailable_tool_settles_failed_and_is_counted(self, env):
        env.renderer.errors[AttachmentKind.PDF] = ThumbnailRenderError(
            "no pdftoppm for PDF thumbnails",
            outcome=ThumbnailOutcome.FAILED,
            reason_code="unavailable",
        )
        session = await env.session()
        await env.send(session, [("n.pdf", PDF)])
        await env.worker.run_once()
        assert (env.worker.stats.failed, env.worker.stats.unavailable) == (1, 1)

    async def test_missing_bytes_settle_failed(self, env):
        session = await env.session()
        await env.send(session, [("a.png", PNG)])
        [row] = env.store.thumb_rows.values()
        row.sha256 = "f" * 64  # nothing pinned under it
        await env.worker.run_once()
        assert row.state is NotificationThumbState.FAILED
        assert "no longer on this Forge" in row.error
        assert env.worker.stats.missing_bytes == 1
        assert env.renderer.calls == []

    async def test_a_defect_keeps_the_claim_for_a_retry_after_the_lease(self, env):
        class Exploding(FakeRenderer):
            async def render(self, kind, source):
                raise RuntimeError("bug")

        env.worker._renderer = Exploding()
        session = await env.session()
        await env.send(session, [("a.png", PNG)])
        assert await env.worker.run_once() == 1
        [row] = env.store.thumb_rows.values()
        assert row.state is NotificationThumbState.PENDING
        assert env.worker.stats.loop_errors == 1
        # Still leased: nothing to claim until the lease passes.
        assert await env.worker.run_once() == 0

    async def test_a_settle_after_the_lease_was_taken_over_is_ignored(self, env):
        session = await env.session()
        await env.send(session, [("a.png", PNG)])
        [pending] = await env.store.thumbs.claim_pending(limit=1, lease_seconds=60)
        [row] = env.store.thumb_rows.values()
        row.attempts += 1  # another worker re-claimed it
        assert not await env.store.thumbs.mark_settled(
            pending, outcome=ThumbnailOutcome.FAILED, error="late"
        )
        assert row.state is NotificationThumbState.PENDING

    async def test_concurrency_is_bounded(self, env):
        running = 0
        peak = 0

        class Slow(FakeRenderer):
            async def render(self, kind, source):
                nonlocal running, peak
                running += 1
                peak = max(peak, running)
                await asyncio.sleep(0.01)
                running -= 1
                return await super().render(kind, source)

        env.worker._renderer = Slow()
        session = await env.session()
        await env.send(session, [(f"p{i}.png", PNG + bytes([i])) for i in range(6)])
        await env.worker.run_once()
        assert peak == 2
        assert env.worker.stats.rendered == 6

    async def test_start_warms_up_wake_renders_and_stop_ends_the_loop(self, env):
        session = await env.session()
        await env.worker.start()
        await env.worker.start()  # idempotent
        try:
            await env.send(session, [("a.png", PNG)])
            env.worker.wake()
            for _ in range(100):
                if env.worker.stats.rendered:
                    break
                await asyncio.sleep(0.01)
        finally:
            await env.worker.stop()
        assert env.renderer.warm_ups == 1
        assert env.worker.stats.rendered == 1
        assert not env.worker.running
        await env.worker.stop()  # no task: nothing to do
        health = env.worker.health()
        assert health["rendered"] == 1 and health["renderer"] == {"fake": True}
        assert health["enabled"] is True

    @pytest.mark.parametrize(
        ("changes", "message"),
        [
            ({"lease_seconds": 6.0}, "lease_seconds must exceed"),
            ({"max_concurrent_renders": 0}, "at least 1"),
            ({"max_attempts": 0}, "at least 1"),
            ({"poll_interval_seconds": 0}, "positive"),
        ],
    )
    def test_settings_require_a_lease_longer_than_a_whole_render(self, changes, message):
        values = {
            "poll_interval_seconds": 1.0,
            "lease_seconds": 60.0,
            "render_budget_seconds": 6.0,
            "max_concurrent_renders": 1,
            "max_attempts": 1,
        }
        with pytest.raises(ValueError, match=message):
            ThumbnailWorkerSettings(**{**values, **changes})  # type: ignore[arg-type]


class Gate(FakeRenderer):
    """Renders the kinds in ``held`` only once ``release`` is set; counts renders."""

    def __init__(self, delay: float = 0.0, held: tuple[AttachmentKind, ...] = ()) -> None:
        super().__init__()
        self.delay = delay
        self.held = held
        self.release = asyncio.Event()
        self.running = 0
        self.peak = 0

    async def render(self, kind, source):
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            if kind in self.held:
                await self.release.wait()
            await asyncio.sleep(self.delay)
            return await super().render(kind, source)
        finally:
            self.running -= 1


class TestReviewR1:
    """LEX-3062 review r1: leases, announce ordering, retries and stop."""

    async def test_leases_start_with_the_render_so_two_workers_render_each_once(self, env):
        # Codex P2: 8 attachments at concurrency 2 with a lease shorter than the whole
        # batch reproduced 14 renders and fenced-out results. Claims are now sized to
        # the free slots, so a lease only ever covers a running render.
        # Each render takes 0.1 s; the eight at concurrency 2 take 0.4 s, longer than
        # the 0.25 s lease: leasing them all up front lets the second worker take
        # over renders still waiting their turn.
        gate = Gate(delay=0.1)
        settings = {"lease_seconds": 0.25, "render_budget_seconds": 0.2}
        first, second = env.make_worker(gate, **settings), env.make_worker(gate, **settings)
        session = await env.session()
        for batch in range(2):
            files = [(f"p{batch}{i}.png", PNG + bytes([batch, i])) for i in range(4)]
            await env.send(session, files, key=f"k{batch}")

        async def keep_polling(worker: NotificationThumbnailWorker) -> None:
            for _ in range(80):
                await worker.run_once()
                await asyncio.sleep(0.01)

        await asyncio.gather(first.run_once(), keep_polling(second))
        assert len(gate.calls) == 8
        assert first.stats.rendered + second.stats.rendered == 8
        assert first.stats.claimed + second.stats.claimed == 8
        assert {row.state for row in env.store.thumb_rows.values()} == {
            NotificationThumbState.READY
        }

    async def test_a_claim_never_waits_for_a_slot(self, env):
        gate = Gate(held=(AttachmentKind.IMAGE,))
        worker = env.make_worker(gate)
        session = await env.session()
        await env.send(session, [(f"p{i}.png", PNG + bytes([i])) for i in range(5)])
        task = asyncio.create_task(worker.run_once())
        for _ in range(100):
            if gate.running == 2:
                break
            await asyncio.sleep(0.005)
        leased = [row for row in env.store.thumb_rows.values() if row.lease_until is not None]
        assert len(leased) == 2  # only the two rendering, not the whole queue
        gate.release.set()
        assert await task == 5
        assert gate.peak == 2

    async def test_nothing_is_announced_while_the_notification_image_is_pending(self, env):
        # Opus M2: the image worker announces once the image settles; a thumbnail
        # settling first must not publish the card with its image still pending.
        session = await env.session()
        sent = await env.send(session, [("a.png", PNG)])
        nid = UUID(sent["id"])
        env.store.image_rows[nid] = InMemoryImageRow(
            notification_id=nid,
            session_id=session.id,
            ref=NotificationImageRef(url="https://example.invalid/i.png"),
            created_at=env.store.clock(),
        )
        before = len(env.broadcaster.events)
        await env.worker.run_once()
        [row] = env.store.thumb_rows.values()
        assert row.state is NotificationThumbState.READY
        assert env.broadcaster.events[before:] == []
        # What the image worker announces later already carries the thumbnail.
        env.store.image_rows[nid].state = NotificationImageState.READY
        stored = await env.store.feed.get(nid)
        assert stored.attachments[0].thumb_ready

    async def test_each_notification_is_announced_when_its_own_thumbnails_settle(self, env):
        # Opus L5: a quick thumbnail is not held back by a slow one of another
        # notification claimed alongside it.
        gate = Gate(held=(AttachmentKind.HTML,))
        worker = env.make_worker(gate)
        session = await env.session()
        slow = await env.send(session, [("report.html", HTML)], key="slow")
        quick = await env.send(session, [("a.png", PNG)], key="quick")
        env.broadcaster.events.clear()  # the sends' own announcements
        task = asyncio.create_task(worker.run_once())
        for _ in range(100):
            if env.announced(quick["id"]):
                break
            await asyncio.sleep(0.005)
        assert env.announced(quick["id"]) == 1
        assert env.announced(slow["id"]) == 0
        gate.release.set()
        await task
        assert env.announced(slow["id"]) == 1
        assert worker.stats.announced == 2

    async def test_a_notification_is_announced_once_its_last_thumbnail_settles(self, env):
        gate = Gate(held=(AttachmentKind.HTML,))
        worker = env.make_worker(gate)
        session = await env.session()
        sent = await env.send(session, [("a.png", PNG), ("report.html", HTML)])
        env.broadcaster.events.clear()  # the send's own announcement
        task = asyncio.create_task(worker.run_once())
        for _ in range(100):
            if worker.stats.rendered == 1:
                break
            await asyncio.sleep(0.005)
        assert env.announced(sent["id"]) == 0  # the HTML one is still pending
        gate.release.set()
        await task
        assert env.announced(sent["id"]) == 1

    async def test_two_thumbnails_settling_together_announce_once(self, env):
        # Codex P2 (r2): each settle re-read the notification after its own commit, so
        # two that settled together both saw nothing pending and both announced. The
        # repository now says, atomically with the settle, which one completed it.
        class YieldingFeed:
            """The feed with a real database read's suspension point."""

            def __init__(self, feed) -> None:
                self._feed = feed

            async def get(self, notification_id):
                await asyncio.sleep(0)
                return await self._feed.get(notification_id)

        gate = Gate(held=(AttachmentKind.IMAGE,))
        worker = env.make_worker(gate)
        worker._notifications = YieldingFeed(env.store.feed)
        session = await env.session()
        sent = await env.send(session, [("a.png", PNG), ("b.png", PNG + b"b")])
        env.broadcaster.events.clear()
        task = asyncio.create_task(worker.run_once())
        for _ in range(100):
            if gate.running == 2:
                break
            await asyncio.sleep(0.005)
        gate.release.set()  # both renders finish in the same loop turn
        await task
        assert worker.stats.rendered == 2
        assert env.announced(sent["id"]) == 1
        assert worker.stats.announced == 1

    async def test_a_timeout_is_tried_once_more_then_settles_failed(self, env):
        env.renderer.errors[AttachmentKind.HTML] = ThumbnailRenderError(
            "rendering the html thumbnail took longer than …render_timeout_seconds=1",
            outcome=ThumbnailOutcome.FAILED,
            reason_code="timed_out",
        )
        session = await env.session()
        await env.send(session, [("report.html", HTML)])
        await env.worker.run_once()
        [row] = env.store.thumb_rows.values()
        assert row.state is NotificationThumbState.PENDING
        assert row.lease_until is None  # released: claimed again at once
        assert "render_timeout_seconds" in row.error
        assert (env.worker.stats.retried, env.worker.stats.timed_out) == (1, 1)
        await env.worker.run_once()
        assert row.state is NotificationThumbState.FAILED
        assert (env.worker.stats.failed, env.worker.stats.timed_out) == (1, 2)
        assert len(env.renderer.calls) == 2

    async def test_a_timeout_then_a_success_is_ready(self, env):
        class SlowOnce(FakeRenderer):
            async def render(self, kind, source):
                if not self.calls:
                    self.calls.append((kind, b""))
                    raise ThumbnailRenderError(
                        "took longer", outcome=ThumbnailOutcome.FAILED, reason_code="timed_out"
                    )
                return await super().render(kind, source)

        worker = env.make_worker(SlowOnce())
        session = await env.session()
        await env.send(session, [("a.png", PNG)])
        await worker.run_once()
        await worker.run_once()
        [row] = env.store.thumb_rows.values()
        assert row.state is NotificationThumbState.READY

    async def test_a_defect_is_retried_until_max_attempts_then_settles_failed(self, env, caplog):
        # Opus L1: no retry for ever every lease.
        class Exploding(FakeRenderer):
            async def render(self, kind, source):
                self.calls.append((kind, b""))
                raise RuntimeError("bug")

        exploding = Exploding()
        worker = env.make_worker(exploding)
        session = await env.session()
        await env.send(session, [("a.png", PNG)])
        [row] = env.store.thumb_rows.values()
        for _ in range(2):
            await worker.run_once()
            assert row.state is NotificationThumbState.PENDING
            env.expire_leases()
        with caplog.at_level("ERROR"):
            await worker.run_once()
        assert row.state is NotificationThumbState.FAILED
        assert "max_attempts=2" in row.error
        assert len(exploding.calls) == 2  # the third claim does not render
        assert (worker.stats.attempts_exhausted, worker.stats.loop_errors) == (1, 2)
        assert any("attempts_exhausted" in r.getMessage() for r in caplog.records)

    async def test_stop_lets_a_running_render_finish_and_settle(self, env):
        # Opus L4: stop waited only render_timeout_seconds and cancelled the batch.
        gate = Gate(delay=0.3)
        worker = env.make_worker(gate, render_budget_seconds=0.1, lease_seconds=5.0)
        session = await env.session()
        await worker.start()
        await env.send(session, [("a.png", PNG)])
        worker.wake()
        for _ in range(100):
            if gate.running:
                break
            await asyncio.sleep(0.005)
        await worker.stop()
        [row] = env.store.thumb_rows.values()
        assert row.state is NotificationThumbState.READY
        assert worker.stats.rendered == 1


class TestThumbRoute:
    async def _ready(self, env: Env, owner: str = "owner-a") -> str:
        session = await env.session(owner)
        sent = await env.send(session, [("chart.png", PNG), ("words.txt", TEXT)])
        await env.worker.run_once()
        return sent["id"]

    async def test_200_with_safety_cache_and_etag_headers(self, env):
        nid = await self._ready(env)
        response = env.thumb(nid, 0)
        assert response.status_code == 200
        assert response.content == THUMB
        assert response.headers["content-type"] == "image/jpeg"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["cache-control"] == "private, max-age=86400, immutable"
        assert response.headers["etag"] == f'"{hashlib.sha256(THUMB).hexdigest()}"'

    async def test_304_when_if_none_match_names_the_etag(self, env):
        nid = await self._ready(env)
        etag = env.thumb(nid, 0).headers["etag"]
        response = env.thumb(nid, 0, **{"if-none-match": etag})
        assert response.status_code == 304
        assert response.content == b""
        assert response.headers["etag"] == etag

    async def test_404_before_ready_for_a_kind_without_one_and_for_unknown_indexes(self, env):
        session = await env.session()
        sent = await env.send(session, [("chart.png", PNG), ("words.txt", TEXT)])
        nid = sent["id"]
        assert env.thumb(nid, 0).status_code == 404  # pending
        await env.worker.run_once()
        assert env.thumb(nid, 0).status_code == 200
        assert env.thumb(nid, 1).status_code == 404  # text: none
        assert env.thumb(nid, 7).status_code == 404
        assert env.thumb("00000000-0000-4000-8000-000000000001", 0).status_code == 404

    async def test_another_owner_gets_404_and_no_auth_401(self, env):
        nid = await self._ready(env)
        assert env.thumb(nid, 0, user="owner-b").status_code == 404
        assert env.thumb(nid, 0, user=None).status_code == 401

    async def test_still_served_after_the_session_is_deleted(self, env):
        session = await env.session()
        sent = await env.send(session, [("chart.png", PNG)])
        await env.worker.run_once()
        await env.files.delete_session(session.id)
        await env.sessions.delete(session.id)
        response = env.thumb(sent["id"], 0)
        assert response.status_code == 200
        assert response.content == THUMB
