"""REST adapter for Forge notifications (contract §4, under ``/api/v1/forge``).

* ``GET  /notifications``                    the reader's feed (owner-scoped; admins
  see their tenant), newest first with ``before``, ascending with ``after``
* ``GET/PUT /notifications/read-state``      the reader's watermark (forward-only CAS)
* ``/notifications/rules``                   owner-scoped delivery rule CRUD
* ``GET  /notifications/sinks``              sinks a rule may name
* ``GET  /notifications/{id}/deliveries``    outbox rows for one notification
* ``GET  /notifications/{id}/image``         the stored image (``?variant=thumb`` for the
  thumbnail); readable by exactly those who may read the notification
* ``GET  /notifications/{id}/attachments/{i}``  one attached document (LEX-3057); works
  after the session is deleted and without its broker. ``…/thumb`` is its thumbnail
  once rendered (LEX-3062), 404 until then
* ``GET  /sessions/{id}/notifications``      one session's notifications, ascending
* ``POST /sessions/{id}/notifications``      direct submit with an idempotency key
* ``POST /sessions/{id}/notifications/attachments``  check, copy and pin attachments at
  send time, before the session's broker writes its notification turn (LEX-3057)
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response, status
from fastapi.responses import FileResponse
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
)

from niuu.domain.notifications import (
    MAX_ATTACHMENTS,
    NOTIFICATION_IMAGE_MIME_TYPES,
    NotificationAsk,
    NotificationAttachmentRef,
    NotificationDraft,
    NotificationKind,
    NotificationLink,
    NotificationSeverity,
    NotificationSource,
    NotificationSpeak,
    with_primary,
)
from niuu.domain.presented_files import (
    PRESENTED_FILE_DURABLE_CACHE,
    presented_file_safety_headers,
)
from niuu.domain.services.token_scope import (
    FORGE_NOTIFY_SCOPE,
    FORGE_SESSION_READ_SCOPE,
    FORGE_SESSION_TOKEN_USE,
    NOTIFICATION_DELIVERY_SCOPE,
    is_notification_delivery_token,
    require_scope,
)
from volundr.adapters.inbound.auth import extract_principal
from volundr.domain.models import Principal, Session
from volundr.domain.notifications import (
    RICH_WIRE_KEYS,
    DeliveryStatus,
    Notification,
    NotificationAttachmentError,
    NotificationDelivery,
    NotificationImageError,
    NotificationImageState,
    NotificationImageVariant,
    NotificationNotFoundError,
    NotificationNotSpokenError,
    NotificationQuery,
    NotificationQuietHours,
    NotificationReadState,
    NotificationReadStateConflictError,
    NotificationRule,
    NotificationRuleMatch,
    NotificationRuleSpec,
    NotificationSentTextOnlyError,
    NotificationValidationError,
)
from volundr.domain.services.notifications import (
    NotificationService,
    QuestionStoreUnavailableError,
)
from volundr.domain.services.session import SessionAccessDeniedError, SessionService
from volundr.domain.standby_links import StandbyLinkError

MAX_IDEMPOTENCY_KEY_CHARS = 200


class NotificationImageResponse(BaseModel):
    """A stored notification image: where to load it and its shape."""

    url: str = Field(description="Forge-relative URL of the stored image")
    thumbnail_url: str = Field(description="Forge-relative URL of its thumbnail")
    mime: str
    width: int
    height: int
    alt: str | None = None
    standby_url: str | None = Field(
        default=None,
        description=(
            "LEX-3052: a signed link to the StandBy rendition, fetchable without a "
            "credential until it expires; absent when this node serves none."
        ),
    )

    @model_serializer(mode="wrap")
    def _drop_absent_standby_url(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """Without a signed link the image is what it was before LEX-3052 (the feed
        stays byte-for-byte S1's contract while ``standby_links`` is off)."""
        data = handler(self)
        if data.get("standby_url") is None:
            data.pop("standby_url", None)
        return data


class NotificationInputRequestResponse(BaseModel):
    """The pending runtime request a system attention item stands for."""

    kind: str = Field(description="question, confirmation or permission")
    request_id: str | None = Field(
        default=None,
        description=(
            "The pending request's id, as the session's question/permission card carries "
            "it; answer it there (ask_user_answer / permission response). "
            "Null when the runtime reported none."
        ),
    )


class NotificationResolveRequest(BaseModel):
    """Body of ``PUT /notifications/{id}/resolve``."""

    model_config = ConfigDict(extra="forbid")

    resolution: str | None = Field(
        default=None, max_length=500, description="Why it is resolved, in a few words."
    )


class NotificationSpokenRequest(BaseModel):
    """A voice client's report that it spoke a notification's ``speak`` (LEX-3067)."""

    model_config = ConfigDict(extra="forbid")

    spoken_at: AwareDatetime | None = Field(
        default=None,
        description=(
            "When it was spoken (ISO 8601 with a timezone); omitted: the time the report "
            "arrives. Must lie between the notification's creation and now, give or take "
            "notifications.speak.spoken_max_skew_seconds."
        ),
    )


class NotificationAttachmentPoster(BaseModel):
    w: int
    h: int


class NotificationAttachmentResponse(BaseModel):
    """One attached document (LEX-3057). Keys are shared with the app (golden fixture)."""

    index: int
    role: str = Field(description="primary (the tap target) or supporting")
    kind: str = Field(description="image, pdf, markdown, html, text, media, office or other")
    name: str
    mime: str = Field(description="Detected from the bytes, not the file name")
    size: int
    label: str | None = None
    alt: str | None = None
    content_url: str = Field(
        description="Forge-relative URL of the bytes; works after the session is deleted"
    )
    thumb_url: str | None = Field(
        default=None,
        description=(
            "Forge-relative URL of the thumbnail (poster); null until it is rendered, and "
            "for kinds without one (the app draws a type glyph)"
        ),
    )
    poster: NotificationAttachmentPoster | None = None
    state: str = Field(description="ready (kept and served) or missing (Forge never held the file)")
    expires_at: datetime | None = Field(
        default=None, description="Always null: attachments are kept forever"
    )


class NotificationResponse(BaseModel):
    """Reader view: read through the host watermark or acknowledged individually."""

    id: UUID
    seq: int
    question_ref: str | None = Field(
        default=None,
        description=(
            "question:<host>:<id> of the question this item is (question=true) or is about "
            "(about_question); null otherwise (LEX-1932)."
        ),
    )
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
    body: str
    links: list[NotificationLink]
    engine: str | None = None
    model: str | None = None
    correlation_id: str | None = None
    turn_id: str | None = Field(
        default=None,
        description=(
            "Transcript turn this notification anchors to; null means it has no turn. "
            "Resolve its position with GET /sessions/{id}/conversation/turns/{turn_id}."
        ),
    )
    resident_id: UUID | None = Field(
        default=None,
        description=(
            "The resident (resident runtime id) this notification is about; set instead "
            "of session_id for a resident's notification."
        ),
    )
    resident_session_id: UUID | None = Field(
        default=None,
        description=(
            "The resident session (channel) it came from; null with a resident_id means "
            "the resident's main room."
        ),
    )
    question: bool | None = Field(
        default=None,
        description="true: the notice declares a Question for the user (F11b); null: unset",
    )
    about_question: dict[str, str] | None = Field(
        default=None,
        description=(
            "{id: question:<host>:<uuid>, action: remind|replace|relay|resolved|withdrawn}: "
            "the earlier question this notice refers to; null when none"
        ),
    )
    ask: NotificationAsk | None = Field(
        default=None,
        description="Structured question/action items when question=true; null for legacy notices.",
    )
    input_request: NotificationInputRequestResponse | None = Field(
        default=None,
        description=(
            "Set on a system attention item: the runtime request (AskUserQuestion, "
            "confirmation, permission) the session or resident is blocked on; null otherwise."
        ),
    )
    created_at: datetime
    image: NotificationImageResponse | None = Field(
        default=None,
        description="The stored image; null when none was attached or none is stored (yet).",
    )
    image_state: NotificationImageState | None = Field(
        default=None,
        description=(
            "pending (Forge is copying it), ready (stored; see image) or failed (see "
            "image_error); null when no image was attached."
        ),
    )
    image_error: str | None = Field(
        default=None, description="Why the attached image could not be stored."
    )
    speak: NotificationSpeak | None = Field(
        default=None,
        description=(
            "{text, priority: now|next_window}: what a voice client may say aloud for "
            "this notification and how soon; null when none. Forge never speaks it."
        ),
    )
    copy_of: UUID | None = Field(
        default=None,
        description=(
            "Set when this is your own copy of an item that asks someone to act (a gate, a "
            "permission prompt, a question) and went to everyone who may answer it: the id of "
            "the original, which is the session owner's. Null on an original. Resolving any "
            "row of the item resolves them all."
        ),
    )
    spoken_at: datetime | None = Field(
        default=None,
        description=(
            "When a voice client reported it spoke `speak` (LEX-3067; the app shows "
            '"Spoken 14:02"); null until then. Once set, the phone alert goes out passive.'
        ),
    )
    resolved: bool = Field(
        default=False,
        description="The incident is over (LEX-1442): an alarm no surface should keep raising.",
    )
    resolved_at: datetime | None = None
    resolved_by_notification_id: UUID | None = Field(
        default=None,
        description="The notification that resolved this one; null when resolved by hand.",
    )
    resolution: str | None = Field(
        default=None, description="Free text given when an operator resolved it by hand."
    )
    stale: bool = Field(
        default=False,
        description=(
            "An unresolved alarm older than notifications.stale_after_seconds whose session "
            "has posted a newer milestone: probably over. Display only."
        ),
    )
    resolves: list[str] | None = Field(
        default=None,
        description="Notification or correlation ids this notification resolved, as sent.",
    )
    details: str | None = Field(
        default=None, description="Long Markdown for the app; never sent to APNs."
    )
    sensitivity: str = Field(default="normal", description="normal or private")
    delivery: str = Field(default="auto", description="auto, alert, passive or silent")
    stream: str | None = Field(
        default=None, description="Grouping key: the one sent, else the session id."
    )
    supersedes: str | None = Field(
        default=None, description="The correlation id this notification replaces."
    )
    superseded_by: UUID | None = Field(
        default=None, description="The later notification that replaced this one."
    )
    attachments: list[NotificationAttachmentResponse] = Field(default_factory=list)
    read: bool
    instance_id: str | None = Field(
        default=None,
        description=(
            "This node's instance id in its Guild (GET /api/v1/forge/guild); null when "
            "the node belongs to no Guild."
        ),
    )
    instance_name: str | None = None
    instance_slug: str | None = None
    #: False while ``notifications.attachments.enabled`` is off: the LEX-3057 keys are
    #: left out, so the item keeps its old shape.
    _rich: bool = PrivateAttr(default=True)

    @model_serializer(mode="wrap")
    def _drop_rich_keys(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = handler(self)
        if self._rich:
            return data
        for key in (*RICH_WIRE_KEYS, "attachment_receipts"):
            data.pop(key, None)
        return data

    @classmethod
    def build(
        cls,
        notification: Notification,
        read_through_seq: int,
        read_ids: set[UUID] | frozenset[UUID] = frozenset(),
        instance_fields: Mapping[str, str] | None = None,
        question_host: str = "",
        *,
        rich: bool = True,
        standby_link: Callable[[UUID], str | None] | None = None,
    ) -> NotificationResponse:
        built = cls(
            **notification.wire(rich=rich),
            **(instance_fields or {}),
            question_ref=notification.question_ref(question_host) if question_host else None,
            read=notification.seq <= read_through_seq or notification.id in read_ids,
        )
        if built.image is not None and standby_link is not None:
            built.image.standby_url = standby_link(notification.id)
        built._rich = rich
        return built


class AttachmentReceiptResponse(BaseModel):
    """What the sender gets back for one attachment (LEX-3057)."""

    index: int
    file_id: str
    kind: str
    mime: str
    size: int
    sha256: str
    state: str


class NotificationSubmitResponse(NotificationResponse):
    """The recorded notification, plus a receipt per attachment for the sender."""

    attachment_receipts: list[AttachmentReceiptResponse] = Field(default_factory=list)


class NotificationDeliveryInfo(BaseModel):
    owner_unread_counts: dict[str, int] = Field(
        description="Each listed owner's unread count of their own notifications on this node"
    )
    node_pushes_alerts: bool = Field(
        description=(
            "This node pushes alerts itself (push.enabled without the gateway): a Guild push "
            "gateway must not alert its notifications too"
        )
    )


class NotificationFeedResponse(BaseModel):
    revision: int = 0
    items: list[NotificationResponse]
    next_before: int | None = Field(
        default=None, description="Pass as ``before`` for the next (older) page; null at the end"
    )
    head_seq: int = Field(description="Newest seq in the reader's scope (0 when empty)")
    read_through_seq: int
    unread_count: int
    delivery: NotificationDeliveryInfo | None = Field(
        default=None,
        description=(
            "Only in the push gateway's delivery view (view=delivery): each item's read "
            "flag is then its owner's, and this carries what a single reader cannot."
        ),
    )


class FeedView(StrEnum):
    READER = "reader"
    DELIVERY = "delivery"


def _identity_allows_all(request: Request) -> bool:
    """An AllowAll host, where every caller is everyone: the delivery view needs no
    credential there (the push gateway of a single-person Guild)."""
    from identity.adapters.identity import (
        AllowAllHeaderAuthenticationAdapter,
        AllowAllIdentityAdapter,
    )

    identity = getattr(request.app.state, "identity", None)
    return isinstance(identity, AllowAllIdentityAdapter | AllowAllHeaderAuthenticationAdapter)


def _bearer(request: Request) -> str:
    value = request.headers.get("authorization", "")
    return value[7:] if value.startswith("Bearer ") else ""


class NotificationReadStateResponse(BaseModel):
    read_through_seq: int
    revision: int
    unread_count: int
    head_seq: int

    @classmethod
    def build(cls, state: NotificationReadState) -> NotificationReadStateResponse:
        return cls(
            read_through_seq=state.read_through_seq,
            revision=state.revision,
            unread_count=state.unread_count,
            head_seq=state.head_seq,
        )


class NotificationReadStateUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    read_through_seq: int = Field(ge=0)
    expected_revision: int = Field(ge=0)


class NotificationSubmitRequest(NotificationDraft):
    """A ``NotificationDraft`` plus the caller's idempotency key (required)."""

    idempotency_key: str = Field(min_length=1, max_length=MAX_IDEMPOTENCY_KEY_CHARS)


class NotificationAttachmentsStageRequest(BaseModel):
    """Body of ``POST /sessions/{id}/notifications/attachments``."""

    model_config = ConfigDict(extra="forbid")

    attachments: list[NotificationAttachmentRef] = Field(
        max_length=MAX_ATTACHMENTS,
        description=(
            "The attachments to stage. Empty asks only whether this Forge keeps "
            "attachments (``enabled``) and stages nothing"
        ),
    )

    @field_validator("attachments")
    @classmethod
    def _one_primary(
        cls, value: list[NotificationAttachmentRef]
    ) -> list[NotificationAttachmentRef]:
        # The same rule as the notify body: two primaries is a 422, not a 500.
        return with_primary(value) if value else value


class StagedAttachmentResponse(BaseModel):
    index: int
    file_id: str
    role: str
    kind: str
    name: str
    mime: str
    size: int
    sha256: str
    label: str | None = None
    alt: str | None = None
    state: str


class NotificationAttachmentsStageResponse(BaseModel):
    enabled: bool = Field(
        description=(
            "false: this Forge has attachments turned off (notifications.attachments."
            "enabled=false); the notification is recorded without them"
        )
    )
    attachments: list[StagedAttachmentResponse]


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    """``If-None-Match`` names this ETag (or ``*``); weak tags compare equal (RFC 9110)."""
    if not if_none_match:
        return False
    for tag in if_none_match.split(","):
        tag = tag.strip()
        if tag == "*" or tag.removeprefix("W/") == etag:
            return True
    return False


def _attachment_http_error(exc: NotificationAttachmentError) -> HTTPException:
    detail: dict[str, Any] = {"code": exc.code, "message": str(exc)}
    if isinstance(exc, NotificationSentTextOnlyError):
        # Sent anyway, text-only (design §10): the sender must not send it again.
        detail["notification_id"] = str(exc.notification.id)
        detail["sent_text_only"] = True
    return HTTPException(exc.status, detail)


class NotificationRuleResponse(BaseModel):
    id: UUID
    name: str
    enabled: bool
    match: NotificationRuleMatch
    sink: str
    integration_connection_id: str | None = None
    config: dict[str, Any]
    quiet_hours: NotificationQuietHours | None = None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def build(cls, rule: NotificationRule) -> NotificationRuleResponse:
        return cls(**rule.model_dump(exclude={"owner_id"}))


class NotificationDeliveryResponse(BaseModel):
    id: UUID
    notification_id: UUID
    rule_id: UUID
    sink: str
    status: DeliveryStatus
    attempts: int
    next_attempt_at: datetime
    lease_until: datetime | None = None
    last_error: str | None = None
    delivered_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def build(cls, delivery: NotificationDelivery) -> NotificationDeliveryResponse:
        return cls(**delivery.model_dump())


class NotificationSinkResponse(BaseModel):
    name: str
    label: str
    requires_integration: bool


def _csv_ids(raw: str | None) -> tuple[UUID, ...]:
    if raw is None:
        return ()
    ids: list[UUID] = []
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        try:
            value = UUID(token)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Unknown notification id {token!r}; ids is a CSV of notification UUIDs",
            )
        if value not in ids:
            ids.append(value)
    return tuple(ids)


def _csv_enum[E: StrEnum](raw: str | None, enum_cls: type[E], name: str) -> tuple[E, ...]:
    if raw is None:
        return ()
    values: list[E] = []
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        try:
            value = enum_cls(token)
        except ValueError:
            allowed = ", ".join(member.value for member in enum_cls)
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Unknown {name} {token!r}; expected one of: {allowed}",
            )
        if value not in values:
            values.append(value)
    return tuple(values)


