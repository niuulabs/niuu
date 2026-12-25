"""PostgreSQL adapters for Forge notifications: the feed, rules, the delivery outbox
and durable image copies.

Raw asyncpg SQL. The repositories live together because the projection writes
across these tables in one transaction: a notification is committed only with its
scheduled deliveries and, when it carries an image, its pending image copy
(committed ⇒ scheduled).
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import asyncpg

from niuu.domain.notifications import (
    NotificationImageRef,
    NotificationImageSourceKind,
    NotificationSpeak,
)
from volundr.adapters.outbound._jsonb import dumps_jsonb, scrub_text
from volundr.domain.notification_ports import (
    NotificationDeliveryRepository,
    NotificationImageRepository,
    NotificationRepository,
    NotificationRuleRepository,
)
from volundr.domain.notifications import (
    COPY_OF_KEY,
    ClaimedDelivery,
    DeliveryStatus,
    Notification,
    NotificationCandidate,
    NotificationDelivery,
    NotificationImage,
    NotificationImageContent,
    NotificationImageState,
    NotificationImageVariant,
    NotificationNotFoundError,
    NotificationPage,
    NotificationQuery,
    NotificationReadStateConflictError,
    NotificationRule,
    NotificationRuleMatch,
    NotificationScope,
    NotificationStoreUnavailableError,
    PendingNotificationImage,
    ProcessedNotificationImage,
    ReadWatermark,
    rule_owner_keys,
    rules_matching,
)

# Connection-level failures: the projection did not commit and a retry is safe.
_UNAVAILABLE_ERRORS: tuple[type[BaseException], ...] = (
    asyncpg.PostgresConnectionError,
    asyncpg.InterfaceError,
    asyncpg.exceptions.CannotConnectNowError,
    asyncpg.exceptions.TooManyConnectionsError,
    ConnectionError,
    TimeoutError,
)

# Serializes seq allocation with commit: every projection transaction takes this
# lock before inserting, so seqs become visible in increasing order and a reader
# paging ``after=<seq>`` can never skip a row that commits late.
FEED_ORDER_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtext('forge_notifications.feed_order'))"

INSERT_NOTIFICATION_SQL = """INSERT INTO forge_notifications
    (id, dedupe_key, session_id, session_seq, session_name, owner_id, tenant_id,
     project_id, kind, severity, source, title, body, links, engine, model,
     correlation_id, metadata, speak_text, speak_priority, created_at)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14::jsonb, $15, $16,
        $17, $18::jsonb, $19, $20, clock_timestamp())
ON CONFLICT (dedupe_key) DO NOTHING
RETURNING *"""

SELECT_RULES_FOR_OWNERS_SQL = """SELECT * FROM forge_notification_rules
WHERE owner_id = ANY($1::text[]) AND enabled
ORDER BY created_at, id
FOR SHARE"""

INSERT_IMAGE_SQL = """INSERT INTO forge_notification_images
    (notification_id, source_kind, source_ref, alt)
VALUES ($1, $2, $3, $4)
ON CONFLICT (notification_id) DO NOTHING"""

# Image state for a page of notifications; never the bytes.
SELECT_IMAGE_STATES_SQL = """SELECT notification_id, state, alt, mime, width, height, error
FROM forge_notification_images
WHERE notification_id = ANY($1::uuid[])"""

INSERT_DELIVERY_SQL = """INSERT INTO forge_notification_deliveries
    (id, notification_id, rule_id, sink)
VALUES ($1, $2, $3, $4)
ON CONFLICT (notification_id, rule_id) DO NOTHING"""

CLAIM_DUE_SQL = """WITH due AS (
    SELECT id FROM forge_notification_deliveries
    WHERE status IN ('pending', 'failed', 'claimed') AND next_attempt_at <= now()
    ORDER BY next_attempt_at, created_at
    FOR UPDATE SKIP LOCKED
    LIMIT $1
)
UPDATE forge_notification_deliveries d
SET status = 'claimed',
    attempts = d.attempts + 1,
    lease_until = now() + make_interval(secs => $2::double precision),
    next_attempt_at = now() + make_interval(secs => $2::double precision),
    updated_at = now()
