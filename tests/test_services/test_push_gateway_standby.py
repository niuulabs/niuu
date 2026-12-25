"""The push gateway runs the StandBy slide show (LEX-3052), with a fake clock."""

from __future__ import annotations

import json
import os
from dataclasses import replace

import pytest

from tests.support.push_fakes import (
    MINI,
    START,
    THOR,
    Clock,
    FakeApns,
    FakeDeviceRepository,
    FakeGuildFeed,
    FakePushDeliveryRepository,
    alert_settings,
    device,
    gateway_settings,
    guild_notification,
)
from volundr.adapters.outbound.json_agent_directory import JsonAgentDirectory
from volundr.domain.push import (
    ApnsResult,
    LiveActivityEvent,
    PushTestKind,
    PushTokenKind,
    live_activity_content_state,
    live_activity_payload,
)
from volundr.domain.push_ports import AgentDirectory, GuildFeedError
from volundr.domain.services.push_gateway import (
    LiveActivitySettings,
    PushGateway,
    PushGatewaySettings,
    StandbySettings,
)
from volundr.domain.standby import (
    STANDBY_PAYLOAD_MAX_BYTES,
    STANDBY_THUMBNAIL_PAYLOAD_KEY,
    AgentIdentity,
    StandbyPolicy,
)

PROJECT = "ec956870-f116-4730-85be-ae5c97c0e89c"
PUBLIC = "http://thor.tail737f2a.ts.net:8080"
STEVE = AgentIdentity(
    agent_id="steve", display_name="Steve", session="lexi-coordinator", role="Lexi Flight lead"
)


class FakeAgents(AgentDirectory):
    def __init__(self, *agents: AgentIdentity) -> None:
        self.by_session: dict[str, list[AgentIdentity]] = {}
        for agent in agents:
            self.by_session.setdefault(agent.session, []).append(agent)

    def agents(self, session_name: str) -> tuple[AgentIdentity, ...]:
        return tuple(self.by_session.get(session_name, ()))

    def health(self) -> dict[str, object]:
        return {"reload_failures": 0}

    def lookup(self, session_name: str, nodes: tuple[str, ...] = ()) -> AgentIdentity | None:
        # Spelled out (the port has it) so this fake also runs against c61b2a457.
        names = {node.lower() for node in nodes}
        for agent in self.agents(session_name):
            if agent.host is None or agent.host.lower() in names:
                return agent
        return None


def standby(**overrides) -> StandbySettings:
    values = {
        "enabled": True,
        "policy": StandbyPolicy(
            projects=frozenset({PROJECT}),
            kinds=frozenset({"milestone", "reply_ready", "attention", "decision", "error", "info"}),
            sources=frozenset({"agent"}),
            exclude_words=frozenset({"private", "personal", "health", "family"}),
            exclude_session_patterns=("*voice-runner*",),
            exclude_agents=frozenset(),
        ),
    }
    values.update(overrides)
    return StandbySettings(**values)


def settings(*, start_enabled: bool = False, **standby_overrides) -> PushGatewaySettings:
    return gateway_settings(
        live_activity=LiveActivitySettings(
            enabled=True,
            priority=10,
            stale_seconds=28800,
            start_enabled=start_enabled,
            start_min_interval_seconds=3600.0,
            relevance_score=10,
            standby=standby(**standby_overrides),
        ),
        public_api_url=PUBLIC,
    )


class Harness:
    def __init__(self, gateway_settings_: PushGatewaySettings | None = None) -> None:
        self.clock = Clock()
        self.feed = FakeGuildFeed()
        self.devices = FakeDeviceRepository(self.clock)
        self.deliveries = FakePushDeliveryRepository(self.clock)
        self.apns = FakeApns()
        self.gateway = PushGateway(
            self.feed,
            self.devices,
            self.deliveries,
            self.apns,
            gateway_settings_ or settings(),
            agents=FakeAgents(STEVE),
            clock=self.clock,
        )
        self.seq = 0

    async def started(self) -> Harness:
        self.feed.add_node(THOR)
        self.feed.add_node(MINI)
        await self.gateway.run_once()
        self.devices.add(device("live-1", PushTokenKind.LIVE_ACTIVITY))
        return self

    def say(self, notification_id: str, **overrides) -> None:
        """An allowed session posts a message now."""
        self.seq += 1
        values = {
            "seq": self.seq,
            "project_id": PROJECT,
            "session_name": "lex-3052-forge",
            "session_id": f"sess-{notification_id}",
            "created_at": self.clock.now,
        }
        values.update(overrides)
        self.feed.add(guild_notification(notification_id, **values))

    def live_pushes(self) -> list:
        return self.apns.of_type("liveactivity")

    def slides(self) -> list[dict | None]:
        return [push.payload["aps"]["content-state"].get("slide") for push in self.live_pushes()]

    def slide_ids(self) -> list[str | None]:
        return [
            slide["sessionID"].removeprefix("sess-") if slide else None for slide in self.slides()
        ]

    async def run_for(self, seconds: float, *, step: float = 5) -> None:
        elapsed = 0.0
        while elapsed < seconds:
            self.clock.advance(step)
            elapsed += step
            await self.gateway.run_once()


