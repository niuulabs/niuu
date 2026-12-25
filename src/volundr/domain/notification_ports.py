"""Ports for Forge notifications: the feed, reader watermarks, rules, the outbox, the
durable image copies and the attachment thumbnails."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path
from uuid import UUID

from niuu.domain.notifications import AttachmentKind
from niuu.ports.notifications import NotificationSink
from volundr.domain.models import Session
from volundr.domain.notifications import (
    AttachmentThumbContent,
    ClaimedDelivery,
    FetchedImage,
    LegacyNotificationImage,
    Notification,
    NotificationAttachment,
    NotificationCandidate,
    NotificationDelivery,
    NotificationImageContent,
    NotificationImageVariant,
    NotificationPage,
    NotificationQuery,
    NotificationRule,
    NotificationScope,
    PendingAttachmentThumb,
    PendingNotificationImage,
    ProcessedNotificationImage,
    ReadWatermark,
    RenderedThumbnail,
    ThumbnailOutcome,
    ThumbSettle,
)


class NotificationRepository(ABC):
    """The durable notification feed and per-reader read watermarks."""

    @abstractmethod
    async def project(self, candidates: list[NotificationCandidate]) -> list[Notification]:
        """Record candidates idempotently and schedule their deliveries atomically.

        In ONE transaction: insert each candidate ``ON CONFLICT (dedupe_key) DO
        NOTHING``; for every row that is actually new, evaluate its owner's enabled
        rules (:func:`volundr.domain.notifications.rules_matching`) and insert a
        ``pending`` delivery per match, and a ``pending`` image row for a candidate
        that carries an image. Seqs are allocated and committed in the same order, so
        a reader resuming ``after=<seq>`` never skips a late commit. Returns only the
        NEW rows, in seq order; a replayed candidate yields nothing.

        Every notification this port returns carries its ``image`` state (``None``
        when it has no image); none of them carries image bytes.

        In the same transaction, each new row with ``supersedes`` marks the owner's
        earlier rows of that ``correlation_id`` in the same stream (LEX-3057) as
        superseded by it; :meth:`list_superseded_by` reads them back.
        """

    @abstractmethod
    async def existing_ids(self, notification_ids: list[UUID]) -> set[UUID]:
        """Which of these notifications are recorded already."""

    @abstractmethod
    async def referenced_attachment_digests(self, digests: list[str]) -> set[str]:
        """Which of these sha256 digests a recorded attachment names (LEX-3057)."""

    @abstractmethod
    async def get(self, notification_id: UUID) -> Notification | None:
        """Return one notification by id."""

    @abstractmethod
    async def list_feed(
        self,
        scope: NotificationScope,
        query: NotificationQuery,
        *,
        read_through_seq: int,
    ) -> NotificationPage:
        """Return one page of the reader's feed.

        ``read_through_seq`` is the reader's watermark, used by ``query.unread``.
        Pages without ``after`` are newest first and set ``next_before`` when older
        rows remain. ``after`` pages are ascending.
        """

    @abstractmethod
    async def list_for_session(
        self, session_id: UUID, *, after: int, limit: int, reader: str | None = None
    ) -> list[Notification]:
        """Return one session's notifications with ``seq > after``, ascending.

        Without ``reader`` every row, whoever it belongs to. With one, the session's feed
        as that person sees it: their own rows, and the originals of items they hold no
        copy of, never another person's recipient copy (see ``COPY_OF_KEY``).
        """

    @abstractmethod
    async def list_copies(self, original_ids: list[UUID]) -> list[Notification]:
        """Every recipient copy of these originals (``metadata.copy_of``), any owner."""

    @abstractmethod
    async def copy_recipients(self, session_id: UUID) -> list[str]:
        """The owners holding a recipient copy of something on this session, sorted."""

    @abstractmethod
    async def feed_counts(
        self, scope: NotificationScope, *, read_through_seq: int
    ) -> tuple[int, int]:
        """Return ``(head_seq, unread_count)`` for the reader's whole scope."""

    @abstractmethod
    async def get_watermark(self, user_id: str) -> ReadWatermark:
        """Return the reader's watermark (zeroes when they never marked anything)."""

    @abstractmethod
    async def advance_watermark(
        self, user_id: str, *, read_through_seq: int, expected_revision: int
    ) -> ReadWatermark:
        """Compare-and-swap the watermark forward.

        The stored value becomes ``max(current, read_through_seq)`` and the revision
        increments. Raises ``NotificationReadStateConflictError`` when the stored
        revision is not ``expected_revision``.
        """

    @abstractmethod
    async def read_ids(self, user_id: str, notification_ids: list[UUID]) -> set[UUID]:
        """Return individual acknowledgements among this bounded page of IDs."""

    @abstractmethod
    async def read_by_owners(self, notifications: list[Notification]) -> set[UUID]:
        """The notifications of this bounded page their own owner has read (by
        watermark or one by one): the delivery view's read flags."""

    @abstractmethod
    async def owner_unread_counts(self, owner_ids: list[str]) -> dict[str, int]:
        """Each owner's unread count of their own notifications (the delivery view)."""

    @abstractmethod
    async def mark_read(self, user_id: str, notification_id: UUID) -> None:
        """Idempotently acknowledge only this item; increment the reader revision atomically."""

    @abstractmethod
    async def resolve(
        self,
        owner_id: str,
        notification_ids: list[UUID],
        *,
        resolved_at: datetime,
        resolved_by: UUID | None,
        resolution: str | None,
    ) -> list[Notification]:
        """Resolve these of ``owner_id``'s notifications that are not resolved yet.

        Returns only the rows this call resolved; one already resolved keeps its
        first resolution. Rows of other owners are never touched.
        """

    @abstractmethod
    async def mark_spoken(
        self, owner_id: str, notification_id: UUID, *, spoken_at: datetime
    ) -> Notification | None:
        """Record that a voice client spoke ``owner_id``'s notification (LEX-3067).

        The first report wins: returns the row when this call set ``spoken_at``, and
        ``None`` when it was already set or the row is not ``owner_id``'s.
        """

    @abstractmethod
    async def list_superseded_by(self, notification_id: UUID) -> list[Notification]:
        """The rows ``notification_id`` superseded when it was projected, in feed order."""

    @abstractmethod
    async def latest_milestone_seqs(self, session_ids: list[UUID]) -> dict[UUID, int]:
        """The seq of each session's newest milestone (sessions without one are absent)."""

    @abstractmethod
    async def resolve_correlated(
        self,
        owner_id: str,
        correlation_id: str,
        *,
        before_seq: int,
        problems_only: bool,
        resolved_at: datetime,
        resolved_by: UUID | None,
    ) -> list[Notification]:
        """Resolve ``owner_id``'s unresolved notifications of this incident before a seq.

        ``problems_only`` limits it to what keeps alarming: ``attention`` and ``error``
        kinds and any ``critical`` severity. Returns only the rows this call resolved.
        """


