"""Notification attachments end to end over REST (LEX-3057, rich notifications S1).

Real pieces: the durable presented-file store on disk, the quota, the notification
service and both routers. Fakes: the notification repositories (in memory), the URL
fetcher and the session repository.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from identity.adapters.identity import EnvoyHeaderAuthenticationAdapter
from niuu.domain.models import Principal
from niuu.domain.notifications import (
    MAX_ATTACHMENT_BYTES,
    NotificationAttachmentRef,
    NotificationDraft,
    build_notification_turn,
)
from tests.conftest import InMemorySessionRepository, MockPodManager
from tests.support.notifications import InMemoryNotificationStore
from tests.test_adapters.test_rest_notifications import OwnerOnly, headers
from volundr.adapters.inbound.rest_notifications import (
    NotificationFeedResponse,
    NotificationResponse,
    create_notifications_router,
)
from volundr.adapters.outbound.local_presented_files import LocalPresentedFileStore
from volundr.domain.models import Session, SessionLogEntry
from volundr.domain.notification_ports import NotificationAttachmentUrlFetcher
from volundr.domain.notifications import (
    RICH_WIRE_KEYS,
    FetchedImage,
    Notification,
    NotificationAttachment,
    NotificationAttachmentError,
    NotificationImage,
    NotificationImageError,
    NotificationImageTooLargeError,
    NotificationStoreUnavailableError,
)
from volundr.domain.presented_files import PresentedFileQuota
from volundr.domain.services.notification_attachments import (
    NotificationAttachmentResolver,
    NotificationAttachmentSweeper,
)
from volundr.domain.services.notification_images import notification_event
from volundr.domain.services.notifications import NotificationService
from volundr.domain.services.session import SessionService

PREFIX = "/api/v1/forge"
GOLDEN = Path(__file__).parents[1] / "fixtures" / "notify-attachments-golden.json"
LEGACY_BASE = Path(__file__).parents[1] / "fixtures" / "notify-legacy-base-b51dde9bb.json"
LEGACY_SESSION = UUID("7b2e4c1a-0d3f-4e5a-9b6c-1f2a3b4c5d6e")


def _legacy_drafts() -> dict[str, NotificationDraft]:
    """The two old-shape calls the base fixture was recorded from."""
    return {
        "image_file_id": NotificationDraft(
            kind="milestone",
            title="Latency chart",
            body="p99 back under 200 ms",
            image={"file_id": "pf_" + "1" * 32, "alt": "p99 latency"},
            links=[{"label": "PR", "kind": "pr", "url": "https://git.example/pr/7"}],
            correlation_id="latency",
        ),
        "links_kind_file": NotificationDraft(
            kind="milestone",
            title="Numbers",
            links=[
                {"label": "numbers.csv", "kind": "file", "file_id": "pf_" + "2" * 32},
                {"label": "Run", "kind": "url", "url": "https://ci.example/run/9"},
            ],
        ),
    }


MARKDOWN = b"# Afternoon digest\n\n- Pricing call moved to Thursday.\n"
PDF = b"%PDF-1.7\n1 0 obj << >> endobj\n%%EOF\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
FAKE_PDF = b"<html><body><script>alert(1)</script></body></html>"
QUOTA = 4 * 1024 * 1024
BUDGET = 500 * 1024 * 1024
GRACE = 86400.0
OWNER = Principal(user_id="owner-a", email="", tenant_id="tenant-a", roles=["volundr:developer"])


class FakeUrlFetcher(NotificationAttachmentUrlFetcher):
    def __init__(self) -> None:
        self.bodies: dict[str, bytes] = {}
        self.delays: dict[str, float] = {}
        self.calls: list[tuple[str, int]] = []

    async def fetch_document(self, url: str, *, max_bytes: int) -> FetchedImage:
        self.calls.append((url, max_bytes))
        await asyncio.sleep(self.delays.get(url, 0))
        if url not in self.bodies:
            raise NotificationImageError("example.com answered HTTP 404")
        data = self.bodies[url]
        if len(data) > max_bytes:
            raise NotificationImageTooLargeError(f"the file is larger than {max_bytes} bytes")
        return FetchedImage(content=data, content_type="application/octet-stream")


class Env:
    def __init__(
        self,
        root: Path,
        *,
        enabled: bool = True,
        quota: int = QUOTA,
        budget: int = BUDGET,
        fetch_deadline: float = 60.0,
    ) -> None:
        self.store = InMemoryNotificationStore()
        self.sessions = InMemorySessionRepository()
        self.files = LocalPresentedFileStore(str(root))
        self.quota = PresentedFileQuota(quota)
        self.fetcher = FakeUrlFetcher()
        self.now = 0.0
        self.resolver = NotificationAttachmentResolver(
            self.files,
            self.quota,
            self.fetcher,
            referenced=self.store.feed.referenced_attachment_digests,
            session_staging_bytes_per_hour=budget,
            unreferenced_grace_seconds=GRACE,
            fetch_deadline_seconds=fetch_deadline,
            clock=lambda: self.now,
        )
        session_service = SessionService(self.sessions, MockPodManager(), authorization=OwnerOnly())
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
            attachments_enabled=enabled,
            attachments=self.resolver,
        )
        app = FastAPI()
        app.state.identity = EnvoyHeaderAuthenticationAdapter()
        app.include_router(
            create_notifications_router(
                self.service,
                session_service,
                prefix=PREFIX,
                default_page_size=10,
                max_page_size=20,
                image_cache_max_age_seconds=60,
            )
        )
        self.client = TestClient(app)

    async def session(self, owner: str = "owner-a") -> Session:
        session = Session(name=f"{owner}-s", owner_id=owner, tenant_id="tenant-a")
        await self.sessions.create(session)
        return session

    async def present(self, session: Session, name: str, data: bytes, n: int = 0) -> str:
        file_id = "pf_" + hashlib.sha256(f"{session.id}{name}{n}".encode()).hexdigest()[:32]
        await self.files.put(session.id, file_id, name=name, mime="text/plain", data=data)
        return file_id

    def submit(self, session: Session, user: str = "owner-a", **fields) -> object:
        body = {"kind": "milestone", "title": "Digest", "idempotency_key": "k1", **fields}
        return self.client.post(
            f"{PREFIX}/sessions/{session.id}/notifications", json=body, headers=headers(user)
        )

    async def delete_session(self, session: Session) -> None:
        await self.files.delete_session(session.id)
        await self.sessions.delete(session.id)

    def feed(self, user: str = "owner-a") -> dict[str, dict]:
        response = self.client.get(f"{PREFIX}/notifications", headers=headers(user))
        assert response.status_code == 200
        return {item["id"]: item for item in response.json()["items"]}

    def get(self, nid: str, index: int, user: str | None = "owner-a", **kwargs):
        url = f"{PREFIX}/notifications/{nid}/attachments/{index}"
        return self.client.get(url, headers=headers(user) if user else {}, **kwargs)


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path / "presented")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class TestSubmitWithAttachments:
    async def test_markdown_and_pdf_are_recorded_returned_and_listed(self, env):
        session = await env.session()
        md = await env.present(session, "digest-1400.md", MARKDOWN)
        pdf = await env.present(session, "pricing-notes.pdf", PDF)
        response = env.submit(
            session,
            details="## What happened",
            attachments=[
                {"file_id": md, "label": "Digest 14:00"},
                {"file_id": pdf, "label": "Pricing notes"},
            ],
            stream="digest",
            delivery="passive",
        )
        assert response.status_code == 201, response.text
        body = response.json()
        nid = body["id"]
        assert body["attachment_receipts"] == [
            {
                "index": 0,
                "file_id": md,
                "kind": "markdown",
                "mime": "text/markdown",
                "size": len(MARKDOWN),
                "sha256": _sha(MARKDOWN),
                "state": "ready",
            },
            {
                "index": 1,
                "file_id": pdf,
                "kind": "pdf",
                "mime": "application/pdf",
                "size": len(PDF),
                "sha256": _sha(PDF),
                "state": "ready",
            },
        ]
        item = env.feed()[nid]
        assert (item["details"], item["stream"], item["delivery"]) == (
            "## What happened",
            "digest",
            "passive",
        )
        assert (item["sensitivity"], item["supersedes"], item["superseded_by"]) == (
            "normal",
            None,
            None,
        )
        assert item["attachments"] == [
            {
                "index": 0,
                "role": "primary",
                "kind": "markdown",
                "name": "digest-1400.md",
                "mime": "text/markdown",
                "size": len(MARKDOWN),
                "label": "Digest 14:00",
                "alt": None,
                "content_url": f"/api/v1/forge/notifications/{nid}/attachments/0",
                "thumb_url": None,
                "poster": None,
                "state": "ready",
                "expires_at": None,
            },
            {
                "index": 1,
                "role": "supporting",
                "kind": "pdf",
                "name": "pricing-notes.pdf",
                "mime": "application/pdf",
                "size": len(PDF),
                "label": "Pricing notes",
                "alt": None,
                "content_url": f"/api/v1/forge/notifications/{nid}/attachments/1",
                "thumb_url": None,
                "poster": None,
                "state": "ready",
                "expires_at": None,
            },
        ]
        # The live item has the golden fixture's keys exactly.
        golden = json.loads(GOLDEN.read_text())["items"][0]
        assert set(item) == set(golden)
        assert set(item["attachments"][0]) == set(golden["attachments"][0])

    async def test_a_url_is_copied_once_into_the_session_store(self, env):
        session = await env.session()
        env.fetcher.bodies["https://example.com/files/chart.png"] = PNG
        response = env.submit(session, attachments=[{"url": "https://example.com/files/chart.png"}])
        assert response.status_code == 201, response.text
        [receipt] = response.json()["attachment_receipts"]
        assert (receipt["kind"], receipt["mime"], receipt["sha256"]) == (
            "image",
            "image/png",
            _sha(PNG),
        )
        assert env.fetcher.calls == [("https://example.com/files/chart.png", MAX_ATTACHMENT_BYTES)]
        stored = await env.files.get(session.id, receipt["file_id"])
        assert stored is not None and stored[0].name == "chart.png"
        assert env.get(response.json()["id"], 0).content == PNG

    async def test_a_retried_submit_copies_nothing_again(self, env):
        session = await env.session()
        env.fetcher.bodies["https://example.com/a.pdf"] = PDF
        first = env.submit(session, attachments=[{"url": "https://example.com/a.pdf"}])
        again = env.submit(session, attachments=[{"url": "https://example.com/a.pdf"}])
        assert (first.status_code, again.status_code) == (201, 200)
        assert len(env.fetcher.calls) == 1
        assert again.json()["attachment_receipts"] == first.json()["attachment_receipts"]

    async def test_private_and_supersedes(self, env):
        session = await env.session()
        img = await env.present(session, "result.png", PNG)
        am = env.submit(session, correlation_id="digest-am", idempotency_key="am").json()
        pm = env.submit(
            session,
            correlation_id="digest-pm",
            supersedes="digest-am",
            sensitivity="private",
            attachments=[{"file_id": img, "alt": "A chart"}],
            idempotency_key="pm",
        ).json()
        feed = env.feed()
        assert feed[am["id"]]["superseded_by"] == pm["id"]
        assert feed[pm["id"]]["supersedes"] == "digest-am"
        assert feed[pm["id"]]["sensitivity"] == "private"
        assert feed[pm["id"]]["superseded_by"] is None
        assert feed[pm["id"]]["attachments"][0]["alt"] == "A chart"
        # Another owner's notification with the same correlation id is untouched.
        theirs = await env.session("owner-b")
        other = env.submit(theirs, "owner-b", correlation_id="digest-am", idempotency_key="b")
        env.submit(session, supersedes="digest-am", idempotency_key="pm2")
        assert env.feed("owner-b")[other.json()["id"]]["superseded_by"] is None

    async def test_the_stream_defaults_to_the_session(self, env):
        session = await env.session()
        nid = env.submit(session).json()["id"]
        assert env.feed()[nid]["stream"] == str(session.id)


def _pins(env: Env) -> set[str]:
    folder = env.files._root / "_pinned"
    return {p.name for p in folder.iterdir()} if folder.is_dir() else set()


def _copies(env: Env, session: Session) -> set[str]:
    folder = env.files._root / str(session.id)
    return {p.name for p in folder.iterdir()} if folder.is_dir() else set()


class TestNothingHalfWritten:
    """r1 item 2: a send that fails after staging takes back its pins and copies."""

    async def test_a_failing_record_releases_new_pins_and_url_copies(self, env, monkeypatch):
        session = await env.session()
        md = await env.present(session, "digest.md", MARKDOWN)
        env.fetcher.bodies["https://example.com/a.pdf"] = PDF

        async def down(candidates):
            raise NotificationStoreUnavailableError("database is down")

        monkeypatch.setattr(env.store.feed, "project", down)
        client = TestClient(env.client.app, raise_server_exceptions=False)
        response = client.post(
            f"{PREFIX}/sessions/{session.id}/notifications",
            json={
                "kind": "milestone",
                "title": "t",
                "idempotency_key": "k",
                "attachments": [{"file_id": md}, {"url": "https://example.com/a.pdf"}],
            },
            headers=headers(),
        )
        assert response.status_code >= 500
        assert _pins(env) == set()  # neither the file's pin nor the copy's
        assert _copies(env, session) == {md}  # the url copy is gone, the file stays
        assert (env.resolver.stats.released_pins, env.resolver.stats.released_copies) == (2, 1)
        assert env.resolver._held == {}

    async def test_a_pin_another_notification_holds_is_kept(self, env, monkeypatch):
        session = await env.session()
        md = await env.present(session, "digest.md", MARKDOWN)
        assert env.submit(session, attachments=[{"file_id": md}]).status_code == 201
        env.files._root.joinpath("_pinned", _sha(MARKDOWN)).unlink()  # re-made by the next send

        async def down(candidates):
            raise NotificationStoreUnavailableError("database is down")

        monkeypatch.setattr(env.store.feed, "project", down)
        client = TestClient(env.client.app, raise_server_exceptions=False)
        body = {"kind": "milestone", "title": "t", "idempotency_key": "k2"}
        body["attachments"] = [{"file_id": md}]
        client.post(f"{PREFIX}/sessions/{session.id}/notifications", json=body, headers=headers())
        assert _pins(env) == {_sha(MARKDOWN)}  # referenced by the first notification

    async def test_a_failed_stage_keeps_no_copy(self, env):
        session = await env.session()
        env.fetcher.bodies["https://example.com/a.pdf"] = PDF
        md = await env.present(session, "a.md", MARKDOWN)
        pin = env.files.pin

        async def broken_pin(session_id, file_id):
            if file_id != md:
                raise OSError(28, "No space left on device")
            return await pin(session_id, file_id)

        env.files.pin = broken_pin
        client = TestClient(env.client.app, raise_server_exceptions=False)
        response = client.post(
            f"{PREFIX}/sessions/{session.id}/notifications/attachments",
            json={"attachments": [{"file_id": md}, {"url": "https://example.com/a.pdf"}]},
            headers=headers(),
        )
        assert response.status_code == 500
        assert _copies(env, session) == {md}
        assert _pins(env) == set()


class TestSweep:
    """r1 item 2: unreferenced staged pins and copies are freed after the grace period."""

    def _stage(self, env: Env, session: Session, refs: list[dict]) -> dict:
        response = env.client.post(
            f"{PREFIX}/sessions/{session.id}/notifications/attachments",
            json={"attachments": refs},
            headers=headers(),
        )
        assert response.status_code == 200, response.text
        return response.json()

    async def test_frees_what_no_notification_references_and_keeps_the_rest(self, env):
        session = await env.session()
        kept = await env.present(session, "kept.md", MARKDOWN)
        orphan = await env.present(session, "orphan.pdf", PDF)
        env.fetcher.bodies["https://example.com/c.png"] = PNG
        env.submit(session, attachments=[{"file_id": kept}])
        staged = self._stage(
            env, session, [{"file_id": orphan}, {"url": "https://example.com/c.png"}]
        )
        copy_id = staged["attachments"][1]["file_id"]
        assert _pins(env) == {_sha(MARKDOWN), _sha(PDF), _sha(PNG)}

        early = await env.resolver.sweep()  # inside the grace period: nothing goes
        assert (early.unpinned, early.deleted_copies) == ([], [])

        later = datetime.now(UTC) + timedelta(seconds=GRACE + 1)
        result = await env.resolver.sweep(now=later)
        assert sorted(result.unpinned) == sorted([_sha(PDF), _sha(PNG)])
        assert result.deleted_copies == [copy_id]
        assert _pins(env) == {_sha(MARKDOWN)}  # referenced: never freed
        assert _copies(env, session) == {kept, orphan}  # presented files stay
        assert (env.resolver.stats.swept_pins, env.resolver.stats.swept_copies) == (2, 1)

    async def test_a_send_in_flight_is_never_swept(self, env):
        session = await env.session()
        md = await env.present(session, "d.md", MARKDOWN)
        batch = await env.resolver.stage(session.id, [NotificationAttachmentRef(file_id=md)])
        later = datetime.now(UTC) + timedelta(seconds=GRACE + 1)
        assert (await env.resolver.sweep(now=later)).unpinned == []
        env.resolver.settle(batch)
        assert (await env.resolver.sweep(now=later)).unpinned == [_sha(MARKDOWN)]

    async def test_a_failed_pass_is_counted_and_frees_nothing(self, env, caplog):
        session = await env.session()
        md = await env.present(session, "d.md", MARKDOWN)
        self._stage(env, session, [{"file_id": md}])

        async def down(digests):
            raise NotificationStoreUnavailableError("database is down")

        env.resolver._referenced = down
        env.resolver._grace = timedelta(seconds=-60)  # everything is past its grace
        sweeper = NotificationAttachmentSweeper(env.resolver, interval_seconds=3600)
        assert await sweeper.run_once() is None
        assert env.resolver.stats.sweep_failures == 1
        assert _pins(env) == {_sha(MARKDOWN)}
        assert "sweep failed" in caplog.text

    async def test_the_sweeper_runs_on_its_interval_and_stops(self, env):
        sweeper = NotificationAttachmentSweeper(env.resolver, interval_seconds=0.01)
        calls = []

        async def sweep(**_):
            calls.append(1)

        env.resolver.sweep = sweep
        await sweeper.start()
        await sweeper.start()  # idempotent
        await asyncio.sleep(0.05)
        await sweeper.stop()
        await sweeper.stop()
        assert calls


class TestStagingBudget:
    """r1 item 2: one session cannot fill the host-wide store."""

    async def test_over_the_hourly_budget_is_429_until_the_hour_passes(self, tmp_path):
        env = Env(tmp_path / "budget", budget=len(PDF) + len(MARKDOWN))
        session = await env.session()
        env.fetcher.bodies["https://example.com/d.md"] = MARKDOWN
        env.fetcher.bodies["https://example.com/n.pdf"] = PDF
        md_url, pdf_url = {"url": "https://example.com/d.md"}, {"url": "https://example.com/n.pdf"}
        assert env.submit(session, attachments=[md_url], idempotency_key="a").status_code == 201
        refused = env.submit(session, attachments=[md_url, pdf_url], idempotency_key="b")
        assert refused.status_code == 429
        assert len(env.fetcher.calls) == 3  # both urls were fetched, then refused
        env.fetcher.calls.clear()
        env.now += 1
        assert env.submit(session, attachments=[pdf_url], idempotency_key="c").status_code == 201
        spent = env.submit(session, attachments=[md_url], idempotency_key="d")
        assert spent.status_code == 429
        assert env.fetcher.calls == [("https://example.com/n.pdf", MAX_ATTACHMENT_BYTES)]
        refused = env.submit(session, attachments=[md_url, pdf_url], idempotency_key="b")
        detail = refused.json()["detail"]
        assert detail["code"] == "attachment_rate_limited"
        assert "notifications.attachments.session_staging_bytes_per_hour" in detail["message"]
        assert env.resolver.stats.rate_limited == 3
        other = await env.session()
        assert env.submit(other, attachments=[md_url, pdf_url]).status_code == 201
        env.now += 3601
        again = env.submit(session, attachments=[md_url, pdf_url], idempotency_key="b")
        assert again.status_code == 201

    async def test_resending_a_presented_file_costs_nothing(self, tmp_path):
        """r2 item 3 (Opus L4): a hard-linked pin adds no bytes, so it is not charged."""
        env = Env(tmp_path / "budget", budget=1)
        session = await env.session()
        pdf = await env.present(session, "n.pdf", PDF)
        for key in ("a", "b", "c"):
            response = env.submit(session, attachments=[{"file_id": pdf}], idempotency_key=key)
            assert response.status_code == 201, response.text
        assert env.resolver.stats.rate_limited == 0
        assert env.resolver._spent == {}

    async def test_two_concurrent_full_budget_sends_one_is_refused(self, tmp_path):
        """r2 item 3: the budget is reserved before the next await, so two sends of one
        session cannot both fit; the refusal is counted, the winner is charged once."""
        env = Env(tmp_path / "budget", budget=len(PDF))
        session = await env.session()
        env.fetcher.bodies["https://example.com/a.pdf"] = PDF
        env.fetcher.bodies["https://example.com/b.pdf"] = PDF
        results = await asyncio.gather(
            env.resolver.stage(
                session.id, [NotificationAttachmentRef(url="https://example.com/a.pdf")]
            ),
            env.resolver.stage(
                session.id, [NotificationAttachmentRef(url="https://example.com/b.pdf")]
            ),
            return_exceptions=True,
        )
        refused = [r for r in results if isinstance(r, NotificationAttachmentError)]
        staged = [r for r in results if not isinstance(r, BaseException)]
        assert len(refused) == 1 and len(staged) == 1
        assert refused[0].code == "attachment_rate_limited"
        assert env.resolver.stats.rate_limited == 1
        assert [c.size for c in env.resolver._spent[session.id]] == [len(PDF)]

    async def test_a_failed_send_gives_its_budget_back_and_empty_sessions_are_dropped(
        self, tmp_path, monkeypatch
    ):
        """r2 item 3: refund on failure; no per-session entry outlives its window."""
        env = Env(tmp_path / "budget", budget=len(PDF))
        session = await env.session()
        env.fetcher.bodies["https://example.com/a.pdf"] = PDF

        async def down(candidates):
            raise NotificationStoreUnavailableError("database is down")

        monkeypatch.setattr(env.store.feed, "project", down)
        client = TestClient(env.client.app, raise_server_exceptions=False)
        body = {"kind": "milestone", "title": "t", "idempotency_key": "k"}
        body["attachments"] = [{"url": "https://example.com/a.pdf"}]
        url = f"{PREFIX}/sessions/{session.id}/notifications"
        assert client.post(url, json=body, headers=headers()).status_code >= 500
        assert env.resolver._spent == {}  # refunded, and the empty entry dropped
        monkeypatch.undo()
        assert env.submit(session, attachments=body["attachments"]).status_code == 201
        assert session.id in env.resolver._spent
        env.now += 3601
        await env.resolver.sweep()
        assert env.resolver._spent == {}

    async def test_url_bytes_count_and_a_refusal_keeps_no_copy(self, tmp_path):
        env = Env(tmp_path / "budget", budget=len(PDF) - 1)
        session = await env.session()
        env.fetcher.bodies["https://example.com/a.pdf"] = PDF
        response = env.submit(session, attachments=[{"url": "https://example.com/a.pdf"}])
        assert response.status_code == 429
        assert _copies(env, session) == set() and _pins(env) == set()


def _backdate_copy(env: Env, session: Session, file_id: str, seconds: float) -> None:
    """Make a stored copy look stored (and last pinned) ``seconds`` ago."""
    folder = env.files._root / str(session.id) / file_id
    meta = json.loads((folder / "meta.json").read_text())
    old = datetime.now(UTC) - timedelta(seconds=seconds)
    meta["stored_at"] = old.isoformat()
    (folder / "meta.json").write_text(json.dumps(meta))
    os.utime(folder / "content", (old.timestamp(), old.timestamp()))


async def _project_turn(env: Env, session: Session, file_id: str, turn_id: str) -> str:
    draft = NotificationDraft(kind="milestone", title=turn_id, attachments=[{"file_id": file_id}])
    turn = build_notification_turn(
        draft, turn_id=turn_id, session_id=session.id, created_at="2026-12-08T10:00:00Z"
    )
    entry = SessionLogEntry(
        session_id=session.id,
        seq=1,
        kind="conversation.turn",
        payload={"type": "conversation.turn", "turn": turn},
        ts=datetime.now(UTC),
    )
    [created] = await env.service.project_log_entries(session, [entry])
    return str(created.id)


def _racing_referenced(env: Env, during_first_read):
    """The references as read *before* ``during_first_read`` commits a notification."""
    real = env.resolver._referenced
    calls: list[list[str]] = []

    async def referenced(digests: list[str]) -> set[str]:
        snapshot = await real(digests)
        calls.append(list(digests))
        if len(calls) == 1:
            await during_first_read()
        return snapshot

    env.resolver._referenced = referenced
    return calls


class TestFreeingRacesACommit:
    """r2 item 1 (Codex P1, Opus M1): a projection that commits while a sweep or a
    release is deciding never loses its pin (D2)."""

    async def test_a_sweep_keeps_a_pin_a_projection_commits_meanwhile(self, env):
        session = await env.session()
        md = await env.present(session, "d.md", MARKDOWN)
        staged = env.client.post(
            f"{PREFIX}/sessions/{session.id}/notifications/attachments",
            json={"attachments": [{"file_id": md}]},
            headers=headers(),
        )
        assert staged.status_code == 200  # handed on; its turn never came: an orphan
        projected: list[str] = []

        async def commit_a_turn() -> None:
            projected.append(await _project_turn(env, session, md, "nt_race"))

        _racing_referenced(env, commit_a_turn)
        later = datetime.now(UTC) + timedelta(seconds=GRACE + 1)
        result = await env.resolver.sweep(now=later)
        [nid] = projected
        assert env.feed()[nid]["attachments"][0]["state"] == "ready"
        assert result.unpinned == []
        assert _pins(env) == {_sha(MARKDOWN)}
        assert env.get(nid, 0).content == MARKDOWN

    async def test_a_release_keeps_a_pin_a_projection_commits_meanwhile(self, env):
        failed, other = await env.session(), await env.session()
        md = await env.present(failed, "d.md", MARKDOWN)
        same = await env.present(other, "same.md", MARKDOWN)
        batch = await env.resolver.stage(failed.id, [NotificationAttachmentRef(file_id=md)])
        assert batch.new_pins == [_sha(MARKDOWN)]
        projected: list[str] = []

        async def commit_a_turn() -> None:
            projected.append(await _project_turn(env, other, same, "nt_other"))

        _racing_referenced(env, commit_a_turn)
        await env.resolver.release(batch)  # the send that staged it failed
        [nid] = projected
        assert env.feed()[nid]["attachments"][0]["state"] == "ready"
        assert _pins(env) == {_sha(MARKDOWN)}
        await env.delete_session(other)
        assert env.get(nid, 0).content == MARKDOWN

    async def test_a_projection_holds_its_digests_until_it_returns(self, env, monkeypatch):
        session = await env.session()
        md = await env.present(session, "d.md", MARKDOWN)
        project = env.store.feed.project
        seen: list[dict] = []

        async def observing(candidates):
            seen.append(dict(env.resolver._held))
            return await project(candidates)

        monkeypatch.setattr(env.store.feed, "project", observing)
        await _project_turn(env, session, md, "nt_held")
        assert seen == [{_sha(MARKDOWN): 1}]
        assert env.resolver._held == {}

    async def test_a_failed_record_after_commit_keeps_the_referenced_url_copy(
        self, env, monkeypatch
    ):
        """r2 item 7 (Opus L6): release never deletes a copy a notification references."""
        session = await env.session()
        env.fetcher.bodies["https://example.com/a.pdf"] = PDF

        async def broken(notification):
            raise RuntimeError("announcing failed after the commit")

        monkeypatch.setattr(env.service, "_apply_supersedes", broken)
        client = TestClient(env.client.app, raise_server_exceptions=False)
        body = {"kind": "milestone", "title": "t", "idempotency_key": "k"}
        body["attachments"] = [{"url": "https://example.com/a.pdf"}]
        url = f"{PREFIX}/sessions/{session.id}/notifications"
        assert client.post(url, json=body, headers=headers()).status_code == 500
        [item] = env.feed().values()
        assert item["attachments"][0]["state"] == "ready"
        [recorded] = (await env.store.feed.get(UUID(item["id"]))).attachments
        assert _copies(env, session) == {recorded.file_id}  # still there for its receipt
        assert _pins(env) == {_sha(PDF)}
        assert env.resolver.stats.released_copies == 0


class TestRestagedUrlCopy:
    async def test_restaging_renews_the_copy_so_the_sweep_keeps_it(self, env):
        """r2 item 2 (Codex P2): restaging a url copy by its file_id after the grace
        period renews the copy too, so its turn still finds it."""
        session = await env.session()
        env.fetcher.bodies["https://example.com/a.pdf"] = PDF

        def stage(ref: dict) -> dict:
            response = env.client.post(
                f"{PREFIX}/sessions/{session.id}/notifications/attachments",
                json={"attachments": [ref]},
                headers=headers(),
            )
            assert response.status_code == 200, response.text
            return response.json()["attachments"][0]

        copy_id = stage({"url": "https://example.com/a.pdf"})["file_id"]
        _backdate_copy(env, session, copy_id, GRACE + 60)
        assert stage({"file_id": copy_id})["file_id"] == copy_id  # restaged, settled
        result = await env.resolver.sweep()
        assert result.deleted_copies == []
        nid = await _project_turn(env, session, copy_id, "nt_restaged")
        assert env.feed()[nid]["attachments"][0]["state"] == "ready"

    async def test_an_unused_copy_past_its_grace_is_still_swept(self, env):
        session = await env.session()
        env.fetcher.bodies["https://example.com/a.pdf"] = PDF
        response = env.client.post(
            f"{PREFIX}/sessions/{session.id}/notifications/attachments",
            json={"attachments": [{"url": "https://example.com/a.pdf"}]},
            headers=headers(),
        )
        copy_id = response.json()["attachments"][0]["file_id"]
        _backdate_copy(env, session, copy_id, GRACE + 60)
        assert (await env.resolver.sweep()).deleted_copies == [copy_id]


def _no_hard_links(monkeypatch) -> None:
    def no_link(src, dst):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(os, "link", no_link)


class TestCopiedPinsAreAdmitted:
    """r2 item 4 (Codex P2): a pin that must be a full copy is admitted under the
    quota, and at send time charged to the session's budget."""

    async def test_a_copied_pin_over_the_quota_is_refused_and_counted(self, tmp_path, monkeypatch):
        data = b"x" * 54
        env = Env(tmp_path / "q", quota=54)
        session = await env.session()
        file_id = await env.present(session, "a.txt", data)
        _no_hard_links(monkeypatch)
        response = env.client.post(
            f"{PREFIX}/sessions/{session.id}/notifications/attachments",
            json={"attachments": [{"file_id": file_id}]},
            headers=headers(),
        )
        assert response.status_code == 507
        assert response.json()["detail"]["code"] == "storage_full"
        assert (env.resolver.stats.storage_full, env.quota.refusals) == (1, 1)
        assert await env.files.total_bytes() == 54
        assert _pins(env) == set()

    async def test_a_copied_pin_that_fits_is_kept_and_charged(self, tmp_path, monkeypatch):
        env = Env(tmp_path / "q", quota=200)
        session = await env.session()
        file_id = await env.present(session, "a.md", MARKDOWN)
        _no_hard_links(monkeypatch)
        assert env.submit(session, attachments=[{"file_id": file_id}]).status_code == 201
        assert await env.files.total_bytes() == 2 * len(MARKDOWN)
        assert [c.size for c in env.resolver._spent[session.id]] == [len(MARKDOWN)]

    async def test_a_copied_pin_over_the_budget_is_429(self, tmp_path, monkeypatch):
        env = Env(tmp_path / "q", budget=len(MARKDOWN) - 1)
        session = await env.session()
        file_id = await env.present(session, "a.md", MARKDOWN)
        _no_hard_links(monkeypatch)
        response = env.submit(session, attachments=[{"file_id": file_id}])
        assert response.status_code == 429
        assert _pins(env) == set() and env.resolver.stats.rate_limited == 1

    async def test_a_projection_that_cannot_fit_its_copy_records_it_missing(
        self, tmp_path, monkeypatch, caplog
    ):
        env = Env(tmp_path / "q", quota=len(MARKDOWN))
        session = await env.session()
        file_id = await env.present(session, "a.md", MARKDOWN)
        _no_hard_links(monkeypatch)
        nid = await _project_turn(env, session, file_id, "nt_full")
        assert env.feed()[nid]["attachments"][0]["state"] == "missing"
        [recorded] = (await env.store.feed.get(UUID(nid))).attachments
        assert "presented_files.max_total_bytes" in recorded.error
        assert (env.resolver.stats.storage_full, env.resolver.stats.missing) == (1, 1)
        assert await env.files.total_bytes() == len(MARKDOWN)


