"""Shared configuration models for git providers.

These classes are used by both the niuu plugin (to create its own git
provider registry) and by Volundr (which embeds them in its Settings).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator
from pydantic_settings import (
    BaseSettings,
    NoDecode,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)

from niuu.config_models import SessionPreviewConfig
from niuu.domain.models import InstanceKind, InstanceVisibility


@dataclass(frozen=True)
class GitHubInstance:
    """Configuration for a single GitHub instance."""

    name: str
    base_url: str
    token: str | None = None
    orgs: tuple[str, ...] = ()


@dataclass(frozen=True)
class GitLabInstance:
    """Configuration for a single GitLab instance."""

    name: str
    base_url: str
    token: str | None = None
    orgs: tuple[str, ...] = ()


class GitHubConfig(BaseModel):
    """GitHub provider configuration."""

    enabled: bool = Field(default=False)
    token: str | None = Field(default=None)
    base_url: str = Field(default="https://api.github.com")
    instances: list[dict[str, Any]] = Field(default_factory=list)

    def get_instances(self) -> list[GitHubInstance]:
        """Get all configured GitHub instances.

        Token resolution order per instance:
        1. Explicit ``token`` field in the instance dict
        2. Environment variable named by ``token_env`` (set by Helm from per-instance secrets)
        3. Top-level ``self.token`` (from ``GIT__GITHUB__TOKEN`` env var)
        """
        result: list[GitHubInstance] = []

        for item in self.instances:
            if not isinstance(item, dict):
                continue
            name = item.get("name", "")
            base_url = item.get("base_url", "")
            if not name or not base_url:
                continue
            token = item.get("token")
            if not token:
                token_env = item.get("token_env")
                if token_env:
                    token = os.environ.get(token_env)
            if not token:
                token = self.token
            orgs = tuple(item.get("orgs", []))
            result.append(GitHubInstance(name, base_url, token, orgs))

        if not result and (self.enabled or self.token):
            result.append(GitHubInstance("GitHub", self.base_url, self.token))

        return result


class GitLabConfig(BaseModel):
    """GitLab provider configuration."""

    enabled: bool = Field(default=False)
    token: str | None = Field(default=None)
    base_url: str = Field(default="https://gitlab.com")
    instances: list[dict[str, Any]] = Field(default_factory=list)

    def get_instances(self) -> list[GitLabInstance]:
        """Get all configured GitLab instances.

        Token resolution order per instance:
        1. Explicit ``token`` field in the instance dict
        2. Environment variable named by ``token_env`` (set by Helm from per-instance secrets)
        3. Top-level ``self.token`` (from ``GIT__GITLAB__TOKEN`` env var)
        """
        result: list[GitLabInstance] = []

        for item in self.instances:
            if not isinstance(item, dict):
                continue
            name = item.get("name", "")
            base_url = item.get("base_url", "")
            if not name or not base_url:
                continue
            token = item.get("token")
            if not token:
                token_env = item.get("token_env")
                if token_env:
                    token = os.environ.get(token_env)
            if not token:
                token = self.token
            orgs = tuple(item.get("orgs", []))
            result.append(GitLabInstance(name, base_url, token, orgs))

        if not result and (self.enabled or self.token):
            result.append(GitLabInstance("GitLab", self.base_url, self.token))

        return result


DEFAULT_BUNDLE_FETCH_TIMEOUT_SECONDS = 30.0

# The OIDC issuer of GitHub Actions' workflow identity tokens, and the workflow
# files whose jobs sign this repository's image attestations. A job in a
# reusable workflow signs as the reusable workflow's own file, whichever
# workflow called it, so `reusable-container-build.yaml` covers every caller;
# `dev.yaml` signs the dev manifests it publishes itself. Keep these in step
# with .github/workflows and .github/actions/attest-container-image.
GITHUB_ACTIONS_OIDC_ISSUER = "https://token.actions.githubusercontent.com"
DEFAULT_PROVENANCE_WORKFLOW_PATHS = (
    ".github/workflows/reusable-container-build.yaml",
    ".github/workflows/dev.yaml",
)


def _default_provenance_verifier_kwargs() -> dict[str, Any]:
    return {
        "issuer": GITHUB_ACTIONS_OIDC_ISSUER,
        "workflow_paths": list(DEFAULT_PROVENANCE_WORKFLOW_PATHS),
    }


class ProvenanceConfig(BaseModel):
    """Verification of image build provenance (``volundr_git verify_image_provenance``).

    The platform fetches a repository's attestations from its Git host and
    verifies them itself, so residents never need network access to GitHub's
    attestation storage. Verification is real cryptography against the
    Sigstore public-good trust root; ``enabled: false`` is the operator's
    decision to go without it (the endpoint then answers 503), never a
    degraded mode.
    """

    enabled: bool = Field(
        default=True,
        description=(
            "Verify image provenance. True requires the `provenance` extra "
            "(sigstore) in the image; a verifier that cannot be built is fatal."
        ),
    )
    adapter: str = Field(
        default="niuu.adapters.outbound.sigstore_provenance.SigstoreProvenanceVerifier",
        description="Fully-qualified ProvenanceVerifier class; `kwargs` are its constructor args.",
    )
    kwargs: dict[str, Any] = Field(
        default_factory=_default_provenance_verifier_kwargs,
        description=(
            "Verifier constructor kwargs. The Sigstore verifier takes `issuer` (OIDC issuer), "
            "`workflow_paths` (workflow files in the repository allowed to sign, matched against "
            "the certificate's job workflow ref) and optional `trusted_root_file` (a Sigstore "
            "trusted root JSON for air-gapped clusters; empty uses the public-good root over TUF). "
            "Setting `kwargs` replaces the defaults: restate `issuer` and `workflow_paths`."
        ),
    )
    bundle_fetch_timeout_seconds: float = Field(
        default=DEFAULT_BUNDLE_FETCH_TIMEOUT_SECONDS,
        gt=0,
        description=(
            "Timeout for downloading an attestation bundle from the Git host's storage. "
            "A bundle that does not arrive in time fails the request with a 502; "
            "raise this if the storage host is slow from your cluster."
        ),
    )


class GitConfig(BaseModel):
    """Git provider configuration (shared across niuu services)."""

    github: GitHubConfig = Field(default_factory=GitHubConfig)
    gitlab: GitLabConfig = Field(default_factory=GitLabConfig)
    provenance: ProvenanceConfig = Field(default_factory=ProvenanceConfig)


class HttpAuthAdapterConfig(BaseModel):
    """Dynamic adapter config for outbound HTTP auth/header providers."""

    adapter: str = Field(
        default="niuu.adapters.outbound.http_auth.NoAuthHeaderAdapter",
    )
    kwargs: dict[str, Any] = Field(default_factory=dict)
    secret_kwargs_env: dict[str, str] = Field(default_factory=dict)


class DynamicAdapterConfig(BaseModel):
    """Dynamic adapter config for discovery and other pluggable services."""

    adapter: str = Field(default="")
    kwargs: dict[str, Any] = Field(default_factory=dict)
    secret_kwargs_env: dict[str, str] = Field(default_factory=dict)


class InstanceSeedConfig(BaseModel):
    """Config-seeded runtime instance registration."""

    id: str | None = Field(default=None)
    kind: InstanceKind = Field(default=InstanceKind.VOLUNDR)
    slug: str = Field(default="")
    name: str = Field(default="")
    base_url: str = Field(default="")
    visibility: InstanceVisibility = Field(default=InstanceVisibility.SYSTEM)
    owner_id: str | None = Field(default=None)
    tenant_id: str | None = Field(default=None)
    enabled: bool = Field(default=True)
    is_default: bool = Field(default=False)
    config: dict[str, Any] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)


class InstanceCatalogEntryConfig(BaseModel):
    """Config-driven runtime kind metadata for Guild registration UX."""

    kind: InstanceKind = Field(default=InstanceKind.VOLUNDR)
    label: str = Field(default="")
    rune: str = Field(default="")
    summary: str = Field(default="")
    detail: str = Field(default="")
    registerable: bool = Field(default=True)
    filterable: bool = Field(default=True)


def _default_instance_catalog() -> list[InstanceCatalogEntryConfig]:
    return [
        InstanceCatalogEntryConfig(
            kind=InstanceKind.VOLUNDR,
            label="Volundr",
            rune="ᚲ",
            summary="session forge",
            detail="spawns remote dev pods",
        ),
        InstanceCatalogEntryConfig(
            kind=InstanceKind.MIMIR,
            label="Mimir",
            rune="ᛗ",
            summary="knowledge index",
            detail="chronicles, embeddings, graph",
        ),
        InstanceCatalogEntryConfig(
            kind=InstanceKind.BIFROST,
            label="Bifrost",
            rune="ᚨ",
            summary="LLM gateway",
            detail="routes inference",
        ),
        InstanceCatalogEntryConfig(
            kind=InstanceKind.TING,
            label="Ting",
            rune="✦",
            summary="saga coordinator",
            detail="dispatch ravens",
        ),
        InstanceCatalogEntryConfig(
            kind=InstanceKind.OBSERVATORY,
            label="Observatory",
            rune="◉",
            summary="topology surface",
            detail="discovers and streams platform state",
        ),
    ]


class InstanceProbeConfig(BaseModel):
    """Dynamic adapter config for the instance-reachability prober.

    Follows ``.claude/rules/dynamic-adapters.md``: ``adapter`` names a
    fully-qualified ``InstanceProbePort`` implementation, and every other
    key is passed through as a constructor kwarg — adding a new probe
    strategy is "write the class + point this at it", zero code changes
    elsewhere. ``embedded_app`` is deliberately not a field here: it is a
    live ASGI object, injected by the composition root (``guild/app.py``),
    never something that belongs in a config file.
    """

    model_config = ConfigDict(extra="allow")

    adapter: str = Field(
        default="niuu.adapters.outbound.http_instance_probe.HttpInstanceProbeAdapter",
        description="Fully-qualified InstanceProbePort implementation class.",
    )
    timeout_seconds: float = Field(
        default=5.0,
        gt=0,
        description="Per-probe HTTP timeout, for both the periodic loop and register-time checks.",
    )
    health_paths: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Per-kind health path overrides (InstanceKind value -> path), merged on top of "
            "HttpInstanceProbeAdapter.DEFAULT_HEALTH_PATHS — only the kinds being changed need "
            "an entry here. An individual instance can also override its own path via "
            "config.health_path on the registered instance, which wins over both."
        ),
    )


class InstanceHealthConfig(BaseModel):
    """Server-side reachability checking for registered runtime instances.

    A configured instance that cannot be reached must be reported as
    unreachable, never left looking merely idle — see
    ``.claude/rules/no-fallbacks.md``.
    """

    interval_seconds: float = Field(
        default=30.0,
        gt=0,
        description="How often the periodic health loop re-probes every registered instance.",
    )
    probe: InstanceProbeConfig = Field(default_factory=InstanceProbeConfig)


class NodeJoinConfig(BaseModel):
    """`niuu join` — pairing and node-signed request policy."""

    clock_skew_seconds: float = Field(
        default=30.0,
        gt=0,
        description=(
            "Maximum allowed difference between a node's clock and Guild's for a "
            "signed node request (heartbeat/leave) to be accepted."
        ),
    )
    pairing_code_ttl_seconds: float = Field(
        default=300.0,
        gt=0,
        description=(
            "How long a minted pairing code remains valid before it must be re-minted. "
            "Deliberately its own, shorter knob — a pairing code is shown to an operator "
            "once and used immediately, unlike the longer-lived workload_identity."
            "token_ttl_seconds shared by other scoped credentials. The stored code is "
            "never valid for longer than min(this, that JWT's own expiry)."
        ),
    )


class InstanceRegistryConfig(BaseModel):
    """Shared registry config for runtime instances."""

    instances: list[InstanceSeedConfig] = Field(default_factory=list)
    local_mimir_url: str = Field(
        default="",
        description=(
            "URL of the Mimir service co-hosted with Guild. When set, Guild registers it so "
            "its knowledge deployment targets are visible. Empty when Mimir is not co-hosted."
        ),
    )
    realm_database: str = Field(
        default="",
        description=(
            "Database the shared host keeps realms in. Set on a host that embeds Forge, whose "
            "resident runtimes reference realms by foreign key. Empty keeps them in the shared "
            "database."
        ),
    )
    catalog: list[InstanceCatalogEntryConfig] = Field(default_factory=_default_instance_catalog)
    health: InstanceHealthConfig = Field(default_factory=InstanceHealthConfig)
    node_join: NodeJoinConfig = Field(default_factory=NodeJoinConfig)


def has_enabled_instance_kind(settings: Any, kind: InstanceKind) -> bool:
    """Return whether settings configure an enabled runtime instance kind."""

    registry = getattr(settings, "niuu", None)
    for instance in getattr(registry, "instances", ()):
        try:
            instance_kind = InstanceKind(getattr(instance, "kind", ""))
        except ValueError:
            continue
        if instance_kind == kind and getattr(instance, "enabled", True):
            return True
    return False


class CorsConfig(BaseSettings):
    """Shared CORS configuration for Niuu HTTP services."""

    model_config = SettingsConfigDict(env_prefix="", extra="ignore")

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        del cls, settings_cls, dotenv_settings
        return env_settings, init_settings, file_secret_settings

    allowed_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["*"],
        validation_alias=AliasChoices("allowed_origins", "CORS_ORIGINS"),
    )
    allow_credentials: bool = Field(
        default=True,
        validation_alias=AliasChoices("allow_credentials", "CORS_ALLOW_CREDENTIALS"),
    )
    allow_methods: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["*"],
        validation_alias=AliasChoices("allow_methods", "CORS_ALLOW_METHODS"),
    )
    allow_headers: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["*"],
        validation_alias=AliasChoices("allow_headers", "CORS_ALLOW_HEADERS"),
    )
    # Response headers a cross-origin page may read. The Forge fleet endpoints report
    # hosts that did not answer in this header, and the web surfaces it.
    expose_headers: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["X-Forge-Unavailable-Instances"],
        validation_alias=AliasChoices("expose_headers", "CORS_EXPOSE_HEADERS"),
    )

    @field_validator(
        "allowed_origins", "allow_methods", "allow_headers", "expose_headers", mode="before"
    )
    @classmethod
    def _normalize_list(cls, value: object) -> object:
        if value is None:
            return []
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                return json.loads(stripped)
            return [item.strip() for item in stripped.split(",") if item.strip()]
        return value


def _config_paths() -> list[Path]:
    """Config file search paths (same locations as Volundr)."""
    env = os.environ.get("NIUU_CONFIG")
    if env:
        return [Path(env)]
    return [
        Path("./config.yaml"),
        Path("/etc/volundr/config.yaml"),
    ]


class SessionFileStreamConfig(BaseModel):
    """Timeouts for a session's files relayed through Forge (LEX-3349).

    Downloads and presented files stream from the session to the caller as they
    arrive, so there is no total limit: a 43 MB file at 25 KB/s (a lossy runner
    link) takes half an hour and still arrives. What is bounded is connecting and
    the silence between chunks.

    One top-level ``session_file_stream`` key in the platform config serves every
    hop that relays these files: the session gateway (``/s/{id}/api/files/...``,
    read through :class:`NiuuSettings`), Forge's file routes and the Guild facade
    (read through ``volundr.config.Settings``)."""

    connect_timeout_seconds: float = Field(
        default=10.0,
        gt=0,
        description=(
            "Longest wait to open the connection to the session's gateway or broker. "
            "A hit answers 502 before any byte is sent."
        ),
    )
    read_timeout_seconds: float = Field(
        default=60.0,
        gt=0,
        description=(
            "Longest silence between two chunks of a streamed file (and the longest wait "
            "for a session's answer to an upload, which a buffering gateway only gives "
            "once the whole body reached the session). A hit before the answer starts is "
            "a 502; after it started, the transfer ends truncated and a warning is logged."
        ),
    )


class NiuuHostConfig(BaseSettings):
    """Typed behavior for the unified local Niuu host."""

    model_config = SettingsConfigDict(env_prefix="", extra="ignore")

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        del cls, settings_cls, dotenv_settings
        return env_settings, init_settings, file_secret_settings

    cors_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        validation_alias=AliasChoices("cors_origins", "NIUU_CORS_ORIGINS"),
    )
    forge_state_file: str = Field(
        default="~/.niuu/forge-state.json",
        validation_alias=AliasChoices("forge_state_file", "NIUU_FORGE_STATE_FILE"),
    )
    no_web: bool = Field(
        default=False,
        validation_alias=AliasChoices("no_web", "NIUU_NO_WEB"),
    )
    database_mode: Literal["auto", "embedded", "external"] = Field(
        default="auto",
        validation_alias=AliasChoices("database_mode", "NIUU_DATABASE_MODE"),
    )
    pgdata_dir: str = Field(
        default="",
        validation_alias=AliasChoices("pgdata_dir", "NIUU_PGDATA_DIR"),
    )
    external_database_host: str = Field(
        default="",
        validation_alias=AliasChoices("external_database_host", "DATABASE__HOST"),
    )
    external_database_port: int = Field(
        default=5432,
        validation_alias=AliasChoices("external_database_port", "DATABASE__PORT"),
    )
    session_preview: SessionPreviewConfig = Field(
        default_factory=lambda: SessionPreviewConfig(enabled=True, domain="localhost"),
        description=(
            "Live preview on the local host: <port>--<session-id>.localhost:<host port> "
            "opens a session's port. Browsers resolve every *.localhost name to "
            "loopback, so this needs no DNS, certificate or sign-in."
        ),
    )
    session_proxy_role_check_interval_seconds: float = Field(
        default=5.0,
        gt=0,
        validation_alias=AliasChoices(
            "session_proxy_role_check_interval_seconds",
            "NIUU_SESSION_PROXY_ROLE_CHECK_INTERVAL_SECONDS",
        ),
        description=(
            "How often a proxied session WebSocket re-validates attach and room "
            "role while connected, so a revoked or demoted session_participants "
            "grant closes the live socket instead of only blocking new "
            "connections. Mirrors skuld.config.WsAuthConfig.websocket_check_interval."
        ),
    )
    external_database_user: str = Field(
        default="postgres",
        validation_alias=AliasChoices("external_database_user", "DATABASE__USER"),
    )
    external_database_password: str = Field(
        default="",
        validation_alias=AliasChoices("external_database_password", "DATABASE__PASSWORD"),
    )
    platform_mode: str = Field(
        default="",
        description="Operating mode of the host process (mini, openshell, cluster, docker).",
        validation_alias=AliasChoices("platform_mode", "NIUU_MODE"),
    )
    setup_enabled: bool = Field(
        default=False,
        description="Serve the first-launch setup wizard (single-host installs).",
        validation_alias=AliasChoices("setup_enabled", "NIUU_SETUP_ENABLED"),
    )
    setup_mode: str = Field(
        default="",
        description="Mode name the wizard reports (e.g. docker) when it differs from the "
        "mode the host process runs in; empty = platform_mode.",
        validation_alias=AliasChoices("setup_mode", "NIUU_SETUP_MODE"),
    )
    setup_state_file: str = Field(
        default="~/.niuu/setup-state.json",
        description="Where wizard progress is recorded.",
        validation_alias=AliasChoices("setup_state_file", "NIUU_SETUP_STATE_FILE"),
    )
    host_facts_file: str = Field(
        default="",
        description="Host facts JSON written by `niuu up`; empty when not started that way.",
        validation_alias=AliasChoices("host_facts_file", "NIUU_HOST_FACTS_FILE"),
    )
    stack_dir: str = Field(
        default="",
        description=(
            "Directory with the bundle settings `niuu up` recorded (stack.yaml); enables the "
            "wizard's runtime, access and local-model changes. Empty = not available."
        ),
        validation_alias=AliasChoices("stack_dir", "NIUU_STACK_DIR"),
    )

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _parse_cors_origins(cls, value: object) -> object:
        del cls
        if not isinstance(value, str):
            return value
        return [item.strip() for item in value.split(",") if item.strip()]

    @field_validator("database_mode", mode="before")
    @classmethod
    def _normalize_database_mode(cls, value: object) -> object:
        del cls
        if isinstance(value, str) and not value.strip():
            return "auto"
        return value


class HostIdentityConfig(BaseModel):
    """Identity adapter for the root niuu app's own inbound requests.

    Used by the session proxy (``niuu.session_proxy``) to resolve a verified
    caller identity for WS/HTTP attach — a header-only slot (no user
    provisioning), the same shape as Ting's own ``AUTH`` slot. Set from
    ``host_auth.mode`` (``cli.config.AuthConfig``) via the ``HOST_IDENTITY__*``
    env vars — a distinct name from ``IDENTITY__*`` deliberately, so this
    slot can never collide with Völundr/Identity's own ``IDENTITY__ADAPTER``
    env var when both processes share the same environment.
    """

    adapter: str = Field(
        default="identity.adapters.identity.AllowAllHeaderAuthenticationAdapter",
    )
    kwargs: dict[str, Any] = Field(default_factory=dict)


class NiuuSettings(BaseSettings):
    """Minimal settings for the niuu shared services.

    Reads the shared git, CORS, and host sections from the platform YAML config
    without depending on ``volundr.config.Settings``.
    """

    # No ``yaml_file`` here: it would be fixed when this module is imported, before the
    # CLI's ``--config``/``--home`` set NIUU_CONFIG. The path is resolved each time the
    # settings are built (``settings_customise_sources``), as volundr.config.Settings
    # does, so every hop reads the same file (LEX-3349).
    model_config = SettingsConfigDict(
        yaml_file_encoding="utf-8",
        env_nested_delimiter="__",
        extra="ignore",
    )

    git: GitConfig = Field(default_factory=GitConfig)
    cors: CorsConfig = Field(default_factory=CorsConfig)
    host: Annotated[NiuuHostConfig, NoDecode] = Field(
        default_factory=NiuuHostConfig,
    )
    host_identity: HostIdentityConfig = Field(default_factory=HostIdentityConfig)
    session_file_stream: SessionFileStreamConfig = Field(
        default_factory=SessionFileStreamConfig,
        description="Timeouts the session gateway uses to relay a session's files.",
    )
    auth_mode: str = Field(
        default="envoy",
        description=(
            "Mirrors volundr.config.Settings.auth_mode / ting.config.Settings."
            "auth_mode — see either for the full description. Set from "
            "host_auth.mode via the AUTH_MODE env var."
        ),
    )

    @field_validator("host", mode="before")
    @classmethod
    def _ignore_bare_bind_host(cls, value: object) -> object:
        del cls
        if isinstance(value, str) and value == os.environ.get("HOST"):
            return NiuuHostConfig()
        return value

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            init_settings,
            env_settings,
            YamlConfigSettingsSource(settings_cls, yaml_file=_config_paths()),
        )
