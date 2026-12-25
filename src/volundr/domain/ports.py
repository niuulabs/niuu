"""Port interfaces for the domain layer.

Ports define the boundaries between the domain and infrastructure.
Adapters implement these interfaces.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

from credentials.ports import (  # noqa: F401
    MCPServerProvider,
    SecretAlreadyExistsError,
    SecretManager,
    SecretMountStrategy,
    SecretValidationError,
)
from identity.models import Resource  # noqa: F401
from identity.ports import AuthorizationPort, TenantRepository, UserRepository  # noqa: F401
from niuu.domain.outcome import OutcomeField
from niuu.ports.credentials import CredentialStorePort  # noqa: F401
from niuu.ports.git import (
    GitAuthError,  # noqa: F401
    GitProvider,  # noqa: F401
    GitRepoNotFoundError,  # noqa: F401
    GitWorkflowProvider,  # noqa: F401
)
from niuu.ports.identity import (
    IdentityPort,  # noqa: F401
    InvalidTokenError,  # noqa: F401
    UserProvisioningError,  # noqa: F401
)
from niuu.ports.integrations import IntegrationRepository  # noqa: F401
from niuu.ports.session_proxy import SessionProxyTarget
from tracker.ports import IssueTrackerProvider, ProjectMappingRepository  # noqa: F401
from volundr.domain.log_projection import project_payload
from volundr.domain.models import (  # noqa: F401
    HOSTED_MEMBERS_KEY,
    Chronicle,
    ClusterResourceInfo,
    CommunicationRoute,
    CredentialEnrollment,
    CredentialEnrollmentPoll,
    CredentialMapping,
    DeviceToken,
    ExternalSessionRecord,
    IntegrationConnection,
    LaunchSpec,
    MCPServerConfig,
    Model,
    ModelProvider,
    PodSpecAdditions,
    Principal,
    ProjectMapping,
    PromptScope,
    PushMessage,
    PVCRef,
    RealtimeEvent,
    ResidentBackend,
    ResidentCondition,
    ResidentDeploymentProfile,
    ResidentEndpoint,
    ResidentEngine,
    ResidentLogPage,
    ResidentObservedState,
    ResidentRuntime,
    ResidentSession,
    RoomParticipantInfo,
    RoomRoster,
    SavedPrompt,
    SecretInfo,
    SecretMountSpec,
    SecretType,
    Session,
    SessionCommunicationTarget,
    SessionEvent,
    SessionEventType,
    SessionLogEntry,
    SessionSpan,
    SessionSpec,
    SessionStatus,
    Stats,
    StorageQuota,
    Tenant,
    TenantMembership,
    TimelineEvent,
    TokenUsageRecord,
    TrackerConnectionStatus,
    TrackerIssue,
    TranslatedResources,
    User,
    Workspace,
    WorkspaceStatus,
)
from volundr.domain.projects import SessionCoordination
from volundr.domain.push import PushTokenKind
from volundr.domain.session_bookmarks import (
    BookmarkCursor,
    BookmarkTarget,
    SessionBookmark,
    SessionBookmarkListing,
)
from volundr.domain.session_changes import SessionChanges
from volundr.domain.session_icons import SessionIconImages
from volundr.domain.session_participants import (
    ParticipantCandidate,
    ParticipantRole,
    SessionParticipant,
)
from volundr.domain.session_read_state import SessionReadState, SessionReadStateChange
from volundr.domain.session_resize import ResizeNotSupportedError, ResizeRequest, ResizeResult
from volundr.domain.session_runtimes import SessionRuntimeOffer
from volundr.domain.session_size import SessionSize, SlotSize, require_size
from volundr.domain.session_startup import SessionStartup, StartupStage
from volundr.domain.tool_frames import names_tool

__all__ = [
    "AuthorizationPort",
    "CredentialStorePort",
    "GitAuthError",
    "GitProvider",
    "GitRepoNotFoundError",
    "GitWorkflowProvider",
    "IntegrationRepository",
    "PATRepository",
    "Resource",
]


@dataclass(frozen=True)
class PodStartResult:
    """Result from starting session pods."""

    chat_endpoint: str
    code_endpoint: str
    pod_name: str


@dataclass(frozen=True)
class Playability:
    """One persona on the harness a model's session would run, and why it cannot, if so."""

    model: str
    definition: str
    transport: str
    reasons: tuple[str, ...]

    @property
    def playable(self) -> bool:
        return not self.reasons


class PersonaNotPlayableError(ValueError):
    """A session's persona cannot be played on the harness its model runs; nothing started."""


class PersonaPlayabilityPort(ABC):
    """Whether a session's persona can be played on the harness its model runs."""

    @abstractmethod
    def check(
        self, model: str, persona: Mapping[str, Any], *, definition: str | None = None
    ) -> Playability:
        """The harness a session of ``model`` would run, and its refusals of ``persona``."""


class SessionRepository(ABC):
    """Port for session persistence operations."""

    @abstractmethod
    async def create(self, session: Session) -> Session:
        """Persist a new session."""

    @abstractmethod
    async def get(self, session_id: UUID) -> Session | None:
        """Retrieve a session by ID. Returns None if not found."""

    @abstractmethod
    async def get_many(self, session_ids: list[UUID]) -> dict[UUID, Session]:
        """Retrieve multiple sessions by ID. Returns a dict mapping ID to Session."""

    @abstractmethod
    async def list(
        self,
        status: SessionStatus | None = None,
        tenant_id: str | None = None,
        owner_id: str | None = None,
    ) -> list[Session]:
        """Retrieve sessions, filtered by status/tenant/owner."""

    @abstractmethod
    async def list_by_project(self, project_ids: list[UUID], tenant_id: str) -> list[Session]:
        """Sessions of *tenant_id* attached to any of the projects, newest first."""

    @abstractmethod
    async def list_by_workflow_runs(self, run_ids: list[str]) -> list[Session]:
        """Sessions whose ``workload_config.workflow_run_id`` is any of *run_ids*, across
        tenants, oldest first. Callers scope the result to the caller they answer."""

    @abstractmethod
    async def update(self, session: Session, *, opens_launch: bool = False) -> Session:
        """Update an existing session.

        ``workload_config.forge_mcp`` (grants and launch, managed independently) is
        written only when ``opens_launch`` is true, by a start recording its new
        launch. Every other update keeps the stored block, whatever the snapshot holds.
        """

    @abstractmethod
    async def attach_to_unit(
        self, session_id: UUID, unit_id: UUID, base_port: int
    ) -> Session | None:
        """Make ``session_id`` a member of the unit rooted at ``unit_id``, atomically.

        The unit row is locked while the member is attached, so a unit cannot start
        between the check and the write. The member's port is one above the unit's highest
        member port (``base_port`` for the first) and is unique within the unit. Returns
        the stored member, or ``None`` when the unit does not exist or has already
        started (its status is not ``created``). Hosting is never written by an
        ordinary ``update``.
        """

    @abstractmethod
    async def list_hosted(self, unit_id: UUID) -> list[Session]:
        """The members of the unit rooted at ``unit_id``, ordered by port."""

    @abstractmethod
    async def update_coordination(
        self, session: Session, coordination: SessionCoordination | None
    ) -> Session | None:
        """Atomically replace membership if its revision and access scope still match.

        ``None`` removes the session from its project.

        Preserve runtime fields; invalidate the old launch brief. None means conflict.
        Ordinary updates must never overwrite this independently managed state.
        """

    @abstractmethod
    async def update_description(
        self, session_id: UUID, changes: dict[str, str | None], now: datetime
    ) -> Session | None:
        """Write only the given description keys (normalized; ``None`` clears).

        A key's ``*_updated_at`` stamp (and ``updated_at``) moves to ``now`` only
        when its stored value actually changes. Returns the stored session, or
        ``None`` when it no longer exists. Ordinary updates never write these columns.
        """

    @abstractmethod
    async def set_icon(
        self, session_id: UUID, icon: SessionIconImages | None, now: datetime
    ) -> Session | None:
        """Store (or, with ``None``, remove) the session's icon renditions.

        ``icon_etag`` follows in the same transaction; ``updated_at`` moves to ``now``
        only when the stored etag changes. Returns the stored session, or ``None`` when
        it no longer exists. Ordinary updates never write ``icon_etag``.
        """

    @abstractmethod
    async def get_icon(self, session_id: UUID, size: int) -> tuple[str, bytes] | None:
        """The stored ``(etag, png)`` of one rendition, or ``None`` when there is no icon."""

    @abstractmethod
    async def update_forge_mcp_grants(
        self, session_id: UUID, grants: list[str], now: datetime
    ) -> Session | None:
        """Replace only ``workload_config.forge_mcp.grants``; keep the launch id.

        Returns the stored session, or ``None`` when it no longer exists. The
        running launch's credential is unchanged; the next start mints from these.
        """

    @abstractmethod
    async def update_startup(self, session_id: UUID, startup: SessionStartup) -> Session | None:
        """Replace only the session's launch stages.

        The startup recorder is the column's only writer; ordinary updates never
        write it, so a lifecycle update with a stale copy cannot lose a stage.
        Returns the stored session, or ``None`` when it no longer exists.
        """

    @abstractmethod
    async def get_read_states(
        self,
        session_ids: list[UUID],
        user_id: str,
    ) -> dict[UUID, SessionReadState]:
        """Bulk per-reader inbox projection; no transcript downloads or lifecycle mutations."""

    @abstractmethod
    async def change_read_state(
        self,
        session_id: UUID,
        user_id: str,
        change: SessionReadStateChange,
    ) -> SessionReadState:
        """Atomically apply a revision-checked read/unread action for this reader only."""

    @abstractmethod
    async def changes_since(self, cursor: int, reader_id: str | None) -> SessionChanges:
        """Sessions written at or after *cursor*, counting *reader_id*'s read state.

        ``cursor=0`` names every session. The returned cursor is the one to pass
        next time; see ``SessionChanges``.
        """

    @abstractmethod
    async def list_stale_running(self, older_than: datetime) -> list[Session]:
        """Return RUNNING sessions whose last_active is at/before older_than.

        Used by liveness reconciliation to find sessions whose broker has gone
        silent (no activity heartbeat) and should be marked stopped.
        """

    @abstractmethod
    async def delete(self, session_id: UUID) -> bool:
        """Delete a session. Returns True if deleted, False if not found."""


