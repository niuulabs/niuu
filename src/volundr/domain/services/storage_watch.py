"""The storage watch: the presented-file store against its quota (LEX-3065, design §4).

Documents attached to notifications are kept forever (D2), so the store only grows
and nothing frees it but the owner. The watch makes that visible, never acts on it:

* Once a day (``notifications.storage_watch.run_hour_utc``) it measures the store.
  At ``threshold_percent`` it sends the owner one ``info`` notice, once per crossing:
  it re-arms only after usage has dropped below the threshold again.
* A full store, measured at the daily run or met when Forge refuses a file with 507
  (:meth:`PresentedFileQuota.on_refusal`), sends one ``error`` notice a day at most,
  for as long as it stays full. A file refused while the store still has room (the
  file did not fit in what is left) shares that one notice a day, worded for what
  happened ("refused a file", with the room left), and does not disarm the
  threshold notice. Forge's own background copies (the legacy image backfill) are
  not reported here: only refused sends and presents are.
* It never evicts or deletes anything.

Its state is kept in Postgres (:class:`StorageWatchStateRepository`), and every
notice has a dedupe key derived from that state (the crossing number, the UTC day),
so a restart, or a save that failed after its notice went out, never sends a notice
twice. A run that fails is logged at error, counted on ``/health`` and tried again
after ``retry_seconds``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, time, timedelta

from niuu.domain.notifications import NotificationDraft, NotificationKind, NotificationSeverity
from volundr.domain.presented_files import (
    PresentedFileQuota,
    PresentedFileQuotaError,
    PresentedFileStore,
)
from volundr.domain.storage_watch import (
    PRESENTED_FILES_WATCH,
    StorageWatchState,
    StorageWatchStateRepository,
)

logger = logging.getLogger(__name__)

#: Sends one system notice to the watch's owner; ``dedupe_key`` makes it idempotent.
#: Returns whether it was recorded now (``False``: that key was already recorded).
NoticeSender = Callable[[NotificationDraft, str], Awaitable[bool]]


@dataclass
class StorageWatchStats:
    """Counters for ``/health`` (next to ``presented_files``)."""

    runs: int = 0
    run_failures: int = 0
    refusals_seen: int = 0
    full_notice_failures: int = 0


def format_bytes(size: int) -> str:
    """``size`` in the largest binary unit that keeps it at or above 1 (``4.2 GiB``)."""
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    raise AssertionError("unreachable")


class StorageWatch:
    """Measures the presented-file store daily and tells the owner, never evicting."""

    def __init__(
        self,
        store: PresentedFileStore,
        quota: PresentedFileQuota,
        states: StorageWatchStateRepository,
        send: NoticeSender,
        *,
        run_hour_utc: int,
        threshold_percent: float,
        retry_seconds: float,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        name: str = PRESENTED_FILES_WATCH,
    ) -> None:
        if not 0 <= run_hour_utc <= 23:
            raise ValueError("notifications.storage_watch.run_hour_utc must be 0-23")
        if not 0 < threshold_percent < 100:
            raise ValueError("notifications.storage_watch.threshold_percent must be in (0, 100)")
        if retry_seconds <= 0:
            raise ValueError("notifications.storage_watch.retry_seconds must be positive")
        self._store = store
        self._quota = quota
        self._states = states
        self._send = send
        self._run_hour = run_hour_utc
        self._threshold = threshold_percent
        self._retry = timedelta(seconds=retry_seconds)
        self._now = now
        self._name = name
        self._lock = asyncio.Lock()
        self._state: StorageWatchState | None = None
        self._stopping = asyncio.Event()
        self._woken = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._refusal_tasks: set[asyncio.Task[None]] = set()
        self.stats = StorageWatchStats()

    # -- schedule -------------------------------------------------------------

    def last_scheduled(self, now: datetime) -> datetime:
        """The most recent scheduled run at or before ``now``."""
        today = datetime.combine(now.date(), time(self._run_hour), tzinfo=UTC)
        return today if today <= now else today - timedelta(days=1)

    def next_due(self, state: StorageWatchState, now: datetime) -> datetime:
        """When the next run is due: now when the last scheduled run was missed
        (Forge was down at that hour, or it never ran), else the next scheduled hour."""
        last = self.last_scheduled(now)
        if state.last_run_at is None or state.last_run_at < last:
            return now
        return last + timedelta(days=1)

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        """Watch refusals now; run the daily measurement in the background."""
        if self.running:
            return
        self._quota.on_refusal(self.report_refusal)
        self._stopping = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name="storage-watch")
        logger.info(
            "Storage watch started: presented files measured daily at %02d:00 UTC, "
            "info notice at %g %%",
            self._run_hour,
            self._threshold,
        )

    async def stop(self) -> None:
        task = self._task
        if task is None:
            return
        self._stopping.set()
        self._woken.set()
        await asyncio.gather(task, *self._refusal_tasks, return_exceptions=True)
        self._task = None

    async def _loop(self) -> None:
        delay = timedelta(0)
        while not self._stopping.is_set():
            try:
                state = await self._load()
                delay = max(self.next_due(state, self._now()) - self._now(), timedelta(0))
            except Exception:
                self.stats.run_failures += 1
                logger.error(
                    "storage watch could not read its state; trying again in %s "
                    "(notifications.storage_watch.retry_seconds)",
                    self._retry,
                    exc_info=True,
                )
                delay = self._retry
            if delay > timedelta(0) and await self._sleep(delay):
                return
            if self._stopping.is_set():
                return
            if await self.run_once() is None:
                # Failed (logged and counted): try again after retry_seconds, never
                # waiting a whole day for the next measurement.
                if await self._sleep(self._retry):
                    return

    async def _sleep(self, delay: timedelta) -> bool:
        """Sleep up to ``delay``; ``True`` when stopping."""
        self._woken.clear()
        try:
            await asyncio.wait_for(self._woken.wait(), timeout=delay.total_seconds())
        except TimeoutError:
            pass
        return self._stopping.is_set()

    # -- the run ----------------------------------------------------------------

    async def _load(self) -> StorageWatchState:
        if self._state is None:
            self._state = await self._states.load(self._name)
        return self._state

    async def run_once(self) -> StorageWatchState | None:
        """Measure now and send what the measurement calls for.

        Returns the saved state, or ``None`` when the run failed (logged at error and
        counted in ``run_failures``).
        """
        async with self._lock:
            try:
                state = await self._run(self._now())
            except Exception:
                self.stats.run_failures += 1
                # The stored state is the truth: read it again next time.
                self._state = None
                logger.error(
                    "storage watch run failed; nothing was sent for this run. It is tried "
                    "again in %s (notifications.storage_watch.retry_seconds)",
                    self._retry,
                    exc_info=True,
                )
                return None
        self.stats.runs += 1
        return state

    async def _run(self, now: datetime) -> StorageWatchState:
        state = await self._load()
        stored = replace(state)  # as stored, before this run changes it
        used = await self._store.total_bytes()
        limit = self._quota.max_total_bytes
        state.last_run_at = now
        state.last_used_bytes = used
        state.last_quota_bytes = limit
        percent = used * 100.0 / limit
        if used >= limit:
            # A full store says more than the crossing: the error notice stands for
            # both, and the info notice waits for the next crossing.
            state.armed = False
            await self._full_notice(state, now, used=used, limit=limit, refused=None)
        elif percent >= self._threshold:
            if state.armed:
                await self._info_notice(state, stored, now, used=used, limit=limit, percent=percent)
        else:
            state.armed = True
            state.last_below_at = now
        await self._states.save(state)
        logger.info(
            "storage watch: presented files use %s of %s (%.1f %%)",
            format_bytes(used),
            format_bytes(limit),
            percent,
        )
        return state

    async def _info_notice(
        self,
        state: StorageWatchState,
        stored: StorageWatchState,
        now: datetime,
        *,
        used: int,
        limit: int,
        percent: float,
    ) -> None:
        draft = NotificationDraft(
            kind=NotificationKind.INFO,
            severity=NotificationSeverity.WARNING,
            title=f"Notification storage is {self._threshold:g} % full",
            body=(
                f"Documents kept for notifications and presented files use {format_bytes(used)} "
                f"of {format_bytes(limit)} ({percent:.1f} %). Nothing is deleted "
                "automatically: free space by deleting sessions with presented files, or "
                "raise presented_files.max_total_bytes."
            ),
            correlation_id=f"storage-watch-{self._name}",
        )
        # One key per crossing: the last run below the threshold names it. A retry of
        # this crossing (its save failed after the notice went out) finds the notice
        # already sent; a later crossing, always preceded by a run below, never does.
        # No run below yet (a new watch, or its table recreated): this run names it, and
        # is stored as the anchor before the notice goes out, so a retry on another day
        # makes the same key (LEX-3065 r3).
        # Only the anchor is stored then: the rest of this run (its time, its counts) is
        # saved after the notice, so a failed send still leaves the run to retry.
        if state.last_below_at is None:
            state.last_below_at = now
            await self._states.save(replace(stored, last_below_at=now))
        below = state.last_below_at.isoformat()
        sent = await self._send(draft, f"storage-watch:{self._name}:info:{below}")
        state.armed = False
        if not sent:
            # Sent by the run whose save failed: counted now, the notice is in the feed.
            logger.info("storage watch: the info notice for this crossing was already sent")
        state.crossings += 1
        state.info_notices += 1
        state.last_info_at = now

    async def _full_notice(
        self,
        state: StorageWatchState,
        now: datetime,
        *,
        used: int,
        limit: int,
        refused: PresentedFileQuotaError | None,
    ) -> bool:
        """Send today's error notice unless one went out today.

        "Full" only when it is: the measured store is at its quota. A file refused while
        there is still room (it did not fit in what is left) is told as that, with the
        room left; it shares the one error notice a day (LEX-3065 r2).
        """
        day: date = now.date()
        if state.last_full_day == day:
            return False
        stored = (
            f"Documents kept for notifications and presented files use {format_bytes(used)} "
            f"of {format_bytes(limit)} ({used * 100.0 / limit:.1f} %)."
        )
        advice = (
            "Nothing is deleted automatically: delete sessions with presented files, or "
            "raise presented_files.max_total_bytes."
        )
        if refused is None or used >= limit:
            # The daily run sends this only when used >= limit.
            what = (
                f"Forge refused to store a {format_bytes(refused.size)} file. "
                if refused is not None
                else ""
            )
            title = "Notification storage is full"
            body = (
                f"{what}{stored} New attachments and presented files are refused until "
                f"space is added. {advice}"
            )
        else:
            title = "Notification storage refused a file"
            body = (
                f"Forge refused to store a {format_bytes(refused.size)} file: only "
                f"{format_bytes(limit - used)} is left. {stored} Larger files are refused "
                f"until space is added. {advice}"
            )
        draft = NotificationDraft(
            kind=NotificationKind.ERROR,
            severity=NotificationSeverity.CRITICAL,
            title=title,
            body=body,
            correlation_id=f"storage-watch-{self._name}",
        )
        await self._send(draft, f"storage-watch:{self._name}:full:{day.isoformat()}")
        state.last_full_day = day
        state.error_notices += 1
        state.last_error_at = now
        return True

    # -- refusals -------------------------------------------------------------

    def report_refusal(self, error: PresentedFileQuotaError) -> None:
        """A file was refused with 507 (:meth:`PresentedFileQuota.on_refusal`).

        Called synchronously from the refusing path, maybe under the quota's lock:
        it only schedules the notice.
        """
        self.stats.refusals_seen += 1
        if self._stopping.is_set():
            return
        task = asyncio.get_running_loop().create_task(
            self._on_refusal(error), name="storage-watch-full"
        )
        self._refusal_tasks.add(task)
        task.add_done_callback(self._refusal_tasks.discard)

    async def _on_refusal(self, error: PresentedFileQuotaError) -> None:
        async with self._lock:
            try:
                state = await self._load()
                now = self._now()
                if state.last_full_day == now.date():
                    return
                if error.used >= error.limit:
                    # Really full: the error notice stands for the crossing too.
                    state.armed = False
                await self._full_notice(
                    state, now, used=error.used, limit=error.limit, refused=error
                )
                await self._states.save(state)
            except Exception:
                self.stats.full_notice_failures += 1
                self._state = None
                logger.error(
                    "storage watch could not send the storage-full notice for a refused "
                    "file (%s); the next refusal or daily run tries again",
                    error,
                    exc_info=True,
                )

    # -- health ---------------------------------------------------------------

    def health(self) -> dict[str, object]:
        state = self._state
        used = state.last_used_bytes if state else None
        limit = state.last_quota_bytes if state else None
        return {
            "enabled": True,
            "run_hour_utc": self._run_hour,
            "threshold_percent": self._threshold,
            "last_run_at": state.last_run_at.isoformat() if state and state.last_run_at else None,
            "used_bytes": used,
            "quota_bytes": limit,
            "percent": round(used * 100.0 / limit, 2) if used is not None and limit else None,
            "armed": state.armed if state else None,
            "info_notices": state.info_notices if state else 0,
            "error_notices": state.error_notices if state else 0,
            "last_full_day": (
                state.last_full_day.isoformat() if state and state.last_full_day else None
            ),
            **asdict(self.stats),
        }