class NotificationRuleRepository(ABC):
    """Owner-scoped delivery rules."""

    @abstractmethod
    async def list_for_owner(self, owner_id: str) -> list[NotificationRule]:
        """Return an owner's rules, oldest first."""

    @abstractmethod
    async def list_enabled_for_owner(self, owner_id: str) -> list[NotificationRule]:
        """Return an owner's enabled rules, oldest first."""

    @abstractmethod
    async def list_for_sink(self, sink: str) -> list[NotificationRule]:
        """Return every owner's rules that deliver through the named ``sink``."""

    @abstractmethod
    async def get(self, owner_id: str, rule_id: UUID) -> NotificationRule | None:
        """Return one of an owner's rules."""

    @abstractmethod
    async def create(self, rule: NotificationRule) -> NotificationRule:
        """Persist a new rule."""

    @abstractmethod
    async def create_if_absent(self, rule: NotificationRule) -> NotificationRule | None:
        """Persist ``rule`` unless one with its id exists; ``None`` when it did."""

    @abstractmethod
    async def update(self, rule: NotificationRule) -> NotificationRule | None:
        """Replace an owner's rule; ``None`` when it no longer exists."""

    @abstractmethod
    async def delete(self, owner_id: str, rule_id: UUID) -> bool:
        """Delete an owner's rule (and, by cascade, its deliveries)."""


class NotificationDeliveryRepository(ABC):
    """The delivery outbox. Rows are created by ``NotificationRepository.project``.

    Claim and settle follow Ting's A2A outbox: ``FOR UPDATE SKIP LOCKED`` claims,
    a lease, and dispatcher-side exponential backoff. Every settle call is fenced
    by ``(delivery.id, delivery.attempts)`` of the claim it settles and returns
    whether it applied.
    """

    @abstractmethod
    async def claim_due(self, *, limit: int, lease_seconds: float) -> list[ClaimedDelivery]:
        """Lease up to ``limit`` due rows.

        Due means ``pending``/``failed`` with ``next_attempt_at <= now()``, or
        ``claimed`` with an expired lease (a worker died). Each claimed row becomes
        ``claimed`` with ``lease_until = now() + lease_seconds`` and ``attempts + 1``.
        """

    @abstractmethod
    async def mark_delivered(self, delivery: NotificationDelivery) -> bool:
        """Settle a claim as ``delivered``."""

    @abstractmethod
    async def mark_failed(
        self, delivery: NotificationDelivery, *, error: str, retry_at: datetime | None
    ) -> bool:
        """Settle a claim as ``failed`` (retried at ``retry_at``), or ``dead`` if None."""

    @abstractmethod
    async def mark_suppressed(self, delivery: NotificationDelivery, *, reason: str) -> bool:
        """Settle a claim as ``suppressed`` (quiet hours or rate limit held it back)."""

    @abstractmethod
    async def list_for_notification(self, notification_id: UUID) -> list[NotificationDelivery]:
        """Return a notification's delivery rows, oldest first."""

    @abstractmethod
    async def count_delivered_since(self, rule_id: UUID, since: datetime) -> int:
        """How many of a rule's deliveries were ``delivered`` at or after ``since``.

        The dispatcher's per-rule rate limit reads it at claim time.
        """