@dataclass(frozen=True)
class OpenShellCredentialGrantToken:
    """OAuth token response returned to an OpenShell sandbox supervisor."""

    access_token: str
    expires_in: int = 300
    token_type: str = "Bearer"


@dataclass(frozen=True)
class CodexAuthTokens:
    """Externally managed ChatGPT tokens safe to expose to one user workload."""

    access_token: str
    account_id: str
    expires_in: int
    plan_type: str = ""


class CodexCredentialBrokerPort(ABC):
    """Resolve a user's managed Codex credential without exposing its refresh token."""

    @abstractmethod
    async def get_tokens(
        self,
        *,
        owner_id: str,
        tenant_id: str,
        credential_name: str,
        credential_field: str,
        force_refresh: bool = False,
        previous_access_token_sha256: str = "",
    ) -> CodexAuthTokens:
        """Return an access token and account metadata for one user credential."""


class OpenShellCredentialGrantPort(ABC):
    """Exchange an OpenShell sandbox JWT-SVID for one authorized credential."""

    @abstractmethod
    async def exchange_credential_grant(
        self,
        *,
        client_assertion: str,
        client_assertion_type: str,
        grant_type: str,
        audience: str,
        scope: str,
    ) -> OpenShellCredentialGrantToken:
        """Validate the sandbox identity and return a short-lived credential value."""


class CredentialEnrollmentRepository(ABC):
    """Persistence boundary for interactive credential enrollment attempts."""

    @abstractmethod
    async def save(self, enrollment: CredentialEnrollment) -> CredentialEnrollment:
        """Create or update an enrollment."""

    @abstractmethod
    async def get(self, enrollment_id: UUID) -> CredentialEnrollment | None:
        """Get one enrollment by ID."""

    @abstractmethod
    async def find_active(self, connection_id: str) -> CredentialEnrollment | None:
        """Return the active enrollment for a connection, if one exists."""

    @abstractmethod
    async def list_expired_active(self, now: datetime) -> list[CredentialEnrollment]:
        """Return active enrollments whose user challenge has expired."""


class CredentialEnrollmentRunnerPort(ABC):
    """Launch and inspect a trusted interactive provider-login runtime."""

    @abstractmethod
    def supports_enrollment(self, method: str) -> bool:
        """Return whether this runner implements the configured enrollment method."""

    def available_for(self, slug: str, method: str) -> bool:
        """Whether *slug* can be enrolled here right now (e.g. a client id is configured)."""
        del slug
        return self.supports_enrollment(method)

    @abstractmethod
    async def start_enrollment(
        self,
        enrollment: CredentialEnrollment,
    ) -> CredentialEnrollment:
        """Launch the runtime and return the user-facing challenge."""

    @abstractmethod
    async def poll_enrollment(
        self,
        enrollment: CredentialEnrollment,
    ) -> CredentialEnrollmentPoll:
        """Inspect the runtime without exposing secret values to the caller."""

    @abstractmethod
    async def cancel_enrollment(self, enrollment: CredentialEnrollment) -> None:
        """Destroy any runtime resources belonging to the enrollment."""

    async def submit_code(self, enrollment: CredentialEnrollment, code: str) -> None:
        """Pass a browser authorization code to a login that requires one."""
        raise ValueError("This login does not accept a browser authorization code")


class ExternalSessionProvider(ABC):
    """Port for discovering CLI sessions that live outside Volundr.

    Implementations scan a harness's native session store (e.g. Claude
    Code's ``~/.claude/projects`` or Codex's ``~/.codex/sessions``) so
    stopped or live sessions can be listed and imported as Volundr
    sessions.
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """Unique provider key (e.g. 'claude-code', 'codex')."""
        raise NotImplementedError

    @property
    @abstractmethod
    def harness(self) -> str:
        """CLI harness the sessions belong to ('claude' or 'codex')."""
        raise NotImplementedError

    @abstractmethod
    async def list_sessions(self) -> list[ExternalSessionRecord]:
        """Discover sessions in the harness's store, newest first."""
        raise NotImplementedError

    @abstractmethod
    async def get_session(self, external_id: str) -> ExternalSessionRecord | None:
        """Look up a single session by its native identifier."""
        raise NotImplementedError

    async def read_transcript(self, external_id: str, session_id: UUID) -> list[SessionLogEntry]:
        """Read native history as ordered replayable frames for a Forge session.

        Adapters preserve native timestamps and identities, and exclude injected
        instructions and private reasoning. Reading must never invoke the CLI.
        """
        raise NotImplementedError("This provider does not support transcript import")


class CommunicationRouteRepository(ABC):
    """Port for external communication route persistence."""

    @abstractmethod
    async def upsert_route(self, route: CommunicationRoute) -> CommunicationRoute:
        """Create or update a communication route."""

    @abstractmethod
    async def get_active_route(
        self,
        platform: str,
        conversation_id: str,
        thread_id: str | None,
    ) -> CommunicationRoute | None:
        """Return the active route for a platform/conversation/thread."""

    @abstractmethod
    async def deactivate_routes_for_session(self, session_id: UUID) -> int:
        """Deactivate all active routes for a session."""

    @abstractmethod
    async def list_routes_for_session(self, session_id: UUID) -> list[CommunicationRoute]:
        """List routes registered for a session."""


class CommunicationCursorRepository(ABC):
    """Port for persistent inbound-consumer cursors."""

    @abstractmethod
    async def get_cursor(self, platform: str, consumer_key: str) -> str | None:
        """Return the stored cursor for a consumer, if any."""

    @abstractmethod
    async def upsert_cursor(self, platform: str, consumer_key: str, cursor: str) -> None:
        """Persist the latest consumer cursor."""


class SessionParticipantRepository(ABC):
    """Port for durable per-session collaboration grants (shared agent rooms).

    ``list_active_for_session`` filters on the stored ``status`` only; expiry
    is judged uniformly by ``SessionParticipant.is_active`` (see
    ``compute_room_grants``), never re-derived here, so a clock read in SQL
    can never disagree with the one Cedar attribution uses.
    """

    @abstractmethod
    async def invite(
        self,
        session_id: UUID,
        user_id: str,
        tenant_id: str,
        role: ParticipantRole,
        invited_by: str,
        expires_at: datetime | None,
    ) -> SessionParticipant:
        """Create, or re-invite, a grant. Always resets status to INVITED."""

    @abstractmethod
    async def accept(self, session_id: UUID, user_id: str) -> SessionParticipant | None:
        """Transition an INVITED grant to ACTIVE. Returns None if none is invited."""

    @abstractmethod
    async def revoke(self, session_id: UUID, user_id: str) -> SessionParticipant | None:
        """Transition a grant to REVOKED. Returns None if no grant exists."""

    @abstractmethod
    async def get(self, session_id: UUID, user_id: str) -> SessionParticipant | None:
        """Return the grant for one (session, user) pair, if any."""

    @abstractmethod
    async def list_for_session(self, session_id: UUID) -> list[SessionParticipant]:
        """Return every grant (any status) for a session."""

    @abstractmethod
    async def list_active_for_session(self, session_id: UUID) -> list[SessionParticipant]:
        """Return grants with status=ACTIVE. Callers still filter expiry."""

    @abstractmethod
    async def list_active_for_user(self, user_id: str) -> list[SessionParticipant]:
        """Return every status=ACTIVE grant for a user, across sessions.

        Used to widen session *listing* to sessions the user actively
        participates in but does not own (see ``SessionParticipantService.
        list_participant_sessions``) — a visibility grant, not a Cedar
        read/list grant.
        """

    @abstractmethod
    async def list_invited_for_user(self, user_id: str) -> list[SessionParticipant]:
        """Return every status=INVITED grant for a user, across sessions.

        Lets the invitee find the invitation in their session list and accept or
        decline it. Callers still filter expiry (``SessionParticipant.is_pending``).
        """

    @abstractmethod
    async def count_active_for_sessions(
        self, session_ids: list[UUID], now: datetime
    ) -> dict[UUID, int]:
        """Active, unexpired grants per session, for all of ``session_ids`` in one read.

        ``now`` is the instant expiry is judged at (``SessionParticipant.is_active`` judges
        it in Python, so the database clock never disagrees with it). A session with no
        such grant has no entry.
        """

    @abstractmethod
    async def candidates(
        self, session_id: UUID, tenant_id: str, owner_id: str, query: str
    ) -> list[ParticipantCandidate]:
        """Active members of ``tenant_id`` who could be invited into the session.

        Not the owner, and not anyone already invited or active on the session; a
        revoked grant can be invited again. ``query`` matches display name or email,
        case-insensitively; empty matches everyone.
        """

    @abstractmethod
    async def tenant_people(
        self, tenant_id: str, excluded_user_id: str, query: str
    ) -> list[ParticipantCandidate]:
        """Active members of ``tenant_id`` other than ``excluded_user_id``.

        The people someone may invite before any session exists, so no session's grants
        are consulted. ``query`` matches display name or email, case-insensitively; empty
        matches everyone.
        """


class ChronicleRepository(ABC):
    """Port for chronicle persistence operations."""

    @abstractmethod
    async def create(self, chronicle: Chronicle) -> Chronicle:
        """Persist a new chronicle."""

    @abstractmethod
    async def get(self, chronicle_id: UUID) -> Chronicle | None:
        """Retrieve a chronicle by ID. Returns None if not found."""

    @abstractmethod
    async def get_by_session(self, session_id: UUID) -> Chronicle | None:
        """Retrieve the most recent chronicle for a session."""

    @abstractmethod
    async def list(
        self,
        *,
        tenant_id: str | None,
        owner_id: str | None,
        project: str | None = None,
        repo: str | None = None,
        model: str | None = None,
        tags: list[str] | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Chronicle]:
        """Retrieve chronicles with optional filters, newest first.

        Args:
            tenant_id: Return only chronicles attributed to this tenant. ``None``
                is unbounded; a bound never matches an untenanted chronicle.
            owner_id: Return only chronicles attributed to this owner. ``None``
                is unbounded; a bound never matches an unowned chronicle.
        """

    @abstractmethod
    async def update(self, chronicle: Chronicle) -> Chronicle:
        """Update an existing chronicle."""

    @abstractmethod
    async def delete(self, chronicle_id: UUID) -> bool:
        """Delete a chronicle. Returns True if deleted, False if not found."""

    @abstractmethod
    async def get_chain(self, chronicle_id: UUID) -> list[Chronicle]:
        """Retrieve the reforge chain for a chronicle.

        Walks the parent_chronicle_id links to build the full chain,
        ordered from oldest ancestor to the given chronicle.
        """


