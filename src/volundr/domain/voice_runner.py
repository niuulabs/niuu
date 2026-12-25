"""The ``voiceRunner`` launch spec (LEX-3002, design LEX-3000 §1.3).

A session created with ``workload_config.launch_spec = "voiceRunner"`` runs Claude
on the PersistentSubprocess (stream-json) transport with only the servers of the
spec's MCP config file plus Forge's own MCP, and of their tools only the allowlist.
By default it is read-only: no built-in tools. With Forge's
``voice_runner.full_tools`` on (LEX-3029) it also has the built-in tools named in
``voice_runner.builtin_tools`` (Bash, Read, Edit, …) and no others; everything
else stays the same. Only Forge config chooses built-ins: a request's
``allowed_mcp_tools`` takes ``mcp__`` rules only. A broker older than LEX-3029
would start an ordinary session from the full-tools values, so the code rolls out
before the flag is turned on. Its Forge MCP credential
carries the spec's grants (``message``), so the runner's ``send_message`` is
recorded with the runner session as the sender.

The key lives in ``workload_config`` because that is what a session keeps across
restarts: every start of the session launches it the same way.

Request shape (``launch_spec`` is the name, or an object with the name and the
two per-session overrides)::

    "workload_config": {"launch_spec": "voiceRunner", "reasoningEffort": "medium"}
    "workload_config": {"launch_spec": {"name": "voiceRunner",
                                        "allowed_mcp_tools": ["mcp__lexi_runner__*"],
                                        "mcp_config_file": "lexi-runner.mcp.json"}}

Every other value comes from Forge's ``voice_runner`` config.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import Any

LAUNCH_SPEC_KEY = "launch_spec"
VOICE_RUNNER = "voiceRunner"
KNOWN_LAUNCH_SPECS = frozenset({VOICE_RUNNER})
_OVERRIDES = frozenset({"allowed_mcp_tools", "mcp_config_file"})


class InvalidLaunchSpecError(ValueError):
    """``workload_config.launch_spec`` names a launch shape Forge cannot give."""


@dataclass(frozen=True)
class VoiceRunnerSpec:
    """What a voiceRunner session launches with."""

    transport_adapter: str
    allowed_mcp_tools: tuple[str, ...]
    mcp_config_file: str
    setting_sources: str
    fallback_model: str
    replay_user_messages: bool
    reasoning_effort: str
    forge_mcp_grants: tuple[str, ...]
    full_tools: bool = False
    builtin_tools: tuple[str, ...] = ()

    def broker_values(self) -> dict[str, Any]:
        """The broker values (Helm-shaped) that select and configure the transport."""
        stream: dict[str, Any] = {"read_only_mcp_only": not self.full_tools}
        if self.full_tools:
            stream["full_tools"] = True
            stream["allowed_builtin_tools"] = list(self.builtin_tools)
        stream.update(
            {
                "allowed_mcp_tools": list(self.allowed_mcp_tools),
                "mcp_config_file": self.mcp_config_file,
                "setting_sources": self.setting_sources,
                "fallback_model": self.fallback_model,
                "replay_user_messages": self.replay_user_messages,
            }
        )
        return {"transportAdapter": self.transport_adapter, "claudeStream": stream}


def requested_launch_spec(workload_config: Mapping[str, Any] | None) -> tuple[str, dict]:
    """The launch spec a ``workload_config`` names, and its overrides.

    ``("", {})`` when it names none. An unknown name or override raises
    ``ValueError``: a request that asks for a launch shape Forge cannot give
    must fail, not start a different session.
    """
    raw = (workload_config or {}).get(LAUNCH_SPEC_KEY)
    if raw is None or raw == "":
        return "", {}
    if isinstance(raw, str):
        name, overrides = raw.strip(), {}
    elif isinstance(raw, Mapping):
        name = str(raw.get("name") or "").strip()
        overrides = {key: value for key, value in raw.items() if key != "name"}
    else:
        raise InvalidLaunchSpecError(
            "workload_config.launch_spec must be a name or an object with a name"
        )
    if name not in KNOWN_LAUNCH_SPECS:
        known = ", ".join(sorted(KNOWN_LAUNCH_SPECS))
        raise InvalidLaunchSpecError(
            f"unknown workload_config.launch_spec {name!r}; known: {known}"
        )
    unknown = set(overrides) - _OVERRIDES
    if unknown:
        raise InvalidLaunchSpecError(
            f"workload_config.launch_spec {name!r} does not take {', '.join(sorted(unknown))}; "
            f"it takes {', '.join(sorted(_OVERRIDES))}"
        )
    tools = overrides.get("allowed_mcp_tools")
    if tools is not None:
        overrides["allowed_mcp_tools"] = allowed_mcp_tool_rules(tools)
    config_file = overrides.get("mcp_config_file")
    if config_file is not None:
        overrides["mcp_config_file"] = workspace_mcp_config_file(config_file)
    return name, overrides


MCP_TOOL_PREFIX = "mcp__"
# Claude splits --allowedTools at ',' or whitespace outside parentheses: an MCP
# rule is one token, a built-in rule has no space outside its '(...)' (LEX-3029
# r2 N1). Skuld checks the same (skuld.transports.tool_rules).
_MCP_RULE = re.compile(r"mcp__[A-Za-z0-9_.*-]+")
# '--tools default' is every built-in (r2 N3).
_TOOLS_KEYWORD = "default"


def _splits_on_the_cli(rule: str) -> bool:
    if "," in rule:
        return True
    depth = 0
    for char in rule:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char.isspace() and depth <= 0:
            return True
    return False


def _tool_rules(tools: object, what: str) -> list[str]:
    """A nonempty list of ``--allowedTools`` rules, stripped, each one rule to the CLI.

    The rules are joined with ``,`` on Claude's command line, which also splits
    at whitespace outside parentheses, so a comma, or such a space, inside one
    would split it into rules nobody configured.
    """
    if (
        isinstance(tools, str)
        or not isinstance(tools, list)
        or not tools
        or not all(isinstance(rule, str) and rule.strip() for rule in tools)
    ):
        raise InvalidLaunchSpecError(f"{what} must be a nonempty list of tool rules")
    rules = [rule.strip() for rule in tools]
    split = [rule for rule in rules if _splits_on_the_cli(rule)]
    if split:
        raise InvalidLaunchSpecError(
            f"{what} rules cannot contain ',' or whitespace outside '(...)': {split}"
        )
    return rules


def allowed_mcp_tool_rules(tools: object) -> list[str]:
    """A nonempty list of MCP ``--allowedTools`` rules (each ``mcp__…``); raises otherwise.

    Only MCP rules: with ``voice_runner.full_tools`` on, a built-in name here
    would reach ``--allowedTools`` and widen the built-ins Forge config chose
    (LEX-3029 r1 H1).
    """
    rules = _tool_rules(tools, "launch_spec.allowed_mcp_tools")
    not_mcp = [rule for rule in rules if not _MCP_RULE.fullmatch(rule)]
    if not_mcp:
        raise InvalidLaunchSpecError(
            f"launch_spec.allowed_mcp_tools takes only MCP tool rules ({MCP_TOOL_PREFIX} then "
            "letters, digits, '_', '.', '*' or '-'); "
            f"not {not_mcp}. Built-in tools come from Forge's voice_runner.builtin_tools"
        )
    return rules


def builtin_tool_rules(tools: object) -> list[str]:
    """``voice_runner.builtin_tools``: built-in rules only (no ``mcp__``, no
    ``default``); raises otherwise."""
    rules = _tool_rules(tools, "voice_runner.builtin_tools")
    keyword = [r for r in rules if r.split("(", 1)[0].strip().lower() == _TOOLS_KEYWORD]
    if keyword:
        raise InvalidLaunchSpecError(
            f"voice_runner.builtin_tools cannot name {keyword}: Claude reads '--tools default' "
            "as every built-in; list the tools"
        )
    mcp = [rule for rule in rules if rule.startswith(MCP_TOOL_PREFIX)]
    if mcp:
        raise InvalidLaunchSpecError(
            f"voice_runner.builtin_tools takes only built-in tools; move {mcp} to "
            "voice_runner.allowed_mcp_tools"
        )
    return rules


def workspace_mcp_config_file(path: object) -> str:
    """A path inside the session workspace (relative, no ``..``); raises otherwise.

    The runner's MCP servers come from the workspace it was given, never from
    another file on the host.
    """
    if not isinstance(path, str) or not path.strip():
        raise InvalidLaunchSpecError("launch_spec.mcp_config_file must be a nonempty path")
    cleaned = path.strip()
    parts = PurePosixPath(cleaned).parts
    if cleaned.startswith(("/", "~", "\\")) or ".." in parts or "\\" in cleaned:
        raise InvalidLaunchSpecError(
            f"launch_spec.mcp_config_file {cleaned!r} must be a path inside the session "
            "workspace (relative, without '..')"
        )
    return cleaned


def refuse_registry_voice_runner(launch_spec: str | None) -> None:
    """Refuse ``voiceRunner`` as the top-level ``launch_spec`` (the provider registry's).

    That field names a registry spec; a voiceRunner asked for there would start an
    ordinary full-tool session with only a "launch spec not found" warning.
    """
    if (launch_spec or "").strip() == VOICE_RUNNER:
        raise InvalidLaunchSpecError(
            "launch_spec 'voiceRunner' is not a launch-spec registry entry: ask for it with "
            "workload_config.launch_spec = 'voiceRunner'"
        )


def resolve_voice_runner(
    workload_config: Mapping[str, Any] | None, defaults: VoiceRunnerSpec
) -> VoiceRunnerSpec | None:
    """The voiceRunner spec this ``workload_config`` asks for, or ``None``."""
    name, overrides = requested_launch_spec(workload_config)
    if name != VOICE_RUNNER:
        return None
    spec = defaults
    tools = overrides.get("allowed_mcp_tools")
    if tools is not None:
        spec = replace(spec, allowed_mcp_tools=tuple(tools))
    config_file = overrides.get("mcp_config_file")
    if config_file is not None:
        spec = replace(spec, mcp_config_file=config_file)
    return spec


def launch_spec_grant_names(
    workload_config: Mapping[str, Any] | None, voice_runner_grants: tuple[str, ...]
) -> tuple[str, ...]:
    """The Forge MCP grants the requested launch spec carries (validates the request)."""
    name, _ = requested_launch_spec(workload_config)
    if name == VOICE_RUNNER:
        return voice_runner_grants
    return ()
