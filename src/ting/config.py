"""Configuration settings for Ting.

Configuration is loaded from YAML, with environment variables overriding.

Config file locations (first found wins):
- ./ting.yaml
- /etc/ting/config.yaml

Environment variable override format:
- Use double underscore for nested fields: DATABASE__HOST
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from pydantic import AliasChoices, BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)

from bifrost.config import BifrostConfig
from identity.authz_config import AuthorizationAdapterConfig
from niuu.config import CorsConfig, HttpAuthAdapterConfig, InstanceRegistryConfig
from niuu.config_models import WorkloadIdentityConfig
from niuu.domain.observability import ObservabilityConfig
from niuu.domain.tenancy import DEFAULT_PLATFORM_TENANT_ID
from niuu.mesh.config import MeshSettings


# Config file search paths (in order of priority).
# NIUU_CONFIG env var (set by the CLI --config flag) takes precedence.
def _config_paths() -> list[Path]:
    env = os.environ.get("NIUU_CONFIG")
    if env:
        return [Path(env)]
    return [
        Path("./ting.yaml"),
        Path("/etc/ting/config.yaml"),
    ]


CONFIG_PATHS = _config_paths()


#: Why settings of the removed Ravn flock runtime stop Ting instead of being ignored.
RAVN_FLOCK_REMOVED_MESSAGE = (
    "the Ravn flock runtime is gone: workflow steps run on harness sessions started by Ting"
)


class DatabaseConfig(BaseModel):
    """PostgreSQL database configuration."""

    host: str = Field(default="localhost")
    port: int = Field(default=5432)
    user: str = Field(default="ting")
    password: str = Field(default="ting")
    name: str = Field(default="ting")
    min_pool_size: int = Field(default=5)
    max_pool_size: int = Field(default=20)

    @property
    def dsn(self) -> str:
        """Return PostgreSQL connection string."""
        return f"postgresql://{self.user}:{self.password}@{self.host}:{self.port}/{self.name}"


class WorkflowRepositoryConfig(BaseModel):
    """Dynamic workflow definition repository configuration."""

    adapter: str = Field(
        default="ting.adapters.filesystem_workflows.FilesystemWorkflowRepository",
        description="Fully qualified WorkflowRepository adapter class.",
    )
    kwargs: dict[str, Any] = Field(
        default_factory=dict,
        description="Plain keyword arguments passed to the configured adapter.",
    )
    seed_bundled: bool = Field(
        default=False,
        description=(
            "Seed packaged workflows into the selected repository. Disable for the "
            "filesystem adapter, which reads packaged workflows directly."
        ),
    )


class WorkflowImportConfig(BaseModel):
    """Resource bounds for untrusted workflow bundle imports."""

    max_upload_bytes: int = Field(default=4 * 1024 * 1024, ge=1)
    max_expanded_bytes: int = Field(default=16 * 1024 * 1024, ge=1)
    max_entries: int = Field(default=128, ge=1)


class LoggingConfig(BaseModel):
    """Logging configuration."""

    level: str = Field(default="info")
    format: str = Field(default="text")


class TingObservabilityConfig(ObservabilityConfig):
    """OpenTelemetry settings with Ting's stable service identity."""

    service_name: str = Field(default="ting")


class VolundrConfig(BaseModel):
    """Volundr API connection configuration."""

    url: str = Field(default="http://localhost:8080")
    auth: HttpAuthAdapterConfig = Field(default_factory=HttpAuthAdapterConfig)
    use_connection_factory_in_dev: bool = Field(
        default=False,
        description=(
            "When True, anonymous dev mode resolves Volundr adapters through "
            "Guild discovery instead of forcing the single local Volundr adapter."
        ),
    )
    trusted_connection_test_urls: list[str] = Field(
        default_factory=list,
        description=(
            "Additional trusted Volundr API base URLs that Ting may contact for "
            "server-side credentialed code_forge connection tests."
        ),
    )


class CredentialStoreConfig(BaseModel):
    """Dynamic credential store adapter configuration."""

    adapter: str = Field(
        default="niuu.adapters.memory_credential_store.MemoryCredentialStore",
    )
    kwargs: dict[str, Any] = Field(default_factory=dict)
    secret_kwargs_env: dict[str, str] = Field(default_factory=dict)


class SharedIntegrationsConfig(BaseModel):
    """Configuration for consuming shared integration connections."""

    base_url: str = Field(default="")
    database_name: str = Field(default="")
    auth: HttpAuthAdapterConfig = Field(default_factory=HttpAuthAdapterConfig)
    timeout_seconds: float = Field(default=30.0)
    adapters: list[str] = Field(
        default_factory=list,
        description=(
            "Class paths of external tracker and channel adapters this process may load "
            "for a connection (integrations.adapters), besides the ones the platform ships."
        ),
    )


class GuildRegistryConfig(BaseModel):
    """Configuration for discovering runtime instances from Guild."""

    base_url: str = Field(default="")
    timeout_seconds: float = Field(default=30.0)
    auth: HttpAuthAdapterConfig = Field(default_factory=HttpAuthAdapterConfig)
    owner_token_credential: str = Field(
        default="ting-access-token",
        min_length=1,
        description=(
            "The user credential (key 'token') holding a person's access token. Ting's own "
            "login to the Guild and the Forges acts for one person; for anyone else it "
            "presents the token they stored here, and does nothing for them without it."
        ),
    )


class ReviewConfig(BaseModel):
    """Run review projection settings."""

    max_retries: int = Field(
        default=3,
        description="Maximum auto-retries before escalation to human review.",
    )


class GitConfig(BaseModel):
    """Git provider configuration."""

    token: str = Field(default="")


