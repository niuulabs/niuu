"""Shared test fixtures."""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from identity.ports import UserRepository
from volundr.domain.models import (
    Chronicle,
    EventType,
    GitProviderType,
    Model,
    ModelProvider,
    ModelTier,
    PodSpecAdditions,
    RealtimeEvent,
    RepoInfo,
    Session,
    SessionSpec,
    SessionStatus,
    Stats,
    TimelineEvent,
    TimelineResponse,
    TokenUsageRecord,
)
from volundr.domain.ports import (
    ChronicleRepository,
    EventBroadcaster,
    GitProvider,
    PodManager,
    PodStartResult,
    PricingProvider,
    SessionParticipantRepository,
    SessionRepository,
    StatsRepository,
    TimelineRepository,
    TokenTracker,
)
from volundr.domain.services.session_participants import SessionParticipantService
from volundr.domain.session_participants import (
    ParticipantCandidate,
    ParticipantStatus,
    SessionParticipant,
)

# Ambient configuration a developer box leaks into the test process. A machine
# running a live Forge/Skuld session exports ``SKULD__*`` / ``VOLUNDR*`` /
# ``NIUU_*`` / ``DATABASE__*`` env vars (transport adapter, session id,
# ``skip_permissions``, volundr URL, db host, ...) AND leaves a populated
# ``./config.yaml`` in the repo root. Pydantic ``BaseSettings`` ingests both:
# the env vars via ``env_nested_delimiter`` and the file via
# ``YamlConfigSettingsSource(yaml_file=["./config.yaml", ...])``. A test that
# constructs ``VolundrSettings()`` / ``SkuldSettings()`` then silently picks up
# the ambient *production* config and diverges from CI, where neither the env
# vars nor the file exist. (Concretely: the leaked ``./config.yaml`` overrides
# the built-in ``skuldClaude`` session definition's transport adapter from
# ``skuld.transports.sdk.SDKTransport`` to ``...PersistentSubprocessTransport``,
# breaking the warden artifact transport-selection assertions.)
#
# This autouse fixture makes every suite hermetic: it strips the ambient env
# vars and repoints config discovery at a non-existent path so the on-disk
# ``./config.yaml`` is ignored, matching CI. A test that needs a specific value
# sets it explicitly via ``monkeypatch.setenv`` / ``NIUU_CONFIG`` (applied after
# this fixture, restored before it), so per-test configuration keeps working.
_AMBIENT_PREFIXES = (
    "SKULD__",
    "VOLUNDR__",
    "VOLUNDR_",
    "NIUU_",
    "DATABASE__",
    "RAVN_",
)


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--shard",
        default=None,
        metavar="INDEX/TOTAL",
        help="Run one slice of the collected test files (1-based), e.g. --shard=2/4.",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Split the suite across CI runners by whole files.

    Files go to the currently lightest shard, heaviest first, so every runner
    (and every xdist worker inside it) derives the same balanced partition from
    the same collection. Whole files keep module-scoped fixtures together.
    """
    spec = config.getoption("--shard")
    if spec is None:
        return
    index_text, _, total_text = spec.partition("/")
    index, total = int(index_text), int(total_text)
    if not 1 <= index <= total:
        raise pytest.UsageError(f"--shard={spec}: INDEX must be within 1..TOTAL")

    counts: dict[str, int] = {}
    for item in items:
        path = item.nodeid.split("::", 1)[0]
        counts[path] = counts.get(path, 0) + 1

    loads = [0] * total
    owner: dict[str, int] = {}
    for path, count in sorted(counts.items(), key=lambda entry: (-entry[1], entry[0])):
        lightest = loads.index(min(loads))
        owner[path] = lightest
        loads[lightest] += count

    selected, deselected = [], []
    for item in items:
        mine = owner[item.nodeid.split("::", 1)[0]] == index - 1
        (selected if mine else deselected).append(item)
    config.hook.pytest_deselected(items=deselected)
    items[:] = selected


@pytest.fixture(autouse=True)
def _hermetic_settings_env(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    saved = {k: v for k, v in os.environ.items() if k.startswith(_AMBIENT_PREFIXES)}
    for key in saved:
        del os.environ[key]
    # Point config discovery at paths that do not exist so ambient user/repo
    # configuration is ignored. Both settings stacks honour their explicit
    # config variable ahead of default locations.
    missing_config = tmp_path_factory.mktemp("hermetic") / "no-such-config.yaml"
    os.environ["NIUU_CONFIG"] = str(missing_config)
    os.environ["RAVN_CONFIG"] = str(missing_config)
    assert not Path(missing_config).exists()
    try:
        yield
    finally:
        os.environ.pop("NIUU_CONFIG", None)
        os.environ.pop("RAVN_CONFIG", None)
        for key, value in saved.items():
            os.environ[key] = value


class InMemorySessionRepository(SessionRepository):
    """In-memory session repository for testing."""

    def __init__(self):
        self._sessions: dict[UUID, Session] = {}
        self._icons: dict[UUID, tuple[str, dict[int, bytes]]] = {}

    async def create(self, session: Session) -> Session:
        self._sessions[session.id] = session
        return session

    async def get(self, session_id: UUID) -> Session | None:
        return self._sessions.get(session_id)

    async def get_many(self, session_ids: list[UUID]) -> dict[UUID, Session]:
        return {sid: self._sessions[sid] for sid in session_ids if sid in self._sessions}

    async def list(
        self,
        status: SessionStatus | None = None,
        tenant_id: str | None = None,
        owner_id: str | None = None,
    ) -> list[Session]:
        sessions = list(self._sessions.values())
        if status is not None:
            sessions = [s for s in sessions if s.status == status]
        if tenant_id is not None:
            sessions = [s for s in sessions if s.tenant_id == tenant_id]
        if owner_id is not None:
            sessions = [s for s in sessions if s.owner_id == owner_id]
        return sessions

    async def list_by_project(self, project_ids: list[UUID], tenant_id: str) -> list[Session]:
        return [
            s
            for s in self._sessions.values()
            if s.coordination is not None
            and s.coordination.project_id in project_ids
            and s.tenant_id == tenant_id
        ]

    async def list_by_workflow_runs(self, run_ids: list[str]) -> list[Session]:
        return sorted(
            (
                s
                for s in self._sessions.values()
                if s.workload_config.get("workflow_run_id") in run_ids
            ),
            key=lambda s: s.created_at,
        )

    async def update(self, session: Session, *, opens_launch: bool = False) -> Session:
        current = self._sessions[session.id]
        config = dict(session.workload_config)
        if session.coordination_revision != current.coordination_revision:
            config.pop("project_context", None)
        if not opens_launch:
            # As Postgres: only a start opening a launch writes the forge_mcp block.
            config.pop("forge_mcp", None)
            if "forge_mcp" in (current.workload_config or {}):
                config["forge_mcp"] = current.workload_config["forge_mcp"]
        updated = session.model_copy(
            update={
                "coordination": current.coordination,
                "coordination_revision": current.coordination_revision,
                "workload_config": config,
                "short_description": current.short_description,
                "description": current.description,
                "short_description_updated_at": current.short_description_updated_at,
                "description_updated_at": current.description_updated_at,
                "session_usage": current.session_usage,
                "startup": current.startup,
                "hosted_by": current.hosted_by,
                "hosted_port": current.hosted_port,
                "icon_etag": current.icon_etag,
            }
        )
        self._sessions[session.id] = updated
        return updated

    async def attach_to_unit(self, session_id, unit_id, base_port):
        unit = self._sessions.get(unit_id)
        current = self._sessions.get(session_id)
        if unit is None or current is None or unit.status != SessionStatus.CREATED:
            return None
        if current.hosted_by is not None:
            return None
        ports = [s.hosted_port for s in self._sessions.values() if s.hosted_by == unit_id]
        port = max(ports) + 1 if ports else base_port
        updated = current.model_copy(update={"hosted_by": unit_id, "hosted_port": port})
        self._sessions[session_id] = updated
        return updated

    async def list_hosted(self, unit_id):
        members = [s for s in self._sessions.values() if s.hosted_by == unit_id]
        return sorted(members, key=lambda s: s.hosted_port)

    async def update_startup(self, session_id, startup):
        current = self._sessions.get(session_id)
        if current is None:
            return None
        updated = current.model_copy(update={"startup": startup})
        self._sessions[session_id] = updated
        return updated

    async def update_description(self, session_id, changes, now):
        current = self._sessions.get(session_id)
        if current is None:
            return None
        updates = {}
        for name, value in changes.items():
            if getattr(current, name) != value:
                updates[name] = value
                updates[f"{name}_updated_at"] = now
        if updates:
            updates["updated_at"] = now
        updated = current.model_copy(update=updates)
        self._sessions[session_id] = updated
        return updated

    async def set_icon(self, session_id, icon, now):
        current = self._sessions.get(session_id)
        if current is None:
            return None
        etag = icon.etag if icon is not None else None
        if icon is None:
            self._icons.pop(session_id, None)
        else:
            self._icons[session_id] = (icon.etag, dict(icon.renditions))
        if current.icon_etag == etag:
            return current
        updated = current.model_copy(update={"icon_etag": etag, "updated_at": now})
        self._sessions[session_id] = updated
        return updated

    async def get_icon(self, session_id, size):
        stored = self._icons.get(session_id)
        if stored is None or size not in stored[1]:
            return None
        return stored[0], stored[1][size]

    async def update_forge_mcp_grants(self, session_id, grants, now):
        current = self._sessions.get(session_id)
        if current is None:
            return None
        config = dict(current.workload_config or {})
        block = config.get("forge_mcp")
        config["forge_mcp"] = {**(block if isinstance(block, dict) else {}), "grants": grants}
        updated = current.model_copy(update={"workload_config": config, "updated_at": now})
        self._sessions[session_id] = updated
        return updated

    async def update_coordination(self, session, coordination):
        current = self._sessions.get(session.id)
        if current is None or (
            current.coordination_revision,
            current.owner_id,
            current.tenant_id,
        ) != (session.coordination_revision, session.owner_id, session.tenant_id):
            return None
        config = dict(current.workload_config)
        config.pop("project_context", None)
        updated = current.model_copy(
            update={
                "coordination": coordination,
                "coordination_revision": current.coordination_revision + 1,
                "workload_config": config,
            }
        )
        self._sessions[session.id] = updated
        return updated

    async def list_stale_running(self, older_than):
        return [
            s
            for s in self._sessions.values()
            if s.status == SessionStatus.RUNNING and (s.last_active or s.created_at) <= older_than
        ]

    async def changes_since(self, cursor, reader_id):
        from volundr.domain.session_changes import SessionChanges

        # Tests set changed_ids/change_cursor; otherwise every session reads as changed.
        changed = getattr(self, "changed_ids", None)
        return SessionChanges(
            cursor=getattr(self, "change_cursor", cursor),
            ids=frozenset(self._sessions if changed is None else changed),
        )

    async def get_read_states(self, session_ids, user_id):
        from volundr.domain.session_read_state import SessionReadState

        markers = getattr(self, "read_markers", {})
        return {sid: markers.get((sid, user_id), SessionReadState()) for sid in session_ids}

    async def change_read_state(self, session_id, user_id, change):
        from volundr.domain.session_read_state import SessionReadStateConflictError

        current = (await self.get_read_states([session_id], user_id))[session_id]
        if current.revision != change.expected_revision:
            raise SessionReadStateConflictError("Read state changed")
        if change.through_seq > current.latest_output_seq:
            raise ValueError("Cannot mark future output read")
        if not hasattr(self, "read_markers"):
            self.read_markers = {}
        updated = current.model_copy(
            update={
                "read_through_seq": max(current.read_through_seq, change.through_seq)
                if change.state == "read"
                else current.read_through_seq,
                "manually_unread": change.state == "unread",
                "revision": current.revision + 1,
            }
        )
        self.read_markers[(session_id, user_id)] = updated
        return updated

    async def delete(self, session_id: UUID) -> bool:
        if session_id in self._sessions:
            del self._sessions[session_id]
            self._icons.pop(session_id, None)
            return True
        return False


class InMemorySessionParticipantRepository(SessionParticipantRepository):
    """In-memory durable-grant repository for testing."""

    def __init__(self):
        self._grants: dict[tuple[UUID, str], SessionParticipant] = {}
        # Who the tenant holds, as (user_id, display_name, email, tenant_id); a test
        # that asks for invitation candidates fills it.
        self.directory: list[tuple[str, str, str, str]] = []

    async def invite(self, session_id, user_id, tenant_id, role, invited_by, expires_at):
        now = datetime.now(UTC)
        key = (session_id, user_id)
        existing = self._grants.get(key)
        participant = SessionParticipant(
            session_id=session_id,
            user_id=user_id,
            tenant_id=tenant_id,
            role=role,
            status=ParticipantStatus.INVITED,
            invited_by=invited_by,
            created_at=existing.created_at if existing else now,
            updated_at=now,
            expires_at=expires_at,
        )
        self._grants[key] = participant
        return participant

    async def accept(self, session_id, user_id):
        key = (session_id, user_id)
        existing = self._grants.get(key)
        if existing is None or existing.status != ParticipantStatus.INVITED:
            return None
        updated = existing.model_copy(
            update={"status": ParticipantStatus.ACTIVE, "updated_at": datetime.now(UTC)}
        )
        self._grants[key] = updated
        return updated

    async def revoke(self, session_id, user_id):
        key = (session_id, user_id)
        existing = self._grants.get(key)
        if existing is None:
            return None
        updated = existing.model_copy(
            update={"status": ParticipantStatus.REVOKED, "updated_at": datetime.now(UTC)}
        )
        self._grants[key] = updated
        return updated

    async def get(self, session_id, user_id):
        return self._grants.get((session_id, user_id))

    async def list_for_session(self, session_id):
        return [p for p in self._grants.values() if p.session_id == session_id]

    async def list_active_for_session(self, session_id):
        return [
            p
            for p in self._grants.values()
            if p.session_id == session_id and p.status == ParticipantStatus.ACTIVE
        ]

    async def list_active_for_user(self, user_id):
        return [
            p
            for p in self._grants.values()
            if p.user_id == user_id and p.status == ParticipantStatus.ACTIVE
        ]

    async def list_invited_for_user(self, user_id):
        return [
            p
            for p in self._grants.values()
            if p.user_id == user_id and p.status == ParticipantStatus.INVITED
        ]

    async def count_active_for_sessions(self, session_ids, now):
        counts: dict[UUID, int] = {}
        for grant in self._grants.values():
            if grant.session_id not in session_ids:
                continue
            if grant.status != ParticipantStatus.ACTIVE:
                continue
            if grant.expires_at is not None and grant.expires_at <= now:
                continue
            counts[grant.session_id] = counts.get(grant.session_id, 0) + 1
        return counts

    async def candidates(self, session_id, tenant_id, owner_id, query):
        held = {
            p.user_id
            for p in self._grants.values()
            if p.session_id == session_id
            and p.status in (ParticipantStatus.INVITED, ParticipantStatus.ACTIVE)
        }
        needle = query.lower()
        return [
            ParticipantCandidate(user_id=user_id, display_name=name, email=email)
            for user_id, name, email, member_of in sorted(
                self.directory, key=lambda e: (e[1], e[2])
            )
            if member_of == tenant_id
            and user_id != owner_id
            and user_id not in held
            and (not needle or needle in name.lower() or needle in email.lower())
        ]

    async def tenant_people(self, tenant_id, excluded_user_id, query):
        needle = query.lower()
        return [
            ParticipantCandidate(user_id=user_id, display_name=name, email=email)
            for user_id, name, email, member_of in sorted(
                self.directory, key=lambda e: (e[1], e[2])
            )
            if member_of == tenant_id
            and user_id != excluded_user_id
            and (not needle or needle in name.lower() or needle in email.lower())
        ]


class InMemoryUserRepository(UserRepository):
    """Minimal in-memory user repository for tests that only need to satisfy
    SessionParticipantService's constructor, not exercise user lookups."""

    def __init__(self):
        self._users: dict[str, object] = {}

    async def create(self, user):
        self._users[user.id] = user
        return user

    async def get(self, user_id):
        return self._users.get(user_id)

    async def get_by_email(self, email):
        return next((u for u in self._users.values() if u.email == email), None)

    async def list(self):
        return list(self._users.values())

    async def update(self, user):
        self._users[user.id] = user
        return user

    async def delete(self, user_id):
        return self._users.pop(user_id, None) is not None

    async def add_membership(self, membership):
        return membership

    async def get_memberships(self, user_id):
        return []

    async def get_members(self, tenant_id):
        return []

    async def remove_membership(self, user_id, tenant_id):
        return True