FROM due
WHERE d.id = due.id
RETURNING d.*"""

_SETTLE_GUARD = "WHERE id = $1 AND attempts = $2 AND status = 'claimed'"


def _json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, str):
        return json.loads(value)
    return value


def row_to_notification(row: asyncpg.Record | dict) -> Notification:
    return Notification(
        id=row["id"],
        seq=row["seq"],
        dedupe_key=row["dedupe_key"],
        session_id=row["session_id"],
        session_seq=row["session_seq"],
        session_name=row["session_name"],
        owner_id=row["owner_id"],
        tenant_id=row["tenant_id"],
        project_id=row["project_id"],
        kind=row["kind"],
        severity=row["severity"],
        source=row["source"],
        title=row["title"],
        body=row["body"],
        links=_json(row["links"], []),
        engine=row["engine"],
        model=row["model"],
        correlation_id=row["correlation_id"],
        metadata=_json(row["metadata"], {}),
        created_at=row["created_at"],
        speak=_speak(row),
        # .get: rows from the migrated table always carry these (000098).
        resolved_at=row.get("resolved_at"),
        resolved_by_notification_id=row.get("resolved_by_notification_id"),
        resolution=row.get("resolution"),
    )


def _speak(row: asyncpg.Record | dict) -> NotificationSpeak | None:
    if row["speak_text"] is None:
        return None
    return NotificationSpeak(text=row["speak_text"], priority=row["speak_priority"])


def row_to_image(row: asyncpg.Record | dict) -> NotificationImage:
    return NotificationImage(
        state=NotificationImageState(row["state"]),
        alt=row["alt"],
        mime=row["mime"],
        width=row["width"],
        height=row["height"],
        error=row["error"],
    )


async def attach_images(
    executor: asyncpg.Pool | asyncpg.Connection, notifications: list[Notification]
) -> list[Notification]:
    """Return ``notifications`` with their image state (one query for the whole page)."""
    if not notifications:
        return notifications
    rows = await executor.fetch(
        SELECT_IMAGE_STATES_SQL, [notification.id for notification in notifications]
    )
    images = {row["notification_id"]: row_to_image(row) for row in rows}
    return [
        notification.model_copy(update={"image": images[notification.id]})
        if notification.id in images
        else notification
        for notification in notifications
    ]


def row_to_rule(row: asyncpg.Record | dict) -> NotificationRule:
    return NotificationRule(
        id=row["id"],
        owner_id=row["owner_id"],
        name=row["name"],
        enabled=row["enabled"],
        match=NotificationRuleMatch.model_validate(_json(row["match"], {})),
        sink=row["sink"],
        integration_connection_id=row["integration_connection_id"],
        config=_json(row["config"], {}),
        quiet_hours=_json(row["quiet_hours"], None),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def row_to_delivery(row: asyncpg.Record | dict) -> NotificationDelivery:
    return NotificationDelivery(
        id=row["id"],
        notification_id=row["notification_id"],
        rule_id=row["rule_id"],
        sink=row["sink"],
        status=DeliveryStatus(row["status"]),
        attempts=row["attempts"],
        next_attempt_at=row["next_attempt_at"],
        lease_until=row["lease_until"],
        last_error=row["last_error"],
        delivered_at=row["delivered_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _candidate_args(candidate: NotificationCandidate) -> tuple:
    links = [link.model_dump(mode="json") for link in candidate.links]
    return (
        candidate.id,
        scrub_text(candidate.dedupe_key),
        candidate.session_id,
        candidate.session_seq,
        scrub_text(candidate.session_name),
        scrub_text(candidate.owner_id),
        scrub_text(candidate.tenant_id),
        scrub_text(candidate.project_id),
        candidate.kind.value,
        candidate.severity.value,
        candidate.source.value,
        scrub_text(candidate.title),
        scrub_text(candidate.body),
        dumps_jsonb(links),
        scrub_text(candidate.engine),
        scrub_text(candidate.model),
        scrub_text(candidate.correlation_id),
        dumps_jsonb(candidate.metadata),
        scrub_text(candidate.speak.text) if candidate.speak is not None else None,
        candidate.speak.priority.value if candidate.speak is not None else None,
    )


#: Whether a ``forge_notifications`` row is an original, not somebody's recipient copy.
NOT_A_COPY_SQL = f"metadata->>'{COPY_OF_KEY}' IS NULL"


def scope_clause(
    scope: NotificationScope, params: list[Any], *, not_a_copy: str = NOT_A_COPY_SQL
) -> str:
    """SQL predicate for a reader's scope, mirroring ``notification_visible_to``.

    ``not_a_copy`` says how a row is known not to be about a recipient copy, for a table
    that only names the notification.
    """
    if scope.everyone:
        return "TRUE"
    params.append(scope.user_id)
    user = f"${len(params)}"
    if not scope.is_admin:
        return f"owner_id = {user}"
    params.append(scope.tenant_id)
    tenant = f"${len(params)}"
    # Another person's recipient copy stays theirs: the admin sees the original.
    return f"(owner_id = {user} OR (COALESCE(tenant_id, '') IN ('', {tenant}) AND {not_a_copy}))"


def feed_sql(
    scope: NotificationScope, query: NotificationQuery, *, read_through_seq: int
) -> tuple[str, list[Any]]:
    """Build the parameterized feed query (one extra row detects a further page)."""
    params: list[Any] = []
    conditions = [scope_clause(scope, params)]

    def bind(value: Any) -> str:
        params.append(value)
        return f"${len(params)}"

    if query.owner_id is not None:
        conditions.append(f"owner_id = {bind(query.owner_id)}")
    if query.kinds:
        conditions.append(f"kind = ANY({bind([k.value for k in query.kinds])}::text[])")
    if query.severities():
        severities = [s.value for s in query.severities()]
        conditions.append(f"severity = ANY({bind(severities)}::text[])")
    if query.sources:
        conditions.append(f"source = ANY({bind([s.value for s in query.sources])}::text[])")
    if query.session_id is not None:
        conditions.append(f"session_id = {bind(query.session_id)}")
    if query.project_id is not None:
        conditions.append(f"project_id = {bind(query.project_id)}")
    if query.unread is not None:
        through = bind(read_through_seq)
        reader = bind(scope.user_id)
        acknowledged = (
            "EXISTS (SELECT 1 FROM forge_notification_reads r "
            f"WHERE r.notification_id = forge_notifications.id AND r.user_id = {reader})"
        )
        if query.unread:
            conditions.append(f"(seq > {through} AND NOT {acknowledged})")
        else:
            conditions.append(f"(seq <= {through} OR {acknowledged})")
    if query.unresolved is not None:
        conditions.append("resolved_at IS NULL" if query.unresolved else "resolved_at IS NOT NULL")
    if query.ids:
        conditions.append(f"id = ANY({bind(list(query.ids))}::uuid[])")
    if query.before is not None:
        conditions.append(f"seq < {bind(query.before)}")
    if query.after is not None:
        conditions.append(f"seq > {bind(query.after)}")
    order = "ASC" if query.ascending else "DESC"
    limit = bind(query.limit + 1)
    sql = (
        "SELECT * FROM forge_notifications WHERE "
        + " AND ".join(conditions)
        + f" ORDER BY seq {order} LIMIT {limit}"
    )
    return sql, params


class PostgresNotificationRepository(NotificationRepository):
    """The feed, the projection transaction and per-reader watermarks."""

    def __init__(self, pool: asyncpg.Pool, **_extra: object) -> None:
        self._pool = pool

    async def project(self, candidates: list[NotificationCandidate]) -> list[Notification]:
        if not candidates:
            return []
        try:
            return await self._project(candidates)
        except _UNAVAILABLE_ERRORS as exc:
            raise NotificationStoreUnavailableError(str(exc) or type(exc).__name__) from exc

    async def _project(self, candidates: list[NotificationCandidate]) -> list[Notification]:
        created: list[Notification] = []
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(FEED_ORDER_LOCK_SQL)
                for candidate in candidates:
                    row = await conn.fetchrow(INSERT_NOTIFICATION_SQL, *_candidate_args(candidate))
                    if row is None:
                        continue
                    notification = row_to_notification(row)
                    if candidate.image is not None:
                        notification = await self._schedule_image(
                            conn, notification, candidate.image
                        )
                    created.append(notification)
                if created:
                    await self._schedule_deliveries(conn, created)
        return sorted(created, key=lambda notification: notification.seq)

    @staticmethod
    async def _schedule_image(
        conn: asyncpg.Connection, notification: Notification, image: NotificationImageRef
    ) -> Notification:
        """Record the image copy still to make, in the notification's own transaction."""
        await conn.execute(
            INSERT_IMAGE_SQL,
            notification.id,
            image.source_kind.value,
            scrub_text(image.source_ref),
            scrub_text(image.alt),
        )
        pending = NotificationImage(state=NotificationImageState.PENDING, alt=image.alt)
        return notification.model_copy(update={"image": pending})

    @staticmethod
    async def _schedule_deliveries(
        conn: asyncpg.Connection, notifications: list[Notification]
    ) -> None:
        owners = sorted({key for n in notifications for key in rule_owner_keys(n)})
        rows = await conn.fetch(SELECT_RULES_FOR_OWNERS_SQL, owners)
        rules = [row_to_rule(row) for row in rows]
        args = [
            (uuid4(), notification.id, rule.id, rule.sink)
            for notification in notifications
            for rule in rules_matching(notification, rules)
        ]
        if args:
            await conn.executemany(INSERT_DELIVERY_SQL, args)

    async def get(self, notification_id: UUID) -> Notification | None:
        row = await self._pool.fetchrow(
            "SELECT * FROM forge_notifications WHERE id = $1", notification_id
        )
        if row is None:
            return None
        [notification] = await attach_images(self._pool, [row_to_notification(row)])
        return notification

    async def list_feed(
        self,
        scope: NotificationScope,
        query: NotificationQuery,
        *,
        read_through_seq: int,
    ) -> NotificationPage:
        sql, params = feed_sql(scope, query, read_through_seq=read_through_seq)
        rows = await self._pool.fetch(sql, *params)
        items = await attach_images(
            self._pool, [row_to_notification(row) for row in rows[: query.limit]]
        )
        more = len(rows) > query.limit
        next_before = items[-1].seq if more and not query.ascending else None
        return NotificationPage(items=items, next_before=next_before)

    async def list_for_session(
        self, session_id: UUID, *, after: int, limit: int, reader: str | None = None
    ) -> list[Notification]:
        rows = await self._pool.fetch(
            f"""SELECT * FROM forge_notifications n
               WHERE n.session_id = $1 AND n.seq > $2
               AND ($4::text IS NULL OR (
                   (n.metadata->>'{COPY_OF_KEY}' IS NULL OR n.owner_id = $4)
                   AND NOT EXISTS (
                       SELECT 1 FROM forge_notifications c
                       WHERE c.session_id = n.session_id
                       AND c.metadata->>'{COPY_OF_KEY}' = n.id::text
                       AND c.owner_id = $4)))
               ORDER BY n.seq ASC LIMIT $3""",
            session_id,
            after,
            limit,
            reader,
        )
        return await attach_images(self._pool, [row_to_notification(row) for row in rows])

    async def list_copies(self, original_ids: list[UUID]) -> list[Notification]:
        if not original_ids:
            return []
        rows = await self._pool.fetch(
            f"""SELECT * FROM forge_notifications
               WHERE metadata->>'{COPY_OF_KEY}' = ANY($1::text[])
               ORDER BY seq ASC""",
            [str(original_id) for original_id in original_ids],
        )
        return await attach_images(self._pool, [row_to_notification(row) for row in rows])

    async def copy_recipients(self, session_id: UUID) -> list[str]:
        rows = await self._pool.fetch(
            f"""SELECT DISTINCT owner_id FROM forge_notifications
               WHERE session_id = $1 AND metadata->>'{COPY_OF_KEY}' IS NOT NULL
               ORDER BY owner_id""",
            session_id,
        )
        return [row["owner_id"] for row in rows]

    async def feed_counts(
        self, scope: NotificationScope, *, read_through_seq: int
    ) -> tuple[int, int]:
        params: list[Any] = []
        clause = scope_clause(scope, params)
        params.append(read_through_seq)
        through = f"${len(params)}"
        params.append(scope.user_id)
        reader = f"${len(params)}"
        row = await self._pool.fetchrow(
            f"""SELECT
                (SELECT COALESCE(MAX(seq), 0) FROM forge_notifications WHERE {clause})
                    AS head_seq,
                (SELECT COUNT(*) FROM forge_notifications WHERE {clause} AND seq > {through}
                 AND NOT EXISTS (SELECT 1 FROM forge_notification_reads r
                     WHERE r.notification_id = forge_notifications.id AND r.user_id = {reader}))
                    AS unread_count""",
            *params,
        )
        return int(row["head_seq"]), int(row["unread_count"])

    async def get_watermark(self, user_id: str) -> ReadWatermark:
        row = await self._pool.fetchrow(
            """SELECT read_through_seq, revision FROM forge_notification_read_states
               WHERE user_id = $1""",
            user_id,
        )
        if row is None:
            return ReadWatermark()
        return ReadWatermark(read_through_seq=row["read_through_seq"], revision=row["revision"])

    async def advance_watermark(
        self, user_id: str, *, read_through_seq: int, expected_revision: int
    ) -> ReadWatermark:
        if expected_revision == 0:
            # First write for this reader. A concurrent first write that already
            # inserted the row has revision >= 1, so the guarded upsert refuses it.
            row = await self._pool.fetchrow(
                """INSERT INTO forge_notification_read_states
                       (user_id, read_through_seq, revision, updated_at)
                   VALUES ($1, $2, 1, now())
                   ON CONFLICT (user_id) DO UPDATE
                   SET read_through_seq = GREATEST(
                           forge_notification_read_states.read_through_seq,
                           EXCLUDED.read_through_seq),
                       revision = forge_notification_read_states.revision + 1,
                       updated_at = now()
                   WHERE forge_notification_read_states.revision = 0
                   RETURNING read_through_seq, revision""",
                user_id,
                read_through_seq,
            )
        else:
            row = await self._pool.fetchrow(
                """UPDATE forge_notification_read_states
                   SET read_through_seq = GREATEST(read_through_seq, $2),
                       revision = revision + 1,
                       updated_at = now()
                   WHERE user_id = $1 AND revision = $3
                   RETURNING read_through_seq, revision""",
                user_id,
                read_through_seq,
                expected_revision,
            )
        if row is None:
            raise NotificationReadStateConflictError(
                "Notification read state changed; refresh before changing it"
            )
        return ReadWatermark(read_through_seq=row["read_through_seq"], revision=row["revision"])

    async def read_ids(self, user_id: str, notification_ids: list[UUID]) -> set[UUID]:
        if not notification_ids:
            return set()
        rows = await self._pool.fetch(
            "SELECT notification_id FROM forge_notification_reads "
            "WHERE user_id = $1 AND notification_id = ANY($2::uuid[])",
            user_id,
            notification_ids,
        )
        return {row["notification_id"] for row in rows}

    async def read_by_owners(self, notifications: list[Notification]) -> set[UUID]:
        if not notifications:
            return set()
        rows = await self._pool.fetch(
            """SELECT p.id FROM unnest($1::uuid[], $2::text[], $3::bigint[]) AS p(id, owner, seq)
               LEFT JOIN forge_notification_read_states s ON s.user_id = p.owner
               WHERE p.seq <= COALESCE(s.read_through_seq, 0)
                  OR EXISTS (SELECT 1 FROM forge_notification_reads r
                             WHERE r.notification_id = p.id AND r.user_id = p.owner)""",
            [n.id for n in notifications],
            [n.owner_id for n in notifications],
            [n.seq for n in notifications],
        )
        return {row["id"] for row in rows}

    async def owner_unread_counts(self, owner_ids: list[str]) -> dict[str, int]:
        if not owner_ids:
            return {}
        rows = await self._pool.fetch(
            """SELECT n.owner_id, COUNT(*) AS unread FROM forge_notifications n
               LEFT JOIN forge_notification_read_states s ON s.user_id = n.owner_id
               WHERE n.owner_id = ANY($1::text[])
                 AND n.seq > COALESCE(s.read_through_seq, 0)
                 AND NOT EXISTS (SELECT 1 FROM forge_notification_reads r
                                 WHERE r.notification_id = n.id AND r.user_id = n.owner_id)
               GROUP BY n.owner_id""",
            owner_ids,
        )
        counts = {owner: 0 for owner in owner_ids}
        counts.update({row["owner_id"]: int(row["unread"]) for row in rows})
        return counts

    async def resolve(
        self,
        owner_id: str,
        notification_ids: list[UUID],
        *,
        resolved_at: datetime,
        resolved_by: UUID | None,
        resolution: str | None,
    ) -> list[Notification]:
        if not notification_ids:
            return []
        rows = await self._pool.fetch(
            "UPDATE forge_notifications SET resolved_at = $3, "
            "resolved_by_notification_id = $4, resolution = $5 "
            "WHERE owner_id = $1 AND id = ANY($2::uuid[]) AND resolved_at IS NULL "
            "RETURNING id",
            owner_id,
            notification_ids,
            resolved_at,
            resolved_by,
            scrub_text(resolution) if resolution is not None else None,
        )
        return await self._reread([row["id"] for row in rows])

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
        problems = (
            " AND (kind IN ('attention', 'error') OR severity = 'critical')"
            if problems_only
            else ""
        )
        rows = await self._pool.fetch(
            "UPDATE forge_notifications SET resolved_at = $4, "
            "resolved_by_notification_id = $5 "
            "WHERE owner_id = $1 AND correlation_id = $2 AND seq < $3 "
            "AND resolved_at IS NULL" + problems + " RETURNING id",
            owner_id,
            correlation_id,
            before_seq,
            resolved_at,
            resolved_by,
        )
        return await self._reread([row["id"] for row in rows])

    async def latest_milestone_seqs(self, session_ids: list[UUID]) -> dict[UUID, int]:
        if not session_ids:
            return {}
        rows = await self._pool.fetch(
            "SELECT session_id, max(seq) AS seq FROM forge_notifications "
            "WHERE kind = 'milestone' AND session_id = ANY($1::uuid[]) GROUP BY session_id",
            session_ids,
        )
        return {row["session_id"]: row["seq"] for row in rows}

    async def _reread(self, notification_ids: list[UUID]) -> list[Notification]:
        """The rows again with their image state, in feed order."""
        found = [await self.get(notification_id) for notification_id in notification_ids]
        return sorted((n for n in found if n is not None), key=lambda n: n.seq)

    async def mark_read(self, user_id: str, notification_id: UUID) -> None:
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "INSERT INTO forge_notification_read_states (user_id) VALUES ($1) "
                    "ON CONFLICT (user_id) DO NOTHING",
                    user_id,
                )
                # Serialize with watermark CAS and other item acknowledgements. A retry
                # inserts no second mark and changes neither revision nor unread count.
                await conn.fetchrow(
                    "SELECT revision FROM forge_notification_read_states "
                    "WHERE user_id = $1 FOR UPDATE",
                    user_id,
                )
                try:
                    inserted = await conn.fetchrow(
                        "INSERT INTO forge_notification_reads (user_id, notification_id) "
                        "VALUES ($1, $2) ON CONFLICT DO NOTHING RETURNING notification_id",
                        user_id,
                        notification_id,
                    )
                except asyncpg.exceptions.ForeignKeyViolationError as exc:
                    raise NotificationNotFoundError(
                        f"Notification not found: {notification_id}"
                    ) from exc
                if inserted is not None:
                    await conn.execute(
                        "UPDATE forge_notification_read_states SET revision = revision + 1, "
                        "updated_at = now() WHERE user_id = $1",
                        user_id,
                    )


