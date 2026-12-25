"""Legacy notification images become attachments (LEX-3065, rich notifications S9).

Real pieces: the durable presented-file store on disk, the quota, the attachment
resolver, the notification service and its REST router (the feed and the attachment
route). Fakes: the notification repositories, in memory, with the Postgres semantics
(``tests.support.notifications``).
"""

from __future__ import annotations

import hashlib
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from niuu.domain.notifications import NotificationDraft
from tests.support.notifications import RecordingThumbnailScheduler
from tests.test_adapters.test_rest_notification_attachments import Env
from volundr.domain.models import Session
from volundr.domain.notifications import (
    Notification,
    NotificationImageState,
    ProcessedNotificationImage,
)
from volundr.domain.services.notification_image_backfill import (
    NO_SESSION,
    NotificationImageBackfill,
    backfill_file_id,
)

PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + b"\x00" * 64
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + b"\x01" * 80


def _backfill(
    env: Env, *, batch_size: int = 20, thumbs=None, max_row_failures: int = 3
) -> NotificationImageBackfill:
    return NotificationImageBackfill(
        env.store.legacy_images,
        env.resolver,
        thumbnail_scheduler=thumbs,
        batch_size=batch_size,
        interval_seconds=600,
        max_row_failures=max_row_failures,
    )


async def _legacy(
    env: Env,
    session: Session,
    *,
    image: dict,
    data: bytes | None = PNG,
    mime: str = "image/png",
    error: str | None = None,
    no_session: bool = False,
) -> Notification:
    """A notification recorded before attachments: an image row, no attachment."""
    draft = NotificationDraft(kind="milestone", title="Latency chart", image=image)
    candidate = env.service.burst_candidate(
        session, dedupe_key=f"legacy:{uuid4()}", draft=draft, metadata={}
    )
    if no_session:
        candidate = candidate.model_copy(update={"session_id": None})
    [notification] = await env.store.feed.project([candidate])
    _settle(env, notification, data=data, mime=mime, error=error)
    return notification


def _settle(
    env: Env, notification: Notification, *, data: bytes | None, mime: str, error: str | None
) -> None:
    row = env.store.image_rows[notification.id]
    if data is None:
        row.state, row.error = NotificationImageState.FAILED, error or "HTTP 404"
        return
    row.state = NotificationImageState.READY
    row.stored = ProcessedNotificationImage(
        mime=mime,
        width=2,
        height=2,
        content=data,
        thumbnail_mime=mime,
        thumbnail_width=1,
        thumbnail_height=1,
        thumbnail=b"thumb",
    )


def _files(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path / "presented")