class TimelineRepository(ABC):
    """Port for chronicle timeline event persistence."""

    @abstractmethod
    async def add_event(self, event: TimelineEvent) -> TimelineEvent:
        """Persist a new timeline event."""

    @abstractmethod
    async def get_events(self, chronicle_id: UUID) -> list[TimelineEvent]:
        """Retrieve all timeline events for a chronicle, ordered by t."""

    @abstractmethod
    async def get_events_by_session(self, session_id: UUID) -> list[TimelineEvent]:
        """Retrieve all timeline events for a session, ordered by t."""

    @abstractmethod
    async def delete_by_chronicle(self, chronicle_id: UUID) -> int:
        """Delete all timeline events for a chronicle. Returns count deleted."""


@dataclass(frozen=True)
class SessionCapacity:
    """How many sessions a runtime can hold and how many it holds right now.

    ``remedy`` says, in the runtime's own terms, where the limit is raised
    (a config key, a wizard step); it is shown to the person whose launch
    was refused.
    """

    limit: int
    active: int
    remedy: str

    @property
    def available(self) -> int:
        return max(self.limit - self.active, 0)


class HostedUnitError(RuntimeError):
    """A workflow run's unit cannot be hosted as configured; the message names the remedy."""


@dataclass(frozen=True)
class HostedMemberLaunch:
    """A member of a unit as its own start prepares it.

    ``session`` is the member's stored session (its own launch id, port and workload config)
    and ``spec`` what the contributor pipeline made for it as if it were started alone: its
    persona, prompts and environment, and ``spec.forge_session``, the credential minted for
    its current launch (or, where the runtime projects credentials, the Secret mount that
    carries it). A runtime holds the credential in memory and writes it where only that
    member can read it; it is never stored.
    """

    session: Session
    spec: SessionSpec


#: Resolves the launches of a unit's members, ordered by port: the unit root's id and, to
#: start one member again in place, that member's id (None for every member of the unit).
#: Forge answers it (``SessionService.hosted_member_launches``); every pod manager that
#: hosts units takes the same callable through ``PodManager.configure_hosted_members``.
HostedMemberSource = Callable[[UUID, UUID | None], Awaitable[Sequence[HostedMemberLaunch]]]


class PodManager(ABC):
    """Port for managing session pods (Skuld, code-server, terminal)."""

    #: What resolves a unit root's members; set by ``configure_hosted_members``.
    _hosted_members: HostedMemberSource | None = None
    #: Whether this manager chooses a machine by its tags (``workload_config.host_selector``).
    places_on_hosts: bool = False

    def configure_hosted_members(self, source: HostedMemberSource) -> None:
        """Attach what resolves a unit root's members (their sessions and own specs).

        A unit root starts its members with it, and each member's persona, prompts and
        credential come from its own contributor pipeline, which only Forge can run. Starting
        a unit root with no source is an error, never a unit without its members.
        """
        self._hosted_members = source

    async def hosted_member_launches(
        self, root: Session, member_id: UUID | None = None
    ) -> tuple[HostedMemberLaunch, ...]:
        """The launches of a unit root's members, from the configured source.

        Empty for a root that recorded no members. A root that recorded members and a
        manager with no source is an error, as is a source whose answer is not the members
        asked for: a unit never starts as a pod with only its root.
        """
        recorded = [
            str(entry["id"]) for entry in root.workload_config.get(HOSTED_MEMBERS_KEY) or ()
        ]
        if not recorded:
            return ()
        if self._hosted_members is None:
            raise HostedUnitError(
                f"Session {root.id} is a unit that hosts {len(recorded)} member session(s), "
                f"but this {type(self).__name__} has no member source; compose it with "
                "configure_hosted_members"
            )
        launches = tuple(await self._hosted_members(root.id, member_id))
        wanted = recorded if member_id is None else [str(member_id)]
        if sorted(str(m.session.id) for m in launches) != sorted(wanted):
            raise HostedUnitError(
                f"The members resolved for unit {root.id} are "
                f"{sorted(str(m.session.id) for m in launches)}, not the {sorted(wanted)} it "
                "was started with: a run's members are fixed when its unit starts"
            )
        return launches

    async def hosted_member_launch(self, member: Session) -> HostedMemberLaunch:
        """The launch of one member of a running unit, as Forge builds it now.

        Built from the member's current row, so it carries the credential of its current
        launch (a runtime that projects credentials has just rewritten the member's Secret).
        """
        if member.hosted_by is None:
            raise HostedUnitError(f"Session {member.id} is not a member of a unit")
        if self._hosted_members is None:
            raise HostedUnitError(
                f"{type(self).__name__} has no member source, so member {member.id} of unit "
                f"{member.hosted_by} cannot be launched again; compose it with "
                "configure_hosted_members"
            )
        launches = tuple(await self._hosted_members(member.hosted_by, member.id))
        if [str(m.session.id) for m in launches] != [str(member.id)]:
            raise HostedUnitError(
                f"The member source answered {[str(m.session.id) for m in launches]} for "
                f"member {member.id} of unit {member.hosted_by}"
            )
        return launches[0]

    async def restart_hosted_member(self, member: Session) -> None:
        """Start one member's process again, in place, under its current launch.

        The member's unit keeps running. A runtime that can restart one process of a running
        unit does it; one that cannot (a pod's containers and a sandbox's peers restart only
        with the pod) asks the member's own Skuld to restart its harness and re-read its
        credential. Raises, naming the reason, when it can do neither: a restart is never
        skipped silently.
        """
        raise HostedUnitError(
            f"{type(self).__name__} cannot start one member of a unit again; stop the run and "
            "start it again"
        )

    async def stop_hosted_member(self, member: Session) -> None:
        """Stop one member's process while its unit keeps running.

        The default is the runtime's ``stop`` for a runtime whose ``stop(member)`` ends the
        member's process (a local process, a VM's container). One whose ``stop`` cannot (a
        container of a pod) overrides this to ask the member's own Skuld. Raises when the
        member's process was not stopped.
        """
        if not await self.stop(member):
            raise HostedUnitError(
                f"{type(self).__name__} did not stop member {member.id}, so its process may "
                "still be running; stop the run to end it"
            )

    async def active_session_ids(self) -> list[str]:
        """Sessions this runtime holds a slot for. Runtimes without slots hold none."""
        return []

    async def capacity(self) -> SessionCapacity | None:
        """The runtime's session capacity, or None when it has no fixed cap."""
        return None

    @property
    def runtime_backend(self) -> str | None:
        """Declare lifecycle semantics independently of adapter/config class names.

        None retains legacy composition for existing external implementations.
        Process adapters must declare their backend so Kubernetes orphan cleanup
        never interprets an ordinary local gateway as a disposable cluster pod.
        """
        return None

    async def capacity_for(self, session: Session) -> SessionCapacity | None:
        """Capacity available when starting ``session``.

        Runtimes that retain a capacity reservation for stopped or failed
        sessions may exclude that reservation here so a restart can reuse it.
        """
        return await self.capacity()

    async def session_runtimes(self) -> tuple[SessionRuntimeOffer, ...]:
        """What this host runs every session as: at most one offer.

        A host runs exactly one runtime, so sessions never choose; empty means
        this pod manager does not declare what its sessions run in.
        """
        return ()

    @property
    def carries_claude_stream(self) -> bool:
        """Whether ``start`` hands the broker its ``claudeStream`` values.

        The voiceRunner launch spec (LEX-3002) restricts Claude through them
        (read-only, MCP-only, the allowlist). A manager that drops them would
        launch an unrestricted agent, so Forge refuses voiceRunner on it.
        """
        return False

    @property
    def delivers_forge_session_token(self) -> bool:
        """Whether ``start`` hands ``spec.forge_session`` to the broker privately.

        Forge mints a session credential only for a pod manager that can deliver it
        without exposing it (process env, never argv, logs or the model's env). A
        manager that cannot keeps the broker on its own credential.
        """
        return False

    def initial_chat_endpoint(self, session: Session) -> str | None:
        """Return the deterministic chat endpoint before pods are ready, if known."""
        return None

    async def broker_target(self, session: Session) -> SessionProxyTarget | None:
        """Where Forge itself reaches the session's broker HTTP API.

        None means at the session's chat endpoint. A manager whose chat endpoint
        is Forge's own session proxy returns the target that proxy dials, and
        raises ``ValueError`` while the session has no reachable broker.
        """
        return None

    async def server_broker_target(self, session: Session) -> SessionProxyTarget | None:
        """Where Forge's own background work reads the session's broker.

        Forge work with no caller (the notification image worker) carries no user
        credential, so it cannot go back out through a chat endpoint that sits behind
        the identity gateway. A manager whose chat endpoint is such a public address
        returns the broker's in-cluster target here, and raises ``ValueError`` while
        the session has none. Otherwise this is ``broker_target``: None means the chat
        endpoint, which then has to be reachable as it is.
        """
        return await self.broker_target(session)

    def initial_code_endpoint(self, session: Session) -> str | None:
        """Return the deterministic code endpoint before pods are ready, if known."""
        return None

    @abstractmethod
    async def start(
        self,
        session: Session,
        spec: SessionSpec,
    ) -> PodStartResult:
        """Start pods for a session.

        Args:
            session: The session to start pods for.
            spec: Merged SessionSpec from the contributor pipeline.

        Returns:
            PodStartResult containing chat_endpoint, code_endpoint, and pod_name.
        """

    async def slot_sizes(self, session: Session | None = None) -> list[SlotSize]:
        """What one session gets on each machine ``session`` may be placed on.

        Empty for a runtime that sizes a session as its launch asks (a Kubernetes pod), or
        does not know. ``None`` asks about the machines of a launch with no selector.
        """
        return []

    async def ensure_size(self, session: Session, resources: Mapping[str, Any]) -> None:
        """Refuse a CPU or memory request this runtime would not give.

        Raises:
            HostPlacementError: a machine the session may land on gives less.
        """
        slots = await self.slot_sizes(session)
        if slots:
            require_size(SessionSize.requested(resources), slots)

    async def resize(self, session: Session, request: ResizeRequest) -> ResizeResult:
        """Change a running session's CPU and memory in place, without restarting it.

        Only a runtime with a pod to resize implements this; every other one answers with
        :class:`ResizeNotSupportedError`, naming itself, so a caller is never left guessing.
        Raises :class:`ResizeRefusedError` when the request, the cluster or the node refuses
        it. The result reports the pod's real state."""
        raise ResizeNotSupportedError(
            f"{type(self).__name__} cannot resize a running session: only a session in a "
            "Kubernetes pod can change its CPU and memory in place"
        )

    @abstractmethod
    async def stop(self, session: Session) -> bool:
        """Stop pods for a session.

        Returns:
            True if stopped successfully.
        """

    async def destroy(self, session: Session) -> bool:
        """Permanently remove everything the session's compute owns.

        Called when the session itself is deleted, so nothing is kept for a
        resume. Backends whose ``stop`` already releases all compute inherit
        this; a backend whose ``stop`` retains resources for a later resume
        must override it. Raises when the removal cannot be completed.

        Returns:
            True when this call removed something, False when it was already gone.
        """
        return await self.stop(session)

    @abstractmethod
    async def status(self, session: Session) -> SessionStatus:
        """Get the current status of session pods."""

    async def status_detail(self, session: Session) -> str | None:
        """Return a safe, non-terminal detail for the current runtime status."""
        return None

    # --- Launch progress -------------------------------------------------
    #
    # Any backend can show people what a starting session waits on. Forge's
    # SessionStartupRecorder calls ``startup_stages`` every
    # ``provisioning.startup_poll_seconds`` while a session is starting and
    # persists the merged result on ``sessions.startup`` (REST, the session
    # stream, the Guild facade). A backend opts in by returning True from
    # ``reports_startup_stages`` and implementing ``startup_stages``; one that
    # does not shows a single "Starting the runtime" stage. Rules:
    #
    # - Return the whole launch every time, oldest stage first, with stable
    #   ``key``s. Earlier views are merged by key; a stage keeps its earliest
    #   start, and a new stage that begins ends every earlier active one.
    # - Only real backend state: a condition or event with its own timestamp,
    #   or the time this controller performed the step. Never a timer, an
    #   estimate or a percentage. ``detail`` is the backend's own words.
    # - Stages still to come may be returned as PENDING (no ``started_at``).
    # - Running ends every open stage and a failure marks the active one with
    #   ``session.error``; backends never report those terminal verdicts.
    # - Raise when the backend cannot be read: the recorder logs it at error,
    #   counts it and shows it on the record as ``progress_error``.

    @property
    def reports_startup_stages(self) -> bool:
        """Whether ``startup_stages`` reports this backend's launch stages."""
        return False

    async def startup_stages(self, session: Session) -> tuple[StartupStage, ...] | None:
        """The current launch's stages as this backend knows them now, in order.

        Called only after Forge handed the launch to ``start``. None means this
        backend does not report its stages; an empty tuple means nothing has
        happened yet for this launch.
        """
        return None

    @abstractmethod
    async def wait_for_ready(self, session: Session, timeout: float) -> SessionStatus:
        """Block until infrastructure is ready or failed.

        Returns the backend's current status when the wait ends.
        Each adapter implements this optimally for its backend.
        """