def _rule_args(rule: NotificationRule) -> tuple:
    return (
        rule.id,
        rule.owner_id,
        scrub_text(rule.name),
        rule.enabled,
        dumps_jsonb(rule.match.model_dump(mode="json")),
        rule.sink,
        rule.integration_connection_id,
        dumps_jsonb(rule.config),
        dumps_jsonb(rule.quiet_hours.model_dump(mode="json")) if rule.quiet_hours else None,
    )


class PostgresNotificationRuleRepository(NotificationRuleRepository):
    """Owner-scoped delivery rules."""

    def __init__(self, pool: asyncpg.Pool, **_extra: object) -> None:
        self._pool = pool

    async def list_for_owner(self, owner_id: str) -> list[NotificationRule]:
        rows = await self._pool.fetch(
            """SELECT * FROM forge_notification_rules
               WHERE owner_id = $1 ORDER BY created_at, id""",
            owner_id,
        )
        return [row_to_rule(row) for row in rows]

    async def list_enabled_for_owner(self, owner_id: str) -> list[NotificationRule]:
        rows = await self._pool.fetch(
            """SELECT * FROM forge_notification_rules
               WHERE owner_id = $1 AND enabled ORDER BY created_at, id""",
            owner_id,
        )
        return [row_to_rule(row) for row in rows]

    async def list_for_sink(self, sink: str) -> list[NotificationRule]:
        rows = await self._pool.fetch(
            """SELECT * FROM forge_notification_rules
               WHERE sink = $1 AND integration_connection_id IS NULL
               ORDER BY created_at, id""",
            sink,
        )
        return [row_to_rule(row) for row in rows]

    async def get(self, owner_id: str, rule_id: UUID) -> NotificationRule | None:
        row = await self._pool.fetchrow(
            "SELECT * FROM forge_notification_rules WHERE id = $1 AND owner_id = $2",
            rule_id,
            owner_id,
        )
        if row is None:
            return None
        return row_to_rule(row)

    async def create(self, rule: NotificationRule) -> NotificationRule:
        row = await self._pool.fetchrow(
            """INSERT INTO forge_notification_rules
                   (id, owner_id, name, enabled, match, sink, integration_connection_id,
                    config, quiet_hours, created_at, updated_at)
               VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7, $8::jsonb, $9::jsonb, $10, $11)
               RETURNING *""",
            *_rule_args(rule),
            rule.created_at,
            rule.updated_at,
        )
        return row_to_rule(row)

    async def create_if_absent(self, rule: NotificationRule) -> NotificationRule | None:
        row = await self._pool.fetchrow(
            """INSERT INTO forge_notification_rules
                   (id, owner_id, name, enabled, match, sink, integration_connection_id,
                    config, quiet_hours, created_at, updated_at)
               VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7, $8::jsonb, $9::jsonb, $10, $11)
               ON CONFLICT (id) DO NOTHING
               RETURNING *""",
            *_rule_args(rule),
            rule.created_at,
            rule.updated_at,
        )
        if row is None:
            return None
        return row_to_rule(row)

    async def update(self, rule: NotificationRule) -> NotificationRule | None:
        row = await self._pool.fetchrow(
            """UPDATE forge_notification_rules
               SET name = $3, enabled = $4, match = $5::jsonb, sink = $6,
                   integration_connection_id = $7, config = $8::jsonb,
                   quiet_hours = $9::jsonb, updated_at = $10
               WHERE id = $1 AND owner_id = $2
               RETURNING *""",
            *_rule_args(rule),
            rule.updated_at,
        )
        if row is None:
            return None
        return row_to_rule(row)

    async def delete(self, owner_id: str, rule_id: UUID) -> bool:
        result = await self._pool.execute(
            "DELETE FROM forge_notification_rules WHERE id = $1 AND owner_id = $2",
            rule_id,
            owner_id,
        )
        return result == "DELETE 1"