def make_session_participant_service(
    session_service, user_repository=None, project_members=None
) -> SessionParticipantService:
    """Build a SessionParticipantService backed by in-memory state.

    create_router() and ForgeService() both require this dependency now
    (no-fallbacks: a missing SessionParticipantService is a wiring bug, not
    a degraded mode); this gives call sites a one-line way to supply it
    without duplicating the in-memory repository/user-repository wiring
    everywhere.
    """
    return SessionParticipantService(
        InMemorySessionParticipantRepository(),
        session_service,
        user_repository if user_repository is not None else InMemoryUserRepository(),
        project_members=project_members,
    )


class InMemoryChronicleRepository(ChronicleRepository):
    """In-memory chronicle repository for testing."""

    def __init__(self):
        self._chronicles: dict[UUID, Chronicle] = {}

    async def create(self, chronicle: Chronicle) -> Chronicle:
        self._chronicles[chronicle.id] = chronicle
        return chronicle

    async def get(self, chronicle_id: UUID) -> Chronicle | None:
        return self._chronicles.get(chronicle_id)

    async def get_by_session(self, session_id: UUID) -> Chronicle | None:
        matching = [c for c in self._chronicles.values() if c.session_id == session_id]
        if not matching:
            return None
        return sorted(matching, key=lambda c: c.created_at, reverse=True)[0]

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
        results = list(self._chronicles.values())

        if tenant_id is not None:
            results = [c for c in results if c.tenant_id and c.tenant_id == tenant_id]
        if owner_id is not None:
            results = [c for c in results if c.owner_id and c.owner_id == owner_id]
        if project is not None:
            results = [c for c in results if c.project == project]
        if repo is not None:
            results = [c for c in results if c.repo == repo]
        if model is not None:
            results = [c for c in results if c.model == model]
        if tags is not None:
            results = [c for c in results if all(t in c.tags for t in tags)]

        results.sort(key=lambda c: c.created_at, reverse=True)
        return results[offset : offset + limit]

    async def update(self, chronicle: Chronicle) -> Chronicle:
        self._chronicles[chronicle.id] = chronicle
        return chronicle

    async def delete(self, chronicle_id: UUID) -> bool:
        if chronicle_id in self._chronicles:
            del self._chronicles[chronicle_id]
            return True
        return False

    async def get_chain(self, chronicle_id: UUID) -> list[Chronicle]:
        chain: list[Chronicle] = []
        current = self._chronicles.get(chronicle_id)
        if current is None:
            return chain
        chain.append(current)
        while current.parent_chronicle_id is not None:
            parent = self._chronicles.get(current.parent_chronicle_id)
            if parent is None:
                break
            chain.append(parent)
            current = parent
        chain.reverse()
        return chain


