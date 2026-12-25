"""Forge notification domain: the stored feed, reader state, delivery rules and outbox.

The wire vocabulary (kinds, severities, sources, links, drafts and deterministic ids)
is the shared contract in :mod:`niuu.domain.notifications`. This module adds what
only Forge owns: the stored, cursor-ordered notification, how a reader's scope and
feed query are expressed, the per-reader read watermark, owner delivery rules, the
delivery outbox rows a dispatcher settles and the durable copy of an attached image.

Image state. A notification recorded with an image reference gets an image row in
the same transaction, ``pending``. Forge then copies the bytes once, outside the
projection: ``ready`` when the image and its thumbnail are stored, ``failed`` (with
the reason) when the copy was refused or could not be made. The notification itself
is never withheld or rolled back because of its image; a failed copy is an explicit,
reported state (``image_state``/``image_error`` on the item), never a silent drop.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, time
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from niuu.domain.models import Principal, project_owner_id
from niuu.domain.notifications import (
    NOTIFICATION_ADMIN_ROLE,
    NOTIFICATION_IMAGE_STANDBY_VARIANT,
    NOTIFICATION_IMAGE_THUMB_VARIANT,
    STORAGE_FULL_NOTE,
    AttachmentKind,
    AttachmentRole,
    NotificationAttachmentRef,
    NotificationDeliveryLevel,
    NotificationImageRef,
    NotificationKind,
    NotificationLink,
    NotificationSensitivity,
    NotificationSeverity,
    NotificationSource,
    NotificationSpeak,
    notification_attachment_url,
    notification_id,
    notification_image_url,
    notification_visible_to,
    question_ref,
    severity_rank,
)
from niuu.domain.person_question import ASKED_PERSON_KEY

# Protocol limits for owner rules. Like the draft limits in the shared contract they
# bound what a client may persist per rule; they are not tunables.
MAX_RULE_NAME_CHARS = 200
MAX_RULE_MATCH_VALUES = 100
MAX_RULE_MATCH_VALUE_CHARS = 200
MAX_INTEGRATION_ID_CHARS = 200
MAX_RULE_CONFIG_KEYS = 50
MAX_SINK_NAME_CHARS = 64
SINK_NAME_PATTERN = r"^[a-z0-9][a-z0-9_.-]*$"

_CLOCK_PATTERN = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")

#: Metadata keys that anchor a notification to a resident and one of its channels.
#: A resident's notification has no Forge session (``session_id`` is null); a null
#: ``resident_session_id`` is the resident's main room.
RESIDENT_ID_KEY = "resident_id"
RESIDENT_SESSION_ID_KEY = "resident_session_id"

#: A notification recorded for the feed only: no rule schedules a delivery for it,
#: so it is never pushed or relayed to an external sink. A producer sets it for
#: items the owner should be able to see but must not be interrupted by.
FEED_ONLY_KEY = "feed_only"

#: Per-notification push shaping read by the push sink: ``push_category`` is the
#: APNs ``aps.category`` (so the phone can offer inline actions) and ``push_data``
#: a ``{key: str}`` map of extra custom keys carried in the push payload.
PUSH_CATEGORY_KEY = "push_category"
PUSH_DATA_KEY = "push_data"

#: Metadata key of a recipient's copy: the id of the original notification (the session
#: owner's), set on the copies sent to the other people who may answer it. The original
#: carries no such key. Copies are how an item reaches everyone who can act on it (see
#: :func:`asks_for_approver`) while each person keeps their own read state, delivery
#: rules and feed row; settling any one of them settles the whole group.
COPY_OF_KEY = "copy_of"

#: Metadata key of an invitation into a session's chat: the role the invitee was offered.
PARTICIPANT_INVITATION_KEY = "participant_invitation"

#: Metadata key of a memory proposal waiting for a project's deciders: the proposal's id.
MEMORY_PROPOSAL_KEY = "memory_proposal"

#: Kinds that ask someone to decide or act: a workflow gate, a permission prompt, a
#: question. Anyone whose role may answer them is told, not only the session's owner.
#: Every other kind (a milestone, a reply, an error report) stays with the owner.
APPROVER_KINDS: frozenset[NotificationKind] = frozenset(
    {NotificationKind.ATTENTION, NotificationKind.DECISION}
)


def asks_for_approver(kind: NotificationKind, metadata: dict[str, Any]) -> bool:
    """Whether a notification needs someone with approver authority to act on it.

    The kind says it (``attention``: a gate, a permission prompt or a question the session
    is blocked on; ``decision``: a choice), or the producer declared a question.
    """
    return kind in APPROVER_KINDS or metadata.get("question") is True


def _metadata_text(metadata: dict[str, Any], key: str) -> str | None:
    value = metadata.get(key)
    return value if isinstance(value, str) and value else None


class NotificationImageState(StrEnum):
    """Where a notification's image copy stands (see the module docstring)."""

    PENDING = "pending"
    READY = "ready"
    FAILED = "failed"


