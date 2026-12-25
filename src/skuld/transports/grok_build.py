"""GrokBuildSDKTransport — a Forge session on the Grok Build SDK (``cursor-sdk``).

The SDK (formerly the Cursor SDK, still published as ``cursor-sdk``) runs the Grok Build
agent against the session workspace on disk through a bundled ``cursor-sdk-bridge``
process, and reaches the account's whole model catalogue (Gemini, Claude, Composer, …),
not only xAI's. One SDK *agent* holds the conversation; each user message is one SDK
*run*, streamed as typed ``SDKMessage`` values and normalised here to the Claude-shaped
events every other Skuld transport emits (text/thinking deltas, ``tool_use`` /
``tool_result`` pairs, a final ``result`` with real token usage).

What the SDK does not offer, and what this transport does instead:

* **System prompt.** The Python SDK and the bridge's wire protocol have no system-prompt
  slot (the TypeScript ``systemPrompt`` option is not carried by the bridge), so the
  session's system prompt is prepended to the first message of a new agent. A resumed
  agent already has it in its history and does not get it again.
* **Permission requests.** Local SDK agents run their tools without asking; there is
  no approval API. The stream's ``request`` message is the run's request id, sent once
  when the run starts, not a question, so it is recorded and not surfaced.
* **Cost.** Runs report tokens, not dollars. Billed cost is only available afterwards
  through ``agent.get_usage()``, which is gated per account for local agents and
  settles late, so no ``costUSD`` is reported.

Models: Forge's catalogue names these models ``grok-build/<sdk model id>`` so a bare id
such as ``claude-opus-5-5`` does not collide with another runtime's entry. The prefix is
stripped before the id is checked against the account catalogue and sent to the SDK;
events and ``modelUsage`` carry the bare id, and :attr:`GrokBuildSDKTransport.model`
returns the namespaced form.

The API key comes only from the ``grok_build`` config (never the process environment)
and is never logged or emitted.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cursor_sdk import (
    AgentOptions,
    AsyncClient,
    AsyncCursor,
    FeatureUnavailableError,
    HttpMcpServerConfig,
    LocalAgentOptions,
    ModelParameterValue,
    ModelSelection,
    NotFoundError,
    SendOptions,
    SseMcpServerConfig,
    StdioMcpServerConfig,
    SteerQueued,
    UnsupportedRunOperationError,
)
from cursor_sdk._bridge import resolve_bridge_path

from niuu.domain.reasoning import validate_effort
from niuu.domain.transcript_reducer import TOOL_ENDED_AT, TOOL_STARTED_AT
from skuld.transports import CLITransport, TransportCapabilities, _filter_event
from skuld.transports.mcp_config import normalize_mcp_servers, url_transport
from skuld.transports.session_env import session_process_env

logger = logging.getLogger("skuld.transport")

GROK_BUILD_MODEL_PREFIX = "grok-build/"

# The SDK's own key variable. The key is passed to every SDK call explicitly; the
# bridge (and so the agent's shell tools) must not see a copy in its environment.
_SDK_KEY_ENV = "CURSOR_API_KEY"

# Settings layers a local agent loads from disk. ``project`` is the workspace's
# ``.cursor/`` (rules, skills, subagents, MCP), the equivalent of Claude reading the
# repository's CLAUDE.md; user/team/MDM layers belong to whoever owns the host.
_SETTING_SOURCES = ("project",)

# How the system prompt rides in front of the first message (see the module docstring).
_SYSTEM_PROMPT_TEMPLATE = "<system-instructions>\n{system}\n</system-instructions>\n\n{message}"

_TERMINAL_RUN_STATUSES = frozenset({"finished", "error", "cancelled", "expired"})
_RUNNING_TOOL_STATUS = "running"
_ERROR_TOOL_STATUSES = frozenset({"error", "failed"})

# Run status -> (stop_reason, is_error) on the result event.
_RUN_OUTCOMES: dict[str, tuple[str, bool]] = {
    "finished": ("end_turn", False),
    "cancelled": ("cancelled", False),
    "error": ("error", True),
    "expired": ("expired", True),
}

# SDK tool names -> the Claude spelling the UI and the row classifier key on. Unmapped
# names (MCP tools, tools added after this SDK version) pass through unchanged.
_GROK_BUILD_TOOL_MAP: dict[str, str] = {
    "shell": "Bash",
    "read": "Read",
    "edit": "Edit",
    "strreplace": "Edit",
    "write": "Write",
    "delete": "Delete",
    "ls": "LS",
    "grep": "Grep",
    "glob": "Glob",
    "task": "Task",
    "agent": "Task",
    "websearch": "WebSearch",
    "webfetch": "WebFetch",
    "todowrite": "TodoWrite",
    "updatetodos": "TodoWrite",
}

# Words that mark a model parameter as its reasoning-effort knob. The catalogue's
# parameter ids are model-specific and not documented as a fixed set.
_EFFORT_PARAMETER_MARKERS = ("effort", "reasoning", "thinking")


class GrokBuildTurnTimeoutError(RuntimeError):
    """A run outlived ``grok_build.turn_timeout_s`` and was cancelled."""


class _UsageContractError(RuntimeError):
    """The SDK's token counts contradict its documented usage contract."""


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def bare_model_id(model: str) -> str:
    """The SDK model id for a Forge catalogue id (``grok-build/<id>`` or ``<id>``)."""
    raw = (model or "").strip()
    return raw.removeprefix(GROK_BUILD_MODEL_PREFIX)


