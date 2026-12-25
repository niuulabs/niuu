"""GrokACPTransport — xAI Grok Build via Agent Client Protocol (ACP) over stdio.

Uses the recommended ACP engine path (`grok agent stdio`) for rich integration:
persistent agent process, streaming thoughts, tool visibility, plans, and
structured session control. Events are normalized to the same Claude-style
format used by other Skuld transports so the broker, Ravn, Volundr UI,
artifact tracking, and usage reporting continue to work unchanged.

Authentication: relies on the grok CLI (XAI_API_KEY or cached auth.json).
Install via the official xAI CLI installer so `grok` is on PATH inside the
Skuld container/pod (or mount the binary).

Forge offers "grok-4.7" (default) and "grok-4.6".
Hosts must use a Grok CLI that lists the selected model (update with `grok update`).
Pass via Skuld session.model. An unknown id is fatal: the CLI answers
`Couldn't set model '<id>': Invalid params: "unknown model id"` and exits non-zero.
"grok-build" was such an id for months, which is why every Grok session died on
its first prompt; the id is validated against `grok models` by the E2E suite.
"""

import asyncio
import logging
import shutil
from typing import Any, ClassVar

from skuld.transports import _stop_process
from skuld.transports.acp_stdio import AcpStdioTransport
from skuld.transports.session_env import session_process_env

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
    - Hydrates grok auth with a headless `grok -p` run before the agent starts.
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
        acp_auth_preflight_timeout_s: float = 60.0,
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
        self._auth_preflight_timeout = acp_auth_preflight_timeout_s

    # ------------------------------------------------------------------
    # Engine contract
    # ------------------------------------------------------------------

    def _resolve_binary(self) -> str:
        return self._grok_bin_override or shutil.which("grok") or "grok"

    def _command(self, binary: str) -> list[str]:
        # IMPORTANT: agent-level options (--always-approve, -m) MUST come before
        # the "stdio" subcommand
        return [
            binary,
            "agent",
            # yolo equivalent; non-interactive for Skuld (matches Codex --full-auto)
            "--always-approve",
            "-m",
            self._model,
            "stdio",
        ]

    async def _before_start(self, binary: str) -> None:
        # Hydrate auth first — a cold `grok agent stdio` otherwise fails with
        # Auth(AuthorizationRequired). (Mirrors the working manual launch flow.)
        await self._preflight_auth(binary)

    def _tool_name(self, name: str, label: str | None) -> str:
        return _map_grok_tool(name, label)

    def _tool_meta(self, update: dict) -> dict:
        return _grok_tool_meta(update)

    async def _preflight_auth(self, grok_bin: str) -> None:
        """Hydrate grok auth before starting the persistent ACP agent.

        A cold ``grok agent stdio`` can die with ``Auth(AuthorizationRequired)``
        and a closed transport channel. A short headless ``grok -p`` run first
        refreshes the cached auth/session state so the agent authenticates.
        Best-effort: failures are logged, never fatal (the agent may still work,
        or fail with a clearer error of its own).
        """
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                grok_bin,
                "-p",
                "ok",
                "--output-format",
                "json",
                "--yolo",
                "--no-auto-update",
                cwd=self.workspace_dir,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=session_process_env(),
            )
            await asyncio.wait_for(proc.communicate(), timeout=self._auth_preflight_timeout)
            logger.info("Grok auth preflight complete (rc=%s)", proc.returncode)
        except Exception as exc:
            logger.warning("Grok auth preflight skipped (%r); continuing to ACP agent", exc)
        finally:
            if proc is not None and proc.returncode is None:
                await _stop_process(proc)


# Re-export for convenience (mirrors codex style)
__all__ = ["GrokACPTransport", "_map_grok_tool", "_GROK_TOOL_MAP"]