class NotificationImageVariant(StrEnum):
    """Which stored bytes the image route serves."""

    ORIGINAL = "original"
    THUMB = NOTIFICATION_IMAGE_THUMB_VARIANT
    #: LEX-3052: rendered on request from the original, never stored.
    STANDBY = NOTIFICATION_IMAGE_STANDBY_VARIANT


class NotificationImage(BaseModel):
    """A notification's image as readers see it: its state and, once stored, its shape."""

    model_config = ConfigDict(frozen=True)

    state: NotificationImageState
    alt: str | None = None
    mime: str | None = None
    width: int | None = None
    height: int | None = None
    error: str | None = None

    def wire(self, notification_id: UUID) -> dict[str, Any] | None:
        """The item's ``image`` object, or ``None`` until the bytes are stored."""
        if self.state is not NotificationImageState.READY:
            return None
        return {
            "url": notification_image_url(notification_id),
            "thumbnail_url": notification_image_url(notification_id, thumbnail=True),
            "mime": self.mime,
            "width": self.width,
            "height": self.height,
            "alt": self.alt,
        }


class NotificationAttachmentState(StrEnum):
    """Whether an attachment's bytes are kept (LEX-3057).

    ``ready``: Forge holds the file and serves it. ``missing``: the producer named a
    file Forge did not have when it recorded the notification (``error`` says why).
    Only a legacy ``image``/``links[kind=file]`` mapping or a turn projected from
    the log can be ``missing``; an explicit ``attachments`` send fails instead.
    """

    READY = "ready"
    MISSING = "missing"


class NotificationThumbState(StrEnum):
    """Where an attachment's thumbnail (its poster) stands (LEX-3062, rich notifications S6).

    ``pending``: Forge renders it in the background after the notification is
    recorded. ``ready``: stored and served at ``…/attachments/{i}/thumb``. ``failed``:
    the render was refused, crashed or timed out (``thumb_error`` says why).
    ``none``: there is no thumbnail for this kind (the app draws a type glyph), or the
    render could not fit the size bound. Readers treat every state but ``ready`` alike.
    """

    PENDING = "pending"
    READY = "ready"
    FAILED = "failed"
    NONE = "none"


#: The kinds Forge renders a thumbnail for; every other kind is ``none`` (design §4).
THUMBNAIL_KINDS = frozenset(
    {AttachmentKind.IMAGE, AttachmentKind.PDF, AttachmentKind.HTML, AttachmentKind.MARKDOWN}
)


def initial_thumb_state(
    kind: AttachmentKind, state: NotificationAttachmentState
) -> NotificationThumbState:
    """The thumbnail state an attachment is recorded with when thumbnails are on."""
    if state is not NotificationAttachmentState.READY or kind not in THUMBNAIL_KINDS:
        return NotificationThumbState.NONE
    return NotificationThumbState.PENDING


class NotificationAttachment(BaseModel):
    """One document a notification carries, as Forge recorded it.

    The bytes live in the durable presented-file store, pinned by ``sha256`` so they
    outlive the session that presented them. Attachments are kept forever (D2):
    ``expires_at`` is always null on the wire.
    """

    model_config = ConfigDict(frozen=True)

    index: int = Field(ge=0)
    role: AttachmentRole
    file_id: str
    kind: AttachmentKind
    name: str
    mime: str
    size: int = Field(ge=0)
    sha256: str
    label: str | None = None
    alt: str | None = None
    source_session_id: UUID | None = None
    state: NotificationAttachmentState = NotificationAttachmentState.READY
    error: str | None = None
    # The thumbnail (LEX-3062). Its bytes are never loaded with the attachment.
    thumb_state: NotificationThumbState = NotificationThumbState.NONE
    thumb_mime: str | None = None
    thumb_size: int | None = None
    thumb_sha256: str | None = None
    poster_w: int | None = None
    poster_h: int | None = None
    thumb_error: str | None = None

    @property
    def thumb_ready(self) -> bool:
        """Whether ``…/thumb`` serves a thumbnail for this attachment (what S3 asks)."""
        return self.thumb_state is NotificationThumbState.READY

    def wire(self, notification_id: UUID) -> dict[str, Any]:
        """The feed's attachment object (keys shared with the app, golden fixture).

        ``thumb_url`` and ``poster`` (the thumbnail's pixel size) are set only once the
        thumbnail is ready; until then (and when there will be none) both are null.
        """
        ready = self.thumb_ready
        return {
            "index": self.index,
            "role": self.role.value,
            "kind": self.kind.value,
            "name": self.name,
            "mime": self.mime,
            "size": self.size,
            "label": self.label,
            "alt": self.alt,
            "content_url": notification_attachment_url(notification_id, self.index),
            "thumb_url": (
                notification_attachment_url(notification_id, self.index, thumbnail=True)
                if ready
                else None
            ),
            "poster": {"w": self.poster_w, "h": self.poster_h} if ready else None,
            "state": self.state.value,
            "expires_at": None,
        }

    def receipt(self) -> dict[str, Any]:
        """What a sender gets back for this attachment."""
        return {
            "index": self.index,
            "file_id": self.file_id,
            "kind": self.kind.value,
            "mime": self.mime,
            "size": self.size,
            "sha256": self.sha256,
            "state": self.state.value,
        }


