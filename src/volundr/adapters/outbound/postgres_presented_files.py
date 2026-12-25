"""Durable presented files for a Forge with more than one process (F2 on a cluster).

The bytes live under ``root`` on a volume every Forge replica mounts: ReadWriteMany, or
ReadWriteOnce when every Forge pod runs on one node (``rollout.colocate``). The record
of each copy lives in ``forge_presented_files``. Every replica agrees on the database,
so it is the truth: a copy exists when its row does, the quota's usage is the sum of
the rows, and :meth:`PostgresPresentedFileStore.exclusive` is a Postgres advisory lock,
so quota admission and writes are serialized across every replica, including the two
pods a rolling update runs side by side.

Layout on the volume: ``{root}/{session_id}/{file_id}/content``, written to a temporary
file and renamed into place before its row is committed, so a row never names a
partial file.

Pinned files (LEX-3057) are the volume's ``{root}/_pinned/{sha256}`` names, as in the
local store, each recorded in ``forge_presented_pins``. When a pin or a copy was last
used is a column, and pinning, unpinning and the guarded delete share one advisory lock,
so a pin another replica just renewed is never freed.
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from niuu.domain.presented_files import PRESENTED_FILE_DEFAULT_READ_CHUNK_BYTES
from volundr.adapters.outbound.local_presented_files import LocalPresentedFileStore
from volundr.domain.presented_files import (
    PresentedFile,
    PresentedFileConflictError,
    PresentedFileStoreUnavailableError,
    SpooledCopy,
    is_presented_file_id,
)

_CONTENT = "content"
#: Advisory-lock key of the presented-file write section (the bytes of ``pf-quota``).
_LOCK_KEY = int.from_bytes(b"pf-quota", "big")
#: Advisory-lock key of the pin section. Taken alone or inside the write section, never
#: around it, so the two cannot deadlock.
_PIN_LOCK_KEY = int.from_bytes(b"pf-pins!", "big")
_COLUMNS = "session_id, file_id, name, mime, size, sha256, stored_at, origin"


class PostgresPresentedFileStore(LocalPresentedFileStore):
    """Bytes on a shared volume, records and the write lock in Forge's database."""

    def __init__(
        self,
        root: str,
        pool: Any = None,
        read_chunk_bytes: int = PRESENTED_FILE_DEFAULT_READ_CHUNK_BYTES,
    ) -> None:
        if pool is None:
            raise PresentedFileStoreUnavailableError(
                "PostgresPresentedFileStore needs Forge's database pool; it is only "
                "composed by Forge's lifespan, which passes it"
            )
        if not str(root or "").strip():
            raise PresentedFileStoreUnavailableError(
                "PostgresPresentedFileStore needs presented_files.store.root: a "
                "directory on a volume every Forge replica mounts"
            )
        super().__init__(root=root, read_chunk_bytes=read_chunk_bytes)
        self._pool = pool

    @asynccontextmanager
    async def exclusive(self) -> AsyncIterator[None]:
        """Hold the cluster-wide write lock for the section.

        The lock is held by one pooled connection; if the pod dies the connection
        closes and Postgres releases it. Releasing the connection to the pool also
        resets its advisory locks, so a cancelled section never leaves one behind.
        """
        async with self._advisory_lock(_LOCK_KEY):
            yield

    @asynccontextmanager
    async def _advisory_lock(self, key: int) -> AsyncIterator[Any]:
        """Hold the cluster-wide lock ``key`` on one pooled connection, which is yielded."""
        async with self._pool.acquire() as conn:
            await conn.execute("SELECT pg_advisory_lock($1)", key)
            try:
                yield conn
            finally:
                await conn.execute("SELECT pg_advisory_unlock($1)", key)

    async def ensure_capacity(self, max_total_bytes: int) -> None:
        used = await self.total_bytes()
        await asyncio.to_thread(self._ensure_capacity, max_total_bytes, used)

    async def total_bytes(self) -> int:
        # A linked pin is a second name for its session copy's bytes: it takes room of
        # its own only once that copy is gone. A pin made as a full copy always does.
        total = await self._pool.fetchval(
            "SELECT (SELECT COALESCE(SUM(size), 0) FROM forge_presented_files) + "
            "(SELECT COALESCE(SUM(p.size), 0) FROM forge_presented_pins p "
            "WHERE p.copied OR NOT EXISTS (SELECT 1 FROM forge_presented_files f "
            "WHERE f.session_id = p.session_id AND f.file_id = p.file_id))"
        )
        return int(total)

    async def get(
        self, session_id: UUID, file_id: str
    ) -> tuple[PresentedFile, AsyncIterator[bytes]] | None:
        if not is_presented_file_id(file_id):
            return None
        row = await self._pool.fetchrow(
            f"SELECT {_COLUMNS} FROM forge_presented_files WHERE session_id = $1 AND file_id = $2",
            session_id,
            file_id,
        )
        if row is None:
            return None
        content = self._dir(session_id, file_id) / _CONTENT
        present = await asyncio.to_thread(lambda: content.is_file() and not content.is_symlink())
        if not present:
            raise PresentedFileStoreUnavailableError(
                f"presented file {file_id} of session {session_id} is recorded but its "
                f"bytes are missing from presented_files.store.root {str(self._root)!r}: "
                "every Forge replica must mount the same persistent volume there"
            )
        return _record(row), self._stream(session_id, file_id)

    async def put_spooled(
        self,
        session_id: UUID,
        file_id: str,
        *,
        name: str,
        mime: str,
        spooled: SpooledCopy,
        origin: str = "",
    ) -> PresentedFile:
        """Store a copy once. Call inside :meth:`exclusive`, as the upload route does."""
        digest = spooled.sha256
        existing = await self._pool.fetchrow(
            f"SELECT {_COLUMNS} FROM forge_presented_files WHERE session_id = $1 AND file_id = $2",
            session_id,
            file_id,
        )
        if existing is not None:
            if existing["sha256"] != digest:
                raise PresentedFileConflictError(f"{file_id} is already stored with other bytes")
            return _record(existing)
        await asyncio.to_thread(self._write_content, session_id, file_id, spooled)
        row = await self._pool.fetchrow(
            f"INSERT INTO forge_presented_files ({_COLUMNS}, used_at) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $7) "
            f"RETURNING {_COLUMNS}",
            session_id,
            file_id,
            name,
            mime,
            spooled.size,
            digest,
            datetime.now(UTC),
            origin,
        )
        return _record(row)

    async def delete(
        self, session_id: UUID, file_id: str, *, unused_since: datetime | None = None
    ) -> bool:
        if not is_presented_file_id(file_id):
            return False
        async with self._advisory_lock(_PIN_LOCK_KEY) as conn:
            deleted = await conn.fetchval(
                "DELETE FROM forge_presented_files WHERE session_id = $1 AND file_id = $2 "
                "AND ($3::timestamptz IS NULL OR used_at < $3) RETURNING file_id",
                session_id,
                file_id,
                unused_since,
            )
            if deleted is None:
                return False
            await asyncio.to_thread(self._remove_content, session_id, file_id)
            return True

    async def pin(
        self, session_id: UUID, file_id: str, *, allow_copy: bool = False
    ) -> PresentedFile:
        async with self._advisory_lock(_PIN_LOCK_KEY) as conn:
            now = datetime.now(UTC)
            row = await conn.fetchrow(
                "UPDATE forge_presented_files SET used_at = $3 "
                f"WHERE session_id = $1 AND file_id = $2 RETURNING {_COLUMNS}",
                session_id,
                file_id,
                now,
            )
            if row is None:
                raise LookupError(
                    f"presented file {file_id} is not stored for session {session_id}"
                )
            record = _record(row)
            renewed = await conn.fetchval(
                "UPDATE forge_presented_pins SET pinned_at = $2 WHERE sha256 = $1 RETURNING sha256",
                record.sha256,
                now,
            )
            if renewed is not None and await self.get_pinned(record.sha256) is not None:
                return record
            copied = await asyncio.to_thread(self._pin_content, record, allow_copy)
            await conn.execute(
                "INSERT INTO forge_presented_pins "
                "(sha256, size, session_id, file_id, copied, pinned_at) "
                "VALUES ($1, $2, $3, $4, $5, $6) ON CONFLICT (sha256) DO UPDATE SET "
                "session_id = $3, file_id = $4, copied = $5, pinned_at = $6",
                record.sha256,
                record.size,
                session_id,
                file_id,
                copied,
                now,
            )
            return record

    async def unpin(self, sha256: str, *, unused_since: datetime | None = None) -> bool:
        async with self._advisory_lock(_PIN_LOCK_KEY) as conn:
            deleted = await conn.fetchval(
                "DELETE FROM forge_presented_pins WHERE sha256 = $1 "
                "AND ($2::timestamptz IS NULL OR pinned_at < $2) RETURNING sha256",
                sha256,
                unused_since,
            )
            if deleted is None:
                return False
            await asyncio.to_thread(self._pinned_path(sha256).unlink, missing_ok=True)
            return True

    async def pinned_before(self, cutoff: datetime) -> list[str]:
        rows = await self._pool.fetch(
            "SELECT sha256 FROM forge_presented_pins WHERE pinned_at < $1 ORDER BY sha256",
            cutoff,
        )
        return [row["sha256"] for row in rows]

    async def files_with_origin(self, origin: str, unused_since: datetime) -> list[PresentedFile]:
        rows = await self._pool.fetch(
            f"SELECT {_COLUMNS} FROM forge_presented_files "
            "WHERE origin = $1 AND used_at < $2 ORDER BY stored_at, file_id",
            origin,
            unused_since,
        )
        return [_record(row) for row in rows]

    async def delete_session(self, session_id: UUID) -> int:
        rows = await self._pool.fetch(
            "DELETE FROM forge_presented_files WHERE session_id = $1 RETURNING file_id",
            session_id,
        )
        await asyncio.to_thread(self._delete_session, session_id)
        return len(rows)

    def _write_content(self, session_id: UUID, file_id: str, spooled: SpooledCopy) -> None:
        target = self._dir(session_id, file_id)
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._place_content(target, spooled)

    def _pin_content(self, record: PresentedFile, allow_copy: bool) -> bool:
        content = self._renew_content(record.session_id, record.file_id)
        target = self._pinned_path(record.sha256)
        return self._place_pin(record, content, target, allow_copy=allow_copy)

    def _remove_content(self, session_id: UUID, file_id: str) -> None:
        shutil.rmtree(self._dir(session_id, file_id), ignore_errors=True)


def _record(row: Any) -> PresentedFile:
    return PresentedFile(
        session_id=row["session_id"],
        file_id=row["file_id"],
        name=row["name"],
        mime=row["mime"],
        size=int(row["size"]),
        sha256=row["sha256"],
        stored_at=row["stored_at"],
        origin=row["origin"],
    )
