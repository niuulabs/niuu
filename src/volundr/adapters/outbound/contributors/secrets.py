"""Secret injection contributors — wraps SecretInjectionPort and SecretRepository."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from credentials.ports import MCPServerProvider
from niuu.domain.oauth_credentials import OAUTH_ENGINE, mcp_token_env, mcp_token_path
from volundr.adapters.outbound.openshell_binaries import CLAUDE_CODE_BINARIES, CODEX_BINARIES
from volundr.domain.models import (
    CredentialMapping,
    IntegrationConnection,
    IntegrationType,
    MountType,
    Session,
    StoredCredential,
)
from volundr.domain.ports import (
    CredentialStorePort,
    SecretInjectionPort,
    SecretRepository,
    SessionContext,
    SessionContribution,
    SessionContributor,
)
from volundr.domain.services.session_mcp_servers import (
    catalogue_servers,
    requested_mcp_servers,
    token_file,
)
from volundr.domain.services.user_integration import git_token_path

if TYPE_CHECKING:
    from volundr.domain.services.integration_registry import IntegrationRegistry
    from volundr.domain.services.mount_strategies import SecretMountStrategyRegistry

logger = logging.getLogger(__name__)

_MIMIR_SECRET_VOLUME_PATH = "/run/secrets/mimir"
_OPENSHELL_VALUES_KEY = "openshell"
_OPENSHELL_CREDENTIAL_MAPPINGS_KEY = "credentialMappings"


def _mcp_endpoint_path(url_path: str) -> str:
    """OpenShell path selector for an MCP server URL: its path and everything below.

    Two MCP servers can share a host (``mcp.linear.app/mcp`` and
    ``mcp.linear.app/mcp/readonly``). A host-only endpoint gives their dynamic
    token grants identical selectors, which OpenShell rejects as ambiguous; the
    path subtree keeps each credential on its own server's requests.
    """
    path = url_path.rstrip("/")
    return f"{path}/**" if path else ""


def _secret_file_name(value: str) -> str:
    normalized = "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "-" for ch in value)
    normalized = normalized.strip(".-_")
    return normalized or "credential"


def _connection_label(conn: IntegrationConnection) -> str:
    """How an operator recognises a connection in Settings → Integrations."""
    name = conn.config.get("name") if isinstance(conn.config, dict) else None
    return f"'{name or conn.slug}' ({conn.id})"


def _integration_auth_ref(slug: str) -> str:
    return f"integration:{slug}"


def _mapping_payload(mapping: CredentialMapping) -> dict[str, object]:
    return {
        "credentialName": mapping.credential_name,
        "envMappings": dict(mapping.env_mappings),
        "fileMappings": dict(mapping.file_mappings),
        **({"provider": mapping.provider} if mapping.provider else {}),
    }


def _openshell_credential_values(mappings: list[CredentialMapping]) -> dict[str, object]:
    return {
        _OPENSHELL_VALUES_KEY: {
            _OPENSHELL_CREDENTIAL_MAPPINGS_KEY: [_mapping_payload(mapping) for mapping in mappings],
        },
    }


def _codex_auth_values(
    context: SessionContext,
    registry: IntegrationRegistry | None,
) -> dict[str, object]:
    if registry is None:
        return {}
    for connection in context.integration_connections:
        definition = registry.get_definition(connection.slug)
        enrollment = definition.credential_enrollment if definition is not None else None
        if enrollment is None or enrollment.method != "codex_device":
            continue
        return {
            "broker": {
                "codexAuth": {
                    "kwargs": {
                        "credential_name": connection.credential_name,
                        "credential_field": enrollment.credential_field,
                    }
                }
            }
        }
    return {}


def _render_sources(mappings: list[CredentialMapping]) -> dict[tuple[str, str], tuple[str, str]]:
    """Where each env var and file the mappings render comes from: (credential, field)."""
    sources: dict[tuple[str, str], tuple[str, str]] = {}
    for mapping in mappings:
        for env_var, field in mapping.env_mappings.items():
            sources[("env var", env_var)] = (mapping.credential_name, field)
        for path, field in mapping.file_mappings.items():
            sources[("file", path)] = (mapping.credential_name, field)
    return sources


def _claim_render_targets(
    sources: dict[tuple[str, str], tuple[str, str]],
    mapping: CredentialMapping,
    member_id: str,
    unit_id: object,
) -> None:
    """Record what ``mapping`` renders; an env var or file already rendered from elsewhere raises.

    A unit's pod renders into one directory every member reads, so a name two members want
    from different credentials has no right answer.
    """
    wanted = {
        **{("env var", name): field for name, field in mapping.env_mappings.items()},
        **{("file", path): field for path, field in mapping.file_mappings.items()},
    }
    for target, field in wanted.items():
        source = (mapping.credential_name, field)
        taken = sources.setdefault(target, source)
        if taken != source:
            kind, name = target
            raise ValueError(
                f"Member {member_id} of unit {unit_id} wants {kind} {name!r} from "
                f"{source[0]!r} ({source[1]!r}), but the unit already renders it from "
                f"{taken[0]!r} ({taken[1]!r}): a unit's pod renders its credentials once for "
                "all its members, so attach the same integrations to every member of the run"
            )


class SecretInjectionContributor(SessionContributor):
    """Returns PodSpecAdditions for secret injection (agent injector, hostPath, etc.).

    Orchestrates:
    1. Building credential mappings from integration definitions and mount strategies
    2. Ensuring injection config exists for the user's credentials
    3. Returning pod spec additions (annotations, volumes, mounts) from the adapter
    """

    def __init__(
        self,
        *,
        secret_injection: SecretInjectionPort | None = None,
        integration_registry: IntegrationRegistry | None = None,
        credential_store: CredentialStorePort | None = None,
        mount_strategies: SecretMountStrategyRegistry | None = None,
        mcp_server_provider: MCPServerProvider | None = None,
        **_extra: object,
    ):
        self._secret_injection = secret_injection
        self._mcp_server_provider = mcp_server_provider
        self._registry = integration_registry
        self._credential_store = credential_store
        self._mount_strategies = mount_strategies

    @property
    def name(self) -> str:
        return "secret_injection"

    async def _build_mappings(
        self,
        context: SessionContext,
        owner_id: str,
    ) -> list[CredentialMapping]:
        """Build credential mappings from integration connections + direct credentials."""
        mappings: list[CredentialMapping] = []
        # OpenShell MCP endpoint (host, port, path) -> the connection that owns it.
        mcp_endpoint_owners: dict[tuple[str, int, str], str] = {}

        # Integration connections — mapping comes from IntegrationDefinition
        for conn in context.integration_connections:
            if conn.owner_id != owner_id:
                raise ValueError("Integration does not belong to the session owner")
            env_mappings: dict[str, str] = {}
            file_mappings: dict[str, str] = {}
            provider = None

            if self._registry:
                defn = self._registry.get_definition(conn.slug)
                if defn is not None:
                    env_mappings.update(defn.env_from_credentials)
                    spec = self._registry.mcp_spec(conn)
                    if spec:
                        env_mappings.update(spec.env_from_credentials)
                        if spec.token_field:
                            if context.runtime_backend == "openshell":
                                if spec.auth_prefix not in {"Bearer ", ""}:
                                    raise ValueError(
                                        "OpenShell MCP supports bearer or raw header authentication"
                                    )
                                endpoint = urlsplit(spec.url)
                                selector = (
                                    str(endpoint.hostname or "").lower(),
                                    endpoint.port or 443,
                                    _mcp_endpoint_path(endpoint.path),
                                )
                                owner = _connection_label(conn)
                                if selector in mcp_endpoint_owners:
                                    raise ValueError(
                                        f"Integrations {mcp_endpoint_owners[selector]} and "
                                        f"{owner} both serve the MCP server {spec.url}; a "
                                        "session can carry only one credential for it. "
                                        "Disable one of them in Settings → Integrations."
                                    )
                                mcp_endpoint_owners[selector] = owner
                                provider = {
                                    "authStyle": "bearer" if spec.auth_prefix else "header",
                                    "headerName": spec.auth_header,
                                    "endpoints": [
                                        {
                                            "host": endpoint.hostname,
                                            "port": endpoint.port or 443,
                                            "path": selector[2],
                                            "protocol": "rest",
                                            "enforcement": "enforce",
                                            "access": "full",
                                        }
                                    ],
                                    # The harness that calls the MCP server runs its
                                    # native binary, which OpenShell matches.
                                    "binaries": list(
                                        dict.fromkeys(
                                            [
                                                *CLAUDE_CODE_BINARIES,
                                                *CODEX_BINARIES,
                                                "/opt/venv/bin/python3",
                                                "/opt/niuu/bin/python",
                                            ]
                                        )
                                    ),
                                }
                                mappings.append(
                                    CredentialMapping(
                                        credential_name=conn.credential_name,
                                        env_mappings={mcp_token_env(conn.id): spec.token_field},
                                        provider=provider,
                                    )
                                )
                            else:
                                file_mappings[mcp_token_path(conn.id)] = spec.token_field
                    file_mappings.update(defn.file_mounts)
                    auth_ref = _integration_auth_ref(conn.slug)
                    if auth_ref in self._mimir_auth_refs(context):
                        file_mappings[
                            f"{_MIMIR_SECRET_VOLUME_PATH}/{_secret_file_name(auth_ref)}/token"
                        ] = "token"

            if (
                conn.integration_type == IntegrationType.SOURCE_CONTROL
                and context.runtime_backend != "openshell"
            ):
                file_mappings[git_token_path(conn.id)] = "token"

            # A connection with no credential (a model server, say) has nothing to
            # inject. One that declares targets but names none is refused below.
            names_credential = provider is None and bool(conn.credential_name)
            if env_mappings or file_mappings or names_credential:
                mappings.append(
                    CredentialMapping(
                        credential_name=conn.credential_name,
                        env_mappings=env_mappings,
                        file_mappings=file_mappings,
                    )
                )

        # Direct credential names — mapping comes from SecretMountStrategy
        refs = self._mimir_auth_refs(context)
        integration_refs = {
            _integration_auth_ref(conn.slug) for conn in context.integration_connections
        }
        missing_integrations = {
            ref for ref in refs if ref.startswith("integration:")
        } - integration_refs
        if missing_integrations:
            raise ValueError(
                f"Memory well requires attached integration(s): {sorted(missing_integrations)}"
            )
        names = dict.fromkeys([*context.credential_names, *sorted(refs - integration_refs)])
        for cred_name in names:
            # This reference uses the projected session identity, not a stored secret.
            if cred_name == "workload:mimir":
                continue
            if cred_name in refs:
                if self._credential_store is None:
                    raise ValueError(
                        "Memory well credentials require a configured credential store"
                    )
                stored = await self._credential_store.get("user", owner_id, cred_name)
                if stored is None or "token" not in stored.keys:
                    raise ValueError(f"Memory well credential {cred_name!r} requires a token field")
            mapping = await self._resolve_credential_mapping(owner_id, cred_name)
            if cred_name in self._mimir_auth_refs(context):
                mapping.file_mappings[
                    f"{_MIMIR_SECRET_VOLUME_PATH}/{_secret_file_name(cred_name)}/token"
                ] = "token"
            mappings.append(mapping)

        await self._add_tool_tokens(mappings, context, owner_id)
        return mappings

    async def _add_tool_tokens(
        self,
        mappings: list[CredentialMapping],
        context: SessionContext,
        owner_id: str,
    ) -> None:
        """Render the token of every catalogue MCP server the session asks for that has one."""
        requested = requested_mcp_servers(context.workload_config)
        for server in catalogue_servers(requested, self._mcp_server_provider):
            if not server.credential:
                continue
            remedy = (
                f"MCP server {server.name!r} needs your credential {server.credential!r} with "
                f"its token in the field {server.credential_key!r}. Store it under Settings → "
                "Credentials, or start the session without this server"
            )
            if self._credential_store is None:
                raise ValueError(f"{remedy} (this Forge has no credential store)")
            stored = await self._credential_store.get("user", owner_id, server.credential)
            if stored is None or server.credential_key not in stored.keys:
                raise ValueError(remedy)
            if stored.metadata.get("renewal_owner") == OAUTH_ENGINE:
                raise ValueError(
                    f"{remedy} (the stored one is a renewed OAuth grant, not a plain token)"
                )
            target = {token_file(server): server.credential_key}
            attached = next((m for m in mappings if m.credential_name == stored.name), None)
            if attached is not None:
                attached.file_mappings.update(target)
                continue
            mappings.append(CredentialMapping(credential_name=stored.name, file_mappings=target))

    def _mimir_auth_refs(self, context: SessionContext) -> set[str]:
        mimir = context.workload_config.get("mimir")
        if not isinstance(mimir, dict):
            return set()

        refs: set[str] = set()
        for raw_ref in list(mimir.get("registry_refs") or []):
            if not isinstance(raw_ref, dict):
                continue
            auth_ref = str(raw_ref.get("auth_ref") or raw_ref.get("authRef") or "").strip()
            if auth_ref:
                refs.add(auth_ref)
        return refs

    async def _resolve_credential_mapping(
        self,
        owner_id: str,
        cred_name: str,
    ) -> CredentialMapping:
        """Resolve a direct credential name into a CredentialMapping using mount strategies.

        Fetches credential metadata (type + keys) from the store, then uses the
        mount strategy for that type to determine env_mappings vs file_mappings.
        Falls back to an empty mapping if the store or strategies are unavailable.
        """
        if not self._credential_store or not self._mount_strategies:
            return CredentialMapping(credential_name=cred_name)

        stored = await self._credential_store.get("user", owner_id, cred_name)
        if stored is None:
            logger.warning(
                "Credential %r not found for user %s — skipping mapping",
                cred_name,
                owner_id,
            )
            return CredentialMapping(credential_name=cred_name)

        return self._mapping_from_stored(stored)

    def _mapping_from_stored(self, stored: StoredCredential) -> CredentialMapping:
        """Build a CredentialMapping from StoredCredential metadata + mount strategy."""
        strategy = self._mount_strategies.get(stored.secret_type)
        mount_spec = strategy.default_mount_spec(
            secret_path=f"/users/{stored.owner_id}/{stored.name}",
            secret_data={k: "" for k in stored.keys},
        )

        env_mappings: dict[str, str] = {}
        file_mappings: dict[str, str] = {}

        if mount_spec.mount_type == MountType.ENV_FILE:
            # Credential name becomes the env var; key is the field to extract.
            # Single key: FOO=<value of api_key>
            # Multiple keys: FOO_API_KEY=..., FOO_ORG_ID=...
            cred_upper = stored.name.upper().replace("-", "_")
            if len(stored.keys) == 1:
                env_mappings[cred_upper] = stored.keys[0]
            else:
                for key in stored.keys:
                    env_mappings[f"{cred_upper}_{key.upper()}"] = key
        elif mount_spec.mount_type in (MountType.FILE, MountType.TEMPLATE):
            # Each key becomes a file at the strategy's destination
            dest = mount_spec.destination.rstrip("/")
            if len(stored.keys) == 1:
                # Single key → mount directly at destination
                file_mappings[dest] = stored.keys[0]
            else:
                # Multiple keys → mount each as a file under destination dir
                for key in stored.keys:
                    file_mappings[f"{dest}/{key}"] = key

        return CredentialMapping(
            credential_name=stored.name,
            env_mappings=env_mappings,
            file_mappings=file_mappings,
        )

    def _unit_shares_injection(self, context: SessionContext) -> bool:
        """Whether a unit's pod carries one injection that covers its root and its members.

        True for an injector that works on the pod (``injects_per_pod``), and on a VM for an
        injector that runs as guest agents: the unit is one machine (or slot) whose layout is
        the root's, and every member's container mounts the root's rendered secrets, so the
        root's agent renders what the members need too.
        """
        if self._secret_injection is None:
            return False
        if context.runtime_backend == "vm" and self._secret_injection.supports_guest_agents:
            return True
        return self._secret_injection.injects_per_pod

    async def _with_unit_members(
        self,
        root: Session,
        context: SessionContext,
        mappings: list[CredentialMapping],
    ) -> list[CredentialMapping]:
        """``mappings`` of a unit root plus what its hosted members need rendered.

        A member is a container of the root's pod, so the pod's one injection (the root's
        role, ServiceAccount and agent config) has to cover them. Every member has the root's
        owner and tenant, so one role reading the union of their credentials grants nothing
        any of them lacked. A credential two members both need is rendered once; two
        members asking for the same env var or file from different credential fields is an
        error, because the unit shares one rendered directory.
        """
        if not context.unit_members or not self._unit_shares_injection(context):
            return mappings
        merged = list(mappings)
        sources = _render_sources(mappings)
        for member in context.unit_members:
            if member.owner_id != root.owner_id or member.tenant_id != root.tenant_id:
                raise ValueError(
                    f"Member {member.session_id} of unit {root.id} belongs to another owner or "
                    "tenant than its unit; a unit's members share its owner"
                )
            member_context = replace(
                context,
                credential_names=member.credential_names,
                integration_ids=member.integration_ids,
                integration_connections=member.integration_connections,
                workload_config=member.workload_config,
                unit_members=(),
            )
            _, member_mappings = await self._prepare(root, member_context)
            for mapping in member_mappings:
                if mapping in merged:
                    continue
                _claim_render_targets(sources, mapping, member.session_id, root.id)
                merged.append(mapping)
        return merged

    async def contribute(
        self,
        session: Session,
        context: SessionContext,
    ) -> SessionContribution:
        if not session.owner_id:
            return SessionContribution()

        values, mappings = await self._prepare(session, context)
        if session.hosted_by is not None and self._unit_shares_injection(context):
            # A member is a container of its unit root's pod: the pod's injection is the
            # root's, which renders what the members need (see ``_with_unit_members``).
            # Its own ServiceAccount, role or annotations would be pod-level parts it
            # cannot add. Its values and the checks above are still its own.
            return SessionContribution(values=values)
        mappings = await self._with_unit_members(session, context, mappings)
        if not mappings:
            return SessionContribution(values=values)

        if not self._secret_injection:
            raise ValueError("Attached credentials require configured secret injection")

        await self._secret_injection.ensure_secret_provider_class(
            session.owner_id,
            mappings,
            session_id=str(session.id),
            tenant_id=session.tenant_id,
        )

        if context.runtime_backend == "vm" and self._secret_injection.supports_guest_agents:
            # A VM has no injector to mutate the pod: the adapter describes its agent as
            # explicit init/sidecar containers the VM runtime runs on the guest.
            pod_spec = await self._secret_injection.guest_agent_pod_spec_additions(
                session.owner_id,
                str(session.id),
                mappings,
            )
            return SessionContribution(values=values, pod_spec=pod_spec)

        # Get pod spec additions (annotations, volumes, mounts)
        pod_spec = await self._secret_injection.pod_spec_additions(
            session.owner_id,
            str(session.id),
        )

        return SessionContribution(values=values, pod_spec=pod_spec)

    async def _prepare(
        self,
        session: Session,
        context: SessionContext,
    ) -> tuple[dict, list[CredentialMapping]]:
        """The values a session's credentials add, and the mappings to render for them.

        Validates every credential the session attaches. The mappings are empty when
        nothing is rendered into the session's pod (none attached, or OpenShell, which
        carries them as provider values).
        """
        mappings = await self._build_mappings(context, session.owner_id)
        if not mappings:
            return {}, []

        codex_values = _codex_auth_values(context, self._registry)
        brokered_name = (
            codex_values.get("broker", {})
            .get("codexAuth", {})
            .get("kwargs", {})
            .get("credential_name")
        )
        if self._credential_store:
            checked = []
            for mapping in mappings:
                stored = await self._credential_store.get(
                    "user", session.owner_id, mapping.credential_name
                )
                for connection in context.integration_connections:
                    if (
                        connection.slug != "mcp"
                        or connection.credential_name != mapping.credential_name
                    ):
                        continue
                    if (
                        stored is None
                        or stored.metadata.get("mcp_url") != connection.config.get("mcp_url")
                        or stored.metadata.get("tenant_id") != session.tenant_id
                    ):
                        raise ValueError("MCP credential is not bound to this server and tenant")
                    expiry = stored.metadata.get("auth_expires_at")
                    if expiry and datetime.fromisoformat(str(expiry)) <= datetime.now(UTC):
                        raise ValueError("MCP authorization has expired; reconnect the server")
                if stored and stored.metadata.get("renewal_owner") == OAUTH_ENGINE:
                    if stored.metadata.get("tenant_id") != session.tenant_id:
                        raise ValueError("OAuth credential does not belong to the session tenant")
                    if (
                        not (
                            mapping.credential_name == brokered_name
                            and not mapping.env_mappings
                            and not mapping.file_mappings
                        )
                        and context.runtime_backend != "openshell"
                        and (
                            not self._secret_injection
                            or not self._secret_injection.supports_managed_oauth
                        )
                    ):
                        raise ValueError(
                            "Managed OAuth credentials require continuous OpenBao injection"
                        )
                    # Reading the engine endpoint refreshes if needed and prevents
                    # launch with an unusable grant. Never put this value in specs.
                    await self._credential_store.get_value(
                        "user", session.owner_id, mapping.credential_name
                    )
                    if context.runtime_backend == "openshell":
                        if mapping.file_mappings:
                            raise ValueError(
                                "Managed OpenShell OAuth credentials require a dynamic provider, "
                                "not static files"
                            )
                        checked.append(mapping)
                        continue
                    # Stdio environment credentials are snapshots. Do not claim
                    # live renewal for a server that cannot reload them.
                    token_documents = []
                    for connection in context.integration_connections:
                        if (
                            connection.credential_name != mapping.credential_name
                            or not self._registry
                        ):
                            continue
                        spec = self._registry.mcp_spec(connection)
                        if spec and spec.transport == "stdio" and mapping.env_mappings:
                            raise ValueError(
                                "Renewable MCP credentials require HTTP token_field "
                                "or a file-aware server"
                            )
                        if spec and spec.token_field:
                            token_documents.append(mcp_token_path(connection.id))
                    mapping = replace(
                        mapping,
                        oauth_tenant_id=session.tenant_id,
                        oauth_token_field=stored.metadata["oauth_token_field"],
                        oauth_token_documents=tuple(token_documents),
                    )
                checked.append(mapping)
            mappings = checked

        values = _openshell_credential_values(mappings)
        if codex_values:
            values.update(codex_values)
        if context.runtime_backend == "openshell":
            return values, []

        # Brokered providers such as Codex fetch access tokens through Skuld's
        # existing authenticated client; there is nothing to mount in the guest.
        mappings = [
            mapping
            for mapping in mappings
            if mapping.credential_name != brokered_name
            or mapping.env_mappings
            or mapping.file_mappings
        ]
        return values, mappings

    async def cleanup(
        self,
        session: Session,
        context: SessionContext,
    ) -> None:
        if self._secret_injection is None:
            return
        if session.hosted_by is not None and self._unit_shares_injection(context):
            # The injection of a member's pod is its unit root's, removed with the root.
            return
        await self._secret_injection.cleanup_session(str(session.id))


class SecretsContributor(SessionContributor):
    """Creates ephemeral session secrets via SecretRepository."""

    def __init__(
        self,
        *,
        secret_repo: SecretRepository | None = None,
        **_extra: object,
    ):
        self._secret_repo = secret_repo

    @property
    def name(self) -> str:
        return "secrets"

    async def contribute(
        self,
        session: Session,
        context: SessionContext,
    ) -> SessionContribution:
        return SessionContribution()

    async def cleanup(
        self,
        session: Session,
        context: SessionContext,
    ) -> None:
        if self._secret_repo is None:
            return
        await self._secret_repo.delete_session_secrets(str(session.id))