#: The feed keys rich notifications added (LEX-3057); absent while the flag is off.
RICH_WIRE_KEYS = (
    "details",
    #: LEX-3067: when a voice client spoke it (rich notifications S11).
    "spoken_at",
    "sensitivity",
    "delivery",
    "stream",
    "supersedes",
    "superseded_by",
    "attachments",
)


class Notification(BaseModel):
    """One stored notification: a durable, cursor-ordered feed entry."""

    model_config = ConfigDict(frozen=True)

    id: UUID
    seq: int = Field(ge=1)
    dedupe_key: str
    session_id: UUID | None = None
    session_seq: int | None = None
    session_name: str | None = None
    owner_id: str
    tenant_id: str | None = None
    project_id: str | None = None
    kind: NotificationKind
    severity: NotificationSeverity
    source: NotificationSource
    title: str
    body: str = ""
    links: list[NotificationLink] = Field(default_factory=list)
    engine: str | None = None
    model: str | None = None
    correlation_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    image: NotificationImage | None = None
    speak: NotificationSpeak | None = None
    #: When a voice client reported it spoke ``speak`` (LEX-3067); ``None`` until then.
    spoken_at: datetime | None = None
    resolved_at: datetime | None = None
    resolved_by_notification_id: UUID | None = None
    resolution: str | None = None
    #: The later notification that replaced this one (its ``supersedes`` named our
    #: correlation id); ``None`` while nothing has.
    superseded_by: UUID | None = None
    attachments: list[NotificationAttachment] = Field(default_factory=list)
    #: Computed at read time, never stored: see ``notifications.stale_after_seconds``.
    stale: bool = False

    @property
    def resolved(self) -> bool:
        return self.resolved_at is not None

    @property
    def copy_of(self) -> UUID | None:
        """The original this is a recipient's copy of, or ``None`` for an original."""
        raw = _metadata_text(self.metadata, COPY_OF_KEY)
        return UUID(raw) if raw is not None else None

    @property
    def turn_id(self) -> str | None:
        """The transcript turn this notification anchors to, or ``None`` when it has none.

        Agent notifications anchor to their own notification turn and ``reply_ready`` to the
        final reply turn; attention and directly submitted notifications have no turn.
        """
        return _metadata_text(self.metadata, "turn_id")

    @property
    def resident_id(self) -> str | None:
        """The resident this notification is about, or ``None`` for a session's."""
        return _metadata_text(self.metadata, RESIDENT_ID_KEY)

    @property
    def resident_session_id(self) -> str | None:
        """The resident channel it is about; ``None`` is the main room (or no resident)."""
        return _metadata_text(self.metadata, RESIDENT_SESSION_ID_KEY)

    @property
    def input_request(self) -> dict[str, str | None] | None:
        """The pending request a system ``attention`` item stands for, or ``None``.

        ``{kind: question|confirmation|permission, request_id}``: the session (or
        resident) is blocked on that request, and it is answered where the transcript's
        question card answers it (``ask_user_answer`` / the permission response on the
        session socket), never through the notification. ``request_id`` is null when
        the runtime reported none. Agent notices carry ``question``/``ask`` instead.
        """
        if (
            self.kind is not NotificationKind.ATTENTION
            or self.source is not NotificationSource.SYSTEM
        ):
            return None
        kind = _metadata_text(self.metadata, "input_kind")
        if kind is None:
            return None
        return {"kind": kind, "request_id": _metadata_text(self.metadata, "request_id")}

    @property
    def details(self) -> str | None:
        return _metadata_text(self.metadata, "details")

    @property
    def sensitivity(self) -> NotificationSensitivity:
        value = self.metadata.get("sensitivity")
        return NotificationSensitivity(value) if value else NotificationSensitivity.NORMAL

    @property
    def delivery(self) -> NotificationDeliveryLevel:
        value = self.metadata.get("delivery")
        return NotificationDeliveryLevel(value) if value else NotificationDeliveryLevel.AUTO

    @property
    def stream(self) -> str | None:
        """The grouping key: the one sent, else the session (``None`` without one)."""
        sent = _metadata_text(self.metadata, "stream")
        if sent is not None:
            return sent
        return str(self.session_id) if self.session_id is not None else None

    @property
    def supersedes(self) -> str | None:
        return _metadata_text(self.metadata, "supersedes")

    def question_ref(self, host: str) -> str | None:
        """The question this item is or is about (LEX-1932), else ``None``.

        A question (``question: true``) is ``question:<host>:<its id>``; a notice that
        refers to one (``about_question``) names that ref. Its alert collapses under the
        ref, so a remind, replace or resolve replaces the question's alert in place.
        """
        if self.metadata.get("question") is True:
            return question_ref(host, self.id)
        about = self.metadata.get("about_question")
        if isinstance(about, dict) and isinstance(about.get("id"), str):
            return about["id"]
        return None

    def wire(self, *, rich: bool = True) -> dict[str, Any]:
        """The ``NotificationResponse`` JSON without the per-reader ``read`` flag.

        This is exactly the ``session_notification`` SSE payload (contract §5).
        ``rich=False`` (``notifications.attachments.enabled`` off) leaves out every
        key LEX-3057 added (:data:`RICH_WIRE_KEYS`), so the item is the old shape.
        """
        data = self.model_dump(
            mode="json",
            exclude={
                "dedupe_key",
                "metadata",
                "image",
                "attachments",
                "superseded_by",
                "spoken_at",
            },
        )
        data["turn_id"] = self.turn_id
        data["copy_of"] = str(self.copy_of) if self.copy_of is not None else None
        data["resident_id"] = self.resident_id
        data["resident_session_id"] = self.resident_session_id
        # Question signals (F11b) live in metadata; null when the notice carries none.
        data["question"] = self.metadata.get("question")
        data["about_question"] = self.metadata.get("about_question")
        data["ask"] = self.metadata.get("ask")
        data["resolves"] = self.metadata.get("resolves")
        data["resolved"] = self.resolved
        data["input_request"] = self.input_request
        data["image"] = self.image.wire(self.id) if self.image is not None else None
        data["image_state"] = self.image.state.value if self.image is not None else None
        data["image_error"] = self.image.error if self.image is not None else None
        if not rich:
            return data
        # Rich notifications (LEX-3057).
        data["details"] = self.details
        data["sensitivity"] = self.sensitivity.value
        data["delivery"] = self.delivery.value
        data["stream"] = self.stream
        data["supersedes"] = self.supersedes
        data["superseded_by"] = str(self.superseded_by) if self.superseded_by else None
        data["attachments"] = [attachment.wire(self.id) for attachment in self.attachments]
        # Serialised like every other time on the item (pydantic's JSON form).
        data["spoken_at"] = self.model_dump(mode="json", include={"spoken_at"})["spoken_at"]
        return data