class PostgresNotificationDeliveryRepository(NotificationDeliveryRepository):
    """The delivery outbox: lease-based claims and fenced settles."""

    def __init__(self, pool: asyncpg.Pool, *, max_error_chars: int, **_extra: object) -> None:
        if max_error_chars < 1:
            raise ValueError("max_error_chars must be at least 1")
        self._pool = pool
        self._max_error_chars = max_error_chars

    async def claim_due(self, *, limit: int, lease_seconds: float) -> list[ClaimedDelivery]:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                rows = await conn.fetch(CLAIM_DUE_SQL, limit, float(lease_seconds))
                if not rows:
                    return []
                deliveries = [row_to_delivery(row) for row in rows]
                notification_rows = await conn.fetch(
                    "SELECT * FROM forge_notifications WHERE id = ANY($1::uuid[])",
                    [delivery.notification_id for delivery in deliveries],
                )
                rule_rows = await conn.fetch(
                    "SELECT * FROM forge_notification_rules WHERE id = ANY($1::uuid[])",
                    [delivery.rule_id for delivery in deliveries],
                )
        notifications = {row["id"]: row_to_notification(row) for row in notification_rows}
        rules = {row["id"]: row_to_rule(row) for row in rule_rows}
        # FKs cascade on delete and the claim held row locks, so every claimed row's
        # notification and rule exist in the same snapshot.
        claimed = [
            ClaimedDelivery(
                delivery=delivery,
                notification=notifications[delivery.notification_id],
                rule=rules[delivery.rule_id],
            )
            for delivery in deliveries
        ]
        claimed.sort(key=lambda item: (item.delivery.created_at, item.notification.seq))
        return claimed

    async def mark_delivered(self, delivery: NotificationDelivery) -> bool:
        result = await self._pool.execute(
            f"""UPDATE forge_notification_deliveries
                SET status = 'delivered', delivered_at = now(), lease_until = NULL,
                    last_error = NULL, updated_at = now()
                {_SETTLE_GUARD}""",
            delivery.id,
            delivery.attempts,
        )
        return result == "UPDATE 1"

    async def mark_failed(
        self, delivery: NotificationDelivery, *, error: str, retry_at: datetime | None
    ) -> bool:
        status = DeliveryStatus.FAILED if retry_at is not None else DeliveryStatus.DEAD
        result = await self._pool.execute(
            f"""UPDATE forge_notification_deliveries
                SET status = $3, next_attempt_at = COALESCE($4, next_attempt_at),
                    lease_until = NULL, last_error = $5, updated_at = now()
                {_SETTLE_GUARD}""",
            delivery.id,
            delivery.attempts,
            status.value,
            retry_at,
            scrub_text(error[: self._max_error_chars]),
        )
        return result == "UPDATE 1"

    async def mark_suppressed(self, delivery: NotificationDelivery, *, reason: str) -> bool:
        result = await self._pool.execute(
            f"""UPDATE forge_notification_deliveries
                SET status = 'suppressed', lease_until = NULL, last_error = $3,
                    updated_at = now()
                {_SETTLE_GUARD}""",
            delivery.id,
            delivery.attempts,
            scrub_text(reason[: self._max_error_chars]),
        )
        return result == "UPDATE 1"

    async def list_for_notification(self, notification_id: UUID) -> list[NotificationDelivery]:
        rows = await self._pool.fetch(
            """SELECT * FROM forge_notification_deliveries
               WHERE notification_id = $1 ORDER BY created_at, id""",
            notification_id,
        )
        return [row_to_delivery(row) for row in rows]

    async def count_delivered_since(self, rule_id: UUID, since: datetime) -> int:
        count = await self._pool.fetchval(
            """SELECT COUNT(*) FROM forge_notification_deliveries
               WHERE rule_id = $1 AND status = 'delivered' AND delivered_at >= $2""",
            rule_id,
            since,
        )
        return int(count or 0)


