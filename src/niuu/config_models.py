"""Configuration contracts shared across Niuu services."""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field, model_validator

from niuu.domain.guild_membership import GuildInstance, GuildMembership


class DatabaseConfig(BaseModel):
    """PostgreSQL database configuration shared by hosted services."""

    host: str = Field(default="localhost")
    port: int = Field(default=5432)
    user: str = Field(default="volundr")
    password: str = Field(default="volundr")
    name: str = Field(default="volundr")
    min_pool_size: int = Field(default=5)
    max_pool_size: int = Field(default=20)

    @property
    def database(self) -> str:
        """Alias for name to maintain compatibility."""
        return self.name

    @property
    def dsn(self) -> str:
        """Return PostgreSQL connection string."""
        return f"postgresql://{self.user}:{self.password}@{self.host}:{self.port}/{self.name}"


class SessionDefinitionConfig(BaseModel):
    """Configuration for a single session definition (e.g. skuldClaude, skuldCodex).

    Session definitions describe available AI backend configurations.
    Each definition has a unique key, display metadata, and a ``defaults``
    dict that gets merged into Helm values when a session is created with
    this definition.
    """

    enabled: bool = True
    display_name: str = ""
    description: str = ""
    labels: list[str] = Field(default_factory=list)
    default_model: str = ""
    compatible_providers: list[str] = Field(
        default_factory=list,
        description=(
            "Model providers this runtime accepts (e.g. ['anthropic'], "
            "['openai']). An empty list means the runtime is provider-neutral "
            "and accepts any model."
        ),
    )
    defaults: dict[str, Any] = Field(default_factory=dict)


