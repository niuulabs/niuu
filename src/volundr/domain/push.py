"""Apple push domain: what Forge pushes to the Lexi app, and the exact payloads.

A device registers one token per *kind* (see :class:`PushTokenKind`). For every
notification the Guild records, the push gateway sends:

- an **alert** (``apns-push-type: alert``) that opens the notification in the app;
- a **Live Activity** update (``liveactivity``) carrying the newest notifications,
  or a push-to-start when no activity is running;
- a **widget** reload (``widgets``);
- a silent **background** push (``background``) that lets iOS wake the app.

Apart from the feed, a resident that wants to speak to its owner asks the gateway to
ring the phone: a **VoIP** push (``voip``) whose body is the ``call.request`` frame the
app also takes over its agent-service socket (:func:`validate_call_request`). iOS cuts
off an app that gets a VoIP push without reporting a call, so nothing else is ever sent
as one.

The payload shapes below are a wire contract with the app (its Swift
``ForgeNotificationsActivityContent`` and its deep-link parser), so the limits and
key names are constants here, not configuration. Everything in this module is pure.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal
from urllib.parse import quote, urlencode

from niuu.domain.notifications import notification_image_url

# -- Contract with the app ------------------------------------------------------

#: Swift's ``JSONDecoder`` default date strategy: seconds since 2001-01-01T00:00:00Z.
SWIFT_REFERENCE_DATE_UNIX = 978_307_200
#: ``ForgeNotificationsActivityContent.maxItems``.
LIVE_ACTIVITY_MAX_ITEMS = 3
#: ``ForgeNotificationsActivityContent.titleLimit`` / ``nameLimit``: the Swift
#: initialiser cuts longer values, so the server stays within them.
LIVE_ACTIVITY_TITLE_CHARS = 90
LIVE_ACTIVITY_SESSION_NAME_CHARS = 40
#: The ActivityKit attributes type a push-to-start names.
LIVE_ACTIVITY_ATTRIBUTES_TYPE = "ForgeNotificationsActivityAttributes"
#: APNs refuses a larger payload (alert, Live Activity and widget pushes alike).
APNS_MAX_PAYLOAD_BYTES = 4096
#: A feed item's ``image_state`` while its node is still copying the image.
IMAGE_PENDING_STATE = "pending"
#: APNs refuses a longer ``apns-collapse-id``.
APNS_MAX_COLLAPSE_ID_BYTES = 64

#: Why a background push was sent, as the app reads it (``forge.reason``).
BACKGROUND_REASON = "notification"
#: A question changed state (LEX-1932): ``forge.question`` says how.
QUESTION_STATE_REASON = "question_state"
#: Topic suffixes APNs requires for the non-alert push types.
LIVE_ACTIVITY_TOPIC_SUFFIX = ".push-type.liveactivity"
WIDGETS_TOPIC_SUFFIX = ".push-type.widgets"
VOIP_TOPIC_SUFFIX = ".voip"

#: The one frame a VoIP push carries: the app's ``AgentServiceInbound`` call request.
CALL_REQUEST_TYPE = "call.request"
#: The longest spoken text a call request may carry (``NotificationSpeak.text``).
CALL_TEXT_MAX_CHARS = 600
#: The largest ``POST /push/call`` body taken; APNs refuses a larger payload anyway.
CALL_BODY_MAX_BYTES = APNS_MAX_PAYLOAD_BYTES
#: ``priority`` values the app knows.
CALL_PRIORITIES: frozenset[str] = frozenset({"now", "next_window"})
#: The text of the operator's test ring.
TEST_CALL_TEXT = "Test call"

#: APNs answers that mean "this token will never work again": the token is deleted.
APNS_GONE_STATUS = 410
APNS_DEAD_TOKEN_REASONS: frozenset[str] = frozenset(
    {"BadDeviceToken", "Unregistered", "ExpiredToken"}
)
#: The provider JWT was refused as stale; a fresh one may be accepted.
APNS_EXPIRED_PROVIDER_TOKEN = "ExpiredProviderToken"
#: APNs statuses: accepted, throttled, and the first server-error status.
APNS_ACCEPTED_STATUS = 200
APNS_TOO_MANY_REQUESTS_STATUS = 429
APNS_SERVER_ERROR_STATUS = 500
#: ``apns-priority``: deliver immediately, or when power allows.
APNS_PRIORITY_IMMEDIATE = 10
APNS_PRIORITY_POWER_SAVING = 5


class PushTokenKind(StrEnum):
    """What a registered token can receive."""

    #: The app's device token: user-visible alerts.
    ALERT = "alert"
    #: The update token of one running Live Activity (``activity_id`` names it).
    LIVE_ACTIVITY = "live_activity"
    #: The push-to-start token: lets Forge start the Live Activity.
    LIVE_ACTIVITY_START = "live_activity_start"
    #: The widget extension's token: WidgetKit reloads.
    WIDGET = "widget"
    #: A widget token the app read itself (WidgetCenter.currentPushInfo) instead of the
    #: extension's handler. Stored and counted per environment so its source can be
    #: told apart; never pushed to (LEX-1186).
    WIDGET_FALLBACK = "widget_fallback"
    #: The app's PushKit token: only ever a ``call.request`` from a resident (or the
    #: operator's test ring), which iOS shows as an incoming call.
    VOIP = "voip"


#: Hex digits of a token's SHA-256 shown in logs: enough to tell two tokens apart,
#: never enough to recover one.
TOKEN_FINGERPRINT_HEX = 12


def token_fingerprint(token: str) -> str:
    """A short SHA-256 prefix of a push token, for logs that must compare tokens.

    The same recipe as the app's own log (LEX-1186): SHA-256 over the token's lowercase
    hex string as UTF-8, first 12 hex characters.
    """
    return hashlib.sha256(token.lower().encode()).hexdigest()[:TOKEN_FINGERPRINT_HEX]


class UnsupportedTokenKindError(ValueError):
    """This Forge cannot take this registration: a token kind only the push gateway
    uses, on a node that does not run it, or a token that names no app install."""


#: Why a registration's environment was assumed: none was sent, or one we do not know.
EnvironmentAssumed = Literal["missing", "unknown"]


class PushEnvironment(StrEnum):
    """Which APNs host issued a token: development installs use the sandbox."""

    SANDBOX = "sandbox"
    PRODUCTION = "production"


class ApnsPushType(StrEnum):
    """``apns-push-type`` values Forge sends."""

    ALERT = "alert"
    BACKGROUND = "background"
    LIVE_ACTIVITY = "liveactivity"
    WIDGETS = "widgets"
    VOIP = "voip"


class PushTestKind(StrEnum):
    """What an operator's test push sends; each goes to one kind of token."""

    ALERT = "alert"
    BACKGROUND = "background"
    LIVE_ACTIVITY = "live_activity"
    LIVE_ACTIVITY_START = "live_activity_start"
    WIDGET = "widget"
    #: A ``call.request`` saying "Test call": the phone rings, and Answer starts a call.
    VOIP = "voip"

    @property
    def token_kind(self) -> PushTokenKind:
        """The registered tokens this push goes to (a background push wakes the
        app through its alert token)."""
        if self is PushTestKind.BACKGROUND:
            return PushTokenKind.ALERT
        return PushTokenKind(self.value)