@pytest.fixture
async def harness() -> Harness:
    return await Harness().started()


class TestShow:
    async def test_one_priority_5_slide_per_30_seconds_newest_first(self, harness):
        for n in (1, 2, 3):
            harness.say(f"n-{n}")
            harness.clock.advance(1)
        await harness.gateway.run_once()
        assert harness.slide_ids() == ["n-3"]

        await harness.run_for(29, step=1)
        assert len(harness.live_pushes()) == 1  # the first slide still dwells

        await harness.run_for(31, step=1)
        assert harness.slide_ids() == ["n-3", "n-2", "n-1"][: len(harness.live_pushes())]
        assert len(harness.live_pushes()) == 3
        assert {push.priority for push in harness.live_pushes()} == {5}

        times = [push.payload["aps"]["timestamp"] for push in harness.live_pushes()]
        assert [b - a for a, b in zip(times, times[1:], strict=False)] == [30, 30]

    async def test_the_slide_carries_its_dwell_end_and_a_short_stale_date(self, harness):
        harness.say("n-1")
        await harness.gateway.run_once()

        push = harness.live_pushes()[0]
        aps = push.payload["aps"]
        slide = aps["content-state"]["slide"]
        sent_swift = harness.clock.now.timestamp() - 978_307_200
        assert slide["dwellEnds"] == pytest.approx(sent_swift + 30)
        assert aps["stale-date"] == aps["timestamp"] + 1200
        assert aps["content-state"]["items"][0]["id"] == "n-1"

    async def test_after_a_cycle_it_holds_and_sends_nothing_but_the_heartbeat(self, harness):
        harness.say("n-1")
        harness.clock.advance(1)
        harness.say("n-2")
        await harness.gateway.run_once()
        await harness.run_for(120, step=5)

        # Two new slides, one cycle (n-1, n-2), then the hold.
        assert harness.slide_ids() == ["n-2", "n-1", "n-1", "n-2"]
        stats = harness.gateway.stats
        assert stats.standby_slides == 4
        assert stats.standby_holds == 1 and stats.standby_cycles == 1

        # The last slide went up at t=90; it is t=120 now.
        pushes = len(harness.live_pushes())
        await harness.run_for(560, step=10)
        assert len(harness.live_pushes()) == pushes  # nothing while holding

        await harness.run_for(10, step=10)
        assert len(harness.live_pushes()) == pushes + 1  # 600 s after the last push
        heartbeat = harness.live_pushes()[-1]
        assert heartbeat.priority == 5
        assert heartbeat.payload["aps"]["content-state"]["slide"]["sessionID"] == "sess-n-2"
        assert harness.gateway.stats.standby_heartbeats == 1

        await harness.run_for(300, step=10)
        assert len(harness.live_pushes()) == pushes + 1

    async def test_a_new_message_mid_dwell_waits_for_the_dwell_to_end(self, harness):
        harness.say("n-1")
        await harness.gateway.run_once()
        harness.clock.advance(10)
        harness.say("n-2")
        await harness.gateway.run_once()

        assert harness.slide_ids() == ["n-1"]
        await harness.run_for(15, step=5)
        assert harness.slide_ids() == ["n-1"]
        await harness.run_for(5, step=5)
        assert harness.slide_ids() == ["n-1", "n-2"]

    async def test_an_immediate_kind_goes_out_at_once_at_priority_10(self, harness):
        harness.say("n-1")
        await harness.gateway.run_once()
        harness.clock.advance(10)
        harness.say("n-2", kind="attention")
        await harness.gateway.run_once()

        pushes = harness.live_pushes()
        assert [push.priority for push in pushes] == [5, 10]
        # Immediate, but no cut-off: the slide on screen stays until its dwell ends.
        assert harness.slide_ids() == ["n-1", "n-1"]
        assert pushes[1].payload["aps"]["content-state"]["items"][0]["id"] == "n-2"

        await harness.run_for(20, step=5)
        assert harness.slide_ids() == ["n-1", "n-1", "n-2"]

    async def test_an_immediate_kind_on_a_free_screen_is_one_priority_10_slide(self, harness):
        harness.say("n-1", kind="decision")
        await harness.gateway.run_once()

        pushes = harness.live_pushes()
        assert len(pushes) == 1 and pushes[0].priority == 10
        assert harness.slide_ids() == ["n-1"]

    async def test_a_hidden_message_still_updates_the_card_but_is_no_slide(self, harness):
        harness.say("n-1", project_id="another-project")
        await harness.gateway.run_once()

        pushes = harness.live_pushes()
        assert len(pushes) == 1 and pushes[0].priority == 10
        assert harness.slides() == [None]
        assert harness.gateway.stats.standby_hidden == 1
        await harness.run_for(120)
        assert len(harness.live_pushes()) == 1

    async def test_excluded_sessions_never_show(self, harness):
        harness.say("n-1", session_name="lexi-voice-runner-g2")
        harness.say("n-2", session_name="personal-notes")
        await harness.gateway.run_once()
        await harness.run_for(60)
        assert all(slide is None for slide in harness.slides())
        assert harness.gateway.stats.standby_hidden == 2

    async def test_a_registered_agent_titles_its_slide(self, harness):
        harness.say("n-1", session_name="lexi-coordinator")
        await harness.gateway.run_once()
        slide = harness.slides()[0]
        assert slide["agentName"] == "Steve" and slide["agentID"] == "steve"

    async def test_discreet_slides_carry_no_text(self):
        h = await Harness(settings(discreet=True)).started()
        h.say("n-1", body="Secret plan")
        await h.gateway.run_once()
        slide = h.slides()[0]
        assert slide["discreet"] is True and slide["markdown"] == ""

    async def test_no_device_means_no_push_and_the_show_waits(self):
        h = Harness()
        h.feed.add_node(THOR)
        await h.gateway.run_once()
        h.say("n-1")
        await h.gateway.run_once()
        assert h.live_pushes() == []
        # r1: the due slide waits a poll interval for a device, it does not spin.
        assert h.gateway._wait_seconds() == 30.0
        h.clock.advance(5)
        await h.gateway.run_once()
        assert h.gateway._wait_seconds() == pytest.approx(25.0)

        h.devices.add(device("live-1", PushTokenKind.LIVE_ACTIVITY))
        h.clock.advance(25)
        await h.gateway.run_once()
        assert h.slide_ids() == ["n-1"]

    async def test_a_slide_stays_due_while_no_node_answers(self, harness):
        harness.say("n-1")
        harness.clock.advance(1)
        harness.say("n-2")
        await harness.gateway.run_once()
        assert harness.slide_ids() == ["n-2"]

        harness.feed.down = {node: GuildFeedError("down") for node in (THOR, MINI)}
        await harness.run_for(30)
        assert harness.slide_ids() == ["n-2"]

        harness.feed.down = {}
        harness.clock.advance(30)  # past the node retry wait
        await harness.gateway.run_once()
        assert harness.slide_ids() == ["n-2", "n-1"]

    async def test_the_loop_wakes_for_the_end_of_a_dwell(self, harness):
        assert harness.gateway._wait_seconds() == 30.0  # the poll interval
        harness.say("n-1")
        await harness.gateway.run_once()
        harness.say("n-2")
        await harness.gateway.run_once()
        harness.clock.advance(12)
        assert harness.gateway._wait_seconds() == pytest.approx(18)

    async def test_status_reports_the_show(self, harness):
        harness.say("n-1")
        await harness.gateway.run_once()
        status = harness.gateway.status()
        assert status["standby"] == {
            "enabled": True,
            "discreet": False,
            "images": True,
            "dwell_seconds": 30.0,
            "shows": 1,
            "holding": 0,
            "pending": 0,
            "agents": {"reload_failures": 0},
        }
        for key in (
            "standby_slides",
            "standby_cycles",
            "standby_holds",
            "standby_media_slides",
            "standby_text_fallbacks",
            "standby_trims",
            "standby_hidden",
            "standby_heartbeats",
        ):
            assert key in status
        assert status["standby_slides"] == 1


