"""Attachment thumbnail adapters (LEX-3062): the SQL behind the thumbnail repository with
a mocked asyncpg boundary, the thumbnail columns on the attachment reads and writes,
the config, the composition and migration 000132."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from niuu.domain.notifications import AttachmentKind
from tests.test_adapters.test_notification_attachments_adapters import _attachment, _row
from tests.test_adapters.test_postgres_notifications import (
    OWNER,
    _candidate,
    _fetch_by_sql,
    _notification_row,
    _pool,
)
from volundr.adapters.outbound.postgres_notifications import (
    CLAIM_PENDING_THUMBS_SQL,
    COUNT_PENDING_THUMBS_SQL,
    INSERT_ATTACHMENT_SQL,
    LOCK_NOTIFICATION_THUMBS_SQL,
    MARK_THUMB_READY_SQL,
    MARK_THUMB_SETTLED_SQL,
    RELEASE_THUMB_SQL,
    SELECT_THUMB_SQL,
    SETTLE_ALL_PENDING_THUMBS_SQL,
    PostgresNotificationRepository,
    PostgresNotificationThumbnailRepository,
)
from volundr.config import (
    DEFAULT_THUMBNAIL_RENDERER,
    DEFAULT_THUMBNAIL_RENDERER_KWARGS,
    NotificationThumbnailsConfig,
    Settings,
)
from volundr.domain.notification_ports import AttachmentThumbnailRenderer
from volundr.domain.notifications import (
    NotificationAttachmentState,
    NotificationQuery,
    NotificationThumbState,
    PendingAttachmentThumb,
    RenderedThumbnail,
    ThumbnailOutcome,
    ThumbSettle,
    initial_thumb_state,
)
from volundr.notification_composition import (
    NotificationThumbnails,
    create_notification_thumbnail_worker,
    create_thumbnail_renderer,
)

ROOT = Path(__file__).parents[2]
UP = ROOT / "migrations" / "000132_forge_notification_attachment_thumbs.up.sql"
DOWN = ROOT / "migrations" / "000132_forge_notification_attachment_thumbs.down.sql"
THUMB = b"\xff\xd8\xff\xe0thumb"


def _pending(**overrides) -> PendingAttachmentThumb:
    values = {
        "notification_id": uuid4(),
        "index": 1,
        "kind": AttachmentKind.PDF,
        "mime": "application/pdf",
        "name": "notes.pdf",
        "sha256": "a" * 64,
        "attempts": 2,
    }
    return PendingAttachmentThumb(**{**values, **overrides})


class TestInitialState:
    @pytest.mark.parametrize("kind", ["image", "pdf", "html", "markdown"])
    def test_renderable_kinds_start_pending(self, kind):
        assert (
            initial_thumb_state(AttachmentKind(kind), NotificationAttachmentState.READY)
            is NotificationThumbState.PENDING
        )

    @pytest.mark.parametrize("kind", ["text", "media", "office", "other"])
    def test_other_kinds_have_none(self, kind):
        assert (
            initial_thumb_state(AttachmentKind(kind), NotificationAttachmentState.READY)
            is NotificationThumbState.NONE
        )

    def test_a_missing_attachment_has_none(self):
        assert (
            initial_thumb_state(AttachmentKind.PDF, NotificationAttachmentState.MISSING)
            is NotificationThumbState.NONE
        )


class TestAttachmentColumns:
    async def test_project_writes_the_thumb_state(self):
        pool, conn = _pool()
        attachment = _attachment(thumb_state=NotificationThumbState.PENDING)
        candidate = _candidate("a").model_copy(update={"attachments": [attachment]})
        conn.fetchrow.return_value = _notification_row(candidate, 1)
        await PostgresNotificationRepository(pool).project([candidate])
        [call] = [c for c in conn.executemany.await_args_list if c.args[0] == INSERT_ATTACHMENT_SQL]
        [args] = call.args[1]
        assert args[14] == "pending"
        assert INSERT_ATTACHMENT_SQL.count("$") == 15

    async def test_reads_carry_the_thumbnail_but_never_its_bytes(self):
        pool, _ = _pool()
        candidate = _candidate("a")
        ready = _attachment()
        row = {
            **_row(candidate.id, ready),
            "thumb_state": "ready",
            "thumb_mime": "image/jpeg",
            "thumb_size": len(THUMB),
            "thumb_sha256": "c" * 64,
            "poster_w": 768,
            "poster_h": 1024,
            "thumb_error": None,
        }
        _fetch_by_sql(pool, [_notification_row(candidate, 1)], attachment_rows=[row])
        page = await PostgresNotificationRepository(pool).list_feed(
            OWNER, NotificationQuery(limit=5), read_through_seq=0
        )
        [attachment] = page.items[0].attachments
        assert attachment.thumb_ready
        assert (attachment.poster_w, attachment.poster_h) == (768, 1024)
        wire = page.items[0].wire()["attachments"][0]
        assert wire["thumb_url"] == (
            f"/api/v1/forge/notifications/{candidate.id}/attachments/0/thumb"
        )
        assert wire["poster"] == {"w": 768, "h": 1024}
        from volundr.adapters.outbound.postgres_notifications import SELECT_ATTACHMENTS_SQL

        assert re.search(r"\bthumb\b(?!_)", SELECT_ATTACHMENTS_SQL) is None

    async def test_a_row_without_thumb_columns_reads_as_none(self):
        pool, _ = _pool()
        candidate = _candidate("a")
        _fetch_by_sql(
            pool,
            [_notification_row(candidate, 1)],
            attachment_rows=[_row(candidate.id, _attachment())],
        )
        page = await PostgresNotificationRepository(pool).list_feed(
            OWNER, NotificationQuery(limit=5), read_through_seq=0
        )
        [attachment] = page.items[0].attachments
        assert attachment.thumb_state is NotificationThumbState.NONE
        assert page.items[0].wire()["attachments"][0]["thumb_url"] is None


class TestThumbnailRepository:
    async def test_claim_leases_pending_rows_oldest_first(self):
        pool, _ = _pool()
        nid = uuid4()
        pool.fetch.return_value = [
            {
                "notification_id": nid,
                "idx": 0,
                "kind": "markdown",
                "mime": "text/markdown",
                "name": "d.md",
                "sha256": "a" * 64,
                "thumb_attempts": 1,
            }
        ]
        repository = PostgresNotificationThumbnailRepository(pool, max_error_chars=100)
        [claimed] = await repository.claim_pending(limit=4, lease_seconds=30)
        assert claimed == PendingAttachmentThumb(
            notification_id=nid,
            index=0,
            kind=AttachmentKind.MARKDOWN,
            mime="text/markdown",
            name="d.md",
            sha256="a" * 64,
            attempts=1,
        )
        assert pool.fetch.await_args.args == (CLAIM_PENDING_THUMBS_SQL, 4, 30.0)
        assert "FOR UPDATE SKIP LOCKED" in CLAIM_PENDING_THUMBS_SQL
        assert "thumb_state = 'pending'" in CLAIM_PENDING_THUMBS_SQL

    async def test_claim_refuses_bad_bounds(self):
        pool, _ = _pool()
        repository = PostgresNotificationThumbnailRepository(pool, max_error_chars=100)
        with pytest.raises(ValueError, match="limit"):
            await repository.claim_pending(limit=0, lease_seconds=1)
        with pytest.raises(ValueError, match="lease"):
            await repository.claim_pending(limit=1, lease_seconds=0)
        with pytest.raises(ValueError, match="max_error_chars"):
            PostgresNotificationThumbnailRepository(pool, max_error_chars=0)

    async def test_mark_ready_stores_bytes_digest_and_poster_fenced(self):
        pool, conn = _pool()
        conn.execute.return_value = "UPDATE 1"
        conn.fetchval.return_value = 1  # another thumbnail of it is still pending
        pending = _pending()
        repository = PostgresNotificationThumbnailRepository(pool, max_error_chars=100)
        thumb = RenderedThumbnail(mime="image/jpeg", width=768, height=1024, content=THUMB)
        assert await repository.mark_ready(pending, thumb) == ThumbSettle(True, False)
        lock, update = conn.execute.await_args_list
        assert lock.args == (LOCK_NOTIFICATION_THUMBS_SQL, pending.notification_id)
        assert update.args == (
            MARK_THUMB_READY_SQL,
            pending.notification_id,
            1,
            2,
            THUMB,
            "image/jpeg",
            len(THUMB),
            hashlib.sha256(THUMB).hexdigest(),
            768,
            1024,
        )
        assert "thumb_attempts = $3 AND thumb_state = 'pending'" in MARK_THUMB_READY_SQL
        assert conn.fetchval.await_args.args == (COUNT_PENDING_THUMBS_SQL, pending.notification_id)
        conn.fetchval.return_value = 0
        assert await repository.mark_ready(pending, thumb) == ThumbSettle(True, True)
        conn.execute.return_value = "UPDATE 0"
        fenced = await repository.mark_ready(pending, thumb)
        assert not fenced and not fenced.completed

    async def test_mark_settled_scrubs_and_bounds_the_reason(self):
        pool, conn = _pool()
        conn.execute.return_value = "UPDATE 1"
        conn.fetchval.return_value = 0
        pending = _pending()
        repository = PostgresNotificationThumbnailRepository(pool, max_error_chars=8)
        assert await repository.mark_settled(
            pending, outcome=ThumbnailOutcome.NONE, error="too\x00 large by far"
        ) == ThumbSettle(True, True)
        args = conn.execute.await_args.args
        assert args[:5] == (MARK_THUMB_SETTLED_SQL, pending.notification_id, 1, 2, "none")
        assert args[5] == "too� lar"

    async def test_get_thumb_only_when_ready(self):
        pool, _ = _pool()
        nid = uuid4()
        repository = PostgresNotificationThumbnailRepository(pool, max_error_chars=100)
        assert await repository.get_thumb(nid, 0) is None
        pool.fetchrow.return_value = {
            "thumb_mime": "image/jpeg",
            "thumb_sha256": "c" * 64,
            "thumb": memoryview(THUMB),
        }
        thumb = await repository.get_thumb(nid, 0)
        assert (thumb.mime, thumb.sha256, thumb.content) == ("image/jpeg", "c" * 64, THUMB)
        assert pool.fetchrow.await_args.args == (SELECT_THUMB_SQL, nid, 0)
        assert "thumb_state = 'ready'" in SELECT_THUMB_SQL


class RecordingRenderer(AttachmentThumbnailRenderer):
    """A renderer selected by class path, to prove the adapter is dynamic."""

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs

    async def render(self, kind, source):
        raise NotImplementedError

    def describe(self) -> dict[str, object]:
        return {"recording": True}

    async def warm_up(self) -> None:
        return None


class NotARenderer:
    def __init__(self, **kwargs) -> None:
        pass


def _compose(settings: Settings):
    return create_notification_thumbnail_worker(
        settings,
        MagicMock(),
        notifications=MagicMock(),
        pinned_path=AsyncMock(return_value=None),
        broadcaster=None,
    )


class TestConfigAndComposition:
    def test_defaults_follow_the_design(self):
        config = Settings().notifications.attachments.thumbnails
        assert config.enabled is True
        assert config.adapter == DEFAULT_THUMBNAIL_RENDERER
        assert config.render_timeout_seconds == 1.0
        assert config.startup_timeout_seconds == 5.0
        assert config.max_attempts == 2
        assert config.max_edge == 1024
        assert config.max_bytes == 512 * 1024
        assert (config.viewport_width, config.viewport_height) == (1024, 1366)
        assert config.kwargs == DEFAULT_THUMBNAIL_RENDERER_KWARGS
        assert config.kwargs["chromium_sandbox"] is True

    def test_the_lease_must_outlast_start_up_and_render(self):
        # Opus L7: the lease covers one whole render, start-up included.
        with pytest.raises(ValidationError, match="lease_seconds must exceed"):
            NotificationThumbnailsConfig(
                render_timeout_seconds=1, startup_timeout_seconds=5, lease_seconds=6
            )
        NotificationThumbnailsConfig(
            render_timeout_seconds=1, startup_timeout_seconds=5, lease_seconds=6.5
        )

    def test_the_lowest_quality_must_not_exceed_the_first(self):
        with pytest.raises(ValidationError, match="min_jpeg_quality"):
            NotificationThumbnailsConfig(jpeg_quality=50, min_jpeg_quality=60)

    def test_kwargs_for_the_default_renderer_replace_its_defaults_one_by_one(self):
        config = NotificationThumbnailsConfig(kwargs={"chromium_path": "/opt/chrome"})
        assert config.kwargs["chromium_path"] == "/opt/chrome"
        assert config.kwargs["work_dir"] == DEFAULT_THUMBNAIL_RENDERER_KWARGS["work_dir"]
        other = NotificationThumbnailsConfig(adapter="x.Y", kwargs={"a": 1})
        assert other.kwargs == {"a": 1}  # another adapter gets only its own kwargs

    def test_off_when_attachments_are_off_or_without_a_store(self):
        pinned = AsyncMock(return_value=None)
        no_attachments = Settings(notifications={"attachments": {"enabled": False}})
        for settings, path in ((no_attachments, pinned), (Settings(), None)):
            assert (
                create_notification_thumbnail_worker(
                    settings,
                    MagicMock(),
                    notifications=MagicMock(),
                    pinned_path=path,
                    broadcaster=None,
                )
                is None
            )

    def test_rendering_off_keeps_the_repository_without_a_worker(self):
        off = Settings(notifications={"attachments": {"thumbnails": {"enabled": False}}})
        built = _compose(off)
        assert isinstance(built, NotificationThumbnails)
        assert isinstance(built.repository, PostgresNotificationThumbnailRepository)
        assert built.worker is None
        assert built.health() == {
            "enabled": False,
            "reason": "notifications.attachments.thumbnails.enabled is false",
        }

    def test_builds_the_repository_and_worker_from_config(self, tmp_path):
        settings = Settings(
            notifications={
                "attachments": {
                    "thumbnails": {
                        "kwargs": {"work_dir": str(tmp_path / "thumbs")},
                        "max_concurrent_renders": 3,
                        "render_timeout_seconds": 2.0,
                        "startup_timeout_seconds": 3.0,
                        "max_attempts": 4,
                    }
                }
            }
        )
        built = _compose(settings)
        assert built is not None and built.worker is not None
        worker = built.worker
        assert worker._settings.max_concurrent_renders == 3
        assert worker._settings.render_budget_seconds == 5.0
        assert worker._settings.max_attempts == 4
        assert (tmp_path / "thumbs" / "home").is_dir()
        health = built.health()
        assert health["enabled"] is True
        assert health["renderer"]["timeout_seconds"] == 2.0
        assert health["renderer"]["startup_timeout_seconds"] == 3.0

    def test_the_renderer_is_a_dynamic_adapter(self):
        # Codex P2: adapter class path + kwargs, no code change to swap it.
        settings = Settings(
            notifications={
                "attachments": {
                    "thumbnails": {
                        "adapter": f"{__name__}.RecordingRenderer",
                        "kwargs": {"endpoint": "https://render.example"},
                    }
                }
            }
        )
        built = _compose(settings)
        renderer = built.worker._renderer
        assert isinstance(renderer, RecordingRenderer)
        assert renderer.kwargs == {
            "timeout_seconds": 1.0,
            "startup_timeout_seconds": 5.0,
            "max_edge": 1024,
            "max_bytes": 512 * 1024,
            "viewport_width": 1024,
            "viewport_height": 1366,
            "jpeg_quality": 85,
            "min_jpeg_quality": 40,
            "jpeg_quality_step": 10,
            "endpoint": "https://render.example",
        }
        assert create_thumbnail_renderer(settings.notifications.attachments.thumbnails)

    def test_another_adapter_without_kwargs_gets_none_of_the_subprocess_ones(self):
        # Codex P2 / Opus L1 (r2): the subprocess defaults were the field default, so
        # any other adapter was handed work_dir, chromium_path … it may not accept.
        config = NotificationThumbnailsConfig(adapter=f"{__name__}.RecordingRenderer")
        assert config.kwargs == {}
        renderer = create_thumbnail_renderer(config)
        assert set(renderer.kwargs) == {
            "timeout_seconds",
            "startup_timeout_seconds",
            "max_edge",
            "max_bytes",
            "viewport_width",
            "viewport_height",
            "jpeg_quality",
            "min_jpeg_quality",
            "jpeg_quality_step",
        }
        assert NotificationThumbnailsConfig().kwargs == DEFAULT_THUMBNAIL_RENDERER_KWARGS

    def test_a_class_that_is_not_a_renderer_is_refused(self):
        config = NotificationThumbnailsConfig(adapter=f"{__name__}.NotARenderer", kwargs={})
        with pytest.raises(TypeError, match="not an AttachmentThumbnailRenderer"):
            create_thumbnail_renderer(config)

    def test_an_unwritable_workspace_starts_forge_without_thumbnails(self, tmp_path, caplog):
        # Codex P1: Helm runs with a read-only root filesystem; start-up must not die.
        blocker = tmp_path / "read-only"
        blocker.write_text("")
        settings = Settings(
            notifications={
                "attachments": {"thumbnails": {"kwargs": {"work_dir": str(blocker / "w")}}}
            }
        )
        with caplog.at_level("ERROR"):
            built = _compose(settings)
        assert built is not None and built.worker is None
        assert "thumbnails.kwargs.work_dir" in built.disabled_reason
        health = built.health()
        assert health["enabled"] is False and "cannot be created" in health["reason"]
        errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
        assert len(errors) == 1 and errors[0].startswith("Attachment thumbnails are off")

    async def test_renders_left_pending_are_settled_none_when_rendering_is_off(self):
        # Opus L8: nothing stays pending for ever on a Forge that renders nothing.
        pool, _ = _pool()
        pool.execute.return_value = "UPDATE 3"
        repository = PostgresNotificationThumbnailRepository(pool, max_error_chars=200)
        off = NotificationThumbnails(
            repository,
            None,
            "notifications.attachments.thumbnails.enabled is false",
            opted_out=True,
        )
        assert await off.settle_left_pending() == 3
        sql, state, error = pool.execute.await_args.args
        assert sql == SETTLE_ALL_PENDING_THUMBS_SQL and state == "none"
        assert "thumbnails are off on this Forge" in error
        assert "WHERE thumb_state = 'pending'" in SETTLE_ALL_PENDING_THUMBS_SQL
        assert "thumb_lease_until IS NULL OR thumb_lease_until <= now()" in (
            SETTLE_ALL_PENDING_THUMBS_SQL
        )
        on = NotificationThumbnails(repository, MagicMock())
        assert await on.settle_left_pending() == 0

    async def test_a_renderer_that_cannot_run_here_settles_nothing(self, tmp_path):
        # Codex P2 / Opus L2 (r2): a local fault is not the operator's decision; other
        # replicas (or this one, fixed) still render those thumbnails.
        blocker = tmp_path / "read-only"
        blocker.write_text("")
        settings = Settings(
            notifications={
                "attachments": {"thumbnails": {"kwargs": {"work_dir": str(blocker / "w")}}}
            }
        )
        built = _compose(settings)
        assert built.worker is None and built.opted_out is False
        built.repository = MagicMock()
        built.repository.settle_all_pending = AsyncMock()
        assert await built.settle_left_pending() == 0
        built.repository.settle_all_pending.assert_not_awaited()
        off = _compose(Settings(notifications={"attachments": {"thumbnails": {"enabled": False}}}))
        assert off.opted_out is True

    async def test_release_for_retry_keeps_it_pending_without_a_lease(self):
        pool, _ = _pool()
        pool.execute.return_value = "UPDATE 1"
        pending = _pending()
        repository = PostgresNotificationThumbnailRepository(pool, max_error_chars=100)
        assert await repository.release_for_retry(pending, error="took longer")
        args = pool.execute.await_args.args
        assert args == (RELEASE_THUMB_SQL, pending.notification_id, 1, 2, "took longer")
        assert "thumb_lease_until = NULL" in RELEASE_THUMB_SQL
        assert "thumb_state = 'pending'" in RELEASE_THUMB_SQL  # fenced, stays pending
        assert "SET thumb_state" not in RELEASE_THUMB_SQL


class TestMigration:
    def test_additive_idempotent_and_constrained(self):
        up = UP.read_text()
        assert re.findall(r"CREATE (?:TABLE|INDEX)\b(?! IF NOT EXISTS)", up) == []
        assert re.findall(r"ADD COLUMN\b(?! IF NOT EXISTS)", up) == []
        assert "thumb_state VARCHAR(16) NOT NULL DEFAULT 'none'" in up
        assert "CHECK (thumb_state IN ('pending', 'ready', 'failed', 'none'))" in up
        assert "IF NOT EXISTS (\n        SELECT 1 FROM pg_constraint" in up
        assert "WHERE thumb_state = 'pending'" in up
        # 000131 created the bytes, type and poster columns; this one does not again.
        assert "ADD COLUMN IF NOT EXISTS thumb BYTEA" not in up

    def test_down_reverses_up(self):
        down = DOWN.read_text()
        for column in (
            "thumb_state",
            "thumb_size",
            "thumb_sha256",
            "thumb_error",
            "thumb_attempts",
            "thumb_lease_until",
            "thumb_updated_at",
        ):
            assert f"DROP COLUMN IF EXISTS {column}" in down
        assert "DROP INDEX IF EXISTS idx_forge_notification_attachments_thumb_pending" in down
        assert "DROP CONSTRAINT IF EXISTS forge_notification_attachments_thumb_state_check" in down
        assert "SET thumb = NULL" in down
