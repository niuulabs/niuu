"""Notification service — subscribes to EventBus and dispatches to channels.

Maps domain events (run state changes, saga completions, etc.) to
user-facing notifications and delivers them through configured channels
(Telegram, Slack, etc.) using the dynamic adapter pattern.

A workflow run's progress (``workflow.step.*``, ``workflow.gate.*`` and the run's end,
``workflow.campaign.completed/failed/canceled``) goes only to the owner's notification
subscriptions (``subscriptions``), which an owner adds for it; the owner's messaging
channels receive the notifications they always did.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from niuu.ports.channel_resolver import ChannelResolverPort, NotificationChannelUnavailableError
from niuu.ports.notification_channel import (
    Notification,
    NotificationChannel,
    NotificationUrgency,
)
from niuu.ports.notifications import NotificationDeliveryError
from ting.domain.workflow_progress import (
    ENDING_FAILED,
    NOTIFY_GATE_WAITING,
    NOTIFY_RUN_CANCELED,
    NOTIFY_RUN_COMPLETED,
    NOTIFY_RUN_FAILED,
    NOTIFY_STEP_CLOSED,
    NOTIFY_STEP_PICKED_UP,
    STEP_PROGRESS_EVENTS,
    WORKFLOW_PROGRESS_EVENTS,
)
from ting.domain.workflow_steps import NOTIFY_STEP_FLAGGED
from ting.ports.event_bus import EventBusPort, TingEvent

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Event → Notification mapping configuration
# ---------------------------------------------------------------------------

_STATUS_NOTIFICATION_MAP: dict[str, dict[str, Any]] = {
    "RUNNING": {
        "title": "Run started",
        "body_template": "Run {tracker_id} has started running.",
        "urgency": NotificationUrgency.LOW,
    },
    "REVIEW": {
        "title": "Run ready for review",
        "body_template": "Run {tracker_id} is ready for review.",
        "urgency": NotificationUrgency.HIGH,
    },
    "FAILED": {
        "title": "Run failed",
        "body_template": "Run {tracker_id} failed (retry #{retry_count}).",
        "urgency": NotificationUrgency.HIGH,
    },
    "MERGED": {
        "title": "Run merged",
        "body_template": "Run {tracker_id} has been merged.",
        "urgency": NotificationUrgency.LOW,
    },
}

#: How a stuck-step flag reads in a notification: "step X is {label} since ...".
_STEP_FLAG_LABELS = {
    "overdue": "overdue",
    "unclaimed": "unclaimed (no member took the offer up)",
    "unclosed": "unclosed (a turn ended without closing it)",
    "session_gone": "without its session",
    "unit_stopped": "waiting (the run's sessions are stopped)",
}

#: The fields every step progress event carries, in the order a notification lists them.
_STEP_PROGRESS_FIELDS = (
    "owner_id",
    "run_id",
    "run_slug",
    "run_name",
    "node_id",
    "activation_id",
    "attempt",
)

#: How a run's end reads in a notification, and how urgent it is.
_RUN_END = {
    NOTIFY_RUN_COMPLETED: ("Workflow run completed", "completed", NotificationUrgency.LOW),
    NOTIFY_RUN_FAILED: ("Workflow run failed", "failed", NotificationUrgency.HIGH),
    NOTIFY_RUN_CANCELED: ("Workflow run canceled", "was canceled", NotificationUrgency.LOW),
}

# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


@dataclass
class NotificationServiceStats:
    """What the notification loop did; reported by ``/api/v1/ting/health/detailed``."""

    delivered: int = 0
    failed_deliveries: int = 0
    failed_events: int = 0
    last_failure: str | None = None


class NotificationService:
    """Subscribes to EventBus events and dispatches notifications to channels.

    Runs as a background task alongside the main application. For each event,
    it resolves the owning user, builds a Notification, resolves that user's
    configured channels, and delivers.

    Failures are never swallowed: an owner's channel that cannot be resolved or
    a delivery that fails makes the event fail. The loop outlives one failed
    event (other owners' notifications keep flowing) but counts it in
    :attr:`stats`, keeps the last failure, and logs it with its traceback.
    """

    def __init__(
        self,
        event_bus: EventBusPort,
        channel_factory: ChannelResolverPort,
        *,
        public_origin: str = "http://localhost:8080",
        subscriptions: ChannelResolverPort | None = None,
    ) -> None:
        self._event_bus = event_bus
        self._channel_factory = channel_factory
        #: The owner's notification subscriptions (webhooks); None when there are none to read.
        self._subscriptions = subscriptions
        self._public_origin = public_origin
        self._running = False
        self._task: asyncio.Task[None] | None = None
        self._queue: asyncio.Queue[TingEvent] | None = None
        self.stats = NotificationServiceStats()

    @property
    def running(self) -> bool:
        return self._running

    async def start(self) -> None:
        """Start the notification background loop."""
        self._queue = self._event_bus.subscribe()
        self._running = True
        self._task = asyncio.create_task(self._run(), name="notification-service")
        logger.info("Notification service started")

    async def stop(self) -> None:
        """Gracefully stop the notification service."""
        self._running = False
        if self._queue is not None:
            self._event_bus.unsubscribe(self._queue)
            self._queue = None
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                _ = await self._task
            self._task = None
        logger.info("Notification service stopped")

    async def _run(self) -> None:
        """Main loop — consume events and dispatch notifications."""
        while self._running:
            try:
                if self._queue is None:
                    break
                event = await asyncio.wait_for(self._queue.get(), timeout=5.0)
                await self._handle_event(event)
            except TimeoutError:
                continue
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._record_failed_event(event, exc)

    def _record_failed_event(self, event: TingEvent, exc: Exception) -> None:
        self.stats.failed_events += 1
        # Delivery and resolution errors are written without secrets; anything
        # else is reported by type, its detail stays in the logged traceback.
        failures = exc.exceptions if isinstance(exc, ExceptionGroup) else (exc,)
        self.stats.last_failure = f"{event.event}: " + "; ".join(
            str(failure) if _is_secret_free(failure) else type(failure).__name__
            for failure in failures
        )
        logger.error("Notification for event %s failed", event.event, exc_info=exc)

    async def _handle_event(self, event: TingEvent) -> None:
        """Map an event to a notification and deliver it to every channel that wants it.

        Every channel is tried; the failures are then raised together.
        """
        notification = await self._map_event(event)
        if notification is None:
            return

        channels, failures = await self._channels_for(notification)
        for channel in channels:
            if not channel.should_notify(notification):
                continue
            try:
                await channel.send(notification)
            except Exception as exc:
                failures.append(exc)
                continue
            self.stats.delivered += 1
        if failures:
            self.stats.failed_deliveries += len(failures)
            raise ExceptionGroup(
                f"Delivering {notification.event_type} to {len(failures)} channel(s) failed",
                failures,
            )

    async def _channels_for(
        self, notification: Notification
    ) -> tuple[list[NotificationChannel], list[Exception]]:
        """The channels that may take ``notification``, and the resolvers that failed.

        A workflow run's progress goes to the owner's subscriptions only. A resolver that
        fails does not keep the notification from the other's channels; its failure is
        raised with the deliveries'.
        """
        resolvers: list[ChannelResolverPort] = []
        if notification.event_type not in WORKFLOW_PROGRESS_EVENTS:
            resolvers.append(self._channel_factory)
        if self._subscriptions is not None:
            resolvers.append(self._subscriptions)
        if len(resolvers) == 1:
            return await resolvers[0].for_owner(notification.owner_id), []
        channels: list[NotificationChannel] = []
        failures: list[Exception] = []
        for resolver in resolvers:
            try:
                channels.extend(await resolver.for_owner(notification.owner_id))
            except Exception as exc:
                failures.append(exc)
        return channels, failures

    async def _map_event(self, event: TingEvent) -> Notification | None:
        """Convert a TingEvent into a Notification, or None if unmapped."""
        if event.event == NOTIFY_STEP_FLAGGED:
            return self._map_workflow_step_flagged(event.data)
        if event.event in STEP_PROGRESS_EVENTS:
            return _map_step_progress(event)
        if event.event in _RUN_END:
            return _map_run_end(event)
        match event.event:
            case "run.state_changed":
                return self._map_run_state_changed(event)
            case "saga.pr_created":
                return self._map_saga_pr_created(event.data)
            case "phase.unlocked":
                return self._map_phase_unlocked(event.data)
            case "run.needs_approval":
                return self._map_run_needs_approval(event.data)
            case "run.feedback_requested":
                return self._map_run_feedback_requested(event.data)
            case _:
                return None
        return None

    def _map_run_state_changed(self, event: TingEvent) -> Notification | None:
        """Map a run.state_changed event to a notification."""
        data = event.data
        status = data.get("status", "")
        mapping = _STATUS_NOTIFICATION_MAP.get(status)
        if mapping is None:
            return None

        owner_id = event.owner_id or data.get("owner_id", "")
        if not owner_id:
            return None

        tracker_id = data.get("tracker_id", "") or data.get("run_id", "")
        url = data.get("url", "") or ""
        pr_url = data.get("pr_url", "") or ""
        pr_id = data.get("pr_id", "") or ""
        retry_count = data.get("retry_count", 0)

        body = mapping["body_template"].format(
            tracker_id=tracker_id,
            retry_count=retry_count,
        )

        if pr_url:
            body += f"\nPR: {pr_url}"
        if url:
            body += f"\nTicket: {url}"

        metadata: dict[str, str] = {}
        if tracker_id:
            metadata["tracker_id"] = tracker_id
        if url:
            metadata["url"] = url
        if pr_url:
            metadata["pr_url"] = pr_url
        if pr_id:
            metadata["pr_id"] = pr_id

        return Notification(
            title=mapping["title"],
            body=body,
            urgency=mapping["urgency"],
            owner_id=owner_id,
            event_type=f"run.{status.lower()}",
            metadata=metadata,
        )

    @staticmethod
    def _map_saga_pr_created(data: dict[str, Any]) -> Notification | None:
        """Map a saga.pr_created event."""
        owner_id = data.get("owner_id", "")
        if not owner_id:
            return None

        saga_name = data.get("saga_name", "")
        pr_url = data.get("pr_url", "")

        body = f'Saga "{saga_name}" complete — final PR ready.'
        if pr_url:
            body += f"\nPR: {pr_url}"

        metadata: dict[str, str] = {}
        if pr_url:
            metadata["pr_url"] = pr_url

        return Notification(
            title="Saga complete",
            body=body,
            urgency=NotificationUrgency.HIGH,
            owner_id=owner_id,
            event_type="saga.complete",
            metadata=metadata,
        )

    @staticmethod
    def _map_run_needs_approval(data: dict[str, Any]) -> Notification | None:
        """Map a run.needs_approval event to a notification."""
        owner_id = data.get("owner_id", "")
        if not owner_id:
            return None

        run_name = data.get("run_name", data.get("run_id", ""))
        saga_name = data.get("saga_name", "")

        body = f'Run "{run_name}" is waiting for your approval before it can start.'
        if saga_name:
            body += f'\nSaga: "{saga_name}"'

        return Notification(
            title="Run awaiting approval",
            body=body,
            urgency=NotificationUrgency.HIGH,
            owner_id=owner_id,
            event_type="run.needs_approval",
            metadata={
                "run_id": str(data.get("run_id", "")),
                "saga_id": str(data.get("saga_id", "")),
            },
        )

    @staticmethod
    def _map_phase_unlocked(data: dict[str, Any]) -> Notification | None:
        """Map a phase.unlocked event."""
        owner_id = data.get("owner_id", "")
        if not owner_id:
            logger.warning("phase.unlocked event missing owner_id, skipping notification")
            return None

        phase_number = data.get("phase_number", "?")
        queued_runs = data.get("queued_runs", 0)

        return Notification(
            title="Phase unlocked",
            body=f"Phase {phase_number} unlocked, {queued_runs} runs queued.",
            urgency=NotificationUrgency.MEDIUM,
            owner_id=owner_id,
            event_type="phase.unlocked",
        )

    def _map_workflow_step_flagged(self, data: dict[str, Any]) -> Notification | None:
        """Map a workflow.step_flagged event: an open step of a run is stuck."""
        owner_id = str(data.get("owner_id") or "").strip()
        if not owner_id:
            return None
        kind = str(data.get("kind") or "")
        label = _STEP_FLAG_LABELS.get(kind, kind)
        run = str(data.get("run_name") or data.get("run_slug") or data.get("run_id") or "")
        step = str(data.get("node_id") or "")
        member = str(data.get("member") or "")
        who = f"{step} ({member})" if member else step
        ui_url = _ui_url(str(data.get("ui_path") or ""), self._public_origin)

        lines = [
            f'Run "{run}": step {who} is {label} since {data.get("since", "")}.',
            str(data.get("detail") or ""),
            str(data.get("next") or ""),
        ]
        if ui_url:
            lines.append(f"Run: {ui_url}")
        body = "\n".join(line for line in lines if line)

        metadata = {
            "run_id": str(data.get("run_id") or ""),
            "run_slug": str(data.get("run_slug") or ""),
            "activation_id": str(data.get("activation_id") or ""),
            "node_id": step,
            "member": member,
            "flag": kind,
            "since": str(data.get("since") or ""),
        }
        if ui_url:
            metadata["ui_url"] = ui_url

        return Notification(
            title="Workflow step is stuck",
            body=body,
            urgency=NotificationUrgency.HIGH,
            owner_id=owner_id,
            event_type=NOTIFY_STEP_FLAGGED,
            metadata=metadata,
        )

    def _map_run_feedback_requested(self, data: dict[str, Any]) -> Notification | None:
        owner_id = str(data.get("owner_id") or "").strip()
        if not owner_id:
            return None
        run_name = str(data.get("run_name") or data.get("tracker_id") or data.get("run_id") or "")
        summary = str(data.get("summary") or "An agent needs your feedback.")
        reason = str(data.get("reason") or "").strip()
        ui_path = str(data.get("ui_path") or "").strip()
        ui_url = _ui_url(ui_path, self._public_origin)

        body = f'We need your feedback on "{run_name}".\n{summary}'
        if reason:
            body += f"\nReason: {reason}"
        if ui_url:
            body += f"\nTing: {ui_url}"

        metadata = {
            "run_id": str(data.get("run_id") or ""),
            "saga_id": str(data.get("saga_id") or ""),
            "ui_path": ui_path,
        }
        if ui_url:
            metadata["ui_url"] = ui_url

        return Notification(
            title="We need your feedback",
            body=body,
            urgency=NotificationUrgency.HIGH,
            owner_id=owner_id,
            event_type="run.feedback_requested",
            metadata=metadata,
        )


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _map_step_progress(event: TingEvent) -> Notification | None:
    """Map a step progress event of the engine: a pickup, a close, a gate."""
    data = event.data
    owner_id = _text(data.get("owner_id") or event.owner_id).strip()
    if not owner_id:
        return None
    metadata = {key: _text(value) for key, value in data.items()}
    metadata["owner_id"] = owner_id
    for key in _STEP_PROGRESS_FIELDS:
        metadata.setdefault(key, "")
    run = metadata["run_name"] or metadata["run_slug"] or metadata["run_id"]
    step = metadata["node_id"]
    who = f"{step} ({metadata['member']})" if metadata.get("member") else step
    urgency = NotificationUrgency.LOW
    if event.event == NOTIFY_STEP_PICKED_UP:
        title = "Workflow step picked up"
        body = f'Run "{run}": {metadata.get("member", "")} took up step {step}.'
    elif event.event == NOTIFY_STEP_CLOSED:
        ending = metadata.get("ending", "")
        verdict = metadata.get("verdict", "")
        failed = ending == ENDING_FAILED
        title = "Workflow step failed" if failed else "Workflow step closed"
        body = f'Run "{run}": step {who} closed ({f"verdict {verdict}" if verdict else ending}).'
        if failed:
            urgency = NotificationUrgency.HIGH
    elif event.event == NOTIFY_GATE_WAITING:
        title = "Workflow gate is waiting for you"
        body = f'Run "{run}": gate {step} is waiting for your decision.'
        urgency = NotificationUrgency.HIGH
    else:  # NOTIFY_GATE_RESOLVED
        title = "Workflow gate answered"
        decision = metadata.get("decision", "").replace("_", " ")
        body = f'Run "{run}": gate {step} was answered ({decision}).'
    return Notification(
        title=title,
        body=body,
        urgency=urgency,
        owner_id=owner_id,
        event_type=event.event,
        metadata=metadata,
    )


def _map_run_end(event: TingEvent) -> Notification | None:
    """Map a workflow run's (campaign's) end: completed, failed or canceled."""
    data = event.data
    owner_id = _text(event.owner_id or data.get("owner_id")).strip()
    if not owner_id:
        return None
    metadata = {
        "owner_id": owner_id,
        "run_id": _text(data.get("campaign_id")),
        "run_slug": _text(data.get("slug")),
        "run_name": _text(data.get("name")),
        "status": _text(data.get("status")),
        "error": _text(data.get("error")),
    }
    title, outcome, urgency = _RUN_END[event.event]
    run = metadata["run_name"] or metadata["run_slug"] or metadata["run_id"]
    body = f'Run "{run}" {outcome}.'
    if metadata["error"]:
        body += f"\nError: {metadata['error']}"
    return Notification(
        title=title,
        body=body,
        urgency=urgency,
        owner_id=owner_id,
        event_type=event.event,
        metadata=metadata,
    )


def _is_secret_free(exc: BaseException) -> bool:
    """Errors whose message is written to be shown: delivery and resolution failures."""
    return isinstance(exc, (NotificationDeliveryError, NotificationChannelUnavailableError))


def _ui_url(path: str, public_origin: str) -> str:
    normalized = path.strip()
    if not normalized:
        return ""
    if normalized.startswith(("http://", "https://")):
        return normalized

    origin = public_origin.strip().rstrip("/") or "http://localhost:8080"
    suffix = normalized if normalized.startswith("/") else f"/{normalized}"
    return f"{origin}{suffix}"