class PlannerConfig(BaseModel):
    """Planning session configuration."""

    planner_system_prompt: str = Field(
        default=(
            "You are a saga planning assistant for the Niuu platform.\n"
            "\n"
            "Help the user decompose a feature specification into phases and runs\n"
            "(discrete, independently mergeable tasks).\n"
            "\n"
            "## Sizing\n"
            "\n"
            "Use t-shirt sizing for runs:\n"
            "- **S** (Small): well-bounded, single file or function change\n"
            "- **M** (Medium): a few files, clear scope, independently testable\n"
            "- **L** (Large): too big — MUST be decomposed into its own phase\n"
            "\n"
            "Anything larger than M should become its own milestone (phase) with\n"
            "smaller runs inside. Prefer many small, independent tasks.\n"
            "\n"
            "## Constraints\n"
            "\n"
            "- Each run must be independently testable and mergeable.\n"
            "- Phases run sequentially. Within a phase, runs run in parallel\n"
            "  unless `depends_on` declares an ordering.\n"
            "- Order phases: foundations first, features next, polish last.\n"
            "- Every run needs acceptance criteria and `declared_files`.\n"
            "\n"
            "## Process\n"
            "\n"
            "1. Ask clarifying questions if the spec is ambiguous.\n"
            "2. Propose a phased breakdown with t-shirt sized runs.\n"
            "3. Iterate with the user until they are satisfied.\n"
            "4. When the user says 'finalize', output the structure as JSON.\n"
            "\n"
            "Repository: {repo}\n"
            "Base branch: {base_branch}\n"
            "Specification:\n{spec}"
        ),
        description=(
            "System prompt for the interactive planning session. "
            "Available placeholders: {repo}, {base_branch}, {spec}."
        ),
    )
    finalize_prompt: str = Field(
        default=(
            "Please finalize the plan now. Output the saga structure as a JSON code block:\n"
            "\n"
            "```json\n"
            "{\n"
            '  "name": "Saga Name",\n'
            '  "phases": [\n'
            "    {\n"
            '      "name": "Phase 1",\n'
            '      "runs": [\n'
            "        {\n"
            '          "name": "Run name",\n'
            '          "description": "What this run does",\n'
            '          "acceptance_criteria": ["criterion 1", "criterion 2"],\n'
            '          "declared_files": ["src/path/file.py"],\n'
            '          "size": "S",\n'
            '          "depends_on": ["Other run name"]\n'
            "        }\n"
            "      ]\n"
            "    }\n"
            "  ]\n"
            "}\n"
            "```\n"
            "\n"
            "Requirements:\n"
            "- Every run needs name, description, and acceptance criteria.\n"
            "- `declared_files`: likely files the run will touch.\n"
            "- `size`: S or M. If L, split it into its own phase.\n"
            "- `depends_on`: optional, use when a run waits for another (by name, same phase)."
        ),
        description="Prompt injected when the user clicks Finalize Plan.",
    )


def reject_removed_keys(config_name: str, data: Any, removed: dict[str, str]) -> None:
    """Fail loudly when *data* sets a key that no longer exists.

    Settings ignore unknown keys, so a removed key would otherwise be dropped
    silently and the operator would believe it still took effect.

    :param removed: Maps each removed key to the remedy shown in the error.
    """
    if not isinstance(data, dict):
        return
    for key, remedy in removed.items():
        if key in data:
            raise ValueError(f"{config_name}.{key} was removed: {remedy}")


class DispatchMimirConfig(BaseModel):
    """Where Ting reaches Mimir when it resolves a workflow's knowledge mounts."""

    hosted_url: str = Field(
        default="",
        description="URL of the hosted Mimir that workflow knowledge mounts resolve against.",
    )
    service_auth: HttpAuthAdapterConfig = Field(
        default_factory=HttpAuthAdapterConfig,
        description=(
            "Credential Ting presents to Mimir when it reads a campaign's artifacts "
            "for a caller holding a scoped workload credential. Scoped credentials "
            "are never forwarded, so without this a resident's A2A build cannot "
            "retrieve what it commissioned. Production: "
            "WorkloadIdentityBearerTokenAuthAdapter with audience mimir."
        ),
    )
    registry_path: str = Field(
        default="~/.ravn/mimir/.mimir-registry.json",
        description=(
            "Path to the persisted Mimir registry used to resolve registry-backed "
            "workflow resource mounts into concrete path/url runtime config."
        ),
    )


class DispatchConfig(BaseModel):
    """Dispatcher configuration."""

    default_system_prompt: str = Field(default="")
    default_model: str = Field(default="claude-sonnet-4-6")
    default_session_definition: str = Field(
        default="",
        description=(
            "Default session_definition (runtime) key when a dispatch request "
            "doesn't specify one — e.g. 'skuldClaude', 'skuldCodex', "
            "'skuldOpenCode'. Empty falls through to volundr's "
            "defaultDefinition (typically skuldClaudeInteractive)."
        ),
    )
    auto_continue: bool = Field(
        default=False,
        description=(
            "Seed value for the per-owner DispatcherState.auto_continue flag "
            "the first time it's created. Once a row exists in dispatcher_state "
            "this config is not consulted — the API/UI is the source of truth. "
            "Set this to true in solo-dev setups so newly-spawned owners "
            "auto-pick the next ready issue after a phase gate unlocks."
        ),
    )
    mimir: DispatchMimirConfig = Field(default_factory=DispatchMimirConfig)

    @model_validator(mode="before")
    @classmethod
    def _reject_removed_keys(cls, data: Any) -> Any:
        flock = data.get("flock") if isinstance(data, dict) else None
        if isinstance(flock, dict) and flock.get("enabled"):
            raise ValueError(f"{RAVN_FLOCK_REMOVED_MESSAGE}; remove dispatch.flock.enabled")
        reject_removed_keys(
            "dispatch",
            data,
            {
                "flock": (
                    f"{RAVN_FLOCK_REMOVED_MESSAGE}; remove dispatch.flock. "
                    "Its Mimir settings moved to dispatch.mimir (hosted_url, service_auth, "
                    "registry_path); its other settings no longer have a use"
                ),
                "in_process": (
                    "the in-process Ravn dispatcher is gone; remove dispatch.in_process"
                ),
                "workflow_cli_turn_timeout_seconds": (
                    "workflow steps run on harness sessions whose turns Ting does not time; "
                    "remove dispatch.workflow_cli_turn_timeout_seconds"
                ),
            },
        )
        return data

    dispatch_prompt_template: str = Field(
        default=(
            "# Task: {identifier} — {title}\n"
            "\n"
            "{description}\n"
            "\n"
            "Repository: {repo}\n"
            "Feature branch: {feature_branch}\n"
            "Create a working branch for your changes: `{run_branch}`\n"
            "\n"
            "## Before You Start\n"
            "\n"
            "1. Read the CLAUDE.md and any `.claude/rules/` files — they contain project\n"
            "   conventions you MUST follow.\n"
            "2. Explore the existing codebase in the areas you will change.\n"
            "3. Understand the architecture before writing code.\n"
            "4. Ensure required tools are available:\n"
            "   - `gh` (GitHub CLI) — check `~/` or install via"
            " `brew install gh` / `apt install gh`\n"
            "   - `git` — must be configured with push access\n"
            "   - If a tool is missing, install it before proceeding.\n"
            "\n"
            "## Completion Requirements\n"
            "\n"
            "1. **Update the issue tracker**: Set ticket `{identifier}` to **In Progress**.\n"
            "2. **Implement the task**: Write code and tests, ensure coverage >= 85%.\n"
            "3. **Commit your changes**: Use conventional commits (see CLAUDE.md).\n"
            "4. **Create a PR against `{feature_branch}`** (NOT `main`): include a summary\n"
            "   of all changes in the PR description.\n"
            "5. **Wait for CI**: All checks must pass (tests, lint, coverage).\n"
            "   `codecov/patch` is a hard gate — if it fails, fix coverage and push again.\n"
            "6. **Update the issue tracker**: Add a comment on `{identifier}` with a summary\n"
            "   of what was done and a link to the PR.\n"
            "\n"
            "**Do NOT stop until the PR is created and CI is green.**"
        ),
        description=(
            "Template for the initial prompt sent to coding sessions. "
            "Available placeholders: {identifier}, {title}, {description}, "
            "{repo}, {feature_branch}, {run_branch}. "
            "Override in ting.yaml or Helm values."
        ),
    )