class NotificationSinkProvider(ABC):
    """Finds the sink that delivers a rule's notifications.

    A rule with an ``integration_connection_id`` delivers through that owner's
    messaging integration; any other rule names a configured sink. Raises
    ``niuu.ports.notifications.NotificationSinkUnavailableError`` when neither
    resolves. Every sink returned by :meth:`open` goes back through
    :meth:`release`, which closes per-use sinks and keeps shared ones.
    """

    @abstractmethod
    async def open(self, rule: NotificationRule) -> NotificationSink:
        """Return the sink for ``rule``."""

    @abstractmethod
    async def release(self, sink: NotificationSink) -> None:
        """Give back a sink obtained from :meth:`open`."""

    @abstractmethod
    async def close(self) -> None:
        """Close every shared sink (on shutdown)."""


class NotificationRecorder(ABC):
    """What the session service needs to record a session's system notifications."""

    @abstractmethod
    async def record_attention(
        self,
        session: Session,
        *,
        state_since: datetime,
        kind: str,
        prompt: str,
        request_id: str,
        urgent: bool = False,
    ) -> Notification | None:
        """Record (idempotently) that ``session`` is waiting for its owner.

        ``urgent`` marks a request that expires by itself shortly; its title says so
        (severity stays warning, so quiet hours apply).
        """

    @abstractmethod
    async def retire_attention(self, session: Session) -> int:
        """Acknowledge the owner's unread "needs your input" items for ``session``.

        Called when the session stops waiting; returns how many were acknowledged.
        """


class NotificationImageRepository(ABC):
    """Durable notification image copies and the queue of copies still to make.

    Rows are created ``pending`` by ``NotificationRepository.project``. Claims follow
    the delivery outbox: ``FOR UPDATE SKIP LOCKED``, a lease, and settle calls fenced
    by ``(notification_id, attempts)`` that return whether they applied.
    """

    @abstractmethod
    async def claim_pending(
        self, *, limit: int, lease_seconds: float
    ) -> list[PendingNotificationImage]:
        """Lease up to ``limit`` pending copies (unclaimed, or whose lease expired)."""

    @abstractmethod
    async def mark_ready(
        self, pending: PendingNotificationImage, image: ProcessedNotificationImage
    ) -> bool:
        """Store the bytes and thumbnail and settle the claim as ``ready``."""

    @abstractmethod
    async def mark_failed(self, pending: PendingNotificationImage, *, error: str) -> bool:
        """Settle the claim as ``failed`` with the reader-facing reason."""

    @abstractmethod
    async def get_content(
        self, notification_id: UUID, variant: NotificationImageVariant
    ) -> NotificationImageContent | None:
        """Return stored bytes for a ``ready`` image, else ``None``."""


class LegacyImageBackfillRepository(ABC):
    """The legacy image rows still to map to attachments (LEX-3065)."""

    @abstractmethod
    async def list_unmapped(
        self, *, after: tuple[datetime, UUID] | None, limit: int
    ) -> list[LegacyNotificationImage]:
        """Up to ``limit`` settled image rows whose notification has no attachments,
        oldest first, after the keyset ``after`` (``(created_at, notification_id)``)."""

    @abstractmethod
    async def insert_attachment(
        self, notification_id: UUID, attachment: NotificationAttachment
    ) -> bool:
        """Record ``attachment`` unless the notification already has one at its index;
        returns whether it was recorded now."""


class NotificationImageFetcher(ABC):
    """Fetches the bytes an image reference points at, once.

    A ``file_id`` is read through the session's broker (the presented-file route);
    a ``url`` by HTTP GET. Raises
    :class:`volundr.domain.notifications.NotificationImageError` with the reason when
    the source refuses, is unreachable, is too large or is not an accepted image type.
    """

    @abstractmethod
    async def fetch(self, pending: PendingNotificationImage) -> FetchedImage:
        """Return the fetched bytes and their declared content type."""