class LiveActivityEvent(StrEnum):
    UPDATE = "update"
    START = "start"


class InterruptionLevel(StrEnum):
    PASSIVE = "passive"
    ACTIVE = "active"
    TIME_SENSITIVE = "time-sensitive"


# -- Rich notifications (LEX-3059, design §5) --------------------------------------

#: Feed values of a notification's ``sensitivity`` and ``delivery`` (LEX-3057); a feed
#: without them (an older node, or the flag off) means the defaults.
SENSITIVITY_PRIVATE = "private"
DELIVERY_AUTO = "auto"
DELIVERY_ALERT = "alert"
DELIVERY_PASSIVE = "passive"
DELIVERY_SILENT = "silent"
KNOWN_DELIVERIES: frozenset[str] = frozenset(
    {DELIVERY_AUTO, DELIVERY_ALERT, DELIVERY_PASSIVE, DELIVERY_SILENT}
)
#: An attachment's feed ``role`` when it is the tap target.
PRIMARY_ROLE = "primary"
#: An attachment's feed ``state`` when Forge holds its bytes (else ``missing``).
READY_STATE = "ready"
#: ``thread-id`` of a notification sent with an explicit ``stream``: digests stack as one.
STREAM_THREAD_PREFIX = "stream:"
#: The private alert (design §5.3): the real title and summary never reach APNs.
PRIVATE_ALERT_TITLE = "Lexi"
PRIVATE_DOCUMENT_BODY = "New document from {agent}"
PRIVATE_NOTIFICATION_BODY = "New notification from {agent}"


def apns_topic(bundle_id: str, push_type: ApnsPushType) -> str:
    """The ``apns-topic`` for a push type: the bundle id, suffixed for non-alerts."""
    if push_type is ApnsPushType.LIVE_ACTIVITY:
        return bundle_id + LIVE_ACTIVITY_TOPIC_SUFFIX
    if push_type is ApnsPushType.WIDGETS:
        return bundle_id + WIDGETS_TOPIC_SUFFIX
    if push_type is ApnsPushType.VOIP:
        return bundle_id + VOIP_TOPIC_SUFFIX
    return bundle_id


