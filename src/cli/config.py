"""CLI configuration — pydantic-settings with ~/.niuu/config.yaml."""

from __future__ import annotations

import json
import re
from pathlib import Path, PurePosixPath
from typing import Any, ClassVar, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)

from bifrost.config import BifrostConfig
from niuu.domain.observability import ObservabilityConfig
from niuu.mesh.config import MeshAttestationConfig
from volundr.compute.config import ComputeConfig

DEFAULT_CONFIG_DIR = Path.home() / ".niuu"
DEFAULT_CONFIG_FILE = DEFAULT_CONFIG_DIR / "config.yaml"


def config_paths() -> list[Path]:
    """Resolve config file paths. NIUU_CONFIG env var takes precedence."""
    import os

    env = os.environ.get("NIUU_CONFIG")
    if env:
        return [Path(env)]
    return [
        DEFAULT_CONFIG_FILE,
        Path("/etc/niuu/config.yaml"),
    ]


class PerServiceConfig(BaseModel):
    """Per-service enabled/port overrides."""

    enabled: bool | None = Field(
        default=None,
        description="Override whether this service is enabled. None = use plugin default.",
    )
    port: int | None = Field(
        default=None,
        description="Override the listen port. None = use plugin default.",
    )


class PluginConfig(BaseModel):
    """Per-plugin enable/disable configuration."""

    enabled: dict[str, bool] = Field(
        default_factory=dict,
        description="Map of plugin name to enabled status.",
    )
    extra: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Extra plugins loaded via dynamic adapter pattern.",
    )


class DatabaseConfig(BaseModel):
    """Database configuration for mini mode."""

    mode: str = Field(
        default="embedded",
        description="Database mode: 'embedded' (bundled PostgreSQL) or 'external'.",
    )
    dsn: str = Field(
        default="",
        description="Database DSN for external mode.",
    )


class PodManagerConfig(BaseModel):
    """Pod manager configuration — dynamic adapter pattern.

    The ``adapter`` key specifies the fully-qualified class path.
    All remaining keys are forwarded as ``**kwargs`` to the adapter constructor.
    Mini mode defaults are kept for backwards compatibility; cluster mode
    overrides them via the YAML config file.
    """

    model_config = {"extra": "allow"}

    adapter: str = Field(
        default="volundr.adapters.outbound.local_process.LocalProcessPodManager",
        description="Fully-qualified class path for the pod manager adapter.",
    )
    runtime_backend: str | None = Field(
        default=None,
        description=(
            "Contributor backend identity for adapters that wrap another runtime, "
            "such as an OpenShell-backed VM pool."
        ),
    )
    # Mini-mode defaults (ignored by DirectK8sPodManager via **_extra)
    workspaces_dir: str = Field(
        default="~/.niuu/workspaces",
        description="Directory for session workspaces (mini mode).",
    )
    claude_binary: str = Field(
        default="claude",
        description="Path or name of the claude binary (mini mode).",
    )
    max_concurrent: int | None = Field(
        default=None,
        gt=0,
        description=(
            "Most sessions that may run at once on this machine. Unset runs as many as the "
            "machine takes: the real bounds are its memory and the model subscriptions' own "
            "concurrency, which refuse on their own. A launch over a limit that is set is "
            "refused, naming this key."
        ),
    )
    sdk_port_start: int = Field(
        default=9100,
        description="Starting port for Skuld/SDK WebSocket allocation.",
    )

    def adapter_kwargs(self) -> dict[str, Any]:
        """Return kwargs to pass to the adapter constructor.

        Excludes ``adapter`` (the class path) and returns everything else,
        including extra fields from the YAML config.
        """
        data = self.model_dump()
        data.pop("adapter", None)
        data.pop("runtime_backend", None)
        return data


class MeshConfig(BaseModel):
    """The mesh of the sessions this machine launches, and whether it proves who sends what.

    ``attestation.required`` is the one decision about mesh signing for everything this
    machine runs (Forge's residents and revocation notices, and every locally launched
    session). It is on by default and needs no setup: Forge's own key file signs the
    certificates. ``required: false`` runs the mesh unauthenticated, which is the
    operator's choice; Forge and each session log that once at startup, and Forge reports it
    on ``/health``. The other keys are Skuld's own ``mesh`` settings for local sessions;
    unset keeps Skuld's default. ``enabled: true`` is enough: the mesh runs on nng, and
    sessions on this machine find each other through a registry file (``discovery_adapters``).
    """

    model_config = {"extra": "forbid"}

    enabled: bool | None = Field(default=None, description="Skuld mesh.enabled for sessions.")
    transport: str | None = Field(default=None, description="Skuld mesh.transport.")
    peer_id: str | None = Field(default=None, description="Skuld mesh.peer_id.")
    realm_id: str | None = Field(default=None, description="Skuld mesh.realm_id.")
    nng: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Skuld mesh.nng (pub_sub_address, advertise_host, rediscover_interval_s). Unset "
            "keeps a loopback port the OS chooses, announced as the port it got."
        ),
    )
    discovery_adapters: list[dict[str, Any]] | None = Field(
        default=None,
        description=(
            "Skuld mesh.discovery_adapters: how sessions find each other, as `adapter:` plus "
            "that adapter's settings. Unset, sessions on this machine share one registry file "
            "(`~/.niuu/mesh/peers.json`); set it to use `static`, `k8s` or `event_bus` instead."
        ),
    )
    nats: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Skuld mesh.nats, for `transport: nats` (servers and the rest of "
            "niuu.mesh.config.MeshNatsConfig). NATS is an option, never required."
        ),
    )
    attestation: MeshAttestationConfig = Field(
        default_factory=MeshAttestationConfig,
        description="Proof of who sent each mesh message (see the class docstring).",
    )

    def session_settings(self) -> dict[str, Any]:
        """Skuld ``mesh`` settings for local sessions (attestation travels as Forge's decision)."""
        return {
            key: getattr(self, key)
            for key in (
                "enabled",
                "transport",
                "peer_id",
                "realm_id",
                "nng",
                "discovery_adapters",
                "nats",
            )
            if getattr(self, key) is not None
        }

    def forge_env(self) -> dict[str, str]:
        """Forge's ``mesh.attestation`` settings, for the fields the operator set."""
        return {
            f"MESH__ATTESTATION__{name.upper()}": str(getattr(self.attestation, name)).lower()
            for name in self.attestation.model_fields_set
        }


