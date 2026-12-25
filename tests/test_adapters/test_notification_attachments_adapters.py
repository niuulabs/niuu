"""Attachment adapters (LEX-3057): SQL with a mocked asyncpg boundary, the local store's
pinning, the Forge REST client call, the composition and the migration."""

from __future__ import annotations

import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from niuu.forge_mcp.models import ForgeApiError
from niuu.forge_mcp.rest_client import RestForgeClient
from tests.test_adapters.test_postgres_notifications import (
    OWNER,
    _candidate,
    _fetch_by_sql,
    _notification_row,
    _pool,
)
from volundr.adapters.outbound.local_presented_files import LocalPresentedFileStore
from volundr.adapters.outbound.postgres_notifications import (
    INSERT_ATTACHMENT_SQL,
    SELECT_ATTACHMENTS_SQL,
    SELECT_EXISTING_IDS_SQL,
    SELECT_REFERENCED_DIGESTS_SQL,
    SELECT_SUPERSEDED_BY_SQL,
    SUPERSEDE_SQL,
    PostgresNotificationRepository,
)
from volundr.config import Settings
from volundr.domain.notifications import (
    NotificationAttachment,
    NotificationAttachmentState,
    NotificationQuery,
)
from volundr.domain.presented_files import PinCopyRequiredError, PresentedFileQuota
from volundr.domain.services.notification_attachments import NotificationAttachmentResolver
from volundr.notification_composition import create_notification_attachment_resolver

ROOT = Path(__file__).parents[2]
SHA = "a" * 64
FILE_ID = "pf_" + "1" * 32


def _attachment(**overrides) -> NotificationAttachment:
    values = {
        "index": 0,
        "role": "primary",
        "file_id": FILE_ID,
        "kind": "pdf",
        "name": "notes.pdf",
        "mime": "application/pdf",
        "size": 10,
        "sha256": SHA,
        "label": "Notes",
        "alt": None,
        "source_session_id": uuid4(),
    }
    return NotificationAttachment(**{**values, **overrides})


def _row(notification_id, attachment: NotificationAttachment) -> dict:
    return {
        "notification_id": notification_id,
        "idx": attachment.index,
        "file_id": attachment.file_id,
        "source_session_id": attachment.source_session_id,
        "role": attachment.role.value,
        "kind": attachment.kind.value,
        "name": attachment.name,
        "mime": attachment.mime,
        "size": attachment.size,
        "sha256": attachment.sha256,
        "label": attachment.label,
        "alt": attachment.alt,
        "state": attachment.state.value,
        "error": attachment.error,
    }


