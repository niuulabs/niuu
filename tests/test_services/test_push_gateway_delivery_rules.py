"""LEX-3067 (rich notifications S11, design §8): the push gateway's delivery rules.

Rate limit with passive at a weight and a downgrade to silent, the per-stream cap,
quiet hours, and the speak interplay (a spoken notification's alert goes passive;
an alert with ``speak.priority=now`` waits a bounded time for the spoken report).
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from tests.support.push_fakes import (
    MINI,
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
from volundr.domain.notifications import NotificationQuietHours, NotificationRateLimit
from volundr.domain.push import ApnsResult, GuildNotification, InterruptionLevel, PushTokenKind
from volundr.domain.push_ports import GuildFeedError, GuildNodeHasNoFeedError, PushDeliveryStatus
from volundr.domain.services.push_gateway import GONE_FROM_FEED, READ_DURING_HOLD, PushGateway

HOUR = NotificationRateLimit(max_count=30, window_seconds=3600)
STREAM_CAP = NotificationRateLimit(max_count=1, window_seconds=1800)
HOLD = 20.0


class Harness:
    def __init__(self, **alert_overrides) -> None:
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
            gateway_settings(alerts=alert_settings(**alert_overrides)),
            clock=self.clock,
        )
        self._seq = 0

    async def started(self) -> Harness:
        self.feed.add_node(THOR)
        self.feed.add_node(MINI)
        await self.gateway.run_once()
        self.devices.add(device("alert-1"))
        return self

    def note(self, **fields) -> GuildNotification:
        """A fresh notification on Thor, created now, with the next seq."""
        self._seq += 1
        speak_priority = fields.pop("speak_priority", None)
        spoken_at = fields.pop("spoken_at", None)
        # A current node with rich notifications on: its feed reports ``spoken_at``.
        reports_spoken = fields.pop("reports_spoken", True)
        item = guild_notification(
            f"n-{self._seq}", seq=self._seq, created_at=self.clock.now, **fields
        )
        return replace(
            item, speak_priority=speak_priority, spoken_at=spoken_at, reports_spoken=reports_spoken
        )

    async def send(self, *items: GuildNotification) -> None:
        self.feed.add(*items)
        await self.gateway.run_once()

    def spoken(self, notification_id: str, at: datetime) -> None:
        """The voice client's report reached the node: its feed item now says so."""
        items = self.feed.feeds[THOR]
        for index, item in enumerate(items):
            if item.id == notification_id:
                items[index] = replace(item, spoken_at=at)

    def levels(self) -> list[str]:
        return [push.payload["aps"]["interruption-level"] for push in self.apns.of_type("alert")]

    def status(self, notification_id: str) -> PushDeliveryStatus:
        return self.deliveries.row(notification_id).status


# -- Rate: 30 per hour, passive at ½, over the limit silent ----------------------------


