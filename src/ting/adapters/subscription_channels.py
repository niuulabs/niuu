"""An owner's webhook notification subscriptions, resolved as notification channels.

Each enabled ``webhook`` row of ``notification_subscriptions`` becomes a
:class:`~niuu.adapters.notifications.webhook.WebhookNotificationAdapter` that POSTs to the
row's ``url``, signed with its ``secret``, wrapped so it receives only the notifications the
row's ``event_types`` match. The channels share one HTTP client, closed with the resolver.
"""

from __future__ import annotations

import httpx

from niuu.adapters.notifications.delivery_http import DEFAULT_TIMEOUT_SECONDS
from niuu.adapters.notifications.webhook import WebhookNotificationAdapter
from niuu.ports.channel_resolver import ChannelResolverPort, NotificationChannelUnavailableError
from niuu.ports.notification_channel import NotificationChannel
from ting.domain.notification_subscriptions import (
    CHANNEL_WEBHOOK,
    InvalidSubscriptionError,
    NotificationSubscription,
    SubscribedChannel,
    webhook_config,
)
from ting.ports.notification_subscriptions import NotificationSubscriptionRepository


class SubscriptionChannelResolver(ChannelResolverPort):
    """Resolve an owner's enabled webhook subscriptions as channels.

    A stored row that is not a webhook config Ting can deliver with (written around the
    API) raises :class:`NotificationChannelUnavailableError`, naming the row: it is fixed or
    deleted, never skipped.
    """

    def __init__(
        self,
        subscriptions: NotificationSubscriptionRepository,
        *,
        client: httpx.AsyncClient | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._subscriptions = subscriptions
        self._client = client or httpx.AsyncClient(timeout=timeout)

    async def for_owner(self, owner_id: str) -> list[NotificationChannel]:
        rows = await self._subscriptions.list_for_owner(
            owner_id, channel=CHANNEL_WEBHOOK, enabled_only=True
        )
        return [self._channel(row) for row in rows]

    def _channel(self, row: NotificationSubscription) -> NotificationChannel:
        try:
            # Stored rows were checked on create; http is accepted here so a row created in
            # development still delivers to where its owner pointed it.
            config = webhook_config(row.config, allow_http=True)
        except InvalidSubscriptionError as exc:
            raise NotificationChannelUnavailableError(
                f"Webhook subscription {row.id} cannot deliver: {exc}; fix or delete it"
            ) from None
        webhook = WebhookNotificationAdapter(
            config["url"],
            secret=config["secret"],
            headers=config.get("headers"),
            client=self._client,
        )
        return SubscribedChannel(webhook, config.get("event_types"))

    async def close(self) -> None:
        await self._client.aclose()
