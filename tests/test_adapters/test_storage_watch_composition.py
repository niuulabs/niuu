"""Config and composition of the storage watch and the legacy image backfill (LEX-3065)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from volundr.adapters.outbound.postgres_notifications import (
    PostgresLegacyImageBackfillRepository,
)
from volundr.adapters.outbound.postgres_storage_watch import PostgresStorageWatchStateRepository
from volundr.config import NotificationStorageWatchConfig, Settings
from volundr.domain.notification_ports import LegacyImageBackfillRepository
from volundr.domain.presented_files import PresentedFileQuota
from volundr.domain.services.notification_image_backfill import NotificationImageBackfill
from volundr.domain.services.storage_watch import StorageWatch
from volundr.domain.storage_watch import StorageWatchStateRepository
from volundr.notification_composition import (
    STORAGE_WATCH_SENDER,
    create_image_backfill,
    create_storage_watch,
)


class TestConfig:
    def test_defaults_follow_the_design(self):
        watch = Settings().notifications.storage_watch
        assert watch.enabled is True
        assert watch.threshold_percent == 80.0
        assert watch.owner_id == "dev-user"
        assert 0 <= watch.run_hour_utc <= 23
        backfill = Settings().notifications.attachments.image_backfill
        assert backfill.enabled is True
        assert backfill.batch_size >= 1

    @pytest.mark.parametrize(
        "fields",
        [
            {"run_hour_utc": 24},
            {"threshold_percent": 0},
            {"threshold_percent": 100},
            {"owner_id": ""},
            {"retry_seconds": 0},
        ],
    )
    def test_invalid_values_are_refused(self, fields):
        with pytest.raises(ValidationError):
            NotificationStorageWatchConfig(**fields)


def _service(resolver=None):
    service = MagicMock()
    service.attachment_resolver = resolver
    return service


class TestComposition:
    def test_the_watch_needs_a_store_a_quota_and_the_feed(self):
        store, quota = MagicMock(), PresentedFileQuota(10)
        settings = Settings()
        assert (
            create_storage_watch(
                settings, MagicMock(), store=None, quota=quota, notifications=_service()
            )
            is None
        )
        assert (
            create_storage_watch(
                settings, MagicMock(), store=store, quota=None, notifications=_service()
            )
            is None
        )
        assert (
            create_storage_watch(
                settings, MagicMock(), store=store, quota=quota, notifications=None
            )
            is None
        )
        built = create_storage_watch(
            settings, MagicMock(), store=store, quota=quota, notifications=_service()
        )
        assert isinstance(built, StorageWatch)

    def test_the_watch_is_off_when_disabled(self):
        off = Settings(notifications={"storage_watch": {"enabled": False}})
        assert (
            create_storage_watch(
                off,
                MagicMock(),
                store=MagicMock(),
                quota=PresentedFileQuota(10),
                notifications=_service(),
            )
            is None
        )

    async def test_the_watch_sends_through_the_feed_as_a_system_notice(self):
        recorded = {}

        async def record_system_notice(**kwargs):
            recorded.update(kwargs)
            return True

        service = SimpleNamespace(record_system_notice=record_system_notice)
        settings = Settings(
            notifications={"storage_watch": {"owner_id": "owner-x", "tenant_id": "t1"}}
        )
        watch = create_storage_watch(
            settings,
            MagicMock(),
            store=MagicMock(),
            quota=PresentedFileQuota(10),
            notifications=service,
        )
        draft = MagicMock()
        assert await watch._send(draft, "key-1") is True
        assert recorded == {
            "owner_id": "owner-x",
            "tenant_id": "t1",
            "draft": draft,
            "dedupe_key": "key-1",
            "sender_name": STORAGE_WATCH_SENDER,
            "metadata": {"system": "storage_watch"},
        }

    def test_the_backfill_needs_the_attachment_resolver(self):
        settings = Settings()
        assert (
            create_image_backfill(
                settings, MagicMock(), notifications=None, thumbnail_scheduler=None
            )
            is None
        )
        assert (
            create_image_backfill(
                settings, MagicMock(), notifications=_service(None), thumbnail_scheduler=None
            )
            is None
        )
        built = create_image_backfill(
            settings, MagicMock(), notifications=_service(MagicMock()), thumbnail_scheduler=None
        )
        assert isinstance(built, NotificationImageBackfill)

    def test_the_backfill_is_off_when_disabled(self):
        off = Settings(notifications={"attachments": {"image_backfill": {"enabled": False}}})
        assert (
            create_image_backfill(
                off, MagicMock(), notifications=_service(MagicMock()), thumbnail_scheduler=None
            )
            is None
        )


class RecordingStates(StorageWatchStateRepository):
    """A configured state adapter (r2 item 5: adapters are selected from config)."""

    def __init__(self, pool, **kwargs) -> None:
        self.pool, self.kwargs = pool, kwargs

    async def load(self, name):
        raise NotImplementedError

    async def save(self, state):
        raise NotImplementedError


class RecordingImages(LegacyImageBackfillRepository):
    def __init__(self, pool, **kwargs) -> None:
        self.pool, self.kwargs = pool, kwargs

    async def list_unmapped(self, *, after, limit):
        raise NotImplementedError

    async def insert_attachment(self, notification_id, attachment):
        raise NotImplementedError


class TestAdaptersFromConfig:
    def test_the_defaults_are_the_postgres_adapters(self):
        pool = MagicMock()
        watch = create_storage_watch(
            Settings(),
            pool,
            store=MagicMock(),
            quota=PresentedFileQuota(10),
            notifications=_service(),
        )
        assert isinstance(watch._states, PostgresStorageWatchStateRepository)
        backfill = create_image_backfill(
            Settings(), pool, notifications=_service(MagicMock()), thumbnail_scheduler=None
        )
        assert isinstance(backfill._images, PostgresLegacyImageBackfillRepository)
        assert backfill.health()["max_row_failures"] == 3

    def test_a_configured_class_gets_the_pool_and_its_kwargs(self):
        here = f"{__name__}"
        settings = Settings(
            notifications={
                "storage_watch": {"adapter": f"{here}.RecordingStates", "kwargs": {"a": 1}},
                "attachments": {
                    "image_backfill": {
                        "adapter": f"{here}.RecordingImages",
                        "kwargs": {"b": 2},
                        "max_row_failures": 5,
                    }
                },
            }
        )
        pool = MagicMock()
        watch = create_storage_watch(
            settings,
            pool,
            store=MagicMock(),
            quota=PresentedFileQuota(10),
            notifications=_service(),
        )
        assert isinstance(watch._states, RecordingStates)
        assert (watch._states.pool, watch._states.kwargs) == (pool, {"a": 1})
        backfill = create_image_backfill(
            settings, pool, notifications=_service(MagicMock()), thumbnail_scheduler=None
        )
        assert isinstance(backfill._images, RecordingImages)
        assert (backfill._images.pool, backfill._images.kwargs) == (pool, {"b": 2})
        assert backfill.health()["max_row_failures"] == 5

    def test_a_class_that_is_not_the_port_is_fatal(self):
        wrong = Settings(
            notifications={"storage_watch": {"adapter": f"{__name__}.RecordingImages"}}
        )
        with pytest.raises(TypeError, match="StorageWatchStateRepository"):
            create_storage_watch(
                wrong,
                MagicMock(),
                store=MagicMock(),
                quota=PresentedFileQuota(10),
                notifications=_service(),
            )
        wrong = Settings(
            notifications={
                "attachments": {"image_backfill": {"adapter": f"{__name__}.RecordingStates"}}
            }
        )
        with pytest.raises(TypeError, match="LegacyImageBackfillRepository"):
            create_image_backfill(
                wrong, MagicMock(), notifications=_service(MagicMock()), thumbnail_scheduler=None
            )