class NotificationImageProcessor(ABC):
    """Decodes fetched bytes and builds the stored original plus a thumbnail.

    CPU-bound and synchronous; callers run it off the event loop. Raises
    :class:`volundr.domain.notifications.NotificationImageError` when the bytes are
    not a decodable image of an accepted type within the protocol limits.
    """

    @abstractmethod
    def process(self, fetched: FetchedImage) -> ProcessedNotificationImage:
        """Return the image to store."""

    @abstractmethod
    def standby(self, original: bytes) -> NotificationImageContent:
        """The StandBy slide's rendition of a stored original (LEX-3052): PNG, upright,
        first frame, long side and size bounded by configuration. Raises
        :class:`volundr.domain.notifications.NotificationImageError` when it cannot be
        made within those bounds."""


class NotificationImageRenderer(ABC):
    """Renders a stored image's on-request variants (the StandBy rendition, LEX-3052)."""

    @abstractmethod
    async def standby(self, original: bytes) -> NotificationImageContent:
        """The StandBy rendition, made off the event loop."""


class NotificationAttachmentUrlFetcher(ABC):
    """Copies an https attachment once, at send time (LEX-3057).

    Raises :class:`volundr.domain.notifications.NotificationImageError` with a
    reader-facing reason when the URL is refused, unreachable or larger than
    ``max_bytes``.
    """

    @abstractmethod
    async def fetch_document(self, url: str, *, max_bytes: int) -> FetchedImage:
        """The bytes behind ``url`` and the type its server declared."""


class NotificationImageScheduler(ABC):
    """Lets the projection ask for pending image copies to be made now."""

    @abstractmethod
    def wake(self) -> None:
        """Start working on pending copies without waiting for the next poll."""


class NotificationThumbnailRepository(ABC):
    """Attachment thumbnails (LEX-3062) and the queue of renders still to make.

    Attachments are recorded with ``thumb_state = pending`` by
    ``NotificationRepository.project`` when their kind has a thumbnail. Claims follow
    the image copies: ``FOR UPDATE SKIP LOCKED``, a lease, and settle calls fenced by
    ``(notification_id, index, attempts)`` that return whether they applied.
    """

    @abstractmethod
    async def claim_pending(
        self, *, limit: int, lease_seconds: float
    ) -> list[PendingAttachmentThumb]:
        """Lease up to ``limit`` pending renders (unclaimed, or whose lease expired)."""

    @abstractmethod
    async def mark_ready(
        self, pending: PendingAttachmentThumb, thumb: RenderedThumbnail
    ) -> ThumbSettle:
        """Store the thumbnail bytes and settle the claim as ``ready``; says whether it
        applied and whether it was the notification's last pending thumbnail."""

    @abstractmethod
    async def mark_settled(
        self, pending: PendingAttachmentThumb, *, outcome: ThumbnailOutcome, error: str
    ) -> ThumbSettle:
        """Settle the claim as ``failed`` or ``none`` with the reason (see :meth:`mark_ready`)."""

    @abstractmethod
    async def release_for_retry(self, pending: PendingAttachmentThumb, *, error: str) -> bool:
        """Keep the render pending but drop its lease, so it is claimed again at once.

        Fenced like the settles; ``error`` records why the attempt did not settle.
        """

    @abstractmethod
    async def settle_all_pending(self, *, outcome: ThumbnailOutcome, error: str) -> int:
        """Settle every pending render that no worker holds (no lease, or an expired
        one) with ``outcome``; returns how many.

        Used when the operator turned rendering off, so none is left pending for ever;
        a render another replica is working on keeps its claim.
        """

    @abstractmethod
    async def get_thumb(self, notification_id: UUID, index: int) -> AttachmentThumbContent | None:
        """Return the stored thumbnail of a ``ready`` attachment thumbnail, else ``None``."""


class AttachmentThumbnailRenderer(ABC):
    """Renders the thumbnail of one attachment's bytes (design §4).

    Raises :class:`volundr.domain.notifications.ThumbnailRenderError` when no
    thumbnail comes out: its ``outcome`` is the state to settle in and its message
    the reason. Untrusted bytes are rendered out of process, under a hard deadline.
    """

    @abstractmethod
    async def render(self, kind: AttachmentKind, source: Path) -> RenderedThumbnail:
        """The thumbnail of the file at ``source``, detected as ``kind``."""

    @abstractmethod
    def describe(self) -> dict[str, object]:
        """What this renderer can render with (tools found), for the health surface."""

    @abstractmethod
    async def warm_up(self) -> None:
        """Prepare caches so the first real render fits its deadline.

        Never raises for a failed warm-up: it is logged and shown by :meth:`describe`.
        """


class NotificationThumbnailScheduler(ABC):
    """Lets the projection ask for pending thumbnails to be rendered now."""

    @abstractmethod
    def wake(self) -> None:
        """Start rendering pending thumbnails without waiting for the next poll."""
