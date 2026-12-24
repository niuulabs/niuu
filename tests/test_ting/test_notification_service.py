"""Tests for the notification service, channel factory, and Telegram adapter."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from uuid import UUID, uuid4

import httpx
import pytest

from niuu.domain.connection_adapters import ConnectionAdapters
from niuu.domain.models import IntegrationConnection, IntegrationType
from niuu.ports.channel_resolver import NotificationChannelUnavailableError
from niuu.ports.notifications import NotificationDeliveryError
from ting.adapters.memory_event_bus import InMemoryEventBus
from ting.adapters.notification_channel_factory import NotificationChannelFactory
from ting.adapters.telegram_notification import TelegramNotificationAdapter
from ting.domain.models import Run, RunStatus  # Run.id used in event construction
from ting.domain.services.notification import NotificationService
from ting.domain.workflow_steps import NOTIFY_STEP_FLAGGED
from ting.ports.channel_resolver import ChannelResolverPort
from ting.ports.event_bus import TingEvent
from ting.ports.notification_channel import (
    Notification,
    NotificationChannel,
    NotificationUrgency,
)

from .conftest import StubCredentialStore, StubIntegrationRepo

# ---------------------------------------------------------------------------
# Fixtures / Stubs
# ---------------------------------------------------------------------------

NOW = datetime.now(UTC)


class RecordingChannel(NotificationChannel):
    """In-memory channel that records sent notifications."""

    def __init__(self, *, min_urgency: NotificationUrgency = NotificationUrgency.LOW) -> None:
        self.sent: list[Notification] = []
        self._min_urgency = min_urgency
        self._urgency_rank = {
            NotificationUrgency.LOW: 0,
            NotificationUrgency.MEDIUM: 1,
            NotificationUrgency.HIGH: 2,
        }

    def should_notify(self, notification: Notification) -> bool:
        return (
            self._urgency_rank.get(notification.urgency, 0) >= self._urgency_rank[self._min_urgency]
        )

    async def send(self, notification: Notification) -> None:
        self.sent.append(notification)


class FailingChannel(NotificationChannel):
    """Channel that always raises on send."""

    def should_notify(self, notification: Notification) -> bool:
        return True

    async def send(self, notification: Notification) -> None:
        raise NotificationDeliveryError("hooks.example.com returned HTTP 500", retryable=True)


class UnresolvableChannelFactory(ChannelResolverPort):
    async def for_owner(self, owner_id: str) -> list[NotificationChannel]:
        raise NotificationChannelUnavailableError("Messaging connection c1 has no credential")


class StubChannelFactory(ChannelResolverPort):
    """Factory that returns pre-configured channels."""

    def __init__(self, channels: dict[str, list[NotificationChannel]] | None = None) -> None:
        self._channels = channels or {}

    async def for_owner(self, owner_id: str) -> list[NotificationChannel]:
        return self._channels.get(owner_id, [])


def _make_run(
    run_id: UUID | None = None,
    status: RunStatus = RunStatus.REVIEW,
    tracker_id: str = "NIU-100",
    pr_url: str | None = None,
) -> Run:
    return Run(
        id=run_id or uuid4(),
        phase_id=uuid4(),
        tracker_id=tracker_id,
        name="Test run",
        description="Implement feature",
        acceptance_criteria=["tests pass"],
        declared_files=["src/main.py"],
        estimate_hours=2.0,
        status=status,
        session_id="session-1",
        branch="run/test",
        chronicle_summary=None,
        pr_url=pr_url,
        pr_id=None,
        retry_count=0,
        created_at=NOW,
        updated_at=NOW,
    )


# ---------------------------------------------------------------------------
# NotificationChannel port tests
# ---------------------------------------------------------------------------


class TestNotificationModel:
    def test_notification_fields(self) -> None:
        n = Notification(
            title="Test",
            body="Body text",
            urgency=NotificationUrgency.HIGH,
            owner_id="user-1",
            event_type="run.review",
        )
        assert n.title == "Test"
        assert n.urgency == NotificationUrgency.HIGH
        assert n.metadata == {}

    def test_notification_with_metadata(self) -> None:
        n = Notification(
            title="Test",
            body="Body",
            urgency=NotificationUrgency.LOW,
            owner_id="user-1",
            event_type="run.merged",
            metadata={"pr_url": "https://example.com"},
        )
        assert n.metadata["pr_url"] == "https://example.com"


class TestNotificationUrgency:
    def test_urgency_values(self) -> None:
        assert NotificationUrgency.LOW == "low"
        assert NotificationUrgency.MEDIUM == "medium"
        assert NotificationUrgency.HIGH == "high"


# ---------------------------------------------------------------------------
# TelegramNotificationAdapter tests
# ---------------------------------------------------------------------------


class TestTelegramNotificationAdapter:
    def test_should_notify_all_urgencies(self) -> None:
        adapter = TelegramNotificationAdapter(bot_token="tok", chat_id="123", min_urgency="low")
        for urgency in NotificationUrgency:
            n = Notification(title="T", body="B", urgency=urgency, owner_id="u", event_type="e")
            assert adapter.should_notify(n) is True

    def test_should_notify_medium_filter(self) -> None:
        adapter = TelegramNotificationAdapter(bot_token="tok", chat_id="123", min_urgency="medium")
        low = Notification(
            title="T", body="B", urgency=NotificationUrgency.LOW, owner_id="u", event_type="e"
        )
        medium = Notification(
            title="T", body="B", urgency=NotificationUrgency.MEDIUM, owner_id="u", event_type="e"
        )
        high = Notification(
            title="T", body="B", urgency=NotificationUrgency.HIGH, owner_id="u", event_type="e"
        )
        assert adapter.should_notify(low) is False
        assert adapter.should_notify(medium) is True
        assert adapter.should_notify(high) is True

    def test_should_notify_high_filter(self) -> None:
        adapter = TelegramNotificationAdapter(bot_token="tok", chat_id="123", min_urgency="high")
        low = Notification(
            title="T", body="B", urgency=NotificationUrgency.LOW, owner_id="u", event_type="e"
        )
        high = Notification(
            title="T", body="B", urgency=NotificationUrgency.HIGH, owner_id="u", event_type="e"
        )
        assert adapter.should_notify(low) is False
        assert adapter.should_notify(high) is True

    def test_adapter_accepts_notify_only_and_message_thread_id(self) -> None:
        adapter = TelegramNotificationAdapter(
            bot_token="tok",
            chat_id="123",
            notify_only=True,
            message_thread_id=7,
        )
        assert adapter._message_thread_id == 7  # noqa: SLF001

    def test_format_message_basic(self) -> None:
        n = Notification(
            title="Run ready",
            body="Run NIU-100 is ready.",
            urgency=NotificationUrgency.HIGH,
            owner_id="u",
            event_type="run.review",
        )
        msg = TelegramNotificationAdapter._format_message(n)
        assert "*Run ready*" in msg
        assert "Run NIU-100 is ready." in msg

    def test_format_message_with_pr_url(self) -> None:
        n = Notification(
            title="Run ready",
            body="Run NIU-100 is ready.",
            urgency=NotificationUrgency.HIGH,
            owner_id="u",
            event_type="run.review",
            metadata={"pr_url": "https://github.com/org/repo/pull/42"},
        )
        msg = TelegramNotificationAdapter._format_message(n)
        assert "[View PR](https://github.com/org/repo/pull/42)" in msg

    def test_format_message_with_tracker_id(self) -> None:
        n = Notification(
            title="Run ready",
            body="Run NIU-100 is ready.",
            urgency=NotificationUrgency.HIGH,
            owner_id="u",
            event_type="run.review",
            metadata={"tracker_id": "NIU-100"},
        )
        msg = TelegramNotificationAdapter._format_message(n)
        assert "Ticket: NIU-100" in msg

    @pytest.mark.asyncio
    async def test_send_no_bot_token_raises(self) -> None:
        adapter = TelegramNotificationAdapter(bot_token="", chat_id="123")
        n = Notification(
            title="T", body="B", urgency=NotificationUrgency.HIGH, owner_id="u", event_type="e"
        )
        with pytest.raises(NotificationDeliveryError, match="bot_token") as raised:
            await adapter.send(n)
        assert raised.value.retryable is False

    @pytest.mark.asyncio
    async def test_send_http_error_raises(self) -> None:
        import respx

        with respx.mock:
            respx.post("https://api.telegram.org/bottok/sendMessage").respond(500)
            adapter = TelegramNotificationAdapter(bot_token="tok", chat_id="123")
            n = Notification(
                title="T", body="B", urgency=NotificationUrgency.HIGH, owner_id="u", event_type="e"
            )
            with pytest.raises(NotificationDeliveryError, match="HTTP 500") as raised:
                await adapter.send(n)
            assert raised.value.retryable is True
            await adapter.close()

    @pytest.mark.asyncio
    async def test_send_success(self) -> None:
        """Successful send should call Telegram API."""
        import respx

        with respx.mock:
            route = respx.post("https://api.telegram.org/bottok123/sendMessage").respond(
                200, json={"ok": True}
            )
            adapter = TelegramNotificationAdapter(bot_token="tok123", chat_id="456")
            n = Notification(
                title="Run ready",
                body="Run NIU-100 is ready.",
                urgency=NotificationUrgency.HIGH,
                owner_id="u",
                event_type="run.review",
            )
            await adapter.send(n)

            assert route.called
            await adapter.close()

    @pytest.mark.asyncio
    async def test_send_includes_message_thread_id_when_configured(self) -> None:
        import respx

        with respx.mock:
            route = respx.post("https://api.telegram.org/bottok123/sendMessage").respond(
                200, json={"ok": True}
            )
            adapter = TelegramNotificationAdapter(
                bot_token="tok123",
                chat_id="456",
                message_thread_id=9,
            )
            n = Notification(
                title="Need feedback",
                body="We need your feedback.",
                urgency=NotificationUrgency.HIGH,
                owner_id="u",
                event_type="run.feedback_requested",
            )
            await adapter.send(n)

            assert route.called
            payload = route.calls[0].request.content.decode()
            assert '"message_thread_id":9' in payload
            await adapter.close()

    @pytest.mark.asyncio
    async def test_send_connection_error_raises_without_the_token(self) -> None:
        import respx

        with respx.mock:
            respx.post("https://api.telegram.org/bottok/sendMessage").mock(
                side_effect=httpx.ConnectError("Connection refused")
            )
            adapter = TelegramNotificationAdapter(bot_token="tok", chat_id="123")
            n = Notification(
                title="T", body="B", urgency=NotificationUrgency.HIGH, owner_id="u", event_type="e"
            )
            with pytest.raises(NotificationDeliveryError, match="ConnectError") as raised:
                await adapter.send(n)
            assert "tok" not in str(raised.value)
            await adapter.close()


# ---------------------------------------------------------------------------
# NotificationChannelFactory tests
# ---------------------------------------------------------------------------


class TestNotificationChannelFactory:
    @pytest.mark.asyncio
    async def test_no_connections(self) -> None:
        repo = StubIntegrationRepo()
        cred_store = StubCredentialStore()
        factory = NotificationChannelFactory(repo, cred_store)
        channels = await factory.for_owner("user-1")
        assert channels == []

    @pytest.mark.asyncio
    async def test_disabled_connection_skipped(self) -> None:
        conn = IntegrationConnection(
            id="conn-1",
            owner_id="user-1",
            integration_type=IntegrationType.MESSAGING,
            adapter="ting.adapters.telegram_notification.TelegramNotificationAdapter",
            credential_name="tg-cred",
            config={"chat_id": "123"},
            enabled=False,
            created_at=NOW,
            updated_at=NOW,
        )
        repo = StubIntegrationRepo(connections=[conn])
        cred_store = StubCredentialStore(values={"user:user-1:tg-cred": {"bot_token": "tok"}})
        factory = NotificationChannelFactory(repo, cred_store)
        channels = await factory.for_owner("user-1")
        assert channels == []

    @pytest.mark.asyncio
    async def test_missing_credential_raises(self) -> None:
        conn = IntegrationConnection(
            id="conn-1",
            owner_id="user-1",
            integration_type=IntegrationType.MESSAGING,
            adapter="ting.adapters.telegram_notification.TelegramNotificationAdapter",
            credential_name="tg-cred",
            config={"chat_id": "123"},
            enabled=True,
            created_at=NOW,
            updated_at=NOW,
        )
        repo = StubIntegrationRepo(connections=[conn])
        cred_store = StubCredentialStore()  # No credentials
        factory = NotificationChannelFactory(repo, cred_store)
        with pytest.raises(NotificationChannelUnavailableError, match="conn-1.*'tg-cred'"):
            await factory.for_owner("user-1")

    @pytest.mark.asyncio
    async def test_valid_connection_creates_adapter(self) -> None:
        conn = IntegrationConnection(
            id="conn-1",
            owner_id="user-1",
            integration_type=IntegrationType.MESSAGING,
            adapter="ting.adapters.telegram_notification.TelegramNotificationAdapter",
            credential_name="tg-cred",
            config={"chat_id": "123"},
            enabled=True,
            created_at=NOW,
            updated_at=NOW,
        )
        repo = StubIntegrationRepo(connections=[conn])
        cred_store = StubCredentialStore(values={"user:user-1:tg-cred": {"bot_token": "tok"}})
        factory = NotificationChannelFactory(repo, cred_store)
        channels = await factory.for_owner("user-1")
        assert len(channels) == 1
        assert isinstance(channels[0], TelegramNotificationAdapter)

    @pytest.mark.asyncio
    async def test_valid_connection_allows_extra_telegram_config(self) -> None:
        conn = IntegrationConnection(
            id="conn-1",
            owner_id="user-1",
            integration_type=IntegrationType.MESSAGING,
            adapter="ting.adapters.telegram_notification.TelegramNotificationAdapter",
            credential_name="tg-cred",
            config={"chat_id": "123", "notify_only": True, "message_thread_id": 11},
            enabled=True,
            created_at=NOW,
            updated_at=NOW,
        )
        repo = StubIntegrationRepo(connections=[conn])
        cred_store = StubCredentialStore(values={"user:user-1:tg-cred": {"bot_token": "tok"}})
        factory = NotificationChannelFactory(repo, cred_store)
        channels = await factory.for_owner("user-1")

        assert len(channels) == 1
        assert isinstance(channels[0], TelegramNotificationAdapter)
        assert channels[0]._message_thread_id == 11  # noqa: SLF001

    @pytest.mark.asyncio
    async def test_invalid_adapter_path_raises(self) -> None:
        conn = IntegrationConnection(
            id="conn-1",
            owner_id="user-1",
            integration_type=IntegrationType.MESSAGING,
            adapter="nonexistent.module.Adapter",
            credential_name="cred",
            config={},
            enabled=True,
            created_at=NOW,
            updated_at=NOW,
        )
        repo = StubIntegrationRepo(connections=[conn])
        cred_store = StubCredentialStore(values={"user:user-1:cred": {"key": "val"}})
        factory = NotificationChannelFactory(
            repo, cred_store, adapters=ConnectionAdapters(["nonexistent.module.Adapter"])
        )
        with pytest.raises(
            NotificationChannelUnavailableError, match="nonexistent.module.Adapter.*ModuleNotFound"
        ) as raised:
            await factory.for_owner("user-1")
        assert "val" not in str(raised.value)
        assert raised.value.__cause__ is None

    @pytest.mark.asyncio
    async def test_multiple_connections(self) -> None:
        conns = [
            IntegrationConnection(
                id=f"conn-{i}",
                owner_id="user-1",
                integration_type=IntegrationType.MESSAGING,
                adapter="ting.adapters.telegram_notification.TelegramNotificationAdapter",
                credential_name=f"tg-cred-{i}",
                config={"chat_id": f"chat-{i}"},
                enabled=True,
                created_at=NOW,
                updated_at=NOW,
            )
            for i in range(3)
        ]
        repo = StubIntegrationRepo(connections=conns)
        cred_store = StubCredentialStore(
            values={f"user:user-1:tg-cred-{i}": {"bot_token": f"tok-{i}"} for i in range(3)}
        )
        factory = NotificationChannelFactory(repo, cred_store)
        channels = await factory.for_owner("user-1")
        assert len(channels) == 3


# ---------------------------------------------------------------------------
# NotificationService tests
# ---------------------------------------------------------------------------


class TestNotificationServiceLifecycle:
    @pytest.mark.asyncio
    async def test_start_stop(self) -> None:
        event_bus = InMemoryEventBus()
        factory = StubChannelFactory()
        service = NotificationService(event_bus, factory)

        assert service.running is False
        await service.start()
        assert service.running is True
        assert event_bus.client_count == 1

        await service.stop()
        assert service.running is False
        assert event_bus.client_count == 0

    @pytest.mark.asyncio
    async def test_stop_when_not_started(self) -> None:
        event_bus = InMemoryEventBus()
        factory = StubChannelFactory()
        service = NotificationService(event_bus, factory)
        await service.stop()  # Should not raise


class TestNotificationServiceEventMapping:
    @pytest.mark.asyncio
    async def test_run_review_notification(self) -> None:
        """run.state_changed → REVIEW should produce a HIGH urgency notification."""
        event_bus = InMemoryEventBus()
        channel = RecordingChannel()
        factory = StubChannelFactory(channels={"user-1": [channel]})

        run = _make_run(tracker_id="NIU-200")

        service = NotificationService(event_bus, factory)
        await service.start()

        await event_bus.emit(
            TingEvent(
                event="run.state_changed",
                data={
                    "run_id": str(run.id),
                    "status": "REVIEW",
                    "tracker_id": "NIU-200",
                    "pr_url": "https://github.com/org/repo/pull/1",
                    "owner_id": "user-1",
                },
            )
        )

        # Give the background task time to process
        await asyncio.sleep(0.1)
        await service.stop()

        assert len(channel.sent) == 1
        n = channel.sent[0]
        assert n.urgency == NotificationUrgency.HIGH
        assert "NIU-200" in n.body
        assert n.owner_id == "user-1"
        assert n.metadata.get("pr_url") == "https://github.com/org/repo/pull/1"

    @pytest.mark.asyncio
    async def test_run_failed_notification(self) -> None:
        event_bus = InMemoryEventBus()
        channel = RecordingChannel()
        factory = StubChannelFactory(channels={"user-1": [channel]})

        run = _make_run(tracker_id="NIU-201", status=RunStatus.FAILED)

        service = NotificationService(event_bus, factory)
        await service.start()

        await event_bus.emit(
            TingEvent(
                event="run.state_changed",
                data={
                    "run_id": str(run.id),
                    "status": "FAILED",
                    "tracker_id": "NIU-201",
                    "retry_count": 2,
                    "owner_id": "user-1",
                },
            )
        )

        await asyncio.sleep(0.1)
        await service.stop()

        assert len(channel.sent) == 1
        n = channel.sent[0]
        assert n.urgency == NotificationUrgency.HIGH
        assert "failed" in n.title.lower()
        assert "NIU-201" in n.body

    @pytest.mark.asyncio
    async def test_run_merged_notification(self) -> None:
        event_bus = InMemoryEventBus()
        channel = RecordingChannel()
        factory = StubChannelFactory(channels={"user-1": [channel]})

        run = _make_run(tracker_id="NIU-202", status=RunStatus.MERGED)

        service = NotificationService(event_bus, factory)
        await service.start()

        await event_bus.emit(
            TingEvent(
                event="run.state_changed",
                data={
                    "run_id": str(run.id),
                    "status": "MERGED",
                    "tracker_id": "NIU-202",
                    "owner_id": "user-1",
                },
            )
        )

        await asyncio.sleep(0.1)
        await service.stop()

        assert len(channel.sent) == 1
        assert channel.sent[0].urgency == NotificationUrgency.LOW

    @pytest.mark.asyncio
    async def test_unmapped_status_ignored(self) -> None:
        """Events with statuses not in the mapping should be ignored."""
        event_bus = InMemoryEventBus()
        channel = RecordingChannel()
        factory = StubChannelFactory(channels={"user-1": [channel]})

        service = NotificationService(event_bus, factory)
        await service.start()

        await event_bus.emit(
            TingEvent(
                event="run.state_changed",
                data={"run_id": str(uuid4()), "status": "RUNNING"},
            )
        )

        await asyncio.sleep(0.1)
        await service.stop()

        assert len(channel.sent) == 0

    @pytest.mark.asyncio
    async def test_unknown_event_type_ignored(self) -> None:
        event_bus = InMemoryEventBus()
        channel = RecordingChannel()
        factory = StubChannelFactory(channels={"user-1": [channel]})

        service = NotificationService(event_bus, factory)
        await service.start()

        await event_bus.emit(TingEvent(event="some.unknown.event", data={"foo": "bar"}))

        await asyncio.sleep(0.1)
        await service.stop()

        assert len(channel.sent) == 0

    @pytest.mark.asyncio
    async def test_no_owner_found_skips_notification(self) -> None:
        """Events where owner cannot be resolved should be skipped."""
        event_bus = InMemoryEventBus()
        channel = RecordingChannel()
        factory = StubChannelFactory(channels={"user-1": [channel]})
        # saga is None → owner cannot be resolved

        service = NotificationService(event_bus, factory)
        await service.start()

        await event_bus.emit(
            TingEvent(
                event="run.state_changed",
                data={"run_id": str(uuid4()), "status": "REVIEW"},
            )
        )

        await asyncio.sleep(0.1)
        await service.stop()

        assert len(channel.sent) == 0

    @pytest.mark.asyncio
    async def test_no_channels_configured(self) -> None:
        """If owner has no channels, notification is silently dropped."""
        event_bus = InMemoryEventBus()
        factory = StubChannelFactory()  # No channels for anyone

        run = _make_run(tracker_id="NIU-300")

        service = NotificationService(event_bus, factory)
        await service.start()

        await event_bus.emit(
            TingEvent(
                event="run.state_changed",
                data={
                    "run_id": str(run.id),
                    "status": "REVIEW",
                    "tracker_id": "NIU-300",
                    "owner_id": "user-99",
                },
            )
        )

        await asyncio.sleep(0.1)
        await service.stop()
        # No assertion needed — just verifying no crash

    @pytest.mark.asyncio
    async def test_channel_send_error_is_counted_after_every_channel_is_tried(self) -> None:
        """A failed channel fails the event; the other channels are still tried."""
        event_bus = InMemoryEventBus()
        failing = FailingChannel()
        recording = RecordingChannel()
        factory = StubChannelFactory(channels={"user-1": [failing, recording]})

        run = _make_run(tracker_id="NIU-400")

        service = NotificationService(event_bus, factory)
        await service.start()

        await event_bus.emit(
            TingEvent(
                event="run.state_changed",
                data={
                    "run_id": str(run.id),
                    "status": "REVIEW",
                    "tracker_id": "NIU-400",
                    "owner_id": "user-1",
                },
            )
        )

        await asyncio.sleep(0.1)
        await service.stop()

        assert len(recording.sent) == 1
        assert service.stats.delivered == 1
        assert service.stats.failed_deliveries == 1
        assert service.stats.failed_events == 1
        assert service.stats.last_failure == (
            "run.state_changed: hooks.example.com returned HTTP 500"
        )

    @pytest.mark.asyncio
    async def test_unresolvable_channels_fail_the_event_and_the_loop_keeps_running(
        self,
    ) -> None:
        event_bus = InMemoryEventBus()
        service = NotificationService(event_bus, UnresolvableChannelFactory())
        await service.start()

        for tracker_id in ("NIU-401", "NIU-402"):
            await event_bus.emit(
                TingEvent(
                    event="run.state_changed",
                    data={"status": "REVIEW", "tracker_id": tracker_id, "owner_id": "user-1"},
                )
            )
        await asyncio.sleep(0.1)
        assert service.running is True
        await service.stop()

        assert service.stats.failed_events == 2
        assert service.stats.delivered == 0
        assert "Messaging connection c1 has no credential" in service.stats.last_failure

    @pytest.mark.asyncio
    async def test_unexpected_errors_are_reported_by_type_only(self) -> None:
        class LeakyChannel(RecordingChannel):
            async def send(self, notification: Notification) -> None:
                raise RuntimeError("https://hooks.example.com/secret-path")

        event_bus = InMemoryEventBus()
        service = NotificationService(
            event_bus, StubChannelFactory(channels={"user-1": [LeakyChannel()]})
        )
        await service.start()
        await event_bus.emit(
            TingEvent(
                event="run.state_changed",
                data={"status": "REVIEW", "tracker_id": "NIU-403", "owner_id": "user-1"},
            )
        )
        await asyncio.sleep(0.1)
        await service.stop()

        assert service.stats.last_failure == "run.state_changed: RuntimeError"

    @pytest.mark.asyncio
    async def test_urgency_filter_respected(self) -> None:
        """Channel with high min_urgency should skip low notifications."""
        event_bus = InMemoryEventBus()
        channel = RecordingChannel(min_urgency=NotificationUrgency.HIGH)
        factory = StubChannelFactory(channels={"user-1": [channel]})

        run = _make_run(tracker_id="NIU-500", status=RunStatus.MERGED)

        service = NotificationService(event_bus, factory)
        await service.start()

        await event_bus.emit(
            TingEvent(
                event="run.state_changed",
                data={
                    "run_id": str(run.id),
                    "status": "MERGED",
                    "tracker_id": "NIU-500",
                    "owner_id": "user-1",
                },
            )
        )

        await asyncio.sleep(0.1)
        await service.stop()

        assert len(channel.sent) == 0

    @pytest.mark.asyncio
    async def test_saga_pr_created_notification(self) -> None:
        event_bus = InMemoryEventBus()
        channel = RecordingChannel()
        factory = StubChannelFactory(channels={"user-1": [channel]})

        service = NotificationService(event_bus, factory)
        await service.start()

        await event_bus.emit(
            TingEvent(
                event="saga.pr_created",
                data={
                    "owner_id": "user-1",
                    "saga_name": "Auth rewrite",
                    "pr_url": "https://github.com/org/repo/pull/99",
                },
            )
        )

        await asyncio.sleep(0.1)
        await service.stop()

        assert len(channel.sent) == 1
        n = channel.sent[0]
        assert n.urgency == NotificationUrgency.HIGH
        assert "Auth rewrite" in n.body
        assert n.metadata.get("pr_url") == "https://github.com/org/repo/pull/99"

    @pytest.mark.asyncio
    async def test_saga_pr_created_no_owner(self) -> None:
        event_bus = InMemoryEventBus()
        channel = RecordingChannel()
        factory = StubChannelFactory(channels={"user-1": [channel]})

        service = NotificationService(event_bus, factory)
        await service.start()

        await event_bus.emit(TingEvent(event="saga.pr_created", data={"saga_name": "X"}))

        await asyncio.sleep(0.1)
        await service.stop()

        assert len(channel.sent) == 0

    @pytest.mark.asyncio
    async def test_phase_unlocked_notification(self) -> None:
        event_bus = InMemoryEventBus()
        channel = RecordingChannel()
        factory = StubChannelFactory(channels={"user-1": [channel]})

        service = NotificationService(event_bus, factory)
        await service.start()

        await event_bus.emit(
            TingEvent(
                event="phase.unlocked",
                data={
                    "owner_id": "user-1",
                    "phase_number": 2,
                    "queued_runs": 5,
                },
            )
        )

        await asyncio.sleep(0.1)
        await service.stop()

        assert len(channel.sent) == 1
        n = channel.sent[0]
        assert n.urgency == NotificationUrgency.MEDIUM
        assert "Phase 2" in n.body
        assert "5 runs" in n.body

    @pytest.mark.asyncio
    async def test_phase_unlocked_no_owner(self) -> None:
        event_bus = InMemoryEventBus()
        channel = RecordingChannel()
        factory = StubChannelFactory(channels={"user-1": [channel]})

        service = NotificationService(event_bus, factory)
        await service.start()

        await event_bus.emit(
            TingEvent(event="phase.unlocked", data={"phase_number": 1, "queued_runs": 3})
        )

        await asyncio.sleep(0.1)
        await service.stop()

        assert len(channel.sent) == 0

    @pytest.mark.asyncio
    async def test_feedback_requested_notification(self) -> None:
        event_bus = InMemoryEventBus()
        channel = RecordingChannel()
        factory = StubChannelFactory(channels={"user-1": [channel]})

        service = NotificationService(event_bus, factory)
        await service.start()

        await event_bus.emit(
            TingEvent(
                event="run.feedback_requested",
                data={
                    "owner_id": "user-1",
                    "run_id": str(uuid4()),
                    "saga_id": str(uuid4()),
                    "run_name": "Research Council: permanent vs ephemeral Mimir",
                    "summary": "We need your call on the final recommendation.",
                    "reason": "needs_feedback",
                    "ui_path": "/ting/sagas/00000000-0000-0000-0000-000000000001",
                },
            )
        )

        await asyncio.sleep(0.1)
        await service.stop()

        assert len(channel.sent) == 1
        notification = channel.sent[0]
        assert notification.title == "We need your feedback"
        assert "final recommendation" in notification.body
        assert "/ting/sagas/00000000-0000-0000-0000-000000000001" in notification.body
        assert (
            notification.metadata["ui_path"] == "/ting/sagas/00000000-0000-0000-0000-000000000001"
        )

    @pytest.mark.asyncio
    async def test_a_stuck_workflow_step_notifies_its_owner_with_a_link_to_the_run(self) -> None:
        event_bus = InMemoryEventBus()
        channel = RecordingChannel()
        factory = StubChannelFactory(channels={"user-1": [channel]})
        service = NotificationService(event_bus, factory, public_origin="https://niuu.example")
        await service.start()

        await event_bus.emit(
            TingEvent(
                event=NOTIFY_STEP_FLAGGED,
                owner_id="user-1",
                data={
                    "owner_id": "user-1",
                    "run_id": str(uuid4()),
                    "run_slug": "add-endpoint-0123",
                    "run_name": "add-endpoint",
                    "activation_id": str(uuid4()),
                    "node_id": "implement",
                    "member": "coder",
                    "kind": "unclosed",
                    "since": "2026-11-08T09:00:00+00:00",
                    "detail": "its session ses-1 ended a turn without closing the step",
                    "next": "Retry or reassign it, or abort the run.",
                    "ui_path": "/ting/review/run/add-endpoint-0123",
                },
            )
        )
        await asyncio.sleep(0.1)
        await service.stop()

        [notification] = channel.sent
        assert notification.title == "Workflow step is stuck"
        assert notification.urgency is NotificationUrgency.HIGH
        assert notification.event_type == NOTIFY_STEP_FLAGGED
        for expected in (
            "add-endpoint",
            "implement (coder)",
            "unclosed",
            "since 2026-11-08T09:00:00+00:00",
            "ended a turn without closing the step",
            "Retry or reassign it",
            "Run: https://niuu.example/ting/review/run/add-endpoint-0123",
        ):
            assert expected in notification.body
        assert notification.metadata["flag"] == "unclosed"
        assert notification.metadata["run_slug"] == "add-endpoint-0123"
        assert notification.metadata["ui_url"] == (
            "https://niuu.example/ting/review/run/add-endpoint-0123"
        )

    @pytest.mark.asyncio
    async def test_a_stuck_step_without_an_owner_notifies_nobody(self) -> None:
        event_bus = InMemoryEventBus()
        channel = RecordingChannel()
        service = NotificationService(event_bus, StubChannelFactory(channels={"user-1": [channel]}))
        await service.start()

        await event_bus.emit(TingEvent(event=NOTIFY_STEP_FLAGGED, data={"kind": "overdue"}))
        await asyncio.sleep(0.1)
        await service.stop()

        assert channel.sent == []

    @pytest.mark.asyncio
    async def test_tracker_id_falls_back_to_run_id(self) -> None:
        """When event data lacks tracker_id, fall back to run_id in notification body."""
        event_bus = InMemoryEventBus()
        channel = RecordingChannel()
        factory = StubChannelFactory(channels={"user-1": [channel]})

        run_id = str(uuid4())

        service = NotificationService(event_bus, factory)
        await service.start()

        # Emit with run_id but no tracker_id — service uses run_id as fallback
        await event_bus.emit(
            TingEvent(
                event="run.state_changed",
                data={"run_id": run_id, "status": "REVIEW", "owner_id": "user-1"},
            )
        )

        await asyncio.sleep(0.1)
        await service.stop()

        assert len(channel.sent) == 1
        assert run_id in channel.sent[0].body


# ---------------------------------------------------------------------------
# Config tests
# ---------------------------------------------------------------------------


class TestNotificationConfig:
    def test_defaults(self) -> None:
        from ting.config import NotificationConfig

        cfg = NotificationConfig()
        assert cfg.enabled is True

    def test_custom(self) -> None:
        from ting.config import NotificationConfig

        cfg = NotificationConfig(enabled=False)
        assert cfg.enabled is False

    def test_settings_includes_notification(self) -> None:
        from ting.config import Settings

        s = Settings()
        assert hasattr(s, "notification")
        assert s.notification.enabled is True