@pytest.fixture
def chronicle_repository() -> InMemoryChronicleRepository:
    """Create an in-memory chronicle repository."""
    return InMemoryChronicleRepository()


class InMemoryTimelineRepository(TimelineRepository):
    """In-memory timeline repository for testing."""

    def __init__(self):
        self._events: list[TimelineEvent] = []

    async def add_event(self, event: TimelineEvent) -> TimelineEvent:
        self._events.append(event)
        return event

    async def get_events(self, chronicle_id: UUID) -> list[TimelineEvent]:
        return sorted(
            [e for e in self._events if e.chronicle_id == chronicle_id],
            key=lambda e: e.t,
        )

    async def get_events_by_session(self, session_id: UUID) -> list[TimelineEvent]:
        return sorted(
            [e for e in self._events if e.session_id == session_id],
            key=lambda e: e.t,
        )

    async def delete_by_chronicle(self, chronicle_id: UUID) -> int:
        before = len(self._events)
        self._events = [e for e in self._events if e.chronicle_id != chronicle_id]
        return before - len(self._events)


@pytest.fixture
def timeline_repository() -> InMemoryTimelineRepository:
    """Create an in-memory timeline repository."""
    return InMemoryTimelineRepository()


def make_spec(**values) -> SessionSpec:
    """Build a SessionSpec with given values and empty pod_spec."""
    return SessionSpec(values=values, pod_spec=PodSpecAdditions())