class NotificationCandidate(BaseModel):
    """A notification Forge wants to record; its id and order are assigned on insert."""

    model_config = ConfigDict(frozen=True)

    dedupe_key: str = Field(min_length=1)
    session_id: UUID | None = None
    session_seq: int | None = None
    session_name: str | None = None
    owner_id: str
    tenant_id: str | None = None
    project_id: str | None = None
    kind: NotificationKind
    severity: NotificationSeverity
    source: NotificationSource
    title: str = Field(min_length=1)
    body: str = ""
    links: list[NotificationLink] = Field(default_factory=list)
    engine: str | None = None
    model: str | None = None
    correlation_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    image: NotificationImageRef | None = None
    speak: NotificationSpeak | None = None
    #: Resolved attachments, recorded with the notification (LEX-3057).
    attachments: list[NotificationAttachment] = Field(default_factory=list)
    #: References still to resolve when it is recorded (projection, legacy mapping).
    attachment_refs: list[NotificationAttachmentRef] = Field(default_factory=list)

    @property
    def id(self) -> UUID:
        return notification_id(self.dedupe_key)


@dataclass(frozen=True)
class NotificationScope:
    """Which notifications a reader may see: their own, or (admins) their tenant's.

    ``everyone`` is the push gateway's delivery view (a ``forge:notifications:deliver``
    credential): every owner's notifications in every org, never a person's view.
    """

    user_id: str
    tenant_id: str
    is_admin: bool
    everyone: bool = False

    @classmethod
    def for_delivery(cls) -> NotificationScope:
        return cls(user_id="", tenant_id="", is_admin=False, everyone=True)

    @classmethod
    def for_principal(cls, principal: Principal) -> NotificationScope:
        return cls(
            user_id=principal.user_id,
            tenant_id=principal.tenant_id or "",
            is_admin=NOTIFICATION_ADMIN_ROLE in principal.roles,
        )

    def allows(
        self, owner_id: str | None, tenant_id: str | None, *, recipient_copy: bool = False
    ) -> bool:
        if self.everyone:
            return True
        roles = [NOTIFICATION_ADMIN_ROLE] if self.is_admin else []
        return notification_visible_to(
            user_id=self.user_id,
            roles=roles,
            tenant_id=self.tenant_id,
            owner_id=owner_id,
            notification_tenant_id=tenant_id,
            recipient_copy=recipient_copy,
        )

    def allows_notification(self, notification: Notification) -> bool:
        return self.allows(
            notification.owner_id,
            notification.tenant_id,
            recipient_copy=notification.copy_of is not None,
        )


