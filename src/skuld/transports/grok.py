"""GrokACPTransport — xAI Grok Build via Agent Client Protocol (ACP) over stdio.

Uses the recommended ACP engine path (`grok agent stdio`) for rich integration:
persistent agent process, streaming thoughts, tool visibility, plans, and
structured session control. Events are normalized to the same Claude-style
format used by other Skuld transports so the broker, Ravn, Volundr UI,
artifact tracking, and usage reporting continue to work unchanged.

Authentication: relies on the grok CLI (XAI_API_KEY or cached auth.json).
Install via the official xAI CLI installer so `grok` is on PATH inside the
Skuld container/pod (or mount the binary).

The model is set after session/new with session/set_config_option and confirmed;
`grok agent -m` alone is not honoured by grok 1.0.96. A model the host's account does
not offer is fatal before the first prompt, with the account's list in the message.
"grok-build" was such an id for months, which is why every Grok session died on
its first prompt; the id is validated against `grok models` by the E2E suite.
"""

import logging
import shutil
from typing import Any, ClassVar

from skuld.transports.acp_stdio import AcpStdioTransport

logger = logging.getLogger("skuld.transport")


# Default model id. MUST be one of `grok models`; an unknown id kills the session at
# its first prompt. Overridden per session via Skuld session.model.
GROK_DEFAULT_MODEL = "grok-4.7"

# Model ids clients may still be sending. A client is deployed separately from this
# server — an iOS build in the field keeps sending whatever id it shipped with — so a
# retired id must not kill the session. `grok-build` in particular was this project's
# id for months and is baked into every app build before 2227; it was never a real
# `grok models` entry, so the CLI rejects it and the session dies at its first prompt
# with nothing in the UI to explain why (observed live: session `lexi-frontend-voice`,
# 2026-08-16, message_count 0 and never active).
#
# Aliasing is the right shape for this: the server knows the current catalogue, the
# client cannot, and silently upgrading a retired id is strictly better than failing.
# Logged loudly so the skew is visible rather than papered over.
_LEGACY_MODEL_ALIASES: dict[str, str] = {
    "grok-build": GROK_DEFAULT_MODEL,
    "grok-4": GROK_DEFAULT_MODEL,
    "grok": GROK_DEFAULT_MODEL,
    "": GROK_DEFAULT_MODEL,
}


def _resolve_model(model: str | None) -> str:
    """Map a retired/blank model id onto a current one; pass real ids through."""
    raw = (model or "").strip()
    alias = _LEGACY_MODEL_ALIASES.get(raw.lower())
    if alias:
        if raw:
            logger.warning(
                "Grok model %r is retired — using %r instead. The caller is on an old "
                "build; update it so the id it sends is real.",
                raw,
                alias,
            )
        return alias
    return raw


# ---------------------------------------------------------------------------
# Tool name mapping — Grok internal IDs -> normalized names (for UI parity)
# ---------------------------------------------------------------------------
#
# Grok 1.0.x serves tools from TWO namespaces, visible in each tool_call's
# ``_meta["x.ai/tool"]``:
#   * ``grok_build``  — run_terminal_command, todo_write, …  (Grok's own)
#   * ``opencode``    — write, read, edit, …                 (the opencode set)
# A fixed map alone therefore goes stale every time either side adds a tool, and
# in 1.0.4 the opencode names were already unmapped (a Write rendered as "write").
#
# So the map is now an OVERRIDE for the names we want spelled the Claude way — it
# is what keeps Bash/Edit/Read identical across engines, which the hierarchical
# row classifier keys on — and anything unmapped falls back to the CLI's OWN
# ``label`` before the raw name. New Grok tools then arrive with a sensible title
# instead of a snake_case identifier.