def signed_link(h: Harness, notification_id: str, *, ttl: int = 900) -> str:
    """The node's signed StandBy link as the feed serves it (synthetic signature)."""
    expires = int(h.clock.now.timestamp()) + ttl
    return (
        f"/api/v1/forge/notifications/{notification_id}/standby-image"
        f"?expires={expires}&signature=sig-{notification_id}&instance_id={THOR}"
    )


class TestMedia:
    def picture(self, h: Harness, notification_id: str, *, width=1600, height=900, **overrides):
        h.say(
            notification_id,
            image_url=f"/api/v1/forge/notifications/{notification_id}/image?instance_id={THOR}",
            image_thumbnail_url=(
                f"/api/v1/forge/notifications/{notification_id}/image?variant=thumb&instance_id={THOR}"
            ),
            image_width=width,
            image_height=height,
            image_alt="chart.png",
            **{"image_standby_url": signed_link(h, notification_id), **overrides},
        )

    async def test_the_thumbnail_rides_the_alert_and_the_slide_shows_it_after(self, harness):
        harness.devices.add(device("alert-1"))
        self.picture(harness, "n-1")
        await harness.gateway.run_once()

        alert = harness.apns.of_type("alert")[0]
        assert alert.payload["aps"]["mutable-content"] == 1
        assert alert.payload[STANDBY_THUMBNAIL_PAYLOAD_KEY] == {
            "key": "n-1.png",
            "url": f"{PUBLIC}{signed_link(harness, 'n-1')}",
        }
        # The alert went out before the slide in the same tick.
        assert harness.apns.sent.index(alert) < harness.apns.sent.index(harness.live_pushes()[0])
        media = harness.slides()[0]["media"]
        assert media == {
            "key": "n-1.png",
            "shape": "wide",
            "aspect": 1.7778,
            "caption": "chart.png",
        }
        assert harness.gateway.stats.standby_media_slides == 1
        assert harness.gateway.stats.standby_thumbnails_attached == 1

    async def test_a_portrait_image_is_tall(self, harness):
        harness.devices.add(device("alert-1"))
        self.picture(harness, "n-1", width=900, height=1950)
        await harness.gateway.run_once()
        assert harness.slides()[0]["media"]["shape"] == "tall"

    async def test_no_media_until_the_carrying_notification_went_out(self, harness):
        harness.devices.add(device("alert-1"))
        harness.apns.answer("alert-1", ApnsResult(status_code=400, reason="BadTopic"))
        self.picture(harness, "n-1")
        await harness.gateway.run_once()

        assert "media" not in harness.slides()[0]
        assert harness.gateway.stats.standby_text_fallbacks == 1
        assert harness.gateway.stats.standby_media_slides == 0

    async def test_an_alert_the_policy_holds_back_carries_no_media(self):
        h = await Harness(
            replace(settings(), alerts=alert_settings(kinds=frozenset({"decision"})))
        ).started()
        h.devices.add(device("alert-1"))
        self.picture(h, "n-1")
        await h.gateway.run_once()
        assert h.apns.of_type("alert") == []
        assert "media" not in h.slides()[0]

    async def test_images_off_never_attaches_a_thumbnail(self):
        h = await Harness(settings(images=False)).started()
        h.devices.add(device("alert-1"))
        self.picture(h, "n-1")
        await h.gateway.run_once()
        assert STANDBY_THUMBNAIL_PAYLOAD_KEY not in h.apns.of_type("alert")[0].payload
        assert "media" not in h.slides()[0]
        assert h.gateway.stats.standby_text_fallbacks == 0

    async def test_a_hidden_message_gets_no_thumbnail(self, harness):
        harness.devices.add(device("alert-1"))
        self.picture(harness, "n-1", project_id="another-project")
        await harness.gateway.run_once()
        assert STANDBY_THUMBNAIL_PAYLOAD_KEY not in harness.apns.of_type("alert")[0].payload

    async def test_a_node_without_signed_links_gives_a_text_slide(self, harness):
        harness.devices.add(device("alert-1"))
        self.picture(harness, "n-1", image_standby_url=None)
        await harness.gateway.run_once()
        assert STANDBY_THUMBNAIL_PAYLOAD_KEY not in harness.apns.of_type("alert")[0].payload
        assert "media" not in harness.slides()[0]
        assert harness.gateway.stats.standby_media_slides == 0
        assert harness.gateway.stats.standby_text_fallbacks == 1

    async def test_an_expired_link_is_never_attached(self, harness):
        harness.devices.add(device("alert-1"))
        expired = signed_link(harness, "n-1", ttl=-1)
        self.picture(harness, "n-1", image_standby_url=expired)
        await harness.gateway.run_once()
        assert STANDBY_THUMBNAIL_PAYLOAD_KEY not in harness.apns.of_type("alert")[0].payload
        assert harness.gateway.stats.standby_media_slides == 0

    async def test_a_pending_image_is_a_text_slide(self, harness):
        harness.devices.add(device("alert-1"))
        harness.say("n-1", image_url="/api/v1/forge/notifications/n-1/image")
        await harness.gateway.run_once()
        assert STANDBY_THUMBNAIL_PAYLOAD_KEY not in harness.apns.of_type("alert")[0].payload
        assert "media" not in harness.slides()[0]


