"""The storage watch and the legacy image backfill against a real PostgreSQL (LEX-3065):
migration 000133, the watch's state round trip, and the backfill's read of
``forge_notification_images`` and attachment insert.

Each test runs in one transaction that is rolled back.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest

from tests.integration.pool_wrapper import TransactionalPool
from tests.integration.volundr.test_notification_attachments_pg import _attachment, _candidate
from volundr.adapters.outbound.postgres_notifications import (
    PostgresLegacyImageBackfillRepository,
    PostgresNotificationRepository,
)
from volundr.adapters.outbound.postgres_storage_watch import PostgresStorageWatchStateRepository
from volundr.domain.notifications import NotificationImageState
from volundr.domain.storage_watch import StorageWatchState

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

MIGRATIONS = Path(__file__).resolve().parents[3] / "migrations"
UP = (MIGRATIONS / "000133_forge_storage_watch.up.sql").read_text()
DOWN = (MIGRATIONS / "000133_forge_storage_watch.down.sql").read_text()
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


class TestMigration:
    async def test_up_down_up_is_clean_and_idempotent(self, txn_pool):
        await txn_pool.execute(DOWN)
        await txn_pool.execute(DOWN)
        assert not await txn_pool.fetchval("SELECT to_regclass('forge_storage_watch') IS NOT NULL")
        await txn_pool.execute(UP)
        await txn_pool.execute(UP)
        assert await txn_pool.fetchval("SELECT to_regclass('forge_storage_watch') IS NOT NULL")

    async def test_counters_cannot_go_negative(self, txn_pool):
        with pytest.raises(asyncpg.CheckViolationError):
            await txn_pool.execute(
                "INSERT INTO forge_storage_watch (name, crossings) VALUES ('x', -1)"
            )


class TestStateRepository:
    async def test_a_fresh_watch_is_armed_and_empty(self, txn_pool):
        repo = PostgresStorageWatchStateRepository(txn_pool)  # type: ignore[arg-type]
        assert await repo.load("presented_files") == StorageWatchState(name="presented_files")

    async def test_save_then_load_round_trips_and_save_replaces(self, txn_pool):
        repo = PostgresStorageWatchStateRepository(txn_pool)  # type: ignore[arg-type]
        at = datetime(2026, 12, 9, 7, 0, tzinfo=UTC)
        state = StorageWatchState(
            name="presented_files",
            armed=False,
            crossings=2,
            info_notices=2,
            error_notices=1,
            last_full_day=date(2026, 12, 9),
            last_run_at=at,
            last_used_bytes=900,
            last_quota_bytes=1000,
            last_info_at=at,
            last_error_at=at,
            last_below_at=at,
        )
        await repo.save(state)
        assert await repo.load("presented_files") == state
        state.armed = True
        state.last_used_bytes = 10
        await repo.save(state)
        assert await repo.load("presented_files") == state
        assert await txn_pool.fetchval("SELECT count(*) FROM forge_storage_watch") == 1


async def _with_image(
    txn_pool: TransactionalPool,
    repository: PostgresNotificationRepository,
    *,
    state: str,
    attachments: list | None = None,
) -> object:
    [created] = await repository.project(
        [_candidate(f"img-{state}", session_id=uuid4(), attachments=attachments)]
    )
    ready = state == "ready"
    await txn_pool.execute(
        """INSERT INTO forge_notification_images
            (notification_id, source_kind, source_ref, alt, state, mime, width, height,
             content, thumbnail_mime, thumbnail_width, thumbnail_height, thumbnail, error,
             created_at)
        VALUES ($1, 'url', 'https://example.com/a.png', 'alt', $2, $3, $4, $4, $5, $3, $4,
                $4, $6, $7, clock_timestamp())""",
        created.id,
        state,
        "image/png" if ready else None,
        1 if ready else None,
        PNG if ready else None,
        b"t" if ready else None,
        None if ready else "HTTP 404",
    )
    return created


class TestBackfillRepository:
    async def test_lists_settled_images_without_attachments_oldest_first(self, txn_pool):
        repository = PostgresNotificationRepository(txn_pool)  # type: ignore[arg-type]
        backfill = PostgresLegacyImageBackfillRepository(txn_pool)  # type: ignore[arg-type]
        ready = await _with_image(txn_pool, repository, state="ready")
        failed = await _with_image(txn_pool, repository, state="failed")
        await _with_image(txn_pool, repository, state="pending")
        await _with_image(
            txn_pool, repository, state="ready", attachments=[_attachment(0, "c" * 64)]
        )

        rows = await backfill.list_unmapped(after=None, limit=10)
        assert [row.notification_id for row in rows] == [ready.id, failed.id]
        first, second = rows
        assert first.state is NotificationImageState.READY
        assert (first.content, first.mime, first.source_kind, first.alt) == (
            PNG,
            "image/png",
            "url",
            "alt",
        )
        assert first.session_id == ready.session_id
        assert (second.content, second.error) == (None, "HTTP 404")
        # Keyset paging: after the first row, only the second.
        after = await backfill.list_unmapped(
            after=(first.created_at, first.notification_id), limit=10
        )
        assert [row.notification_id for row in after] == [failed.id]
        assert len(await backfill.list_unmapped(after=None, limit=1)) == 1

    async def test_insert_records_once_and_the_row_leaves_the_list(self, txn_pool):
        repository = PostgresNotificationRepository(txn_pool)  # type: ignore[arg-type]
        backfill = PostgresLegacyImageBackfillRepository(txn_pool)  # type: ignore[arg-type]
        legacy = await _with_image(txn_pool, repository, state="ready")
        attachment = _attachment(0, "d" * 64, kind="image", mime="image/png")
        assert await backfill.insert_attachment(legacy.id, attachment) is True
        assert await backfill.insert_attachment(legacy.id, attachment) is False
        assert await backfill.list_unmapped(after=None, limit=10) == []
        stored = await repository.get(legacy.id)
        assert stored.attachments == [attachment]
        assert stored.image is not None  # the legacy row is kept
        assert await txn_pool.fetchval(
            "SELECT count(*) FROM forge_notification_images WHERE notification_id = $1",
            legacy.id,
        )