class TestRate:
    async def test_the_31st_alert_is_downgraded_to_silent(self):
        h = await Harness(rate_limit=HOUR).started()
        await h.send(*(h.note() for _ in range(31)))

        assert h.levels() == ["active"] * 30
        row = h.deliveries.row("n-31")
        assert row.status is PushDeliveryStatus.SUPPRESSED
        assert row.detail.startswith("Downgraded to silent by the rate limit: 30 of 30")
        assert "It stays in the feed" in row.detail
        assert h.gateway.stats.alerts_rate_silent == 1
        # Still in the feed and still refreshing the surfaces (widgets here).
        assert any(item.id == "n-31" for item in h.feed.feeds[THOR])

    async def test_the_silent_one_still_refreshes_the_surfaces(self):
        h = await Harness(
            rate_limit=NotificationRateLimit(max_count=1, window_seconds=3600)
        ).started()
        h.devices.add(device("widget-1", PushTokenKind.WIDGET))
        await h.send(h.note())
        h.clock.advance(301)  # past the widget throttle
        widgets = len(h.apns.of_type("widgets"))

        await h.send(h.note())

        assert h.status("n-2") is PushDeliveryStatus.SUPPRESSED
        assert len(h.apns.of_type("alert")) == 1
        assert len(h.apns.of_type("widgets")) == widgets + 1

    async def test_sixty_passive_alerts_fit_in_the_hour(self):
        h = await Harness(rate_limit=HOUR).started()
        await h.send(*(h.note(delivery="passive") for _ in range(61)))

        assert h.levels() == ["passive"] * 60
        assert h.status("n-61") is PushDeliveryStatus.SUPPRESSED
        assert h.gateway.stats.alerts_rate_silent == 1

    async def test_mixed_counts_weigh_passive_at_half(self):
        h = await Harness(rate_limit=HOUR).started()
        # 29 alerts + 1 passive = 29.5 of 30.
        await h.send(*(h.note() for _ in range(29)), h.note(delivery="passive"))
        assert len(h.levels()) == 30

        # An alert would make 30.5: silent. A passive one makes 30.0: it fits.
        await h.send(h.note())
        assert h.status("n-31") is PushDeliveryStatus.SUPPRESSED
        await h.send(h.note(delivery="passive"))
        assert h.status("n-32") is PushDeliveryStatus.SENT
        # Now full: even a passive one is silent.
        await h.send(h.note(delivery="passive"))
        assert h.status("n-33") is PushDeliveryStatus.SUPPRESSED
        assert h.gateway.stats.alerts_rate_silent == 2

    async def test_the_window_slides(self):
        h = await Harness(
            rate_limit=NotificationRateLimit(max_count=2, window_seconds=3600)
        ).started()
        await h.send(h.note())
        h.clock.advance(1800)
        await h.send(h.note(), h.note())
        assert [h.status(f"n-{i}") for i in (1, 2, 3)] == [
            PushDeliveryStatus.SENT,
            PushDeliveryStatus.SENT,
            PushDeliveryStatus.SUPPRESSED,
        ]

        # n-1 leaves the window: one alert fits again, a second does not.
        h.clock.advance(1801)
        await h.send(h.note(), h.note())
        assert h.status("n-4") is PushDeliveryStatus.SENT
        assert h.status("n-5") is PushDeliveryStatus.SUPPRESSED

    async def test_the_limit_is_per_owner(self):
        h = await Harness(
            rate_limit=NotificationRateLimit(max_count=1, window_seconds=3600)
        ).started()
        h.devices.add(device("alert-other", owner_id="other"))
        await h.send(h.note(), h.note(owner_id="other"))
        assert h.status("n-1") is PushDeliveryStatus.SENT
        assert h.status("n-2") is PushDeliveryStatus.SENT

    async def test_no_rate_limit_never_downgrades(self):
        h = await Harness(rate_limit=None).started()
        await h.send(*(h.note() for _ in range(40)))
        assert len(h.levels()) == 40

    @pytest.mark.parametrize("weight", [0.0, 1.5])
    def test_the_passive_weight_is_checked(self, weight):
        with pytest.raises(ValueError, match="rate_passive_weight"):
            alert_settings(rate_passive_weight=weight)


# -- Per-stream cap: 1 sounding alert per stream per 30 min ------------------------------