class TestMapping:
    async def test_a_ready_file_image_becomes_its_primary_image_attachment(self, env):
        session = await env.session()
        file_id = await env.present(session, "chart.png", PNG)
        legacy = await _legacy(env, session, image={"file_id": file_id, "alt": "p99 latency"})

        assert await _backfill(env).run_pass() == 1

        item = env.feed()[str(legacy.id)]
        [attachment] = item["attachments"]
        assert attachment["index"] == 0
        assert attachment["role"] == "primary"
        assert attachment["kind"] == "image"
        assert attachment["name"] == "chart.png"  # the session's own presented copy
        assert attachment["mime"] == "image/png"
        assert attachment["size"] == len(PNG)
        assert attachment["alt"] == "p99 latency"
        assert attachment["state"] == "ready"
        assert item["image"] is not None  # the legacy object stays for old readers
        stored = await env.store.feed.get(legacy.id)
        assert stored.attachments[0].file_id == file_id
        assert stored.attachments[0].sha256 == hashlib.sha256(PNG).hexdigest()
        assert stored.attachments[0].source_session_id == session.id
        response = env.get(str(legacy.id), 0)
        assert response.status_code == 200
        assert response.content == PNG

    async def test_a_url_image_is_kept_under_its_own_id_and_named_from_the_url(self, env):
        session = await env.session()
        legacy = await _legacy(
            env,
            session,
            image={"url": "https://example.com/charts/p99%20latency.jpg"},
            data=JPEG,
            mime="image/jpeg",
        )
        await _backfill(env).run_pass()
        stored = await env.store.feed.get(legacy.id)
        [attachment] = stored.attachments
        assert attachment.file_id == backfill_file_id(legacy.id)
        assert attachment.name == "p99 latency.jpg"
        assert attachment.mime == "image/jpeg"
        assert env.get(str(legacy.id), 0).content == JPEG

    async def test_the_bytes_outlive_the_session(self, env):
        """The presented copy is gone (the session was deleted): the stored original
        is kept and pinned, so it still opens after the session's copies go."""
        session = await env.session()
        file_id = await env.present(session, "chart.png", PNG)
        await env.files.delete_session(session.id)
        legacy = await _legacy(env, session, image={"file_id": file_id})

        await _backfill(env).run_pass()
        stored = await env.store.feed.get(legacy.id)
        assert stored.attachments[0].file_id == backfill_file_id(legacy.id)
        assert stored.attachments[0].name == "image.png"
        await env.delete_session(session)
        assert env.get(str(legacy.id), 0).content == PNG

    async def test_a_presented_copy_with_other_bytes_is_not_attached(self, env):
        session = await env.session()
        file_id = await env.present(session, "chart.png", PNG + b"changed")
        legacy = await _legacy(env, session, image={"file_id": file_id})
        await _backfill(env).run_pass()
        stored = await env.store.feed.get(legacy.id)
        assert stored.attachments[0].file_id == backfill_file_id(legacy.id)
        assert env.get(str(legacy.id), 0).content == PNG

    async def test_a_notification_without_a_session(self, env):
        session = await env.session()
        legacy = await _legacy(
            env, session, image={"url": "https://example.com/a.png"}, no_session=True
        )
        await _backfill(env).run_pass()
        stored = await env.store.feed.get(legacy.id)
        # r2 (Opus L6): the row says "no session"; the copy is kept under NO_SESSION.
        assert stored.attachments[0].source_session_id is None
        assert await env.files.get(NO_SESSION, backfill_file_id(legacy.id)) is not None
        assert env.get(str(legacy.id), 0).content == PNG

    async def test_a_failed_image_becomes_a_missing_attachment_never_a_crash(self, env):
        session = await env.session()
        legacy = await _legacy(
            env,
            session,
            image={"url": "https://example.com/gone.png"},
            data=None,
            error="example.com answered HTTP 404",
        )
        backfill = _backfill(env)
        assert await backfill.run_pass() == 1
        item = env.feed()[str(legacy.id)]
        [attachment] = item["attachments"]
        assert (attachment["state"], attachment["role"], attachment["kind"]) == (
            "missing",
            "primary",
            "image",
        )
        assert attachment["thumb_url"] is None
        stored = await env.store.feed.get(legacy.id)
        assert "HTTP 404" in stored.attachments[0].error
        assert env.get(str(legacy.id), 0).status_code == 404
        assert backfill.stats.missing == 1

    async def test_pending_images_and_notifications_with_attachments_are_left_alone(self, env):
        session = await env.session()
        file_id = await env.present(session, "chart.png", PNG)
        sent = env.submit(session, image={"file_id": file_id})  # S1 maps it already
        assert sent.status_code == 201
        pending = await _legacy(env, session, image={"url": "https://example.com/p.png"})
        env.store.image_rows[pending.id].state = NotificationImageState.PENDING
        _settle(
            env,
            (await env.store.feed.get(UUID(sent.json()["id"]))),
            data=PNG,
            mime="image/png",
            error=None,
        )

        assert await _backfill(env).run_pass() == 0
        assert env.store.legacy_images.inserts == 0
        assert (await env.store.feed.get(pending.id)).attachments == []


class TestFeedShape:
    async def test_a_backfilled_image_reads_like_a_new_image_notify(self, env):
        session = await env.session()
        file_id = await env.present(session, "chart.png", PNG)
        new = env.submit(session, image={"file_id": file_id, "alt": "p99"}).json()
        _settle(
            env, await env.store.feed.get(UUID(new["id"])), data=PNG, mime="image/png", error=None
        )
        legacy = await _legacy(env, session, image={"file_id": file_id, "alt": "p99"})

        await _backfill(env).run_pass()
        feed = env.feed()
        fresh, old = feed[new["id"]], feed[str(legacy.id)]

        def shape(item: dict) -> tuple:
            attachments = [
                {k: v for k, v in a.items() if k != "content_url"} for a in item["attachments"]
            ]
            image = {k: v for k, v in item["image"].items() if not k.endswith("url")}
            return attachments, image

        assert shape(old) == shape(fresh)
        assert old["attachments"][0]["content_url"] == fresh["attachments"][0][
            "content_url"
        ].replace(new["id"], str(legacy.id))


