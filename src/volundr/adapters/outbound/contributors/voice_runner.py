"""voiceRunner launch spec contributor (LEX-3002).

Turns ``workload_config.launch_spec = "voiceRunner"`` into broker values: the
PersistentSubprocess transport and its ``claude_stream`` settings (read-only
MCP mode, or full tools when Forge's ``voice_runner.full_tools`` is on;
allowlist, MCP config file, setting sources, fallback model, message echo),
plus the effort when the request gives none. It runs after the session
definition, so its transport replaces the definition's. Sessions that name no
launch spec get nothing from it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from volundr.config import VoiceRunnerLaunchConfig
from volundr.domain.models import Session
from volundr.domain.ports import SessionContext, SessionContribution, SessionContributor
from volundr.domain.voice_runner import VoiceRunnerSpec, resolve_voice_runner


def voice_runner_defaults(config: VoiceRunnerLaunchConfig) -> VoiceRunnerSpec:
    """The spec Forge's ``voice_runner`` config describes."""
    return VoiceRunnerSpec(
        transport_adapter=config.transport_adapter,
        allowed_mcp_tools=tuple(config.allowed_mcp_tools),
        mcp_config_file=config.mcp_config_file,
        setting_sources=config.setting_sources,
        fallback_model=config.fallback_model,
        replay_user_messages=config.replay_user_messages,
        reasoning_effort=config.reasoning_effort,
        forge_mcp_grants=tuple(grant.value for grant in config.forge_mcp_grants),
        full_tools=config.full_tools,
        builtin_tools=tuple(config.builtin_tools),
    )


class VoiceRunnerContributor(SessionContributor):
    """Applies the voiceRunner launch spec a session's workload config names."""

    def __init__(
        self,
        *,
        voice_runner: VoiceRunnerLaunchConfig | Mapping[str, Any] | None = None,
        **_extra: object,
    ) -> None:
        # ``session_contributors`` kwargs arrive as plain YAML mappings; the
        # auto-wired contributor gets Forge's parsed config.
        if voice_runner is None:
            config = VoiceRunnerLaunchConfig()
        elif isinstance(voice_runner, VoiceRunnerLaunchConfig):
            config = voice_runner
        else:
            config = VoiceRunnerLaunchConfig.model_validate(dict(voice_runner))
        self._defaults = voice_runner_defaults(config)

    @property
    def name(self) -> str:
        return "voice_runner"

    async def contribute(
        self,
        session: Session,
        context: SessionContext,
    ) -> SessionContribution:
        spec = resolve_voice_runner(context.workload_config, self._defaults)
        if spec is None:
            return SessionContribution()
        values: dict[str, Any] = {"broker": spec.broker_values()}
        if not context.workload_config.get("reasoningEffort"):
            values["session"] = {"reasoningEffort": spec.reasoning_effort}
        return SessionContribution(values=values)