class TestSize:
    async def test_the_worst_case_payload_stays_within_3_8_kb(self, harness):
        harness.devices.add(device("alert-1"))
        long_title = "T" * 200
        body = "\n\n".join(f"## Section {n}\n\n" + "é" * 300 for n in range(10))
        for n in range(3):
            harness.say(
                f"n-{n}",
                title=long_title,
                body=body,
                session_name="lexi-coordinator",
                image_url=f"/api/v1/forge/notifications/n-{n}/image?instance_id={THOR}",
                image_width=1600,
                image_height=900,
                image_alt="c" * 300,
                image_standby_url=signed_link(harness, f"n-{n}"),
            )
            harness.clock.advance(1)
        await harness.gateway.run_once()
        await harness.run_for(90, step=5)

        assert len(harness.live_pushes()) >= 3
        for push in harness.live_pushes():
            assert len(push.body()) <= STANDBY_PAYLOAD_MAX_BYTES
        assert harness.gateway.stats.standby_trims >= 3

    async def test_a_trimmed_slide_is_logged(self, harness, caplog):
        harness.say("n-1", body="\n\n".join(["para " + "x" * 400] * 10))
        with caplog.at_level("INFO", logger="volundr.domain.services.push_gateway"):
            await harness.gateway.run_once()
        assert "StandBy slide n-1 of owner dev-user trimmed" in caplog.text
        payload = json.loads(harness.live_pushes()[0].body())
        assert len(payload["aps"]["content-state"]["slide"]["markdown"].encode()) <= 1500


class TestRestart:
    async def test_a_quiet_resume_start_when_ios_ended_the_activity(self):
        h = await Harness(settings(start_enabled=True)).started()
        h.devices.add(device("start-1", PushTokenKind.LIVE_ACTIVITY_START))
        h.apns.answer("live-1", ApnsResult(status_code=410, reason="Unregistered"))
        h.say("n-1")
        await h.gateway.run_once()

        starts = [p for p in h.live_pushes() if p.payload["aps"]["event"] == "start"]
        assert len(starts) == 1
        aps = starts[0].payload["aps"]
        assert aps["alert"] == {"title": "StandBy slideshow resumed", "body": "Thor"}
        assert "sound" not in aps and starts[0].priority == 5
        assert aps["content-state"]["slide"]["sessionID"] == "sess-n-1"

        # At most once per start interval, even across later slides.
        h.say("n-2")
        await h.run_for(60, step=5)
        assert len([p for p in h.live_pushes() if p.payload["aps"]["event"] == "start"]) == 1