_GROK_TOOL_MAP: dict[str, str] = {
    # grok_build namespace
    "run_terminal_command": "Bash",
    "search_replace": "Edit",
    "read_file": "Read",
    "list_dir": "LS",
    "grep": "Grep",
    "web_search": "WebSearch",
    "web_fetch": "WebFetch",
    "todo_write": "TodoWrite",
    "spawn_subagent": "Task",
    "memory_search": "Memory",
    # opencode namespace (1.0.x) — these were entirely unmapped
    "bash": "Bash",
    "write": "Write",
    "read": "Read",
    "edit": "Edit",
    "list": "LS",
    "glob": "Glob",
    "patch": "Edit",
    "todowrite": "TodoWrite",
    "task": "Task",
    "webfetch": "WebFetch",
}


def _map_grok_tool(name: str, label: str | None = None) -> str:
    """Normalize a Grok tool name for UI parity.

    Order: explicit map (cross-engine canonical spelling) → the CLI's own
    ``label`` → the raw name. ``label`` comes from ``_meta["x.ai/tool"].label``.
    """
    key = (name or "").strip()
    mapped = _GROK_TOOL_MAP.get(key) or _GROK_TOOL_MAP.get(key.lower())
    if mapped:
        return mapped
    if label and label.strip():
        return label.strip()
    return key or "tool"


def _grok_tool_meta(update: dict) -> dict:
    """The ``x.ai/tool`` descriptor on a tool_call update (name/kind/label/read_only)."""
    meta = update.get("_meta") or {}
    tool = meta.get("x.ai/tool") if isinstance(meta, dict) else None
    return tool if isinstance(tool, dict) else {}


