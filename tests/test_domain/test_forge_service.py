"""Tests for the shared Forge application service."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from tests.conftest import make_session_participant_service
from volundr.domain.models import ModelProvider, Principal, SessionActivityState
from volundr.domain.services import RepoService, SessionService, StatsService, TokenService
from volundr.domain.services.forge import ForgeService


@pytest.mark.asyncio
async def test_create_and_start_session_delegates_to_session_service() -> None:
    session_service = AsyncMock(spec=SessionService)
    created = SimpleNamespace(id=uuid4())
    started = SimpleNamespace(id=created.id)
    session_service.create_session.return_value = created
    session_service.start_session.return_value = started
    forge = ForgeService(
        session_service,
        session_participant_service=make_session_participant_service(session_service),
    )
    data = SimpleNamespace(
        name="demo",
        model="claude",
        source=SimpleNamespace(),
        definition="skuldClaude",
        launch_spec="template",
        launch_spec_id=None,
        workspace_id=None,
        issue_id=None,
        issue_url=None,
        terminal_restricted=False,
        credential_names=["cred"],
        integration_ids=["int-1"],
        resource_config={},
        system_prompt="system",
        initial_prompt="start",
        workload_type="interactive",
        workload_config={},
        persona_name="reviewer",
    )

    result = await forge.create_and_start_session(data)

    assert result is started
    session_service.create_session.assert_awaited_once()
    session_service.start_session.assert_awaited_once_with(
        created.id,
        definition="skuldClaude",
        launch_spec="template",
        principal=None,
        terminal_restricted=False,
        credential_names=["cred"],
        integration_ids=["int-1"],
        resource_config=None,
        system_prompt="system",
        initial_prompt="start",
        initial_prompt_sender=None,
        workload_type="interactive",
        workload_config={"persona": "reviewer"},
    )


@pytest.mark.asyncio
async def test_create_and_start_session_resolves_definition_from_model_catalog() -> None:
    session_service = AsyncMock(spec=SessionService)
    created = SimpleNamespace(id=uuid4())
    started = SimpleNamespace(id=created.id)
    session_service.create_session.return_value = created
    session_service.start_session.return_value = started
    pricing_provider = SimpleNamespace(
        list_models=lambda: [SimpleNamespace(id="gpt-5.5", session_definition="skuldCodex")]
    )
    forge = ForgeService(
        session_service,
        pricing_provider=pricing_provider,
        session_participant_service=make_session_participant_service(session_service),
    )
    data = SimpleNamespace(
        name="codex",
        model="gpt-5.5",
        source=SimpleNamespace(),
        definition=None,
        launch_spec=None,
        launch_spec_id=None,
        workspace_id=None,
        issue_id=None,
        issue_url=None,
        terminal_restricted=False,
        credential_names=[],
        integration_ids=[],
        resource_config=None,
        system_prompt=None,
        initial_prompt=None,
        workload_type="interactive",
        workload_config=None,
    )

    await forge.create_and_start_session(data)

    session_service.start_session.assert_awaited_once()
    assert session_service.start_session.await_args.kwargs["definition"] == "skuldCodex"


@pytest.mark.asyncio
async def test_create_and_start_session_prefers_explicit_definition_over_catalog() -> None:
    session_service = AsyncMock(spec=SessionService)
    created = SimpleNamespace(id=uuid4())
    started = SimpleNamespace(id=created.id)
    session_service.create_session.return_value = created
    session_service.start_session.return_value = started
    pricing_provider = SimpleNamespace(
        list_models=lambda: [SimpleNamespace(id="gpt-5.5", session_definition="skuldCodex")]
    )
    forge = ForgeService(
        session_service,
        pricing_provider=pricing_provider,
        session_participant_service=make_session_participant_service(session_service),
    )
    data = SimpleNamespace(
        name="codex",
        model="gpt-5.5",
        source=SimpleNamespace(),
        definition="manualDefinition",
        launch_spec=None,
        launch_spec_id=None,
        workspace_id=None,
        issue_id=None,
        issue_url=None,
        terminal_restricted=False,
        credential_names=[],
        integration_ids=[],
        resource_config=None,
        system_prompt=None,
        initial_prompt=None,
        workload_type="interactive",
        workload_config=None,
    )

    await forge.create_and_start_session(data)

    assert session_service.start_session.await_args.kwargs["definition"] == "manualDefinition"


@pytest.mark.asyncio
async def test_create_and_start_session_leaves_definition_none_when_catalog_has_no_match() -> None:
    session_service = AsyncMock(spec=SessionService)
    created = SimpleNamespace(id=uuid4())
    started = SimpleNamespace(id=created.id)
    session_service.create_session.return_value = created
    session_service.start_session.return_value = started
    pricing_provider = SimpleNamespace(
        list_models=lambda: [
            SimpleNamespace(id="claude-sonnet-4-6", session_definition="skuldClaude")
        ]
    )
    forge = ForgeService(
        session_service,
        pricing_provider=pricing_provider,
        session_participant_service=make_session_participant_service(session_service),
    )
    data = SimpleNamespace(
        name="codex",
        model="gpt-5.5",
        source=SimpleNamespace(),
        definition=None,
        launch_spec=None,
        launch_spec_id=None,
        workspace_id=None,
        issue_id=None,
        issue_url=None,
        terminal_restricted=False,
        credential_names=[],
        integration_ids=[],
        resource_config=None,
        system_prompt=None,
        initial_prompt=None,
        workload_type="interactive",
        workload_config=None,
    )

    await forge.create_and_start_session(data)

    assert session_service.start_session.await_args.kwargs["definition"] is None


@pytest.mark.asyncio
async def test_create_and_start_session_leaves_definition_none_without_pricing_provider() -> None:
    session_service = AsyncMock(spec=SessionService)
    created = SimpleNamespace(id=uuid4())
    started = SimpleNamespace(id=created.id)
    session_service.create_session.return_value = created
    session_service.start_session.return_value = started
    forge = ForgeService(
        session_service,
        session_participant_service=make_session_participant_service(session_service),
    )
    data = SimpleNamespace(
        name="claude",
        model="claude-sonnet-4-6",
        source=SimpleNamespace(),
        definition=None,
        launch_spec=None,
        launch_spec_id=None,
        workspace_id=None,
        issue_id=None,
        issue_url=None,
        terminal_restricted=False,
        credential_names=[],
        integration_ids=[],
        resource_config=None,
        system_prompt=None,
        initial_prompt=None,
        workload_type="interactive",
        workload_config=None,
    )

    await forge.create_and_start_session(data)

    assert session_service.start_session.await_args.kwargs["definition"] is None


@pytest.mark.asyncio
async def test_create_and_start_session_leaves_definition_none_for_blank_model() -> None:
    session_service = AsyncMock(spec=SessionService)
    created = SimpleNamespace(id=uuid4())
    started = SimpleNamespace(id=created.id)
    session_service.create_session.return_value = created
    session_service.start_session.return_value = started
    pricing_provider = SimpleNamespace(
        list_models=lambda: [
            SimpleNamespace(id="claude-sonnet-4-6", session_definition="skuldClaude")
        ]
    )
    forge = ForgeService(
        session_service,
        pricing_provider=pricing_provider,
        session_participant_service=make_session_participant_service(session_service),
    )
    data = SimpleNamespace(
        name="blank",
        model="   ",
        source=SimpleNamespace(),
        definition=None,
        launch_spec=None,
        launch_spec_id=None,
        workspace_id=None,
        issue_id=None,
        issue_url=None,
        terminal_restricted=False,
        credential_names=[],
        integration_ids=[],
        resource_config=None,
        system_prompt=None,
        initial_prompt=None,
        workload_type="interactive",
        workload_config=None,
    )

    await forge.create_and_start_session(data)

    assert session_service.start_session.await_args.kwargs["definition"] is None


@pytest.mark.asyncio
async def test_record_usage_delegates_to_token_service() -> None:
    session_service = AsyncMock(spec=SessionService)
    token_service = AsyncMock(spec=TokenService)
    forge = ForgeService(
        session_service,
        token_service=token_service,
        session_participant_service=make_session_participant_service(session_service),
    )

    await forge.record_usage(
        session_id=uuid4(),
        tokens=42,
        provider=ModelProvider.CLOUD,
        model="claude",
        message_count=3,
        cost=1.25,
    )

    token_service.record_usage.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_stats_uses_stats_service() -> None:
    session_service = AsyncMock(spec=SessionService)
    stats_service = AsyncMock(spec=StatsService)
    stats_service.get_stats.return_value = SimpleNamespace(active_sessions=1)
    forge = ForgeService(
        session_service,
        stats_service=stats_service,
        session_participant_service=make_session_participant_service(session_service),
    )

    principal = Principal(user_id="alice", email="", tenant_id="t1", roles=[])
    stats = await forge.get_stats(principal)

    assert stats.active_sessions == 1
    stats_service.get_stats.assert_awaited_once_with(principal)


@pytest.mark.asyncio
async def test_update_activity_delegates_to_session_service() -> None:
    session_service = AsyncMock(spec=SessionService)
    forge = ForgeService(
        session_service,
        session_participant_service=make_session_participant_service(session_service),
    )
    session_id = uuid4()

    await forge.update_activity(session_id, SessionActivityState.ACTIVE, {"source": "test"})

    session_service.update_activity.assert_awaited_once_with(
        session_id,
        SessionActivityState.ACTIVE,
        {"source": "test"},
    )


@pytest.mark.asyncio
async def test_update_activity_forwards_state_since() -> None:
    """FAULT A regression: the facade MUST accept and forward state_since.

    The REST endpoint calls forge.update_activity(..., state_since=...). Before the
    fix the facade lacked the param, so this raised TypeError on every activity
    report (swallowed into a false 204 -> activity_state never persisted). This test
    would have caught that: it passes state_since and asserts it reaches the deep
    session service.
    """
    session_service = AsyncMock(spec=SessionService)
    forge = ForgeService(
        session_service,
        session_participant_service=make_session_participant_service(session_service),
    )
    session_id = uuid4()
    state_since = datetime(2026, 6, 28, 12, 0, 0, tzinfo=UTC)

    await forge.update_activity(
        session_id,
        SessionActivityState.ACTIVE,
        {"source": "test"},
        state_since=state_since,
    )

    session_service.update_activity.assert_awaited_once_with(
        session_id,
        SessionActivityState.ACTIVE,
        {"source": "test"},
        state_since=state_since,
    )


@pytest.mark.asyncio
async def test_update_activity_forwards_turn_started_at() -> None:
    """Turn-anchor regression: the facade MUST accept and forward turn_started_at.

    The stable-turn-anchor change threaded turn_started_at through the REST
    endpoint and the deep session service but missed this facade, so EVERY
    activity report raised TypeError -> 500 and no session ever showed an
    activity state. This test passes both activity kwargs and asserts they
    reach the deep session service.
    """
    session_service = AsyncMock(spec=SessionService)
    forge = ForgeService(
        session_service,
        session_participant_service=make_session_participant_service(session_service),
    )
    session_id = uuid4()
    state_since = datetime(2026, 7, 10, 5, 10, 0, tzinfo=UTC)
    turn_started_at = datetime(2026, 7, 10, 5, 12, 30, tzinfo=UTC)

    await forge.update_activity(
        session_id,
        SessionActivityState.TOOL_EXECUTING,
        {"source": "test"},
        state_since=state_since,
        turn_started_at=turn_started_at,
    )

    session_service.update_activity.assert_awaited_once_with(
        session_id,
        SessionActivityState.TOOL_EXECUTING,
        {"source": "test"},
        state_since=state_since,
        turn_started_at=turn_started_at,
    )


def test_list_providers_uses_repo_service() -> None:
    session_service = AsyncMock(spec=SessionService)
    repo_service = AsyncMock(spec=RepoService)
    repo_service.list_providers.return_value = [SimpleNamespace(name="github")]
    forge = ForgeService(
        session_service,
        repo_service=repo_service,
        session_participant_service=make_session_participant_service(session_service),
    )

    providers = forge.list_providers()

    assert providers[0].name == "github"
    repo_service.list_providers.assert_called_once_with()


@pytest.mark.asyncio
async def test_with_workspace_service_enables_workspace_calls() -> None:
    session_service = AsyncMock(spec=SessionService)
    workspace_service = AsyncMock()
    workspace_service.list_workspaces.return_value = [SimpleNamespace(session_id="sess-1")]
    session_service._repository = AsyncMock()
    session_service._repository.get_many.return_value = {"sess-1": SimpleNamespace(id="sess-1")}
    forge = ForgeService(
        session_service,
        session_participant_service=make_session_participant_service(session_service),
    ).with_workspace_service(workspace_service)

    workspaces = await forge.list_workspaces(user_id="user-1")
    sessions = await forge.get_sessions_for_workspaces(workspaces)

    assert len(workspaces) == 1
    assert "sess-1" in sessions
    workspace_service.list_workspaces.assert_awaited_once_with("user-1", None)


@pytest.mark.asyncio
async def test_get_session_proxy_target_normalizes_chat_endpoint() -> None:
    session_service = AsyncMock(spec=SessionService)
    session_service.reconcile_session_if_active.return_value = SimpleNamespace(
        chat_endpoint="wss://example.test/session",
    )
    forge = ForgeService(
        session_service,
        session_participant_service=make_session_participant_service(session_service),
    )

    session, base_url = await forge.get_session_proxy_target(uuid4())

    assert session.chat_endpoint == "wss://example.test/session"
    assert base_url == "https://example.test"


@pytest.mark.asyncio
async def test_get_session_proxy_target_requires_active_endpoint() -> None:
    session_service = AsyncMock(spec=SessionService)
    session_service.reconcile_session_if_active.return_value = SimpleNamespace(chat_endpoint=None)
    forge = ForgeService(
        session_service,
        session_participant_service=make_session_participant_service(session_service),
    )

    with pytest.raises(ValueError, match="has no active endpoint"):
        await forge.get_session_proxy_target(uuid4())


@pytest.mark.asyncio
async def test_a_sessions_mcp_servers_are_checked_first_and_kept_for_its_restarts() -> None:
    session_service = AsyncMock(spec=SessionService)
    created = SimpleNamespace(id=uuid4())
    session_service.create_session.return_value = created
    session_service.start_session.return_value = created
    session_service.with_mcp_server_hosts.side_effect = lambda names, config: {
        **config,
        "host_selector": {"tags": ["cad"], "match": "all"},
    }
    forge = ForgeService(
        session_service,
        session_participant_service=make_session_participant_service(session_service),
    )
    data = SimpleNamespace(
        name="demo",
        model="claude",
        source=SimpleNamespace(),
        definition="skuldClaude",
        launch_spec=None,
        launch_spec_id=None,
        workspace_id=None,
        issue_id=None,
        issue_url=None,
        terminal_restricted=False,
        credential_names=[],
        integration_ids=[],
        resource_config={},
        system_prompt="",
        initial_prompt="",
        workload_type="session",
        workload_config={},
        mcp_servers=["solidcraft"],
    )

    await forge.create_and_start_session(data)

    session_service.check_mcp_servers.assert_called_once_with(["solidcraft"])
    started = session_service.start_session.await_args.kwargs
    assert started["workload_config"] == {
        "mcp_servers": ["solidcraft"],
        "host_selector": {"tags": ["cad"], "match": "all"},
    }

    session_service.create_session.reset_mock()
    session_service.check_mcp_servers.side_effect = ValueError("not in this Forge's catalogue")
    with pytest.raises(ValueError, match="catalogue"):
        await forge.create_and_start_session(data)
    session_service.create_session.assert_not_awaited()

    session_service.check_mcp_servers.side_effect = None
    session_service.with_mcp_server_hosts.side_effect = ValueError("no compute pool")
    with pytest.raises(ValueError, match="no compute pool"):
        await forge.create_and_start_session(data)
    session_service.create_session.assert_not_awaited()
