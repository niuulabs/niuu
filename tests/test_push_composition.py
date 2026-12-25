"""``push.apns`` / ``push.gateway`` configuration and the gateway built from it."""

from __future__ import annotations

import builtins
import json

import pytest
from pydantic import ValidationError

from niuu.adapters.outbound.http_auth import (
    NoAuthHeaderAdapter,
    WorkloadIdentityBearerTokenAuthAdapter,
)
from niuu.domain.notifications import NotificationKind, NotificationSeverity, NotificationSource
from tests.helpers.apns_keys import generate_rsa_pem, write_p8
from tests.support.push_fakes import Clock, FakeDeviceRepository, guild_notification
from volundr.adapters.outbound.apns_client import ApnsClient, ApnsConfigurationError
from volundr.adapters.outbound.http_guild_feed import HttpGuildFeed
from volundr.adapters.outbound.json_agent_directory import JsonAgentDirectory
from volundr.adapters.outbound.postgres_push_gateway import PostgresPushDeliveryRepository
from volundr.config import (
    ApnsConfig,
    PushAlertsConfig,
    PushGatewayConfig,
    PushLiveActivityConfig,
    PushNotificationConfig,
    PushStandbyConfig,
    Settings,
)
from volundr.domain.push_ports import AgentDirectory
from volundr.domain.services.push_gateway import PushGateway
from volundr.domain.standby import AgentIdentity
from volundr.push_composition import (
    create_agent_directory,
    create_apns_client,
    create_push_gateway,
    create_reader_auth,
    push_gateway_settings,
    read_reader_token,
    standby_settings,
)

LOGGING = "volundr.adapters.outbound.push_channels.LoggingNotificationChannel"
INSTANCE = "inst-thor"
WORKLOAD_AUTH = "niuu.adapters.outbound.http_auth.WorkloadIdentityBearerTokenAuthAdapter"


def push_config(key_path, **gateway) -> dict:
    return {
        "enabled": True,
        "apns": {
            "team_id": "828357L924",
            "key_id": "SSU64X5VGZ",
            "bundle_id": "com.xteo.lexi.chat",
            "private_key_path": str(key_path),
        },
        "gateway": {"enabled": True, "guild_url": "http://127.0.0.1:8080", **gateway},
    }


class TestDefaults:
    def test_push_is_off_and_the_gateway_is_off(self):
        push = Settings().push
        assert push.enabled is False and push.gateway.enabled is False
        assert push.adapter == LOGGING
        assert (
            create_push_gateway(push, object(), FakeDeviceRepository(Clock()), instance_id=INSTANCE)
            is None
        )

    def test_gateway_defaults(self):
        gateway = PushGatewayConfig()
        assert gateway.poll_interval_seconds == 5.0 and gateway.stream_enabled is False
        assert gateway.request_timeout_seconds == 5.0 and gateway.node_retry_seconds == 30.0
        assert gateway.alerts.kinds == [
            NotificationKind.MILESTONE,
            NotificationKind.DECISION,
            NotificationKind.ATTENTION,
            NotificationKind.ERROR,
        ]
        assert gateway.alerts.attention_kinds == [
            NotificationKind.ATTENTION,
            NotificationKind.DECISION,
            NotificationKind.ERROR,
        ]
        assert gateway.alerts.min_severity is NotificationSeverity.INFO
        assert gateway.alerts.rate_limit.max_count == 30
        assert gateway.alerts.rate_limit.window_seconds == 3600
        assert gateway.alerts.quiet_hours is None
        # LEX-3067 (design §8): passive at ½, 1 sounding alert per stream per 30 min,
        # a 20 s speak hold.
        assert gateway.alerts.rate_passive_weight == 0.5
        assert (gateway.alerts.stream_cap.max_count, gateway.alerts.stream_cap.window_seconds) == (
            1,
            1800,
        )
        assert gateway.alerts.speak_hold_seconds == 20.0
        assert gateway.alerts.category == "FORGE_ACTIVITY"
        assert gateway.alerts.deep_link_base == "lexichat://activity"
        assert gateway.live_activity.stale_seconds == 28800
        assert gateway.live_activity.priority == 10
        assert gateway.live_activity.start.enabled is False
        assert gateway.live_activity.start.min_interval_seconds == 3600.0
        assert gateway.widgets.min_interval_seconds == 120.0
        assert gateway.widgets.priority == 10
        assert gateway.background.enabled is True
        assert gateway.background.min_interval_seconds == 900.0
        assert gateway.background.priority == 5

    def test_apns_hosts(self):
        apns = ApnsConfig()
        assert apns.production_url == "https://api.push.apple.com"
        assert apns.sandbox_url == "https://api.sandbox.push.apple.com"
        assert apns.token_ttl_seconds == 3000


