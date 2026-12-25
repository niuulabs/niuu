"""Ting — saga coordinator FastAPI application."""

from __future__ import annotations

import inspect
import logging
import sys
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from fastapi import Depends, FastAPI, Request, Response
from starlette.responses import JSONResponse

from identity.ports import AuthorizationDeniedError, AuthorizationEvaluationError
from niuu.adapters.http_integrations import HTTPIntegrationRepository
from niuu.adapters.notifications.integrations import NotificationChannelFactory
from niuu.adapters.pat_revocation_middleware import PATRevocationMiddleware
from niuu.adapters.postgres_integration_usage import PostgresIntegrationUsageLog
from niuu.adapters.postgres_integrations import PostgresIntegrationRepository
from niuu.cap_telemetry import health_counts
from niuu.cors import apply_cors_middleware
from niuu.domain.connection_adapters import ConnectionAdapters
from niuu.domain.models import Principal
from niuu.mesh.attestation import MeshSigner
from niuu.mesh.platform_events import SigningBus
from niuu.mesh.platform_identity import (
    platform_event_verifier,
    start_platform_signer,
    verifier_for,
)
from niuu.observability import enable_trace_log_correlation
from niuu.ports.delivery import EvidenceAuthenticator
from niuu.ports.integrations import IntegrationRepository, IntegrationUsageLog
from niuu.ports.workload_identity import WorkloadTokenIssuer
from niuu.review_widgets import load_review_widgets
from niuu.service_runtime import (
    _get_auth_mode,
    _validate_identity_adapter_class,
    create_authorization_adapter,
    create_workload_identity_service,
)
from niuu.utils import import_class, resolve_secret_kwargs
from personas.adapters.loader import FilesystemPersonaAdapter
from personas.ports.persona import PersonaPort
from ting.adapters.a2a_push_dispatcher import A2APushDispatcher
from ting.adapters.campaign_step_definitions import CampaignStepRunDefinitions
from ting.adapters.engine_parent_continuation import EngineParentWorkflowContinuation
from ting.adapters.github_git import GitHubGitAdapter
from ting.adapters.guild_instances import GuildInstanceRegistryClient
from ting.adapters.inbound.rest_integrations import create_telegram_setup_router
from ting.adapters.inbound.rest_pats import create_pats_router
from ting.adapters.inbound.rest_telegram_webhook import create_telegram_webhook_router
from ting.adapters.memory_compile_launcher import WorkflowCompileLauncher
from ting.adapters.memory_gateway_http import HttpMemorySourceGateway
from ting.adapters.memory_import_worker import MemoryImportWorker
from ting.adapters.offer_signing import MeshOfferSigner
from ting.adapters.owner_logins import OwnerTokenMissingError
from ting.adapters.plain_child_gates import (
    SchemaOnlyChildResultVerifier,
    UndeclaredReviewAttestor,
)
from ting.adapters.postgres_a2a_launches import PostgresA2ALaunchReservationRepository
from ting.adapters.postgres_a2a_push import PostgresA2APushConfigRepository
from ting.adapters.postgres_dispatcher import PostgresDispatcherRepository
from ting.adapters.postgres_memory_imports import PostgresMemoryImportRepository
from ting.adapters.postgres_notification_subscriptions import (
    PostgresNotificationSubscriptionRepository,
)
from ting.adapters.postgres_sagas import PostgresSagaRepository
from ting.adapters.postgres_ticket_coordinators import PostgresTicketCoordinatorRepository
from ting.adapters.postgres_workflow_campaigns import PostgresWorkflowCampaignRepository
from ting.adapters.postgres_workflow_executions import PostgresWorkflowExecutionRepository
from ting.adapters.postgres_workflow_steps import PostgresWorkflowStepRepository
from ting.adapters.subscription_channels import SubscriptionChannelResolver
from ting.adapters.team_projects import TeamProjects
from ting.adapters.tracker_factory import TrackerAdapterFactory
from ting.adapters.volundr_factory import GuildRegistryUnavailableError, VolundrAdapterFactory
from ting.adapters.workflow_execution_worker import ExecutionReconciler, WorkflowExecutionWorker
from ting.api.a2a import create_a2a_router, resolve_a2a_launch_repo
from ting.api.a2a_card import create_agent_card_router, resolve_card_workflow_repo
from ting.api.audit import create_audit_router
from ting.api.dispatch import (
    create_dispatch_router,
    resolve_dispatch_service,
    resolve_volundr,
    resolve_volundr_factory,
)
from ting.api.dispatch import resolve_dispatcher_repo as dispatch_resolve_dispatcher_repo
from ting.api.dispatch import resolve_saga_repo as dispatch_resolve_saga_repo
from ting.api.dispatcher import create_dispatcher_router, resolve_dispatcher_repo
from ting.api.dispatcher import resolve_event_bus as dispatcher_resolve_event_bus
from ting.api.events import create_events_router, resolve_event_bus
from ting.api.health import create_health_router
from ting.api.memory_imports import create_memory_imports_router
from ting.api.notification_subscriptions import create_notification_subscriptions_router
from ting.api.phases import create_saga_phases_router
from ting.api.research import create_research_router, resolve_workflow_campaign_repo
from ting.api.run_recovery import create_run_recovery_router
from ting.api.runs import create_runs_router, resolve_git, resolve_run_repo
from ting.api.runs import resolve_tracker as resolve_runs_tracker
from ting.api.runs import resolve_volundr as resolve_runs_volundr
from ting.api.runs import resolve_volundr_targets as resolve_runs_volundr_targets
from ting.api.saga_previews import create_saga_previews_router
from ting.api.sagas import create_sagas_router, resolve_llm, resolve_saga_repo
from ting.api.sagas import resolve_git as sagas_resolve_git
from ting.api.sagas import resolve_volundr as sagas_resolve_volundr
from ting.api.sessions import create_sessions_router
from ting.api.settings import create_settings_router
from ting.api.specs import create_specs_router
from ting.api.tracker import (
    create_canonical_tracker_router,
    create_tracker_router,
    resolve_trackers,
)
from ting.api.work import create_work_router, resolve_work_trackers
from ting.api.workflow_executions import (
    create_workflow_executions_router,
    resolve_optional_workflow_execution_repo,
    resolve_workflow_execution_repo,
    resolve_workflow_execution_service,
)
from ting.api.workflows import (
    create_workflows_router,
    resolve_workflow_launch_campaign_repo,
    resolve_workflow_repo,
)
from ting.config import Settings
from ting.delivery.api import (
    create_delivery_executions_router,
    resolve_delivery_execution_repo,
    resolve_delivery_execution_service,
)
from ting.delivery.attested_reviews import TrustedChildReviewAttestor
from ting.delivery.evidence import ForgeChildEvidenceVerifier
from ting.delivery.integration_reviews import TrustedIntegrationReviewProjector
from ting.delivery.ports import DeliveryExecutionRepository
from ting.delivery.postgres import PostgresDeliveryExecutionRepository
from ting.delivery.service import DeliveryExecutionService
from ting.domain.services.activity_subscriber import SessionActivitySubscriber
from ting.domain.services.dispatch_service import (
    DispatchConfig as DispatchServiceConfig,
)
from ting.domain.services.dispatch_service import (
    DispatchService,
)
from ting.domain.services.gate_notifications import GateNotifier
from ting.domain.services.memory_imports import MemoryImportService
from ting.domain.services.notification import NotificationService
from ting.domain.services.resource_authorization import (
    AuthorizedCampaignRepository,
    AuthorizedSagaRepository,
    AuthorizedWorkflowRepository,
)
from ting.domain.services.review_engine import ReviewEngine
from ting.domain.services.run_room_notices import RunRoomNotifier
from ting.domain.services.ticket_advance import TicketAdvancer
from ting.domain.services.ticket_coordinator import TicketCoordinatorService
from ting.domain.services.workflow_campaign_projector import WorkflowCampaignProjector
from ting.domain.services.workflow_execution import WorkflowExecutionService
from ting.domain.services.workflow_migration import workflow_catalog_migration_is_current
from ting.domain.services.workflow_runs import WorkflowRuns
from ting.domain.services.workflow_step_engine import WorkflowStepEngine
from ting.domain.services.workflow_step_watch import StuckStepSweeper
from ting.domain.services.workflow_wait import WorkflowWaitService
from ting.domain.step_engine import EngineSettings
from ting.domain.step_stuck import StuckSettings
from ting.infrastructure.database import database_pool
from ting.ports.dispatcher_repository import DispatcherRepository
from ting.ports.event_bus import EventBusPort
from ting.ports.git import GitPort
from ting.ports.saga_repository import SagaRepository
from ting.ports.tracker import TrackerPort, TrackerResolution, TrackerResolutionFailure
from ting.ports.volundr import VolundrPort
from ting.ports.workflow_campaign_repository import WorkflowCampaignRepository
from ting.ports.workflow_repository import WorkflowRepository
from ting.ports.workflow_wait import (
    WaitConditionObserver,
    WorkflowWaitRepository,
)
from ting.system_workflows import RETIRED_SYSTEM_WORKFLOW_IDS, seed_system_workflows