@dataclass(frozen=True)
class ApnsPush:
    """One request to APNs: a token, its routing headers and the JSON payload."""

    token: str
    environment: PushEnvironment
    topic: str
    push_type: ApnsPushType
    priority: int
    payload: Mapping[str, Any]
    collapse_id: str | None = None
    #: Unix seconds after which APNs stops trying; ``None`` lets APNs decide.
    expiration: int | None = None

    def body(self) -> bytes:
        """The exact bytes sent, checked against the APNs payload limit."""
        encoded = json.dumps(self.payload, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
        if len(encoded) > APNS_MAX_PAYLOAD_BYTES:
            raise ValueError(
                f"APNs payload is {len(encoded)} bytes; the limit is {APNS_MAX_PAYLOAD_BYTES}"
            )
        return encoded


@dataclass(frozen=True)
class ApnsResult:
    """APNs' answer for one push. ``status_code`` is ``None`` when APNs was not reached."""

    status_code: int | None
    reason: str = ""
    apns_id: str = ""
    retry_after: float | None = None

    @property
    def accepted(self) -> bool:
        return self.status_code == APNS_ACCEPTED_STATUS

    @property
    def token_is_dead(self) -> bool:
        """APNs says the token is gone or was never valid: delete it."""
        return self.status_code == APNS_GONE_STATUS or self.reason in APNS_DEAD_TOKEN_REASONS

    @property
    def retryable(self) -> bool:
        """A later attempt can succeed: APNs unreachable, throttling or a server error."""
        if self.status_code is None:
            return True
        return (
            self.status_code == APNS_TOO_MANY_REQUESTS_STATUS
            or self.status_code >= APNS_SERVER_ERROR_STATUS
        )

    def describe(self) -> str:
        """A short, secret-free description for logs and delivery rows."""
        if self.accepted:
            return "accepted"
        if self.status_code is None:
            return f"not reached ({self.reason})" if self.reason else "not reached"
        if self.reason:
            return f"HTTP {self.status_code} {self.reason}"
        return f"HTTP {self.status_code}"


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _optional_text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _speak_priority(value: Any) -> str | None:
    """The ``speak`` object's priority; ``None`` without one (LEX-3067)."""
    if not isinstance(value, Mapping):
        return None
    return _optional_text(value.get("priority"))


def _positive_int(value: Any) -> int | None:
    return value if type(value) is int and value > 0 else None


@dataclass(frozen=True)
class AlertAttachment:
    """What an alert needs of one attachment (LEX-3059): never its bytes or URL."""

    index: int
    role: str
    kind: str
    name: str | None = None
    size: int | None = None
    #: A thumbnail is (or will be) served for it.
    thumb: bool = False
    #: ``ready`` when Forge holds the bytes; ``missing`` when pinning or the copy failed.
    state: str = READY_STATE

    @property
    def ready(self) -> bool:
        return self.state == READY_STATE

    def stored(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "role": self.role,
            "kind": self.kind,
            "name": self.name,
            "size": self.size,
            "thumb": self.thumb,
            "state": self.state,
        }


def _delivery(notification_id: str, value: Any) -> str:
    if value is None:
        return DELIVERY_AUTO
    if value not in KNOWN_DELIVERIES:
        raise ValueError(f"Feed item {notification_id} has an unknown delivery {value!r}")
    return str(value)


def _attachments(notification_id: str, value: Any) -> tuple[AlertAttachment, ...]:
    """The feed's ``attachments`` (``index``, ``role``, ``kind``, ``label``/``name``,
    ``size``, ``thumb_url``); raises ``ValueError`` on a malformed one."""
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ValueError(f"Feed item {notification_id} has malformed attachments")
    parsed: list[AlertAttachment] = []
    for entry in value:
        index = entry.get("index") if isinstance(entry, Mapping) else None
        if type(index) is not int or index < 0:
            raise ValueError(f"Feed item {notification_id} has an attachment without an index")
        parsed.append(
            AlertAttachment(
                index=index,
                role=str(entry.get("role") or ""),
                kind=str(entry.get("kind") or "other"),
                name=_optional_text(entry.get("label")) or _optional_text(entry.get("name")),
                size=_positive_int(entry.get("size")),
                # The feed's thumb_url, or the flag a stored delivery row keeps.
                thumb=bool(_optional_text(entry.get("thumb_url"))) or entry.get("thumb") is True,
                # A row stored before r2 kept no state: it was pushed as ready.
                state=_optional_text(entry.get("state")) or READY_STATE,
            )
        )
    return tuple(parsed)


@dataclass(frozen=True)
class GuildNotification:
    """One notification as the Guild's merged feed serves it.

    ``instance_id`` is the Guild's id for the node that recorded it: the app keys a
    session by ``<instance_id>:<session_id>``. ``image_url`` / ``image_thumbnail_url``
    are the node-routed relative paths of its image: the feed's once the image is
    stored, and the same paths while the node is still copying it (the route then
    answers 404 until the copy is stored). A failed copy has none.
    """

    id: str
    instance_id: str
    seq: int
    owner_id: str
    kind: str
    severity: str
    source: str
    title: str
    body: str = ""
    session_id: str | None = None
    session_name: str | None = None
    #: The session's engine family (``claude``, ``codex``, …), as the feed reports it.
    engine: str | None = None
    turn_id: str | None = None
    created_at: datetime | None = None
    read: bool = False
    image_url: str | None = None
    image_thumbnail_url: str | None = None
    #: The org it belongs to (``None``: untenanted). Every push and count of it is that org's.
    tenant_id: str | None = None
    #: The question this item is or is about (LEX-1932): its alert collapses under it.
    question_ref: str | None = None
    #: The Forge project of its session (LEX-3052: the StandBy allowlist).
    project_id: str | None = None
    #: The stored image's upright size and alt text; ``None`` while it is being copied.
    image_width: int | None = None
    image_height: int | None = None
    image_alt: str | None = None
    #: LEX-3052 r1: the node's signed, expiring link to the StandBy rendition, which
    #: the phone fetches without credentials; ``None`` while copying or unsigned.
    image_standby_url: str | None = None
    #: The recording node's Guild slug and name (the agent registry's ``host``).
    instance_slug: str | None = None
    instance_name: str | None = None
    #: LEX-3057 rich fields as the feed serves them (LEX-3059 pushes them).
    correlation_id: str | None = None
    sensitivity: str = "normal"
    delivery: str = DELIVERY_AUTO
    #: The grouping key: the one sent, else the session id (as the feed serves it).
    stream: str | None = None
    supersedes: str | None = None
    attachments: tuple[AlertAttachment, ...] = ()
    #: The ``apns-collapse-id`` the gateway chose when it recorded the notification
    #: (a superseding one reuses the one it replaces); ``None`` before that.
    apns_collapse_id: str | None = None
    #: LEX-3067: the ``speak`` priority (``now``, ``next_window``) when it carries one.
    #: Only the priority: the gateway never sees or stores the words.
    speak_priority: str | None = None
    #: When a voice client reported it spoke it; its alert then goes out passive.
    spoken_at: datetime | None = None
    #: Whether the node's feed item carried the ``spoken_at`` key at all (r2). A node
    #: running an older Forge, or with rich notifications off, never reports it: its
    #: alerts are not held for a report that cannot come.
    reports_spoken: bool = False

    @property
    def private(self) -> bool:
        return self.sensitivity == SENSITIVITY_PRIVATE

    @property
    def explicit_stream(self) -> str | None:
        """The ``stream`` the sender named; ``None`` when it is the session default."""
        if self.stream is None or self.stream == self.session_id:
            return None
        return self.stream

    @property
    def ready_attachments(self) -> tuple[AlertAttachment, ...]:
        """The attachments whose bytes Forge holds (a missing one opens to nothing)."""
        return tuple(attachment for attachment in self.attachments if attachment.ready)

    @property
    def primary_attachment(self) -> AlertAttachment | None:
        """The tap target among the ready attachments: the one marked primary, else
        the first ready one; ``None`` when none is ready (the alert stays text)."""
        ready = self.ready_attachments
        for attachment in ready:
            if attachment.role == PRIMARY_ROLE:
                return attachment
        return ready[0] if ready else None

    @classmethod
    def from_feed_item(cls, item: Mapping[str, Any]) -> GuildNotification:
        """Parse a feed item; raises ``ValueError`` when it is not a notification."""
        notification_id, instance_id = item.get("id"), item.get("instance_id")
        owner_id, seq = item.get("owner_id"), item.get("seq")
        kind, title = item.get("kind"), item.get("title")
        if not isinstance(notification_id, str) or not notification_id:
            raise ValueError("Feed item has no id")
        if not isinstance(instance_id, str) or not instance_id:
            raise ValueError(f"Feed item {notification_id} has no instance_id")
        if not isinstance(owner_id, str) or not owner_id:
            raise ValueError(f"Feed item {notification_id} has no owner_id")
        if type(seq) is not int:
            raise ValueError(f"Feed item {notification_id} has no seq")
        if not isinstance(kind, str) or not kind or not isinstance(title, str) or not title:
            raise ValueError(f"Feed item {notification_id} has no kind or title")
        image = item.get("image")
        width = height = None
        alt = standby_url = None
        if isinstance(image, Mapping):
            image_url = _optional_text(image.get("url"))
            thumbnail_url = _optional_text(image.get("thumbnail_url"))
            width, height = _positive_int(image.get("width")), _positive_int(image.get("height"))
            alt = _optional_text(image.get("alt"))
            standby_url = _optional_text(image.get("standby_url"))
        elif item.get("image_state") == IMAGE_PENDING_STATE:
            # A push must not wait for the copy; the paths are the same once stored.
            image_url = notification_image_url(notification_id, instance_id=instance_id)
            thumbnail_url = notification_image_url(
                notification_id, thumbnail=True, instance_id=instance_id
            )
        else:
            image_url = thumbnail_url = None
        return cls(
            id=notification_id,
            instance_id=instance_id,
            seq=seq,
            owner_id=owner_id,
            kind=kind,
            severity=str(item.get("severity") or "info"),
            source=str(item.get("source") or ""),
            title=title,
            body=str(item.get("body") or ""),
            session_id=_optional_text(item.get("session_id")),
            session_name=_optional_text(item.get("session_name")),
            engine=_optional_text(item.get("engine")),
            turn_id=_optional_text(item.get("turn_id")),
            created_at=_parse_time(item.get("created_at")),
            read=item.get("read") is True,
            image_url=image_url,
            image_thumbnail_url=thumbnail_url,
            tenant_id=_optional_text(item.get("tenant_id")),
            question_ref=_optional_text(item.get("question_ref")),
            project_id=_optional_text(item.get("project_id")),
            image_width=width,
            image_height=height,
            image_alt=alt,
            image_standby_url=standby_url,
            instance_slug=_optional_text(item.get("instance_slug")),
            instance_name=_optional_text(item.get("instance_name")),
            correlation_id=_optional_text(item.get("correlation_id")),
            sensitivity=_optional_text(item.get("sensitivity")) or "normal",
            delivery=_delivery(notification_id, item.get("delivery")),
            stream=_optional_text(item.get("stream")),
            supersedes=_optional_text(item.get("supersedes")),
            attachments=_attachments(notification_id, item.get("attachments")),
            apns_collapse_id=_optional_text(item.get("apns_collapse_id")),
            speak_priority=_speak_priority(item.get("speak")),
            spoken_at=_parse_time(item.get("spoken_at")),
            reports_spoken="spoken_at" in item,
        )

    def stored(self) -> dict[str, Any]:
        """The feed-item fields the gateway keeps until the alert is settled."""
        data: dict[str, Any] = {
            "id": self.id,
            "instance_id": self.instance_id,
            "seq": self.seq,
            "owner_id": self.owner_id,
            "kind": self.kind,
            "severity": self.severity,
            "source": self.source,
            "title": self.title,
            "body": self.body,
            "session_id": self.session_id,
            "session_name": self.session_name,
            "engine": self.engine,
            "turn_id": self.turn_id,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "read": self.read,
            "tenant_id": self.tenant_id,
            "question_ref": self.question_ref,
            "project_id": self.project_id,
            "instance_slug": self.instance_slug,
            "instance_name": self.instance_name,
            "correlation_id": self.correlation_id,
            "sensitivity": self.sensitivity,
            "delivery": self.delivery,
            "stream": self.stream,
            "supersedes": self.supersedes,
            "attachments": [attachment.stored() for attachment in self.attachments],
            "apns_collapse_id": self.apns_collapse_id,
            # The priority only: the speak text is never kept by the gateway.
            "speak": {"priority": self.speak_priority} if self.speak_priority else None,
        }
        if self.reports_spoken:
            data["spoken_at"] = self.spoken_at.isoformat() if self.spoken_at else None
        if self.image_url:
            data["image"] = {
                "url": self.image_url,
                "thumbnail_url": self.image_thumbnail_url,
                "width": self.image_width,
                "height": self.image_height,
                "alt": self.image_alt,
                "standby_url": self.image_standby_url,
            }
        return data


def swift_reference_seconds(moment: datetime) -> float:
    """``moment`` as Swift's default ``Date`` JSON: seconds since 2001-01-01 UTC."""
    if moment.tzinfo is None:
        raise ValueError("A Swift date needs a timezone-aware instant")
    return moment.timestamp() - SWIFT_REFERENCE_DATE_UNIX


def clip(text: str, limit: int) -> str:
    """Cut ``text`` to ``limit`` characters, exactly as the app's ``prefix`` does."""
    return text[:limit]


def shorten(text: str, limit: int) -> str:
    """Collapse whitespace and end a cut text with an ellipsis (alert bodies)."""
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(limit - 1, 0)].rstrip() + "…"


