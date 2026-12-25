"""Ports of the push gateway: APNs, the Guild's merged feed and the gateway's own store."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from volundr.domain.push import (
    ApnsPush,
    ApnsResult,
    GuildNotification,
    GuildQuestionEvent,
    InterruptionLevel,
)
from volundr.domain.standby import AgentIdentity


class ApplePushClient(ABC):
    """Sends one push to APNs and reports its answer."""

    @abstractmethod
    async def send(self, push: ApnsPush) -> ApnsResult:
        """Send ``push``. APNs' refusals and an unreachable APNs are answers
        (:class:`~volundr.domain.push.ApnsResult`), never exceptions."""

    @abstractmethod
    async def close(self) -> None:
        """Release the HTTP/2 connection."""


class GuildFeedError(Exception):
    """The Guild, or one of its nodes, could not be read (unreachable, refused, malformed)."""


class GuildNodeHasNoFeedError(GuildFeedError):
    """A Guild node has no notifications feed (an older Forge): nothing to push, no outage."""


@dataclass(frozen=True)
class GuildNode:
    """A Forge node in the Guild's registry."""

    id: str
    #: The registry marks it as the Guild's push gateway (``config.push_gateway``):
    #: the Guild sends it the token kinds only the gateway uses.
    push_gateway: bool = False


@dataclass(frozen=True)
class GuildFeedPage:
    """One page of one node's notification feed, in the Guild's delivery view.

    ``position`` is where reading continues: the node's head ``seq`` for a newest
    page, the last ``seq`` returned for a page read after a position. Each item's
    ``read`` is its own owner's; ``owner_unread_counts`` is each owner's unread count
    on that node. ``node_pushes_alerts``: the node pushes alerts itself.
    """

    items: list[GuildNotification]
    position: int = 0
    owner_unread_counts: Mapping[str, int] = field(default_factory=dict)
    node_pushes_alerts: bool = False
    #: The nodes a merged page was read from (the gateway's newest page).
    nodes: frozenset[str] = frozenset()


@dataclass(frozen=True)
class GuildQuestionPage:
    """One page of one node's question state changes (LEX-1932), oldest first.

    ``position`` continues after the last item; ``head`` is the node's newest change.
    """

    items: list[GuildQuestionEvent]
    position: int
    head: int


class GuildFeed(ABC):
    """Reads each Guild node's notifications through the Guild API.

    Every read names one node, so a node that does not answer delays and fails
    only its own read: the gateway keeps pushing for the others.
    """

    @abstractmethod
    async def nodes(self) -> list[GuildNode]:
        """The Guild's enabled Forge nodes, from its registry. No node is
        contacted, so an unreachable node is still listed."""

    @abstractmethod
    async def newest(self, node: str, *, limit: int, owner_id: str | None = None) -> GuildFeedPage:
        """``node``'s newest notifications (``owner_id``'s only, when given), newest
        first, with its head position."""

    @abstractmethod
    async def after(self, node: str, position: int, *, limit: int) -> GuildFeedPage:
        """``node``'s notifications recorded after ``position``, oldest first, with
        the position to continue from."""

    @abstractmethod
    async def question_events(self, node: str, position: int, *, limit: int) -> GuildQuestionPage:
        """``node``'s question state changes after ``position``, oldest first.

        Raises :class:`GuildNodeHasNoFeedError` for a node without the route (a Forge
        older than LEX-1932): it has no question state to push."""

    @abstractmethod
    def notification_events(self) -> AsyncIterator[str]:
        """Yield the ``instance_id`` of every notification event as it happens.

        A wake-up signal only: the feed is the source of truth. The iterator ends
        or raises :class:`GuildFeedError` when the stream is lost."""

    @abstractmethod
    async def close(self) -> None:
        """Release network clients."""


class PushDeliveryStatus(StrEnum):
    """Where one notification's alert stands in the gateway."""

    PENDING = "pending"
    #: APNs accepted it for at least one device.
    SENT = "sent"
    #: Held back by the alert policy (kind, quiet hours, rate limit, age).
    SUPPRESSED = "suppressed"
    #: Nothing to send to: the owner has no alert device.
    SKIPPED = "skipped"
    #: APNs refused it for every device, or the attempts ran out.
    FAILED = "failed"


@dataclass(frozen=True)
class PushDelivery:
    """A notification the gateway ingested, claimed for one alert attempt.

    ``attempts`` already counts this claim; ``(instance_id, notification_id,
    attempts)`` fences the settle calls, so a worker whose lease expired can no
    longer settle the row.
    """

    notification: GuildNotification
    attempts: int
    created_at: datetime