class TestPostgres:
    async def test_project_writes_the_attachments_in_the_same_transaction(self):
        pool, conn = _pool()
        attachment = _attachment(label="La\x00bel")
        candidate = _candidate("a").model_copy(update={"attachments": [attachment]})
        conn.fetchrow.return_value = _notification_row(candidate, 1)
        [created] = await PostgresNotificationRepository(pool).project([candidate])
        assert created.attachments == [attachment]
        [call] = [c for c in conn.executemany.await_args_list if c.args[0] == INSERT_ATTACHMENT_SQL]
        [args] = call.args[1]
        assert args[0] == candidate.id and args[1] == 0 and args[2] == FILE_ID
        assert args[10] == "La�bel"  # scrubbed like every other text column
        assert args[12] == "ready"

    async def test_a_replayed_candidate_writes_no_attachments(self):
        pool, conn = _pool()
        candidate = _candidate("a").model_copy(update={"attachments": [_attachment()]})
        assert await PostgresNotificationRepository(pool).project([candidate]) == []
        assert not [
            c for c in conn.executemany.await_args_list if c.args[0] == INSERT_ATTACHMENT_SQL
        ]

    async def test_reads_attach_each_items_attachments_in_order(self):
        pool, _ = _pool()
        a, b = _candidate("a"), _candidate("b")
        first, second = _attachment(), _attachment(index=1, role="supporting", kind="markdown")
        missing = _attachment(
            index=0, sha256="", state=NotificationAttachmentState.MISSING, error="gone"
        )
        _fetch_by_sql(
            pool,
            [_notification_row(a, 2), _notification_row(b, 1)],
            attachment_rows=[_row(a.id, first), _row(a.id, second), _row(b.id, missing)],
        )
        page = await PostgresNotificationRepository(pool).list_feed(
            OWNER,
            NotificationQuery(limit=5),
            read_through_seq=0,
        )
        assert page.items[0].attachments == [first, second]
        assert page.items[1].attachments == [missing]
        assert page.items[1].wire()["attachments"][0]["state"] == "missing"
        assert pool.fetch.await_args_list[2].args == (SELECT_ATTACHMENTS_SQL, [a.id, b.id])

    async def test_superseded_by_is_read_from_its_column(self):
        pool, _ = _pool()
        a, later = _candidate("a"), uuid4()
        pool.fetchrow.return_value = {
            **_notification_row(a, 1),
            "superseded_by_notification_id": later,
        }
        notification = await PostgresNotificationRepository(pool).get(a.id)
        assert notification.superseded_by == later
        assert notification.wire()["superseded_by"] == str(later)

    async def test_supersede_runs_in_the_projection_transaction(self):
        """r1 item 12: same owner, same stream, in the superseding row's transaction."""
        pool, conn = _pool()
        candidate = _candidate("b", session_id=uuid4(), correlation_id="digest-pm").model_copy(
            update={"metadata": {"turn_id": "b", "supersedes": "digest-am", "stream": "digest"}}
        )
        conn.fetchrow.return_value = _notification_row(candidate, 7)
        [created] = await PostgresNotificationRepository(pool).project([candidate])
        [call] = [c for c in conn.fetch.await_args_list if c.args[0] == SUPERSEDE_SQL]
        assert call.args[1:] == ("u", "digest-am", "digest", 7, created.id)
        assert "owner_id = $1" in SUPERSEDE_SQL and "seq < $4" in SUPERSEDE_SQL
        assert "COALESCE(metadata->>'stream', session_id::text)" in SUPERSEDE_SQL
        assert not pool.fetch.await_args_list  # nothing outside the transaction

    async def test_no_supersedes_runs_no_update(self):
        pool, conn = _pool()
        conn.fetchrow.return_value = _notification_row(_candidate("a"), 1)
        await PostgresNotificationRepository(pool).project([_candidate("a")])
        assert not [c for c in conn.fetch.await_args_list if c.args[0] == SUPERSEDE_SQL]

    async def test_superseded_rows_existing_ids_and_referenced_digests(self):
        pool, _ = _pool()
        a, by = _candidate("a"), uuid4()
        repository = PostgresNotificationRepository(pool)
        pool.fetch.side_effect = [[{"id": a.id}], [], []]
        pool.fetchrow.return_value = _notification_row(a, 1)
        assert [n.id for n in await repository.list_superseded_by(by)] == [a.id]
        assert pool.fetch.await_args_list[0].args == (SELECT_SUPERSEDED_BY_SQL, by)
        pool.fetch.side_effect = None
        pool.fetch.return_value = [{"id": a.id}]
        assert await repository.existing_ids([a.id, by]) == {a.id}
        assert pool.fetch.await_args.args == (SELECT_EXISTING_IDS_SQL, [a.id, by])
        pool.fetch.return_value = [{"sha256": SHA}]
        assert await repository.referenced_attachment_digests([SHA, "b" * 64]) == {SHA}
        assert pool.fetch.await_args.args == (SELECT_REFERENCED_DIGESTS_SQL, [SHA, "b" * 64])
        assert "state = 'ready'" in SELECT_REFERENCED_DIGESTS_SQL
        pool.fetch.reset_mock()
        assert await repository.existing_ids([]) == set()
        assert await repository.referenced_attachment_digests([]) == set()
        pool.fetch.assert_not_awaited()


