"""Domain services for session management."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import NAMESPACE_URL, UUID, uuid5

try:
    from sleipnir.domain.catalog import volundr_session_failed as _catalog_failed
    from sleipnir.domain.catalog import volundr_session_started as _catalog_started
except ImportError:
    _catalog_started = None  # type: ignore[assignment]
    _catalog_failed = None  # type: ignore[assignment]

from credentials.ports import MCPServerProvider
from niuu.cap_telemetry import record_degraded
from niuu.domain.model_runtime import normalize_model_vendor
from niuu.domain.models import is_push_device
from niuu.domain.reasoning import MODEL_EFFORTS, validate_effort
from niuu.domain.services.forge_session_token import (
    ForgeSessionTokenService,
    IssuedForgeSessionToken,
    new_launch_id,
)
from niuu.domain.services.token_scope import FORGE_SESSION_TOKEN_USE
from niuu.domain.session_description import SessionDescriptionPatch
from niuu.forge_mcp.credentials import grants_from_scopes, normalize_grants
from niuu.forge_mcp.models import ForgeMcpGrant
from sleipnir.domain.catalog import volundr_session_forge_mcp_grants_changed
from volundr.domain.execution_catalog import (
    ExecutionCatalogError,
    ExecutionSelectionError,
    HostPlacementError,
)
from volundr.domain.launch_env import LAUNCH_ENV_KEY, LaunchEnvRule, validate_launch_env
from volundr.domain.models import (
    HOSTED_LAUNCH_KEY,
    CleanupTarget,
    CommunicationRoute,
    EventType,
    GitSource,
    HostedLaunch,
    IntegrationConnection,
    IntegrationType,
    LocalMountSource,
    Principal,
    RealtimeEvent,
    Session,
    SessionActivityState,
    SessionSource,
    SessionSpec,
    SessionStatus,
    TenantRole,
    _merge_pod_specs,
    require_workload_type_available,
)
from volundr.domain.ports import (
    AuthorizationPort,
    ChronicleRepository,
    CommunicationRouteRepository,
    EventBroadcaster,
    HostedMemberLaunch,
    HostedUnitError,
    IntegrationRepository,
    LaunchSpecProvider,
    PodManager,
    Resource,
    SessionCapacity,
    SessionCommunicationPort,
    SessionContext,
    SessionContribution,
    SessionContributor,
    SessionExecutionResolver,
    SessionRepository,
    SessionSpanRepository,
    StoragePort,
    UnitMemberContext,
)
from volundr.domain.presented_files import PresentedFileStore
from volundr.domain.project_memory import (
    MIMIR_SERVER_PREFIX,
    ProjectMemoryResolver,
    has_derived,
    merge_memory,
    offers_facts,
    with_memory_instructions,
)
from volundr.domain.projects import SessionCoordination
from volundr.domain.secret_request_ports import SessionSecretCleanup
from volundr.domain.services.forge_session_launch import (
    REVOKED_STATUSES,
    ForgeMcpGrantChangeRefusedError,
    ForgeMcpGrantEscalationError,
    ForgeMcpGrants,
    ForgeSessionCredentialRefusedError,
    ForgeSessionCredentialUnavailableError,
    credential_launch_of,
    grants_in,
    launch_grants_of,
    launch_id_of,
    launch_spec_grants,
    stored_grant_values,
    with_forge_mcp,
    without_forge_mcp,
)
from volundr.domain.services.launch_spec import require_system_spec
from volundr.domain.services.session_mcp_servers import (
    MCPServerHostError,
    catalogue_entries,
    catalogue_servers,
    with_server_host_tags,
    with_server_instructions,
)
from volundr.domain.services.session_startup import SessionStartupRecorder
from volundr.domain.session_changes import SessionChanges
from volundr.domain.session_connections import (
    RESOLVED_CONNECTIONS_KEY,
    connections_from_records,
    resolved_connections_of,
    with_resolved_connections,
    without_resolved_connections,
)
from volundr.domain.session_icons import SessionIconImages
from volundr.domain.session_initial_prompt import (
    initial_prompt_of,
    initial_prompt_sender_of,
    with_initial_prompt,
    without_initial_prompt,
)
from volundr.domain.session_launch_facts import LAUNCH_FACTS_KEY, without_launch_facts
from volundr.domain.session_launch_spec import (
    launch_spec_of,
    with_launch_spec,
    without_launch_spec,
)
from volundr.domain.session_read_state import SessionReadState, SessionReadStateChange
from volundr.domain.session_resize import (
    RESOURCE_CONFIG_KEY,
    SESSION_CONTAINER,
    ResizeRefusedError,
    ResizeRequest,
    ResizeResult,
    ResizeState,
    validate_request,
)
from volundr.domain.session_runtimes import (
    SessionRuntimeOffer,
    requested_grants,
    requested_host_selector,
)
from volundr.domain.voice_runner import (
    VOICE_RUNNER,
    InvalidLaunchSpecError,
    launch_spec_grant_names,
    refuse_registry_voice_runner,
    requested_launch_spec,
)
from volundr.ports.workflow_execution_credentials import ExecutionCredentialProjectionPort

if TYPE_CHECKING:
    from niuu.ports.session_proxy import SessionProxyTarget
    from niuu.ports.user_integration import UserIntegrationPort
    from sleipnir.ports.audit import AuditRepository
    from volundr.adapters.outbound.git_registry import GitProviderRegistry
    from volundr.domain.notification_ports import NotificationRecorder
    from volundr.domain.services.mesh_identity import MeshIdentityRetirer

logger = logging.getLogger(__name__)

#: The window ``worked_seconds_24h`` covers; its length is the field's definition.
WORKED_WINDOW = timedelta(hours=24)


def _sanitize_log(value: object) -> str:
    """Sanitize a value for safe log output (prevent log injection)."""
    return str(value).replace("\n", "\\n").replace("\r", "\\r")


def _is_workflow_child_local_mount(session: Session, workload_config: dict) -> bool:
    """Identify isolated workflow-child workspaces that need no Forge credential."""
    if not isinstance(session.source, LocalMountSource):
        return False
    provenance = workload_config.get("provenance")
    return isinstance(provenance, dict) and isinstance(provenance.get("workflow_execution"), dict)


class SessionNotFoundError(Exception):
    """Raised when a session is not found."""

    def __init__(self, session_id: UUID):
        self.session_id = session_id
        super().__init__(f"Session not found: {session_id}")


class SessionCapacityError(Exception):
    """Raised when the runtime has no free session slot.

    The message carries the numbers and the runtime's own remedy (where the
    limit is raised), because the person who sees it is the one who has to
    decide between stopping a session and raising the cap.
    """

    def __init__(self, capacity: SessionCapacity):
        self.capacity = capacity
        super().__init__(
            f"No session slot is free: {capacity.active} of {capacity.limit} sessions are "
            f"running on this host. Stop or archive a session, or {capacity.remedy}."
        )


class SessionStateError(Exception):
    """Raised when a session operation is invalid for current state."""

    def __init__(self, session_id: UUID, operation: str, current_status: SessionStatus):
        self.session_id = session_id
        self.operation = operation
        self.current_status = current_status
        super().__init__(
            f"Cannot {operation} session {session_id}: current status is {current_status.value}"
        )


class SessionAccessDeniedError(Exception):
    """Raised when a principal lacks permission to access a session."""

    def __init__(self, session_id: UUID, user_id: str):
        self.session_id = session_id
        self.user_id = user_id
        super().__init__(f"Access denied: user {user_id} cannot access session {session_id}")


class RepoValidationError(Exception):
    """Raised when repository validation fails."""

    def __init__(self, repo: str, reason: str):
        self.repo = repo
        self.reason = reason
        super().__init__(f"Repository validation failed for '{repo}': {reason}")


def _refuse_foreign_connections(
    session: Session,
    principal: Principal,
    connections: list[IntegrationConnection],
    source: str,
) -> None:
    """Refuse a connection another Forge sent that this launch has no claim to.

    A record from another Forge may name only the owner's own connections and those of
    the project the new session joins, whose membership the create route checked here.
    """
    project_id = session.coordination.project_id if session.coordination else None
    own_project = str(project_id) if project_id else None
    for connection in connections:
        if connection.project_id:
            foreign = connection.project_id != own_project
        else:
            foreign = connection.owner_id != principal.user_id
        if foreign:
            raise ValueError(
                f"{source.capitalize()} was sent with a connection of another person or "
                f"project: {connection.id}"
            )
        # The name becomes part of a path in the credential store.
        name = connection.credential_name
        if "/" in name or name in (".", ".."):
            raise ValueError(
                f"{source.capitalize()} was sent with a connection whose credential name "
                f"is not a plain name: {connection.id}"
            )


def _refuse_unknown_adapters(
    connections: list[IntegrationConnection], adapters: Mapping[str, str], source: str
) -> None:
    """Refuse a connection from another Forge whose class is not in this Forge's catalogue.

    The adapter is imported and built in this process, so the signer may not choose it.
    """
    for connection in connections:
        if connection.adapter and adapters.get(connection.slug) != connection.adapter:
            raise ValueError(
                f"{source.capitalize()} was sent with connection {connection.id}, whose "
                f"adapter this Forge's integration catalogue does not have for "
                f"{connection.slug!r}"
            )


class SessionService:
    """Service for managing coding sessions."""

    def __init__(
        self,
        repository: SessionRepository,
        pod_manager: PodManager,
        git_registry: GitProviderRegistry | None = None,
        validate_repos: bool = True,
        broadcaster: EventBroadcaster | None = None,
        launch_spec_provider: LaunchSpecProvider | None = None,
        mcp_server_provider: MCPServerProvider | None = None,
        authorization: AuthorizationPort | None = None,
        contributors: list[SessionContributor] | None = None,
        provisioning_timeout: float = 300.0,
        provisioning_initial_delay: float = 5.0,
        startup_poll_seconds: float = 2.0,
        integration_repo: IntegrationRepository | None = None,
        storage: StoragePort | None = None,
        chronicle_repository: ChronicleRepository | None = None,
        sleipnir_publisher: object | None = None,
        communication_route_repository: CommunicationRouteRepository | None = None,
        session_communication_port: SessionCommunicationPort | None = None,
        runtime_backend: str = "kubernetes",
        execution_resolver: SessionExecutionResolver | None = None,
        public_origin: str = "http://localhost:8080",
        span_repository: SessionSpanRepository | None = None,
        notification_recorder: NotificationRecorder | None = None,
        forge_session_tokens: ForgeSessionTokenService | None = None,
        forge_mcp_default_grants: Iterable[ForgeMcpGrant | str] = (),
        forge_mcp_role_grants: Mapping[str, Iterable[ForgeMcpGrant | str]] | None = None,
        audit_repository: AuditRepository | None = None,
        user_integration: UserIntegrationPort | None = None,
        presented_file_store: PresentedFileStore | None = None,
        forge_session_projection: ExecutionCredentialProjectionPort | None = None,
        secret_cleanup: SessionSecretCleanup | None = None,
        mesh_identity: MeshIdentityRetirer | None = None,
        project_memory: ProjectMemoryResolver | None = None,
        runtime_providers: Mapping[str, Iterable[str]] | None = None,
        default_definition: str = "",
        integration_vendors: Mapping[str, str] | None = None,
        launch_env_rules: Mapping[str, LaunchEnvRule] | None = None,
        integration_adapters: Mapping[str, str] | None = None,
        voice_runner_grants: Iterable[ForgeMcpGrant | str] = (),
    ):
        if forge_session_projection is not None and not forge_session_projection.supports(
            runtime_backend
        ):
            raise ValueError(
                "forge_mcp.session_tokens.projection_adapter does not support runtime "
                f"backend {runtime_backend!r}; configure a projection for that backend"
            )
        self._repository = repository
        # Which model vendors each session definition runs (its compatible_providers; empty
        # means any) and which vendor each model sign-in serves (its definition's
        # model_vendor), so a launch attaches only the sign-ins its runtime can use.
        self._runtime_providers = {
            key: frozenset(normalize_model_vendor(v) for v in vendors)
            for key, vendors in (runtime_providers or {}).items()
        }
        self._default_definition = default_definition
        self._integration_vendors = {
            slug: normalize_model_vendor(vendor)
            for slug, vendor in (integration_vendors or {}).items()
            if vendor
        }
        # The Forge MCP grants a voiceRunner launch spec carries (LEX-3002).
        self._voice_runner_grants = tuple(
            grant.value for grant in normalize_grants(voice_runner_grants)
        )
        self._launch_env_rules: dict[str, LaunchEnvRule] = dict(launch_env_rules or {})
        self._reported_orphan_slots: set[str] = set()
        #: Catalogue slug to adapter class: all a connection from another Forge may name.
        self._integration_adapters = dict(integration_adapters or {})
        self._presented_file_store = presented_file_store
        self._secret_cleanup = secret_cleanup
        self._mesh_identity = mesh_identity
        self._project_memory = project_memory
        self._pod_manager = pod_manager
        self._git_registry = git_registry
        self._user_integration = user_integration
        self._validate_repos = validate_repos
        self._broadcaster = broadcaster
        self._launch_spec_provider = launch_spec_provider
        self._mcp_server_provider = mcp_server_provider
        self._authorization = authorization
        self._contributors = contributors or []
        self._provisioning_timeout = provisioning_timeout
        self._provisioning_initial_delay = provisioning_initial_delay
        self._provisioning_tasks: dict[UUID, asyncio.Task] = {}
        #: Unit roots this process is starting with their members (``unit_starting``): from
        #: the moment the members are marked STARTING until the root's own start task exists.
        self._units_starting: set[UUID] = set()
        # Who started each running unit: its members' specs are built for that principal
        # whenever the pod manager asks for them (at the unit's start, and to start one
        # member again). Forgotten when the unit stops.
        self._unit_principals: dict[UUID, Principal | None] = {}
        self._startup = SessionStartupRecorder(
            repository, pod_manager, broadcaster, startup_poll_seconds
        )
        self._integration_repo = integration_repo
        self._storage = storage
        self._chronicle_repository = chronicle_repository
        self._sleipnir_publisher = sleipnir_publisher
        self._communication_route_repository = communication_route_repository
        self._session_communication_port = session_communication_port
        self._span_repository = span_repository
        self._notification_recorder = notification_recorder
        self._forge_session_tokens = forge_session_tokens
        self._forge_session_projection = forge_session_projection
        self._forge_mcp_default_grants = frozenset(normalize_grants(forge_mcp_default_grants))
        self._forge_mcp_role_grants = {
            role: frozenset(normalize_grants(grants))
            for role, grants in (forge_mcp_role_grants or {}).items()
        }
        self._audit_repository = audit_repository
        self._runtime_backend = runtime_backend
        self._execution_resolver = execution_resolver
        normalized_public_origin = public_origin.rstrip("/")
        if normalized_public_origin.startswith("https://"):
            self._public_ws_origin = "wss://" + normalized_public_origin.removeprefix("https://")
        elif normalized_public_origin.startswith("http://"):
            self._public_ws_origin = "ws://" + normalized_public_origin.removeprefix("http://")
        else:
            self._public_ws_origin = normalized_public_origin

    async def create_session(
        self,
        name: str,
        model: str,
        source: SessionSource | None = None,
        launch_spec: str | None = None,
        launch_spec_id: UUID | None = None,
        principal: Principal | None = None,
        workspace_id: UUID | None = None,
        tracker_issue_id: str | None = None,
        issue_tracker_url: str | None = None,
        origin: str = "volundr",
        external_session_id: str | None = None,
        coordination: SessionCoordination | None = None,
        session_id: UUID | None = None,
        project_context: str = "",
        description: SessionDescriptionPatch | None = None,
    ) -> Session:
        """Create a new session.

        Args:
            name: Session name.
            model: Model identifier.
            source: Workspace source (git or local_mount). Defaults to empty GitSource.
            launch_spec: Optional system launch spec name. When provided, its
                repos/model fill in defaults for source and model if not
                explicitly provided.
            launch_spec_id: Optional user launch spec id to associate with the session.
            principal: Authenticated identity. When provided, sets owner_id
                and tenant_id on the session.
            origin: Where the session originated (volundr, claude, codex).
            external_session_id: Native CLI session id for imported sessions.
            description: Optional seeded short/long description (already normalized).

        Returns:
            Created session.

        Raises:
            RepoValidationError: If repository validation is enabled and fails.
        """
        if source is None:
            source = GitSource()

        # Resolve launch-spec defaults when a launch spec is specified
        if launch_spec:
            spec = require_system_spec(self._launch_spec_provider, launch_spec)
            logger.info("Applying launch spec: %s", _sanitize_log(launch_spec))
            # Use first repo from the spec if caller didn't provide one
            if isinstance(source, GitSource) and not source.repo and spec.repos:
                first_repo = spec.repos[0]
                source = GitSource(
                    repo=first_repo.get("url", ""),
                    branch=first_repo.get("branch", source.branch or "main"),
                )
            # Use model from the spec directly
            if not model and spec.model:
                model = spec.model

        repo = source.repo if isinstance(source, GitSource) else ""

        logger.info(
            "Creating session: name=%s, model=%s, source_type=%s, repo=%s",
            _sanitize_log(name),
            _sanitize_log(model),
            _sanitize_log(source.type),
            _sanitize_log(repo),
        )
        logger.debug(
            "Session creation config: git_registry=%s, validate_repos=%s",
            "configured" if self._git_registry else "not configured",
            self._validate_repos,
        )

        if isinstance(source, GitSource) and repo and self._validate_repos:
            await self._validate_repository(repo, principal)

        session = Session(
            **({"id": session_id} if session_id else {}),
            coordination=coordination,
            name=name,
            model=model,
            source=source,
            launch_spec_id=launch_spec_id,
            owner_id=principal.user_id if principal else None,
            actor_id=(principal.actor or None) if principal else None,
            tenant_id=principal.tenant_id if principal else None,
            workspace_id=workspace_id,
            tracker_issue_id=tracker_issue_id,
            issue_tracker_url=issue_tracker_url,
            origin=origin,
            external_session_id=external_session_id,
            workload_config={"project_context": project_context} if project_context else {},
        )
        if description is not None:
            seeded = {k: v for k, v in description.changes().items() if v is not None}
            stamps = {f"{name}_updated_at": session.created_at for name in seeded}
            session = session.model_copy(update={**seeded, **stamps})
        await self._check_access(session, principal, "create")
        created = await self._repository.create(session)

        if self._broadcaster is not None:
            await self._broadcaster.publish_session_created(created)

        return created

    async def _validate_repository(self, repo: str, principal: Principal | None = None) -> None:
        """Validate deployments with the owner's integration, as repository browsing does."""
        if (
            self._runtime_backend in {"kubernetes", "openshell"}
            and principal is not None
            and self._user_integration is not None
        ):
            provider = await self._user_integration.find_git_provider_for(repo, principal.user_id)
        elif self._git_registry is not None:
            provider = self._git_registry.get_provider(repo)
        else:
            logger.debug("Skipping repo validation: no git registry configured")
            return

        if provider is None:
            raise RepoValidationError(repo, "no git provider supports this repository URL")
        if not await provider.validate_repo(repo):
            raise RepoValidationError(repo, "repository does not exist or is not accessible")
        logger.info(
            "Repository validation successful for %s (provider: %s)",
            _sanitize_log(repo),
            provider.name,
        )

    async def require_access(
        self, session_id: UUID, principal: Principal | None, action: str
    ) -> None:
        """``_check_access`` by id, on the stored row (no pod reconcile).

        Raises:
            SessionNotFoundError: No such session.
            SessionAccessDeniedError: The principal lacks permission.
        """
        session = await self._repository.get(session_id)
        if session is None:
            raise SessionNotFoundError(session_id)
        await self._check_access(session, principal, action)

    async def _check_access(
        self,
        session: Session,
        principal: Principal | None,
        action: str = "read",
    ) -> None:
        """Verify principal has access to the session via AuthorizationPort.

        Configured authorization requires a principal. Internal lifecycle
        operations use private methods after establishing their own preconditions.

        Raises:
            SessionAccessDeniedError: If the principal lacks permission.
        """
        if self._authorization is None:
            return
        if principal is None:
            raise SessionAccessDeniedError(session.id, "unauthenticated")

        resource = Resource(
            kind="session",
            id=str(session.id),
            attr={
                "owner_id": session.owner_id,
                "tenant_id": session.tenant_id,
            },
        )

        if not await self._authorization.is_allowed(principal, action, resource):
            raise SessionAccessDeniedError(session.id, principal.user_id)

    async def get_session(self, session_id: UUID) -> Session | None:
        """Get a session by ID."""
        return await self._repository.get(session_id)

    async def broker_target(self, session: Session) -> SessionProxyTarget | None:
        """Where Forge reaches the session's broker, when not at its chat endpoint."""
        return await self._pod_manager.broker_target(session)

    async def server_broker_target(self, session: Session) -> SessionProxyTarget | None:
        """Where Forge reaches the broker with no user credential; see the pod manager."""
        return await self._pod_manager.server_broker_target(session)

    async def get_many_sessions(self, session_ids: list[UUID]) -> dict[UUID, Session]:
        """Batch-fetch sessions by ID. Returns only the ones that exist."""
        return await self._repository.get_many(session_ids)

    async def list_project_sessions(self, project_ids: list[UUID], tenant_id: str) -> list[Session]:
        """Sessions of *tenant_id* attached to any of the projects, without access checks.

        Callers decide what the caller may do with them (room role through project
        membership); this is a lookup, not an authorization.
        """
        return await self._repository.list_by_project(project_ids, tenant_id)

    async def list_workflow_run_sessions(self, run_ids: list[str]) -> list[Session]:
        """Sessions of the workflow runs, across tenants, oldest first, without access checks.

        A lookup for the memory routes, which scope the answer to their caller themselves.
        """
        return await self._repository.list_by_workflow_runs(run_ids)

    async def with_read_states(
        self, sessions: list[Session], principal: Principal | None
    ) -> list[Session]:
        if principal is None or not sessions:
            return sessions
        states = await self._repository.get_read_states([s.id for s in sessions], principal.user_id)
        return [s.model_copy(update={"read_state": states.get(s.id)}) for s in sessions]

    async def changes_since(self, cursor: int, principal: Principal | None) -> SessionChanges:
        """Sessions written since *cursor*, counting the principal's own read state.

        The ids are not access-checked: callers intersect them with what the
        principal may list, so they never reveal a session on their own.
        """
        reader_id = principal.user_id if principal is not None else None
        return await self._repository.changes_since(cursor, reader_id)

    async def get_read_state(self, session_id: UUID, reader_id: str) -> SessionReadState:
        """*reader_id*'s read state of a session the caller has already authorized.

        Whoever may read the session's transcript has a read state of it: the owner,
        admins and tenant viewers ("read") and the people in its room ("read_room"),
        so ``ForgeService`` checks both before calling this.
        """
        states = await self._repository.get_read_states([session_id], reader_id)
        if session_id not in states:
            raise SessionNotFoundError(session_id)
        return states[session_id]

    async def change_read_state(
        self,
        session_id: UUID,
        change: SessionReadStateChange,
        reader_id: str,
    ) -> SessionReadState:
        """Change *reader_id*'s read state of a session the caller has already authorized."""
        state = await self._repository.change_read_state(session_id, reader_id, change)
        await self.notify_read_state_changed(session_id, reader_id=reader_id)
        return state

    async def notify_read_state_changed(
        self, session_id: UUID, *, reader_id: str | None = None
    ) -> None:
        if self._broadcaster is None:
            return
        session = await self._repository.get(session_id)
        if session is None:
            return
        # Hint only: no reader's private marker is exposed to another reader. Consumers
        # re-read the authorized projection. Finals use the owner-scoped fleet route.
        await self._broadcaster.publish(
            RealtimeEvent(
                type=EventType.SESSION_READ_STATE,
                data={
                    "session_id": str(session_id),
                    "owner_id": reader_id or session.owner_id or "",
                },
                timestamp=datetime.now(UTC),
            )
        )

    async def notify_usage_changed(self, session_id: UUID) -> None:
        """Publish the persisted usage summary through the existing session stream."""
        if self._broadcaster is None:
            return
        session = await self._repository.get(session_id)
        if session is not None:
            await self._broadcaster.publish_session_updated(session)

    async def update_activity(
        self,
        session_id: UUID,
        state: SessionActivityState,
        metadata: dict,
        state_since: datetime | None = None,
        turn_started_at: datetime | None = None,
    ) -> Session:
        """Update a session's activity state and broadcast an SSE event.

        ``state_since`` is the broker-stamped UTC timestamp of when the session
        entered ``state`` (None for older brokers that don't report it). It is
        persisted and re-broadcast so clients can render an accurate elapsed
        time without re-deriving it from event arrival.

        ``turn_started_at`` is the broker-stamped UTC timestamp of when the
        CURRENT turn started (the prompt instant), stable across intra-turn
        state flips; None when no turn is in flight OR the broker is too old to
        report it. An unstamped heartbeat retains the known current turn;
        idle/stopped/error always clear it. No artificial turn start is invented;
        clients use ``state_since`` when the turn start is unknown.

        The notification feed is settled (a new request recorded, a settled one's
        attention items retired) BEFORE the report is persisted. Both operations are
        idempotent, so when either fails the report fails with it: the session keeps
        its previous state, the broker sees the rejection, and its retry of the
        unacknowledged report re-derives the same transition and repeats them.

        Raises SessionNotFoundError if the session doesn't exist.
        """
        stored = await self._repository.get(session_id)
        if stored is None:
            raise SessionNotFoundError(session_id)
        # Mutate a copy: nothing about this report may stick unless it is persisted.
        session = stored.model_copy()

        # The broker rides the CLI/agent conversation id on activity reports.
        # Persist it as a first-class field (so the session can be resumed after
        # a stop) and keep it OUT of activity_metadata, which is clobbered below.
        cli_session_id = metadata.pop("cli_session_id", None)
        if cli_session_id and cli_session_id != session.cli_session_id:
            session.cli_session_id = cli_session_id

        # Capture the prior attention context BEFORE we overwrite it, so we can
        # tell a fresh "needs the user" transition from a repeated report.
        previous_state = session.activity_state
        previous_request_id = (session.activity_metadata or {}).get("request_id")

        # Ignore delayed reports before mutating any fields or emitting an SSE event.
        if (
            state_since
            and session.activity_state_since
            and state_since < session.activity_state_since
        ):
            return session
        same_bucket = previous_state == state or (
            previous_state is not None and previous_state.is_busy and state.is_busy
        )
        previous_since = session.activity_state_since
        previous_turn = session.turn_started_at
        session.activity_state = state
        # The broker stamps state_since only on a real change; fall back to "now"
        # when an older broker omits it so the field is never null for a live
        # session that just transitioned.
        session.activity_state_since = (
            state_since or (previous_since if same_bucket else None) or datetime.now(UTC)
        )
        # Preserve a known anchor on old-broker heartbeats, clear it on turn end.
        session.turn_started_at = (
            None
            if state
            in (SessionActivityState.IDLE, SessionActivityState.STOPPED, SessionActivityState.ERROR)
            else turn_started_at or (previous_turn if same_bucket else None)
        )
        session.activity_metadata = metadata
        startup_failed = False
        if state is SessionActivityState.ERROR:
            message = str(metadata.get("error") or metadata.get("message") or "").strip()
            session.error = message or "Workflow agent failed"
            # A broker that cannot start (its harness refuses the session's persona, its
            # configured mesh never came up) says so: a session still coming up has then
            # failed, as its readiness wait would conclude only at its deadline.
            startup_failed = metadata.get("startup_failed") is True and stored.status in (
                SessionStatus.PROVISIONING,
                SessionStatus.STARTING,
            )
            if startup_failed:
                session.status = SessionStatus.FAILED
        # Treat each activity report as a liveness heartbeat so the reconciler can
        # tell a live-but-idle session from one whose broker has died.
        session.last_active = datetime.now(UTC)
        # A heartbeat is PROOF OF LIFE — a lingering liveness verdict is now
        # demonstrably false, so clear it (only liveness errors: real failure
        # records from other paths must stay visible).
        if session.error and session.error.startswith("liveness:"):
            session.error = None
        is_new_attention = self._is_new_attention_request(
            state, previous_state, metadata, previous_request_id
        )
        await self._settle_attention_feed(session, previous_state, metadata, is_new_attention)
        updated = await self._repository.update(session)
        # A concurrent newer activity report may have won the database comparison.
        # Never publish the stale caller's state/timing pair over that winner.
        if (updated.activity_state, updated.activity_state_since) != (
            state,
            session.activity_state_since,
        ):
            return updated
        if startup_failed:
            logger.error(
                "Session %s failed to start: its broker reported %s",
                _sanitize_log(session_id),
                _sanitize_log(session.error),
            )
            if self._broadcaster is not None:
                await self._broadcaster.publish_session_updated(updated)
            await self._emit_session_failed(updated, session.error or "")

        if self._broadcaster is not None:
            await self._broadcaster.publish(
                RealtimeEvent(
                    type=EventType.SESSION_ACTIVITY,
                    data={
                        "session_id": str(session_id),
                        "state": state.value,
                        "activity_state_since": (
                            updated.activity_state_since.isoformat()
                            if updated.activity_state_since
                            else None
                        ),
                        "turn_started_at": (
                            updated.turn_started_at.isoformat() if updated.turn_started_at else None
                        ),
                        "metadata": metadata,
                        "owner_id": session.owner_id or "",
                        "tenant_id": session.tenant_id or "",
                    },
                    timestamp=updated.updated_at,
                )
            )
            # A fresh "needs the user" transition (or a new pending request while
            # already awaiting) fires a dedicated, high-urgency event. Unlike the
            # routine activity event above, this one is forwarded to the platform
            # bus so a notification / push fan-out can alert the owner.
            if is_new_attention:
                await self._broadcaster.publish(
                    RealtimeEvent(
                        type=EventType.SESSION_NEEDS_INPUT,
                        data={
                            "session_id": str(session_id),
                            "session_name": updated.name,
                            "owner_id": session.owner_id or "",
                            "tenant_id": session.tenant_id or "",
                            "kind": metadata.get("kind", "question"),
                            "prompt": metadata.get("prompt", "") or "",
                            "request_id": metadata.get("request_id", "") or "",
                        },
                        timestamp=updated.updated_at,
                    )
                )

        # The owner's push for a new request is the attention item recorded above:
        # the notification outbox delivers it through their "Needs-input pushes" rule.
        return updated

    async def _settle_attention_feed(
        self,
        session: Session,
        previous_state: SessionActivityState | None,
        metadata: dict,
        is_new_attention: bool,
    ) -> None:
        """Bring the notification feed in line with the report about to be persisted.

        A new "needs the user" request lands as an attention notification,
        deduplicated per request; once the session stops waiting (answered in any
        client or the terminal, or the turn ended) its "needs your input" items must
        not stay unread. Failures propagate: see ``update_activity``.
        """
        if self._notification_recorder is None:
            return
        if is_new_attention:
            await self._notification_recorder.record_attention(
                session,
                state_since=session.activity_state_since,
                kind=metadata.get("kind", "question"),
                prompt=metadata.get("prompt", "") or "",
                request_id=metadata.get("request_id", "") or "",
                # A prompt the agent's CLI denies by itself after a short timeout
                # (Claude's person-only safety prompt, LEX-1936) is flagged as urgent.
                urgent=metadata.get("urgent") is True,
            )
            return
        if (
            previous_state is SessionActivityState.AWAITING_INPUT
            and session.activity_state is not SessionActivityState.AWAITING_INPUT
        ):
            await self._notification_recorder.retire_attention(session)

    @staticmethod
    def _is_new_attention_request(
        state: SessionActivityState,
        previous_state: SessionActivityState | None,
        metadata: dict,
        previous_request_id: str | None,
    ) -> bool:
        """True when a report represents a NEW request for the user's attention.

        Fires on the transition into ``awaiting_input``, and again if a new
        pending request (different ``request_id``) arrives while the session is
        still awaiting — so a second question is not swallowed. Re-reports of the
        same pending request, and Skuld's periodic heartbeats of it, do not
        re-fire, avoiding notification spam.

        A heartbeat is not excluded as such: Skuld retries an unacknowledged
        transition as a heartbeat carrying the original request, and only
        ``update_activity`` writes the activity state, so an awaiting heartbeat
        over a non-awaiting stored state is exactly that retry and must fire.
        """
        if state is not SessionActivityState.AWAITING_INPUT:
            return False
        if previous_state is not SessionActivityState.AWAITING_INPUT:
            return True
        return metadata.get("request_id") != previous_request_id

    async def reconcile_liveness(
        self,
        stale_after_seconds: int,
        *,
        exempt_workload_types: list[str] | None = None,
    ) -> int:
        """Mark running sessions with no recent activity heartbeat as stopped.

        A session whose broker has died otherwise sits in ``running`` forever
        with a stale ``chat_endpoint``; clients then open a socket to a tombstone
        and see nothing. Reconciling clears the endpoint and flips the status to
        ``stopped`` (resumable) so the list reflects reality.

        Workload types in *exempt_workload_types* (long-lived workloads that
        idle by design) are never heartbeat-reaped; the pod-status reconcile
        loop remains their authoritative death check.

        Returns the number of sessions reconciled.
        """
        exempt = set(exempt_workload_types or [])
        threshold = datetime.now(UTC) - timedelta(seconds=stale_after_seconds)
        stale = await self._repository.list_stale_running(threshold)
        reconciled = 0
        for session in stale:
            if session.workload_type in exempt:
                continue
            stopped = session.model_copy(
                update={
                    "status": SessionStatus.STOPPED,
                    "chat_endpoint": None,
                    "code_endpoint": None,
                    "error": "liveness: no activity heartbeat — broker presumed dead",
                    "updated_at": datetime.now(UTC),
                }
            )
            result = await self._repository.update(stopped)
            reconciled += 1
            logger.warning(
                "Liveness: marked stale running session %s as stopped (last_active=%s)",
                session.id,
                session.last_active,
            )
            # Its runtime is NOT stopped here: a quiet broker may be a live session, the
            # very case the 2026-09-13 startup-cleanup incident killed. The slot it may
            # still hold is reported by report_orphan_slots (LEX-1858).
            if self._broadcaster is not None:
                await self._broadcaster.publish_session_updated(result)
        return reconciled

    async def list_sessions(
        self,
        status: SessionStatus | None = None,
        include_archived: bool = False,
        principal: Principal | None = None,
    ) -> list[Session]:
        """List sessions, excluding archived by default.

        Args:
            status: Optional status filter. When set, only sessions with
                this status are returned (overrides include_archived).
            include_archived: When True and status is None, archived
                sessions are included in the results.
            principal: Authenticated identity. When provided, scopes results
                to the principal's tenant. Non-admin users see only their own
                sessions.
        """
        tenant_id, owner_id = self.visibility_scope(principal)

        sessions = await self._repository.list(
            status=status,
            tenant_id=tenant_id,
            owner_id=owner_id,
        )
        if status is None and not include_archived:
            sessions = [s for s in sessions if s.status != SessionStatus.ARCHIVED]
        if principal is not None and self._authorization is not None:
            allowed = await self._authorization.filter_allowed(
                principal,
                "list",
                [
                    Resource(
                        kind="session",
                        id=str(s.id),
                        attr={"owner_id": s.owner_id, "tenant_id": s.tenant_id},
                    )
                    for s in sessions
                ],
            )
            allowed_ids = {r.id for r in allowed if r.kind == "session"}
            sessions = [s for s in sessions if str(s.id) in allowed_ids]
        return sessions

    def visibility_scope(self, principal: Principal | None) -> tuple[str | None, str | None]:
        """Return the ``(tenant_id, owner_id)`` bounds of what *principal* may list.

        ``None`` means unbounded. Every principal is bounded to its own tenant;
        only a tenant admin sees other owners' sessions in that tenant. With
        authorization configured, an absent principal is refused, never unbounded.

        Raises:
            PermissionError: Authorization is configured and no principal was given.
        """
        if self._authorization is not None and principal is None:
            raise PermissionError("An authenticated principal is required to list sessions")
        if principal is None:
            return None, None
        if TenantRole.ADMIN in principal.roles:
            return principal.tenant_id, None
        return principal.tenant_id, principal.user_id

    @staticmethod
    def within_scope(
        scope: tuple[str | None, str | None],
        *,
        owner_id: str | None,
        tenant_id: str | None,
    ) -> bool:
        """Return whether an owner/tenant attribution lies inside a ``visibility_scope``.

        Missing owner or tenant never widens visibility: an unowned resource is
        inside only an owner-unbounded (tenant admin) scope, and an untenanted
        one inside no bounded scope.
        """
        tenant_scope, owner_scope = scope
        if tenant_scope is not None and (tenant_id or None) != tenant_scope:
            return False
        if owner_scope is not None and (owner_id or None) != owner_scope:
            return False
        return True

    @staticmethod
    def attributed_resource(
        resource_id: str,
        *,
        owner_id: str | None,
        tenant_id: str | None,
        room_viewers: Iterable[str] = (),
        room_approvers: Iterable[str] = (),
    ) -> Resource:
        """Describe a session, or history attributed to one, to the authorization policy.

        ``room_viewers``/``room_approvers`` are the Cedar Set attributes
        computed from ACTIVE, unexpired ``session_participants`` grants (see
        ``SessionParticipantService.active_grants``). They are empty by
        default: every existing call site (read/update/delete/list,
        chronicle attribution) never populates them, and the room-scoped
        actions (``read_room``/``attach``/``resolve_gate``) are the only
        Cedar actions whose policies reference them, so leaving them empty
        never changes what those existing call sites can already do. There is
        no separate room_speakers set: every active participant may speak,
        so "viewer" already covers it — see RoomGrants' docstring.
        """
        return Resource(
            kind="session",
            id=resource_id,
            attr={
                "owner_id": owner_id or None,
                "tenant_id": tenant_id or None,
                "room_viewers": list(room_viewers),
                "room_approvers": list(room_approvers),
            },
        )

    async def authorizes(
        self, principal: Principal | None, action: str, resource: Resource
    ) -> bool:
        """Return whether the configured authorization lets *principal* do *action*.

        Without authorization every action is allowed. With authorization
        configured, an absent principal is refused, never allowed.

        Raises:
            PermissionError: Authorization is configured and no principal was given.
        """
        if self._authorization is None:
            return True
        if principal is None:
            raise PermissionError("An authenticated principal is required")
        return await self._authorization.is_allowed(principal, action, resource)

    async def filter_authorized(
        self,
        principal: Principal | None,
        action: str,
        resources: list[Resource],
    ) -> list[Resource]:
        """Return the *resources* the configured authorization lets *principal* act on.

        Raises:
            PermissionError: Authorization is configured and no principal was given.
        """
        if self._authorization is None:
            return resources
        if principal is None:
            raise PermissionError("An authenticated principal is required")
        return await self._authorization.filter_allowed(principal, action, resources)

    async def get_authorized_session(
        self, session_id: UUID, principal: Principal | None, action: str
    ) -> Session:
        """Return a session inside *principal*'s visibility scope that it may do *action* on.

        Raises:
            PermissionError: Authorization is configured and no principal was given.
            SessionNotFoundError: No such session, or it is outside the scope.
            SessionAccessDeniedError: The policy denies *action*.
        """
        scope = self.visibility_scope(principal)
        session = await self._repository.get(session_id)
        if session is None or not self.within_scope(
            scope, owner_id=session.owner_id, tenant_id=session.tenant_id
        ):
            raise SessionNotFoundError(session_id)
        resource = self.attributed_resource(
            str(session.id), owner_id=session.owner_id, tenant_id=session.tenant_id
        )
        if not await self.authorizes(principal, action, resource):
            user_id = principal.user_id if principal is not None else "unauthenticated"
            raise SessionAccessDeniedError(session.id, user_id)
        return session

    async def may_observe(
        self,
        principal: Principal | None,
        *,
        session_id: str,
        owner_id: str | None,
        tenant_id: str | None,
    ) -> bool:
        """Return whether ``list_sessions`` would show this session to *principal*.

        The realtime event stream uses this so a subscriber receives events for
        exactly the sessions the list endpoint shows it. Missing owner or tenant
        never widens visibility: an unowned session is visible only to a tenant
        admin, and an untenanted one to no bounded principal.
        """
        scope = self.visibility_scope(principal)
        if not self.within_scope(scope, owner_id=owner_id, tenant_id=tenant_id):
            return False
        return await self.authorizes(
            principal,
            "list",
            self.attributed_resource(session_id, owner_id=owner_id, tenant_id=tenant_id),
        )

    async def update_session(
        self,
        session_id: UUID,
        name: str | None = None,
        model: str | None = None,
        branch: str | None = None,
        tracker_issue_id: str | None = None,
        principal: Principal | None = None,
        reasoning_effort: str | None = None,
        launch_env: Mapping[str, object] | None = None,
    ) -> Session:
        """Update a session's name, model, launch effort, launch env, branch, and/or tracker issue.

        The effort is checked against the (new) model's levels and stored as
        ``workload_config.reasoningEffort``, which the next launch uses (LEX-2022).
        ``launch_env`` replaces ``workload_config.launch_env`` whole (an empty map clears it);
        every name must be allowlisted and every value meet its rule (LEX-2045). Like the
        effort, it takes effect at the next start or restart, not in a running CLI.
        """
        session = await self._repository.get(session_id)
        if session is None:
            raise SessionNotFoundError(session_id)

        await self._check_access(session, principal, "update")

        updates: dict = {"updated_at": Session.model_fields["updated_at"].default_factory()}
        if name is not None:
            updates["name"] = name
        if model is not None:
            updates["model"] = model
        if reasoning_effort is not None:
            levels = MODEL_EFFORTS.get(model or session.model, ())
            effort = validate_effort(reasoning_effort, levels)
            updates["workload_config"] = {
                **(session.workload_config or {}),
                "reasoningEffort": effort,
            }
        if launch_env is not None:
            checked = validate_launch_env(launch_env, self._launch_env_rules)
            config = dict(updates.get("workload_config", session.workload_config or {}))
            config.pop(LAUNCH_ENV_KEY, None)
            if checked:
                config[LAUNCH_ENV_KEY] = checked
            updates["workload_config"] = config
        if branch is not None and isinstance(session.source, GitSource):
            updates["source"] = session.source.model_copy(update={"branch": branch})
        if tracker_issue_id is not None:
            updates["tracker_issue_id"] = tracker_issue_id

        updated = session.model_copy(update=updates)
        result = await self._repository.update(updated)

        if self._broadcaster is not None:
            await self._broadcaster.publish_session_updated(result)

        return result

    async def update_description(
        self,
        session_id: UUID,
        patch: SessionDescriptionPatch,
        principal: Principal | None = None,
    ) -> Session:
        """Write the sent description keys; publish only when a stored value changed."""
        session = await self._repository.get(session_id)
        if session is None:
            raise SessionNotFoundError(session_id)
        await self._check_access(session, principal, "update")
        changes = patch.changes()
        if not changes:
            return session
        result = await self._repository.update_description(session_id, changes, datetime.now(UTC))
        if result is None:
            raise SessionNotFoundError(session_id)
        changed = any(getattr(result, name) != getattr(session, name) for name in changes)
        if changed and self._broadcaster is not None:
            await self._broadcaster.publish_session_updated(result)
        return result

    async def set_icon(
        self,
        session_id: UUID,
        icon: SessionIconImages | None,
        principal: Principal | None = None,
    ) -> Session:
        """Store or clear the session's icon; publish only when its etag changed."""
        session = await self._repository.get(session_id)
        if session is None:
            raise SessionNotFoundError(session_id)
        await self._check_access(session, principal, "update")
        result = await self._repository.set_icon(session_id, icon, datetime.now(UTC))
        if result is None:
            raise SessionNotFoundError(session_id)
        if result.icon_etag != session.icon_etag and self._broadcaster is not None:
            await self._broadcaster.publish_session_updated(result)
        return result

    async def get_icon(
        self, session_id: UUID, size: int, principal: Principal | None = None
    ) -> tuple[str, bytes] | None:
        """One rendition of the session's icon, or ``None`` when it has none."""
        session = await self._repository.get(session_id)
        if session is None:
            raise SessionNotFoundError(session_id)
        await self._check_access(session, principal, "read")
        return await self._repository.get_icon(session_id, size)

    async def update_coordination(
        self,
        session: Session,
        coordination: SessionCoordination | None,
        principal: Principal | None,
    ) -> Session:
        """Persist a validated project assignment (or its removal) without touching its runtime."""
        from volundr.domain.project_ports import ProjectConflictError

        await self._check_access(session, principal, "update")
        result = await self._repository.update_coordination(session, coordination)
        if result is None:
            raise ProjectConflictError("Session project changed; reload before assigning")
        if self._broadcaster is not None:
            await self._broadcaster.publish_session_updated(result)
        return result

    async def delete_session(
        self,
        session_id: UUID,
        principal: Principal | None = None,
        cleanup_targets: list[CleanupTarget] | None = None,
    ) -> bool:
        """Delete a session.

        The session's compute is destroyed first. When that fails the
        exception propagates and the session record is kept, so the delete
        can be retried instead of leaving infrastructure nobody tracks.

        Session-scoped workspace storage is always removed. Optional
        *cleanup_targets* lists additional resources to permanently remove
        (e.g. chronicles).
        """
        session = await self._repository.get(session_id)
        if session is None:
            return False

        await self._check_access(session, principal, "delete")

        targets = {CleanupTarget.WORKSPACE_STORAGE, *(cleanup_targets or [])}

        # Cancel provisioning task if active
        self._cancel_provisioning_task(session_id)

        cleanup_context = None
        if self._contributors:
            cleanup_context = SessionContext(
                principal=principal,
                **await self._execution_context(session),
            )

        destroyed = await self._pod_manager.destroy(session)
        if self._runs_on_compute(session) and not destroyed:
            raise RuntimeError("Compute infrastructure deletion was not confirmed")

        # Run contributor cleanup in reverse order
        await self._run_cleanup(session, principal, context=cleanup_context)

        # A failure keeps the record, so the delete can be retried: a session-only
        # secret must never outlive the session that asked for it.
        if self._secret_cleanup is not None:
            await self._secret_cleanup.purge_session(session_id)

        deleted = await self._repository.delete(session_id)
        if deleted:
            await self._retire_mesh_identity(session_id, launch_id_of(session.workload_config))

        # Run optional resource cleanup after session record is gone
        if deleted:
            await self._cleanup_presented_files(session_id)
            if self._span_repository is not None:
                await self._span_repository.delete_by_session(session_id)
            await self._run_targeted_cleanup(session_id, targets)

        if deleted and self._broadcaster is not None:
            await self._broadcaster.publish_session_deleted(
                session_id,
                owner_id=session.owner_id,
                tenant_id=session.tenant_id,
            )

        return deleted

    async def _run_targeted_cleanup(
        self,
        session_id: UUID,
        targets: set[CleanupTarget],
    ) -> None:
        """Run user-selected resource cleanup after session deletion.

        Each target is handled independently; failures are logged but do not
        block other cleanup actions.
        """
        if not targets:
            return

        if CleanupTarget.WORKSPACE_STORAGE in targets:
            await self._cleanup_workspace_storage(session_id)

        if CleanupTarget.CHRONICLES in targets:
            await self._cleanup_chronicles(session_id)

    async def _cancel_secret_requests(self, session_id: UUID) -> None:
        """Cancel the session's open secret requests and delete their session-only values.

        Not guarded: a value that cannot be deleted is an error for the caller, never a
        secret left behind unnoticed.
        """
        if self._secret_cleanup is None:
            return
        await self._secret_cleanup.cancel_for_session(session_id)

    async def _retire_mesh_identity(self, session_id: UUID, launch_id: str | None) -> None:
        """Free the launch's mesh peer ids and tell the mesh it ended.

        Not guarded, like the secret requests: a claim that cannot be released is an
        error for the caller. Publishing the revocation is the one part that never raises
        (see ``MeshRevocationPublisher``); the certificate's lifetime bounds a lost notice.
        """
        if self._mesh_identity is None:
            return
        await self._mesh_identity.retire(session_id, launch_id)

    async def _cleanup_presented_files(self, session_id: UUID) -> None:
        """Drop the session's durable presented files (F2) with the session."""
        if self._presented_file_store is None:
            return
        try:
            removed = await self._presented_file_store.delete_session(session_id)
        except Exception as e:
            logger.warning(
                "Failed to remove presented files for session %s: %s",
                _sanitize_log(session_id),
                _sanitize_log(e),
            )
            return
        if removed:
            logger.info(
                "Removed %d presented files for session %s", removed, _sanitize_log(session_id)
            )

    async def _cleanup_workspace_storage(self, session_id: UUID) -> None:
        if self._storage is None:
            logger.warning(
                "Workspace storage cleanup requested for session %s but no storage port configured",
                _sanitize_log(session_id),
            )
            return
        try:
            await self._storage.delete_workspace(str(session_id))
            logger.info("Deleted workspace PVC for session %s", _sanitize_log(session_id))
        except Exception:
            logger.warning(
                "Failed to delete workspace PVC for session %s",
                _sanitize_log(session_id),
                exc_info=True,
            )

    async def _cleanup_chronicles(self, session_id: UUID) -> None:
        if self._chronicle_repository is None:
            logger.warning(
                "Chronicle cleanup requested for session %s but no chronicle repository configured",
                _sanitize_log(session_id),
            )
            return
        try:
            chronicle = await self._chronicle_repository.get_by_session(session_id)
            if chronicle is not None:
                await self._chronicle_repository.delete(chronicle.id)
                logger.info(
                    "Deleted chronicle %s for session %s",
                    _sanitize_log(chronicle.id),
                    _sanitize_log(session_id),
                )
        except Exception:
            logger.warning(
                "Failed to delete chronicles for session %s",
                _sanitize_log(session_id),
                exc_info=True,
            )

    async def session_runtimes(self) -> tuple[SessionRuntimeOffer, ...]:
        """What this host runs every session as: one offer, or none when it declares none."""
        return await self._pod_manager.session_runtimes()

    async def _require_host_grants(self, workload_config: dict) -> None:
        """Refuse runtime_grants the host's one runtime does not offer."""
        try:
            grants = requested_grants(workload_config)
        except ValueError as exc:
            raise ExecutionSelectionError(str(exc)) from exc
        if not grants:
            return
        offered = {grant for offer in await self.session_runtimes() for grant in offer.grants}
        refused = sorted(grant.value for grant in grants - offered)
        if refused:
            raise ExecutionSelectionError(
                f"This host's runtime does not offer runtime_grants {refused}; "
                "drop the grants or launch on a host whose runtime offers them"
            )

    async def ensure_capacity(self, session: Session | None = None) -> None:
        """Raise SessionCapacityError when the runtime has no free slot.

        Runtimes without a fixed cap report no capacity and are never refused.
        """
        capacity = (
            await self._pod_manager.capacity_for(session)
            if session is not None
            else await self._pod_manager.capacity()
        )
        if capacity is None or capacity.available > 0:
            return
        raise SessionCapacityError(capacity)

    async def ensure_member_size(self, unit_id: UUID, resource_config: dict) -> None:
        """:meth:`PodManager.ensure_size` for a member, which runs in its unit's slot."""
        unit = await self._repository.get(unit_id)
        if unit is None:
            raise SessionNotFoundError(unit_id)
        await self._pod_manager.ensure_size(unit, resource_config)

    async def ensure_launch_size(
        self,
        *,
        model: str,
        workload_config: dict,
        mcp_servers: list[str],
        resource_config: dict,
    ) -> None:
        """:meth:`PodManager.ensure_size` for a launch that has no session record yet."""
        if mcp_servers:
            workload_config = self.with_mcp_server_hosts(mcp_servers, workload_config)
        await self._pod_manager.ensure_size(
            # Only the workload config places a session; the name is a placeholder.
            Session(name="launch", model=model, workload_config=workload_config),
            resource_config,
        )

    def _runs_on_compute(self, session: Session) -> bool:
        """Whether ``session`` runs on durable compute, whose stop and delete must be
        confirmed. On a Forge that also runs local sessions, only its pool sessions do."""
        if self._runtime_backend == "vm":
            return True
        if self._execution_resolver is None:
            return False
        return self._execution_resolver.runs_on_compute(session)

    async def _resolve_execution_config(
        self, session: Session, workload_config: dict, launch_spec: str | None
    ) -> dict:
        """Retain an existing pin, or resolve once before any runtime side effects."""
        config = dict(workload_config)
        pinned = session.workload_config.get("_compute_execution")
        if pinned is not None:
            config["_compute_execution"] = pinned
        elif (
            not config.get("execution_profile")
            and not config.get("compute_profile")
            and not await self._execution_resolver.has_legacy_allocation(session)
        ):
            if self._launch_spec_provider is not None:
                selected = (
                    self._launch_spec_provider.get(launch_spec)
                    if launch_spec
                    else self._launch_spec_provider.get_default("session")
                )
                if launch_spec and selected is None:
                    raise ExecutionSelectionError("Selected launch spec is not configured")
                if selected is not None:
                    for key in ("execution_profile", "compute_profile"):
                        if selected.workload_config.get(key):
                            config[key] = selected.workload_config[key]
        selected_session = session.model_copy(update={"workload_config": config})
        plan = await self._execution_resolver.resolve_execution(selected_session)
        if plan is not None:
            config["_compute_execution"] = self._execution_resolver.execution_reference(plan)
        return config

    async def _execution_context(self, session: Session) -> dict:
        if "_compute_execution" not in session.workload_config:
            return {"runtime_backend": self._runtime_backend}
        if self._execution_resolver is None:
            raise ExecutionCatalogError("Pinned compute execution requires its configured catalog")
        plan = await self._execution_resolver.execution_for(session)
        return {
            "runtime_backend": plan.runtime.contributor_backend,
            "storage_backend": plan.runtime.storage_mode,
            "runtime_capabilities": plan.runtime.capabilities,
        }

    async def start_session(
        self,
        session_id: UUID,
        definition: str | None = None,
        launch_spec: str | None = None,
        principal: Principal | None = None,
        terminal_restricted: bool = False,
        credential_names: list[str] | None = None,
        integration_ids: list[str] | None = None,
        resource_config: dict | None = None,
        system_prompt: str = "",
        initial_prompt: str = "",
        initial_prompt_sender: dict | None = None,
        workload_type: str = "session",
        workload_config: dict | None = None,
    ) -> Session:
        """Start a session — returns immediately, provisions in background.

        Matches the Go CLI pattern: HTTP response returns with status
        "starting" before any git clone or process spawn happens.
        The background task transitions through provisioning → running.
        """
        session = await self._repository.get(session_id)
        if session is None:
            raise SessionNotFoundError(session_id)

        await self._check_access(session, principal, "start")

        if not session.can_start():
            raise SessionStateError(session_id, "start", session.status)
        if session.is_unit_root:
            self._unit_principals[session_id] = principal

        if workload_config is not None and "_compute_execution" in workload_config:
            raise ExecutionSelectionError(
                "Compute execution references are managed by the session service"
            )

        # Restart parity: persist the definition the first time it is supplied and
        # reuse the stored one on later restarts, so a session keeps its transport
        # (e.g. Grok ACP) instead of falling back to the platform default.
        definition = definition or session.session_definition

        # Restart parity for the launch spec: the REST start endpoint names none, so a
        # restart applies the one the session was launched with. One this Forge no longer
        # defines refuses the start; it is never swapped for the default.
        launch_spec = launch_spec or launch_spec_of(session.workload_config)
        self.require_launch_spec(launch_spec)

        # Restart parity for workload identity: the REST start endpoint calls us
        # with the DEFAULT workload_type ("session") and no config, so a naive
        # copy would demote a special workload to a plain CLI session on
        # every restart — vanishing from the fleet. Fall back to
        # the stored values whenever the caller did not explicitly override
        # them, and thread them through provisioning so the contributor
        # pipeline re-applies the workload spec.
        if workload_type == "session" and session.workload_type != "session":
            workload_type = session.workload_type
        require_workload_type_available(workload_type)
        if workload_config and RESOLVED_CONNECTIONS_KEY in workload_config:
            # A caller cannot supply the record of connections; a restart keeps the stored
            # one, which only a launch writes (``_build_spec``).
            workload_config = without_resolved_connections(workload_config)
        if not workload_config and session.workload_config:
            workload_config = dict(session.workload_config)
        if workload_config and LAUNCH_FACTS_KEY in workload_config:
            # The previous launch's facts end with it, and a caller cannot set them: the
            # launch records what its own contributors establish (``_record_launch_facts``).
            workload_config = without_launch_facts(workload_config)
        if workload_config and LAUNCH_ENV_KEY in workload_config:
            workload_config = {
                **workload_config,
                LAUNCH_ENV_KEY: validate_launch_env(
                    workload_config[LAUNCH_ENV_KEY], self._launch_env_rules
                ),
            }
        if self._execution_resolver is not None:
            workload_config = await self._resolve_execution_config(
                session, workload_config or {}, launch_spec
            )
        elif (workload_config or {}).get("execution_profile") or "_compute_execution" in (
            workload_config or {}
        ):
            raise ExecutionSelectionError(
                "Compute execution selection requires a configured catalog"
            )
        else:
            await self._require_host_grants(workload_config or {})
        if not integration_ids:
            integration_ids = list((workload_config or {}).get("integration_ids") or [])
        if integration_ids:
            workload_config = {**(workload_config or {}), "integration_ids": integration_ids}

        # A project briefing is a persisted snapshot, including on restart. It is
        # separate from repository-owned AGENTS.md / CLAUDE.md files.
        project_context = session.workload_config.get("project_context", "")
        if project_context:
            workload_config = {**(workload_config or {}), "project_context": project_context}

        # The project's memory mounts are derived again at every launch, so a mount added or
        # removed since the last one applies to this one. A mount the registry no longer has,
        # or two sources that disagree about one, refuse the start before the session flips
        # to STARTING.
        workload_config = await self.with_project_memory(
            session, workload_config, launch_spec, workload_type
        )

        # A restart ends the previous launch: its mesh peer ids are freed and its mesh
        # certificates revoked, exactly like its session credential (a launch that was
        # stopped first has nothing left to retire).
        await self._retire_mesh_identity(session_id, launch_id_of(session.workload_config))

        # Forge MCP grants persist across restarts and every start is a new launch,
        # which revokes the previous launch's session credential.
        workload_config = self._with_forge_mcp_launch(
            session, principal, workload_config, launch_spec
        )

        # A launch can end before the agent ever takes the first message, so the prompt is
        # kept with the session and a start that brings none carries it again.
        if not initial_prompt:
            initial_prompt = initial_prompt_of(session.workload_config)
            initial_prompt_sender = initial_prompt_sender_of(session.workload_config)
        workload_config = with_initial_prompt(
            workload_config, initial_prompt, initial_prompt_sender
        )

        # The session's CPU and memory are kept with it: a start that names none runs at the
        # size the session last had, including one it was resized to while running.
        resource_config = resource_config or dict(
            session.workload_config.get(RESOURCE_CONFIG_KEY) or {}
        )
        if resource_config:
            workload_config = {**workload_config, RESOURCE_CONFIG_KEY: dict(resource_config)}

        # Only a launch records the spec: whatever a request's workload config said is
        # replaced by the spec this launch applies.
        workload_config = with_launch_spec(workload_config, launch_spec)

        # Set chat_endpoint eagerly — Flux/Gateway sessions know their public
        # route before the pod is ready; local mode falls back to the root proxy.
        # Refuse here, before the session flips to STARTING, so the caller
        # gets the answer instead of a session that fails a moment later.
        await self.ensure_capacity(session)
        if resource_config:
            # A machine slot has its own limits: a launch asking for more is refused.
            await self._pod_manager.ensure_size(
                session.model_copy(update={"workload_config": workload_config}), resource_config
            )

        chat_endpoint = self._pod_manager.initial_chat_endpoint(session)
        if not chat_endpoint:
            chat_endpoint = f"{self._public_ws_origin}/s/{session_id}/session"

        starting = session.model_copy(
            update={
                "status": SessionStatus.STARTING,
                "session_definition": definition,
                "chat_endpoint": chat_endpoint,
                "code_endpoint": None,
                # A restart is an explicit "bring it back": stale failure
                # detail (e.g. the liveness reaper's "broker presumed dead")
                # must not survive onto the healthy relaunched session — the
                # clients render `error` as a Session-error banner verbatim.
                "error": None,
                "updated_at": datetime.now(UTC),
                "workload_type": workload_type,
                # Persist the workload config so workload identity survives
                # restarts.
                "workload_config": workload_config or {},
            }
        )
        # The one write that records a new launch (and this start's grants).
        stored = await self._repository.update(starting, opens_launch=True)
        # A new launch: the previous launch's stages are history.
        stored = await self._startup.begin(stored) or stored

        if self._broadcaster is not None:
            await self._broadcaster.publish_session_updated(stored)

        # Launch provisioning in background — don't block the HTTP response
        task = asyncio.create_task(
            self._provision_background(
                starting,
                principal=principal,
                definition=definition,
                launch_spec=launch_spec,
                terminal_restricted=terminal_restricted,
                credential_names=credential_names,
                integration_ids=integration_ids,
                resource_config=resource_config,
                system_prompt=system_prompt,
                initial_prompt=initial_prompt,
                initial_prompt_sender=initial_prompt_sender,
                workload_type=workload_type,
                # Contributors never see the credential bookkeeping: an otherwise
                # empty workload config must still read as empty to them.
                workload_config=without_forge_mcp(workload_config),
            ),
            name=f"provision-{session_id}",
        )
        self._provisioning_tasks[session_id] = task
        task.add_done_callback(lambda t: self._provisioning_tasks.pop(session_id, None))
        self._startup.watch(session_id)

        return starting

    async def with_project_memory(
        self,
        session: Session,
        workload_config: dict | None,
        launch_spec: str | None,
        workload_type: str = "session",
    ) -> dict | None:
        """``workload_config`` with its ``mimir`` merged from the session's project, the
        launch spec and what the session itself sets.

        A session in no project, or in a project with no mounts that has not had any derived
        before, is returned as it is. Raises ``MemoryMountUnavailableError`` naming a project
        mount the registry cannot give this session's owner, and ``MemoryMountClashError``
        naming a mount two sources point at different targets.
        """
        if self._project_memory is None or session.coordination is None:
            return workload_config
        config = workload_config or {}
        project = await self._project_memory.for_launch(
            session.coordination.project_id,
            tenant_id=session.tenant_id or "",
            owner_id=session.owner_id or "",
        )
        if not project and not has_derived(config.get("mimir")):
            return workload_config
        merged = merge_memory(
            config.get("mimir"), self._launch_spec_memory(launch_spec, workload_type), project
        )
        without = {key: value for key, value in config.items() if key != "mimir"}
        return {**without, "mimir": merged} if merged else without

    def _launch_spec_memory(self, launch_spec: str | None, workload_type: str) -> dict:
        provider = self._launch_spec_provider
        if provider is None:
            return {}
        spec = provider.get(launch_spec) if launch_spec else None
        if spec is None and workload_type != "session":
            spec = provider.get_default(workload_type)
        if spec is None:
            return {}
        raw = spec.workload_config.get("mimir")
        memory = dict(raw) if isinstance(raw, dict) else {}
        hosted = spec.workload_config.get("mimir_hosted_url")
        if hosted and not memory.get("hosted_url"):
            memory["hosted_url"] = hosted
        return memory

    async def _provision_background(
        self,
        session: Session,
        principal: Principal | None = None,
        definition: str | None = None,
        launch_spec: str | None = None,
        terminal_restricted: bool = False,
        credential_names: list[str] | None = None,
        integration_ids: list[str] | None = None,
        resource_config: dict | None = None,
        system_prompt: str = "",
        initial_prompt: str = "",
        initial_prompt_sender: dict | None = None,
        workload_type: str = "session",
        workload_config: dict | None = None,
    ) -> None:
        """Background task: run contributor pipeline, start pods, update status."""
        try:
            result = await self._start_with_pipeline(
                session,
                principal,
                definition,
                launch_spec,
                terminal_restricted,
                credential_names=credential_names,
                integration_ids=integration_ids,
                resource_config=resource_config,
                system_prompt=system_prompt,
                initial_prompt=initial_prompt,
                initial_prompt_sender=initial_prompt_sender,
                workload_type=workload_type,
                workload_config=workload_config,
            )

            # Contributors may have persisted launch configuration. Keep it
            # when transitioning from starting to provisioning.
            session = await self._repository.get(session.id)
            if session is None:
                return
            provisioning = (
                session.with_status(SessionStatus.PROVISIONING)
                .with_endpoints(
                    result.chat_endpoint or session.chat_endpoint,
                    result.code_endpoint,
                )
                .with_pod_name(result.pod_name)
            )
            final = await self._repository.update(provisioning)

            if self._broadcaster is not None:
                await self._broadcaster.publish_session_updated(final)

            # Launch readiness poller
            poll_task = asyncio.create_task(self._poll_readiness(final))
            self._provisioning_tasks[final.id] = poll_task
            poll_task.add_done_callback(lambda t: self._provisioning_tasks.pop(final.id, None))

        except Exception as e:
            error = str(e).strip()
            if not error:
                error = (
                    "Provisioning timed out"
                    if isinstance(e, TimeoutError)
                    else "Provisioning failed"
                )
            logger.error("Provisioning failed for session %s: %s", session.id, error)
            # A failed start may already own partially-created infrastructure.
            # Stop it before publishing the terminal session verdict so pending
            # provider requests do not remain bound to a failed session forever.
            #
            # A cleanup failure here must never vanish (no-fallbacks): for a
            # durable-compute backend (VM, or any backend behind an execution
            # resolver) the machine keeps running and capacity keeps being
            # charged if we merely warn-and-continue as before. Both failures
            # are recorded on the session so an operator sees the full story,
            # and reconcile_active_sessions() now also sweeps FAILED sessions
            # for durable-compute backends (previously kubernetes-only) so the
            # leaked infrastructure gets a retry on the next reconcile pass
            # instead of being excluded from the sweep forever.
            cleanup_error: str | None = None
            try:
                await self._pod_manager.stop(session)
            except Exception as cleanup_exc:
                cleanup_error = str(cleanup_exc).strip() or repr(cleanup_exc)
                logger.error(
                    "Failed to clean up infrastructure after provisioning failure for "
                    "session %s; infrastructure may still be running and will be retried "
                    "by the next reconcile sweep",
                    _sanitize_log(session.id),
                    exc_info=True,
                )
            session = await self._repository.get(session.id)
            if session is None:
                return
            if cleanup_error is not None:
                error = f"{error}; cleanup after provisioning failure also failed: {cleanup_error}"
            failed = session.with_status(SessionStatus.FAILED).with_error(error)
            stored = await self._repository.update(failed)

            if self._broadcaster is not None:
                await self._broadcaster.publish_session_updated(stored)

    async def _start_with_pipeline(
        self,
        session: Session,
        principal: Principal | None,
        definition: str | None,
        launch_spec: str | None,
        terminal_restricted: bool,
        credential_names: list[str] | None = None,
        integration_ids: list[str] | None = None,
        resource_config: dict | None = None,
        system_prompt: str = "",
        initial_prompt: str = "",
        initial_prompt_sender: dict | None = None,
        workload_type: str = "session",
        workload_config: dict | None = None,
    ):
        """Run the contributor pipeline and start pods with merged spec."""
        session, spec = await self._build_spec(
            session,
            principal,
            definition,
            launch_spec,
            terminal_restricted,
            credential_names=credential_names,
            integration_ids=integration_ids,
            resource_config=resource_config,
            system_prompt=system_prompt,
            initial_prompt=initial_prompt,
            initial_prompt_sender=initial_prompt_sender,
            workload_type=workload_type,
            workload_config=workload_config,
        )
        await self._startup.handing_off(session.id)
        return await self._pod_manager.start(session, spec=spec)

    async def _resolve_connections(
        self,
        session: Session,
        principal: Principal | None,
        integration_ids: list[str] | None,
        workload_config: dict,
        definition: str | None,
    ) -> list[IntegrationConnection]:
        """The integration connections a launch of ``session`` attaches.

        The ids the caller named, or, when it named none, every enabled connection of the
        principal that the session's runtime can use (``_runtime_uses``). A launch made
        with a session's own Forge credential takes them from that session's launch
        instead (``_inherited_connections``). The fetched connections are kept so
        contributors don't fetch them again.
        """
        if principal is not None and principal.token_use == FORGE_SESSION_TOKEN_USE:
            resolved_connections = await self._inherited_connections(
                session, principal, integration_ids, workload_config, definition
            )
        else:
            resolved_connections = await self._looked_up_connections(
                session, principal, integration_ids, definition
            )
        if _is_workflow_child_local_mount(session, workload_config):
            resolved_connections = [
                connection
                for connection in resolved_connections
                if connection.integration_type != IntegrationType.SOURCE_CONTROL
            ]
        return resolved_connections

    async def _inherited_connections(
        self,
        session: Session,
        principal: Principal,
        integration_ids: list[str] | None,
        workload_config: dict,
        definition: str | None,
    ) -> list[IntegrationConnection]:
        """The connections of a launch made with a session's own Forge credential.

        They come from a launch's record, never from a new lookup: the session credential
        is not the owner's, so a shared Connections API would refuse it, and a session
        must not hand the sessions it launches connections it was never given. A session
        that was launched before (a restart) keeps what its own last launch recorded; a
        new one takes the record of the calling session. The named ids must all be in that
        record; with none named, every recorded connection the runtime can use is attached.
        A connection disabled since that launch stays attached until it is relaunched by
        its owner. A Forge with no integration repository has no connections to give.
        """
        if self._integration_repo is None:
            if integration_ids:
                raise ValueError(
                    "Selected integrations require a configured integration repository"
                )
            return []
        source = f"session {session.id}"
        recorded = resolved_connections_of(workload_config)
        if recorded is None and principal.vouched_connections is not None:
            source = f"session {principal.bound_session_id}"
            recorded = connections_from_records(principal.vouched_connections)
            _refuse_foreign_connections(session, principal, recorded, source)
            _refuse_unknown_adapters(recorded, self._integration_adapters, source)
        if recorded is None:
            caller = await self._calling_session(principal)
            source = f"session {caller.id}"
            recorded = resolved_connections_of(caller.workload_config)
        if recorded is None:
            raise ValueError(
                f"{source.capitalize()} was started before Forge recorded the connections "
                "of its launch, so the sessions it launches cannot use them; restart it"
            )
        if not integration_ids:
            return [c for c in recorded if self._runtime_uses(c, definition)]
        by_id = {connection.id: connection for connection in recorded}
        missing = [cid for cid in integration_ids if cid not in by_id]
        if missing:
            raise ValueError(
                f"Integration connections {missing} are not among those {source} was "
                "launched with; a session can give the sessions it launches only its own "
                "connections"
            )
        selected = [by_id[cid] for cid in integration_ids]
        # As for a looked-up selection: a saved one can predate the owner's Git
        # integration, so attach the recorded sources unless the selection names one.
        if session.repo and not any(
            c.integration_type == IntegrationType.SOURCE_CONTROL for c in selected
        ):
            selected.extend(
                c
                for c in recorded
                if c.integration_type == IntegrationType.SOURCE_CONTROL and c not in selected
            )
        return selected

    async def _calling_session(self, principal: Principal) -> Session:
        """The session a Forge session credential belongs to."""
        try:
            caller_id = UUID(principal.bound_session_id or "")
        except ValueError as exc:
            raise ValueError(
                "A Forge session credential must name the session it belongs to, got "
                f"{principal.bound_session_id!r}"
            ) from exc
        caller = await self._repository.get(caller_id)
        if caller is None:
            raise ValueError(
                f"Session {caller_id} that launched this one is not on this Forge: it no "
                "longer exists, or it runs on another Forge and was started before Forge "
                "recorded its connections (restart it)"
            )
        return caller

    async def _looked_up_connections(
        self,
        session: Session,
        principal: Principal | None,
        integration_ids: list[str] | None,
        definition: str | None,
    ) -> list[IntegrationConnection]:
        """The connections of a launch, looked up in the integration repository."""
        # Auto-include all enabled integrations when none are specified.
        # Keep the fetched connections so contributors don't re-fetch by ID.
        resolved_connections: list[IntegrationConnection] = []
        if integration_ids:
            # Caller specified IDs — fetch them in bulk
            if self._integration_repo:
                fetched = await asyncio.gather(
                    *(self._integration_repo.get_connection(cid) for cid in integration_ids),
                )
                if any(c is None or not c.enabled for c in fetched):
                    raise ValueError("Selected integration connection is missing or disabled")
                resolved_connections = list(fetched)
                if principal and any(
                    connection.owner_id != principal.user_id for connection in resolved_connections
                ):
                    raise ValueError("Integration connection not found")
        elif principal and self._integration_repo:
            all_connections = await self._integration_repo.list_connections(
                principal.user_id,
            )
            resolved_connections = [
                c for c in all_connections if c.enabled and self._runtime_uses(c, definition)
            ]
        # Registered push devices are delivery targets, not session integrations: their
        # token must never be injected into a pod, even when a client selects "all".
        resolved_connections = [c for c in resolved_connections if not is_push_device(c)]

        if integration_ids and self._integration_repo is None:
            raise ValueError("Selected integrations require a configured integration repository")
        # A saved selection can predate the owner's Git integration. Preserve
        # explicit source-control choices; otherwise attach enabled sources.
        if (
            session.repo
            and principal
            and self._integration_repo
            and integration_ids
            and not any(
                c.integration_type == IntegrationType.SOURCE_CONTROL for c in resolved_connections
            )
        ):
            source_connections = await self._integration_repo.list_connections(
                principal.user_id,
                integration_type=IntegrationType.SOURCE_CONTROL,
            )
            resolved_connections.extend(c for c in source_connections if c.enabled)
        return resolved_connections

    def _runtime_uses(self, connection: IntegrationConnection, definition: str | None) -> bool:
        """Whether a session of ``definition`` can use ``connection``.

        A model sign-in serves only the runtimes that accept its vendor: a Claude session has
        no use for a Codex login, and attaching it would make the launch depend on that
        login's health. Every other connection, and every connection of a runtime that
        accepts any vendor, is used.
        """
        if not self._integration_vendors:
            return True
        vendor = self._integration_vendors.get(connection.slug)
        if not vendor:
            return True
        accepted = self._runtime_providers.get(definition or self._default_definition)
        return not accepted or vendor in accepted

    async def _build_spec(
        self,
        session: Session,
        principal: Principal | None,
        definition: str | None,
        launch_spec: str | None,
        terminal_restricted: bool,
        credential_names: list[str] | None = None,
        integration_ids: list[str] | None = None,
        resource_config: dict | None = None,
        system_prompt: str = "",
        initial_prompt: str = "",
        workload_type: str = "session",
        workload_config: dict | None = None,
        initial_prompt_sender: dict | None = None,
    ) -> tuple[Session, SessionSpec]:
        """Run the contributor pipeline for a launch; the session as launched, and its spec.

        The spec carries the session's Forge credential (or the Secret mount that projects
        it), minted for the launch id the session row holds.
        """
        workload_config = {**session.workload_config, **(workload_config or {})}
        # A caller cannot change the internally persisted execution during contribution.
        if "_compute_execution" in session.workload_config:
            workload_config["_compute_execution"] = session.workload_config["_compute_execution"]
        # Every launch, including a hosted member's at its unit's start, gets its project's
        # memory as the project holds it now.
        workload_config = await self.with_project_memory(
            session, workload_config, launch_spec, workload_type
        )
        resolved_connections = await self._resolve_connections(
            session, principal, integration_ids, workload_config, definition
        )
        workflow_child_local_mount = _is_workflow_child_local_mount(session, workload_config)

        # Recorded on every launch, so the sessions this one launches with its own
        # credential attach exactly what it was given (``_inherited_connections``).
        workload_config = with_resolved_connections(workload_config, resolved_connections)
        if resolved_connections or workflow_child_local_mount:
            workload_config["integration_ids"] = [c.id for c in resolved_connections]
        session = session.model_copy(update={"workload_config": workload_config})
        await self._repository.update(session)

        context = SessionContext(
            principal=principal,
            definition=definition,
            launch_spec=launch_spec,
            **await self._execution_context(session),
            terminal_restricted=terminal_restricted,
            credential_names=tuple(credential_names or ()),
            integration_ids=tuple(c.id for c in resolved_connections),
            integration_connections=tuple(resolved_connections),
            resource_config=resource_config or {},
            system_prompt=system_prompt,
            # Work in the session's durable log means its first turn ran: the first message
            # was answered, or the conversation went on without it. Either way it is over.
            initial_prompt=initial_prompt if session.last_work_at is None else "",
            initial_prompt_sender=initial_prompt_sender,
            workload_type=workload_type,
            # Contributors never see the credential bookkeeping: an otherwise
            # empty workload config must still read as empty to them.
            # Nor the record of the previous launch's facts: a contributor reports what
            # this launch establishes and never reads what an earlier one did.
            workload_config=without_launch_spec(
                without_initial_prompt(
                    without_resolved_connections(
                        without_launch_facts(without_forge_mcp(workload_config))
                    )
                )
            ),
            unit_members=await self._unit_member_contexts(session, principal),
        )

        contributions: list[SessionContribution] = []
        for contributor in self._contributors:
            contribution = await contributor.contribute(session, context)
            contributions.append(contribution)
        session = await self._record_launch_facts(session, contributions)

        spec = SessionSpec.merge(contributions)
        if any(
            str(server.get("name", "")).startswith(MIMIR_SERVER_PREFIX)
            for server in spec.values.get("mcpServers", [])
            if isinstance(server, dict)
        ):
            # Appended after persona and launch-spec resolution, as the project brief is,
            # so every harness is told how to use the session's memory whichever prompt
            # the session was given.
            session_values = spec.values.setdefault("session", {})
            session_values["systemPrompt"] = with_memory_instructions(
                session_values.get("systemPrompt", ""),
                facts=offers_facts(workload_config.get("mimir")),
            )
        session_values = spec.values.get("session") or {}
        prompt = session_values.get("systemPrompt", "")
        instructed = with_server_instructions(
            prompt, spec.values.get("mcpServers", []), self._mcp_server_provider
        )
        if instructed != prompt:
            spec.values.setdefault("session", {})["systemPrompt"] = instructed
        spec.forge_session = await self._deliver_forge_session(session, spec)
        if session.coordination and (
            project_context := session.workload_config.get("project_context")
        ):
            # Append after persona/launch-spec resolution. Supplying a project
            # brief as an ad-hoc system prompt would overwrite those instructions.
            session_values = spec.values.setdefault("session", {})
            existing_prompt = session_values.get("systemPrompt", "")
            session_values["systemPrompt"] = "\n\n".join(
                part for part in (existing_prompt, project_context) if part
            )
        self._overlay_resume_session(session, spec)
        return session, spec

    async def _record_launch_facts(
        self,
        session: Session,
        contributions: list[SessionContribution],
    ) -> Session:
        """Record what this launch's contributors established on the session, and return it.

        The record replaces the whole of the previous one (and whatever a request carried
        under its key), and is dropped when this launch established nothing, so a fact
        never outlives the launch that made it. Two contributors may report the same fact
        only with the same value.
        """
        facts: dict[str, tuple[str, Any]] = {}
        for contributor, contribution in zip(self._contributors, contributions, strict=True):
            for key, value in contribution.launch_facts.items():
                if key in facts and facts[key][1] != value:
                    raise ValueError(
                        f"Launch fact {key!r} is reported as {facts[key][1]!r} by "
                        f"{facts[key][0]!r} and as {value!r} by {contributor.name!r}; "
                        "two contributors must not disagree about the same fact"
                    )
                facts[key] = (contributor.name, value)
        recorded = without_launch_facts(session.workload_config)
        if facts:
            recorded[LAUNCH_FACTS_KEY] = {key: value for key, (_, value) in facts.items()}
        if session.workload_config == recorded:
            return session
        session = session.model_copy(update={"workload_config": recorded})
        await self._repository.update(session)
        return session

    # -- A workflow run's unit: members hosted by the unit root ----------------------------

    #: The workload-config keys that place a session (on the pool, or with a host selector).
    #: A member runs where its unit does, so it carries the unit root's.
    _PLACEMENT_KEYS = (
        "_compute_execution",
        "execution_profile",
        "compute_profile",
        "runtime_grants",
        "host_selector",
    )

    def member_chat_endpoint(self, member: Session) -> str:
        """The chat endpoint of a member of a unit, as its runtime names it.

        Asked of the pod manager exactly as for an ordinary session at its start: the
        runtime that hosts the member knows where its page is (a gateway route, the
        member's own port, a path on the unit's ingress). One that names none is reached
        through Forge's own session proxy, which dials the member's broker target.
        """
        return (
            self._pod_manager.initial_chat_endpoint(member)
            or f"{self._public_ws_origin}/s/{member.id}/session"
        )

    async def hosted_member_launches(
        self, unit_id: UUID, member_id: UUID | None = None
    ) -> list[HostedMemberLaunch]:
        """The launches of a unit's members: each one's own session and spec.

        This is the member source every pod manager that hosts units is composed with. Each
        spec is what the contributor pipeline makes for the member as if it were started on
        its own, carrying the credential of the launch ``ForgeService`` recorded for it, so a
        member keeps its own persona, prompts, credential, home and outcome. ``member_id``
        asks for one member only, to start it again in place. Members are ordered by port.
        """
        unit = await self._repository.get(unit_id)
        if unit is None:
            raise SessionNotFoundError(unit_id)
        if unit_id not in self._unit_principals:
            raise HostedUnitError(
                f"Unit {unit_id} was not started by this Forge process, so there is nobody to "
                "build its members' specs for; stop the run and start it again"
            )
        principal = self._unit_principals[unit_id]
        members = [
            m for m in await self._repository.list_hosted(unit_id) if member_id in (None, m.id)
        ]
        if member_id is not None and not members:
            raise HostedUnitError(f"Session {member_id} is not a member of unit {unit_id}")
        launches: list[HostedMemberLaunch] = []
        for member in members:
            member = await self._placed_with(unit, member)
            launch = HostedLaunch.model_validate(member.workload_config.get(HOSTED_LAUNCH_KEY))
            built, spec = await self._build_spec(
                member,
                principal,
                launch.definition,
                launch.launch_spec,
                launch.terminal_restricted,
                credential_names=launch.credential_names,
                integration_ids=launch.integration_ids,
                resource_config=launch.resource_config or None,
                system_prompt=launch.system_prompt,
                initial_prompt=launch.initial_prompt,
                workload_type=launch.workload_type,
                workload_config=without_forge_mcp(member.workload_config),
            )
            launches.append(HostedMemberLaunch(session=built, spec=spec))
        return launches

    async def _unit_member_contexts(
        self, session: Session, principal: Principal | None
    ) -> tuple[UnitMemberContext, ...]:
        """What the members of ``session`` need, when it is a unit root; else nothing.

        The members are fixed when the unit starts, so the root's pipeline sees all of them.
        The pod is the root's, so the injection the pod carries (secrets, for one) is the
        root's and has to cover them: each member's connections are resolved exactly as
        its own launch resolves them.
        """
        if not session.is_unit_root:
            return ()
        contexts: list[UnitMemberContext] = []
        for member in await self._repository.list_hosted(session.id):
            launch = HostedLaunch.model_validate(member.workload_config.get(HOSTED_LAUNCH_KEY))
            member_config = without_resolved_connections(without_forge_mcp(member.workload_config))
            connections = await self._resolve_connections(
                member, principal, launch.integration_ids or None, member_config, launch.definition
            )
            contexts.append(
                UnitMemberContext(
                    session_id=str(member.id),
                    owner_id=member.owner_id,
                    tenant_id=member.tenant_id,
                    credential_names=tuple(launch.credential_names),
                    integration_ids=tuple(c.id for c in connections),
                    integration_connections=tuple(connections),
                    workload_config=member_config,
                )
            )
        return tuple(contexts)

    async def _placed_with(self, unit: Session, member: Session) -> Session:
        """``member`` carrying the placement of ``unit``, stored: it runs where its unit does."""
        placed = {
            key: unit.workload_config[key]
            for key in self._PLACEMENT_KEYS
            if key in unit.workload_config
        }
        if all(member.workload_config.get(key) == value for key, value in placed.items()):
            return member
        return await self._repository.update(
            member.model_copy(update={"workload_config": {**member.workload_config, **placed}})
        )

    async def restart_hosted_member(self, member: Session, principal: Principal | None) -> None:
        """Start one member's process again in its running unit, under its current launch.

        The pod manager restarts the process in place, or asks the member's own Skuld to
        restart its harness and re-read its credential; one that can do neither raises.
        A restart is never skipped silently.
        """
        if member.hosted_by is None:
            raise HostedUnitError(f"Session {member.id} is not a member of a unit")
        if member.hosted_by not in self._unit_principals:
            self._unit_principals[member.hosted_by] = principal
        await self._pod_manager.restart_hosted_member(member)

    async def end_hosted_member(
        self, member: Session, principal: Principal | None, *, unit_running: bool
    ) -> Session:
        """End a member: its process (when its unit keeps running), credential and identity.

        A member has no pod of its own, so while its unit runs the pod manager stops its
        process (or its Skuld is asked to), and raises when it cannot: a member recorded as
        stopped while its harness runs would be a lie. When the unit itself has stopped
        there is nothing left to stop. A member that failed keeps why it failed.
        """
        if member.status in (SessionStatus.STOPPED, SessionStatus.ARCHIVED):
            return member
        if unit_running:
            await self._pod_manager.stop_hosted_member(member)
        context = (
            SessionContext(principal=principal, **await self._execution_context(member))
            if self._contributors
            else None
        )
        await self._run_cleanup(member, principal, context=context)
        ended = member.with_cleared_endpoints()
        if member.status != SessionStatus.FAILED:
            ended = ended.with_status(SessionStatus.STOPPED).model_copy(update={"error": None})
        stored = await self._repository.update(ended)
        await self._cancel_secret_requests(member.id)
        await self._retire_mesh_identity(member.id, launch_id_of(member.workload_config))
        if self._broadcaster is not None:
            await self._broadcaster.publish_session_updated(stored)
        return stored

    def check_mcp_servers(self, names: Iterable[str]) -> None:
        """Refuse a new session that asks for an MCP server the catalogue does not have."""
        catalogue_entries(names, self._mcp_server_provider)

    def with_mcp_server_hosts(self, names: Iterable[str], workload_config: dict) -> dict:
        """*workload_config* placed on a host that has every server in *names*.

        Raises:
            MCPServerHostError: when a server needs host tags this Forge cannot place by
                (no compute pool) or the launch's own host selector cannot take.
        """
        servers = catalogue_servers(names, self._mcp_server_provider)
        placed = with_server_host_tags(workload_config, servers)
        if placed is not workload_config and self._execution_resolver is None:
            needing = ", ".join(sorted(s.name for s in servers if s.host_tags))
            raise MCPServerHostError(
                f"MCP servers {needing} run only on tagged hosts, and this Forge has no "
                "compute pool to place a session on one; take them out of its mcp_servers "
                "catalogue or ask for them on a Forge whose hosts have them"
            )
        return placed

    def require_host_placement(self, workload_config: dict) -> None:
        """Refuse a machine selector on a Forge that has no machines to choose from.

        Raises:
            ExecutionSelectionError: for a malformed selector, or for one this Forge
                would otherwise ignore.
        """
        try:
            selector = requested_host_selector(workload_config)
        except ValueError as exc:
            raise ExecutionSelectionError(str(exc)) from exc
        if not selector.tags or self._pod_manager.places_on_hosts:
            return
        raise HostPlacementError(
            "This Forge has no registered machines, so it cannot place a session on one "
            f"tagged {sorted(selector.tags)}; send the launch to a Forge that has them"
        )

    def validate_launch_spec(self, workload_config: dict | None, launch_spec: str | None) -> None:
        """Refuse a launch shape this Forge cannot give, before any session row exists.

        Raises :class:`InvalidLaunchSpecError` for an unknown or malformed
        ``workload_config.launch_spec``, for ``voiceRunner`` given as the
        registry ``launch_spec``, and for ``voiceRunner`` on a pod manager that
        does not hand the broker its ``claudeStream`` values (it would start an
        unrestricted agent).
        """
        refuse_registry_voice_runner(launch_spec)
        name, _ = requested_launch_spec(workload_config)
        if name != VOICE_RUNNER:
            return
        if not getattr(self._pod_manager, "carries_claude_stream", False):
            backend = (
                getattr(self._pod_manager, "runtime_backend", None)
                or type(self._pod_manager).__name__
            )
            raise InvalidLaunchSpecError(
                f"workload_config.launch_spec 'voiceRunner' needs the local process runtime; "
                f"this Forge launches sessions on {backend!r}, which cannot carry its "
                "read-only Claude restrictions"
            )

    def check_forge_mcp_grants(
        self,
        principal: Principal | None,
        requested: Iterable[ForgeMcpGrant | str],
        *,
        launch_spec: str | None,
        role: str | None = None,
        workload_config: dict | None = None,
    ) -> None:
        """Refuse a new session whose grants exceed a session-credential caller's own.

        The new session's project ``role`` counts: a session credential cannot file
        a peer under a role whose ``forge_mcp.role_grants`` it does not hold itself.
        Raises :class:`ForgeMcpGrantEscalationError`. Callers that are not session
        credentials (humans, PATs) may grant anything.
        """
        if principal is None or principal.token_use != FORGE_SESSION_TOKEN_USE:
            return
        wanted = (
            frozenset(normalize_grants(requested))
            | launch_spec_grants(self._launch_spec_for(launch_spec))
            | self._role_grants(role)
            | frozenset(
                normalize_grants(
                    launch_spec_grant_names(workload_config, self._voice_runner_grants)
                )
            )
        )
        beyond = wanted - grants_from_scopes(principal.scopes)
        if beyond:
            raise ForgeMcpGrantEscalationError(None, beyond)

    def _with_forge_mcp_launch(
        self,
        session: Session,
        principal: Principal | None,
        workload_config: dict | None,
        launch_spec: str | None,
    ) -> dict:
        """Merge this start's grants into the stored ones and open a new launch.

        Grants come from the stored session row, the caller (the session-create
        request) and the launch spec this start applies. A caller holding a session
        credential may not add grants it does not hold itself.
        """
        self.validate_launch_spec(workload_config, launch_spec)
        stored = grants_in(session.workload_config, source=f"session {session.id}")
        requested = grants_in(workload_config, source="session request")
        from_spec = launch_spec_grants(self._launch_spec_for(launch_spec)) | frozenset(
            normalize_grants(launch_spec_grant_names(workload_config, self._voice_runner_grants))
        )
        added = (requested | from_spec) - stored
        if principal is not None and principal.token_use == FORGE_SESSION_TOKEN_USE:
            beyond = added - grants_from_scopes(principal.scopes)
            if beyond:
                raise ForgeMcpGrantEscalationError(session.id, beyond)
        grants = stored | requested | from_spec
        role = session.coordination.role if session.coordination is not None else None
        return with_forge_mcp(
            workload_config,
            grants=grants,
            launch_id=new_launch_id(),
            # What this launch is issued, fixed until the next start.
            launch_grants=grants | self._forge_mcp_default_grants | self._role_grants(role),
            launch_credential=self._issues_forge_session(session),
        )

    def _issues_forge_session(self, session: Session) -> bool:
        """Whether a launch of ``session`` gets a credential (what start mints)."""
        return (
            self._forge_session_tokens is not None
            and getattr(self._pod_manager, "delivers_forge_session_token", False)
            and bool(session.owner_id)
        )

    async def worked_seconds_24h(self, session_ids: list[UUID]) -> dict[UUID, int] | None:
        """Seconds Forge worked on each session in the last 24 hours (LEX-1465).

        ``None`` when this Forge records no turn spans (no span repository), so the
        figure is unknown rather than zero. Sessions without work in the window get 0.
        """
        if self._span_repository is None:
            return None
        until = datetime.now(UTC)
        worked = await self._span_repository.worked_seconds(
            session_ids, since=until - WORKED_WINDOW, until=until
        )
        return {session_id: worked.get(session_id, 0) for session_id in session_ids}

    def _role_grants(self, role: str | None) -> frozenset[ForgeMcpGrant]:
        if role is None:
            return frozenset()
        return self._forge_mcp_role_grants.get(role, frozenset())

    def forge_mcp_grants(self, session: Session) -> ForgeMcpGrants:
        """The grants this session's next credential carries, by source."""
        role = session.coordination.role if session.coordination is not None else None
        return ForgeMcpGrants(
            stored=grants_in(session.workload_config, source=f"session {session.id}"),
            default=self._forge_mcp_default_grants,
            role=role,
            by_role=self._role_grants(role),
        )

    async def get_forge_mcp_grants(
        self, session_id: UUID, principal: Principal | None
    ) -> tuple[Session, ForgeMcpGrants]:
        """An operator's view of a session's grants (refused to scoped credentials)."""
        session = await self._operator_forge_mcp_session(session_id, principal, "read")
        return session, self.forge_mcp_grants(session)

    async def set_forge_mcp_grants(
        self,
        session_id: UUID,
        grants: Iterable[ForgeMcpGrant | str],
        principal: Principal | None,
    ) -> tuple[Session, ForgeMcpGrants]:
        """Replace the session's stored grants; they take effect at its next start.

        Operator only: any scoped credential (a session's own, a build token) is
        refused, so a session can never widen its own grants or a peer's. Every
        change is appended to the audit log, and a failed audit write raises.
        Grants a launch spec carries are added back at the next start, and the
        node default and role grants apply regardless; this sets only the row's.
        """
        if self._audit_repository is None:
            raise RuntimeError(
                "Changing Forge MCP grants needs the audit log; this SessionService "
                "was built without an audit repository"
            )
        session = await self._operator_forge_mcp_session(session_id, principal, "update")
        previous = stored_grant_values(
            grants_in(session.workload_config, source=f"session {session.id}")
        )
        values = stored_grant_values(grants)
        updated = await self._repository.update_forge_mcp_grants(
            session_id, values, datetime.now(UTC)
        )
        if updated is None:
            raise SessionNotFoundError(session_id)
        await self._audit_repository.append(
            volundr_session_forge_mcp_grants_changed(
                session_id=str(session_id),
                owner_id=session.owner_id or "",
                actor_user_id=principal.user_id if principal is not None else "",
                actor_token_use=principal.token_use if principal is not None else "",
                previous_grants=previous,
                grants=values,
                source="volundr",
                tenant_id=session.tenant_id,
            )
        )
        logger.info(
            "Forge MCP grants for session %s set to %s (were %s) by %s; next start applies",
            session_id,
            values,
            previous,
            _sanitize_log(principal.user_id if principal is not None else "anonymous"),
        )
        if self._broadcaster is not None:
            await self._broadcaster.publish_session_updated(updated)
        return updated, self.forge_mcp_grants(updated)

    async def _operator_forge_mcp_session(
        self, session_id: UUID, principal: Principal | None, action: str
    ) -> Session:
        if principal is not None and (principal.token_use or principal.scopes):
            raise ForgeMcpGrantChangeRefusedError(session_id, principal.token_use or "scoped")
        session = await self._repository.get(session_id)
        if session is None:
            raise SessionNotFoundError(session_id)
        await self._check_access(session, principal, action)
        return session

    async def issue_forge_session_credential(
        self,
        session_id: UUID,
        principal: Principal | None,
        *,
        launch_id: str,
        broker_accepts_token: bool,
    ) -> IssuedForgeSessionToken | None:
        """The current launch's credential, for a broker that fetches its own.

        A VM runtime cannot put the credential in what it sends a guest (that goes
        through audited or persisted channels), so the guest's launch wrapper
        fetches it from Forge over its callback link and keeps it only in the
        broker's process environment. The caller is the node's operator
        credential, or an anonymous caller on a Forge that admits anonymous
        operator access; any scoped credential is refused, so no session can mint
        a token for another. ``launch_id`` is the launch the requesting broker was
        started for: anything but the session's current launch is refused before
        minting, so a delayed or replayed launch gets nothing. The token carries
        the grants issued to that launch (never grants changed since, which apply
        at the next start) and is bound to it exactly as the one minted at start,
        so a restart or stop revokes it.

        Returns ``None`` when the broker gets no credential of its own: session
        tokens are turned off on this Forge, the broker does not declare credential
        isolation (an older Skuld; logged as a warning), or the session has no owner.
        Raises :class:`ForgeSessionCredentialUnavailableError` when Forge refuses
        this request (stopped session, launch not current, pod manager that does
        not deliver).
        """
        if principal is not None and (principal.token_use or principal.scopes):
            raise ForgeSessionCredentialRefusedError(session_id, principal.token_use or "scoped")
        session = await self._repository.get(session_id)
        if session is None:
            raise SessionNotFoundError(session_id)
        await self._check_access(session, principal, "update")
        if not getattr(self._pod_manager, "delivers_forge_session_token", False):
            raise ForgeSessionCredentialUnavailableError(
                session_id, "this Forge's pod manager does not deliver session credentials"
            )
        if session.status in REVOKED_STATUSES:
            raise ForgeSessionCredentialUnavailableError(
                session_id, f"the session is {session.status.value}"
            )
        current = launch_id_of(session.workload_config)
        if current is None:
            raise ForgeSessionCredentialUnavailableError(session_id, "it has no current launch")
        if launch_id != current:
            # A delayed or replayed launch of an earlier start: it gets nothing.
            raise ForgeSessionCredentialUnavailableError(
                session_id,
                f"the request is for launch {launch_id}, which is not the session's "
                f"current launch {current}",
            )
        if self._forge_session_tokens is None:
            # The operator turned session tokens off: the broker runs on its own
            # credential, as every session on this Forge does.
            logger.info(
                "Session %s gets no Forge credential of its own: "
                "forge_mcp.session_tokens.enabled is false",
                _sanitize_log(session_id),
            )
            return None
        if launch_grants_of(session.workload_config) is None:
            raise ForgeSessionCredentialUnavailableError(
                session_id,
                "its current launch was started by an earlier Forge, which recorded no "
                "launch grants; stop and start the session to give it a credential",
            )
        if credential_launch_of(session.workload_config) != current:
            # The start decided this launch gets no credential of its own (tokens
            # were off, or no owner). A configuration change since applies only at
            # the next start, as it does for recovery: nothing is minted.
            logger.info(
                "Session %s: launch %s was started without a Forge credential of its "
                "own; a new start applies the current setting",
                _sanitize_log(session_id),
                _sanitize_log(current),
            )
            return None
        if not broker_accepts_token:
            logger.warning(
                "Session %s: its broker cannot keep a session credential from its agents, "
                "so it runs on its own credential and its Forge MCP grants do not apply; "
                "upgrade Skuld on the node to apply grants",
                _sanitize_log(session_id),
            )
            return None
        issued = self._mint_forge_session(session)
        if issued is not None:
            logger.info(
                "Issued session %s its Forge credential for launch %s (grants: %s)",
                _sanitize_log(session_id),
                _sanitize_log(issued.launch_id),
                ",".join(grant.value for grant in issued.grants) or "none",
            )
        return issued

    def _launch_spec_for(self, name: str | None):
        """The launch spec a start applies (as the launch-spec contributor resolves it)."""
        if name:
            return require_system_spec(self._launch_spec_provider, name)
        if self._launch_spec_provider is None:
            return None
        return self._launch_spec_provider.get_default("session")

    def require_launch_spec(self, name: str | None) -> None:
        """Refuse a launch naming a spec this Forge does not define, before anything changes."""
        refuse_registry_voice_runner(name)
        if name:
            require_system_spec(self._launch_spec_provider, name)

    @property
    def delivers_forge_session(self) -> bool:
        """Whether a launched broker receives its session credential: the pod manager
        hands it over itself, or a projection mounts it into the session pod."""
        if self._forge_session_tokens is None:
            return False
        if getattr(self._pod_manager, "delivers_forge_session_token", False):
            return True
        return self._forge_session_projection is not None

    @property
    def delivers_forge_session_somewhere(self) -> bool:
        """Whether some launch can give its broker the session credential.

        A placement manager runs sessions on several runtimes. A feature that needs the
        credential is possible when one of them delivers it; a session placed on one that
        does not finds out at its own start, where Skuld refuses the feature by name.
        """
        if self._forge_session_tokens is None:
            return False
        if self._forge_session_projection is not None:
            return True
        somewhere = getattr(self._pod_manager, "delivers_forge_session_token_somewhere", None)
        if somewhere is not None:
            return bool(somewhere)
        return bool(getattr(self._pod_manager, "delivers_forge_session_token", False))

    def _delivers_forge_session_to(self, session: Session) -> bool:
        """Whether the pod manager that runs *session* hands its broker the credential.

        A placement manager runs a session on the local manager or on a compute pool, and
        only the one that runs it matters: a pool with no runtime configured must not
        stop a local session from getting its credential.
        """
        if self._forge_session_tokens is None:
            return False
        if self._pod_manager_delivers_to(session):
            return True
        return self._forge_session_projection is not None

    def _pod_manager_delivers_to(self, session: Session) -> bool:
        per_session = getattr(self._pod_manager, "delivers_forge_session_token_for", None)
        if per_session is not None:
            return bool(per_session(session))
        return bool(getattr(self._pod_manager, "delivers_forge_session_token", False))

    async def issue_forge_session(self, session_id: UUID) -> IssuedForgeSessionToken | None:
        """Mint a credential for the session's current launch without starting a new one.

        A guest that pulls its credentials (VM metadata delivery) refreshes them while the
        session runs; the launch id stays the one recorded at start, so the credential is
        revoked by the next start exactly like the one handed over at launch. Returns
        ``None`` when the session is gone, has no owner or no recorded launch, or no
        broker can receive a credential on this Forge.
        """
        session = await self._repository.get(session_id)
        if session is None or not session.owner_id:
            return None
        if launch_id_of(session.workload_config) is None:
            return None
        return self._mint_forge_session(session)

    async def _deliver_forge_session(
        self, session: Session, spec: SessionSpec
    ) -> IssuedForgeSessionToken | None:
        """Mint this launch's credential and hand it to the broker.

        A pod manager that delivers it itself gets it on the spec (never in values).
        Otherwise the projection publishes it (a Kubernetes Secret) and the spec only
        names the mounted file, so the token never enters values or a manifest.
        """
        credential = self._mint_forge_session(session)
        if credential is None:
            return None
        if self._pod_manager_delivers_to(session):
            return credential
        projected = await self._forge_session_projection.project(
            session_id=session.id,
            token=credential.token,
            runtime_backend=self._runtime_backend,
        )
        spec.pod_spec = _merge_pod_specs(spec.pod_spec, projected.pod_spec)
        forge_mcp = spec.values.setdefault("forgeMcp", {})
        forge_mcp["tokenFile"] = projected.token_file
        forge_mcp["grants"] = sorted(grant.value for grant in credential.grants)
        return None

    def _mint_forge_session(self, session: Session) -> IssuedForgeSessionToken | None:
        """Mint this launch's scoped credential, when a broker can receive one."""
        if not self._delivers_forge_session_to(session):
            return None
        launch_id = launch_id_of(session.workload_config)
        if launch_id is None:
            raise RuntimeError(f"Session {session.id} started without a Forge MCP launch id")
        if not session.owner_id:
            logger.info(
                "Session %s has no owner; its broker keeps its own Forge credential",
                session.id,
            )
            return None
        grants = launch_grants_of(session.workload_config)
        if grants is None:
            raise RuntimeError(f"Session {session.id} started without its Forge MCP launch grants")
        return self._forge_session_tokens.mint(
            session_id=session.id,
            session_name=session.name,
            owner_id=session.owner_id,
            tenant_id=session.tenant_id,
            grants=grants,
            launch_id=launch_id,
        )

    @staticmethod
    def _overlay_resume_session(session: Session, spec: SessionSpec) -> None:
        """Seed the broker with a conversation id to resume, when one exists.

        Imported sessions carry the harness's own session/thread id
        (``external_session_id``) and must be pinned to a resume-capable
        transport for their origin. Volundr-born sessions carry the
        ``cli_session_id`` captured from broker activity reports — restarting
        them reloads the prior conversation on whatever transport their
        definition selects (tmux, SDK, persistent subprocess, and Codex WebSocket
        all support resume).
        """
        if session.external_session_id:
            broker = spec.values.setdefault("broker", {})
            broker["resumeSessionId"] = session.external_session_id
            if session.origin == "claude":
                # Claude Code on Forge runs in tmux so the session stays steerable;
                # ``claude --resume`` reloads the imported conversation there.
                broker["cliType"] = "claude"
                broker["transport"] = "tmux-interactive"
                broker["transportAdapter"] = (
                    "skuld.transports.tmux_interactive.TmuxInteractiveTransport"
                )
            if session.origin == "codex":
                broker["cliType"] = "codex-ws"
                broker["transportAdapter"] = "skuld.transports.codex_ws.CodexWebSocketTransport"
            return

        if session.cli_session_id:
            broker = spec.values.setdefault("broker", {})
            broker.setdefault("resumeSessionId", session.cli_session_id)

    async def _run_cleanup(
        self,
        session: Session,
        principal: Principal | None,
        *,
        context: SessionContext | None = None,
    ) -> None:
        """Run contributor cleanup in reverse config order.

        Contributor failures are logged but don't block other contributors. The
        projected session credential is removed first, and a failure to remove it
        raises.
        """
        if self._forge_session_projection is not None:
            await self._forge_session_projection.remove(session.id)
        if self._communication_route_repository is not None:
            try:
                await self._communication_route_repository.deactivate_routes_for_session(session.id)
            except Exception:
                logger.warning(
                    "Failed to deactivate communication routes for session %s",
                    session.id,
                    exc_info=True,
                )

        if not self._contributors:
            return

        if context is None:
            context = SessionContext(
                principal=principal,
                **await self._execution_context(session),
            )
        for contributor in reversed(self._contributors):
            try:
                await contributor.cleanup(session, context)
            except Exception:
                logger.warning(
                    "Cleanup failed for contributor %s",
                    contributor.name,
                    exc_info=True,
                )

    async def _poll_readiness(
        self,
        session: Session,
        *,
        skip_initial_delay: bool = False,
    ) -> None:
        """Wait for backend readiness and persist a terminal runtime verdict."""
        if not skip_initial_delay:
            await asyncio.sleep(self._provisioning_initial_delay)

        try:
            result_status = await self._pod_manager.wait_for_ready(
                session, self._provisioning_timeout
            )
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("Readiness check failed for session %s", session.id)
            return

        # Re-fetch to check it's still PROVISIONING (could have been stopped/deleted)
        current = await self._repository.get(session.id)
        if current is None or current.status != SessionStatus.PROVISIONING:
            return

        if result_status in {SessionStatus.STARTING, SessionStatus.PROVISIONING}:
            logger.info(
                "Session %s is still reconciling after readiness wait",
                session.id,
            )
            return

        if result_status != SessionStatus.FAILED:
            await self._persist_reconciled_session(current, result_status)
            return

        status_detail = await self._pod_manager.status_detail(current)
        msg = status_detail or "Provisioning failed: infrastructure reported failure"
        failed = current.with_status(SessionStatus.FAILED).with_error(msg)
        stored = await self._repository.update(failed)
        if self._broadcaster is not None:
            await self._broadcaster.publish_session_updated(stored)
        await self._emit_session_failed(failed, msg)

    def _cancel_provisioning_task(self, session_id: UUID) -> None:
        """Cancel an active provisioning task if one exists."""
        task = self._provisioning_tasks.pop(session_id, None)
        if task is not None and not task.done():
            task.cancel()

    async def _emit_session_started(self, session: Session) -> None:
        """Publish volundr.session.started to Sleipnir (no-op when absent)."""
        if self._sleipnir_publisher is None or _catalog_started is None:
            return
        try:
            from volundr.domain.models import GitSource  # noqa: PLC0415

            repo = session.source.repo if isinstance(session.source, GitSource) else ""
            branch = session.source.branch if isinstance(session.source, GitSource) else ""
            event = _catalog_started(
                session_id=str(session.id),
                user_id=session.owner_id or "",
                repo=repo,
                branch=branch or "",
                source="volundr",
                correlation_id=str(session.id),
            )
            await self._sleipnir_publisher.publish(event)
        except Exception:
            logger.warning("Failed to emit volundr.session.started; continuing.", exc_info=True)

    async def _emit_session_failed(self, session: Session, error: str) -> None:
        """Publish volundr.session.failed to Sleipnir (no-op when absent)."""
        if self._sleipnir_publisher is None or _catalog_failed is None:
            return
        try:
            event = _catalog_failed(
                session_id=str(session.id),
                error=error,
                user_id=session.owner_id or "",
                source="volundr",
                correlation_id=str(session.id),
            )
            await self._sleipnir_publisher.publish(event)
        except Exception:
            logger.warning("Failed to emit volundr.session.failed; continuing.", exc_info=True)

    async def _register_communication_routes(self, session: Session) -> None:
        """Sync active external communication targets exposed by the live session."""
        if (
            self._communication_route_repository is None
            or self._session_communication_port is None
            or not session.owner_id
        ):
            return

        # The session is running whatever its routes do, so a failure here continues; but
        # its Telegram/Slack replies will not reach it, so it is an error and counted.
        try:
            targets = await self._session_communication_port.list_communication_targets(session.id)
        except Exception as exc:
            record_degraded(
                "volundr.session.communication_routes",
                f"Session {session.id} is running without its communication routes: "
                f"discovering them failed ({type(exc).__name__}: {exc}); replies on its "
                "channels will not reach it until it is restarted",
            )
            return

        for target in targets:
            route = CommunicationRoute(
                id=_communication_route_id(
                    session_id=session.id,
                    platform=target.platform.value,
                    conversation_id=target.conversation_id,
                    thread_id=target.thread_id,
                ),
                platform=target.platform,
                conversation_id=target.conversation_id,
                thread_id=target.thread_id,
                session_id=session.id,
                owner_id=session.owner_id,
                mode=target.mode,
                default_target=target.default_target,
                metadata=target.metadata,
            )
            try:
                await self._communication_route_repository.upsert_route(route)
            except Exception as exc:
                record_degraded(
                    "volundr.session.communication_routes",
                    f"Session {session.id} is running without its route "
                    f"{target.platform.value}:{target.conversation_id}/{target.thread_id}: "
                    f"saving it failed ({type(exc).__name__}: {exc})",
                )

    async def resize_session(
        self,
        session_id: UUID,
        request: ResizeRequest,
        principal: Principal | None = None,
    ) -> ResizeResult:
        """Change a session's CPU and memory, in place while it runs.

        A running session's pod is resized without a restart and the new size is kept on the
        session, so a later start has it. A session that is not running has no pod: the size
        is kept for its next start and the answer says ``stored``. A session between states
        (starting, stopping) is refused: its pod is not there to change, or is going.

        Raises :class:`ResizeRefusedError` and :class:`ResizeNotSupportedError` (see
        ``volundr.domain.session_resize``): nothing is kept when the resize is refused.
        """
        session = await self._repository.get(session_id)
        if session is None:
            raise SessionNotFoundError(session_id)
        await self._check_access(session, principal, "update")
        validate_request(request)
        if session.status is SessionStatus.RUNNING:
            result = await self._pod_manager.resize(session, request)
            kept = "The session keeps this size when it is started again"
            message = f"{result.message}. {kept}" if result.message else kept
            result = dataclasses.replace(result, message=message)
        elif session.status in (
            SessionStatus.CREATED,
            SessionStatus.STOPPED,
            SessionStatus.FAILED,
        ):
            kept_size = dict(session.workload_config.get(RESOURCE_CONFIG_KEY) or {})
            for key, value in (("memory", request.memory), ("cpu", request.cpu)):
                if value is not None:
                    kept_size[key] = value
            try:
                await self._pod_manager.ensure_size(session, kept_size)
            except (ExecutionCatalogError, ExecutionSelectionError) as exc:
                raise ResizeRefusedError(str(exc)) from exc
            result = ResizeResult(
                state=ResizeState.STORED,
                container=SESSION_CONTAINER,
                requested={
                    key: value
                    for key, value in (("memory", request.memory), ("cpu", request.cpu))
                    if value is not None
                },
                message="The session is not running: it has this size the next time it starts",
            )
        else:
            raise SessionStateError(session_id, "resize", session.status)
        # Read again: the pod's answer can take a while, and the session may have moved on.
        current = await self._repository.get(session_id) or session
        stored = dict(current.workload_config.get(RESOURCE_CONFIG_KEY) or {})
        stored.update(result.requested)
        await self._repository.update(
            current.model_copy(
                update={"workload_config": {**current.workload_config, RESOURCE_CONFIG_KEY: stored}}
            )
        )
        return result

    async def stop_session(
        self,
        session_id: UUID,
        principal: Principal | None = None,
    ) -> Session:
        """Stop a session's pods."""
        session = await self._repository.get(session_id)
        if session is None:
            raise SessionNotFoundError(session_id)

        await self._check_access(session, principal, "stop")
        return await self._stop_session(session, principal)

    async def _stop_session(self, session: Session, principal: Principal | None) -> Session:
        """Stop an authorized session or complete an internal lifecycle transition."""
        session_id = session.id
        if not session.can_stop():
            raise SessionStateError(session_id, "stop", session.status)
        self._unit_principals.pop(session_id, None)

        # Cancel provisioning task if active
        self._cancel_provisioning_task(session_id)

        stopping = session.with_status(SessionStatus.STOPPING)
        stored = await self._repository.update(stopping)

        if self._broadcaster is not None:
            await self._broadcaster.publish_session_updated(stored)

        try:
            cleanup_context = None
            if self._contributors:
                cleanup_context = SessionContext(
                    principal=principal,
                    **await self._execution_context(session),
                )
            stopped = await self._pod_manager.stop(session)
            if not stopped:
                if self._runs_on_compute(session):
                    raise RuntimeError("Compute infrastructure stop was not confirmed")
                logger.warning(
                    "Pod manager could not find/cancel pods for session %s "
                    "(may already be stopped or task ID mismatch)",
                    _sanitize_log(session_id),
                )

            # Run contributor cleanup in reverse order
            await self._run_cleanup(session, principal, context=cleanup_context)

            # Stopping a failed session keeps why it failed. Clearing it here is
            # how a build that could not be scheduled ended up "stopped" with no
            # error, and the resident that commissioned it had nothing to read.
            kept_error = session.error if session.status == SessionStatus.FAILED else None
            stopped = (
                stopping.with_status(SessionStatus.STOPPED)
                .with_cleared_endpoints()
                .model_copy(update={"error": kept_error})
            )
            final = await self._repository.update(stopped)
            await self._cancel_secret_requests(session_id)
            await self._retire_mesh_identity(session_id, launch_id_of(session.workload_config))

            if self._broadcaster is not None:
                await self._broadcaster.publish_session_updated(final)

            return final
        except Exception as e:
            failed = stopping.with_status(SessionStatus.FAILED).with_error(str(e))
            stored = await self._repository.update(failed)

            if self._broadcaster is not None:
                await self._broadcaster.publish_session_updated(stored)

            raise

    async def record_activity(self, session_id: UUID, message_count: int, tokens: int) -> Session:
        """Record activity metrics for a session."""
        session = await self._repository.get(session_id)
        if session is None:
            raise SessionNotFoundError(session_id)

        updated = session.with_activity(message_count, tokens)
        return await self._repository.update(updated)

    async def archive_session(
        self,
        session_id: UUID,
        principal: Principal | None = None,
    ) -> Session:
        """Archive a session. Stops pod if running, marks as archived."""
        session = await self._repository.get(session_id)
        if session is None:
            raise SessionNotFoundError(session_id)

        await self._check_access(session, principal, "update")

        # If running/starting/provisioning, stop first
        if session.status in (
            SessionStatus.RUNNING,
            SessionStatus.STARTING,
            SessionStatus.PROVISIONING,
        ):
            await self.stop_session(session_id, principal=principal)
            session = await self._repository.get(session_id)

        # Only stopped/failed/created sessions can be archived
        if session.status not in (
            SessionStatus.STOPPED,
            SessionStatus.FAILED,
            SessionStatus.CREATED,
        ):
            raise SessionStateError(session_id, "archive", session.status)

        await self._cancel_secret_requests(session_id)
        await self._retire_mesh_identity(session_id, launch_id_of(session.workload_config))

        now = datetime.now(UTC)
        archived = session.model_copy(
            update={
                "status": SessionStatus.ARCHIVED,
                "archived_at": now,
                "updated_at": now,
                "pod_name": None,
                "chat_endpoint": None,
                "code_endpoint": None,
            }
        )
        updated = await self._repository.update(archived)

        if self._broadcaster:
            await self._broadcaster.publish_session_updated(updated)

        return updated

    async def restore_session(
        self,
        session_id: UUID,
        principal: Principal | None = None,
    ) -> Session:
        """Restore an archived session to stopped state."""
        session = await self._repository.get(session_id)
        if session is None:
            raise SessionNotFoundError(session_id)

        await self._check_access(session, principal, "update")

        if session.status != SessionStatus.ARCHIVED:
            raise SessionStateError(session_id, "restore", session.status)

        restored = session.model_copy(
            update={
                "status": SessionStatus.STOPPED,
                "archived_at": None,
                "updated_at": datetime.now(UTC),
            }
        )
        updated = await self._repository.update(restored)

        if self._broadcaster:
            await self._broadcaster.publish_session_updated(updated)

        return updated

    async def archive_stopped_sessions(self) -> list[UUID]:
        """Bulk archive all stopped sessions."""
        sessions = await self._repository.list(status=SessionStatus.STOPPED)
        archived_ids = []
        for s in sessions:
            await self.archive_session(s.id)
            archived_ids.append(s.id)
        return archived_ids

    async def reconcile_provisioning_sessions(self) -> None:
        """Re-launch polling or mark FAILED for sessions stuck in PROVISIONING.

        Called on application startup to handle sessions that were left
        in PROVISIONING state after a restart.
        """
        for starting in await self._repository.list(status=SessionStatus.STARTING):
            # Its launch stages close as soon as reconciliation settles the row.
            self._startup.watch(starting.id)
        sessions = await self._repository.list(status=SessionStatus.PROVISIONING)
        for session in sessions:
            self._startup.watch(session.id)
            logger.info(
                "Reconciling stuck PROVISIONING session %s, re-launching readiness poll",
                session.id,
            )
            task = asyncio.create_task(self._poll_readiness(session, skip_initial_delay=True))
            self._provisioning_tasks[session.id] = task
            task.add_done_callback(
                lambda t, sid=session.id: self._provisioning_tasks.pop(sid, None)
            )

    def _spawn_in_flight(self, session: Session) -> bool:
        """True while this process is still creating the session's runtime.

        A STARTING row gets its runtime from ``_provision_background``; until
        that task finishes there is nothing for the pod manager to observe, and
        an absent runtime would read as STOPPED and reap a session that is
        still being created. The task owns the transition (PROVISIONING, or
        FAILED with the cause). A STARTING row with no task here (the process
        restarted mid-spawn) is reconciled normally.

        A unit's member has no task of its own: the root's start spawns it, and the
        member is marked STARTING before that task exists (``unit_starting``). It is in
        flight while its unit is being started or its root's start task runs.
        """
        if session.status != SessionStatus.STARTING:
            return False
        if session.id in self._provisioning_tasks:
            return True
        unit = session.hosted_by
        return unit is not None and (
            unit in self._units_starting or unit in self._provisioning_tasks
        )

    @asynccontextmanager
    async def unit_starting(self, root_id: UUID) -> AsyncIterator[None]:
        """Hold a unit's members as being started while its root is started.

        The caller marks the members STARTING and then starts the root, whose start task
        spawns them; inside this block a member is not reconciled against a runtime that
        does not exist yet, which would read as STOPPED and end it before it ran.
        """
        self._units_starting.add(root_id)
        try:
            yield
        finally:
            self._units_starting.discard(root_id)

    def _reconciled_session(
        self,
        session: Session,
        actual_status: SessionStatus,
        status_detail: str | None = None,
    ) -> Session:
        """Return the corrected session row for a pod-status divergence.

        Dead runtimes clear endpoints and stamp a queryable ``liveness:`` error.
        Recovered runtimes clear stale errors and restore deterministic endpoints.
        """
        if actual_status == SessionStatus.STOPPED:
            return (
                session.with_status(SessionStatus.STOPPED)
                .with_cleared_endpoints()
                .with_error("liveness: pod is no longer running — endpoint cleared")
            )
        if actual_status == SessionStatus.FAILED:
            return (
                session.with_status(SessionStatus.FAILED)
                .with_cleared_endpoints()
                .with_error(status_detail or "liveness: session runtime is no longer available")
            )

        target_status = actual_status
        if session.status == SessionStatus.FAILED and actual_status == SessionStatus.STARTING:
            target_status = SessionStatus.PROVISIONING
        updated = session.with_status(target_status)
        return updated.model_copy(
            update={
                "chat_endpoint": session.chat_endpoint
                or self._pod_manager.initial_chat_endpoint(session),
                "code_endpoint": session.code_endpoint
                or self._pod_manager.initial_code_endpoint(session),
                "error": status_detail,
            }
        )

    async def _persist_reconciled_session(
        self,
        session: Session,
        actual_status: SessionStatus,
        status_detail: str | None = None,
    ) -> Session:
        updated = self._reconciled_session(session, actual_status, status_detail)
        final = await self._repository.update(updated)
        if final.status in _ENDED_STATUSES and session.status not in _ENDED_STATUSES:
            await self._cancel_secret_requests(final.id)
            await self._retire_mesh_identity(final.id, launch_id_of(session.workload_config))
        if self._broadcaster is not None:
            await self._broadcaster.publish_session_updated(final)
        if session.status != SessionStatus.RUNNING and final.status == SessionStatus.RUNNING:
            await self._register_communication_routes(final)
            await self._emit_session_started(final)
        return final

    async def report_orphan_slots(self) -> int:
        """Name every runtime slot still held for a session that is stopped, archived or gone.

        Report only, once per orphan: a terminal row with a live runtime can be a live session (the
        2026-09-13 startup-cleanup incident killed exactly those), so nothing is stopped
        here. Runs with the active-session reconcile, at API start and on its interval
        (LEX-1858). Returns how many were found.
        """
        found: set[str] = set()
        for session_id in await self._pod_manager.active_session_ids():
            try:
                session = await self._repository.get(UUID(session_id))
            except ValueError:
                continue
            if session is not None and session.status not in {
                SessionStatus.STOPPED,
                SessionStatus.ARCHIVED,
            }:
                continue
            if session is not None and self._spawn_in_flight(session):
                continue
            found.add(session_id)
            if session_id in self._reported_orphan_slots:
                continue
            logger.warning(
                "Reconcile: session %s is %s but its runtime still holds a slot; "
                "not stopped automatically (stop it to free the slot)",
                session_id,
                session.status.value if session is not None else "unknown to this Forge",
            )
        # Each orphan is named once, when first seen, not on every pass.
        self._reported_orphan_slots = found
        return len(found)

    async def reconcile_active_sessions(self) -> int:
        """Reconcile stored session rows against the pod manager.

        Active rows follow runtime state. In Kubernetes mode, failed rows may
        recover from a Ready HelmRelease and terminal rows shed orphaned runtime
        resources. Intentional terminal states are never resurrected.

        Because the verdict comes from ``pod_manager.status()`` and not a
        heartbeat clock, an idle-but-alive session is never false-reaped — this is
        the mechanism the disabled-by-default last_active reaper could not provide.

        Returns the number of sessions reconciled.
        """
        statuses = [
            SessionStatus.STARTING,
            SessionStatus.PROVISIONING,
            SessionStatus.RUNNING,
            SessionStatus.STOPPING,
        ]
        durable_compute = self._runtime_backend == "vm" or self._execution_resolver is not None
        if self._runtime_backend == "kubernetes":
            statuses.extend(
                [
                    SessionStatus.FAILED,
                    SessionStatus.STOPPED,
                    SessionStatus.ARCHIVED,
                ]
            )
        elif durable_compute:
            # Kubernetes sheds orphaned resources for terminal rows on its own,
            # so only FAILED (a row a provisioning-cleanup failure can leave
            # bound to still-running compute) needs to keep being swept for a
            # durable-compute backend; see the comment in _provision_background.
            statuses.append(SessionStatus.FAILED)
        sessions = [
            session for status in statuses for session in await self._repository.list(status=status)
        ]
        reconciled = 0
        for session in sessions:
            if self._spawn_in_flight(session):
                continue
            if session.status == SessionStatus.FAILED and self._runtime_backend != "kubernetes":
                if not self._runs_on_compute(session):
                    continue
                # Swept only to release compute a failed cleanup left bound. Never
                # ask for its status: a VM runtime reports a still-bound lease as
                # provisioning and restarts it, which would resurrect the session.
                if await self._pod_manager.stop(session):
                    reconciled += 1
                continue

            actual_status = _booting_status(session, await self._pod_manager.status(session))

            if session.status in {
                SessionStatus.STOPPING,
                SessionStatus.STOPPED,
                SessionStatus.ARCHIVED,
            }:
                if actual_status == SessionStatus.STOPPED:
                    if session.status != SessionStatus.STOPPING:
                        continue
                    stopped = (
                        session.with_status(SessionStatus.STOPPED)
                        .with_cleared_endpoints()
                        .model_copy(update={"error": None})
                    )
                    final = await self._repository.update(stopped)
                    if self._broadcaster is not None:
                        await self._broadcaster.publish_session_updated(final)
                    reconciled += 1
                    continue
                if await self._pod_manager.stop(session):
                    reconciled += 1
                continue

            if session.status == SessionStatus.FAILED and actual_status in {
                SessionStatus.FAILED,
                SessionStatus.STOPPED,
            }:
                if actual_status == SessionStatus.FAILED and await self._pod_manager.stop(session):
                    reconciled += 1
                continue

            # Only live rows use the detail; asking for it on every terminal row
            # costs a cluster read per stopped session per pass.
            status_detail = await self._pod_manager.status_detail(session)

            if actual_status == session.status:
                if (
                    actual_status in {SessionStatus.STARTING, SessionStatus.PROVISIONING}
                    and session.error != status_detail
                ):
                    await self._persist_reconciled_session(session, actual_status, status_detail)
                    reconciled += 1
                continue

            logger.info(
                "Reconciling active session %s from %s to %s",
                session.id,
                session.status.value,
                actual_status.value,
            )
            final = await self._persist_reconciled_session(session, actual_status, status_detail)
            reconciled += 1
            if actual_status == SessionStatus.FAILED and self._runtime_backend == "kubernetes":
                await self._pod_manager.stop(final)
        await self.report_orphan_slots()
        return reconciled

    async def reconcile_session_if_active(self, session_id: UUID) -> Session | None:
        """Reconcile one active or recoverable failed row and return it."""
        session = await self._repository.get(session_id)
        if session is None:
            return None
        reconcilable_statuses = {
            SessionStatus.STARTING,
            SessionStatus.PROVISIONING,
            SessionStatus.RUNNING,
        }
        if self._runtime_backend == "kubernetes":
            reconcilable_statuses.add(SessionStatus.FAILED)
        if session.status not in reconcilable_statuses or self._spawn_in_flight(session):
            return session

        actual_status = _booting_status(session, await self._pod_manager.status(session))
        status_detail = await self._pod_manager.status_detail(session)
        if actual_status == session.status:
            if (
                actual_status in {SessionStatus.STARTING, SessionStatus.PROVISIONING}
                and session.error != status_detail
            ):
                return await self._persist_reconciled_session(session, actual_status, status_detail)
            return session

        logger.info(
            "Reconciling session %s from %s to %s",
            session.id,
            session.status.value,
            actual_status.value,
        )
        if session.status == SessionStatus.FAILED and actual_status in {
            SessionStatus.FAILED,
            SessionStatus.STOPPED,
        }:
            return session

        return await self._persist_reconciled_session(session, actual_status, status_detail)

    async def mark_session_dead(self, session_id: UUID) -> Session | None:
        """Force a single session to be reconciled against the pod manager NOW.

        Invoked from out-of-band death signals (a local broker process exiting, a
        WS proxy that can't reach the pod) so the row reflects reality promptly
        instead of waiting for the next periodic sweep. Pod-status authoritative:
        if the pod manager still reports the session live, the row is left
        untouched (no false reap).
        """
        return await self.reconcile_session_if_active(session_id)


#: Statuses of a session that no longer runs: its secret requests are closed with it.
_ENDED_STATUSES = frozenset({SessionStatus.STOPPED, SessionStatus.FAILED, SessionStatus.ARCHIVED})


def _booting_status(session: Session, actual_status: SessionStatus) -> SessionStatus:
    """Keep a provisioning row provisioning while its runtime is still coming up.

    Pod managers report a runtime that is not ready yet as STARTING. Writing that
    back moves the row away from PROVISIONING, which ``_poll_readiness`` requires
    to record the verdict, so the session would only reach RUNNING on a later read.
    """
    if session.status == SessionStatus.PROVISIONING and actual_status == SessionStatus.STARTING:
        return SessionStatus.PROVISIONING
    return actual_status


def _communication_route_id(
    *,
    session_id: UUID,
    platform: str,
    conversation_id: str,
    thread_id: str | None,
) -> UUID:
    """Return a stable route UUID for a session communication target."""
    value = (
        f"volundr:communication-route:{session_id}:{platform}:{conversation_id}:{thread_id or ''}"
    )
    return uuid5(NAMESPACE_URL, value)