logger = logging.getLogger(__name__)


def _create_http_auth_adapter(config):
    """Create a dynamic outbound HTTP auth adapter."""
    cls = import_class(config.adapter)
    kwargs = resolve_secret_kwargs(config.kwargs, config.secret_kwargs_env)
    return cls(**kwargs)


def _use_local_volundr_factory(settings: Settings) -> bool:
    """Return True when Ting should force the single local Volundr adapter."""
    return settings.auth.allow_anonymous_dev and not settings.volundr.use_connection_factory_in_dev


def _dispatch_service_config(settings: Settings) -> DispatchServiceConfig:
    """Map the dispatch settings onto the dispatch service's config."""
    return DispatchServiceConfig(
        default_system_prompt=settings.dispatch.default_system_prompt,
        default_model=settings.dispatch.default_model,
        default_session_definition=settings.dispatch.default_session_definition,
        dispatch_prompt_template=settings.dispatch.dispatch_prompt_template,
    )


def _workflow_execution_token_issuer(
    settings: Settings,
    workload_identity_service: WorkloadTokenIssuer,
) -> WorkloadTokenIssuer | None:
    """Select execution credentials without weakening authenticated deployments."""
    if workload_identity_service.enabled:
        return workload_identity_service
    if settings.auth.allow_anonymous_dev:
        return None
    raise RuntimeError("Developer execution requires workload identity outside anonymous dev mode")


def _create_runtime_bound_adapter(
    adapter_path: str,
    configured_kwargs: dict,
    runtime_kwargs: dict,
    *,
    label: str,
):
    conflicts = sorted(configured_kwargs.keys() & runtime_kwargs.keys())
    if conflicts:
        raise ValueError(
            f"{label} kwargs cannot override runtime dependencies: {', '.join(conflicts)}"
        )
    cls = import_class(adapter_path)
    return cls(**configured_kwargs, **runtime_kwargs)


def _accepts_kwarg(adapter_cls: type, name: str) -> bool:
    """True when the adapter's constructor declares (or catches-all) the named kwarg."""
    try:
        parameters = inspect.signature(adapter_cls).parameters
    except (TypeError, ValueError):
        return False
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD or parameter.name == name
        for parameter in parameters.values()
    )


def _build_wait_observers(
    entries: list[dict],
    *,
    runtime_kwargs: dict,
) -> dict[str, WaitConditionObserver]:
    """Build the condition_type -> observer registry from dynamic adapter config.

    Each entry names its own ``condition_type`` and ``adapter`` class path;
    remaining entry keys are constructor kwargs. A runtime resource (the
    Volundr factory, the integration policy ID, ...) is injected only when
    the adapter's own constructor declares it, so heterogeneous observers
    (a Forge-backed one needing infrastructure, a timer needing none) share
    one registry-building pass with no branching on condition_type.
    """
    observers: dict[str, WaitConditionObserver] = {}
    for entry in entries:
        condition_type = str(entry.get("condition_type") or "").strip()
        adapter_path = str(entry.get("adapter") or "").strip()
        if not condition_type or not adapter_path:
            raise ValueError("Each configured wait observer requires condition_type and adapter")
        if condition_type in observers:
            raise ValueError(f"Duplicate wait observer condition_type {condition_type!r}")
        configured_kwargs = {
            key: value for key, value in entry.items() if key not in {"condition_type", "adapter"}
        }
        cls = import_class(adapter_path)
        injected = {
            name: value
            for name, value in runtime_kwargs.items()
            if name not in configured_kwargs and _accepts_kwarg(cls, name)
        }
        observer = cls(**configured_kwargs, **injected)
        if not isinstance(observer, WaitConditionObserver):
            raise TypeError(f"Wait observer {adapter_path} must implement WaitConditionObserver")
        if observer.condition_type != condition_type:
            raise ValueError(
                f"Wait observer {adapter_path} condition_type {observer.condition_type!r} "
                f"does not match its configured condition_type {condition_type!r}"
            )
        observers[condition_type] = observer
    return observers


class _ExecutionOwnerLookup:
    """Resolve one execution through whichever repository actually owns it.

    An execution launched through the generic router has no
    ``delivery_executions`` row; one launched through the delivery router
    does. Durable waits are shared, domain-neutral infrastructure serving
    either router through the same ``WorkflowWaitService``, so its execution
    lookup must return the exact type each wait's own observer expects
    (plain ``WorkflowExecution`` for a generic wait such as ``timer``,
    ``DeliveryExecution`` for a ``forge.*`` wait) instead of guessing from a
    single hard-wired repository — the delivery repository refuses to load a
    row with no delivery extension at all.
    """

    def __init__(self, *, pool, generic_repo, delivery_repo) -> None:
        self._pool = pool
        self._generic_repo = generic_repo
        self._delivery_repo = delivery_repo

    async def get_internal(self, execution_id):
        owned_by_delivery = await self._pool.fetchval(
            "SELECT EXISTS(SELECT 1 FROM delivery_executions WHERE execution_id = $1)",
            execution_id,
        )
        if owned_by_delivery:
            return await self._delivery_repo.get_internal(execution_id)
        return await self._generic_repo.get_internal(execution_id)


async def _assert_workflow_catalog_migrated(
    workflow_repo: WorkflowRepository,
    pool: object,
    *,
    catalog_path: str,
) -> None:
    """Refuse file cutover when PostgreSQL definitions were not verified."""
    if not getattr(workflow_repo, "requires_legacy_catalog_migration_guard", False):
        return
    legacy_state = await pool.fetchrow(  # type: ignore[attr-defined]
        "SELECT COUNT(*) AS row_count, MAX(updated_at) AS max_updated_at FROM workflows"
    )
    legacy_count = int(legacy_state["row_count"])
    is_current = await workflow_catalog_migration_is_current(
        workflow_repo,  # type: ignore[arg-type]
        legacy_count=legacy_count,
        legacy_max_updated_at=legacy_state["max_updated_at"],
        retired_bundled_ids=RETIRED_SYSTEM_WORKFLOW_IDS,
    )
    if is_current:
        return
    raise RuntimeError(
        "File-backed workflow storage cannot start while PostgreSQL contains "
        "an unverified or changed workflow catalog. Run "
        f"`python -m ting.migrate_workflows --catalog-path {catalog_path}` for a "
        "dry run, then repeat with --apply before cutover."
    )


def _configure_logging(settings: Settings) -> None:
    """Configure structured logging based on settings."""
    level_name = settings.logging.level.upper()
    log_format = settings.logging.format.lower()
    level = getattr(logging, level_name, logging.INFO)
    if settings.observability.enabled:
        enable_trace_log_correlation()

    if log_format == "json":
        fields = [
            '"time":"%(asctime)s"',
            '"level":"%(levelname)s"',
            '"logger":"%(name)s"',
            '"message":"%(message)s"',
        ]
        if settings.observability.enabled:
            fields.extend(['"trace_id":"%(trace_id)s"', '"span_id":"%(span_id)s"'])
        fmt = "{" + ",".join(fields) + "}"
    else:
        fmt = "%(asctime)s - %(name)s - %(levelname)s"
        if settings.observability.enabled:
            fmt += " - trace_id=%(trace_id)s span_id=%(span_id)s"
        fmt += " - %(message)s"

    logging.basicConfig(
        level=level,
        format=fmt,
        stream=sys.stderr,
        force=True,
    )
    logging.getLogger().setLevel(level)

    logging.getLogger(__name__).info(
        "Logging configured: level=%s, format=%s",
        level_name,
        log_format,
    )

    # Silence noisy loggers
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)