class MockPodManager(PodManager):
    """Mock pod manager for testing."""

    def __init__(
        self,
        start_success: bool = True,
        stop_success: bool = True,
        chat_endpoint: str = "wss://chat.example.com/session",
        code_endpoint: str = "https://code.example.com/session",
        pod_name: str = "volundr-test-pod",
        wait_for_ready_result: SessionStatus = SessionStatus.RUNNING,
    ):
        self.start_success = start_success
        self.stop_success = stop_success
        self.chat_endpoint = chat_endpoint
        self.code_endpoint = code_endpoint
        self.pod_name = pod_name
        self.wait_for_ready_result = wait_for_ready_result
        self.start_calls: list[tuple] = []
        self.stop_calls: list[Session] = []
        self.wait_for_ready_calls: list[tuple] = []

    async def start(
        self,
        session: Session,
        spec: SessionSpec | None = None,
    ) -> PodStartResult:
        self.start_calls.append((session, spec))
        if not self.start_success:
            raise RuntimeError("Pod start failed")
        return PodStartResult(
            chat_endpoint=self.chat_endpoint,
            code_endpoint=self.code_endpoint,
            pod_name=self.pod_name,
        )

    async def stop(self, session: Session) -> bool:
        self.stop_calls.append(session)
        if not self.stop_success:
            raise RuntimeError("Pod stop failed")
        return True

    async def status(self, session: Session) -> SessionStatus:
        return session.status

    async def wait_for_ready(self, session: Session, timeout: float) -> SessionStatus:
        self.wait_for_ready_calls.append((session, timeout))
        return self.wait_for_ready_result


