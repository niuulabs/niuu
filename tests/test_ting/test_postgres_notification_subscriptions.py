"""PostgresNotificationSubscriptionRepository with a mocked asyncpg pool."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import asyncpg
import pytest

from ting.adapters.postgres_notification_subscriptions import (
    PostgresNotificationSubscriptionRepository,
)
from ting.domain.notification_subscriptions import SubscriptionConflictError

CONFIG = {"url": "https://hooks.example.com/ting", "secret": "s", "event_types": ["workflow."]}


def _row(config: object) -> dict:
    return {
        "id": uuid4(),
        "owner_id": "owner-1",
        "channel": "webhook",
        "config": config,
        "enabled": True,
        "created_at": datetime.now(UTC),
    }


@pytest.fixture
def pool() -> MagicMock:
    pool = MagicMock()
    pool.fetchrow = AsyncMock(return_value=None)
    pool.fetch = AsyncMock(return_value=[])
    pool.execute = AsyncMock(return_value="DELETE 0")
    return pool


async def test_upsert_stores_the_config_as_json_and_says_whether_it_was_new(
    pool: MagicMock,
) -> None:
    pool.fetchrow = AsyncMock(return_value=_row(json.dumps(CONFIG)) | {"created": True})

    row, created = await PostgresNotificationSubscriptionRepository(pool).upsert_webhook(
        "owner-1", CONFIG, enabled=True
    )

    sql, *params = pool.fetchrow.call_args.args
    assert "ON CONFLICT (owner_id, (config->>'url')) WHERE channel = 'webhook'" in sql
    assert params == ["owner-1", json.dumps(CONFIG), True]
    assert created is True
    assert row.config == CONFIG
    assert row.event_types == ("workflow.",)

    pool.fetchrow = AsyncMock(return_value=_row(CONFIG) | {"created": False})
    _, created = await PostgresNotificationSubscriptionRepository(pool).upsert_webhook(
        "owner-1", CONFIG, enabled=True
    )
    assert created is False


async def test_get_and_update_are_of_the_owners_webhook_only(pool: MagicMock) -> None:
    repository = PostgresNotificationSubscriptionRepository(pool)
    subscription_id = uuid4()

    assert await repository.get_webhook("owner-1", subscription_id) is None
    assert (
        await repository.update_webhook("owner-1", subscription_id, config=CONFIG, enabled=False)
        is None
    )
    sql, *params = pool.fetchrow.call_args.args
    assert "owner_id = $2 AND channel = 'webhook'" in sql
    assert params == [subscription_id, "owner-1", json.dumps(CONFIG), False]

    pool.fetchrow = AsyncMock(return_value=_row(CONFIG))
    assert (await repository.get_webhook("owner-1", subscription_id)).config == CONFIG


async def test_an_update_to_a_url_the_owner_has_is_a_conflict(pool: MagicMock) -> None:
    pool.fetchrow = AsyncMock(side_effect=asyncpg.UniqueViolationError("duplicate key"))

    with pytest.raises(SubscriptionConflictError):
        await PostgresNotificationSubscriptionRepository(pool).update_webhook(
            "owner-1", uuid4(), config=CONFIG, enabled=True
        )


async def test_list_filters_by_owner_channel_and_enabled(pool: MagicMock) -> None:
    pool.fetch = AsyncMock(return_value=[_row(CONFIG), _row(None)])

    rows = await PostgresNotificationSubscriptionRepository(pool).list_for_owner(
        "owner-1", channel="webhook", enabled_only=True
    )

    assert pool.fetch.call_args.args[1:] == ("owner-1", "webhook", True)
    assert [row.config for row in rows] == [CONFIG, {}]


async def test_delete_is_only_of_the_owners_row(pool: MagicMock) -> None:
    repository = PostgresNotificationSubscriptionRepository(pool)
    subscription_id = uuid4()

    assert await repository.delete_webhook("owner-1", subscription_id) is False
    pool.execute = AsyncMock(return_value="DELETE 1")
    assert await repository.delete_webhook("owner-1", subscription_id) is True

    sql, *params = pool.execute.call_args.args
    assert "owner_id = $2" in sql
    assert params == [subscription_id, "owner-1"]
