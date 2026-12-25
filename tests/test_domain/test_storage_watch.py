"""The storage watch over the presented-file store (LEX-3065, rich notifications S9).

Real pieces: the durable presented-file store on disk, the quota, the notification
service (with in-memory repositories) recording the notices. The clock is injected;
the watch's state lives in a shared in-memory repository so a "restart" is a new
watch over the same state.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from niuu.domain.notifications import (
    MAX_BODY_CHARS,
    STORAGE_FULL_NOTE,
    NotificationDraft,
    legacy_file_ids,
)
from tests.support.notifications import InMemoryNotificationStore
from volundr.adapters.outbound.local_presented_files import LocalPresentedFileStore
from volundr.domain.notifications import Notification
from volundr.domain.presented_files import PresentedFileQuota, PresentedFileQuotaError
from volundr.domain.services.notification_attachments import legacy_attachment_refs
from volundr.domain.services.notifications import NotificationService
from volundr.domain.services.storage_watch import StorageWatch, format_bytes
from volundr.domain.storage_watch import (
    PRESENTED_FILES_WATCH,
    StorageWatchState,
    StorageWatchStateRepository,
)
from volundr.notification_composition import STORAGE_WATCH_SENDER

QUOTA = 1000
OWNER = "dev-user"


class MemoryStates(StorageWatchStateRepository):
    def __init__(self) -> None:
        self.rows: dict[str, StorageWatchState] = {}
        self.fail_save = False
        #: Fail only the saves whose number (1-based, counting every call) is listed.
        self.fail_on: set[int] = set()
        self.saves = 0

    async def load(self, name: str) -> StorageWatchState:
        stored = self.rows.get(name)
        return replace(stored) if stored is not None else StorageWatchState(name=name)

    async def save(self, state: StorageWatchState) -> None:
        self.saves += 1
        if self.fail_save or self.saves in self.fail_on:
            raise OSError("database down")
        self.rows[state.name] = replace(state)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 9, 7, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


class Env:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.files = LocalPresentedFileStore(str(root))
        self.quota = PresentedFileQuota(QUOTA)
        self.store = InMemoryNotificationStore()
        self.service = NotificationService(
            self.store.feed,
            self.store.rule_repo,
            self.store.outbox,
            image_repository=self.store.images,
            image_scheduler=self.store.image_scheduler,
            reply_ready_enabled=False,
            reply_title_chars=80,
            reply_body_chars=100,
            sinks=[],
        )
        self.states = MemoryStates()
        self.clock = Clock()
        self.session_id = uuid4()
        self.fail_send = False
        self.files_written = 0

    async def send(self, draft: NotificationDraft, dedupe_key: str) -> bool:
        if self.fail_send:
            raise OSError("feed down")
        return await self.service.record_system_notice(
            owner_id=OWNER,
            tenant_id=None,
            draft=draft,
            dedupe_key=dedupe_key,
            sender_name=STORAGE_WATCH_SENDER,
            metadata={"system": "storage_watch"},
        )

    def watch(self) -> StorageWatch:
        return StorageWatch(
            self.files,
            self.quota,
            self.states,
            self.send,
            run_hour_utc=7,
            threshold_percent=80.0,
            retry_seconds=0.05,
            now=self.clock,
        )

    async def fill_to(self, used: int) -> None:
        """Store files until the store holds ``used`` bytes."""
        have = await self.files.total_bytes()
        if used > have:
            self.files_written += 1
            await self.files.put(
                self.session_id,
                f"pf_{self.files_written:032x}",
                name="f.bin",
                mime="application/octet-stream",
                data=b"x" * (used - have),
            )

    async def empty(self) -> None:
        """The owner freed space (deleted the session)."""
        await self.files.delete_session(self.session_id)
        self.session_id = uuid4()

    def notices(self) -> list[Notification]:
        return sorted(self.store.notifications.values(), key=lambda n: n.seq)

    def kinds(self) -> list[str]:
        return [n.kind.value for n in self.notices()]

    def snapshot(self) -> dict[str, bytes]:
        return {
            str(p.relative_to(self.root)): p.read_bytes()
            for p in sorted(self.root.rglob("*"))
            if p.is_file()
        }


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path / "presented")


class TestThreshold:
    async def test_below_the_threshold_nothing_is_sent(self, env):
        await env.fill_to(799)
        state = await env.watch().run_once()
        assert env.notices() == []
        assert state.armed is True
        assert (state.last_used_bytes, state.last_quota_bytes) == (799, QUOTA)

    async def test_crossing_sends_one_info_notice_to_the_owner(self, env):
        await env.fill_to(800)
        await env.watch().run_once()
        [notice] = env.notices()
        assert (notice.kind.value, notice.source.value) == ("info", "system")
        assert notice.owner_id == OWNER
        assert notice.session_id is None
        assert notice.session_name == "Forge"
        assert notice.title == "Notification storage is 80 % full"
        assert "800 B of 1000 B (80.0 %)" in notice.body
        assert "Nothing is deleted automatically" in notice.body

    async def test_a_second_run_above_sends_nothing(self, env):
        watch = env.watch()
        await env.fill_to(850)
        await watch.run_once()
        env.clock.now += timedelta(days=1)
        await env.fill_to(900)
        await watch.run_once()
        assert env.kinds() == ["info"]

    async def test_dropping_below_rearms_and_the_next_crossing_sends_again(self, env):
        watch = env.watch()
        await env.fill_to(850)
        await watch.run_once()
        await env.empty()
        await env.fill_to(100)
        env.clock.now += timedelta(days=1)
        state = await watch.run_once()
        assert state.armed is True
        assert env.kinds() == ["info"]
        await env.fill_to(820)
        env.clock.now += timedelta(days=1)
        state = await watch.run_once()
        assert env.kinds() == ["info", "info"]
        assert (state.crossings, state.info_notices) == (2, 2)


class TestFull:
    async def test_full_at_the_daily_run_sends_one_error_a_day(self, env):
        watch = env.watch()
        await env.fill_to(QUOTA)
        await watch.run_once()
        await watch.run_once()  # again the same day
        assert env.kinds() == ["error"]  # the error stands for the crossing too
        [notice] = env.notices()
        assert notice.title == "Notification storage is full"
        assert notice.severity.value == "critical"
        env.clock.now += timedelta(days=1)
        await watch.run_once()
        env.clock.now += timedelta(hours=3)
        await watch.run_once()
        assert env.kinds() == ["error", "error"]
        state = env.states.rows[PRESENTED_FILES_WATCH]
        assert state.error_notices == 2
        assert state.last_full_day == date(2026, 12, 10)

    async def test_a_refused_file_sends_one_error_a_day(self, env):
        watch = env.watch()
        await watch.start()
        try:
            await env.fill_to(990)
            for _ in range(3):
                with pytest.raises(PresentedFileQuotaError):
                    async with env.files.exclusive():
                        await env.quota.admit(env.files, env.session_id, "pf_" + "a" * 32, 50)
            await _settled(watch)
            assert env.kinds() == ["error"]
            [notice] = env.notices()
            # r2 item 6: 990 of 1000 is not full; the notice says what happened.
            assert notice.title == "Notification storage refused a file"
            assert "Forge refused to store a 50 B file: only 10 B is left" in notice.body
            assert "(99.0 %)" in notice.body
            assert "storage is full" not in notice.body.lower()
            assert watch.stats.refusals_seen == 3
            env.clock.now += timedelta(days=1)
            with pytest.raises(PresentedFileQuotaError):
                async with env.files.exclusive():
                    await env.quota.admit(env.files, env.session_id, "pf_" + "b" * 32, 50)
            await _settled(watch)
            assert env.kinds() == ["error", "error"]
        finally:
            await watch.stop()

    async def test_a_refusal_below_full_keeps_the_threshold_notice(self, env):
        """r2 item 6: a file that did not fit at 99 % is no crossing; the daily run still
        sends the 80 % info, and no second error the same day."""
        watch = env.watch()
        await watch.start()
        try:
            await env.fill_to(990)
            with pytest.raises(PresentedFileQuotaError):
                async with env.files.exclusive():
                    await env.quota.admit(env.files, env.session_id, "pf_" + "a" * 32, 50)
            await _settled(watch)
            assert env.states.rows[PRESENTED_FILES_WATCH].armed is True
            await watch.run_once()
            assert env.kinds() == ["error", "info"]
            await watch.run_once()
            assert env.kinds() == ["error", "info"]
        finally:
            await watch.stop()

    async def test_a_refusal_below_the_threshold_keeps_it_armed(self, env):
        watch = env.watch()
        await watch.start()
        try:
            await env.fill_to(600)
            watch.report_refusal(PresentedFileQuotaError(size=500, used=600, limit=QUOTA))
            await _settled(watch)
            [notice] = env.notices()
            assert notice.title == "Notification storage refused a file"
            assert "only 400 B is left" in notice.body
            await env.fill_to(850)
            await watch.run_once()
            assert env.kinds() == ["error", "info"]
        finally:
            await watch.stop()

    async def test_a_refusal_when_really_full_says_full_and_stands_for_the_crossing(self, env):
        watch = env.watch()
        await watch.start()
        try:
            await env.fill_to(QUOTA)
            with pytest.raises(PresentedFileQuotaError):
                async with env.files.exclusive():
                    await env.quota.admit(env.files, env.session_id, "pf_" + "a" * 32, 1)
            await _settled(watch)
            [notice] = env.notices()
            assert notice.title == "Notification storage is full"
            assert "Forge refused to store a 1 B file. " in notice.body
            await watch.run_once()  # 100 %, same day: no info, no second error
            assert env.kinds() == ["error"]
        finally:
            await watch.stop()

    async def test_a_failed_full_notice_is_counted_and_the_next_refusal_sends_it(self, env):
        watch = env.watch()
        await watch.start()
        try:
            env.fail_send = True
            watch.report_refusal(PresentedFileQuotaError(size=5, used=999, limit=QUOTA))
            await _settled(watch)
            assert watch.stats.full_notice_failures == 1
            assert env.notices() == []
            env.fail_send = False
            watch.report_refusal(PresentedFileQuotaError(size=5, used=999, limit=QUOTA))
            await _settled(watch)
            assert env.kinds() == ["error"]
        finally:
            await watch.stop()


async def _settled(watch: StorageWatch) -> None:
    for _ in range(50):
        if not watch._refusal_tasks:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("refusal notices did not settle")


class TestRestart:
    async def test_a_restart_keeps_the_state(self, env):
        await env.fill_to(850)
        await env.watch().run_once()
        restarted = env.watch()  # same Postgres state, new process
        await restarted.run_once()
        assert env.kinds() == ["info"]
        await env.fill_to(QUOTA)
        await restarted.run_once()
        await env.watch().run_once()  # restarted again, same day
        assert env.kinds() == ["info", "error"]

    async def test_a_save_that_failed_after_its_notice_never_sends_it_twice(self, env):
        watch = env.watch()
        await env.fill_to(850)
        env.states.fail_save = True
        assert await watch.run_once() is None
        assert watch.stats.run_failures == 1
        env.states.fail_save = False
        state = await watch.run_once()  # the same crossing: the same dedupe key
        assert env.kinds() == ["info"]
        assert state.crossings == 1

    async def test_a_first_crossing_retried_the_next_day_is_not_sent_twice(self, env):
        """r3 item 3 (Codex P2): the watch's first run is already above the threshold
        (no run below yet). Its notice goes out, the save after it fails, and the retry
        runs after midnight: the same crossing, the same key, no second notice."""
        watch = env.watch()
        await env.fill_to(850)
        env.states.fail_on = {2}  # the anchor is stored (1), the save after the notice fails
        assert await watch.run_once() is None
        assert env.kinds() == ["info"]
        anchor = env.states.rows[PRESENTED_FILES_WATCH].last_below_at
        assert anchor == datetime(2026, 12, 9, 7, 0, tzinfo=UTC)
        env.clock.now += timedelta(days=1)
        state = await watch.run_once()
        assert env.kinds() == ["info"]
        assert (state.crossings, state.info_notices, state.armed) == (1, 1, False)
        assert state.last_below_at == anchor
        env.clock.now += timedelta(days=1)
        await env.watch().run_once()  # and after a restart
        assert env.kinds() == ["info"]

    async def test_a_lost_save_then_a_drop_and_a_new_crossing_still_sends(self, env):
        """r2 (Opus L3): the notice went out, its save failed, usage dropped below and
        crossed again: that second crossing is a new notice, not a duplicate."""
        watch = env.watch()
        await env.fill_to(100)
        await watch.run_once()  # below: names the next crossing
        await env.fill_to(850)
        env.clock.now += timedelta(days=1)
        env.states.fail_save = True
        assert await watch.run_once() is None
        env.states.fail_save = False
        assert env.kinds() == ["info"]
        await env.empty()
        await env.fill_to(100)
        env.clock.now += timedelta(days=1)
        await watch.run_once()
        await env.fill_to(850)
        env.clock.now += timedelta(days=1)
        state = await watch.run_once()
        assert env.kinds() == ["info", "info"]
        # The lost save's notice was never seen again, so only this one is counted.
        assert (state.crossings, state.info_notices) == (1, 1)

    async def test_a_recreated_state_table_sends_the_crossing_again(self, env):
        """r2 (Opus L3): migration 000133 down and up drops the state, not the notices."""
        await env.fill_to(100)
        await env.watch().run_once()
        await env.fill_to(850)
        env.clock.now += timedelta(days=1)
        await env.watch().run_once()
        env.states.rows.clear()  # down + up
        env.clock.now += timedelta(days=1)
        await env.watch().run_once()
        assert env.kinds() == ["info", "info"]
        env.clock.now += timedelta(hours=1)
        await env.watch().run_once()
        assert env.kinds() == ["info", "info"]

    async def test_a_failed_send_advances_nothing(self, env):
        watch = env.watch()
        await env.fill_to(850)
        env.fail_send = True
        assert await watch.run_once() is None
        # r3: only the crossing's anchor was stored before the send; nothing counted.
        stored = env.states.rows[PRESENTED_FILES_WATCH]
        assert (stored.armed, stored.crossings, stored.info_notices) == (True, 0, 0)
        assert stored.last_run_at is None  # the run is still due: retried
        env.fail_send = False
        await watch.run_once()
        assert env.kinds() == ["info"]


class TestNeverDeletes:
    async def test_the_store_is_unchanged_by_every_run(self, env):
        watch = env.watch()
        await env.fill_to(QUOTA)
        before = env.snapshot()
        for days in range(3):
            env.clock.now += timedelta(days=days)
            await watch.run_once()
        watch.report_refusal(PresentedFileQuotaError(size=5, used=QUOTA, limit=QUOTA))
        await _settled(watch)
        assert env.snapshot() == before
        assert await env.files.total_bytes() == QUOTA


class TestSchedule:
    def test_a_watch_that_never_ran_runs_now(self, env):
        watch = env.watch()
        now = env.clock.now + timedelta(hours=2)
        assert watch.next_due(StorageWatchState(name="x"), now) == now

    def test_a_missed_run_runs_now_and_a_done_one_waits_for_tomorrow(self, env):
        watch = env.watch()
        now = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
        missed = StorageWatchState(name="x", last_run_at=datetime(2026, 12, 8, 7, 0, tzinfo=UTC))
        assert watch.next_due(missed, now) == now
        done = StorageWatchState(name="x", last_run_at=datetime(2026, 12, 9, 7, 0, tzinfo=UTC))
        assert watch.next_due(done, now) == datetime(2026, 12, 10, 7, 0, tzinfo=UTC)
        early = datetime(2026, 12, 9, 3, 0, tzinfo=UTC)
        ran = StorageWatchState(name="x", last_run_at=datetime(2026, 12, 8, 7, 5, tzinfo=UTC))
        assert watch.next_due(ran, early) == datetime(2026, 12, 9, 7, 0, tzinfo=UTC)

    async def test_start_measures_at_once_when_due_and_stop_ends_the_loop(self, env):
        await env.fill_to(850)
        watch = env.watch()
        await watch.start()
        await watch.start()  # idempotent
        for _ in range(100):
            if watch.stats.runs:
                break
            await asyncio.sleep(0.01)
        await watch.stop()
        await watch.stop()
        assert env.kinds() == ["info"]
        assert not watch.running

    async def test_a_failing_loop_retries_after_retry_seconds(self, env):
        await env.fill_to(850)
        env.fail_send = True
        watch = env.watch()
        await watch.start()
        for _ in range(200):
            if watch.stats.run_failures >= 2:
                break
            await asyncio.sleep(0.01)
        env.fail_send = False
        for _ in range(200):
            if env.notices():
                break
            await asyncio.sleep(0.01)
        await watch.stop()
        assert watch.stats.run_failures >= 2
        assert env.kinds() == ["info"]

    async def test_an_unreadable_state_is_retried(self, env):
        watch = env.watch()

        async def broken(name: str) -> StorageWatchState:
            raise OSError("database down")

        env.states.load = broken  # type: ignore[method-assign]
        await watch.start()
        for _ in range(100):
            if watch.stats.run_failures >= 2:
                break
            await asyncio.sleep(0.01)
        await watch.stop()
        assert watch.stats.run_failures >= 2

    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"run_hour_utc": 24}, "run_hour_utc"),
            ({"threshold_percent": 100.0}, "threshold_percent"),
            ({"retry_seconds": 0.0}, "retry_seconds"),
        ],
    )
    def test_settings_are_checked(self, env, kwargs, message):
        settings = {"run_hour_utc": 7, "threshold_percent": 80.0, "retry_seconds": 1.0, **kwargs}
        with pytest.raises(ValueError, match=message):
            StorageWatch(env.files, env.quota, env.states, env.send, **settings)


class TestHealth:
    async def test_health_reports_the_last_run_and_the_notices(self, env):
        watch = env.watch()
        assert watch.health()["used_bytes"] is None
        await env.fill_to(850)
        await watch.run_once()
        health = watch.health()
        assert health["used_bytes"] == 850
        assert health["quota_bytes"] == QUOTA
        assert health["percent"] == 85.0
        assert health["info_notices"] == 1
        assert health["error_notices"] == 0
        assert health["armed"] is False
        assert health["last_run_at"] == env.clock.now.isoformat()
        assert health["runs"] == 1

    def test_format_bytes(self):
        assert format_bytes(999) == "999 B"
        assert format_bytes(5 * 1024**3) == "5.0 GiB"
        assert format_bytes(3 * 1024**5) == "3072.0 TiB"


class TestSystemNotice:
    async def test_a_notice_is_recorded_once_per_key(self, env):
        draft = NotificationDraft(kind="info", title="Notification storage is 80 % full")
        assert await env.send(draft, "storage-watch:x:info:1") is True
        assert await env.send(draft, "storage-watch:x:info:1") is False
        [notice] = env.notices()
        assert notice.metadata["system"] == "storage_watch"


class TestTextOnlyDraft:
    def test_the_note_is_added_and_the_attachments_dropped(self):
        draft = NotificationDraft(
            kind="milestone", title="Digest", body="Q3", attachments=[{"file_id": "pf_" + "1" * 32}]
        )
        text_only = draft.text_only_storage_full()
        assert text_only.attachments is None
        assert text_only.body == f"Q3\n\n{STORAGE_FULL_NOTE}"
        assert NotificationDraft(kind="milestone", title="t").text_only_storage_full().body == (
            STORAGE_FULL_NOTE
        )

    def test_text_only_carries_no_file_at_all(self):
        """r2 item 2: with attachments, image.file_id and a file link, all of them go:
        Forge would otherwise map the image and the link to attachments again."""
        draft = NotificationDraft(
            kind="milestone",
            title="Digest",
            body="Q3",
            attachments=[{"url": "https://example.com/q3.pdf"}],
            image={"file_id": "pf_" + "2" * 32, "alt": "chart"},
            links=[
                {"label": "Q3", "kind": "file", "file_id": "pf_" + "3" * 32},
                {"label": "PR", "url": "https://example.com/pr/1", "kind": "pr"},
            ],
        )
        text_only = draft.text_only_storage_full()
        assert (text_only.attachments, text_only.image) == (None, None)
        assert [link.label for link in text_only.links] == ["PR"]
        assert legacy_file_ids(text_only) == []
        assert legacy_attachment_refs(text_only) == []

    def test_a_full_body_is_cut_visibly_so_the_note_always_fits(self):
        draft = NotificationDraft(kind="milestone", title="t", body="x" * MAX_BODY_CHARS)
        body = draft.text_only_storage_full().body
        assert len(body) <= MAX_BODY_CHARS
        assert body.endswith(f"…\n\n{STORAGE_FULL_NOTE}")
        NotificationDraft.model_validate(draft.text_only_storage_full().model_dump())


class TestQuotaRefusalHook:
    async def test_every_refusal_is_counted_and_reported(self, env):
        seen: list[PresentedFileQuotaError] = []
        env.quota.on_refusal(seen.append)
        await env.fill_to(QUOTA)
        with pytest.raises(PresentedFileQuotaError) as raised:
            async with env.files.exclusive():
                await env.quota.admit(env.files, env.session_id, "pf_" + "c" * 32, 1)
        assert seen == [raised.value]
        assert (raised.value.size, raised.value.used, raised.value.limit) == (1, QUOTA, QUOTA)
        assert env.quota.refusals == 1
