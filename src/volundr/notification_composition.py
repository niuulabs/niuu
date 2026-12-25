"""Composition of Forge notification delivery (sinks, the resolver and the dispatcher),
of the image worker that copies attached images and of the thumbnail worker that renders
attachment posters.

Kept out of ``main.py`` so the wiring can be built (and tested) from config alone.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from niuu.adapters.notifications.integrations import IntegrationSinkResolver
from niuu.adapters.workload_identity.key_file import load_or_create_secret
from niuu.domain.connection_adapters import ConnectionAdapters
from niuu.domain.guild_membership import GuildInstance
from niuu.domain.notifications import NotificationDraft
from niuu.ports.credentials import CredentialStorePort
from niuu.ports.integrations import IntegrationRepository
from niuu.utils import import_class, resolve_secret_kwargs
from volundr.adapters.outbound.notification_image_fetcher import (
    BrokerTargetLookup,
    HttpNotificationImageFetcher,
    SessionLookup,
)
from volundr.adapters.outbound.notification_sinks import (
    ConfiguredNotificationSinks,
    build_configured_sinks,
)
from volundr.adapters.outbound.pillow_notification_images import (
    PillowNotificationImageProcessor,
)
from volundr.adapters.outbound.postgres_notifications import (
    PostgresNotificationDeliveryRepository,
    PostgresNotificationThumbnailRepository,
)
from volundr.config import (
    NotificationImagesConfig,
    NotificationsConfig,
    NotificationThumbnailsConfig,
    Settings,
)
from volundr.domain.notification_ports import (
    AttachmentThumbnailRenderer,
    LegacyImageBackfillRepository,
    NotificationImageRepository,
    NotificationRepository,
    NotificationThumbnailScheduler,
)
from volundr.domain.notifications import ThumbnailOutcome, ThumbnailRendererUnavailableError
from volundr.domain.ports import DeviceTokenRepository, EventBroadcaster, NotificationChannel
from volundr.domain.presented_files import PresentedFileQuota, PresentedFileStore
from volundr.domain.services.notification_attachments import (
    NotificationAttachmentResolver,
    ReferencedDigests,
)
from volundr.domain.services.notification_dispatcher import (
    DispatcherSettings,
    NotificationDispatcher,
    NotificationRenderer,
    TeamDelivery,
)
from volundr.domain.services.notification_image_backfill import NotificationImageBackfill
from volundr.domain.services.notification_images import (
    ImageWorkerSettings,
    NotificationImageWorker,
)
from volundr.domain.services.notification_thumbnails import (
    NotificationThumbnailWorker,
    PinnedPath,
    ThumbnailWorkerSettings,
)
from volundr.domain.services.notifications import NotificationService
from volundr.domain.services.storage_watch import StorageWatch
from volundr.domain.standby_links import StandbyImageLinks
from volundr.domain.storage_watch import StorageWatchStateRepository

logger = logging.getLogger(__name__)

#: Who the storage watch's notices are from, as the feed and the phone show it.
STORAGE_WATCH_SENDER = "Forge"


def create_push_channel(settings: Settings) -> NotificationChannel:
    """Build the configured push channel (``push.adapter`` + kwargs)."""
    channel_cls = import_class(settings.push.adapter)
    kwargs = resolve_secret_kwargs(settings.push.kwargs, settings.push.secret_kwargs_env)
    channel = channel_cls(**kwargs)
    if not isinstance(channel, NotificationChannel):
        raise TypeError(f"{settings.push.adapter} is not a NotificationChannel")
    return channel


def dispatcher_settings(config: NotificationsConfig) -> DispatcherSettings:
    dispatcher = config.dispatcher
    return DispatcherSettings(
        poll_interval_seconds=dispatcher.poll_interval_seconds,
        batch_size=dispatcher.batch_size,
        lease_seconds=dispatcher.lease_seconds,
        send_timeout_seconds=dispatcher.send_timeout_seconds,
        max_concurrent_sends=dispatcher.max_concurrent_sends,
        max_attempts=dispatcher.max_attempts,
        backoff_base_seconds=dispatcher.backoff_base_seconds,
        backoff_max_seconds=dispatcher.backoff_max_seconds,
        backoff_jitter_ratio=dispatcher.backoff_jitter_ratio,
        default_rate_limit=dispatcher.default_rate_limit,
    )


def notification_renderer(config: NotificationsConfig, public_origin: str) -> NotificationRenderer:
    """Deep links use ``notifications.public_web_url``, else the host's public origin."""
    base = (config.public_web_url or public_origin).strip()
    host_label = config.host_label or (urlsplit(base).hostname or "")
    return NotificationRenderer(
        public_base_url=base,
        session_link_path=config.session_link_path,
        feed_link_path=config.feed_link_path,
        resident_link_path=config.resident_link_path,
        resident_session_link_path=config.resident_session_link_path,
        host_label=host_label,
    )