async def _ensure_telegram_subscription_from_integration(
    pool: object,
    integration_repo: IntegrationRepository,
    credential_store: object,
) -> None:
    """Idempotently bind the seeded Telegram chat for inbound auth.

    The webhook router authenticates incoming messages against
    ``notification_subscriptions`` (Ting-side table, ``chat_id → owner_id``),
    while the seeded MESSAGING integration stores the chat_id in
    ``integration_connections`` (niuu-shared table, used only for outbound
    credentials). They don't talk to each other. This helper copies the
    chat_id from the integration credential into a subscription row so
    /status, /approve, etc. work out of the box without manual SQL.

    Runs once per Ting boot; the INSERT is gated by an existence check so it
    is safe to call repeatedly.
    """
    import json as _json

    from niuu.domain.models import IntegrationType

    connections = await integration_repo.list_connections(
        owner_id="dev-user",
        integration_type=IntegrationType.MESSAGING,
    )
    for conn in connections:
        if not conn.enabled or conn.slug != "telegram":
            continue
        cred = await credential_store.get_value(  # type: ignore[attr-defined]
            "user", "dev-user", conn.credential_name
        )
        if not isinstance(cred, dict):
            continue
        chat_id = cred.get("chat_id", "")
        if not chat_id:
            continue
        existing = await pool.fetchrow(  # type: ignore[attr-defined]
            """
            SELECT 1 FROM notification_subscriptions
            WHERE channel = 'telegram'
              AND config->>'chat_id' = $1
              AND owner_id = $2
            LIMIT 1
            """,
            str(chat_id),
            conn.owner_id,
        )
        if existing is not None:
            return
        await pool.execute(  # type: ignore[attr-defined]
            """
            INSERT INTO notification_subscriptions (owner_id, channel, config, enabled)
            VALUES ($1, 'telegram', $2::jsonb, true)
            """,
            conn.owner_id,
            _json.dumps({"chat_id": str(chat_id)}),
        )
        logger.info(
            "Telegram subscription auto-bound from integration: chat=%s owner=%s",
            chat_id,
            conn.owner_id,
        )
        return


async def _resolve_dev_telegram_bot_token(
    integration_repo: IntegrationRepository,
    credential_store: object,
) -> str:
    """Look up the dev-user's Telegram bot_token from integration_connections.

    Returns "" if no enabled MESSAGING connection with slug "telegram" exists,
    or if the credential record is missing/empty. The seeded value lives in
    Volundr's ``integrations.seed_connections`` block in ~/.niuu/config.yaml
    and gets persisted on Volundr boot — Ting reads from the same shared
    ``integration_connections`` table.
    """
    from niuu.domain.models import IntegrationType

    connections = await integration_repo.list_connections(
        owner_id="dev-user",
        integration_type=IntegrationType.MESSAGING,
    )
    for conn in connections:
        if not conn.enabled or conn.slug != "telegram":
            continue
        cred = await credential_store.get_value(  # type: ignore[attr-defined]
            "user", "dev-user", conn.credential_name
        )
        if isinstance(cred, dict):
            token = cred.get("bot_token", "")
            if token:
                return str(token)
    return ""


async def _seed_webhook_integration(
    integration_repo: IntegrationRepository,
    credential_store: object,
    url: str,
    secret: str = "",
    min_urgency: str = "low",
) -> None:
    """Seed the outbound webhook channel as a MESSAGING IntegrationConnection.

    Idempotent — uses a fixed ID so repeated calls update the same row.
    The NotificationService picks the channel up via NotificationChannelFactory
    alongside Telegram and any other MESSAGING integrations.
    """
    from datetime import UTC, datetime

    from niuu.domain.models import IntegrationConnection, IntegrationType, SecretType

    owner_id = "dev-user"
    cred_name = "webhook-config"

    await credential_store.store(
        owner_type="user",
        owner_id=owner_id,
        name=cred_name,
        secret_type=SecretType.API_KEY,
        data={"secret": secret} if secret else {},
    )

    connection = IntegrationConnection(
        id="0e1b3a82-7c4f-5d62-9e8b-1e4cf5ab21d3",
        owner_id=owner_id,
        integration_type=IntegrationType.MESSAGING,
        adapter="niuu.adapters.notifications.webhook.WebhookNotificationAdapter",
        credential_name=cred_name,
        config={"url": url, "min_urgency": min_urgency},
        enabled=True,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
        slug="webhook",
    )
    await integration_repo.save_connection(connection)


async def _seed_linear_integration(
    integration_repo: IntegrationRepository,
    credential_store: object,
    api_key: str,
    team_id: str = "",
    adapter_class: str = "ting.adapters.linear.LinearTrackerAdapter",
) -> None:
    """Seed Linear integration from config into the DB.

    Idempotent — uses a fixed ID so repeated calls update the same row.
    """
    from datetime import UTC, datetime

    from niuu.domain.models import IntegrationConnection, IntegrationType, SecretType

    owner_id = "dev-user"
    cred_name = "linear-config"

    await credential_store.store(
        owner_type="user",
        owner_id=owner_id,
        name=cred_name,
        secret_type=SecretType.API_KEY,
        data={"api_key": api_key},
    )

    config: dict = {}
    if team_id:
        config["team_id"] = team_id

    connection = IntegrationConnection(
        id="6a397506-ccc6-5f89-be1e-47108ad702c8",
        owner_id=owner_id,
        integration_type=IntegrationType.ISSUE_TRACKER,
        adapter=adapter_class,
        credential_name=cred_name,
        config=config,
        enabled=True,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
        slug="linear",
    )
    await integration_repo.save_connection(connection)


@dataclass(frozen=True)
class IntegrationStores:
    """The integration repository and, when it has a database, the team usage log."""

    repository: IntegrationRepository
    #: ``None`` when integrations are read over HTTP: there is no database to record
    #: team uses in, so team trackers are refused (``teamUsageUnrecorded``).
    usage_log: IntegrationUsageLog | None


@asynccontextmanager
async def _integration_repository(settings: Settings, pool):
    config = settings.shared_integrations
    if config.database_name and config.base_url:
        raise ValueError("Choose shared_integrations.database_name or base_url, not both")
    if config.database_name:
        database = settings.database.model_copy(update={"name": config.database_name})
        async with database_pool(database) as shared_pool:
            yield IntegrationStores(
                PostgresIntegrationRepository(shared_pool),
                PostgresIntegrationUsageLog(shared_pool),
            )
        return
    if config.base_url:
        if not settings.auth.allow_anonymous_dev and config.auth.adapter.endswith(
            ".NoAuthHeaderAdapter"
        ):
            raise ValueError("Authenticated shared integrations require an HTTP auth adapter")
        repository = HTTPIntegrationRepository(
            config.base_url,
            timeout=config.timeout_seconds,
            auth_adapter=config.auth.adapter
            if not config.auth.adapter.endswith(".NoAuthHeaderAdapter")
            else "",
            auth_kwargs=resolve_secret_kwargs(config.auth.kwargs, config.auth.secret_kwargs_env),
        )
        try:
            yield IntegrationStores(repository, None)
        finally:
            await repository.close()
        return
    yield IntegrationStores(PostgresIntegrationRepository(pool), PostgresIntegrationUsageLog(pool))


def mesh_signing_report(*, required: bool) -> dict[str, Any]:
    """What Ting's ``/health`` says about signing its platform events and step offers."""
    if not required:
        return {"required": False, "state": "unauthenticated"}
    return {"required": True, "state": "signed"}


async def start_ting_platform_signer(settings: Settings) -> MeshSigner | None:
    """Ting's platform signer, or ``None`` when ``mesh.attestation.required`` is false.

    Ting signs every workflow step offer it hands a run's root, and the members accept an
    engine run's offers only signed by ``service:ting``, so Ting needs its signer whether or
    not it has a Sleipnir bus. A Ting that must sign and has no key fails to start, naming
    the key to give it.
    """
    return await start_platform_signer(
        "ting",
        settings.mesh.attestation,
        workload_identity=settings.workload_identity,
    )