class TestLocalStorePinning:
    async def test_pin_links_once_and_survives_the_session(self, tmp_path):
        store = LocalPresentedFileStore(str(tmp_path))
        session = uuid4()
        record = await store.put(session, FILE_ID, name="a.md", mime="text/plain", data=b"# a")
        pinned = await store.pin(session, FILE_ID)
        assert pinned == record
        assert await store.pin(session, FILE_ID) == record  # idempotent
        path = await store.get_pinned(record.sha256)
        assert path is not None and path.read_bytes() == b"# a"
        assert os.stat(path).st_ino == os.stat(tmp_path / str(session) / FILE_ID / "content").st_ino
        assert await store.total_bytes() == 3
        assert await store.delete_session(session) == 1
        assert (await store.get_pinned(record.sha256)).read_bytes() == b"# a"
        assert await store.total_bytes() == 3

    async def test_pin_of_an_absent_file_raises(self, tmp_path):
        store = LocalPresentedFileStore(str(tmp_path))
        with pytest.raises(LookupError, match="not stored"):
            await store.pin(uuid4(), FILE_ID)

    async def test_get_pinned_refuses_bad_digests_and_symlinks(self, tmp_path):
        store = LocalPresentedFileStore(str(tmp_path))
        assert await store.get_pinned("../../etc/passwd") is None
        assert await store.get_pinned(SHA) is None
        (tmp_path / "_pinned").mkdir()
        (tmp_path / "outside").write_text("x")
        (tmp_path / "_pinned" / SHA).symlink_to(tmp_path / "outside")
        assert await store.get_pinned(SHA) is None
        assert await store.total_bytes() == 0

    @pytest.mark.parametrize("errno_", [18, 1])  # EXDEV, EPERM
    async def test_without_hard_links_the_pin_is_a_copy(self, tmp_path, monkeypatch, errno_):
        """r1 item 3: a filesystem without hard links still pins (by copying)."""
        store = LocalPresentedFileStore(str(tmp_path))
        session = uuid4()
        record = await store.put(session, FILE_ID, name="a.md", mime="text/plain", data=b"# a")

        def no_link(src, dst):
            raise OSError(errno_, "no hard links here")

        monkeypatch.setattr(os, "link", no_link)
        # r2 item 4: a copy takes room, so it is made only once the caller admitted it.
        with pytest.raises(PinCopyRequiredError) as needed:
            await store.pin(session, FILE_ID)
        assert (needed.value.sha256, needed.value.size) == (record.sha256, 3)
        assert await store.get_pinned(record.sha256) is None
        assert await store.pin(session, FILE_ID, allow_copy=True) == record
        path = await store.get_pinned(record.sha256)
        assert path.read_bytes() == b"# a"
        assert os.stat(path).st_ino != os.stat(tmp_path / str(session) / FILE_ID / "content").st_ino
        assert [p.name for p in path.parent.iterdir()] == [record.sha256]  # no temp left
        await store.delete_session(session)
        assert (await store.get_pinned(record.sha256)).read_bytes() == b"# a"

    async def test_a_concurrent_pin_of_the_same_bytes_is_fine(self, tmp_path):
        store = LocalPresentedFileStore(str(tmp_path))
        s1, s2 = uuid4(), uuid4()
        await store.put(s1, FILE_ID, name="a", mime="text/plain", data=b"same")
        await store.put(s2, FILE_ID, name="b", mime="text/plain", data=b"same")
        first = await store.pin(s1, FILE_ID)
        (tmp_path / "_pinned" / first.sha256).unlink()
        (tmp_path / "_pinned" / first.sha256).write_bytes(b"same")  # someone else's link
        await store.pin(s2, FILE_ID)
        assert (await store.get_pinned(first.sha256)).read_bytes() == b"same"


class TestLocalStoreGuardedFreeing:
    """r2: the store re-checks a pin's or copy's time at the moment it removes it."""

    async def test_a_pin_unpinned_between_check_and_renewal_is_linked_again(
        self, tmp_path, monkeypatch
    ):
        """r2 item 8 (Opus L7): FileNotFoundError from the renewal falls through."""
        store = LocalPresentedFileStore(str(tmp_path))
        session = uuid4()
        record = await store.put(session, FILE_ID, name="a.md", mime="text/plain", data=b"# a")
        await store.pin(session, FILE_ID)
        pinned = tmp_path / "_pinned" / record.sha256
        utime = os.utime

        def racing_utime(path, *args, **kwargs):
            if Path(path) == pinned:
                pinned.unlink()  # an unpin lands right here
                raise FileNotFoundError(2, "No such file or directory", str(path))
            return utime(path, *args, **kwargs)

        monkeypatch.setattr(os, "utime", racing_utime)
        assert await store.pin(session, FILE_ID) == record
        assert (await store.get_pinned(record.sha256)).read_bytes() == b"# a"

    async def test_unpin_keeps_a_pin_renewed_since_the_cutoff(self, tmp_path):
        store = LocalPresentedFileStore(str(tmp_path))
        session = uuid4()
        record = await store.put(session, FILE_ID, name="a.md", mime="text/plain", data=b"# a")
        await store.pin(session, FILE_ID)
        before = datetime.now(UTC) - timedelta(seconds=60)
        assert await store.unpin(record.sha256, unused_since=before) is False
        assert await store.get_pinned(record.sha256) is not None
        after = datetime.now(UTC) + timedelta(seconds=60)
        assert await store.unpin(record.sha256, unused_since=after) is True
        assert await store.unpin(record.sha256, unused_since=after) is False

    async def test_a_pin_renews_the_session_copy_for_the_sweep(self, tmp_path):
        """r2 item 2: the session copy's last use is its mtime, renewed by every pin."""
        store = LocalPresentedFileStore(str(tmp_path))
        session = uuid4()
        record = await store.put(
            session, FILE_ID, name="a", mime="text/plain", data=b"u", origin="notification_url"
        )
        content = tmp_path / str(session) / FILE_ID / "content"
        old = (datetime.now(UTC) - timedelta(days=2)).timestamp()
        os.utime(content, (old, old))
        meta = tmp_path / str(session) / FILE_ID / "meta.json"
        meta.write_text(
            meta.read_text().replace(
                record.stored_at.isoformat(),
                (datetime.now(UTC) - timedelta(days=2)).isoformat(),
            )
        )
        cutoff = datetime.now(UTC) - timedelta(days=1)
        [listed] = await store.files_with_origin("notification_url", cutoff)
        assert listed.file_id == FILE_ID
        await store.pin(session, FILE_ID)  # restaged
        assert await store.files_with_origin("notification_url", cutoff) == []
        assert await store.delete(session, FILE_ID, unused_since=cutoff) is False
        later = datetime.now(UTC) + timedelta(seconds=60)
        assert await store.delete(session, FILE_ID, unused_since=later) is True
        assert await store.delete(session, FILE_ID, unused_since=later) is False


