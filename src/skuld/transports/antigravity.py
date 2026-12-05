"""AntigravityACPTransport — Google Antigravity CLI (Gemini) via ACP over stdio.

Runs ``agy acp --stdio`` as one long-lived agent process. The ACP client itself lives in
:class:`skuld.transports.acp_stdio.AcpStdioTransport`; this module supplies what is
Antigravity's:

* the command line (``agy acp --stdio`` takes no ``--model`` / ``--effort`` flag, so model
  and effort are chosen after ``session/new``) and the ``agy`` binary lookup;
* model and effort selection: ``session/set_model`` with ``<base>-<effort>``
  (``gemini-4-carbon-low``); a base id alone keeps the current thought level. The levels a
  model has are read from the ``availableModels`` the agent returns, never hardcoded;
* ``session/set_mode`` ``auto`` when the session is approve-all;
* real token usage from ``usage_update`` (UNVERIFIED on agy 1.5.23: its payload was not
  captured, so only the ACP usage field names are read, and an update without token counts
  is ignored; likewise agy's tool ids were not captured, so a tool is named by its title);
* sign-in: ``session/new`` answering "Authentication required" is fatal and says how to
  reconnect, and so does a prompt answered with the same error when the sign-in is
  revoked mid-session; the agent's background self-updater is switched off.

Authentication is Google's: the sign-in is enrolled in Settings → Integrations and mounted
as the CLI's own OAuth token file; this transport never handles credentials.
"""

import logging
import shutil
from dataclasses import replace
from typing import Any, ClassVar

from niuu.domain.reasoning import MODEL_EFFORTS, validate_effort
from skuld.transports import TransportCapabilities
from skuld.transports.acp_stdio import AcpRpcError, AcpStdioTransport

logger = logging.getLogger("skuld.transport")

#: Default model: the base id of the Gemini 4 model Forge's ``skuldGemini`` offers first.
ANTIGRAVITY_DEFAULT_MODEL = "gemini-4-neon"

#: Environment variable that stops agy from spawning its background updater (``--bg-updater``)
#: on start. The image pins the CLI version, so a self-update would change it under a session.
#: agy 1.5.23 honours exactly the lowercase value ``true`` (``1`` and ``TRUE`` are ignored),
#: logging "Auto-update disabled via environment variable AGY_CLI_DISABLE_AUTO_UPDATE".
AGY_DISABLE_AUTO_UPDATE_ENV = "AGY_CLI_DISABLE_AUTO_UPDATE"
AGY_DISABLE_AUTO_UPDATE_VALUE = "true"

#: JSON-RPC code agy answers ``session/new`` / ``session/prompt`` with when not signed in.
AUTH_REQUIRED_CODE = -32000

#: The permission mode that approves every tool call (the ``skip_permissions`` session).
AUTO_MODE_ID = "auto"

#: What an operator must do when agy is not signed in.
AUTH_REQUIRED_MESSAGE = (
    "Antigravity is not signed in: connect Google Gemini in Settings → Integrations "
    "(Reconnect if it was connected)"
)


class AntigravityError(RuntimeError):
    """agy rejected a request; the message carries its own JSON-RPC error text."""


class AntigravityAuthRequiredError(AntigravityError):
    """agy has no sign-in; the session cannot run until Google Gemini is (re)connected."""


