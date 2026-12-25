"""PostgreSQL store of the push gateway: feed positions and the alerts it owes.

Raw asyncpg SQL. ``forge_push_deliveries`` is the gateway's outbox, one row per
notification of any Guild node (``instance_id`` + ``notification_id``); a row is
inserted ``pending`` in the same transaction that advances the positions, so a
notification the gateway read is never lost and never alerted twice. Claims are
leases (``next_attempt_at`` moves forward); settles are fenced by ``attempts``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any

import asyncpg

from volundr.adapters.outbound._jsonb import dumps_jsonb, scrub_text
from volundr.domain.push import GuildNotification, InterruptionLevel
from volundr.domain.push_ports import PushDelivery, PushDeliveryRepository, PushDeliveryStatus

#: The single state row: this gateway reads one Guild.
STATE_ID = "guild"

LOAD_POSITIONS_SQL = "SELECT positions FROM forge_push_gateway_state WHERE id = $1"

# ``||`` merges per node, so two writers can only move different nodes' positions.
SAVE_POSITIONS_SQL = """INSERT INTO forge_push_gateway_state (id, positions)
VALUES ($1, $2::jsonb)
ON CONFLICT (id) DO UPDATE
    SET positions = forge_push_gateway_state.positions || EXCLUDED.positions,
        updated_at = now()"""

INSERT_DELIVERY_SQL = """INSERT INTO forge_push_deliveries
    (instance_id, notification_id, owner_id, notified_at, payload, tenant_id, next_attempt_at)
VALUES ($1, $2, $3, $4, $5::jsonb, $6, COALESCE($7, now()))
ON CONFLICT (instance_id, notification_id) DO NOTHING
RETURNING notification_id"""

CLAIM_DUE_SQL = """WITH due AS (
    SELECT instance_id, notification_id FROM forge_push_deliveries
    WHERE status = 'pending' AND next_attempt_at <= now()
    ORDER BY created_at, notified_at NULLS LAST
    FOR UPDATE SKIP LOCKED
    LIMIT $1
)
UPDATE forge_push_deliveries d
SET attempts = d.attempts + 1,
    next_attempt_at = now() + make_interval(secs => $2::double precision),
    updated_at = now()
FROM due
WHERE d.instance_id = due.instance_id AND d.notification_id = due.notification_id
RETURNING d.*"""

_CLAIM_GUARD = (
    "WHERE instance_id = $1 AND notification_id = $2 AND attempts = $3 AND status = 'pending'"
)

SETTLE_SQL = f"""UPDATE forge_push_deliveries
SET status = $4, detail = $5, level = $6, settled_at = now(), updated_at = now()
{_CLAIM_GUARD}"""

RETRY_SQL = f"""UPDATE forge_push_deliveries
SET next_attempt_at = $4, detail = $5, updated_at = now()
{_CLAIM_GUARD}"""

# LEX-3067: a passive alert weighs $3, any other 1. Rows sent before 000134 have no
# level; their detail ends in "(passive)" when they were passive.
_PASSIVE_ROW = "(level = 'passive' OR (level IS NULL AND detail LIKE '%(passive)'))"

RATE_USAGE_SQL = f"""SELECT COALESCE(
    SUM(CASE WHEN {_PASSIVE_ROW} THEN $3::double precision ELSE 1.0 END), 0.0
) FROM forge_push_deliveries
WHERE owner_id = $1 AND status = 'sent' AND settled_at >= $2"""

COUNT_BY_TENANT_SQL = """SELECT COALESCE(tenant_id, '') AS tenant, status, COUNT(*) AS n
FROM forge_push_deliveries GROUP BY 1, 2"""

SOUNDING_IN_STREAM_SQL = f"""SELECT COUNT(*) FROM forge_push_deliveries
WHERE owner_id = $1 AND status = 'sent' AND settled_at >= $3
  AND payload->>'stream' = $2 AND NOT COALESCE({_PASSIVE_ROW}, false)"""

# LEX-3059: the collapse id a superseding alert reuses. Rows recorded before the
# gateway kept one collapsed under their question ref, else their own id.
COLLAPSE_ID_SQL = """SELECT COALESCE(
    payload->>'apns_collapse_id', payload->>'question_ref', notification_id
) FROM forge_push_deliveries
WHERE owner_id = $1 AND instance_id = $2
  AND payload->>'stream' IS NOT DISTINCT FROM $3
  AND payload->>'correlation_id' = $4
ORDER BY created_at DESC, (payload->>'seq')::bigint DESC
LIMIT 1"""

# LEX-3059 r2: a later row of the same chain (it superseded into this collapse id).
NEWER_IN_CHAIN_SQL = """SELECT notification_id FROM forge_push_deliveries
WHERE owner_id = $1 AND instance_id = $2
  AND payload->>'apns_collapse_id' = $3
  AND payload->>'supersedes' IS NOT NULL
  AND notification_id <> $4
  AND (created_at > $5 OR (created_at = $5 AND (payload->>'seq')::bigint > $6))