class TestRefusals:
    async def test_an_unknown_file_is_404_and_names_the_attachment(self, env):
        session = await env.session()
        response = env.submit(session, attachments=[{"file_id": "pf_" + "0" * 32}])
        assert response.status_code == 404
        detail = response.json()["detail"]
        assert detail["code"] == "attachment_not_found"
        assert "attachments[0]" in detail["message"] and "present-file" in detail["message"]
        assert env.feed() == {}

    async def test_another_sessions_file_cannot_be_attached(self, env):
        mine, theirs = await env.session(), await env.session()
        file_id = await env.present(theirs, "a.md", MARKDOWN)
        assert env.submit(mine, attachments=[{"file_id": file_id}]).status_code == 404

    async def test_a_file_over_50_mib_is_413(self, env, tmp_path):
        big = Env(tmp_path / "big", quota=200 * 1024 * 1024)
        session = await big.session()
        file_id = await big.present(session, "huge.pdf", b"%PDF" + b"0" * MAX_ATTACHMENT_BYTES)
        response = big.submit(session, attachments=[{"file_id": file_id}])
        assert response.status_code == 413
        assert response.json()["detail"]["code"] == "attachment_too_large"
        assert "50 MiB" in response.json()["detail"]["message"]
        assert big.feed() == {}

    async def test_more_than_100_mib_in_all_is_413_and_nothing_is_copied(self, env, tmp_path):
        big = Env(tmp_path / "big", quota=400 * 1024 * 1024)
        session = await big.session()
        ids = [
            await big.present(session, f"p{i}.pdf", b"%PDF" + bytes([i]) * (40 * 1024 * 1024), i)
            for i in range(3)
        ]
        big.fetcher.bodies["https://example.com/a.pdf"] = PDF
        used = await big.files.total_bytes()
        response = big.submit(
            session,
            attachments=[{"file_id": i} for i in ids] + [{"url": "https://example.com/a.pdf"}],
        )
        assert response.status_code == 413
        assert response.json()["detail"]["code"] == "attachments_too_large"
        assert big.fetcher.calls == []  # refused before any url was fetched
        assert await big.files.total_bytes() == used
        assert big.feed() == {}

    async def test_a_url_over_50_mib_is_413(self, env):
        session = await env.session()
        env.fetcher.bodies["https://example.com/big.bin"] = b"x" * (MAX_ATTACHMENT_BYTES + 1)
        response = env.submit(session, attachments=[{"url": "https://example.com/big.bin"}])
        assert response.status_code == 413
        assert response.json()["detail"]["code"] == "attachment_too_large"

    async def test_an_unreachable_url_is_422_with_the_reason(self, env):
        session = await env.session()
        response = env.submit(session, attachments=[{"url": "https://example.com/gone.pdf"}])
        assert response.status_code == 422
        detail = response.json()["detail"]
        assert detail["code"] == "attachment_url_refused"
        assert "HTTP 404" in detail["message"]

    async def test_all_url_copies_share_one_deadline(self, tmp_path):
        """r1 item 5: each url is quick enough alone; together they pass the deadline."""
        env = Env(tmp_path / "slow", fetch_deadline=0.15)
        session = await env.session()
        for name in ("a", "b", "c"):
            url = f"https://example.com/{name}.pdf"
            env.fetcher.bodies[url] = PDF + name.encode()
            env.fetcher.delays[url] = 0.1
        response = env.submit(
            session,
            attachments=[{"url": f"https://example.com/{n}.pdf"} for n in ("a", "b", "c")],
        )
        assert response.status_code == 422
        detail = response.json()["detail"]
        assert detail["code"] == "attachment_url_refused"
        assert "notifications.attachments.fetch_timeout_seconds" in detail["message"]
        assert _copies(env, session) == set() and _pins(env) == set()

    async def test_a_full_store_is_507_storage_full_and_sends_the_text_only(self, tmp_path):
        """Design §10 (LEX-3065): nothing is half-written, the sender gets storage_full,
        and the notification still goes out text-only, saying so."""
        env = Env(tmp_path / "small", quota=len(PDF) + 10)
        session = await env.session()
        file_id = await env.present(session, "a.md", b"# a")
        env.fetcher.bodies["https://example.com/a.pdf"] = PDF
        env.fetcher.bodies["https://example.com/b.pdf"] = PDF + b"b"
        used = await env.files.total_bytes()
        response = env.submit(
            session,
            body="Q3 numbers",
            attachments=[
                {"file_id": file_id},
                {"url": "https://example.com/a.pdf"},
                {"url": "https://example.com/b.pdf"},
            ],
        )
        assert response.status_code == 507
        detail = response.json()["detail"]
        assert detail["code"] == "storage_full"
        assert detail["sent_text_only"] is True
        assert "presented_files.max_total_bytes" in detail["message"]
        assert "do not send it again" in detail["message"]
        assert await env.files.total_bytes() == used  # neither url copy was kept
        [item] = env.feed().values()
        assert str(item["id"]) == detail["notification_id"]
        assert item["attachments"] == []
        assert item["body"] == "Q3 numbers\n\nAttachment not stored (storage full)"
        assert env.resolver.stats.storage_full == 1

    async def test_invalid_fields_are_422_naming_the_field(self, env):
        session = await env.session()
        response = env.submit(session, stream="Not Valid")
        assert response.status_code == 422
        assert any(e["loc"][-1] == "stream" for e in response.json()["detail"])
        response = env.submit(session, attachments=[{"path": "/etc/passwd"}])
        assert response.status_code == 422
        assert "attachments" in json.dumps(response.json()["detail"])

    async def test_attachments_without_a_store_are_refused_with_the_remedy(self, env):
        env.service._attachments = None
        session = await env.session()
        response = env.submit(session, attachments=[{"file_id": "pf_" + "1" * 32}])
        assert response.status_code == 503
        assert "presented_files.enabled" in response.json()["detail"]["message"]