class TestValidation:
    def test_gateway_needs_the_guild_url(self):
        with pytest.raises(ValidationError, match="needs push.gateway.guild_url"):
            PushGatewayConfig(enabled=True)

    def test_gateway_needs_push_enabled(self, tmp_path):
        config = push_config(write_p8(tmp_path))
        config["enabled"] = False
        with pytest.raises(ValidationError, match="needs push.enabled: true"):
            PushNotificationConfig(**config)

    @pytest.mark.parametrize("field", ["team_id", "key_id", "bundle_id", "private_key_path"])
    def test_gateway_needs_every_apns_setting(self, tmp_path, field):
        config = push_config(write_p8(tmp_path))
        config["apns"][field] = " "
        with pytest.raises(ValidationError, match=f"push.apns.{field}"):
            PushNotificationConfig(**config)

    @pytest.mark.parametrize(
        "extra",
        [
            {"adapter": "volundr.adapters.outbound.push_channels.ApnsNotificationChannel"},
            {"kwargs": {"team_id": "X"}},
            {"secret_kwargs_env": {"private_key": "APNS_PRIVATE_KEY"}},
        ],
    )
    def test_the_gateway_replaces_the_per_node_channel(self, tmp_path, extra):
        with pytest.raises(ValidationError, match="which the gateway replaces"):
            PushNotificationConfig(**push_config(write_p8(tmp_path)), **extra)

    def test_the_speak_hold_must_end_before_the_stale_cut_off(self):
        with pytest.raises(ValueError, match="speak_hold_seconds must be below max_age_seconds"):
            PushAlertsConfig(speak_hold_seconds=900, max_age_seconds=900)
        assert PushAlertsConfig(stream_cap=None, speak_hold_seconds=0).stream_cap is None

    @pytest.mark.parametrize(("max_age", "hold"), [(39, 19.5), (20, 10.0), (5, 2.5)])
    def test_an_unset_hold_fits_any_max_age(self, max_age, hold):
        # LEX-3067 r2 (L6): a config written before the knob still starts.
        assert PushAlertsConfig(max_age_seconds=max_age).speak_hold_seconds == hold
        loaded = PushAlertsConfig.model_validate({"max_age_seconds": max_age})
        assert loaded.speak_hold_seconds == hold

    def test_a_hold_set_explicitly_is_still_checked(self):
        with pytest.raises(ValueError, match="speak_hold_seconds must be below max_age_seconds"):
            PushAlertsConfig.model_validate({"max_age_seconds": 10, "speak_hold_seconds": 20})
        assert PushAlertsConfig(max_age_seconds=10, speak_hold_seconds=0).speak_hold_seconds == 0

    def test_backoff_order(self):
        with pytest.raises(ValidationError, match="backoff_base_seconds must not exceed"):
            PushAlertsConfig(backoff_base_seconds=700)

    @pytest.mark.parametrize("ttl", [60, 3600])
    def test_token_ttl_stays_inside_apples_window(self, ttl):
        with pytest.raises(ValidationError):
            ApnsConfig(token_ttl_seconds=ttl)

    def test_unknown_kind_is_rejected(self):
        with pytest.raises(ValidationError):
            PushAlertsConfig(kinds=["milestone", "applause"])

    def test_settings_load_the_operator_block(self, tmp_path):
        settings = Settings(
            push=push_config(
                write_p8(tmp_path),
                public_api_url="http://thor.tail737f2a.ts.net:8080",
                origin_label="Thor",
                alerts={
                    "quiet_hours": {"start": "23:00", "end": "07:00", "timezone": "Europe/Paris"},
                    "rate_limit": None,
                },
                live_activity={"start": {"enabled": True}},
            )
        )
        gateway = settings.push.gateway
        assert gateway.alerts.quiet_hours.timezone == "Europe/Paris"
        assert gateway.alerts.rate_limit is None
        assert gateway.live_activity.start.enabled is True