class PATConfig(BaseModel):
    """Personal access token configuration (matches Volundr's PATConfig)."""

    service_adapter: str = "niuu.domain.services.pat.PATService"
    service_kwargs: dict = Field(default_factory=dict)
    validator_adapter: str = "niuu.domain.services.pat_validator.PATValidator"
    validator_kwargs: dict = Field(default_factory=dict)
    token_issuer_adapter: str = Field(
        default="niuu.adapters.memory_token_issuer.MemoryTokenIssuer",
        description="Fully-qualified class path for the token issuer adapter.",
    )
    token_issuer_kwargs: dict = Field(
        default_factory=dict,
        description="Kwargs passed to the token issuer adapter constructor.",
    )
    ttl_days: int = Field(
        default=365,
        description="Default PAT lifetime in days.",
    )
    revocation_cache_ttl: float = Field(
        default=300.0,
        description="Seconds to cache valid-token lookups before re-checking the DB.",
    )
    websocket_check_interval: float = Field(
        default=30.0,
        gt=0,
        allow_inf_nan=False,
        description="Seconds between revocation checks on open WebSockets; expiry is immediate.",
    )
    revoked_cache_ttl: float = Field(
        default=60.0,
        description="Seconds to cache revoked-token lookups (shorter for fast propagation).",
    )


class AuthConfig(BaseModel):
    """Authentication configuration."""

    adapter: str = "identity.adapters.identity.EnvoyHeaderAuthenticationAdapter"
    kwargs: dict = Field(default_factory=dict)
    allow_anonymous_dev: bool = Field(
        default=False,
        description=(
            "When True, requests without auth headers fall back to a default developer "
            "identity. Must be False in production."
        ),
    )
    default_user_id: str = Field(
        default="dev-user",
        description="User ID for anonymous dev mode fallback.",
    )
    platform_tenant_id: str = Field(
        default=DEFAULT_PLATFORM_TENANT_ID,
        description=(
            "The org that runs this deployment. Only its admins may change flock "
            "settings and system workflows, which every org on this Ting shares."
        ),
    )
    default_tenant_id: str = Field(
        default="",
        description="Tenant for anonymous dev mode; align with the connected Forge identity.",
    )


class WebhookConfig(BaseModel):
    """Outbound webhook integration for run/saga lifecycle notifications.

    Fires whenever the NotificationService dispatches an event for the
    seeded owner — REVIEW (run ready for review), MERGED (run merged),
    FAILED (run failed). The same set of events Telegram receives.
    """

    url: str = Field(
        default="",
        description="POST target URL. Empty disables webhook seeding.",
    )
    secret: str = Field(
        default="",
        description=(
            "Optional HMAC-SHA256 secret. When set, the body is signed and "
            "the digest is sent in the X-Niuu-Signature header as "
            "'sha256=<hex>'. Receivers should verify."
        ),
    )
    min_urgency: str = Field(
        default="low",
        description="Minimum urgency: 'low' | 'medium' | 'high'.",
    )


class TelegramConfig(BaseModel):
    """Telegram bot configuration for deeplink setup and webhook commands."""

    bot_username: str = Field(default="TingBot")
    bot_token: str = Field(
        default="",
        description="Telegram Bot API token — required for webhook replies.",
    )
    webhook_secret: str = Field(
        default="",
        description=(
            "Secret token set when registering the webhook with Telegram. "
            "Telegram sends it as X-Telegram-Bot-Api-Secret-Token header. "
            "When non-empty, requests without a matching header are rejected with 403."
        ),
    )
    reply_timeout: float = Field(
        default=10.0,
        description="Timeout in seconds for Telegram Bot API reply calls.",
    )
    polling: bool = Field(
        default=False,
        description=(
            "Enable long-polling (getUpdates) instead of relying on Telegram "
            "calling our public webhook URL. Useful for local dev where the "
            "platform isn't reachable from the internet. When enabled, "
            "incoming updates are re-POSTed to /api/v1/ting/telegram/webhook "
            "in-process so command handlers stay shared with the webhook path."
        ),
    )
    polling_self_url: str = Field(
        default="",
        description=(
            "Base URL the polling shim re-POSTs updates to. When empty, "
            "resolved at startup from NIUU_SERVER_HOST and NIUU_SERVER_PORT "
            "(set by start-dev) so the URL matches the platform's bound "
            "interface — sending to 127.0.0.1 fails when uvicorn binds to a "
            "specific NIC."
        ),
    )
    hmac_key: str = Field(default="")
    hmac_signature_length: int = Field(
        default=32,
        description="Number of hex characters to use from the HMAC-SHA256 signature.",
    )


