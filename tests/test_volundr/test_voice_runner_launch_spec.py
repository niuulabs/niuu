"""LEX-3002: the ``voiceRunner`` launch spec on Forge session create.

``workload_config.launch_spec = "voiceRunner"`` (what lexi-agent-service's
``ensureRunner`` sends) selects the PersistentSubprocess transport in read-only
MCP mode and carries the ``message`` Forge MCP grant; a session that names no
launch spec launches exactly as before.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from niuu.domain.models import Principal
from niuu.domain.services.token_scope import (
    FORGE_NOTIFY_SCOPE,
    FORGE_SESSION_MESSAGE_SCOPE,
    FORGE_SESSION_READ_SCOPE,
    FORGE_SESSION_TOKEN_USE,
)
from niuu.forge_mcp.models import ForgeMcpGrant
from skuld.config import SkuldSettings
from tests.conftest import MockPodManager
from tests.support.forge_session import PREFIX, build_forge_app
from volundr.adapters.outbound.contributors.session_def import SessionDefinitionContributor
from volundr.adapters.outbound.contributors.voice_runner import (
    VoiceRunnerContributor,
    voice_runner_defaults,
)
from volundr.adapters.outbound.local_process import LocalProcessPodManager
from volundr.config import SessionContributorConfig, Settings, VoiceRunnerLaunchConfig
from volundr.domain.models import Session, SessionSpec, SessionStatus
from volundr.domain.ports import SessionContext, SessionContribution
from volundr.domain.services.forge_session_launch import ForgeMcpGrantEscalationError
from volundr.domain.voice_runner import (
    InvalidLaunchSpecError,
    requested_launch_spec,
    resolve_voice_runner,
)
from volundr.main import _create_contributors

PERSISTENT = "skuld.transports.persistent_subprocess.PersistentSubprocessTransport"
# What lexi-agent-service's RunnerManager sends (voice/runner/manager.ts, LEX-3003).
S1_WORKLOAD_CONFIG = {"reasoningEffort": "medium", "launch_spec": "voiceRunner"}


def _session() -> Session:
    return Session(name="lexi-voice-runner-g1", owner_id="owner", tenant_id="t")


class TestRequestShape:
    def test_name_alone(self) -> None:
        assert requested_launch_spec(S1_WORKLOAD_CONFIG) == ("voiceRunner", {})

    def test_no_launch_spec(self) -> None:
        assert requested_launch_spec({}) == ("", {})
        assert requested_launch_spec(None) == ("", {})

    def test_object_with_overrides(self) -> None:
        spec = resolve_voice_runner(
            {
                "launch_spec": {
                    "name": "voiceRunner",
                    "allowed_mcp_tools": ["mcp__lexi_runner__brain_recall"],
                    "mcp_config_file": "other.mcp.json",
                }
            },
            voice_runner_defaults(VoiceRunnerLaunchConfig()),
        )
        assert spec is not None
        assert spec.allowed_mcp_tools == ("mcp__lexi_runner__brain_recall",)
        assert spec.mcp_config_file == "other.mcp.json"
        assert spec.fallback_model == "claude-sonnet-5-5"

    @pytest.mark.parametrize(
        "raw",
        [
            "voicerunner",
            {"name": "nope"},
            {"name": "voiceRunner", "transport_adapter": "x.Y"},
            {"name": "voiceRunner", "allowed_mcp_tools": []},
            {"name": "voiceRunner", "allowed_mcp_tools": "mcp__lexi_runner__*"},
            {"name": "voiceRunner", "mcp_config_file": " "},
            42,
        ],
    )
    def test_a_launch_spec_forge_cannot_give_is_refused(self, raw: object) -> None:
        with pytest.raises(ValueError):
            resolve_voice_runner(
                {"launch_spec": raw}, voice_runner_defaults(VoiceRunnerLaunchConfig())
            )


class TestContributor:
    async def test_voice_runner_values(self) -> None:
        contribution = await VoiceRunnerContributor().contribute(
            _session(), SessionContext(workload_config=dict(S1_WORKLOAD_CONFIG))
        )
        assert contribution.values == {
            "broker": {
                "transportAdapter": PERSISTENT,
                "claudeStream": {
                    "read_only_mcp_only": True,
                    "allowed_mcp_tools": ["mcp__lexi_runner__*", "mcp__forge__send_message"],
                    "mcp_config_file": "lexi-runner.mcp.json",
                    "setting_sources": "project,local",
                    "fallback_model": "claude-sonnet-5-5",
                    "replay_user_messages": True,
                },
            }
        }

    async def test_effort_defaults_when_the_request_gives_none(self) -> None:
        contribution = await VoiceRunnerContributor().contribute(
            _session(), SessionContext(workload_config={"launch_spec": "voiceRunner"})
        )
        assert contribution.values["session"] == {"reasoningEffort": "medium"}

    async def test_other_sessions_get_nothing(self) -> None:
        contribution = await VoiceRunnerContributor().contribute(
            _session(), SessionContext(workload_config={"reasoningEffort": "high"})
        )
        assert contribution.values == {}

    async def test_it_replaces_the_definition_transport_when_merged(self) -> None:
        settings = Settings()
        definition = SessionDefinitionContributor(
            definitions=settings.session_definitions, default_definition="skuldClaude"
        )
        context = SessionContext(definition="skuldClaude", workload_config=dict(S1_WORKLOAD_CONFIG))
        merged = SessionSpec.merge(
            [
                await definition.contribute(_session(), context),
                await VoiceRunnerContributor().contribute(_session(), context),
            ]
        )
        assert merged.values["broker"]["transportAdapter"] == PERSISTENT
        assert merged.values["broker"]["claudeStream"]["read_only_mcp_only"] is True

    def test_composition_wires_it_after_the_session_definition(self) -> None:
        names = [c.name for c in _create_contributors(Settings())]
        assert names.index("voice_runner") > names.index("session_definition")


class TestBrokerEnvironment:
    def test_the_broker_reads_the_spec_from_its_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Contributor values → local-process env → SkuldSettings, end to end."""
        values = {
            "broker": {
                "cliType": "claude",
                "transport": "sdk",
                "transportAdapter": PERSISTENT,
                "claudeStream": {
                    "read_only_mcp_only": True,
                    "allowed_mcp_tools": ["mcp__lexi_runner__*", "mcp__forge__send_message"],
                    "mcp_config_file": "lexi-runner.mcp.json",
                    "setting_sources": "project,local",
                    "fallback_model": "claude-sonnet-5-5",
                    "replay_user_messages": True,
                },
            },
            "session": {"reasoningEffort": "medium"},
        }
        env = LocalProcessPodManager._session_env(
            SessionSpec.merge([SessionContribution(values=values)]), tmp_path
        )
        assert env["SKULD__TRANSPORT_ADAPTER"] == PERSISTENT
        assert env["SKULD__SESSION__REASONING_EFFORT"] == "medium"
        for key in [k for k in list(os.environ) if k.startswith("SKULD__")]:
            monkeypatch.delenv(key)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        settings = SkuldSettings()
        assert settings.transport_adapter == PERSISTENT
        assert settings.session.reasoning_effort == "medium"
        stream = settings.claude_stream
        assert stream.read_only_mcp_only is True
        assert stream.allowed_mcp_tools == ["mcp__lexi_runner__*", "mcp__forge__send_message"]
        assert stream.mcp_config_file == "lexi-runner.mcp.json"
        assert stream.setting_sources == "project,local"
        assert stream.fallback_model == "claude-sonnet-5-5"
        assert stream.replay_user_messages is True

    def test_a_session_without_the_spec_gets_no_stream_settings(self, tmp_path: Path) -> None:
        values = {"broker": {"cliType": "claude", "transport": "tmux-interactive"}}
        env = LocalProcessPodManager._session_env(
            SessionSpec.merge([SessionContribution(values=values)]), tmp_path
        )
        assert "SKULD__CLAUDE_STREAM" not in env
        assert "SKULD__TRANSPORT_ADAPTER" not in env


