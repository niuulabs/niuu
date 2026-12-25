"""The Guild push gateway: Apple pushes for every notification in the Guild.

One Forge node (the gateway) holds the APNs key and every registered device. It
reads the Guild's merged notification feed and, for each new notification on any
node:

1. **Ingest.** Reads each node's feed after its stored position and records every
   new notification as a pending alert, with the advanced positions, in one
   transaction. Live events (this node's own, and optionally the Guild's stream)
   only wake the loop early; the feed is the source of truth and is read at least
   every poll interval, so a missed event or a restart loses nothing. Nodes are
   read separately and at the same time: one that does not answer fails only its
   own read and is left alone for ``node_retry_seconds``, so it never holds up
   the pushes for the others.
2. **Alert.** Claims pending alerts with a lease and settles each: ``suppressed``
   by the alert policy (kind, severity, source, age, quiet hours, rate limit),
   ``skipped`` when the owner has no alert device, ``sent`` when APNs accepted it
   for a device, retried with backoff when APNs was unreachable or throttling,
   ``failed`` otherwise.
3. **Live Activity.** Sends every Live Activity token of the owner an ``update``
   with the owner's newest notifications across the Guild (labelled by org when
   they come from several) and the owner's unread count, or a push-to-start when
   the owner has no running activity (when enabled, at most once per interval).
4. **Widgets.** Reloads the owner's widgets, at most once per interval per token;
   a reload held back by the interval is sent when the interval ends.
5. **Background.** Sends the app a silent push through its alert token, with the
   same interval rule, so iOS can wake it to read every server it knows.
6. **StandBy slide show** (LEX-3052, ``live_activity.standby``). Runs one
   :class:`~volundr.domain.standby.SlideShow` per owner: every allowed session
   message becomes a slide, one priority-5 Live Activity update per slide
   (``dwell_seconds`` each), cycling the last slides and then holding; a heartbeat
   advances the stale date while nothing changes. With the show on, a new
   notification gets the immediate update only when it is an immediate kind (or not
   a slide); every other one rides the show. A slide's image is attached to the
   message's alert (``standby_thumbnail``) and shown only once that alert went out.

Apart from the feed, :meth:`PushGateway.ring` sends a resident's ``call.request`` to
its owner's VoIP tokens (``POST /push/call``); there is no rate cap on rings.

A token APNs reports as dead (410, ``BadDeviceToken``, ``Unregistered``,
``ExpiredToken``) is deleted.

The gateway reads the Guild's delivery view: every owner's and every org's
notifications, each read as its own owner reads it. Every alert it records carries
its org (``tenant_id``). A node that pushes alerts itself (the per-node channel) is
reported, and its alerts are held back so a phone never gets the same one twice.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import partial
from typing import Any
from uuid import UUID, uuid4

from niuu.domain.notifications import NotificationSeverity, SpeakPriority, severity_rank
from volundr.domain.models import DevicePlatform, DeviceToken, EventType
from volundr.domain.notifications import NotificationQuietHours, NotificationRateLimit
from volundr.domain.ports import EventBroadcaster, PushTokenRegistry
from volundr.domain.push import (
    APNS_ACCEPTED_STATUS,
    APNS_MAX_COLLAPSE_ID_BYTES,
    APNS_PRIORITY_IMMEDIATE,
    APNS_PRIORITY_POWER_SAVING,
    DELIVERY_ALERT,
    DELIVERY_AUTO,
    DELIVERY_PASSIVE,
    DELIVERY_SILENT,
    LIVE_ACTIVITY_MAX_ITEMS,
    LIVE_ACTIVITY_TITLE_CHARS,
    PRIVATE_ALERT_TITLE,
    ApnsPush,
    ApnsPushType,
    ApnsResult,
    CallRequest,
    EnvironmentAssumed,
    GuildNotification,
    GuildQuestionEvent,
    InterruptionLevel,
    LiveActivityEvent,
    PushTestKind,
    PushTokenKind,
    absolute_url,
    activity_deep_link,
    alert_payload,
    alert_thread_id,
    apns_topic,
    artifact_deep_link,
    background_payload,
    call_expiration,
    clip,
    document_summary,
    live_activity_content_state,
    live_activity_payload,
    operator_test_call_frame,
    private_alert_body,
    question_state_payload,
    shorten,
    token_fingerprint,
    voip_payload,
    widget_payload,
)
from volundr.domain.push_ports import (
    AgentDirectory,
    ApplePushClient,
    GuildFeed,
    GuildFeedError,
    GuildFeedPage,
    GuildNode,
    GuildNodeHasNoFeedError,
    PushDelivery,
    PushDeliveryRepository,
    PushDeliveryStatus,
)
from volundr.domain.standby import (
    STANDBY_PAYLOAD_MAX_BYTES,
    STANDBY_THUMBNAIL_PAYLOAD_KEY,
    AgentIdentity,
    SlideMessage,
    SlideShow,
    StandbyPolicy,
    build_slide,
    fit_slide,
    slide_message,
    standby_image_path,
    standby_link_expires,
    thumbnail_key,
)

logger = logging.getLogger(__name__)

NO_ALERT_DEVICE = "The owner has no alert device registered"
#: Where a node's question-event position is kept among the stored feed positions.
QUESTION_POSITION_PREFIX = "questions:"
ALERTS_DISABLED = "Alerts are switched off (push.gateway.alerts.enabled)"
ALREADY_READ = "Already read when the gateway picked it up"
#: LEX-3067 r2: read during its speak hold (the re-read before the decision says so).
READ_DURING_HOLD = "Read before its alert was decided"
SILENT_DELIVERY = "Sent with delivery=silent: in the feed only, no alert"

GONE_FROM_FEED = "No longer in its node's feed when its alert was decided"
#: LEX-3067: why a sounding alert went passive (``_Decision.passive_by``).
_PASSIVE_SPOKEN = "spoken"
_PASSIVE_STREAM = "stream"


class _Reread(StrEnum):
    """What reading a notification again for its spoken time found (LEX-3067)."""

    OK = "ok"
    GONE = "gone"
    FAILED = "failed"
    #: The node no longer has a notifications feed: it cannot report, decide now (r3).
    NO_REPORT = "no_report"


@dataclass(frozen=True)
class _SpokenRead:
    """One delivery's re-read (LEX-3067 r2): ``current`` is the node's item now (OK);
    ``error`` and ``retry_at`` say why and until when the node cannot be read (FAILED)."""

    outcome: _Reread
    current: GuildNotification | None = None
    error: str = ""
    retry_at: datetime | None = None


@dataclass(frozen=True)
class _Decision:
    """How one alert goes out (LEX-3067): ``level`` ``None`` is silent (rate limit)."""

    level: InterruptionLevel | None
    passive_by: str
    reason: str


#: Tokens pushed on every new notification, whatever its kind. The alert token is
#: among them for the silent background push.
_SURFACE_KINDS = (
    PushTokenKind.LIVE_ACTIVITY,
    PushTokenKind.LIVE_ACTIVITY_START,
    PushTokenKind.WIDGET,
    PushTokenKind.ALERT,
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class AlertSettings:
    """The gateway's alert rule and delivery limits (``push.gateway.alerts``)."""

    enabled: bool
    kinds: frozenset[str]
    min_severity: NotificationSeverity
    #: Empty means any source.
    sources: frozenset[str]
    attention_kinds: frozenset[str]
    low_priority_kinds: frozenset[str]
    body_chars: int
    expiration_seconds: int
    max_age_seconds: float
    rate_limit: NotificationRateLimit | None
    quiet_hours: NotificationQuietHours | None
    category: str
    sound: str
    deep_link_base: str
    session_subtitle: bool
    batch_size: int
    lease_seconds: float
    max_attempts: int
    backoff_base_seconds: float
    backoff_max_seconds: float
    #: LEX-3059: a notification with documents: its category and the app link a tap
    #: opens (``<base>/<id>/<primary index>``).
    artifact_category: str = "FORGE_ARTIFACT"
    artifact_deep_link_base: str = "lexichat://artifact"
    #: Kinds alerted only when they carry documents, passively under delivery auto.
    passive_document_kinds: frozenset[str] = frozenset({"info"})
    #: Ticket prefixes (``LEX``) whose key in a session name (``lex-3048-notify``)
    #: names the sender of an alert when no registered agent runs the session.
    ticket_prefixes: tuple[str, ...] = ("LEX",)
    #: LEX-3067 (design §8): what a passive alert weighs against ``rate_limit`` (an
    #: alert weighs 1). Over the limit an alert is downgraded to silent, not dropped.
    rate_passive_weight: float = 0.5
    #: At most ``max_count`` sounding alerts per sender-named stream in any
    #: ``window_seconds``; the extras go passive. ``None``: no stream cap.
    stream_cap: NotificationRateLimit | None = None
    #: How long an alert whose ``speak`` priority is ``now`` waits, from its creation,
    #: for the voice client's spoken report before it is decided. 0: no hold.
    speak_hold_seconds: float = 0.0

    def __post_init__(self) -> None:
        if not self.artifact_deep_link_base:
            raise ValueError("alerts artifact_deep_link_base must not be empty")
        if any(not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", p) for p in self.ticket_prefixes):
            raise ValueError("alerts ticket_prefixes must be letters and digits, e.g. LEX")
        if self.batch_size < 1 or self.max_attempts < 1 or self.body_chars < 1:
            raise ValueError("alerts batch_size, max_attempts and body_chars must be >= 1")
        if self.lease_seconds <= 0 or self.max_age_seconds <= 0:
            raise ValueError("alerts lease_seconds and max_age_seconds must be positive")
        if self.backoff_base_seconds > self.backoff_max_seconds:
            raise ValueError("alerts backoff_base_seconds must not exceed backoff_max_seconds")
        if not self.deep_link_base:
            raise ValueError("alerts deep_link_base must not be empty")
        if not 0 < self.rate_passive_weight <= 1:
            raise ValueError("alerts rate_passive_weight must be above 0 and at most 1")
        if not 0 <= self.speak_hold_seconds < self.max_age_seconds:
            raise ValueError(
                "alerts speak_hold_seconds must be >= 0 and below max_age_seconds, so a "
                "held alert is never decided after the stale cut-off"
            )


#: Kinds that still get the immediate Live Activity update while the show runs.
STANDBY_IMMEDIATE_KINDS: frozenset[str] = frozenset({"attention", "decision", "error"})


@dataclass(frozen=True)
class StandbySettings:
    """``push.gateway.live_activity.standby`` (LEX-3052)."""

    enabled: bool
    policy: StandbyPolicy
    discreet: bool = False
    images: bool = True
    dwell_seconds: float = 30.0
    cycle_slides: int = 12
    priority: int = APNS_PRIORITY_POWER_SAVING
    heartbeat_seconds: float = 600.0
    stale_seconds: int = 1200
    resume_title: str = "StandBy slideshow resumed"
    #: LEX-3052 r2: a signed thumbnail link rides an alert only with at least this
    #: many seconds of life left, so the phone can still fetch it after APNs' latency.
    thumbnail_link_margin_seconds: float = 120.0
    immediate_kinds: frozenset[str] = STANDBY_IMMEDIATE_KINDS

    def __post_init__(self) -> None:
        if self.dwell_seconds <= 0 or self.heartbeat_seconds <= 0 or self.stale_seconds < 1:
            raise ValueError(
                "standby dwell_seconds and heartbeat_seconds must be positive, stale_seconds >= 1"
            )
        if self.cycle_slides < 1:
            raise ValueError("standby cycle_slides must be at least 1")
        if self.thumbnail_link_margin_seconds <= 0:
            raise ValueError("standby thumbnail_link_margin_seconds must be positive")

    @classmethod
    def off(cls) -> StandbySettings:
        return cls(
            enabled=False,
            policy=StandbyPolicy(
                projects=frozenset(),
                kinds=frozenset(),
                sources=frozenset(),
                exclude_words=frozenset(),
                exclude_session_patterns=(),
                exclude_agents=frozenset(),
            ),
        )


@dataclass(frozen=True)
class LiveActivitySettings:
    """``push.gateway.live_activity``."""

    enabled: bool
    priority: int
    stale_seconds: int
    start_enabled: bool
    start_min_interval_seconds: float
    relevance_score: float
    standby: StandbySettings = field(default_factory=StandbySettings.off)


@dataclass(frozen=True)
class WidgetSettings:
    """``push.gateway.widgets``."""

    enabled: bool
    priority: int
    min_interval_seconds: float


@dataclass(frozen=True)
class BackgroundSettings:
    """``push.gateway.background``."""

    enabled: bool
    priority: int
    min_interval_seconds: float
    #: LEX-1932: a silent push for every question state change.
    questions: bool = True


@dataclass(frozen=True)
class CallSettings:
    """Rings: a resident's call request as a VoIP push (``push.gateway.calls``)."""

    enabled: bool = True
    ring_seconds: int = 60

    def __post_init__(self) -> None:
        if self.ring_seconds < 1:
            raise ValueError("calls ring_seconds must be >= 1")


@dataclass(frozen=True)
class PushGatewaySettings:
    """Everything the gateway loop needs, from ``push.apns`` and ``push.gateway``."""

    bundle_id: str
    #: This node's id in the Guild registry, which must mark it as the push gateway.
    instance_id: str
    poll_interval_seconds: float
    stream_enabled: bool
    stream_retry_seconds: float
    page_size: int
    feed_page_size: int
    catch_up_items: int
    discovery_interval_seconds: float
    node_retry_seconds: float
    feedless_recheck_seconds: float
    retention_seconds: float
    public_api_url: str
    origin_label: str
    alerts: AlertSettings
    live_activity: LiveActivitySettings
    widgets: WidgetSettings
    background: BackgroundSettings
    calls: CallSettings = field(default_factory=CallSettings)

    def __post_init__(self) -> None:
        if not self.bundle_id:
            raise ValueError("The push gateway needs the app's bundle id (push.apns.bundle_id)")
        if not self.instance_id:
            raise ValueError(
                "The push gateway needs this node's Guild instance id (guild.instance_id): "
                "the Guild registry names its push gateway by it"
            )
        if self.page_size < 1 or self.feed_page_size < LIVE_ACTIVITY_MAX_ITEMS:
            raise ValueError(
                f"page_size must be >= 1 and feed_page_size >= {LIVE_ACTIVITY_MAX_ITEMS}"
            )
        if self.poll_interval_seconds <= 0 or self.stream_retry_seconds <= 0:
            raise ValueError("poll_interval_seconds and stream_retry_seconds must be positive")
        if self.catch_up_items < 0 or self.node_retry_seconds < 0:
            raise ValueError("catch_up_items and node_retry_seconds must not be negative")


@dataclass
class PushGatewayStats:
    """Counters since start, for the status route and the logs."""

    ticks: int = 0
    ingested: int = 0
    alerts_sent: int = 0
    alerts_suppressed: int = 0
    alerts_skipped: int = 0
    alerts_failed: int = 0
    alerts_retried: int = 0
    live_activity_updates: int = 0
    live_activity_starts: int = 0
    widget_reloads: int = 0
    background_wakes: int = 0
    #: Rings APNs accepted for at least one VoIP token, and rings it took for none (or
    #: that found no token).
    calls_rung: int = 0
    calls_undelivered: int = 0
    #: LEX-1932: question state pushes APNs accepted, and changes held for a retry.
    question_pushes: int = 0
    question_retries: int = 0
    tokens_pruned: int = 0
    apns_rejections: int = 0
    stale_settles: int = 0
    node_failures: int = 0
    feedless_rechecks: int = 0
    loop_errors: int = 0
    stream_reconnects: int = 0
    #: Alerts held back because their node pushes alerts itself.
    alerts_left_to_node: int = 0
    #: APNs answers per environment of the token: {"production": {"accepted": n, ...}}.
    apns_by_environment: dict[str, dict[str, int]] = field(default_factory=dict)
    #: Registrations stored as production without saying so: no environment, or an
    #: unknown one. Each is also logged as a warning.
    registrations_environment_missing: int = 0
    registrations_environment_unknown: int = 0
    #: LEX-3052 StandBy: slides put up (APNs accepted for a device), heartbeats, full
    #: cycles, holds, slides with an image, image messages sent as text (thumbnail not
    #: notified yet), trims (Markdown cut to fit), notifications filtered out, unshown
    #: messages that fell out of the last slides, and thumbnails attached to alerts.
    standby_slides: int = 0
    standby_heartbeats: int = 0
    standby_cycles: int = 0
    standby_holds: int = 0
    standby_media_slides: int = 0
    standby_text_fallbacks: int = 0
    standby_trims: int = 0
    standby_hidden: int = 0
    standby_superseded: int = 0
    standby_thumbnails_attached: int = 0
    #: LEX-3052 r1: show pushes APNs asked to retry, and those given up on.
    standby_retries: int = 0
    standby_push_failures: int = 0
    #: LEX-3052 r2: queued or shown slides taken out because their session may no
    #: longer show (its agent became excluded), and thumbnail links left off an alert
    #: for too little life left.
    standby_withdrawn: int = 0
    #: LEX-3059: alerts sent passive, held back as delivery=silent, sent private, and
    #: superseding notifications whose earlier one the gateway never recorded (pruned,
    #: or read before it ran), which therefore keep their own collapse id.
    alerts_passive: int = 0
    alerts_silent: int = 0
    alerts_private: int = 0
    supersedes_unmatched: int = 0
    #: LEX-3059 r2: alerts left unsent because a newer one of their chain was recorded,
    #: and new-shape alerts sent passive inside quiet hours instead of held back.
    alerts_superseded: int = 0
    alerts_quiet_passive: int = 0
    #: LEX-3067 (design §8): alerts downgraded to silent by the rate limit, sent
    #: passive by the stream cap, sent passive because a voice client spoke them,
    #: alerts held for a spoken report, holds that ended with no report, and spoken
    #: re-reads that failed (the alert was retried).
    alerts_rate_silent: int = 0
    alerts_stream_passive: int = 0
    alerts_spoken_passive: int = 0
    speak_holds: int = 0
    speak_holds_timed_out: int = 0
    speak_reread_failures: int = 0
    standby_links_too_old: int = 0
    last_tick_at: datetime | None = None
    last_error: str = ""


@dataclass(frozen=True)
class PushTestResult:
    """APNs' answer for one token of a test push. The token is never shown whole."""

    kind: str
    environment: str
    token_suffix: str
    accepted: bool
    detail: str
    apns_id: str = ""


#: How much of a token a test result shows, enough to tell two devices apart.
_TOKEN_SUFFIX_CHARS = 8


@dataclass(frozen=True)
class CallRingDevice:
    """APNs' answer for one VoIP token: its fingerprint, never the token."""

    fingerprint: str
    status: int | None
    reason: str


@dataclass(frozen=True)
class CallRingResult:
    """What a ring did: ``sent`` when APNs accepted it for at least one token."""

    sent: bool
    tokens: int
    results: tuple[CallRingDevice, ...] = ()


@dataclass
class _Tick:
    """One tick's lazily read newest pages: one per owner refreshed, and one over every
    owner (``None``) when the StandBy shows are restored."""

    load: Callable[[str | None], Awaitable[GuildFeedPage | None]]
    pages: dict[str | None, GuildFeedPage | None] = field(default_factory=dict)
    retry_owners: set[str] = field(default_factory=set)
    #: Tokens whose throttled push APNs could not take in this tick.
    undelivered: set[UUID] = field(default_factory=set)

    async def newest(self, owner_id: str | None) -> GuildFeedPage | None:
        """The owner's merged newest page (every owner's for ``None``), or ``None`` while
        no node answers."""
        if owner_id not in self.pages:
            self.pages[owner_id] = await self.load(owner_id)
        return self.pages[owner_id]


class PushGateway:
    """Reads the Guild feed and pushes to the owners' Apple devices."""

    def __init__(
        self,
        feed: GuildFeed,
        devices: PushTokenRegistry,
        deliveries: PushDeliveryRepository,
        apns: ApplePushClient,
        settings: PushGatewaySettings,
        *,
        local_events: EventBroadcaster | None = None,
        agents: AgentDirectory | None = None,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._feed = feed
        self._agents = agents
        prefixes = settings.alerts.ticket_prefixes
        #: LEX-3059: a ticket key in a session name (``lex-3048-x`` → ``LEX-3048``).
        self._ticket_pattern = (
            re.compile(
                r"(?<![A-Za-z0-9])("
                + "|".join(re.escape(prefix) for prefix in prefixes)
                + r")-(\d+)(?![0-9])",
                re.IGNORECASE,
            )
            if prefixes
            else None
        )
        self._local_events = local_events
        self._devices = devices
        self._deliveries = deliveries
        self._apns = apns
        self._settings = settings
        self._clock = clock
        self.stats = PushGatewayStats()
        self._positions: dict[str, int] | None = None
        #: LEX-1932: per node, the last question change pushed, and why a node's
        #: changes could not be read.
        self._question_positions: dict[str, int] = {}
        self._question_errors: dict[str, str] = {}
        #: Devices that already took a change held back for a retry: not sent again.
        self._question_delivered: dict[tuple[str, int], set[UUID]] = {}
        #: The Guild's Forge nodes as its registry last listed them.
        self._nodes: list[str] = []
        #: Why the registry does not name this node as the Guild's push gateway.
        self._registry_problem = ""
        #: Nodes that push alerts themselves (their last read said so).
        self._self_pushing: set[str] = set()
        #: Nodes that did not answer: their last error, and when to try them again.
        self._node_errors: dict[str, str] = {}
        self._feedless: dict[str, str] = {}
        self._node_retry_at: dict[str, datetime] = {}
        self._discover = True
        self._last_discovery: datetime | None = None
        self._last_prune: datetime | None = None
        self._retry_owners: set[str] = set()
        self._wake = asyncio.Event()
        self._stopping = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._stream_task: asyncio.Task[None] | None = None
        self._local_task: asyncio.Task[None] | None = None
        #: LEX-3052: each owner's show, the notifications whose StandBy thumbnail went
        #: out on an alert, owners owed the immediate Live Activity update, and each
        #: owner's last accepted Live Activity push (for the heartbeat).
        self._shows: dict[str, SlideShow] = {}
        self._media_sent: set[str] = set()
        self._live_owed: set[str] = set()
        #: LEX-3059 r2: owners whose pending surface refresh comes only from
        #: delivery=silent items: it may update a running Live Activity, never start one.
        self._silent_only: set[str] = set()
        self._last_live_push: dict[str, datetime] = {}
        #: LEX-3052 r1: a show that could not push (no device, no node answering, or
        #: APNs asked for a retry) waits until this time instead of spinning the loop;
        #: ``_show_retry`` holds the push it owes (True: a slide not yet counted) and
        #: ``_show_attempts`` the failed attempts in a row.
        self._show_wait_until: dict[str, datetime] = {}
        self._show_retry: dict[str, bool] = {}
        self._show_attempts: dict[str, int] = {}
        #: Shows are rebuilt after a start from each node's newest messages, once per
        #: node, as each node first answers (LEX-3052 r1/r2).
        self._restored_nodes: set[str] = set()
        #: Ticks that failed in a row: the loop backs off (LEX-3052 r2).
        self._failed_ticks = 0
        #: LEX-3067: when each speak hold of this process ends, so the loop wakes then
        #: instead of at the next poll (a restart falls back to the poll interval).
        self._hold_ends: set[datetime] = set()
        #: LEX-3067 r2: the (node, id) of each alert this process held for a spoken
        #: report, with when it was held, so a hold that ends unspoken is counted once,
        #: and only a real one. A key whose delivery another worker settled is pruned
        #: once it is past hold + max_age (r3): by then its alert is settled or stale.
        self._held_keys: dict[tuple[str, str], datetime] = {}
        #: LEX-3067 r3: deliveries of different nodes run side by side; their decision,
        #: send and settle run one at a time, since the rate limit and the stream cap
        #: count the sent rows.
        self._decide_lock = asyncio.Lock()

    # -- Lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stopping.clear()
        self._task = asyncio.create_task(self._loop(), name="push-gateway")
        if self._settings.stream_enabled:
            self._stream_task = asyncio.create_task(self._listen(), name="push-gateway-stream")
        if self._local_events is not None:
            self._local_task = asyncio.create_task(
                self._listen_locally(self._local_events), name="push-gateway-local-events"
            )
        logger.info(
            "Push gateway started: alerts=%s live_activity=%s widgets=%s",
            self._settings.alerts.enabled,
            self._settings.live_activity.enabled,
            self._settings.widgets.enabled,
        )

    async def stop(self) -> None:
        self._stopping.set()
        self._wake.set()
        for task in (self._local_task, self._stream_task, self._task):
            if task is None:
                continue
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self._task = self._stream_task = self._local_task = None
        await self._feed.close()
        await self._apns.close()

    def wake(self) -> None:
        """Run a tick now instead of waiting for the poll interval."""
        self._wake.set()

    async def _loop(self) -> None:
        while not self._stopping.is_set():
            # Cleared before the tick, so an event arriving mid-tick runs another one.
            self._wake.clear()
            try:
                await self.run_once()
                self._failed_ticks = 0
            except asyncio.CancelledError:
                raise
            except GuildFeedError as exc:
                self._failed_ticks += 1
                self.stats.loop_errors += 1
                if str(exc) != self.stats.last_error:
                    # Said once when it starts, not on every poll while it lasts.
                    logger.warning("Push gateway could not read the Guild: %s", exc)
                self.stats.last_error = str(exc)
            except Exception as exc:
                self._failed_ticks += 1
                self.stats.loop_errors += 1
                self.stats.last_error = type(exc).__name__
                logger.exception("Push gateway tick failed")
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=self._wait_seconds())

    def _wait_seconds(self) -> float:
        """Until the next tick: the poll interval, or sooner when a slide's dwell, a
        heartbeat or a show's retry comes first (LEX-3052).

        A show that cannot push waits (``_show_wait_until``), so a due time is never
        left in the past: the wait is 0 only when a show is due now and can run.

        After a failed tick (the Guild, the database) no show deadline counts: the
        loop backs off by the alerts' backoff, doubling per failure in a row, up to
        the poll interval, the wait before the show existed (LEX-3052 r2).
        """
        wait = self._settings.poll_interval_seconds
        if self._failed_ticks:
            return min(wait, self._backoff(self._failed_ticks))
        now = self._clock()
        self._hold_ends = {end for end in self._hold_ends if end > now}
        for due in [*self._show_due_times(now), *self._hold_ends]:
            wait = min(wait, max(0.0, (due - now).total_seconds()))
        return wait

    async def _listen(self) -> None:
        """Wake the loop on every live notification event; reconnect when lost."""
        while not self._stopping.is_set():
            try:
                async for instance_id in self._feed.notification_events():
                    self.note_event(instance_id)
            except asyncio.CancelledError:
                raise
            except GuildFeedError as exc:
                logger.warning("Push gateway event stream lost: %s", exc)
            except Exception:
                logger.exception("Push gateway event stream failed")
            self.stats.stream_reconnects += 1
            with suppress(TimeoutError):
                await asyncio.wait_for(
                    self._stopping.wait(), timeout=self._settings.stream_retry_seconds
                )

    async def _listen_locally(self, events: EventBroadcaster) -> None:
        """Wake the loop when this node itself records a notification (no network)."""
        async for event in events.subscribe():
            if event.type is EventType.SESSION_NOTIFICATION:
                self._wake.set()

    def note_event(self, instance_id: str) -> None:
        """A notification was recorded on ``instance_id``: read the feed now."""
        if self._positions is not None and instance_id not in self._positions:
            # A node the gateway is not reading yet: find it before reading.
            self._discover = True
        self._wake.set()

    # -- One tick ----------------------------------------------------------

    async def run_once(self) -> int:
        """Ingest, alert and refresh the surfaces once; returns how many were new."""
        now = self._clock()
        positions = await self._positions_for_tick(now)
        fresh = await self._ingest(positions, now)
        await self._deliver_alerts()
        await self._push_question_changes(now)
        tick = _Tick(load=self._newest_page)
        self._note_silent_owners(fresh)
        # An owner leaves the set only once refreshed: if this tick fails part-way
        # (the feed, the database), the next one still owes them their surfaces.
        self._retry_owners |= {notification.owner_id for notification in fresh}
        if self._standby.enabled:
            await self._restore_shows(tick, fresh, now)
            self._offer_slides(fresh, now)
            await self._run_shows(tick)
        for owner_id in sorted(self._retry_owners):
            await self._refresh_surfaces(owner_id, tick)
            self._retry_owners.discard(owner_id)
        await self._send_owed_pushes(tick)
        self._retry_owners |= tick.retry_owners
        await self._prune(now)
        self._prune_held_keys(now)
        self.stats.ticks += 1
        self.stats.ingested += len(fresh)
        self.stats.last_tick_at = now
        self.stats.last_error = ""
        return len(fresh)

    # -- Reading the Guild, node by node -----------------------------------

    def _readable(self, nodes: list[str], now: datetime) -> list[str]:
        """``nodes`` minus those that failed lately and are not due for a retry."""
        return [
            node
            for node in nodes
            if node not in self._node_retry_at or self._node_retry_at[node] <= now
        ]

    async def _read_nodes(
        self,
        nodes: list[str],
        read: Callable[[str], Awaitable[GuildFeedPage]],
        now: datetime,
    ) -> dict[str, GuildFeedPage]:
        """Read several nodes at once; a node that fails is set aside, not fatal."""
        results = await asyncio.gather(*(read(node) for node in nodes), return_exceptions=True)
        pages: dict[str, GuildFeedPage] = {}
        for node, result in zip(nodes, results, strict=True):
            if isinstance(result, GuildFeedError):
                self._node_failed(node, result, now)
                continue
            if isinstance(result, BaseException):
                raise result
            self._node_answered(node)
            self._note_self_pushing(node, result.node_pushes_alerts)
            pages[node] = result
        return pages

    def _note_self_pushing(self, node: str, pushes: bool) -> None:
        if not pushes:
            if node in self._self_pushing:
                self._self_pushing.discard(node)
                logger.info("Guild node %s no longer pushes its own alerts", node)
            return
        if node in self._self_pushing:
            return
        self._self_pushing.add(node)
        logger.error(
            "Guild node %s pushes alerts itself (push.enabled with a push adapter there): the "
            "gateway leaves that node's alerts to it so no phone gets one twice. Switch push "
            "off on that node (push.enabled: false) to have the gateway alert for it",
            node,
        )

    def _node_failed(self, node: str, error: GuildFeedError, now: datetime) -> None:
        text = str(error)
        if isinstance(error, GuildNodeHasNoFeedError):
            # Not an outage: the node has nothing to push until it gets the feed.
            wait = self._settings.feedless_recheck_seconds
            self._node_retry_at[node] = now + timedelta(seconds=wait)
            self.stats.feedless_rechecks += 1
            self._node_errors.pop(node, None)
            if node not in self._feedless:
                logger.info("Push gateway skips Guild node %s: %s", node, text)
            self._feedless[node] = text
            return
        self._feedless.pop(node, None)
        self._node_retry_at[node] = now + timedelta(seconds=self._settings.node_retry_seconds)
        self.stats.node_failures += 1
        if self._node_errors.get(node) == text:
            return  # Logged when it started; say it once, not on every retry.
        self._node_errors[node] = text
        logger.warning("Push gateway cannot read Guild node %s: %s", node, text)

    def _node_answered(self, node: str) -> None:
        self._node_retry_at.pop(node, None)
        self._feedless.pop(node, None)
        if self._node_errors.pop(node, None) is not None:
            logger.info("Push gateway reads Guild node %s again", node)

    async def _newest_page(self, owner_id: str | None) -> GuildFeedPage | None:
        """The owner's newest notifications, merged from every node that answers, with
        the owner's unread count summed over them; every owner's for ``None``.

        ``None`` while no node answers: there is nothing to show yet.
        """
        now = self._clock()
        positions = self._positions or {}
        nodes = self._readable([node for node in self._nodes if node in positions], now)
        limit = self._settings.feed_page_size
        pages = await self._read_nodes(
            nodes, lambda node: self._feed.newest(node, limit=limit, owner_id=owner_id), now
        )
        if not pages:
            return None
        merged = sorted(
            (item for page in pages.values() for item in page.items),
            key=_recorded_order,
            reverse=True,
        )
        unread: Counter[str] = Counter()
        for page in pages.values():
            unread.update(page.owner_unread_counts)
        return GuildFeedPage(
            items=merged[:limit],
            owner_unread_counts=dict(unread) if owner_id is None else {owner_id: unread[owner_id]},
            nodes=frozenset(pages),
        )

    async def _positions_for_tick(self, now: datetime) -> dict[str, int]:
        if self._positions is None:
            stored = await self._deliveries.load_positions()
            self._positions = {
                key: value
                for key, value in stored.items()
                if not key.startswith(QUESTION_POSITION_PREFIX)
            }
            self._question_positions = {
                key.removeprefix(QUESTION_POSITION_PREFIX): value
                for key, value in stored.items()
                if key.startswith(QUESTION_POSITION_PREFIX)
            }
        if self._discovery_due(self._positions, now):
            await self._discover_nodes(self._positions, now)
        return self._positions

    def _discovery_due(self, positions: dict[str, int], now: datetime) -> bool:
        interval = self._settings.discovery_interval_seconds
        last = self._last_discovery
        if self._discover or last is None or (now - last).total_seconds() >= interval:
            return True
        # A listed node that did not answer when it was found is tried again as
        # soon as its retry time comes, not only at the next interval.
        waiting = [node for node in self._nodes if node not in positions]
        return bool(self._readable(waiting, now))

    async def _discover_nodes(self, positions: dict[str, int], now: datetime) -> None:
        """List the Guild's nodes and start reading those without a position.

        A new node starts ``catch_up_items`` before its head, so a notification
        recorded just before the node was found is still pushed; older ones are
        never replayed, and the alert policy's age limit holds back stale ones.
        A node whose feed restarted (its head is behind the stored position, as
        after its database was recreated) is read from its head again. A node that
        does not answer is tried again at the next discovery.
        """
        listed = await self._feed.nodes()
        self._nodes = [node.id for node in listed]
        self._check_registry(listed)
        heads = await self._read_nodes(
            self._readable(self._nodes, now), lambda node: self._feed.newest(node, limit=1), now
        )
        found = {
            node: max(0, page.position - self._settings.catch_up_items)
            for node, page in heads.items()
            if node not in positions
        }
        rewound = {
            node: page.position
            for node, page in heads.items()
            if node in positions and page.position < positions[node]
        }
        if found or rewound:
            await self._deliveries.save_positions({**found, **rewound})
            positions.update(found)
            positions.update(rewound)
        if found:
            logger.info("Push gateway now reads %d more Guild node(s)", len(found))
        if rewound:
            logger.warning(
                "Push gateway restarts %d Guild node(s) whose feed went back: %s",
                len(rewound),
                ", ".join(sorted(rewound)),
            )
        self._discover = False
        self._last_discovery = now

    def _check_registry(self, nodes: list[GuildNode]) -> None:
        """The registry must mark this node, and only it, as the Guild's push gateway:
        the Guild sends Live Activity and widget tokens to the node it marks."""
        own = self._settings.instance_id
        marked = sorted(node.id for node in nodes if node.push_gateway)
        if marked == [own]:
            if self._registry_problem:
                logger.info("The Guild registry now marks this node as its push gateway")
            self._registry_problem = ""
            return
        problem = (
            f"The Guild registry marks {', '.join(marked) or 'no node'} as its push gateway, "
            f"not only this node ({own}): set config.push_gateway: true on this node's "
            "registry entry (and on no other), or the Guild cannot route Live Activity and "
            "widget tokens here"
        )
        if problem != self._registry_problem:
            logger.error("%s", problem)
        self._registry_problem = problem

    async def _ingest(self, positions: dict[str, int], now: datetime) -> list[GuildNotification]:
        fresh: list[GuildNotification] = []
        limit = self._settings.page_size
        nodes = self._readable([node for node in self._nodes if node in positions], now)
        while nodes and not self._stopping.is_set():
            pages = await self._read_nodes(
                nodes, lambda node: self._feed.after(node, positions[node], limit=limit), now
            )
            items = sorted(
                (item for page in pages.values() for item in page.items), key=_recorded_order
            )
            advanced = {
                node: page.position
                for node, page in pages.items()
                if page.position != positions[node]
            }
            if not items and not advanced:
                break
            items = await self._with_collapse_ids(items)
            holds = self._speak_holds(items, now)
            recorded = await self._deliveries.record(items, advanced, due_at=holds)
            for item in recorded:
                end = holds.get((item.instance_id, item.id))
                if end is not None:
                    self.stats.speak_holds += 1
                    self._hold_ends.add(end)
                    self._held_keys[(item.instance_id, item.id)] = now
            fresh.extend(recorded)
            positions.update(advanced)
            # A full page may have more behind it: read those nodes again.
            nodes = [node for node, page in pages.items() if len(page.items) >= limit]
        return fresh

    def _speak_holds(
        self, items: list[GuildNotification], now: datetime
    ) -> dict[tuple[str, str], datetime]:
        """When each alert held for a spoken report is due (LEX-3067, design §8).

        Only a notification whose ``speak`` priority is ``now`` and that is not spoken
        yet is held: until ``speak_hold_seconds`` after its creation, and not at all
        once that has passed. The creation time is the node's clock: one running
        ahead of the gateway's (or none sent) counts from now, so the hold never
        lasts longer than ``speak_hold_seconds`` (r2). Since the hold is shorter than
        ``max_age_seconds``, it never outlives the stale cut-off. A notification
        without ``speak`` is never held, nor one from a node whose feed does not
        report ``spoken_at`` (an older Forge, or rich notifications off there: no
        report could ever come).
        """
        hold = self._settings.alerts.speak_hold_seconds
        if hold <= 0:
            return {}
        holds: dict[tuple[str, str], datetime] = {}
        for item in items:
            if item.speak_priority != SpeakPriority.NOW.value or item.spoken_at is not None:
                continue
            if not item.reports_spoken:
                continue
            start = min(item.created_at or now, now)
            end = start + timedelta(seconds=hold)
            if end > now:
                holds[(item.instance_id, item.id)] = end
        return holds

    async def _with_collapse_ids(self, items: list[GuildNotification]) -> list[GuildNotification]:
        """``items`` (in recorded order) with the ``apns-collapse-id`` each alert uses.

        A question's alerts share its ref (LEX-1932). A notification that
        ``supersedes`` a correlation id reuses the collapse id of the newest earlier
        notification of the same owner, node and stream with that correlation id
        (LEX-3059, the same scope Forge supersedes in), so on the device the newer
        alert replaces the older one, along a whole chain. Every other alert collapses
        under its own id, as before.
        """
        chosen: dict[tuple[str, str, str | None, str], str] = {}
        out: list[GuildNotification] = []
        for item in items:
            collapse_id = item.question_ref or item.id
            if item.supersedes and not item.question_ref:
                key = (item.owner_id, item.instance_id, item.stream, item.supersedes)
                earlier = chosen.get(key) or await self._deliveries.collapse_id_of(*key)
                if earlier is None:
                    self.stats.supersedes_unmatched += 1
                    logger.info(
                        "Notification %s supersedes %r, which the gateway never recorded in "
                        "stream %r: its alert replaces nothing",
                        item.id,
                        item.supersedes,
                        item.stream,
                    )
                collapse_id = earlier or collapse_id
            if item.correlation_id:
                key = (item.owner_id, item.instance_id, item.stream, item.correlation_id)
                chosen[key] = collapse_id
            out.append(replace(item, apns_collapse_id=collapse_id))
        return out

    # -- Alerts ------------------------------------------------------------

    async def _deliver_alerts(self) -> None:
        alerts = self._settings.alerts
        while not self._stopping.is_set():
            batch = await self._deliveries.claim_due(
                limit=alerts.batch_size, lease_seconds=alerts.lease_seconds
            )
            await self._deliver_batch(batch)
            if len(batch) < alerts.batch_size:
                return

    async def _deliver_batch(self, batch: list[PushDelivery]) -> None:
        """Deliver ``batch``: alerts that need no re-read at once, the others per node.

        An alert whose spoken time is read again (:meth:`_needs_reread`) is read right
        before its own decision (LEX-3067 r3): each node's are taken in order, read
        then decided and sent, then the next, so a report that arrives while an
        earlier alert is sent still counts. Nodes run side by side, beside the alerts
        that need no read, so a slow node delays only its own alerts, by one read
        each. The decisions themselves run one at a time (``_decide_lock``).
        """
        ready: list[PushDelivery] = []
        by_node: dict[str, list[PushDelivery]] = {}
        for delivery in batch:
            if self._needs_reread(delivery):
                by_node.setdefault(delivery.notification.instance_id, []).append(delivery)
                continue
            ready.append(delivery)
        async with asyncio.TaskGroup() as group:
            group.create_task(self._deliver_in_order(ready, reread=False))
            for deliveries in by_node.values():
                group.create_task(self._deliver_in_order(deliveries, reread=True))

    async def _deliver_in_order(self, deliveries: list[PushDelivery], *, reread: bool) -> None:
        for delivery in deliveries:
            read = partial(self._reread_one, delivery) if reread else None
            await self._deliver_alert(delivery, read)

    async def _deliver_alert(
        self,
        delivery: PushDelivery,
        read: Callable[[], Awaitable[_SpokenRead]] | None,
    ) -> None:
        """Settle, retry or send one alert. ``read`` re-reads its spoken time from its
        node, only once the policy has not held it back (never for a stale one)."""
        alerts, notification = self._settings.alerts, delivery.notification
        now = self._clock()
        if delivery.attempts > alerts.max_attempts:
            await self._settle(
                delivery,
                PushDeliveryStatus.FAILED,
                f"Gave up after {delivery.attempts - 1} attempts",
            )
            return
        newer = await self._newer_in_chain(delivery)
        if newer is not None:
            # LEX-3059 r2: a retry must not re-send stale content over the alert that
            # replaced it (they share the collapse id).
            self.stats.alerts_superseded += 1
            await self._settle(
                delivery,
                PushDeliveryStatus.SUPPRESSED,
                f"Superseded by notification {newer} before its alert went out",
            )
            return
        reason = self._hold_back_reason(notification, now)
        if reason:
            await self._settle(delivery, PushDeliveryStatus.SUPPRESSED, reason)
            return
        devices = await self._ios_devices(notification.owner_id, (PushTokenKind.ALERT,))
        if not devices:
            await self._settle(delivery, PushDeliveryStatus.SKIPPED, NO_ALERT_DEVICE)
            return
        if read is not None:
            reread = await read()
            if reread.outcome is _Reread.FAILED:
                await self._retry_reread(delivery, reread)
                return
            if reread.outcome is _Reread.GONE:
                await self._settle(delivery, PushDeliveryStatus.SUPPRESSED, GONE_FROM_FEED)
                return
            current = reread.current
            if current is not None and current.read:
                # Read during the hold: the policy above saw the state at ingest (r2).
                await self._settle(delivery, PushDeliveryStatus.SUPPRESSED, READ_DURING_HOLD)
                return
            if current is not None and current.spoken_at is None:
                if self._held_keys.pop(_delivery_key(delivery), None) is not None:
                    self.stats.speak_holds_timed_out += 1
            if current is not None:
                notification = replace(notification, spoken_at=current.spoken_at)
        async with self._decide_lock:
            await self._decide_and_send(delivery, notification, devices)

    async def _decide_and_send(
        self,
        delivery: PushDelivery,
        notification: GuildNotification,
        devices: list[DeviceToken],
    ) -> None:
        alerts, now = self._settings.alerts, self._clock()
        decision = await self._decide(notification, now)
        if decision.level is None:
            self.stats.alerts_rate_silent += 1
            await self._settle(delivery, PushDeliveryStatus.SUPPRESSED, decision.reason)
            return
        level = decision.level
        thumbnail = None if notification.private else self._standby_thumbnail(notification)
        results = [
            await self._send(
                device, self._alert_push(notification, device, now, thumbnail, level=level)
            )
            for device in devices
        ]
        accepted = sum(1 for result in results if result.accepted)
        if accepted and thumbnail is not None:
            # LEX-3052: the phone has (or is storing) it; a slide may now show it.
            self._media_sent.add(notification.id)
            self.stats.standby_thumbnails_attached += 1
        if accepted:
            if level is InterruptionLevel.PASSIVE:
                self.stats.alerts_passive += 1
            if self._quiet_passive(notification, now):
                self.stats.alerts_quiet_passive += 1
            if decision.passive_by == _PASSIVE_SPOKEN:
                self.stats.alerts_spoken_passive += 1
            elif decision.passive_by == _PASSIVE_STREAM:
                self.stats.alerts_stream_passive += 1
            if notification.private:
                self.stats.alerts_private += 1
            passive = " (passive)" if level is InterruptionLevel.PASSIVE else ""
            why = f": {decision.reason}" if decision.reason else ""
            await self._settle(
                delivery,
                PushDeliveryStatus.SENT,
                f"APNs accepted {accepted} of {len(results)} devices{passive}{why}",
                level=level,
            )
            return
        detail = "APNs: " + "; ".join(sorted({result.describe() for result in results}))
        if any(result.retryable for result in results) and delivery.attempts < alerts.max_attempts:
            waits = [r.retry_after for r in results if r.retry_after is not None]
            delay = max([self._backoff(delivery.attempts), *waits])
            if await self._deliveries.retry(
                delivery, detail=detail, retry_at=now + timedelta(seconds=delay)
            ):
                self.stats.alerts_retried += 1
                return
            self.stats.stale_settles += 1
            return
        await self._settle(delivery, PushDeliveryStatus.FAILED, detail)

    # -- Question state (LEX-1932) -------------------------------------------

    async def _push_question_changes(self, now: datetime) -> None:
        """Tell every iOS device of the owner that a question changed state."""
        background = self._settings.background
        if not (background.enabled and background.questions):
            return
        nodes = self._readable(
            [node for node in self._nodes if node in (self._positions or {})], now
        )
        for node in nodes:
            if self._stopping.is_set():
                return
            try:
                await self._push_node_questions(node)
            except GuildNodeHasNoFeedError as exc:
                self._question_unreadable(node, str(exc), logging.INFO)
            except GuildFeedError as exc:
                self._question_unreadable(node, str(exc), logging.WARNING)
            else:
                self._question_errors.pop(node, None)

    def _question_unreadable(self, node: str, error: str, level: int) -> None:
        if self._question_errors.get(node) != error:
            # Said once when it starts, not on every tick while it lasts.
            logger.log(level, "Push gateway cannot read question changes of %s: %s", node, error)
        self._question_errors[node] = error

    async def _push_node_questions(self, node: str) -> None:
        limit = self._settings.page_size
        position = self._question_positions.get(node)
        if position is None:
            # First read of this node: earlier changes are history; start at its head.
            page = await self._feed.question_events(node, 0, limit=1)
            await self._save_question_position(node, page.head)
            return
        while not self._stopping.is_set():
            page = await self._feed.question_events(node, position, limit=limit)
            if page.head < position:
                logger.warning(
                    "Question changes of %s went back from %d to %d (a new database?): "
                    "continuing from its head",
                    node,
                    position,
                    page.head,
                )
                await self._save_question_position(node, page.head)
                return
            for event in page.items:
                if not await self._push_question_event(event):
                    # APNs could not take it now: this change and the later ones wait.
                    self.stats.question_retries += 1
                    await self._save_question_position(node, position)
                    return
                position = event.seq
            await self._save_question_position(node, position)
            if len(page.items) < limit:
                return

    async def _save_question_position(self, node: str, position: int) -> None:
        if self._question_positions.get(node) == position:
            return
        await self._deliveries.save_positions({QUESTION_POSITION_PREFIX + node: position})
        self._question_positions[node] = position

    async def _push_question_event(self, event: GuildQuestionEvent) -> bool:
        """Push one change to the owner's iOS devices; ``False`` when it must be retried.

        A retry goes only to the devices that did not take it yet.
        """
        key = (event.instance_id, event.seq)
        delivered = self._question_delivered.setdefault(key, set())
        retry = False
        for device in await self._ios_devices(event.owner_id, (PushTokenKind.ALERT,)):
            if device.id in delivered:
                continue
            result = await self._send(device, self._question_push(device, event))
            if result.accepted:
                self.stats.question_pushes += 1
                delivered.add(device.id)
            elif result.retryable:
                retry = True
        if not retry:
            del self._question_delivered[key]
        return not retry

    def _question_push(self, device: DeviceToken, event: GuildQuestionEvent) -> ApnsPush:
        return ApnsPush(
            token=device.token,
            environment=device.environment,
            topic=self._topic(device, ApnsPushType.BACKGROUND),
            push_type=ApnsPushType.BACKGROUND,
            priority=self._settings.background.priority,
            payload=question_state_payload(event),
        )

    def _backoff(self, attempts: int) -> float:
        alerts = self._settings.alerts
        return min(alerts.backoff_max_seconds, alerts.backoff_base_seconds * 2 ** (attempts - 1))

    def _hold_back_reason(self, notification: GuildNotification, now: datetime) -> str | None:
        """Why the alert policy does not alert for ``notification``, else ``None``."""
        alerts = self._settings.alerts
        if not alerts.enabled:
            return ALERTS_DISABLED
        if notification.delivery == DELIVERY_SILENT:
            self.stats.alerts_silent += 1
            return SILENT_DELIVERY
        # An explicit passive or alert from the sender passes the kind filter (r2);
        # auto keeps it, except a document of a passive-document kind.
        explicit = notification.delivery in (DELIVERY_ALERT, DELIVERY_PASSIVE)
        if not (notification.kind in alerts.kinds or explicit or self._document_kind(notification)):
            return f"Kind {notification.kind!r} is not alerted (push.gateway.alerts.kinds)"
        if severity_rank(notification.severity) < severity_rank(alerts.min_severity):
            return f"Below the alert severity {alerts.min_severity.value!r}"
        if alerts.sources and notification.source not in alerts.sources:
            return f"Source {notification.source!r} is not alerted (push.gateway.alerts.sources)"
        if notification.instance_id in self._self_pushing:
            self.stats.alerts_left_to_node += 1
            return (
                f"Node {notification.instance_id} pushes its own alerts (push.enabled there); "
                "switch it off there to have the gateway alert"
            )
        if notification.read:
            return ALREADY_READ
        created_at = notification.created_at
        if created_at is not None and (now - created_at).total_seconds() > alerts.max_age_seconds:
            return f"Older than {alerts.max_age_seconds:g}s when the gateway picked it up"
        quiet = alerts.quiet_hours
        if (
            quiet is not None
            and not self._new_shape(notification)
            and quiet.holds_back(_severity(notification), now)
        ):
            return (
                f"Quiet hours {quiet.start}-{quiet.end} {quiet.timezone} "
                f"(only {quiet.allow_min_severity.value} and above are alerted)"
            )
        return None

    def _document_kind(self, notification: GuildNotification) -> bool:
        """A kind alerted only for documents, carrying a ready one (design §8: ``info``)."""
        return notification.primary_attachment is not None and (
            notification.kind in self._settings.alerts.passive_document_kinds
        )

    @staticmethod
    def _new_shape(notification: GuildNotification) -> bool:
        """Sent with an explicit ``delivery`` or with attachments (LEX-3059 r2): quiet
        hours make it passive instead of holding it back."""
        return notification.delivery != DELIVERY_AUTO or bool(notification.attachments)

    def _quiet_passive(self, notification: GuildNotification, now: datetime) -> bool:
        """A new-shape alert that quiet hours would hold back: it goes passive."""
        quiet = self._settings.alerts.quiet_hours
        return (
            quiet is not None
            and self._new_shape(notification)
            and quiet.holds_back(_severity(notification), now)
        )

    async def _newer_in_chain(self, delivery: PushDelivery) -> str | None:
        """A later recorded notification that superseded into this one's collapse id."""
        notification = delivery.notification
        if not notification.correlation_id or not notification.apns_collapse_id:
            return None  # Only a notification with a correlation id can be superseded.
        return await self._deliveries.newer_in_chain(delivery)

    def _alert_level(
        self, notification: GuildNotification, now: datetime
    ) -> InterruptionLevel | None:
        """How the alert interrupts (LEX-3059, design §8); ``None``: no alert at all.

        ``passive`` lands quietly, ``silent`` stays in the feed, ``alert`` keeps the
        kind's rule (time-sensitive for the attention kinds, else active), and ``auto``
        does too, except a document of a passive-document kind, which is passive.
        Inside quiet hours a new-shape alert they would hold back is passive (r2).
        """
        alerts = self._settings.alerts
        if notification.delivery == DELIVERY_SILENT:
            return None
        if notification.delivery == DELIVERY_PASSIVE or self._quiet_passive(notification, now):
            return InterruptionLevel.PASSIVE
        if notification.delivery != DELIVERY_ALERT and self._document_kind(notification):
            return InterruptionLevel.PASSIVE
        if notification.kind in alerts.attention_kinds:
            return InterruptionLevel.TIME_SENSITIVE
        return InterruptionLevel.ACTIVE

    def _needs_reread(self, delivery: PushDelivery) -> bool:
        """Whether the alert is read again for its spoken time before it is decided.

        A notification with ``speak`` that was not spoken when the gateway read it,
        from a node that reports ``spoken_at``: the voice client reports after the
        gateway ingested it (above all after a speak hold).
        """
        notification = delivery.notification
        return (
            notification.speak_priority is not None
            and notification.spoken_at is None
            and notification.reports_spoken
            and delivery.attempts <= self._settings.alerts.max_attempts
        )

    async def _reread_one(self, delivery: PushDelivery) -> _SpokenRead:
        """Read the alert's notification again from its node (LEX-3067).

        A node already set aside is not read: the alert waits for its retry time,
        never decided without knowing. The first failure sets the node aside with the
        same per-node retry time as ingest (``node_retry_seconds``), so its other
        alerts are not read one by one. A node that no longer has a notifications
        feed cannot report a spoken time: ``NO_REPORT``, decided at once (r3), and
        not set aside for the feedless recheck. ``GONE``: the feed no longer has it.
        """
        notification, now = delivery.notification, self._clock()
        node = notification.instance_id
        if node in self._feedless:
            return _SpokenRead(_Reread.NO_REPORT)
        if not self._readable([node], now):
            error = self._node_errors.get(node) or "not answering"
            return _SpokenRead(_Reread.FAILED, error=error, retry_at=self._node_retry_at[node])
        try:
            page = await self._feed.after(node, notification.seq - 1, limit=1)
        except GuildNodeHasNoFeedError:
            return _SpokenRead(_Reread.NO_REPORT)
        except GuildFeedError as exc:
            self.stats.speak_reread_failures += 1
            self._node_failed(node, exc, now)
            return _SpokenRead(_Reread.FAILED, error=str(exc), retry_at=self._node_retry_at[node])
        self._node_answered(node)
        current = next((item for item in page.items if item.id == notification.id), None)
        if current is None:
            return _SpokenRead(_Reread.GONE)
        return _SpokenRead(_Reread.OK, current)

    async def _retry_reread(self, delivery: PushDelivery, reread: _SpokenRead) -> None:
        """Put the alert back: its node could not say whether it was spoken."""
        detail = f"Could not read whether it was spoken: {reread.error}"
        logger.warning("Push alert for notification %s: %s", delivery.notification.id, detail)
        retry_at = self._clock() + timedelta(seconds=self._backoff(delivery.attempts))
        if reread.retry_at is not None:
            retry_at = max(retry_at, reread.retry_at)
        if await self._deliveries.retry(delivery, detail=detail, retry_at=retry_at):
            self.stats.alerts_retried += 1
            return
        self.stats.stale_settles += 1
        self._held_keys.pop(_delivery_key(delivery), None)

    async def _decide(self, notification: GuildNotification, now: datetime) -> _Decision:
        """How the alert goes out (LEX-3067, design §8), after the hold-back policy.

        1. The notification's own level (:meth:`_alert_level`: delivery, kind, quiet
           hours).
        2. A sounding alert goes passive when a voice client already spoke it (no
           double ding), else when its sender-named stream already sounded
           ``stream_cap.max_count`` times in ``stream_cap.window_seconds`` (critical
           severity is not capped; a notification without a named stream neither).
        3. Rate limit: the owner's sent alerts in the window, a passive one weighing
           ``rate_passive_weight``; when this one would take them over
           ``rate_limit.max_count`` it is downgraded to silent (level ``None``): it
           stays in the feed and the list, and the surfaces still refresh.
        """
        alerts = self._settings.alerts
        level = self._alert_level(notification, now)
        if level is None:
            raise ValueError(f"Notification {notification.id} is delivered silently: no alert")
        passive_by, reason = "", ""
        if level is not InterruptionLevel.PASSIVE:
            if notification.spoken_at is not None:
                passive_by = _PASSIVE_SPOKEN
                reason = f"spoken at {notification.spoken_at.isoformat()}"
            elif alerts.stream_cap is not None and await self._stream_capped(notification, now):
                cap = alerts.stream_cap
                passive_by = _PASSIVE_STREAM
                reason = (
                    f"stream {notification.explicit_stream!r} already sounded "
                    f"{cap.max_count} in {cap.window_seconds}s (push.gateway.alerts.stream_cap)"
                )
            if passive_by:
                level = InterruptionLevel.PASSIVE
        limit = alerts.rate_limit
        if limit is None:
            return _Decision(level, passive_by, reason)
        since = now - timedelta(seconds=limit.window_seconds)
        weight = alerts.rate_passive_weight
        used = await self._deliveries.rate_usage_since(
            notification.owner_id, since, passive_weight=weight
        )
        cost = weight if level is InterruptionLevel.PASSIVE else 1.0
        if used + cost > limit.max_count:
            return _Decision(
                None,
                "",
                f"Downgraded to silent by the rate limit: {used:g} of {limit.max_count} alerts "
                f"in {limit.window_seconds}s used, this one weighs {cost:g} (a passive one "
                f"{weight:g}; push.gateway.alerts.rate_limit). It stays in the feed.",
            )
        return _Decision(level, passive_by, reason)

    async def _stream_capped(self, notification: GuildNotification, now: datetime) -> bool:
        cap = self._settings.alerts.stream_cap
        stream = notification.explicit_stream
        if cap is None or stream is None:
            return False
        if _severity(notification) is NotificationSeverity.CRITICAL:
            return False
        since = now - timedelta(seconds=cap.window_seconds)
        sounded = await self._deliveries.sounding_in_stream_since(
            notification.owner_id, stream, since
        )
        return sounded >= cap.max_count

    def sender_name(self, notification: GuildNotification) -> str | None:
        """Who an alert says it is from (LEX-3059): the registered agent's first alias,
        else a ticket key in the session name (``LEX-3048``, ``alerts.ticket_prefixes``),
        else the session name."""
        agent = self._agent(notification)
        if agent is not None:
            return agent.aliases[0] if agent.aliases else agent.display_name
        session_name = notification.session_name
        if not session_name:
            return None
        ticket = self._ticket_pattern.search(session_name) if self._ticket_pattern else None
        if ticket is not None:
            return f"{ticket.group(1).upper()}-{ticket.group(2)}"
        return session_name

    def _private_sender(self, notification: GuildNotification) -> str:
        """The name in a private alert's line: the sender, else this server."""
        return self.sender_name(notification) or self._settings.origin_label or "Forge"

    def _alert_push(
        self,
        notification: GuildNotification,
        device: DeviceToken,
        now: datetime,
        thumbnail: dict[str, str] | None = None,
        *,
        level: InterruptionLevel | None = None,
    ) -> ApnsPush:
        """The alert push; ``level`` is the gateway's decision (LEX-3067), else the
        notification's own level (:meth:`_alert_level`)."""
        alerts = self._settings.alerts
        attention = notification.kind in alerts.attention_kinds
        if level is None:
            level = self._alert_level(notification, now)
        if level is None:
            raise ValueError(f"Notification {notification.id} is delivered silently: no alert")
        passive = level is InterruptionLevel.PASSIVE
        priority = (
            APNS_PRIORITY_POWER_SAVING
            if passive or notification.kind in alerts.low_priority_kinds
            else APNS_PRIORITY_IMMEDIATE
        )
        private = notification.private
        sender = self.sender_name(notification)
        shows_sender = alerts.session_subtitle and not private
        subtitle = sender if shows_sender and sender and sender not in notification.title else None
        title, body = notification.title, shorten(notification.body, alerts.body_chars)
        if private:
            # Design §5.3: the lock screen never shows what it is; the tap still opens it.
            title, body = (
                PRIVATE_ALERT_TITLE,
                private_alert_body(notification, self._private_sender(notification)),
            )
        primary = notification.primary_attachment
        if primary is not None:
            # A question or an attention kind keeps today's category, so the phone
            # keeps its actions (Answer by voice, Open session); the link still opens
            # the document, and the app reads its notification from it (r2).
            needs_actions = bool(notification.question_ref) or attention
            category = alerts.category if needs_actions else alerts.artifact_category
            deep_link = artifact_deep_link(
                alerts.artifact_deep_link_base,
                notification.id,
                primary.index,
                instance_id=notification.instance_id,
                session_id=notification.session_id,
            )
        else:
            category = alerts.category
            deep_link = activity_deep_link(
                alerts.deep_link_base,
                notification.id,
                instance_id=notification.instance_id,
                session_id=notification.session_id,
                turn_id=notification.turn_id,
            )
        base = self._settings.public_api_url
        payload = alert_payload(
            title=title,
            body=body,
            subtitle=subtitle,
            deep_link=deep_link,
            interruption_level=level,
            category=category,
            sound="" if passive else alerts.sound,
            notification=notification,
            attention=attention,
            image_url=None if private else absolute_url(base, notification.image_url),
            image_thumbnail_url=(
                None if private else absolute_url(base, notification.image_thumbnail_url)
            ),
            thread_id=alert_thread_id(notification),
        )
        summary = document_summary(notification)
        if summary is not None:
            payload["art"] = summary
            if primary is not None and primary.thumb:
                payload["aps"]["mutable-content"] = 1
        if private:
            # The service extension fetches the real title once the phone is unlocked.
            payload["aps"]["mutable-content"] = 1
            payload["private"] = True
        if thumbnail is not None:
            # LEX-3052: the notification service stores it in the app group under key.
            payload["aps"]["mutable-content"] = 1
            payload[STANDBY_THUMBNAIL_PAYLOAD_KEY] = thumbnail
        # LEX-1932: a question's alerts (ask, remind, replace, resolve) share its ref, so
        # each replaces the last one in place and the app removes it by that identifier.
        # LEX-3059: a superseding notification reuses the one it replaces (set on ingest).
        collapse_id = notification.apns_collapse_id or notification.question_ref or notification.id
        if len(collapse_id.encode("utf-8")) > APNS_MAX_COLLAPSE_ID_BYTES:
            logger.error(
                "Alert for %s goes without apns-collapse-id: %r is over APNs' %d bytes "
                "(shorten host_identity.host on node %s)",
                notification.id,
                collapse_id,
                APNS_MAX_COLLAPSE_ID_BYTES,
                notification.instance_id,
            )
        return ApnsPush(
            token=device.token,
            environment=device.environment,
            topic=self._topic(device, ApnsPushType.ALERT),
            push_type=ApnsPushType.ALERT,
            priority=priority,
            payload=payload,
            collapse_id=(
                collapse_id
                if len(collapse_id.encode("utf-8")) <= APNS_MAX_COLLAPSE_ID_BYTES
                else None
            ),
            expiration=int(now.timestamp()) + alerts.expiration_seconds,
        )

    async def _settle(
        self,
        delivery: PushDelivery,
        status: PushDeliveryStatus,
        detail: str,
        *,
        level: InterruptionLevel | None = None,
    ) -> None:
        self._held_keys.pop(_delivery_key(delivery), None)
        if not await self._deliveries.settle(delivery, status, detail, level=level):
            self.stats.stale_settles += 1
            return
        match status:
            case PushDeliveryStatus.SENT:
                self.stats.alerts_sent += 1
            case PushDeliveryStatus.SUPPRESSED:
                self.stats.alerts_suppressed += 1
            case PushDeliveryStatus.SKIPPED:
                self.stats.alerts_skipped += 1
            case PushDeliveryStatus.FAILED:
                self.stats.alerts_failed += 1
                logger.warning(
                    "Push alert for notification %s failed: %s", delivery.notification.id, detail
                )

    # -- Live Activity and widgets -------------------------------------------

    def _note_silent_owners(self, fresh: list[GuildNotification]) -> None:
        """Mark the owners whose new items this tick are all ``delivery=silent`` (and
        who owed no refresh already): their Live Activity is never push-started."""
        owners: dict[str, bool] = {}
        for notification in fresh:
            silent = notification.delivery == DELIVERY_SILENT
            owners[notification.owner_id] = owners.get(notification.owner_id, True) and silent
        for owner_id, only_silent in owners.items():
            if only_silent and owner_id not in self._retry_owners:
                self._silent_only.add(owner_id)
            elif not only_silent:
                self._silent_only.discard(owner_id)

    async def _refresh_surfaces(self, owner_id: str, tick: _Tick) -> None:
        devices = await self._ios_devices(owner_id, _SURFACE_KINDS)
        if not devices:
            self._live_owed.discard(owner_id)
            return
        by_kind: dict[PushTokenKind, list[DeviceToken]] = {kind: [] for kind in _SURFACE_KINDS}
        for device in devices:
            by_kind[device.kind].append(device)
        live = by_kind[PushTokenKind.LIVE_ACTIVITY]
        starts = by_kind[PushTokenKind.LIVE_ACTIVITY_START]
        # With the show on, only an owed immediate update goes out here; the rest
        # ride the show's next slide (LEX-3052). One the show already tried and must
        # retry is left to it, after its backoff (LEX-3052 r2).
        wanted = not self._standby.enabled or (
            owner_id in self._live_owed and not self._show_retrying(owner_id)
        )
        if not (live or starts):
            self._live_owed.discard(owner_id)  # No activity to update: nothing is owed.
        if self._settings.live_activity.enabled and (live or starts) and wanted:
            may_start = owner_id not in self._silent_only
            if await self._refresh_live_activity(owner_id, live, starts, tick, may_start=may_start):
                tick.retry_owners.add(owner_id)
            else:
                self._live_owed.discard(owner_id)
                self._silent_only.discard(owner_id)
        for kind in (PushTokenKind.WIDGET, PushTokenKind.ALERT):
            enabled, interval = self._throttle(kind)
            if not enabled:
                continue
            for device in by_kind[kind]:
                if await self._devices.claim_push(device.id, min_interval_seconds=interval):
                    await self._send_throttled(device, tick)

    async def _refresh_live_activity(
        self,
        owner_id: str,
        live: list[DeviceToken],
        starts: list[DeviceToken],
        tick: _Tick,
        *,
        priority: int | None = None,
        resume: bool = False,
        new_slide: bool = False,
        may_start: bool = True,
    ) -> bool:
        """Update (or start) the owner's Live Activity; True when a retry is owed.

        ``priority`` overrides ``live_activity.priority`` (the show's slides); a
        ``resume`` start carries the show's quiet resume alert instead of the newest
        item's title. ``may_start`` False (a show heartbeat) never starts a dismissed
        activity, and neither does a resume with no slide to show (LEX-3052 r2).
        """
        settings = self._settings.live_activity
        page = await tick.newest(owner_id)
        if page is None:
            return True  # No node answers right now: the update stays owed.
        now = self._clock()
        items = self._owner_items(owner_id, page)
        # The alert a push-to-start would carry: the slide is fitted to that payload
        # too, since it is the larger one (LEX-3052 r1).
        if resume or not items:
            alert_title = self._standby.resume_title
            alert_body = self._settings.origin_label
        else:
            alert_title = clip(items[0].title, LIVE_ACTIVITY_TITLE_CHARS)
            alert_body = items[0].session_name or self._settings.origin_label
        can_start = may_start and bool(starts) and settings.start_enabled
        start_alert = (alert_title, alert_body) if can_start else None
        slide = self._current_slide(
            owner_id, page, items, now, new_slide=new_slide, start_alert=start_alert
        )
        if not items and slide is None:
            return False
        if resume and slide is None:
            can_start = False  # Nothing to show: a dismissed activity stays dismissed.
        state = self._content_state(owner_id, items, page, now, slide=slide)
        retry = False
        running = 0
        for device in live:
            result = await self._send(
                device,
                self._live_activity_push(
                    device, LiveActivityEvent.UPDATE, state, now, priority=priority
                ),
            )
            if result.accepted:
                self.stats.live_activity_updates += 1
                self._last_live_push[owner_id] = now
                self._show_delivered(owner_id)
            retry = retry or (not result.accepted and result.retryable)
            running += 0 if result.token_is_dead else 1
        if running or not can_start:
            return retry
        # No activity is running for this owner: start one where the app allowed it.
        for device in starts:
            claimed = await self._devices.claim_push(
                device.id, min_interval_seconds=settings.start_min_interval_seconds
            )
            if not claimed:
                continue
            result = await self._send(
                device,
                self._live_activity_push(
                    device,
                    LiveActivityEvent.START,
                    state,
                    now,
                    alert_title=alert_title,
                    alert_body=alert_body,
                    priority=priority,
                ),
            )
            if result.accepted:
                self.stats.live_activity_starts += 1
                self._last_live_push[owner_id] = now
                self._show_delivered(owner_id)
                continue
            if result.retryable:
                await self._devices.release_push(device.id)
                retry = True
        return retry

    def _owner_items(self, owner_id: str, page: GuildFeedPage) -> list[GuildNotification]:
        """The owner's newest items as the Lock Screen may show them: a private one
        (LEX-3059) says only who sent it, never its title or body."""
        items = [item for item in page.items if item.owner_id == owner_id]
        return [
            replace(
                item,
                title=private_alert_body(item, self._private_sender(item)),
                body="",
            )
            if item.private
            else item
            for item in items[:LIVE_ACTIVITY_MAX_ITEMS]
        ]

    def _content_state(
        self,
        owner_id: str,
        items: list[GuildNotification],
        page: GuildFeedPage,
        now: datetime,
        *,
        slide: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        state = live_activity_content_state(
            items,
            unread_count=page.owner_unread_counts.get(owner_id, 0),
            updated_at=now,
            origin=self._settings.origin_label or None,
        )
        if slide is not None:
            state["slide"] = slide
        return state

    def _live_activity_push(
        self,
        device: DeviceToken,
        event: LiveActivityEvent,
        state: dict[str, Any],
        now: datetime,
        *,
        alert_title: str = "",
        alert_body: str = "",
        priority: int | None = None,
    ) -> ApnsPush:
        settings = self._settings.live_activity
        timestamp = int(now.timestamp())
        return ApnsPush(
            token=device.token,
            environment=device.environment,
            topic=self._topic(device, ApnsPushType.LIVE_ACTIVITY),
            push_type=ApnsPushType.LIVE_ACTIVITY,
            priority=settings.priority if priority is None else priority,
            payload=live_activity_payload(
                event,
                state,
                timestamp=timestamp,
                stale_date=timestamp + self._stale_seconds(device.owner_id),
                relevance_score=settings.relevance_score,
                alert_title=alert_title,
                alert_body=alert_body,
            ),
        )

    def _throttle(self, kind: PushTokenKind) -> tuple[bool, float]:
        """Whether the throttled push of ``kind`` tokens is on, and its interval:
        the widget reload for widget tokens, the background push for alert tokens."""
        if kind is PushTokenKind.WIDGET:
            return self._settings.widgets.enabled, self._settings.widgets.min_interval_seconds
        background = self._settings.background
        return background.enabled, background.min_interval_seconds

    def _widget_push(self, device: DeviceToken) -> ApnsPush:
        return ApnsPush(
            token=device.token,
            environment=device.environment,
            topic=self._topic(device, ApnsPushType.WIDGETS),
            push_type=ApnsPushType.WIDGETS,
            priority=self._settings.widgets.priority,
            payload=widget_payload(),
        )

    def _background_push(self, device: DeviceToken) -> ApnsPush:
        return ApnsPush(
            token=device.token,
            environment=device.environment,
            topic=self._topic(device, ApnsPushType.BACKGROUND),
            push_type=ApnsPushType.BACKGROUND,
            priority=self._settings.background.priority,
            payload=background_payload(),
        )

    async def _send_throttled(self, device: DeviceToken, tick: _Tick) -> ApnsResult:
        """Send a claimed widget reload or background push."""
        widget = device.kind is PushTokenKind.WIDGET
        push = self._widget_push(device) if widget else self._background_push(device)
        result = await self._send(device, push)
        if result.accepted:
            if widget:
                self.stats.widget_reloads += 1
            else:
                self.stats.background_wakes += 1
            return result
        if result.retryable:
            # Not delivered: the push stays owed and goes out on a later tick.
            await self._devices.release_push(device.id)
            tick.undelivered.add(device.id)
        return result

    async def _send_owed_pushes(self, tick: _Tick) -> None:
        """Pushes the interval held back earlier, now that it has passed: the last
        change always reaches the widgets and wakes the app."""
        for kind in (PushTokenKind.WIDGET, PushTokenKind.ALERT):
            enabled, interval = self._throttle(kind)
            if not enabled:
                continue
            owed = await self._devices.claim_owed_pushes(kind, min_interval_seconds=interval)
            for device in owed:
                if device.id in tick.undelivered:
                    # APNs could not take it a moment ago: the next tick tries again.
                    await self._devices.release_push(device.id)
                    continue
                if device.platform is DevicePlatform.IOS:
                    await self._send_throttled(device, tick)

    # -- StandBy slide show (LEX-3052) -----------------------------------------

    @property
    def _standby(self) -> StandbySettings:
        return self._settings.live_activity.standby

    def _stale_seconds(self, owner_id: str) -> int:
        """How long a Live Activity push stays current: short for an owner with a
        show, whose heartbeat keeps advancing it (with or without a slide)."""
        if self._standby.enabled and owner_id in self._shows:
            return self._standby.stale_seconds
        return self._settings.live_activity.stale_seconds

    def _agent(self, notification: GuildNotification) -> AgentIdentity | None:
        """The registered agent of the notification's session on its node."""
        if self._agents is None or not notification.session_name:
            return None
        nodes = tuple(
            node for node in (notification.instance_slug, notification.instance_name) if node
        )
        return self._agents.lookup(notification.session_name, nodes)

    def _hidden_reason(
        self, notification: GuildNotification, agent: AgentIdentity | None
    ) -> str | None:
        """Why ``notification`` is no slide. An agent registered for the same session
        name on another host hides it too: when the node cannot be told apart, the
        privacy rule errs on hiding."""
        reason = self._standby.policy.hidden_reason(notification, agent)
        if reason is not None or not notification.session_name:
            return reason
        return self._registry_hidden_reason(notification.session_name)

    def _registry_hidden_reason(self, session_name: str) -> str | None:
        """Why any agent registered for ``session_name``, on any host, hides it."""
        if self._agents is None:
            return None
        for agent in self._agents.agents(session_name):
            reason = self._standby.policy.agent_hidden_reason(agent)
            if reason is not None:
                return reason
        return None

    def _may_still_show(self, message: SlideMessage) -> bool:
        """``message`` against the registry as it is now, not as it was when the
        message was queued: an agent may have become excluded since (LEX-3052 r2)."""
        if self._agents is None:
            return True
        agent = self._agents.lookup(message.session_name, message.nodes)
        if agent is not None and self._standby.policy.agent_hidden_reason(agent) is not None:
            return False
        return self._registry_hidden_reason(message.session_name) is None

    def _recheck_show(self, owner_id: str, show: SlideShow) -> None:
        """Take out the slides whose session may no longer show. When the slide on
        screen is one, a push is owed now so it leaves the phone at once."""
        before = show.message_ids()
        took_down = show.drop(self._may_still_show)
        withdrawn = before - show.message_ids()
        if not withdrawn:
            return
        self.stats.standby_withdrawn += len(withdrawn)
        logger.info(
            "StandBy withdraws %d slide(s) of owner %s: their session may no longer show",
            len(withdrawn),
            owner_id,
        )
        if took_down:
            self._show_retry.setdefault(owner_id, False)

    def _standby_thumbnail(self, notification: GuildNotification) -> dict[str, str] | None:
        """What an alert carries so the phone stores the message's StandBy image:
        ``{key, url}``, or ``None`` when the message will not show one."""
        standby = self._standby
        if not standby.enabled or not standby.images or standby.discreet:
            return None
        link = standby_image_path(notification)
        url = absolute_url(self._settings.public_api_url, link)
        if link is None or url is None:
            return None
        expires = standby_link_expires(link)
        margin = standby.thumbnail_link_margin_seconds
        if expires is None or expires - self._clock().timestamp() < margin:
            # An alert retried near or past its link's life: the phone could not be
            # sure to fetch it, so the slide stays text (a text fallback when it goes up).
            self.stats.standby_links_too_old += 1
            logger.info(
                "StandBy thumbnail link of %s has under %.0f s left "
                "(push.gateway.live_activity.standby.thumbnail_link_margin_seconds); "
                "none attached",
                notification.id,
                margin,
            )
            return None
        if self._hidden_reason(notification, self._agent(notification)) is not None:
            return None
        return {"key": thumbnail_key(notification.id), "url": url}

    def _offer_slides(self, fresh: list[GuildNotification], now: datetime) -> None:
        """Offer every new message of an allowed session to its owner's show.

        A filtered-out notification, or one of an immediate kind, is owed the
        immediate Live Activity update (the Lock Screen card stays as current as before).
        """
        standby = self._standby
        for notification in fresh:
            if notification.delivery == DELIVERY_SILENT:
                # LEX-3059: never a slide, but a running Live Activity is still updated
                # at once, as before the show (r3). The owner is silent-only this tick,
                # so that update never push-starts one.
                self._live_owed.add(notification.owner_id)
                continue
            owner_id = notification.owner_id
            show = self._new_show(owner_id)
            agent = self._agent(notification)
            reason = self._hidden_reason(notification, agent)
            if reason is not None:
                self.stats.standby_hidden += 1
                self._live_owed.add(owner_id)
                logger.debug("StandBy leaves out notification %s: %s", notification.id, reason)
                continue
            if notification.kind in standby.immediate_kinds:
                self._live_owed.add(owner_id)
            superseded = show.superseded
            show.offer(slide_message(notification, agent, now=now))
            if show.superseded > superseded:
                skipped = show.superseded - superseded
                self.stats.standby_superseded += skipped
                logger.info(
                    "StandBy skips %d older unshown message(s) of owner %s: only the newest "
                    "%d come round (push.gateway.live_activity.standby.cycle_slides)",
                    skipped,
                    owner_id,
                    standby.cycle_slides,
                )

    def _new_show(self, owner_id: str) -> SlideShow:
        show = self._shows.get(owner_id)
        if show is None:
            standby = self._standby
            show = SlideShow(dwell_seconds=standby.dwell_seconds, cycle_slides=standby.cycle_slides)
            self._shows[owner_id] = show
        return show

    async def _restore_shows(
        self, tick: _Tick, fresh: list[GuildNotification], now: datetime
    ) -> None:
        """After a start, rebuild the shows from each node's newest messages, once per
        node, the first time that node answers.

        The feed positions survive a restart but the shows do not: without this, an
        owner's slides and heartbeats would stop until their next message. The
        messages already alerted come back as the last slides (no alert, no new
        slide): the newest goes back up, then the show holds and heartbeats. A node
        that is down at the start is restored when it comes back (LEX-3052 r2).
        Messages new in this tick are left to :meth:`_offer_slides`.
        """
        positions = self._positions or {}
        waiting = [n for n in self._nodes if n in positions and n not in self._restored_nodes]
        if not self._readable(waiting, now):
            return
        page = await tick.newest(None)  # Whose shows to restore is what this reads.
        if page is None:
            return  # No node answers yet: the next tick tries again.
        answered = page.nodes - self._restored_nodes
        if not answered:
            return
        self._restored_nodes |= answered
        new_ids = {notification.id for notification in fresh}
        by_owner: dict[str, list[SlideMessage]] = {}
        for notification in page.items:
            if notification.id in new_ids or notification.instance_id not in answered:
                continue
            agent = self._agent(notification)
            if self._hidden_reason(notification, agent) is not None:
                by_owner.setdefault(notification.owner_id, [])
                continue
            message = slide_message(notification, agent, now=now)
            by_owner.setdefault(notification.owner_id, []).append(message)
        for owner_id, messages in sorted(by_owner.items()):
            self._new_show(owner_id).restore(messages)
            # Heartbeats count from now; a restored slide goes out at once.
            self._last_live_push.setdefault(owner_id, now)
        if by_owner:
            logger.info(
                "StandBy restored the shows of %d owner(s) from node(s) %s",
                len(by_owner),
                ", ".join(sorted(answered)),
            )

    def _heartbeat_at(self, owner_id: str) -> datetime | None:
        """Every owner with a show gets heartbeats, slide or not, so the short
        StandBy stale date never runs out on a healthy gateway."""
        last = self._last_live_push.get(owner_id)
        if last is None:
            return None
        return last + timedelta(seconds=self._standby.heartbeat_seconds)

    def _owner_due(self, owner_id: str, show: SlideShow, now: datetime) -> datetime | None:
        """When the owner's show next needs a push: a dwell ending, a heartbeat or a
        retry, never before a wait set when it could not push."""
        times = [
            due
            for due in (
                show.next_due(now),
                self._heartbeat_at(owner_id),
                now if owner_id in self._show_retry else None,
            )
            if due is not None
        ]
        if not times:
            return None
        due = min(times)
        wait_until = self._show_wait_until.get(owner_id)
        return due if wait_until is None else max(due, wait_until)

    def _show_due_times(self, now: datetime) -> list[datetime]:
        """When each show next needs the loop."""
        if not self._standby.enabled:
            return []
        times = (self._owner_due(owner_id, show, now) for owner_id, show in self._shows.items())
        return [due for due in times if due is not None]

    def _wait_show(self, owner_id: str, now: datetime, seconds: float) -> None:
        self._show_wait_until[owner_id] = now + timedelta(seconds=seconds)

    def _show_retrying(self, owner_id: str) -> bool:
        """The show owes this owner a push APNs refused and retries it after its
        backoff (a show only waiting for a device or a node owes no retry)."""
        return owner_id in self._show_retry

    def _show_delivered(self, owner_id: str) -> None:
        """A Live Activity push of this owner was accepted: whatever retry the show
        owed is settled by it, not sent again (LEX-3052 r2)."""
        self._show_retry.pop(owner_id, None)
        self._show_attempts.pop(owner_id, None)

    async def _run_shows(self, tick: _Tick) -> None:
        """Put up each owner's next slide when its dwell is over, send a heartbeat, or
        retry a push APNs could not take.

        A show that cannot push waits a poll interval (no device to show it on, no
        node answering) rather than staying due, which would spin the loop.
        """
        if not self._settings.live_activity.enabled:
            return
        kinds = (PushTokenKind.LIVE_ACTIVITY, PushTokenKind.LIVE_ACTIVITY_START)
        poll = self._settings.poll_interval_seconds
        for owner_id, show in sorted(self._shows.items()):
            if self._stopping.is_set():
                return
            self._recheck_show(owner_id, show)
            now = self._clock()
            due = self._owner_due(owner_id, show, now)
            if due is None or due > now:
                continue
            devices = await self._ios_devices(owner_id, kinds)
            if not devices:
                # Nothing to show it on: the show waits for a device.
                self._show_retry.pop(owner_id, None)
                self._show_attempts.pop(owner_id, None)
                self._wait_show(owner_id, now, poll)
                continue
            if await tick.newest(owner_id) is None:
                self._wait_show(owner_id, now, poll)  # No node answers: try again later.
                continue
            self._show_wait_until.pop(owner_id, None)
            heartbeat_at = self._heartbeat_at(owner_id)
            heartbeat = heartbeat_at is not None and heartbeat_at <= now
            advance = show.advance(now)
            if advance.hold_started:
                self.stats.standby_holds += 1
                self.stats.standby_cycles += 1 if advance.cycle_completed else 0
            retry = self._show_retry.pop(owner_id, None)
            if advance.step is None and not heartbeat and retry is None:
                continue
            new_slide = advance.step is not None
            await self._push_show(
                owner_id,
                devices,
                tick,
                now,
                new_slide=new_slide,
                count_slide=new_slide or bool(retry),
            )

    async def _push_show(
        self,
        owner_id: str,
        devices: list[DeviceToken],
        tick: _Tick,
        now: datetime,
        *,
        new_slide: bool,
        count_slide: bool,
    ) -> None:
        """One slide (``new_slide``), heartbeat or retry update to the owner's activity.

        An owner owed the immediate update gets it here at ``live_activity.priority``.
        A push APNs could not take is retried after the alerts' backoff, at most
        ``alerts.max_attempts`` times in a row, then left to the next heartbeat.
        """
        owed = owner_id in self._live_owed
        priority = self._settings.live_activity.priority if owed else self._standby.priority
        live = [device for device in devices if device.kind is PushTokenKind.LIVE_ACTIVITY]
        starts = [d for d in devices if d.kind is PushTokenKind.LIVE_ACTIVITY_START]
        before = self.stats.live_activity_updates + self.stats.live_activity_starts
        retry = await self._refresh_live_activity(
            owner_id,
            live,
            starts,
            tick,
            priority=priority,
            resume=not owed,
            new_slide=new_slide,
            # A heartbeat only refreshes a running activity; a slide, an immediate
            # update or their retry may start a dismissed one (LEX-3052 r2), but an
            # update owed only to silent items never does (LEX-3059 r3).
            may_start=count_slide or (owed and owner_id not in self._silent_only),
        )
        # The heartbeat counts from the attempt, so a phone that takes nothing is not
        # pushed on every tick; a retryable failure is retried below instead.
        self._last_live_push[owner_id] = now
        accepted = self.stats.live_activity_updates + self.stats.live_activity_starts > before
        if retry:
            self._retry_show(owner_id, now, count_slide=count_slide and not accepted)
        else:
            self._show_attempts.pop(owner_id, None)
            self._live_owed.discard(owner_id)
        if not accepted:
            return
        if not count_slide:
            self.stats.standby_heartbeats += 1
            return
        self.stats.standby_slides += 1

    def _retry_show(self, owner_id: str, now: datetime, *, count_slide: bool) -> None:
        alerts = self._settings.alerts
        attempts = self._show_attempts.get(owner_id, 0) + 1
        if attempts >= alerts.max_attempts:
            self._show_attempts.pop(owner_id, None)
            self.stats.standby_push_failures += 1
            logger.error(
                "StandBy gives up pushing owner %s's slide after %d attempts "
                "(push.gateway.alerts.max_attempts); the next heartbeat tries again",
                owner_id,
                attempts,
            )
            return
        self._show_attempts[owner_id] = attempts
        self._show_retry[owner_id] = count_slide
        self.stats.standby_retries += 1
        self._wait_show(owner_id, now, self._backoff(attempts))

    def _current_slide(
        self,
        owner_id: str,
        page: GuildFeedPage,
        items: list[GuildNotification],
        now: datetime,
        *,
        new_slide: bool = False,
        start_alert: tuple[str, str] | None = None,
    ) -> dict[str, Any] | None:
        """The owner's slide on screen, fitted to the payload limit; ``None`` without one.

        ``start_alert`` (title, body) fits it to the push-to-start payload as well,
        which also carries the attributes and that alert.

        ``new_slide`` marks the first push of a slide: its trims, image and text
        fallback are counted and logged then, not again on later pushes of it.
        """
        if not self._standby.enabled:
            return None
        show = self._shows.get(owner_id)
        if show is None:
            return None
        self._recheck_show(owner_id, show)
        if show.current is None:
            return None
        step, standby = show.current, self._standby
        built = build_slide(
            step.message,
            dwell_ends=step.dwell_ends,
            discreet=standby.discreet,
            images=standby.images,
            media_ready=step.message.notification_id in self._media_sent,
        )
        fitted = fit_slide(
            built.slide,
            lambda slide: self._payload_size(
                owner_id,
                self._content_state(owner_id, items, page, now, slide=slide),
                now,
                start_alert,
            ),
            STANDBY_PAYLOAD_MAX_BYTES,
        )
        if not new_slide:
            return fitted.slide
        trims = list(fitted.trims)
        if built.markdown_trimmed:
            trims.insert(0, "markdown cut at a block boundary to the slide's 1500 bytes")
        for trim in trims:
            logger.info(
                "StandBy slide %s of owner %s trimmed: %s",
                step.message.notification_id,
                owner_id,
                trim,
            )
        self.stats.standby_trims += len(trims)
        self.stats.standby_media_slides += 1 if built.media else 0
        self.stats.standby_text_fallbacks += 1 if built.text_fallback else 0
        return fitted.slide

    def _payload_size(
        self,
        owner_id: str,
        state: dict[str, Any],
        now: datetime,
        start_alert: tuple[str, str] | None,
    ) -> int:
        """Encoded bytes of the largest Live Activity push that would carry ``state``:
        the update, or the push-to-start with ``start_alert`` when one may go out."""
        settings = self._settings.live_activity
        timestamp = int(now.timestamp())
        events = [(LiveActivityEvent.UPDATE, "", "")]
        if start_alert is not None:
            events.append((LiveActivityEvent.START, *start_alert))
        sizes = []
        for event, title, body in events:
            payload = live_activity_payload(
                event,
                state,
                timestamp=timestamp,
                stale_date=timestamp + self._stale_seconds(owner_id),
                relevance_score=settings.relevance_score,
                alert_title=title,
                alert_body=body,
            )
            encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
            sizes.append(len(encoded.encode("utf-8")))
        return max(sizes)

    def _standby_status(self) -> dict[str, Any]:
        shows = self._shows.values()
        return {
            "enabled": self._standby.enabled,
            "discreet": self._standby.discreet,
            "images": self._standby.images,
            "dwell_seconds": self._standby.dwell_seconds,
            "shows": len(self._shows),
            "holding": sum(1 for show in shows if show.holding),
            "pending": sum(len(show.pending) for show in shows),
            "agents": self._agents.health() if self._agents is not None else None,
        }

    # -- Shared ------------------------------------------------------------

    def _topic(self, device: DeviceToken, push_type: ApnsPushType) -> str:
        return apns_topic(device.app_bundle_id or self._settings.bundle_id, push_type)

    async def _ios_devices(
        self, owner_id: str, kinds: tuple[PushTokenKind, ...]
    ) -> list[DeviceToken]:
        devices = await self._devices.list_for_owner(owner_id, kinds=kinds)
        return [device for device in devices if device.platform is DevicePlatform.IOS]

    async def _send(self, device: DeviceToken, push: ApnsPush) -> ApnsResult:
        """Send one push; a token APNs reports as dead is deleted."""
        result = await self._apns.send(push)
        counts = self.stats.apns_by_environment.setdefault(push.environment.value, {})
        outcome = "accepted" if result.accepted else "rejected"
        counts[outcome] = counts.get(outcome, 0) + 1
        if result.accepted:
            return result
        self.stats.apns_rejections += 1
        if result.token_is_dead:
            await self._devices.delete_registration(device.id)
            self.stats.tokens_pruned += 1
            logger.info(
                "Deleted a dead %s token %s (%s) of owner %s (APNs: %s)",
                device.kind.value,
                token_fingerprint(device.token),
                device.environment or "registry default",
                device.owner_id,
                result.describe(),
            )
            return result
        logger.warning(
            "APNs refused a %s push for owner %s: %s",
            push.push_type.value,
            device.owner_id,
            result.describe(),
        )
        return result

    def _prune_held_keys(self, now: datetime) -> None:
        """Forget holds past hold + ``max_age_seconds``: their alert was settled by now,
        here or by another worker sharing the outbox, or is stale (LEX-3067 r3)."""
        alerts = self._settings.alerts
        cutoff = now - timedelta(seconds=alerts.speak_hold_seconds + alerts.max_age_seconds)
        self._held_keys = {key: at for key, at in self._held_keys.items() if at >= cutoff}

    async def _prune(self, now: datetime) -> None:
        """Delete settled alerts past the retention, once per discovery interval."""
        interval = self._settings.discovery_interval_seconds
        if self._last_prune is not None and (now - self._last_prune).total_seconds() < interval:
            return
        self._last_prune = now
        shown = set().union(*(show.message_ids() for show in self._shows.values()))
        self._media_sent &= shown
        await self._deliveries.prune_settled(
            now - timedelta(seconds=self._settings.retention_seconds)
        )

    # -- Calls -------------------------------------------------------------

    @property
    def calls_enabled(self) -> bool:
        return self._settings.calls.enabled

    def now(self) -> datetime:
        """The gateway's clock (a ring's expiry is checked against it)."""
        return self._clock()

    async def ring(self, owner_id: str, call: CallRequest) -> CallRingResult:
        """Send ``call`` to the owner's VoIP tokens for the app's bundle.

        There is no rate cap: only the phone's allow-list, Focus and quiet hours decide
        (Jozef, 2026-11-03). A token APNs reports as dead is deleted. The frame is checked
        before it gets here (``validate_call_request``): nothing else is ever sent as a
        VoIP push.
        """
        now = self._clock()
        bundle = self._settings.bundle_id
        devices = [
            device
            for device in await self._ios_devices(owner_id, (PushTokenKind.VOIP,))
            if (device.app_bundle_id or bundle) == bundle
        ]
        if not devices:
            self.stats.calls_undelivered += 1
            logger.info(
                "Call request %s for owner %s not rung: no VoIP token", call.request_id, owner_id
            )
            return CallRingResult(sent=False, tokens=0)
        expiration = call_expiration(
            call.expires_at, now=now, ring_seconds=self._settings.calls.ring_seconds
        )
        results: list[CallRingDevice] = []
        for device in devices:
            result = await self._send(device, self._voip_push(device, call.frame, expiration))
            results.append(
                CallRingDevice(
                    fingerprint=token_fingerprint(device.token),
                    status=result.status_code,
                    reason=result.reason,
                )
            )
        sent = any(result.status == APNS_ACCEPTED_STATUS for result in results)
        if sent:
            self.stats.calls_rung += 1
        else:
            self.stats.calls_undelivered += 1
        # Ids and fingerprints only: never a token, never the text.
        logger.info(
            "Call request %s for owner %s (session %s): %s, tokens %s",
            call.request_id,
            owner_id,
            call.session_id,
            "rung" if sent else "not accepted",
            ", ".join(
                f"{r.fingerprint}={r.status}{' ' + r.reason if r.reason else ''}" for r in results
            ),
        )
        return CallRingResult(sent=sent, tokens=len(devices), results=tuple(results))

    def _voip_push(
        self, device: DeviceToken, frame: Mapping[str, Any], expiration: int
    ) -> ApnsPush:
        return ApnsPush(
            token=device.token,
            environment=device.environment,
            topic=self._topic(device, ApnsPushType.VOIP),
            push_type=ApnsPushType.VOIP,
            priority=APNS_PRIORITY_IMMEDIATE,
            payload=voip_payload(frame),
            expiration=expiration,
        )

    # -- Operator tools ----------------------------------------------------

    async def send_test(
        self,
        owner_id: str,
        kind: PushTestKind,
        *,
        title: str,
        body: str,
        token: str | None = None,
        call_session_id: str | None = None,
    ) -> list[PushTestResult]:
        """Push once to the owner's registered tokens for ``kind``, ignoring throttles.

        ``token`` narrows it to that one registered token. The alert opens the app's
        activity list; the Live Activity pushes carry the owner's real current
        content; the background push and the widget reload are the real ones. The
        VoIP push is a ``call.request`` saying "Test call" for ``call_session_id``
        (a test session without it).
        """
        devices = [
            device
            for device in await self._ios_devices(owner_id, (kind.token_kind,))
            if token is None or device.token == token
        ]
        if not devices:
            return []
        now = self._clock()
        state: dict[str, Any] = {}
        if kind in (PushTestKind.LIVE_ACTIVITY, PushTestKind.LIVE_ACTIVITY_START):
            page = await self._newest_page(owner_id)
            if page is None:
                raise GuildFeedError("No Guild node answers right now; try again in a moment")
            items = self._owner_items(owner_id, page)
            start = kind is PushTestKind.LIVE_ACTIVITY_START
            slide = self._current_slide(
                owner_id,
                page,
                items,
                now,
                start_alert=(clip(title, LIVE_ACTIVITY_TITLE_CHARS), body) if start else None,
            )
            state = self._content_state(owner_id, items, page, now, slide=slide)
        if kind is PushTestKind.VOIP:
            ring_seconds = self._settings.calls.ring_seconds
            state = operator_test_call_frame(
                str(uuid4()),
                host=self._settings.origin_label or self._settings.instance_id,
                now=now,
                ring_seconds=ring_seconds,
                session_id=call_session_id,
            )
        results: list[PushTestResult] = []
        for device in devices:
            result = await self._send(
                device, self._test_push(kind, device, state, now, title=title, body=body)
            )
            results.append(
                PushTestResult(
                    kind=kind.value,
                    environment=device.environment.value,
                    token_suffix=device.token[-_TOKEN_SUFFIX_CHARS:],
                    accepted=result.accepted,
                    detail=result.describe(),
                    apns_id=result.apns_id,
                )
            )
        return results

    def _test_push(
        self,
        kind: PushTestKind,
        device: DeviceToken,
        state: dict[str, Any],
        now: datetime,
        *,
        title: str,
        body: str,
    ) -> ApnsPush:
        alerts = self._settings.alerts
        match kind:
            case PushTestKind.LIVE_ACTIVITY:
                return self._live_activity_push(device, LiveActivityEvent.UPDATE, state, now)
            case PushTestKind.LIVE_ACTIVITY_START:
                return self._live_activity_push(
                    device,
                    LiveActivityEvent.START,
                    state,
                    now,
                    alert_title=clip(title, LIVE_ACTIVITY_TITLE_CHARS),
                    alert_body=body,
                )
            case PushTestKind.WIDGET:
                return self._widget_push(device)
            case PushTestKind.BACKGROUND:
                return self._background_push(device)
            case PushTestKind.VOIP:
                # ``state`` is the test call frame.
                return self._voip_push(
                    device,
                    state,
                    int(now.timestamp()) + self._settings.calls.ring_seconds,
                )
        return ApnsPush(
            token=device.token,
            environment=device.environment,
            topic=self._topic(device, ApnsPushType.ALERT),
            push_type=ApnsPushType.ALERT,
            priority=APNS_PRIORITY_IMMEDIATE,
            payload=alert_payload(
                title=title,
                body=shorten(body, alerts.body_chars),
                deep_link=alerts.deep_link_base,
                interruption_level=InterruptionLevel.ACTIVE,
                category=alerts.category,
                sound=alerts.sound,
            ),
            expiration=int(now.timestamp()) + alerts.expiration_seconds,
        )

    def note_environment_assumed(self, reason: EnvironmentAssumed) -> None:
        """Count a registration stored as production without a known environment."""
        if reason == "missing":
            self.stats.registrations_environment_missing += 1
        else:
            self.stats.registrations_environment_unknown += 1

    async def tokens_by_environment(self) -> dict[str, dict[str, int]]:
        """Registered tokens per APNs environment and kind: {"sandbox": {"alert": 1}}."""
        return await self._devices.count_by_environment()

    async def alerts_for_tenant(self, tenant_id: str | None) -> dict[str, int]:
        """One org's alerts per status (``None``: the untenanted ones)."""
        return (await self._deliveries.count_by_tenant()).get(tenant_id or "", {})

    def delivery_health(self) -> dict[str, int]:
        """How alerts went out since start (``/health``): S3's passive, silent, private
        and quiet-hours counters with LEX-3067's delivery-rule counters."""
        stats = self.stats
        return {
            "alerts_sent": stats.alerts_sent,
            "alerts_passive": stats.alerts_passive,
            "alerts_silent": stats.alerts_silent,
            "alerts_private": stats.alerts_private,
            "alerts_quiet_passive": stats.alerts_quiet_passive,
            "alerts_rate_silent": stats.alerts_rate_silent,
            "alerts_stream_passive": stats.alerts_stream_passive,
            "alerts_spoken_passive": stats.alerts_spoken_passive,
            "speak_holds": stats.speak_holds,
            "speak_holds_timed_out": stats.speak_holds_timed_out,
            "speak_reread_failures": stats.speak_reread_failures,
        }

    def status(self) -> dict[str, Any]:
        """What the gateway has done since it started (no tokens, no secrets)."""
        stats = asdict(self.stats)
        last_tick = self.stats.last_tick_at
        stats["last_tick_at"] = last_tick.isoformat() if last_tick is not None else None
        return {
            "running": self._task is not None and not self._task.done(),
            "nodes": dict(sorted((self._positions or {}).items())),
            "unreachable_nodes": dict(sorted(self._node_errors.items())),
            "feedless_nodes": dict(sorted(self._feedless.items())),
            "self_pushing_nodes": sorted(self._self_pushing),
            "registry_problem": self._registry_problem,
            "question_positions": dict(sorted(self._question_positions.items())),
            "question_unreadable_nodes": dict(sorted(self._question_errors.items())),
            "alerts_enabled": self._settings.alerts.enabled,
            "live_activity_enabled": self._settings.live_activity.enabled,
            "live_activity_start_enabled": self._settings.live_activity.start_enabled,
            "widgets_enabled": self._settings.widgets.enabled,
            "background_enabled": self._settings.background.enabled,
            "calls_enabled": self._settings.calls.enabled,
            "standby": self._standby_status(),
            **stats,
        }


_NO_TIME = datetime.min.replace(tzinfo=UTC)


def _delivery_key(delivery: PushDelivery) -> tuple[str, str]:
    return delivery.notification.instance_id, delivery.notification.id


def _recorded_order(notification: GuildNotification) -> tuple[datetime, str, int]:
    """Sort key across nodes: the time recorded, then the node, then its ``seq``."""
    return (notification.created_at or _NO_TIME, notification.instance_id, notification.seq)


def _severity(notification: GuildNotification) -> NotificationSeverity:
    """The notification's severity, or the lowest one when a node sent an unknown value."""
    try:
        return NotificationSeverity(notification.severity)
    except ValueError:
        return NotificationSeverity.INFO