class TestOff:
    async def test_off_by_default_the_card_is_unchanged(self):
        h = Harness(gateway_settings(public_api_url=PUBLIC))
        await h.started()
        h.say("n-1")
        await h.gateway.run_once()
        pushes = h.live_pushes()
        assert len(pushes) == 1 and pushes[0].priority == 10
        assert "slide" not in pushes[0].payload["aps"]["content-state"]
        assert (
            pushes[0].payload["aps"]["stale-date"] == pushes[0].payload["aps"]["timestamp"] + 28800
        )
        assert h.gateway.status()["standby"]["enabled"] is False

    async def test_off_the_pushes_are_byte_for_byte_the_old_ones(self):
        """L7: the update and the alert are exactly what the gateway sent before the
        show existed: the content-state of the newest items, no slide, no thumbnail."""
        h = Harness(gateway_settings(public_api_url=PUBLIC))
        await h.started()
        h.devices.add(device("alert-1"))
        h.say("n-1", image_url="/x", image_width=10, image_height=10, image_standby_url="/s")
        await h.gateway.run_once()

        [live] = h.live_pushes()
        timestamp = int(h.clock.now.timestamp())
        page = await h.feed.newest(THOR, limit=50)
        assert [item.id for item in page.items] == ["n-1"]
        expected = live_activity_payload(
            LiveActivityEvent.UPDATE,
            live_activity_content_state(
                page.items,
                unread_count=page.owner_unread_counts["dev-user"],
                updated_at=h.clock.now,
                origin="Thor",
            ),
            timestamp=timestamp,
            stale_date=timestamp + 28800,
            relevance_score=10,
        )
        assert live.body() == json.dumps(
            expected, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        assert live.priority == 10
        [alert] = h.apns.of_type("alert")
        assert STANDBY_THUMBNAIL_PAYLOAD_KEY not in alert.payload

    async def test_the_operator_test_push_carries_the_slide(self, harness):
        harness.say("n-1")
        await harness.gateway.run_once()
        results = await harness.gateway.send_test(
            "dev-user", PushTestKind.LIVE_ACTIVITY, title="t", body="b"
        )
        assert results and results[0].accepted
        assert harness.live_pushes()[-1].payload["aps"]["content-state"]["slide"]

    async def test_media_bookkeeping_is_pruned_with_the_show(self, harness):
        harness.devices.add(device("alert-1"))
        harness.say(
            "n-1",
            image_url=f"/api/v1/forge/notifications/n-1/image?instance_id={THOR}",
            image_width=10,
            image_height=10,
            image_standby_url=signed_link(harness, "n-1"),
        )
        await harness.gateway.run_once()
        assert harness.gateway._media_sent == {"n-1"}
        harness.gateway._shows.clear()
        harness.clock.advance(400)
        await harness.gateway.run_once()
        assert harness.gateway._media_sent == set()


def test_settings_are_checked():
    with pytest.raises(ValueError):
        standby(dwell_seconds=0)
    with pytest.raises(ValueError):
        standby(cycle_slides=0)
    assert StandbySettings.off().enabled is False
    assert START  # the shared clock's start is the fakes'


async def test_an_owner_without_a_live_activity_owes_no_immediate_update():
    h = Harness()
    h.feed.add_node(THOR)
    await h.gateway.run_once()
    h.devices.add(device("alert-1"))
    h.say("n-1", kind="attention")
    await h.gateway.run_once()
    assert h.gateway._live_owed == set()


UNAVAILABLE = ApnsResult(status_code=503, reason="ServiceUnavailable")


class TestReviewRound1:
    """LEX-3052 review round 1: each test fails on c61b2a457."""

    async def test_no_node_answering_waits_a_poll_interval_not_zero(self, harness):
        harness.say("n-1")
        harness.clock.advance(1)
        harness.say("n-2")
        await harness.gateway.run_once()
        harness.feed.down = {node: GuildFeedError("down") for node in (THOR, MINI)}
        harness.clock.advance(30)  # n-1 is due now, but nothing answers
        await harness.gateway.run_once()
        assert harness.gateway._wait_seconds() == 30.0

    async def test_heartbeats_keep_the_card_current_with_no_slide_at_all(self):
        h = await Harness(
            settings(policy=replace(standby().policy, projects=frozenset()))
        ).started()
        h.say("n-1")
        await h.gateway.run_once()
        assert h.slides() == [None]  # the empty allowlist shows nothing
        await h.run_for(1800, step=10)

        pushes = h.live_pushes()
        times = [push.payload["aps"]["timestamp"] for push in pushes]
        assert [b - a for a, b in zip(times, times[1:], strict=False)] == [600, 600, 600]
        for push in pushes:
            aps = push.payload["aps"]
            # Each push is current until well after the next one.
            assert aps["stale-date"] == aps["timestamp"] + 1200
        assert h.gateway.stats.standby_heartbeats == 3
        assert {push.priority for push in pushes[1:]} == {5}

    async def test_a_slide_apns_could_not_take_is_retried_with_backoff(self, harness):
        harness.apns.answer("live-1", UNAVAILABLE)
        harness.say("n-1")
        await harness.gateway.run_once()
        assert harness.slide_ids() == ["n-1"]
        assert harness.gateway.stats.standby_slides == 0
        assert harness.gateway._wait_seconds() == 15.0  # alerts.backoff_base_seconds

        await harness.run_for(15, step=5)
        assert harness.slide_ids() == ["n-1", "n-1"]
        stats = harness.gateway.stats
        assert stats.standby_slides == 1 and stats.standby_retries == 1
        assert stats.standby_heartbeats == 0
        await harness.run_for(15, step=5)
        assert len(harness.live_pushes()) == 2  # nothing more until the dwell ends

    async def test_a_slide_retry_gives_up_loudly_after_max_attempts(self, harness, caplog):
        harness.apns.answer("live-1", UNAVAILABLE, UNAVAILABLE, UNAVAILABLE)
        harness.say("n-1")
        with caplog.at_level("ERROR", logger="volundr.domain.services.push_gateway"):
            await harness.gateway.run_once()
            await harness.run_for(60, step=5)  # retries after 15 s, then 30 s more
        assert len(harness.live_pushes()) == 3
        await harness.run_for(500, step=10)
        assert len(harness.live_pushes()) == 3  # left to the heartbeat
        assert harness.gateway.stats.standby_push_failures == 1
        assert "gives up pushing owner dev-user's slide after 3 attempts" in caplog.text

    async def test_push_to_start_is_fitted_with_its_alert_and_attributes(self):
        h = await Harness(settings(start_enabled=True)).started()
        h.devices.add(device("start-1", PushTokenKind.LIVE_ACTIVITY_START))
        h.apns.answer("live-1", ApnsResult(status_code=410, reason="Unregistered"))
        for n in (1, 2):  # the card's other items, as long as they get
            h.say(f"n-0{n}", title="長い" * 60, session_name="長いセッション" * 10)
            h.clock.advance(1)
        h.say(
            "n-1",
            kind="decision",  # immediate: the start carries this title, not the resume one
            title="長いタイトル" * 5,
            # The slide's Markdown stays near its 1500-byte cap: the update fits, and only
            # the start's alert and attributes push it over (4132 bytes, refused, on c61b2a457).
            body="## 節\n\n" + "日本語のテキスト" * 55,
            session_name="セッション名" * 33,
        )
        await h.gateway.run_once()
        starts = [p for p in h.live_pushes() if p.payload["aps"]["event"] == "start"]
        assert len(starts) == 1
        aps = starts[0].payload["aps"]
        assert len(aps["content-state"]["items"]) == 3
        assert aps["alert"]["body"] == "セッション名" * 33
        assert len(starts[0].body()) <= STANDBY_PAYLOAD_MAX_BYTES
        assert aps["content-state"]["slide"]["sessionID"] == "sess-n-1"

    async def test_a_restart_restores_the_show_without_alerting_again(self, harness):
        harness.devices.add(device("alert-1"))
        harness.say("n-1")
        harness.clock.advance(1)
        harness.say("n-2")
        await harness.gateway.run_once()
        await harness.run_for(200, step=10)
        alerts = len(harness.apns.of_type("alert"))
        pushes = len(harness.live_pushes())

        restarted = PushGateway(
            harness.feed,
            harness.devices,
            harness.deliveries,
            harness.apns,
            settings(),
            agents=FakeAgents(STEVE),
            clock=harness.clock,
        )
        harness.gateway = restarted
        harness.clock.advance(10)
        await restarted.run_once()
        assert len(harness.apns.of_type("alert")) == alerts  # nothing alerted twice
        assert harness.slide_ids()[pushes:] == ["n-2"]  # the newest goes back up
        assert harness.live_pushes()[-1].priority == 5

        await harness.run_for(590, step=10)
        assert len(harness.live_pushes()) == pushes + 1  # it holds
        await harness.run_for(10, step=10)
        assert len(harness.live_pushes()) == pushes + 2  # and heartbeats
        assert restarted.stats.standby_heartbeats == 1

    async def test_a_message_new_at_restart_is_a_new_slide(self, harness):
        harness.say("n-1")
        await harness.gateway.run_once()
        restarted = PushGateway(
            harness.feed,
            harness.devices,
            harness.deliveries,
            harness.apns,
            settings(),
            agents=FakeAgents(STEVE),
            clock=harness.clock,
        )
        harness.gateway = restarted
        harness.clock.advance(10)
        harness.say("n-2")
        await restarted.run_once()
        assert harness.slide_ids()[-1] == "n-2"
        show = restarted._shows["dev-user"]
        assert [m.notification_id for m in show.history] == ["n-2", "n-1"]
        await harness.run_for(30, step=5)
        assert harness.slide_ids()[-1] == "n-1"  # then the cycle, as before a restart


class TestAgentsReviewRound1:
    async def test_a_registry_that_goes_bad_stops_no_alert_or_slide(self, tmp_path, caplog):
        registry = tmp_path / "agents.json"
        steve = {"handle": "steve", "displayName": "Steve", "session": "lexi-coordinator"}
        registry.write_text(json.dumps({"agents": [steve]}))
        h = Harness()
        h.gateway._agents = JsonAgentDirectory(str(registry))
        await h.started()
        h.devices.add(device("alert-1"))
        registry.write_text("{not json")
        stat = registry.stat()
        os.utime(registry, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))

        h.say("n-1", session_name="lexi-coordinator")
        with caplog.at_level("ERROR"):
            await h.gateway.run_once()
        assert len(h.apns.of_type("alert")) == 1
        assert h.slides()[0]["agentName"] == "Steve"  # the last good registry
        assert h.gateway.status()["standby"]["agents"]["reload_failures"] == 1
        assert "could not be reloaded" in caplog.text

    async def test_a_same_named_session_on_another_node_is_not_titled_by_the_agent(self):
        thor_steve = replace(STEVE, host="thor")
        h = Harness()
        h.gateway._agents = FakeAgents(thor_steve)
        await h.started()
        h.say("n-1", session_name="lexi-coordinator", instance_slug="horde-7")
        h.clock.advance(1)
        h.say("n-2", session_name="lexi-coordinator", instance_slug="thor")
        await h.gateway.run_once()
        await h.run_for(30, step=5)
        names = {slide["sessionID"]: slide.get("agentName") for slide in h.slides()}
        assert names == {"sess-n-2": "Steve", "sess-n-1": None}

    async def test_an_excluded_agent_hides_its_session_name_on_every_node(self):
        lexi = AgentIdentity(
            agent_id="lexi", display_name="Lexi", session="lexi", host="thor", role="personal"
        )
        h = Harness()
        h.gateway._agents = FakeAgents(lexi)
        await h.started()
        h.say("n-1", session_name="lexi", instance_slug="horde-7")
        await h.gateway.run_once()
        assert h.slides() == [None]
        assert h.gateway.stats.standby_hidden == 1


