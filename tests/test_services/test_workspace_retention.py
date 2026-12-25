"""Retention for the workspace volumes of ended sessions."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from volundr.domain.models import (
    GitSource,
    Session,
    SessionStatus,
    Workspace,
    WorkspaceStatus,
)
from volundr.domain.services.workspace_retention import WorkspaceRetentionService

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)


def workspace(session_id, *, created_days_ago=60):
    return Workspace(
        id=uuid4(),
        session_id=session_id,
        user_id="user-1",
        tenant_id="t",
        pvc_name=f"volundr-session-{session_id}-workspace",
        status=WorkspaceStatus.ARCHIVED,
        size_gb=20,
        created_at=NOW - timedelta(days=created_days_ago),
    )


def session(status, *, ended_days_ago, active_days_ago=None):
    ended = NOW - timedelta(days=ended_days_ago)
    active = NOW - timedelta(days=active_days_ago) if active_days_ago is not None else ended
    return Session(
        id=uuid4(),
        name="s",
        model="claude",
        source=GitSource(repo="", branch="main"),
        status=status,
        created_at=NOW - timedelta(days=90),
        updated_at=ended,
        last_active=active,
    )


def service(sessions, workspaces, *, max_deletions=25):
    storage = AsyncMock()
    storage.list_all_workspaces.return_value = workspaces
    repo = AsyncMock()
    repo.get_many.return_value = {s.id: s for s in sessions}
    svc = WorkspaceRetentionService(
        storage,
        repo,
        stopped_for=timedelta(days=30),
        orphaned_for=timedelta(days=14),
        max_deletions=max_deletions,
        now=lambda: NOW,
    )
    return svc, storage


def deleted(storage):
    return {call.args[0] for call in storage.delete_workspace.await_args_list}


async def test_deletes_workspaces_of_sessions_ended_past_retention():
    old_stop = session(SessionStatus.STOPPED, ended_days_ago=45)
    old_fail = session(SessionStatus.FAILED, ended_days_ago=31)
    old_arch = session(SessionStatus.ARCHIVED, ended_days_ago=100)
    recent = session(SessionStatus.STOPPED, ended_days_ago=3)
    running = session(SessionStatus.RUNNING, ended_days_ago=200)
    starting = session(SessionStatus.STARTING, ended_days_ago=200)
    sessions = [old_stop, old_fail, old_arch, recent, running, starting]
    svc, storage = service(sessions, [workspace(s.id) for s in sessions])

    sweep = await svc.sweep()

    assert deleted(storage) == {str(old_stop.id), str(old_fail.id), str(old_arch.id)}
    assert sweep.due == 3 and len(sweep.deleted) == 3 and not sweep.failed


async def test_recent_activity_keeps_a_stopped_session_workspace():
    s = session(SessionStatus.STOPPED, ended_days_ago=40, active_days_ago=2)
    svc, storage = service([s], [workspace(s.id)])
    await svc.sweep()
    storage.delete_workspace.assert_not_awaited()


async def test_orphaned_workspaces_go_after_their_own_period():
    old_orphan, new_orphan = uuid4(), uuid4()
    svc, storage = service(
        [],
        [workspace(old_orphan, created_days_ago=20), workspace(new_orphan, created_days_ago=5)],
    )
    await svc.sweep()
    assert deleted(storage) == {str(old_orphan)}


async def test_a_sweep_deletes_at_most_its_cap_oldest_first():
    sessions = [session(SessionStatus.STOPPED, ended_days_ago=40 + i) for i in range(5)]
    svc, storage = service(sessions, [workspace(s.id) for s in sessions], max_deletions=2)
    sweep = await svc.sweep()
    assert sweep.due == 5
    assert deleted(storage) == {str(sessions[4].id), str(sessions[3].id)}


async def test_a_failed_delete_is_reported_and_the_sweep_continues():
    a = session(SessionStatus.STOPPED, ended_days_ago=50)
    b = session(SessionStatus.STOPPED, ended_days_ago=40)
    svc, storage = service([a, b], [workspace(a.id), workspace(b.id)])
    storage.delete_workspace.side_effect = [RuntimeError("api down"), None]
    sweep = await svc.sweep()
    assert sweep.failed == [f"volundr-session-{a.id}-workspace"]
    assert sweep.deleted == [f"volundr-session-{b.id}-workspace"]


def test_a_cap_below_one_is_refused():
    with pytest.raises(ValueError):
        WorkspaceRetentionService(
            AsyncMock(),
            AsyncMock(),
            stopped_for=timedelta(days=1),
            orphaned_for=timedelta(days=1),
            max_deletions=0,
        )
