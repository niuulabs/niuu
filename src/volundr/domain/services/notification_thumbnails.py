"""Rendering attachment thumbnails: the background worker behind ``thumb_state``
(LEX-3062, rich notifications S6; design §4).

When the projection records a notification whose attachments have a thumbnail kind
(image, PDF, HTML, Markdown), each such attachment is recorded ``thumb_state =
pending`` in the same transaction and this worker is woken. It claims pending
renders (lease + attempt fence, like the image copies), reads the attachment's
pinned bytes from the presented-file store, renders through
:class:`AttachmentThumbnailRenderer` (out of process, under a hard deadline, with
bounded concurrency) and settles the attachment ``ready``, ``failed`` or ``none``.

Claims are sized to the free render slots: a render is claimed only when it can
start at once, so its lease runs while it renders, never while it waits its turn.

The notification is committed and announced before any of this runs, so a
thumbnail can never delay or fail its notification. When the last pending
thumbnail of a notification settles and at least one is ready, the notification is
announced again (``session_notification``, same id), so live clients pick up
``thumb_url`` in place, as they do for a superseded item. While the notification's
own image is still pending nothing is announced: the image worker announces it
once the image settles, with the thumbnails stored by then.

Failure is explicit: a refused, crashed or timed-out render settles ``failed`` with
the reason; a thumbnail that cannot fit ``max_bytes`` settles ``none`` and is
logged at error (a cap hit). A timed-out render is tried again while it has
attempts left (``max_attempts``). A defect (an unexpected exception) leaves the
claim in place; it is logged, counted and retried after its lease, and a render
claimed for the ``max_attempts + 1``-th time settles ``failed``
(``attempts_exhausted``). Every outcome is counted on ``/health``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from niuu.domain.guild_membership import GuildInstance
from volundr.domain.notification_ports import (
    AttachmentThumbnailRenderer,
    NotificationRepository,
    NotificationThumbnailRepository,
    NotificationThumbnailScheduler,
)
from volundr.domain.notifications import (
    NotificationImageState,
    PendingAttachmentThumb,
    ThumbnailOutcome,
    ThumbnailRenderError,
    ThumbSettle,
)
from volundr.domain.ports import EventBroadcaster
from volundr.domain.services.notification_images import notification_event

logger = logging.getLogger(__name__)

#: Where an attachment's pinned bytes are, by sha256 (``None`` when they are gone).
PinnedPath = Callable[[str], Awaitable[Path | None]]


@dataclass(frozen=True)
class ThumbnailWorkerSettings:
    poll_interval_seconds: float
    lease_seconds: float
    #: The longest one claim can take to render: the renderer's start-up allowance
    #: plus its render deadline. A lease must outlast it.
    render_budget_seconds: float
    max_concurrent_renders: int
    max_attempts: int

    def __post_init__(self) -> None:
        if self.render_budget_seconds >= self.lease_seconds:
            raise ValueError(
                "lease_seconds must exceed a render's whole budget "
                "(startup_timeout_seconds + render_timeout_seconds)"
            )
        if self.max_concurrent_renders < 1 or self.max_attempts < 1:
            raise ValueError("max_concurrent_renders and max_attempts must be at least 1")
        if self.poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be positive")


@dataclass
class ThumbnailWorkerStats:
    """Counters for ``/health`` (``notification_thumbnails``)."""

    claimed: int = 0
    rendered: int = 0
    failed: int = 0
    timed_out: int = 0
    retried: int = 0
    attempts_exhausted: int = 0
    none: int = 0
    too_large: int = 0
    unavailable: int = 0
    missing_bytes: int = 0
    announced: int = 0
    loop_errors: int = 0


class NotificationThumbnailWorker(NotificationThumbnailScheduler):
    """Renders pending attachment thumbnails and re-announces each notification that
    gains one."""

    def __init__(
        self,
        thumbnails: NotificationThumbnailRepository,
        notifications: NotificationRepository,
        renderer: AttachmentThumbnailRenderer,
        pinned_path: PinnedPath,
        settings: ThumbnailWorkerSettings,
        *,
        broadcaster: EventBroadcaster | None,
        guild_instance: GuildInstance | None = None,
    ) -> None:
        self._thumbnails = thumbnails
        self._notifications = notifications
        self._renderer = renderer
        self._pinned_path = pinned_path
        self._settings = settings
        self._broadcaster = broadcaster
        self._instance_fields = guild_instance.fields() if guild_instance else {}
        self._stopping = asyncio.Event()
        self._woken = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self.stats = ThumbnailWorkerStats()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def health(self) -> dict[str, object]:
        """The counters plus what the renderer can render with."""
        return {"enabled": True, **self.stats.__dict__, "renderer": self._renderer.describe()}

    def wake(self) -> None:
        self._woken.set()

    async def start(self) -> None:
        if self.running:
            return
        self._stopping = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name="notification-thumbnail-worker")
        logger.info(
            "Notification thumbnail worker started (concurrency=%d, budget=%gs, attempts=%d)",
            self._settings.max_concurrent_renders,
            self._settings.render_budget_seconds,
            self._settings.max_attempts,
        )

    async def stop(self) -> None:
        """Stop claiming; the renders in flight finish and settle.

        Every render ends within its budget, which is shorter than the lease, so the
        wait is bounded by ``lease_seconds``; a render still running after that (a
        stuck settle) is cancelled and re-claimed when its lease expires.
        """
        task = self._task
        if task is None:
            return
        self._stopping.set()
        self._woken.set()
        done, _ = await asyncio.wait({task}, timeout=self._settings.lease_seconds)
        if not done:
            task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        self._task = None
        logger.info(
            "Notification thumbnail worker stopped: rendered=%d failed=%d timed_out=%d none=%d",
            self.stats.rendered,
            self.stats.failed,
            self.stats.timed_out,
            self.stats.none,
        )

    async def _loop(self) -> None:
        try:
            await self._renderer.warm_up()
        except asyncio.CancelledError:
            raise
        except Exception:
            self.stats.loop_errors += 1
            logger.exception("Thumbnail renderer warm-up failed unexpectedly")
        while not self._stopping.is_set():
            self._woken.clear()
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                self.stats.loop_errors += 1
                logger.exception("Notification thumbnail poll failed")
            if self._stopping.is_set():
                return
            with suppress(TimeoutError):
                await asyncio.wait_for(
                    self._woken.wait(), timeout=self._settings.poll_interval_seconds
                )

    async def run_once(self) -> int:
        """Render pending thumbnails until none is left to claim; returns how many
        were claimed.

        Only as many renders are claimed as there are free slots, so each lease
        starts when its render does. A slot that frees is refilled at once.
        """
        claimed = 0
        in_flight: set[asyncio.Task[None]] = set()
        drained = False
        try:
            while True:
                free = self._settings.max_concurrent_renders - len(in_flight)
                if free > 0 and not drained and not self._stopping.is_set():
                    batch = await self._thumbnails.claim_pending(
                        limit=free, lease_seconds=self._settings.lease_seconds
                    )
                    drained = len(batch) < free
                    claimed += len(batch)
                    self.stats.claimed += len(batch)
                    in_flight.update(asyncio.create_task(self._process(p)) for p in batch)
                if not in_flight:
                    return claimed
                _, in_flight = await asyncio.wait(in_flight, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            for task in in_flight:
                task.cancel()
            await asyncio.gather(*in_flight, return_exceptions=True)
            raise
        except BaseException:
            # A failed claim: the renders already running still finish and settle.
            await asyncio.gather(*in_flight, return_exceptions=True)
            raise

    async def _process(self, pending: PendingAttachmentThumb) -> None:
        """Render and settle one claim, then announce its notification if it is done."""
        try:
            if pending.attempts > self._settings.max_attempts:
                settled = await self._give_up(pending)
            else:
                settled = await self._render(pending)
            # Only the settle that left nothing pending announces (decided atomically
            # by the repository), so two thumbnails settling together announce once.
            if settled.completed:
                await self._announce(pending.notification_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            # A defect in one render must not stall the others; the claim stays and
            # is retried after its lease (until max_attempts).
            self.stats.loop_errors += 1
            logger.exception(
                "Thumbnail of attachment %d of notification %s failed unexpectedly on "
                "attempt %d of %d; retried after its lease",
                pending.index,
                pending.notification_id,
                pending.attempts,
                self._settings.max_attempts,
            )

    async def _give_up(self, pending: PendingAttachmentThumb) -> ThumbSettle:
        self.stats.attempts_exhausted += 1
        return await self._settle(
            pending,
            ThumbnailRenderError(
                f"no thumbnail after {pending.attempts - 1} attempts "
                f"(notifications.attachments.thumbnails.max_attempts="
                f"{self._settings.max_attempts}); see the Forge log",
                outcome=ThumbnailOutcome.FAILED,
                reason_code="attempts_exhausted",
            ),
        )

    async def _render(self, pending: PendingAttachmentThumb) -> ThumbSettle:
        """Render and settle one claim (a retry or a fenced-out claim does not apply)."""
        source = await self._pinned_path(pending.sha256)
        if source is None:
            self.stats.missing_bytes += 1
            logger.error(
                "Attachment %d of notification %s (sha256 %s) has no bytes in the "
                "presented-file store; no thumbnail",
                pending.index,
                pending.notification_id,
                pending.sha256,
            )
            return await self._settle(
                pending,
                ThumbnailRenderError(
                    "the attachment's bytes are no longer on this Forge",
                    outcome=ThumbnailOutcome.FAILED,
                    reason_code="missing_bytes",
                ),
            )
        try:
            thumb = await self._renderer.render(pending.kind, source)
        except ThumbnailRenderError as exc:
            if exc.reason_code == "timed_out" and pending.attempts < self._settings.max_attempts:
                return await self._retry(pending, exc)
            return await self._settle(pending, exc)
        settled = await self._thumbnails.mark_ready(pending, thumb)
        if settled:
            self.stats.rendered += 1
            logger.info(
                "Thumbnail of attachment %d of notification %s (%s): %s %dx%d, %d bytes",
                pending.index,
                pending.notification_id,
                pending.kind.value,
                thumb.mime,
                thumb.width,
                thumb.height,
                len(thumb.content),
            )
        return settled

    async def _retry(
        self, pending: PendingAttachmentThumb, exc: ThumbnailRenderError
    ) -> ThumbSettle:
        """A timed-out render with attempts left: release it to be claimed again now."""
        self.stats.timed_out += 1
        if await self._thumbnails.release_for_retry(pending, error=str(exc)):
            self.stats.retried += 1
            logger.warning(
                "Thumbnail of attachment %d of notification %s timed out on attempt %d of "
                "%d; trying again: %s",
                pending.index,
                pending.notification_id,
                pending.attempts,
                self._settings.max_attempts,
                exc,
            )
            self.wake()
        return ThumbSettle(applied=False)

    async def _settle(
        self, pending: PendingAttachmentThumb, exc: ThumbnailRenderError
    ) -> ThumbSettle:
        settled = await self._thumbnails.mark_settled(pending, outcome=exc.outcome, error=str(exc))
        if not settled:
            return settled
        if exc.outcome is ThumbnailOutcome.NONE:
            self.stats.none += 1
        else:
            self.stats.failed += 1
        if exc.reason_code == "timed_out":
            self.stats.timed_out += 1
        elif exc.reason_code == "too_large":
            self.stats.too_large += 1
        elif exc.reason_code == "unavailable":
            self.stats.unavailable += 1
        # A cap hit (too_large) and every failure are loud; "no thumbnail for this
        # kind" is the expected steady state for that kind.
        level = logging.INFO if exc.reason_code == "unsupported" else logging.ERROR
        logger.log(
            level,
            "No thumbnail for attachment %d of notification %s (%s, %s): %s",
            pending.index,
            pending.notification_id,
            pending.kind.value,
            exc.reason_code,
            exc,
        )
        return settled

    async def _announce(self, notification_id: UUID) -> None:
        """Announce the notification again: its last pending thumbnail just settled.

        Nothing is announced when none of its thumbnails is ready, or while its image
        is pending (the image worker announces it once the image settles, and reads
        the thumbnails stored by then).
        """
        if self._broadcaster is None:
            return
        notification = await self._notifications.get(notification_id)
        if notification is None:
            return
        if notification.image is not None and (
            notification.image.state is NotificationImageState.PENDING
        ):
            return
        if not any(a.thumb_ready for a in notification.attachments):
            return
        await self._broadcaster.publish(notification_event(notification, self._instance_fields))
        self.stats.announced += 1