class StatsRepository(ABC):
    """Port for retrieving aggregate statistics."""

    @abstractmethod
    async def get_stats(self, *, tenant_id: str | None, owner_id: str | None) -> Stats:
        """Retrieve aggregate statistics for the dashboard.

        Args:
            tenant_id: Count only sessions and history of this tenant. ``None``
                is unbounded; a bound never matches untenanted rows.
            owner_id: Count only sessions and history of this owner. ``None``
                is unbounded; a bound never matches unowned rows.

        Returns:
            Stats containing session counts, token usage, and cost for today.
        """


class TokenTracker(ABC):
    """Port for tracking token usage."""

    @abstractmethod
    async def record_usage(
        self,
        session_id: UUID,
        tokens: int,
        provider: ModelProvider,
        model: str,
        cost: float | None = None,
    ) -> TokenUsageRecord:
        """Record token usage for a session.

        Args:
            session_id: The session ID.
            tokens: Number of tokens used.
            provider: The model provider (cloud or local).
            model: The model identifier.
            cost: Cost in USD (only for cloud models).

        Returns:
            The created TokenUsageRecord.
        """

    @abstractmethod
    async def get_session_usage(self, session_id: UUID) -> int:
        """Get total tokens used by a session.

        Args:
            session_id: The session ID.

        Returns:
            Total tokens used by the session.
        """


class PricingProvider(ABC):
    """Port for model pricing and metadata."""

    @abstractmethod
    def get_price(self, model_id: str) -> float | None:
        """Get the price per million tokens for a model.

        Args:
            model_id: The model identifier.

        Returns:
            Price per million tokens in USD, or None if model not found or free.
        """

    @abstractmethod
    def list_models(self) -> list[Model]:
        """List all available models with pricing and metadata.

        Returns:
            List of available models.
        """


# GitProvider, GitWorkflowProvider, GitAuthError, GitRepoNotFoundError
# are re-exported from niuu.ports.git at the top of this file.


class EventBroadcaster(ABC):
    """Port for broadcasting real-time events to connected clients.

    This port enables Server-Sent Events (SSE) functionality for real-time
    updates of session state changes and statistics.
    """

    @abstractmethod
    async def publish(self, event: RealtimeEvent) -> None:
        """Publish an event to all connected subscribers.

        Args:
            event: The event to broadcast.
        """

    @abstractmethod
    async def subscribe(self) -> AsyncGenerator[RealtimeEvent, None]:
        """Subscribe to receive events.

        Returns:
            An async generator that yields events as they are published.
            The generator should be used in an async for loop and will
            continue yielding events until the subscription is cancelled.
        """


class DeviceTokenRepository(ABC):
    """Persistence port for per-user push device registrations.

    A registration is one ``(token, kind)``. A registry that keeps only alert
    tokens (the owners' push-device integrations) refuses any other kind.
    """

    @abstractmethod
    async def upsert(self, device: DeviceToken) -> DeviceToken:
        """Register a token, or refresh it if the (token, kind) already exists.

        The row moves to ``device.owner_id``: a token belongs to whoever is signed
        in on that install now. A Live Activity token replaces the owner's earlier
        token for the same ``activity_id``."""

    @abstractmethod
    async def list_for_owner(
        self, owner_id: str, *, kinds: Sequence[PushTokenKind] | None = None
    ) -> list[DeviceToken]:
        """Return an owner's registrations, optionally only those of ``kinds``."""

    @abstractmethod
    async def delete(self, owner_id: str, token: str, *, kind: PushTokenKind | None = None) -> bool:
        """Remove an owner's registration(s) of a token. True if any was deleted."""


class PushTokenRegistry(DeviceTokenRepository):
    """A device registry the push gateway can drive: every token kind, plus throttles.

    The throttle methods serve pushes iOS budgets (widget reloads, Live Activity
    push-to-start): a push is *claimed* before it is sent, so two workers never
    send the same one twice.
    """

    @abstractmethod
    async def delete_registration(self, device_id: UUID) -> bool:
        """Remove one registration by id (a token APNs reported as dead)."""

    @abstractmethod
    async def claim_push(self, device_id: UUID, *, min_interval_seconds: float) -> bool:
        """Claim a throttled push for a token.

        True when at least ``min_interval_seconds`` passed since its last claim; the
        claim is recorded. False otherwise, and the token is marked as owing a push
        (see :meth:`claim_owed_pushes`)."""

    @abstractmethod
    async def release_push(self, device_id: UUID) -> None:
        """Undo a claim whose push was not delivered, so the next attempt may send."""

    @abstractmethod
    async def claim_owed_pushes(
        self, kind: PushTokenKind, *, min_interval_seconds: float
    ) -> list[DeviceToken]:
        """Claim every token of ``kind`` that owes a push and whose interval elapsed."""

    @abstractmethod
    async def count_by_environment(self) -> dict[str, dict[str, int]]:
        """Registered tokens per APNs environment and kind (no tokens, only counts)."""


class NotificationChannel(ABC):
    """Outbound port for delivering a push to a user's devices.

    Implementations: APNs (direct), an outbound webhook relay, or a logging
    no-op. Selected via the dynamic-adapter config so adding a channel is
    config-only.
    """

    @abstractmethod
    async def send(self, message: PushMessage, devices: list[DeviceToken]) -> None:
        """Deliver a push. ``devices`` is the owner's registered devices (may be
        empty for relay channels that resolve recipients themselves).

        Raises ``niuu.ports.notifications.NotificationDeliveryError`` when the
        push was not delivered; a channel with no recipient to try returns."""

    async def deliver(self, message: PushMessage, devices: list[DeviceToken]) -> str:
        """Deliver a push and report failures (the notification outbox path).

        Raises ``niuu.ports.notifications.NotificationDeliveryError`` when nothing
        was delivered; returns a short, secret-free description of what was.
        Channels with nothing more to report keep this default, which calls
        ``send`` and lets its error propagate.
        """
        await self.send(message, devices)
        return f"handed to {type(self).__name__}"


class LaunchSpecProvider(ABC):
    """Read port for system-scope launch specs (config-seeded, read-only)."""

    @abstractmethod
    def get(self, name: str) -> LaunchSpec | None:
        """Retrieve a system launch spec by name. Returns None if not found."""

    @abstractmethod
    def list(self, workload_type: str | None = None) -> list[LaunchSpec]:
        """Retrieve system launch specs, optionally filtered by workload type."""

    @abstractmethod
    def get_default(self, workload_type: str) -> LaunchSpec | None:
        """Retrieve the default system launch spec for a workload type."""