def map_grok_build_tool(name: str) -> str:
    """Normalise an SDK tool name to the cross-engine spelling."""
    key = (name or "").strip()
    return _GROK_BUILD_TOOL_MAP.get(key.lower(), key or "tool")


def _effort_parameter(model: Any) -> Any | None:
    """The model's reasoning-effort parameter definition, if it has one."""
    for parameter in model.parameters:
        ident = str(parameter.id).lower()
        if any(marker in ident for marker in _EFFORT_PARAMETER_MARKERS):
            return parameter
    return None


def catalogue_entries(models: list[Any]) -> list[dict[str, Any]]:
    """Forge catalogue rows for the account's SDK models.

    ``context_window`` is absent: the SDK catalogue (``SDKModel``) does not report one.
    """
    entries: list[dict[str, Any]] = []
    for model in models:
        entry: dict[str, Any] = {
            "id": f"{GROK_BUILD_MODEL_PREFIX}{model.id}",
            "name": model.display_name or model.id,
            "parameters": {
                parameter.id: [value.value for value in parameter.values]
                for parameter in model.parameters
            },
        }
        effort = _effort_parameter(model)
        if effort is not None:
            entry["efforts"] = [value.value for value in effort.values]
        entries.append(entry)
    return entries


def _text_payload(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, default=str)


def _message_type(message: Any) -> str:
    if isinstance(message, Mapping):
        return str(message.get("type") or "")
    return str(getattr(message, "type", "") or "")


def _sdk_mcp_servers(raw_servers: object, env: Mapping[str, str]) -> dict[str, Any]:
    """Session MCP servers (Claude mcp-config shape) as SDK server configs keyed by name.

    The SDK has no header-helper hook, so a URL server whose credential is read per
    connection from a file or variable (``credential_file`` / ``credential_env``)
    cannot be honoured and is refused. ``bearer_token_env_var`` is resolved here from
    the session environment, as the ACP path does.
    """
    servers: dict[str, Any] = {}
    for server in normalize_mcp_servers(raw_servers):
        name = server["name"]
        if not server.get("url"):
            servers[name] = StdioMcpServerConfig(
                command=server.get("command") or "",
                args=list(server.get("args") or []) or None,
                env=dict(server.get("env") or {}) or None,
                cwd=server.get("cwd"),
            )
            continue
        if server.get("credential_file") or server.get("credential_env"):
            raise ValueError(
                f"MCP server {name!r} reads its credential per connection "
                "(credential_file/credential_env), which the Grok Build SDK cannot do; "
                "give it static headers or a bearer_token_env_var, or use a stdio server"
            )
        headers = dict(server.get("headers") or {})
        bearer_env = server.get("bearer_token_env_var")
        if bearer_env and not any(key.lower() == "authorization" for key in headers):
            token = env.get(bearer_env, "")
            if not token:
                raise ValueError(
                    f"MCP server {name!r} needs ${bearer_env} (bearer_token_env_var), "
                    "which is not set for this session"
                )
            headers["Authorization"] = f"Bearer {token}"
        config_cls = SseMcpServerConfig if url_transport(server) == "sse" else HttpMcpServerConfig
        servers[name] = config_cls(url=server["url"], headers=headers or None)
    return servers