class TestStreamCap:
    async def test_a_second_alert_in_the_stream_goes_passive(self):
        h = await Harness(stream_cap=STREAM_CAP).started()
        await h.send(h.note(stream="digests"))
        h.clock.advance(600)
        await h.send(h.note(stream="digests"))

        assert h.levels() == ["active", "passive"]
        (_, second) = h.apns.of_type("alert")
        assert "sound" not in second.payload["aps"]
        assert "stream 'digests' already sounded 1 in 1800s" in h.deliveries.row("n-2").detail
        assert h.deliveries.row("n-2").level is InterruptionLevel.PASSIVE
        assert h.gateway.stats.alerts_stream_passive == 1

    async def test_different_streams_both_alert(self):
        h = await Harness(stream_cap=STREAM_CAP).started()
        await h.send(h.note(stream="digests"), h.note(stream="morning-brief"))
        assert h.levels() == ["active", "active"]

    async def test_after_the_window_it_alerts_again(self):
        h = await Harness(stream_cap=STREAM_CAP).started()
        await h.send(h.note(stream="digests"))
        h.clock.advance(1801)
        await h.send(h.note(stream="digests"))
        assert h.levels() == ["active", "active"]

    async def test_without_a_named_stream_it_is_not_capped(self):
        h = await Harness(stream_cap=STREAM_CAP).started()
        # The session default stream (stream = session id) is not a named stream.
        await h.send(h.note(), h.note(), h.note(session_id=None))
        assert h.levels() == ["active"] * 3
        assert h.gateway.stats.alerts_stream_passive == 0

    async def test_a_passive_alert_does_not_use_the_cap(self):
        h = await Harness(stream_cap=STREAM_CAP).started()
        await h.send(h.note(stream="digests", delivery="passive"), h.note(stream="digests"))
        assert h.levels() == ["passive", "active"]

    async def test_critical_breaks_through_the_cap(self):
        h = await Harness(stream_cap=STREAM_CAP).started()
        await h.send(h.note(stream="ops"), h.note(stream="ops", severity="critical"))
        assert h.levels() == ["active", "active"]

    async def test_the_cap_is_per_owner(self):
        h = await Harness(stream_cap=STREAM_CAP).started()
        h.devices.add(device("alert-other", owner_id="other"))
        await h.send(h.note(stream="digests"), h.note(stream="digests", owner_id="other"))
        assert h.levels() == ["active", "active"]

    async def test_capped_passive_alerts_are_cheaper_for_the_rate(self):
        h = await Harness(
            stream_cap=STREAM_CAP,
            rate_limit=NotificationRateLimit(max_count=2, window_seconds=3600),
        ).started()
        # 1 + ½ + ½ = 2: the third fits only because the cap made two passive.
        await h.send(*(h.note(stream="digests") for _ in range(3)))
        assert h.levels() == ["active", "passive", "passive"]

    async def test_no_stream_cap_when_off(self):
        h = await Harness(stream_cap=None).started()
        await h.send(h.note(stream="digests"), h.note(stream="digests"))
        assert h.levels() == ["active", "active"]


# -- Quiet hours: alert → passive unless critical (S3 behaviour, confirmed) ----------------


QUIET = NotificationQuietHours(start="06:00", end="07:00", timezone="UTC")


class TestQuietHours:
    async def test_an_explicit_alert_goes_passive(self):
        h = await Harness(quiet_hours=QUIET).started()
        await h.send(h.note(delivery="alert"))
        assert h.levels() == ["passive"]
        assert h.gateway.stats.alerts_quiet_passive == 1

    async def test_critical_still_alerts(self):
        h = await Harness(quiet_hours=QUIET).started()
        await h.send(h.note(delivery="alert", severity="critical"))
        assert h.levels() == ["active"]

    async def test_the_old_shape_is_still_held_back(self):
        # S3 r2 decision kept: an auto notification without documents is held back in
        # quiet hours, as before rich notifications.
        h = await Harness(quiet_hours=QUIET).started()
        await h.send(h.note())
        assert h.levels() == []
        assert h.deliveries.row("n-1").detail.startswith("Quiet hours")

    async def test_the_stale_cut_off_is_unchanged(self):
        h = await Harness().started()
        await h.send(replace(h.note(), created_at=h.clock.now - timedelta(seconds=901)))
        assert h.levels() == []
        assert "Older than 900s" in h.deliveries.row("n-1").detail


# -- Speak: spoken → passive, a bounded hold for speak.priority=now ----------------------