def activity_deep_link(
    base: str,
    notification_id: str,
    *,
    instance_id: str | None = None,
    session_id: str | None = None,
    turn_id: str | None = None,
) -> str:
    """``<base>/<notification id>?inst=&session=&turn=`` with only the known parts.

    ``base`` is the app's activity link (``lexichat://activity``). The id is one
    percent-encoded path segment; absent query items are left out.
    """
    link = f"{base.rstrip('/')}/{quote(notification_id, safe='')}"
    query = [
        (name, value)
        for name, value in (("inst", instance_id), ("session", session_id), ("turn", turn_id))
        if value
    ]
    if not query:
        return link
    return f"{link}?{urlencode(query, quote_via=quote)}"


def artifact_deep_link(
    base: str,
    notification_id: str,
    index: int,
    *,
    instance_id: str | None = None,
    session_id: str | None = None,
) -> str:
    """``<base>/<notification id>/<index>?inst=&session=`` (LEX-3059).

    ``base`` is the app's artifact link (``lexichat://artifact``); the grammar is the
    app's ``V2DeepLink.artifact``: the id one percent-encoded segment, the attachment
    index a decimal segment, and the same ``inst``/``session`` query keys as the
    activity link (it has no ``turn``). Absent query items are left out.
    """
    if index < 0:
        raise ValueError("An attachment index is never negative")
    link = f"{base.rstrip('/')}/{quote(notification_id, safe='')}/{index}"
    query = [
        (name, value) for name, value in (("inst", instance_id), ("session", session_id)) if value
    ]
    if not query:
        return link
    return f"{link}?{urlencode(query, quote_via=quote)}"