ORDER BY created_at DESC, (payload->>'seq')::bigint DESC
LIMIT 1"""

PRUNE_SQL = """DELETE FROM forge_push_deliveries
WHERE status <> 'pending' AND settled_at < $1"""


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def _positions(value: Any) -> dict[str, int]:
    decoded = _json(value)
    if not isinstance(decoded, dict):
        return {}
    return {str(key): seq for key, seq in decoded.items() if type(seq) is int}


class PostgresPushDeliveryRepository(PushDeliveryRepository):
    """Raw-SQL implementation of the push gateway's store."""

    def __init__(self, pool: asyncpg.Pool, *, max_detail_chars: int) -> None:
        if max_detail_chars < 1:
            raise ValueError("max_detail_chars must be at least 1")
        self._pool = pool
        self._max_detail_chars = max_detail_chars

    async def load_positions(self) -> dict[str, int]:
        return _positions(await self._pool.fetchval(LOAD_POSITIONS_SQL, STATE_ID))

    async def save_positions(self, positions: Mapping[str, int]) -> None:
        if not positions:
            return
        await self._pool.execute(SAVE_POSITIONS_SQL, STATE_ID, json.dumps(dict(positions)))

    async def record(
        self,
        notifications: list[GuildNotification],
        positions: Mapping[str, int],
        *,
        due_at: Mapping[tuple[str, str], datetime] | None = None,
    ) -> list[GuildNotification]:
        holds = due_at or {}
        fresh: list[GuildNotification] = []
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                for notification in notifications:
                    inserted = await conn.fetchval(
                        INSERT_DELIVERY_SQL,
                        notification.instance_id,
                        notification.id,
                        notification.owner_id,
                        notification.created_at,
                        dumps_jsonb(notification.stored()),
                        notification.tenant_id,
                        holds.get((notification.instance_id, notification.id)),
                    )
                    if inserted is not None:
                        fresh.append(notification)
                if positions:
                    await conn.execute(SAVE_POSITIONS_SQL, STATE_ID, json.dumps(dict(positions)))
        return fresh

    async def claim_due(self, *, limit: int, lease_seconds: float) -> list[PushDelivery]:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        rows = await self._pool.fetch(CLAIM_DUE_SQL, limit, float(lease_seconds))
        claimed = [
            PushDelivery(
                notification=GuildNotification.from_feed_item(_json(row["payload"])),
                attempts=row["attempts"],
                created_at=row["created_at"],
            )
            for row in rows
        ]
        claimed.sort(key=lambda item: (item.created_at, item.notification.seq))
        return claimed

    def _detail(self, detail: str) -> str:
        return str(scrub_text(detail[: self._max_detail_chars]))

    async def settle(
        self,
        delivery: PushDelivery,
        status: PushDeliveryStatus,
        detail: str,
        *,
        level: InterruptionLevel | None = None,
    ) -> bool:
        if status is PushDeliveryStatus.PENDING:
            raise ValueError("A delivery is settled as sent, suppressed, skipped or failed")
        if (level is None) == (status is PushDeliveryStatus.SENT):
            raise ValueError("A sent alert is settled with its level, and only a sent one")
        result = await self._pool.execute(
            SETTLE_SQL,
            delivery.notification.instance_id,
            delivery.notification.id,
            delivery.attempts,
            status.value,
            self._detail(detail),
            level.value if level is not None else None,
        )
        return result == "UPDATE 1"

    async def retry(self, delivery: PushDelivery, *, detail: str, retry_at: datetime) -> bool:
        result = await self._pool.execute(
            RETRY_SQL,
            delivery.notification.instance_id,
            delivery.notification.id,
            delivery.attempts,
            retry_at,
            self._detail(detail),
        )
        return result == "UPDATE 1"

    async def collapse_id_of(
        self, owner_id: str, instance_id: str, stream: str | None, correlation_id: str
    ) -> str | None:
        value = await self._pool.fetchval(
            COLLAPSE_ID_SQL, owner_id, instance_id, stream, correlation_id
        )
        return str(value) if value else None

    async def newer_in_chain(self, delivery: PushDelivery) -> str | None:
        notification = delivery.notification
        if not notification.apns_collapse_id:
            return None
        value = await self._pool.fetchval(
            NEWER_IN_CHAIN_SQL,
            notification.owner_id,
            notification.instance_id,
            notification.apns_collapse_id,
            notification.id,
            delivery.created_at,
            notification.seq,
        )
        return str(value) if value else None

    async def rate_usage_since(
        self, owner_id: str, since: datetime, *, passive_weight: float
    ) -> float:
        value = await self._pool.fetchval(RATE_USAGE_SQL, owner_id, since, float(passive_weight))
        return float(value or 0)

    async def sounding_in_stream_since(self, owner_id: str, stream: str, since: datetime) -> int:
        return int(await self._pool.fetchval(SOUNDING_IN_STREAM_SQL, owner_id, stream, since) or 0)

    async def count_by_tenant(self) -> dict[str, dict[str, int]]:
        counts: dict[str, dict[str, int]] = {}
        for row in await self._pool.fetch(COUNT_BY_TENANT_SQL):
            counts.setdefault(row["tenant"], {})[row["status"]] = int(row["n"])
        return counts

    async def prune_settled(self, before: datetime) -> int:
        result = await self._pool.execute(PRUNE_SQL, before)
        return int(result.rsplit(" ", 1)[-1])
