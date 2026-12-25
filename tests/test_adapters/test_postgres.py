"""Tests for PostgreSQL session repository adapter."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from volundr.adapters.outbound.postgres import PostgresSessionRepository
from volundr.domain.models import (
    GitSource,
    Session,
    SessionActivityState,
    SessionStatus,
)
from volundr.domain.session_startup import SessionStartup, StartupStage, StartupStageState


@pytest.fixture
def mock_pool():
    """Create a mock asyncpg pool."""
    pool = MagicMock()
    pool.execute = AsyncMock()
    pool.fetchrow = AsyncMock(
        return_value={
            "coordination": None,
            "coordination_revision": 0,
            "workload_config": {},
            "activity_state": None,
            "activity_metadata": {},
            "activity_state_since": None,
            "turn_started_at": None,
            "last_active": None,
        }
    )
    pool.fetch = AsyncMock()
    return pool


@pytest.fixture
def repository(mock_pool) -> PostgresSessionRepository:
    """Create a repository with mock pool."""
    return PostgresSessionRepository(mock_pool)


@pytest.fixture
def sample_session() -> Session:
    """Create a sample session for testing."""
    return Session(
        id=uuid4(),
        name="Test Session",
        model="claude-sonnet-4-20250514",
        source=GitSource(repo="https://github.com/org/repo", branch="main"),
        status=SessionStatus.CREATED,
        chat_endpoint=None,
        code_endpoint=None,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )


@pytest.fixture
def sample_row(sample_session: Session) -> dict:
    """Create a sample database row matching sample_session."""
    return {
        "id": sample_session.id,
        "name": sample_session.name,
        "model": sample_session.model,
        "repo": sample_session.repo,
        "branch": sample_session.branch,
        "status": sample_session.status.value,
        "chat_endpoint": sample_session.chat_endpoint,
        "code_endpoint": sample_session.code_endpoint,
        "created_at": sample_session.created_at,
        "updated_at": sample_session.updated_at,
        "last_active": sample_session.last_active,
        "message_count": sample_session.message_count,
        "tokens_used": sample_session.tokens_used,
        "pod_name": sample_session.pod_name,
        "error": sample_session.error,
    }


class TestPostgresSessionRepositoryCreate:
    """Tests for create method."""

    async def test_create_executes_insert(
        self, repository: PostgresSessionRepository, mock_pool, sample_session: Session
    ):
        """Test that create executes INSERT statement."""
        await repository.create(sample_session)

        mock_pool.execute.assert_called_once()
        call_args = mock_pool.execute.call_args
        sql = call_args[0][0]
        assert "INSERT INTO sessions" in sql
        assert call_args[0][1] == sample_session.id
        assert call_args[0][2] == sample_session.name
        assert call_args[0][3] == sample_session.model

    async def test_create_records_the_acting_workload(
        self, repository: PostgresSessionRepository, mock_pool, sample_session: Session
    ):
        """actor_id is recorded by the INSERT, so a delegated session keeps its actor."""
        delegated = sample_session.model_copy(
            update={"actor_id": "system:serviceaccount:nats:regin"}
        )
        await repository.create(delegated)

        call_args = mock_pool.execute.call_args[0]
        assert "coordination, actor_id, hosted_by, hosted_port)" in call_args[0]
        assert call_args[-3] == "system:serviceaccount:nats:regin"

    async def test_create_returns_session(
        self, repository: PostgresSessionRepository, sample_session: Session
    ):
        """Test that create returns the session."""
        result = await repository.create(sample_session)
        assert result == sample_session


class TestPostgresSessionRepositoryGet:
    """Tests for get method."""

    async def test_get_returns_session_when_found(
        self, repository: PostgresSessionRepository, mock_pool, sample_session: Session, sample_row
    ):
        """Test that get returns session when found."""
        mock_pool.fetchrow.return_value = sample_row

        result = await repository.get(sample_session.id)

        assert result is not None
        assert result.id == sample_session.id
        assert result.name == sample_session.name
        assert result.model == sample_session.model

    async def test_get_returns_none_when_not_found(
        self, repository: PostgresSessionRepository, mock_pool
    ):
        """Test that get returns None when session not found."""
        mock_pool.fetchrow.return_value = None

        result = await repository.get(uuid4())

        assert result is None

    async def test_get_executes_select_with_id(
        self, repository: PostgresSessionRepository, mock_pool
    ):
        """Test that get executes SELECT with session ID."""
        mock_pool.fetchrow.return_value = None
        session_id = uuid4()

        await repository.get(session_id)

        mock_pool.fetchrow.assert_called_once()
        call_args = mock_pool.fetchrow.call_args
        assert "SELECT * FROM sessions WHERE id = $1" in call_args[0][0]
        assert call_args[0][1] == session_id


class TestPostgresSessionRepositoryGetMany:
    """Tests for get_many method."""

    async def test_get_many_returns_empty_for_empty_input(
        self, repository: PostgresSessionRepository, mock_pool
    ):
        result = await repository.get_many([])
        assert result == {}
        mock_pool.fetch.assert_not_called()

    async def test_get_many_returns_sessions_by_id(
        self, repository: PostgresSessionRepository, mock_pool, sample_row
    ):
        sid = sample_row["id"]
        mock_pool.fetch.return_value = [sample_row]

        result = await repository.get_many([sid])

        assert len(result) == 1
        assert sid in result
        assert result[sid].name == sample_row["name"]
        mock_pool.fetch.assert_called_once()
        call_args = mock_pool.fetch.call_args
        assert "ANY($1::uuid[])" in call_args[0][0]

    async def test_get_many_returns_subset_for_missing_ids(
        self, repository: PostgresSessionRepository, mock_pool, sample_row
    ):
        sid = sample_row["id"]
        missing_id = uuid4()
        mock_pool.fetch.return_value = [sample_row]

        result = await repository.get_many([sid, missing_id])

        assert len(result) == 1
        assert sid in result
        assert missing_id not in result


class TestPostgresSessionRepositoryList:
    """Tests for list method."""

    async def test_list_returns_all_sessions(
        self, repository: PostgresSessionRepository, mock_pool, sample_row
    ):
        """Test that list returns all sessions."""
        mock_pool.fetch.return_value = [sample_row, sample_row]

        result = await repository.list()

        assert len(result) == 2

    async def test_list_returns_empty_when_no_sessions(
        self, repository: PostgresSessionRepository, mock_pool
    ):
        """Test that list returns empty list when no sessions."""
        mock_pool.fetch.return_value = []

        result = await repository.list()

        assert result == []

    async def test_list_orders_by_created_at_desc(
        self, repository: PostgresSessionRepository, mock_pool
    ):
        """Test that list orders by created_at descending."""
        mock_pool.fetch.return_value = []

        await repository.list()

        call_args = mock_pool.fetch.call_args
        assert "ORDER BY created_at DESC" in call_args[0][0]


class TestPostgresSessionRepositoryUpdate:
    """Tests for update method."""

    async def test_update_executes_update(
        self, repository: PostgresSessionRepository, mock_pool, sample_session: Session
    ):
        """Test that update executes UPDATE statement."""
        await repository.update(sample_session)

        mock_pool.fetchrow.assert_called_once()
        call_args = mock_pool.fetchrow.call_args
        sql = call_args[0][0]
        assert "UPDATE sessions" in sql
        assert "WHERE id = $1" in sql

    async def test_update_returns_session(
        self, repository: PostgresSessionRepository, sample_session: Session
    ):
        """Test that update returns the session."""
        result = await repository.update(sample_session)
        assert result == sample_session


class TestPostgresSessionRepositoryDelete:
    """Tests for delete method."""

    async def test_delete_returns_true_when_deleted(
        self, repository: PostgresSessionRepository, mock_pool
    ):
        """Test that delete returns True when session deleted."""
        mock_pool.execute.return_value = "DELETE 1"

        result = await repository.delete(uuid4())

        assert result is True

    async def test_delete_returns_false_when_not_found(
        self, repository: PostgresSessionRepository, mock_pool
    ):
        """Test that delete returns False when session not found."""
        mock_pool.execute.return_value = "DELETE 0"

        result = await repository.delete(uuid4())

        assert result is False

    async def test_delete_executes_delete_with_id(
        self, repository: PostgresSessionRepository, mock_pool
    ):
        """Test that delete executes DELETE with session ID."""
        mock_pool.execute.return_value = "DELETE 0"
        session_id = uuid4()

        await repository.delete(session_id)

        call_args = mock_pool.execute.call_args
        assert "DELETE FROM sessions WHERE id = $1" in call_args[0][0]
        assert call_args[0][1] == session_id


class TestRowToSession:
    """Tests for _row_to_session helper."""

    async def test_converts_row_to_session(self, repository: PostgresSessionRepository, sample_row):
        """Test that row is correctly converted to Session."""
        result = repository._row_to_session(sample_row)

        assert result.id == sample_row["id"]
        assert result.name == sample_row["name"]
        assert result.model == sample_row["model"]
        assert result.status == SessionStatus(sample_row["status"])
        assert result.chat_endpoint == sample_row["chat_endpoint"]
        assert result.code_endpoint == sample_row["code_endpoint"]

    async def test_handles_naive_datetime(self, repository: PostgresSessionRepository, sample_row):
        """Test that naive datetimes get UTC timezone."""
        sample_row["created_at"] = datetime(2024, 1, 1, 12, 0, 0)
        sample_row["updated_at"] = datetime(2024, 1, 1, 12, 0, 0)
        sample_row["last_active"] = datetime(2024, 1, 1, 12, 0, 0)

        result = repository._row_to_session(sample_row)

        assert result.created_at.tzinfo == UTC
        assert result.updated_at.tzinfo == UTC
        assert result.last_active.tzinfo == UTC

    async def test_handles_running_status_with_endpoints(
        self, repository: PostgresSessionRepository, sample_row
    ):
        """Test conversion of running session with endpoints."""
        sample_row["status"] = "running"
        sample_row["chat_endpoint"] = "wss://chat.example.com"
        sample_row["code_endpoint"] = "https://code.example.com"

        result = repository._row_to_session(sample_row)

        assert result.status == SessionStatus.RUNNING
        assert result.chat_endpoint == "wss://chat.example.com"
        assert result.code_endpoint == "https://code.example.com"


class TestActivityStatePersistence:
    """The activity_state / activity_metadata columns must round-trip.

    Regression guard: previously these columns existed in the schema but the
    repository never wrote or read them, so any reported activity state was
    silently dropped on the next DB read (a re-fetch returned ``null``).
    """

    @pytest.fixture
    def awaiting_session(self, sample_session: Session) -> Session:
        sample_session.status = SessionStatus.RUNNING
        sample_session.activity_state = SessionActivityState.AWAITING_INPUT
        sample_session.activity_metadata = {
            "kind": "question",
            "request_id": "askq-1-abc",
            "prompt": "Which database should we use?",
        }
        return sample_session

    async def test_create_persists_activity_columns(
        self, repository: PostgresSessionRepository, mock_pool, awaiting_session: Session
    ):
        await repository.create(awaiting_session)

        call_args = mock_pool.execute.call_args[0]
        sql = call_args[0]
        assert "activity_state" in sql
        assert "activity_metadata" in sql
        # $26 = activity_state, $27 = activity_metadata (JSON-encoded)
        assert call_args[26] == "awaiting_input"
        assert '"kind": "question"' in call_args[27]

    async def test_update_persists_activity_columns(
        self, repository: PostgresSessionRepository, mock_pool, awaiting_session: Session
    ):
        await repository.update(awaiting_session)

        call_args = mock_pool.fetchrow.call_args[0]
        sql = call_args[0]
        assert "THEN $25 ELSE activity_state END" in sql
        assert "THEN $26::jsonb ELSE activity_metadata END" in sql
        assert call_args[25] == "awaiting_input"
        assert '"request_id": "askq-1-abc"' in call_args[26]

    async def test_create_persists_null_when_unset(
        self, repository: PostgresSessionRepository, mock_pool, sample_session: Session
    ):
        await repository.create(sample_session)

        call_args = mock_pool.execute.call_args[0]
        assert call_args[26] is None
        assert call_args[27] == "{}"

    async def test_row_round_trips_activity_state(
        self, repository: PostgresSessionRepository, sample_row
    ):
        sample_row["activity_state"] = "awaiting_input"
        sample_row["activity_metadata"] = '{"kind": "permission"}'

        result = repository._row_to_session(sample_row)

        assert result.activity_state is SessionActivityState.AWAITING_INPUT
        assert result.activity_metadata == {"kind": "permission"}
        assert result.needs_attention is True

    async def test_row_accepts_dict_metadata(
        self, repository: PostgresSessionRepository, sample_row
    ):
        # asyncpg may hand back JSONB as a dict when a codec is registered.
        sample_row["activity_state"] = "tool_executing"
        sample_row["activity_metadata"] = {"turn_count": 3}

        result = repository._row_to_session(sample_row)

        assert result.activity_state is SessionActivityState.TOOL_EXECUTING
        assert result.activity_metadata == {"turn_count": 3}
        assert result.needs_attention is False

    async def test_row_tolerates_unknown_and_malformed(
        self, repository: PostgresSessionRepository, sample_row
    ):
        sample_row["activity_state"] = "bogus_state"
        sample_row["activity_metadata"] = "not-json"

        result = repository._row_to_session(sample_row)

        assert result.activity_state is None
        assert result.activity_metadata == {}

    async def test_row_defaults_when_columns_absent(
        self, repository: PostgresSessionRepository, sample_row
    ):
        # Legacy rows / partial SELECTs without the columns must not crash.
        result = repository._row_to_session(sample_row)

        assert result.activity_state is None
        assert result.activity_metadata == {}
        assert result.activity_state_since is None

    async def test_create_persists_activity_state_since(
        self, repository: PostgresSessionRepository, mock_pool, awaiting_session: Session
    ):
        from datetime import UTC, datetime

        since = datetime(2026, 6, 26, 12, 0, 0, tzinfo=UTC)
        awaiting_session.activity_state_since = since
        await repository.create(awaiting_session)

        call_args = mock_pool.execute.call_args[0]
        sql = call_args[0]
        assert "activity_state_since" in sql
        # $28 = activity_state_since (appended after activity_metadata at $27)
        assert call_args[28] == since

    async def test_update_persists_activity_state_since(
        self, repository: PostgresSessionRepository, mock_pool, awaiting_session: Session
    ):
        from datetime import UTC, datetime

        since = datetime(2026, 6, 26, 12, 0, 0, tzinfo=UTC)
        awaiting_session.activity_state_since = since
        await repository.update(awaiting_session)

        call_args = mock_pool.fetchrow.call_args[0]
        sql = call_args[0]
        assert "THEN $27 ELSE activity_state_since END" in sql
        assert call_args[27] == since

    async def test_row_round_trips_activity_state_since(
        self, repository: PostgresSessionRepository, sample_row
    ):
        from datetime import UTC, datetime

        since = datetime(2026, 6, 26, 12, 0, 0, tzinfo=UTC)
        sample_row["activity_state_since"] = since

        result = repository._row_to_session(sample_row)

        assert result.activity_state_since == since

    async def test_row_normalizes_naive_state_since_to_utc(
        self, repository: PostgresSessionRepository, sample_row
    ):
        from datetime import datetime

        # asyncpg can return a naive datetime; it must be coerced to UTC like the
        # other timestamp columns so the wire ISO carries a tz offset.
        sample_row["activity_state_since"] = datetime(2026, 6, 26, 12, 0, 0)

        result = repository._row_to_session(sample_row)

        assert result.activity_state_since is not None
        assert result.activity_state_since.tzinfo is not None

    async def test_create_persists_turn_started_at(
        self, repository: PostgresSessionRepository, mock_pool, awaiting_session: Session
    ):
        from datetime import UTC, datetime

        turn_start = datetime(2026, 7, 5, 8, 49, 5, tzinfo=UTC)
        awaiting_session.turn_started_at = turn_start
        await repository.create(awaiting_session)

        call_args = mock_pool.execute.call_args[0]
        assert "turn_started_at" in call_args[0]
        assert call_args[30] == turn_start

    async def test_update_persists_turn_started_at(
        self, repository: PostgresSessionRepository, mock_pool, awaiting_session: Session
    ):
        from datetime import UTC, datetime

        turn_start = datetime(2026, 7, 5, 8, 49, 5, tzinfo=UTC)
        awaiting_session.turn_started_at = turn_start
        await repository.update(awaiting_session)

        call_args = mock_pool.fetchrow.call_args[0]
        assert "THEN $29 ELSE turn_started_at END" in call_args[0]
        assert call_args[29] == turn_start

    async def test_row_round_trips_turn_started_at(
        self, repository: PostgresSessionRepository, sample_row
    ):
        from datetime import UTC, datetime

        turn_start = datetime(2026, 7, 5, 8, 49, 5, tzinfo=UTC)
        sample_row["turn_started_at"] = turn_start
        result = repository._row_to_session(sample_row)
        assert result.turn_started_at == turn_start

    async def test_row_normalizes_naive_turn_started_at_to_utc(
        self, repository: PostgresSessionRepository, sample_row
    ):
        from datetime import datetime

        sample_row["turn_started_at"] = datetime(2026, 7, 5, 8, 49, 5)
        result = repository._row_to_session(sample_row)
        assert result.turn_started_at is not None
        assert result.turn_started_at.tzinfo is not None

    async def test_row_defaults_turn_started_at_when_absent(
        self, repository: PostgresSessionRepository, sample_row
    ):
        result = repository._row_to_session(sample_row)
        assert result.turn_started_at is None


class TestSessionQueryArity:
    """Placeholder count and argument count must match — mocked pools can't
    catch an asyncpg InterfaceError, so this guards the arity statically."""

    @staticmethod
    def _execute_arg_counts(method_name: str) -> tuple[int, int]:
        import ast
        import inspect
        import re

        source = inspect.getsource(PostgresSessionRepository)
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef) and node.name == method_name:
                for call in ast.walk(node):
                    if (
                        isinstance(call, ast.Call)
                        and isinstance(call.func, ast.Attribute)
                        and call.func.attr in {"execute", "fetchrow"}
                    ):
                        sql = call.args[0]
                        sql_text = ast.get_source_segment(source, sql) or ""
                        placeholders = {int(m) for m in re.findall(r"\$(\d+)", sql_text)}
                        return max(placeholders), len(call.args) - 1
        raise AssertionError(f"no execute call found in {method_name}")

    def test_create_arity(self):
        placeholders, args = self._execute_arg_counts("create")
        assert placeholders == args

    def test_update_arity(self):
        placeholders, args = self._execute_arg_counts("update")
        assert placeholders == args

    def test_coordination_arity(self):
        placeholders, args = self._execute_arg_counts("update_coordination")
        assert placeholders == args

    def test_description_arity(self):
        placeholders, args = self._execute_arg_counts("update_description")
        assert placeholders == args


async def test_assignment_compares_revision_and_returns_persisted_state(
    repository, mock_pool, sample_session, sample_row
):
    from volundr.domain.projects import SessionCoordination

    coordination = SessionCoordination(project_id=uuid4())
    mock_pool.fetchrow.return_value = {
        **sample_row,
        "coordination": coordination.model_dump_json(),
        "coordination_revision": 1,
    }
    actual = await repository.update_coordination(sample_session, coordination)
    assert actual.coordination == coordination and actual.coordination_revision == 1
    sql, *args = mock_pool.fetchrow.call_args.args
    assert "coordination_revision = $4" in sql
    assert "owner_id IS NOT DISTINCT FROM $5" in sql
    assert "tenant_id IS NOT DISTINCT FROM $6" in sql
    assert args[0] == sample_session.id and args[3] == 0
    mock_pool.fetchrow.return_value = None
    assert await repository.update_coordination(sample_session, coordination) is None


async def test_ordinary_write_returns_newer_membership_instead_of_stale_caller_copy(
    repository, mock_pool, sample_session
):
    from volundr.domain.projects import SessionCoordination

    coordination = SessionCoordination(project_id=uuid4())
    mock_pool.fetchrow.return_value = {
        "coordination": coordination.model_dump_json(),
        "coordination_revision": 2,
        "workload_config": {"effort": "high"},
        "activity_state": None,
        "activity_metadata": {},
        "activity_state_since": None,
        "turn_started_at": None,
        "last_active": None,
    }
    stale = sample_session.model_copy(update={"workload_config": {"project_context": "old"}})
    actual = await repository.update(stale)
    assert actual.coordination == coordination and actual.coordination_revision == 2
    assert actual.workload_config == {"effort": "high"}
    sql = mock_pool.fetchrow.call_args.args[0]
    assert "coordination =" not in sql
    assert "CASE WHEN coordination_revision = $30" in sql
    mock_pool.fetchrow.return_value = None
    with pytest.raises(LookupError):
        await repository.update(stale)


async def test_update_returns_winning_activity_tuple(repository, mock_pool, sample_session):
    since = datetime(2026, 9, 19, 12, tzinfo=UTC)
    mock_pool.fetchrow.return_value.update(
        activity_state="idle", activity_state_since=since, turn_started_at=None, last_active=since
    )
    stale = sample_session.model_copy(
        update={
            "activity_state": SessionActivityState.ACTIVE,
            "turn_started_at": datetime(2026, 9, 19, 11, tzinfo=UTC),
        }
    )
    actual = await repository.update(stale)
    assert actual.activity_state == SessionActivityState.IDLE
    assert actual.activity_state_since == since and actual.turn_started_at is None
    assert actual.last_active == since
    sql = mock_pool.fetchrow.call_args.args[0]
    assert sql.count("$27 >= activity_state_since") == 4


async def test_generic_update_never_writes_descriptions_and_returns_the_stored_ones(
    repository, mock_pool, sample_session
):
    stamp = datetime(2026, 10, 16, 12)  # naive, as an older driver config may return
    mock_pool.fetchrow.return_value.update(
        short_description="Fresh",
        description=None,
        short_description_updated_at=stamp,
        description_updated_at=None,
    )
    stale = sample_session.model_copy(update={"short_description": "Stale"})
    actual = await repository.update(stale)
    assert actual.short_description == "Fresh"
    assert actual.short_description_updated_at == stamp.replace(tzinfo=UTC)
    sql = mock_pool.fetchrow.call_args.args[0]
    set_clause = sql[: sql.index("RETURNING")]
    assert "description" not in set_clause
    assert "short_description_updated_at, description_updated_at" in sql[sql.index("RETURNING") :]


async def test_description_write_sends_only_flags_for_sent_keys(
    repository, mock_pool, sample_session, sample_row
):
    now = datetime(2026, 10, 16, 12, tzinfo=UTC)
    mock_pool.fetchrow.return_value = {
        **sample_row,
        "short_description": None,
        "description": "## s",
        "short_description_updated_at": None,
        "description_updated_at": now,
    }
    actual = await repository.update_description(sample_session.id, {"description": "## s"}, now)
    assert actual.description == "## s" and actual.description_updated_at == now
    sql, *args = mock_pool.fetchrow.call_args.args
    assert args == [sample_session.id, False, None, True, "## s", now]
    # A stamp only moves when the sent value differs from the stored one.
    assert sql.count("IS DISTINCT FROM short_description") == 2
    assert sql.count("IS DISTINCT FROM description") == 2
    assert "RETURNING *" in sql
    mock_pool.fetchrow.return_value = None
    assert await repository.update_description(sample_session.id, {}, now) is None


async def test_create_persists_seeded_descriptions(repository, mock_pool, sample_session):
    seeded = sample_session.model_copy(
        update={
            "short_description": "Seed",
            "short_description_updated_at": sample_session.created_at,
        }
    )
    await repository.create(seeded)
    args = mock_pool.execute.call_args.args
    assert args[-9:-5] == ("Seed", None, sample_session.created_at, None)


def test_rows_before_the_migration_read_as_unset(repository, sample_row):
    session = repository._row_to_session(sample_row)
    assert session.short_description is None and session.description_updated_at is None


class TestPostgresSessionUpdateKeepsForgeMcp:
    """Only a start opening a launch writes workload_config.forge_mcp (review r1)."""

    async def test_an_ordinary_update_keeps_the_stored_block(
        self, repository: PostgresSessionRepository, mock_pool, sample_session
    ):
        stale = sample_session.model_copy(
            update={"workload_config": {"persona": "p", "forge_mcp": {"grants": []}}}
        )

        await repository.update(stale)

        sql, *args = mock_pool.fetchrow.call_args.args
        assert args[-1] is False  # $31: not a launch
        set_clause = sql[: sql.index("RETURNING")]
        assert "- 'forge_mcp')" in set_clause
        assert "WHEN NOT $31 AND workload_config ? 'forge_mcp'" in set_clause
        assert "jsonb_build_object('forge_mcp', workload_config -> 'forge_mcp')" in set_clause

    async def test_a_launch_writes_its_block(
        self, repository: PostgresSessionRepository, mock_pool, sample_session
    ):
        await repository.update(sample_session, opens_launch=True)
        sql, *args = mock_pool.fetchrow.call_args.args
        assert args[-1] is True
        assert "WHEN $31 AND $28::jsonb ? 'forge_mcp'" in sql


class TestPostgresSessionRepositoryForgeMcpGrants:
    """update_forge_mcp_grants replaces only the grants key (LEX-1506)."""

    async def test_sets_only_the_grants_key(
        self, repository: PostgresSessionRepository, mock_pool, sample_session, sample_row
    ):
        sample_row["workload_config"] = '{"forge_mcp": {"grants": ["message"], "launch_id": "abc"}}'
        mock_pool.fetchrow.return_value = sample_row
        now = datetime.now(UTC)

        result = await repository.update_forge_mcp_grants(sample_session.id, ["message"], now)

        sql, session_id, grants, stamp = mock_pool.fetchrow.call_args[0]
        assert "jsonb_set(" in sql and "'{forge_mcp}'" in sql
        assert "jsonb_build_object('grants', $2::jsonb)" in sql
        assert (session_id, grants, stamp) == (sample_session.id, '["message"]', now)
        assert result.workload_config["forge_mcp"] == {"grants": ["message"], "launch_id": "abc"}

    async def test_missing_session_is_none(self, repository: PostgresSessionRepository, mock_pool):
        mock_pool.fetchrow.return_value = None
        assert await repository.update_forge_mcp_grants(uuid4(), [], datetime.now(UTC)) is None


def _startup() -> SessionStartup:
    started = datetime(2026, 11, 6, 12, tzinfo=UTC)
    return SessionStartup(
        started_at=started,
        handed_off_at=started,
        stages=(
            StartupStage(
                key="schedule",
                label="Scheduling",
                state=StartupStageState.DONE,
                detail="On node hnoss",
                started_at=started,
                finished_at=started,
            ),
            StartupStage(
                key="containers", label="Starting containers", state=StartupStageState.PENDING
            ),
        ),
        progress_error="events forbidden",
    )


class TestSessionStartupPersistence:
    """The launch stages live in sessions.startup, written only by the recorder."""

    async def test_update_startup_writes_only_the_startup_column(
        self, repository, mock_pool, sample_session, sample_row
    ):
        startup = _startup()
        mock_pool.fetchrow.return_value = {**sample_row, "startup": startup.model_dump_json()}

        stored = await repository.update_startup(sample_session.id, startup)

        sql, session_id, payload = mock_pool.fetchrow.call_args.args
        assert "UPDATE sessions SET startup = $2::jsonb WHERE id = $1 RETURNING *" in sql
        assert session_id == sample_session.id
        assert SessionStartup.model_validate_json(payload) == startup
        assert stored.startup == startup

    async def test_update_startup_of_a_vanished_session_is_none(self, repository, mock_pool):
        mock_pool.fetchrow.return_value = None

        assert await repository.update_startup(uuid4(), _startup()) is None

    @pytest.mark.parametrize("as_text", [True, False])
    async def test_rows_round_trip_the_stages_as_text_or_decoded_json(
        self, repository, sample_row, as_text
    ):
        startup = _startup()
        raw = startup.model_dump_json() if as_text else startup.model_dump(mode="json")

        session = repository._row_to_session({**sample_row, "startup": raw})

        assert session.startup == startup
        assert session.startup.stages[1].state is StartupStageState.PENDING
        assert session.startup.stages[0].finished_at == datetime(2026, 11, 6, 12, tzinfo=UTC)

    @pytest.mark.parametrize("raw", [None, {}, "{}"])
    def test_rows_without_a_recorded_launch_have_no_startup(self, repository, sample_row, raw):
        assert repository._row_to_session({**sample_row, "startup": raw}).startup is None

    def test_rows_before_the_migration_have_no_startup(self, repository, sample_row):
        assert "startup" not in sample_row
        assert repository._row_to_session(sample_row).startup is None

    def test_a_recorded_launch_that_does_not_validate_is_an_error(self, repository, sample_row):
        broken = {"started_at": "2026-11-06T12:00:00Z", "stages": [{"key": "x", "label": "X"}]}
        broken["stages"][0]["state"] = "active"  # active without a start time

        with pytest.raises(ValueError, match="without a start time"):
            repository._row_to_session({**sample_row, "startup": broken})

    async def test_update_never_writes_startup_and_returns_the_stored_one(
        self, repository, mock_pool, sample_session
    ):
        startup = _startup()
        mock_pool.fetchrow.return_value.update(startup=startup.model_dump_json())
        stale = sample_session.model_copy(update={"startup": None})

        actual = await repository.update(stale)

        sql = mock_pool.fetchrow.call_args.args[0]
        assert "startup" not in sql[: sql.index("RETURNING")]
        assert "session_usage, startup" in sql[sql.index("RETURNING") :]
        assert actual.startup == startup

    async def test_update_of_a_session_with_no_stored_launch_returns_none_startup(
        self, repository, mock_pool, sample_session
    ):
        stale = sample_session.model_copy(update={"startup": _startup()})

        actual = await repository.update(stale)

        assert actual.startup is None


class TestHostedMembers:
    """A run's member sessions are hosted by the run's unit root."""

    async def test_create_records_the_unit_and_the_member_port(
        self, repository: PostgresSessionRepository, mock_pool, sample_session: Session
    ):
        unit_id = uuid4()
        member = sample_session.model_copy(update={"hosted_by": unit_id, "hosted_port": 8083})

        await repository.create(member)

        args = mock_pool.execute.call_args.args
        assert args[-2:] == (unit_id, 8083)

    async def test_update_never_writes_hosting_and_returns_the_stored_one(
        self, repository: PostgresSessionRepository, mock_pool, sample_session: Session
    ):
        unit_id = uuid4()
        mock_pool.fetchrow.return_value = {
            **mock_pool.fetchrow.return_value,
            "hosted_by": unit_id,
            "hosted_port": 8082,
        }

        stored = await repository.update(sample_session)

        sql = mock_pool.fetchrow.call_args.args[0]
        assert "hosted_by =" not in sql.split("RETURNING")[0]
        assert (stored.hosted_by, stored.hosted_port) == (unit_id, 8082)

    async def test_attach_locks_the_unit_and_numbers_the_port_after_the_highest(
        self, repository: PostgresSessionRepository, mock_pool, sample_session: Session
    ):
        unit_id = uuid4()
        conn = MagicMock()
        conn.fetchval = AsyncMock(return_value="created")
        conn.fetchrow = AsyncMock(
            return_value={
                "id": sample_session.id,
                "name": "m",
                "model": "",
                "status": "created",
                "chat_endpoint": None,
                "code_endpoint": None,
                "created_at": sample_session.created_at,
                "updated_at": sample_session.updated_at,
                "last_active": None,
                "message_count": 0,
                "tokens_used": 0,
                "pod_name": None,
                "error": None,
                "hosted_by": unit_id,
                "hosted_port": 8083,
            }
        )
        acquire = MagicMock()
        acquire.__aenter__ = AsyncMock(return_value=conn)
        acquire.__aexit__ = AsyncMock(return_value=None)
        mock_pool.acquire = MagicMock(return_value=acquire)
        transaction = MagicMock()
        transaction.__aenter__ = AsyncMock(return_value=None)
        transaction.__aexit__ = AsyncMock(return_value=None)
        conn.transaction = MagicMock(return_value=transaction)

        attached = await repository.attach_to_unit(sample_session.id, unit_id, 8082)

        assert "FOR UPDATE" in conn.fetchval.call_args.args[0]
        assert "max(hosted_port) + 1" in conn.fetchrow.call_args.args[0]
        assert conn.fetchrow.call_args.args[1:4] == (sample_session.id, unit_id, 8082)
        assert (attached.hosted_by, attached.hosted_port) == (unit_id, 8083)

    @pytest.mark.parametrize("unit_status", ["starting", "running", "stopped", None])
    async def test_attach_is_refused_unless_the_unit_has_not_started(
        self, repository: PostgresSessionRepository, mock_pool, unit_status
    ):
        conn = MagicMock()
        conn.fetchval = AsyncMock(return_value=unit_status)
        conn.fetchrow = AsyncMock()
        acquire = MagicMock()
        acquire.__aenter__ = AsyncMock(return_value=conn)
        acquire.__aexit__ = AsyncMock(return_value=None)
        mock_pool.acquire = MagicMock(return_value=acquire)
        transaction = MagicMock()
        transaction.__aenter__ = AsyncMock(return_value=None)
        transaction.__aexit__ = AsyncMock(return_value=None)
        conn.transaction = MagicMock(return_value=transaction)

        assert await repository.attach_to_unit(uuid4(), uuid4(), 8082) is None
        conn.fetchrow.assert_not_called()

    async def test_list_hosted_orders_by_port(
        self, repository: PostgresSessionRepository, mock_pool
    ):
        mock_pool.fetch.return_value = []
        unit_id = uuid4()

        assert await repository.list_hosted(unit_id) == []

        sql, arg = mock_pool.fetch.call_args.args
        assert "WHERE hosted_by = $1 ORDER BY hosted_port" in sql
        assert arg == unit_id