@dataclass(frozen=True)
class NotificationQuery:
    """Filters and one cursor for a feed page.

    ``before`` pages newest first; ``after`` pages ascending (gap-fill). Neither
    means the newest page. Empty filter tuples mean "any".
    """

    limit: int
    before: int | None = None
    after: int | None = None
    kinds: tuple[NotificationKind, ...] = ()
    min_severity: NotificationSeverity | None = None
    sources: tuple[NotificationSource, ...] = ()
    session_id: UUID | None = None
    project_id: str | None = None
    unread: bool | None = None
    unresolved: bool | None = None
    #: One owner's notifications only (the push gateway's delivery view).
    owner_id: str | None = None
    #: Only these notifications (LEX-1932: the app re-reads its open questions by id).
    ids: tuple[UUID, ...] = ()

    def __post_init__(self) -> None:
        if self.limit < 1:
            raise ValueError("limit must be at least 1")
        if len(self.ids) > self.limit:
            raise ValueError(
                f"At most limit={self.limit} ids per page; raise limit or split the ids"
            )
        if self.before is not None and self.after is not None:
            raise ValueError("Use either before or after, not both")

    @property
    def ascending(self) -> bool:
        return self.after is not None

    def severities(self) -> tuple[NotificationSeverity, ...]:
        """Severities at or above ``min_severity``; empty means any."""
        if self.min_severity is None:
            return ()
        floor = severity_rank(self.min_severity)
        return tuple(s for s in NotificationSeverity if severity_rank(s) >= floor)


@dataclass(frozen=True)
class NotificationPage:
    """One page from the repository; ``next_before`` is set when older rows remain."""

    items: list[Notification]
    next_before: int | None = None


@dataclass(frozen=True)
class NotificationFeed:
    """A reader's feed page with their watermark and counters."""

    items: list[Notification]
    next_before: int | None
    head_seq: int
    read_through_seq: int
    unread_count: int
    revision: int = 0
    read_ids: set[UUID] = field(default_factory=set)


@dataclass(frozen=True)
class NotificationDeliveryFeed:
    """The push gateway's page: every owner's notifications, each read as its owner sees it.

    ``read_ids`` are the items their own owner has read (watermark or one by one);
    ``owner_unread_counts`` is each listed owner's unread count of their own
    notifications on this node.
    """

    items: list[Notification]
    next_before: int | None
    head_seq: int
    read_ids: set[UUID]
    owner_unread_counts: dict[str, int]


@dataclass(frozen=True)
class NotificationReadState:
    """A reader's feed watermark plus the counters derived from it."""

    read_through_seq: int
    revision: int
    unread_count: int
    head_seq: int


@dataclass(frozen=True)
class ReadWatermark:
    read_through_seq: int = 0
    revision: int = 0


class NotificationError(Exception):
    """Base class for notification domain errors."""


class NotificationNotFoundError(NotificationError):
    """The notification or rule does not exist for this reader."""


class NotificationValidationError(NotificationError, ValueError):
    """A request is well-formed but not acceptable (unknown sink, future cursor, ...)."""


class NotificationNotSpokenError(NotificationError):
    """A spoken report for a notification that carries no ``speak`` (LEX-3067)."""


class NotificationReadStateConflictError(NotificationError):
    """Another change to the reader's watermark won; re-read before retrying."""


class NotificationImageError(NotificationError):
    """An attached image could not be copied. The message is the reader-facing reason."""


class NotificationImageTooLargeError(NotificationImageError):
    """The fetched bytes passed the size bound the caller set."""