class TestRestClient:
    async def test_stage_posts_the_refs_with_its_own_timeout(self):
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"enabled": True, "attachments": []})

        async def factory() -> httpx.AsyncClient:
            return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://f")

        client = RestForgeClient(http_client=factory, headers={}, timeout_s=5)
        answer = await client.stage_notification_attachments(
            "s-1", [{"file_id": FILE_ID}], timeout_s=90
        )
        assert answer == {"enabled": True, "attachments": []}
        [request] = seen
        assert request.url.path == "/api/v1/forge/sessions/s-1/notifications/attachments"
        assert request.extensions["timeout"]["read"] == 90

    async def test_coded_refusals_read_as_code_and_message(self):
        async def factory() -> httpx.AsyncClient:
            return httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda r: httpx.Response(
                        507, json={"detail": {"code": "storage_full", "message": "full"}}
                    )
                ),
                base_url="http://f",
            )

        client = RestForgeClient(http_client=factory, headers={}, timeout_s=5)
        with pytest.raises(ForgeApiError) as raised:
            await client.stage_notification_attachments("s", [], timeout_s=1)
        assert (raised.value.status, raised.value.detail) == (507, "storage_full: full")


async def _none_referenced(digests: list[str]) -> set[str]:
    return set()


class TestComposition:
    def _settings(self, **notifications) -> Settings:
        return Settings(notifications={"attachments": notifications})

    def test_built_with_a_store(self, tmp_path):
        resolver = create_notification_attachment_resolver(
            self._settings(),
            store=LocalPresentedFileStore(str(tmp_path)),
            quota=PresentedFileQuota(10),
            session_lookup=SimpleNamespace,
            broker_target=SimpleNamespace,
            referenced=_none_referenced,
        )
        assert isinstance(resolver, NotificationAttachmentResolver)
        assert resolver._budget == 500 * 1024 * 1024

    def test_none_when_off_or_without_a_store(self, tmp_path, caplog):
        store, quota = LocalPresentedFileStore(str(tmp_path)), PresentedFileQuota(10)
        off = self._settings(enabled=False)
        assert (
            create_notification_attachment_resolver(
                off,
                store=store,
                quota=quota,
                session_lookup=SimpleNamespace,
                broker_target=SimpleNamespace,
                referenced=_none_referenced,
            )
            is None
        )
        assert (
            create_notification_attachment_resolver(
                self._settings(),
                store=None,
                quota=None,
                session_lookup=SimpleNamespace,
                broker_target=SimpleNamespace,
                referenced=_none_referenced,
            )
            is None
        )
        assert "presented_files.enabled=false" in caplog.text

    def test_default_is_on(self):
        assert Settings().notifications.attachments.enabled is True


class TestMigration:
    def test_additive_idempotent_and_cascading(self):
        up = (ROOT / "migrations" / "000131_forge_notification_attachments.up.sql").read_text()
        assert re.findall(r"CREATE (?:TABLE|INDEX)\b(?! IF NOT EXISTS)", up) == []
        assert "REFERENCES forge_notifications(id) ON DELETE CASCADE" in up
        assert "ADD COLUMN IF NOT EXISTS superseded_by_notification_id UUID NULL" in up
        assert "pinned_until TIMESTAMPTZ NULL" in up
        assert "PRIMARY KEY (notification_id, idx)" in up
        down = (ROOT / "migrations" / "000131_forge_notification_attachments.down.sql").read_text()
        assert "DROP TABLE IF EXISTS forge_notification_attachments;" in down
        assert "DROP COLUMN IF EXISTS superseded_by_notification_id" in down
