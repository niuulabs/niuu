"""Attachment thumbnails against a real PostgreSQL (LEX-3062): migration 000132 and the
thumbnail repository SQL (claims with a lease and attempt fence, ready and settled
writes, the bytes read back, and the feed's thumbnail columns).

Each test runs in one transaction that is rolled back.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest

from tests.integration.pool_wrapper import TransactionalPool
from tests.integration.volundr.test_notification_attachments_pg import (
    MD_SHA,
    PDF_SHA,
    _attachment,
    _candidate,
)
from volundr.adapters.outbound.postgres_notifications import (
    PostgresNotificationRepository,
    PostgresNotificationThumbnailRepository,
)
from volundr.domain.notifications import (
    NotificationThumbState,
    RenderedThumbnail,
    ThumbnailOutcome,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

MIGRATIONS = Path(__file__).resolve().parents[3] / "migrations"
UP = (MIGRATIONS / "000132_forge_notification_attachment_thumbs.up.sql").read_text()
DOWN = (MIGRATIONS / "000132_forge_notification_attachment_thumbs.down.sql").read_text()
THUMB = b"\xff\xd8\xff\xe0" + b"poster" * 50


@pytest.fixture
def repository(txn_pool: TransactionalPool) -> PostgresNotificationRepository:
    return PostgresNotificationRepository(txn_pool)  # type: ignore[arg-type]


@pytest.fixture
def thumbs(txn_pool: TransactionalPool) -> PostgresNotificationThumbnailRepository:
    return PostgresNotificationThumbnailRepository(txn_pool, max_error_chars=200)  # type: ignore[arg-type]


async def _sent(repository: PostgresNotificationRepository):
    pending = NotificationThumbState.PENDING
    candidate = _candidate(
        "thumbs",
        session_id=uuid4(),
        attachments=[
            _attachment(0, MD_SHA, thumb_state=pending),
            _attachment(1, PDF_SHA, thumb_state=pending),
        ],
    )
    [created] = await repository.project([candidate])
    return created


class TestMigration:
    async def test_down_then_up_again_is_clean_and_idempotent(self, txn_pool):
        await txn_pool.execute(DOWN)
        await txn_pool.execute(DOWN)  # idempotent
        columns = {
            row["column_name"]
            for row in await txn_pool.fetch(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'forge_notification_attachments'"
            )
        }
        assert "thumb_state" not in columns and "thumb_attempts" not in columns
        assert {"thumb", "thumb_mime", "poster_w", "poster_h"} <= columns  # 000131's
        await txn_pool.execute(UP)
        await txn_pool.execute(UP)  # idempotent
        indexes = {
            row["indexname"]
            for row in await txn_pool.fetch(
                "SELECT indexname FROM pg_indexes "
                "WHERE tablename = 'forge_notification_attachments'"
            )
        }
        assert "idx_forge_notification_attachments_thumb_pending" in indexes

    async def test_rows_recorded_before_it_read_as_none(self, repository, txn_pool):
        created = await _sent(repository)
        await txn_pool.execute(DOWN)
        await txn_pool.execute(UP)
        stored = await repository.get(created.id)
        assert [a.thumb_state for a in stored.attachments] == ["none", "none"]

    async def test_a_ready_thumbnail_needs_its_bytes(self, repository, txn_pool):
        created = await _sent(repository)
        with pytest.raises(asyncpg.CheckViolationError):
            await txn_pool.execute(
                "UPDATE forge_notification_attachments SET thumb_state = 'ready' "
                "WHERE notification_id = $1 AND idx = 0",
                created.id,
            )

    async def test_thumb_state_is_one_of_four(self, repository, txn_pool):
        created = await _sent(repository)
        with pytest.raises(asyncpg.CheckViolationError):
            await txn_pool.execute(
                "UPDATE forge_notification_attachments SET thumb_state = 'later' "
                "WHERE notification_id = $1 AND idx = 0",
                created.id,
            )


class TestRepository:
    async def test_pending_renders_are_claimed_rendered_and_read_back(self, repository, thumbs):
        created = await _sent(repository)
        assert [a.thumb_state for a in created.attachments] == ["pending", "pending"]
        claimed = await thumbs.claim_pending(limit=10, lease_seconds=60)
        mine = sorted(
            (c for c in claimed if c.notification_id == created.id), key=lambda c: c.index
        )
        assert [(c.index, c.kind.value, c.sha256, c.attempts) for c in mine] == [
            (0, "markdown", MD_SHA, 1),
            (1, "pdf", PDF_SHA, 1),
        ]
        # Leased: a second worker claims none of them.
        again = await thumbs.claim_pending(limit=10, lease_seconds=60)
        assert not [c for c in again if c.notification_id == created.id]
        thumb = RenderedThumbnail(mime="image/jpeg", width=768, height=1024, content=THUMB)
        assert await thumbs.mark_ready(mine[0], thumb)
        assert not await thumbs.mark_ready(mine[0], thumb)  # settled once
        assert await thumbs.mark_settled(
            mine[1], outcome=ThumbnailOutcome.FAILED, error="timed out"
        )
        stored = await repository.get(created.id)
        ready, failed = stored.attachments
        assert (ready.thumb_state, ready.thumb_mime, ready.thumb_size) == (
            "ready",
            "image/jpeg",
            len(THUMB),
        )
        assert ready.thumb_sha256 == hashlib.sha256(THUMB).hexdigest()
        assert (ready.poster_w, ready.poster_h) == (768, 1024)
        assert (failed.thumb_state, failed.thumb_error) == ("failed", "timed out")
        content = await thumbs.get_thumb(created.id, 0)
        assert content.content == THUMB and content.mime == "image/jpeg"
        assert await thumbs.get_thumb(created.id, 1) is None

    async def test_an_expired_lease_is_claimed_again_and_fences_the_old_claim(
        self, repository, thumbs, txn_pool
    ):
        created = await _sent(repository)
        first = [
            c
            for c in await thumbs.claim_pending(limit=10, lease_seconds=60)
            if c.notification_id == created.id and c.index == 0
        ][0]
        await txn_pool.execute(
            "UPDATE forge_notification_attachments SET thumb_lease_until = now() - interval '1s' "
            "WHERE notification_id = $1 AND idx = 0",
            created.id,
        )
        second = [
            c
            for c in await thumbs.claim_pending(limit=10, lease_seconds=60)
            if c.notification_id == created.id and c.index == 0
        ][0]
        assert second.attempts == first.attempts + 1
        assert not await thumbs.mark_settled(first, outcome=ThumbnailOutcome.NONE, error="late")
        assert await thumbs.mark_settled(second, outcome=ThumbnailOutcome.NONE, error="too big")

    async def test_a_timed_out_render_is_released_and_claimed_again_at_once(
        self, repository, thumbs
    ):
        created = await _sent(repository)
        first = [
            c
            for c in await thumbs.claim_pending(limit=10, lease_seconds=60)
            if c.notification_id == created.id and c.index == 0
        ][0]
        assert await thumbs.release_for_retry(first, error="timed out")
        again = [
            c
            for c in await thumbs.claim_pending(limit=10, lease_seconds=60)
            if c.notification_id == created.id and c.index == 0
        ]
        assert [c.attempts for c in again] == [first.attempts + 1]
        stored = await repository.get(created.id)
        assert (stored.attachments[0].thumb_state, stored.attachments[0].thumb_error) == (
            "pending",
            "timed out",
        )
        # The old claim is fenced out once the render was claimed again.
        assert not await thumbs.release_for_retry(first, error="late")

    async def test_settle_all_pending_leaves_settled_rows_alone(self, repository, thumbs, txn_pool):
        created = await _sent(repository)
        [mine] = [
            c
            for c in await thumbs.claim_pending(limit=10, lease_seconds=60)
            if c.notification_id == created.id and c.index == 1
        ]
        thumb = RenderedThumbnail(mime="image/jpeg", width=768, height=1024, content=THUMB)
        assert await thumbs.mark_ready(mine, thumb)
        # Index 0 was claimed by the same call; its worker is gone (lease expired).
        await txn_pool.execute(
            "UPDATE forge_notification_attachments SET thumb_lease_until = now() - interval '1s' "
            "WHERE notification_id = $1 AND idx = 0",
            created.id,
        )
        assert await thumbs.settle_all_pending(outcome=ThumbnailOutcome.NONE, error="off") >= 1
        stored = await repository.get(created.id)
        assert [(a.thumb_state, a.thumb_error) for a in stored.attachments] == [
            ("none", "off"),
            ("ready", None),
        ]

    async def test_the_sweep_leaves_a_live_lease_alone(self, repository, thumbs):
        # Codex P2 / Opus L2 (r2): a replica with rendering off must not wipe a render
        # another replica holds.
        created = await _sent(repository)
        [held] = [
            c
            for c in await thumbs.claim_pending(limit=10, lease_seconds=60)
            if c.notification_id == created.id and c.index == 0
        ]
        await thumbs.settle_all_pending(outcome=ThumbnailOutcome.NONE, error="off")
        stored = await repository.get(created.id)
        assert stored.attachments[0].thumb_state == "pending"
        thumb = RenderedThumbnail(mime="image/jpeg", width=768, height=1024, content=THUMB)
        assert await thumbs.mark_ready(held, thumb)
        stored = await repository.get(created.id)
        assert stored.attachments[0].thumb_state == "ready"

    async def test_only_the_last_settle_completes_the_notification(self, repository, thumbs):
        created = await _sent(repository)
        claimed = sorted(
            (
                c
                for c in await thumbs.claim_pending(limit=10, lease_seconds=60)
                if c.notification_id == created.id
            ),
            key=lambda c: c.index,
        )
        thumb = RenderedThumbnail(mime="image/jpeg", width=768, height=1024, content=THUMB)
        first = await thumbs.mark_ready(claimed[0], thumb)
        assert (first.applied, first.completed) == (True, False)
        last = await thumbs.mark_settled(claimed[1], outcome=ThumbnailOutcome.FAILED, error="x")
        assert (last.applied, last.completed) == (True, True)


async def test_concurrent_settles_report_completion_exactly_once(db_pool):
    """Two settles of one notification's last thumbnails, released together from a
    held notification lock on real connections: exactly one says it completed it."""
    import asyncio

    repository = PostgresNotificationRepository(db_pool)
    thumbs = PostgresNotificationThumbnailRepository(db_pool, max_error_chars=200)
    created = await _sent(repository)
    try:
        claimed = [
            c
            for c in await thumbs.claim_pending(limit=50, lease_seconds=60)
            if c.notification_id == created.id
        ]
        assert len(claimed) == 2
        thumb = RenderedThumbnail(mime="image/jpeg", width=768, height=1024, content=THUMB)
        async with db_pool.acquire() as holder:
            transaction = holder.transaction()
            await transaction.start()
            await holder.execute(
                "SELECT 1 FROM forge_notifications WHERE id = $1 FOR NO KEY UPDATE", created.id
            )
            settles = asyncio.gather(*(thumbs.mark_ready(c, thumb) for c in claimed))
            await asyncio.sleep(0.3)  # both are now waiting on the lock
            await transaction.rollback()
            results = await settles
        assert [r.applied for r in results] == [True, True]
        assert sorted(r.completed for r in results) == [False, True]
    finally:
        await db_pool.execute("DELETE FROM forge_notifications WHERE id = $1", created.id)