def default_session_definitions() -> dict[str, SessionDefinitionConfig]:
    """Built-in session definitions so the wizard works without Helm config.

    These carry only broker-level config (cliType, transportAdapter).
    Helm values merge on top when running in Kubernetes.
    """
    return {
        "skuldClaude": SessionDefinitionConfig(
            enabled=True,
            display_name="Claude Code",
            description=(
                "Claude Code in the full session workspace: chat, terminal, diffs, "
                "files and MCP tools. The usual choice for Claude."
            ),
            labels=["session", "claude"],
            default_model="claude-opus-5-5",
            compatible_providers=["anthropic", "local"],
            defaults={
                "broker": {
                    "cliType": "claude",
                    "transport": "sdk",
                    "transportAdapter": "skuld.transports.sdk.SDKTransport",
                    "agentTeams": False,
                },
            },
        ),
        "skuldClaudeInteractive": SessionDefinitionConfig(
            enabled=True,
            display_name="Claude Code Interactive",
            description=(
                "Claude Code as the plain interactive terminal you know from your own "
                "machine: slash commands, permission prompts and agent teams. Pick this "
                "when you want the CLI itself rather than the chat workspace."
            ),
            labels=["session", "claude", "interactive"],
            default_model="claude-opus-5-5",
            compatible_providers=["anthropic", "local"],
            defaults={
                "broker": {
                    "cliType": "claude",
                    "transport": "tmux-interactive",
                    "transportAdapter": (
                        "skuld.transports.tmux_interactive.TmuxInteractiveTransport"
                    ),
                    "skipPermissions": True,
                    "agentTeams": True,
                },
            },
        ),
        "skuldCodex": SessionDefinitionConfig(
            enabled=True,
            display_name="OpenAI Codex",
            description=(
                "OpenAI's Codex coding agent with streaming chat and tools. "
                "The usual choice for OpenAI."
            ),
            labels=["session", "codex"],
            # Astra is the default Codex model (Damien, 2026-09-05). It was empty, which
            # left the choice entirely to whatever the caller happened to pass — the app
            # always sends one, but a REST/tool launch that omitted it got no model at
            # all.
            default_model="gpt-6-astra",
            compatible_providers=["openai", "local"],
            defaults={
                "broker": {
                    "cliType": "codex-ws",
                    "transportAdapter": "skuld.transports.codex_ws.CodexWebSocketTransport",
                    "agentTeams": False,
                },
            },
        ),
        "skuldCodexExec": SessionDefinitionConfig(
            enabled=True,
            display_name="OpenAI Codex (Batch)",
            description=(
                "OpenAI Codex set up for unattended runs. Ting workflows use this one; "
                "for hands-on work pick OpenAI Codex."
            ),
            labels=["session", "codex", "batch"],
            default_model="gpt-6-astra",
            compatible_providers=["openai"],
            defaults={
                "broker": {
                    "cliType": "codex-ws",
                    "transportAdapter": "skuld.transports.codex_ws.CodexWebSocketTransport",
                    "agentTeams": False,
                },
            },
        ),
        "skuldGrok": SessionDefinitionConfig(
            enabled=True,
            display_name="xAI Grok Build",
            description="xAI's Grok Build coding agent, signed in with your Grok account.",
            labels=["session", "grok"],
            default_model="grok-4.7",
            compatible_providers=["xai"],
            defaults={
                "broker": {
                    "cliType": "grok",
                    "transportAdapter": "skuld.transports.grok.GrokACPTransport",
                    "agentTeams": False,
                },
            },
        ),
        "skuldGrokBuild": SessionDefinitionConfig(
            enabled=True,
            display_name="Grok Build (SDK)",
            description=(
                "Grok Build's agent through its SDK, on the account of the API key you "
                "choose: Grok, Composer, Gemini (Neon), Claude and the rest of that "
                "account's models."
            ),
            labels=["session", "grok-build"],
            default_model="grok-build/grok-4.7",
            compatible_providers=["grok-build"],
            defaults={
                "broker": {
                    "cliType": "grok-build",
                    "transportAdapter": "skuld.transports.grok_build.GrokBuildSDKTransport",
                    "agentTeams": False,
                },
            },
        ),
        "skuldGemini": SessionDefinitionConfig(
            enabled=True,
            display_name="Google Gemini",
            description=(
                "Google's Antigravity coding agent running Gemini, signed in with your "
                "Google AI Pro or Ultra account."
            ),
            labels=["session", "gemini"],
            default_model="gemini-4-neon",
            compatible_providers=["google"],
            defaults={
                "broker": {
                    "cliType": "antigravity",
                    "transportAdapter": ("skuld.transports.antigravity.AntigravityACPTransport"),
                    "agentTeams": False,
                },
            },
        ),
        "skuldGeminiTmux": SessionDefinitionConfig(
            enabled=True,
            display_name="Google Antigravity (terminal)",
            description=(
                "Google's Antigravity CLI in a terminal Forge drives, on the sign-in of a "
                "host that runs it (agy.home). On a personal login only people may message it."
            ),
            labels=["session", "gemini", "interactive"],
            default_model="gemini-4-neon",
            compatible_providers=["google"],
            defaults={
                "broker": {
                    "cliType": "agy",
                    "transportAdapter": "skuld.transports.tmux_agy.TmuxAgyTransport",
                    # YOLO by default: agy's --dangerously-skip-permissions.
                    # Anything agy still asks goes to Forge's permission card.
                    "skipPermissions": True,
                    "agentTeams": False,
                },
            },
        ),
        "skuldMuse": SessionDefinitionConfig(
            enabled=True,
            display_name="Meta Muse Code",
            description=(
                "Meta's coding agent with streaming chat, tools and resumable sessions. "
                "Steer its work while it runs."
            ),
            labels=["session", "muse"],
            # Muse Spark 1.3 shipped 2026-09-02 and is what `muse` serves by default in
            # Muse Code 1.0.2; the id is exactly what the Meta Model API accepts.
            default_model="muse-spark-1.3",
            compatible_providers=["meta"],
            defaults={
                "broker": {
                    "cliType": "muse",
                    "transportAdapter": "skuld.transports.muse.MuseMSPTransport",
                    "agentTeams": False,
                },
            },
        ),
        "skuldPi": SessionDefinitionConfig(
            enabled=True,
            display_name="PI",
            description="PI coding agent with streaming chat, tools and resumable sessions",
            labels=["session", "pi"],
            default_model="openai-codex/gpt-6-astra",
            compatible_providers=[],
            defaults={
                "broker": {
                    "cliType": "pi",
                    "transportAdapter": "skuld.transports.pi.PiRpcTransport",
                    "agentTeams": False,
                },
            },
        ),
        "skuldOpenCode": SessionDefinitionConfig(
            enabled=True,
            display_name="OpenCode",
            description=(
                "OpenCode, an open-source coding agent that works with any connected "
                "provider or a local model."
            ),
            labels=["session", "opencode"],
            default_model="",
            compatible_providers=[],
            defaults={
                "broker": {
                    "cliType": "opencode",
                    "transportAdapter": "skuld.transports.opencode.OpenCodeHttpTransport",
                    "agentTeams": False,
                },
            },
        ),
        "skuldDeepSeekHarness": SessionDefinitionConfig(
            enabled=True,
            display_name="DeepSeek Harness",
            description="DeepSeek's Harness coding agent (dsh) with streaming chat and tools.",
            labels=["session", "dsh"],
            default_model="deepseek-v4-flash",
            compatible_providers=["deepseek"],
            defaults={
                "broker": {
                    "cliType": "dsh",
                    "transportAdapter": "skuld.transports.dsh.DshJsonRpcTransport",
                    "agentTeams": False,
                },
            },
        ),
        "skuldClaudeRemote": SessionDefinitionConfig(
            enabled=True,
            display_name="Claude Remote Control",
            description=(
                "Claude Code driven from the Claude app or claude.ai/code: the session "
                "runs here, you steer it from there."
            ),
            labels=["session", "claude", "remote-control"],
            default_model="",
            compatible_providers=["anthropic"],
            defaults={
                "broker": {
                    "cliType": "claude",
                    "transportAdapter": "skuld.transports.remote_control.RemoteControlTransport",
                    "agentTeams": False,
                },
            },
        ),
    }