class TestComposition:
    async def test_builds_the_gateway_from_config(self, tmp_path):
        push = PushNotificationConfig(
            **push_config(
                write_p8(tmp_path),
                public_api_url=" http://thor.tail737f2a.ts.net:8080 ",
                origin_label=" Thor ",
            )
        )
        gateway = create_push_gateway(
            push, object(), FakeDeviceRepository(Clock()), instance_id=INSTANCE
        )

        assert isinstance(gateway, PushGateway)
        assert isinstance(gateway._feed, HttpGuildFeed)
        assert gateway._feed._feed_url == "http://127.0.0.1:8080/api/v1/forge/notifications"
        assert gateway._feed._headers() == {}
        assert isinstance(gateway._apns, ApnsClient)
        assert isinstance(gateway._deliveries, PostgresPushDeliveryRepository)
        settings = gateway._settings
        assert settings.bundle_id == "com.xteo.lexi.chat"
        assert settings.public_api_url == "http://thor.tail737f2a.ts.net:8080"
        assert settings.origin_label == "Thor"
        await gateway.stop()

    def test_settings_mapping(self, tmp_path):
        push = PushNotificationConfig(
            **push_config(
                write_p8(tmp_path),
                alerts={
                    "kinds": ["error"],
                    "sources": ["agent"],
                    "low_priority_kinds": ["info"],
                    "attention_kinds": ["error"],
                },
                live_activity={
                    "priority": 5,
                    "start": {"enabled": True, "min_interval_seconds": 60},
                },
                widgets={"enabled": False, "min_interval_seconds": 600, "priority": 10},
                background={"enabled": False, "min_interval_seconds": 1800},
                calls={"ring_seconds": 30},
            )
        )

        settings = push_gateway_settings(push, instance_id=INSTANCE)

        assert settings.alerts.kinds == frozenset({"error"})
        assert settings.alerts.sources == frozenset({"agent"})
        assert settings.alerts.low_priority_kinds == frozenset({"info"})
        assert settings.alerts.attention_kinds == frozenset({"error"})
        assert settings.alerts.rate_limit.max_count == 30
        assert settings.alerts.rate_passive_weight == 0.5
        assert settings.alerts.stream_cap.max_count == 1
        assert settings.alerts.speak_hold_seconds == 20.0
        assert settings.live_activity.priority == 5
        assert settings.live_activity.start_enabled is True
        assert settings.live_activity.start_min_interval_seconds == 60
        assert (settings.widgets.enabled, settings.widgets.min_interval_seconds) == (False, 600)
        assert settings.widgets.priority == 10
        assert (settings.background.enabled, settings.background.min_interval_seconds) == (
            False,
            1800,
        )
        assert settings.background.priority == 5
        assert settings.calls.enabled is True
        assert settings.calls.ring_seconds == 30
        assert settings.poll_interval_seconds == 5.0 and settings.page_size == 50
        assert settings.stream_enabled is False
        assert settings.node_retry_seconds == 30.0

    def test_a_missing_key_file_stops_the_start(self, tmp_path):
        push = PushNotificationConfig(**push_config(tmp_path / "AuthKey_MISSING.p8"))
        with pytest.raises(ApnsConfigurationError, match="cannot be read"):
            create_push_gateway(push, object(), FakeDeviceRepository(Clock()), instance_id=INSTANCE)

    def test_a_wrong_key_stops_the_start(self, tmp_path):
        path = tmp_path / "key.p8"
        path.write_text(generate_rsa_pem())
        push = PushNotificationConfig(**push_config(path))
        with pytest.raises(ApnsConfigurationError, match="not an EC P-256 key"):
            create_push_gateway(push, object(), FakeDeviceRepository(Clock()), instance_id=INSTANCE)

    def test_missing_http2_support_stops_the_start(self, tmp_path, monkeypatch):
        real_import = builtins.__import__

        def no_h2(name, *args, **kwargs):
            if name == "h2" or name.startswith("h2."):
                raise ImportError("No module named 'h2'")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", no_h2)
        config = ApnsConfig(**push_config(write_p8(tmp_path))["apns"])

        with pytest.raises(ApnsConfigurationError, match="the 'h2' package is not installed"):
            create_apns_client(config)

    async def test_the_real_client_speaks_http2(self, tmp_path):
        client = create_apns_client(ApnsConfig(**push_config(write_p8(tmp_path))["apns"]))
        assert isinstance(client, ApnsClient)
        await client.close()

    def test_a_bad_guild_url_stops_the_start(self, tmp_path):
        push = PushNotificationConfig(**push_config(write_p8(tmp_path), guild_url="guild:8080"))
        with pytest.raises(ValueError, match="http or https"):
            create_push_gateway(push, object(), FakeDeviceRepository(Clock()), instance_id=INSTANCE)