@pytest.fixture
def repository() -> InMemorySessionRepository:
    """Create an in-memory repository."""
    return InMemorySessionRepository()


@pytest.fixture
def pod_manager() -> MockPodManager:
    """Create a mock pod manager."""
    return MockPodManager()


@pytest.fixture
def failing_pod_manager() -> MockPodManager:
    """Create a mock pod manager that fails."""
    return MockPodManager(start_success=False, stop_success=False)


class InMemoryStatsRepository(StatsRepository):
    """In-memory stats repository for testing."""

    def __init__(
        self,
        active_sessions: int = 0,
        total_sessions: int = 0,
        tokens_today: int = 0,
        local_tokens: int = 0,
        cloud_tokens: int = 0,
        cost_today: Decimal = Decimal("0"),
        sessions_today: int = 0,
        sparklines: dict[str, list[float]] | None = None,
    ):
        self._stats = Stats(
            active_sessions=active_sessions,
            total_sessions=total_sessions,
            tokens_today=tokens_today,
            local_tokens=local_tokens,
            cloud_tokens=cloud_tokens,
            cost_today=cost_today,
            sessions_today=sessions_today,
            sparklines=sparklines,
        )
        self.scopes: list[tuple[str | None, str | None]] = []

    async def get_stats(self, *, tenant_id: str | None, owner_id: str | None) -> Stats:
        self.scopes.append((tenant_id, owner_id))
        return self._stats

    def set_stats(
        self,
        active_sessions: int | None = None,
        total_sessions: int | None = None,
        tokens_today: int | None = None,
        local_tokens: int | None = None,
        cloud_tokens: int | None = None,
        cost_today: Decimal | None = None,
        sessions_today: int | None = None,
        sparklines: dict[str, list[float]] | None = None,
    ) -> None:
        """Update stats for testing different scenarios."""
        current = self._stats
        self._stats = Stats(
            active_sessions=(
                active_sessions if active_sessions is not None else current.active_sessions
            ),
            total_sessions=(
                total_sessions if total_sessions is not None else current.total_sessions
            ),
            tokens_today=tokens_today if tokens_today is not None else current.tokens_today,
            local_tokens=local_tokens if local_tokens is not None else current.local_tokens,
            cloud_tokens=cloud_tokens if cloud_tokens is not None else current.cloud_tokens,
            cost_today=cost_today if cost_today is not None else current.cost_today,
            sessions_today=(
                sessions_today if sessions_today is not None else current.sessions_today
            ),
            sparklines=sparklines if sparklines is not None else current.sparklines,
        )


