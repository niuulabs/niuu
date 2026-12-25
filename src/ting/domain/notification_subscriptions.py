"""An owner's notification subscriptions: where else their notifications go, and which.

A subscription is a row of ``notification_subscriptions``: an owner, a channel and that
channel's config. A ``webhook`` subscription receives the owner's notifications as signed
JSON POSTs (``niuu.adapters.notifications.webhook.WebhookNotificationAdapter``); its config
is ``url``, ``secret``, and optionally ``headers`` and ``event_types``.

``event_types`` narrows what a subscription receives. Absent, it receives every notification
of its owner. Set, it receives a notification whose ``event_type`` equals an entry, or starts
with an entry that ends in ``.`` or ``*`` (``workflow.`` and ``workflow.*`` both match
``workflow.step.closed``).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from niuu.ports.notification_channel import Notification, NotificationChannel

#: The channel a webhook subscription delivers through.
CHANNEL_WEBHOOK = "webhook"

#: What a redacted secret (and header value) reads as.
REDACTED = "***"

#: Headers the webhook sets itself; a subscription cannot replace them.
_RESERVED_HEADERS = frozenset({"content-type", "x-niuu-signature"})


class InvalidSubscriptionError(ValueError):
    """A subscription's config is not one its channel can deliver with; says why."""


class SubscriptionConflictError(ValueError):
    """The owner already has a webhook subscription for that URL."""


@dataclass(frozen=True)
class NotificationSubscription:
    """One of an owner's notification subscriptions."""

    id: UUID
    owner_id: str
    channel: str
    config: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True
    created_at: datetime | None = None

    @property
    def event_types(self) -> tuple[str, ...] | None:
        """The event types it receives; None when it receives every notification."""
        types = self.config.get("event_types")
        if types is None:
            return None
        return tuple(str(entry) for entry in types)

    def redacted_config(self) -> dict[str, Any]:
        """The config as its owner reads it back: the secret and header values redacted."""
        config = dict(self.config)
        if "secret" in config:
            config["secret"] = REDACTED
        headers = config.get("headers")
        if isinstance(headers, Mapping):
            config["headers"] = dict.fromkeys(headers, REDACTED)
        return config


def event_type_matches(event_type: str, event_types: Iterable[str] | None) -> bool:
    """Whether a subscription with ``event_types`` receives a notification of ``event_type``.

    None receives everything. An entry matches its exact type, and an entry that ends in
    ``.`` or ``*`` matches every type that starts with it (without the ``*``).
    """
    if event_types is None:
        return True
    for entry in event_types:
        if entry == event_type:
            return True
        if entry.endswith("*") and event_type.startswith(entry[:-1]):
            return True
        if entry.endswith(".") and event_type.startswith(entry):
            return True
    return False


class SubscribedChannel(NotificationChannel):
    """A subscription's channel: delivers only the notifications its ``event_types`` match."""

    def __init__(self, channel: NotificationChannel, event_types: Sequence[str] | None) -> None:
        self._channel = channel
        self._event_types = tuple(event_types) if event_types is not None else None

    @property
    def channel(self) -> NotificationChannel:
        return self._channel

    def should_notify(self, notification: Notification) -> bool:
        return event_type_matches(
            notification.event_type, self._event_types
        ) and self._channel.should_notify(notification)

    async def send(self, notification: Notification) -> None:
        await self._channel.send(notification)


def webhook_config(config: Mapping[str, Any], *, allow_http: bool) -> dict[str, Any]:
    """A webhook subscription's config, checked; raises ``InvalidSubscriptionError``.

    ``url`` is an absolute ``https`` URL (``http`` too when ``allow_http``, for development),
    ``secret`` a non-empty string, ``event_types`` (optional) a non-empty list of non-empty
    strings, and ``headers`` (optional) string names to string values, other than the
    headers the webhook sets itself.
    """
    unknown = sorted(set(config) - {"url", "secret", "event_types", "headers"})
    if unknown:
        raise InvalidSubscriptionError(
            f"a webhook subscription's config takes url, secret, event_types and headers; "
            f"not {', '.join(unknown)}"
        )
    checked: dict[str, Any] = {
        "url": _url(config.get("url"), allow_http=allow_http),
        "secret": _secret(config.get("secret")),
    }
    if config.get("event_types") is not None:
        checked["event_types"] = _event_types(config["event_types"])
    if config.get("headers") is not None:
        checked["headers"] = _headers(config["headers"])
    return checked


def _url(value: Any, *, allow_http: bool) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidSubscriptionError("url is required: the https URL the webhook POSTs to")
    url = value.strip()
    parts = urlsplit(url)
    schemes = ("https", "http") if allow_http else ("https",)
    if parts.scheme not in schemes or not parts.hostname:
        allowed = "an https or http" if allow_http else "an https"
        raise InvalidSubscriptionError(f"url must be {allowed} URL with a host")
    return url


def _secret(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidSubscriptionError(
            "secret is required: every delivery is signed with it (X-Niuu-Signature)"
        )
    return value


def _event_types(value: Any) -> list[str]:
    if not isinstance(value, list) or not value:
        raise InvalidSubscriptionError(
            "event_types must be a non-empty list of event types; omit it to receive every "
            "notification"
        )
    types: list[str] = []
    for entry in value:
        if not isinstance(entry, str) or not entry.strip():
            raise InvalidSubscriptionError("every entry of event_types must be a non-empty string")
        types.append(entry.strip())
    return types


def _headers(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise InvalidSubscriptionError("headers must be an object of header names to values")
    headers: dict[str, str] = {}
    for name, header_value in value.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(header_value, str):
            raise InvalidSubscriptionError("headers must map non-empty names to string values")
        if name.strip().lower() in _RESERVED_HEADERS:
            raise InvalidSubscriptionError(f"header {name!r} is set by the webhook itself")
        headers[name.strip()] = header_value
    return headers