class TestForgeMcpGrant:
    async def test_the_runner_credential_carries_the_message_grant(self) -> None:
        forge = build_forge_app(voice_runner_grants=[ForgeMcpGrant.MESSAGE])
        session = await forge.session()
        credential = await forge.start(session, workload_config=dict(S1_WORKLOAD_CONFIG))
        plain = await forge.start(await forge.session("B"))
        assert {FORGE_NOTIFY_SCOPE, FORGE_SESSION_READ_SCOPE} <= set(plain.scopes)
        # What every session holds, and the message grant: nothing else.
        assert set(credential.scopes) - set(plain.scopes) == {FORGE_SESSION_MESSAGE_SCOPE}
        stored = await forge.sessions.get(session.id)
        assert stored.workload_config["forge_mcp"]["grants"] == ["message"]
        assert stored.workload_config["launch_spec"] == "voiceRunner"

    async def test_the_grant_survives_a_restart_without_a_request_body(self) -> None:
        forge = build_forge_app(voice_runner_grants=[ForgeMcpGrant.MESSAGE])
        session = await forge.session()
        await forge.start(session, workload_config=dict(S1_WORKLOAD_CONFIG))
        await forge.set_status(session.id, SessionStatus.STOPPED)
        credential = await forge.start(await forge.sessions.get(session.id))
        assert FORGE_SESSION_MESSAGE_SCOPE in credential.scopes

    async def test_other_sessions_get_no_message_grant(self) -> None:
        forge = build_forge_app(voice_runner_grants=[ForgeMcpGrant.MESSAGE])
        session = await forge.session()
        credential = await forge.start(session, workload_config={"reasoningEffort": "high"})
        assert FORGE_SESSION_MESSAGE_SCOPE not in credential.scopes

    async def test_an_unknown_launch_spec_fails_the_start(self) -> None:
        forge = build_forge_app(voice_runner_grants=[ForgeMcpGrant.MESSAGE])
        session = await forge.session()
        with pytest.raises(ValueError, match="unknown workload_config.launch_spec"):
            await forge.session_service.start_session(
                session.id, workload_config={"launch_spec": "fastRunner"}
            )