class DockerVllmConfig(BaseModel):
    """Optional local model served by vLLM inside the compose bundle."""

    enabled: bool = Field(
        default=False,
        description="Start a vLLM container serving `model` on the host GPU.",
    )
    model: str = Field(
        default="",
        description="Hugging Face model id to serve (e.g. nvidia/Nemotron-3-Nano-30B-A3B).",
    )
    image: str = Field(
        default="",
        description=(
            "vLLM container image (must match the host architecture). The installer "
            "writes it into ~/.niuu/config.yaml; required when `enabled` is true."
        ),
    )
    port: int = Field(default=8000, description="Port vLLM listens on inside the compose network.")
    max_model_len: int = Field(default=65536, description="Context length passed to vLLM.")
    gpu_memory_utilization: float = Field(
        default=0.6,
        description="Fraction of GPU memory vLLM may reserve; leave room for sandboxes.",
    )
    hf_token: str = Field(
        default="",
        description="Hugging Face token for gated repositories (empty = anonymous).",
    )
    trust_remote_code: bool = Field(
        default=False,
        description=(
            "Pass --trust-remote-code to vLLM for a custom model whose repository ships "
            "model code. Curated models that need it are handled without this flag."
        ),
    )


class DockerModelConfig(BaseModel):
    """One model the setup wizard offers to serve locally with vLLM.

    The installer writes the initial list into ``~/.niuu/config.yaml``; editing
    that file and running ``niuu up`` again changes what the wizard offers and
    how vLLM is started, without a new platform image.
    """

    id: str = Field(description="Short id the wizard uses (e.g. nemotron-3-nano-30b).")
    model: str = Field(description="Hugging Face model id vLLM serves.")
    name: str = Field(description="Name shown in the wizard.")
    description: str = Field(default="", description="One line shown under the name.")
    weight_gib: int = Field(
        description="Memory vLLM reserves for the weights plus a 64k-token KV cache, rounded up."
    )
    recommended: bool = Field(default=False, description="Preselected in the wizard.")
    trust_remote_code: bool = Field(
        default=False,
        description="The repository ships model code vLLM must run (--trust-remote-code).",
    )
    serve_args: list[str] = Field(
        default_factory=list,
        description="Extra `vllm serve` arguments from the model card (tool-call parser, ...).",
    )


class DockerModelServerConfig(BaseModel):
    """A model server you already run (vLLM, sparkrun, Ollama, ...).

    Registered as the ``local`` provider of the platform's model gateway
    (Bifrost) and seeded as the "Model server" AI provider, so Claude Code,
    Codex and Ravn sessions can use its models.
    """

    enabled: bool = Field(
        default=False,
        description="Route the `local` gateway provider and a session provider at this server.",
    )
    base_url: str = Field(
        default="",
        description=(
            "OpenAI-compatible base URL without the /v1 suffix, as reachable from the "
            "platform container (e.g. http://host.docker.internal:8000 for a server on "
            "this host)."
        ),
    )
    models: list[str] = Field(
        default_factory=list,
        description="Model ids the server serves; the first is what sessions pick by default.",
    )
    api_key: str = Field(
        default="",
        description="Bearer token the server expects, if it needs one.",
    )

    @field_validator("base_url")
    @classmethod
    def _normalize_base_url(cls, value: str) -> str:
        url = value.strip().rstrip("/")
        if url.endswith("/v1"):
            url = url[: -len("/v1")]
        return url

    @model_validator(mode="after")
    def _enabled_needs_a_server(self) -> DockerModelServerConfig:
        if not self.enabled:
            return self
        if not self.base_url.startswith(("http://", "https://")):
            raise ValueError(
                "docker.model_server.base_url must be an http(s) URL when the model server "
                "is enabled"
            )
        if not [m for m in self.models if m.strip()]:
            raise ValueError(
                "docker.model_server.models must name at least one model when the model "
                "server is enabled"
            )
        return self


class DockerExternalIntegrationConfig(BaseModel):
    """A machine-local external package mounted into the Niuu container."""

    source_dir: str = Field(
        description=(
            "Host directory containing a module manifest, integration definitions, "
            "and importable adapter code."
        ),
    )
    definition_files: list[str] = Field(
        default_factory=list,
        description="Definition files relative to source_dir.",
    )
    manifest_file: str = Field(
        default="",
        description="Optional versioned external-module manifest relative to source_dir.",
    )

    @field_validator("source_dir")
    @classmethod
    def _source_dir_is_not_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("source_dir must not be empty")
        return value

    @field_validator("definition_files")
    @classmethod
    def _definition_files_are_relative(cls, values: list[str]) -> list[str]:
        for value in values:
            path = Path(value)
            if not value.strip() or path.is_absolute() or ".." in path.parts:
                raise ValueError(
                    "definition_files entries must be non-empty paths within source_dir"
                )
        return values

    @field_validator("manifest_file")
    @classmethod
    def _manifest_file_is_relative(cls, value: str) -> str:
        if not value:
            return value
        path = Path(value)
        if not value.strip() or path.is_absolute() or ".." in path.parts:
            raise ValueError("manifest_file must be a path within source_dir")
        return value

    @model_validator(mode="after")
    def _has_package_metadata(self) -> DockerExternalIntegrationConfig:
        if not self.definition_files and not self.manifest_file:
            raise ValueError("an external package requires manifest_file or definition_files")
        return self


class DockerReadOnlyFileConfig(BaseModel):
    """One deployment-owned host file mounted read-only into the platform."""

    source_file: str = Field(description="Absolute file path on the Docker host.")
    target_file: str = Field(description="Absolute file path inside the platform container.")

    @field_validator("source_file")
    @classmethod
    def _source_is_absolute(cls, value: str) -> str:
        path = Path(value.strip()).expanduser()
        if not value.strip() or not path.is_absolute():
            raise ValueError("source_file must be an absolute host path")
        return str(path)

    @field_validator("target_file")
    @classmethod
    def _target_is_safe_absolute_path(cls, value: str) -> str:
        path = PurePosixPath(value.strip())
        if not value.strip() or not path.is_absolute() or path == PurePosixPath("/"):
            raise ValueError("target_file must be an absolute container file path")
        if ".." in path.parts:
            raise ValueError("target_file must not contain '..'")
        return str(path)