def alert_thread_id(notification: GuildNotification) -> str | None:
    """``stream:<stream>`` when the sender named a stream, else the session (today)."""
    stream = notification.explicit_stream
    if stream is not None:
        return STREAM_THREAD_PREFIX + stream
    return notification.session_id


def document_summary(notification: GuildNotification) -> dict[str, Any] | None:
    """The ``art`` key of a document alert (design §5.1): how many, and the primary's
    index, kind, size and whether it has a thumbnail (ready attachments only). Its name
    is left out of a private one. ``None`` without a ready attachment."""
    primary = notification.primary_attachment
    if primary is None:
        return None
    entry: dict[str, Any] = {"i": primary.index, "k": primary.kind}
    if primary.name and not notification.private:
        entry["name"] = primary.name
    if primary.size is not None:
        entry["size"] = primary.size
    entry["thumb"] = primary.thumb
    return {"n": len(notification.ready_attachments), "primary": entry}


def private_alert_body(notification: GuildNotification, agent_name: str) -> str:
    """The private alert's only line (design §5.3): who sent a document or a notice."""
    has_document = notification.primary_attachment is not None
    template = PRIVATE_DOCUMENT_BODY if has_document else PRIVATE_NOTIFICATION_BODY
    return template.format(agent=agent_name)