class TestSpeak:
    async def test_spoken_before_the_push_goes_passive(self):
        h = await Harness(speak_hold_seconds=HOLD).started()
        await h.send(h.note(speak_priority="now"))
        assert h.levels() == []  # held for the spoken report
        assert h.status("n-1") is PushDeliveryStatus.PENDING
        assert h.gateway.stats.speak_holds == 1

        h.clock.advance(5)
        h.spoken("n-1", h.clock.now)
        h.clock.advance(HOLD)
        await h.gateway.run_once()

        assert h.levels() == ["passive"]
        (push,) = h.apns.of_type("alert")
        assert "sound" not in push.payload["aps"]
        row = h.deliveries.row("n-1")
        assert row.level is InterruptionLevel.PASSIVE
        assert "spoken at" in row.detail
        assert h.gateway.stats.alerts_spoken_passive == 1
        assert h.gateway.stats.speak_holds_timed_out == 0

    async def test_no_report_within_the_hold_alerts(self):
        h = await Harness(speak_hold_seconds=HOLD).started()
        await h.send(h.note(speak_priority="now", kind="decision"))
        h.clock.advance(HOLD - 1)
        await h.gateway.run_once()
        assert h.levels() == []

        h.clock.advance(1)
        await h.gateway.run_once()

        assert h.levels() == ["time-sensitive"]
        assert h.gateway.stats.speak_holds_timed_out == 1
        assert h.gateway.stats.alerts_spoken_passive == 0

    async def test_a_report_after_the_push_sends_nothing_more(self):
        h = await Harness(speak_hold_seconds=HOLD).started()
        await h.send(h.note(speak_priority="now"))
        h.clock.advance(HOLD)
        await h.gateway.run_once()
        assert h.levels() == ["active"]

        h.spoken("n-1", h.clock.now)
        h.clock.advance(60)
        await h.gateway.run_once()

        assert h.levels() == ["active"]

    async def test_a_notification_without_speak_is_never_held(self):
        h = await Harness(speak_hold_seconds=HOLD).started()
        await h.send(h.note())
        assert h.levels() == ["active"]
        assert h.gateway.stats.speak_holds == 0

    async def test_next_window_is_not_held_but_a_spoken_one_is_passive(self):
        h = await Harness(speak_hold_seconds=HOLD).started()
        await h.send(h.note(speak_priority="next_window"))
        assert h.levels() == ["active"]
        assert h.gateway.stats.speak_holds == 0

        await h.send(h.note(speak_priority="next_window", spoken_at=h.clock.now))
        assert h.levels() == ["active", "passive"]

    async def test_already_spoken_when_read_is_not_held(self):
        h = await Harness(speak_hold_seconds=HOLD).started()
        await h.send(h.note(speak_priority="now", spoken_at=h.clock.now))
        assert h.levels() == ["passive"]
        assert h.gateway.stats.speak_holds == 0

    async def test_the_hold_counts_from_creation_so_a_late_read_is_not_held(self):
        h = await Harness(speak_hold_seconds=HOLD).started()
        late = replace(h.note(speak_priority="now"), created_at=h.clock.now - timedelta(seconds=30))
        await h.send(late)
        assert h.levels() == ["active"]
        assert h.gateway.stats.speak_holds == 0
        # Never held, so no hold timed out either (r2 L3).
        assert h.gateway.stats.speak_holds_timed_out == 0

    async def test_a_hold_off_never_holds(self):
        h = await Harness(speak_hold_seconds=0.0).started()
        await h.send(h.note(speak_priority="now"))
        assert h.levels() == ["active"]

    async def test_the_loop_wakes_when_a_hold_ends(self):
        h = await Harness(speak_hold_seconds=HOLD).started()
        await h.send(h.note(speak_priority="now"))
        assert h.gateway._wait_seconds() == pytest.approx(HOLD)
        h.clock.advance(HOLD + 1)
        assert h.gateway._wait_seconds() == 30.0  # back to the poll interval

    @pytest.mark.parametrize("hold", [900.0, 1200.0, -1.0])
    def test_the_hold_must_end_before_the_stale_cut_off(self, hold):
        with pytest.raises(ValueError, match="speak_hold_seconds"):
            alert_settings(speak_hold_seconds=hold)

    async def test_an_unreadable_node_retries_instead_of_guessing(self):
        h = await Harness(speak_hold_seconds=HOLD).started()
        await h.send(h.note(speak_priority="now"))
        h.clock.advance(HOLD)
        h.feed.down[THOR] = GuildFeedError("node asleep")
        await h.gateway.run_once()

        assert h.levels() == []
        assert h.status("n-1") is PushDeliveryStatus.PENDING
        # Ingest found the node down first: set aside, it is not read again (r2).
        assert h.gateway.stats.speak_reread_failures == 0
        assert "Could not read whether it was spoken: node asleep" in h.deliveries.row("n-1").detail

        del h.feed.down[THOR]
        h.spoken("n-1", h.clock.now)
        h.clock.advance(30)  # node_retry_seconds
        await h.gateway.run_once()
        assert h.levels() == ["passive"]

    async def test_a_notification_gone_from_its_feed_is_not_alerted(self):
        h = await Harness(speak_hold_seconds=HOLD).started()
        await h.send(h.note(speak_priority="now"))
        h.feed.feeds[THOR].clear()
        h.clock.advance(HOLD)
        await h.gateway.run_once()
        assert h.levels() == []
        assert h.deliveries.row("n-1").detail == GONE_FROM_FEED

    async def test_spoken_wins_over_the_rate_and_the_cap(self):
        h = await Harness(
            speak_hold_seconds=HOLD,
            stream_cap=STREAM_CAP,
            rate_limit=NotificationRateLimit(max_count=1, window_seconds=3600),
        ).started()
        await h.send(h.note(delivery="passive"))  # ½ used
        await h.send(h.note(stream="digests", speak_priority="next_window", spoken_at=h.clock.now))
        # Spoken makes it passive, so it costs ½ and fits.
        assert h.levels() == ["passive", "passive"]
        assert h.gateway.stats.alerts_spoken_passive == 1
        assert h.gateway.stats.alerts_stream_passive == 0

    def test_the_gateway_never_keeps_the_speak_text(self):
        item = guild_notification("n-1")
        parsed = GuildNotification.from_feed_item(
            {
                **item.stored(),
                "speak": {"text": "Synthetic words to say", "priority": "now"},
                "details": "Synthetic long details",
                "spoken_at": "2026-10-02T06:41:00Z",
            }
        )
        assert parsed.speak_priority == "now"
        assert parsed.spoken_at is not None
        stored = parsed.stored()
        assert stored["speak"] == {"priority": "now"}
        assert "Synthetic words" not in str(stored) and "Synthetic long" not in str(stored)
        assert GuildNotification.from_feed_item(stored) == parsed