class TestCreateRequest:
    def test_an_unknown_launch_spec_is_refused_before_a_session_exists(self) -> None:
        forge = build_forge_app(voice_runner_grants=[ForgeMcpGrant.MESSAGE])
        response = forge.client.post(
            f"{PREFIX}/sessions",
            json={"name": "runner", "workload_config": {"launch_spec": "fastRunner"}},
        )
        assert response.status_code == 422, response.text
        assert "unknown workload_config.launch_spec" in response.json()["detail"]
        assert forge.sessions._sessions == {}

    def test_the_s1_create_body_starts_a_voice_runner(self) -> None:
        forge = build_forge_app(voice_runner_grants=[ForgeMcpGrant.MESSAGE])
        response = forge.client.post(
            f"{PREFIX}/sessions",
            json={
                "name": "lexi-voice-runner-g1",
                "model": "claude-opus-5-5",
                "system_prompt": "runner prompt",
                "initial_prompt": "warm up",
                "workload_config": dict(S1_WORKLOAD_CONFIG),
            },
        )
        assert response.status_code in (200, 201), response.text
        stored = next(iter(forge.sessions._sessions.values()))
        assert stored.workload_config["launch_spec"] == "voiceRunner"
        assert stored.workload_config["forge_mcp"]["grants"] == ["message"]


# ---- LEX-3002 review round 1 ------------------------------------------------