@pytest.fixture
def stats_repository() -> InMemoryStatsRepository:
    """Create an in-memory stats repository."""
    return InMemoryStatsRepository()


class InMemoryTokenTracker(TokenTracker):
    """In-memory token tracker for testing."""

    def __init__(self):
        self._records: list[TokenUsageRecord] = []

    async def record_usage(
        self,
        session_id: UUID,
        tokens: int,
        provider: ModelProvider,
        model: str,
        cost: float | None = None,
    ) -> TokenUsageRecord:
        from datetime import datetime

        record = TokenUsageRecord(
            id=uuid4(),
            session_id=session_id,
            recorded_at=datetime.now(UTC),
            tokens=tokens,
            provider=provider,
            model=model,
            cost=Decimal(str(cost)) if cost is not None else None,
        )
        self._records.append(record)
        return record

    async def get_session_usage(self, session_id: UUID) -> int:
        return sum(r.tokens for r in self._records if r.session_id == session_id)


@pytest.fixture
def token_tracker() -> InMemoryTokenTracker:
    """Create an in-memory token tracker."""
    return InMemoryTokenTracker()


class InMemoryPricingProvider(PricingProvider):
    """In-memory pricing provider for testing."""

    def __init__(self):
        self._models: list[Model] = [
            Model(
                id="claude-sonnet-4-20250514",
                name="Claude Sonnet 4",
                description="Fast, intelligent model for everyday tasks",
                provider=ModelProvider.CLOUD,
                vendor="anthropic",
                tier=ModelTier.BALANCED,
                color="#2563EB",
                cost_per_million_tokens=3.00,
            ),
            Model(
                id="claude-opus-4-20250514",
                name="Claude Opus 4",
                description="Most capable model for complex tasks",
                provider=ModelProvider.CLOUD,
                vendor="anthropic",
                tier=ModelTier.FRONTIER,
                color="#7C3AED",
                cost_per_million_tokens=15.00,
            ),
            Model(
                id="llama3.2:latest",
                name="Llama 3.2",
                description="Open source local model",
                provider=ModelProvider.LOCAL,
                vendor="local",
                tier=ModelTier.BALANCED,
                color="#F59E0B",
                cost_per_million_tokens=None,
                vram_required="8GB",
            ),
        ]
        self._pricing: dict[str, float] = {
            "claude-sonnet-4-20250514": 3.00,
            "claude-opus-4-20250514": 15.00,
        }

    def get_price(self, model_id: str) -> float | None:
        return self._pricing.get(model_id)

    def list_models(self) -> list[Model]:
        return self._models.copy()


@pytest.fixture
def pricing_provider() -> InMemoryPricingProvider:
    """Create an in-memory pricing provider."""
    return InMemoryPricingProvider()