class NotificationAttachmentError(NotificationError):
    """An attachment was refused at send time (LEX-3057); nothing was recorded.

    ``status`` is the HTTP status a route answers with and ``code`` a stable
    machine-readable reason (``attachment_too_large``, ``storage_full``, …). The
    message names the attachment and the remedy.
    """

    def __init__(self, message: str, *, status: int, code: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class NotificationSentTextOnlyError(NotificationAttachmentError):
    """The store was full, so the notification was recorded without its attachments
    (design §10, LEX-3065).

    Raised after the text-only notification is recorded: the sender gets
    ``storage_full`` (507) and the notification it sent, and must not send it again.
    """

    def __init__(self, cause: NotificationAttachmentError, notification: Notification) -> None:
        super().__init__(
            f"{cause} The notification was sent without its attachments, marked "
            f'"{STORAGE_FULL_NOTE}" (id {notification.id}); do not send it again.',
            status=cause.status,
            code=cause.code,
        )
        self.notification = notification


class NotificationStoreUnavailableError(NotificationError):
    """The notification store could not be reached; the caller may retry safely.

    Projection is idempotent (dedupe keys), so a producer that retries after this
    error cannot create duplicates.
    """


class NotificationRuleMatch(BaseModel):
    """What a rule selects. An empty list means "any"."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kinds: list[NotificationKind] = Field(default_factory=list, max_length=MAX_RULE_MATCH_VALUES)
    min_severity: NotificationSeverity = NotificationSeverity.INFO
    sources: list[NotificationSource] = Field(
        default_factory=list, max_length=MAX_RULE_MATCH_VALUES
    )
    project_ids: list[str] = Field(default_factory=list, max_length=MAX_RULE_MATCH_VALUES)
    session_ids: list[UUID] = Field(default_factory=list, max_length=MAX_RULE_MATCH_VALUES)

    @field_validator("project_ids")
    @classmethod
    def _bounded_project_ids(cls, value: list[str]) -> list[str]:
        if any(not item or len(item) > MAX_RULE_MATCH_VALUE_CHARS for item in value):
            raise ValueError(
                f"project_ids must contain 1 to {MAX_RULE_MATCH_VALUE_CHARS} characters"
            )
        return value

    def matches(self, notification: Notification) -> bool:
        if self.kinds and notification.kind not in self.kinds:
            return False
        if severity_rank(notification.severity) < severity_rank(self.min_severity):
            return False
        if self.sources and notification.source not in self.sources:
            return False
        if self.project_ids and notification.project_id not in self.project_ids:
            return False
        return not self.session_ids or notification.session_id in self.session_ids


def _parse_clock(value: str) -> time:
    if not _CLOCK_PATTERN.fullmatch(value):
        raise ValueError("Use a 24-hour HH:MM time")
    hours, minutes = value.split(":")
    return time(int(hours), int(minutes))


class NotificationQuietHours(BaseModel):
    """A daily window in which only severe notifications are delivered externally.

    Evaluated by the dispatcher at claim time; a held-back delivery becomes
    ``suppressed``. A window whose start is after its end spans midnight.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    start: str
    end: str
    timezone: str
    allow_min_severity: NotificationSeverity = NotificationSeverity.CRITICAL

    @field_validator("start", "end")
    @classmethod
    def _valid_clock(cls, value: str) -> str:
        _parse_clock(value)
        return value

    @field_validator("timezone")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"Unknown IANA timezone: {value}") from exc
        return value

    @model_validator(mode="after")
    def _non_empty_window(self) -> NotificationQuietHours:
        if self.start == self.end:
            raise ValueError("Quiet hours start and end must differ")
        return self

    def is_quiet(self, at: datetime) -> bool:
        """Whether ``at`` (timezone-aware) falls inside the window, in its timezone."""
        if at.tzinfo is None:
            raise ValueError("Quiet hours need a timezone-aware instant")
        local = at.astimezone(ZoneInfo(self.timezone)).time().replace(second=0, microsecond=0)
        start, end = _parse_clock(self.start), _parse_clock(self.end)
        if start < end:
            return start <= local < end
        return local >= start or local < end

    def holds_back(self, severity: NotificationSeverity, at: datetime) -> bool:
        """True when a notification of ``severity`` must not be delivered at ``at``."""
        if not self.is_quiet(at):
            return False
        return severity_rank(severity) < severity_rank(self.allow_min_severity)


class NotificationRateLimit(BaseModel):
    """At most ``max_count`` external deliveries per rule in any ``window_seconds``.

    Stored under ``config["rate_limit"]``; evaluated by the dispatcher at claim time.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_count: int = Field(ge=1)
    window_seconds: int = Field(ge=1)


class NotificationRuleSpec(BaseModel):
    """The writable part of a delivery rule (create and full replace)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=MAX_RULE_NAME_CHARS)
    enabled: bool = True
    match: NotificationRuleMatch = Field(default_factory=NotificationRuleMatch)
    sink: str = Field(min_length=1, max_length=MAX_SINK_NAME_CHARS, pattern=SINK_NAME_PATTERN)
    integration_connection_id: str | None = Field(
        default=None, min_length=1, max_length=MAX_INTEGRATION_ID_CHARS
    )
    config: dict[str, Any] = Field(default_factory=dict)
    quiet_hours: NotificationQuietHours | None = None

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        stripped = " ".join(value.split())
        if not stripped:
            raise ValueError("name must not be blank")
        return stripped

    @field_validator("config")
    @classmethod
    def _valid_config(cls, value: dict[str, Any]) -> dict[str, Any]:
        if len(value) > MAX_RULE_CONFIG_KEYS:
            raise ValueError(f"config accepts at most {MAX_RULE_CONFIG_KEYS} keys")
        if "rate_limit" in value:
            NotificationRateLimit.model_validate(value["rate_limit"])
        return value

    @property
    def rate_limit(self) -> NotificationRateLimit | None:
        raw = self.config.get("rate_limit")
        if raw is None:
            return None
        return NotificationRateLimit.model_validate(raw)


class NotificationRule(NotificationRuleSpec):
    """An owner's rule: which notifications to deliver, and through which sink."""

    id: UUID
    owner_id: str
    created_at: datetime
    updated_at: datetime


#: Namespace of the per-owner needs-input push rule ids (see ``attention_push_rule``).
_ATTENTION_PUSH_RULE_NAMESPACE = UUID("5b0c9d6e-3f1a-4c7e-9a2b-8d4e6f1a7c3b")
ATTENTION_PUSH_RULE_NAME = "Needs-input pushes"