def restart(h: Harness, agents: AgentDirectory | None = None) -> PushGateway:
    """A new gateway on the same Guild, outbox and devices, as after a restart."""
    h.gateway = PushGateway(
        h.feed,
        h.devices,
        h.deliveries,
        h.apns,
        settings(),
        agents=agents or FakeAgents(STEVE),
        clock=h.clock,
    )
    return h.gateway


class TestReviewRound2:
    """LEX-3052 review round 2: each test fails on 6e07d407b."""

    async def test_an_agent_excluded_after_its_slides_were_queued_never_shows_again(self):
        """Item 2: the show re-checks queued and shown slides against the registry."""
        agents = FakeAgents(STEVE)
        h = Harness()
        h.gateway._agents = agents
        await h.started()
        h.say("n-1", session_name="lexi-coordinator")
        h.clock.advance(1)
        h.say("n-2", session_name="lexi-coordinator")
        h.clock.advance(1)
        h.say("n-3")  # another, allowed session
        await h.gateway.run_once()
        assert h.slide_ids() == ["n-3"]
        await h.run_for(30, step=5)
        assert h.slide_ids() == ["n-3", "n-2"]  # n-2 is on screen, n-1 queued

        agents.by_session["lexi-coordinator"] = [replace(STEVE, role="personal")]
        await h.run_for(5, step=5)
        assert h.slide_ids()[2:] == ["n-3"]  # taken down at once: the newest left
        await h.run_for(1800, step=10)
        assert {"n-1", "n-2"}.isdisjoint(h.slide_ids()[2:])
        assert h.gateway.stats.standby_withdrawn == 2

    async def test_an_excluded_agent_whose_entry_breaks_stays_hidden(self, tmp_path):
        """Item 1: a malformed entry refuses the reload, it does not drop the agent."""
        registry = tmp_path / "agents.json"
        dream = {"handle": "dream", "displayName": "Dream", "session": "dream", "role": "personal"}
        registry.write_text(json.dumps({"agents": [dream]}))
        h = Harness()
        h.gateway._agents = JsonAgentDirectory(str(registry))
        await h.started()
        h.say("n-1", session_name="dream")
        await h.gateway.run_once()
        assert h.slides() == [None]

        registry.write_text(json.dumps({"agents": [{**dream, "aliases": "Dream"}]}))
        stat = registry.stat()
        os.utime(registry, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
        h.say("n-2", session_name="dream")
        await h.run_for(60, step=5)
        assert set(h.slide_ids()) == {None}
        assert h.gateway.stats.standby_hidden == 2

    async def test_failed_ticks_back_off_whatever_show_is_due(self, harness):
        """Item 5: a failure in the tick (the database) never makes a 0 s wait."""
        harness.say("n-1")
        harness.clock.advance(1)
        harness.say("n-2")
        await harness.gateway.run_once()
        harness.clock.advance(60)  # n-1 is overdue
        gateway = harness.gateway
        real_tick = gateway.run_once
        calls = 0

        async def flaky() -> int:
            nonlocal calls
            calls += 1
            if calls <= 4:
                raise RuntimeError("database down")
            fresh = await real_tick()
            gateway._stopping.set()
            return fresh

        waits: list[float] = []
        measure = gateway._wait_seconds

        def recorded() -> float:
            waits.append(measure())
            return 0.0  # the test does not sleep

        gateway.run_once = flaky
        gateway._wait_seconds = recorded
        await gateway._loop()
        # The alerts' backoff (15 s, doubling), up to the poll interval; never 0.
        assert waits[:4] == [15.0, 30.0, 30.0, 30.0]
        assert gateway.stats.loop_errors == 4
        assert gateway._failed_ticks == 0  # the tick that worked reset it
        assert harness.slide_ids() == ["n-2", "n-1"]

    async def test_a_node_down_at_restart_has_its_shows_restored_when_it_answers(self, harness):
        """Item 6: the restore is per node."""
        harness.say("n-1", instance_id=MINI)
        await harness.gateway.run_once()
        await harness.run_for(200, step=10)
        pushes = len(harness.live_pushes())

        harness.feed.down = {MINI: GuildFeedError("m6 is restarting")}
        restarted = restart(harness)
        harness.clock.advance(10)
        await restarted.run_once()
        await harness.run_for(20, step=5)
        assert len(harness.live_pushes()) == pushes  # nothing of MINI's to show yet

        harness.feed.down = {}
        await harness.run_for(40, step=5)  # node_retry_seconds is 30
        assert harness.slide_ids()[pushes:] == ["n-1"]  # its show is back
        await harness.run_for(600, step=10)
        assert restarted.stats.standby_heartbeats == 1  # and heartbeats again

    async def test_an_immediate_update_apns_refused_goes_once_then_retries_once(self, harness):
        """Item 7 (show first): the surface refresh does not send it again."""
        harness.apns.answer("live-1", UNAVAILABLE)
        harness.say("n-1", kind="decision")
        await harness.gateway.run_once()
        assert len(harness.live_pushes()) == 1
        await harness.run_for(15, step=5)
        assert len(harness.live_pushes()) == 2  # the retry, after the backoff
        assert {push.priority for push in harness.live_pushes()} == {10}
        await harness.run_for(60, step=5)
        assert len(harness.live_pushes()) == 2  # nothing more: no duplicate

    async def test_an_owed_update_waits_for_the_shows_retry(self, harness):
        """Item 7 (refresh second): a retry the show owes is not jumped by the refresh."""
        harness.apns.answer("live-1", UNAVAILABLE)
        harness.say("n-1")
        await harness.gateway.run_once()
        harness.clock.advance(5)
        harness.say("n-h", project_id="another-project")  # hidden: owed the update
        await harness.gateway.run_once()
        assert len(harness.live_pushes()) == 1  # held for the show's backoff
        await harness.run_for(10, step=5)
        pushes = harness.live_pushes()
        assert len(pushes) == 2 and pushes[-1].priority == 10
        assert harness.slide_ids() == ["n-1", "n-1"]
        await harness.run_for(20, step=5)
        assert len(harness.live_pushes()) == 2

    async def test_a_heartbeat_never_restarts_a_dismissed_activity(self):
        """Item 8: nothing to show (empty allowlist) and no running activity: no START."""
        h = await Harness(
            settings(start_enabled=True, policy=replace(standby().policy, projects=frozenset()))
        ).started()
        h.devices.add(device("start-1", PushTokenKind.LIVE_ACTIVITY_START))
        h.say("n-1")
        await h.gateway.run_once()  # the immediate update of a hidden message
        h.apns.answer("live-1", *[ApnsResult(status_code=410, reason="Unregistered")] * 20)
        await h.run_for(3 * 3600, step=60)
        starts = [p for p in h.live_pushes() if p.payload["aps"]["event"] == "start"]
        assert starts == []
        assert "StandBy slideshow resumed" not in json.dumps([p.payload for p in h.live_pushes()])

    @pytest.mark.parametrize(("left", "attached"), [(119, False), (120, True)])
    async def test_a_link_rides_an_alert_only_with_its_margin_left(self, harness, left, attached):
        """Item 9: at least standby.thumbnail_link_margin_seconds (120) of life."""
        harness.devices.add(device("alert-1"))
        TestMedia().picture(harness, "n-1", image_standby_url=signed_link(harness, "n-1", ttl=left))
        await harness.gateway.run_once()
        alert = harness.apns.of_type("alert")[0]
        assert (STANDBY_THUMBNAIL_PAYLOAD_KEY in alert.payload) is attached
        assert ("media" in harness.slides()[0]) is attached
        assert harness.gateway.stats.standby_media_slides == int(attached)

    async def test_an_owed_update_is_not_lost_while_the_show_waits_for_a_device(self):
        """Item 7's guard is the show's retry only: a show parked for want of a
        device does not swallow the immediate update once a device is there."""
        h = Harness()
        h.feed.add_node(THOR)
        h.feed.add_node(MINI)
        await h.gateway.run_once()
        h.say("n-1")
        await h.gateway.run_once()  # no device yet: the show waits a poll interval
        h.devices.add(device("live-1", PushTokenKind.LIVE_ACTIVITY))
        h.clock.advance(5)
        h.say("n-h", kind="decision", project_id="another-project")
        await h.gateway.run_once()
        assert [push.priority for push in h.live_pushes()] == [10]