class TestServing:
    async def test_headers_etag_and_range(self, env):
        session = await env.session()
        md = await env.present(session, "digest.md", MARKDOWN)
        pdf = await env.present(session, "notes.pdf", PDF)
        nid = env.submit(session, attachments=[{"file_id": md}, {"file_id": pdf}]).json()["id"]

        markdown = env.get(nid, 0)
        assert markdown.status_code == 200 and markdown.content == MARKDOWN
        assert markdown.headers["content-type"] == "text/markdown; charset=utf-8"
        assert markdown.headers["x-content-type-options"] == "nosniff"
        assert markdown.headers["content-security-policy"] == "sandbox"
        assert markdown.headers["cache-control"] == "private, max-age=86400, immutable"
        assert markdown.headers["etag"] == f'"{_sha(MARKDOWN)}"'

        document = env.get(nid, 1)
        assert document.headers["content-type"] == "application/pdf"
        assert "content-security-policy" not in document.headers
        assert document.headers["x-content-type-options"] == "nosniff"

        partial = env.client.get(
            f"{PREFIX}/notifications/{nid}/attachments/1",
            headers={**headers(), "range": "bytes=0-3"},
        )
        assert partial.status_code == 206 and partial.content == PDF[:4]

    async def test_if_none_match_with_the_etag_is_304(self, env):
        """r1 item 10."""
        session = await env.session()
        md = await env.present(session, "digest.md", MARKDOWN)
        nid = env.submit(session, attachments=[{"file_id": md}]).json()["id"]
        url = f"{PREFIX}/notifications/{nid}/attachments/0"
        etag = f'"{_sha(MARKDOWN)}"'
        for header in (etag, f"W/{etag}", f'"other", {etag}', "*"):
            unchanged = env.client.get(url, headers={**headers(), "if-none-match": header})
            assert unchanged.status_code == 304 and unchanged.content == b""
            assert unchanged.headers["etag"] == etag
            assert unchanged.headers["cache-control"] == "private, max-age=86400, immutable"
        changed = env.client.get(url, headers={**headers(), "if-none-match": '"other"'})
        assert changed.status_code == 200 and changed.content == MARKDOWN
        assert env.client.get(url, headers={"if-none-match": etag}).status_code == 401

    async def test_a_pdf_named_html_file_is_served_as_sandboxed_html(self, env):
        session = await env.session()
        fake = await env.present(session, "report.pdf", FAKE_PDF)
        nid = env.submit(session, attachments=[{"file_id": fake}]).json()["id"]
        assert env.feed()[nid]["attachments"][0]["kind"] == "html"
        response = env.get(nid, 0)
        assert response.headers["content-type"] == "text/html; charset=utf-8"
        assert response.headers["content-security-policy"] == "sandbox"
        assert response.headers["x-content-type-options"] == "nosniff"

    async def test_deleting_the_session_keeps_the_file_and_the_item(self, env):
        session = await env.session()
        md = await env.present(session, "digest.md", MARKDOWN)
        nid = env.submit(session, attachments=[{"file_id": md}]).json()["id"]
        await env.delete_session(session)
        assert await env.files.get(session.id, md) is None  # the session's own copy is gone
        response = env.get(nid, 0)
        assert response.status_code == 200 and response.content == MARKDOWN
        assert env.feed()[nid]["attachments"][0]["state"] == "ready"
        assert await env.files.total_bytes() == len(MARKDOWN)  # still counted once

    async def test_identical_bytes_are_kept_once(self, env):
        session = await env.session()
        a = await env.present(session, "a.md", MARKDOWN, 1)
        b = await env.present(session, "b.md", MARKDOWN, 2)
        env.submit(session, attachments=[{"file_id": a}, {"file_id": b}])
        assert await env.files.total_bytes() == 2 * len(MARKDOWN)  # two session copies
        await env.delete_session(session)
        assert await env.files.total_bytes() == len(MARKDOWN)  # one pinned copy

    async def test_owner_scoping_and_auth(self, env):
        session = await env.session()
        md = await env.present(session, "digest.md", MARKDOWN)
        nid = env.submit(session, attachments=[{"file_id": md}]).json()["id"]
        assert env.get(nid, 0, user="owner-b").status_code == 404
        assert env.get(nid, 0, user=None).status_code == 401
        assert env.get(nid, 5).status_code == 404
        assert env.get("00000000-0000-0000-0000-000000000000", 0).status_code == 404

    async def test_thumbnails_are_404_until_s6(self, env):
        session = await env.session()
        md = await env.present(session, "digest.md", MARKDOWN)
        nid = env.submit(session, attachments=[{"file_id": md}]).json()["id"]
        url = f"{PREFIX}/notifications/{nid}/attachments/0/thumb"
        response = env.client.get(url, headers=headers())
        assert response.status_code == 404 and "no thumbnail" in response.json()["detail"]
        assert env.client.get(url, headers=headers("owner-b")).status_code == 404

    async def test_bytes_lost_from_disk_are_404_and_logged(self, env, caplog):
        session = await env.session()
        md = await env.present(session, "digest.md", MARKDOWN)
        nid = env.submit(session, attachments=[{"file_id": md}]).json()["id"]
        await env.delete_session(session)
        (env.files._root / "_pinned" / _sha(MARKDOWN)).unlink()
        response = env.get(nid, 0)
        assert response.status_code == 404 and "no longer on" in response.json()["detail"]
        assert "bytes are gone" in caplog.text