class LaunchSpecRepository(ABC):
    """Persistence port for user-scope launch specs (DB-stored, CRUD)."""

    @abstractmethod
    async def create(self, spec: LaunchSpec) -> LaunchSpec:
        """Persist a new user launch spec."""

    @abstractmethod
    async def get(self, spec_id: UUID) -> LaunchSpec | None:
        """Retrieve a user launch spec by id. Returns None if not found."""

    @abstractmethod
    async def get_by_name(self, name: str) -> LaunchSpec | None:
        """Retrieve a user launch spec by name. Returns None if not found."""

    @abstractmethod
    async def list(
        self,
        cli_tool: str | None = None,
        is_default: bool | None = None,
    ) -> list[LaunchSpec]:
        """List user launch specs with optional filters."""

    @abstractmethod
    async def update(self, spec: LaunchSpec) -> LaunchSpec:
        """Update an existing user launch spec."""

    @abstractmethod
    async def delete(self, spec_id: UUID) -> bool:
        """Delete a user launch spec. Returns True if deleted."""

    @abstractmethod
    async def clear_default(self, cli_tool: str, owner_id: str, tenant_id: str) -> None:
        """Clear is_default on one owner's user launch specs for the given cli_tool."""


class ResidentDeploymentProfileProvider(ABC):
    """Read-only provider for operator-approved resident deployment profiles."""

    @abstractmethod
    def get(self, profile_id: str) -> ResidentDeploymentProfile | None:
        """Return one enabled profile by id."""

    @abstractmethod
    def list(self) -> list[ResidentDeploymentProfile]:
        """Return every enabled deployment profile."""


@dataclass(frozen=True)
class ResidentRuntimeObservation:
    """Normalized backend state returned by a resident deployment controller."""

    observed_state: ResidentObservedState
    backend_ref: dict[str, Any] = field(default_factory=dict)
    endpoints: list[ResidentEndpoint] = field(default_factory=list)
    conditions: list[ResidentCondition] = field(default_factory=list)


class ResidentRuntimeController(ABC):
    """Backend lifecycle port for long-lived resident runtimes."""

    @property
    @abstractmethod
    def backend(self) -> ResidentBackend:
        """Return the backend implemented by this controller."""

    @abstractmethod
    def supports(self, profile: ResidentDeploymentProfile) -> bool:
        """Return whether this controller implements the complete profile."""

    def planned_backend_ref(self, runtime: ResidentRuntime) -> dict[str, Any]:
        """The backend reference a deploy will create for ``runtime``, before it exists.

        The deploy runs in the background, so the create response carries this: the
        platform records the resident's workload delegation from it at create. A
        controller whose reference is only known once its backend creates it has none.
        """
        return {}

    async def bind_integrations(
        self,
        owner_id: str,
        profile: ResidentDeploymentProfile,
    ) -> dict[str, str]:
        """Bind each integration the profile's declared credentials name to an owner credential.

        Called at create, inside the owner's request, because reading the owner's
        connections may need their bearer; the result (``{slug: credential name}``) is
        persisted on the resident and every later render reuses it. Declared but
        unbindable raises. A controller that injects no declared credentials binds none.
        """
        return {}

    @abstractmethod
    async def deploy(
        self,
        runtime: ResidentRuntime,
        profile: ResidentDeploymentProfile,
    ) -> ResidentRuntimeObservation:
        """Create or converge the backend resources for a resident."""

    @abstractmethod
    async def reconcile(
        self,
        runtime: ResidentRuntime,
        profile: ResidentDeploymentProfile,
    ) -> ResidentRuntimeObservation:
        """Converge and observe the backend resources owned by a resident."""

    @abstractmethod
    async def restart(
        self,
        runtime: ResidentRuntime,
        profile: ResidentDeploymentProfile,
    ) -> ResidentRuntimeObservation:
        """Restart a running resident without replacing its durable storage."""

    @abstractmethod
    async def suspend(self, runtime: ResidentRuntime) -> ResidentRuntimeObservation:
        """Suspend a resident while retaining its durable storage."""

    @abstractmethod
    async def resume(
        self,
        runtime: ResidentRuntime,
        profile: ResidentDeploymentProfile | None = None,
    ) -> ResidentRuntimeObservation:
        """Resume a suspended resident; with its profile, on the version it renders now."""

    @abstractmethod
    async def delete(self, runtime: ResidentRuntime) -> bool:
        """Delete backend resources, returning whether a resource existed."""


class ResidentLogsUnavailableError(RuntimeError):
    """The resident has nothing to read logs from right now, e.g. no running pod.

    A state of the resident, not a backend fault: the API answers 409 with this
    message, so the caller learns why instead of seeing a gateway error.
    """


class ResidentRuntimeLogReader(ABC):
    """Backend port for normalized resident logs; every resident backend implements it."""

    @abstractmethod
    async def logs(
        self,
        runtime: ResidentRuntime,
        *,
        lines: int,
        sources: tuple[str, ...],
        min_level: str,
    ) -> ResidentLogPage:
        """Return recent logs from the runtime-owning backend."""


class ResidentRuntimeProxyTargetResolver(ABC):
    """Optional backend port for routing resident Skuld traffic."""

    @abstractmethod
    def resident_proxy_target(self, runtime: ResidentRuntime) -> SessionProxyTarget | None:
        """Resolve the backend service reached by the shared session proxy."""


class ResidentDeviceApprover(ABC):
    """Optional runtime capability for approving resident engine devices."""

    @abstractmethod
    async def approve_resident_device(
        self,
        runtime: ResidentRuntime,
        *,
        request_id: str,
        gateway_token: str,
    ) -> None:
        """Approve an authenticated device challenge inside the owning runtime."""


class ResidentChatConnection(ABC):
    """One normalized shared-chat connection to a resident engine session."""

    @abstractmethod
    async def receive(self) -> dict[str, Any]:
        """Receive the next shared-chat frame."""

    @abstractmethod
    async def send(self, frame: dict[str, Any]) -> None:
        """Send one shared-chat command.

        A command the engine does not support is answered with
        :func:`unsupported_chat_command_frame` through :meth:`receive`, never by
        raising: clients send optional control frames, and one of them must not
        end the chat.
        """

    @abstractmethod
    async def close(self) -> None:
        """Close the engine connection."""


def unsupported_chat_command_frame(command: object, message: str = "") -> dict[str, Any]:
    """The error frame answering a shared-chat command an engine does not support."""
    command_type = str(command or "")
    return {
        "type": "error",
        "error": message or f"Unsupported shared chat command: {command_type}",
        "command": command_type,
    }


class ResidentSessionController(ABC):
    """Engine protocol port for sessions hosted by a resident runtime."""

    @property
    @abstractmethod
    def engine(self) -> ResidentEngine:
        """Return the resident engine implemented by this controller."""

    @property
    def runtime_backend(self) -> ResidentBackend | None:
        """The backend whose residents this controller drives; None drives any backend.

        A controller bound to one runtime controller names its backend, so one
        engine can have a controller per backend (OpenClaw on the local and OpenShell backends).
        """
        return None

    @abstractmethod
    async def list_sessions(self, runtime: ResidentRuntime) -> list[ResidentSession]:
        """List engine-owned sessions for one resident."""

    @abstractmethod
    async def create_session(
        self,
        runtime: ResidentRuntime,
        *,
        title: str,
        model: str,
    ) -> ResidentSession:
        """Create one durable engine-owned session."""

    @abstractmethod
    async def delete_session(self, runtime: ResidentRuntime, session_id: UUID) -> None:
        """Delete one engine-owned session and transcript."""

    @abstractmethod
    async def connect_chat(
        self,
        runtime: ResidentRuntime,
        session_id: UUID,
    ) -> ResidentChatConnection:
        """Open a normalized shared-chat connection."""


class ResidentRuntimeRepository(ABC):
    """Persistence port for long-lived resident runtime records."""

    @abstractmethod
    async def create(self, runtime: ResidentRuntime) -> ResidentRuntime:
        """Persist a new resident runtime."""

    @abstractmethod
    async def get(self, runtime_id: UUID) -> ResidentRuntime | None:
        """Return a resident runtime by id."""

    @abstractmethod
    async def get_by_owner_name(self, owner_id: str, name: str) -> ResidentRuntime | None:
        """Return a resident runtime by owner and name."""

    @abstractmethod
    async def list(
        self,
        *,
        tenant_id: str,
        owner_id: str | None = None,
    ) -> list[ResidentRuntime]:
        """List resident runtimes in a tenant, optionally scoped to one owner."""

    @abstractmethod
    async def list_for_reconciliation(self) -> list[ResidentRuntime]:
        """List every resident runtime requiring backend observation."""

    @abstractmethod
    async def update(self, runtime: ResidentRuntime) -> ResidentRuntime:
        """Persist the current resident runtime state."""

    @abstractmethod
    async def add_usage(
        self,
        runtime_id: UUID,
        *,
        tokens: int,
        cost: float,
        message_count: int,
    ) -> ResidentRuntime | None:
        """Atomically add usage totals and return the updated resident."""

    @abstractmethod
    async def delete(self, runtime_id: UUID) -> bool:
        """Delete a resident runtime record."""


class EventSink(ABC):
    """Port for session event sinks.

    Each sink receives raw SessionEvents and maps them to its own wire
    format (SQL rows, AMQP messages, OTel spans, etc.). Sinks are
    fire-and-forget from the pipeline's perspective — failures in one
    sink do not block others.
    """

    @abstractmethod
    async def emit(self, event: SessionEvent) -> None:
        """Emit a single event to this sink."""

    @abstractmethod
    async def emit_batch(self, events: list[SessionEvent]) -> None:
        """Emit a batch of events."""

    @abstractmethod
    async def flush(self) -> None:
        """Flush any buffered events. Called on graceful shutdown."""

    @abstractmethod
    async def close(self) -> None:
        """Release resources (connections, channels, exporters)."""

    @property
    @abstractmethod
    def sink_name(self) -> str:
        """Human-readable sink name for logging/metrics."""

    @property
    @abstractmethod
    def healthy(self) -> bool:
        """Whether this sink is currently accepting events."""