CLAIM_PENDING_IMAGES_SQL = """WITH due AS (
    SELECT notification_id FROM forge_notification_images
    WHERE state = 'pending' AND (lease_until IS NULL OR lease_until <= now())
    ORDER BY created_at
    FOR UPDATE SKIP LOCKED
    LIMIT $1
)
UPDATE forge_notification_images i
SET attempts = i.attempts + 1,
    lease_until = now() + make_interval(secs => $2::double precision),
    updated_at = now()
FROM due, forge_notifications n
WHERE i.notification_id = due.notification_id AND n.id = i.notification_id
RETURNING i.notification_id, i.source_kind, i.source_ref, i.alt, i.attempts, n.session_id"""

MARK_IMAGE_READY_SQL = """UPDATE forge_notification_images
SET state = 'ready', mime = $3, width = $4, height = $5, content = $6,
    thumbnail_mime = $7, thumbnail_width = $8, thumbnail_height = $9, thumbnail = $10,
    error = NULL, lease_until = NULL, updated_at = now()
WHERE notification_id = $1 AND attempts = $2 AND state = 'pending'"""

MARK_IMAGE_FAILED_SQL = """UPDATE forge_notification_images
SET state = 'failed', error = $3, lease_until = NULL, updated_at = now()
WHERE notification_id = $1 AND attempts = $2 AND state = 'pending'"""