@dataclass
class NotificationDelivery:
    """The running delivery pipeline: the dispatcher and the sinks it owns."""

    dispatcher: NotificationDispatcher
    sinks: ConfiguredNotificationSinks

    async def start(self) -> None:
        await self.dispatcher.start()

    async def stop(self) -> None:
        try:
            await self.dispatcher.stop()
        finally:
            await self.sinks.close()


def create_notification_delivery(
    settings: Settings,
    pool: Any,
    *,
    public_origin: str,
    integration_repository: IntegrationRepository | None,
    credential_store: CredentialStorePort | None,
    device_repository: DeviceTokenRepository | None,
    push_channel: NotificationChannel | None,
    team: TeamDelivery | None = None,
    connection_adapters: ConnectionAdapters | None = None,
) -> NotificationDelivery | None:
    """Build the outbox dispatcher, or ``None`` when delivery is switched off.

    Delivery needs ``notifications.enabled`` and ``notifications.dispatcher.enabled``.
    Integration-backed rules also need the integration repository and the
    credential store; without them such rules settle as dead with a clear reason.
    """
    config = settings.notifications
    if not config.enabled or not config.dispatcher.enabled:
        logger.info(
            "Notification delivery disabled (notifications.enabled=%s, dispatcher.enabled=%s)",
            config.enabled,
            config.dispatcher.enabled,
        )
        return None
    dependencies: dict[str, Any] = {}
    if device_repository is not None:
        dependencies["device_repository"] = device_repository
    if push_channel is not None:
        dependencies["push_channel"] = push_channel
    resolver = None
    if integration_repository is not None and credential_store is not None:
        resolver = IntegrationSinkResolver(
            integration_repository,
            credential_store,
            sink_adapters=config.integration_sinks,
            adapters=connection_adapters,
        )
    sinks = ConfiguredNotificationSinks(
        build_configured_sinks(config.sinks, dependencies),
        integration_resolver=resolver,
    )
    dispatcher = NotificationDispatcher(
        PostgresNotificationDeliveryRepository(
            pool, max_error_chars=config.dispatcher.max_error_chars
        ),
        sinks,
        notification_renderer(config, public_origin),
        dispatcher_settings(config),
        team=team,
    )
    return NotificationDelivery(dispatcher=dispatcher, sinks=sinks)


def image_worker_settings(config: NotificationImagesConfig) -> ImageWorkerSettings:
    return ImageWorkerSettings(
        poll_interval_seconds=config.poll_interval_seconds,
        batch_size=config.batch_size,
        lease_seconds=config.lease_seconds,
        fetch_timeout_seconds=config.fetch_timeout_seconds,
        max_concurrent_fetches=config.max_concurrent_fetches,
    )


#: HMAC-SHA256 key size for the StandBy image links: the hash's own block of entropy.
STANDBY_LINK_KEY_BYTES = 32


def create_standby_image_links(config: NotificationImagesConfig) -> StandbyImageLinks | None:
    """The node's signed StandBy image links (LEX-3052 r1), or ``None`` when off
    (``notifications.images.standby_links``). The key file is created once (0600);
    one that cannot be created or trusted raises here, at startup."""
    if not config.standby_links:
        return None
    key = load_or_create_secret(config.standby_link_key_file, size_bytes=STANDBY_LINK_KEY_BYTES)
    return StandbyImageLinks(key, ttl_seconds=config.standby_link_ttl_seconds)


def create_notification_image_worker(
    settings: Settings,
    *,
    notifications: NotificationRepository,
    images: NotificationImageRepository,
    session_lookup: SessionLookup,
    broker_target: BrokerTargetLookup,
    broadcaster: EventBroadcaster | None,
    guild_instance: GuildInstance | None = None,
) -> NotificationImageWorker:
    """Build the worker that copies attached images (``notifications.images``).

    ``file_id`` images are read through the session's broker, routed like every
    other server-side broker call (the pod manager's ``broker_target``, else the
    chat endpoint through ``openshell_internal_gateway_url``).
    """
    config = settings.notifications.images
    return NotificationImageWorker(
        images,
        notifications,
        HttpNotificationImageFetcher(
            session_lookup=session_lookup,
            broker_target=broker_target,
            gateway_url=settings.openshell_internal_gateway_url,
            timeout_seconds=config.fetch_timeout_seconds,
            max_redirects=config.max_redirects,
            allow_private_networks=config.allow_private_networks,
        ),
        PillowNotificationImageProcessor(
            thumbnail_max_side=config.thumbnail_max_side,
            thumbnail_jpeg_quality=config.thumbnail_jpeg_quality,
            standby_max_side=config.standby_max_side,
            standby_max_bytes=config.standby_max_bytes,
        ),
        image_worker_settings(config),
        broadcaster=broadcaster,
        guild_instance=guild_instance,
        rich=settings.notifications.attachments.enabled,
    )


