"""Shared contract for Forge session notifications.

A notification starts life as a durable ``conversation.turn`` in a session's event
log (written by the Skuld broker), or as a system event raised by Forge itself.
Forge projects both into its cursor-ordered notification feed. Skuld builds turns
with :func:`build_notification_turn`; Forge reads them back with
:func:`draft_from_log_payload`. Keeping both sides here means the turn shape, the
limits and the deterministic ids cannot drift between producer and projector.

A draft may carry one image reference (:class:`NotificationImageRef`). Forge copies
the referenced bytes once when it records the notification and serves its own
durable copy at :data:`NOTIFICATION_IMAGE_PATH`.

A draft may carry documents (:class:`NotificationAttachmentRef`, LEX-3057): present-file
ids or https URLs. Forge resolves each against its durable presented-file store, keeps
the bytes for as long as the notification exists (never with the session) and serves
them at :data:`NOTIFICATION_ATTACHMENT_PATH`. ``details`` (long Markdown), ``sensitivity``,
``delivery``, ``stream`` and ``supersedes`` travel with them.

A draft may also carry a speak intent (:class:`NotificationSpeak`): the words a
voice client may say aloud for it and how soon. Forge only stores and serves the
intent; whether and when anything is spoken is the reader's decision.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Iterable
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal
from urllib.parse import urlencode, urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_serializer,
    model_validator,
)

# Protocol limits. They bound what a model may persist per notification; they are
# part of the wire contract shared by Skuld, Forge and clients, not tunables.
MAX_TITLE_CHARS = 200
MAX_BODY_CHARS = 4000
#: What a notification says when its attachments were not stored because the
#: presented-file store is full (design §10); it is sent text-only (LEX-3065).
STORAGE_FULL_NOTE = "Attachment not stored (storage full)"
#: The refusal code of a full presented-file store (HTTP 507, ``detail.code``).
STORAGE_FULL_CODE = "storage_full"
MAX_LINKS = 10
MAX_LINK_LABEL_CHARS = 200
MAX_LINK_URL_CHARS = 2048
MAX_CORRELATION_ID_CHARS = 200
#: The most notifications/incidents one notice may resolve (wire contract, LEX-1442).
MAX_RESOLVES = 20

# Structured-question protocol limits (LEX-1412), shared by producers and readers.
MAX_ASK_ITEMS = 8
MAX_ASK_ITEM_ID_CHARS = 64
ASK_ITEM_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"
MAX_ASK_TEXT_CHARS = 2000
MAX_ASK_HEADER_CHARS = 80
MAX_ASK_OPTIONS = 8
MAX_ASK_OPTION_LABEL_CHARS = 120
MAX_ASK_OPTION_DESCRIPTION_CHARS = 500
MAX_ASK_BYTES = 32 * 1024
#: What happens to an unanswered item when no option applies (``default.option``).
ASK_DEFAULT_NONE = "none"
#: The label suffix older producers used to mark a recommendation; still honoured.
RECOMMENDED_LABEL_SUFFIX = "(recommended)"
#: An ISO-8601 duration (``PT4H``, ``P1D``, ``P1DT12H``, ``PT30M``) for ``default.after``.
ISO_DURATION_PATTERN = re.compile(r"^P(?!$)(\d+W)?(\d+D)?(T(?=\d)(\d+H)?(\d+M)?(\d+(\.\d+)?S)?)?$")

# Image protocol limits: what a producer may attach and what Forge will copy. Like
# the text limits above they are wire contract, not tunables.
MAX_IMAGE_ALT_CHARS = 300
MAX_IMAGE_URL_CHARS = MAX_LINK_URL_CHARS
#: A present-file id exactly as the Skuld broker issues it (``pf_`` + 32 hex digits).
PRESENTED_FILE_ID_PATTERN = r"^pf_[0-9a-f]{32}$"
#: The largest image Forge copies for one notification.
MAX_IMAGE_BYTES = 10 * 1024 * 1024
#: The most pixels Forge decodes for one image (a decompression-bomb bound).
MAX_IMAGE_PIXELS = 40_000_000
#: Image types a notification image may have. The fetched bytes must be declared as
#: one of them AND decode as one of them; Forge stores the decoded type.
NOTIFICATION_IMAGE_MIME_TYPES: frozenset[str] = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp"}
)
#: Where Forge serves a notification's stored image; ``?variant=thumb`` is the thumbnail.
NOTIFICATION_IMAGE_PATH = "/api/v1/forge/notifications/{notification_id}/image"
NOTIFICATION_IMAGE_THUMB_VARIANT = "thumb"
#: ``?variant=standby``: the StandBy slide's rendition (LEX-3052), rendered on request
#: from the stored original (PNG, long side bounded by ``notifications.images``).
NOTIFICATION_IMAGE_STANDBY_VARIANT = "standby"

#: The longest speak text, counted after trimming: what a voice client says aloud for
#: one notification. Wire contract like the limits above, not a tunable.
MAX_SPEAK_TEXT_CHARS = 600

# Attachment protocol limits (LEX-3057, rich notifications S1). Wire contract like the
# limits above: they bound what one notification may carry, they are not tunables.
#: The most documents one notification carries.
MAX_ATTACHMENTS = 6
#: The largest attached file (the present-file cap).
MAX_ATTACHMENT_BYTES = 50 * 1024 * 1024
#: The most attached bytes one notification carries, all files together.
MAX_NOTIFICATION_ATTACHMENT_BYTES = 100 * 1024 * 1024
MAX_ATTACHMENT_LABEL_CHARS = 200
MAX_ATTACHMENT_ALT_CHARS = MAX_IMAGE_ALT_CHARS
#: ``details``: long Markdown shown in the app only, never sent to APNs (UTF-8 bytes).
MAX_DETAILS_BYTES = 32 * 1024
#: A grouping key: lowercase letters, digits and dashes (a session id fits too).
STREAM_PATTERN = r"^[a-z0-9-]{1,40}$"
#: A sender's own id for one notification: a retry with it returns the one already
#: recorded (LEX-3058). The same form as a message request_id.
IDEMPOTENCY_KEY_PATTERN = r"^[A-Za-z0-9._:-]{1,200}$"
#: Where Forge serves one attachment of a notification; ``/thumb`` is its thumbnail.
NOTIFICATION_ATTACHMENT_PATH = "/api/v1/forge/notifications/{notification_id}/attachments/{index}"

NOTIFICATION_TOOL_NAME = "forge_notification"
NOTIFICATION_TURN_KIND = "notification"

# Fixed namespace: ids derived from a dedupe key are stable across retries, hosts
# and releases, so a replayed producer frame always maps to the same notification.
NOTIFICATION_NAMESPACE = uuid.UUID("5f0c8a4e-4a55-4f4e-9d1b-6f7267652d6e")


class NotificationKind(StrEnum):
    MILESTONE = "milestone"
    DECISION = "decision"
    ATTENTION = "attention"
    REPLY_READY = "reply_ready"
    ERROR = "error"
    INFO = "info"


# Kinds a model may raise through the Forge MCP. reply_ready is derived by Forge
# from the durable final output and can never be claimed by a model.
AGENT_KINDS: frozenset[NotificationKind] = frozenset(
    {
        NotificationKind.MILESTONE,
        NotificationKind.DECISION,
        NotificationKind.ATTENTION,
        NotificationKind.ERROR,
        NotificationKind.INFO,
    }
)


class NotificationSeverity(StrEnum):
    INFO = "info"
    SUCCESS = "success"
    WARNING = "warning"
    CRITICAL = "critical"


_SEVERITY_ORDER = (
    NotificationSeverity.INFO,
    NotificationSeverity.SUCCESS,
    NotificationSeverity.WARNING,
    NotificationSeverity.CRITICAL,
)


def severity_rank(severity: NotificationSeverity | str) -> int:
    """Return a comparable rank; unknown values rank lowest."""
    try:
        return _SEVERITY_ORDER.index(NotificationSeverity(severity))
    except ValueError:
        return 0


class NotificationSource(StrEnum):
    AGENT = "agent"
    SYSTEM = "system"
    OPERATOR = "operator"


class NotificationLinkKind(StrEnum):
    URL = "url"
    FILE = "file"
    PR = "pr"
    SESSION = "session"
    ARTIFACT = "artifact"


class NotificationLink(BaseModel):
    label: str = Field(min_length=1, max_length=MAX_LINK_LABEL_CHARS)
    url: str | None = Field(default=None, max_length=MAX_LINK_URL_CHARS)
    kind: NotificationLinkKind = NotificationLinkKind.URL
    file_id: str | None = Field(default=None, max_length=MAX_LINK_LABEL_CHARS)


#: The host-qualified question reference ``question:<host>:<notification uuid>``
#: (control-plane identity §5b). A bare uuid is refused: a coordinator on one host
#: relays another host's question by naming that host.
QUESTION_REF_PATTERN = r"^question:[^:]+:[0-9a-f-]{36}$"


def question_ref(host: str, notification_id: uuid.UUID | str) -> str:
    """The question reference for ``notification_id`` recorded on ``host``."""
    return f"question:{host}:{notification_id}"


def parse_question_ref(ref: str) -> tuple[str, uuid.UUID] | None:
    """``(host, notification id)`` of a question ref, or ``None`` when it is not one."""
    if re.fullmatch(QUESTION_REF_PATTERN, ref) is None:
        return None
    _, host, raw_id = ref.split(":", 2)
    try:
        return host, uuid.UUID(raw_id)
    except ValueError:
        return None


#: The notice fields that carry question signals (F11b), stored in the notification's
#: ``metadata`` and served on the read wire.
QUESTION_FIELDS = ("question", "about_question", "ask")


class QuestionAction(StrEnum):
    """What a notice does to an earlier question (F11b, cp-api ``NotifyQuestionFields``).

    Only the asking session may remind, replace, resolve or withdraw its question; any
    session filed in the same project may relay it. The control plane enforces that and
    records anything else as an error, never applied.
    """

    REMIND = "remind"
    REPLACE = "replace"
    RELAY = "relay"
    RESOLVED = "resolved"
    WITHDRAWN = "withdrawn"


class AboutQuestion(BaseModel):
    """The question a notice refers to, and what it does to it."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=QUESTION_REF_PATTERN)
    action: QuestionAction


