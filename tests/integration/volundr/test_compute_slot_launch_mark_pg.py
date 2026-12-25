"""Migration 000139 against a real PostgreSQL: a machine's launch marker moves to the slot
of the session it names."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

MIGRATIONS = Path(__file__).resolve().parents[3] / "migrations"
UP = (MIGRATIONS / "000139_compute_slot_launch_mark.up.sql").read_text()
DOWN = (MIGRATIONS / "000139_compute_slot_launch_mark.down.sql").read_text()


async def _slot(pool, *, mark_of_its_session: bool):
    machine, slot, session = uuid4(), uuid4(), uuid4()
    mark = f"{session if mark_of_its_session else uuid4()}:abc"
    await pool.execute(
        "INSERT INTO compute_leases (id, pool_id, state, data, runtime_launch_mark) "
        "VALUES ($1, 'p', 'ready', '{}'::jsonb, $2)",
        machine,
        mark,
    )
    await pool.execute(
        "INSERT INTO compute_slots (id, allocation_id, pool_id, slot, session_id, state, data) "
        "VALUES ($1, $2, 'p', 0, $3, 'busy', $4::jsonb)",
        slot,
        machine,
        session,
        json.dumps(
            {
                "id": str(slot),
                "allocation_id": str(machine),
                "slot": 0,
                "pool_id": "p",
                "session_id": str(session),
                "state": "busy",
            }
        ),
    )
    return slot, mark


async def test_up_moves_only_the_marker_of_the_slots_own_session(txn_pool):
    await txn_pool.execute(DOWN)
    await txn_pool.execute(DOWN)
    own, mark = await _slot(txn_pool, mark_of_its_session=True)
    foreign, _ = await _slot(txn_pool, mark_of_its_session=False)
    await txn_pool.execute(UP)
    read = "SELECT runtime_launch_mark FROM compute_slots WHERE id = $1"
    assert await txn_pool.fetchval(read, own) == mark
    assert await txn_pool.fetchval(read, foreign) is None

    await txn_pool.execute(
        "UPDATE compute_slots SET runtime_launch_mark = 'newer' WHERE id=$1", own
    )
    await txn_pool.execute(UP)
    assert await txn_pool.fetchval(read, own) == "newer"