def absolute_url(base: str, path: str | None) -> str | None:
    """``path`` on the origin ``base``; ``None`` without both. Absolute URLs pass through."""
    if not path:
        return None
    if path.startswith(("http://", "https://")):
        return path
    if not base or not path.startswith("/"):
        return None
    return base.rstrip("/") + path


def alert_payload(
    *,
    title: str,
    body: str,
    deep_link: str,
    interruption_level: InterruptionLevel,
    category: str,
    sound: str,
    subtitle: str | None = None,
    notification: GuildNotification | None = None,
    attention: bool = False,
    image_url: str | None = None,
    image_thumbnail_url: str | None = None,
    thread_id: str | None = None,
) -> dict[str, Any]:
    """The alert push: what iOS shows, plus the keys the app reads on a tap.

    ``thread_id`` groups the alert (LEX-3059: ``stream:<stream>``); without it the
    alert groups by its session, as before.

    An ``attention`` push (a kind that needs the user) also lets the app's notification
    service extension run (``mutable-content``) and carries what it needs to show the
    agent as the sender (LEX-1186): the ``attention`` marker, ``agent_id`` (the session),
    ``agent_name``, ``conversation_id`` (``<instance_id>:<session_id>``) and ``engine``
    (the engine family, lowercase, for the avatar).
    """
    alert: dict[str, Any] = {"title": title, "body": body}
    if subtitle:
        alert["subtitle"] = subtitle
    aps: dict[str, Any] = {
        "alert": alert,
        "interruption-level": interruption_level.value,
    }
    if sound:
        aps["sound"] = sound
    if category:
        aps["category"] = category
    payload: dict[str, Any] = {"aps": aps, "deepLink": deep_link}
    if notification is None:
        return payload
    if thread_id or notification.session_id:
        aps["thread-id"] = thread_id or notification.session_id
    if notification.session_id:
        payload["session_id"] = notification.session_id
    payload["notification_id"] = notification.id
    payload["instance_id"] = notification.instance_id
    if notification.tenant_id:
        payload["tenant_id"] = notification.tenant_id
    payload["kind"] = notification.kind
    if notification.question_ref:
        payload["question_ref"] = notification.question_ref
    if attention:
        aps["mutable-content"] = 1
        payload["attention"] = True
        if notification.session_id:
            payload["agent_id"] = notification.session_id
            payload["conversation_id"] = f"{notification.instance_id}:{notification.session_id}"
        if notification.session_name:
            payload["agent_name"] = notification.session_name
        if notification.engine:
            payload["engine"] = notification.engine.lower()
    if image_url:
        # Lets a notification service extension attach the image before display.
        aps["mutable-content"] = 1
        payload["image_url"] = image_url
        if image_thumbnail_url:
            payload["image_thumbnail_url"] = image_thumbnail_url
    return payload


def live_activity_item(notification: GuildNotification, *, org: bool = False) -> dict[str, Any]:
    """One ``ForgeNotificationsActivityContent.Item``; absent values are left out.

    ``org`` adds the item's org (``tenantID``), for an owner whose items come from
    several orgs; an app that does not know the key ignores it.
    """
    item: dict[str, Any] = {
        "id": notification.id,
        "kind": notification.kind,
        "title": clip(notification.title, LIVE_ACTIVITY_TITLE_CHARS),
    }
    if notification.session_name:
        item["sessionName"] = clip(notification.session_name, LIVE_ACTIVITY_SESSION_NAME_CHARS)
    item["instanceID"] = notification.instance_id
    if notification.session_id:
        item["sessionID"] = notification.session_id
    if notification.turn_id:
        item["turnID"] = notification.turn_id
    if notification.created_at is not None:
        item["createdAt"] = swift_reference_seconds(notification.created_at)
    item["unread"] = not notification.read
    if org and notification.tenant_id:
        item["tenantID"] = notification.tenant_id
    return item