class TestThumbnails:
    async def test_ready_images_queue_a_thumbnail_and_wake_the_renderer(self, env):
        session = await env.session()
        legacy = await _legacy(env, session, image={"url": "https://example.com/a.png"})
        gone = await _legacy(env, session, image={"url": "https://example.com/b.png"}, data=None)
        thumbs = RecordingThumbnailScheduler()

        await _backfill(env, thumbs=thumbs).run_pass()
        assert env.store.thumb_rows[(legacy.id, 0)].state.value == "pending"
        assert env.store.thumb_rows[(gone.id, 0)].state.value == "none"
        assert thumbs.wakes == 1

    async def test_without_the_renderer_none_is_queued(self, env):
        session = await env.session()
        legacy = await _legacy(env, session, image={"url": "https://example.com/a.png"})
        await _backfill(env).run_pass()
        assert env.store.thumb_rows[(legacy.id, 0)].state.value == "none"


class TestIdempotence:
    async def test_running_twice_records_the_same_rows_and_stores_nothing_more(self, env):
        session = await env.session()
        file_id = await env.present(session, "chart.png", PNG)
        a = await _legacy(env, session, image={"file_id": file_id})
        b = await _legacy(env, session, image={"url": "https://example.com/b.png"}, data=JPEG)
        c = await _legacy(env, session, image={"url": "https://example.com/c.png"}, data=None)
        backfill = _backfill(env)

        assert await backfill.run_pass() == 3
        rows = {n.id: (await env.store.feed.get(n.id)).attachments for n in (a, b, c)}
        files = _files(env.files._root)
        assert await backfill.run_pass() == 0
        assert await _backfill(env).run_pass() == 0  # a restart: a new job, same answer
        assert {n.id: (await env.store.feed.get(n.id)).attachments for n in (a, b, c)} == rows
        assert _files(env.files._root) == files
        assert env.store.legacy_images.inserts == 3

    async def test_pages_through_every_row(self, env):
        session = await env.session()
        legacy = []
        for n in range(5):
            env.store.clock = lambda n=n: env_now(n)
            legacy.append(
                await _legacy(env, session, image={"url": f"https://example.com/{n}.png"})
            )
        assert await _backfill(env, batch_size=2).run_pass() == 5
        for notification in legacy:
            assert len((await env.store.feed.get(notification.id)).attachments) == 1


def env_now(n: int):
    from datetime import UTC, datetime

    return datetime(2026, 12, 1, tzinfo=UTC) + timedelta(minutes=n)


