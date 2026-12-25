"""PostgreSQL adapter for an owner's notification subscriptions."""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import asyncpg

from ting.domain.notification_subscriptions import (
    NotificationSubscription,
    SubscriptionConflictError,
)
from ting.ports.notification_subscriptions import NotificationSubscriptionRepository


class PostgresNotificationSubscriptionRepository(NotificationSubscriptionRepository):
    """Reads and writes notification_subscriptions via asyncpg."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def find_owner_by_telegram_chat_id(self, chat_id: str) -> str | None:
        row = await self._pool.fetchrow(
            """
            SELECT owner_id
            FROM notification_subscriptions
            WHERE channel = 'telegram'
              AND config->>'chat_id' = $1
              AND enabled = true
            LIMIT 1
            """,
            chat_id,
        )
        if row is None:
            return None
        return row["owner_id"]

    async def list_for_owner(
        self, owner_id: str, *, channel: str | None = None, enabled_only: bool = False
    ) -> list[NotificationSubscription]:
        rows = await self._pool.fetch(
            """
            SELECT id, owner_id, channel, config, enabled, created_at
            FROM notification_subscriptions
            WHERE owner_id = $1
              AND ($2::text IS NULL OR channel = $2)
              AND (NOT $3 OR enabled = true)
            ORDER BY created_at, id
            """,
            owner_id,
            channel,
            enabled_only,
        )
        return [_subscription(row) for row in rows]

    async def upsert_webhook(
        self, owner_id: str, config: dict[str, Any], *, enabled: bool
    ) -> tuple[NotificationSubscription, bool]:
        # xmax is 0 on a row the statement inserted, and set on one it updated.
        row = await self._pool.fetchrow(
            """
            INSERT INTO notification_subscriptions (owner_id, channel, config, enabled)
            VALUES ($1, 'webhook', $2::jsonb, $3)
            ON CONFLICT (owner_id, (config->>'url')) WHERE channel = 'webhook'
            DO UPDATE SET config = EXCLUDED.config, enabled = EXCLUDED.enabled
            RETURNING id, owner_id, channel, config, enabled, created_at, (xmax = 0) AS created
            """,
            owner_id,
            json.dumps(config),
            enabled,
        )
        return _subscription(row), bool(row["created"])

    async def get_webhook(
        self, owner_id: str, subscription_id: UUID
    ) -> NotificationSubscription | None:
        row = await self._pool.fetchrow(
            """
            SELECT id, owner_id, channel, config, enabled, created_at
            FROM notification_subscriptions
            WHERE id = $1 AND owner_id = $2 AND channel = 'webhook'
            """,
            subscription_id,
            owner_id,
        )
        return None if row is None else _subscription(row)

    async def update_webhook(
        self, owner_id: str, subscription_id: UUID, *, config: dict[str, Any], enabled: bool
    ) -> NotificationSubscription | None:
        try:
            row = await self._pool.fetchrow(
                """
                UPDATE notification_subscriptions
                SET config = $3::jsonb, enabled = $4
                WHERE id = $1 AND owner_id = $2 AND channel = 'webhook'
                RETURNING id, owner_id, channel, config, enabled, created_at
                """,
                subscription_id,
                owner_id,
                json.dumps(config),
                enabled,
            )
        except asyncpg.UniqueViolationError as exc:
            raise SubscriptionConflictError(
                "you already have a webhook subscription for that url; update or delete it"
            ) from exc
        return None if row is None else _subscription(row)

    async def delete_webhook(self, owner_id: str, subscription_id: UUID) -> bool:
        status = await self._pool.execute(
            """
            DELETE FROM notification_subscriptions
            WHERE id = $1 AND owner_id = $2 AND channel = 'webhook'
            """,
            subscription_id,
            owner_id,
        )
        return status == "DELETE 1"


def _subscription(row: Any) -> NotificationSubscription:
    config = row["config"]
    if isinstance(config, str):
        config = json.loads(config)
    return NotificationSubscription(
        id=row["id"],
        owner_id=row["owner_id"],
        channel=row["channel"],
        config=dict(config or {}),
        enabled=row["enabled"],
        created_at=row["created_at"],
    )