def create_app(
    settings: Settings | None = None,
    *,
    public_origin: str | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application."""
    if settings is None:
        settings = Settings()

    _configure_logging(settings)

    app = FastAPI(
        title="Ting — Saga Coordinator",
        description="Decomposes specs into sagas, phases, and runs.",
        version="0.1.0",
    )

    # Configured and instrumented here, not in lifespan: Starlette builds and
    # caches its middleware stack on the app's first ASGI __call__ (which is
    # also how the lifespan startup event arrives), so instrumenting from
    # inside a lifespan handler has no effect.
    from niuu.observability import (
        configure_observability,
        install_uvicorn_log_redaction,
        instrument_fastapi_app,
        instrument_httpx_client,
    )

    telemetry = configure_observability(
        settings.observability,
        resource_attributes={"service.namespace": "ting"},
        component="ting",
        default_service_name="ting",
    )
    instrument_fastapi_app(app, telemetry, component="ting")
    install_uvicorn_log_redaction()
    instrument_httpx_client(telemetry)

    app.state.authorization = create_authorization_adapter(settings)

    @app.exception_handler(AuthorizationDeniedError)
    async def authorization_denied(request: Request, exc: AuthorizationDeniedError):
        return JSONResponse(status_code=403, content={"detail": "Resource operation denied"})

    @app.exception_handler(AuthorizationEvaluationError)
    async def authorization_unavailable(request: Request, exc: AuthorizationEvaluationError):
        return JSONResponse(status_code=503, content={"detail": "Authorization unavailable"})

    @app.exception_handler(GuildRegistryUnavailableError)
    async def guild_registry_unavailable(request: Request, exc: GuildRegistryUnavailableError):
        return JSONResponse(
            status_code=503,
            content={"detail": f"{exc} — retry once Guild's instance registry is reachable"},
        )

    @app.exception_handler(OwnerTokenMissingError)
    async def owner_token_missing(request: Request, exc: OwnerTokenMissingError):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    app.state.settings = settings
    app.state.review_widgets = load_review_widgets(
        settings.review_widgets.module_manifest_files,
        max_bytes=settings.review_widgets.max_page_bytes,
    )
    _ting_identity_cls = import_class(settings.auth.adapter)
    _validate_identity_adapter_class(_ting_identity_cls, _get_auth_mode(settings))
    app.state.identity = _ting_identity_cls(**settings.auth.kwargs)
    app.state.workload_identity_service = create_workload_identity_service(
        settings.workload_identity
    )
    app.state.mimir_service_auth = _create_http_auth_adapter(settings.dispatch.mimir.service_auth)

    # -- Routers --
    app.include_router(create_health_router())
    app.include_router(create_canonical_tracker_router())
    app.include_router(create_tracker_router())
    app.include_router(create_saga_previews_router())
    app.include_router(create_sagas_router())
    app.include_router(create_saga_phases_router())
    app.include_router(create_runs_router())
    app.include_router(create_dispatch_router())
    app.include_router(create_dispatcher_router())
    app.include_router(create_events_router(settings.events.keepalive_interval))
    app.include_router(create_audit_router())
    app.include_router(create_sessions_router())
    app.include_router(create_settings_router())
    app.include_router(create_notification_subscriptions_router())
    app.include_router(create_workflows_router())
    app.include_router(create_work_router())
    app.include_router(create_run_recovery_router())
    app.include_router(create_agent_card_router(settings.a2a))
    app.include_router(create_a2a_router())
    app.include_router(create_research_router())
    if settings.memory_imports.enabled:
        app.include_router(create_memory_imports_router())
    if settings.workflow_execution.enabled:
        app.include_router(create_workflow_executions_router())
        if settings.workflow_execution.delivery.enabled:
            app.include_router(create_delivery_executions_router())
    app.include_router(create_specs_router())
    from ting.adapters.inbound.auth import extract_principal as _extract_principal

    app.include_router(create_pats_router(_extract_principal))
    # Shared integration CRUD lives in niuu-shared. Ting keeps only its
    # Telegram setup bridge until that flow moves to the shared surface too.
    app.include_router(
        create_telegram_setup_router(
            telegram_bot_username=settings.telegram.bot_username,
            telegram_hmac_key=settings.telegram.hmac_key,
            telegram_hmac_sig_length=settings.telegram.hmac_signature_length,
        )
    )
    app.include_router(create_telegram_webhook_router())

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        """Manage application lifecycle."""
        settings = app.state.settings

        async with (
            database_pool(settings.database) as pool,
            _integration_repository(settings, pool) as integration_stores,
        ):
            integration_repo = integration_stores.repository
            app.state.pool = pool

            # Wire shared credential/integration infrastructure
            cs_cfg = settings.credential_store
            cs_cls = import_class(cs_cfg.adapter)
            cs_kwargs = resolve_secret_kwargs(cs_cfg.kwargs, cs_cfg.secret_kwargs_env)
            credential_store = cs_cls(**cs_kwargs)
            logger.info("Credential store: %s", cs_cfg.adapter.rsplit(".", 1)[-1])

            # Expose shared infrastructure on app.state for REST routers
            app.state.integration_repo = integration_repo
            app.state.credential_store = credential_store

            # Wire adapter factories (used by autonomous dispatcher)
            guild_registry_client: GuildInstanceRegistryClient | None = None
            if _use_local_volundr_factory(settings):
                from ting.adapters.volundr_factory import LocalVolundrAdapterFactory

                app.state.volundr_factory = LocalVolundrAdapterFactory(
                    url=settings.volundr.url,
                )
                app.state.instance_registry = None
                logger.info("Volundr factory: local (no PAT required)")
            else:
                if not settings.guild_registry.base_url:
                    raise RuntimeError(
                        "Ting requires guild_registry.base_url outside anonymous local mode"
                    )
                guild_registry_client = GuildInstanceRegistryClient(
                    settings.guild_registry.base_url,
                    timeout=settings.guild_registry.timeout_seconds,
                    auth=_create_http_auth_adapter(settings.guild_registry.auth),
                    owner_credentials=(
                        None if settings.auth.allow_anonymous_dev else credential_store
                    ),
                    owner_credential_name=settings.guild_registry.owner_token_credential,
                )
                app.state.instance_registry = guild_registry_client
                logger.info(
                    "Instance registry: Guild HTTP (%s)",
                    settings.guild_registry.base_url,
                )
                app.state.volundr_factory = VolundrAdapterFactory(
                    guild_registry_client,
                    credential_store,
                    allow_unauthenticated=settings.auth.allow_anonymous_dev,
                    target_auth=_create_http_auth_adapter(settings.volundr.auth),
                    owner_logins=guild_registry_client.owner_logins,
                )
            volundr_factory = app.state.volundr_factory

            app.state.tracker_factory = TrackerAdapterFactory(
                integration_repo,
                credential_store,
                pool=pool,
                member_projects=TeamProjects(volundr_factory, guild_registry_client),
                usage_log=integration_stores.usage_log,
                adapters=ConnectionAdapters(settings.shared_integrations.adapters),
            )

            # Seed Linear integration from config so the tracker factory
            # finds it in the DB (same seed as Volundr).
            if settings.linear.api_key:
                await _seed_linear_integration(
                    integration_repo,
                    credential_store,
                    api_key=settings.linear.api_key,
                    team_id=settings.linear.team_id,
                    adapter_class="ting.adapters.linear.LinearTrackerAdapter",
                )
                logger.info("Linear integration seeded from config")

            if settings.webhook.url:
                await _seed_webhook_integration(
                    integration_repo,
                    credential_store,
                    url=settings.webhook.url,
                    secret=settings.webhook.secret,
                    min_urgency=settings.webhook.min_urgency,
                )
                logger.info("Webhook integration seeded from config")

            # Override the tracker resolver dependency with factory delegation
            from ting.adapters.inbound.auth import extract_principal

            async def _resolve(
                principal: Principal = Depends(extract_principal),
            ) -> list[TrackerPort]:
                return await app.state.tracker_factory.for_owner(principal.user_id)

            app.dependency_overrides[resolve_trackers] = _resolve

            async def _resolve_work_trackers(
                principal: Principal = Depends(extract_principal),
            ) -> TrackerResolution:
                try:
                    return await app.state.tracker_factory.for_owner_with_resolution(
                        principal.user_id
                    )
                except Exception:
                    logger.exception("Work tracker source resolution failed")
                    return TrackerResolution(
                        adapters=(),
                        failures=(
                            TrackerResolutionFailure(
                                connection_id="",
                                code="sourceCatalogUnavailable",
                                message="Tracker source configuration could not be read.",
                            ),
                        ),
                    )

            app.dependency_overrides[resolve_work_trackers] = _resolve_work_trackers

            # Wire saga repository
            saga_repo = PostgresSagaRepository(pool)
            app.state.saga_repo = saga_repo

            async def _resolve_saga_repo(
                request: Request, principal: Principal = Depends(extract_principal)
            ) -> SagaRepository:
                return AuthorizedSagaRepository(
                    saga_repo,
                    app.state.authorization,
                    principal,
                    read_action="read" if request.method in ("GET", "HEAD") else "update",
                )

            app.dependency_overrides[resolve_saga_repo] = _resolve_saga_repo
            app.dependency_overrides[dispatch_resolve_saga_repo] = _resolve_saga_repo
            app.dependency_overrides[resolve_run_repo] = _resolve_saga_repo

            # Wire notification subscription repository (Telegram webhook auth)
            notification_sub_repo = PostgresNotificationSubscriptionRepository(pool)
            app.state.notification_sub_repo = notification_sub_repo

            # Wire dispatcher repository — seed auto_continue from config so
            # solo-dev setups don't have to flip the flag via the API on every
            # fresh DB. Once a row exists, the API/UI is the source of truth.
            dispatcher_repo = PostgresDispatcherRepository(
                pool,
                auto_continue_default=settings.dispatch.auto_continue,
            )
            app.state.dispatcher_repo = dispatcher_repo

            async def _resolve_dispatcher_repo() -> DispatcherRepository:
                return dispatcher_repo

            app.dependency_overrides[resolve_dispatcher_repo] = _resolve_dispatcher_repo
            app.dependency_overrides[dispatch_resolve_dispatcher_repo] = _resolve_dispatcher_repo

            # Wire Sleipnir publisher early (bus only — bridge wired after event_bus is ready)
            sleipnir_bus = None
            if settings.sleipnir.enabled:
                sl_cls = import_class(settings.sleipnir.adapter)
                sleipnir_bus = sl_cls(**settings.sleipnir.kwargs)
            # Platform events and workflow step offers are signed as service:ting; the same
            # signer's keys verify the events Ting acts on. With mesh.attestation.required
            # false both are off (logged).
            platform_signer = await start_ting_platform_signer(settings)
            app.state.mesh_signing = mesh_signing_report(
                required=settings.mesh.attestation.required
            )
            platform_verifier = (
                platform_event_verifier(
                    verifier_for(platform_signer, settings.mesh.attestation),
                    settings.mesh.attestation,
                )
                if platform_signer is not None
                else None
            )
            if sleipnir_bus is not None and platform_signer is not None:
                sleipnir_bus = SigningBus(sleipnir_bus, platform_signer)

            persona_source: PersonaPort | None = FilesystemPersonaAdapter()
            app.state.persona_source = persona_source

            workflow_repo_cls = import_class(settings.workflow_repository.adapter)
            workflow_repo_kwargs = dict(settings.workflow_repository.kwargs)
            if getattr(workflow_repo_cls, "requires_database_pool", False):
                workflow_repo_kwargs["pool"] = pool
            workflow_repo = workflow_repo_cls(**workflow_repo_kwargs)
            await _assert_workflow_catalog_migrated(
                workflow_repo,
                pool,
                catalog_path=str(workflow_repo_kwargs.get("catalog_path", "<catalog-path>")),
            )
            app.state.workflow_repo = workflow_repo
            if settings.workflow_repository.seed_bundled:
                seeded_system_workflows = await seed_system_workflows(workflow_repo)
                if seeded_system_workflows:
                    logger.info(
                        "Seeded %d bundled system workflow(s)",
                        len(seeded_system_workflows),
                    )

            async def _resolve_workflow_repo(
                principal: Principal = Depends(extract_principal),
            ) -> WorkflowRepository:
                return AuthorizedWorkflowRepository(
                    workflow_repo, app.state.authorization, principal
                )

            app.dependency_overrides[resolve_workflow_repo] = _resolve_workflow_repo
            # The Agent Card is public discovery: it reads system workflows
            # without a principal (see resolve_card_workflow_repo).
            app.dependency_overrides[resolve_card_workflow_repo] = lambda: workflow_repo

            workflow_campaign_repo = PostgresWorkflowCampaignRepository(pool)
            app.state.workflow_campaign_repo = workflow_campaign_repo
            a2a_launch_repo = PostgresA2ALaunchReservationRepository(pool)
            app.state.a2a_launch_repo = a2a_launch_repo
            app.state.ticket_coordinator_repo = PostgresTicketCoordinatorRepository(pool)

            async def _resolve_a2a_launch_repo():
                return a2a_launch_repo

            app.dependency_overrides[resolve_a2a_launch_repo] = _resolve_a2a_launch_repo

            workflow_execution_worker = None
            memory_import_worker: MemoryImportWorker | None = None
            attested_review_projector = None
            # Work history is read-only and remains available when execution
            # workers are disabled. The base ledger is migrated independently
            # of whether this process may launch or reconcile executions.
            app.state.work_execution_read_repo = PostgresWorkflowExecutionRepository(pool)
            if settings.workflow_execution.enabled:
                we_settings = settings.workflow_execution
                delivery_settings = we_settings.delivery
                execution_token_issuer = _workflow_execution_token_issuer(
                    settings,
                    app.state.workload_identity_service,
                )
                gateway_cls = import_class(we_settings.gateway_adapter)
                gateway_kwargs = dict(we_settings.gateway_kwargs)
                gateway_kwargs.setdefault(
                    "base_url",
                    (f"http://{settings.local_platform_host}:{settings.local_platform_port}"),
                )
                execution_gateway = gateway_cls(**gateway_kwargs)
                parent_continuation = EngineParentWorkflowContinuation(
                    runs=lambda: app.state.workflow_runs,
                    campaigns=lambda: app.state.workflow_campaign_repo,
                )

                # The generic pack's own repository is scoped to exclude rows the
                # delivery pack's repository owns (once delivery is enabled) so
                # the two never double-claim or reconcile the same row with the
                # wrong pack's validator/evidence hooks — see
                # PostgresWorkflowExecutionRepository._ownership_predicate and its
                # override in ting.delivery.postgres. With delivery disabled there
                # is nothing to exclude: every execution is generic.
                generic_workflow_execution_repo = PostgresWorkflowExecutionRepository(
                    pool,
                    exclude_extension_tables=(
                        ("delivery_executions",) if delivery_settings.enabled else ()
                    ),
                )
                generic_workflow_execution_service = WorkflowExecutionService(
                    repository=generic_workflow_execution_repo,
                    gateway=execution_gateway,
                    continuation=parent_continuation,
                    evidence_verifier=SchemaOnlyChildResultVerifier(),
                    review_attestor=UndeclaredReviewAttestor(),
                    token_issuer=execution_token_issuer,
                    admission_roles=tuple(we_settings.admission_roles),
                    worker_id=we_settings.worker_id,
                    launch_claim_limit=we_settings.launch_claim_limit,
                    reconcile_limit=we_settings.reconcile_limit,
                    lease_seconds=we_settings.lease_seconds,
                    max_child_reconcile_failures=we_settings.max_child_reconcile_failures,
                    max_parent_stop_failures=we_settings.max_parent_stop_failures,
                )
                execution_services: list[ExecutionReconciler] = [generic_workflow_execution_service]

                workflow_execution_repo: DeliveryExecutionRepository | None = None
                workflow_execution_service: DeliveryExecutionService | None = None
                review_authenticator: EvidenceAuthenticator | None = None
                if delivery_settings.enabled:
                    workflow_execution_repo = PostgresDeliveryExecutionRepository(pool)
                    review_authenticator_path = delivery_settings.review_authenticator_adapter
                    if not review_authenticator_path:
                        raise RuntimeError(
                            "workflow_execution.delivery.enabled requires a configured "
                            "workflow_execution.delivery.review_authenticator_adapter"
                        )
                    review_authenticator_cls = import_class(review_authenticator_path)
                    review_authenticator = review_authenticator_cls(
                        **resolve_secret_kwargs(
                            delivery_settings.review_authenticator_kwargs,
                            delivery_settings.review_authenticator_secret_kwargs_env,
                        )
                    )
                    if not isinstance(review_authenticator, EvidenceAuthenticator):
                        raise TypeError(
                            "Developer review authenticator must implement EvidenceAuthenticator"
                        )
                    execution_evidence_verifier = ForgeChildEvidenceVerifier(
                        volundr_factory=app.state.volundr_factory,
                        policy_id=delivery_settings.evidence_policy_id,
                        token_issuer=execution_token_issuer,
                        admission_roles=tuple(we_settings.admission_roles),
                    )
                    execution_review_attestor = TrustedChildReviewAttestor(
                        authenticator=review_authenticator,
                        role_producers=delivery_settings.review_producers,
                    )
                    workflow_execution_service = DeliveryExecutionService(
                        repository=workflow_execution_repo,
                        gateway=execution_gateway,
                        continuation=parent_continuation,
                        evidence_verifier=execution_evidence_verifier,
                        review_attestor=execution_review_attestor,
                        token_issuer=execution_token_issuer,
                        admission_roles=tuple(we_settings.admission_roles),
                        worker_id=we_settings.worker_id,
                        launch_claim_limit=we_settings.launch_claim_limit,
                        reconcile_limit=we_settings.reconcile_limit,
                        lease_seconds=we_settings.lease_seconds,
                        max_child_reconcile_failures=we_settings.max_child_reconcile_failures,
                        max_parent_stop_failures=we_settings.max_parent_stop_failures,
                    )
                    execution_services.append(workflow_execution_service)

                wait_repository = _create_runtime_bound_adapter(
                    we_settings.wait_repository_adapter,
                    dict(we_settings.wait_repository_kwargs),
                    {"pool": pool},
                    label="Workflow wait repository",
                )
                if not isinstance(wait_repository, WorkflowWaitRepository):
                    raise TypeError(
                        "Workflow wait repository must implement WorkflowWaitRepository"
                    )
                wait_observers = _build_wait_observers(
                    we_settings.wait_observers,
                    runtime_kwargs={
                        "volundr_factory": app.state.volundr_factory,
                        "policy_id": delivery_settings.integration_policy_id,
                        "token_issuer": execution_token_issuer,
                        "admission_roles": tuple(we_settings.admission_roles),
                        "poll_interval_seconds": we_settings.reconcile_interval_seconds,
                    },
                )
                # Waits are shared, domain-neutral infrastructure for either
                # router; the lookup below resolves each wait's execution
                # through whichever repository actually owns it so a delivery
                # wait observer gets a DeliveryExecution and a generic wait
                # observer (e.g. timer) never hits the delivery repository's
                # "missing delivery extension" guard on a plain execution.
                wait_execution_lookup = (
                    _ExecutionOwnerLookup(
                        pool=pool,
                        generic_repo=generic_workflow_execution_repo,
                        delivery_repo=workflow_execution_repo,
                    )
                    if delivery_settings.enabled
                    else generic_workflow_execution_repo
                )
                workflow_wait_service = WorkflowWaitService(
                    repository=wait_repository,
                    execution_repository=wait_execution_lookup,
                    observers=wait_observers,
                    continuation=parent_continuation,
                    worker_id=we_settings.worker_id,
                    claim_limit=we_settings.reconcile_limit,
                    lease_seconds=we_settings.lease_seconds,
                    poll_interval_seconds=we_settings.reconcile_interval_seconds,
                    max_consecutive_failures=we_settings.max_wait_failures,
                )
                if delivery_settings.enabled:
                    attested_review_projector = TrustedIntegrationReviewProjector(
                        repository=workflow_execution_repo,
                        authenticator=review_authenticator,
                        producer_id=delivery_settings.integration_review_producer,
                    )
                workflow_execution_worker = WorkflowExecutionWorker(
                    services=execution_services,
                    interval_seconds=we_settings.reconcile_interval_seconds,
                    wait_service=workflow_wait_service,
                )
                await workflow_execution_worker.start()
                app.state.workflow_execution_repo = (
                    workflow_execution_repo or generic_workflow_execution_repo
                )
                app.state.workflow_execution_service = (
                    workflow_execution_service or generic_workflow_execution_service
                )
                app.state.workflow_wait_service = workflow_wait_service

                async def _resolve_generic_workflow_execution_repo(
                    principal: Principal = Depends(extract_principal),
                ) -> PostgresWorkflowExecutionRepository:
                    del principal
                    return generic_workflow_execution_repo

                async def _resolve_generic_workflow_execution_service() -> WorkflowExecutionService:
                    return generic_workflow_execution_service

                app.dependency_overrides[resolve_workflow_execution_repo] = (
                    _resolve_generic_workflow_execution_repo
                )
                app.dependency_overrides[resolve_optional_workflow_execution_repo] = (
                    _resolve_generic_workflow_execution_repo
                )
                app.dependency_overrides[resolve_workflow_execution_service] = (
                    _resolve_generic_workflow_execution_service
                )

                if delivery_settings.enabled:

                    async def _resolve_delivery_execution_repo(
                        principal: Principal = Depends(extract_principal),
                    ) -> DeliveryExecutionRepository:
                        del principal
                        return workflow_execution_repo

                    async def _resolve_delivery_execution_service() -> DeliveryExecutionService:
                        return workflow_execution_service

                    app.dependency_overrides[resolve_delivery_execution_repo] = (
                        _resolve_delivery_execution_repo
                    )
                    app.dependency_overrides[resolve_delivery_execution_service] = (
                        _resolve_delivery_execution_service
                    )

            a2a_push_dispatcher = None
            if settings.a2a.push_notifications_enabled:
                a2a_push_repo = PostgresA2APushConfigRepository(
                    pool,
                    settings.a2a.push_encryption_key.get_secret_value(),
                    max_error_chars=settings.a2a.push_max_error_chars,
                )
                a2a_push_dispatcher = A2APushDispatcher(
                    repo=a2a_push_repo,
                    auth=_create_http_auth_adapter(settings.a2a.push_auth),
                    allowed_callback_origins=settings.a2a.push_callback_allowed_origins,
                    timeout_seconds=settings.a2a.push_timeout_seconds,
                    poll_seconds=settings.a2a.push_poll_seconds,
                    retry_initial_seconds=settings.a2a.push_retry_initial_seconds,
                    retry_max_seconds=settings.a2a.push_retry_max_seconds,
                    claim_limit=settings.a2a.push_claim_limit,
                    lease_seconds=settings.a2a.push_lease_seconds,
                    max_url_chars=settings.a2a.push_max_url_chars,
                    max_credential_chars=settings.a2a.push_max_credential_chars,
                    max_configs_page_size=settings.a2a.push_max_configs_page_size,
                )
                await a2a_push_dispatcher.start()
                logger.info("A2A push dispatcher started")
            app.state.a2a_push_dispatcher = a2a_push_dispatcher

            async def _resolve_workflow_campaign_repo(
                request: Request, principal: Principal = Depends(extract_principal)
            ) -> WorkflowCampaignRepository:
                return AuthorizedCampaignRepository(
                    workflow_campaign_repo,
                    app.state.authorization,
                    principal,
                    read_action="read" if request.method in ("GET", "HEAD") else "update",
                )

            app.dependency_overrides[resolve_workflow_campaign_repo] = (
                _resolve_workflow_campaign_repo
            )
            app.dependency_overrides[resolve_workflow_launch_campaign_repo] = (
                _resolve_workflow_campaign_repo
            )

            # Wire DispatchService
            dispatch_svc = DispatchService(
                tracker_factory=app.state.tracker_factory,
                volundr_factory=app.state.volundr_factory,
                saga_repo=saga_repo,
                dispatcher_repo=dispatcher_repo,
                config=_dispatch_service_config(settings),
                sleipnir_publisher=sleipnir_bus,
                workflow_repo=workflow_repo,
                persona_source=persona_source,
            )
            app.state.dispatch_service = dispatch_svc

            async def _resolve_dispatch_service() -> DispatchService:
                return dispatch_svc

            app.dependency_overrides[resolve_dispatch_service] = _resolve_dispatch_service

            # Wire Volundr adapter — per-user resolution via factory.
            async def _resolve_volundr_per_user(
                principal: Principal = Depends(extract_principal),
            ) -> VolundrPort:
                adapter = await app.state.volundr_factory.primary_for_owner(principal.user_id)
                if adapter is None:
                    from fastapi import HTTPException

                    raise HTTPException(
                        status_code=503,
                        detail="No Volundr adapter available from Guild registry",
                    )
                return adapter

            app.dependency_overrides[resolve_volundr] = _resolve_volundr_per_user
            app.dependency_overrides[resolve_runs_volundr] = _resolve_volundr_per_user

            async def _resolve_run_targets(
                principal: Principal = Depends(extract_principal),
            ) -> list[VolundrPort]:
                return await app.state.volundr_factory.for_principal(principal)

            app.dependency_overrides[resolve_runs_volundr_targets] = _resolve_run_targets
            app.dependency_overrides[sagas_resolve_volundr] = _resolve_volundr_per_user

            async def _resolve_factory() -> VolundrAdapterFactory:
                return app.state.volundr_factory

            app.dependency_overrides[resolve_volundr_factory] = _resolve_factory

            # Wire Git adapter
            git_adapter = GitHubGitAdapter(settings.git.token)

            async def _resolve_git() -> GitPort:
                return git_adapter

            app.dependency_overrides[resolve_git] = _resolve_git
            app.dependency_overrides[sagas_resolve_git] = _resolve_git

            # Resolve each run through its connection-scoped operational state.
            async def _resolve_runs_tracker_dep(
                request: Request,
                principal: Principal = Depends(extract_principal),
            ) -> TrackerPort:
                from ting.domain.tracker_routing import (
                    TrackerRoutingError,
                    select_tracker,
                    select_tracker_for_run,
                )

                trackers = await app.state.tracker_factory.for_owner(principal.user_id)
                if not trackers:
                    from fastapi import HTTPException, status

                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail="No tracker configured",
                    )
                run_id = str(request.path_params.get("run_id") or "")
                try:
                    if run_id:
                        return await select_tracker_for_run(
                            trackers, run_id, owner_id=principal.user_id
                        )
                    return select_tracker(trackers)
                except TrackerRoutingError as exc:
                    from fastapi import HTTPException, status

                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=str(exc),
                    ) from exc

            app.dependency_overrides[resolve_runs_tracker] = _resolve_runs_tracker_dep

            # Wire personal access token service
            from ting.adapters.postgres_pats import PostgresPATRepository

            pat_repo = PostgresPATRepository(pool)

            # Wire PAT revocation validator
            pat_validator = import_class(settings.pat.validator_adapter)(
                **settings.pat.validator_kwargs,
                repo=pat_repo,
                cache_ttl=settings.pat.revocation_cache_ttl,
                revoked_cache_ttl=settings.pat.revoked_cache_ttl,
            )
            app.state.pat_validator = pat_validator

            # Resolve the token issuer (IDP adapter) via dynamic import
            token_issuer_cls = import_class(settings.pat.token_issuer_adapter)
            token_issuer = token_issuer_cls(**settings.pat.token_issuer_kwargs)

            pat_service = import_class(settings.pat.service_adapter)(
                **settings.pat.service_kwargs,
                repo=pat_repo,
                token_issuer=token_issuer,
                ttl_days=settings.pat.ttl_days,
                validator=pat_validator,
                authorization=create_authorization_adapter(settings),
            )
            app.state.pat_service = pat_service

            # Wire event bus (dynamic adapter pattern)
            eb_cfg = settings.event_bus
            eb_cls = import_class(eb_cfg.adapter)
            eb_kwargs = {
                "max_clients": settings.events.max_sse_clients,
                "log_size": settings.events.activity_log_size,
                **eb_cfg.kwargs,
            }
            event_bus: EventBusPort = eb_cls(**eb_kwargs)
            app.state.event_bus = event_bus
            # DispatchService was constructed before the event bus existed
            # (it has no hard dependency on it), so back-fill the bus now
            # so events like run.state_changed (RUNNING) actually emit.
            dispatch_svc._event_bus = event_bus
            logger.info("Event bus: %s", eb_cfg.adapter.rsplit(".", 1)[-1])

            async def _resolve_event_bus() -> EventBusPort:
                return event_bus

            app.dependency_overrides[resolve_event_bus] = _resolve_event_bus
            app.dependency_overrides[dispatcher_resolve_event_bus] = _resolve_event_bus

            stale_campaigns = settings.a2a.stale_campaigns

            def _background_coordinators(principal: Principal) -> TicketCoordinatorService:
                # `workflow_runs` is built below, before any call can reach this.
                return TicketCoordinatorService(
                    repo=app.state.ticket_coordinator_repo,
                    campaigns=workflow_campaign_repo,
                    runs=workflow_runs,
                    principal=principal,
                )

            workflow_step_repo = PostgresWorkflowStepRepository(pool)

            async def _run_launched(run_id: uuid.UUID) -> bool:
                return (await workflow_step_repo.load(run_id)).launched

            workflow_campaign_projector = WorkflowCampaignProjector(
                repo=workflow_campaign_repo,
                event_bus=event_bus,
                run_launched=_run_launched,
                push_dispatcher=a2a_push_dispatcher,
                sweep_interval_seconds=stale_campaigns.sweep_interval_seconds,
                input_wait_timeout_seconds=stale_campaigns.input_wait_timeout_seconds,
                launch_lease_seconds=settings.a2a.launch_lease_seconds,
                coordinator_repo=app.state.ticket_coordinator_repo,
                ticket_advancer=TicketAdvancer(
                    saga_repo=saga_repo,
                    campaign_repo=workflow_campaign_repo,
                    coordinator_repo=app.state.ticket_coordinator_repo,
                    tracker_factory=app.state.tracker_factory,
                    volundr_factory=app.state.volundr_factory,
                    coordinators=_background_coordinators,
                ),
                on_run_finished=(dispatch_svc.settle_workflow_run,),
            )
            step_sessions_config = settings.workflow_steps.sessions
            step_sessions = import_class(step_sessions_config.adapter)(
                **{
                    "default_model": settings.dispatch.default_model,
                    **step_sessions_config.kwargs,
                    "volundr_factory": app.state.volundr_factory,
                    "campaigns": workflow_campaign_repo,
                    "sagas": app.state.saga_repo,
                }
            )
            step_definitions = CampaignStepRunDefinitions(workflow_campaign_repo)
            step_engine = WorkflowStepEngine(
                repository=workflow_step_repo,
                sessions=step_sessions,
                offers=MeshOfferSigner(
                    signer=platform_signer, required=settings.mesh.attestation.required
                ),
                definitions=step_definitions,
                settings=EngineSettings(
                    step_deadline_seconds=settings.workflow_steps.step_deadline_seconds,
                ),
                event_bus=event_bus,
            )
            workflow_runs = WorkflowRuns(
                engine=step_engine,
                steps=workflow_step_repo,
                campaigns=workflow_campaign_repo,
                sink=workflow_campaign_projector,
                volundr_factory=app.state.volundr_factory,
                gate_notifier=GateNotifier(
                    volundr_factory=app.state.volundr_factory,
                    public_origin=settings.notification.public_origin,
                ),
                room_notifier=RunRoomNotifier(volundr_factory=app.state.volundr_factory),
                catch_up_page_size=settings.workflow_steps.catch_up_page_size,
            )
            workflow_campaign_projector.bind_runs(workflow_runs)
            dispatch_svc.bind_workflow_runs(workflow_runs, workflow_campaign_repo)
            app.state.workflow_runs = workflow_runs
            await workflow_runs.cancel_runs_open_before_mesh()
            app.state.workflow_step_repo = workflow_step_repo
            app.state.workflow_campaign_projector = workflow_campaign_projector
            await workflow_campaign_projector.start()

            if settings.memory_imports.enabled:
                memory_imports = settings.memory_imports
                # Configured-but-impossible is fatal: HttpMemorySourceGateway refuses an empty
                # gateway_url, and the credential adapter is built here, not on first use.
                memory_import_service = MemoryImportService(
                    repository=PostgresMemoryImportRepository(pool),
                    connections=app.state.tracker_factory,
                    gateway=HttpMemorySourceGateway(
                        base_url=memory_imports.gateway_url,
                        auth=_create_http_auth_adapter(memory_imports.gateway_auth),
                        timeout_seconds=memory_imports.gateway_timeout_seconds,
                    ),
                    compiler=WorkflowCompileLauncher(
                        workflows=workflow_repo,
                        campaigns=workflow_campaign_repo,
                        runs=lambda: app.state.workflow_runs,
                        volundr_factory=app.state.volundr_factory,
                        persona_source=persona_source,
                    ),
                )
                app.state.memory_import_service = memory_import_service
                memory_import_worker = MemoryImportWorker(
                    service=memory_import_service,
                    interval_seconds=memory_imports.poll_seconds,
                )
                await memory_import_worker.start()
                logger.info(
                    "Memory imports: running every %.0fs against %s",
                    memory_imports.poll_seconds,
                    memory_imports.gateway_url,
                )

            # Wire Sleipnir bridge (sleipnir_bus already created above; bridge needs event_bus)
            ting_sleipnir_bridge = None
            if sleipnir_bus is not None:
                from ting.adapters.sleipnir_event_bridge import TingSleipnirBridge  # noqa: PLC0415

                ting_sleipnir_bridge = TingSleipnirBridge(
                    event_bus=event_bus,
                    publisher=sleipnir_bus,
                )
                await ting_sleipnir_bridge.start()
                logger.info(
                    "Ting Sleipnir bridge started: adapter=%s",
                    settings.sleipnir.adapter.rsplit(".", 1)[-1],
                )
            # Store publisher on app.state for route handlers
            app.state.sleipnir_publisher = sleipnir_bus

            # Wire Telegram reply client (shared httpx.AsyncClient)
            from ting.adapters.inbound.rest_telegram_webhook import (
                TelegramReplyClient,
            )

            # Bot token resolution: prefer the explicit settings.telegram.bot_token,
            # fall back to the value stored on the dev-user's MESSAGING integration
            # (slug "telegram") so the seeded credential in
            # integrations.seed_connections doesn't have to be duplicated.
            bot_token = settings.telegram.bot_token
            if not bot_token and settings.auth.allow_anonymous_dev:
                bot_token = await _resolve_dev_telegram_bot_token(
                    integration_repo, credential_store
                )
                if bot_token:
                    logger.info("Telegram bot_token resolved from MESSAGING integration")

            # Bridge the seeded chat_id into notification_subscriptions so the
            # webhook router's inbound auth check passes without any manual
            # SQL or deeplink dance.
            if settings.auth.allow_anonymous_dev:
                await _ensure_telegram_subscription_from_integration(
                    pool, integration_repo, credential_store
                )

            telegram_reply_client = TelegramReplyClient(
                bot_token=bot_token,
                timeout=settings.telegram.reply_timeout,
            )
            app.state.telegram_reply_client = telegram_reply_client

            from ting.adapters.telegram_polling import (  # noqa: PLC0415
                TelegramPollingService,
            )

            telegram_polling: TelegramPollingService | None = None
            if settings.telegram.polling:
                self_url = settings.telegram.polling_self_url
                if not self_url:
                    # Match the platform's bound interface so the in-process
                    # forward succeeds. uvicorn typically binds to a single
                    # NIC, so 127.0.0.1 is unreachable when start-dev pinned
                    # the host to a LAN IP.
                    self_url = (
                        f"http://{settings.local_platform_host}:{settings.local_platform_port}"
                    )
                telegram_polling = TelegramPollingService(
                    bot_token=bot_token,
                    webhook_secret=settings.telegram.webhook_secret,
                    self_url=self_url,
                    timeout=settings.telegram.reply_timeout,
                )
                await telegram_polling.start()
            app.state.telegram_polling = telegram_polling

            # Wire LLM adapter (dynamic adapter pattern)
            from ting.ports.llm import LLMPort as _LLMPort

            llm_cfg = settings.llm
            llm_cls = import_class(llm_cfg.adapter)
            llm_kwargs = resolve_secret_kwargs(llm_cfg.kwargs, llm_cfg.secret_kwargs_env)
            llm_kwargs.setdefault("min_estimate_hours", llm_cfg.min_estimate_hours)
            llm_kwargs.setdefault("max_estimate_hours", llm_cfg.max_estimate_hours)
            if llm_cfg.decomposition_system_prompt:
                llm_kwargs.setdefault(
                    "decomposition_system_prompt", llm_cfg.decomposition_system_prompt
                )
            llm_adapter = llm_cls(**llm_kwargs)
            logger.info("LLM adapter: %s", llm_cfg.adapter.rsplit(".", 1)[-1])

            # Wire Sleipnir publisher into the LLM adapter when both are enabled.
            if sleipnir_bus is not None and hasattr(llm_adapter, "set_publisher"):
                from ting.adapters.bifrost_publisher import BifrostPublisher  # noqa: PLC0415

                bifrost_pub = BifrostPublisher(
                    sleipnir_bus,
                    agent_id=llm_cfg.agent_id,
                )
                llm_adapter.set_publisher(bifrost_pub)
                logger.info("Bifrost publisher wired to Sleipnir")

            async def _resolve_llm() -> _LLMPort:
                return llm_adapter

            app.dependency_overrides[resolve_llm] = _resolve_llm

            # Wire notification service
            channel_factory = NotificationChannelFactory(
                integration_repo,
                credential_store,
                adapters=ConnectionAdapters(settings.shared_integrations.adapters),
            )
            app.state.channel_factory = channel_factory

            subscription_channels = SubscriptionChannelResolver(notification_sub_repo)
            notification_service = NotificationService(
                event_bus=event_bus,
                channel_factory=channel_factory,
                public_origin=public_origin or settings.notification.public_origin,
                subscriptions=subscription_channels,
            )
            app.state.notification_service = notification_service
            if settings.notification.enabled:
                await notification_service.start()

            # Wire review engine (subscribes to run.state_changed events)
            review_engine = ReviewEngine(
                tracker_factory=app.state.tracker_factory,
                volundr_factory=app.state.volundr_factory,
                review_config=settings.review,
                event_bus=event_bus,
                dispatch_service=dispatch_svc,
                saga_repo=saga_repo,
            )
            app.state.review_engine = review_engine
            await review_engine.start()

            # Wire event-driven session completion subscriber
            # Uses VolundrAdapterFactory for per-owner authenticated SSE subscriptions
            subscriber = SessionActivitySubscriber(
                volundr_factory=app.state.volundr_factory,
                tracker_factory=app.state.tracker_factory,
                dispatcher_repo=dispatcher_repo,
                event_bus=event_bus,
                config=settings.watcher,
                review_engine=review_engine,
                sleipnir_publisher=sleipnir_bus,
                workflow_campaign_projector=workflow_campaign_projector,
                attested_review_projector=attested_review_projector,
                workflow_runs=workflow_runs,
            )
            app.state.subscriber = subscriber
            await subscriber.start()

            # Stuck detection for workflow steps (NIU-1181)
            stuck_cfg = settings.workflow_steps.stuck
            stuck_sweeper: StuckStepSweeper | None = None
            if stuck_cfg.enabled:
                stuck_sweeper = StuckStepSweeper(
                    engine=step_engine,
                    runs=workflow_runs,
                    steps=workflow_step_repo,
                    campaigns=workflow_campaign_repo,
                    sessions=step_sessions,
                    definitions=step_definitions,
                    event_bus=event_bus,
                    settings=StuckSettings(
                        pickup_grace_seconds=settings.workflow_steps.pickup_grace_seconds
                    ),
                    interval_seconds=stuck_cfg.sweep_interval_seconds,
                )
                await stuck_sweeper.start()
            app.state.stuck_step_sweeper = stuck_sweeper

            # Wire EventTriggerAdapter (requires Sleipnir subscriber)
            event_trigger_adapter = None
            if settings.event_triggers.enabled and sleipnir_bus is not None:
                from ting.adapters.event_trigger import build_event_trigger_adapter  # noqa: PLC0415

                if not hasattr(sleipnir_bus, "subscribe"):
                    logger.warning(
                        "EventTriggerAdapter: sleipnir adapter does not support subscribe(), "
                        "skipping event trigger setup"
                    )
                else:
                    et_cfg = settings.event_triggers
                    event_trigger_adapter = build_event_trigger_adapter(
                        subscriber=sleipnir_bus,
                        saga_repo=saga_repo,
                        volundr_factory=app.state.volundr_factory,
                        event_bus=event_bus,
                        config=et_cfg,
                        platform_verifier=platform_verifier,
                    )
                    await event_trigger_adapter.start()
                    app.state.event_trigger_adapter = event_trigger_adapter
                    logger.info(
                        "EventTriggerAdapter started: %d rule(s)",
                        len(et_cfg.rules),
                    )

            logger.info("Ting started — database pool ready")
            yield

            # Lifecycle cleanup
            if event_trigger_adapter is not None:
                await event_trigger_adapter.stop()
            if platform_signer is not None:
                await platform_signer.stop()
            if stuck_sweeper is not None:
                await stuck_sweeper.stop()
            await subscriber.stop()
            if ting_sleipnir_bridge is not None:
                await ting_sleipnir_bridge.stop()
            await workflow_campaign_projector.stop()
            if memory_import_worker is not None:
                await memory_import_worker.stop()
            if a2a_push_dispatcher is not None:
                await a2a_push_dispatcher.stop()
            if workflow_execution_worker is not None:
                await workflow_execution_worker.stop()
            await review_engine.stop()
            await notification_service.stop()
            await subscription_channels.close()
            if telegram_polling is not None:
                await telegram_polling.stop()
            await telegram_reply_client.close()
            if guild_registry_client is not None:
                await guild_registry_client.close()
            if hasattr(llm_adapter, "close"):
                await llm_adapter.close()
            logger.info("Ting shutting down")
        # Not shutdown_observability() here: this composition root may share
        # the process with others (mini mode). configure_observability
        # registers an atexit shutdown hook for process-exit cleanup instead.

    app.router.lifespan_context = lifespan
    apply_cors_middleware(app, settings.cors)
    app.add_middleware(
        PATRevocationMiddleware,
        websocket_check_interval=settings.pat.websocket_check_interval,
        enabled=not settings.auth.allow_anonymous_dev,
    )

    @app.middleware("http")
    async def correlation_id_middleware(request: Request, call_next):  # noqa: ANN001
        """Attach a correlation ID to every request."""
        correlation_id = request.headers.get("X-Correlation-ID", str(uuid.uuid4()))
        request.state.correlation_id = correlation_id
        response: Response = await call_next(request)
        response.headers["X-Correlation-ID"] = correlation_id
        return response

    @app.get("/health")
    @app.get("/api/v1/ting/health", include_in_schema=False)
    async def health(request: Request) -> dict[str, Any]:
        body: dict[str, Any] = {"status": "ok", "caps": health_counts()}
        signing = getattr(request.app.state, "mesh_signing", None)
        if signing is not None:
            body["mesh_attestation"] = signing
        return body

    return app


app = create_app()


def main() -> None:  # pragma: no cover
    """Run the Ting API server."""
    import uvicorn

    settings = Settings()

    uvicorn.run(
        "ting.main:app",
        host=settings.server_host,
        port=settings.server_port,
        workers=settings.server_workers,
        access_log=False,
    )


if __name__ == "__main__":  # pragma: no cover
    main()