class GrokBuildSDKTransport(CLITransport):
    """One Forge session = one local Grok Build SDK agent; one message = one run."""

    def __init__(
        self,
        workspace_dir: str,
        grok_build: dict[str, Any],
        model: str = "",
        session_id: str | None = None,
        resume_session_id: str | None = None,
        system_prompt: str = "",
        reasoning_effort: str = "",
        mcp_servers: list[dict] | None = None,
        launch_bridge: Callable[..., Awaitable[Any]] | None = None,
        cursor: Any = None,
        **_: Any,
    ) -> None:
        super().__init__()
        self.workspace_dir = workspace_dir
        self._api_key = str(grok_build["api_key"] or "")
        self._bridge_command = str(grok_build["bridge_command"] or "")
        self._state_root = str(grok_build["state_root"] or "") or str(
            Path(workspace_dir) / ".grok-build"
        )
        self._turn_timeout_s = float(grok_build["turn_timeout_s"])
        self._bridge_start_timeout_s = float(grok_build["bridge_start_timeout_s"])
        self._model = bare_model_id(model)
        self._requested_session_id = session_id
        self._resume_session_id = resume_session_id
        self._system_prompt = system_prompt
        self._effort = reasoning_effort
        self._raw_mcp_servers = list(mcp_servers or [])
        self._launch_bridge = launch_bridge or AsyncClient.launch_bridge
        self._cursor = cursor or AsyncCursor

        self._starting = False
        self._client: Any = None
        self._agent: Any = None
        self._catalogue: dict[str, Any] = {}
        self._session_id: str | None = None
        self._system_prompt_sent = False
        self._last_result: dict | None = None

        self._send_lock = asyncio.Lock()
        self._run: Any = None
        self._run_request_id = ""
        self._turn_task: asyncio.Task | None = None
        self._background: set[asyncio.Task] = set()
        self._followups: list[str] = []
        # call_id -> {name, args, started_at, emitted}: tool calls seen running. The
        # tool_use is held back while the model is still streaming its arguments (the
        # SDK repeats "running" for each partial update) and goes out once the stream
        # moves on, so it carries the final arguments.
        self._open_tools: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        if self._starting or self._client is not None:
            logger.debug("GrokBuildSDKTransport.start() ignored: already starting/started")
            return
        self._starting = True
        try:
            await self._start_sdk()
        except BaseException:
            await self._teardown()
            raise
        finally:
            self._starting = False

    async def _start_sdk(self) -> None:
        if not self._api_key:
            raise RuntimeError(
                "Grok Build has no API key for this session (grok_build.api_key is empty); "
                "add a Grok Build API key credential to the session"
            )
        Path(self._state_root).mkdir(parents=True, exist_ok=True)
        logger.info(
            "Starting Grok Build SDK bridge for %s (model %s, state root %s)",
            self.workspace_dir,
            self._model,
            self._state_root,
        )
        self._client = await self._launch_bridge(
            self._bridge_argv(),
            workspace=self.workspace_dir,
            state_root=self._state_root,
            timeout=self._bridge_start_timeout_s,
            allow_api_key_env_fallback=False,
        )
        me = await self._cursor.me(client=self._client, api_key=self._api_key)
        logger.info("Grok Build SDK signed in with API key %r", me.api_key_name)
        models = await self._cursor.models.list(client=self._client, api_key=self._api_key)
        self._catalogue = {model.id: model for model in models}
        self._require_model(self._model)
        if self._effort:
            self._effort = validate_effort(self._effort, self._effort_levels(self._model))
        self._agent = await self._open_agent()
        self._session_id = self._agent.agent_id
        logger.info("Grok Build SDK agent ready: %s on %s", self._session_id, self._model)

    def _bridge_argv(self) -> list[str]:
        """The bridge command, run without the broker's credentials in its environment.

        The SDK launches the bridge with this process's full environment and the agent's
        shell tools inherit it, so the variables Skuld scrubs for every other runtime
        (and the SDK's own key variable) are unset with ``env -u``. Only names reach
        argv, never values.
        """
        bridge = self._bridge_command or resolve_bridge_path()
        scrubbed = set(session_process_env())
        unset = sorted(name for name in os.environ if name not in scrubbed or name == _SDK_KEY_ENV)
        if not unset:
            return [bridge]
        env_bin = shutil.which("env")
        if env_bin is None:
            raise RuntimeError(
                "`env` is not on PATH, so the Grok Build bridge cannot be started without "
                "the broker's credentials in its environment; install coreutils"
            )
        argv = [env_bin]
        for name in unset:
            argv.extend(["-u", name])
        argv.append(bridge)
        return argv

    def _agent_options(self, agent_id: str | None = None) -> AgentOptions:
        return AgentOptions(
            model=self._selection(),
            api_key=self._api_key,
            local=LocalAgentOptions(cwd=self.workspace_dir, setting_sources=_SETTING_SOURCES),
            mcp_servers=_sdk_mcp_servers(self._raw_mcp_servers, session_process_env()) or None,
            agent_id=agent_id,
        )

    async def _find_agent(self, agent_id: str) -> bool:
        try:
            await self._client.agents.get(agent_id, cwd=self.workspace_dir, api_key=self._api_key)
        except NotFoundError:
            return False
        return True

    async def _open_agent(self) -> Any:
        """Resume the session's SDK agent, or create it.

        ``resume_session_id`` is an explicit request: an agent missing from the local
        store is fatal. Otherwise the Forge session id names a durable agent id, so a
        restarted session finds its own conversation; a new session creates it.
        """
        if self._resume_session_id:
            agent_id = self._resume_session_id
            if not await self._find_agent(agent_id):
                raise RuntimeError(
                    f"Grok Build agent {agent_id!r} is not in the local agent store at "
                    f"{self._state_root} for {self.workspace_dir}; it cannot be resumed"
                )
            return await self._resume(agent_id)
        if not self._requested_session_id:
            return await self._client.agents.create(self._agent_options())
        agent_id = self._requested_session_id
        if not agent_id.startswith("agent-"):
            agent_id = f"agent-{agent_id}"
        if await self._find_agent(agent_id):
            return await self._resume(agent_id)
        return await self._client.agents.create(self._agent_options(agent_id))

    async def _resume(self, agent_id: str) -> Any:
        logger.info("Grok Build: resuming SDK agent %s", agent_id)
        # Inline MCP servers and the model are not persisted; they are passed again.
        agent = await self._client.agents.resume(agent_id, self._agent_options())
        self._system_prompt_sent = True
        return agent

    async def stop(self) -> None:
        await self._teardown()

    async def _teardown(self) -> None:
        """Cancel the run, close the agent and the bridge. Safe to call repeatedly."""
        errors: list[BaseException] = []
        current = asyncio.current_task()
        for task in list(self._background):
            if task is not current:
                task.cancel()
        run = self._run
        if run is not None:
            try:
                await self._cancel_run(run)
            except Exception as exc:
                logger.error("Grok Build: cancelling the run on stop failed: %r", exc)
                errors.append(exc)
        turn = self._turn_task
        if turn is not None and turn is not current and not turn.done():
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)
        agent, client = self._agent, self._client
        self._agent = None
        self._client = None
        self._run = None
        self._turn_task = None
        self._followups.clear()
        self._open_tools.clear()
        if agent is not None:
            try:
                await agent.close()
            except Exception as exc:
                logger.error("Grok Build: closing agent %s failed: %r", self._session_id, exc)
                errors.append(exc)
        if client is not None:
            try:
                await client.aclose()
            except Exception as exc:
                logger.error("Grok Build: closing the SDK bridge failed: %r", exc)
                errors.append(exc)
        if errors:
            raise errors[0]

    def _spawn(self, coro: Awaitable[Any], label: str) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self._background.add(task)

        def _done(done: asyncio.Task) -> None:
            self._background.discard(done)
            if done.cancelled():
                return
            exc = done.exception()
            if exc is not None:
                logger.error("Grok Build %s failed: %r", label, exc)

        task.add_done_callback(_done)
        return task

    # ------------------------------------------------------------------
    # Turns
    # ------------------------------------------------------------------

    async def send_message(
        self, content: str, *, msg_id: str | None = None, request_id: str | None = None
    ) -> None:
        """Start one run for ``content`` and return once the SDK accepted it.

        The run streams in a task this transport owns, so the broker's per-attempt
        delivery timeout bounds only the hand-off, never the turn. A message that
        arrives while a run is going waits for it (the broker steers active turns
        through ``send_control`` instead).
        """
        async with self._send_lock:
            if self._agent is None:
                await self.start()
            if self._agent is None:
                raise RuntimeError("Grok Build transport is still starting; send again shortly")
            previous = self._turn_task
            if previous is not None and not previous.done():
                await asyncio.wait({previous})
            text = content
            if self._system_prompt and not self._system_prompt_sent:
                text = _SYSTEM_PROMPT_TEMPLATE.format(system=self._system_prompt, message=content)
            self._last_result = None
            started = time.monotonic()
            run = await self._agent.send(text, SendOptions(model=self._selection()))
            self._system_prompt_sent = True
            self._run = run
            self._turn_task = self._spawn(self._drive_run(run, started), "turn")

    async def _drive_run(self, run: Any, started: float) -> None:
        try:
            async with asyncio.timeout(self._turn_timeout_s):
                async for message in run.messages():
                    await self._handle_message(message)
                result = await run.wait()
        except TimeoutError:
            message = (
                f"The Grok Build run did not finish within grok_build.turn_timeout_s="
                f"{self._turn_timeout_s:g}s and was cancelled; raise grok_build.turn_timeout_s "
                "for longer unattended runs"
            )
            logger.error("Grok Build: %s (run %s)", message, getattr(run, "id", ""))
            await self._flush_tool_uses()
            await self._finish(
                stop_reason="timeout",
                is_error=True,
                started=started,
                usage=getattr(run, "usage", None),
                error=message,
            )
            await self._cancel_run(run)
            raise GrokBuildTurnTimeoutError(message) from None
        except asyncio.CancelledError:
            await self._finish(
                stop_reason="cancelled",
                is_error=True,
                started=started,
                usage=None,
                error="The session was stopped while this run was going, so it was ended.",
            )
            raise
        except Exception as exc:
            await self._finish(
                stop_reason="error",
                is_error=True,
                started=started,
                usage=getattr(run, "usage", None),
                error=f"The Grok Build run failed: {exc!r}",
            )
            raise
        finally:
            if self._run is run:
                self._run = None
            self._dispatch_followups()
        await self._flush_tool_uses()
        stop_reason, is_error = _RUN_OUTCOMES.get(result.status, ("error", True))
        error = None
        if is_error:
            error = result.error_message or result.error_code or f"run {result.status}"
        await self._finish(
            stop_reason=stop_reason,
            is_error=is_error,
            started=started,
            usage=result.usage,
            text=result.result or "",
            duration_ms=result.duration_ms,
            error=error,
        )

    def _dispatch_followups(self) -> None:
        if not self._followups or self._agent is None:
            return
        text = "\n\n".join(self._followups)
        self._followups.clear()
        logger.info("Grok Build: sending steered text as the next run (%d chars)", len(text))
        self._spawn(self.send_message(text), "follow-up")

    async def _cancel_run(self, run: Any) -> None:
        if run.status in _TERMINAL_RUN_STATUSES:
            return
        await run.cancel()

    # ------------------------------------------------------------------
    # Event normalisation
    # ------------------------------------------------------------------

    async def _emit(self, data: dict) -> None:
        filtered = _filter_event(data)
        if filtered is None or self._event_callback is None:
            return
        result = self._event_callback(filtered)
        if asyncio.iscoroutine(result):
            await result

    def _assistant_event(self, blocks: list[dict]) -> dict:
        return {
            "type": "assistant",
            "message": {"model": self._model, "content": blocks},
            "content": blocks,
        }

    def _user_event(self, blocks: list[dict]) -> dict:
        return {"type": "user", "message": {"content": blocks}, "content": blocks}

    async def _handle_message(self, message: Any) -> None:
        kind = _message_type(message)
        if kind == "tool_call" and message.status == _RUNNING_TOOL_STATUS:
            self._track_tool(message)
            return
        await self._flush_tool_uses()
        match kind:
            case "assistant":
                await self._handle_assistant(message)
            case "thinking":
                if message.text:
                    await self._emit(
                        {
                            "type": "content_block_delta",
                            "delta": {"type": "thinking_delta", "thinking": message.text},
                        }
                    )
            case "tool_call":
                await self._finish_tool(message)
            case "status":
                await self._emit(
                    {
                        "type": "system",
                        "subtype": "status",
                        "status": message.status,
                        "message": message.message,
                    }
                )
            case "task":
                await self._emit(
                    {
                        "type": "system",
                        "subtype": "task",
                        "status": message.status,
                        "text": message.text,
                    }
                )
            case "summary":
                await self._emit(
                    {
                        "type": "system",
                        "subtype": "summary",
                        "status": message.status,
                        "fallback": message.fallback,
                    }
                )
            case "system":
                await self._emit(
                    {
                        "type": "system",
                        "subtype": message.subtype,
                        "model": self._model,
                        "tools": list(message.tools),
                    }
                )
            case "request":
                self._run_request_id = message.request_id
                logger.debug("Grok Build run request id %s", message.request_id)
            case "usage" | "user":
                # Per-turn usage is summed into the run's result; the user message is
                # the prompt this transport sent.
                logger.debug("Grok Build %s message", kind)
            case _:
                logger.warning("Grok Build: unhandled SDK message %r", message)

    async def _handle_assistant(self, message: Any) -> None:
        for block in message.message.content:
            block_type = getattr(block, "type", None)
            if block_type == "text" and block.text:
                await self._emit(
                    {
                        "type": "content_block_delta",
                        "delta": {"type": "text_delta", "text": block.text},
                    }
                )
                continue
            if block_type == "tool_use" and block.id not in self._open_tools:
                self._open_tools[block.id] = {
                    "name": map_grok_build_tool(block.name),
                    "args": block.input,
                    "started_at": _utc_now_iso(),
                    "emitted": False,
                }
        await self._flush_tool_uses()

    def _track_tool(self, message: Any) -> None:
        entry = self._open_tools.get(message.call_id)
        if entry is None:
            entry = {
                "name": map_grok_build_tool(message.name),
                "args": None,
                "started_at": _utc_now_iso(),
                "emitted": False,
            }
            self._open_tools[message.call_id] = entry
        if message.args is not None and not entry["emitted"]:
            entry["args"] = message.args

    async def _flush_tool_uses(self) -> None:
        for call_id, entry in self._open_tools.items():
            if entry["emitted"]:
                continue
            entry["emitted"] = True
            await self._emit(
                self._assistant_event(
                    [
                        {
                            "type": "tool_use",
                            "id": call_id,
                            "name": entry["name"],
                            "input": entry["args"] if entry["args"] is not None else {},
                        }
                    ]
                )
            )

    async def _finish_tool(self, message: Any) -> None:
        if message.call_id not in self._open_tools:
            self._track_tool(message)
            await self._flush_tool_uses()
        entry = self._open_tools.pop(message.call_id)
        block: dict[str, Any] = {
            "type": "tool_result",
            "tool_use_id": message.call_id,
            "content": _text_payload(message.result),
            TOOL_STARTED_AT: entry["started_at"],
            TOOL_ENDED_AT: _utc_now_iso(),
        }
        if str(message.status).lower() in _ERROR_TOOL_STATUSES:
            block["is_error"] = True
        await self._emit(self._user_event([block]))

    def _model_usage(self, usage: Any) -> dict[str, dict[str, int]]:
        """``modelUsage`` from the SDK's TokenUsage, or nothing when it reported none.

        The SDK counts cache reads and writes inside ``input_tokens``; consumers add
        ``inputTokens`` and the cache fields, so the uncached part goes in
        ``inputTokens``. ``reasoning_tokens`` is a subset of ``output_tokens``.
        Raises :class:`_UsageContractError` when the numbers break that contract.
        """
        if usage is None:
            return {}
        cache_read = usage.cache_read_tokens
        cache_write = usage.cache_write_tokens
        uncached = usage.input_tokens - cache_read - cache_write
        if uncached < 0:
            raise _UsageContractError(
                f"Grok Build reported input_tokens={usage.input_tokens} below its cache "
                f"reads ({cache_read}) plus writes ({cache_write}); the SDK's usage "
                "contract changed, so this turn's usage is not reported"
            )
        return {
            self._model: {
                "inputTokens": uncached,
                "outputTokens": usage.output_tokens,
                "cacheReadInputTokens": cache_read,
                "cacheCreationInputTokens": cache_write,
                "reasoningOutputTokens": usage.reasoning_tokens or 0,
            }
        }

    async def _finish(
        self,
        *,
        stop_reason: str,
        is_error: bool,
        started: float,
        usage: Any,
        text: str = "",
        duration_ms: int | None = None,
        error: str | None = None,
    ) -> None:
        """Emit the turn's result. Every run ends in exactly one."""
        self._open_tools.clear()
        if usage is None and stop_reason == "end_turn":
            logger.warning("Grok Build: run %s finished without token usage", self._session_id)
        usage_error = None
        try:
            model_usage = self._model_usage(usage)
        except _UsageContractError as exc:
            # The result must still go out (a turn without one never closes); the
            # usage is withheld rather than reported wrong, and said so loudly.
            logger.error("Grok Build: %s", exc)
            model_usage = {}
            usage_error = str(exc)
        result: dict[str, Any] = {
            "type": "result",
            "subtype": "error_during_execution" if is_error else "success",
            "is_error": is_error,
            "stop_reason": stop_reason,
            "duration_ms": duration_ms or int((time.monotonic() - started) * 1000),
            "result": text,
            "modelUsage": model_usage,
            "session_id": self._session_id,
            "sessionId": self._session_id,
        }
        if error:
            result["error"] = error
        if usage_error:
            result["usage_error"] = usage_error
        self._last_result = result
        await self._emit(result)

    # ------------------------------------------------------------------
    # Models and effort
    # ------------------------------------------------------------------

    def _require_model(self, model: str) -> Any:
        sdk_model = self._catalogue.get(model)
        if sdk_model is None:
            available = ", ".join(sorted(self._catalogue)) or "none"
            raise RuntimeError(
                f"Grok Build model {model!r} is not in this account's catalogue "
                f"(available: {available}). Pick one of those, or use an API key whose "
                "account offers it."
            )
        return sdk_model

    def _effort_levels(self, model: str) -> list[str]:
        parameter = _effort_parameter(self._require_model(model))
        if parameter is None:
            return []
        return [value.value for value in parameter.values]

    def _selection(self) -> ModelSelection:
        params: list[ModelParameterValue] = []
        if self._effort:
            parameter = _effort_parameter(self._catalogue[self._model])
            params.append(ModelParameterValue(id=parameter.id, value=self._effort))
        return ModelSelection(id=self._model, params=params)

    @property
    def available_models(self) -> list[str]:
        """Model ids the account's catalogue offers (bare SDK ids)."""
        return list(self._catalogue)

    @property
    def sdk_models(self) -> list[Any]:
        """The account catalogue as the SDK returned it (``SDKModel`` values)."""
        return list(self._catalogue.values())

    async def get_effort(self) -> dict:
        levels = self._effort_levels(self._model) if self._catalogue else []
        return {
            "current": self._effort,
            "levels": levels,
            "mutable": bool(levels),
            "applies_to": "next_turn",
        }

    # ------------------------------------------------------------------
    # Controls
    # ------------------------------------------------------------------

    async def interrupt(self) -> None:
        self._followups.clear()
        run = self._run
        if run is None:
            return
        logger.info("Grok Build: interrupting run %s", getattr(run, "id", ""))
        await self._cancel_run(run)

    async def send_control(self, subtype: str, **kwargs: object) -> None:
        match subtype:
            case "interrupt":
                await self.interrupt()
            case "steer" | "redirect":
                text = str(kwargs.get("content") or "")
                if text:
                    await self._steer(text, kwargs)
            case "set_effort":
                effort = str(kwargs.get("effort") or "")
                self._effort = validate_effort(effort, self._effort_levels(self._model))
            case "set_model":
                await self._set_model(str(kwargs.get("model") or ""))
            case _:
                raise ValueError(f"GrokBuildSDKTransport does not support control {subtype!r}")

    async def _set_model(self, requested: str) -> None:
        model = bare_model_id(requested)
        self._require_model(model)
        if self._effort and self._effort not in self._effort_levels(model):
            logger.info(
                "Grok Build: effort %r is not offered by %s; the next run uses its default",
                self._effort,
                model,
            )
            self._effort = ""
        self._model = model

    async def _steer(self, text: str, kwargs: Mapping[str, object]) -> None:
        run = self._run
        if run is None:
            await self.send_message(
                text,
                msg_id=str(kwargs.get("msg_id") or "") or None,
                request_id=str(kwargs.get("request_id") or "") or None,
            )
            return
        try:
            outcome = await run.steer(text)
        except (FeatureUnavailableError, UnsupportedRunOperationError) as exc:
            logger.info(
                "Grok Build: run %s cannot be steered (%s); cancelling it and sending the "
                "text as the next run",
                getattr(run, "id", ""),
                exc,
            )
            self._followups.append(text)
            await self._cancel_run(run)
            return
        if outcome == "complete_delivered" or isinstance(outcome, SteerQueued):
            return
        if outcome == "revert_to_followup":
            logger.info("Grok Build: the run did not take the steer; it follows the run")
            self._followups.append(text)
            return
        raise RuntimeError(f"Grok Build returned an unknown steer outcome {outcome!r}")

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def model(self) -> str:
        """The Forge catalogue id (``grok-build/<sdk id>``)."""
        return f"{GROK_BUILD_MODEL_PREFIX}{self._model}"

    @property
    def session_id(self) -> str | None:
        """The SDK agent id; pass it back as ``resume_session_id`` to resume."""
        return self._session_id

    @property
    def last_result(self) -> dict | None:
        return self._last_result

    @property
    def is_alive(self) -> bool:
        return self._client is not None and self._agent is not None

    @property
    def is_turn_active(self) -> bool:
        return self._turn_task is not None and not self._turn_task.done()

    @property
    def capabilities(self) -> TransportCapabilities:
        return TransportCapabilities(
            send_message=True,
            session_resume=True,
            interrupt=True,
            steer=True,
            steering_mode="live",
            set_model=True,
            set_effort=True,
        )


__all__ = [
    "GROK_BUILD_MODEL_PREFIX",
    "GrokBuildSDKTransport",
    "GrokBuildTurnTimeoutError",
    "bare_model_id",
    "catalogue_entries",
    "map_grok_build_tool",
]