def create_notification_attachment_resolver(
    settings: Settings,
    *,
    store: PresentedFileStore | None,
    quota: PresentedFileQuota | None,
    session_lookup: SessionLookup,
    broker_target: BrokerTargetLookup,
    referenced: ReferencedDigests,
) -> NotificationAttachmentResolver | None:
    """The attachment resolver (``notifications.attachments``, LEX-3057).

    ``None`` when attachments are off, or when there is no durable presented-file
    store to keep them in (``presented_files.enabled=false``); a send that carries
    attachments is then refused with that remedy.
    """
    config = settings.notifications.attachments
    if not config.enabled:
        logger.info("Notification attachments disabled (notifications.attachments.enabled=false)")
        return None
    if store is None or quota is None:
        logger.warning(
            "Notification attachments are on but presented_files.enabled=false: sends "
            "that carry attachments will be refused until the presented-file store is on"
        )
        return None
    return NotificationAttachmentResolver(
        store,
        quota,
        HttpNotificationImageFetcher(
            session_lookup=session_lookup,
            broker_target=broker_target,
            gateway_url=settings.openshell_internal_gateway_url,
            timeout_seconds=config.fetch_timeout_seconds,
            max_redirects=config.max_redirects,
            allow_private_networks=config.allow_private_networks,
            setting_prefix="notifications.attachments",
        ),
        referenced=referenced,
        session_staging_bytes_per_hour=config.session_staging_bytes_per_hour,
        unreferenced_grace_seconds=config.unreferenced_grace_seconds,
        fetch_deadline_seconds=config.fetch_timeout_seconds,
    )


@dataclass
class NotificationThumbnails:
    """What ``notifications.attachments.thumbnails`` composes to (LEX-3062).

    ``repository`` serves stored thumbnails whenever attachments are on; ``worker``
    renders new ones, and is ``None`` when rendering is off, with ``disabled_reason``
    saying why (shown on ``/health``).
    """

    repository: PostgresNotificationThumbnailRepository
    worker: NotificationThumbnailWorker | None
    disabled_reason: str | None = None
    #: The operator turned rendering off (``enabled: false``): renders left pending
    #: are settled at start. A renderer that cannot run here is a local fault, not a
    #: decision, and settles nothing (another replica or a fixed restart renders them).
    opted_out: bool = False

    def health(self) -> dict[str, object]:
        if self.worker is not None:
            return self.worker.health()
        return {"enabled": False, "reason": self.disabled_reason}

    async def settle_left_pending(self) -> int:
        """When the operator turned rendering off, settle the renders left pending
        (and held by no worker) as ``none``, so none stays pending for ever."""
        if self.worker is not None or not self.opted_out:
            return 0
        settled = await self.repository.settle_all_pending(
            outcome=ThumbnailOutcome.NONE,
            error=f"thumbnails are off on this Forge: {self.disabled_reason}",
        )
        if settled:
            logger.info(
                "Settled %d attachment thumbnail(s) left pending as none: %s",
                settled,
                self.disabled_reason,
            )
        return settled


def create_thumbnail_renderer(config: NotificationThumbnailsConfig) -> AttachmentThumbnailRenderer:
    """The configured renderer (``adapter`` + ``kwargs``), given the fields that shape a
    thumbnail. Raises :class:`ThumbnailRendererUnavailableError` when it cannot run here."""
    renderer_class = import_class(config.adapter)
    renderer = renderer_class(
        timeout_seconds=config.render_timeout_seconds,
        startup_timeout_seconds=config.startup_timeout_seconds,
        max_edge=config.max_edge,
        max_bytes=config.max_bytes,
        viewport_width=config.viewport_width,
        viewport_height=config.viewport_height,
        jpeg_quality=config.jpeg_quality,
        min_jpeg_quality=config.min_jpeg_quality,
        jpeg_quality_step=config.jpeg_quality_step,
        **config.kwargs,
    )
    if not isinstance(renderer, AttachmentThumbnailRenderer):
        raise TypeError(f"{config.adapter} is not an AttachmentThumbnailRenderer")
    return renderer