class TestStorageFull:
    async def test_a_full_store_skips_the_row_and_the_next_pass_maps_it(self, tmp_path):
        env = Env(tmp_path / "small", quota=len(PNG) + 8)
        seen: list[object] = []
        env.quota.on_refusal(seen.append)
        session = await env.session()
        first = await _legacy(env, session, image={"url": "https://example.com/a.png"})
        second = await _legacy(env, session, image={"url": "https://example.com/b.png"}, data=JPEG)
        backfill = _backfill(env, batch_size=1)

        assert await backfill.run_pass() == 1
        assert backfill.stats.storage_full == 1
        assert len((await env.store.feed.get(first.id)).attachments) == 1
        assert (await env.store.feed.get(second.id)).attachments == []  # never "missing"
        # r2 (Opus L5): Forge's own copy is not a refused send or present.
        assert (env.quota.refusals, seen) == (0, [])

        env.quota.max_total_bytes = len(PNG) + len(JPEG)  # the owner adds space
        assert await backfill.run_pass() == 1
        assert (await env.store.feed.get(second.id)).attachments[0].state.value == "ready"

    async def test_a_full_store_ends_the_pass_at_the_first_refused_row(self, tmp_path):
        """r2 (Opus L5): the rows after it are not read only to be refused too. r3: only
        when the store is really full (used bytes at the quota)."""
        env = Env(tmp_path / "small", quota=8)
        session = await env.session()
        await env.present(session, "full.txt", b"f" * 8)  # used == quota
        for n in range(5):
            env.store.clock = lambda n=n: env_now(n)
            await _legacy(env, session, image={"url": f"https://example.com/{n}.png"})
        reads: list[int] = []
        original = env.store.legacy_images.list_unmapped

        async def counted(**kwargs):
            rows = await original(**kwargs)
            reads.append(len(rows))
            return rows

        env.store.legacy_images.list_unmapped = counted  # type: ignore[method-assign]
        backfill = _backfill(env, batch_size=2)
        assert await backfill.run_pass() == 0
        assert reads == [2]  # one page, stopped at its first row
        assert (backfill.stats.storage_full, backfill.stats.did_not_fit) == (1, 0)
        assert await env.files.total_bytes() == 8  # only the file that filled it

    async def test_one_image_too_big_for_the_room_left_never_holds_up_the_rest(self, tmp_path):
        """r3 item 1 (Opus M1): the store is not full, only this image does not fit in
        the room left. It is skipped (counted, not parked) and the smaller rows after it
        are mapped on the same pass; it is mapped once room is freed."""
        big = PNG + b"\x00" * 4000
        env = Env(tmp_path / "s", quota=len(big) - 1)
        session = await env.session()
        env.store.clock = lambda: env_now(0)
        first = await _legacy(env, session, image={"url": "https://example.com/big.png"}, data=big)
        rest = []
        for n in range(1, 4):
            env.store.clock = lambda n=n: env_now(n)
            rest.append(await _legacy(env, session, image={"url": f"https://example.com/{n}.png"}))
        backfill = _backfill(env, batch_size=2, max_row_failures=1)

        assert await backfill.run_pass() == 3
        for row in rest:
            assert len((await env.store.feed.get(row.id)).attachments) == 1
        assert (await env.store.feed.get(first.id)).attachments == []  # never "missing"
        assert (backfill.stats.storage_full, backfill.stats.did_not_fit) == (1, 1)
        assert backfill.health()["parked"] == []
        assert backfill.stats.failures == 0

        assert await backfill.run_pass() == 0  # still does not fit: tried, not parked
        assert backfill.stats.did_not_fit == 2
        assert backfill.health()["parked"] == []

        env.quota.max_total_bytes = len(big) + 3 * len(PNG)  # the owner adds space
        assert await backfill.run_pass() == 1
        assert (await env.store.feed.get(first.id)).attachments[0].state.value == "ready"