class MockGitProvider(GitProvider):
    """Mock git provider for testing."""

    def __init__(
        self,
        name: str = "MockGit",
        provider_type: GitProviderType = GitProviderType.GITHUB,
        supported_hosts: list[str] | None = None,
        validate_success: bool = True,
        repos: list[RepoInfo] | None = None,
        orgs: tuple[str, ...] = (),
    ):
        self._name = name
        self._provider_type = provider_type
        self._supported_hosts = supported_hosts or ["github.com"]
        self._validate_success = validate_success
        self._repos = repos or []
        self._orgs = orgs
        self.validate_calls: list[str] = []
        self.list_repos_calls: list[str] = []
        # Canned answers for the read operations; tests set what they need.
        self.read_calls: list[tuple] = []
        self.commit_result: Any = None
        self.comparison_result: Any = None
        self.ref_checks_result: Any = None
        self.attestations_result: Any = ()

    @property
    def provider_type(self) -> GitProviderType:
        return self._provider_type

    @property
    def name(self) -> str:
        return self._name

    @property
    def base_url(self) -> str:
        return f"https://{self._supported_hosts[0]}"

    @property
    def orgs(self) -> tuple[str, ...]:
        return self._orgs

    def supports(self, repo_url: str) -> bool:
        return any(host in repo_url for host in self._supported_hosts)

    async def validate_repo(self, repo_url: str) -> bool:
        self.validate_calls.append(repo_url)
        return self._validate_success

    def parse_repo(self, repo_url: str) -> RepoInfo | None:
        if not self.supports(repo_url):
            return None
        # Simple parsing for tests
        parts = repo_url.replace("https://", "").replace("http://", "").split("/")
        if len(parts) >= 3:
            return RepoInfo(
                provider=self._provider_type,
                org=parts[1],
                name=parts[2].replace(".git", ""),
                clone_url=f"https://{parts[0]}/{parts[1]}/{parts[2]}.git",
                url=f"https://{parts[0]}/{parts[1]}/{parts[2]}",
            )
        return None

    def get_clone_url(self, repo_url: str) -> str | None:
        info = self.parse_repo(repo_url)
        return info.clone_url if info else None

    async def list_repos(self, org: str) -> list[RepoInfo]:
        self.list_repos_calls.append(org)
        # An empty org means everything the credential can reach, as in the
        # real providers.
        return [r for r in self._repos if not org or r.org == org]

    async def list_branches(self, repo_url: str) -> list[str]:
        if not self.supports(repo_url):
            from volundr.domain.ports import GitRepoNotFoundError

            raise GitRepoNotFoundError(f"Repository not found: {repo_url}")
        return ["main", "develop", "feature/test"]

    async def get_commit(self, repo_url: str, ref: str):
        self.read_calls.append(("get_commit", repo_url, ref))
        return self.commit_result

    async def compare_refs(self, repo_url: str, base: str, head: str):
        self.read_calls.append(("compare_refs", repo_url, base, head))
        return self.comparison_result

    async def get_ref_checks(self, repo_url: str, ref: str):
        self.read_calls.append(("get_ref_checks", repo_url, ref))
        return self.ref_checks_result

    async def get_image_attestations(self, repo_url: str, subject_digest: str):
        self.read_calls.append(("get_image_attestations", repo_url, subject_digest))
        return self.attestations_result


class MockGitRegistry:
    """Mock git registry for testing."""

    def __init__(self, providers: list[GitProvider] | None = None):
        self._providers = providers or []
        self._url_to_provider: dict[str, GitProvider] = {}

    def register(self, provider: GitProvider) -> None:
        self._providers.append(provider)

    @property
    def providers(self) -> list[GitProvider]:
        return list(self._providers)

    def get_provider(self, repo_url: str) -> GitProvider | None:
        cached = self._url_to_provider.get(repo_url)
        if cached is not None:
            return cached
        for provider in self._providers:
            if provider.supports(repo_url):
                return provider
        return None

    def get_clone_url(self, repo_url: str) -> str | None:
        provider = self.get_provider(repo_url)
        if provider is None:
            return None
        return provider.get_clone_url(repo_url)

    async def validate_repo(self, repo_url: str) -> bool:
        provider = self.get_provider(repo_url)
        if provider is None:
            return False
        return await provider.validate_repo(repo_url)

    async def list_repos(
        self,
        org: str,
        provider_type: GitProviderType | None = None,
    ) -> list[RepoInfo]:
        repos: list[RepoInfo] = []
        for provider in self._providers:
            if provider_type is not None and provider.provider_type != provider_type:
                continue
            provider_repos = await provider.list_repos(org)
            repos.extend(provider_repos)
        return repos

    async def list_configured_repos(self) -> dict[str, list[RepoInfo]]:
        result: dict[str, list[RepoInfo]] = {}
        for provider in self._providers:
            if not provider.orgs:
                continue
            provider_repos: list[RepoInfo] = []
            for org in provider.orgs:
                repos = await provider.list_repos(org)
                provider_repos.extend(repos)
            for repo in provider_repos:
                self._url_to_provider[repo.url] = provider
            if provider_repos:
                result[provider.name] = provider_repos
        return result

    async def list_branches(self, repo_url: str) -> list[str]:
        provider = self.get_provider(repo_url)
        if provider is None:
            raise ValueError(f"No git provider found for: {repo_url}")
        return await provider.list_branches(repo_url)

    async def close(self) -> None:
        pass


@pytest.fixture
def git_provider() -> MockGitProvider:
    """Create a mock git provider."""
    return MockGitProvider()


@pytest.fixture
def failing_git_provider() -> MockGitProvider:
    """Create a mock git provider that fails validation."""
    return MockGitProvider(validate_success=False)


@pytest.fixture
def git_registry(git_provider: MockGitProvider) -> MockGitRegistry:
    """Create a mock git registry with a GitHub provider."""
    registry = MockGitRegistry()
    registry.register(git_provider)
    return registry