class AskOption(BaseModel):
    """One user-visible choice; labels identify selections within their item."""

    model_config = ConfigDict(extra="forbid", strict=True)

    label: str = Field(min_length=1, max_length=MAX_ASK_OPTION_LABEL_CHARS)
    description: str | None = Field(default=None, max_length=MAX_ASK_OPTION_DESCRIPTION_CHARS)
    recommended: bool | None = Field(
        default=None, description="The asking agent recommends this option (at most one per item)."
    )

    @property
    def is_recommended(self) -> bool:
        """``recommended: true``, or the older ``… (Recommended)`` label suffix."""
        return self.recommended is True or (
            self.label.strip().lower().endswith(RECOMMENDED_LABEL_SUFFIX)
        )

    @field_validator("recommended", mode="before")
    @classmethod
    def _recommended_not_null(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("omit recommended instead of setting null")
        return value

    @field_validator("description", mode="before")
    @classmethod
    def _description_string(cls, value: Any) -> Any:
        if value is None or (isinstance(value, str) and "\x00" in value):
            raise ValueError("option description must be a string containing no NUL")
        return value

    @field_validator("label")
    @classmethod
    def _nonblank_label(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            raise ValueError("option label must be nonblank and contain no NUL")
        return value


def _aware_timestamp(value: str, field: str) -> str:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field} must be an ISO-8601 timestamp with a timezone") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field} must be an ISO-8601 timestamp with a timezone")
    return value


