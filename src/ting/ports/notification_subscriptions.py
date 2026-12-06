"""Notification subscription repository port.

An owner's notification subscriptions: the Telegram chat a bot command comes from, and the
webhooks an owner's notifications are delivered to (one per owner and URL).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any
from uuid import UUID

from ting.domain.notification_subscriptions import NotificationSubscription


class NotificationSubscriptionRepository(ABC):
    """Stores an owner's notification subscriptions."""

    @abstractmethod
    async def find_owner_by_telegram_chat_id(self, chat_id: str) -> str | None:
        """Return the owner_id for a telegram subscription matching *chat_id*, or None."""
        raise NotImplementedError

    @abstractmethod
    async def list_for_owner(
        self, owner_id: str, *, channel: str | None = None, enabled_only: bool = False
    ) -> list[NotificationSubscription]:
        """The subscriptions of *owner_id*, oldest first; of one channel when *channel* is set."""
        raise NotImplementedError

    @abstractmethod
    async def upsert_webhook(
        self, owner_id: str, config: dict[str, Any], *, enabled: bool
    ) -> tuple[NotificationSubscription, bool]:
        """Store the owner's webhook for ``config["url"]``; True when it is new.

        A webhook the owner already has for that URL takes *config* and *enabled* in place,
        in one statement, so two calls for the same URL leave one row.
        """
        raise NotImplementedError

    @abstractmethod
    async def get_webhook(
        self, owner_id: str, subscription_id: UUID
    ) -> NotificationSubscription | None:
        """The owner's webhook subscription, or None (no such row, or another owner's)."""
        raise NotImplementedError

    @abstractmethod
    async def update_webhook(
        self, owner_id: str, subscription_id: UUID, *, config: dict[str, Any], enabled: bool
    ) -> NotificationSubscription | None:
        """Replace the config and enabled of the owner's webhook; None when there is none.

        Raises ``SubscriptionConflictError`` when the owner has another webhook for the URL.
        """
        raise NotImplementedError

    @abstractmethod
    async def delete_webhook(self, owner_id: str, subscription_id: UUID) -> bool:
        """Delete the owner's webhook subscription; False when there is no such row."""
        raise NotImplementedError