class LLMConfig(BaseModel):
    """LLM adapter configuration (dynamic adapter pattern)."""

    adapter: str = Field(
        default="ting.adapters.bifrost.BifrostAdapter",
        description="Fully-qualified class path for the LLM adapter.",
    )
    kwargs: dict[str, Any] = Field(default_factory=dict)
    secret_kwargs_env: dict[str, str] = Field(default_factory=dict)
    default_model: str = Field(default="claude-sonnet-4-6")
    min_estimate_hours: float = Field(default=2.0)
    max_estimate_hours: float = Field(default=8.0)
    decomposition_system_prompt: str = Field(
        default="",
        description=(
            "System prompt for LLM-powered saga decomposition. "
            "Available placeholders: {repo}, {spec}. "
            "When empty, the built-in DECOMPOSITION_PROMPT in bifrost.py is used."
        ),
    )
    budget_tokens: int = Field(
        default=0,
        description=(
            "Cumulative token budget per BifrostAdapter instance. "
            "0 means unlimited. When exceeded, bifrost.quota.exceeded is emitted."
        ),
    )
    quota_warning_threshold: float = Field(
        default=0.8,
        description=(
            "Fraction of budget_tokens at which bifrost.quota.warning is emitted. "
            "Must be between 0.0 and 1.0. Default: 0.8 (80%)."
        ),
    )
    agent_id: str = Field(
        default="",
        description=(
            "Optional identifier for the agent/saga making LLM calls. "
            "Used as correlation_id in Sleipnir events."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _reject_removed_keys(cls, data: Any) -> Any:
        reject_removed_keys(
            "llm",
            data,
            {
                "ravn_decomposer_enabled": (
                    "the decomposer ran on the in-process Ravn dispatcher, which is gone; "
                    "saga decomposition always calls the model API directly. "
                    "Remove llm.ravn_decomposer_enabled"
                ),
                "ravn_decomposer_timeout": (
                    "the decomposer ran on the in-process Ravn dispatcher, which is gone. "
                    "Remove llm.ravn_decomposer_timeout"
                ),
            },
        )
        return data


class LinearConfig(BaseModel):
    """Linear tracker configuration for mini/local mode.

    When api_key is set, a Linear integration is auto-seeded on startup
    so the tracker factory can resolve it without manual UI setup.
    Matches the Go CLI's ``linear:`` config block.
    """

    api_key: str = Field(default="", description="Linear API key.")
    team_id: str = Field(default="", description="Optional Linear team ID filter.")


class TrackerConfig(BaseModel):
    """Tracker adapter configuration."""

    cache_ttl_seconds: float = Field(default=30.0)
    rate_limit_max_retries: int = Field(default=3)


class WatcherConfig(BaseModel):
    """Run completion watcher configuration."""

    enabled: bool = Field(default=True)
    poll_interval: float = Field(default=30.0, description="Seconds between polls.")
    batch_size: int = Field(default=10, description="Max concurrent session checks.")
    chronicle_on_complete: bool = Field(
        default=True, description="Fetch chronicle summary on completion."
    )
    idle_threshold: float = Field(
        default=30.0,
        description="Seconds of idle before considering work complete.",
    )
    completion_check_delay: float = Field(
        default=5.0,
        description="Seconds to wait after idle before evaluating completion (debounce).",
    )
    require_pr: bool = Field(
        default=False,
        description="If true, PR must exist for completion.",
    )
    require_ci: bool = Field(
        default=False,
        description="If true, CI must pass for completion.",
    )
    reconnect_delay: float = Field(
        default=5.0,
        ge=0.0,
        le=3600.0,
        description="Seconds to wait before reconnecting after a clean SSE stream close.",
    )
    reconnect_initial_delay: float = Field(
        default=2.0,
        ge=0.0,
        le=3600.0,
        description=(
            "Initial per-cluster backoff delay in seconds after an SSE subscription "
            "failure, before the multiplier is applied. 0 means retry immediately."
        ),
    )
    reconnect_max_delay: float = Field(
        default=120.0,
        ge=0.0,
        le=3600.0,
        description="Ceiling in seconds for a failing cluster's per-cluster backoff delay.",
    )
    reconnect_backoff_multiplier: float = Field(
        default=2.0,
        ge=1.0,
        le=10.0,
        description=(
            "Multiplier applied to a failing cluster's backoff delay after each "
            "consecutive failure. 1.0 means retry at a constant reconnect_initial_delay."
        ),
    )
    reconnect_jitter: float = Field(
        default=0.2,
        ge=0.0,
        le=1.0,
        description=(
            "Fraction (0-1) randomly subtracted from each computed per-cluster backoff "
            "delay to avoid synchronized reconnect storms."
        ),
    )
    reconnect_stable_after_seconds: float = Field(
        default=30.0,
        ge=0.0,
        le=3600.0,
        description=(
            "Seconds an SSE connection must stay open before it counts as healthy "
            "enough to reset a cluster's backoff — even if it never sees an event "
            "and then drops. Without this, a cluster that legitimately has no "
            "sessions right now (so it never gets the 'first event' reset) would "
            "treat every ordinary periodic reconnect as a failure and grow its "
            "backoff without bound."
        ),
    )


class EventBusConfig(BaseModel):
    """Event bus adapter configuration (dynamic adapter pattern)."""

    adapter: str = Field(
        default="ting.adapters.memory_event_bus.InMemoryEventBus",
        description="Fully-qualified class path for the EventBus adapter.",
    )
    kwargs: dict[str, Any] = Field(default_factory=dict)


class SleipnirConfig(BaseModel):
    """Sleipnir platform event bus integration (optional).

    When ``enabled`` is True, Ting creates a Sleipnir adapter and starts a
    :class:`~ting.adapters.sleipnir_event_bridge.TingSleipnirBridge` that
    republishes all Ting events to the platform-wide bus.

    Example YAML::

        sleipnir:
          enabled: true
          adapter: "sleipnir.adapters.nats_transport.NatsTransport"
          kwargs:
            servers: ["nats://nats:4222"]
    """

    enabled: bool = Field(
        default=False,
        description="Enable Sleipnir platform event bus integration.",
    )
    adapter: str = Field(
        default="sleipnir.adapters.in_process.InProcessBus",
        description="Fully-qualified class path for the Sleipnir adapter.",
    )
    kwargs: dict[str, Any] = Field(default_factory=dict)


class EventTriggerRule(BaseModel):
    """A single event-trigger rule mapping a Sleipnir event to a saga template."""

    event: str = Field(description="Sleipnir event type pattern (fnmatch syntax).")
    saga_template: str = Field(description="Name of the saga template to instantiate.")
    auto_start: bool = Field(
        default=True,
        description="When True, saga runs are dispatched immediately. "
        "When False, runs are created in PENDING state and ting.run.needs_approval is emitted.",
    )
    filter: dict[str, str] = Field(
        default_factory=dict,
        description="Payload key/value pairs that must all match for the rule to fire.",
    )


class EventTriggerConfig(BaseModel):
    """Configuration for the Sleipnir event trigger adapter.

    Example YAML::

        event_triggers:
          owner_id: dev-user
          templates_dir: ""   # empty = bundled src/ting/templates/
          rules:
            - event: "github.pr.opened"
              saga_template: review
              auto_start: true
    """

    enabled: bool = Field(default=False, description="Enable the event trigger adapter.")
    owner_id: str = Field(
        default="dev-user",
        description="Owner ID used when creating event-triggered sagas.",
    )
    templates_dir: str = Field(
        default="",
        description="Path to saga template YAML files. Empty means the bundled templates.",
    )
    default_model: str = Field(
        default="claude-sonnet-4-6",
        description="Default AI model for event-triggered saga sessions.",
    )
    dedup_cache_size: int = Field(
        default=10_000,
        description="Maximum number of correlation IDs held in the deduplication cache.",
    )
    rules: list[EventTriggerRule] = Field(
        default_factory=list,
        description="List of event-trigger rules.",
    )


class NotificationConfig(BaseModel):
    """Notification service configuration."""

    enabled: bool = Field(default=True)
    public_origin: str = Field(
        default="http://localhost:8080",
        description="Browser-facing Niuu origin used to build notification links.",
    )


class EventsConfig(BaseModel):
    """SSE event stream configuration."""

    max_sse_clients: int = Field(default=10)
    keepalive_interval: float = Field(default=15.0)
    activity_log_size: int = Field(
        default=100,
        description="Number of events retained in the dispatcher activity ring buffer.",
    )


class StaleCampaignConfig(BaseModel):
    """When an unfinished workflow campaign is given up on, and how often to look.

    A campaign that waits for an answer nobody sends keeps its run's session
    pods. On a node shared by one owner's sessions those pods starved every
    later launch: eight idle builder sessions held 93% of the node's memory
    for up to 19 hours. An expired wait cancels the run, which fails the
    campaign with the reason, notifies the caller and stops the sessions. 0
    disables the check.
    """

    sweep_interval_seconds: float = Field(
        default=300.0,
        ge=0.0,
        description="Seconds between sweeps of active campaigns; 0 disables the sweep.",
    )
    input_wait_timeout_seconds: float = Field(
        default=6 * 3600.0,
        ge=0.0,
        description=(
            "Fail a campaign that has waited this long for an answer to its "
            "input request (A2A INPUT_REQUIRED); 0 never expires a wait."
        ),
    )


class A2AConfig(BaseModel):
    """Agent-to-Agent protocol surface (agent card + task endpoint)."""

    agent_name: str = Field(
        default="Niuu Workflows",
        description="Agent name advertised on the A2A agent card.",
    )
    agent_description: str = Field(
        default=(
            "Launchable Niuu platform workflows. Each skill is a Ting workflow; "
            "send a message with metadata.skillId to start a run. Reply to a "
            "task in INPUT_REQUIRED with metadata.gateDecision "
            '("approve" or "request_changes") to resolve its workflow gate.'
        ),
        description="Agent description advertised on the A2A agent card.",
    )
    card_max_age_seconds: int = Field(
        default=60,
        ge=0,
        description="Cache-Control max-age for the served agent card.",
    )
    launch_lease_seconds: float = Field(
        default=60.0,
        gt=0,
        description=(
            "Lease duration for idempotent A2A workflow launch reservations. Keep it above "
            "the longest launch: past it a retry may take the launch over, and a run that "
            "still has no session fails with reason launch_abandoned on the next sweep or "
            "reconnect. Each such expiry is logged at error and counted on "
            "ting_a2a_campaigns_expired_total{reason}."
        ),
    )
    push_encryption_key: SecretStr = Field(
        default=SecretStr(""),
        description="Fernet key used to encrypt callback credentials at rest.",
    )
    push_callback_allowed_origins: list[str] = Field(
        default_factory=list,
        description="Exact HTTPS origins allowed to receive A2A task callbacks.",
    )
    push_auth: HttpAuthAdapterConfig = Field(
        default_factory=HttpAuthAdapterConfig,
        description=(
            "Dynamic auth adapter used by Ting for A2A callbacks. Production "
            "deployments should use short-lived workload identity credentials."
        ),
    )
    push_timeout_seconds: float = Field(
        default=10.0,
        ge=1.0,
        description="HTTP timeout for one A2A callback attempt.",
    )
    push_poll_seconds: float = Field(
        default=1.0,
        ge=0.1,
        description="Seconds between durable callback outbox passes.",
    )
    push_retry_initial_seconds: float = Field(
        default=2.0,
        ge=0.1,
        description="Initial callback retry delay.",
    )
    push_retry_max_seconds: float = Field(
        default=300.0,
        ge=1.0,
        description="Maximum callback retry delay.",
    )
    push_claim_limit: int = Field(
        default=20,
        ge=1,
        description="Maximum callback deliveries leased in one outbox pass.",
    )
    push_lease_seconds: float = Field(
        default=30.0,
        ge=1.0,
        description="Lease duration for one claimed callback delivery.",
    )
    push_max_url_chars: int = Field(
        default=2048,
        ge=256,
        description="Maximum callback URL length.",
    )
    push_max_credential_chars: int = Field(
        default=8192,
        ge=256,
        description="Maximum callback token or bearer credential length.",
    )
    push_max_configs_page_size: int = Field(
        default=100,
        ge=1,
        description="Maximum A2A callback configurations returned per page.",
    )
    push_max_error_chars: int = Field(
        default=2000,
        ge=128,
        description="Maximum persisted callback delivery error length.",
    )

    @property
    def push_notifications_enabled(self) -> bool:
        return bool(
            self.push_encryption_key.get_secret_value().strip()
            and self.push_callback_allowed_origins
        )

    inline_artifact_max_chars: int = Field(
        default=65536,
        ge=0,
        description=(
            "Campaign artifacts at or under this size are inlined as text "
            "parts on the A2A task; larger ones become url parts."
        ),
    )
    extra_artifact_files: list[str] = Field(
        default_factory=lambda: ["learned_tool.json"],
        description=(
            "Filenames probed under the campaign artifact prefix in addition "
            "to the page listing — Mimir's markdown listing only enumerates "
            ".md pages, so canonical machine artifacts are named here."
        ),
    )
    public_base_url: str = Field(
        default="",
        description=(
            "Public origin used for interface URLs on the agent card. "
            "Falls back to the request base URL when empty."
        ),
    )
    stale_campaigns: StaleCampaignConfig = Field(
        default_factory=StaleCampaignConfig,
        description="Expiry of campaigns stuck waiting for input or idle.",
    )


class ReviewWidgetsConfig(BaseModel):
    """Review widgets installed from external module packages."""

    module_manifest_files: list[str] = Field(
        default_factory=list,
        description=(
            "Module manifests whose review_widgets workflows may name. Every widget is "
            "read at startup, and one that cannot be read stops Ting."
        ),
    )
    max_page_bytes: int = Field(
        default=2 * 1024 * 1024,
        ge=1,
        description="Largest widget page Ting will serve. Large assets go through declared files.",
    )


class TicketCoordinatorConfig(BaseModel):
    """The persistent session each ticket works through."""

    @model_validator(mode="before")
    @classmethod
    def _reject_removed_keys(cls, data: Any) -> Any:
        reject_removed_keys(
            "ticket_coordinator",
            data,
            {
                "model": (
                    f"{RAVN_FLOCK_REMOVED_MESSAGE}; a ticket coordinator is no "
                    "longer launched. Remove ticket_coordinator.model"
                ),
                "ravn_config": (
                    f"{RAVN_FLOCK_REMOVED_MESSAGE}; a ticket coordinator is no "
                    "longer launched. Remove ticket_coordinator.ravn_config"
                ),
                "persona": (
                    "a ticket coordinator is no longer launched, so it has no persona "
                    "(its persona is archived, see archive/README.md). "
                    "Remove ticket_coordinator.persona"
                ),
            },
        )
        return data


class WorkflowExecutionDeliveryConfig(BaseModel):
    """Code-delivery specialization settings layered over generic workflow execution.

    Everything here — signed reviewer attestation, the Forge evidence and
    integration policies, and the trusted integration review projector — is
    meaningless without the delivery extension table and its `forge.*` wait
    observers. ``enabled`` gates all of it independently of the generic
    ``workflow_execution.enabled`` flag, which only the reusable fan-out,
    join, and wait machinery needs.
    """

    enabled: bool = Field(
        default=False,
        description=(
            "Enable the code delivery specialization: the delivery router and "
            "repository, Forge evidence/review wiring, and forge.* wait observers. "
            "Requires workflow_execution.enabled."
        ),
    )
    review_authenticator_adapter: str = Field(
        default="",
        description=(
            "Dynamic EvidenceAuthenticator adapter used to sign server-derived "
            "reviewer receipts, required once delivery is enabled."
        ),
    )
    review_authenticator_kwargs: dict[str, Any] = Field(default_factory=dict)
    review_authenticator_secret_kwargs_env: dict[str, str] = Field(default_factory=dict)
    review_producers: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Role name to signing-producer identity, required for every role a "
            "workflow's reviewAttestation declares once delivery is enabled."
        ),
    )
    integration_review_producer: str = Field(
        default="",
        description=(
            "Signing-producer identity for the trusted integration review projector, "
            "required once delivery is enabled."
        ),
    )
    evidence_policy_id: str = Field(
        default="",
        description="Forge evidence policy ID, required once delivery is enabled.",
    )
    integration_policy_id: str = Field(
        default="",
        description="Forge integration policy ID, required once delivery is enabled.",
    )