class WorkloadIdentityVerifierConfig(BaseModel):
    """Adapter config for validating workload identity proofs."""

    name: str = Field(
        default="kubernetes",
        description="Stable verifier name referenced by workload identity mappings.",
    )
    adapter: str = Field(
        default="niuu.adapters.workload_identity.jwt.JwtWorkloadIdentityVerifier",
        description="Fully-qualified class path for the verifier adapter.",
    )
    kwargs: dict[str, Any] = Field(default_factory=dict)
    secret_kwargs_env: dict[str, str] = Field(default_factory=dict)


class WorkloadIdentityMappingConfig(BaseModel):
    """Maps a validated workload proof to an application principal."""

    name: str = Field(default="", description="Human-readable workload identity name.")
    verifier: str = Field(
        default="kubernetes",
        description="Verifier name that must accept the presented proof.",
    )
    subject: str = Field(default="", description="Exact subject claim to match.")
    subject_prefix: str = Field(
        default="",
        description=(
            "Subject claim prefix to match for dynamic workload identities. It must end on a "
            "separator (: - / . _ @) so it names whole segments; an exact subject outranks "
            "any prefix, and a longer prefix outranks a shorter one."
        ),
    )
    issuer: str = Field(
        default="",
        description="Exact issuer claim to match. Required: a mapping without one admits no one.",
    )
    claims: dict[str, Any] = Field(
        default_factory=dict,
        description="Additional exact-match claim selectors. Dot notation is supported.",
    )
    owner_id: str = Field(
        default="",
        description=(
            "Fixed user id used as the exchanged token subject and session owner. "
            "Unused when owner_from is set."
        ),
    )
    owner_from: str = Field(
        default="",
        description=(
            "Where the owner comes from. Empty: owner_id. 'delegation': "
            "the caller is admitted only while an active workload delegation names its "
            "verifier and subject, and its token speaks for that record's owner and tenant "
            "with the workload as actor (owner_id and tenant_id are unused)."
        ),
    )
    tenant_id: str = Field(default="default", description="Tenant/org id for isolation.")
    email: str = Field(default="", description="Optional owner/workload email claim.")
    roles: list[str] = Field(
        default_factory=lambda: ["volundr:developer"],
        description="Roles embedded in the exchanged token.",
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Non-secret audit metadata embedded as workload_* claims.",
    )
    privileged_scopes: list[str] = Field(
        default_factory=list,
        description=(
            "Scopes that widen authority beyond this mapping's owner, which only this "
            "workload may request: forge:notifications:deliver lets the Forge push gateway "
            "read every owner's and every org's notifications. Needs an exact subject."
        ),
    )

    @model_validator(mode="after")
    def _validate_privileged_scopes(self) -> WorkloadIdentityMappingConfig:
        from niuu.domain.services.token_scope import NOTIFICATION_DELIVERY_SCOPES

        unknown = sorted(set(self.privileged_scopes) - NOTIFICATION_DELIVERY_SCOPES)
        if unknown:
            raise ValueError(
                f"Workload identity mapping {self.name!r} privileged_scopes {unknown} are not "
                f"privileged scopes (known: {sorted(NOTIFICATION_DELIVERY_SCOPES)})"
            )
        if self.privileged_scopes and (not self.subject.strip() or self.subject_prefix.strip()):
            raise ValueError(
                f"Workload identity mapping {self.name!r} grants privileged_scopes, so it must "
                "name one exact subject (no subject_prefix): a prefix would grant them to "
                "every workload it matches"
            )
        if self.privileged_scopes and self.owner_from.strip():
            raise ValueError(
                f"Workload identity mapping {self.name!r} grants privileged_scopes, which a "
                "delegated (owner_from) identity cannot carry"
            )
        return self