class AskDefault(BaseModel):
    """What happens if the user does not answer an item, and when."""

    model_config = ConfigDict(extra="forbid", strict=True)

    option: str = Field(
        min_length=1,
        max_length=MAX_ASK_OPTION_LABEL_CHARS,
        description=f"The option label taken if unanswered, or {ASK_DEFAULT_NONE!r}.",
    )
    after: str = Field(
        min_length=1,
        max_length=64,
        description="When: an ISO-8601 timestamp with timezone, or an ISO-8601 duration "
        "from the notification (PT4H, P1D).",
    )

    @field_validator("after")
    @classmethod
    def _timestamp_or_duration(cls, value: str) -> str:
        if ISO_DURATION_PATTERN.match(value):
            return value
        return _aware_timestamp(value, "default.after")


class AskItem(BaseModel):
    """An answerable question or an action the user reports completing; never executable."""

    model_config = ConfigDict(extra="forbid", strict=True)

    id: str = Field(min_length=1, max_length=MAX_ASK_ITEM_ID_CHARS, pattern=ASK_ITEM_ID_PATTERN)
    kind: Literal["question", "action"]
    text: str = Field(min_length=1, max_length=MAX_ASK_TEXT_CHARS)
    header: str | None = Field(default=None, min_length=1, max_length=MAX_ASK_HEADER_CHARS)
    options: list[AskOption] | None = Field(default=None, min_length=1, max_length=MAX_ASK_OPTIONS)
    multi_select: bool | None = None
    allow_text: bool | None = None
    default: AskDefault | None = None
    deadline: str | None = Field(
        default=None,
        max_length=64,
        description="Optional ISO-8601 timestamp (with timezone) the answer is needed by.",
    )

    @field_validator("deadline")
    @classmethod
    def _deadline_timestamp(cls, value: str | None) -> str | None:
        return None if value is None else _aware_timestamp(value, "deadline")

    @property
    def recommended_option(self) -> AskOption | None:
        return next((option for option in self.options or [] if option.is_recommended), None)

    @field_validator(
        "header", "options", "multi_select", "allow_text", "default", "deadline", mode="before"
    )
    @classmethod
    def _supplied_fields_are_not_null(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("omit optional item fields instead of setting null")
        return value

    @field_validator("text", "header")
    @classmethod
    def _nonblank_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip() or "\x00" in value:
            raise ValueError("item text and header must be nonblank and contain no NUL")
        return value

    @model_validator(mode="after")
    def _unique_options(self) -> AskItem:
        labels = [option.label for option in self.options or []]
        if len(labels) != len(set(labels)):
            raise ValueError("option labels must be unique within each item")
        if self.kind == "question" and self.allow_text is False and not self.options:
            raise ValueError("question items must allow text or provide options")
        if sum(option.is_recommended for option in self.options or []) > 1:
            raise ValueError("at most one option per item may be recommended")
        if (
            self.default is not None
            and self.default.option != ASK_DEFAULT_NONE
            and self.default.option not in labels
        ):
            raise ValueError(
                f"default.option must be one of this item's option labels or {ASK_DEFAULT_NONE!r}"
            )
        return self


class NotificationAsk(BaseModel):
    """Optional structured items on one ordinary F11b Question notification."""

    model_config = ConfigDict(extra="forbid", strict=True)

    items: list[AskItem] = Field(min_length=1, max_length=MAX_ASK_ITEMS)

    def wire(self) -> dict[str, Any]:
        # Omitted flags stay omitted: clients use multi_select=false, allow_text=true.
        return self.model_dump(mode="json")

    @model_serializer
    def _serialize(self) -> dict[str, Any]:
        return {
            "items": [
                item.model_dump(mode="json", exclude_none=True, exclude_unset=True)
                for item in self.items
            ]
        }

    @model_validator(mode="after")
    def _bounded_unique_items(self) -> NotificationAsk:
        ids = [item.id for item in self.items]
        if len(ids) != len(set(ids)):
            raise ValueError("ask item ids must be unique")
        encoded = json.dumps(self.wire(), ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > MAX_ASK_BYTES:
            raise ValueError(f"ask must be at most {MAX_ASK_BYTES} UTF-8 bytes")
        return self


class NotificationImageSourceKind(StrEnum):
    FILE_ID = "file_id"
    URL = "url"


class NotificationImageRef(BaseModel):
    """An image a producer attaches: a present-file id OR an https URL, plus alt text.

    Forge copies the bytes once when it records the notification (through the
    session's broker for ``file_id``, by HTTP GET for ``url``) and serves its own
    durable copy; the reference itself is never handed to readers as the image.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    file_id: str | None = Field(default=None, pattern=PRESENTED_FILE_ID_PATTERN)
    url: str | None = Field(default=None, min_length=1, max_length=MAX_IMAGE_URL_CHARS)
    alt: str | None = Field(default=None, max_length=MAX_IMAGE_ALT_CHARS)

    @field_validator("url")
    @classmethod
    def _https_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlsplit(value)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("image url must be an absolute https:// URL")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("image url must not carry credentials")
        return value

    @field_validator("alt")
    @classmethod
    def _normalize_alt(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return " ".join(value.split()) or None

    @model_validator(mode="after")
    def _exactly_one_source(self) -> NotificationImageRef:
        if (self.file_id is None) == (self.url is None):
            raise ValueError("image needs exactly one of file_id (from present-file) or url")
        return self

    @property
    def source_kind(self) -> NotificationImageSourceKind:
        if self.file_id is not None:
            return NotificationImageSourceKind.FILE_ID
        return NotificationImageSourceKind.URL

    @property
    def source_ref(self) -> str:
        """The file id or URL, whichever this reference carries."""
        return self.file_id if self.file_id is not None else str(self.url)

    def wire(self) -> dict[str, str]:
        """The JSON form without absent fields (``{"file_id"}`` or ``{"url"}``, ``alt``)."""
        return self.model_dump(mode="json", exclude_none=True)


class SpeakPriority(StrEnum):
    """How soon a speak intent should be said: right away, or at the next good moment."""

    NOW = "now"
    NEXT_WINDOW = "next_window"


class NotificationSpeak(BaseModel):
    """What a voice client may say aloud for a notification, and how soon.

    Forge stores and serves it unchanged; it never speaks or delivers it. Only agent
    kinds may carry one (never ``reply_ready``).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_SPEAK_TEXT_CHARS),
    ]
    priority: SpeakPriority = SpeakPriority.NOW

    @field_validator("text")
    @classmethod
    def _no_nul(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("speak text must not contain NUL")
        return value

    def wire(self) -> dict[str, str]:
        return self.model_dump(mode="json")


class AttachmentRole(StrEnum):
    """The primary attachment is the tap target; the others support it."""

    PRIMARY = "primary"
    SUPPORTING = "supporting"


class AttachmentKind(StrEnum):
    """What an attachment is, detected from its bytes (never from its name)."""

    IMAGE = "image"
    PDF = "pdf"
    MARKDOWN = "markdown"
    HTML = "html"
    TEXT = "text"
    MEDIA = "media"
    OFFICE = "office"
    OTHER = "other"


class NotificationSensitivity(StrEnum):
    """``private``: the lock screen shows a generic line, never the title (design §5.3)."""

    NORMAL = "normal"
    PRIVATE = "private"


class NotificationDeliveryLevel(StrEnum):
    """How loudly a notification reaches a device (design §8); ``auto`` picks by kind."""

    AUTO = "auto"
    ALERT = "alert"
    PASSIVE = "passive"
    SILENT = "silent"


class NotificationAttachmentRef(BaseModel):
    """A document a producer attaches: a present-file id OR an https URL.

    Forge copies a ``url`` once at send time (so the link cannot rot) and keeps every
    attached file for as long as the notification exists, whatever happens to the
    session. ``role`` is filled in by the draft: exactly one attachment is primary.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    file_id: str | None = Field(default=None, pattern=PRESENTED_FILE_ID_PATTERN)
    url: str | None = Field(default=None, min_length=1, max_length=MAX_LINK_URL_CHARS)
    role: AttachmentRole | None = None
    label: str | None = Field(default=None, max_length=MAX_ATTACHMENT_LABEL_CHARS)
    alt: str | None = Field(default=None, max_length=MAX_ATTACHMENT_ALT_CHARS)

    @field_validator("url")
    @classmethod
    def _https_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlsplit(value)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("attachment url must be an absolute https:// URL")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("attachment url must not carry credentials")
        return value

    @field_validator("label", "alt")
    @classmethod
    def _one_line(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if "\x00" in value:
            raise ValueError("must not contain NUL")
        return " ".join(value.split()) or None

    @model_validator(mode="after")
    def _exactly_one_source(self) -> NotificationAttachmentRef:
        if (self.file_id is None) == (self.url is None):
            raise ValueError(
                "each attachment needs exactly one of file_id (from present-file) or url"
            )
        return self

    def wire(self) -> dict[str, str]:
        """The JSON form without absent fields."""
        return self.model_dump(mode="json", exclude_none=True)


def with_primary(refs: list[NotificationAttachmentRef]) -> list[NotificationAttachmentRef]:
    """``refs`` with exactly one primary: the one marked, else the first.

    More than one ``primary`` is an error (raised as ``ValueError``); every other
    attachment becomes ``supporting``.
    """
    marked = [i for i, ref in enumerate(refs) if ref.role is AttachmentRole.PRIMARY]
    if len(marked) > 1:
        raise ValueError(
            "at most one attachment may have role=primary (attachments "
            + ", ".join(str(i) for i in marked)
            + " do)"
        )
    primary = marked[0] if marked else 0
    return [
        ref.model_copy(
            update={"role": AttachmentRole.PRIMARY if i == primary else AttachmentRole.SUPPORTING}
        )
        for i, ref in enumerate(refs)
    ]


def notification_attachment_url(
    notification_id: uuid.UUID | str,
    index: int,
    *,
    thumbnail: bool = False,
    instance_id: str | None = None,
) -> str:
    """The Forge-relative URL of one attachment (or its thumbnail) of a notification."""
    path = NOTIFICATION_ATTACHMENT_PATH.format(notification_id=notification_id, index=index)
    if thumbnail:
        path += "/thumb"
    if instance_id:
        return f"{path}?{urlencode([('instance_id', instance_id)])}"
    return path


#: LEX-3052 r1: a node's signed, expiring link to a notification's StandBy rendition.
#: The phone's notification service fetches it with no credential: the signature,
#: checked by the node that made it, is the authority. ``expires`` and ``signature``
#: are its query parameters (``instance_id`` too through a Guild facade).
NOTIFICATION_STANDBY_LINK_PATH = "/api/v1/forge/notifications/{notification_id}/standby-image"
NOTIFICATION_STANDBY_LINK_PATTERN = (
    r"/api/v1/forge/notifications/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}/standby-image"
)


def notification_standby_link(
    notification_id: uuid.UUID | str,
    *,
    expires: int,
    signature: str,
    instance_id: str | None = None,
) -> str:
    """The Forge-relative signed StandBy image link (see the path's comment)."""
    params = [("expires", str(expires)), ("signature", signature)]
    if instance_id:
        params.append(("instance_id", instance_id))
    path = NOTIFICATION_STANDBY_LINK_PATH.format(notification_id=notification_id)
    return f"{path}?{urlencode(params)}"


def notification_image_url(
    notification_id: uuid.UUID | str,
    *,
    thumbnail: bool = False,
    instance_id: str | None = None,
    variant: str | None = None,
) -> str:
    """The Forge-relative URL of a notification's stored image (or its thumbnail).

    ``instance_id`` is added only by a Guild facade, so a fleet-wide client reaches
    the node that holds the image; a single Forge returns the plain URL. ``variant``
    names another rendition (``standby``); ``thumbnail`` is ``variant="thumb"``.
    """
    if thumbnail and variant is not None:
        raise ValueError("Give thumbnail or variant, not both")
    path = NOTIFICATION_IMAGE_PATH.format(notification_id=notification_id)
    params: list[tuple[str, str]] = []
    if thumbnail:
        variant = NOTIFICATION_IMAGE_THUMB_VARIANT
    if variant:
        params.append(("variant", variant))
    if instance_id:
        params.append(("instance_id", instance_id))
    if not params:
        return path
    return f"{path}?{urlencode(params)}"


class NotificationDraft(BaseModel):
    """What a producer asks to publish; Forge adds identity, ownership and order."""

    kind: NotificationKind
    severity: NotificationSeverity = NotificationSeverity.INFO
    title: str = Field(min_length=1, max_length=MAX_TITLE_CHARS)
    body: str = Field(default="", max_length=MAX_BODY_CHARS)
    links: list[NotificationLink] = Field(default_factory=list, max_length=MAX_LINKS)
    correlation_id: str | None = Field(default=None, max_length=MAX_CORRELATION_ID_CHARS)
    question: bool | None = Field(
        default=None,
        description=(
            "true declares a Question the user must answer; a notice that carries the "
            "field (true or false) is never inferred to be one"
        ),
    )
    about_question: AboutQuestion | None = None
    ask: NotificationAsk | None = None
    resolves: list[str] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_RESOLVES,
        description=(
            "What this notice resolves (LEX-1442): notification ids, or correlation ids "
            "standing for every earlier notification of that incident. Same owner only."
        ),
    )

    @field_validator("resolves")
    @classmethod
    def _resolves_refs(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        refs = [" ".join(ref.split()) for ref in value]
        if any(not ref or len(ref) > MAX_CORRELATION_ID_CHARS for ref in refs):
            raise ValueError(f"resolves items must be 1-{MAX_CORRELATION_ID_CHARS} character ids")
        return list(dict.fromkeys(refs))

    @model_validator(mode="before")
    @classmethod
    def _ask_requires_question(cls, value: Any) -> Any:
        if (
            isinstance(value, dict)
            and value.get("ask") is not None
            and value.get("question") is not True
        ):
            raise ValueError("ask requires question=true")
        return value

    def resolution_metadata(self) -> dict:
        """The resolution refs this draft carries, for ``metadata`` (only when set)."""
        return {"resolves": list(self.resolves)} if self.resolves else {}

    def question_metadata(self) -> dict:
        """The question signals this draft carries, for ``metadata`` (only those set)."""
        out: dict = {}
        if self.question is not None:
            out["question"] = self.question
        if self.about_question is not None:
            out["about_question"] = self.about_question.model_dump(mode="json")
        if self.ask is not None:
            out["ask"] = self.ask.wire()
        return out

    image: NotificationImageRef | None = None
    speak: NotificationSpeak | None = None
    details: str | None = Field(
        default=None,
        description=(
            f"Long Markdown (at most {MAX_DETAILS_BYTES} UTF-8 bytes) shown in the app and "
            "the expanded notification; never sent to APNs."
        ),
    )
    attachments: list[NotificationAttachmentRef] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_ATTACHMENTS,
        description="Documents carried by the notification; exactly one is primary.",
    )
    sensitivity: NotificationSensitivity | None = Field(
        default=None, description="normal (default) or private (the agent marks it sensitive)."
    )
    delivery: NotificationDeliveryLevel | None = Field(
        default=None, description="auto (default), alert, passive or silent."
    )
    stream: str | None = Field(
        default=None,
        pattern=STREAM_PATTERN,
        description="Grouping key ([a-z0-9-]{1,40}); the session when omitted.",
    )
    supersedes: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_CORRELATION_ID_CHARS,
        description="A correlation_id: this notification replaces that one's.",
    )

    @field_validator("details")
    @classmethod
    def _bounded_details(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if "\x00" in value:
            raise ValueError("details must not contain NUL")
        value = value.strip()
        size = len(value.encode("utf-8"))
        if size > MAX_DETAILS_BYTES:
            raise ValueError(
                f"details is {size} UTF-8 bytes; at most {MAX_DETAILS_BYTES} are allowed. "
                "Attach a longer text as a Markdown file instead"
            )
        return value or None

    @field_validator("attachments")
    @classmethod
    def _one_primary(
        cls, value: list[NotificationAttachmentRef] | None
    ) -> list[NotificationAttachmentRef] | None:
        return None if value is None else with_primary(value)

    @field_validator("supersedes")
    @classmethod
    def _supersedes_one_line(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = " ".join(value.split())
        if not value:
            raise ValueError("supersedes must not be blank")
        return value

    def rich_metadata(self) -> dict[str, Any]:
        """``details``/``sensitivity``/``delivery``/``stream``/``supersedes`` as set."""
        out: dict[str, Any] = {}
        if self.details is not None:
            out["details"] = self.details
        if self.sensitivity is not None:
            out["sensitivity"] = self.sensitivity.value
        if self.delivery is not None:
            out["delivery"] = self.delivery.value
        if self.stream is not None:
            out["stream"] = self.stream
        if self.supersedes is not None:
            out["supersedes"] = self.supersedes
        return out

    def without_rich_fields(self) -> NotificationDraft:
        """This draft as a Forge with attachments turned off records it."""
        return self.model_copy(
            update={
                "details": None,
                "attachments": None,
                "sensitivity": None,
                "delivery": None,
                "stream": None,
                "supersedes": None,
            }
        )

    def text_only_storage_full(self) -> NotificationDraft:
        """This draft sent without its attachments because the store is full (design
        §10): the body says so, so the reader knows a document was meant to come.

        Text only means no file at all: ``image`` and the ``links[kind=file]`` go too,
        because Forge would otherwise map them to attachments again (the LEX-3057
        legacy mapping, or the image backfill), under a body that says nothing was
        stored.
        """
        body = self.body.rstrip()
        room = MAX_BODY_CHARS - len(STORAGE_FULL_NOTE) - (2 if body else 0)
        if len(body) > room:
            # Marked, never silent: the note is what the reader must see.
            body = body[: max(room - 1, 0)].rstrip() + "…"
        return self.model_copy(
            update={
                "attachments": None,
                "image": None,
                "links": [
                    link for link in self.links if link.kind is not NotificationLinkKind.FILE
                ],
                "body": f"{body}\n\n{STORAGE_FULL_NOTE}" if body else STORAGE_FULL_NOTE,
            }
        )

    @model_validator(mode="after")
    def _speak_only_on_agent_kinds(self) -> NotificationDraft:
        if self.speak is not None and self.kind not in AGENT_KINDS:
            raise ValueError(f"speak is not allowed on {self.kind.value} notifications")
        return self

    @field_validator("title")
    @classmethod
    def _strip_title(cls, value: str) -> str:
        stripped = " ".join(value.split())
        if not stripped:
            raise ValueError("title must not be blank")
        return stripped

    @field_validator("body")
    @classmethod
    def _strip_body(cls, value: str) -> str:
        return value.strip()


_PRESENTED_FILE_ID = re.compile(PRESENTED_FILE_ID_PATTERN)


def legacy_file_ids(draft: NotificationDraft) -> list[str]:
    """The present-file ids an old-shape draft names, in attachment order.

    ``image.file_id`` first, then every ``links[kind=file]`` that is a present-file
    id. These stand for the draft's attachments (LEX-3057 legacy mapping); a draft
    that sends ``attachments`` itself names none.
    """
    if draft.attachments is not None:
        return []
    ids: list[str] = []
    if draft.image is not None and draft.image.file_id is not None:
        ids.append(draft.image.file_id)
    for link in draft.links:
        if link.kind is NotificationLinkKind.FILE and _PRESENTED_FILE_ID.fullmatch(
            link.file_id or ""
        ):
            ids.append(link.file_id)
    return ids


def draft_payload(draft: NotificationDraft) -> dict[str, Any]:
    """The JSON a producer sends for a draft (a turn's notification, a submit body).

    ``image``, ``speak``, the question signals and the rich fields (LEX-3057) appear
    only when set, so drafts
    without them keep the exact shape older producers wrote and older Forge releases read.
    """
    payload = draft.model_dump(
        mode="json",
        exclude={"image", "speak", "resolves", "attachments", *RICH_FIELDS, *QUESTION_FIELDS},
    )
    payload.update(draft.question_metadata())
    payload.update(draft.resolution_metadata())
    payload.update(draft.rich_metadata())
    if draft.attachments is not None:
        payload["attachments"] = [ref.wire() for ref in draft.attachments]
    if draft.image is not None:
        payload["image"] = draft.image.wire()
    if draft.speak is not None:
        payload["speak"] = draft.speak.wire()
    return payload


#: Draft fields stored in a notification's ``metadata`` (LEX-3057), each only when set.
RICH_FIELDS = ("details", "sensitivity", "delivery", "stream", "supersedes")


#: The role that may read every notification in its own tenant (Forge's admin role).
NOTIFICATION_ADMIN_ROLE = "volundr:admin"


def notification_visible_to(
    *,
    user_id: str,
    roles: Iterable[str],
    tenant_id: str | None,
    owner_id: str | None,
    notification_tenant_id: str | None,
    recipient_copy: bool = False,
) -> bool:
    """Whether a reader may see a notification: its owner, or an admin of its tenant.

    Untenanted notifications are visible to every admin, matching how Forge scopes
    untenanted sessions. The feed query, the SSE filter and the Guild facade all
    apply this one rule so a reader never sees a different set live and on reload.

    ``recipient_copy`` marks the copy of an item that was also sent to the people who may
    act on it (a project's approvers, for instance). It is that person's own row, so only
    they see it; an admin already sees the original and would otherwise see every copy too.
    """
    if owner_id and owner_id == user_id:
        return True
    if recipient_copy:
        return False
    if NOTIFICATION_ADMIN_ROLE not in roles:
        return False
    return not notification_tenant_id or notification_tenant_id == tenant_id


def notification_id(dedupe_key: str) -> uuid.UUID:
    """Deterministic notification id for a dedupe key."""
    return uuid.uuid5(NOTIFICATION_NAMESPACE, dedupe_key)


def turn_dedupe_key(session_id: uuid.UUID | str, turn_id: str, kind: NotificationKind) -> str:
    """Dedupe key for a notification anchored to one transcript turn."""
    return f"turn:{session_id}:{turn_id}:{NotificationKind(kind).value}"


def build_notification_turn(
    draft: NotificationDraft,
    *,
    turn_id: str,
    session_id: uuid.UUID | str,
    created_at: str,
) -> dict:
    """Build the ConversationTurn-shaped dict a broker appends for an agent notification.

    Older clients that do not know the card render the ``content`` text and a
    generic tool card; the turn never carries ``final_output`` so it does not
    change the session's unread reply state.
    """
    nid = notification_id(turn_dedupe_key(session_id, turn_id, draft.kind))
    payload = draft_payload(draft)
    payload["notification_id"] = str(nid)
    return {
        "id": turn_id,
        "role": "assistant",
        "content": draft.title,
        "parts": [
            {
                "type": "tool_use",
                "id": turn_id,
                "name": NOTIFICATION_TOOL_NAME,
                "input": payload,
            }
        ],
        "created_at": created_at,
        "metadata": {"kind": NOTIFICATION_TURN_KIND, "notification": payload},
        "participant_id": None,
        "participant_meta": None,
        "thread_id": None,
        "visibility": "public",
    }


def draft_from_log_payload(payload: dict) -> tuple[str, NotificationDraft] | None:
    """Return ``(turn_id, draft)`` for a notification turn frame, else ``None``.

    Malformed notification turns are ignored rather than raised: the log is the
    source of truth and one bad frame must never block projecting the batch.
    """
    if not isinstance(payload, dict) or payload.get("type") != "conversation.turn":
        return None
    turn = payload.get("turn")
    if not isinstance(turn, dict):
        return None
    metadata = turn.get("metadata")
    if not isinstance(metadata, dict) or metadata.get("kind") != NOTIFICATION_TURN_KIND:
        return None
    turn_id = turn.get("id")
    raw = metadata.get("notification")
    if not isinstance(turn_id, str) or not turn_id or not isinstance(raw, dict):
        return None
    try:
        draft = NotificationDraft.model_validate(
            {key: value for key, value in raw.items() if key != "notification_id"}
        )
    except ValueError:
        return None
    if draft.kind not in AGENT_KINDS:
        return None
    return turn_id, draft


def summarize_reply(content: str, *, title_chars: int, body_chars: int) -> tuple[str, str]:
    """Title (first non-empty line) and body (bounded excerpt) for a reply_ready event.

    When the title carries the whole first line, the body continues after it so the
    two never repeat each other; a one-line reply therefore has an empty body. When
    the first line had to be shortened, the body keeps the full text.
    """
    text = content.strip()
    lines = text.splitlines()
    first_index = next((i for i, line in enumerate(lines) if line.strip()), None)
    if first_index is None:
        return "Reply ready", ""
    headline = " ".join(lines[first_index].strip().lstrip("#>*- ").split())
    title = _truncate(headline, title_chars) or "Reply ready"
    if title != headline:
        return title, _truncate(text, body_chars)
    rest = "\n".join(lines[first_index + 1 :]).strip()
    return title, _truncate(rest, body_chars)


def _truncate(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    return text[: max(limit - 1, 0)].rstrip() + "…"
