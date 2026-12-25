"""LEX-3059 (rich notifications S3): the alert push carries what notify stores.

Documents get the ``FORGE_ARTIFACT`` category and the app's artifact link, every alert
names its sender by agent, a stream groups alerts, ``delivery`` sets the interruption
level, ``supersedes`` reuses the collapse id of what it replaces, and a private one
never shows its content on the lock screen. An old-shape notification keeps the exact
payload the base built (``tests/fixtures/push-alert-old-shape-base-8050c5aa5.json``).
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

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
from volundr.adapters.outbound.postgres_push_gateway import (
    COLLAPSE_ID_SQL,
    PostgresPushDeliveryRepository,
)
from volundr.config import PushGatewayConfig
from volundr.domain.notifications import NotificationQuietHours
from volundr.domain.push import (
    APNS_MAX_COLLAPSE_ID_BYTES,
    APNS_MAX_PAYLOAD_BYTES,
    AlertAttachment,
    ApnsResult,
    GuildNotification,
    PushTokenKind,
    artifact_deep_link,
)
from volundr.domain.push_ports import AgentDirectory
from volundr.domain.services.push_gateway import (
    SILENT_DELIVERY,
    LiveActivitySettings,
    PushGateway,
    PushGatewaySettings,
)
from volundr.domain.standby import AgentIdentity, StandbyPolicy
from volundr.push_composition import create_agent_directory, push_gateway_settings

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
OLD_SHAPE = FIXTURES / "push-alert-old-shape-base-8050c5aa5.json"
GOLDEN_FEED = FIXTURES / "notify-attachments-golden.json"
SESSION = "7b2e4c1a-0d3f-4e5a-9b6c-1f2a3b4c5d6e"
NID = "6f0c2d1e-8a7b-4c3d-9e1f-0a1b2c3d4e5f"

GRACE = AgentIdentity(
    agent_id="grace",
    display_name="Grace (display)",
    session="horde-coordinator",
    host="thor",
    aliases=("Grace", "Niuu", "horde-coordinator"),
)
HEALTH = AgentIdentity(
    agent_id="health", display_name="Health", session="health", host="thor", aliases=("Health",)
)


class Agents(AgentDirectory):
    def __init__(self, *agents: AgentIdentity) -> None:
        self._by_session: dict[str, list[AgentIdentity]] = {}
        for agent in agents:
            self._by_session.setdefault(agent.session, []).append(agent)

    def agents(self, session_name: str) -> tuple[AgentIdentity, ...]:
        return tuple(self._by_session.get(session_name, ()))

    def health(self) -> dict[str, object]:
        return {}


class Harness:
    def __init__(
        self,
        *,
        agents: AgentDirectory | None = None,
        settings: PushGatewaySettings | None = None,
        **alert_overrides,
    ) -> None:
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
            settings or gateway_settings(alerts=alert_settings(**alert_overrides)),
            agents=agents,
            clock=self.clock,
        )
        self.devices.add(device("alert-1"))

    async def started(self) -> Harness:
        self.feed.add_node(THOR)
        self.feed.add_node(MINI)
        await self.gateway.run_once()
        return self

    async def push(self, *notifications: GuildNotification) -> list[dict]:
        """Run the gateway on ``notifications``; the alert payloads it sent, in order."""
        before = len(self.apns.of_type("alert"))
        self.feed.add(*notifications)
        await self.gateway.run_once()
        return [json.loads(p.body()) for p in self.apns.of_type("alert")[before:]]

    def alerts(self):
        return self.apns.of_type("alert")


def doc(index: int = 0, *, role: str = "primary", kind: str = "pdf", **over) -> AlertAttachment:
    values = {"name": "q3-analysis.pdf", "size": 245760, "thumb": False}
    values.update(over)
    return AlertAttachment(index=index, role=role, kind=kind, **values)


def note(notification_id: str = NID, *, seq: int = 1, **over) -> GuildNotification:
    values = {
        "session_id": SESSION,
        "session_name": "horde-coordinator",
        "instance_slug": "thor",
        "instance_name": "Thor",
        "title": "Q3 analysis is ready",
        "body": "Margins up 2 points; one risk to read.",
        "severity": "info",
    }
    values.update(over)
    return guild_notification(notification_id, seq=seq, **values)


@pytest.fixture
async def h() -> Harness:
    return await Harness(agents=Agents(GRACE, HEALTH)).started()


# -- Item 9: the old shape --------------------------------------------------------


class TestOldShapeUnchanged:
    """The base's pushes, recorded by running 8050c5aa5, byte for byte: only the
    subtitle may change, and only where a ticket or an agent now names the sender."""

    SUBTITLE_CHANGES = {
        # (with no registry, with the registry)
        "66666666-6666-4666-8666-666666666666": ("LEX-3048", "LEX-3048"),
        "77777777-7777-4777-8777-777777777777": ("horde-coordinator", "Grace"),
    }

    @pytest.mark.parametrize("registry", [False, True])
    async def test_every_recorded_push_is_rebuilt_byte_for_byte(self, registry):
        recorded = json.loads(OLD_SHAPE.read_text())
        assert recorded["base"].startswith("8050c5aa5")
        gateway = Harness(agents=Agents(GRACE) if registry else None).gateway
        items = [GuildNotification.from_feed_item(item) for item in recorded["items"]]
        items = await gateway._with_collapse_ids(items)
        for item in items:
            # As a claimed delivery row reads it back.
            item = GuildNotification.from_feed_item(item.stored())
            push = gateway._alert_push(item, device("synthetic-token"), START)
            old = recorded["pushes"][item.id]
            expected = old["body_utf8"]
            if item.id in self.SUBTITLE_CHANGES:
                before = old["payload"]["aps"]["alert"]["subtitle"]
                after = self.SUBTITLE_CHANGES[item.id][registry]
                expected = expected.replace(f'"subtitle":"{before}"', f'"subtitle":"{after}"')
            assert push.body().decode("utf-8") == expected, item.id
            assert push.collapse_id == old["collapse_id"]
            assert push.priority == old["priority"]
            assert push.topic == old["topic"]
            assert push.push_type.value == old["push_type"]
            assert push.expiration - int(START.timestamp()) == old["expiration_after_now"]

    def test_the_fixture_covers_the_old_shapes(self):
        recorded = json.loads(OLD_SHAPE.read_text())
        payloads = [push["payload"] for push in recorded["pushes"].values()]
        assert len(payloads) == 7
        assert {p["aps"]["category"] for p in payloads} == {"FORGE_ACTIVITY"}
        assert all(p["deepLink"].startswith("lexichat://activity/") for p in payloads)
        assert any("image_url" in p for p in payloads)
        assert any(p.get("question_ref") for p in payloads)
        assert any("thread-id" not in p["aps"] for p in payloads)


# -- Items 1 and 2: documents -------------------------------------------------------


class TestDocuments:
    async def test_a_document_alert_has_the_artifact_category_and_link(self, h):
        (payload,) = await h.push(note(kind="milestone", attachments=(doc(),)))

        assert payload["aps"]["category"] == "FORGE_ARTIFACT"
        assert payload["deepLink"] == (
            f"lexichat://artifact/{NID}/0?inst=inst-thor&session={SESSION}"
        )
        assert payload["art"] == {
            "n": 1,
            "primary": {
                "i": 0,
                "k": "pdf",
                "name": "q3-analysis.pdf",
                "size": 245760,
                "thumb": False,
            },
        }
        # A milestone with a document keeps today's rule: an active alert with sound.
        assert payload["aps"]["interruption-level"] == "active"
        assert payload["aps"]["sound"] == "default"
        assert "mutable-content" not in payload["aps"]

    async def test_the_link_opens_the_primary_attachment(self, h):
        attachments = (
            doc(0, role="supporting", kind="image"),
            doc(1, role="primary", kind="markdown", name="Digest 14:00", thumb=True),
            doc(2, role="supporting"),
        )
        (payload,) = await h.push(note(kind="milestone", attachments=attachments))

        assert payload["deepLink"] == (
            f"lexichat://artifact/{NID}/1?inst=inst-thor&session={SESSION}"
        )
        assert payload["art"]["n"] == 3
        assert payload["art"]["primary"]["i"] == 1
        assert payload["aps"]["mutable-content"] == 1  # The extension fetches the thumbnail.

    async def test_a_text_notice_keeps_the_activity_category_and_link(self, h):
        (payload,) = await h.push(note(kind="milestone"))

        assert payload["aps"]["category"] == "FORGE_ACTIVITY"
        assert payload["deepLink"].startswith(f"lexichat://activity/{NID}?")
        assert "art" not in payload

    async def test_a_question_with_a_document_still_carries_its_question_keys(self, h):
        (payload,) = await h.push(
            note(kind="decision", question_ref=f"thor:{NID}", attachments=(doc(),))
        )

        assert payload["question_ref"] == f"thor:{NID}"
        assert payload["attention"] is True
        assert payload["aps"]["interruption-level"] == "time-sensitive"
        assert h.alerts()[0].collapse_id == f"thor:{NID}"
        # r2 (H1): the phone keeps its actions; the link still opens the document.
        assert payload["aps"]["category"] == "FORGE_ACTIVITY"
        assert payload["deepLink"].startswith(f"lexichat://artifact/{NID}/0?")

    @pytest.mark.parametrize(
        ("kwargs", "expected"),
        [
            ({}, f"lexichat://artifact/{NID}/0"),
            ({"instance_id": "inst-thor"}, f"lexichat://artifact/{NID}/0?inst=inst-thor"),
            (
                {"instance_id": "inst thor", "session_id": "s/1"},
                f"lexichat://artifact/{NID}/0?inst=inst%20thor&session=s%2F1",
            ),
        ],
    )
    def test_the_artifact_link_follows_the_apps_grammar(self, kwargs, expected):
        # lexi-ios LEX-3060 V2DeepLink: artifact/<id>/<index>?inst=&session=&host=
        assert artifact_deep_link("lexichat://artifact/", NID, 0, **kwargs) == expected

    def test_an_id_is_one_path_segment_and_an_index_is_never_negative(self):
        assert artifact_deep_link("lexichat://artifact", "a/b", 3) == "lexichat://artifact/a%2Fb/3"
        with pytest.raises(ValueError, match="never negative"):
            artifact_deep_link("lexichat://artifact", NID, -1)

    async def test_the_golden_feed_items_parse_and_push(self, h):
        """The S1 feed fixture shared with the app: every item becomes an alert."""
        items = json.loads(GOLDEN_FEED.read_text())["items"]
        parsed = [
            GuildNotification.from_feed_item({**item, "instance_id": THOR, "owner_id": "dev-user"})
            for item in items
        ]
        digest = parsed[0]
        assert digest.delivery == "passive"
        assert digest.explicit_stream == "digest"
        assert digest.supersedes == "digest-2026-12-08-am"
        assert digest.primary_attachment == AlertAttachment(
            index=0, role="primary", kind="markdown", name="Digest 14:00", size=18342
        )
        assert parsed[1].private and parsed[1].explicit_stream is None
        for item in parsed:
            push = h.gateway._alert_push(
                await self._collapsed(h, item), device("t"), item.created_at or START
            )
            assert len(push.body()) <= APNS_MAX_PAYLOAD_BYTES

    @staticmethod
    async def _collapsed(h: Harness, item: GuildNotification) -> GuildNotification:
        (out,) = await h.gateway._with_collapse_ids([item])
        return out

    def test_a_feed_item_with_an_unknown_delivery_is_refused(self):
        item = note().stored() | {"delivery": "loud"}
        with pytest.raises(ValueError, match="unknown delivery"):
            GuildNotification.from_feed_item(item)

    @pytest.mark.parametrize(
        "attachments", ["x", [{"role": "primary"}], [{"index": -1}], ["not an object"]]
    )
    def test_malformed_feed_attachments_are_refused(self, attachments):
        with pytest.raises(ValueError, match="attachment"):
            GuildNotification.from_feed_item(note().stored() | {"attachments": attachments})

    def test_a_stored_row_keeps_the_rich_fields(self):
        item = note(
            correlation_id="c-1",
            sensitivity="private",
            delivery="passive",
            stream="digest",
            supersedes="c-0",
            attachments=(doc(thumb=True), doc(1, role="supporting", name=None, size=None)),
        )
        item = replace(item, apns_collapse_id="col-1")
        assert GuildNotification.from_feed_item(item.stored()) == item

    def test_an_older_feed_without_the_rich_keys_reads_as_the_defaults(self):
        stored = note().stored()
        for key in ("sensitivity", "delivery", "stream", "attachments", "apns_collapse_id"):
            stored.pop(key)
        item = GuildNotification.from_feed_item(stored)
        assert (item.sensitivity, item.delivery, item.stream, item.attachments) == (
            "normal",
            "auto",
            None,
            (),
        )


# -- Item 3: the sender -------------------------------------------------------------


class TestSender:
    async def test_the_subtitle_is_the_agents_first_alias(self, h):
        (payload,) = await h.push(note())
        assert payload["aps"]["alert"]["subtitle"] == "Grace"

    async def test_an_agent_without_aliases_is_named_by_its_display_name(self):
        agent = replace(GRACE, aliases=())
        h = await Harness(agents=Agents(agent)).started()
        (payload,) = await h.push(note())
        assert payload["aps"]["alert"]["subtitle"] == "Grace (display)"

    async def test_an_agent_registered_on_another_host_does_not_name_it(self, h):
        (payload,) = await h.push(note(instance_slug="mini-m6", instance_name="mini-m6"))
        assert payload["aps"]["alert"]["subtitle"] == "horde-coordinator"

    @pytest.mark.parametrize(
        ("session_name", "subtitle"),
        [
            ("lex-3048-notify-thing", "LEX-3048"),
            ("LEX-3059 worker", "LEX-3059"),
            ("rf/lex-12-x", "LEX-12"),
            ("example-session", "example-session"),
            ("build-2026", "build-2026"),
            ("alex-3048", "alex-3048"),
        ],
    )
    async def test_without_an_agent_the_ticket_then_the_session_names_it(
        self, session_name, subtitle
    ):
        h = await Harness().started()  # No registry at all (a remote node).
        (payload,) = await h.push(note(session_name=session_name))
        assert payload["aps"]["alert"]["subtitle"] == subtitle

    async def test_a_title_that_names_the_sender_gets_no_subtitle(self, h):
        (payload,) = await h.push(note(title="Grace: the fleet is green"))
        assert "subtitle" not in payload["aps"]["alert"]

    async def test_the_subtitle_setting_still_switches_it_off(self):
        h = await Harness(agents=Agents(GRACE), session_subtitle=False).started()
        (payload,) = await h.push(note())
        assert "subtitle" not in payload["aps"]["alert"]

    async def test_a_notice_without_a_session_has_no_sender(self, h):
        (payload,) = await h.push(note(session_id=None, session_name=None, source="system"))
        assert "subtitle" not in payload["aps"]["alert"]
        assert "thread-id" not in payload["aps"]


# -- Item 4: the thread -------------------------------------------------------------


class TestThread:
    async def test_a_named_stream_threads_as_the_stream(self, h):
        (payload,) = await h.push(note(stream="digest"))
        assert payload["aps"]["thread-id"] == "stream:digest"
        assert payload["session_id"] == SESSION

    async def test_the_default_stream_threads_by_session_as_before(self, h):
        (payload,) = await h.push(note())  # The feed serves stream = session id.
        assert payload["aps"]["thread-id"] == SESSION


# -- Items 5 and 8: delivery ---------------------------------------------------------


class TestDelivery:
    async def test_passive_is_quiet_and_lands_without_sound(self, h):
        (payload,) = await h.push(note(kind="milestone", delivery="passive"))

        assert payload["aps"]["interruption-level"] == "passive"
        assert "sound" not in payload["aps"]
        (push,) = h.alerts()
        assert push.priority == 5
        assert h.gateway.stats.alerts_passive == 1
        assert h.deliveries.row(NID).detail.endswith("(passive)")

    async def test_passive_wins_over_an_attention_kind(self, h):
        (payload,) = await h.push(note(kind="attention", delivery="passive"))
        assert payload["aps"]["interruption-level"] == "passive"
        assert payload["attention"] is True

    async def test_silent_sends_no_alert_but_the_feed_surfaces_still_refresh(self, h):
        h.devices.add(device("widget-1", PushTokenKind.WIDGET))
        assert await h.push(note(kind="attention", delivery="silent")) == []

        assert h.deliveries.statuses() == {NID: "suppressed"}
        assert h.deliveries.row(NID).detail == SILENT_DELIVERY
        assert h.gateway.stats.alerts_silent == 1
        assert len(h.apns.of_type("widgets")) == 1

    async def test_auto_info_with_a_document_is_passive(self, h):
        (payload,) = await h.push(note(kind="info", attachments=(doc(),)))
        assert payload["aps"]["interruption-level"] == "passive"
        assert payload["aps"]["category"] == "FORGE_ARTIFACT"
        assert "sound" not in payload["aps"]

    async def test_auto_info_without_a_document_stays_in_the_feed(self, h):
        assert await h.push(note(kind="info")) == []
        assert "is not alerted" in h.deliveries.row(NID).detail

    async def test_explicit_alert_on_an_info_document_is_active(self, h):
        (payload,) = await h.push(note(kind="info", delivery="alert", attachments=(doc(),)))
        assert payload["aps"]["interruption-level"] == "active"
        assert payload["aps"]["sound"] == "default"

    @pytest.mark.parametrize(
        ("kind", "level"),
        [("milestone", "active"), ("decision", "time-sensitive"), ("error", "time-sensitive")],
    )
    @pytest.mark.parametrize("delivery", ["auto", "alert"])
    async def test_alert_and_auto_keep_the_kind_rule(self, h, kind, level, delivery):
        (payload,) = await h.push(note(kind=kind, delivery=delivery))
        assert payload["aps"]["interruption-level"] == level

    async def test_the_rate_limit_and_staleness_still_hold_documents_back(self):
        from datetime import timedelta

        from volundr.domain.notifications import NotificationRateLimit

        h = await Harness(
            agents=Agents(GRACE),
            rate_limit=NotificationRateLimit(max_count=1, window_seconds=3600),
        ).started()
        await h.push(note("n-a", seq=1, attachments=(doc(),)))
        assert await h.push(note("n-b", seq=2, delivery="passive", attachments=(doc(),))) == []
        assert "Downgraded to silent by the rate limit" in h.deliveries.row("n-b").detail
        old = note("n-c", seq=3, created_at=h.clock.now - timedelta(seconds=901))
        assert await h.push(replace(old, attachments=(doc(),))) == []
        assert "Older than 900s" in h.deliveries.row("n-c").detail

    async def test_the_4_kb_cap_still_refuses_an_oversized_document_alert(self, h):
        huge = note(title="t" * 200, attachments=(doc(name="n" * 4000),))
        (item,) = await h.gateway._with_collapse_ids([huge])
        push = h.gateway._alert_push(item, device("t"), START)
        with pytest.raises(ValueError, match="the limit is 4096"):
            push.body()

    def test_a_silent_notification_never_builds_an_alert(self, h):
        with pytest.raises(ValueError, match="delivered silently"):
            h.gateway._alert_push(note(delivery="silent"), device("t"), START)

    def test_the_passive_document_kinds_come_from_config(self):
        from niuu.domain.notifications import NotificationKind
        from volundr.config import PushNotificationConfig

        push = PushNotificationConfig(
            apns={"bundle_id": "com.example.app"},
            gateway={
                "alerts": {
                    "passive_document_kinds": [NotificationKind.MILESTONE],
                    "ticket_prefixes": ["T", "LEX"],
                }
            },
        )
        alerts = push_gateway_settings(push, instance_id=THOR).alerts
        assert alerts.passive_document_kinds == frozenset({"milestone"})
        assert alerts.ticket_prefixes == ("T", "LEX")
        assert alerts.artifact_category == "FORGE_ARTIFACT"
        assert alerts.artifact_deep_link_base == "lexichat://artifact"
        with pytest.raises(ValueError, match="artifact_deep_link_base"):
            alert_settings(artifact_deep_link_base="")
        with pytest.raises(ValueError, match="ticket_prefixes"):
            alert_settings(ticket_prefixes=("LEX-",))

    async def test_ticket_prefixes_are_configurable(self):
        h = await Harness(ticket_prefixes=("T",)).started()
        (payload,) = await h.push(note(session_name="t-226-follow-up"))
        assert payload["aps"]["alert"]["subtitle"] == "T-226"
        h = await Harness(ticket_prefixes=()).started()
        (payload,) = await h.push(note(session_name="lex-3048-x"))
        assert payload["aps"]["alert"]["subtitle"] == "lex-3048-x"


# -- Item 6: supersedes ---------------------------------------------------------------


class TestSupersedes:
    async def test_a_chain_of_digests_shares_one_collapse_id(self, h):
        first = note("d-1", seq=1, stream="digest", correlation_id="digest-am")
        second = note(
            "d-2", seq=2, stream="digest", correlation_id="digest-pm", supersedes="digest-am"
        )
        third = note(
            "d-3", seq=3, stream="digest", correlation_id="digest-eve", supersedes="digest-pm"
        )
        await h.push(first)
        await h.push(second)
        await h.push(third)

        assert [push.collapse_id for push in h.alerts()] == ["d-1", "d-1", "d-1"]

    async def test_the_collapse_id_is_stable_and_within_the_apns_limit(self, h):
        first = note("d-1", seq=1, stream="digest", correlation_id="digest-am")
        second = note("d-2", seq=2, stream="digest", supersedes="digest-am")
        await h.push(first, second)  # One batch: the earlier one is not stored yet.
        again = await h.gateway._with_collapse_ids([second])

        # Both rows carry the chain's id; the older one is fenced (r2), the newer sent.
        rows = [h.deliveries.row(n).notification.apns_collapse_id for n in ("d-1", "d-2")]
        assert rows == ["d-1", "d-1"]
        assert [push.collapse_id for push in h.alerts()] == ["d-1"]
        assert h.alerts()[0].payload["notification_id"] == "d-2"
        assert again[0].apns_collapse_id == "d-1"
        assert all(len(c.encode()) <= APNS_MAX_COLLAPSE_ID_BYTES for c in rows)

    async def test_an_old_shape_notification_is_replaced_by_its_own_id(self, h):
        # The first of a chain sent before streams existed: it collapsed under its id.
        await h.push(note("u-1", seq=1, correlation_id="incident-7"))
        await h.push(note("u-2", seq=2, correlation_id="incident-7b", supersedes="incident-7"))
        assert [push.collapse_id for push in h.alerts()] == ["u-1", "u-1"]

    async def test_another_stream_owner_or_node_is_not_replaced(self, h):
        await h.push(note("a-1", seq=1, stream="digest", correlation_id="c"))
        await h.push(note("b-1", seq=1, instance_id=MINI, stream="digest", supersedes="c"))
        await h.push(note("a-2", seq=2, stream="brief", supersedes="c"))
        await h.push(note("a-3", seq=3, owner_id="someone-else", stream="digest", supersedes="c"))

        # someone-else has no device: their row still records its own collapse id.
        assert [push.collapse_id for push in h.alerts()] == ["a-1", "b-1", "a-2"]
        assert h.deliveries.row("a-3").notification.apns_collapse_id == "a-3"
        assert h.gateway.stats.supersedes_unmatched == 3

    async def test_a_question_keeps_its_ref(self, h):
        await h.push(note("q-0", seq=1, correlation_id="c"))
        await h.push(note("q-1", seq=2, supersedes="c", question_ref="thor:q-1"))
        assert [push.collapse_id for push in h.alerts()] == ["q-0", "thor:q-1"]

    async def test_a_row_stored_before_the_gateway_kept_collapse_ids(self, h):
        older = note("r-1", seq=1, correlation_id="c", question_ref="thor:r-1")
        await h.deliveries.record([older], {})  # No apns_collapse_id on it.
        await h.push(note("r-2", seq=2, supersedes="c"))
        assert h.alerts()[-1].collapse_id == "thor:r-1"


# -- Item 7: private ------------------------------------------------------------------


class TestPrivate:
    @staticmethod
    def _secret_free(payload: dict) -> str:
        raw = json.dumps(payload)
        for secret in ("Q3 analysis", "Margins up", "q3-analysis.pdf", "/image", "http"):
            assert secret not in raw
        return raw

    async def test_a_private_document_names_only_its_sender(self, h):
        (payload,) = await h.push(
            note(
                session_name="health",
                sensitivity="private",
                attachments=(doc(thumb=True),),
                image_url=f"/api/v1/forge/notifications/{NID}/image",
                image_thumbnail_url=f"/api/v1/forge/notifications/{NID}/image?variant=thumb",
            )
        )

        assert payload["aps"]["alert"] == {"title": "Lexi", "body": "New document from Health"}
        self._secret_free(payload)
        assert payload["deepLink"] == (
            f"lexichat://artifact/{NID}/0?inst=inst-thor&session={SESSION}"
        )
        assert payload["notification_id"] == NID
        assert payload["private"] is True
        assert payload["aps"]["mutable-content"] == 1
        assert payload["art"] == {
            "n": 1,
            "primary": {"i": 0, "k": "pdf", "size": 245760, "thumb": True},
        }
        assert h.gateway.stats.alerts_private == 1

    async def test_a_private_notice_without_documents(self, h):
        (payload,) = await h.push(note(sensitivity="private"))
        assert payload["aps"]["alert"] == {"title": "Lexi", "body": "New notification from Grace"}
        assert payload["deepLink"].startswith(f"lexichat://activity/{NID}?")
        self._secret_free(payload)

    async def test_without_an_agent_the_ticket_names_it(self):
        h = await Harness().started()
        (payload,) = await h.push(note(session_name="lex-3048-x", sensitivity="private"))
        assert payload["aps"]["alert"]["body"] == "New notification from LEX-3048"

    async def test_without_any_sender_the_server_names_it(self, h):
        (payload,) = await h.push(
            note(session_id=None, session_name=None, sensitivity="private", source="system")
        )
        assert payload["aps"]["alert"]["body"] == "New notification from Thor"

    async def test_the_live_activity_never_shows_a_private_title(self, h):
        h.devices.add(device("la-1", PushTokenKind.LIVE_ACTIVITY, activity_id="act-1"))
        await h.push(note(sensitivity="private", attachments=(doc(),)))

        (update,) = h.apns.of_type("liveactivity")
        items = update.payload["aps"]["content-state"]["items"]
        assert items[0]["title"] == "New document from Grace"
        assert "Q3" not in json.dumps(update.payload)

    def test_standby_never_shows_a_private_notification(self):
        policy = StandbyPolicy(
            projects=frozenset({"p"}),
            kinds=frozenset({"milestone"}),
            sources=frozenset({"agent"}),
            exclude_words=frozenset(),
            exclude_session_patterns=(),
            exclude_agents=frozenset(),
        )
        shown = note(kind="milestone", project_id="p")
        assert policy.hidden_reason(shown, None) is None
        assert policy.hidden_reason(replace(shown, sensitivity="private"), None) == (
            "it is private"
        )

    async def test_a_private_alert_carries_no_standby_thumbnail(self, h):
        h.gateway._standby_thumbnail = MagicMock(return_value={"key": "k", "url": "https://x"})
        (payload,) = await h.push(note(sensitivity="private"))
        assert "https://x" not in json.dumps(payload)
        h.gateway._standby_thumbnail.assert_not_called()


# -- The registry and the store ---------------------------------------------------------


class TestWiring:
    def test_the_gateway_registry_serves_alerts_without_the_show(self, tmp_path):
        registry = tmp_path / "agents.json"
        registry.write_text(
            json.dumps(
                {
                    "agents": [
                        {
                            "handle": "grace",
                            "displayName": "Grace",
                            "session": "horde-coordinator",
                            "aliases": ["Grace", "Niuu"],
                        }
                    ]
                }
            )
        )
        gateway = PushGatewayConfig(
            agent_directory={
                "adapter": "volundr.adapters.outbound.json_agent_directory.JsonAgentDirectory",
                "path": str(registry),
            }
        )
        agents = create_agent_directory(gateway)
        assert agents is not None
        assert agents.lookup("horde-coordinator").aliases[0] == "Grace"

    def test_no_registry_configured_is_none(self):
        assert create_agent_directory(PushGatewayConfig()) is None

    def test_two_different_registries_are_refused(self):
        adapter = "volundr.adapters.outbound.json_agent_directory.JsonAgentDirectory"
        with pytest.raises(ValidationError, match="different registries"):
            PushGatewayConfig(
                agent_directory={"adapter": adapter, "path": "/a.json"},
                live_activity={
                    "standby": {"agent_directory": {"adapter": adapter, "path": "/b.json"}}
                },
            )
        same = {"adapter": adapter, "path": "/a.json"}
        PushGatewayConfig(
            agent_directory=same, live_activity={"standby": {"agent_directory": same}}
        )

    def test_a_gateway_registry_without_an_adapter_is_refused(self):
        with pytest.raises(ValidationError, match="agent_directory needs 'adapter'"):
            PushGatewayConfig(agent_directory={"path": "/a.json"})

    def test_a_gateway_registry_that_is_no_directory_is_refused(self):
        gateway = PushGatewayConfig(agent_directory={"adapter": "pathlib.Path"})
        with pytest.raises(ValueError, match=r"push.gateway.agent_directory.adapter .* is not"):
            create_agent_directory(gateway)

    async def test_postgres_finds_the_newest_collapse_id(self):
        pool = MagicMock()
        pool.fetchval = AsyncMock(return_value="d-1")
        repository = PostgresPushDeliveryRepository(pool, max_detail_chars=40)

        assert await repository.collapse_id_of("dev-user", THOR, "digest", "digest-am") == "d-1"
        pool.fetchval.assert_awaited_once_with(
            COLLAPSE_ID_SQL, "dev-user", THOR, "digest", "digest-am"
        )
        assert "apns_collapse_id" in COLLAPSE_ID_SQL and "question_ref" in COLLAPSE_ID_SQL
        assert "IS NOT DISTINCT FROM $3" in COLLAPSE_ID_SQL

        pool.fetchval = AsyncMock(return_value=None)
        assert await repository.collapse_id_of("dev-user", THOR, None, "x") is None


# -- r2 review fixes ------------------------------------------------------------------


QUIET = NotificationQuietHours(start="06:00", end="07:00", timezone="UTC")  # START is 06:40.


class TestReviewRound2:
    # (1) H1
    @pytest.mark.parametrize("kind", ["decision", "attention", "error"])
    async def test_an_attention_kind_with_a_document_keeps_its_actions(self, h, kind):
        (payload,) = await h.push(note(kind=kind, attachments=(doc(),)))
        assert payload["aps"]["category"] == "FORGE_ACTIVITY"
        assert payload["deepLink"] == (
            f"lexichat://artifact/{NID}/0?inst=inst-thor&session={SESSION}"
        )
        assert payload["art"]["primary"]["k"] == "pdf"

    # (2) P2-1
    async def test_a_superseded_retry_never_overwrites_the_newer_alert(self, h):
        h.apns.answer("alert-1", ApnsResult(status_code=503, reason="ServiceUnavailable"))
        await h.push(note("d-1", seq=1, stream="digest", correlation_id="digest-am"))
        assert h.deliveries.statuses() == {"d-1": "pending"}

        await h.push(note("d-2", seq=2, stream="digest", supersedes="digest-am"))
        h.clock.advance(60)  # Past the 15 s backoff, inside the 900 s age limit.
        await h.gateway.run_once()

        sent = [push.payload["notification_id"] for push in h.alerts()]
        assert sent == ["d-1", "d-2"]  # The 503 attempt, then the newer one: no stale resend.
        assert h.deliveries.statuses() == {"d-1": "suppressed", "d-2": "sent"}
        assert h.deliveries.row("d-1").detail == (
            "Superseded by notification d-2 before its alert went out"
        )
        assert h.gateway.stats.alerts_superseded == 1

    async def test_a_retry_outside_any_chain_is_still_sent(self, h):
        h.apns.answer("alert-1", ApnsResult(status_code=503, reason="ServiceUnavailable"))
        await h.push(note("r-1", seq=1, correlation_id="c"))
        await h.push(note("r-2", seq=2, correlation_id="c"))  # Same id, no supersedes.
        h.clock.advance(60)  # Past the 15 s backoff, inside the 900 s age limit.
        await h.gateway.run_once()
        assert h.deliveries.statuses() == {"r-1": "sent", "r-2": "sent"}

    # (3) P2-2
    @staticmethod
    async def _start_harness() -> Harness:
        settings = gateway_settings(
            live_activity=LiveActivitySettings(
                enabled=True,
                priority=10,
                stale_seconds=28800,
                start_enabled=True,
                start_min_interval_seconds=3600.0,
                relevance_score=10,
            )
        )
        h = await Harness(agents=Agents(GRACE), settings=settings).started()
        h.devices.add(device("start-1", PushTokenKind.LIVE_ACTIVITY_START))
        return h

    async def test_silent_never_push_starts_a_live_activity(self):
        h = await self._start_harness()
        await h.push(note("s-1", seq=1, delivery="silent"))
        assert h.apns.of_type("liveactivity") == []
        h.clock.advance(60)
        await h.gateway.run_once()
        assert h.apns.of_type("liveactivity") == []

        # A non-silent one still starts it (the same tokens and settings).
        await h.push(note("n-2", seq=2))
        (start,) = h.apns.of_type("liveactivity")
        assert start.payload["aps"]["event"] == "start"

    async def test_silent_still_updates_a_running_activity(self):
        h = await self._start_harness()
        h.devices.add(device("la-1", PushTokenKind.LIVE_ACTIVITY, activity_id="act-1"))
        await h.push(note("s-1", seq=1, delivery="silent"))
        events = [push.payload["aps"]["event"] for push in h.apns.of_type("liveactivity")]
        assert events == ["update"]

    def test_silent_is_never_offered_to_the_standby_show(self, h):
        h.gateway._new_show = MagicMock()
        h.gateway._offer_slides([note(delivery="silent")], START)
        h.gateway._new_show.assert_not_called()

    # (4) M1
    async def test_a_missing_primary_degrades_to_a_text_alert(self, h):
        (payload,) = await h.push(note(kind="milestone", attachments=(doc(state="missing"),)))
        assert payload["aps"]["category"] == "FORGE_ACTIVITY"
        assert payload["deepLink"].startswith(f"lexichat://activity/{NID}?")
        assert "art" not in payload

    async def test_the_primary_is_the_first_ready_one_when_the_marked_one_is_missing(self, h):
        attachments = (doc(0, state="missing"), doc(1, role="supporting", kind="markdown"))
        (payload,) = await h.push(note(kind="milestone", attachments=attachments))
        assert payload["deepLink"].startswith(f"lexichat://artifact/{NID}/1?")
        assert payload["art"]["n"] == 1

    async def test_info_with_only_a_missing_document_stays_in_the_feed(self, h):
        assert await h.push(note(kind="info", attachments=(doc(state="missing"),))) == []
        assert "is not alerted" in h.deliveries.row(NID).detail

    async def test_a_private_missing_document_is_a_notification(self, h):
        (payload,) = await h.push(note(sensitivity="private", attachments=(doc(state="missing"),)))
        assert payload["aps"]["alert"]["body"] == "New notification from Grace"

    def test_the_feed_state_is_parsed_and_stored(self):
        item = note(attachments=(doc(state="missing"),))
        assert GuildNotification.from_feed_item(item.stored()) == item
        raw = item.stored()
        raw["attachments"][0].pop("state")  # A row stored before r2: it was pushed.
        assert GuildNotification.from_feed_item(raw).attachments[0].state == "ready"

    # (5) quiet hours
    @pytest.mark.parametrize(
        "over", [{"attachments": (doc(),)}, {"delivery": "alert"}, {"delivery": "passive"}]
    )
    async def test_quiet_hours_make_a_new_shape_alert_passive(self, over):
        h = await Harness(agents=Agents(GRACE), quiet_hours=QUIET).started()
        (payload,) = await h.push(note(kind="milestone", **over))
        assert payload["aps"]["interruption-level"] == "passive"
        assert "sound" not in payload["aps"]
        assert h.gateway.stats.alerts_quiet_passive == 1

    async def test_quiet_hours_still_hold_back_the_old_shape(self):
        h = await Harness(agents=Agents(GRACE), quiet_hours=QUIET).started()
        assert await h.push(note(kind="milestone")) == []
        assert h.deliveries.row(NID).detail.startswith("Quiet hours 06:00-07:00 UTC")

    async def test_a_critical_new_shape_alert_breaks_through_quiet_hours(self):
        h = await Harness(agents=Agents(GRACE), quiet_hours=QUIET).started()
        (payload,) = await h.push(note(kind="error", severity="critical", attachments=(doc(),)))
        assert payload["aps"]["interruption-level"] == "time-sensitive"
        assert h.gateway.stats.alerts_quiet_passive == 0

    # (6) explicit delivery vs the kind filter
    @pytest.mark.parametrize(("delivery", "level"), [("passive", "passive"), ("alert", "active")])
    async def test_an_explicit_delivery_passes_the_kind_filter(self, h, delivery, level):
        (payload,) = await h.push(note(kind="info", delivery=delivery))
        assert payload["aps"]["interruption-level"] == level

    async def test_auto_keeps_the_kind_filter(self, h):
        assert await h.push(note(kind="info", delivery="auto")) == []

    async def test_an_explicit_delivery_still_meets_the_age_limit(self, h):
        from datetime import timedelta

        old = note(kind="info", delivery="alert", created_at=START - timedelta(seconds=901))
        assert await h.push(old) == []
        assert "Older than 900s" in h.deliveries.row(NID).detail

    async def test_postgres_finds_a_newer_link_of_the_chain(self):
        from volundr.adapters.outbound.postgres_push_gateway import NEWER_IN_CHAIN_SQL
        from volundr.domain.push_ports import PushDelivery

        pool = MagicMock()
        pool.fetchval = AsyncMock(return_value="d-2")
        repository = PostgresPushDeliveryRepository(pool, max_detail_chars=40)
        older = replace(note("d-1", seq=4, correlation_id="c"), apns_collapse_id="d-1")
        delivery = PushDelivery(notification=older, attempts=2, created_at=START)

        assert await repository.newer_in_chain(delivery) == "d-2"
        pool.fetchval.assert_awaited_once_with(
            NEWER_IN_CHAIN_SQL, "dev-user", THOR, "d-1", "d-1", START, 4
        )
        assert "supersedes' IS NOT NULL" in NEWER_IN_CHAIN_SQL
        bare = PushDelivery(notification=note("x"), attempts=1, created_at=START)
        assert await repository.newer_in_chain(bare) is None


# -- r3: silent with the StandBy show on -------------------------------------------------


class TestReviewRound3:
    PROJECT = "project-standby"

    async def _standby_harness(self) -> tuple[Harness, str]:
        from volundr.domain.services.push_gateway import StandbySettings

        standby = StandbySettings(
            enabled=True,
            policy=StandbyPolicy(
                projects=frozenset({self.PROJECT}),
                kinds=frozenset({"milestone", "info"}),
                sources=frozenset({"agent"}),
                exclude_words=frozenset(),
                exclude_session_patterns=(),
                exclude_agents=frozenset(),
            ),
        )
        settings = gateway_settings(
            live_activity=LiveActivitySettings(
                enabled=True,
                priority=10,
                stale_seconds=28800,
                start_enabled=True,
                start_min_interval_seconds=3600.0,
                relevance_score=10,
                standby=standby,
            ),
        )
        h = await Harness(agents=Agents(GRACE), settings=settings).started()
        return h, self.PROJECT

    async def test_silent_updates_a_running_activity_with_the_show_on(self):
        h, project = await self._standby_harness()
        h.devices.add(device("la-1", PushTokenKind.LIVE_ACTIVITY, activity_id="act-1"))
        h.devices.add(device("start-1", PushTokenKind.LIVE_ACTIVITY_START))

        await h.push(note("s-1", seq=1, delivery="silent", project_id=project))

        (update,) = h.apns.of_type("liveactivity")
        assert update.token == "la-1"
        assert update.payload["aps"]["event"] == "update"
        assert "slide" not in update.payload["aps"]["content-state"]
        assert [i["id"] for i in update.payload["aps"]["content-state"]["items"]] == ["s-1"]
        assert h.gateway._shows == {}  # No slide was put up.
        assert h.alerts() == []

    async def test_silent_sends_nothing_without_a_running_activity_with_the_show_on(self):
        h, project = await self._standby_harness()
        h.devices.add(device("start-1", PushTokenKind.LIVE_ACTIVITY_START))

        await h.push(note("s-1", seq=1, delivery="silent", project_id=project))
        h.clock.advance(60)
        await h.gateway.run_once()

        assert h.apns.sent == []
        assert h.gateway._shows == {}