class TestFailedRows:
    async def test_a_copy_whose_pin_is_refused_is_released(self, tmp_path, monkeypatch):
        """r2 item 3 (Codex P2): no hard links, so the pin is a second full copy; the
        quota fits the first copy only. The copy this pass stored is removed again."""
        env = Env(tmp_path / "nolink", quota=len(PNG) + 1)
        session = await env.session()
        legacy = await _legacy(env, session, image={"url": "https://example.com/a.png"})

        def no_link(*_args, **_kwargs):
            raise PermissionError("no hard links on this filesystem")

        monkeypatch.setattr("os.link", no_link)
        backfill = _backfill(env)
        assert await backfill.run_pass() == 0
        assert backfill.stats.storage_full == 1
        assert await env.files.get(session.id, backfill_file_id(legacy.id)) is None
        assert await env.files.total_bytes() == 0  # nothing left holding room
        assert (await env.store.feed.get(legacy.id)).attachments == []

        # With room for the copy and its pin, the next pass maps it (stored twice here).
        env.quota.max_total_bytes = 2 * len(PNG)
        assert await backfill.run_pass() == 1
        assert await env.files.total_bytes() == 2 * len(PNG)
        assert env.get(str(legacy.id), 0).content == PNG

    async def test_a_copy_whose_row_cannot_be_recorded_is_released(self, env):
        session = await env.session()
        legacy = await _legacy(env, session, image={"url": "https://example.com/a.png"})

        async def broken(*_args):
            raise OSError("database down")

        original = env.store.legacy_images.insert_attachment
        env.store.legacy_images.insert_attachment = broken  # type: ignore[method-assign]
        backfill = _backfill(env)
        assert await backfill.run_pass() == 0
        assert await env.files.get(session.id, backfill_file_id(legacy.id)) is None
        assert (backfill.stats.failures, backfill.stats.copies_released) == (1, 1)
        # r3 item 2 (Codex P2): the pin (a hard link of that copy) is released too, so
        # nothing keeps counting against the quota...
        digest = hashlib.sha256(PNG).hexdigest()
        assert await env.files.get_pinned(digest) is None
        assert await env.files.total_bytes() == 0

        # ...and the retry stores the bytes once.
        env.store.legacy_images.insert_attachment = original  # type: ignore[method-assign]
        assert await backfill.run_pass() == 1
        assert await env.files.total_bytes() == len(PNG)
        assert env.get(str(legacy.id), 0).content == PNG

    async def test_a_retry_fits_a_quota_of_one_copy(self, tmp_path):
        """r3 item 2: with a quota of exactly one copy, a failed insert then a retry
        still fits (before r3 the left-over pin refused the retry's copy)."""
        env = Env(tmp_path / "one", quota=len(PNG))
        session = await env.session()
        legacy = await _legacy(env, session, image={"url": "https://example.com/a.png"})
        original = env.store.legacy_images.insert_attachment
        calls = [0]

        async def once(notification_id, attachment):
            calls[0] += 1
            if calls[0] == 1:
                raise OSError("database down")
            return await original(notification_id, attachment)

        env.store.legacy_images.insert_attachment = once  # type: ignore[method-assign]
        backfill = _backfill(env)
        assert await backfill.run_pass() == 0
        assert await backfill.run_pass() == 1
        assert backfill.stats.storage_full == 0
        assert await env.files.total_bytes() == len(PNG)
        assert len((await env.store.feed.get(legacy.id)).attachments) == 1

    async def test_a_pin_another_notification_references_is_kept(self, env):
        """r3 item 2: only a pin nothing references is released."""
        session = await env.session()
        kept = await _legacy(env, session, image={"url": "https://example.com/kept.png"})
        backfill = _backfill(env)
        assert await backfill.run_pass() == 1
        legacy = await _legacy(env, session, image={"url": "https://example.com/same.png"})

        async def broken(*_args):
            raise OSError("database down")

        env.store.legacy_images.insert_attachment = broken  # type: ignore[method-assign]
        assert await backfill.run_pass() == 0
        assert await env.files.get(session.id, backfill_file_id(legacy.id)) is None
        assert await env.files.get_pinned(hashlib.sha256(PNG).hexdigest()) is not None
        assert env.get(str(kept.id), 0).content == PNG

    async def test_the_copy_released_is_the_one_adopt_stored(self, env, monkeypatch):
        """r3 item 4 (Opus L1): the session's copy vanished between the digest check and
        adopt, so adopt stored the bytes under the row's own file id. That copy (not
        pf_<notification>) is released, and counted because it was."""
        session = await env.session()
        file_id = "pf_" + "ab" * 16  # never stored: the session copy is gone
        legacy = await _legacy(env, session, image={"file_id": file_id})
        digest = hashlib.sha256(PNG).hexdigest()

        async def stale_digest(_session_id, _file_id):
            return digest

        monkeypatch.setattr(env.resolver, "stored_sha256", stale_digest)

        async def broken(*_args):
            raise OSError("database down")

        env.store.legacy_images.insert_attachment = broken  # type: ignore[method-assign]
        backfill = _backfill(env)
        assert await backfill.run_pass() == 0
        assert await env.files.get(session.id, file_id) is None
        assert await env.files.total_bytes() == 0
        assert backfill.stats.copies_released == 1
        assert (await env.store.feed.get(legacy.id)).attachments == []

    async def test_a_session_presented_copy_is_never_released(self, env):
        session = await env.session()
        file_id = await env.present(session, "chart.png", PNG)
        await _legacy(env, session, image={"file_id": file_id})

        async def broken(*_args):
            raise OSError("database down")

        env.store.legacy_images.insert_attachment = broken  # type: ignore[method-assign]
        backfill = _backfill(env)
        assert await backfill.run_pass() == 0
        assert await env.files.get(session.id, file_id) is not None
        # r3: the pin this pass made is released (unreferenced); the user's file stays.
        assert await env.files.get_pinned(hashlib.sha256(PNG).hexdigest()) is None
        assert backfill.stats.copies_released == 1

    async def test_one_bad_row_never_holds_up_the_rows_after_it_and_is_parked(self, env):
        """r2 item 4 (Opus L2): any error of one row is logged, counted, and the pass
        goes on; after max_row_failures passes in a row the row is parked."""
        session = await env.session()
        rows = []
        for n in range(3):
            env.store.clock = lambda n=n: env_now(n)
            rows.append(await _legacy(env, session, image={"url": f"https://example.com/{n}.png"}))
        bad = rows[0].id
        original = env.store.legacy_images.insert_attachment

        async def flaky(notification_id, attachment):
            if notification_id == bad:
                raise RuntimeError("an unexpected error for this one row")
            return await original(notification_id, attachment)

        env.store.legacy_images.insert_attachment = flaky  # type: ignore[method-assign]
        backfill = _backfill(env, batch_size=1, max_row_failures=2)
        assert await backfill.run_pass() == 2
        for good in rows[1:]:
            assert len((await env.store.feed.get(good.id)).attachments) == 1
        assert backfill.stats.failures == 1
        assert backfill.health()["parked"] == []

        assert await backfill.run_pass() == 0
        assert backfill.stats.failures == 2
        assert backfill.health()["parked"] == [str(bad)]
        assert backfill.health()["max_row_failures"] == 2

        assert await backfill.run_pass() == 0  # parked: not tried again
        assert backfill.stats.failures == 2
        assert (await env.store.feed.get(bad)).attachments == []

    async def test_a_success_resets_the_count(self, env):
        session = await env.session()
        legacy = await _legacy(env, session, image={"url": "https://example.com/a.png"})
        original = env.store.legacy_images.insert_attachment
        fail = [True]

        async def flaky(notification_id, attachment):
            if fail[0]:
                raise RuntimeError("once")
            return await original(notification_id, attachment)

        env.store.legacy_images.insert_attachment = flaky  # type: ignore[method-assign]
        backfill = _backfill(env, max_row_failures=2)
        assert await backfill.run_pass() == 0
        fail[0] = False
        assert await backfill.run_pass() == 1
        assert backfill.health()["parked"] == []
        assert len((await env.store.feed.get(legacy.id)).attachments) == 1