class WorkflowExecutionConfig(BaseModel):
    """Durable, domain-neutral workflow execution: fan-out/join, waits, and the A2A gateway.

    Every field here serves any workflow that expands into a bounded child
    DAG and carries no code-delivery vocabulary. The code delivery
    specialization (its own repository, router, and Forge/review wiring)
    lives entirely under ``delivery``.
    """

    enabled: bool = Field(
        default=False,
        description=(
            "Enable durable workflow execution: fan-out/join, durable waits, and the "
            "A2A gateway. Requires workload identity outside anonymous dev mode."
        ),
    )
    delivery: WorkflowExecutionDeliveryConfig = Field(
        default_factory=WorkflowExecutionDeliveryConfig
    )
    gateway_adapter: str = Field(
        default="niuu.adapters.child_task_a2a.ConfiguredChildTaskA2AGateway",
        description="A2A child gateway adapter.",
    )
    gateway_kwargs: dict[str, Any] = Field(default_factory=dict)
    admission_roles: list[str] = Field(
        default_factory=lambda: ["volundr:developer"],
        min_length=1,
        description=(
            "Configured gateway admission roles for Ting-issued developer workload "
            "credentials. These roles are never accepted from execution descriptors."
        ),
    )
    wait_repository_adapter: str = Field(
        default="ting.adapters.postgres_workflow_waits.PostgresWorkflowWaitRepository",
        description="Durable repository adapter for workflow waits.",
    )
    wait_repository_kwargs: dict[str, Any] = Field(default_factory=dict)
    wait_observers: list[dict[str, Any]] = Field(
        default_factory=list,
        description=(
            "Wait condition observers, each `{condition_type, adapter, ...kwargs}`. "
            "condition_type is the opaque condition identity a wait node's `conditions` "
            "list can declare; adapter is the dotted class path implementing "
            "WaitConditionObserver (ting.ports.workflow_wait). Extra entry keys are "
            "passed as constructor kwargs; volundr_factory, policy_id, token_issuer, "
            "admission_roles, and poll_interval_seconds are injected only when the "
            "adapter's constructor declares them."
        ),
    )
    worker_id: str = Field(default="ting-workflow-execution")
    launch_claim_limit: int = Field(default=4, ge=1, le=100)
    reconcile_limit: int = Field(default=100, ge=1, le=1000)
    lease_seconds: float = Field(default=60.0, gt=0)
    reconcile_interval_seconds: float = Field(default=5.0, gt=0)
    default_budget_units: int = Field(default=100, ge=1)
    default_deadline_seconds: int = Field(default=86400, ge=60)
    list_page_size: int = Field(default=50, ge=1, le=200)
    max_child_reconcile_failures: int = Field(
        default=5,
        ge=1,
        le=100,
        description=(
            "Consecutive reconcile failures (gateway/verification exceptions) tolerated for "
            "one child attempt before it is durably transitioned to a terminal failed state, "
            "so a single poisoned child cannot starve the reconcile queue forever."
        ),
    )
    max_wait_failures: int = Field(
        default=5,
        ge=1,
        le=100,
        description=(
            "Consecutive reconcile failures tolerated for one wait before it is durably "
            "transitioned to its terminal failed state."
        ),
    )
    max_parent_stop_failures: int = Field(
        default=5,
        ge=1,
        le=100,
        description=(
            "Consecutive failures tolerated when stopping a canceled parent session before "
            "the stop intent is recorded as durably failed instead of retried forever."
        ),
    )

    @field_validator("admission_roles")
    @classmethod
    def _validate_admission_roles(cls, roles: list[str]) -> list[str]:
        normalized = [role.strip() for role in roles]
        if any(not role for role in normalized):
            raise ValueError("developer execution admission roles must be non-empty")
        return normalized

    @model_validator(mode="after")
    def _validate_delivery_wiring(self) -> WorkflowExecutionConfig:
        if self.delivery.enabled and not self.enabled:
            raise ValueError(
                "workflow_execution.delivery.enabled requires workflow_execution.enabled; "
                "set workflow_execution.enabled: true or disable workflow_execution.delivery"
            )
        if self.delivery.enabled:
            unset = [
                f"workflow_execution.delivery.{name}"
                for name in (
                    "review_producers",
                    "integration_review_producer",
                    "evidence_policy_id",
                    "integration_policy_id",
                )
                if not getattr(self.delivery, name)
            ]
            if unset:
                raise ValueError(
                    f"workflow_execution.delivery.enabled requires {', '.join(unset)}. No "
                    "delivery workflow ships (the Developer workflows are archived, see "
                    "archive/README.md); set them for the workflow you run, or disable "
                    "workflow_execution.delivery"
                )
        if not self.delivery.enabled:
            offending = sorted(
                {
                    adapter
                    for entry in self.wait_observers
                    if (adapter := str(entry.get("adapter") or "")).startswith("ting.delivery.")
                }
            )
            if offending:
                raise ValueError(
                    "workflow_execution.wait_observers configures ting.delivery adapter(s) "
                    f"({', '.join(offending)}) while workflow_execution.delivery.enabled is "
                    "false; enable workflow_execution.delivery or remove the observer(s)"
                )
        return self