class DockerConfig(BaseModel):
    """Docker mode: the whole platform as containers on one Docker host."""

    data_dir: str = Field(
        default="~/.niuu/data",
        description=(
            "Host directory for postgres data, workspaces, credentials and models. "
            "Owned by the user who runs the platform; no root needed. Set a system "
            "path such as /var/lib/niuu to share the install between users."
        ),
    )
    compose_dir: str = Field(
        default="~/.niuu/docker",
        description="Where the rendered compose bundle and env file are written.",
    )
    host_os: str = Field(default="", description="Native host OS supplied by the installer.")
    host_arch: str = Field(
        default="", description="Native host architecture before entering Docker."
    )
    host_lan_ip: str = Field(
        default="", description="Native host LAN address, before entering Docker."
    )
    socket_path: str = Field(
        default="/var/run/docker.sock",
        description="Docker socket bind source on the daemon host (inside its VM on macOS).",
    )
    project_name: str = Field(default="niuu", description="Docker Compose project name.")
    image: str = Field(
        default="ghcr.io/niuulabs/niuu:dev",
        description="All-in-one platform image (CI publishes multi-arch `dev` and version tags).",
    )
    postgres_image: str = Field(
        default="pgvector/pgvector:pg17",
        description="PostgreSQL image with pgvector.",
    )
    skuld_image: str = Field(
        default="ghcr.io/niuulabs/skuld:dev",
        description="Session broker image started once per Forge session.",
    )
    bind_host: str = Field(
        default="0.0.0.0",
        description="Host interface the platform port is published on "
        "(0.0.0.0 = whole LAN, 127.0.0.1 = this machine only).",
    )
    postgres_password: str = Field(
        default="",
        description="Password for the postgres superuser; generated on first `niuu up` when empty.",
    )
    require_gpu: bool = Field(
        default=False,
        description="Fail preflight when no NVIDIA GPU or container runtime is present "
        "(off by default: a GPU is detected and used when present, never required).",
    )
    min_disk_space_gib: int = Field(
        default=50,
        description="Warn when the data directory has less free space than this.",
    )
    startup_timeout_seconds: float = Field(
        default=180.0,
        description="How long `niuu up` waits for the platform health endpoint.",
    )
    vllm: DockerVllmConfig = Field(default_factory=DockerVllmConfig)
    models: list[DockerModelConfig] = Field(
        default_factory=list,
        description="Models the wizard offers to serve locally; the installer writes this list.",
    )
    model_server: DockerModelServerConfig = Field(default_factory=DockerModelServerConfig)
    sign_in_client_ids: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Public OAuth client ids for device-flow sign-in, keyed by integration slug "
            "(github, gitlab). No secret is needed; the app must have the device flow enabled."
        ),
    )
    sign_in_client_secrets: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Optional OAuth client secrets keyed by integration slug. GitHub only needs one to "
            "refresh expiring user tokens; GitLab refreshes with the public client id alone."
        ),
    )
    external_integrations: list[DockerExternalIntegrationConfig] = Field(
        default_factory=list,
        description=(
            "Machine-local integration packages mounted read-only into the platform container."
        ),
    )
    read_only_files: list[DockerReadOnlyFileConfig] = Field(
        default_factory=list,
        description=(
            "Deployment-owned files mounted read-only into the platform container, "
            "for example provider credentials that are consumed through a file adapter."
        ),
    )
    applier_image: str = Field(
        default="docker:28-cli",
        description=(
            "Image that runs `docker compose up` when the wizard applies a stack change "
            "(a sibling container, so the platform can be recreated underneath it)."
        ),
    )
    external_integration_validation_timeout_seconds: float = Field(
        default=30.0,
        description=(
            "How long the external-integration import validator subprocess may run before "
            "it is killed and treated as a validation failure."
        ),
    )

    @model_validator(mode="after")
    def _mount_targets_are_unique(self) -> DockerConfig:
        targets = [mount.target_file for mount in self.read_only_files]
        if len(targets) != len(set(targets)):
            raise ValueError("docker.read_only_files target_file values must be unique")
        return self


class ServerConfig(BaseModel):
    """Server configuration — single port for all services."""

    host: str = Field(
        default="127.0.0.1",
        description="Host to bind the server to.",
    )
    external_host: str = Field(
        default="",
        description="Externally reachable host/IP for browser-facing URLs. Empty = reuse host.",
    )
    port: int = Field(
        default=8080,
        description="Single port for all services (Volundr, Ting, Web UI).",
    )


#: The context that is always there: this machine's own server.
LOCAL_CONTEXT = "local"
_CONTEXT_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


class ContextConfig(BaseModel):
    """A named Niuu host the CLI talks to (`niuu context add`)."""

    model_config = ConfigDict(extra="forbid")

    url: str = Field(description="Base URL of the Niuu host (http:// or https://).")
    forge: str = Field(
        default="",
        description="The Forge (id, slug or name) commands use on it when it has several.",
    )
    issuer: str = Field(
        default="",
        description=(
            "OIDC issuer of its login: `niuu login` uses it, and commands refuse a stored "
            "login from another issuer."
        ),
    )

    @field_validator("url")
    @classmethod
    def _http_url(cls, value: str) -> str:
        parts = urlsplit(value.strip())
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"a context URL is http:// or https:// with a host, not {value!r}")
        return value.strip().rstrip("/")


def validate_context_name(name: str) -> str:
    if not _CONTEXT_NAME.match(name):
        raise ValueError(
            f"a context name is lowercase letters, digits, '.', '_' or '-', not {name!r}"
        )
    if name == LOCAL_CONTEXT:
        raise ValueError(f"'{LOCAL_CONTEXT}' is this machine's own server; pick another name")
    return name


class RemoteConfig(BaseModel):
    """`niuu remote`: how long to follow a joining or leaving host, and how often to look."""

    poll_interval_seconds: float = Field(
        default=2.0,
        gt=0,
        description="How often `niuu remote join`/`leave` re-read the host from Forge.",
    )
    follow_timeout_seconds: float = Field(
        default=900.0,
        gt=0,
        description=(
            "How long `niuu remote join` follows a host to ready. Bounded by the Forge's own "
            "pending checks; a host not ready by then fails the command (exit 1), naming "
            "its step. Override per run with --timeout."
        ),
    )
    leave_timeout_seconds: float = Field(
        default=3600.0,
        gt=0,
        description=(
            "How long `niuu remote leave` waits for a draining host's sessions to end and "
            "Forge to forget it. On a hit the command fails (exit 1); Forge still removes "
            "the host once it is empty. Override per run with --timeout."
        ),
    )


class ResidentsConfig(BaseModel):
    """How mini mode hosts long-lived residents on this machine."""

    runtime: Literal["docker"] = Field(
        default="docker",
        description=(
            "How residents run on this machine. 'docker' runs resident images through the "
            "local Docker Engine and offers the NemoClaw and NemoHermes profiles. The engine "
            "is contacted when a resident is created or inspected, not when the platform "
            "starts: with Docker stopped the platform runs and creating a resident fails "
            "naming Docker. The host-process runtime ('process') was removed with the "
            "Ravn resident engine it hosted; remove residents.runtime: process."
        ),
    )


PLACEMENT_POD_MANAGER_ADAPTER = (
    "volundr.adapters.outbound.placement_pod_manager.PlacementPodManager"
)
VM_POD_MANAGER_ADAPTER = "volundr.adapters.outbound.vm_pod_manager.VmPodManager"
REGISTERED_HOST_PROVIDER_ADAPTER = (
    "volundr.adapters.outbound.registered_hosts.RegisteredHostMachineProvider"
)
DIRECT_SSH_CONNECTOR_ADAPTER = "volundr.adapters.outbound.host_connectors.DirectSshConnector"
#: compute.hosts.join_listener.port's default (HostJoinListenerConfig).
_JOIN_LISTENER_PORT = 8443