def create_notification_thumbnail_worker(
    settings: Settings,
    pool: Any,
    *,
    notifications: NotificationRepository,
    pinned_path: PinnedPath | None,
    broadcaster: EventBroadcaster | None,
    guild_instance: GuildInstance | None = None,
) -> NotificationThumbnails | None:
    """The thumbnail repository and worker (``notifications.attachments.thumbnails``,
    LEX-3062).

    ``None`` when attachments are off or there is no presented-file store holding
    attachment bytes (``pinned_path`` is ``None``). With ``thumbnails.enabled`` off, or
    a renderer that cannot run on this host (its workspace cannot be created), the
    repository still serves the thumbnails rendered before and there is no worker:
    Forge starts, logs why at error, and ``/health`` says so.
    """
    attachments = settings.notifications.attachments
    config = attachments.thumbnails
    if not attachments.enabled or pinned_path is None:
        return None
    repository = PostgresNotificationThumbnailRepository(
        pool, max_error_chars=config.max_error_chars
    )
    if not config.enabled:
        reason = "notifications.attachments.thumbnails.enabled is false"
        logger.info(
            "Attachment thumbnails disabled (%s): new attachments get none; rendered ones "
            "stay served",
            reason,
        )
        return NotificationThumbnails(repository, None, reason, opted_out=True)
    try:
        renderer = create_thumbnail_renderer(config)
    except ThumbnailRendererUnavailableError as exc:
        logger.error(
            "Attachment thumbnails are off: %s. New attachments get none; rendered ones "
            "stay served",
            exc,
        )
        return NotificationThumbnails(repository, None, str(exc))
    worker = NotificationThumbnailWorker(
        repository,
        notifications,
        renderer,
        pinned_path,
        ThumbnailWorkerSettings(
            poll_interval_seconds=config.poll_interval_seconds,
            lease_seconds=config.lease_seconds,
            render_budget_seconds=config.startup_timeout_seconds + config.render_timeout_seconds,
            max_concurrent_renders=config.max_concurrent_renders,
            max_attempts=config.max_attempts,
        ),
        broadcaster=broadcaster,
        guild_instance=guild_instance,
    )
    return NotificationThumbnails(repository, worker)


def create_storage_watch(
    settings: Settings,
    pool: Any,
    *,
    store: PresentedFileStore | None,
    quota: PresentedFileQuota | None,
    notifications: NotificationService | None,
) -> StorageWatch | None:
    """The daily watch of the presented-file store (``notifications.storage_watch``,
    LEX-3065). ``None`` when it is off, or there is no store to watch
    (``presented_files.enabled=false``) or no notification feed to tell the owner in."""
    config = settings.notifications.storage_watch
    if not config.enabled:
        logger.info("Storage watch disabled (notifications.storage_watch.enabled=false)")
        return None
    if store is None or quota is None or notifications is None:
        return None

    async def send(draft: NotificationDraft, dedupe_key: str) -> bool:
        return await notifications.record_system_notice(
            owner_id=config.owner_id,
            tenant_id=config.tenant_id,
            draft=draft,
            dedupe_key=dedupe_key,
            sender_name=STORAGE_WATCH_SENDER,
            metadata={"system": "storage_watch"},
        )

    states = import_class(config.adapter)(pool=pool, **config.kwargs)
    if not isinstance(states, StorageWatchStateRepository):
        raise TypeError(
            f"notifications.storage_watch.adapter {config.adapter} is not a "
            "StorageWatchStateRepository"
        )
    return StorageWatch(
        store,
        quota,
        states,
        send,
        run_hour_utc=config.run_hour_utc,
        threshold_percent=config.threshold_percent,
        retry_seconds=config.retry_seconds,
    )


def create_image_backfill(
    settings: Settings,
    pool: Any,
    *,
    notifications: NotificationService | None,
    thumbnail_scheduler: NotificationThumbnailScheduler | None,
) -> NotificationImageBackfill | None:
    """The legacy image → attachment mapping
    (``notifications.attachments.image_backfill``, LEX-3065). ``None`` when it is off
    or attachments are not kept here (off, or no presented-file store)."""
    config = settings.notifications.attachments.image_backfill
    if not config.enabled:
        logger.info(
            "Legacy image backfill disabled (notifications.attachments.image_backfill.enabled)"
        )
        return None
    resolver = notifications.attachment_resolver if notifications is not None else None
    if resolver is None:
        return None
    images = import_class(config.adapter)(pool=pool, **config.kwargs)
    if not isinstance(images, LegacyImageBackfillRepository):
        raise TypeError(
            f"notifications.attachments.image_backfill.adapter {config.adapter} is not a "
            "LegacyImageBackfillRepository"
        )
    return NotificationImageBackfill(
        images,
        resolver,
        thumbnail_scheduler=thumbnail_scheduler,
        batch_size=config.batch_size,
        interval_seconds=config.interval_seconds,
        max_row_failures=config.max_row_failures,
    )