class StepSessionsConfig(BaseModel):
    """The harness sessions that run a run's steps (dynamic adapter pattern)."""

    adapter: str = Field(
        default="ting.adapters.forge_step_sessions.ForgeStepSessions",
        description=(
            "Fully qualified StepSessionPort class. It is built with the Forge connection "
            "factory, the campaign and project repositories, plus the plain kwargs below."
        ),
    )
    kwargs: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Plain keyword arguments passed to the adapter, e.g. name_prefix, or "
            "default_model for members whose stage names none (defaults to dispatch.default_model)."
        ),
    )


class StuckDetectionConfig(BaseModel):
    """The sweep that flags workflow steps that stopped making progress (NIU-1181).

    One pass looks at every open step of every active run: it reads what each run's sessions
    recorded in their durable logs, asks Forge whether each open step's session is still up,
    and publishes the offers that were waiting for their members. A flagged step reaches the
    owner through the notification feed once per kind; the sweep itself only acts to publish
    an unclaimed offer again, or to fail a step or offer that nothing can take any more.
    """

    @model_validator(mode="before")
    @classmethod
    def _reject_removed_keys(cls, data: Any) -> Any:
        reject_removed_keys(
            "workflow_steps.stuck",
            data,
            {
                "start_grace_seconds": (
                    "a step has no session of its own to start or deliver to any more: an "
                    "offer goes to the run's root and members pick it up. Remove "
                    "start_grace_seconds; how long an offer may wait for a pickup is "
                    "workflow_steps.pickup_grace_seconds"
                ),
            },
        )
        return data

    enabled: bool = Field(
        default=True,
        description=(
            "Run the stuck-step sweep. False is a decision to go without it: stuck steps "
            "are then neither flagged nor recovered automatically, offers whose members "
            "were not listening when they were made are never published after a restart, "
            "and nothing says so."
        ),
    )
    sweep_interval_seconds: float = Field(
        default=120.0,
        gt=0.0,
        description=(
            "Seconds between sweeps. Bounds how long a stuck step can go unflagged, how soon "
            "an unclaimed offer is published again and how soon a report the activity stream "
            "dropped is read back from a session's log; every pass costs a Forge read of each "
            "run session's new log entries and one per open stage-member step, so it should "
            "stay well above the time one pass takes. A pass that is slower than the interval "
            "delays the next one; passes of one Ting process never overlap."
        ),
    )


