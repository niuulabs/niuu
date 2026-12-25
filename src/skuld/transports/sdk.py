"""SDKTransport — Claude SDK adapter with stream-json compatibility.

Uses ``claude-agent-sdk`` to manage the underlying Claude CLI lifecycle while
converting typed SDK messages back into the dict events Skuld already emits.

Known gaps versus ``PersistentSubprocessTransport``:

- No slash-command transport surface such as ``/clear`` or ``/compact``.
- Mid-turn injection still requires ``interrupt()`` followed by a new query,
  which drops the in-flight partial assistant turn per SDK semantics.
- The SDK is alpha software; this adapter is pinned to the 0.1.x line.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import uuid
from dataclasses import asdict
from typing import Any

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient
from claude_agent_sdk.types import (
    AssistantMessage,
    ConversationResetMessage,
    RateLimitEvent,
    ResultMessage,
    ServerToolResultBlock,
    ServerToolUseBlock,
    StreamEvent,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from niuu.adapters.cli.runtime import filter_cli_event as _filter_event
from niuu.ports.cli import CLITransport, McpServerOutcome, TransportCapabilities
from skuld.claude_auth import ClaudeAuthMode
from skuld.claude_permission import (
    DEFAULT_CLAUDE_PERMISSION_MODE,
    resolve_claude_permission_mode,
)
from skuld.slash_commands import build_slash_command_catalog, compose_slash_command_text
from skuld.transports.claude_env import claude_spawn_env
from skuld.transports.claude_mcp_answers import status_outcome
from skuld.transports.claude_policy import ClaudeToolPolicy
from skuld.transports.claude_text_identity import ClaudeTextIdentity
from skuld.transports.mcp_config import (
    build_claude_mcp_payload,
    build_sdk_mcp_servers,
    require_connected_mcp_servers,
)
from skuld.transports.session_env import (
    masking_inherited_credentials,
    sdk_version_probe_skipped_with_credentials,
)
from skuld.transports.session_tools import SessionTools, compose_prompt
from skuld.transports.tool_shims import ensure_codex_tool_shims

logger = logging.getLogger("skuld.transport")

_TRANSIENT_ERROR_RE = re.compile(
    r"(internal server error|server-side issue|try again in a moment|"
    r"status\.claude\.com|overloaded)",
    re.IGNORECASE,
)
_MAX_TRANSIENT_RETRIES = 1
_DEFAULT_TURN_TIMEOUT_S = 0.0
#: The largest single stdout line (one stream-json message) the SDK reads. Its own default is
#: 1 MiB, which one Read of a screenshot (the image rides base64 in the tool result) passes; the
#: reader then stops for good. The node's setting (``claude_sdk_max_message_bytes``) is passed.
_DEFAULT_MAX_MESSAGE_BYTES = 64 * 1024 * 1024


def _claude_effort_for_model(model: str) -> str:
    """Reasoning effort to push a new Claude session to, by model.

    Effort scale (Anthropic): low < medium < high < xhigh < max (default high).
    Claude Code's "ultracode" == `xhigh` (NOT a separate level), which Anthropic
    recommends for Opus 4.7/4.8 coding (`max` overthinks + costs more, reserved for
    frontier problems). `xhigh` is Opus-4.7/4.8 only; `max` covers Sonnet 4.6 /
    Opus 4.6. Unknown models fall back to the SDK default to avoid API rejection.
    """
    m = (model or "").lower()
    if "opus-4-8" in m or "opus-4-7" in m:
        return "xhigh"
    if "opus-4-6" in m or "sonnet-4-6" in m or "opus-4-5" in m:
        return "max"
    return "high"


_SDK_TIMEOUT_RECOVERY_PROMPT = (
    "Time budget reached. Stop exploring and conclude immediately using the current "
    "workspace state. Do not do more investigation. Return only the required final "
    "outcome block for this task."
)


def _content_block_to_dict(block: object) -> dict[str, Any]:
    """Translate SDK content blocks into Anthropic-style stream-json blocks."""
    if isinstance(block, TextBlock):
        return {"type": "text", "text": block.text}
    if isinstance(block, ThinkingBlock):
        return {
            "type": "thinking",
            "thinking": block.thinking,
            "signature": block.signature,
        }
    if isinstance(block, ToolUseBlock):
        return {
            "type": "tool_use",
            "id": block.id,
            "name": block.name,
            "input": block.input,
        }
    if isinstance(block, ToolResultBlock):
        payload: dict[str, Any] = {
            "type": "tool_result",
            "tool_use_id": block.tool_use_id,
        }
        if block.content is not None:
            payload["content"] = block.content
        if block.is_error is not None:
            payload["is_error"] = block.is_error
        return payload
    if isinstance(block, ServerToolUseBlock):
        return {
            "type": "server_tool_use",
            "id": block.id,
            "name": block.name,
            "input": block.input,
        }
    if isinstance(block, ServerToolResultBlock):
        return {
            "type": "advisor_tool_result",
            "tool_use_id": block.tool_use_id,
            "content": block.content,
        }
    raise TypeError(f"Unsupported SDK content block: {type(block).__name__}")


def _to_stream_json(message: object) -> dict[str, Any] | None:
    """Convert an SDK message object into the broker's existing dict event shape."""
    if isinstance(message, UserMessage):
        content = message.content
        if isinstance(content, list):
            content = [_content_block_to_dict(block) for block in content]

        payload: dict[str, Any] = {
            "type": "user",
            "message": {"role": "user", "content": content},
        }
        if message.parent_tool_use_id:
            payload["parent_tool_use_id"] = message.parent_tool_use_id
        if message.tool_use_result is not None:
            payload["tool_use_result"] = message.tool_use_result
        if message.uuid:
            payload["uuid"] = message.uuid
        return payload

    if isinstance(message, AssistantMessage):
        payload = {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [_content_block_to_dict(block) for block in message.content],
                "model": message.model,
            },
        }
        if message.parent_tool_use_id:
            payload["parent_tool_use_id"] = message.parent_tool_use_id
        if message.error is not None:
            payload["error"] = message.error
        if message.usage is not None:
            payload["message"]["usage"] = message.usage
        if message.message_id:
            payload["message"]["id"] = message.message_id
        if message.stop_reason:
            payload["message"]["stop_reason"] = message.stop_reason
        if message.session_id:
            payload["session_id"] = message.session_id
        if message.uuid:
            payload["uuid"] = message.uuid
        return payload

    if isinstance(message, SystemMessage):
        return dict(message.data)

    if isinstance(message, ConversationResetMessage):
        # Native totals restart with this conversation. Preserve its identity so
        # the durable usage projection does not mistake a reset for compaction.
        return {
            "type": "conversation_reset",
            "session_id": message.session_id,
            "new_conversation_id": message.new_conversation_id,
            "uuid": message.uuid,
        }

    if isinstance(message, ResultMessage):
        payload = {
            "type": "result",
            "subtype": message.subtype,
            "duration_ms": message.duration_ms,
            "duration_api_ms": message.duration_api_ms,
            "is_error": message.is_error,
            "num_turns": message.num_turns,
            "session_id": message.session_id,
        }
        if message.stop_reason is not None:
            payload["stop_reason"] = message.stop_reason
        if message.total_cost_usd is not None:
            payload["total_cost_usd"] = message.total_cost_usd
        if message.usage is not None:
            payload["usage"] = message.usage
        if message.result is not None:
            payload["result"] = message.result
        if message.structured_output is not None:
            payload["structured_output"] = message.structured_output
        if message.model_usage is not None:
            payload["modelUsage"] = message.model_usage
        if message.permission_denials is not None:
            payload["permission_denials"] = message.permission_denials
        if message.deferred_tool_use is not None:
            payload["deferred_tool_use"] = asdict(message.deferred_tool_use)
        if message.errors is not None:
            payload["errors"] = message.errors
        if message.uuid:
            payload["uuid"] = message.uuid
        return payload

    if isinstance(message, StreamEvent):
        event = dict(message.event)
        event_type = event.get("type")

        # Claude SDK partial streaming uses Anthropic wire events like
        # ``message_start`` and ``content_block_delta``. Normalize the start
        # event into the Skuld-style ``assistant`` frame so existing UIs know
        # when to create a running assistant bubble before the deltas arrive.
        if event_type == "message_start":
            raw_message = event.get("message", {})
            if isinstance(raw_message, dict):
                payload: dict[str, Any] = {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": raw_message.get("content", []),
                        "model": raw_message.get("model"),
                    },
                }
                usage = raw_message.get("usage")
                if usage is not None:
                    payload["message"]["usage"] = usage
                message_id = raw_message.get("id")
                if isinstance(message_id, str) and message_id:
                    payload["message"]["id"] = message_id
                stop_reason = raw_message.get("stop_reason")
                if stop_reason is not None:
                    payload["message"]["stop_reason"] = stop_reason
                event = payload

        event.setdefault("session_id", message.session_id)
        event.setdefault("uuid", message.uuid)
        if message.parent_tool_use_id is not None:
            event.setdefault("parent_tool_use_id", message.parent_tool_use_id)
        return event

    if isinstance(message, RateLimitEvent):
        return {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": message.rate_limit_info.status,
                "resetsAt": message.rate_limit_info.resets_at,
                "rateLimitType": message.rate_limit_info.rate_limit_type,
                "utilization": message.rate_limit_info.utilization,
                "overageStatus": message.rate_limit_info.overage_status,
                "overageResetsAt": message.rate_limit_info.overage_resets_at,
                "overageDisabledReason": message.rate_limit_info.overage_disabled_reason,
                **message.rate_limit_info.raw,
            },
            "session_id": message.session_id,
            "uuid": message.uuid,
        }

    logger.debug("Skipping unsupported SDK message: %s", type(message).__name__)
    return None


