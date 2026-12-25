"""Launch-spec contributor — merges a launch spec's runtime config into values.

Replaces TemplateContributor. Resolves the session's launch spec (by name, from
the system provider) and applies its runtime config; a launch that names no spec
gets the default one, and a name this Forge does not define is refused. The merge
semantics are identical to the former template/profile contributor.
"""

import logging
from typing import Any

from credentials.ports import MCPServerProvider
from volundr.domain.models import LaunchSpec, Session
from volundr.domain.ports import (
    LaunchSpecProvider,
    SessionContext,
    SessionContribution,
    SessionContributor,
)
from volundr.domain.services.launch_spec import require_system_spec
from volundr.domain.services.session_mcp_servers import (
    catalogue_entries,
    catalogue_servers,
    refuse_own_programs,
    with_session_headers,
)

logger = logging.getLogger(__name__)


class LaunchSpecContributor(SessionContributor):
    """Merges a launch spec's runtime config into Helm values."""

    def __init__(
        self,
        *,
        launch_spec_provider: LaunchSpecProvider | None = None,
        mcp_server_provider: MCPServerProvider | None = None,
        **_extra: object,
    ):
        self._provider = launch_spec_provider
        self._mcp_server_provider = mcp_server_provider

    @property
    def name(self) -> str:
        return "launch_spec"

    async def contribute(
        self,
        session: Session,
        context: SessionContext,
    ) -> SessionContribution:
        values: dict[str, Any] = {}
        spec = self._resolve(context.launch_spec)
        if spec is None:
            return SessionContribution(values=values)
        self._apply(values, spec, session)
        return SessionContribution(values=values)

    def _resolve(self, name: str | None) -> LaunchSpec | None:
        """The named spec; the Forge's default only for a launch that names none."""
        if name:
            spec = require_system_spec(self._provider, name)
            logger.info("Using launch spec: %s", name)
            return spec
        if self._provider is None:
            return None
        default = self._provider.get_default("session")
        if default is not None:
            logger.info("Using default launch spec: %s", default.name)
        return default

    def _mcp_server(self, server: dict[str, Any], session: Session) -> dict[str, Any]:
        """A launch spec's server; one that gives only a name is the catalogue's."""
        refuse_own_programs([server])
        if server.get("command") or server.get("url"):
            return server
        name = str(server.get("name") or "")
        [catalogued] = catalogue_servers([name], self._mcp_server_provider)
        if catalogued.host_tags:
            raise ValueError(
                f"MCP server {name!r} runs only on hosts tagged {list(catalogued.host_tags)}, "
                "which a launch spec cannot place a session on; ask for it with mcp_servers "
                "on create"
            )
        entry = catalogue_entries([name], self._mcp_server_provider)[0]
        if "credential_file" in entry:
            raise ValueError(
                f"MCP server {entry['name']!r} sends its session owner's stored credential, "
                "which a launch spec cannot attach; ask for it with mcp_servers on create"
            )
        return with_session_headers(entry, session)

    def _apply(self, values: dict, source: LaunchSpec, session: Session) -> None:
        """Merge runtime config from a launch spec into values.

        A K8s-native resource config (``requests``/``limits``) passes through as
        ``resources``. The user-facing form (``cpu``/``memory``/``gpu``) is what
        the launch wizard reads from a spec and sends with the launch, where
        ResourceContributor translates it; copying it here put ``cpu`` and
        ``memory`` straight into the container's ``resources``, fields
        Kubernetes ignores with a warning on every session pod.
        """
        if _is_k8s_native_resources(source.resource_config):
            values["resources"] = source.resource_config
        if source.env_vars:
            # `env` is not a key the skuld chart renders — only `envVars`, as a
            # list of {name, value}. Emitting the raw mapping here meant a
            # launch spec's env silently never reached the pod.
            values["envVars"] = [
                {"name": str(name), "value": str(value)} for name, value in source.env_vars.items()
            ]
        if source.env_secret_refs:
            values["envSecretRefs"] = source.env_secret_refs
        if source.mcp_servers:
            values["mcpServers"] = [
                self._mcp_server(server, session) for server in source.mcp_servers
            ]
        if source.system_prompt:
            values.setdefault("session", {})["systemPrompt"] = source.system_prompt
        if source.workload_config:
            for key, value in source.workload_config.items():
                values.setdefault(key, value)


_K8S_RESOURCE_KEYS = frozenset({"requests", "limits"})


def _is_k8s_native_resources(resource_config: dict) -> bool:
    return bool(resource_config) and set(resource_config) <= _K8S_RESOURCE_KEYS
