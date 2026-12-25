"""Pinned presented files against a real PostgreSQL: migration 000138 and the store's
pins (notification attachments, LEX-3057), shared by every Forge replica."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from tests.integration.pool_wrapper import TransactionalPool
from volundr.adapters.outbound.postgres_presented_files import PostgresPresentedFileStore

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

MIGRATIONS = Path(__file__).resolve().parents[3] / "migrations"
UP = (MIGRATIONS / "000138_forge_presented_file_pins.up.sql").read_text()
DOWN = (MIGRATIONS / "000138_forge_presented_file_pins.down.sql").read_text()
FILE_A = "pf_" + "a" * 32
FILE_B = "pf_" + "b" * 32


@pytest.fixture
def store(txn_pool: TransactionalPool, tmp_path) -> PostgresPresentedFileStore:
    return PostgresPresentedFileStore(root=str(tmp_path / "volume"), pool=txn_pool)


def _later() -> datetime:
    return datetime.now(UTC) + timedelta(hours=1)


async def _put(store, session_id, file_id=FILE_A, data=b"%PDF", origin=""):
    return await store.put(
        session_id, file_id, name="r.pdf", mime="application/pdf", data=data, origin=origin
    )


async def test_up_down_up_is_clean_and_keeps_the_copies(txn_pool):
    await txn_pool.execute(DOWN)
    await txn_pool.execute(DOWN)
    stored = datetime(2026, 12, 1, tzinfo=UTC)
    await txn_pool.execute(
        "INSERT INTO forge_presented_files "
        "(session_id, file_id, name, mime, size, sha256, stored_at) "
        "VALUES ($1, $2, 'a', 'm', 1, 'x', $3)",
        uuid4(),
        FILE_A,
        stored,
    )
    await txn_pool.execute(UP)
    await txn_pool.execute(UP)
    row = await txn_pool.fetchrow("SELECT origin, used_at FROM forge_presented_files")
    assert row["origin"] == "" and row["used_at"] == stored


async def test_a_pin_outlives_its_session_and_frees_once(store):
    session_id = uuid4()
    record = await _put(store, session_id)
    assert await store.pin(session_id, FILE_A) == record
    assert await store.total_bytes() == record.size  # a second name for the same bytes

    await store.delete_session(session_id)
    pinned = await store.get_pinned(record.sha256)
    assert pinned is not None and pinned.read_bytes() == b"%PDF"
    assert await store.total_bytes() == record.size  # now the only copy

    assert await store.pinned_before(_later()) == [record.sha256]
    assert await store.unpin(record.sha256) is True
    assert await store.unpin(record.sha256) is False
    assert await store.get_pinned(record.sha256) is None
    assert await store.total_bytes() == 0


async def test_a_pin_renewed_by_another_replica_is_not_freed(store, txn_pool, tmp_path):
    other = PostgresPresentedFileStore(root=str(tmp_path / "volume"), pool=txn_pool)
    session_id = uuid4()
    record = await _put(store, session_id)
    await store.pin(session_id, FILE_A)
    cutoff = datetime.now(UTC)
    await other.pin(session_id, FILE_A)
    assert await store.pinned_before(cutoff) == []
    assert await store.unpin(record.sha256, unused_since=cutoff) is False
    assert await store.get_pinned(record.sha256) is not None


async def test_a_pin_whose_bytes_went_missing_is_made_again(store, tmp_path):
    session_id = uuid4()
    record = await _put(store, session_id)
    await store.pin(session_id, FILE_A)
    shutil.rmtree(tmp_path / "volume" / "_pinned")
    await store.pin(session_id, FILE_A)
    assert await store.get_pinned(record.sha256) is not None


async def test_pinning_what_is_not_stored_is_refused(store):
    with pytest.raises(LookupError, match="is not stored"):
        await store.pin(uuid4(), FILE_A)


async def test_unused_copies_of_one_origin_are_listed_and_deleted(store):
    session_id = uuid4()
    staged = await _put(store, session_id, origin="notification")
    await _put(store, session_id, FILE_B, data=b"mine")
    assert await store.files_with_origin("notification", _later()) == [staged]

    before_use = datetime.now(UTC)
    await store.pin(session_id, FILE_A)
    assert await store.files_with_origin("notification", before_use) == []
    assert await store.delete(session_id, FILE_A, unused_since=before_use) is False
    assert await store.delete(session_id, FILE_A) is True
    assert await store.get(session_id, FILE_A) is None
    assert await store.get(session_id, FILE_B) is not None