def _format_answer_message(questions: list[dict[str, Any]], answers: object) -> str:
    """Build the tool_result text the model reads after a human answers an
    AskUserQuestion. `answers` is a list aligned to `questions`, each entry like
    {"answer": str | list[str]} (optionally "header"/"question"). Tolerant of
    shape drift from clients."""
    answer_list = answers if isinstance(answers, list) else []
    lines: list[str] = []
    for i, q in enumerate(questions):
        entry = answer_list[i] if i < len(answer_list) else {}
        chosen: object = entry.get("answer") if isinstance(entry, dict) else entry
        if isinstance(chosen, list):
            chosen = ", ".join(str(c) for c in chosen)
        header = ""
        if isinstance(q, dict):
            header = str(q.get("header") or q.get("question") or "")
        label = header or f"Question {i + 1}"
        lines.append(f"- {label}: {chosen if chosen not in (None, '') else '(no answer)'}")
    body = "\n".join(lines) if lines else "(no answer)"
    return f"The user answered your question(s):\n{body}\nProceed using these answers."


class SDKTransport(CLITransport):
    """Claude SDK-backed transport that preserves existing broker event shapes."""

    def __init__(
        self,
        workspace_dir: str,
        model: str = "",
        skip_permissions: bool = False,
        claude_permission_mode: str = DEFAULT_CLAUDE_PERMISSION_MODE,
        agent_teams: bool = False,
        system_prompt: str = "",
        mcp_servers: list[dict] | None = None,
        turn_timeout_s: float = _DEFAULT_TURN_TIMEOUT_S,
        resume_session_id: str | None = None,
        ask_user_question_enabled: bool = False,
        session_tools: SessionTools | None = None,
        model_gateway_url: str = "",
        model_gateway_token: str = "",
        read_only_mcp_only: bool = False,
        allowed_mcp_tools: list[str] | None = None,
        mcp_startup_timeout_seconds: float = 30.0,
        mcp_status_poll_interval_seconds: float = 0.1,
        claude_tool_policy: ClaudeToolPolicy | None = None,
        claude_auth: ClaudeAuthMode = "subscription",
        claude_oauth_token_file: str | None = None,
        claude_sdk_max_message_bytes: int = _DEFAULT_MAX_MESSAGE_BYTES,
    ) -> None:
        super().__init__()
        if claude_sdk_max_message_bytes <= 0:
            raise ValueError("claude_sdk_max_message_bytes must be positive")
        self._max_message_bytes = claude_sdk_max_message_bytes
        self._claude_auth = claude_auth
        self._claude_oauth_token_file = claude_oauth_token_file
        for value in (mcp_startup_timeout_seconds, mcp_status_poll_interval_seconds):
            if not math.isfinite(value) or value <= 0:
                raise ValueError(
                    "MCP startup timeout and polling interval must be finite and positive"
                )
        self._mcp_startup_timeout_seconds = mcp_startup_timeout_seconds
        self._mcp_status_poll_interval_seconds = mcp_status_poll_interval_seconds
        self.workspace_dir = workspace_dir
        self._session_tools = session_tools
        self._model = model
        self._model_gateway_url = model_gateway_url
        self._model_gateway_token = model_gateway_token
        self._read_only_mcp_only = read_only_mcp_only
        self._allowed_mcp_tools = list(allowed_mcp_tools or [])
        self._tool_policy = claude_tool_policy
        # A policy is a boundary: nothing the node's own mode, agent teams or the permission
        # callback would allow may widen it.
        bounded = read_only_mcp_only or claude_tool_policy is not None
        self._skip_permissions = skip_permissions and not bounded
        self._claude_permission_mode = resolve_claude_permission_mode(claude_permission_mode)
        self._agent_teams = agent_teams and not bounded
        self._system_prompt = system_prompt
        self._resume_session_id = (resume_session_id or "").strip() or None
        self._ask_user_question_enabled = ask_user_question_enabled and not bounded
        self._raw_mcp_servers = list(mcp_servers or [])
        self._mcp_servers = build_sdk_mcp_servers(mcp_servers or [])
        self._turn_timeout_s = max(float(turn_timeout_s or 0.0), 0.0)
        self._send_lock = asyncio.Lock()
        self._client: ClaudeSDKClient | None = None
        self._connected = False
        self._session_id: str | None = None
        self._last_result: dict[str, Any] | None = None
        self._turn_active = False
        self._pending_steers: list[str] = []
        # Display names of the people whose steers wait in _pending_steers, when the
        # broker attributed them (their text already opens with "[<name>] ").
        self._pending_steer_authors: list[str] = []
        self._steer_interrupt_requested = False
        # AskUserQuestion human-in-the-loop: request_id -> Future resolved when a
        # client answers (via send_control "ask_user_answer"). See
        # _handle_ask_user_question / _on_can_use_tool.
        self._pending_questions: dict[str, asyncio.Future] = {}
        self._question_seq = 0
        # Slash commands + skills advertised in the CLI's system/init event
        # (bare names); rich catalog built lazily and cached.
        self._slash_commands: list[str] = []
        self._skills: list[str] = []
        self._slash_command_catalog: list[dict] | None = None
        # Pairs each streamed text block with its assistant snapshot (see the module).
        self._text_identity = ClaudeTextIdentity()

    @property
    def capabilities(self) -> TransportCapabilities:
        return TransportCapabilities(
            session_resume=True,
            interrupt=True,
            steer=True,
            steering_mode="interrupt_resume",
            set_model=True,
            set_permission_mode=True,
            slash_commands=True,
            skills=True,
            # The SDK's CLI sends ``system/init`` only once it runs its first query, so a
            # session launched without a prompt would otherwise read as provisioning forever.
            announces_ready=False,
            send_runs_turn=True,
            mcp_reconnect=True,
        )

    async def reconnect_mcp_servers(self, names: list[str]) -> list[McpServerOutcome]:
        """Claude Code's own ``mcp_reconnect`` for each server, then its live status."""
        client = self._client
        if client is None:
            raise RuntimeError("Claude Code is not running in this session")
        errors: dict[str, str] = {}
        for name in names:
            try:
                await client.reconnect_mcp_server(name)
            except Exception as exc:  # the CLI's refusal is the server's reason
                errors[name] = str(exc) or type(exc).__name__
        status = await client.get_mcp_status()
        return [status_outcome(name, status, errors.get(name)) for name in names]

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def last_result(self) -> dict[str, Any] | None:
        return self._last_result

    @property
    def is_alive(self) -> bool:
        return self._connected and self._client is not None

    @property
    def is_turn_active(self) -> bool:
        return self._turn_active

    async def start(self) -> None:
        """Connect the SDK client."""
        if not self.is_alive:
            await self._connect_client()

    async def stop(self) -> None:
        """Disconnect the SDK client and unblock any pending turn."""
        client = self._client
        self._connected = False
        if client is None:
            return
        try:
            await client.__aexit__(None, None, None)
        except Exception:
            logger.debug("Error stopping Claude SDK client", exc_info=True)
        self._client = None

    async def send_message(
        self, content: str, *, msg_id: str | None = None, request_id: str | None = None
    ) -> None:
        """Send a user turn and emit SDK responses as stream-json dicts."""
        async with self._send_lock:
            prompt = content
            while True:
                # A lost output stream (below) leaves no client: the next prompt reconnects and
                # resumes the conversation.
                if not self.is_alive:
                    await self._connect_client()
                client = self._client
                if client is None:
                    raise RuntimeError("Claude SDK client not connected")
                self._turn_active = True
                self._steer_interrupt_requested = False
                attempt = 0
                timeout_recovery_used = False
                try:
                    while True:
                        try:
                            (
                                last_result_message,
                                last_result_event,
                                visible_output_emitted,
                            ) = await self._run_query(prompt)
                        except TimeoutError:
                            logger.warning(
                                "Claude SDK transport: turn timed out after %.1fs",
                                self._turn_timeout_s,
                            )
                            await client.interrupt()
                            if timeout_recovery_used:
                                raise RuntimeError(
                                    "Claude SDK transport timed out while concluding the turn"
                                )
                            timeout_recovery_used = True
                            prompt = self._timeout_recovery_prompt()
                            continue
                        except Exception as exc:
                            await self._lose_output_stream(exc)
                            break

                        if (
                            last_result_message is not None
                            and last_result_event is not None
                            and self._should_retry_transient_result(
                                last_result_message, last_result_event
                            )
                            and attempt < _MAX_TRANSIENT_RETRIES
                            and not visible_output_emitted
                        ):
                            attempt += 1
                            logger.warning(
                                "Claude SDK transport: retrying transient provider error "
                                "on attempt %s",
                                attempt,
                            )
                            await asyncio.sleep(1.0)
                            continue

                        if last_result_event is not None:
                            await self._emit_event(last_result_event)
                            self._last_result = last_result_event
                        break
                finally:
                    self._turn_active = False

                next_prompt = self._consume_pending_steers()
                if next_prompt is None:
                    return
                logger.info("Claude SDK transport: continuing interrupted turn with steering")
                prompt = next_prompt

    async def _run_query(
        self,
        prompt: str,
    ) -> tuple[ResultMessage | None, dict[str, Any] | None, bool]:
        client = self._client
        if client is None:
            raise RuntimeError("Claude SDK client not connected")

        async def _query_and_consume() -> tuple[ResultMessage | None, dict[str, Any] | None, bool]:
            await client.query(prompt)
            return await self._consume_response(client)

        if self._turn_timeout_s > 0:
            return await asyncio.wait_for(
                _query_and_consume(),
                timeout=self._turn_timeout_s,
            )
        return await _query_and_consume()

    async def _consume_response(
        self,
        client: ClaudeSDKClient,
    ) -> tuple[ResultMessage | None, dict[str, Any] | None, bool]:
        last_result_message: ResultMessage | None = None
        last_result_event: dict[str, Any] | None = None
        visible_output_emitted = False

        async for message in client.receive_response():
            event = await self._translate_sdk_message(message)
            if isinstance(message, ResultMessage):
                last_result_message = message
                if event is not None:
                    last_result_event = event
                break
            if event is not None:
                await self._emit_event(event)
                if self._is_visible_output_event(event):
                    visible_output_emitted = True

        return last_result_message, last_result_event, visible_output_emitted

    async def _lose_output_stream(self, exc: Exception) -> None:
        """The SDK stopped reading Claude's output: say so, and restart Claude on the next prompt.

        The SDK's reader ends for good on its first failure (a message over its buffer limit, a
        line that is not JSON, the CLI's pipe closing), and every later ``receive_response`` ends
        at once. The transport used to stay "alive" with it: Claude kept working, unseen, while
        the broker held the turn it had been building as in progress for good, and served it as
        the trailing ``in_progress`` row below every newer turn. The error frame closes that turn
        (the broker flushes it and records the error); the client is stopped, and the next prompt
        starts Claude again on the same conversation.
        """
        logger.error("Claude SDK transport: lost Claude's output stream: %s", exc)
        await self._emit_event(
            {
                "type": "error",
                "error": {
                    "message": (
                        f"Lost Claude's output ({exc}). Claude was stopped; the next "
                        "message starts it again on this conversation."
                    )
                },
            }
        )
        if self._session_id:
            self._resume_session_id = self._session_id
        await self.stop()

    async def interrupt(self) -> None:
        """Interrupt the in-flight turn if the SDK client is connected.

        Per SDK semantics, the partial assistant turn is dropped while the
        conversation session remains usable for follow-up turns.
        """
        client = self._client
        if client is None:
            return
        await client.interrupt()

    async def _on_can_use_tool(
        self, tool_name: str, tool_input: dict[str, Any], context: object
    ) -> object:
        """Permission callback. AskUserQuestion is routed to a human (blocks until
        a client answers); every other tool is allowed (preserving the prior
        default-mode behavior where the SDK ran without a permission handler).

        ExitPlanMode is intentionally auto-allowed + display-only (product
        decision): we never run formal plan mode, so there is no plan to gate.
        """
        from claude_agent_sdk import PermissionResultAllow

        if tool_name == "AskUserQuestion":
            return await self._handle_ask_user_question(tool_input, context)
        return PermissionResultAllow()

    async def _handle_ask_user_question(
        self, tool_input: dict[str, Any], context: object
    ) -> object:
        """Surface an AskUserQuestion to connected clients and block until one
        answers, then hand the chosen option(s) back to the agent.

        Mechanism (verified live): the SDK's "allow + updated_input" path does NOT
        deliver answers in headless mode (the CLI emits an empty "answered"
        template). Returning a Deny whose *message* states the chosen option(s)
        DOES reach the model as the tool_result, and it continues correctly. So we
        deny-with-answer rather than allow.
        """
        from claude_agent_sdk import PermissionResultDeny

        questions = tool_input.get("questions") if isinstance(tool_input, dict) else None
        if not questions:
            return PermissionResultDeny(message="No questions were provided.")

        self._question_seq += 1
        request_id = f"askq-{self._question_seq}-{uuid.uuid4().hex[:8]}"
        tool_use_id = getattr(context, "tool_use_id", None)
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        self._pending_questions[request_id] = fut

        await self._emit_event(
            {
                "type": "ask_user_question",
                "request_id": request_id,
                "tool_use_id": tool_use_id,
                "questions": questions,
            }
        )

        try:
            answers = await fut
        except asyncio.CancelledError:
            return PermissionResultDeny(
                message="The question was cancelled before the user answered."
            )
        finally:
            self._pending_questions.pop(request_id, None)

        return PermissionResultDeny(message=_format_answer_message(questions, answers))

    def resolve_question(self, request_id: str, answers: object) -> bool:
        """Resolve a pending AskUserQuestion future with a client's answers.
        Returns True if a matching pending question was found."""
        fut = self._pending_questions.get(str(request_id)) if request_id else None
        if fut is None or fut.done():
            return False
        fut.set_result(answers if answers is not None else [])
        return True

    async def send_control(self, subtype: str, **kwargs: object) -> None:
        """Handle runtime control messages against the live SDK session."""
        if subtype == "ask_user_answer":
            request_id = kwargs.get("request_id")
            answers = kwargs.get("answers")
            if not self.resolve_question(str(request_id or ""), answers):
                raise ValueError("Unknown or already answered Claude question")
            await self._emit(
                {
                    "type": "ask_user_resolved",
                    "request_id": str(request_id),
                    "decision": "answered",
                    "accepted": True,
                }
            )
            return

        if subtype == "slash_command":
            command = str(kwargs.get("command") or "")
            arguments = str(kwargs.get("arguments") or kwargs.get("args") or "")
            text = compose_slash_command_text(command, arguments)
            if text:
                logger.info("Claude SDK transport: sending slash command %s", text)
                # send_message self-connects and serializes on the send lock;
                # run it detached so the WS dispatch loop isn't blocked.
                asyncio.create_task(  # noqa: RUF006 — fire-and-forget; turn streams back
                    self._safe_send_message(text),
                    name="claude-slash-command",
                )
            return

        client = self._client
        if client is None:
            return

        if subtype == "interrupt":
            await self.interrupt()
            return

        if subtype == "set_model":
            model = kwargs.get("model")
            if model is None or isinstance(model, str):
                self._model = model or ""
                await client.set_model(model or None)
            return

        if subtype == "set_permission_mode":
            mode = kwargs.get("permissionMode")
            if isinstance(mode, str) and mode:
                await client.set_permission_mode(mode)
            return

        if subtype == "rewind_files":
            user_message_id = kwargs.get("user_message_id")
            if isinstance(user_message_id, str) and user_message_id:
                await client.rewind_files(user_message_id)
            return

        if subtype == "steer":
            content = str(kwargs.get("content") or "").strip()
            if not content:
                return
            if not self._turn_active:
                logger.info("Claude SDK transport: steer requested without an active turn")
                return
            self._queue_steer(content, kwargs.get("author_name"))
            if self._steer_interrupt_requested:
                return
            self._steer_interrupt_requested = True
            await client.interrupt()
            return

        if subtype == "redirect":
            content = str(kwargs.get("content") or "").strip()
            if not content:
                return
            if not self._turn_active:
                await self.send_message(content)
                return
            self._queue_steer(content, kwargs.get("author_name"))
            if self._steer_interrupt_requested:
                return
            self._steer_interrupt_requested = True
            await client.interrupt()
            return

    def _sdk_mcp_servers_option(self) -> dict[str, Any] | str:
        """A 0600 ``--mcp-config`` file path with SessionTools; the SDK dict otherwise."""
        if self._session_tools is None:
            return self._mcp_servers
        path = self._session_tools.write_claude_mcp_config(
            build_claude_mcp_payload(self._raw_mcp_servers)
        )
        return str(path) if path else {}

    def _spawn_env(self) -> dict[str, str]:
        # The claude_auth setting (subscription by default); the gateway when set.
        return claude_spawn_env(
            claude_auth=self._claude_auth,
            claude_oauth_token_file=self._claude_oauth_token_file,
            gateway_url=self._model_gateway_url,
            gateway_token=self._model_gateway_token,
        )

    async def _connect_client(self) -> None:
        env = self._spawn_env()
        if self._agent_teams:
            env["CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS"] = "1"
        tools = self._session_tools
        _, shim_env = ensure_codex_tool_shims(
            self.workspace_dir,
            session_env=tools.env if tools else None,
        )
        if shim_env:
            env.update(shim_env)

        system_prompt = compose_prompt(tools.instructions if tools else "", self._system_prompt)
        option_kwargs = {
            "model": self._model or None,
            # Appended to Claude Code's own prompt: a plain string would replace it, and with
            # it the harness's own tool-use instructions.
            "system_prompt": (
                {"type": "preset", "preset": "claude_code", "append": system_prompt}
                if system_prompt
                else None
            ),
            "cwd": self.workspace_dir,
            "mcp_servers": self._sdk_mcp_servers_option(),
            "include_partial_messages": True,
            "thinking": {"type": "adaptive", "display": "summarized"},
            # Push new sessions to the highest sensible reasoning effort by model
            # (xhigh = Claude Code's "ultracode" level on Opus 4.7/4.8; max on
            # Sonnet 4.6 / Opus 4.6). Anthropic `effort` param.
            "effort": _claude_effort_for_model(self._model),
            # A fresh Forge session must NEVER --continue the cwd's project history.
            "continue_conversation": False,
            # The SDK merges os.environ under this: blank the broker's credentials.
            "env": masking_inherited_credentials(env),
            "max_buffer_size": self._max_message_bytes,
        }
        if tools and tools.claude_plugin_dirs:
            option_kwargs["plugins"] = [
                {"type": "local", "path": str(path)} for path in tools.claude_plugin_dirs
            ]
        if self._read_only_mcp_only:
            option_kwargs.update(
                {
                    "tools": [],
                    "strict_mcp_config": True,
                    "allowed_tools": self._allowed_mcp_tools,
                    "permission_mode": "dontAsk",
                }
            )
        if self._tool_policy is not None and not self._read_only_mcp_only:
            option_kwargs.update(self._tool_policy.sdk_options())
        if self._ask_user_question_enabled and not self._read_only_mcp_only:
            # Route tool permissions through our handler so AskUserQuestion can
            # be answered by a human (blocks until a client responds); all other
            # tools are allowed. Requires streaming mode (we use it). NOTE: when
            # skip_permissions sets bypassPermissions below, the SDK bypasses
            # this callback entirely — so interactive Q&A only works on the
            # default (non-bypass) permission path.
            option_kwargs["can_use_tool"] = self._on_can_use_tool
        if self._skip_permissions:
            option_kwargs["permission_mode"] = self._claude_permission_mode
        if self._resume_session_id:
            # Reload the prior conversation so the agent continues where it
            # left off. ClaudeAgentOptions.resume is supported by the pinned SDK.
            # Do NOT also set session_id — the SDK forbids session_id + resume
            # unless fork_session is set.
            option_kwargs["resume"] = self._resume_session_id
        else:
            # No explicit resume: pin a brand-new Claude session id so the CLI
            # starts FRESH instead of attaching to the cwd's most-recent native
            # session (~/.claude/projects/<hashed-cwd>/) — the "new session
            # continues the folder's old history" bug. --session-id needs a UUID.
            option_kwargs["session_id"] = str(uuid.uuid4())
        options = ClaudeAgentOptions(**option_kwargs)
        client = ClaudeSDKClient(options)
        with sdk_version_probe_skipped_with_credentials():
            self._client = await client.__aenter__()
        if self._read_only_mcp_only:
            try:
                await self._wait_for_required_mcp_servers()
            except Exception:
                await client.__aexit__(None, None, None)
                self._client = None
                raise
        self._connected = True

    async def _wait_for_required_mcp_servers(self) -> None:
        client = self._client
        if client is None:
            raise RuntimeError("Claude SDK client not connected")
        required_names = set(self._mcp_servers)
        try:
            async with asyncio.timeout(self._mcp_startup_timeout_seconds):
                while True:
                    response = await client.get_mcp_status()
                    statuses = response.get("mcpServers") if isinstance(response, dict) else None
                    try:
                        require_connected_mcp_servers(statuses, required_names)
                        return
                    except RuntimeError:
                        reported = {
                            str(item.get("name") or ""): str(item.get("status") or "unknown")
                            for item in statuses or []
                            if isinstance(item, dict) and item.get("name")
                        }
                        if any(
                            reported.get(name, "pending") not in {"pending", "connected"}
                            for name in required_names
                        ):
                            raise
                        await asyncio.sleep(self._mcp_status_poll_interval_seconds)
        except TimeoutError as exc:
            raise RuntimeError("Timed out waiting for required MCP servers to connect") from exc

    async def _translate_sdk_message(self, message: object) -> dict[str, Any] | None:
        self._capture_session_id(message)

        event = _to_stream_json(message)
        if event is None:
            return None

        if isinstance(message, StreamEvent):
            self._text_identity.observe_stream_event(message.event, event)
        elif isinstance(message, AssistantMessage):
            self._text_identity.stamp_snapshot(event)

        filtered = _filter_event(event)
        return filtered

    async def _emit_event(self, event: dict[str, Any]) -> None:
        try:
            await self._emit(event)
        except Exception:
            logger.warning(
                "on_event handler raised for type=%s",
                event.get("type"),
                exc_info=True,
            )

    async def _handle_sdk_message(self, message: object) -> None:
        """Translate and emit one SDK message event.

        Kept as a small wrapper so older tests and callers do not need to know
        about the newer translate/emit split.
        """
        event = await self._translate_sdk_message(message)
        if event is None:
            return
        await self._emit_event(event)
        if isinstance(message, ResultMessage):
            self._last_result = event

    def _capture_session_id(self, message: object) -> None:
        if isinstance(message, SystemMessage) and message.data.get("subtype") == "init":
            self._capture_init_commands(message.data)

        session_id = getattr(message, "session_id", None)
        if isinstance(session_id, str) and session_id:
            self._session_id = session_id
            return

        if not isinstance(message, SystemMessage):
            return
        raw_session_id = message.data.get("session_id")
        if isinstance(raw_session_id, str) and raw_session_id:
            self._session_id = raw_session_id

    def _capture_init_commands(self, data: dict) -> None:
        """Record the slash_commands + skills the CLI advertised at startup."""
        slash = data.get("slash_commands")
        skills = data.get("skills")
        if isinstance(slash, list):
            self._slash_commands = [c for c in slash if isinstance(c, str)]
        if isinstance(skills, list):
            self._skills = [s for s in skills if isinstance(s, str)]
        self._slash_command_catalog = None
        logger.info(
            "Claude SDK transport: captured %d slash commands, %d skills",
            len(self._slash_commands),
            len(self._skills),
        )

    async def discover_slash_commands(self, *, refresh: bool = False) -> list[dict]:
        """Return the rich slash-command catalog (CLI-reported names enriched
        with filesystem descriptions). Cached until init resets it or refresh."""
        if refresh or self._slash_command_catalog is None:
            self._slash_command_catalog = build_slash_command_catalog(
                self._slash_commands,
                self._skills,
                self.workspace_dir,
            )
        return list(self._slash_command_catalog)

    async def _safe_send_message(self, content: str) -> None:
        try:
            await self.send_message(content)
        except Exception:
            logger.warning("Background slash-command send failed", exc_info=True)

    def _queue_steer(self, content: str, author_name: object) -> None:
        """Hold a steer until the interrupted turn continues, remembering who sent it."""
        self._pending_steers.append(content)
        if isinstance(author_name, str) and author_name:
            self._pending_steer_authors.append(author_name)

    def _consume_pending_steers(self) -> str | None:
        """Drain steering updates into the next continuation prompt.

        Merged steers from an attributed session list each person's message under their
        name (each line already opens with "[<name>] ") and say who sent them, instead of
        presuming one "user".
        """
        self._steer_interrupt_requested = False
        if not self._pending_steers:
            return None

        authors = list(dict.fromkeys(self._pending_steer_authors))
        self._pending_steer_authors.clear()
        if len(self._pending_steers) == 1:
            return self._pending_steers.pop(0)

        pending = list(self._pending_steers)
        self._pending_steers.clear()
        if len(authors) > 1:
            intro = "Several people sent steering updates while you were working."
        elif authors:
            intro = f"{authors[0]} sent multiple steering updates while you were working."
        else:
            intro = "The user sent multiple steering updates while you were working."
        lines = [
            intro,
            "Continue the same task and incorporate all of them in order:",
        ]
        lines.extend(f"- {item}" for item in pending)
        return "\n".join(lines)

    @staticmethod
    def _timeout_recovery_prompt() -> str:
        return _SDK_TIMEOUT_RECOVERY_PROMPT

    @staticmethod
    def _is_visible_output_event(event: dict[str, Any]) -> bool:
        event_type = event.get("type")
        if event_type == "assistant":
            message = event.get("message", {})
            if not isinstance(message, dict):
                return False
            content = message.get("content", [])
            return bool(content)
        if event_type == "content_block_start":
            return True
        if event_type == "content_block_delta":
            delta = event.get("delta", {})
            if not isinstance(delta, dict):
                return False
            return bool(delta.get("text") or delta.get("thinking") or delta.get("partial_json"))
        return False

    @staticmethod
    def _should_retry_transient_result(
        message: ResultMessage,
        event: dict[str, Any],
    ) -> bool:
        if not message.is_error:
            return False
        result_text = str(event.get("result") or message.result or "").strip()
        if not result_text:
            return False
        return bool(_TRANSIENT_ERROR_RE.search(result_text))
