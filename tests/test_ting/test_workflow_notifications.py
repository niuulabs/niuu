"""A workflow run's progress, as notifications, delivered to the owner's webhook subscriptions."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from typing import Any
from uuid import uuid4

import httpx
import pytest

from niuu.ports.channel_resolver import ChannelResolverPort, NotificationChannelUnavailableError
from tests.test_ting.stubs import InMemoryNotificationSubscriptions
from tests.test_ting.test_notification_service import RecordingChannel, StubChannelFactory
from tests.test_ting.test_workflow_progress_events import (
    OWNER,
    RUN_NAME,
    RUN_SLUG,
    RecordingBus,
    told_run,
)
from ting.adapters.memory_event_bus import InMemoryEventBus
from ting.adapters.subscription_channels import SubscriptionChannelResolver
from ting.domain.notification_subscriptions import (
    InvalidSubscriptionError,
    NotificationSubscription,
    SubscribedChannel,
    event_type_matches,
    webhook_config,
)
from ting.domain.services.notification import NotificationService
from ting.ports.event_bus import TingEvent
from ting.ports.notification_channel import Notification, NotificationChannel, NotificationUrgency

STEP_DATA = {
    "owner_id": OWNER,
    "run_id": "6f1c2b8e-0000-4000-8000-000000000001",
    "run_slug": RUN_SLUG,
    "run_name": RUN_NAME,
    "node_id": "ticket-work",
    "activation_id": "6f1c2b8e-0000-4000-8000-000000000002",
    "attempt": 1,
}
STEP_FIELDS = {"member": "ticket-worker", "session_id": "session-1", "step_kind": "stage_member"}
HOOK = "https://hooks.example.com/ting"
SECRET = "s3cret"


def service(
    *,
    channels: list[NotificationChannel] | None = None,
    subscriptions: ChannelResolverPort | None = None,
) -> NotificationService:
    return NotificationService(
        InMemoryEventBus(),
        StubChannelFactory({OWNER: list(channels or [])}),
        subscriptions=subscriptions,
    )


async def mapped(event: str, data: dict[str, Any], owner_id: str = "") -> Notification:
    notification = await service()._map_event(TingEvent(event=event, data=data, owner_id=owner_id))
    assert notification is not None
    return notification


# --- the progress events as notifications -----------------------------------------------


async def test_a_closed_step_maps_every_field_to_string_metadata() -> None:
    data = STEP_DATA | STEP_FIELDS | {"ending": "verdict", "verdict": "done", "produced_event": "x"}

    notification = await mapped("workflow.step.closed", data)

    assert notification.event_type == "workflow.step.closed"
    assert notification.urgency is NotificationUrgency.LOW
    assert notification.owner_id == OWNER
    assert notification.title == "Workflow step closed"
    assert (
        notification.body
        == f'Run "{RUN_NAME}": step ticket-work (ticket-worker) closed (verdict done).'
    )
    assert notification.metadata == {key: str(value) for key, value in data.items()}
    assert all(isinstance(value, str) for value in notification.metadata.values())


async def test_a_failed_close_is_urgent() -> None:
    data = STEP_DATA | STEP_FIELDS | {"ending": "failed", "verdict": "", "produced_event": ""}

    notification = await mapped("workflow.step.closed", data)

    assert (notification.title, notification.urgency) == (
        "Workflow step failed",
        NotificationUrgency.HIGH,
    )


async def test_a_waiting_gate_is_urgent_and_a_pickup_and_an_answer_are_not() -> None:
    waiting = await mapped("workflow.gate.waiting", STEP_DATA)
    pickup = await mapped("workflow.step.picked_up", STEP_DATA | STEP_FIELDS)
    answered = await mapped("workflow.gate.resolved", STEP_DATA | {"decision": "changes_requested"})

    assert waiting.urgency is NotificationUrgency.HIGH
    assert waiting.metadata == {key: str(value) for key, value in STEP_DATA.items()}
    assert pickup.urgency is NotificationUrgency.LOW
    assert pickup.body == f'Run "{RUN_NAME}": ticket-worker took up step ticket-work.'
    assert answered.urgency is NotificationUrgency.LOW
    assert answered.metadata["decision"] == "changes_requested"
    assert answered.body.endswith("was answered (changes requested).")


async def test_absent_fields_read_as_empty_strings() -> None:
    notification = await mapped(
        "workflow.gate.waiting", {"owner_id": OWNER, "node_id": "gate", "attempt": 2}
    )

    assert notification.metadata == {
        "owner_id": OWNER,
        "run_id": "",
        "run_slug": "",
        "run_name": "",
        "node_id": "gate",
        "activation_id": "",
        "attempt": "2",
    }


async def test_a_progress_event_without_an_owner_notifies_nobody() -> None:
    event = TingEvent(event="workflow.step.picked_up", data=STEP_DATA | {"owner_id": ""})

    assert await service()._map_event(event) is None


@pytest.mark.parametrize(
    ("event", "status", "title", "urgency"),
    [
        ("workflow.campaign.completed", "completed", "Workflow run completed", "low"),
        ("workflow.campaign.failed", "failed", "Workflow run failed", "high"),
        ("workflow.campaign.canceled", "canceled", "Workflow run canceled", "low"),
    ],
)
async def test_a_runs_end_maps_to_a_notification(
    event: str, status: str, title: str, urgency: str
) -> None:
    data = {
        "campaign_id": "c-1",
        "slug": RUN_SLUG,
        "name": RUN_NAME,
        "status": status,
        "workflow_id": "w-1",
        "active_stage_id": None,
    }
    if status == "failed":
        data["error"] = "the build is broken"

    notification = await mapped(event, data, owner_id=OWNER)

    assert (notification.event_type, notification.title, notification.urgency.value) == (
        event,
        title,
        urgency,
    )
    assert notification.metadata == {
        "owner_id": OWNER,
        "run_id": "c-1",
        "run_slug": RUN_SLUG,
        "run_name": RUN_NAME,
        "status": status,
        "error": "the build is broken" if status == "failed" else "",
    }
    if status == "failed":
        assert notification.body == f'Run "{RUN_NAME}" failed.\nError: the build is broken'


async def test_an_update_of_a_run_is_not_a_notification() -> None:
    event = TingEvent(
        event="workflow.campaign.updated", data={"campaign_id": "c-1"}, owner_id=OWNER
    )

    assert await service()._map_event(event) is None


# --- who receives what ---------------------------------------------------------------


class FixedResolver(ChannelResolverPort):
    def __init__(self, channels: list[NotificationChannel]) -> None:
        self.channels = channels

    async def for_owner(self, owner_id: str) -> list[NotificationChannel]:
        return self.channels


class BrokenResolver(ChannelResolverPort):
    async def for_owner(self, owner_id: str) -> list[NotificationChannel]:
        raise NotificationChannelUnavailableError("Messaging connection c1 has no credential")


def run_state_changed() -> TingEvent:
    return TingEvent(
        event="run.state_changed",
        data={"status": "REVIEW", "tracker_id": "NIU-1", "owner_id": OWNER},
    )


def step_closed() -> TingEvent:
    return TingEvent(
        event="workflow.step.closed",
        data=STEP_DATA | STEP_FIELDS | {"ending": "done", "verdict": "", "produced_event": ""},
        owner_id=OWNER,
    )


async def test_a_runs_progress_goes_only_to_the_owners_subscriptions() -> None:
    messaging, subscribed = RecordingChannel(), RecordingChannel()
    notifications = service(channels=[messaging], subscriptions=FixedResolver([subscribed]))

    await notifications._handle_event(step_closed())
    await notifications._handle_event(run_state_changed())

    assert [n.event_type for n in messaging.sent] == ["run.review"]
    assert [n.event_type for n in subscribed.sent] == ["workflow.step.closed", "run.review"]


async def test_without_subscriptions_the_owners_channels_get_what_they_always_did() -> None:
    messaging = RecordingChannel()
    notifications = service(channels=[messaging])

    await notifications._handle_event(step_closed())
    await notifications._handle_event(run_state_changed())

    assert [n.event_type for n in messaging.sent] == ["run.review"]


async def test_a_broken_messaging_connection_does_not_keep_a_subscription_from_its_delivery() -> (
    None
):
    subscribed = RecordingChannel()
    notifications = NotificationService(
        InMemoryEventBus(), BrokenResolver(), subscriptions=FixedResolver([subscribed])
    )

    with pytest.raises(ExceptionGroup) as raised:
        await notifications._handle_event(run_state_changed())

    assert [n.event_type for n in subscribed.sent] == ["run.review"]
    assert isinstance(raised.value.exceptions[0], NotificationChannelUnavailableError)


# --- event_types ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("event_types", "event_type", "expected"),
    [
        (None, "workflow.step.closed", True),
        (None, "run.review", True),
        (["workflow.step.closed"], "workflow.step.closed", True),
        (["workflow.step.closed"], "workflow.step.picked_up", False),
        (["workflow.step"], "workflow.step.closed", False),
        (["workflow."], "workflow.gate.waiting", True),
        (["workflow.*"], "workflow.campaign.failed", True),
        (["workflow.gate*"], "workflow.gate.resolved", True),
        (["*"], "run.review", True),
        (["workflow."], "run.review", False),
        (["run.review", "workflow.gate."], "workflow.gate.waiting", True),
    ],
)
def test_event_types_match_an_exact_type_or_a_prefix(
    event_types: list[str] | None, event_type: str, expected: bool
) -> None:
    assert event_type_matches(event_type, event_types) is expected


def _notification(event_type: str, urgency: NotificationUrgency) -> Notification:
    return Notification("t", "b", urgency, OWNER, event_type)


def test_a_subscribed_channel_delivers_only_what_its_event_types_match() -> None:
    every = SubscribedChannel(RecordingChannel(), None)
    workflow_only = SubscribedChannel(RecordingChannel(), ["workflow."])
    urgent = SubscribedChannel(RecordingChannel(min_urgency=NotificationUrgency.HIGH), None)

    closed = _notification("workflow.step.closed", NotificationUrgency.LOW)
    review = _notification("run.review", NotificationUrgency.HIGH)

    assert every.should_notify(closed) and every.should_notify(review)
    assert workflow_only.should_notify(closed) and not workflow_only.should_notify(review)
    # The channel's own rule still applies.
    assert not urgent.should_notify(closed) and urgent.should_notify(review)


# --- the subscription rows as channels -----------------------------------------------


def _client(received: list[httpx.Request]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        received.append(request)
        return httpx.Response(200)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_the_resolver_builds_the_owners_enabled_webhooks_only() -> None:
    rows = InMemoryNotificationSubscriptions()
    await rows.create(OWNER, "webhook", {"url": HOOK, "secret": SECRET}, enabled=True)
    await rows.create(
        OWNER,
        "webhook",
        {"url": HOOK, "secret": SECRET, "event_types": ["workflow."]},
        enabled=True,
    )
    await rows.create(OWNER, "webhook", {"url": HOOK, "secret": SECRET}, enabled=False)
    await rows.create(OWNER, "telegram", {"chat_id": "42"}, enabled=True)
    await rows.create("someone-else", "webhook", {"url": HOOK, "secret": SECRET}, enabled=True)
    resolver = SubscriptionChannelResolver(rows, client=_client([]))

    channels = await resolver.for_owner(OWNER)
    await resolver.close()

    assert len(channels) == 2
    review = _notification("run.review", NotificationUrgency.HIGH)
    assert [channel.should_notify(review) for channel in channels] == [True, False]


async def test_a_stored_row_that_cannot_deliver_is_raised_not_skipped() -> None:
    rows = InMemoryNotificationSubscriptions()
    bad = await rows.create(OWNER, "webhook", {"url": "ftp://example.com"}, enabled=True)
    resolver = SubscriptionChannelResolver(rows, client=_client([]))

    with pytest.raises(NotificationChannelUnavailableError, match=str(bad.id)):
        await resolver.for_owner(OWNER)
    await resolver.close()


def test_a_webhook_config_is_checked() -> None:
    checked = webhook_config(
        {"url": f" {HOOK} ", "secret": SECRET, "event_types": [" workflow. "], "headers": {}},
        allow_http=False,
    )
    assert checked == {"url": HOOK, "secret": SECRET, "event_types": ["workflow."], "headers": {}}
    assert webhook_config({"url": "http://localhost:9000/x", "secret": "s"}, allow_http=True)

    for config, message in [
        ({"url": "http://example.com/x", "secret": "s"}, "https URL"),
        ({"url": "https:///x", "secret": "s"}, "with a host"),
        ({"secret": "s"}, "url is required"),
        ({"url": HOOK, "secret": "  "}, "secret is required"),
        ({"url": HOOK, "secret": "s", "event_types": []}, "non-empty list"),
        ({"url": HOOK, "secret": "s", "event_types": "workflow."}, "non-empty list"),
        ({"url": HOOK, "secret": "s", "event_types": ["ok", ""]}, "non-empty string"),
        ({"url": HOOK, "secret": "s", "event_types": [3]}, "non-empty string"),
        ({"url": HOOK, "secret": "s", "headers": ["x"]}, "object"),
        ({"url": HOOK, "secret": "s", "headers": {"X-A": 1}}, "string values"),
        ({"url": HOOK, "secret": "s", "headers": {"X-Niuu-Signature": "x"}}, "set by the webhook"),
        ({"url": HOOK, "secret": "s", "min_urgency": "high"}, "not min_urgency"),
    ]:
        with pytest.raises(InvalidSubscriptionError, match=message):
            webhook_config(config, allow_http=False)


def test_a_subscription_reads_back_with_its_secret_and_header_values_redacted() -> None:
    row = NotificationSubscription(
        id=uuid4(),
        owner_id=OWNER,
        channel="webhook",
        config={"url": HOOK, "secret": SECRET, "headers": {"Authorization": "Bearer t"}},
    )

    assert row.redacted_config() == {
        "url": HOOK,
        "secret": "***",
        "headers": {"Authorization": "***"},
    }
    assert row.config["secret"] == SECRET
    assert row.event_types is None


# --- end to end: a close becomes a signed POST ------------------------------------------


async def test_a_close_is_posted_signed_to_the_owners_webhook() -> None:
    received: list[httpx.Request] = []
    rows = InMemoryNotificationSubscriptions()
    await rows.create(
        OWNER,
        "webhook",
        {"url": HOOK, "secret": SECRET, "event_types": ["workflow.step.closed"]},
        enabled=True,
    )
    resolver = SubscriptionChannelResolver(rows, client=_client(received))
    bus = RecordingBus()
    messaging = RecordingChannel()
    notifications = NotificationService(
        bus, StubChannelFactory({OWNER: [messaging]}), subscriptions=resolver
    )
    await notifications.start()
    run = told_run(bus)
    try:
        await run.launch()
        worker = run.current("ticket-work")
        await run.close(worker, "done", {"summary": "implemented"})
        for _ in range(200):
            if received:
                break
            await asyncio.sleep(0.01)
        # Let the loop take the gate's event too, which this subscription does not want.
        await asyncio.sleep(0.05)
    finally:
        await notifications.stop()
        await resolver.close()

    assert notifications.stats.failed_events == 0
    (request,) = received
    assert str(request.url) == HOOK
    assert request.headers["content-type"] == "application/json"
    expected = hmac.new(SECRET.encode(), request.content, hashlib.sha256).hexdigest()
    assert request.headers["x-niuu-signature"] == f"sha256={expected}"
    body = json.loads(request.content)
    assert set(body) == {
        "event_type",
        "title",
        "body",
        "urgency",
        "owner_id",
        "metadata",
        "timestamp",
    }
    assert (body["event_type"], body["urgency"], body["owner_id"]) == (
        "workflow.step.closed",
        "low",
        OWNER,
    )
    assert body["metadata"] == {
        "owner_id": OWNER,
        "run_id": str(run.run_id),
        "run_slug": RUN_SLUG,
        "run_name": RUN_NAME,
        "node_id": "ticket-work",
        "activation_id": str(worker.id),
        "attempt": "1",
        "member": "ticket-worker",
        "session_id": "session-ticket-worker",
        "step_kind": "stage_member",
        "ending": "verdict",
        "verdict": "done",
        "produced_event": "ticket.work.ready_for_gate",
    }
    # The owner's messaging channel is not sent a run's progress.
    assert messaging.sent == []