class TestReviewRound1:
    def test_voice_runner_is_refused_on_a_backend_that_drops_its_restrictions(self) -> None:
        """H2: a pod manager that does not carry claudeStream would launch a full-tool agent."""
        forge = build_forge_app(
            voice_runner_grants=[ForgeMcpGrant.MESSAGE], pod_manager=MockPodManager()
        )
        response = forge.client.post(
            f"{PREFIX}/sessions",
            json={"name": "runner", "workload_config": dict(S1_WORKLOAD_CONFIG)},
        )
        assert response.status_code == 422, response.text
        assert "needs the local process runtime" in response.json()["detail"]
        assert forge.sessions._sessions == {}

    async def test_a_stored_voice_runner_does_not_start_on_such_a_backend(self) -> None:
        """H2: a restart on a backend that cannot carry it fails before the launch."""
        forge = build_forge_app(
            voice_runner_grants=[ForgeMcpGrant.MESSAGE], pod_manager=MockPodManager()
        )
        session = await forge.session()
        with pytest.raises(InvalidLaunchSpecError, match="needs the local process runtime"):
            await forge.session_service.start_session(
                session.id, workload_config=dict(S1_WORKLOAD_CONFIG)
            )
        assert forge.pod_manager.start_calls == []

    def test_only_the_local_process_manager_carries_the_stream_spec(self) -> None:
        assert LocalProcessPodManager.carries_claude_stream.fget(None) is True
        assert MockPodManager().carries_claude_stream is False

    def test_voice_runner_as_the_registry_launch_spec_is_refused(self) -> None:
        """L1: the top-level launch_spec would start an ordinary full-tool session."""
        forge = build_forge_app(voice_runner_grants=[ForgeMcpGrant.MESSAGE])
        response = forge.client.post(
            f"{PREFIX}/sessions", json={"name": "runner", "launch_spec": "voiceRunner"}
        )
        assert response.status_code == 422, response.text
        assert "workload_config.launch_spec" in response.json()["detail"]
        assert forge.sessions._sessions == {}

    @pytest.mark.parametrize(
        "launch_spec",
        [
            {"name": "voiceRunner", "allowed_mcp_tools": ["mcp__x__*", ""]},
            {"name": "voiceRunner", "mcp_config_file": "/etc/passwd"},
            {"name": "voiceRunner", "mcp_config_file": "../other/lexi-runner.mcp.json"},
            {"name": "voiceRunner", "mcp_config_file": "~/lexi-runner.mcp.json"},
        ],
    )
    def test_bad_overrides_are_refused_before_a_session_exists(self, launch_spec) -> None:
        """L2: overrides are checked at create (and the config file stays in the workspace)."""
        forge = build_forge_app(voice_runner_grants=[ForgeMcpGrant.MESSAGE])
        response = forge.client.post(
            f"{PREFIX}/sessions",
            json={"name": "runner", "workload_config": {"launch_spec": launch_spec}},
        )
        assert response.status_code == 422, response.text
        assert forge.sessions._sessions == {}

    def test_a_session_caller_without_message_cannot_create_a_runner(self) -> None:
        """L2: the create-time grant check counts the voiceRunner's message grant."""
        forge = build_forge_app(voice_runner_grants=[ForgeMcpGrant.MESSAGE])
        caller = Principal(
            user_id="owner-1",
            email="",
            tenant_id="tenant-1",
            roles=[],
            token_use=FORGE_SESSION_TOKEN_USE,
            scopes=(FORGE_NOTIFY_SCOPE, FORGE_SESSION_READ_SCOPE),
        )
        with pytest.raises(ForgeMcpGrantEscalationError):
            forge.session_service.check_forge_mcp_grants(
                caller, (), launch_spec=None, workload_config=dict(S1_WORKLOAD_CONFIG)
            )
        forge.session_service.check_forge_mcp_grants(
            caller, (), launch_spec=None, workload_config={"reasoningEffort": "high"}
        )

    def test_the_config_file_default_must_stay_in_the_workspace(self) -> None:
        with pytest.raises(ValueError, match="inside the session workspace"):
            VoiceRunnerLaunchConfig(mcp_config_file="/srv/lexi-runner.mcp.json")

    async def test_yaml_kwargs_configure_the_contributor(self) -> None:
        """M7: session_contributors kwargs arrive as plain mappings."""
        settings = Settings(
            session_contributors=[
                SessionContributorConfig(
                    adapter="volundr.adapters.outbound.contributors.voice_runner."
                    "VoiceRunnerContributor",
                    kwargs={
                        "voice_runner": {
                            "fallback_model": "claude-haiku-5-5",
                            "reasoning_effort": "low",
                        }
                    },
                )
            ]
        )
        (contributor,) = [c for c in _create_contributors(settings) if c.name == "voice_runner"]
        contribution = await contributor.contribute(
            _session(), SessionContext(workload_config={"launch_spec": "voiceRunner"})
        )
        assert contribution.values["broker"]["claudeStream"]["fallback_model"] == (
            "claude-haiku-5-5"
        )
        assert contribution.values["session"] == {"reasoningEffort": "low"}


# ---- LEX-3002 review round 2 ------------------------------------------------


class TestStartAndResumeRefusals:
    """M3: /start and /resume answer a launch-spec refusal with 422 and its message."""

    def test_start_of_a_stored_runner_on_a_backend_that_drops_it_is_a_422(self) -> None:
        forge = build_forge_app(
            voice_runner_grants=[ForgeMcpGrant.MESSAGE], pod_manager=MockPodManager()
        )
        session = asyncio.run(forge.session(workload_config=dict(S1_WORKLOAD_CONFIG)))
        response = forge.client.post(f"{PREFIX}/sessions/{session.id}/start")
        assert response.status_code == 422, response.text
        assert "needs the local process runtime" in response.json()["detail"]
        assert forge.pod_manager.start_calls == []

    def test_resume_with_voice_runner_as_the_registry_launch_spec_is_a_422(self) -> None:
        forge = build_forge_app(voice_runner_grants=[ForgeMcpGrant.MESSAGE])
        session = asyncio.run(forge.session())
        response = forge.client.post(
            f"{PREFIX}/sessions/{session.id}/resume", json={"launch_spec": "voiceRunner"}
        )
        assert response.status_code == 422, response.text
        assert "workload_config.launch_spec" in response.json()["detail"]
        assert forge.pod_manager.start_calls == []
