"""LEX-3029: Forge's ``voice_runner.full_tools`` gives the voiceRunner Claude's built-in tools.

Off (the default) the broker values are exactly LEX-3002's read-only ones. On,
the runner keeps everything else (strict MCP config, allowlist, setting sources,
fallback model, echo, effort, the ``message`` grant) and the broker runs Claude
without ``--tools ''`` and with the built-ins in ``--allowedTools``. Both config
paths carry it: Forge's parsed ``voice_runner`` and ``session_contributors`` kwargs.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from niuu.forge_mcp.models import ForgeMcpGrant
from skuld.broker import Broker
from skuld.config import SkuldSettings
from skuld.transports.persistent_subprocess import PersistentSubprocessTransport
from tests.support.forge_session import PREFIX, build_forge_app
from volundr.adapters.outbound.contributors.voice_runner import (
    VoiceRunnerContributor,
    voice_runner_defaults,
)
from volundr.adapters.outbound.local_process import LocalProcessPodManager
from volundr.config import SessionContributorConfig, Settings, VoiceRunnerLaunchConfig
from volundr.domain.models import Session, SessionSpec
from volundr.domain.ports import SessionContext, SessionContribution
from volundr.domain.voice_runner import InvalidLaunchSpecError, resolve_voice_runner
from volundr.main import _create_contributors

PERSISTENT = "skuld.transports.persistent_subprocess.PersistentSubprocessTransport"
RUNNER = {"reasoningEffort": "medium", "launch_spec": "voiceRunner"}
MCP_ALLOWLIST = ["mcp__lexi_runner__*", "mcp__forge__send_message"]
# LEX-3002's broker values, byte for byte (what base 2740cec61 sends).
READ_ONLY_VALUES = {
    "transportAdapter": PERSISTENT,
    "claudeStream": {
        "read_only_mcp_only": True,
        "allowed_mcp_tools": MCP_ALLOWLIST,
        "mcp_config_file": "lexi-runner.mcp.json",
        "setting_sources": "project,local",
        "fallback_model": "claude-sonnet-5-5",
        "replay_user_messages": True,
    },
}


def _session() -> Session:
    return Session(name="lexi-voice-runner-g1", owner_id="owner", tenant_id="t")


async def _broker_values(contributor: VoiceRunnerContributor) -> dict:
    contribution = await contributor.contribute(
        _session(), SessionContext(workload_config=dict(RUNNER))
    )
    return contribution.values["broker"]


class TestBrokerValues:
    async def test_off_is_byte_for_byte_lex_3002(self) -> None:
        values = await _broker_values(VoiceRunnerContributor())
        assert json.dumps(values) == json.dumps(READ_ONLY_VALUES)

    async def test_explicit_off_is_the_same(self) -> None:
        contributor = VoiceRunnerContributor(voice_runner={"full_tools": False})
        assert json.dumps(await _broker_values(contributor)) == json.dumps(READ_ONLY_VALUES)

    async def test_on_drops_read_only_and_adds_the_builtins(self) -> None:
        config = VoiceRunnerLaunchConfig(full_tools=True)
        values = await _broker_values(VoiceRunnerContributor(voice_runner=config))
        stream = values["claudeStream"]
        assert values["transportAdapter"] == PERSISTENT
        assert stream["read_only_mcp_only"] is False
        assert stream["full_tools"] is True
        assert stream["allowed_builtin_tools"] == config.builtin_tools
        assert {"Bash", "Read", "Edit", "Write", "Grep", "Glob", "WebFetch", "WebSearch"} <= set(
            stream["allowed_builtin_tools"]
        )
        # Everything LEX-3002 set stays.
        for key, value in READ_ONLY_VALUES["claudeStream"].items():
            if key != "read_only_mcp_only":
                assert stream[key] == value

    async def test_effort_still_defaults_with_full_tools(self) -> None:
        contributor = VoiceRunnerContributor(voice_runner={"full_tools": True})
        contribution = await contributor.contribute(
            _session(), SessionContext(workload_config={"launch_spec": "voiceRunner"})
        )
        assert contribution.values["session"] == {"reasoningEffort": "medium"}

    def test_a_request_cannot_turn_full_tools_on(self) -> None:
        """Only Forge config gives a runner Bash; a request override is refused."""
        with pytest.raises(InvalidLaunchSpecError, match="does not take full_tools"):
            resolve_voice_runner(
                {"launch_spec": {"name": "voiceRunner", "full_tools": True}},
                voice_runner_defaults(VoiceRunnerLaunchConfig()),
            )

    @pytest.mark.parametrize("tools", [[], ["Bash", " "]])
    def test_builtin_tools_must_be_rules(self, tools: list[str]) -> None:
        with pytest.raises(ValueError, match="builtin_tools"):
            VoiceRunnerLaunchConfig(full_tools=True, builtin_tools=tools)

    async def test_forge_settings_path(self) -> None:
        settings = Settings(voice_runner={"full_tools": True, "builtin_tools": ["Bash", "Read"]})
        (contributor,) = [c for c in _create_contributors(settings) if c.name == "voice_runner"]
        stream = (await _broker_values(contributor))["claudeStream"]
        assert stream["full_tools"] is True
        assert stream["allowed_builtin_tools"] == ["Bash", "Read"]

    async def test_session_contributors_kwargs_path(self) -> None:
        settings = Settings(
            session_contributors=[
                SessionContributorConfig(
                    adapter="volundr.adapters.outbound.contributors.voice_runner."
                    "VoiceRunnerContributor",
                    kwargs={"voice_runner": {"full_tools": True, "builtin_tools": ["Bash"]}},
                )
            ]
        )
        (contributor,) = [c for c in _create_contributors(settings) if c.name == "voice_runner"]
        stream = (await _broker_values(contributor))["claudeStream"]
        assert stream["read_only_mcp_only"] is False
        assert stream["full_tools"] is True
        assert stream["allowed_builtin_tools"] == ["Bash"]


def _skuld_settings_from(values: dict, tmp_path: Path, monkeypatch) -> SkuldSettings:
    """Contributor values → local-process env → SkuldSettings, as a launched broker reads them."""
    env = LocalProcessPodManager._session_env(
        SessionSpec.merge([SessionContribution(values=values)]), tmp_path
    )
    for key in [k for k in list(os.environ) if k.startswith("SKULD__")]:
        monkeypatch.delenv(key)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return SkuldSettings()


class TestForgeToBroker:
    async def test_full_tools_reaches_the_cli_command(self, tmp_path: Path, monkeypatch) -> None:
        contributor = VoiceRunnerContributor(voice_runner={"full_tools": True})
        contribution = await contributor.contribute(
            _session(), SessionContext(workload_config=dict(RUNNER))
        )
        (tmp_path / "lexi-runner.mcp.json").write_text(
            json.dumps({"mcpServers": {"lexi_runner": {"type": "stdio", "command": "node"}}})
        )
        settings = _skuld_settings_from(contribution.values, tmp_path, monkeypatch)
        assert settings.claude_stream.full_tools is True
        assert settings.claude_stream.read_only_mcp_only is False
        settings = settings.model_copy(
            update={
                "session": settings.session.model_copy(
                    update={"id": "full-tools", "workspace_dir": str(tmp_path)}
                ),
                "forge_mcp": settings.forge_mcp.model_copy(update={"enabled": False}),
            }
        )
        transport = Broker(settings=settings)._create_transport()
        assert isinstance(transport, PersistentSubprocessTransport)
        command = transport._build_command()
        assert command[command.index("--tools") + 1] == ",".join(
            VoiceRunnerLaunchConfig().builtin_tools
        )
        assert "--strict-mcp-config" in command
        assert command[command.index("--permission-mode") + 1] == "dontAsk"
        allowed = command[command.index("--allowedTools") + 1].split(",")
        assert allowed == [*VoiceRunnerLaunchConfig().builtin_tools, *MCP_ALLOWLIST]
        assert "Bash" in allowed

    async def test_off_reaches_the_cli_as_read_only(self, tmp_path: Path, monkeypatch) -> None:
        contribution = await VoiceRunnerContributor().contribute(
            _session(), SessionContext(workload_config=dict(RUNNER))
        )
        settings = _skuld_settings_from(contribution.values, tmp_path, monkeypatch)
        assert settings.claude_stream.read_only_mcp_only is True
        assert settings.claude_stream.full_tools is False
        assert settings.claude_stream.allowed_builtin_tools == []


# ---- LEX-3029 review round 1 ------------------------------------------------

FULL = VoiceRunnerLaunchConfig(full_tools=True, builtin_tools=["Read"])


class TestReviewRound1:
    """H1 and L3: each test here fails at c55bf229c."""

    @pytest.mark.parametrize(
        "tools",
        [["mcp__lexi_runner__*", "Bash"], ["Write"], ["AskUserQuestion"], ["mcp__a__x,Bash"]],
    )
    def test_a_request_cannot_add_builtins_through_the_mcp_allowlist(self, tools) -> None:
        with pytest.raises(InvalidLaunchSpecError):
            resolve_voice_runner(
                {"launch_spec": {"name": "voiceRunner", "allowed_mcp_tools": tools}},
                voice_runner_defaults(FULL),
            )

    def test_rest_create_refuses_it(self) -> None:
        forge = build_forge_app(voice_runner_grants=[ForgeMcpGrant.MESSAGE])
        response = forge.client.post(
            f"{PREFIX}/sessions",
            json={
                "name": "runner",
                "workload_config": {
                    "launch_spec": {
                        "name": "voiceRunner",
                        "allowed_mcp_tools": ["mcp__lexi_runner__*", "Bash"],
                    }
                },
            },
        )
        assert response.status_code == 422, response.text
        assert "only MCP tool rules" in response.json()["detail"]
        assert forge.sessions._sessions == {}

    async def test_start_refuses_it(self) -> None:
        forge = build_forge_app(voice_runner_grants=[ForgeMcpGrant.MESSAGE])
        session = await forge.session()
        with pytest.raises(InvalidLaunchSpecError, match="only MCP tool rules"):
            await forge.session_service.start_session(
                session.id,
                workload_config={
                    "launch_spec": {"name": "voiceRunner", "allowed_mcp_tools": ["Bash"]}
                },
            )

    def test_forge_config_mcp_allowlist_is_mcp_only(self) -> None:
        with pytest.raises(ValueError, match="only MCP tool rules"):
            VoiceRunnerLaunchConfig(allowed_mcp_tools=["mcp__lexi_runner__*", "Bash"])

    @pytest.mark.parametrize("tools", [["Bash", "mcp__forge__*"], ["Bash(git:*,rm:*)"]])
    def test_builtin_tools_take_no_mcp_rules_or_commas(self, tools) -> None:
        with pytest.raises(ValueError, match="builtin_tools"):
            VoiceRunnerLaunchConfig(builtin_tools=tools)

    def test_empty_builtin_tools_is_fine_with_full_tools_off(self) -> None:
        assert VoiceRunnerLaunchConfig(builtin_tools=[]).builtin_tools == []
        with pytest.raises(ValueError, match="needs voice_runner.builtin_tools"):
            VoiceRunnerLaunchConfig(full_tools=True, builtin_tools=[])

    def test_background_tools_are_not_defaults(self) -> None:
        """M2: background tasks are off in the runner; their tools are not offered."""
        defaults = set(VoiceRunnerLaunchConfig().builtin_tools)
        assert not {"Monitor", "TaskStop", "CronCreate", "AskUserQuestion"} & defaults


# ---- LEX-3029 review round 2 ------------------------------------------------


class TestReviewRound2:
    """N1 and N3."""

    @pytest.mark.parametrize("tools", [["mcp__lexi_runner__* Bash"], ["mcp__x__y\tWrite"]])
    def test_a_request_rule_the_cli_would_split_is_refused(self, tools) -> None:
        with pytest.raises(InvalidLaunchSpecError):
            resolve_voice_runner(
                {"launch_spec": {"name": "voiceRunner", "allowed_mcp_tools": tools}},
                voice_runner_defaults(FULL),
            )

    def test_rest_create_refuses_it(self) -> None:
        forge = build_forge_app(voice_runner_grants=[ForgeMcpGrant.MESSAGE])
        response = forge.client.post(
            f"{PREFIX}/sessions",
            json={
                "name": "runner",
                "workload_config": {
                    "launch_spec": {
                        "name": "voiceRunner",
                        "allowed_mcp_tools": ["mcp__lexi_runner__* Bash"],
                    }
                },
            },
        )
        assert response.status_code == 422, response.text
        assert forge.sessions._sessions == {}

    @pytest.mark.parametrize(
        "tools", [["Bash(git:*) Write"], ["default"], ["Read", "Default"], ["DEFAULT(x)"]]
    )
    def test_builtin_tools_refuse_split_rules_and_default(self, tools) -> None:
        with pytest.raises(ValueError, match="builtin_tools"):
            VoiceRunnerLaunchConfig(full_tools=True, builtin_tools=tools)

    def test_spaces_inside_parentheses_are_fine(self) -> None:
        config = VoiceRunnerLaunchConfig(full_tools=True, builtin_tools=["Bash(git status:*)"])
        assert config.builtin_tools == ["Bash(git status:*)"]