class TestReaderToken:
    def test_no_path_means_no_credential(self):
        assert read_reader_token("") == ""

    def test_reads_and_strips_the_token(self, tmp_path):
        path = tmp_path / "reader-token"
        path.write_text("pat-abc123\n")
        assert read_reader_token(str(path)) == "pat-abc123"

    def test_a_missing_file_names_the_setting(self, tmp_path):
        with pytest.raises(ValueError, match="push.gateway.reader_token_path .* cannot be read"):
            read_reader_token(str(tmp_path / "nope"))

    def test_an_empty_file_is_refused(self, tmp_path):
        path = tmp_path / "reader-token"
        path.write_text("  \n")
        with pytest.raises(ValueError, match="is empty"):
            read_reader_token(str(path))

    async def test_the_gateway_reads_the_guild_with_it(self, tmp_path):
        token = tmp_path / "reader-token"
        token.write_text("pat-abc123")
        push = PushNotificationConfig(
            **push_config(write_p8(tmp_path), reader_token_path=str(token))
        )
        gateway = create_push_gateway(
            push, object(), FakeDeviceRepository(Clock()), instance_id=INSTANCE
        )
        assert gateway._feed._headers() == {"Authorization": "Bearer pat-abc123"}
        await gateway.stop()


class TestReaderAuth:
    """On an authenticated Guild the gateway reads with the delivery credential."""

    async def test_the_named_auth_adapter_reads_the_guild(self, tmp_path):
        push = PushNotificationConfig(
            **push_config(
                write_p8(tmp_path),
                reader_auth={
                    "adapter": WORKLOAD_AUTH,
                    "kwargs": {
                        "exchange_url": "https://guild.example/api/v1/tokens/workload/exchange",
                        "token_file": str(tmp_path / "proof"),
                        "audiences": ["volundr-api"],
                        "scopes": ["forge:notifications:deliver"],
                    },
                },
            )
        )

        auth = create_reader_auth(push.gateway)

        assert isinstance(auth, WorkloadIdentityBearerTokenAuthAdapter)
        assert auth._scopes == ["forge:notifications:deliver"]

    def test_no_credential_for_an_allow_all_guild(self, tmp_path):
        push = PushNotificationConfig(**push_config(write_p8(tmp_path)))
        assert isinstance(create_reader_auth(push.gateway), NoAuthHeaderAdapter)

    def test_reader_auth_and_a_token_file_are_one_too_many(self, tmp_path):
        with pytest.raises(ValidationError, match="keep one"):
            PushGatewayConfig(
                enabled=True,
                guild_url="http://g",
                reader_token_path="/tmp/token",
                reader_auth={"adapter": WORKLOAD_AUTH},
            )

    @pytest.mark.parametrize(
        ("reader_auth", "message"),
        [
            ({"kwargs": {}}, "needs an adapter"),
            ({"adapter": WORKLOAD_AUTH, "scopes": []}, "adapter and kwargs only"),
        ],
    )
    def test_a_malformed_reader_auth_is_refused(self, reader_auth, message):
        with pytest.raises(ValidationError, match=message):
            PushGatewayConfig(enabled=True, guild_url="http://g", reader_auth=reader_auth)

    def test_an_adapter_that_is_not_an_http_auth_port_stops_the_start(self, tmp_path):
        push = PushNotificationConfig(
            **push_config(write_p8(tmp_path), reader_auth={"adapter": "collections.OrderedDict"})
        )
        with pytest.raises(ValueError, match="is not an HttpAuthPort"):
            create_reader_auth(push.gateway)

    def test_the_gateway_needs_this_nodes_instance_id(self, tmp_path):
        push = PushNotificationConfig(**push_config(write_p8(tmp_path)))
        with pytest.raises(ValueError, match="guild.instance_id"):
            create_push_gateway(push, object(), FakeDeviceRepository(Clock()), instance_id="")

    def test_a_registry_without_every_kind_stops_the_start(self, tmp_path):
        push = PushNotificationConfig(**push_config(write_p8(tmp_path)))
        with pytest.raises(ValueError, match="every token kind"):
            create_push_gateway(push, object(), object(), instance_id=INSTANCE)  # type: ignore[arg-type]


JSON_ADAPTER = "volundr.adapters.outbound.json_agent_directory.JsonAgentDirectory"