class MockEventBroadcaster(EventBroadcaster):
    """Mock event broadcaster for testing."""

    def __init__(self):
        self._events: list[RealtimeEvent] = []
        self._session_created_events: list[Session] = []
        self._session_updated_events: list[Session] = []
        self._session_deleted_events: list[UUID] = []
        self._stats_tick_count: int = 0
        self._heartbeat_count: int = 0

    async def publish(self, event: RealtimeEvent) -> None:
        """Record a published event."""
        self._events.append(event)

    async def subscribe(self) -> AsyncGenerator[RealtimeEvent, None]:
        """Return events that have been published."""
        for event in self._events:
            yield event

    async def publish_session_created(self, session: Session) -> None:
        """Record a session created event."""
        self._session_created_events.append(session)
        await self.publish(
            RealtimeEvent(
                type=EventType.SESSION_CREATED,
                data={
                    "id": str(session.id),
                    "owner_id": session.owner_id,
                    "tenant_id": session.tenant_id,
                },
                timestamp=datetime.now(UTC),
            )
        )

    async def publish_session_updated(self, session: Session) -> None:
        """Record a session updated event."""
        self._session_updated_events.append(session)
        await self.publish(
            RealtimeEvent(
                type=EventType.SESSION_UPDATED,
                data={
                    "id": str(session.id),
                    "owner_id": session.owner_id,
                    "tenant_id": session.tenant_id,
                },
                timestamp=datetime.now(UTC),
            )
        )

    async def publish_session_deleted(
        self,
        session_id: UUID,
        *,
        owner_id: str | None,
        tenant_id: str | None,
    ) -> None:
        """Record a session deleted event."""
        self._session_deleted_events.append(session_id)
        await self.publish(
            RealtimeEvent(
                type=EventType.SESSION_DELETED,
                data={"id": str(session_id), "owner_id": owner_id, "tenant_id": tenant_id},
                timestamp=datetime.now(UTC),
            )
        )

    async def publish_stats_tick(self) -> None:
        """Record a figure-less stats tick."""
        self._stats_tick_count += 1
        await self.publish(
            RealtimeEvent(type=EventType.STATS_UPDATED, data={}, timestamp=datetime.now(UTC))
        )

    async def publish_heartbeat(self) -> None:
        """Record a heartbeat event."""
        self._heartbeat_count += 1
        await self.publish(
            RealtimeEvent(
                type=EventType.HEARTBEAT,
                data={},
                timestamp=datetime.now(UTC),
            )
        )

    async def publish_chronicle_event(
        self,
        session_id: UUID,
        event: TimelineEvent,
        timeline: TimelineResponse,
        *,
        owner_id: str | None,
        tenant_id: str | None,
    ) -> None:
        """Record a chronicle event."""
        await self.publish(
            RealtimeEvent(
                type=EventType.CHRONICLE_EVENT,
                data={
                    "session_id": str(session_id),
                    "event": {"t": event.t, "type": event.type.value},
                    "owner_id": owner_id,
                    "tenant_id": tenant_id,
                },
                timestamp=datetime.now(UTC),
            )
        )

    @property
    def events(self) -> list[RealtimeEvent]:
        """Return all published events."""
        return list(self._events)

    @property
    def session_created_events(self) -> list[Session]:
        """Return all session created events."""
        return list(self._session_created_events)

    @property
    def session_updated_events(self) -> list[Session]:
        """Return all session updated events."""
        return list(self._session_updated_events)

    @property
    def session_deleted_events(self) -> list[UUID]:
        """Return all session deleted events."""
        return list(self._session_deleted_events)


@pytest.fixture
def broadcaster() -> MockEventBroadcaster:
    """Create a mock event broadcaster."""
    return MockEventBroadcaster()


# --------------------------------------------------------------------------- stall report
# The Forge gate sets faulthandler_timeout (scripts/verify_forge.py STALL_REPORT_S). faulthandler
# prints thread stacks but not which test, nor the asyncio task a loop teardown waits on (a task
# that does not end when cancelled hangs pytest-asyncio's runner). This adds both, once, for a
# test still running after that long. It only reports.


def _report_stall(nodeid: str, fd: int) -> None:
    import asyncio
    import gc
    import os

    # pytest captures stderr down to fd 2; write where faulthandler writes (its dup of the
    # real stderr), so the report reaches the job log.
    out = os.fdopen(os.dup(fd), "w")
    out.write(f"\n=== STALLED TEST: {nodeid}\n")
    loops = [o for o in gc.get_objects() if isinstance(o, asyncio.AbstractEventLoop)]
    for loop in loops:
        if loop.is_closed():
            continue
        try:
            tasks = asyncio.all_tasks(loop)
        except RuntimeError:
            continue
        for task in tasks:
            out.write(f"--- pending task {task!r}\n")
            task.print_stack(file=out)
    out.close()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item, nextitem):
    import threading

    timeout = float(item.config.getini("faulthandler_timeout") or 0)
    if timeout <= 0:
        yield
        return
    from _pytest.faulthandler import fault_handler_stderr_fd_key

    fd = item.config.stash.get(fault_handler_stderr_fd_key, None)
    if fd is None:
        yield
        return
    timer = threading.Timer(timeout, _report_stall, args=(item.nodeid, fd))
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()