def attention_push_rule(owner_id: str, sink: str, now: datetime) -> NotificationRule:
    """The rule that pushes an owner every "session needs you" moment (``push.enabled``).

    Its id is derived from the owner, so provisioning it twice (two devices
    registering at once) creates one rule. It selects only the attention items
    Forge raises itself, which is what the needs-input push always covered.
    """
    return NotificationRule(
        id=uuid5(_ATTENTION_PUSH_RULE_NAMESPACE, owner_id),
        owner_id=owner_id,
        name=ATTENTION_PUSH_RULE_NAME,
        match=NotificationRuleMatch(
            kinds=[NotificationKind.ATTENTION], sources=[NotificationSource.SYSTEM]
        ),
        sink=sink,
        created_at=now,
        updated_at=now,
    )


class TeamRouteEvent(StrEnum):
    """What a project's team route forwards to the team's messaging integration."""

    #: A gate, a permission prompt or a choice waiting on someone (attention, decision),
    #: other than a question put to one person.
    NEEDS_DECISION = "needs_decision"
    #: A question an agent put to one member (``ask_person``).
    PERSON_QUESTION = "person_question"
    #: Milestones and finished replies.
    PROGRESS = "progress"
    #: Errors a session reported.
    ERRORS = "errors"


class TeamDeliverTo(StrEnum):
    """Where a team route sends what it selects."""

    #: One post per item in a team channel (the originals, never each person's copy).
    CHANNEL = "channel"
    #: A direct message to each person the item is for (every person's row).
    RECIPIENT = "recipient"


#: Rule ``config`` keys of a project's team route.
TEAM_EVENT_KEY = "team_event"
TEAM_DELIVER_TO_KEY = "deliver_to"
TEAM_CHANNEL_KEY = "channel"
#: Rule ``config`` key holding the project a team route belongs to.
TEAM_PROJECT_KEY = "project_id"


@dataclass(frozen=True)
class TeamRoute:
    """A project's team route, read from a rule the project owns."""

    project_id: str
    event: TeamRouteEvent
    deliver_to: TeamDeliverTo
    channel: str = ""


def team_route(rule: NotificationRuleSpec, owner_id: str) -> TeamRoute | None:
    """The team route ``rule`` holds when a project owns it (``owner_id``), else ``None``.

    A project-owned rule that does not name a valid route raises: it would otherwise
    select nothing and the team would never hear of anything.
    """
    project_id = rule.config.get(TEAM_PROJECT_KEY)
    if not isinstance(project_id, str) or owner_id != project_owner_id(project_id):
        return None
    try:
        return TeamRoute(
            project_id=project_id,
            event=TeamRouteEvent(rule.config[TEAM_EVENT_KEY]),
            deliver_to=TeamDeliverTo(rule.config[TEAM_DELIVER_TO_KEY]),
            channel=str(rule.config.get(TEAM_CHANNEL_KEY) or ""),
        )
    except (KeyError, ValueError) as exc:
        raise ValueError(
            f"Team route {rule.name!r} of project {project_id} is malformed ({exc}); "
            "set it again from the project's Team integrations"
        ) from None


def team_event_selects(event: TeamRouteEvent, notification: Notification) -> bool:
    """Whether ``notification`` is the kind of item ``event`` forwards."""
    asked = notification.metadata.get(ASKED_PERSON_KEY)
    match event:
        case TeamRouteEvent.PERSON_QUESTION:
            return bool(asked)
        case TeamRouteEvent.NEEDS_DECISION:
            return notification.kind in APPROVER_KINDS and not asked
        case TeamRouteEvent.PROGRESS:
            return notification.kind in (NotificationKind.MILESTONE, NotificationKind.REPLY_READY)
        case TeamRouteEvent.ERRORS:
            return notification.kind is NotificationKind.ERROR
    return False


def _team_route_selects(route: TeamRoute, notification: Notification) -> bool:
    if notification.project_id != route.project_id:
        return False
    if route.deliver_to is TeamDeliverTo.CHANNEL and notification.copy_of is not None:
        return False
    return team_event_selects(route.event, notification)


def rule_owner_keys(notification: Notification) -> list[str]:
    """Owners whose rules may select ``notification``: its person, and its project."""
    keys = [notification.owner_id]
    if notification.project_id:
        keys.append(project_owner_id(notification.project_id))
    return keys


def rules_matching(
    notification: Notification, rules: list[NotificationRule]
) -> list[NotificationRule]:
    """The enabled rules of the notification's owner that select it.

    Pure: the projection calls it inside the insert transaction to schedule outbox
    rows. Quiet hours and rate limits are NOT applied here; the dispatcher evaluates
    them when it claims a delivery, so a held-back message is recorded as suppressed.
    A feed-only notification (``FEED_ONLY_KEY``) matches no rule at all.
    """
    if notification.metadata.get(FEED_ONLY_KEY) is True:
        return []
    selected: list[NotificationRule] = []
    for rule in rules:
        if not rule.enabled:
            continue
        route = team_route(rule, rule.owner_id)
        if route is not None:
            if _team_route_selects(route, notification):
                selected.append(rule)
            continue
        if rule.owner_id == notification.owner_id and rule.match.matches(notification):
            selected.append(rule)
    return selected