class WorkloadIdentityConfig(BaseModel):
    """Short-lived workload token exchange configuration."""

    enabled: bool = Field(default=False)
    issuer: str = Field(
        default="",
        description="Issuer used for exchanged workload JWTs and Envoy validation.",
    )
    audiences: list[str] = Field(
        default_factory=lambda: ["volundr-api"],
        description="Audiences accepted by Envoy for exchanged workload JWTs.",
    )
    token_ttl_seconds: int = Field(default=900, ge=60, le=3600)
    key_id: str = Field(default="niuu-workload")
    signing_key_pem: str = Field(
        default="",
        description="PEM encoded RSA private key. Prefer signing_key_env for deployments.",
    )
    signing_key_env: str = Field(
        default="NIUU_WORKLOAD_IDENTITY_SIGNING_KEY",
        description="Environment variable containing a PEM encoded RSA private key.",
    )
    verifiers: list[WorkloadIdentityVerifierConfig] = Field(default_factory=list)
    mappings: list[WorkloadIdentityMappingConfig] = Field(default_factory=list)


class GuildPeeringConfig(BaseModel):
    """Requests between the Forges of one Guild on behalf of their sessions
    (``guild.peering:``; ``docs/operator/forge-peering.md``).

    Turning it on changes how Forges authenticate each other: a Forge signs requests for
    the sessions it holds, and the others accept them for the tenants the Guild registry
    lists in that Forge's ``config.peer_tenants``.
    """

    enabled: bool = Field(
        default=False,
        description="Serve (Guild, Forge) and send (Forge) signed cross-Forge requests.",
    )
    signature_max_age_seconds: float = Field(
        default=30.0,
        gt=0,
        description="How far a signed request's timestamp may differ from the receiver's "
        "clock. Older requests are refused (401), which bounds replay.",
    )
    request_timeout_seconds: float = Field(
        default=60.0,
        gt=0,
        description="How long one request between Forges and their Guild may take; past "
        "it the caller gets an error naming the host that did not answer.",
    )
    discovery_timeout_seconds: float = Field(
        default=10.0,
        gt=0,
        description="How long a Guild-wide listing or a search for a session waits for each "
        "other Forge before naming it as unavailable. Keep it below "
        "forge_mcp.http.request_timeout_seconds, or one silent Forge fails the whole tool "
        "call.",
    )