class TestSpeakR2:
    """LEX-3067 r1 review findings."""

    async def test_a_node_clock_ahead_does_not_stretch_the_hold(self):
        # M1: created_at from a node 300 s ahead; the hold still ends 20 s from now.
        h = await Harness(speak_hold_seconds=HOLD).started()
        ahead = replace(h.note(speak_priority="now"), created_at=h.clock.now + timedelta(minutes=5))
        await h.send(ahead)
        assert h.levels() == []
        assert h.gateway._wait_seconds() == pytest.approx(HOLD)

        h.clock.advance(HOLD)
        await h.gateway.run_once()

        assert h.levels() == ["active"]

    async def test_read_during_the_hold_does_not_sound(self):
        # Codex P2: the re-read's read state counts, not the one seen at ingest.
        h = await Harness(speak_hold_seconds=HOLD).started()
        await h.send(h.note(speak_priority="now"))
        items = h.feed.feeds[THOR]
        items[0] = replace(items[0], read=True)
        h.clock.advance(HOLD)
        await h.gateway.run_once()

        assert h.levels() == []
        row = h.deliveries.row("n-1")
        assert row.status is PushDeliveryStatus.SUPPRESSED
        assert row.detail == READ_DURING_HOLD
        assert h.gateway.stats.speak_holds_timed_out == 0

    async def test_a_down_node_is_not_read_again_per_alert(self):
        # Codex P2: Thor is down with 3 held alerts; Mini's alert goes out that tick.
        h = await Harness(speak_hold_seconds=HOLD).started()
        await h.send(*(h.note(speak_priority="now") for _ in range(3)))
        h.feed.down[THOR] = GuildFeedError("node asleep")
        h.clock.advance(HOLD)
        h.feed.after_calls.clear()
        h.feed.add(guild_notification("m-1", instance_id=MINI, seq=1, created_at=h.clock.now))

        await h.gateway.run_once()

        assert [call for call in h.feed.after_calls if call[0] == THOR] == [(THOR, 3)]
        assert h.gateway.stats.speak_reread_failures == 0
        assert [p.payload["notification_id"] for p in h.apns.of_type("alert")] == ["m-1"]
        for notification_id in ("n-1", "n-2", "n-3"):
            row = h.deliveries.row(notification_id)
            assert row.status is PushDeliveryStatus.PENDING
            assert row.next_attempt_at >= h.clock.now + timedelta(seconds=30)

    async def test_a_failing_re_read_is_one_request_per_node(self):
        # The node answers ingest, then fails the re-reads: one request, not one each.
        h = await Harness(speak_hold_seconds=HOLD).started()
        await h.send(*(h.note(speak_priority="now") for _ in range(3)))
        h.feed.add(
            replace(
                guild_notification("m-1", instance_id=MINI, seq=1, created_at=h.clock.now),
                speak_priority="now",
                reports_spoken=True,
            )
        )
        await h.gateway.run_once()
        h.clock.advance(HOLD)
        h.feed.after_calls.clear()
        h.feed.down[THOR] = GuildFeedError("node asleep")
        h.gateway._node_retry_at.clear()
        h.gateway._ingest = _no_ingest  # the node fails only the re-reads

        await h.gateway.run_once()

        assert [call for call in h.feed.after_calls if call[0] == THOR] == [(THOR, 0)]
        assert h.gateway.stats.speak_reread_failures == 1
        assert h.gateway._node_retry_at[THOR] == h.clock.now + timedelta(seconds=30)
        assert [p.payload["notification_id"] for p in h.apns.of_type("alert")] == ["m-1"]
        assert {h.status(f"n-{n}") for n in (1, 2, 3)} == {PushDeliveryStatus.PENDING}

    async def test_a_node_without_spoken_at_is_not_held(self):
        # L2: an older Forge, or rich notifications off there: no report can come.
        h = await Harness(speak_hold_seconds=HOLD).started()
        await h.send(h.note(speak_priority="now", reports_spoken=False))

        assert h.levels() == ["active"]
        assert h.gateway.stats.speak_holds == 0
        assert h.gateway.stats.speak_holds_timed_out == 0

    def test_the_spoken_at_key_is_kept_only_when_the_node_sent_it(self):
        bare = guild_notification("n-1").stored()
        assert "spoken_at" not in bare
        parsed = GuildNotification.from_feed_item({**bare, "speak": {"priority": "now"}})
        assert parsed.reports_spoken is False
        assert "spoken_at" not in parsed.stored()
        reported = GuildNotification.from_feed_item({**bare, "spoken_at": None})
        assert reported.reports_spoken is True and reported.spoken_at is None
        assert reported.stored()["spoken_at"] is None
        assert GuildNotification.from_feed_item(reported.stored()) == reported

    async def test_a_timed_out_hold_is_counted_once_across_retries(self):
        # L3: APNs refuses the first try; the retry does not count the hold again.
        h = await Harness(speak_hold_seconds=HOLD).started()
        h.apns.answer("alert-1", ApnsResult(503))
        await h.send(h.note(speak_priority="now"))
        h.clock.advance(HOLD)
        await h.gateway.run_once()
        assert h.status("n-1") is PushDeliveryStatus.PENDING
        assert h.gateway.stats.speak_holds_timed_out == 1

        h.clock.advance(60)
        await h.gateway.run_once()

        assert h.status("n-1") is PushDeliveryStatus.SENT
        assert h.gateway.stats.speak_holds_timed_out == 1