_IMAGE_CONTENT_SQL = {
    NotificationImageVariant.ORIGINAL: (
        "SELECT mime, content FROM forge_notification_images "
        "WHERE notification_id = $1 AND state = 'ready'"
    ),
    NotificationImageVariant.THUMB: (
        "SELECT thumbnail_mime AS mime, thumbnail AS content FROM forge_notification_images "
        "WHERE notification_id = $1 AND state = 'ready'"
    ),
}


def row_to_pending_image(row: asyncpg.Record | dict) -> PendingNotificationImage:
    kind = NotificationImageSourceKind(row["source_kind"])
    return PendingNotificationImage(
        notification_id=row["notification_id"],
        session_id=row["session_id"],
        ref=NotificationImageRef.model_validate({kind.value: row["source_ref"], "alt": row["alt"]}),
        attempts=row["attempts"],
    )


class PostgresNotificationImageRepository(NotificationImageRepository):
    """Durable image copies: lease-based claims, fenced settles and the stored bytes."""

    def __init__(self, pool: asyncpg.Pool, *, max_error_chars: int, **_extra: object) -> None:
        if max_error_chars < 1:
            raise ValueError("max_error_chars must be at least 1")
        self._pool = pool
        self._max_error_chars = max_error_chars

    async def claim_pending(
        self, *, limit: int, lease_seconds: float
    ) -> list[PendingNotificationImage]:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        rows = await self._pool.fetch(CLAIM_PENDING_IMAGES_SQL, limit, float(lease_seconds))
        return [row_to_pending_image(row) for row in rows]

    async def mark_ready(
        self, pending: PendingNotificationImage, image: ProcessedNotificationImage
    ) -> bool:
        result = await self._pool.execute(
            MARK_IMAGE_READY_SQL,
            pending.notification_id,
            pending.attempts,
            image.mime,
            image.width,
            image.height,
            image.content,
            image.thumbnail_mime,
            image.thumbnail_width,
            image.thumbnail_height,
            image.thumbnail,
        )
        return result == "UPDATE 1"

    async def mark_failed(self, pending: PendingNotificationImage, *, error: str) -> bool:
        result = await self._pool.execute(
            MARK_IMAGE_FAILED_SQL,
            pending.notification_id,
            pending.attempts,
            scrub_text(error[: self._max_error_chars]),
        )
        return result == "UPDATE 1"

    async def get_content(
        self, notification_id: UUID, variant: NotificationImageVariant
    ) -> NotificationImageContent | None:
        row = await self._pool.fetchrow(_IMAGE_CONTENT_SQL[variant], notification_id)
        if row is None:
            return None
        return NotificationImageContent(mime=row["mime"], content=bytes(row["content"]))