class GuildMembershipConfig(BaseModel):
    """The Guild this host belongs to (``guild:`` in the host's config).

    On a host joined with ``niuu join`` the CLI writes this section from the join
    response (it shares the file with the CLI's own ``guild.node_id``, which this
    model ignores). A cluster that its Guild registers from configuration
    (``niuu.instances`` on the Guild) sets it through its chart instead. On the
    Guild itself, ``url`` is the Guild's own public origin.

    An empty ``url`` means the host belongs to no Guild.
    """

    url: str = Field(
        default="",
        description="Public origin of the Guild this host belongs to; empty when it has none.",
    )
    instance_id: str = Field(
        default="",
        description="This host's Forge instance id in that Guild's registry.",
    )
    instance_name: str = Field(default="", description="That instance's display name.")
    instance_slug: str = Field(default="", description="That instance's slug.")
    projects_url: str = Field(
        default="",
        description="Origin where the Guild's owner reads their projects, which clients "
        "learn from GET /api/v1/forge/guild; empty when there is none.",
    )
    peering: GuildPeeringConfig = Field(default_factory=GuildPeeringConfig)

    @model_validator(mode="after")
    def _validate_membership(self) -> GuildMembershipConfig:
        self.url = self.url.strip().rstrip("/")
        self.instance_id = self.instance_id.strip()
        self.instance_name = self.instance_name.strip()
        self.instance_slug = self.instance_slug.strip()
        self.projects_url = self.projects_url.strip().rstrip("/")
        if self.projects_url and not re.match(r"^https?://[^/\s]+$", self.projects_url):
            raise ValueError(
                f"guild.projects_url {self.projects_url!r} must be an http(s) origin without a path"
            )
        if self.projects_url and not self.url:
            raise ValueError("guild.projects_url is served with the Guild, so set guild.url")
        if self.url and not re.match(r"^https?://[^/\s]+(/\S*)?$", self.url):
            raise ValueError(f"guild.url {self.url!r} must be an http(s) URL")
        instance = (self.instance_id, self.instance_name, self.instance_slug)
        if any(instance) and not all(instance):
            raise ValueError(
                "guild.instance_id, guild.instance_name and guild.instance_slug are set "
                "together or not at all (copy them from the Guild's instance registry, "
                "GET /api/v1/niuu/targets/volundr)"
            )
        if any(instance) and not self.url:
            raise ValueError("guild.instance_* names an instance in a Guild, so set guild.url")
        if self.peering.enabled and not self.url:
            raise ValueError("guild.peering.enabled needs guild.url: peering goes through it")
        return self

    def membership(self) -> GuildMembership | None:
        """The configured membership, or ``None`` when this host belongs to no Guild."""
        if not self.url:
            return None
        instance = (
            GuildInstance(id=self.instance_id, name=self.instance_name, slug=self.instance_slug)
            if self.instance_id
            else None
        )
        return GuildMembership(
            guild_url=self.url, instance=instance, projects_url=self.projects_url
        )


class SessionPreviewConfig(BaseModel):
    """Live preview: one origin per port a Forge session listens on.

    A preview is served at ``<port>--<session-id>.<domain>`` (``niuu.preview_proxy``).
    The domain needs a wildcard DNS record and certificate, and sign-in on it
    (an OIDC gateway policy); mini mode uses ``localhost``, which browsers resolve
    to loopback for every subdomain with no DNS at all.
    """

    enabled: bool = Field(
        default=False,
        description="Serve live previews of session ports on the preview domain.",
    )
    domain: str = Field(
        default="",
        description=(
            "Preview domain: <port>--<session-id>.<domain> opens that session's port. "
            "Required when enabled."
        ),
    )
    upstream_connect_timeout_seconds: float = Field(
        default=10.0,
        gt=0,
        allow_inf_nan=False,
        description=(
            "Seconds to wait for the session's Skuld to accept a connection. Only "
            "connecting is bounded: an app's own response or WebSocket may stream "
            "for as long as the browser keeps it open."
        ),
    )
    credential_ttl_seconds: int = Field(
        default=60,
        ge=10,
        le=900,
        description=(
            "Lifetime of the router credential minted for each forwarded request. "
            "Skuld checks it when the request (or WebSocket) arrives, so it only "
            "needs to outlive one hop."
        ),
    )
    credential_audience: str = Field(
        default="volundr-api",
        description=(
            "Audience of the router credential; one the session's Skuld (and its "
            "pod's Envoy workload provider) accepts."
        ),
    )

    @model_validator(mode="after")
    def _domain_when_enabled(self) -> SessionPreviewConfig:
        self.domain = self.domain.strip().strip(".").lower()
        if self.enabled and not self.domain:
            raise ValueError(
                "session_preview.enabled is true but session_preview.domain is empty: set "
                "the preview domain (e.g. preview.example.com), or disable live preview"
            )
        return self