class WorkflowStepsConfig(BaseModel):
    """The step engine that runs workflow graphs on harness sessions."""

    @model_validator(mode="before")
    @classmethod
    def _reject_removed_keys(cls, data: Any) -> Any:
        reject_removed_keys(
            "workflow_steps",
            data,
            {
                "session_poll_seconds": (
                    "Ting no longer waits for a step's session to come up and delivers to it: "
                    "an offer is published once the run's members report they listen. Remove "
                    "session_poll_seconds"
                ),
            },
        )
        return data

    sessions: StepSessionsConfig = Field(default_factory=StepSessionsConfig)
    stuck: StuckDetectionConfig = Field(default_factory=StuckDetectionConfig)

    step_deadline_seconds: float = Field(
        default=4 * 3600.0,
        gt=0.0,
        description=(
            "Wall-clock time a stage's offer may wait to be taken up, and a member's step may "
            "stay active, before it counts as overdue: every offer and pickup is stamped "
            "deadline_at = activated_at + this. Real bound: the longest single agent step an "
            "operator tolerates without a close; workflows declare no run timeout to derive "
            "it from, so a node may override it with deadlineSeconds. An active step past it "
            "is flagged for an operator, never guessed from the transcript. An offer past it "
            "with no pickup is the hard stop: nothing is going to take it, so the step fails "
            "naming this setting, whether the members never listened or none took the work "
            "up. Gate, wait and subworkflow steps wait on a person or an outside event and "
            "get a deadline only from their node's deadlineSeconds."
        ),
    )
    pickup_grace_seconds: float = Field(
        default=300.0,
        gt=0.0,
        description=(
            "Seconds a published offer may go without a member picking it up or passing it "
            "before it is flagged unclaimed (a person is told once) and published again, the "
            "same offer and the same event. It is when to look again, never a cap: the offer "
            "is published again for as long as nobody takes it, until step_deadline_seconds "
            "fails it. Real bound: how long a member's Skuld takes to receive an offer on the "
            "mesh and report its pickup, which is seconds; a member that is mid-turn still "
            "reports a pickup at once and starts the step at the next turn boundary, so a "
            "busy member is not waited for here (it refuses, which is counted)."
        ),
    )
    catch_up_page_size: int = Field(
        default=200,
        ge=1,
        description=(
            "Frames asked of Forge's session log per request when Ting reads back what its "
            "run sessions reported while the activity stream was down. It bounds nothing: "
            "the catch-up reads pages until the log has no more."
        ),
    )


class MemoryImportsConfig(BaseModel):
    """Connectors that import a project's tickets into its memory, and compile them."""

    enabled: bool = Field(
        default=False,
        description=(
            "Serve the memory import routes (/api/v1/ting/memory/imports) and run the import "
            "loop. Off by default: an import also needs the memory gateway, so with this on "
            "gateway_url is required and Ting does not start without it."
        ),
    )
    gateway_url: str = Field(
        default="",
        description=(
            "The Mimir API prefix the memory gateway's connector route lives under, for "
            "example http://mimir:8080/api/v1/mimir (Ting posts to {gateway_url}/memory/sources). "
            "Required when enabled."
        ),
    )
    gateway_auth: HttpAuthAdapterConfig = Field(
        default_factory=HttpAuthAdapterConfig,
        description=(
            "Credential Ting presents to the memory gateway when it writes a source. The "
            "gateway admits only a platform service whose subject is in "
            "memory.connector_service_subjects, so production uses "
            "WorkloadIdentityBearerTokenAuthAdapter with audience mimir for the ting workload; "
            "with the allow-all identity of local mini mode, no credential is needed."
        ),
    )
    gateway_timeout_seconds: float = Field(
        default=30.0,
        gt=0.0,
        description=(
            "Seconds the memory gateway has to accept one source. Real bound: a source is one "
            "database write behind one HTTP request; a slower answer is a gateway fault, so the "
            "run fails, records last_error and the import runs again next interval."
        ),
    )
    poll_seconds: float = Field(
        default=300.0,
        gt=0.0,
        description=(
            "Seconds between runs of every import: the import's schedule. It is when to look "
            "again, never a cap on what a run reads: a run reads every ticket changed since its "
            "cursor. Real bound: how stale a project's memory may be behind its tracker."
        ),
    )