class TestStageRoute:
    async def test_stage_returns_file_ids_and_pins(self, env):
        session = await env.session()
        md = await env.present(session, "digest.md", MARKDOWN)
        env.fetcher.bodies["https://example.com/n.pdf"] = PDF
        response = env.client.post(
            f"{PREFIX}/sessions/{session.id}/notifications/attachments",
            json={"attachments": [{"file_id": md}, {"url": "https://example.com/n.pdf"}]},
            headers=headers(),
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["enabled"] is True
        assert [a["kind"] for a in body["attachments"]] == ["markdown", "pdf"]
        assert [a["role"] for a in body["attachments"]] == ["primary", "supporting"]
        assert body["attachments"][1]["file_id"].startswith("pf_")
        assert await env.files.get_pinned(_sha(PDF)) is not None

    async def test_stage_refusals_and_access(self, env):
        session = await env.session()
        url = f"{PREFIX}/sessions/{session.id}/notifications/attachments"
        missing = {"attachments": [{"file_id": "pf_" + "2" * 32}]}
        response = env.client.post(url, json=missing, headers=headers())
        assert response.status_code == 404
        assert response.json()["detail"]["code"] == "attachment_not_found"
        assert env.client.post(url, json=missing, headers=headers("owner-b")).status_code == 403
        assert env.client.post(url, json={}, headers=headers()).status_code == 422
        too_many = {"attachments": [{"file_id": "pf_" + "2" * 32}] * 11}
        assert env.client.post(url, json=too_many, headers=headers()).status_code == 422

    async def test_an_empty_stage_only_asks_whether_attachments_are_kept(self, tmp_path):
        """r2 item 6: the broker's question before an old-shape notify stages nothing."""
        for enabled in (True, False):
            env = Env(tmp_path / str(enabled), enabled=enabled)
            session = await env.session()
            response = env.client.post(
                f"{PREFIX}/sessions/{session.id}/notifications/attachments",
                json={"attachments": []},
                headers=headers(),
            )
            assert response.json() == {"enabled": enabled, "attachments": []}
            assert env.resolver.stats.staged == 0

    async def test_two_primaries_are_422_naming_the_field(self, env):
        """r1 item 6: the same rule as the notify body, never a 500."""
        session = await env.session()
        md = await env.present(session, "digest.md", MARKDOWN)
        pdf = await env.present(session, "notes.pdf", PDF)
        response = env.client.post(
            f"{PREFIX}/sessions/{session.id}/notifications/attachments",
            json={
                "attachments": [
                    {"file_id": md, "role": "primary"},
                    {"file_id": pdf, "role": "primary"},
                ]
            },
            headers=headers(),
        )
        assert response.status_code == 422
        [error] = response.json()["detail"]
        assert error["loc"][-1] == "attachments"
        assert "at most one attachment may have role=primary" in error["msg"]
        assert await env.files.get_pinned(_sha(MARKDOWN)) is None

    async def test_stage_with_attachments_off(self, tmp_path):
        env = Env(tmp_path / "off", enabled=False)
        session = await env.session()
        response = env.client.post(
            f"{PREFIX}/sessions/{session.id}/notifications/attachments",
            json={"attachments": [{"file_id": "pf_" + "3" * 32}]},
            headers=headers(),
        )
        assert response.json() == {"enabled": False, "attachments": []}


class TestFlagOff:
    async def test_new_fields_are_accepted_and_ignored(self, tmp_path):
        env = Env(tmp_path / "off", enabled=False)
        session = await env.session()
        md = await env.present(session, "digest.md", MARKDOWN)
        response = env.submit(
            session,
            details="d",
            attachments=[{"file_id": md}],
            sensitivity="private",
            delivery="silent",
            stream="digest",
            supersedes="x",
        )
        assert response.status_code == 201
        # Flag off: none of the LEX-3057 keys, in the submit answer or the feed.
        assert not set(RICH_WIRE_KEYS) & set(response.json())
        assert "attachment_receipts" not in response.json()
        item = env.feed()[response.json()["id"]]
        assert not set(RICH_WIRE_KEYS) & set(item)
        assert item["title"] == "Digest" and item["image"] is None
        assert await env.files.get_pinned(_sha(MARKDOWN)) is None
        notification = await env.service.list_for_session(OWNER, session.id, after=0, limit=5)
        [event_item] = notification[0]
        event = notification_event(event_item, {}, rich=False)
        assert not set(RICH_WIRE_KEYS) & set(event.data)
        assert set(RICH_WIRE_KEYS) <= set(notification_event(event_item, {}).data)


class TestReplayAndStreams:
    async def test_a_replayed_projection_resolves_nothing_again(self, env, caplog):
        """r1 item 9: no second pin, no second missing report."""
        session = await env.session()
        draft = NotificationDraft(
            kind="milestone", title="t", attachments=[{"file_id": "pf_" + "4" * 32}]
        )
        turn = build_notification_turn(
            draft, turn_id="nt_r", session_id=session.id, created_at="2026-12-08T10:00:00Z"
        )
        entry = SessionLogEntry(
            session_id=session.id,
            seq=1,
            kind="conversation.turn",
            payload={"type": "conversation.turn", "turn": turn},
            ts=datetime.now(UTC),
        )
        assert len(await env.service.project_log_entries(session, [entry])) == 1
        assert await env.service.project_log_entries(session, [entry]) == []
        assert env.resolver.stats.missing == 1
        assert caplog.text.count("is missing") == 1

    async def test_supersede_stays_in_its_stream(self, env):
        """r1 item 12: the same owner AND the same stream."""
        one, two = await env.session(), await env.session()
        a = env.submit(one, correlation_id="digest-am", idempotency_key="a").json()["id"]
        b = env.submit(two, correlation_id="digest-am", idempotency_key="b").json()["id"]
        c = env.submit(
            one, correlation_id="digest-am", stream="digest", idempotency_key="c"
        ).json()["id"]
        # Session two's default stream is itself: only its own earlier item goes.
        env.submit(two, supersedes="digest-am", idempotency_key="d")
        feed = env.feed()
        assert feed[b]["superseded_by"] is not None
        assert feed[a]["superseded_by"] is None and feed[c]["superseded_by"] is None
        # An explicit stream reaches across sessions of the same owner.
        e = env.submit(two, supersedes="digest-am", stream="digest", idempotency_key="e").json()
        feed = env.feed()
        assert feed[c]["superseded_by"] == e["id"]
        assert feed[a]["superseded_by"] is None


class TestProjectionAndLegacy:
    async def _project(self, env, session, draft: NotificationDraft, turn_id: str = "nt_1"):
        turn = build_notification_turn(
            draft, turn_id=turn_id, session_id=session.id, created_at="2026-12-08T10:00:00Z"
        )
        entry = SessionLogEntry(
            session_id=session.id,
            seq=1,
            kind="conversation.turn",
            payload={"type": "conversation.turn", "turn": turn},
            ts=datetime.now(UTC),
        )
        [created] = await env.service.project_log_entries(session, [entry])
        return str(created.id)

    async def test_a_turn_with_attachments_is_recorded_and_pinned(self, env):
        session = await env.session()
        md = await env.present(session, "digest.md", MARKDOWN)
        nid = await self._project(
            env,
            session,
            NotificationDraft(kind="milestone", title="t", attachments=[{"file_id": md}]),
        )
        await env.delete_session(session)
        assert env.get(nid, 0).content == MARKDOWN

    async def test_a_missing_file_in_a_turn_is_recorded_missing_and_logged(self, env, caplog):
        session = await env.session()
        draft = NotificationDraft(
            kind="milestone",
            title="t",
            attachments=[{"file_id": "pf_" + "4" * 32}, {"url": "https://example.com/x"}],
        )
        nid = await self._project(env, session, draft)
        attachments = env.feed()[nid]["attachments"]
        assert [a["state"] for a in attachments] == ["missing", "missing"]
        assert env.get(nid, 0).status_code == 404
        assert "is missing" in caplog.text
        assert env.resolver.stats.missing == 2

    async def test_one_unpinnable_file_is_missing_and_the_rest_are_recorded(
        self, env, monkeypatch, caplog
    ):
        """r1 item 3: an OSError or a vanished pin marks that attachment missing only."""
        session = await env.session()
        md = await env.present(session, "digest.md", MARKDOWN)
        pdf = await env.present(session, "notes.pdf", PDF)
        png = await env.present(session, "a.png", PNG)
        pin, get_pinned = env.files.pin, env.files.get_pinned

        async def flaky_pin(session_id, file_id):
            if file_id == pdf:
                raise OSError(5, "Input/output error")
            return await pin(session_id, file_id)

        async def vanishing(sha256):
            return None if sha256 == _sha(PNG) else await get_pinned(sha256)

        monkeypatch.setattr(env.files, "pin", flaky_pin)
        monkeypatch.setattr(env.files, "get_pinned", vanishing)
        draft = NotificationDraft(
            kind="milestone",
            title="t",
            attachments=[{"file_id": md}, {"file_id": pdf}, {"file_id": png}],
        )
        nid = await self._project(env, session, draft)
        attachments = env.feed()[nid]["attachments"]
        assert [a["state"] for a in attachments] == ["ready", "missing", "missing"]
        assert "could not pin" in caplog.text and "vanished" in caplog.text

    async def test_legacy_image_and_file_links_map_to_attachments(self, env):
        session = await env.session()
        image = await env.present(session, "latency.png", PNG)
        numbers = await env.present(session, "numbers.csv", b"a,b\n1,2\n")
        links = [
            {"label": "Raw numbers", "kind": "file", "file_id": numbers},
            {"label": "PR", "kind": "pr", "url": "https://git/pr/1"},
        ]
        draft = NotificationDraft(
            kind="milestone",
            title="Chart",
            image={"file_id": image, "alt": "Latency by week"},
            links=links,
        )
        nid = await self._project(env, session, draft)
        item = env.feed()[nid]
        assert [(a["role"], a["kind"], a["label"], a["alt"]) for a in item["attachments"]] == [
            ("primary", "image", None, "Latency by week"),
            ("supporting", "text", "Raw numbers", None),
        ]
        # Old readers keep image and links exactly as before.
        assert item["links"] == [
            {"label": "Raw numbers", "url": None, "kind": "file", "file_id": numbers},
            {"label": "PR", "url": "https://git/pr/1", "kind": "pr", "file_id": None},
        ]
        assert item["image_state"] == "pending"

    @pytest.mark.parametrize("enabled", [True, False])
    async def test_old_shape_items_match_the_base_exactly(self, tmp_path, enabled):
        """r1 item 13: an old-shape image:{file_id} and links[kind=file] call is served as
        base b51dde9bb served it; flag on adds only the LEX-3057 keys."""
        recorded = json.loads(LEGACY_BASE.read_text())["items"]
        env = Env(tmp_path / "legacy", enabled=enabled)
        session = Session(
            id=LEGACY_SESSION, name="legacy-s", owner_id="owner-a", tenant_id="tenant-a"
        )
        await env.sessions.create(session)
        drafts = _legacy_drafts()
        for seq, (name, draft) in enumerate(drafts.items(), start=1):
            turn = build_notification_turn(
                draft,
                turn_id=f"nt_{name}",
                session_id=session.id,
                created_at="2026-12-08T10:00:00Z",
            )
            entry = SessionLogEntry(
                session_id=session.id,
                seq=seq,
                kind="conversation.turn",
                payload={"type": "conversation.turn", "turn": turn},
                ts=datetime.now(UTC),
            )
            await env.service.project_log_entries(session, [entry])
        by_title = {item["title"]: item for item in env.feed().values()}
        for name, draft in drafts.items():
            item = {k: v for k, v in by_title[draft.title].items() if k != "created_at"}
            # Every item says whose copy it is (approver copies); an original is nobody's.
            assert item.pop("copy_of") is None
            base = recorded[name]
            for key in ("image", "image_state", "image_error", "links"):
                assert item[key] == base[key], (name, key)
            assert {k: v for k, v in item.items() if k not in RICH_WIRE_KEYS} == base
            if enabled:
                assert set(item) - set(base) == set(RICH_WIRE_KEYS)
                # The files were never presented here: mapped, and recorded missing.
                assert [a["state"] for a in item["attachments"]] == ["missing"]
            else:
                assert item == base

    async def test_explicit_attachments_turn_off_the_legacy_mapping(self, env):
        session = await env.session()
        image = await env.present(session, "a.png", PNG)
        md = await env.present(session, "d.md", MARKDOWN)
        draft = NotificationDraft(
            kind="milestone", title="t", image={"file_id": image}, attachments=[{"file_id": md}]
        )
        nid = await self._project(env, session, draft)
        assert [a["kind"] for a in env.feed()[nid]["attachments"]] == ["markdown"]


class TestGoldenFixture:
    """The fixture shared with the app (LEX-3060) round-trips through the serializer."""

    def test_round_trip(self) -> None:
        golden = json.loads(GOLDEN.read_text())
        read_ids = set()
        items = []
        for raw in golden["items"]:
            notification = _notification_from(raw)
            if raw["read"] and raw["seq"] > golden["read_through_seq"]:
                read_ids.add(notification.id)
            items.append(
                NotificationResponse.build(notification, golden["read_through_seq"], read_ids)
            )
        page = NotificationFeedResponse(
            revision=golden["revision"],
            items=items,
            next_before=golden["next_before"],
            head_seq=golden["head_seq"],
            read_through_seq=golden["read_through_seq"],
            unread_count=golden["unread_count"],
        )
        assert page.model_dump(mode="json") == golden

    def test_fixture_covers_the_four_cases(self) -> None:
        items = json.loads(GOLDEN.read_text())["items"]
        digest, private, legacy, superseded = items
        assert [a["kind"] for a in digest["attachments"]] == ["markdown", "pdf"]
        assert (digest["stream"], digest["delivery"]) == ("digest", "passive")
        assert private["sensitivity"] == "private"
        assert [a["kind"] for a in private["attachments"]] == ["image"]
        assert superseded["superseded_by"] == digest["id"]
        assert legacy["image"] is not None and legacy["links"][0]["kind"] == "file"


def _notification_from(raw: dict) -> Notification:
    metadata = {"turn_id": raw["turn_id"]}
    for key in ("details", "supersedes"):
        if raw[key] is not None:
            metadata[key] = raw[key]
    for key, default in (("sensitivity", "normal"), ("delivery", "auto")):
        if raw[key] != default:
            metadata[key] = raw[key]
    if raw["stream"] != raw["session_id"]:
        metadata["stream"] = raw["stream"]
    image = raw["image"]
    return Notification(
        id=raw["id"],
        seq=raw["seq"],
        dedupe_key=f"golden:{raw['id']}",
        session_id=raw["session_id"],
        session_seq=raw["session_seq"],
        session_name=raw["session_name"],
        owner_id=raw["owner_id"],
        kind=raw["kind"],
        severity=raw["severity"],
        source=raw["source"],
        title=raw["title"],
        body=raw["body"],
        links=raw["links"],
        engine=raw["engine"],
        correlation_id=raw["correlation_id"],
        metadata=metadata,
        created_at=raw["created_at"],
        image=NotificationImage(
            state=raw["image_state"],
            alt=image["alt"],
            mime=image["mime"],
            width=image["width"],
            height=image["height"],
        )
        if image
        else None,
        superseded_by=raw["superseded_by"],
        attachments=[
            NotificationAttachment(
                index=a["index"],
                role=a["role"],
                file_id="pf_" + "c" * 32,
                kind=a["kind"],
                name=a["name"],
                mime=a["mime"],
                size=a["size"],
                sha256="0" * 64,
                label=a["label"],
                alt=a["alt"],
                state=a["state"],
            )
            for a in raw["attachments"]
        ],
    )
