"""Composition of the Guild push gateway from ``push.apns`` and ``push.gateway``.

Kept out of ``main.py`` so the wiring can be built (and tested) from config alone.
Everything the configuration asks for is checked here, at startup: an unreadable
signing key, a missing HTTP/2 library, an unreadable reader token, a reader auth
adapter that is not an HttpAuthPort or no Guild instance id raises with the
setting to fix. A gateway that is configured but cannot work never starts
half-working.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from niuu.adapters.outbound.http_auth import NoAuthHeaderAdapter, StaticBearerTokenAuthAdapter
from niuu.ports.http_auth import HttpAuthPort
from niuu.utils import import_class
from volundr.adapters.outbound.apns_client import (
    ApnsClient,
    ApnsConfigurationError,
    load_signing_key,
)
from volundr.adapters.outbound.http_guild_feed import HttpGuildFeed
from volundr.adapters.outbound.postgres_push_gateway import PostgresPushDeliveryRepository
from volundr.config import (
    ApnsConfig,
    PushGatewayConfig,
    PushNotificationConfig,
    PushStandbyConfig,
)
from volundr.domain.ports import DeviceTokenRepository, EventBroadcaster, PushTokenRegistry
from volundr.domain.push_ports import AgentDirectory
from volundr.domain.services.push_gateway import (
    AlertSettings,
    BackgroundSettings,
    CallSettings,
    LiveActivitySettings,
    PushGateway,
    PushGatewaySettings,
    StandbySettings,
    WidgetSettings,
)
from volundr.domain.standby import StandbyPolicy


def create_apns_client(config: ApnsConfig) -> ApnsClient:
    """Build the APNs client; raises when the key or the HTTP/2 stack is unusable."""
    private_key = load_signing_key(config.private_key_path)
    try:
        return ApnsClient(
            team_id=config.team_id,
            key_id=config.key_id,
            private_key=private_key,
            production_url=config.production_url,
            sandbox_url=config.sandbox_url,
            token_ttl_seconds=config.token_ttl_seconds,
            request_timeout_seconds=config.request_timeout_seconds,
        )
    except ImportError as exc:
        raise ApnsConfigurationError(
            "APNs needs HTTP/2 but the 'h2' package is not installed: install "
            "'httpx[http2]' (it is a dependency of this project) or disable push.gateway"
        ) from exc


def read_reader_token(path: str) -> str:
    """The bearer token the gateway reads the Guild with; empty when none is set."""
    if not path:
        return ""
    try:
        token = Path(path).expanduser().read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ValueError(
            f"push.gateway.reader_token_path {path} cannot be read ({type(exc).__name__}): "
            "fix the path or its permissions, or leave it empty for an AllowAll Guild"
        ) from None
    if not token:
        raise ValueError(f"push.gateway.reader_token_path {path} is empty")
    return token


def create_reader_auth(gateway: PushGatewayConfig) -> HttpAuthPort:
    """The credential the gateway reads the Guild with.

    ``reader_auth`` names an HttpAuthPort (on a cluster, the workload-identity
    exchange asking for ``forge:notifications:deliver``); ``reader_token_path`` a
    file with a bearer token; neither sends none (an AllowAll Guild).
    """
    if gateway.reader_auth:
        cls = import_class(str(gateway.reader_auth["adapter"]).strip())
        kwargs = gateway.reader_auth.get("kwargs") or {}
        if not isinstance(kwargs, dict):
            raise ValueError("push.gateway.reader_auth.kwargs must be a mapping")
        auth = cls(**kwargs)
        if not isinstance(auth, HttpAuthPort):
            raise ValueError(
                f"push.gateway.reader_auth.adapter {cls.__module__}.{cls.__qualname__} "
                "is not an HttpAuthPort"
            )
        return auth
    token = read_reader_token(gateway.reader_token_path.strip())
    return StaticBearerTokenAuthAdapter(token=token) if token else NoAuthHeaderAdapter()


def create_agent_directory(gateway: PushGatewayConfig) -> AgentDirectory | None:
    """The agent registry from its dynamic adapter config, or ``None`` when none is
    configured. ``push.gateway.agent_directory`` names the senders of alerts (LEX-3059)
    and titles StandBy slides; without it the show's own
    ``live_activity.standby.agent_directory`` (LEX-3052) serves both while the show is
    on. A registry that cannot be built raises here, at startup."""
    standby = gateway.live_activity.standby
    config, setting = gateway.agent_directory, "push.gateway.agent_directory"
    if not config and standby.enabled:
        config = standby.agent_directory
        setting = "push.gateway.live_activity.standby.agent_directory"
    if not config:
        return None
    path = str(config["adapter"]).strip()
    adapter = import_class(path)
    if not (isinstance(adapter, type) and issubclass(adapter, AgentDirectory)):
        raise ValueError(f"{setting}.adapter {path} is not an AgentDirectory")
    return adapter(**{key: value for key, value in config.items() if key != "adapter"})


def standby_settings(standby: PushStandbyConfig) -> StandbySettings:
    """``push.gateway.live_activity.standby`` as the gateway's settings (LEX-3052)."""
    return StandbySettings(
        enabled=standby.enabled,
        policy=StandbyPolicy(
            projects=frozenset(project.strip() for project in standby.projects if project.strip()),
            kinds=frozenset(kind.value for kind in standby.kinds),
            sources=frozenset(source.value for source in standby.sources),
            exclude_words=frozenset(word.strip().lower() for word in standby.exclude_words),
            exclude_session_patterns=tuple(standby.exclude_session_patterns),
            exclude_agents=frozenset(agent.strip().lower() for agent in standby.exclude_agents),
        ),
        discreet=standby.discreet,
        images=standby.images,
        dwell_seconds=standby.dwell_seconds,
        cycle_slides=standby.cycle_slides,
        priority=standby.priority,
        heartbeat_seconds=standby.heartbeat_seconds,
        stale_seconds=standby.stale_seconds,
        resume_title=standby.resume_title,
        thumbnail_link_margin_seconds=standby.thumbnail_link_margin_seconds,
    )