def live_activity_content_state(
    notifications: Sequence[GuildNotification],
    *,
    unread_count: int,
    updated_at: datetime,
    origin: str | None = None,
) -> dict[str, Any]:
    """The Live Activity's ``content-state``: the newest items, newest first.

    Keys and types match the app's synthesized ``Codable`` exactly; dates are Swift
    reference-date numbers. ``origin`` names the server that pushed the content.
    """
    shown = notifications[:LIVE_ACTIVITY_MAX_ITEMS]
    # Label each item by org only when the owner's items come from more than one.
    several_orgs = len({n.tenant_id for n in shown}) > 1
    state: dict[str, Any] = {
        "items": [live_activity_item(n, org=several_orgs) for n in shown],
        "unreadCount": max(0, unread_count),
        "updatedAt": swift_reference_seconds(updated_at),
    }
    if origin:
        state["origin"] = origin
    return state


def live_activity_payload(
    event: LiveActivityEvent,
    content_state: Mapping[str, Any],
    *,
    timestamp: int,
    stale_date: int,
    relevance_score: float,
    alert_title: str = "",
    alert_body: str = "",
) -> dict[str, Any]:
    """A Live Activity push. ``start`` also names the attributes and carries an alert.

    ``relevance-score`` ranks this activity against the app's others for the Dynamic
    Island (LEX-1353): notifications sit below a live call, which the app scores higher.
    """
    aps: dict[str, Any] = {
        "timestamp": timestamp,
        "event": event.value,
        "content-state": dict(content_state),
        "stale-date": stale_date,
        "relevance-score": relevance_score,
    }
    if event is LiveActivityEvent.START:
        aps["attributes-type"] = LIVE_ACTIVITY_ATTRIBUTES_TYPE
        aps["attributes"] = {}
        aps["alert"] = {"title": alert_title, "body": alert_body}
    return {"aps": aps}


def widget_payload() -> dict[str, Any]:
    """The WidgetKit reload push."""
    return {"aps": {"content-changed": True}}


def background_payload() -> dict[str, Any]:
    """The silent push that lets iOS wake the app to read every server it knows."""
    return {"aps": {"content-available": 1}, "forge": {"reason": BACKGROUND_REASON}}


# -- Calls (VoIP) ---------------------------------------------------------------


class CallRequestError(ValueError):
    """A ring request that is not a call request the app takes: never pushed."""


@dataclass(frozen=True)
class CallRequest:
    """A validated ``call.request`` frame, ready to be a VoIP push's payload."""

    request_id: str
    #: The session the phone shows and checks against its allow-list (a resident's id).
    session_id: str
    frame: Mapping[str, Any]
    expires_at: datetime | None = None


def _expiry(value: Any) -> datetime | None:
    """``expiresAt`` as the app reads it: ISO 8601, or epoch milliseconds."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise CallRequestError("payload.expiresAt is not a time")
    if isinstance(value, int | float):
        return datetime.fromtimestamp(value / 1000, tz=UTC)
    parsed = _parse_time(value)
    if parsed is None:
        raise CallRequestError("payload.expiresAt is not ISO 8601 or epoch milliseconds")
    return parsed


def validate_call_request(request_id: str, frame: Any, *, now: datetime) -> CallRequest:
    """Check a ring request against the frame contract, or raise :class:`CallRequestError`.

    The frame is the socket's ``call.request`` (``type``, ``id`` and a ``payload`` with
    ``id``, ``source``, ``session {host, id, name}``, ``text``, ``notificationId``,
    ``priority`` and ``expiresAt``). It must name ``request_id``, carry a non-empty text
    of at most :data:`CALL_TEXT_MAX_CHARS` characters and a session id, and not be
    expired. Only such a frame is ever sent as a VoIP push.
    """
    if not isinstance(frame, Mapping):
        raise CallRequestError("frame is not an object")
    if frame.get("type") != CALL_REQUEST_TYPE:
        raise CallRequestError(f"frame.type must be {CALL_REQUEST_TYPE!r}")
    frame_id = frame.get("id")
    if not isinstance(frame_id, str) or not frame_id.strip():
        raise CallRequestError("frame.id is missing")
    if frame_id != request_id:
        raise CallRequestError("frame.id is not the request_id")
    payload = frame.get("payload")
    if not isinstance(payload, Mapping):
        raise CallRequestError("frame.payload is not an object")
    if payload.get("id", frame_id) != frame_id:
        raise CallRequestError("payload.id is not the frame's id")
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        raise CallRequestError("payload.text is missing")
    if len(text) > CALL_TEXT_MAX_CHARS:
        raise CallRequestError(f"payload.text is longer than {CALL_TEXT_MAX_CHARS} characters")
    session = payload.get("session")
    if not isinstance(session, Mapping):
        raise CallRequestError("payload.session is not an object")
    for key in ("id", "host"):
        value = session.get(key)
        if not isinstance(value, str) or not value.strip():
            raise CallRequestError(f"payload.session.{key} is missing")
    session_id = str(session["id"])
    priority = payload.get("priority")
    if priority is not None and priority not in CALL_PRIORITIES:
        raise CallRequestError(f"payload.priority must be one of {sorted(CALL_PRIORITIES)}")
    expires_at = _expiry(payload.get("expiresAt"))
    if expires_at is not None and expires_at <= now:
        raise CallRequestError("the call request has expired")
    return CallRequest(
        request_id=frame_id, session_id=session_id, frame=frame, expires_at=expires_at
    )


def call_expiration(expires_at: datetime | None, *, now: datetime, ring_seconds: int) -> int:
    """``apns-expiration`` of a ring: ``min(expiresAt, now + ring_seconds)``, in Unix
    seconds. A ring that arrives late is worse than none."""
    latest = int(now.timestamp()) + ring_seconds
    if expires_at is None:
        return latest
    return min(int(expires_at.timestamp()), latest)


def voip_payload(frame: Mapping[str, Any]) -> dict[str, Any]:
    """A VoIP push's payload: the frame itself, without ``aps`` (the app ignores it)."""
    return {key: value for key, value in frame.items() if key != "aps"}