async def _no_ingest(positions, now):
    return []


def _slow_rereads(h: Harness, *, latency: float = 0.0, advance: float = 0.0, error=None):
    """Thor's re-reads (``after(seq - 1, limit=1)``) take ``latency`` real seconds,
    move the clock on by ``advance`` seconds, or raise ``error``."""
    real_after = h.feed.after

    async def after(node, position, *, limit):
        if node == THOR and limit == 1:
            if error is not None:
                h.feed.after_calls.append((node, position))
                raise error
            await asyncio.sleep(latency)
            h.clock.advance(advance)
        return await real_after(node, position, limit=limit)

    h.feed.after = after


class TestSpeakR3:
    """LEX-3067 r2 review: each re-read sits next to its decision; holds are bounded."""

    async def test_a_report_during_an_earlier_send_counts_for_the_next_alert(self):
        # Codex P2 #1: n-2 is spoken while n-1's alert is being sent.
        h = await Harness(speak_hold_seconds=HOLD).started()
        await h.send(h.note(speak_priority="now"), h.note(speak_priority="now"))
        h.clock.advance(HOLD)
        real_send = h.apns.send

        async def send(push):
            if push.payload.get("notification_id") == "n-1":
                h.spoken("n-2", h.clock.now)
            return await real_send(push)

        h.apns.send = send
        await h.gateway.run_once()

        assert h.levels() == ["active", "passive"]
        assert h.gateway.stats.alerts_spoken_passive == 1

    async def test_a_slow_node_does_not_hold_back_a_healthy_nodes_alert(self):
        # Opus r2 probe: 4 held on Thor, each re-read slow; Mini's held one is not.
        latency = 0.2
        h = await Harness(speak_hold_seconds=HOLD).started()
        await h.send(*(h.note(speak_priority="now") for _ in range(4)))
        h.feed.add(
            replace(
                guild_notification("m-1", instance_id=MINI, seq=1, created_at=h.clock.now),
                speak_priority="now",
                reports_spoken=True,
            )
        )
        await h.gateway.run_once()
        h.clock.advance(HOLD)
        _slow_rereads(h, latency=latency)
        sent_at: dict[str, float] = {}
        real_send = h.apns.send

        async def send(push):
            sent_at.setdefault(push.payload["notification_id"], time.monotonic())
            return await real_send(push)

        h.apns.send = send
        start = time.monotonic()
        await h.gateway.run_once()

        assert sent_at["m-1"] - start < latency
        assert len(h.levels()) == 5

    async def test_a_fresh_alert_is_not_made_stale_by_another_nodes_rereads(self):
        # Codex P2 #2: three 4 s re-reads on Thor, max_age 10 s; Mini's fresh alert
        # (no speak, first in the batch) still goes out. Thor's third is stale by its
        # turn and is settled without a read (Opus nit 1).
        h = await Harness(speak_hold_seconds=5.0, max_age_seconds=10.0).started()
        await h.send(*(h.note(speak_priority="now") for _ in range(3)))
        h.clock.advance(5)
        h.feed.add(guild_notification("m-1", instance_id=MINI, seq=1, created_at=h.clock.now))
        _slow_rereads(h, latency=0.01, advance=4.0)

        await h.gateway.run_once()

        assert h.deliveries.row("m-1", MINI).status is PushDeliveryStatus.SENT
        assert h.status("n-1") is PushDeliveryStatus.SENT
        assert h.status("n-2") is PushDeliveryStatus.SENT
        assert h.status("n-3") is PushDeliveryStatus.SUPPRESSED
        assert h.deliveries.row("n-3").detail.startswith("Older than 10s")
        assert (THOR, 2) not in h.feed.after_calls  # n-3 was never read again

    async def test_a_stale_held_alert_is_not_read_again(self):
        # Opus nit 1: past max_age when claimed: settled stale, no request.
        h = await Harness(speak_hold_seconds=HOLD).started()
        await h.send(h.note(speak_priority="now"))
        h.clock.advance(901)
        h.feed.after_calls.clear()

        await h.gateway.run_once()

        assert h.status("n-1") is PushDeliveryStatus.SUPPRESSED
        assert h.deliveries.row("n-1").detail.startswith("Older than 900s")
        assert (THOR, 0) not in h.feed.after_calls

    async def test_a_node_without_a_feed_on_re_read_alerts_at_once(self):
        # Opus nit 2: it can no longer report: decide now, do not set the node aside.
        h = await Harness(speak_hold_seconds=HOLD).started()
        await h.send(h.note(speak_priority="now"))
        h.clock.advance(HOLD)
        _slow_rereads(h, error=GuildNodeHasNoFeedError("no notifications feed"))

        await h.gateway.run_once()

        assert h.levels() == ["active"]
        assert THOR not in h.gateway._node_retry_at
        assert h.gateway.stats.speak_reread_failures == 0

    async def test_a_node_set_aside_as_feedless_alerts_at_once(self):
        h = await Harness(speak_hold_seconds=HOLD).started()
        await h.send(h.note(speak_priority="now"))
        h.clock.advance(HOLD)
        h.feed.down[THOR] = GuildNodeHasNoFeedError("no notifications feed")

        await h.gateway.run_once()  # ingest finds it feedless (rechecked in an hour)

        assert h.levels() == ["active"]

    async def test_a_hold_settled_by_another_worker_is_forgotten(self):
        # Codex P2 #3: worker A holds n-1, worker B settles it; A's key is pruned.
        h = await Harness(speak_hold_seconds=HOLD).started()
        await h.send(h.note(speak_priority="now"))
        assert set(h.gateway._held_keys) == {(THOR, "n-1")}
        other = PushGateway(
            h.feed,
            h.devices,
            h.deliveries,
            h.apns,
            gateway_settings(alerts=alert_settings(speak_hold_seconds=HOLD)),
            clock=h.clock,
        )
        h.clock.advance(HOLD)
        await other._deliver_alerts()
        assert h.status("n-1") is PushDeliveryStatus.SENT

        h.clock.advance(900)  # hold + max_age after it was held
        await h.gateway.run_once()
        assert (THOR, "n-1") in h.gateway._held_keys
        h.clock.advance(1)
        await h.gateway.run_once()

        assert h.gateway._held_keys == {}
        timed_out = h.gateway.stats.speak_holds_timed_out + other.stats.speak_holds_timed_out
        assert timed_out <= 1


class TestStatus:
    async def test_the_counters_are_on_the_status(self):
        h = await Harness().started()
        status = h.gateway.status()
        for key in (
            "alerts_rate_silent",
            "alerts_stream_passive",
            "alerts_spoken_passive",
            "speak_holds",
            "speak_holds_timed_out",
            "speak_reread_failures",
        ):
            assert status[key] == 0
        assert set(h.gateway.delivery_health()) >= {
            "alerts_passive",
            "alerts_rate_silent",
            "alerts_stream_passive",
            "alerts_spoken_passive",
            "speak_holds_timed_out",
        }