def push_gateway_settings(push: PushNotificationConfig, *, instance_id: str) -> PushGatewaySettings:
    gateway: PushGatewayConfig = push.gateway
    alerts, live, widgets = gateway.alerts, gateway.live_activity, gateway.widgets
    background, calls = gateway.background, gateway.calls
    return PushGatewaySettings(
        bundle_id=push.apns.bundle_id,
        instance_id=instance_id,
        poll_interval_seconds=gateway.poll_interval_seconds,
        stream_enabled=gateway.stream_enabled,
        stream_retry_seconds=gateway.stream_retry_seconds,
        page_size=gateway.page_size,
        feed_page_size=gateway.feed_page_size,
        catch_up_items=gateway.catch_up_items,
        discovery_interval_seconds=gateway.discovery_interval_seconds,
        node_retry_seconds=gateway.node_retry_seconds,
        feedless_recheck_seconds=gateway.feedless_recheck_seconds,
        retention_seconds=gateway.retention_seconds,
        public_api_url=gateway.public_api_url.strip(),
        origin_label=gateway.origin_label.strip(),
        alerts=AlertSettings(
            enabled=alerts.enabled,
            kinds=frozenset(kind.value for kind in alerts.kinds),
            min_severity=alerts.min_severity,
            sources=frozenset(source.value for source in alerts.sources),
            attention_kinds=frozenset(kind.value for kind in alerts.attention_kinds),
            low_priority_kinds=frozenset(kind.value for kind in alerts.low_priority_kinds),
            body_chars=alerts.body_chars,
            expiration_seconds=alerts.expiration_seconds,
            max_age_seconds=alerts.max_age_seconds,
            rate_limit=alerts.rate_limit,
            quiet_hours=alerts.quiet_hours,
            category=alerts.category,
            sound=alerts.sound,
            deep_link_base=alerts.deep_link_base,
            session_subtitle=alerts.session_subtitle,
            artifact_category=alerts.artifact_category,
            artifact_deep_link_base=alerts.artifact_deep_link_base,
            passive_document_kinds=frozenset(kind.value for kind in alerts.passive_document_kinds),
            ticket_prefixes=tuple(prefix.strip() for prefix in alerts.ticket_prefixes),
            rate_passive_weight=alerts.rate_passive_weight,
            stream_cap=alerts.stream_cap,
            speak_hold_seconds=alerts.speak_hold_seconds,
            batch_size=alerts.batch_size,
            lease_seconds=alerts.lease_seconds,
            max_attempts=alerts.max_attempts,
            backoff_base_seconds=alerts.backoff_base_seconds,
            backoff_max_seconds=alerts.backoff_max_seconds,
        ),
        live_activity=LiveActivitySettings(
            enabled=live.enabled,
            priority=live.priority,
            stale_seconds=live.stale_seconds,
            start_enabled=live.start.enabled,
            start_min_interval_seconds=live.start.min_interval_seconds,
            relevance_score=live.relevance_score,
            standby=standby_settings(live.standby),
        ),
        widgets=WidgetSettings(
            enabled=widgets.enabled,
            priority=widgets.priority,
            min_interval_seconds=widgets.min_interval_seconds,
        ),
        background=BackgroundSettings(
            enabled=background.enabled,
            priority=background.priority,
            min_interval_seconds=background.min_interval_seconds,
            questions=background.questions,
        ),
        calls=CallSettings(
            enabled=calls.enabled,
            ring_seconds=calls.ring_seconds,
        ),
    )


def create_push_gateway(
    push: PushNotificationConfig,
    pool: Any,
    device_repository: DeviceTokenRepository,
    *,
    instance_id: str,
    local_events: EventBroadcaster | None = None,
) -> PushGateway | None:
    """Build the push gateway, or ``None`` when ``push.gateway`` is switched off.

    ``instance_id`` is this node's id in the Guild registry (``guild.instance_id``).
    ``local_events`` is this node's own event broadcaster: its notifications then
    wake the gateway at once, without a connection to the Guild.
    """
    if not push.enabled or not push.gateway.enabled:
        return None
    if not isinstance(device_repository, PushTokenRegistry):
        raise ValueError(
            "push.gateway.enabled needs a device registry with every token kind and the "
            f"push throttles; {type(device_repository).__name__} is not one"
        )
    if not instance_id:
        raise ValueError(
            "push.gateway.enabled needs guild.instance_id: the Guild registry entry that "
            "marks this node as the push gateway (config.push_gateway: true)"
        )
    gateway = push.gateway
    # LEX-3052/3059: a registry that cannot be built raises here, at startup.
    agents = create_agent_directory(gateway)
    return PushGateway(
        HttpGuildFeed(
            guild_url=gateway.guild_url.strip(),
            timeout_seconds=gateway.request_timeout_seconds,
            auth=create_reader_auth(gateway),
        ),
        device_repository,
        PostgresPushDeliveryRepository(pool, max_detail_chars=gateway.max_detail_chars),
        create_apns_client(push.apns),
        push_gateway_settings(push, instance_id=instance_id),
        local_events=local_events,
        agents=agents,
    )