BUILTIN_HOST_CATALOG_ADAPTER = "volundr.adapters.outbound.builtin_host_catalog.BuiltinHostCatalog"
#: The release's session images a checkout runs (the latest dev build); pinned by digest
#: when Forge starts.
DEFAULT_LINUX_SESSION_IMAGE = "ghcr.io/niuulabs/openshell:dev"
DEFAULT_DARWIN_SESSION_BUNDLE = "ghcr.io/niuulabs/skuld-darwin:dev"


class HostSessionImagesConfig(BaseModel):
    """``hosts.session_images``: what joined machines run (compute.session_images)."""

    model_config = ConfigDict(extra="forbid")

    linux: str = Field(
        default=DEFAULT_LINUX_SESSION_IMAGE,
        min_length=1,
        description="Skuld image Linux hosts unpack; a tag is pinned by digest at startup.",
    )
    darwin: str = Field(
        default=DEFAULT_DARWIN_SESSION_BUNDLE,
        min_length=1,
        description="macOS session bundle Macs fetch; a tag is pinned by digest at startup.",
    )


class HostsConfig(BaseModel):
    """Registered hosts next to this machine's own sessions (mini mode).

    On by default in mini mode: ``niuu platform up`` serves a pool of registered hosts with
    Niuu's built-in host execution (Linux machines and Macs alike), and ``niuu remote
    join <ssh destination>`` or Add host joins one. A session is placed there only when it
    asks for a host (``workload_config.host_selector`` or ``execution_profile``); every
    other session keeps running on this machine.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = Field(
        default=None,
        description=(
            "Run sessions on registered hosts too. Unset: on in mini mode (unless compute: "
            "defines this Forge's pool), off in other modes."
        ),
    )
    pool_id: str = Field(
        default="local-hosts", min_length=1, description="The hosts pool's compute pool id."
    )
    profile: str = Field(
        default="host",
        min_length=1,
        description="Provider profile of the hosts; the catalog's execution machine names it.",
    )
    session_images: HostSessionImagesConfig = Field(
        default_factory=HostSessionImagesConfig,
        description="What Niuu's built-in host execution runs on joined machines.",
    )
    data_dir: str = Field(
        default="~/.niuu/hosts",
        min_length=1,
        description=(
            "Forge's own directory for the hosts: its generated SSH key, the hosts' pinned "
            "keys and session archives."
        ),
    )
    join_host: str = Field(
        default="",
        description=(
            "The address other machines reach this one at, for the pinned join listener. "
            "Empty: server.external_host, else the address of this machine's default route."
        ),
    )
    join_url: str = Field(
        default="",
        description=(
            "compute.hosts.join_url: Forge's base URL as hosts reach it. Empty: the pinned "
            "join listener at join_host."
        ),
    )
    allow_plaintext_join: bool = Field(
        default=False,
        description="compute.hosts.allow_plaintext_join: accept an http:// join_url.",
    )
    allowed_sources: list[str] = Field(
        default_factory=list,
        description=(
            "Source networks Forge's SSH key is accepted from on a host (from=); "
            "empty accepts any source."
        ),
    )
    reserved_cpu: float = Field(
        default=2, ge=0, description="CPU cores kept for each host itself when slots are sized."
    )
    reserved_memory_mib: int = Field(
        default=4096, ge=0, description="Memory kept for each host itself when slots are sized."
    )
    min_free_disk_mib: int = Field(
        default=20480,
        ge=0,
        description="Free space on a host's / below which the audit quarantines it.",
    )
    pairing_signing_key_file: str = Field(
        default="~/.niuu/forge-host-pairing-key.pem",
        min_length=1,
        description="Forge's own key that signs host pairing codes in mini mode.",
    )

    def active(self, mode: str, compute_configured: bool) -> bool:
        """Whether this Forge serves a hosts pool in ``mode``."""
        if self.enabled is not None:
            return self.enabled
        return mode == "mini" and not compute_configured

    def compute(self, *, platform_port: int, join_host: str = "") -> ComputeConfig:
        """The Forge ``compute:`` section for the hosts pool.

        ``join_host`` is where other machines reach this one; it names the pinned join
        listener unless ``join_url`` is set. ``platform_port`` is this Forge's own port,
        where Skuld on a host calls back through its SSH tunnel.
        """
        hosts: dict[str, Any] = {
            "allow_plaintext_join": self.allow_plaintext_join,
            "connectors": [
                {
                    "binding_id": "direct-ssh",
                    "adapter": DIRECT_SSH_CONNECTOR_ADAPTER,
                    "kwargs": {"allowed_sources": list(self.allowed_sources)},
                }
            ],
            "reserved_cpu": self.reserved_cpu,
            "reserved_memory_mib": self.reserved_memory_mib,
            "min_free_disk_mib": self.min_free_disk_mib,
            "pairing_signing_key_file": self.pairing_signing_key_file,
        }
        if self.join_url:
            hosts["join_url"] = self.join_url
        elif join_host:
            # The pinned listener, at the address other machines reach: no CA is needed.
            hosts["join_listener"] = {}
            hosts["join_url"] = f"https://{join_host}:{_JOIN_LISTENER_PORT}"
        catalog = {
            "adapter": BUILTIN_HOST_CATALOG_ADAPTER,
            "kwargs": {
                "pool_id": self.pool_id,
                "provider_binding": self.pool_id,
                "profile": self.profile,
                "data_dir": str(Path(self.data_dir).expanduser()),
                "platform_port": platform_port,
            },
        }
        return ComputeConfig.model_validate(
            {
                "pool_id": self.pool_id,
                "reuse_policy": "reuse",
                "provider_binding": self.pool_id,
                "provider": {
                    "adapter": REGISTERED_HOST_PROVIDER_ADAPTER,
                    "kwargs": {"profiles": {self.profile: {"label": "Registered host"}}},
                },
                "execution_catalog": catalog,
                "session_images": self.session_images.model_dump(),
                "hosts": hosts,
            }
        )

    def pod_manager(self, local_adapter: str, local_kwargs: dict[str, Any]) -> dict[str, Any]:
        """The placement pod manager: ``local`` as configured, ``pool`` on the hosts."""
        return {
            "adapter": PLACEMENT_POD_MANAGER_ADAPTER,
            "kwargs": {
                "local": {"adapter": local_adapter, "kwargs": dict(local_kwargs)},
                "pool": {
                    "adapter": VM_POD_MANAGER_ADAPTER,
                    "kwargs": {
                        "profile": self.profile,
                        "pool_id": self.pool_id,
                    },
                },
            },
        }


class LocalGBrainConfig(BaseModel):
    """The gbrain process mini mode runs for memory (``local_memory.gbrain``)."""

    executable: str = Field(
        default="",
        description=(
            "Path of the gbrain executable. Empty uses the one this niuu carries: the "
            "release binary's bundled copy, or build/gbrain/gbrain in a source checkout "
            "(`make build-gbrain`). A configured path that is not an executable file is "
            "fatal at `niuu platform up`."
        ),
    )
    host: str = Field(
        default="127.0.0.1",
        description="Address gbrain listens on. Keep it on loopback: only this host calls it.",
    )
    port: int = Field(
        default=3141,
        ge=1,
        le=65535,
        description=(
            "Port gbrain listens on. A port another process holds is fatal at start, "
            "naming this setting."
        ),
    )
    token_rate_limit_max: int = Field(
        default=100_000,
        ge=1,
        description=(
            "Requests gbrain admits to /token and /revoke from one address in each "
            "token_rate_limit_window_seconds; past it gbrain answers 429, which the memory "
            "gateway raises and counts, naming this setting. gbrain cannot switch the limit "
            "off and its own default (50) is below one token per memory layer. This gbrain "
            "listens on loopback."
        ),
    )
    token_rate_limit_window_seconds: int = Field(
        default=900,
        ge=1,
        description="The window token_rate_limit_max counts over.",
    )
    command_timeout_seconds: float = Field(
        default=300.0,
        gt=0,
        description=(
            "How long the one-off `gbrain init` and `gbrain auth create` of the first start "
            "may run. Bounded by how long gbrain needs to create its database (a few seconds "
            "on a laptop); a command that takes longer is stopped and the start fails, "
            "naming this setting."
        ),
    )
    startup_timeout_seconds: float = Field(
        default=120.0,
        gt=0,
        description=(
            "How long `gbrain serve` may take to answer /health. A gbrain that does not "
            "answer in time is stopped and the start fails, naming this setting and gbrain's "
            "log file."
        ),
    )
    health_poll_interval_seconds: float = Field(
        default=0.5,
        gt=0,
        description="Seconds between /health probes while gbrain starts.",
    )
    health_timeout_seconds: float = Field(
        default=5.0,
        gt=0,
        description="Timeout of one /health probe.",
    )
    stop_timeout_seconds: float = Field(
        default=15.0,
        gt=0,
        description=(
            "How long gbrain may take to exit after SIGTERM before it is killed. A kill is "
            "logged at error, because gbrain's database may then need recovery."
        ),
    )


class LocalMemoryConfig(BaseModel):
    """Memory in mini mode (``local_memory``): one database-only gbrain on this machine.

    ``niuu platform up`` starts gbrain with the stack, serves Mímir's store and the memory
    gateway from it, and points Forge's sessions at the gateway. Named ``local_memory``
    because Forge reads ``memory`` from this same file for its own gateway settings.
    """

    enabled: bool = Field(
        default=True,
        description=(
            "Run gbrain and the memory gateway with the stack. False is the explicit choice "
            "to run without memory (Mímir then needs MIMIR__BACKEND set by the operator). "
            "True with no gbrain to run is fatal at start, naming the remedy."
        ),
    )
    home: str = Field(
        default="~/.niuu/memory",
        description=(
            "Directory for gbrain's database (gbrain/), its log, and the secrets created on "
            "first start (0600): gbrain's admin token, Mímir's store token and the memory "
            "signing key. Back it up: the signing key seals every record."
        ),
    )
    system_name: str = Field(
        default="local-brain",
        min_length=1,
        description="The memory gateway's name for this gbrain (memory.systems[].name).",
    )
    tenants: list[str] = Field(
        default_factory=lambda: ["default"],
        min_length=1,
        description=(
            "Orgs whose layers live in this gbrain (memory.tenants). Without authentication "
            "every caller is tenant 'default'."
        ),
    )
    gbrain: LocalGBrainConfig = Field(default_factory=LocalGBrainConfig)


class ServiceConfig(BaseModel):
    """Service management configuration."""

    health_check_interval_seconds: float = Field(
        default=2.0,
        description="Interval between health check polls.",
    )
    health_check_timeout_seconds: float = Field(
        default=30.0,
        description="Max time to wait for a service to become healthy.",
    )
    health_check_max_retries: int = Field(
        default=15,
        description="Max retries for health checks before declaring failure.",
    )


class TUIConfig(BaseModel):
    """TUI appearance configuration."""

    theme: str = Field(
        default="textual-dark",
        description="Textual theme name.",
    )


class CLIObservabilityConfig(ObservabilityConfig):
    """OpenTelemetry settings for the mini-mode host's local stack.

    The single place a `niuu platform up` user points the whole local stack
    (Volundr, Ting, Bifröst, and the shared host) at an OTLP collector
    (Tempo, Jaeger, etc.), instead of repeating ``observability:`` in every
    per-service config file. Each service still owns its own
    ``configure_observability`` call at its own composition root — see
    ``docs/site/operations/observability.md``.
    """

    service_name: str = Field(default="niuu-mini")


class OidcIssuerConfig(BaseModel):
    """A single trusted OIDC issuer for in-process JWT verification.

    ``jwks_uri`` may be left empty; the adapter then resolves it once via
    OIDC discovery (``<issuer>/.well-known/openid-configuration``). Both
    ``issuer`` and ``jwks_uri`` must be HTTPS, except localhost for dev.
    """

    issuer: str = Field(default="", description="OIDC issuer URL (the JWT 'iss' claim).")
    audiences: list[str] = Field(
        default_factory=list,
        description="Accepted JWT audiences for this issuer.",
    )
    jwks_uri: str = Field(
        default="",
        description="JWKS endpoint. Empty = resolve via OIDC discovery.",
    )


class AuthOidcConfig(BaseModel):
    """OIDC settings for in-process JWT verification (``auth.mode: oidc``).

    Claim names default to the same claims Envoy's jwt_authn filter maps
    today (see ``charts/volundr/values.yaml`` ``envoy.jwt.*``) so a token
    accepted in Kubernetes carries the same identity here.
    """

    issuers: list[OidcIssuerConfig] = Field(
        default_factory=list,
        description="Trusted OIDC issuers. At least one is required when auth.mode: oidc.",
    )
    clock_leeway_seconds: int = Field(
        default=60,
        ge=0,
        le=600,
        description="Allowed clock skew when checking exp/nbf.",
    )
    jwks_cache_ttl_seconds: int = Field(
        default=300,
        ge=30,
        le=86400,
        description="How long a fetched JWKS is cached before a routine refresh.",
    )
    jwks_timeout_seconds: float = Field(
        default=5.0,
        ge=0.5,
        le=60.0,
        description="HTTP timeout for OIDC discovery and JWKS fetches.",
    )
    min_refresh_interval_seconds: float = Field(
        default=5.0,
        ge=1.0,
        le=300.0,
        description=(
            "Minimum time between forced JWKS refreshes for the same issuer "
            "(an unrecognised kid always forces one, but at most once per "
            "window — bounds a probe of many forged kids to a handful of "
            "fetches instead of one per request)."
        ),
    )
    user_id_claim: str = Field(default="sub")
    email_claim: str = Field(default="email")
    tenant_claim: str = Field(default="tenant_id")
    roles_claim: str = Field(default="resource_access.volundr.roles")


class AuthConfig(BaseModel):
    """Authentication mode for hosts without an Envoy JWT filter (mini, docker).

    ``none`` is an explicit operator choice, not a silent fallback: every
    caller is treated as admin, exactly like today. It is the default so
    existing mini and docker installs keep working unchanged. ``oidc`` is a
    claim that every inbound identity path on this host verifies a bearer
    token's signature (``identity.adapters.jwks``) plus Cedar authorization,
    matching how Kubernetes deployments behind Envoy work — see
    ``docs/site/operations/security-and-permissions.md`` for exactly which
    paths that covers today and which are still gated off.
    """

    mode: Literal["none", "oidc"] = Field(
        default="none",
        description="'none' (default, explicit no-auth) or 'oidc' (in-process JWT verification).",
    )
    oidc: AuthOidcConfig = Field(default_factory=AuthOidcConfig)

    @model_validator(mode="after")
    def _oidc_requires_issuers(self) -> AuthConfig:
        if self.mode != "oidc":
            return self
        if not self.oidc.issuers:
            raise ValueError(
                "auth.mode: oidc requires at least one auth.oidc.issuers entry "
                "(issuer + audiences), or set auth.mode: none to run without "
                "authentication instead"
            )
        for entry in self.oidc.issuers:
            if not entry.issuer:
                raise ValueError("Each auth.oidc.issuers entry requires 'issuer'")
            if not entry.audiences:
                raise ValueError(
                    f"auth.oidc issuer {entry.issuer!r} requires at least one audience"
                )
        return self


#: The mapping Envoy's jwt_authn claim already carries in practice (raw
#: Keycloak client roles) onto platform role names. Matches
#: ``volundr.config.IdentityConfig.role_mapping``'s own default so a token
#: accepted in Kubernetes maps to the same platform roles here. Völundr's own
#: identity composition (``niuu.service_runtime.create_identity_adapter``)
#: applies this automatically from ``identity.role_mapping``; services that
#: compose their own identity adapter directly (Ting) do
#: not, so it is threaded through explicitly below for those.
_DEFAULT_OIDC_ROLE_MAPPING = {
    "admin": "volundr:admin",
    "developer": "volundr:developer",
    "viewer": "volundr:viewer",
}


def _oidc_adapter_kwargs(oidc: AuthOidcConfig) -> dict[str, Any]:
    issuer_kwargs = [
        {"issuer": i.issuer, "audiences": list(i.audiences), "jwks_uri": i.jwks_uri}
        for i in oidc.issuers
    ]
    return {
        "issuers": issuer_kwargs,
        "clock_leeway_seconds": oidc.clock_leeway_seconds,
        "jwks_cache_ttl_seconds": oidc.jwks_cache_ttl_seconds,
        "jwks_timeout_seconds": oidc.jwks_timeout_seconds,
        "min_refresh_interval_seconds": oidc.min_refresh_interval_seconds,
        "user_id_claim": oidc.user_id_claim,
        "email_claim": oidc.email_claim,
        "tenant_claim": oidc.tenant_claim,
        "roles_claim": oidc.roles_claim,
        "role_mapping": dict(_DEFAULT_OIDC_ROLE_MAPPING),
    }


def auth_adapter_env(auth: AuthConfig) -> dict[str, str]:
    """Env vars selecting identity/authorization adapters from ``auth.mode``.

    Shared by the mini host (``cli.commands.platform``) and docker mode
    (``cli.services.compose_bundle``) so both compute the same adapter
    selection from the same config, for every co-hosted service that reads
    these env vars: Völundr/Identity's shared ``IDENTITY__ADAPTER`` /
    ``AUTHORIZATION__ADAPTER`` slot, Ting's own inbound API (``AUTH__*``), the
    niuu root app's session-proxy identity (``HOST_IDENTITY__*``), and
    Mímir's own inbound API (``MIMIR_AUTH__*``, read via
    ``mimir.config.MimirServiceConfig.identity_adapter``). ``none``
    reproduces today's explicit allow-all wiring; ``oidc`` switches every one
    of those slots to in-process JWT verification via JWKS plus the bundled
    Cedar policies, matching Kubernetes. Bifröst does not read one of these
    slots — it is a standalone process configured via ``BIFROST_CONFIG``
    (see ``cli.commands.platform._resolve_local_pod_manager_env``). Guild
    needs no slot either: it forwards only the caller's bearer token to a
    remote instance (see
    ``niuu.adapters.inbound.remote_urls.forward_identity_headers``).
    """
    if auth.mode == "none":
        return {
            "IDENTITY__ADAPTER": "identity.adapters.identity.AllowAllIdentityAdapter",
            "AUTHORIZATION__ADAPTER": (
                "identity.adapters.authorization.AllowAllAuthorizationAdapter"
            ),
            # Ting's own default (EnvoyHeaderAuthenticationAdapter +
            # allow_anonymous_dev) trusts caller-supplied x-auth-* headers
            # whenever they're present, even with no Envoy in front of it.
            # 'none' means every caller is admin, not "trust whatever the
            # caller claims" — select the same explicit allow-all adapter
            # every other co-hosted service gets.
            "AUTH__ADAPTER": "identity.adapters.identity.AllowAllHeaderAuthenticationAdapter",
            "HOST_IDENTITY__ADAPTER": (
                "identity.adapters.identity.AllowAllHeaderAuthenticationAdapter"
            ),
            "MIMIR_AUTH__ADAPTER": (
                "identity.adapters.identity.AllowAllHeaderAuthenticationAdapter"
            ),
            "AUTH__ALLOW_ANONYMOUS_DEV": "true",
            "AUTH_MODE": "none",
        }

    oidc_kwargs = _oidc_adapter_kwargs(auth.oidc)
    oidc_kwargs_json = json.dumps(oidc_kwargs)
    return {
        "IDENTITY__ADAPTER": "identity.adapters.jwks.JwksIdentityAdapter",
        "IDENTITY__KWARGS": oidc_kwargs_json,
        "AUTHORIZATION__ADAPTER": "identity.adapters.cedar.CedarAuthorizationAdapter",
        "AUTH__ADAPTER": "identity.adapters.jwks.JwksBearerAuthenticationAdapter",
        "AUTH__KWARGS": oidc_kwargs_json,
        "HOST_IDENTITY__ADAPTER": "identity.adapters.jwks.JwksBearerAuthenticationAdapter",
        "HOST_IDENTITY__KWARGS": oidc_kwargs_json,
        "MIMIR_AUTH__ADAPTER": "identity.adapters.jwks.JwksBearerAuthenticationAdapter",
        "MIMIR_AUTH__KWARGS": oidc_kwargs_json,
        "AUTH__ALLOW_ANONYMOUS_DEV": "false",
        "AUTH_MODE": "oidc",
    }


class GuildConfig(BaseModel):
    """Persisted `niuu join` state: the Guild this host joined, and its node id.

    Written back to ~/.niuu/config.yaml by `niuu join` (see
    ``cli.config.persist_guild_join``) and cleared by `niuu leave`. Both empty
    means this host has never joined a Guild.
    """

    url: str = Field(default="", description="Base URL of the Platform this host joined.")
    node_id: str = Field(
        default="", description="This host's node id, assigned by Guild at join time."
    )
    instance_id: str = Field(
        default="",
        description=(
            "This host's Forge instance id in that Guild, from the join or heartbeat "
            "response. Forge serves it at GET /api/v1/forge/guild."
        ),
    )
    instance_name: str = Field(default="", description="That instance's display name.")
    instance_slug: str = Field(default="", description="That instance's slug.")
    heartbeat_interval_seconds: float = Field(
        default=60.0,
        gt=0,
        description="How often `niuu guild heartbeat` re-signs and sends a presence heartbeat.",
    )


def _merge_identity_trust(
    current: AuthConfig, identity_trust: dict[str, Any]
) -> tuple[AuthConfig, str | None]:
    """Decide the ``host_auth`` to persist after `niuu join`.

    Returns ``(resulting_config, warning)``. When a warning is returned,
    ``resulting_config`` is ``current`` unchanged: the join itself still
    succeeded, but adopting Guild's identity trust was refused and the
    operator sees why. Never lowers or replaces this host's own auth mode,
    and never writes an ``AuthConfig`` this same reader could not parse back
    (that includes Guild's raw ``mode`` string — see below).
    """
    reported_mode = str(identity_trust.get("mode") or "none")
    reported_issuers_raw = identity_trust.get("issuers", []) or []

    # Guild's own "how do *I* verify humans" mode. 'envoy' means an Envoy
    # sidecar verifies OIDC in front of Guild — CLISettings.AuthConfig has no
    # 'envoy' mode (there is no Envoy on a bare mini/docker host), so the
    # local equivalent is in-process ('oidc') verification of the same
    # issuers, never the literal string 'envoy' written as a mode value
    # (AuthConfig.mode is Literal["none", "oidc"] and would fail to parse on
    # every later CLI invocation).
    if reported_mode in ("envoy", "oidc"):
        target_mode = "oidc"
    elif reported_mode == "none":
        target_mode = "none"
    else:
        return current, (
            f"Guild reported an unrecognized identity mode {reported_mode!r}; "
            "leaving this host's host_auth unchanged."
        )

    if current.mode == "oidc" and target_mode == "none":
        return current, (
            "This host already runs host_auth.mode: oidc, but the Guild it joined "
            "reports no identity verification (mode: none). Refusing to downgrade "
            "this host's own auth mode — edit host_auth.mode in ~/.niuu/config.yaml "
            "yourself if that is really intended."
        )

    if target_mode == "none":
        # current.mode is already 'none' here (the downgrade case returned
        # above), so there is nothing to change.
        return current, None

    try:
        reported_issuers = [OidcIssuerConfig(**item) for item in reported_issuers_raw]
    except (TypeError, ValidationError) as exc:
        return current, (
            f"Guild reported malformed OIDC issuers ({exc}); leaving this host's "
            "host_auth unchanged."
        )

    # Merge, never replace: keep every issuer this host already trusts and
    # add/update the ones Guild reports, keyed by issuer URL.
    merged_by_issuer = {issuer.issuer: issuer for issuer in current.oidc.issuers}
    for issuer in reported_issuers:
        merged_by_issuer[issuer.issuer] = issuer

    try:
        candidate = AuthConfig(
            mode="oidc",
            oidc=current.oidc.model_copy(update={"issuers": list(merged_by_issuer.values())}),
        )
    except ValidationError as exc:
        return current, (
            f"Adopting the Guild's identity trust would produce an invalid host_auth "
            f"config ({exc}); leaving this host's host_auth unchanged. Configure "
            "host_auth.oidc.issuers manually to enable in-process OIDC verification."
        )
    return candidate, None


def guild_instance_fields(instances: Any) -> dict[str, str] | None:
    """The ``instance_*`` fields of this host's Forge instance in a join or
    heartbeat response's ``instances``, or ``None`` when it offered none."""
    for item in instances or []:
        if isinstance(item, dict) and item.get("kind") == "volundr" and item.get("id"):
            return {
                "instance_id": str(item["id"]),
                "instance_name": str(item.get("name") or ""),
                "instance_slug": str(item.get("slug") or ""),
            }
    return None


def persist_guild_instance(instance: dict[str, str], *, config_file: Path | None = None) -> None:
    """Record this host's Forge instance in the Guild it joined (``guild.instance_*``).

    Forge reads the same file: it serves the instance at ``GET /api/v1/forge/guild``
    and stamps it on every notification.
    """
    import yaml

    target = config_file or config_paths()[0]
    existing: dict[str, Any] = {}
    if target.exists():
        existing = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    existing["guild"] = {**(existing.get("guild") or {}), **instance}
    target.write_text(yaml.safe_dump(existing, sort_keys=False), encoding="utf-8")


def persist_guild_join(
    *,
    url: str,
    node_id: str,
    instance: dict[str, str] | None = None,
    current_host_auth: AuthConfig | None = None,
    identity_trust: dict[str, Any] | None = None,
    config_file: Path | None = None,
) -> str | None:
    """Write ``guild.url``/``guild.node_id`` into the CLI's config.yaml.

    Merges into whatever config already exists rather than overwriting it —
    `niuu join` must not discard unrelated operator configuration.

    ``instance`` (from :func:`guild_instance_fields`) records this host's Forge
    instance in that Guild alongside them.

    ``identity_trust`` (the join response's ``identity`` field — Guild's own
    ``{mode, issuers}``) is merged into ``host_auth`` via
    ``_merge_identity_trust`` — joining adopts the shared IdP Guild itself
    trusts, but never at the cost of silently downgrading this host's own
    auth mode or writing a ``host_auth`` this same code could not read back.
    Returns a warning string when the identity trust could not be applied
    (the join/guild fields are still persisted); ``None`` on a clean apply
    or when no ``identity_trust`` was given.
    """
    import yaml

    target = config_file or config_paths()[0]
    target.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, Any] = {}
    if target.exists():
        existing = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    existing["guild"] = {"url": url, "node_id": node_id, **(instance or {})}

    warning = None
    if identity_trust is not None:
        current = current_host_auth if current_host_auth is not None else AuthConfig()
        resolved, warning = _merge_identity_trust(current, identity_trust)
        existing["host_auth"] = resolved.model_dump(mode="json")

    target.write_text(yaml.safe_dump(existing, sort_keys=False), encoding="utf-8")
    return warning


