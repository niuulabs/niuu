"""Legacy notification images as attachments (LEX-3065, rich notifications S9; §11).

Before attachments (S1), a notification's ``image`` was copied into
``forge_notification_images`` (bytes in Postgres). S1 maps a new ``image: {file_id}``
to ``attachments[0]`` at send time, but older image notifications, and every
``image: {url}`` send (whose bytes the image worker copies later), have no
attachment. This job gives each of them one, so they read and open the same way
in the feed:

* a ``ready`` image's stored original is kept in the durable presented-file store
  (reusing the session's own presented copy when it holds the same bytes), pinned
  like any attachment, and recorded as ``attachments[0]`` (role ``primary``, kind
  from the bytes). Its thumbnail is queued for the attachment renderer (S6); the
  send-time path is unchanged.
* a ``failed`` image (its bytes were never stored) becomes a ``missing`` attachment
  carrying the image's error, which the feed already shows.

Why a job and not a migration: the bytes must land in the presented-file store on
disk, which SQL cannot write. The job is idempotent (a notification that has an
attachment is never touched again, and the insert skips an existing index), so it
runs at start and every ``interval_seconds``, which also picks up url images
settled since. ``forge_notification_images`` is only read, never changed.

A full store ends the pass at that row (logged at error, counted, tried again next
pass): a legacy image is never recorded "missing" because of space, nothing is
evicted, and the rows after it are not read only to be refused too. Such a refusal
is not counted as a refused send or present (the storage watch's daily run reports
a full store). A copy this job stored for a row it then failed to record is removed
again, so a failed row never holds room in the store.

Any other failure of one row is logged with its notification id, counted, and the
pass moves on to the next row. A row that fails ``max_row_failures`` passes in a row
is parked: later passes skip it and ``/health`` lists it, until Forge restarts.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from uuid import UUID

from niuu.domain.notifications import AttachmentKind, AttachmentRole, NotificationAttachmentRef
from volundr.domain.notification_ports import (
    LegacyImageBackfillRepository,
    NotificationThumbnailScheduler,
)
from volundr.domain.notifications import (
    LegacyNotificationImage,
    NotificationAttachment,
    NotificationAttachmentState,
    NotificationImageState,
    NotificationThumbState,
    initial_thumb_state,
)
from volundr.domain.presented_files import PresentedFileQuotaError, is_presented_file_id
from volundr.domain.services.notification_attachments import (
    Adoption,
    NotificationAttachmentResolver,
    attachment_url_name,
)

logger = logging.getLogger(__name__)

#: Where a legacy image of a notification without a session is kept in the store.
NO_SESSION = UUID(int=0)

_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}


@dataclass
class ImageBackfillStats:
    passes: int = 0
    mapped: int = 0
    missing: int = 0
    storage_full: int = 0
    failures: int = 0
    pass_failures: int = 0
    #: Unrecorded rows whose copy or pin was taken back (only when something was removed).
    copies_released: int = 0
    #: Images skipped because they alone did not fit in the room left (the store was
    #: not full); tried again every pass.
    did_not_fit: int = 0
    parked: list[str] = field(default_factory=list)
    last_pass_at: str | None = None


def backfill_file_id(notification_id: UUID) -> str:
    """The presented-file id a legacy image is kept under: one per notification, so a
    second pass finds the same copy."""
    return f"pf_{notification_id.hex}"


class NotificationImageBackfill:
    """Maps legacy notification images to attachments, at start and on an interval."""

    def __init__(
        self,
        images: LegacyImageBackfillRepository,
        resolver: NotificationAttachmentResolver,
        *,
        thumbnail_scheduler: NotificationThumbnailScheduler | None,
        batch_size: int,
        interval_seconds: float,
        max_row_failures: int,
    ) -> None:
        if max_row_failures < 1:
            raise ValueError(
                "notifications.attachments.image_backfill.max_row_failures must be >= 1"
            )
        if batch_size < 1:
            raise ValueError("notifications.attachments.image_backfill.batch_size must be >= 1")
        if interval_seconds <= 0:
            raise ValueError(
                "notifications.attachments.image_backfill.interval_seconds must be positive"
            )
        self._images = images
        self._resolver = resolver
        self._thumbnails = thumbnail_scheduler
        self._batch_size = batch_size
        self._interval = interval_seconds
        self._stopping = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._max_row_failures = max_row_failures
        self._lock = asyncio.Lock()
        #: Failures in a row per notification; at max_row_failures the row is parked.
        self._row_failures: dict[UUID, int] = {}
        self.stats = ImageBackfillStats()

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stopping = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="notification-image-backfill")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._stopping.set()
        await asyncio.gather(self._task, return_exceptions=True)
        self._task = None

    async def _run(self) -> None:
        while not self._stopping.is_set():
            await self.run_once()
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=self._interval)
                return
            except TimeoutError:
                pass

    async def run_once(self) -> int | None:
        """One pass; the attachments recorded, or ``None`` when the pass failed
        (logged at error and counted; the next pass tries again)."""
        try:
            return await self.run_pass()
        except Exception:
            self.stats.pass_failures += 1
            logger.error(
                "legacy notification image backfill pass failed; the next pass, in %g s "
                "(notifications.attachments.image_backfill.interval_seconds), tries again",
                self._interval,
                exc_info=True,
            )
            return None

    async def run_pass(self) -> int:
        """Map every settled legacy image that has no attachment yet; returns how many
        attachments were recorded."""
        async with self._lock:
            recorded = 0
            pending_thumbs = False
            after: tuple[datetime, UUID] | None = None
            while True:
                rows = await self._images.list_unmapped(after=after, limit=self._batch_size)
                full = False
                for row in rows:
                    if self._row_failures.get(row.notification_id, 0) >= self._max_row_failures:
                        continue  # parked: listed on /health
                    try:
                        attachment = await self._map(row)
                    except PresentedFileQuotaError as exc:
                        self.stats.storage_full += 1
                        if exc.used >= exc.limit:
                            logger.error(
                                "legacy image backfill stopped at notification %s: storage "
                                "full (%s). The rest waits for the next pass; their `image` "
                                "is shown as before",
                                row.notification_id,
                                exc,
                            )
                            full = True
                            break
                        # Only this image does not fit in the room left: skip it, map
                        # the rest. Tried again every pass (not parked): it fits once
                        # room is freed (LEX-3065 r3).
                        self.stats.did_not_fit += 1
                        logger.error(
                            "legacy image of notification %s skipped this pass: it does not "
                            "fit in the room left (%s). The next pass tries it again; its "
                            "`image` is shown as before",
                            row.notification_id,
                            exc,
                        )
                        continue
                    except Exception:
                        self._failed(row.notification_id)
                        continue
                    self._row_failures.pop(row.notification_id, None)
                    if attachment is None:
                        continue
                    recorded += 1
                    pending_thumbs |= attachment.thumb_state is NotificationThumbState.PENDING
                if full or len(rows) < self._batch_size:
                    break
                after = (rows[-1].created_at, rows[-1].notification_id)
            self.stats.passes += 1
            self.stats.last_pass_at = datetime.now(UTC).isoformat()
            if pending_thumbs and self._thumbnails is not None:
                self._thumbnails.wake()
            if recorded:
                logger.info("mapped %d legacy notification image(s) to attachments", recorded)
            return recorded

    def _failed(self, notification_id: UUID) -> None:
        self.stats.failures += 1
        count = self._row_failures.get(notification_id, 0) + 1
        self._row_failures[notification_id] = count
        if count < self._max_row_failures:
            logger.error(
                "legacy image of notification %s not mapped (failure %d of %d in a row; "
                "tried again next pass)",
                notification_id,
                count,
                self._max_row_failures,
                exc_info=True,
            )
            return
        self.stats.parked.append(str(notification_id))
        logger.error(
            "legacy image of notification %s failed %d passes in a row and is parked: no "
            "pass tries it again until Forge restarts "
            "(notifications.attachments.image_backfill.max_row_failures). Its `image` is "
            "shown as before",
            notification_id,
            count,
            exc_info=True,
        )

    async def _map(self, row: LegacyNotificationImage) -> NotificationAttachment | None:
        """Record this row's attachment; ``None`` when another pass already did.

        Raises :class:`PresentedFileQuotaError` when the store is full and anything
        else that failed; the copy and pin this call added are released first."""
        holds: list[str] = []
        adoption: Adoption | None = None
        try:
            adoption = await self._attachment(row, holds)
            attachment = adoption.attachment
            if attachment is None:
                raise RuntimeError(f"adopting the image of {row.notification_id} kept nothing")
            if row.session_id is None:
                # Kept under NO_SESSION in the store; the row says "no session".
                attachment = attachment.model_copy(update={"source_session_id": None})
            if self._thumbnails is not None:
                attachment = attachment.model_copy(
                    update={"thumb_state": initial_thumb_state(attachment.kind, attachment.state)}
                )
            inserted = await self._images.insert_attachment(row.notification_id, attachment)
        except BaseException:
            if holds:
                self._resolver.unhold(holds)
            if adoption is not None:
                await self._release(adoption)
            raise
        finally:
            if holds:
                self._resolver.unhold(holds)
        if not inserted:
            # Another pass recorded it first, possibly naming this very copy: kept.
            return None
        if attachment.state is NotificationAttachmentState.MISSING:
            self.stats.missing += 1
        else:
            self.stats.mapped += 1
        return attachment

    async def _release(self, adoption: Adoption) -> None:
        """Take back the copy and pin adopt added for a row that was not recorded:
        the file id adopt really used (LEX-3065 r3), counted only when removed."""
        if await self._resolver.release_adopted(adoption):
            self.stats.copies_released += 1

    async def _attachment(self, row: LegacyNotificationImage, holds: list[str]) -> Adoption:
        """The row's attachment, and what was stored and pinned for it."""
        if row.state is not NotificationImageState.READY or row.content is None:
            return Adoption(
                session_id=row.session_id or NO_SESSION,
                file_id=row.source_ref,
                attachment=self._missing(row),
            )
        session_id = row.session_id or NO_SESSION
        digest = hashlib.sha256(row.content).hexdigest()
        file_id = backfill_file_id(row.notification_id)
        if (
            row.source_kind == "file_id"
            and row.session_id is not None
            and is_presented_file_id(row.source_ref)
            and await self._resolver.stored_sha256(session_id, row.source_ref) == digest
        ):
            # The session's own presented copy holds these bytes: attach that one.
            file_id = row.source_ref
        ref = NotificationAttachmentRef(file_id=file_id, role=AttachmentRole.PRIMARY, alt=row.alt)
        return await self._resolver.adopt(
            session_id,
            file_id,
            ref,
            index=0,
            name=self._name(row),
            mime=row.mime or "application/octet-stream",
            data=row.content,
            holds=holds,
        )

    @staticmethod
    def _name(row: LegacyNotificationImage) -> str:
        if row.source_kind == "url":
            return attachment_url_name(row.source_ref)
        return "image" + _EXTENSIONS.get(row.mime or "", "")

    def _missing(self, row: LegacyNotificationImage) -> NotificationAttachment:
        reason = row.error or "the image was never stored"
        return NotificationAttachment(
            index=0,
            role=AttachmentRole.PRIMARY,
            file_id=row.source_ref if row.source_kind == "file_id" else "",
            kind=AttachmentKind.IMAGE,
            name=self._name(row),
            mime=row.mime or "application/octet-stream",
            size=0,
            sha256="",
            alt=row.alt,
            source_session_id=row.session_id,
            state=NotificationAttachmentState.MISSING,
            error=f"the legacy image was not stored: {reason}",
        )

    def health(self) -> dict[str, object]:
        return {
            "enabled": True,
            "max_row_failures": self._max_row_failures,
            **asdict(self.stats),
        }