class TestStandby:
    """LEX-3052: ``push.gateway.live_activity.standby``."""

    def test_off_by_default_with_an_empty_allowlist(self):
        standby = PushGatewayConfig().live_activity.standby
        assert standby.enabled is False and standby.projects == []
        assert standby.discreet is False and standby.images is True
        assert standby.dwell_seconds == 30.0 and standby.cycle_slides == 12
        assert standby.priority == 5 and standby.heartbeat_seconds == 600.0
        assert standby.stale_seconds == 1200
        assert standby.sources == [NotificationSource.AGENT]
        assert set(standby.kinds) == set(NotificationKind)
        assert standby.exclude_words == [
            "private",
            "personal",
            "health",
            "family",
            "voice",
            "call",
        ]
        assert standby.exclude_session_patterns == ["*voice-runner*", "*voice-call*"]
        assert standby.agent_directory == {}

    def test_settings_mapping(self, tmp_path):
        push = PushNotificationConfig(
            **push_config(
                write_p8(tmp_path),
                public_api_url="http://thor:8080",
                live_activity={
                    "standby": {
                        "enabled": True,
                        "projects": [" p-1 ", ""],
                        "exclude_words": ["Private"],
                        "exclude_agents": [" Mail "],
                        "discreet": True,
                        "dwell_seconds": 20,
                    }
                },
            )
        )
        standby = push_gateway_settings(push, instance_id=INSTANCE).live_activity.standby
        assert standby.enabled and standby.discreet and standby.dwell_seconds == 20
        assert standby.policy.projects == frozenset({"p-1"})
        assert standby.policy.exclude_words == frozenset({"private"})
        assert standby.policy.exclude_agents == frozenset({"mail"})
        assert standby.policy.sources == frozenset({"agent"})

    def test_images_need_alerts_and_the_public_origin(self, tmp_path):
        for gateway in (
            {"live_activity": {"standby": {"enabled": True}}},
            {
                "public_api_url": "http://thor:8080",
                "alerts": {"enabled": False},
                "live_activity": {"standby": {"enabled": True}},
            },
        ):
            with pytest.raises(ValidationError, match="standby.images needs"):
                PushNotificationConfig(**push_config(write_p8(tmp_path), **gateway))
        for standby in ({"enabled": True, "images": False}, {"enabled": True, "discreet": True}):
            PushNotificationConfig(
                **push_config(write_p8(tmp_path), live_activity={"standby": standby})
            )

    def test_the_show_needs_the_live_activity(self, tmp_path):
        with pytest.raises(ValidationError, match="needs push.gateway.live_activity.enabled"):
            PushNotificationConfig(
                **push_config(
                    write_p8(tmp_path),
                    live_activity={"enabled": False, "standby": {"enabled": True, "images": False}},
                )
            )

    def test_empty_exclude_words_are_refused(self):
        with pytest.raises(ValidationError, match="empty words"):
            PushStandbyConfig(exclude_words=["private", " "])

    async def test_the_agent_registry_is_read_at_startup(self, tmp_path):
        registry = tmp_path / "agents.json"
        registry.write_text(
            json.dumps({"agents": [{"handle": "steve", "displayName": "Steve", "session": "lc"}]})
        )
        push = PushNotificationConfig(
            **push_config(
                write_p8(tmp_path),
                live_activity={
                    "standby": {
                        "enabled": True,
                        "images": False,
                        "agent_directory": {"adapter": JSON_ADAPTER, "path": str(registry)},
                    }
                },
            )
        )
        gateway = create_push_gateway(
            push, object(), FakeDeviceRepository(Clock()), instance_id=INSTANCE
        )
        assert isinstance(gateway._agents, JsonAgentDirectory)
        assert gateway._agents.lookup("lc").display_name == "Steve"
        await gateway.stop()

    async def test_no_registry_without_a_path_or_with_the_show_off(self, tmp_path):
        push = PushNotificationConfig(
            **push_config(
                write_p8(tmp_path),
                live_activity={
                    "standby": {
                        "enabled": False,
                        "agent_directory": {"adapter": JSON_ADAPTER, "path": "/nope.json"},
                    }
                },
            )
        )
        gateway = create_push_gateway(
            push, object(), FakeDeviceRepository(Clock()), instance_id=INSTANCE
        )
        assert gateway._agents is None
        await gateway.stop()

    def test_an_unreadable_registry_is_fatal(self, tmp_path):
        push = PushNotificationConfig(
            **push_config(
                write_p8(tmp_path),
                live_activity={
                    "standby": {
                        "enabled": True,
                        "images": False,
                        "agent_directory": {
                            "adapter": JSON_ADAPTER,
                            "path": str(tmp_path / "missing.json"),
                        },
                    }
                },
            )
        )
        with pytest.raises(ValueError, match="agent registry .* cannot be read"):
            create_push_gateway(push, object(), FakeDeviceRepository(Clock()), instance_id=INSTANCE)