class DeliveryStatus(StrEnum):
    PENDING = "pending"
    CLAIMED = "claimed"
    DELIVERED = "delivered"
    FAILED = "failed"
    DEAD = "dead"
    SUPPRESSED = "suppressed"


class NotificationDelivery(BaseModel):
    """One outbox row: a notification scheduled for one rule's sink."""

    model_config = ConfigDict(frozen=True)

    id: UUID
    notification_id: UUID
    rule_id: UUID
    sink: str
    status: DeliveryStatus
    attempts: int = Field(ge=0)
    next_attempt_at: datetime
    lease_until: datetime | None = None
    last_error: str | None = None
    delivered_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class ClaimedDelivery:
    """A leased delivery with everything a dispatcher needs to render and route it.

    ``delivery.attempts`` already counts this claim. The pair ``(delivery.id,
    delivery.attempts)`` fences the settle calls: a worker whose lease expired and
    was re-claimed by another can no longer settle the row.
    """

    delivery: NotificationDelivery
    notification: Notification
    rule: NotificationRule


@dataclass(frozen=True)
class NotificationSinkInfo:
    """A sink a rule may name, as shown by ``GET /notifications/sinks``."""

    name: str
    label: str
    requires_integration: bool = False


#: The sink name for rules that deliver through an owner's messaging integration.
INTEGRATION_SINK = NotificationSinkInfo(
    name="integration", label="Messaging integration", requires_integration=True
)


@dataclass(frozen=True)
class PendingNotificationImage:
    """A claimed image copy: what to fetch, for which notification, and its claim fence.

    ``attempts`` already counts this claim; ``(notification_id, attempts)`` fences the
    settle calls so a worker whose lease expired can no longer settle the row.
    """

    notification_id: UUID
    session_id: UUID | None
    ref: NotificationImageRef
    attempts: int


@dataclass(frozen=True)
class FetchedImage:
    """Bytes fetched for an image, with the content type their source declared."""

    content: bytes
    content_type: str


@dataclass(frozen=True)
class ProcessedNotificationImage:
    """A decoded image ready to store: the original bytes plus a bounded thumbnail."""

    mime: str
    width: int
    height: int
    content: bytes
    thumbnail_mime: str
    thumbnail_width: int
    thumbnail_height: int
    thumbnail: bytes


@dataclass(frozen=True)
class LegacyNotificationImage:
    """A settled ``forge_notification_images`` row whose notification has no
    attachments yet (LEX-3065 backfill). ``content`` is the stored original for a
    ``ready`` row, ``None`` for a ``failed`` one (``error`` says why)."""

    notification_id: UUID
    session_id: UUID | None
    source_kind: str
    source_ref: str
    alt: str | None
    state: NotificationImageState
    mime: str | None
    error: str | None
    content: bytes | None
    created_at: datetime


@dataclass(frozen=True)
class PendingAttachmentThumb:
    """A claimed thumbnail render (LEX-3062): which attachment, its bytes' digest, and the
    claim fence. ``attempts`` already counts this claim; ``(notification_id, index,
    attempts)`` fences the settle calls like the image copies."""

    notification_id: UUID
    index: int
    kind: AttachmentKind
    mime: str
    name: str
    sha256: str
    attempts: int


@dataclass(frozen=True)
class RenderedThumbnail:
    """A thumbnail ready to store: encoded bytes within the size bound, and its pixels."""

    mime: str
    width: int
    height: int
    content: bytes


@dataclass(frozen=True)
class AttachmentThumbContent:
    """Stored thumbnail bytes as the ``/thumb`` route serves them."""

    mime: str
    sha256: str
    content: bytes


class ThumbnailOutcome(StrEnum):
    """How a render that produced no thumbnail settles."""

    FAILED = "failed"
    NONE = "none"


class ThumbnailRenderError(Exception):
    """A render produced no thumbnail. The message is the reason readers see.

    ``outcome`` is the state the attachment settles in; ``reason_code`` names what
    happened for the health counters (``timed_out``, ``too_large``, ``unavailable``,
    ``unsupported``, ``render_failed``).
    """

    def __init__(self, message: str, *, outcome: ThumbnailOutcome, reason_code: str) -> None:
        super().__init__(message)
        self.outcome = outcome
        self.reason_code = reason_code


@dataclass(frozen=True)
class ThumbSettle:
    """What one fenced thumbnail settle did.

    ``applied``: the claim was still current and the attachment settled. ``completed``:
    this settle left the notification with no pending thumbnail, decided under a
    per-notification lock, so exactly one settle of a notification reports it. It is
    truthy when it applied.
    """

    applied: bool
    completed: bool = False

    def __bool__(self) -> bool:
        return self.applied


class ThumbnailRendererUnavailableError(Exception):
    """The thumbnail renderer cannot run on this host (for example, its workspace
    cannot be created). The message names the setting and the remedy; Forge starts
    without rendering thumbnails and says so on ``/health``."""


@dataclass(frozen=True)
class NotificationImageContent:
    """Stored image bytes as the image route serves them."""

    mime: str
    content: bytes