class PushDeliveryRepository(ABC):
    """The gateway's durable state: its feed positions and the alerts it owes."""

    @abstractmethod
    async def load_positions(self) -> dict[str, int]:
        """Where the gateway stopped reading each node's feed."""

    @abstractmethod
    async def save_positions(self, positions: Mapping[str, int]) -> None:
        """Start reading nodes at ``positions`` (merged into the stored ones)."""

    @abstractmethod
    async def record(
        self,
        notifications: list[GuildNotification],
        positions: Mapping[str, int],
        *,
        due_at: Mapping[tuple[str, str], datetime] | None = None,
    ) -> list[GuildNotification]:
        """Store newly read notifications as pending alerts and advance the
        positions, in one transaction. Returns the ones not seen before.

        ``due_at`` (keyed ``(instance_id, notification id)``) holds an alert back until
        that time (LEX-3067: a speak hold); every other one is due at once."""

    @abstractmethod
    async def claim_due(self, *, limit: int, lease_seconds: float) -> list[PushDelivery]:
        """Lease up to ``limit`` pending alerts whose next attempt is due."""

    @abstractmethod
    async def settle(
        self,
        delivery: PushDelivery,
        status: PushDeliveryStatus,
        detail: str,
        *,
        level: InterruptionLevel | None = None,
    ) -> bool:
        """Close a claimed alert. False when the claim was lost to another worker.

        ``level`` is how a sent alert interrupted (LEX-3067: the rate limit and the
        stream cap count by it); ``None`` for every other status."""

    @abstractmethod
    async def retry(self, delivery: PushDelivery, *, detail: str, retry_at: datetime) -> bool:
        """Keep a claimed alert pending until ``retry_at``."""

    @abstractmethod
    async def collapse_id_of(
        self, owner_id: str, instance_id: str, stream: str | None, correlation_id: str
    ) -> str | None:
        """The ``apns-collapse-id`` of the newest recorded notification of ``owner_id``
        on ``instance_id`` in ``stream`` with ``correlation_id`` (LEX-3059: what a
        superseding alert reuses); ``None`` when none is recorded."""

    @abstractmethod
    async def newer_in_chain(self, delivery: PushDelivery) -> str | None:
        """The id of a notification recorded after ``delivery``'s on the same owner and
        node that superseded into its ``apns-collapse-id`` (LEX-3059 r2: its alert must
        not be re-sent over the newer one); ``None`` when there is none."""

    @abstractmethod
    async def rate_usage_since(
        self, owner_id: str, since: datetime, *, passive_weight: float
    ) -> float:
        """The alerts sent to ``owner_id`` since ``since``, a passive one counting
        ``passive_weight`` and every other one 1 (LEX-3067 rate limit). A row sent
        before levels were stored counts as passive when its detail says so.

        The limit is the person's: one phone, whichever org the alerts came from."""

    @abstractmethod
    async def sounding_in_stream_since(self, owner_id: str, stream: str, since: datetime) -> int:
        """How many sounding (not passive) alerts were sent to ``owner_id`` in
        ``stream`` (the sender's named stream) since ``since`` (LEX-3067 stream cap)."""

    @abstractmethod
    async def count_by_tenant(self) -> dict[str, dict[str, int]]:
        """Alerts per org and status: ``{tenant_id or "": {"sent": n, ...}}``."""

    @abstractmethod
    async def prune_settled(self, before: datetime) -> int:
        """Delete alerts settled before ``before``; returns how many."""


class AgentDirectory(ABC):
    """The registered agents (LEX-3052): a session of one is titled by the agent's name
    on the StandBy slide, never by its session name.

    Only building a directory may raise (a registry that cannot be read at startup).
    Once running, :meth:`agents` never raises: a registry that turns unreadable or
    malformed keeps its last good entries, is logged and is counted in :meth:`health`,
    so a bad hand edit cannot stop push delivery.
    """

    @abstractmethod
    def agents(self, session_name: str) -> tuple[AgentIdentity, ...]:
        """Every registered agent that runs as ``session_name``, on any host."""

    @abstractmethod
    def health(self) -> dict[str, object]:
        """Reload failures since start and the last one, for the gateway's status."""

    def lookup(self, session_name: str, nodes: tuple[str, ...] = ()) -> AgentIdentity | None:
        """The agent running ``session_name`` on the node known by ``nodes`` (its Guild
        slug and name): an entry naming a ``host`` matches only a node of that slug or
        name (case-insensitive); an entry without one matches any node."""
        names = {node.strip().lower() for node in nodes if node and node.strip()}
        for agent in self.agents(session_name):
            if agent.host is None or agent.host.lower() in names:
                return agent
        return None