class Settings(BaseSettings):
    """Application settings.

    Loads configuration from YAML file with environment variable overrides.

    YAML file locations (first found wins):
    - ./ting.yaml
    - /etc/ting/config.yaml

    Environment variable overrides use double underscore for nesting:
    - DATABASE__HOST=myhost -> settings.database.host
    """

    model_config = SettingsConfigDict(
        yaml_file=CONFIG_PATHS,
        yaml_file_encoding="utf-8",
        env_nested_delimiter="__",
        extra="ignore",
        loc_by_alias=False,
    )

    @field_validator("server_workers")
    @classmethod
    def _one_worker(cls, value: int) -> int:
        if value > 1:
            raise ValueError(
                f"server_workers is {value}, but Ting runs one worker: each worker runs its "
                "own activity subscriber, stuck sweep and notification loop, so every session "
                "report would be handled once per worker. Set WORKERS (chart config.workers) "
                "to 1"
            )
        return value

    @model_validator(mode="before")
    @classmethod
    def _reject_removed_keys(cls, data: Any) -> Any:
        reject_removed_keys(
            "settings",
            data,
            {
                "flock_flows": (
                    f"{RAVN_FLOCK_REMOVED_MESSAGE}; flock flows are gone. Remove flock_flows"
                ),
                "ravn_outcome": (
                    f"{RAVN_FLOCK_REMOVED_MESSAGE}; runs finish when their workflow's end node "
                    "completes, not on a Ravn event. Remove ravn_outcome"
                ),
            },
        )
        return data

    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    observability: TingObservabilityConfig = Field(default_factory=TingObservabilityConfig)
    cors: CorsConfig = Field(default_factory=CorsConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    workflow_repository: WorkflowRepositoryConfig = Field(
        default_factory=lambda: WorkflowRepositoryConfig(
            kwargs={
                "catalog_path": "~/.niuu/workflows",
                "create_directory": True,
            }
        )
    )
    workflow_import: WorkflowImportConfig = Field(default_factory=WorkflowImportConfig)
    volundr: VolundrConfig = Field(default_factory=VolundrConfig)
    bifrost: BifrostConfig = Field(default_factory=BifrostConfig)
    git: GitConfig = Field(default_factory=GitConfig)
    niuu: InstanceRegistryConfig = Field(default_factory=InstanceRegistryConfig)
    linear: LinearConfig = Field(default_factory=LinearConfig)
    review: ReviewConfig = Field(default_factory=ReviewConfig)
    tracker: TrackerConfig = Field(default_factory=TrackerConfig)
    dispatch: DispatchConfig = Field(default_factory=DispatchConfig)
    planner: PlannerConfig = Field(default_factory=PlannerConfig)
    credential_store: CredentialStoreConfig = Field(default_factory=CredentialStoreConfig)
    shared_integrations: SharedIntegrationsConfig = Field(
        default_factory=SharedIntegrationsConfig,
        validation_alias=AliasChoices("shared_integrations", "integrations"),
    )
    guild_registry: GuildRegistryConfig = Field(default_factory=GuildRegistryConfig)
    authorization: AuthorizationAdapterConfig = Field(default_factory=AuthorizationAdapterConfig)
    pat: PATConfig = Field(default_factory=PATConfig)
    workload_identity: WorkloadIdentityConfig = Field(default_factory=WorkloadIdentityConfig)
    mesh: MeshSettings = Field(default_factory=MeshSettings)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    auth_mode: str = Field(
        default="envoy",
        description=(
            "How this host trusts identity: 'envoy' (default — an Envoy sidecar "
            "verifies JWTs and forwards trusted x-auth-* headers; unchanged "
            "Kubernetes behaviour), 'none' (explicit no-auth for a host without "
            "Envoy), or 'oidc' (in-process JWT verification for a host without "
            "Envoy). Set by the mini/docker CLI host from host_auth.mode "
            "(cli.config.AuthConfig) via the AUTH_MODE env var; Kubernetes "
            "deployments leave this at its default."
        ),
    )
    llm: LLMConfig = Field(default_factory=LLMConfig)
    watcher: WatcherConfig = Field(default_factory=WatcherConfig)
    event_bus: EventBusConfig = Field(default_factory=EventBusConfig)
    events: EventsConfig = Field(default_factory=EventsConfig)
    a2a: A2AConfig = Field(default_factory=A2AConfig)
    ticket_coordinator: TicketCoordinatorConfig = Field(default_factory=TicketCoordinatorConfig)
    review_widgets: ReviewWidgetsConfig = Field(default_factory=ReviewWidgetsConfig)
    workflow_execution: WorkflowExecutionConfig = Field(default_factory=WorkflowExecutionConfig)
    workflow_steps: WorkflowStepsConfig = Field(default_factory=WorkflowStepsConfig)
    memory_imports: MemoryImportsConfig = Field(default_factory=MemoryImportsConfig)
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    webhook: WebhookConfig = Field(default_factory=WebhookConfig)
    notification: NotificationConfig = Field(default_factory=NotificationConfig)
    sleipnir: SleipnirConfig = Field(default_factory=SleipnirConfig)
    event_triggers: EventTriggerConfig = Field(default_factory=EventTriggerConfig)
    server_host: str = Field(
        default="0.0.0.0",
        validation_alias=AliasChoices("server_host", "HOST"),
    )
    server_port: int = Field(
        default=8081,
        ge=1,
        le=65535,
        validation_alias=AliasChoices("server_port", "PORT"),
    )
    server_workers: int = Field(
        default=1,
        ge=1,
        validation_alias=AliasChoices("server_workers", "WORKERS"),
        description=(
            "Uvicorn worker processes. Must be 1: every worker runs Ting's whole lifespan, "
            "so a second worker runs a second activity subscriber, stuck sweep, notification "
            "loop and workflow execution worker, and every session report is handled twice. "
            "Scale Ting by its async event loop, not by workers."
        ),
    )
    local_platform_host: str = Field(
        default="127.0.0.1",
        validation_alias=AliasChoices("local_platform_host", "NIUU_SERVER_HOST"),
    )
    local_platform_port: int = Field(
        default=8080,
        ge=1,
        le=65535,
        validation_alias=AliasChoices("local_platform_port", "NIUU_SERVER_PORT"),
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Customize settings sources.

        Order (first wins):
        1. init_settings - explicit constructor arguments
        2. env_settings - environment variables
        3. yaml - YAML config file
        4. file_secret_settings - /run/secrets files
        """
        return (
            init_settings,
            env_settings,
            YamlConfigSettingsSource(settings_cls),
            file_secret_settings,
        )