#: The session a test ring names unless the operator names one.
TEST_CALL_SESSION_ID = "forge-push-test"


def operator_test_call_frame(
    request_id: str,
    *,
    host: str,
    now: datetime,
    ring_seconds: int,
    session_id: str | None = None,
    session_name: str | None = None,
) -> dict[str, Any]:
    """The operator's test ring: a minimal ``call.request`` saying :data:`TEST_CALL_TEXT`.

    The phone rings only for a session on its "May call me" list. Without
    ``session_id`` the frame names :data:`TEST_CALL_SESSION_ID` on ``host``: the first
    ring is refused and lists it there, and the next one rings once it is switched on.
    """
    expires_at = datetime.fromtimestamp(int(now.timestamp()) + ring_seconds, tz=UTC)
    session_id = session_id or TEST_CALL_SESSION_ID
    return {
        "type": CALL_REQUEST_TYPE,
        "id": request_id,
        "payload": {
            "id": request_id,
            "source": "forge",
            "session": {
                "host": host,
                "id": session_id,
                "name": session_name or "Forge push test",
            },
            "text": TEST_CALL_TEXT,
            "priority": "now",
            "expiresAt": expires_at.isoformat().replace("+00:00", "Z"),
        },
    }


@dataclass(frozen=True)
class GuildQuestionEvent:
    """One question state change as a node serves it (LEX-1932)."""

    seq: int
    ref: str
    notification_id: str
    instance_id: str
    owner_id: str
    state: str
    answered_by: dict[str, str] | None
    at: str

    @classmethod
    def from_item(cls, item: Mapping[str, Any], instance_id: str) -> GuildQuestionEvent:
        """Parse an events item; raises ``ValueError`` when it is not one."""
        seq, ref, notification_id = item.get("seq"), item.get("ref"), item.get("notification_id")
        owner_id, state, at = item.get("owner_id"), item.get("state"), item.get("at")
        if type(seq) is not int:
            raise ValueError("Question event has no seq")
        for name, value in (
            ("ref", ref),
            ("notification_id", notification_id),
            ("owner_id", owner_id),
            ("state", state),
            ("at", at),
        ):
            if not isinstance(value, str) or not value:
                raise ValueError(f"Question event {seq} has no {name}")
        answered_by = item.get("answered_by")
        if answered_by is not None and not (
            isinstance(answered_by, Mapping)
            and isinstance(answered_by.get("device_id"), str)
            and isinstance(answered_by.get("device_label"), str)
        ):
            raise ValueError(f"Question event {seq} has a malformed answered_by")
        return cls(
            seq=seq,
            ref=str(ref),
            notification_id=str(notification_id),
            instance_id=instance_id,
            owner_id=str(owner_id),
            state=str(state),
            answered_by=(
                {
                    "device_id": answered_by["device_id"],
                    "device_label": answered_by["device_label"],
                }
                if answered_by is not None
                else None
            ),
            at=str(at),
        )


def question_state_payload(event: GuildQuestionEvent) -> dict[str, Any]:
    """The silent push that tells every device a question changed (LEX-1932).

    The shape agreed with the app: ``forge.question`` = ``{ref, notification_id,
    instance_id, state, answered_by, at}``; the app removes the delivered alert by
    ``ref`` (its apns-collapse-id) and by ``notification_id``.
    """
    return {
        "aps": {"content-available": 1},
        "forge": {
            "reason": QUESTION_STATE_REASON,
            "question": {
                "ref": event.ref,
                "notification_id": event.notification_id,
                "instance_id": event.instance_id,
                "state": event.state,
                "answered_by": event.answered_by,
                "at": event.at,
            },
        },
    }
