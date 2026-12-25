"""Signed, expiring links to a notification's StandBy image (LEX-3052 r1).

The phone's notification service extension stores a slide's thumbnail from the URL
an alert carries, and it holds no Forge credential. So the node that stores the
image signs a short-lived link to that one rendition when it serves the feed, and
checks the signature itself when the link is fetched: an HMAC-SHA256 over the
notification id, the ``standby`` variant and the expiry, with a key only this node
holds. A link opens nothing else: not the original image, not another rendition,
not another notification, and nothing after it expires.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID

from niuu.domain.notifications import (
    NOTIFICATION_IMAGE_STANDBY_VARIANT,
    notification_standby_link,
)

#: The longest a link may live: an alert's thumbnail is fetched when it arrives.
STANDBY_LINK_MAX_TTL_SECONDS = 900


class StandbyLinkError(Exception):
    """The link is malformed, forged, for another notification, or expired."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


class StandbyImageLinks:
    """Signs and checks StandBy image links with this node's key."""

    def __init__(
        self,
        key: bytes,
        *,
        ttl_seconds: int,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        if len(key) < 16:
            raise ValueError("A StandBy link key needs at least 16 bytes")
        if not 0 < ttl_seconds <= STANDBY_LINK_MAX_TTL_SECONDS:
            raise ValueError(
                f"StandBy link ttl_seconds must be within 1..{STANDBY_LINK_MAX_TTL_SECONDS}"
            )
        self._key = key
        self._ttl = ttl_seconds
        self._clock = clock

    def _signature(self, notification_id: UUID, expires: int) -> str:
        message = f"{notification_id}\n{NOTIFICATION_IMAGE_STANDBY_VARIANT}\n{expires}"
        digest = hmac.new(self._key, message.encode("utf-8"), hashlib.sha256).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")

    def link(self, notification_id: UUID) -> str:
        """The Forge-relative link to ``notification_id``'s StandBy rendition."""
        expires = int(self._clock().timestamp()) + self._ttl
        return notification_standby_link(
            notification_id, expires=expires, signature=self._signature(notification_id, expires)
        )

    def verify(self, notification_id: UUID, expires: int, signature: str) -> None:
        """Raise :class:`StandbyLinkError` unless this node signed this link and it
        has not expired."""
        expected = self._signature(notification_id, expires)
        if not hmac.compare_digest(expected.encode("ascii"), signature.encode("utf-8")):
            raise StandbyLinkError("The StandBy image link is not valid")
        if self._clock().timestamp() > expires:
            raise StandbyLinkError("The StandBy image link has expired")
