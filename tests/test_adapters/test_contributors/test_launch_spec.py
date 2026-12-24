"""Tests for LaunchSpecContributor."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from volundr.adapters.outbound.config_mcp_servers import ConfigMCPServerProvider
from volundr.adapters.outbound.contributors.launch_spec import LaunchSpecContributor
from volundr.config import MCPServerEntry
from volundr.domain.models import GitSource, LaunchSpec, Session
from volundr.domain.ports import SessionContext
from volundr.domain.services.launch_spec import LaunchSpecNotFoundError
from volundr.domain.services.session_mcp_servers import (
    SESSION_ID_HEADER,
    SESSION_NAME_HEADER,
    ProgramNotInCatalogueError,
    UnknownMCPServerError,
)


@pytest.fixture
def session() -> Session:
    return Session(name="test", model="claude", source=GitSource(repo="", branch="main"))


def _spec(name: str = "standard") -> LaunchSpec:
    return LaunchSpec(
        name=name,
        resource_config={"requests": {"cpu": "2"}},
        env_vars={"FEATURE": "enabled"},
        env_secret_refs=["skuld-runtime-secret"],
        mcp_servers=[{"name": "mimir", "type": "stdio", "command": "mimir"}],
        system_prompt="Stay sharp.",
        workload_config={"skuld": {"permissionMode": "acceptEdits"}},
    )


async def test_no_provider_returns_empty_contribution(session: Session) -> None:
    contributor = LaunchSpecContributor()

    result = await contributor.contribute(session, SessionContext())

    assert contributor.name == "launch_spec"
    assert result.values == {}
    assert result.pod_spec is None


async def test_explicit_launch_spec_merges_runtime_values(session: Session) -> None:
    provider = MagicMock()
    provider.get.return_value = _spec()
    contributor = LaunchSpecContributor(launch_spec_provider=provider)

    result = await contributor.contribute(session, SessionContext(launch_spec="standard"))

    assert result.values == {
        "resources": {"requests": {"cpu": "2"}},
        "envVars": [{"name": "FEATURE", "value": "enabled"}],
        "envSecretRefs": ["skuld-runtime-secret"],
        "mcpServers": [{"name": "mimir", "type": "stdio", "command": "mimir"}],
        "session": {"systemPrompt": "Stay sharp."},
        "skuld": {"permissionMode": "acceptEdits"},
    }
    provider.get.assert_called_once_with("standard")
    provider.get_default.assert_not_called()


async def test_a_missing_launch_spec_is_refused_not_replaced(session: Session) -> None:
    provider = MagicMock()
    provider.get.return_value = None
    provider.get_default.return_value = _spec("default")
    contributor = LaunchSpecContributor(launch_spec_provider=provider)

    with pytest.raises(LaunchSpecNotFoundError, match="'missing' is not defined"):
        await contributor.contribute(session, SessionContext(launch_spec="missing"))

    provider.get_default.assert_not_called()


async def test_a_named_spec_with_no_provider_is_refused(session: Session) -> None:
    contributor = LaunchSpecContributor()

    with pytest.raises(LaunchSpecNotFoundError):
        await contributor.contribute(session, SessionContext(launch_spec="standard"))


async def test_default_absent_returns_empty_contribution(session: Session) -> None:
    provider = MagicMock()
    provider.get_default.return_value = None
    contributor = LaunchSpecContributor(launch_spec_provider=provider)

    result = await contributor.contribute(session, SessionContext())

    assert result.values == {}


async def test_launch_spec_env_survives_a_contributor_that_also_sets_env(
    session: Session,
) -> None:
    """A launch spec's env must not be erased by another contributor's env.

    The integrations contributor always emits at least SKULD__CLAUDE_AUTH, and
    plain assignment used to let that discard everything the launch spec set.
    """
    from volundr.domain.models import SessionSpec
    from volundr.domain.ports import SessionContribution

    provider = MagicMock()
    provider.get.return_value = _spec()
    contributor = LaunchSpecContributor(launch_spec_provider=provider)

    from_launch_spec = await contributor.contribute(session, SessionContext(launch_spec="standard"))
    from_integrations = SessionContribution(
        values={"envVars": [{"name": "SKULD__CLAUDE_AUTH", "value": "subscription"}]}
    )

    merged = SessionSpec.merge([from_launch_spec, from_integrations])
    names = {entry["name"] for entry in merged.values["envVars"]}

    assert names == {"FEATURE", "SKULD__CLAUDE_AUTH"}


async def test_later_contributor_overrides_same_env_var_by_name(
    session: Session,
) -> None:
    from volundr.domain.models import SessionSpec
    from volundr.domain.ports import SessionContribution

    merged = SessionSpec.merge(
        [
            SessionContribution(values={"envVars": [{"name": "A", "value": "first"}]}),
            SessionContribution(values={"envVars": [{"name": "A", "value": "second"}]}),
        ]
    )

    assert merged.values["envVars"] == [{"name": "A", "value": "second"}]


async def test_user_facing_resources_are_not_copied_into_the_chart(session: Session) -> None:
    """valhalla's specs declare {cpu, memory}, the form the launch wizard sends
    with a launch. Copied here, it became resources.cpu/memory on every session
    pod, which Kubernetes ignored with a warning."""
    spec = LaunchSpec(name="standard-claude", resource_config={"cpu": "1", "memory": "2Gi"})
    provider = MagicMock()
    provider.get.return_value = spec
    contributor = LaunchSpecContributor(launch_spec_provider=provider)

    result = await contributor.contribute(session, SessionContext(launch_spec="standard-claude"))

    assert "resources" not in result.values


async def test_a_server_given_by_name_alone_is_the_catalogues(session: Session) -> None:
    spec = LaunchSpec(
        name="cad",
        mcp_servers=[{"name": "cad", "type": "stdio"}, {"name": "x", "url": "https://x"}],
    )
    provider = MagicMock()
    provider.get.return_value = spec
    contributor = LaunchSpecContributor(
        launch_spec_provider=provider,
        mcp_server_provider=ConfigMCPServerProvider([MCPServerEntry(name="cad", command="cad")]),
    )

    result = await contributor.contribute(session, SessionContext(launch_spec="cad"))

    assert result.values["mcpServers"] == [
        {"name": "cad", "type": "stdio", "required": True, "command": "cad"},
        {"name": "x", "url": "https://x"},
    ]


async def test_only_a_network_catalogue_server_is_told_the_session(session: Session) -> None:
    provider = MagicMock()
    provider.get.return_value = LaunchSpec(
        name="s", mcp_servers=[{"name": "docs"}, {"name": "x", "url": "https://x"}]
    )
    contributor = LaunchSpecContributor(
        launch_spec_provider=provider,
        mcp_server_provider=ConfigMCPServerProvider(
            [MCPServerEntry(name="docs", type="http", url="https://docs.example/mcp")]
        ),
    )

    result = await contributor.contribute(session, SessionContext(launch_spec="s"))

    assert result.values["mcpServers"] == [
        {
            "name": "docs",
            "type": "http",
            "required": True,
            "url": "https://docs.example/mcp",
            "headers": {SESSION_ID_HEADER: str(session.id), SESSION_NAME_HEADER: session.name},
        },
        {"name": "x", "url": "https://x"},
    ]


async def test_a_name_the_catalogue_does_not_have_fails_the_launch(session: Session) -> None:
    provider = MagicMock()
    provider.get.return_value = LaunchSpec(name="cad", mcp_servers=[{"name": "cad"}])
    contributor = LaunchSpecContributor(launch_spec_provider=provider)

    with pytest.raises(UnknownMCPServerError):
        await contributor.contribute(session, SessionContext(launch_spec="cad"))


async def test_a_program_outside_the_catalogue_fails_the_launch(session: Session) -> None:
    provider = MagicMock()
    provider.get.return_value = LaunchSpec(
        name="cad", mcp_servers=[{"name": "cad", "program": {"version": "1"}}]
    )
    contributor = LaunchSpecContributor(launch_spec_provider=provider)

    with pytest.raises(ProgramNotInCatalogueError):
        await contributor.contribute(session, SessionContext(launch_spec="cad"))


async def test_a_server_with_a_credential_cannot_come_from_a_launch_spec(session: Session) -> None:
    provider = MagicMock()
    provider.get.return_value = LaunchSpec(name="s", mcp_servers=[{"name": "parts"}])
    contributor = LaunchSpecContributor(
        launch_spec_provider=provider,
        mcp_server_provider=ConfigMCPServerProvider(
            [MCPServerEntry(name="parts", type="http", url="http://x/mcp", credential="parts")]
        ),
    )
    with pytest.raises(ValueError, match="ask for it with mcp_servers on create"):
        await contributor.contribute(session, SessionContext(launch_spec="s"))


@pytest.mark.asyncio
async def test_a_server_only_some_hosts_have_cannot_come_from_a_launch_spec(
    session: Session,
) -> None:
    provider = MagicMock()
    provider.get.return_value = LaunchSpec(name="s", mcp_servers=[{"name": "blender"}])
    contributor = LaunchSpecContributor(
        launch_spec_provider=provider,
        mcp_server_provider=ConfigMCPServerProvider(
            [MCPServerEntry(name="blender", command="uv", host_tags=["blender"])]
        ),
    )
    with pytest.raises(ValueError, match="runs only on hosts tagged"):
        await contributor.contribute(session, SessionContext(launch_spec="s"))
