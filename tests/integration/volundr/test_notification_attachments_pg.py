"""Notification attachments against a real PostgreSQL (LEX-3057): migration 000131 and
the repository SQL (attachment rows in the notification's own transaction, supersede
in that transaction limited to one owner and one stream, and the reads the sweep and
the replayed projection use).

Each test runs in one transaction that is rolled back.
"""

from __future__ import annotations

from pathlib import Path
from uuid import UUID, uuid4

import asyncpg
import pytest

from tests.integration.pool_wrapper import TransactionalPool
from volundr.adapters.outbound.postgres_notifications import PostgresNotificationRepository
from volundr.domain.notifications import (
    NotificationAttachment,
    NotificationAttachmentState,
    NotificationCandidate,
    NotificationQuery,
    NotificationScope,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

MIGRATIONS = Path(__file__).resolve().parents[3] / "migrations"
UP = (MIGRATIONS / "000131_forge_notification_attachments.up.sql").read_text()
DOWN = (MIGRATIONS / "000131_forge_notification_attachments.down.sql").read_text()
OWNER = "owner-it"
MD_SHA = "a" * 64
PDF_SHA = "b" * 64


def _attachment(index: int, sha: str, **overrides) -> NotificationAttachment:
    values = {
        "index": index,
        "role": "primary" if index == 0 else "supporting",
        "file_id": "pf_" + str(index) * 32,
        "kind": "markdown" if index == 0 else "pdf",
        "name": f"f{index}",
        "mime": "text/markdown" if index == 0 else "application/pdf",
        "size": 10 + index,
        "sha256": sha,
        "label": f"label {index}",
        "source_session_id": uuid4(),
    }
    return NotificationAttachment(**{**values, **overrides})


def _candidate(
    key: str,
    *,
    session_id: UUID,
    correlation_id: str | None = None,
    metadata: dict | None = None,
    attachments: list[NotificationAttachment] | None = None,
) -> NotificationCandidate:
    return NotificationCandidate(
        dedupe_key=f"lex3057-it:{key}:{uuid4()}",
        session_id=session_id,
        owner_id=OWNER,
        kind="milestone",
        severity="info",
        source="agent",
        title=key,
        correlation_id=correlation_id,
        metadata={"turn_id": key, **(metadata or {})},
        attachments=attachments or [],
    )


@pytest.fixture
def repository(txn_pool: TransactionalPool) -> PostgresNotificationRepository:
    return PostgresNotificationRepository(txn_pool)  # type: ignore[arg-type]


class TestMigration:
    async def test_down_then_up_again_is_clean_and_idempotent(self, txn_pool):
        await txn_pool.execute(DOWN)
        await txn_pool.execute(DOWN)  # idempotent
        assert not await txn_pool.fetchval(
            "SELECT to_regclass('forge_notification_attachments') IS NOT NULL"
        )
        await txn_pool.execute(UP)
        await txn_pool.execute(UP)  # idempotent
        indexes = {
            row["indexname"]
            for row in await txn_pool.fetch(
                "SELECT indexname FROM pg_indexes WHERE tablename IN "
                "('forge_notification_attachments', 'forge_notifications')"
            )
        }
        assert {
            "idx_forge_notification_attachments_sha256",
            "idx_forge_notifications_unsuperseded_correlation",
            "idx_forge_notifications_superseded_by",
        } <= indexes


class TestRepository:
    async def test_attachments_are_written_with_the_row_and_read_in_order(self, repository):
        missing = _attachment(
            1, "", state=NotificationAttachmentState.MISSING, error="never stored", size=0
        )
        candidate = _candidate(
            "digest", session_id=uuid4(), attachments=[_attachment(0, MD_SHA), missing]
        )
        [created] = await repository.project([candidate])
        assert [a.state for a in created.attachments] == ["ready", "missing"]
        stored = await repository.get(created.id)
        assert stored.attachments == [
            _attachment(0, MD_SHA).model_copy(
                update={"source_session_id": candidate.attachments[0].source_session_id}
            ),
            missing,
        ]
        page = await repository.list_feed(
            NotificationScope(user_id=OWNER, tenant_id="", is_admin=False),
            NotificationQuery(limit=5, ids=[created.id]),
            read_through_seq=0,
        )
        assert [a.index for a in page.items[0].attachments] == [0, 1]
        # A replay records nothing and writes no second attachment row.
        assert await repository.project([candidate]) == []

    async def test_a_bad_attachment_rolls_back_the_notification(self, repository, txn_pool):
        bad = _attachment(0, "not-a-digest")  # fails the table's CHECK on ready rows
        candidate = _candidate("bad", session_id=uuid4(), attachments=[bad])
        with pytest.raises(asyncpg.CheckViolationError):
            await repository.project([candidate])
        assert await repository.existing_ids([candidate.id]) == set()

    async def test_supersede_is_one_owner_one_stream_in_the_same_transaction(self, repository):
        one, two = uuid4(), uuid4()
        [a] = await repository.project([_candidate("a", session_id=one, correlation_id="d-am")])
        [b] = await repository.project([_candidate("b", session_id=two, correlation_id="d-am")])
        [c] = await repository.project(
            [_candidate("c", session_id=one, correlation_id="d-am", metadata={"stream": "dg"})]
        )
        # Session two's default stream is itself: only b is replaced.
        [d] = await repository.project(
            [_candidate("d", session_id=two, metadata={"supersedes": "d-am"})]
        )
        assert [n.id for n in await repository.list_superseded_by(d.id)] == [b.id]
        assert (await repository.get(a.id)).superseded_by is None
        # An explicit stream reaches the same owner's other sessions.
        [e] = await repository.project(
            [_candidate("e", session_id=two, metadata={"supersedes": "d-am", "stream": "dg"})]
        )
        assert [n.id for n in await repository.list_superseded_by(e.id)] == [c.id]
        assert (await repository.get(c.id)).superseded_by == e.id
        assert (await repository.get(a.id)).superseded_by is None

    async def test_existing_ids_and_referenced_digests(self, repository):
        missing = _attachment(
            1, "", state=NotificationAttachmentState.MISSING, error="gone", size=0
        )
        [n] = await repository.project(
            [_candidate("r", session_id=uuid4(), attachments=[_attachment(0, MD_SHA), missing])]
        )
        assert await repository.existing_ids([n.id, uuid4()]) == {n.id}
        referenced = await repository.referenced_attachment_digests([MD_SHA, PDF_SHA, ""])
        assert referenced == {MD_SHA}