class SessionEventRepository(ABC):
    """Read-side port for querying persisted session events."""

    @abstractmethod
    async def get_events(
        self,
        session_id: UUID,
        event_types: list[SessionEventType] | None = None,
        after: datetime | None = None,
        before: datetime | None = None,
        limit: int = 1000,
        offset: int = 0,
    ) -> list[SessionEvent]:
        """Retrieve events for a session with optional filters."""

    @abstractmethod
    async def get_event_counts(
        self,
        session_id: UUID,
    ) -> dict[str, int]:
        """Get event type counts for a session."""

    @abstractmethod
    async def get_token_timeline(
        self,
        session_id: UUID,
        bucket_seconds: int = 300,
    ) -> list[dict]:
        """Get token usage bucketed over time."""

    @abstractmethod
    async def delete_by_session(self, session_id: UUID) -> int:
        """Delete all events for a session. Returns count deleted."""


class SessionBookmarkRepository(ABC):
    """One reader's bookmarks on session messages (LEX-3516); a session's go with it."""

    @abstractmethod
    async def add(
        self, session_id: UUID, user_id: str, target: BookmarkTarget
    ) -> tuple[SessionBookmark, bool]:
        """Bookmark a message; an existing bookmark is kept unchanged.

        ``seq`` is read from the session's durable log: the first ``conversation.turn``
        row whose turn id is ``target.source_turn_id`` (none while the log has no such
        row; a repeat, or a list, fills it once it has). Returns the stored bookmark and
        whether this call created it.

        Raises:
            BookmarkSessionGoneError: the session was deleted meanwhile.
            BookmarkChangedError: the bookmark was removed while it was being added.
        """

    @abstractmethod
    async def remove(self, session_id: UUID, user_id: str, turn_id: str) -> bool:
        """Remove a bookmark; returns whether one existed."""

    @abstractmethod
    async def list_for_session(self, session_id: UUID, user_id: str) -> list[SessionBookmark]:
        """This reader's bookmarks in one session, newest first."""

    @abstractmethod
    async def list_for_user(
        self, user_id: str, *, before: BookmarkCursor | None, limit: int | None
    ) -> list[SessionBookmarkListing]:
        """This reader's bookmarks across the instance, newest first by (created_at, id).

        ``before`` keeps only bookmarks strictly older than that position; ``limit``
        bounds the batch (``None`` returns every remaining bookmark).
        """


class SessionEventLogRepository(ABC):
    """Read/write port for the durable, append-only, full-fidelity event log.

    This is the transcript source of truth (see :class:`SessionLogEntry`).
    Writes are idempotent on (session_id, seq) so the producer can retry
    at-least-once without creating duplicates, and reads are cursor-based so any
    client can resume a full replay from the last seq it saw.
    """

    @abstractmethod
    async def append(self, entries: list[SessionLogEntry]) -> int:
        """Append entries idempotently (by session_id+seq).

        Returns the number of entries submitted. Existing (session_id, seq)
        rows are left untouched (ON CONFLICT DO NOTHING).
        """

    @abstractmethod
    async def read_after(
        self,
        session_id: UUID,
        after_seq: int = 0,
        limit: int = 1000,
    ) -> list[SessionLogEntry]:
        """Return entries with seq > after_seq, ordered by seq ascending."""

    @abstractmethod
    async def latest_seq(self, session_id: UUID) -> int:
        """Return the highest seq stored for a session, or 0 if none."""

    async def read_seqs(self, session_id: UUID, seqs: list[int]) -> list[SessionLogEntry]:
        """Return the STORED rows for exactly these seqs, ordered by seq.

        Seqs with no stored row are omitted. This concrete default is built on
        :meth:`read_after` (one bounded range read) so in-memory fakes inherit it;
        SQL adapters override it with a single ``seq = ANY(...)`` lookup.
        """
        wanted = set(seqs)
        if not wanted:
            return []
        low = min(wanted) - 1
        rows = await self.read_after(session_id, after_seq=low, limit=max(wanted) - low)
        return [row for row in rows if row.seq in wanted]

    async def read_after_excluding(
        self,
        session_id: UUID,
        after_seq: int = 0,
        limit: int = 1000,
        exclude_kinds: frozenset[str] = frozenset(),
    ) -> list[SessionLogEntry]:
        """Like :meth:`read_after`, skipping rows whose ``kind`` is in ``exclude_kinds``.

        Up to ``limit`` KEPT rows; an empty list means the log is exhausted. This
        concrete default filters :meth:`read_after` pages so in-memory fakes inherit it;
        SQL adapters override it to filter in the query.
        """
        kept: list[SessionLogEntry] = []
        while len(kept) < limit:
            page = await self.read_after(session_id, after_seq=after_seq, limit=limit)
            if not page:
                break
            after_seq = page[-1].seq
            kept.extend(row for row in page if row.kind not in exclude_kinds)
            if len(page) < limit:
                break
        return kept[:limit]

    async def read_after_kinds(
        self,
        session_id: UUID,
        after_seq: int = 0,
        limit: int = 1000,
        kinds: frozenset[str] = frozenset(),
        payload_keys: frozenset[str] = frozenset(),
    ) -> list[SessionLogEntry]:
        """Like :meth:`read_after`, keeping only rows whose ``kind`` is in ``kinds``.

        Up to ``limit`` kept rows; an empty list means the log holds no more rows of
        those kinds. With ``payload_keys``, each row's payload is reduced to those
        top-level keys (null ones left out) and a row carrying none of them is left out,
        so a reader that needs one small field of a bulky kind (the author of a ``user``
        frame, whose payload is mostly tool output) never receives the bulk. This
        concrete default filters :meth:`read_after` pages so in-memory fakes inherit it;
        SQL adapters override it to filter and project in the query.
        """
        kept: list[SessionLogEntry] = []
        while len(kept) < limit:
            page = await self.read_after(session_id, after_seq=after_seq, limit=limit)
            if not page:
                break
            after_seq = page[-1].seq
            for row in page:
                if row.kind not in kinds:
                    continue
                if not payload_keys:
                    kept.append(row)
                    continue
                projected = project_payload(row.payload, payload_keys)
                if projected is not None:
                    kept.append(replace(row, payload=projected))
            if len(page) < limit:
                break
        return kept[:limit]

    async def read_tool_frames(
        self, session_id: UUID, tool_use_id: str, page_size: int = 1000
    ) -> list[SessionLogEntry]:
        """The rows whose tool blocks name ``tool_use_id``, ordered by seq.

        A ``conversation.turn`` whose ``parts`` hold the tool_use (``id``) or its
        tool_result (``tool_use_id``), and any raw frame whose ``message.content`` does.
        One tool lookup reads only these rows, never the whole transcript. This concrete
        default pages :meth:`read_after` so in-memory fakes inherit it; SQL adapters
        override it to filter in the query.
        """
        found: list[SessionLogEntry] = []
        after_seq = 0
        while True:
            page = await self.read_after(session_id, after_seq=after_seq, limit=page_size)
            if not page:
                return found
            after_seq = page[-1].seq
            found.extend(row for row in page if names_tool(row.payload, tool_use_id))
            if len(page) < page_size:
                return found

    async def import_history(
        self, session_id: UUID, source_id: str, entries: list[SessionLogEntry]
    ) -> int:
        """Atomically backfill native history into an inactive empty transcript.

        Preserve existing cursors, prevent concurrent broker writes, and record
        the source so retries cannot duplicate history. Returns inserted frames,
        or zero if this source was already imported.
        """
        raise NotImplementedError("This repository does not support transcript import")

    async def detect_conflicts(self, entries: list[SessionLogEntry]) -> list[int]:
        """Return the seqs that ALREADY have a stored row with a DISTINCT payload.

        ``append`` is idempotent on ``(session_id, seq)`` (ON CONFLICT DO NOTHING),
        so re-appending the SAME frame is a silent no-op (INV-3 idempotency). That
        same swallow, however, would also hide a genuine bug: a *different* payload
        re-using a seq another frame already owns. This method is the off-hot-path,
        queryable detection signal for that case (INV-3c): it reads back the stored
        rows for the candidate seqs and returns the seqs whose stored frame DIFFERS
        from the candidate (by ``payload``/``kind``/``role``/``request_id``).

        This is a CONCRETE default built on :meth:`read_after` so in-memory fakes
        inherit it for free. It is never called from ``append``; callers opt in on a
        cold/validation path. Returns an empty list when ``entries`` is empty.
        """
        if not entries:
            return []

        by_session: dict[UUID, dict[int, SessionLogEntry]] = {}
        for entry in entries:
            by_session.setdefault(entry.session_id, {})[entry.seq] = entry

        conflicts: list[int] = []
        for session_id, candidates in by_session.items():
            min_seq = min(candidates) - 1
            max_seq = max(candidates)
            stored = await self.read_after(
                session_id,
                after_seq=min_seq,
                limit=max_seq - min_seq,
            )
            for row in stored:
                candidate = candidates.get(row.seq)
                if candidate is None:
                    continue
                if _log_entries_conflict(candidate, row):
                    conflicts.append(row.seq)
        conflicts.sort()
        return conflicts


def _log_entries_conflict(candidate: SessionLogEntry, stored: SessionLogEntry) -> bool:
    """True when two entries share a seq but carry materially different content."""
    return (
        candidate.payload != stored.payload
        or candidate.kind != stored.kind
        or candidate.role != stored.role
        or candidate.request_id != stored.request_id
    )


class SessionSpanRepository(ABC):
    """Read/write port for persisted session trace spans."""

    @abstractmethod
    async def upsert_span(self, span: SessionSpan) -> SessionSpan:
        """Create or replace a span."""

    @abstractmethod
    async def finish_span(
        self,
        span_id: UUID,
        ended_at: datetime,
        status: str,
        attributes: dict | None = None,
    ) -> SessionSpan | None:
        """Finish an existing span and optionally merge terminal attributes."""

    @abstractmethod
    async def list_spans(self, session_id: UUID) -> list[SessionSpan]:
        """List all spans for a session ordered by start time."""

    @abstractmethod
    async def delete_by_session(self, session_id: UUID) -> int:
        """Delete all spans for a session. Returns count deleted."""

    @abstractmethod
    async def worked_seconds(
        self, session_ids: list[UUID], *, since: datetime, until: datetime
    ) -> dict[UUID, int]:
        """Seconds each session spent in assistant turns between ``since`` and ``until``.

        The union of its ``turn.assistant`` spans, clipped to the window, so concurrent
        turns (teammates) count once. A span still open counts up to ``until`` only while
        its session is running and not idle; otherwise up to the session's last activity,
        so a span that was never closed cannot count forever. Sessions with no work in
        the window are absent.
        """