class GrokACPTransport(AcpStdioTransport):
    """Persistent ACP client over `grok agent stdio` (Scaldy / Grok Build pipeline).

    The ACP client itself (handshake, reader loop, turn handling, event mapping,
    steering, the inactivity timeout) lives in :class:`AcpStdioTransport`; this class
    supplies only what is Grok's:

    - Spawns one long-lived `grok agent --always-approve -m <model> stdio` process
      (agent-level flags MUST precede the `stdio` subcommand).
    - Authenticates the ACP connection with the credential the host holds.
    - Selects the requested model after `session/new` and confirms it.
    - Maps Grok's tool ids (two namespaces) onto the cross-engine tool names.
    - Upgrades retired model ids to a current one.
    """

    engine_name = "Grok"
    supports_skills: ClassVar[bool] = True  # Grok Build surfaces skills and subagents as tools

    def __init__(
        self,
        workspace_dir: str,
        model: str = GROK_DEFAULT_MODEL,
        session_id: str | None = None,
        grok_bin: str | None = None,
        skip_permissions: bool = True,
        agent_teams: bool = False,
        system_prompt: str = "",
        reasoning_effort: str = "",
        acp_prompt_timeout_s: float = 300.0,
        live_frame_max_bytes: int = 8 * 1024 * 1024,
        mcp_servers: list[dict] | None = None,
        **_: Any,
    ) -> None:
        super().__init__(
            workspace_dir,
            _resolve_model(model),
            acp_prompt_timeout_s=acp_prompt_timeout_s,
            live_frame_max_bytes=live_frame_max_bytes,
            session_id=session_id,
            skip_permissions=skip_permissions,  # yolo via --always-approve; accepted for parity
            agent_teams=agent_teams,
            system_prompt=system_prompt,
            reasoning_effort=reasoning_effort,
            mcp_servers=mcp_servers,
        )
        self._grok_bin_override = grok_bin
        self._auth_methods: list[str] = []
        self._agent_version = ""
        self._model_options: dict[str, Any] = {}

    # ------------------------------------------------------------------
    # Engine contract
    # ------------------------------------------------------------------

    def _resolve_binary(self) -> str:
        return self._grok_bin_override or shutil.which("grok") or "grok"

    def _command(self, binary: str) -> list[str]:
        # IMPORTANT: agent-level options (--always-approve, -m) MUST come before
        # the "stdio" subcommand, and `--no-auto-update` is a top-level flag that MUST
        # come before "agent" (clap rejects it after). A session must never update the
        # CLI under itself; hosts update with `grok update`.
        return [
            binary,
            "--no-auto-update",
            "agent",
            # yolo equivalent; non-interactive for Skuld (matches Codex --full-auto)
            "--always-approve",
            "-m",
            self._model,
            "stdio",
        ]

    def _tool_name(self, name: str, label: str | None) -> str:
        return _map_grok_tool(name, label)

    def _tool_meta(self, update: dict) -> dict:
        return _grok_tool_meta(update)

    async def _on_initialized(self, result: dict) -> None:
        self._auth_methods = [
            str(method["id"])
            for method in result.get("authMethods") or []
            if isinstance(method, dict) and method.get("id")
        ]
        meta = result.get("_meta")
        self._agent_version = str(meta.get("agentVersion") or "") if isinstance(meta, dict) else ""
        await self._acp_authenticate()

    async def _on_session_created(self, result: dict) -> None:
        self._read_model_options(result)
        self._read_effort_options(result)
        await self._select_model()
        if self._reasoning_effort:
            # After the model: efforts are per model, and switching model resets them.
            await self.send_control("set_effort", effort=self._reasoning_effort)

    async def _acp_authenticate(self) -> None:
        """Authenticate the ACP connection with the credential this host holds.

        An API key in the session environment wins (``xai.api_key``); otherwise the
        signed-in login in ``$GROK_HOME/auth.json`` (``cached_token``). Neither is
        fatal: the interactive ``grok.com`` method needs a browser nobody is watching.
        """
        methods = self._auth_methods
        if self._process_env().get("XAI_API_KEY") and "xai.api_key" in methods:
            method_id = "xai.api_key"
        elif "cached_token" in methods:
            method_id = "cached_token"
        else:
            raise RuntimeError(
                "Grok Build is not signed in on this host "
                f"(the CLI offers only {methods or 'no'} auth methods). "
                "Sign in once with `grok login --device-auth` as the user that runs the "
                "session, or set XAI_API_KEY."
            )
        result = await self._acp_send(
            "authenticate", {"methodId": method_id, "_meta": {"headless": True}}
        )
        meta = (result or {}).get("_meta")
        team = meta.get("team_name") if isinstance(meta, dict) else None
        logger.info("Grok ACP authenticated with %s (team=%s)", method_id, team or "-")

    def _read_model_options(self, result: dict) -> None:
        self._model_options = next(
            (
                option
                for option in result.get("configOptions", [])
                if option.get("category") == "model"
            ),
            {},
        )

    @property
    def available_models(self) -> list[str]:
        """Model ids this host's Grok account offers (from session/new)."""
        return [
            str(item["value"]) for item in self._model_options.get("options", []) if "value" in item
        ]

    async def _select_model(self) -> None:
        """Put the session on the requested model, or fail before the first prompt.

        `grok agent -m <id>` is not honoured by 1.0.96: session/new reports the
        account default (measured: `-m grok-4.6` -> currentModelId `grok-4.7`), so
        the model is set explicitly and confirmed.
        """
        option = self._model_options
        if not option:
            raise RuntimeError(
                "Grok did not report a model option in session/new "
                f"(CLI {self._agent_version or 'unknown version'}); update it with `grok update`."
            )
        available = self.available_models
        if self._model not in available:
            raise RuntimeError(
                f"Grok model {self._model!r} is not offered to this host's Grok account "
                f"(available: {', '.join(available) or 'none'}). Pick one of those, or sign "
                "in with an account whose plan includes it."
            )
        if option.get("currentValue") == self._model:
            return
        result = await self._acp_send(
            "session/set_config_option",
            {"sessionId": self._session_id, "configId": option["id"], "value": self._model},
        )
        self._read_model_options(result)
        self._read_effort_options(result)
        if self._model_options.get("currentValue") != self._model:
            raise RuntimeError(f"Grok did not confirm the requested model {self._model!r}")


# Re-export for convenience (mirrors codex style)
__all__ = ["GrokACPTransport", "_map_grok_tool", "_GROK_TOOL_MAP"]