class TestStandbyReviewRound1:
    """LEX-3052 r1: the registry is a dynamic adapter, and the guard rails hold."""

    def test_the_registry_adapter_is_any_agent_directory_class(self, tmp_path):
        push = PushNotificationConfig(
            **push_config(
                write_p8(tmp_path),
                live_activity={
                    "standby": {
                        "enabled": True,
                        "images": False,
                        "agent_directory": {
                            "adapter": "tests.test_push_composition.StaticAgents",
                            "names": {"lc": "Steve"},
                        },
                    }
                },
            )
        )
        agents = create_agent_directory(push.gateway)
        assert isinstance(agents, StaticAgents)
        assert agents.lookup("lc").display_name == "Steve"

    def test_an_adapter_that_is_no_agent_directory_is_refused(self):
        standby = PushStandbyConfig(
            enabled=True, images=False, agent_directory={"adapter": "pathlib.Path"}
        )
        gateway = PushGatewayConfig(live_activity=PushLiveActivityConfig(standby=standby))
        with pytest.raises(ValueError, match="standby.agent_directory.adapter .* is not an"):
            create_agent_directory(gateway)

    def test_a_registry_without_an_adapter_is_refused(self):
        with pytest.raises(ValidationError, match="needs 'adapter'"):
            PushStandbyConfig(agent_directory={"path": "/x.json"})

    @pytest.mark.parametrize(
        ("values", "message"),
        [
            ({"dwell_seconds": 9}, "greater than or equal to 10"),
            ({"priority": 10}, "Input should be 1 or 5"),
            ({"heartbeat_seconds": 1200, "stale_seconds": 1200}, "shorter than"),
        ],
    )
    def test_the_guard_rails_refuse_a_bad_config(self, values, message):
        with pytest.raises(ValidationError, match=message):
            PushStandbyConfig(**values)

    def test_voice_and_call_sessions_never_show_by_default(self):
        policy = standby_settings(PushStandbyConfig(enabled=True, projects=["p"])).policy
        for name in ("grok-voice-test", "call-notes", "Voice-Memo"):
            notification = guild_notification(
                "n", session_name=name, session_id="s", project_id="p"
            )
            assert policy.hidden_reason(notification, None) is not None, name
        notification = guild_notification(
            "n", session_name="recall-index", session_id="s", project_id="p"
        )
        assert policy.hidden_reason(notification, None) is None


class StaticAgents(AgentDirectory):
    """Another AgentDirectory, built from config kwargs alone."""

    def __init__(self, names: dict[str, str]) -> None:
        self._agents = {
            session: AgentIdentity(agent_id=name.lower(), display_name=name, session=session)
            for session, name in names.items()
        }

    def agents(self, session_name: str) -> tuple[AgentIdentity, ...]:
        agent = self._agents.get(session_name)
        return (agent,) if agent else ()

    def health(self) -> dict[str, object]:
        return {}


class TestStandbyReviewRound2:
    """LEX-3052 r2 item 9: the link margin is configured and leaves the link a window."""

    def test_the_margin_reaches_the_gateway(self, tmp_path):
        push = PushNotificationConfig(
            **push_config(
                write_p8(tmp_path),
                live_activity={
                    "standby": {
                        "enabled": True,
                        "images": False,
                        "thumbnail_link_margin_seconds": 180,
                    }
                },
            )
        )
        standby = push_gateway_settings(push, instance_id=INSTANCE).live_activity.standby
        assert standby.thumbnail_link_margin_seconds == 180

    @pytest.mark.parametrize("margin", [10, 300])
    def test_a_margin_out_of_its_window_is_refused(self, margin):
        with pytest.raises(ValidationError, match="thumbnail_link_margin_seconds"):
            PushStandbyConfig(thumbnail_link_margin_seconds=margin)

    def test_a_link_shorter_than_the_margin_window_is_refused(self):
        from volundr.config import NotificationImagesConfig

        with pytest.raises(ValidationError, match="standby_link_ttl_seconds"):
            NotificationImagesConfig(standby_link_ttl_seconds=120)