class AdminSettingsRepository(ABC):
    """Persists the admin settings edited on the Settings page, one row per section.

    The in-process ``app.state.admin_settings`` dict is loaded from here at
    startup and written back through ``save`` on every change, so a restart
    keeps what an admin set.
    """

    @abstractmethod
    async def load(self) -> dict[str, dict[str, Any]]:
        """Return every stored section: ``{section: {key: value}}``."""

    @abstractmethod
    async def save(self, section: str, values: dict[str, Any]) -> None:
        """Replace one section's stored values."""


class SavedPromptRepository(ABC):
    """Port for saved prompt persistence operations."""

    @abstractmethod
    async def create(self, prompt: SavedPrompt) -> SavedPrompt:
        """Persist a new saved prompt."""

    @abstractmethod
    async def get(self, prompt_id: UUID) -> SavedPrompt | None:
        """Retrieve a saved prompt by ID."""

    @abstractmethod
    async def list(
        self,
        scope: PromptScope | None = None,
        repo: str | None = None,
    ) -> list[SavedPrompt]:
        """List saved prompts with optional scope/repo filter."""

    @abstractmethod
    async def update(self, prompt: SavedPrompt) -> SavedPrompt:
        """Update an existing saved prompt."""

    @abstractmethod
    async def delete(self, prompt_id: UUID) -> bool:
        """Delete a saved prompt. Returns True if deleted."""

    @abstractmethod
    async def search(self, query: str) -> list[SavedPrompt]:
        """Search prompts by name and content (case-insensitive)."""


class SecretRepository(ABC):
    """Port for secrets storage (OpenBao / Vault compatible)."""

    @abstractmethod
    async def store_credential(
        self,
        path: str,
        data: dict[str, str],
    ) -> None:
        """Store a credential at the given path."""

    @abstractmethod
    async def get_credential(
        self,
        path: str,
    ) -> dict[str, str] | None:
        """Get credential data at the given path.

        Returns None if not found.
        """

    @abstractmethod
    async def delete_credential(self, path: str) -> bool:
        """Delete a credential at the given path."""

    @abstractmethod
    async def list_credentials(
        self,
        path_prefix: str,
    ) -> list[str]:
        """List credential keys under a path prefix."""

    @abstractmethod
    async def provision_user(
        self,
        user_id: str,
        tenant_id: str,
    ) -> None:
        """Create OpenBao policy and K8s auth role for a user.

        Called during JIT user provisioning (NIU-97).
        """

    @abstractmethod
    async def deprovision_user(self, user_id: str) -> None:
        """Remove OpenBao policy and K8s auth role for a user."""

    @abstractmethod
    async def create_session_secrets(
        self,
        session_id: str,
        user_id: str,
        mounts: list[SecretMountSpec],
    ) -> None:
        """Create ephemeral session secrets and Vault Agent config."""

    @abstractmethod
    async def delete_session_secrets(
        self,
        session_id: str,
    ) -> None:
        """Delete ephemeral session secrets."""


class HomeStorageBusyError(RuntimeError):
    """A running session prevents destructive home-storage operations."""


class StoragePort(ABC):
    """Port for persistent volume claim management."""

    @property
    def home_mount_path(self) -> str:
        return "/volundr/home"

    @property
    def workspace_mount_path(self) -> str:
        return "/volundr/sessions"

    @property
    def supports_home_volumes(self) -> bool:
        """Whether this backend can give each user a persistent home volume.

        Gates the Home Volumes admin setting and the ``home_volumes_supported``
        feature flag; backends that only simulate storage report ``False``.
        """
        return False

    @abstractmethod
    async def provision_user_storage(
        self,
        user_id: str,
        quota: StorageQuota,
    ) -> PVCRef:
        """Create a home PVC for a user. Idempotent."""

    @abstractmethod
    async def create_session_workspace(
        self,
        session_id: str,
        user_id: str,
        tenant_id: str,
        workspace_gb: int | None = None,
        name: str | None = None,
        source_url: str | None = None,
        source_ref: str | None = None,
    ) -> PVCRef:
        """Create a workspace PVC for a session."""

    @abstractmethod
    async def archive_session_workspace(
        self,
        session_id: str,
    ) -> None:
        """Archive a session's workspace PVC (soft delete)."""

    @abstractmethod
    async def delete_workspace(
        self,
        session_id: str,
    ) -> None:
        """Permanently delete a session-scoped workspace PVC."""

    @abstractmethod
    async def get_user_storage_usage(
        self,
        user_id: str,
    ) -> int:
        """Get total storage in GB currently in use by a user."""

    @abstractmethod
    async def deprovision_user_storage(
        self,
        user_id: str,
    ) -> None:
        """Delete a user's home PVC."""

    async def manage_user_home(self, user_id: str, operation: str, path: str = "") -> dict:
        """Browse or delete entries in this user's home without a coder session."""
        raise NotImplementedError("Home file management is not supported on this cluster")

    async def list_workspaces(
        self,
        user_id: str,
        status: WorkspaceStatus | None = None,
    ) -> list[Workspace]:
        """List workspace PVCs for a user, optionally filtered by status."""
        return []

    async def list_all_workspaces(
        self,
        status: WorkspaceStatus | None = None,
    ) -> list[Workspace]:
        """List all workspace PVCs (admin), optionally filtered by status."""
        return []

    async def get_workspace_by_session(
        self,
        session_id: str,
    ) -> Workspace | None:
        """Get the workspace PVC for a session. Returns None if not found."""
        return None

    def resolve_session_workspace_path(self, session_id: str) -> str | None:
        """Resolve the local filesystem path for a session workspace if accessible.

        Returns ``None`` when the storage backend does not expose the workspace
        on the current host filesystem.
        """
        return None


