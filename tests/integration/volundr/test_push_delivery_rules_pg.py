"""LEX-3067 against a real PostgreSQL: migration 000134 and the spoken report's SQL.

Each test runs in one transaction that is rolled back.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from tests.integration.pool_wrapper import TransactionalPool
from volundr.adapters.outbound.postgres_notifications import PostgresNotificationRepository

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

MIGRATIONS = Path(__file__).resolve().parents[3] / "migrations"
UP = (MIGRATIONS / "000134_forge_push_delivery_rules.up.sql").read_text()
DOWN = (MIGRATIONS / "000134_forge_push_delivery_rules.down.sql").read_text()


async def _columns(pool: TransactionalPool, table: str) -> dict[str, tuple[str, str]]:
    rows = await pool.fetch(
        """SELECT column_name, data_type, is_nullable
           FROM information_schema.columns WHERE table_name = $1""",
        table,
    )
    return {row["column_name"]: (row["data_type"], row["is_nullable"]) for row in rows}


async def _constraint(pool: TransactionalPool) -> bool:
    return bool(
        await pool.fetchval(
            "SELECT 1 FROM pg_constraint WHERE conname = 'forge_push_deliveries_level_check'"
        )
    )


async def _notification(pool: TransactionalPool, owner: str = "dev-user") -> str:
    notification_id = uuid4()
    await pool.execute(
        """INSERT INTO forge_notifications
               (id, dedupe_key, owner_id, kind, severity, source, title, speak_text,
                speak_priority)
           VALUES ($1, $2, $3, 'milestone', 'info', 'agent', 'Synthetic', 'Synthetic words',
                   'now')""",
        notification_id,
        f"lex3067:{notification_id}",
        owner,
    )
    return notification_id


class TestMigration:
    async def test_schema(self, txn_pool):
        assert (await _columns(txn_pool, "forge_notifications"))["spoken_at"] == (
            "timestamp with time zone",
            "YES",
        )
        assert (await _columns(txn_pool, "forge_push_deliveries"))["level"] == (
            "character varying",
            "YES",
        )
        assert await _constraint(txn_pool)

    async def test_up_down_up(self, txn_pool):
        await txn_pool.execute(UP)  # idempotent on the migrated schema
        await txn_pool.execute(DOWN)
        assert "spoken_at" not in await _columns(txn_pool, "forge_notifications")
        assert "level" not in await _columns(txn_pool, "forge_push_deliveries")
        assert not await _constraint(txn_pool)
        await txn_pool.execute(DOWN)  # idempotent too
        await txn_pool.execute(UP)
        await txn_pool.execute(UP)
        assert "spoken_at" in await _columns(txn_pool, "forge_notifications")
        assert "level" in await _columns(txn_pool, "forge_push_deliveries")
        assert await _constraint(txn_pool)


class TestMarkSpoken:
    async def test_the_first_report_wins_and_only_for_the_owner(self, txn_pool):
        repository = PostgresNotificationRepository(txn_pool)  # type: ignore[arg-type]
        notification_id = await _notification(txn_pool)
        first = datetime(2026, 12, 9, 14, 2, tzinfo=UTC)

        assert (
            await repository.mark_spoken("someone-else", notification_id, spoken_at=first) is None
        )
        changed = await repository.mark_spoken("dev-user", notification_id, spoken_at=first)
        assert changed is not None and changed.spoken_at == first
        again = datetime(2026, 12, 9, 14, 5, tzinfo=UTC)
        assert await repository.mark_spoken("dev-user", notification_id, spoken_at=again) is None

        stored = await repository.get(notification_id)
        assert stored is not None and stored.spoken_at == first
        assert stored.wire()["spoken_at"] == "2026-12-09T14:02:00Z"
        assert "spoken_at" not in stored.wire(rich=False)

    async def test_an_unknown_id_changes_nothing(self, txn_pool):
        repository = PostgresNotificationRepository(txn_pool)  # type: ignore[arg-type]
        spoken = datetime(2026, 12, 9, 14, 2, tzinfo=UTC)
        assert await repository.mark_spoken("dev-user", uuid4(), spoken_at=spoken) is None