class TestRunLoop:
    async def test_a_failed_pass_is_counted_and_the_next_one_runs(self, env):
        backfill = _backfill(env)

        async def broken(**_kwargs):
            raise OSError("database down")

        original = env.store.legacy_images.list_unmapped
        env.store.legacy_images.list_unmapped = broken  # type: ignore[method-assign]
        assert await backfill.run_once() is None
        assert backfill.stats.pass_failures == 1
        env.store.legacy_images.list_unmapped = original  # type: ignore[method-assign]
        assert await backfill.run_once() == 0
        assert backfill.health()["passes"] == 1

    async def test_start_runs_a_pass_and_stop_ends_it(self, env):
        session = await env.session()
        legacy = await _legacy(env, session, image={"url": "https://example.com/a.png"})
        backfill = _backfill(env)
        await backfill.start()
        await backfill.start()  # idempotent
        for _ in range(100):
            if backfill.stats.passes:
                break
            import asyncio

            await asyncio.sleep(0.01)
        await backfill.stop()
        await backfill.stop()
        assert len((await env.store.feed.get(legacy.id)).attachments) == 1

    def test_settings_are_checked(self, env):
        with pytest.raises(ValueError, match="batch_size"):
            NotificationImageBackfill(
                env.store.legacy_images,
                env.resolver,
                thumbnail_scheduler=None,
                batch_size=0,
                interval_seconds=1,
                max_row_failures=1,
            )
        with pytest.raises(ValueError, match="interval_seconds"):
            NotificationImageBackfill(
                env.store.legacy_images,
                env.resolver,
                thumbnail_scheduler=None,
                batch_size=1,
                interval_seconds=0,
                max_row_failures=1,
            )
        with pytest.raises(ValueError, match="max_row_failures"):
            NotificationImageBackfill(
                env.store.legacy_images,
                env.resolver,
                thumbnail_scheduler=None,
                batch_size=1,
                interval_seconds=1,
                max_row_failures=0,
            )