class AntigravityACPTransport(AcpStdioTransport):
    """Persistent ACP client over ``agy acp --stdio`` (Google Antigravity / Gemini)."""

    engine_name = "Antigravity"
    supports_skills: ClassVar[bool] = False
    #: agy names an MCP tool ``mcp_<server>_<tool>`` and drops any tool whose name is over
    #: 64 characters (``^[a-zA-Z0-9_-]{1,64}$``, agy 1.5.23). User-connected servers are
    #: called ``mcp-<connection uuid>`` (40 characters), which left 19 for the tool and
    #: lost smidja's ``list_research_images``; at 16 a tool name may have 43.
    mcp_server_name_limit: ClassVar[int | None] = 16
    #: agy fits MCP tool schemas into a prompt budget (~64 KB), smallest first, and drops
    #: the rest; Stokk's ~230 small tools crowded out every SolidCraft modelling tool.
    #: agy loads a tool marked with this ``_meta`` key up front (agy 1.3.3+).
    mcp_always_load_meta: ClassVar[str | None] = "antigravity/alwaysLoad"
    #: Gemini takes at most 128 tool declarations per request; agy keeps the smallest
    #: tools up to that and drops the rest (Stokk's 236 pushed out SolidCraft's modelling
    #: tools even when marked always-load). Catalogue servers trim with tools_when_capped.
    mcp_tools_capped: ClassVar[bool] = True
    #: agy shuts down on SIGINT, taking the session and every MCP server with it (a
    #: mid-turn steer killed a session, 2026-12-05); ``session/cancel`` stops only the turn.
    interrupt_with_cancel: ClassVar[bool] = True

    def __init__(
        self,
        workspace_dir: str,
        model: str = ANTIGRAVITY_DEFAULT_MODEL,
        session_id: str | None = None,
        agy_bin: str = "",
        skip_permissions: bool = True,
        agent_teams: bool = False,
        system_prompt: str = "",
        reasoning_effort: str = "",
        *,
        acp_prompt_timeout_s: float,
        live_frame_max_bytes: int,
        mcp_servers: list[dict] | None = None,
        **_: Any,
    ) -> None:
        base_model = (model or "").strip()
        if not base_model:
            raise ValueError(
                "Antigravity needs a model id (for example "
                f"{ANTIGRAVITY_DEFAULT_MODEL!r}): set the session model; agy lists them with "
                "`agy models`"
            )
        super().__init__(
            workspace_dir,
            base_model,
            acp_prompt_timeout_s=acp_prompt_timeout_s,
            live_frame_max_bytes=live_frame_max_bytes,
            session_id=session_id,
            skip_permissions=skip_permissions,
            agent_teams=agent_teams,
            system_prompt=system_prompt,
            reasoning_effort=reasoning_effort,
            mcp_servers=mcp_servers,
        )
        self._agy_bin = agy_bin
        # Effort levels per base model id, grouped from the agent's availableModels.
        self._levels_by_model: dict[str, list[str]] = {}
        self._available_model_ids: set[str] = set()
        self._current_effort = ""
        # Latest token counts of the running turn from usage_update (None until one arrives).
        self._turn_usage: dict[str, int] | None = None

    # ------------------------------------------------------------------
    # Engine contract
    # ------------------------------------------------------------------

    def _resolve_binary(self) -> str:
        binary = self._agy_bin or shutil.which("agy")
        if binary:
            return binary
        raise RuntimeError(
            "Antigravity CLI (agy) was not found: set agy_bin (SKULD__AGY_BIN) to its path, "
            "or install agy on PATH in the Skuld image"
        )

    def _command(self, binary: str) -> list[str]:
        # `agy acp` accepts no --model/--effort flag (it exits 1 with usage): both are
        # chosen with session/set_model once the session exists.
        return [binary, "acp", "--stdio"]

    def _process_env(self) -> dict[str, str]:
        env = super()._process_env()
        env[AGY_DISABLE_AUTO_UPDATE_ENV] = AGY_DISABLE_AUTO_UPDATE_VALUE
        return env

    def _tool_name(self, name: str, label: str | None) -> str:
        # agy's tool ids are not mapped to the cross-engine names; the CLI's own label is
        # the title it shows, so it is the spelling used, then the raw id.
        if label and label.strip():
            return label.strip()
        return (name or "").strip() or "tool"

    def _tool_meta(self, update: dict) -> dict:
        title = update.get("title")
        return {"label": title} if isinstance(title, str) else {}

    @property
    def capabilities(self) -> TransportCapabilities:
        return replace(super().capabilities, set_model=True)

    # ------------------------------------------------------------------
    # Errors: agy's JSON-RPC errors become typed, readable failures
    # ------------------------------------------------------------------

    async def _acp_send(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        try:
            return await super()._acp_send(method, params)
        except AcpRpcError as exc:
            raise self._rpc_failure(method, exc.error) from exc

    @staticmethod
    def _is_auth_required(error: dict) -> bool:
        message = str(error.get("message") or "")
        return error.get("code") == AUTH_REQUIRED_CODE and "authentication required" in (
            message.lower()
        )

    @classmethod
    def _rpc_failure(cls, method: str, error: dict) -> AntigravityError:
        if cls._is_auth_required(error):
            return AntigravityAuthRequiredError(AUTH_REQUIRED_MESSAGE)
        message = str(error.get("message") or "no message")
        return AntigravityError(
            f"Antigravity rejected {method}: {message} (JSON-RPC {error.get('code')})"
        )

    def _describe_prompt_error(self, error: dict) -> str:
        # A sign-in revoked mid-session shows up here, on the prompt: the user must be told
        # how to reconnect, not that "the turn ended unexpectedly".
        if self._is_auth_required(error):
            return AUTH_REQUIRED_MESSAGE
        return super()._describe_prompt_error(error)

    # ------------------------------------------------------------------
    # Session setup: model, effort, permission mode
    # ------------------------------------------------------------------

    async def _on_session_created(self, result: dict) -> None:
        self._read_models(result)
        await self._select_model(self._model, self._reasoning_effort)
        if self._skip_permissions:
            await self._acp_send(
                "session/set_mode", {"sessionId": self._session_id, "modeId": AUTO_MODE_ID}
            )

    def _read_models(self, result: dict) -> None:
        """Group the agent's ``availableModels`` by base id and read the live effort level.

        agy lists every model once per effort (``gemini-4-neon-low`` ... ``-xhigh``). The
        effort names are the ``thought_level`` option values the same result carries, so a
        model id ``<base>-<level>`` for one of those levels is that base at that level;
        anything else (an orchestrator, a model with no levels) is its own base.
        """
        self._read_effort_options(result)
        self._current_effort = str(self._effort_options.get("currentValue") or "")
        offered = [
            str(item["value"])
            for item in self._effort_options.get("options", [])
            if isinstance(item, dict) and "value" in item
        ]
        # The thought_level options list only the CURRENT model's levels (agy drops xhigh
        # while Carbon or a Claude model is current, and the current model persists in the
        # home), so the suffix vocabulary also takes every level the catalogue knows.
        vocabulary = list(
            dict.fromkeys(
                [*offered, *(level for levels in MODEL_EFFORTS.values() for level in levels)]
            )
        )
        models = result.get("models")
        listed = models.get("availableModels", []) if isinstance(models, dict) else []
        self._available_model_ids = {
            str(item["modelId"])
            for item in listed
            if isinstance(item, dict) and item.get("modelId")
        }
        found: dict[str, set[str]] = {}
        for model_id in self._available_model_ids:
            for level in vocabulary:
                suffix = f"-{level}"
                if model_id.endswith(suffix):
                    found.setdefault(model_id[: -len(suffix)], set()).add(level)
        self._levels_by_model = {
            base: [level for level in vocabulary if level in levels]
            for base, levels in found.items()
        }

    def _is_known_model(self, model: str) -> bool:
        return model in self._levels_by_model or model in self._available_model_ids

    async def _select_model(self, model: str, effort: str) -> None:
        """``session/set_model`` with ``<model>-<effort>``, or the base id when no effort.

        A base id alone keeps the agent's current thought level. An effort is checked
        against the levels this model lists before anything is sent; a model agy does not
        list is sent as given, so agy's own "Unknown model ID" is what the operator reads.
        """
        model_id = model
        if effort:
            if self._is_known_model(model):
                effort = validate_effort(effort, self._levels_by_model.get(model, []))
            model_id = f"{model}-{effort}"
        await self._acp_send(
            "session/set_model", {"sessionId": self._session_id, "modelId": model_id}
        )
        self._model = model
        if effort:
            self._reasoning_effort = effort
            self._current_effort = effort
        logger.info("%s: model set to %s", type(self).__name__, model_id)

    # ------------------------------------------------------------------
    # Effort and model controls
    # ------------------------------------------------------------------

    async def get_effort(self) -> dict:
        levels = self._levels_by_model.get(self._model, [])
        return {
            "current": self._current_effort,
            "levels": levels,
            "mutable": bool(levels),
            "applies_to": "next_model_call",
        }

    async def send_control(self, subtype: str, **kwargs: object) -> None:
        if subtype == "set_effort":
            await self._select_model(self._model, str(kwargs.get("effort") or ""))
            return
        if subtype == "set_model":
            model = str(kwargs.get("model") or "").strip()
            if not model:
                raise ValueError("set_model needs a model id")
            effort = str(kwargs.get("effort") or "")
            if not effort and self._reasoning_effort in self._levels_by_model.get(model, []):
                # Keep the current effort only where the new model offers it; otherwise the
                # base id keeps whatever level agy gives that model, read back from its
                # config_option_update.
                effort = self._reasoning_effort
            await self._select_model(model, effort)
            return
        await super().send_control(subtype, **kwargs)

    # ------------------------------------------------------------------
    # session/update: live effort and real token usage
    # ------------------------------------------------------------------

    def _on_session_update(self, kind: str | None, update: dict) -> None:
        if kind == "config_option_update":
            self._read_effort_options({"configOptions": update.get("configOptions") or []})
            current = self._effort_options.get("currentValue")
            if current:
                self._current_effort = str(current)
            return
        if kind == "usage_update":
            self._record_usage(update)

    def _record_usage(self, update: dict) -> None:
        """Keep the latest token counts of the running turn.

        Counts follow the ACP usage field names; reasoning ("thought") tokens bill as
        output, as they do in the estimate. An update without input or output counts
        (only the context window's ``used`` / ``size``) is not usage and is ignored.
        """
        if not any(isinstance(update.get(key), int) for key in ("inputTokens", "outputTokens")):
            logger.debug("Antigravity usage_update carries no token counts: %s", update)
            return

        def count(key: str) -> int:
            value = update.get(key)
            return value if isinstance(value, int) else 0

        self._turn_usage = {
            "inputTokens": count("inputTokens"),
            "outputTokens": count("outputTokens") + count("thoughtTokens"),
            "cacheReadInputTokens": count("cachedReadTokens"),
            "cacheCreationInputTokens": count("cachedWriteTokens"),
        }

    def _take_turn_usage(self) -> dict[str, int] | None:
        usage, self._turn_usage = self._turn_usage, None
        return usage


__all__ = [
    "AGY_DISABLE_AUTO_UPDATE_ENV",
    "ANTIGRAVITY_DEFAULT_MODEL",
    "AUTH_REQUIRED_MESSAGE",
    "AntigravityACPTransport",
    "AntigravityAuthRequiredError",
    "AntigravityError",
]