class ArchiveStorePort(ABC):
    """Port for persisted session transcript/log archives."""

    @abstractmethod
    def load_manifest(
        self,
        *,
        session_id: str,
        workspace_dir: str | Path | None = None,
    ) -> dict[str, Any] | None:
        """Load an archive manifest if one has already been materialized."""

    @abstractmethod
    def load_transcript(
        self,
        *,
        session_id: str,
        workspace_dir: str | Path | None = None,
    ) -> dict[str, Any] | None:
        """Load an archived transcript payload if one exists."""

    @abstractmethod
    def load_aggregated_logs(
        self,
        *,
        session_id: str,
        workspace_dir: str | Path | None = None,
    ) -> dict[str, Any] | None:
        """Load archived aggregate logs if they exist."""

    @abstractmethod
    def write_archive(
        self,
        *,
        session_id: str,
        workspace_dir: str | Path,
        transcript_payload: dict[str, Any],
        aggregated_logs: dict[str, Any],
        chronicle_payload: dict[str, Any] | None = None,
        timeline_payload: dict[str, Any] | None = None,
        event_source_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        """Materialize an archive snapshot and return its manifest."""

    @abstractmethod
    def transcript_json_path(
        self,
        *,
        session_id: str,
        workspace_dir: str | Path | None = None,
    ) -> Path:
        """Return the local JSON transcript artifact path."""

    @abstractmethod
    def transcript_markdown_path(
        self,
        *,
        session_id: str,
        workspace_dir: str | Path | None = None,
    ) -> Path:
        """Return the local Markdown transcript artifact path."""

    @abstractmethod
    def archive_root(
        self,
        *,
        session_id: str,
        workspace_dir: str | Path | None = None,
    ) -> Path:
        """Return the root directory for a session archive."""


class GatewayPort(ABC):
    """Port for Gateway API resource management.

    Provides gateway configuration that PodManager adapters pass through
    to the Skuld Helm chart so it can create its own HTTPRoute resources.
    The Gateway resource itself (TLS, listeners) is managed by Volundr.
    """

    @abstractmethod
    def get_gateway_config(self) -> dict[str, str]:
        """Return gateway configuration for session routing.

        Returns:
            Dict with gateway_name, gateway_namespace, and any
            JWT/auth config needed by Skuld's HTTPRoute template.
            Empty dict when gateway routing is not configured.
        """


class SecretInjectionPort(ABC):
    """Port for generating pod spec additions for secret injection.

    Adapters return pod spec fragments (annotations, volumes, mounts) that
    configure how secrets are injected into session pods.  Volundr never
    sees secret values in production.
    """

    @property
    def supports_managed_oauth(self) -> bool:
        """Whether this adapter continuously projects OAuth engine access tokens."""
        return False

    @property
    def injects_per_pod(self) -> bool:
        """Whether the injection is a property of the pod, not of the session.

        An injector that mutates the pod from its annotations and runs it under a
        ServiceAccount of its own (the OpenBao agent injector, Infisical's) gives one
        pod one injection. A session hosted in another session's unit is a container of
        that pod, so it cannot have an injection of its own: the unit root's covers the
        members' credentials (``SessionContext.unit_members``) and the members add nothing
        to the pod.
        """
        return False

    @property
    def supports_guest_agents(self) -> bool:
        """Whether this adapter can run its own agent containers on a VM guest.

        Kubernetes sessions get their secrets from an in-cluster injector; a VM has none,
        so an adapter that renders secrets with an agent describes that agent as
        containers the VM runtime runs (``guest_agent_pod_spec_additions``).
        """
        return False

    async def guest_agent_pod_spec_additions(
        self,
        user_id: str,
        session_id: str,
        credential_mappings: list[CredentialMapping],
    ) -> PodSpecAdditions:
        """Return explicit init/sidecar containers and volumes that render the secrets.

        Used instead of ``pod_spec_additions`` for VM sessions, where no injector
        mutates the pod.
        """
        raise NotImplementedError(
            f"{type(self).__name__} cannot run secret injection agents on a VM guest"
        )

    @abstractmethod
    async def pod_spec_additions(
        self,
        user_id: str,
        session_id: str,
    ) -> PodSpecAdditions:
        """Return pod spec contributions for secret injection."""

    @abstractmethod
    async def ensure_secret_provider_class(
        self,
        user_id: str,
        credential_mappings: list[CredentialMapping],
        session_id: str | None = None,
        tenant_id: str | None = None,
    ) -> None:
        """Create or update backend resources to mount the given credentials.

        Each ``CredentialMapping`` describes a credential and how its fields
        should be rendered (as env vars, files, or both).

        For agent-injector adapters this creates a ConfigMap with Go
        templates that render credentials directly to env vars and files.
        For file-based or in-memory adapters this is a no-op.
        """

    @abstractmethod
    async def provision_user(self, user_id: str) -> None:
        """Create backend resources for a new user."""

    @abstractmethod
    async def deprovision_user(self, user_id: str) -> None:
        """Clean up backend resources for a removed user."""

    async def cleanup_session(self, session_id: str) -> None:
        """Clean up per-session resources (ConfigMaps, etc.). Default no-op."""

    @property
    def supports_workloads(self) -> bool:
        """Whether this adapter can inject credentials into a long-lived workload (a resident)."""
        return False

    async def workload_pod_spec_additions(
        self,
        user_id: str,
        credential_mappings: list[CredentialMapping],
        *,
        workload_id: str,
        service_account_name: str,
        inject_containers: str,
        tenant_id: str | None = None,
    ) -> PodSpecAdditions:
        """Provision a workload's credentials, bound to the workload's own service account.

        Unlike a session, a resident keeps the service account its workload identity is
        mapped to, so the adapter binds its access to that account instead of creating
        one, and returns only the annotations that render the credentials into
        ``inject_containers``.
        """
        raise NotImplementedError(
            f"{type(self).__name__} cannot inject credentials into a resident workload"
        )

    async def cleanup_workload(self, workload_id: str) -> None:
        """Remove a workload's credential access. Idempotent."""
        raise NotImplementedError(
            f"{type(self).__name__} cannot inject credentials into a resident workload"
        )


class ResourceProvider(ABC):
    """Port for discovering, validating, and translating cluster resources.

    Adapters may query the K8s API (device-plugin or DRA) or return
    static resource types for dev/test environments.
    """

    @abstractmethod
    async def discover(self) -> ClusterResourceInfo:
        """Discover available resource types and cluster capacity."""

    @abstractmethod
    def translate(self, resource_config: dict) -> TranslatedResources:
        """Translate user-friendly resource config to K8s-native primitives.

        Args:
            resource_config: User-friendly format, e.g.
                {"cpu": "4", "memory": "8Gi", "gpu": "1", "gpu_type": "A100"}

        Returns:
            TranslatedResources with requests, limits, nodeSelector,
            tolerations, and runtimeClassName.
        """

    @abstractmethod
    def validate(
        self,
        resource_config: dict,
        cluster_info: ClusterResourceInfo | None = None,
    ) -> list[str]:
        """Validate resource config, optionally against cluster capacity.

        Returns:
            List of validation error messages (empty = valid).
        """


class GitWorkspacePort(ABC):
    """Port for local git operations on session workspace directories.

    Provides git commands that run directly on the filesystem (not via
    a git provider API). Used in mini/local mode where workspaces are
    accessible on the host. K8s mode may provide a remote variant that
    executes commands inside pods.
    """

    @abstractmethod
    async def diff_files(self, workspace_dir: str) -> list[dict[str, str | int]]:
        """Return changed files with addition/deletion stats.

        Runs ``git diff HEAD --numstat`` in the workspace directory.

        Returns:
            List of dicts with keys: path, additions, deletions.
        """

    @abstractmethod
    async def file_diff(
        self,
        workspace_dir: str,
        path: str,
        base_branch: str = "main",
    ) -> str | None:
        """Return unified diff for a single file.

        Runs ``git diff <base_branch>...HEAD -- <path>`` in the workspace.

        Returns:
            Unified diff string, or None if the file has no diff.
        """

    @abstractmethod
    async def commit_log(
        self,
        workspace_dir: str,
        since: str | None = None,
    ) -> list[dict[str, str]]:
        """Return recent commits.

        Runs ``git log`` in the workspace directory.

        Returns:
            List of dicts with keys: hash, short_hash, message.
        """

    @abstractmethod
    async def pr_status(
        self,
        workspace_dir: str,
    ) -> dict[str, Any] | None:
        """Return PR status for the current branch via ``gh pr view``.

        Returns:
            Dict with keys: number, url, state, mergeable, checks.
            None if no PR exists or ``gh`` is not installed.
        """

    @abstractmethod
    async def current_branch(self, workspace_dir: str) -> str | None:
        """Return the current branch name.

        Returns:
            Branch name string, or None on error.
        """


if TYPE_CHECKING:
    from volundr.domain.execution_catalog import ResolvedExecutionPlan


class SessionExecutionResolver(Protocol):
    """Resolve and verify an operator-approved execution choice before contribution."""

    def runs_on_compute(self, session: Session) -> bool:
        """Whether ``session`` runs in the compute pool, so its stop and delete must be
        confirmed. False only for a session a placement keeps off the pool."""
        ...

    async def has_legacy_allocation(self, session: Session) -> bool: ...

    async def resolve_execution(self, session: Session) -> ResolvedExecutionPlan | None: ...

    async def execution_for(self, session: Session) -> ResolvedExecutionPlan: ...

    def execution_reference(self, plan: ResolvedExecutionPlan) -> dict[str, str]: ...


# PATRepository — re-exported from shared niuu module
from niuu.ports.pat_repository import PATRepository  # noqa: F401, E402


@dataclass(frozen=True)
class UnitMemberContext:
    """What a unit root's pipeline knows of one member that is hosted in its pod.

    A member is a container of its unit root's pod, so whatever the pod itself carries (an
    injector's annotations and ServiceAccount) is the root's, and has to cover what the
    members need. The root's contributors read this to see those needs. It is the part of a
    member's launch that decides what it is given: the member's own session pipeline still
    builds the member's spec.
    """

    session_id: str
    owner_id: str
    tenant_id: str | None
    credential_names: tuple[str, ...] = ()
    integration_ids: tuple[str, ...] = ()
    integration_connections: tuple[IntegrationConnection, ...] = ()
    workload_config: dict = field(default_factory=dict)


@dataclass(frozen=True)
class SessionContext:
    """Read-only context for contributors."""

    principal: Principal | None = None
    definition: str | None = None
    launch_spec: str | None = None
    runtime_backend: str = "kubernetes"
    storage_backend: str = ""
    runtime_capabilities: tuple[str, ...] = ()
    terminal_restricted: bool = False
    credential_names: tuple[str, ...] = ()
    integration_ids: tuple[str, ...] = ()
    integration_connections: tuple[IntegrationConnection, ...] = ()
    resource_config: dict = field(default_factory=dict)
    system_prompt: str = ""
    initial_prompt: str = ""
    # Who wrote the initial prompt (LEX-1910); ``None`` when the creator named no one.
    initial_prompt_sender: dict | None = None
    workload_type: str = "session"
    workload_config: dict = field(default_factory=dict)
    #: For a unit root: the members its pod hosts (see ``UnitMemberContext``). Empty for
    #: every other session.
    unit_members: tuple[UnitMemberContext, ...] = ()


@dataclass(frozen=True)
class SessionPersona:
    """Runtime persona fields Forge can apply without owning Ravn storage.

    ``document`` is the pinned portable persona (``schema_version``, ``id``, ``revision``,
    ``definition``): the source content the session plays, which Skuld projects onto its
    harness. It is empty only for a caller that never launches a session with it.
    """

    name: str
    system_prompt: str
    consumes_event_types: tuple[str, ...] = ()
    produces_event_type: str = ""
    produces_schema: dict[str, OutcomeField] = field(default_factory=dict)
    document: dict[str, Any] = field(default_factory=dict)


class SessionPersonaProvider(ABC):
    """Resolve a persona in the launching user's catalog."""

    @abstractmethod
    async def get(self, owner_id: str, name: str) -> SessionPersona | None:
        """Return the selected persona, or None when it does not exist."""


@dataclass(frozen=True)
class SessionContribution:
    """Output from a single contributor.

    ``launch_facts`` are facts this launch establishes about the session (for example that
    its broker runs the voice channel). The launch records them on the session's workload
    config (``session_launch_facts``) and every launch replaces the whole record, so a fact
    never outlives the launch that made it.
    """

    values: dict[str, Any] = field(default_factory=dict)
    pod_spec: PodSpecAdditions | None = None
    launch_facts: dict[str, Any] = field(default_factory=dict)


class SessionContributor(ABC):
    """Port for contributing session configuration.

    Each contributor wraps a single port/adapter and produces
    Helm values and/or pod spec additions for session startup.
    """

    @property
    @abstractmethod
    def name(self) -> str:
        raise NotImplementedError

    @abstractmethod
    async def contribute(
        self,
        session: Session,
        context: SessionContext,
    ) -> SessionContribution:
        raise NotImplementedError

    async def cleanup(self, session: Session, context: SessionContext) -> None:
        """Clean up on stop/delete. Default no-op."""
        return


class SessionRoomPort(ABC):
    """Port for interacting with a live flock room owned by Skuld."""

    @abstractmethod
    async def send_room_message(
        self,
        session_id: UUID,
        text: str,
        *,
        source: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Send a plain human message into the session room."""

    @abstractmethod
    async def send_directed_room_message(
        self,
        session_id: UUID,
        target_peer_id: str,
        text: str,
        *,
        source: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Send a directed human message to a specific room participant."""

    @abstractmethod
    async def list_room_participants(self, session_id: UUID) -> list[RoomParticipantInfo]:
        """Return the current room participants for a live session."""

    @abstractmethod
    async def read_room(self, session_id: UUID, *, credential: str | None = None) -> RoomRoster:
        """Return the room's seated participants and the people connected to it.

        ``credential`` is the caller's own ``Authorization`` value, presented to the
        session's broker, which admits the caller as it does any request to the session.
        ``list_room_participants`` is the same read without the connected people, for the
        callers that route to participants only.
        """


class SessionCommunicationPort(ABC):
    """Port for querying live external communication targets from a session."""

    @abstractmethod
    async def list_communication_targets(
        self,
        session_id: UUID,
    ) -> list[SessionCommunicationTarget]:
        """Return active external communication targets for a live session."""
