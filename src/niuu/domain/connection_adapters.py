"""Which adapter classes a stored integration connection may name.

A connection holds a class path that the process imports and constructs with the
owner's credential. Only classes the platform ships, and classes the operator
declared (catalog definitions, seeded connections, configured channels and
sinks), are ever imported.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

BUILTIN_CONNECTION_ADAPTERS: frozenset[str] = frozenset(
    {
        "niuu.adapters.notifications.slack.SlackNotificationSink",
        "niuu.adapters.notifications.telegram.TelegramNotificationAdapter",
        "niuu.adapters.notifications.telegram.TelegramNotificationSink",
        "niuu.adapters.notifications.webhook.WebhookNotificationAdapter",
        "niuu.adapters.notifications.webhook.WebhookNotificationSink",
        "niuu.adapters.outbound.github.GitHubProvider",
        "niuu.adapters.outbound.gitlab.GitLabProvider",
        "ting.adapters.jira.JiraTrackerAdapter",
        "ting.adapters.linear.LinearTrackerAdapter",
        # Paths the Ting channels had before they moved; saved rows still name them.
        "ting.adapters.telegram_notification.TelegramNotificationAdapter",
        "ting.adapters.webhook_notification.WebhookNotificationAdapter",
        "volundr.adapters.outbound.github.GitHubProvider",
        "volundr.adapters.outbound.gitlab.GitLabProvider",
        "volundr.adapters.outbound.jira.JiraAdapter",
        "volundr.adapters.outbound.linear.LinearAdapter",
    }
)


class UnapprovedAdapterError(ValueError):
    """A connection names a class that neither ships nor was declared."""


class ConnectionAdapters:
    """The adapter classes this process may load for a connection."""

    def __init__(self, declared: Iterable[str] = ()) -> None:
        self._approved = BUILTIN_CONNECTION_ADAPTERS | {path for path in declared if path}

    @classmethod
    def declared_by(cls, *sources: Iterable[Any]) -> ConnectionAdapters:
        """Approve the ``adapter`` of every catalog definition or seed in ``sources``."""
        return cls(item.adapter for source in sources for item in source)

    def require(self, adapter: str) -> str:
        """Return ``adapter``, or raise before anything is imported.

        Raises:
            UnapprovedAdapterError: The class path was not shipped or declared.
        """
        if adapter not in self._approved:
            raise UnapprovedAdapterError(
                f"Adapter {adapter!r} is not one this platform ships or the operator "
                "declared. Declare it in the integration catalog, or delete the connection."
            )
        return adapter