def create_notifications_router(
    notification_service: NotificationService,
    session_service: SessionService,
    *,
    prefix: str = "/api/v1/forge",
    default_page_size: int,
    max_page_size: int,
    image_cache_max_age_seconds: int,
    node_pushes_alerts: bool = False,
) -> APIRouter:
    """Create the notification feed, read-state, rules, submit and image routes.

    ``node_pushes_alerts``: this node pushes alerts itself (the per-node push channel),
    reported in the delivery view so a Guild push gateway does not alert them too.
    """
    image_cache_control = f"private, max-age={image_cache_max_age_seconds}, immutable"
    router = APIRouter(prefix=prefix, tags=["Notifications"])
    # Every served item names this node's Guild instance, like the Guild feed's.
    instance_fields = notification_service.instance_fields
    question_host = notification_service.question_host
    standby_link = notification_service.standby_link

    async def _session_for(session_id: UUID, principal: Principal, action: str) -> Session:
        session = await session_service.get_session(session_id)
        if session is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Session not found: {session_id}")
        try:
            await session_service._check_access(session, principal, action)
        except SessionAccessDeniedError:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                f"Not authorized to access notifications for session {session_id}",
            )
        return session

    @router.get(
        "/notifications",
        response_model=NotificationFeedResponse,
        dependencies=[
            Depends(require_scope(FORGE_SESSION_READ_SCOPE, NOTIFICATION_DELIVERY_SCOPE))
        ],
    )
    async def list_notifications(
        request: Request,
        limit: int = Query(default=default_page_size, ge=1, le=max_page_size),
        before: int | None = Query(default=None, ge=1, description="Older than this seq"),
        after: int | None = Query(default=None, ge=0, description="Newer than this seq"),
        kind: str | None = Query(default=None, description="CSV of kinds"),
        min_severity: NotificationSeverity | None = Query(default=None),
        source: str | None = Query(default=None, description="CSV of sources"),
        session_id: UUID | None = Query(default=None),
        project_id: str | None = Query(default=None, min_length=1),
        unread: bool | None = Query(default=None),
        unresolved: bool | None = Query(
            default=None,
            description="true: only notifications not resolved yet; false: only resolved.",
        ),
        owner_id: str | None = Query(
            default=None,
            min_length=1,
            description="One owner's notifications (delivery view only)",
        ),
        view: FeedView = Query(
            default=FeedView.READER,
            description=(
                "delivery: every owner's notifications, each read as its owner reads it "
                "(the push gateway; needs a forge:notifications:deliver credential)"
            ),
        ),
        ids: str | None = Query(
            default=None,
            description=(
                "CSV of notification ids: only those (LEX-1932), at most `limit` of them. "
                "Ids the caller may not see, or that do not exist, are left out."
            ),
        ),
        principal: Principal = Depends(extract_principal),
    ) -> NotificationFeedResponse:
        """The caller's notification feed with its read watermark and unread count."""
        if before is not None and after is not None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, "Use either before or after, not both"
            )
        delivery_reader = is_notification_delivery_token(_bearer(request))
        if view is FeedView.DELIVERY and not (delivery_reader or _identity_allows_all(request)):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "The delivery view needs a forge:notifications:deliver workload credential",
            )
        delivery_view = delivery_reader or view is FeedView.DELIVERY
        if owner_id is not None and not delivery_view:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, "owner_id filters the delivery view only"
            )
        wanted = _csv_ids(ids)
        if len(wanted) > limit:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                f"{len(wanted)} ids but limit={limit}: raise limit (at most {max_page_size}) "
                "or split the ids",
            )
        query = NotificationQuery(
            limit=limit,
            before=before,
            after=after,
            kinds=_csv_enum(kind, NotificationKind, "kind"),
            min_severity=min_severity,
            sources=_csv_enum(source, NotificationSource, "source"),
            session_id=session_id,
            project_id=project_id,
            unread=unread,
            unresolved=unresolved,
            owner_id=owner_id,
            ids=wanted,
        )
        if delivery_view:
            # The delivery credential reads only this view: it is no person's feed.
            try:
                delivery = await notification_service.list_delivery_feed(query)
            except NotificationValidationError as exc:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))
            return NotificationFeedResponse(
                items=[
                    NotificationResponse.build(n, 0, delivery.read_ids, instance_fields)
                    for n in delivery.items
                ],
                next_before=delivery.next_before,
                head_seq=delivery.head_seq,
                # No single reader: the counts are per owner, under ``delivery``.
                read_through_seq=0,
                unread_count=0,
                delivery=NotificationDeliveryInfo(
                    owner_unread_counts=delivery.owner_unread_counts,
                    node_pushes_alerts=node_pushes_alerts,
                ),
            )
        feed = await notification_service.list_feed(principal, query)
        return NotificationFeedResponse(
            items=[
                NotificationResponse.build(
                    n,
                    feed.read_through_seq,
                    feed.read_ids,
                    instance_fields,
                    question_host,
                    rich=notification_service.attachments_enabled,
                    standby_link=standby_link,
                )
                for n in feed.items
            ],
            revision=feed.revision,
            next_before=feed.next_before,
            head_seq=feed.head_seq,
            read_through_seq=feed.read_through_seq,
            unread_count=feed.unread_count,
        )

    @router.get(
        "/notifications/questions/events",
        dependencies=[Depends(require_scope(FORGE_SESSION_READ_SCOPE))],
    )
    async def list_question_events(
        after: int = Query(default=0, ge=0, description="Changes after this seq"),
        limit: int = Query(default=default_page_size, ge=1, le=max_page_size),
        principal: Principal = Depends(extract_principal),
    ) -> dict[str, Any]:
        """The caller's question state changes, oldest first (LEX-1932).

        Each item is ``{seq, ref, notification_id, owner_id, state, answered_by, at}``;
        ``next_after`` continues the page and ``head_seq`` is the newest change.
        """
        try:
            items, head = await notification_service.question_events(
                principal, after=after, limit=limit
            )
        except QuestionStoreUnavailableError as exc:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
        return {
            "items": items,
            "next_after": items[-1]["seq"] if items else after,
            "head_seq": head,
            **instance_fields,
        }

    @router.get(
        "/notifications/read-state",
        response_model=NotificationReadStateResponse,
        dependencies=[Depends(require_scope(FORGE_SESSION_READ_SCOPE))],
    )
    async def get_read_state(
        principal: Principal = Depends(extract_principal),
    ) -> NotificationReadStateResponse:
        state = await notification_service.get_read_state(principal)
        return NotificationReadStateResponse.build(state)

    @router.put(
        "/notifications/read-state",
        response_model=NotificationReadStateResponse,
        dependencies=[Depends(require_scope(FORGE_SESSION_READ_SCOPE))],
    )
    async def put_read_state(
        body: NotificationReadStateUpdate,
        principal: Principal = Depends(extract_principal),
    ) -> NotificationReadStateResponse:
        """Move the read watermark forward; 409 when ``expected_revision`` is stale."""
        try:
            state = await notification_service.update_read_state(
                principal,
                read_through_seq=body.read_through_seq,
                expected_revision=body.expected_revision,
            )
        except NotificationReadStateConflictError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc))
        except NotificationValidationError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))
        return NotificationReadStateResponse.build(state)

    @router.put(
        "/notifications/{notification_id}/resolve",
        response_model=NotificationResponse,
        responses={404: {"description": "Not found"}},
    )
    async def resolve_notification(
        notification_id: UUID,
        body: NotificationResolveRequest | None = None,
        principal: Principal = Depends(extract_principal),
    ) -> NotificationResponse:
        """Mark a notification resolved by hand: its incident is over (LEX-1442).

        Idempotent; the first resolution is kept. Not open to session credentials (they
        resolve through ``notify`` ``resolves``). The resolved row is sent again on the
        live stream so clients replace it.
        """
        try:
            notification = await notification_service.resolve(
                principal, notification_id, resolution=body.resolution if body else None
            )
        except NotificationNotFoundError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
        state = await notification_service.get_read_state(principal)
        read_ids = await notification_service.read_ids(principal, [notification])
        return NotificationResponse.build(
            notification,
            state.read_through_seq,
            read_ids,
            instance_fields,
            question_host,
            rich=notification_service.attachments_enabled,
            standby_link=standby_link,
        )

    @router.put(
        "/notifications/{notification_id}/spoken",
        response_model=NotificationResponse,
        responses={
            404: {"description": "No such notification of the caller"},
            409: {"description": "The notification carries no speak"},
            422: {"description": "spoken_at is outside the notification's life"},
        },
    )
    async def report_spoken(
        notification_id: UUID,
        body: NotificationSpokenRequest | None = None,
        principal: Principal = Depends(extract_principal),
    ) -> NotificationResponse:
        """A voice client spoke this notification's ``speak`` (LEX-3067).

        Idempotent: the first report wins and a repeat answers the same item. Only the
        owner may report, and only for a notification that carries ``speak``; another
        owner's notification answers 404. Not open to session credentials. The changed
        item is sent again on the live stream, and the push gateway sends the phone
        alert passive once it is set (``docs/operator/forge-notifications.md``).
        """
        try:
            notification = await notification_service.mark_spoken(
                principal, notification_id, spoken_at=body.spoken_at if body else None
            )
        except NotificationNotFoundError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
        except NotificationNotSpokenError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
        except NotificationValidationError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
        state = await notification_service.get_read_state(principal)
        read_ids = await notification_service.read_ids(principal, [notification])
        return NotificationResponse.build(
            notification,
            state.read_through_seq,
            read_ids,
            instance_fields,
            question_host,
            rich=notification_service.attachments_enabled,
            standby_link=standby_link,
        )

    @router.put(
        "/notifications/{notification_id}/read",
        dependencies=[Depends(require_scope(FORGE_SESSION_READ_SCOPE))],
    )
    async def mark_notification_read(
        notification_id: UUID,
        principal: Principal = Depends(extract_principal),
    ) -> dict:
        """Acknowledge exactly this visible activity, without advancing the watermark."""
        try:
            state = await notification_service.mark_read(principal, notification_id)
        except NotificationNotFoundError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
        return {
            "id": str(notification_id),
            "read": True,
            "read_state": NotificationReadStateResponse.build(state).model_dump(),
        }

    @router.get("/notifications/rules", response_model=list[NotificationRuleResponse])
    async def list_rules(
        principal: Principal = Depends(extract_principal),
    ) -> list[NotificationRuleResponse]:
        rules = await notification_service.list_rules(principal)
        return [NotificationRuleResponse.build(rule) for rule in rules]

    @router.post(
        "/notifications/rules",
        response_model=NotificationRuleResponse,
        status_code=status.HTTP_201_CREATED,
    )
    async def create_rule(
        body: NotificationRuleSpec,
        principal: Principal = Depends(extract_principal),
    ) -> NotificationRuleResponse:
        try:
            rule = await notification_service.create_rule(principal, body)
        except NotificationValidationError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))
        return NotificationRuleResponse.build(rule)

    @router.put("/notifications/rules/{rule_id}", response_model=NotificationRuleResponse)
    async def update_rule(
        body: NotificationRuleSpec,
        rule_id: UUID = Path(description="Rule id"),
        principal: Principal = Depends(extract_principal),
    ) -> NotificationRuleResponse:
        try:
            rule = await notification_service.update_rule(principal, rule_id, body)
        except NotificationNotFoundError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
        except NotificationValidationError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))
        return NotificationRuleResponse.build(rule)

    @router.delete("/notifications/rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def delete_rule(
        rule_id: UUID = Path(description="Rule id"),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        try:
            await notification_service.delete_rule(principal, rule_id)
        except NotificationNotFoundError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.get("/notifications/sinks", response_model=list[NotificationSinkResponse])
    async def list_sinks(
        principal: Principal = Depends(extract_principal),
    ) -> list[NotificationSinkResponse]:
        """Sinks a rule may name: configured sinks, plus ``integration`` when the
        caller has an enabled messaging integration."""
        sinks = await notification_service.list_sinks(principal)
        return [
            NotificationSinkResponse(
                name=sink.name, label=sink.label, requires_integration=sink.requires_integration
            )
            for sink in sinks
        ]

    @router.get(
        "/notifications/{notification_id}/deliveries",
        response_model=list[NotificationDeliveryResponse],
    )
    async def list_deliveries(
        notification_id: UUID = Path(description="Notification id"),
        principal: Principal = Depends(extract_principal),
    ) -> list[NotificationDeliveryResponse]:
        try:
            deliveries = await notification_service.list_deliveries(principal, notification_id)
        except NotificationNotFoundError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
        return [NotificationDeliveryResponse.build(delivery) for delivery in deliveries]

    @router.get(
        "/notifications/{notification_id}/image",
        response_class=Response,
        dependencies=[Depends(require_scope(FORGE_SESSION_READ_SCOPE))],
        responses={
            200: {
                "description": "The stored image bytes",
                "content": {mime: {} for mime in sorted(NOTIFICATION_IMAGE_MIME_TYPES)},
            },
            404: {"description": "No such notification for this reader, or no stored image"},
            422: {"description": "The requested rendition cannot be made"},
        },
    )
    async def get_notification_image(
        notification_id: UUID = Path(description="Notification id"),
        variant: NotificationImageVariant = Query(
            default=NotificationImageVariant.ORIGINAL,
            description=(
                "``thumb`` for the thumbnail (long side bounded), ``standby`` for the "
                "StandBy slide's PNG rendition, else the image"
            ),
        ),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """A notification's stored image, for whoever may read the notification.

        The bytes of a stored image never change, so the response may be cached
        for a long time; a 404 (not stored yet) is not cacheable.
        """
        try:
            image = await notification_service.image_content(principal, notification_id, variant)
        except NotificationNotFoundError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
        except NotificationImageError as exc:
            # LEX-3052: a rendition that cannot be made is said, never served empty.
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
        return Response(
            content=image.content,
            media_type=image.mime,
            headers={"Cache-Control": image_cache_control, "X-Content-Type-Options": "nosniff"},
        )

    @router.get(
        "/notifications/{notification_id}/standby-image",
        response_class=Response,
        responses={
            200: {"description": "The StandBy PNG rendition", "content": {"image/png": {}}},
            403: {"description": "The link is not valid or has expired"},
            404: {"description": "No such notification, or no stored image"},
            422: {"description": "The rendition cannot be made"},
        },
    )
    async def get_standby_image_by_link(
        notification_id: UUID = Path(description="Notification id"),
        expires: int = Query(description="Unix time the link expires (part of the signature)"),
        signature: str = Query(min_length=1, max_length=128, description="The link's HMAC"),
    ) -> Response:
        """LEX-3052 r1: a notification's StandBy rendition through the signed link the
        feed served, with no credential (the phone's notification service fetches it).

        The signature, made and checked by this node, is the authority, and it opens
        this one rendition only, until it expires. Every refusal is the same 403.
        """
        try:
            image = await notification_service.standby_image_by_link(
                notification_id, expires=expires, signature=signature
            )
        except StandbyLinkError as exc:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid or expired link") from exc
        except NotificationNotFoundError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
        except NotificationImageError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
        return Response(
            content=image.content,
            media_type=image.mime,
            # Not cached past the link: a fresh link is signed for every feed read.
            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )

    @router.get(
        "/sessions/{session_id}/notifications",
        response_model=list[NotificationResponse],
        tags=["Sessions"],
        dependencies=[Depends(require_scope(FORGE_SESSION_READ_SCOPE))],
    )
    async def list_session_notifications(
        session_id: UUID = Path(description="Session id"),
        after: int = Query(default=0, ge=0, description="Return notifications after this seq"),
        limit: int = Query(default=default_page_size, ge=1, le=max_page_size),
        principal: Principal = Depends(extract_principal),
    ) -> list[NotificationResponse]:
        """One session's notifications, ascending by feed seq."""
        await _session_for(session_id, principal, "read")
        items, read_through = await notification_service.list_for_session(
            principal, session_id, after=after, limit=limit
        )
        read_ids = await notification_service.read_ids(principal, items)
        return [
            NotificationResponse.build(
                item,
                read_through,
                read_ids,
                instance_fields,
                question_host,
                rich=notification_service.attachments_enabled,
                standby_link=standby_link,
            )
            for item in items
        ]

    @router.post(
        "/sessions/{session_id}/notifications",
        response_model=NotificationSubmitResponse,
        status_code=status.HTTP_201_CREATED,
        responses={
            200: {"model": NotificationSubmitResponse, "description": "Deduplicated submit"},
            404: {"description": "No such session, or an attached file_id it never presented"},
            413: {"description": "An attachment over 50 MiB, or more than 100 MiB in all"},
            422: {"description": "Invalid fields, or a url attachment Forge could not copy"},
            429: {"description": "attachment_rate_limited: the session's hourly budget"},
            503: {"description": "Attachments sent to a Forge with no presented-file store"},
            507: {
                "description": (
                    "storage_full: the presented-file store is full. The notification "
                    "was still sent, text-only and marked 'Attachment not stored (storage "
                    "full)': detail.sent_text_only and detail.notification_id say so"
                )
            },
        },
        tags=["Sessions"],
        dependencies=[Depends(require_scope(FORGE_NOTIFY_SCOPE))],
    )
    async def submit_notification(
        body: NotificationSubmitRequest,
        response: Response,
        session_id: UUID = Path(description="Session id"),
        principal: Principal = Depends(extract_principal),
    ) -> NotificationSubmitResponse:
        """Record a notification for a session (201), or return the one already
        recorded for this idempotency key (200). Feed-only: ``session_seq`` is null.

        ``attachments`` are checked, copied and pinned before anything is recorded: a
        refused attachment fails the whole submit (404/413/422/503, ``detail.code``
        names the reason) and nothing is kept. A full store (507 ``storage_full``) is
        the exception: the notification is sent without its attachments, saying so,
        and the 507 carries its id (design §10).

        ``source`` is ``agent`` when the session submits for itself with its own
        session credential, ``operator`` otherwise."""
        session = await _session_for(session_id, principal, "emit_event")
        draft = NotificationDraft.model_validate(body.model_dump(exclude={"idempotency_key"}))
        self_submitted = (
            principal.token_use == FORGE_SESSION_TOKEN_USE
            and principal.bound_session_id == str(session_id)
        )
        source = NotificationSource.AGENT if self_submitted else NotificationSource.OPERATOR
        try:
            notification, created = await notification_service.submit(
                session,
                principal,
                draft,
                idempotency_key=body.idempotency_key,
                source=source,
            )
        except NotificationValidationError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))
        except NotificationAttachmentError as exc:
            raise _attachment_http_error(exc) from exc
        if not created:
            response.status_code = status.HTTP_200_OK
        read_through = await notification_service.read_through_seq(principal)
        built = NotificationResponse.build(
            notification,
            read_through,
            await notification_service.read_ids(principal, [notification]),
            instance_fields,
            question_host,
            rich=notification_service.attachments_enabled,
            standby_link=standby_link,
        )
        submitted = NotificationSubmitResponse(
            **built.model_dump(),
            attachment_receipts=[a.receipt() for a in notification.attachments],
        )
        submitted._rich = notification_service.attachments_enabled
        return submitted

    @router.post(
        "/sessions/{session_id}/notifications/attachments",
        response_model=NotificationAttachmentsStageResponse,
        tags=["Sessions"],
        dependencies=[Depends(require_scope(FORGE_NOTIFY_SCOPE))],
        responses={
            404: {"description": "No such session, or a file_id it never presented"},
            413: {"description": "A file over 50 MiB, or more than 100 MiB in all"},
            422: {"description": "A url Forge could not copy, or an invalid reference"},
            503: {"description": "This Forge keeps no attachments (no presented-file store)"},
            429: {"description": "attachment_rate_limited: the session's hourly budget"},
            507: {"description": "storage_full: the presented-file store is full"},
        },
    )
    async def stage_notification_attachments(
        body: NotificationAttachmentsStageRequest,
        session_id: UUID = Path(description="Session id"),
        principal: Principal = Depends(extract_principal),
    ) -> NotificationAttachmentsStageResponse:
        """Check, copy and pin a notification's attachments before it is sent.

        The session's broker calls this before it writes the notification turn, so a
        refused attachment fails the send at once. ``url`` attachments come back as
        ``file_id``s of copies Forge now keeps; the turn names only those.
        """
        session = await _session_for(session_id, principal, "emit_event")
        if not notification_service.attachments_enabled:
            return NotificationAttachmentsStageResponse(enabled=False, attachments=[])
        if not body.attachments:
            # The broker's question before an old-shape notify (LEX-3057 r2): does
            # this Forge list the call's files as attachments?
            return NotificationAttachmentsStageResponse(
                enabled=notification_service.attachment_resolver is not None, attachments=[]
            )
        try:
            batch = await notification_service.stage_attachments(session, body.attachments)
        except NotificationAttachmentError as exc:
            raise _attachment_http_error(exc) from exc
        # Handed to the broker, which writes the turn; a turn that never comes leaves
        # them unreferenced, and the sweep frees them after the grace period.
        notification_service.settle_staged(batch)
        staged = batch.attachments
        return NotificationAttachmentsStageResponse(
            enabled=True,
            attachments=[
                StagedAttachmentResponse(
                    index=a.index,
                    file_id=a.file_id,
                    role=a.role.value,
                    kind=a.kind.value,
                    name=a.name,
                    mime=a.mime,
                    size=a.size,
                    sha256=a.sha256,
                    label=a.label,
                    alt=a.alt,
                    state=a.state.value,
                )
                for a in staged
            ],
        )

    @router.get(
        "/notifications/{notification_id}/attachments/{index}",
        response_class=FileResponse,
        dependencies=[Depends(require_scope(FORGE_SESSION_READ_SCOPE))],
        responses={
            200: {"description": "The attached file (range requests supported)"},
            304: {"description": "If-None-Match named the ETag (the sha256): unchanged"},
            404: {"description": "No such notification for this reader, or no such attachment"},
        },
    )
    async def get_notification_attachment(
        request: Request,
        notification_id: UUID = Path(description="Notification id"),
        index: int = Path(ge=0, description="Attachment index"),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """One attached document, for whoever may read the notification.

        Served from Forge's pinned copy, so it works after the session is deleted
        and without the session's broker. The type is the one detected from the
        bytes; everything but PDF is sandboxed. The bytes never change (``ETag`` is
        their sha256).
        """
        try:
            attachment, path = await notification_service.attachment_content(
                principal, notification_id, index
            )
        except NotificationNotFoundError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
        media_type = attachment.mime
        if media_type.startswith("text/"):
            media_type += "; charset=utf-8"
        etag = f'"{attachment.sha256}"'
        headers = {
            "cache-control": PRESENTED_FILE_DURABLE_CACHE,
            "etag": etag,
            **presented_file_safety_headers(attachment.mime),
        }
        if _etag_matches(request.headers.get("if-none-match"), etag):
            return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
        return FileResponse(
            path=path,
            media_type=media_type,
            filename=attachment.name,
            content_disposition_type="inline",
            headers=headers,
        )

    @router.get(
        "/notifications/{notification_id}/attachments/{index}/thumb",
        dependencies=[Depends(require_scope(FORGE_SESSION_READ_SCOPE))],
        responses={
            200: {"description": "The attachment's thumbnail (its poster)"},
            304: {"description": "If-None-Match named the ETag (the thumbnail's sha256)"},
            404: {
                "description": "No such notification for this reader, no such attachment, "
                "or no thumbnail (pending, failed or none)"
            },
        },
    )
    async def get_notification_attachment_thumb(
        request: Request,
        notification_id: UUID = Path(description="Notification id"),
        index: int = Path(ge=0, description="Attachment index"),
        principal: Principal = Depends(extract_principal),
    ) -> Response:
        """One attachment's thumbnail, for whoever may read the notification (LEX-3062).

        Rendered in the background after the notification is recorded; until it is
        ``ready`` (and when it never will be) this answers 404, and the feed's
        ``thumb_url`` is null. Works after the session is deleted. The bytes never
        change (``ETag`` is their sha256).
        """
        try:
            thumb = await notification_service.attachment_thumb(principal, notification_id, index)
        except NotificationNotFoundError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
        etag = f'"{thumb.sha256}"'
        headers = {
            "cache-control": PRESENTED_FILE_DURABLE_CACHE,
            "etag": etag,
            **presented_file_safety_headers(thumb.mime),
        }
        if _etag_matches(request.headers.get("if-none-match"), etag):
            return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
        return Response(content=thumb.content, media_type=thumb.mime, headers=headers)

    return router
