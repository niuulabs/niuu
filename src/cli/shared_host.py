"""Application factory for the Niuu shared API."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI

from niuu.adapters.file_setup_state import FileSetupStateStore
from niuu.adapters.inbound.auth import extract_principal
from niuu.adapters.inbound.rest_credentials_settings import create_credentials_settings_router
from niuu.adapters.inbound.rest_integrations_settings import create_integrations_settings_router
from niuu.adapters.inbound.rest_pats import create_pats_router
from niuu.adapters.inbound.rest_realms import create_realms_router
from niuu.adapters.inbound.rest_repos import create_repos_router
from niuu.adapters.inbound.rest_setup import create_setup_router
from niuu.adapters.inbound.rest_workload_delegations import create_workload_delegations_router
from niuu.adapters.outbound.git_registry import create_git_registry, create_provenance_verifier
from niuu.adapters.pat_revocation_middleware import PATRevocationMiddleware
from niuu.adapters.postgres_credential_refresh_lock import PostgresCredentialRefreshLock
from niuu.adapters.postgres_integrations import PostgresIntegrationRepository
from niuu.adapters.postgres_pats import PostgresPATRepository
from niuu.adapters.postgres_realms import PostgresRealmRepository
from niuu.adapters.postgres_workload_delegations import PostgresWorkloadDelegationRepository
from niuu.config import GitConfig, NiuuSettings
from niuu.cors import apply_cors_middleware
from niuu.domain.connection_adapters import ConnectionAdapters
from niuu.domain.services.realm import RealmService
from niuu.domain.services.repo import RepoService
from niuu.domain.services.setup import SetupService
from niuu.service_database import database_pool
from niuu.service_databases import apply_service_database_settings
from niuu.service_integrations import (
    has_seeded_linear_integration,
    seed_configured_integrations,
    seed_linear_integration,
)
from niuu.service_runtime import (
    configure_logging,
    create_authorization_adapter,
    create_credential_store,
    create_identity_adapter,
    create_pat_validator,
    create_storage_adapter,
    create_workload_identity_service,
    release_credential_store,
    seed_development_identity,
)
from niuu.utils import import_class
from personas.adapters.postgres_registry import PostgresPersonaRegistry
from volundr.adapters.inbound.rest_credentials import create_canonical_credentials_router
from volundr.adapters.inbound.rest_features import create_features_router
from volundr.adapters.inbound.rest_integrations import create_canonical_integrations_router
from volundr.adapters.inbound.rest_issues import create_canonical_issues_router
from volundr.adapters.inbound.rest_oauth import create_canonical_oauth_router
from volundr.adapters.inbound.rest_ravn_personas import create_ravn_personas_router
from volundr.adapters.inbound.rest_secrets import create_canonical_secrets_router
from volundr.adapters.inbound.rest_tenants import create_identity_router
from volundr.adapters.inbound.rest_tracker import create_canonical_tracker_router
from volundr.adapters.outbound.config_mcp_servers import ConfigMCPServerProvider
from volundr.adapters.outbound.linear import LinearAdapter
from volundr.adapters.outbound.memory_secrets import InMemorySecretManager
from volundr.adapters.outbound.postgres_credential_enrollments import (
    PostgresCredentialEnrollmentRepository,
)
from volundr.adapters.outbound.postgres_mappings import PostgresMappingRepository
from volundr.adapters.outbound.postgres_tenants import PostgresTenantRepository
from volundr.adapters.outbound.postgres_users import PostgresUserRepository
from volundr.composition_builders import (
    _create_credential_enrollment_runner,
    create_oauth_client_registry,
    create_oauth_token_refresh_service,
    with_oauth_device_runner,
)
from volundr.config import Settings
from volundr.domain.services.credential import CredentialService
from volundr.domain.services.credential_enrollment import (
    CredentialEnrollmentService,
    reconcile_credential_enrollments_loop,
)
from volundr.domain.services.feature import FeatureService
from volundr.domain.services.integration_registry import (
    IntegrationRegistry,
    definitions_from_config,
)
from volundr.domain.services.mount_strategies import SecretMountStrategyRegistry
from volundr.domain.services.oauth_token_refresh import refresh_oauth_tokens_loop
from volundr.domain.services.tenant import TenantService
from volundr.domain.services.tracker import TrackerService
from volundr.domain.services.tracker_factory import TrackerFactory
from volundr.domain.services.user_integration import UserIntegrationService
from volundr.integration_definitions import load_integration_definition_configs

logger = logging.getLogger(__name__)


@asynccontextmanager
async def _realm_database_pool(settings: Settings, shared_pool: Any) -> AsyncGenerator[Any, None]:
    """Yield the pool holding realms: the shared one, unless a host embeds Forge."""
    name = settings.niuu.realm_database
    if not name:
        yield shared_pool
        return
    async with database_pool(settings.database.model_copy(update={"name": name})) as pool:
        yield pool


def _load_settings() -> Settings:
    """Load shared-service settings from YAML and environment."""
    return Settings()


def create_app(
    git_config: GitConfig | None = None,
    settings: Settings | None = None,
) -> FastAPI:
    """Create the Niuu shared FastAPI application.

    Args:
        git_config: Git provider configuration.  When ``None``, loaded
            from the shared YAML / env vars automatically.
        settings: Shared-service settings. When ``None``, loaded from the
            shared YAML / env vars automatically.
    """
    app = FastAPI(
        title="Niuu Shared Services",
        description=(
            "Shared API endpoints — repos, identity, credentials, integrations, tracker,"
            " features, personas, and PATs."
        ),
        version="0.1.0",
    )

    loaded_settings = apply_service_database_settings(settings or _load_settings(), "niuu-shared")
    app.state.settings = loaded_settings
    # Without this only uvicorn's own loggers had a handler: every info line the
    # shared services wrote was dropped, and warnings reached stderr unformatted.
    configure_logging(loaded_settings.logging)

    # Configured and instrumented here, not in lifespan: Starlette builds and
    # caches its middleware stack on the app's first ASGI __call__ (which is
    # also how the lifespan startup event arrives), so instrumenting from
    # inside a lifespan handler has no effect. This host reuses
    # volundr.config.Settings wholesale, so observability.service_name would
    # default to "volundr" unless told otherwise — default_service_name gives
    # it its own identity unless the operator explicitly set
    # observability.service_name in its own config. In mini mode this app and
    # volundr/ting/bifrost's own apps all run as sub-apps of one root app in
    # one process (see niuu/app.py::build_root_app) — configure_observability
    # joins whichever pipeline was configured first (typically the root app's
    # own CLISettings.observability) rather than overwriting it; see its
    # docstring for the join/opt-out/conflict rules.
    from niuu.observability import (
        configure_observability,
        install_uvicorn_log_redaction,
        instrument_fastapi_app,
        instrument_httpx_client,
    )

    telemetry = configure_observability(
        loaded_settings.observability,
        resource_attributes={"service.namespace": "niuu-shared"},
        component="niuu-shared",
        default_service_name="niuu-shared",
    )
    instrument_fastapi_app(app, telemetry, component="niuu-shared")
    install_uvicorn_log_redaction()
    instrument_httpx_client(telemetry)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        cfg = git_config or loaded_settings.git
        git_registry = create_git_registry(cfg)

        async with (
            database_pool(loaded_settings.database) as pool,
            _realm_database_pool(loaded_settings, pool) as realm_pool,
        ):
            user_repository = PostgresUserRepository(pool)
            tenant_repository = PostgresTenantRepository(pool)
            storage_adapter = create_storage_adapter(loaded_settings)
            tenant_service = TenantService(tenant_repository, user_repository)
            identity_adapter = create_identity_adapter(
                loaded_settings,
                user_repository,
                storage=storage_adapter,
                tenant_service=tenant_service,
            )
            await tenant_service.ensure_default_tenant()
            await seed_development_identity(identity_adapter, user_repository)
            app.state.authorization = create_authorization_adapter(loaded_settings)

            pat_repository = PostgresPATRepository(pool)
            pat_validator = create_pat_validator(loaded_settings, pat_repository)
            token_issuer_cls = import_class(loaded_settings.pat.token_issuer_adapter)
            token_issuer = token_issuer_cls(**loaded_settings.pat.token_issuer_kwargs)
            pat_service = import_class(loaded_settings.pat.service_adapter)(
                **loaded_settings.pat.service_kwargs,
                repo=pat_repository,
                token_issuer=token_issuer,
                ttl_days=loaded_settings.pat.ttl_days,
                validator=pat_validator,
                authorization=create_authorization_adapter(loaded_settings),
            )
            credential_store = create_credential_store(loaded_settings)
            credential_service = CredentialService(
                store=credential_store,
                strategies=SecretMountStrategyRegistry(),
                authorization=create_authorization_adapter(loaded_settings),
            )
            mcp_provider = ConfigMCPServerProvider(loaded_settings.mcp_servers)
            secret_manager = InMemorySecretManager()
            integration_repo = PostgresIntegrationRepository(pool)
            integration_registry = IntegrationRegistry(
                definitions_from_config(
                    [
                        definition.model_dump()
                        for definition in load_integration_definition_configs(
                            loaded_settings.integrations
                        )
                    ]
                )
            )
            connection_adapters = ConnectionAdapters.declared_by(
                integration_registry.list_definitions(),
                loaded_settings.integrations.seed_connections,
            )
            tracker_factory = TrackerFactory(credential_store, connection_adapters)
            # Repositories come from the person's own connections (the accounts
            # added in the wizard), not only from git instances in config.
            user_integration_service = UserIntegrationService(
                shared_git_providers=git_registry.providers,
                integration_repo=integration_repo,
                integration_registry=integration_registry,
                credential_store=credential_store,
                adapters=connection_adapters,
            )
            repo_service = RepoService(
                git_registry,
                user_integration=user_integration_service,
                provenance_verifier=create_provenance_verifier(cfg.provenance),
            )
            oauth_clients = create_oauth_client_registry(
                loaded_settings,
                credential_store=credential_store,
                integration_registry=integration_registry,
            )
            await oauth_clients.load()
            credential_enrollment_service = CredentialEnrollmentService(
                repository=PostgresCredentialEnrollmentRepository(pool),
                runner=with_oauth_device_runner(
                    _create_credential_enrollment_runner(loaded_settings),
                    oauth_clients,
                    integration_registry,
                ),
                integration_repository=integration_repo,
                integration_registry=integration_registry,
                credential_store=credential_store,
            )
            mapping_repository = PostgresMappingRepository(pool)
            default_tracker = None

            if loaded_settings.integrations.seed_connections:
                await seed_configured_integrations(
                    integration_repo=integration_repo,
                    credential_store=credential_store,
                    settings=loaded_settings,
                )
                logger.info(
                    "Seeded %d integration connection(s) from config",
                    len(loaded_settings.integrations.seed_connections),
                )

            if (
                loaded_settings.linear.enabled
                and loaded_settings.linear.api_key
                and not has_seeded_linear_integration(loaded_settings)
            ):
                await seed_linear_integration(
                    integration_repo,
                    credential_store,
                    api_key=loaded_settings.linear.api_key,
                )
                logger.info("Linear integration seeded from config")

            if loaded_settings.linear.enabled and loaded_settings.linear.api_key:
                default_tracker = LinearAdapter(api_key=loaded_settings.linear.api_key)

            tracker_service = TrackerService(
                default_tracker,
                mapping_repository,
                integration_repo=integration_repo,
                tracker_factory=tracker_factory,
            )

            feature_configs = list(loaded_settings.features)
            if loaded_settings.local_mounts.mini_mode:
                mini_disabled = {"terminal", "code"}
                for feature_config in feature_configs:
                    if feature_config.key in mini_disabled:
                        feature_config.default_enabled = False
            feature_service = FeatureService(pool, feature_configs)

            app.state.git_registry = git_registry
            app.state.repo_service = repo_service
            app.state.identity = identity_adapter
            app.state.storage = storage_adapter
            app.state.pat_validator = pat_validator
            app.state.pat_service = pat_service
            workload_delegations = PostgresWorkloadDelegationRepository(pool)
            app.state.workload_delegations = workload_delegations
            app.state.workload_identity_service = create_workload_identity_service(
                loaded_settings.workload_identity, delegations=workload_delegations
            )
            app.state.persona_registry = PostgresPersonaRegistry(pool)

            app.state.realm_service = RealmService(PostgresRealmRepository(realm_pool))
            app.include_router(
                create_realms_router(
                    extract_principal,
                    stream_interval_seconds=loaded_settings.realm_detail_stream_interval_seconds,
                )
            )
            app.include_router(create_repos_router(repo_service))
            app.include_router(create_identity_router(tenant_service))
            app.include_router(create_pats_router(extract_principal, prefix="/api/v1/tokens"))
            app.include_router(
                create_workload_delegations_router(extract_principal, prefix="/api/v1/tokens")
            )
            app.include_router(create_credentials_settings_router())
            app.include_router(create_credentials_settings_router("/api/v1/niuu/credentials"))
            app.include_router(create_canonical_credentials_router(credential_service))
            app.include_router(
                create_canonical_credentials_router(
                    credential_service,
                    prefix="/api/v1/niuu/credentials",
                )
            )
            app.include_router(create_canonical_secrets_router(mcp_provider, secret_manager))
            app.include_router(
                create_canonical_secrets_router(
                    mcp_provider,
                    secret_manager,
                    prefix="/api/v1/niuu/credentials",
                )
            )
            app.include_router(create_integrations_settings_router())
            app.include_router(
                create_canonical_integrations_router(
                    integration_repo,
                    tracker_factory,
                    registry=integration_registry,
                    credential_store=credential_store,
                    credential_enrollment_service=credential_enrollment_service,
                    oauth_clients=oauth_clients,
                    mcp_internal_hosts=loaded_settings.oauth.mcp_internal_hosts,
                )
            )
            app.include_router(
                create_canonical_integrations_router(
                    integration_repo,
                    tracker_factory,
                    prefix="/internal/api/v1/integrations",
                    registry=integration_registry,
                    credential_store=credential_store,
                    credential_enrollment_service=credential_enrollment_service,
                    oauth_clients=oauth_clients,
                    mcp_internal_hosts=loaded_settings.oauth.mcp_internal_hosts,
                )
            )
            app.include_router(
                create_canonical_oauth_router(
                    oauth_config=loaded_settings.oauth,
                    integration_registry=integration_registry,
                    credential_store=credential_store,
                    integration_repo=integration_repo,
                    oauth_clients=oauth_clients,
                    credential_lock=PostgresCredentialRefreshLock(pool),
                )
            )
            app.include_router(create_canonical_tracker_router(tracker_service=tracker_service))
            app.include_router(create_canonical_issues_router(integration_repo, tracker_factory))
            app.include_router(create_features_router(feature_service))
            app.include_router(create_ravn_personas_router())

            host_config = NiuuSettings().host

            async def _database_probe() -> bool:
                return await pool.fetchval("SELECT 1") == 1

            setup_service = SetupService(
                FileSetupStateStore(path=host_config.setup_state_file),
                enabled=host_config.setup_enabled,
                mode=host_config.setup_mode or host_config.platform_mode,
                host_facts_file=host_config.host_facts_file,
                database_probe=_database_probe,
            )
            app.state.setup_service = setup_service
            stack_control = None
            if host_config.stack_dir:
                from cli.services.stack_control import DockerStackController

                stack_control = DockerStackController(stack_dir=host_config.stack_dir)
            app.include_router(create_setup_router(setup_service, stack=stack_control))

            enrollment_reconcile_task = asyncio.create_task(
                reconcile_credential_enrollments_loop(credential_enrollment_service)
            )
            token_refresh_task = None
            if (
                loaded_settings.local_mounts.mini_mode
                and loaded_settings.oauth.mini_mode_refresh_enabled
            ):
                token_refresh_task = asyncio.create_task(
                    refresh_oauth_tokens_loop(
                        create_oauth_token_refresh_service(
                            integration_repository=integration_repo,
                            integration_registry=integration_registry,
                            credential_store=credential_store,
                            oauth_clients=oauth_clients,
                        )
                    )
                )
            try:
                yield
            finally:
                if token_refresh_task is not None:
                    token_refresh_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await token_refresh_task
                enrollment_reconcile_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await enrollment_reconcile_task
                release_credential_store(loaded_settings)
                await git_registry.close()
                # Not shutdown_observability() here: this host runs alongside
                # volundr/ting/bifrost in mini mode. configure_observability
                # registers an atexit shutdown hook for process-exit cleanup.

    app.router.lifespan_context = lifespan

    apply_cors_middleware(app, loaded_settings.cors)
    app.add_middleware(
        PATRevocationMiddleware,
        websocket_check_interval=loaded_settings.pat.websocket_check_interval,
    )
    # Wire compression (2026-07-12) — see niuu.gzip_sse for the numbers + SSE safety.
    from niuu.gzip_sse import SSESafeGZipMiddleware

    app.add_middleware(SSESafeGZipMiddleware, minimum_size=4096)

    @app.get("/health", tags=["Health"])
    async def health_check() -> dict[str, str]:
        return {"status": "healthy"}

    return app


app = create_app()