def clear_guild_join(*, config_file: Path | None = None) -> None:
    """Remove persisted `niuu join` state (`niuu leave`)."""
    persist_guild_join(url="", node_id="", config_file=config_file)


def persist_contexts(
    *,
    contexts: dict[str, ContextConfig] | None = None,
    active: str | None = None,
    config_file: Path | None = None,
) -> None:
    """Write ``contexts`` and/or the active ``context`` into the CLI's config.yaml.

    Merges into the existing file, as `niuu join` does, so unrelated configuration stays.
    """
    import yaml

    target = config_file or config_paths()[0]
    target.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, Any] = {}
    if target.exists():
        existing = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    if contexts is not None:
        existing["contexts"] = {
            name: context.model_dump(mode="json", exclude_defaults=True)
            for name, context in contexts.items()
        }
    if active is not None:
        existing["context"] = active
    target.write_text(yaml.safe_dump(existing, sort_keys=False), encoding="utf-8")


class CLISettings(BaseSettings):
    """Root configuration for the niuu CLI."""

    model_config = SettingsConfigDict(
        env_prefix="NIUU_",
        env_nested_delimiter="__",
        yaml_file_encoding="utf-8",
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        **kwargs: Any,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Resolve config paths at instantiation time (after --config callback)
        return (
            kwargs["init_settings"],
            kwargs["env_settings"],
            YamlConfigSettingsSource(
                settings_cls,
                yaml_file=[str(p) for p in config_paths()],
            ),
        )

    mode: str = Field(
        default="mini",
        description="Operating mode: 'mini', 'openshell', 'cluster', or 'docker'.",
    )
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    # Named host_auth, not auth: Ting's own Settings (src/ting/config.py) reads
    # a top-level `auth:` key from this SAME config.yaml/NIUU_CONFIG file for
    # its own, differently-shaped AuthConfig (adapter/kwargs/allow_anonymous_dev).
    # A shared `auth:` key would silently collide between the two schemas.
    host_auth: AuthConfig = Field(default_factory=AuthConfig)
    guild: GuildConfig = Field(default_factory=GuildConfig)
    pod_manager: PodManagerConfig = Field(default_factory=PodManagerConfig)
    mesh: MeshConfig = Field(default_factory=MeshConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    remote: RemoteConfig = Field(default_factory=RemoteConfig)
    residents: ResidentsConfig = Field(default_factory=ResidentsConfig)
    docker: DockerConfig = Field(default_factory=DockerConfig)
    plugins: PluginConfig = Field(default_factory=PluginConfig)
    services: ServiceConfig = Field(default_factory=ServiceConfig)
    bifrost: BifrostConfig = Field(default_factory=BifrostConfig)
    observability: CLIObservabilityConfig = Field(default_factory=CLIObservabilityConfig)
    compute: ComputeConfig | None = None
    hosts: HostsConfig = Field(default_factory=HostsConfig)
    local_memory: LocalMemoryConfig = Field(default_factory=LocalMemoryConfig)
    service_overrides: dict[str, PerServiceConfig] = Field(
        default_factory=dict,
        description="Per-service enabled/port overrides keyed by service name.",
    )
    tui: TUIConfig = Field(default_factory=TUIConfig)
    contexts: dict[str, ContextConfig] = Field(
        default_factory=dict,
        description=(
            "Named Niuu hosts (`niuu context add`). 'local', this machine's own server, "
            "is built in."
        ),
    )
    context: str = Field(
        default=LOCAL_CONTEXT,
        description="The active context's name (`niuu context use`, env NIUU_CONTEXT).",
    )
    version: str = Field(default="0.1.0")

    @model_validator(mode="after")
    def _context_names_are_valid(self) -> CLISettings:
        for name in self.contexts:
            try:
                validate_context_name(name)
            except ValueError as exc:
                raise ValueError(f"contexts.{name}: {exc}") from exc
        return self

    @model_validator(mode="after")
    def _docker_compute_uses_vm_pod_manager(self) -> CLISettings:
        if self.mode != "docker" or self.compute is None:
            return self
        expected = "volundr.adapters.outbound.vm_pod_manager.VmPodManager"
        if self.pod_manager.adapter != expected:
            raise ValueError(f"Docker compute requires pod_manager.adapter={expected}")
        kwargs = self.pod_manager.adapter_kwargs()
        if not str(kwargs.get("profile") or "").strip():
            raise ValueError("Docker compute requires pod_manager.profile")
        if kwargs.get("pool_id") != self.compute.pool_id:
            raise ValueError("Docker compute pool_id must match pod_manager.pool_id")
        if kwargs.get("max_machines") != self.compute.max_machines:
            raise ValueError("Docker compute max_machines must match pod_manager.max_machines")
        if self.compute.runtime is None:
            raise ValueError("Docker compute requires a runtime adapter")
        return self

    @model_validator(mode="after")
    def _hosts_pool_is_the_only_pool(self) -> CLISettings:
        if not self.hosts_active:
            return self
        if self.mode != "mini":
            raise ValueError(
                f"hosts.enabled is for mini mode; mode {self.mode!r} configures its "
                "compute pool under compute:"
            )
        if self.compute is not None:
            raise ValueError(
                "hosts.enabled and compute: both define this Forge's compute pool; "
                "remove compute:, or set hosts.enabled: false"
            )
        self.hosts.compute(platform_port=self.server.port)
        return self

    @property
    def hosts_active(self) -> bool:
        """Whether this Forge serves a pool of registered hosts (``hosts``)."""
        return self.hosts.active(self.mode, self.compute is not None)

    #: Plugins that do not yet go through any auth.mode-aware identity check
    #: (they trust x-auth-* headers, or accept requests unauthenticated,
    #: independently of IDENTITY__ADAPTER/AUTH_MODE) but default to enabled.
    #: An operator must explicitly disable each one to run auth.mode: oidc —
    #: oidc must not claim coverage a host does not actually have. Hardening
    #: any of these removes it from this list rather than adding an override.
    _OIDC_UNCOVERED_PLUGINS: ClassVar[dict[str, str]] = {
        "bifrost": (
            "Bifröst's own inbound auth now verifies bearer tokens correctly under "
            "oidc, but nothing yet supplies sessions or residents with a verifiable "
            "credential to send it: skuld.config.ModelGatewayConfig.token has no "
            "real default (it used to be the placeholder literal 'niuu-gateway', "
            "meaningful only because 'open' mode ignores it). Every model call "
            "routed through Bifröst — every session and resident — would get 401. "
            "Minting and "
            "threading a real per-session/per-resident PAT through both paths is "
            "tracked as follow-up work"
        ),
    }

    @model_validator(mode="after")
    def _oidc_covers_every_enabled_mount(self) -> CLISettings:
        if self.host_auth.mode != "oidc":
            return self
        for name, reason in self._OIDC_UNCOVERED_PLUGINS.items():
            if self.plugins.enabled.get(name, True):
                raise ValueError(
                    f"auth.mode: oidc is not enabled while the {name!r} plugin is "
                    f"active: {reason}. Set plugins.enabled.{name}: false until it is "
                    "hardened, or set auth.mode: none to be honest that this host "
                    "runs without authentication."
                )
        return self
