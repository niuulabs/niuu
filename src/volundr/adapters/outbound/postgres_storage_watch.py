"""Postgres state of the storage watch (``forge_storage_watch``, LEX-3065)."""

from __future__ import annotations

import asyncpg

from volundr.domain.storage_watch import StorageWatchState, StorageWatchStateRepository

SELECT_STATE_SQL = "SELECT * FROM forge_storage_watch WHERE name = $1"

UPSERT_STATE_SQL = """INSERT INTO forge_storage_watch
    (name, armed, crossings, info_notices, error_notices, last_full_day, last_run_at,
     last_used_bytes, last_quota_bytes, last_info_at, last_error_at, last_below_at,
     updated_at)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, now())
ON CONFLICT (name) DO UPDATE SET
    armed = EXCLUDED.armed,
    crossings = EXCLUDED.crossings,
    info_notices = EXCLUDED.info_notices,
    error_notices = EXCLUDED.error_notices,
    last_full_day = EXCLUDED.last_full_day,
    last_run_at = EXCLUDED.last_run_at,
    last_used_bytes = EXCLUDED.last_used_bytes,
    last_quota_bytes = EXCLUDED.last_quota_bytes,
    last_info_at = EXCLUDED.last_info_at,
    last_error_at = EXCLUDED.last_error_at,
    last_below_at = EXCLUDED.last_below_at,
    updated_at = now()"""


class PostgresStorageWatchStateRepository(StorageWatchStateRepository):
    def __init__(self, pool: asyncpg.Pool, **_extra: object) -> None:
        self._pool = pool

    async def load(self, name: str) -> StorageWatchState:
        row = await self._pool.fetchrow(SELECT_STATE_SQL, name)
        if row is None:
            return StorageWatchState(name=name)
        return StorageWatchState(
            name=row["name"],
            armed=row["armed"],
            crossings=row["crossings"],
            info_notices=row["info_notices"],
            error_notices=row["error_notices"],
            last_full_day=row["last_full_day"],
            last_run_at=row["last_run_at"],
            last_used_bytes=row["last_used_bytes"],
            last_quota_bytes=row["last_quota_bytes"],
            last_info_at=row["last_info_at"],
            last_error_at=row["last_error_at"],
            last_below_at=row["last_below_at"],
        )

    async def save(self, state: StorageWatchState) -> None:
        await self._pool.execute(
            UPSERT_STATE_SQL,
            state.name,
            state.armed,
            state.crossings,
            state.info_notices,
            state.error_notices,
            state.last_full_day,
            state.last_run_at,
            state.last_used_bytes,
            state.last_quota_bytes,
            state.last_info_at,
            state.last_error_at,
            state.last_below_at,
        )
