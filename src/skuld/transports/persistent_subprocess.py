"""PersistentSubprocessTransport — long-lived Claude with stream-json IO.

Spawns one ``claude -p --input-format stream-json --output-format stream-json``
process per session and keeps stdin held open across turns. Each call to
``send_message`` writes one user-message JSON line to stdin and awaits the
``result`` event that closes the corresponding turn. Subsequent calls reuse
the same process — no respawn, no ``--resume`` reload between turns.

Compared to the original ``SubprocessTransport``:

- No per-turn spawn / cold start.
- No reload of conversation history from disk between turns (Claude
  keeps it in-memory).
- Same Claude CLI flags, no SDK or WebSocket dependency — works around
  the Anthropic endpoint allowlist that breaks ``SdkWebSocketTransport``
  in self-hosted setups.

Two delivery contracts:

- **Turn-end** (the default, Ravn executors): ``send_message`` writes one
  message and returns at the turn's ``result``.
- **Queued** (``queued_delivery=True``, every broker-driven session, LEX-3002):
  ``send_message`` returns once the transport has accepted the message, and the
  transport writes the queued messages to stdin one at a time, each after the
  previous turn's ``result``. The CLI folds a line written during a running
  turn into that turn at its next tool boundary (one ``result`` for both), so
  the transport never writes during a turn. A message id is accepted once: a
  broker retry of an accepted message returns without writing it again.
  With ``replay_user_messages`` the CLI echoes each message (same ``uuid``)
  when it takes it; the transport turns that echo into ``user_consumed``.

``interrupt`` is a stdio ``control_request`` (subtype ``interrupt``). The CLI
honours it in ``-p`` stream-json mode without an ``initialize`` handshake and
ends the turn with a ``result`` of subtype ``error_during_execution``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

from niuu.adapters.cli.runtime import (
    drain_process_stream as _drain_stream,
)
from niuu.adapters.cli.runtime import (
    filter_cli_event as _filter_event,
)
from niuu.adapters.cli.runtime import (
    stop_subprocess as _stop_process,
)
from niuu.ports.cli import CLITransport, TransportCapabilities
from skuld.claude_auth import ClaudeAuthMode
from skuld.claude_permission import (
    DEFAULT_CLAUDE_PERMISSION_MODE,
    resolve_claude_permission_mode,
)
from skuld.slash_commands import build_slash_command_catalog, compose_slash_command_text
from skuld.transports.claude_env import claude_spawn_env
from skuld.transports.claude_policy import ClaudeToolPolicy
from skuld.transports.mcp_config import (
    build_claude_mcp_config,
    require_connected_mcp_servers,
)
from skuld.transports.session_tools import SessionTools, claude_cli_args
from skuld.transports.tool_rules import builtin_tool_names, check_full_tools_rules
from skuld.transports.tool_shims import ensure_codex_tool_shims

logger = logging.getLogger("skuld.transport")


# StreamReader buffer for Claude stdout — single JSON events (esp. tool
# results or large file reads) routinely exceed asyncio's default 64 KB
# line limit and cause LimitOverrunError. 10 MB covers realistic worst
# cases without unbounded memory.
_STDOUT_LINE_LIMIT_BYTES = 10 * 1024 * 1024

# ``--tools ""`` removes every built-in tool, ToolSearch included. With tool
# search on, MCP tools are deferred behind ToolSearch and so unreachable: the
# read-only MCP boundary turns it off.
_TOOL_SEARCH_ENV = "ENABLE_TOOL_SEARCH"
_DISABLE_BACKGROUND_TASKS_ENV = "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"
# Stream-json lines that only come while Claude is in a turn.
_TURN_OUTPUT_TYPES = frozenset({"assistant", "user", "stream_event", "result"})


@dataclass
class _QueuedMessage:
    """One accepted user message, in the order the transport writes it."""

    content: str
    uuid: str
    msg_id: str | None = None
    request_id: str | None = None
    # Set under the stdin lock once the line is on Claude's stdin: only a
    # written message can be interrupted.
    written: bool = False
    # Set when the turn ended (its ``result``, a watchdog, or Claude exiting).
    ended: asyncio.Event = field(default_factory=asyncio.Event)
    # ``run_turn`` waits on this for the turn's own ``result``.
    result: asyncio.Future | None = None


def _format_answer_message(questions: list[dict[str, Any]], answers: object) -> str:
    """Build the tool_result text the model reads after a human answers an
    AskUserQuestion. `answers` is a list aligned to `questions`, each entry like
    {"answer": str | list[str]} (optionally "header"/"question"). Tolerant of
    shape drift from clients. (The headless CLI's native "allow + updatedInput"
    answer path does NOT deliver answers — verified live — so we convey the
    choice via the permission DENY message, which the model reads and acts on.)"""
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
        shown = chosen if chosen not in (None, "") else "(no answer)"
        lines.append(f"- {label}: {shown}")
    body = "\n".join(lines) if lines else "(no answer)"
    return f"The user answered your question(s):\n{body}\nProceed using these answers."


class PersistentSubprocessTransport(CLITransport):
    """Long-lived Claude subprocess driven via stream-json stdin/stdout."""

    def __init__(
        self,
        workspace_dir: str,
        model: str = "",
        skip_permissions: bool = False,
        claude_permission_mode: str = DEFAULT_CLAUDE_PERMISSION_MODE,
        agent_teams: bool = False,
        system_prompt: str = "",
        mcp_servers: list[dict] | None = None,
        resume_session_id: str = "",
        ask_user_question_enabled: bool = False,
        session_tools: SessionTools | None = None,
        model_gateway_url: str = "",
        model_gateway_token: str = "",
        read_only_mcp_only: bool = False,
        allowed_mcp_tools: list[str] | None = None,
        claude_tool_policy: ClaudeToolPolicy | None = None,
        claude_auth: ClaudeAuthMode = "subscription",
        claude_oauth_token_file: str | None = None,
        full_tools: bool = False,
        allowed_builtin_tools: list[str] | None = None,
        reasoning_effort: str | None = None,
        setting_sources: str = "",
        fallback_model: str = "",
        replay_user_messages: bool = False,
        queued_delivery: bool = False,
        control_timeout_s: float = 30.0,
        interrupt_result_timeout_s: float = 30.0,
    ) -> None:
        super().__init__()
        self._claude_auth = claude_auth
        self._claude_oauth_token_file = claude_oauth_token_file
        self._model_gateway_url = model_gateway_url
        self._model_gateway_token = model_gateway_token
        self.workspace_dir = workspace_dir
        self._session_tools = session_tools
        self._model = model
        if read_only_mcp_only and full_tools:
            raise ValueError(
                "read_only_mcp_only and full_tools are exclusive: set one of "
                "claude_stream.read_only_mcp_only and claude_stream.full_tools"
            )
        if full_tools:
            check_full_tools_rules(list(allowed_builtin_tools or []), list(allowed_mcp_tools or []))
        self._read_only_mcp_only = read_only_mcp_only
        self._full_tools = full_tools
        # Both runner modes (LEX-3002 read-only, LEX-3029 full tools) are strict:
        # only the session's MCP servers, every one required at init, tool search
        # off, and permissions decided by --allowedTools under dontAsk (no stdio
        # permission peer, so nothing can wait for a human answer).
        self._strict_runner = read_only_mcp_only or full_tools
        self._allowed_mcp_tools = list(allowed_mcp_tools or [])
        self._tool_policy = claude_tool_policy
        if full_tools and claude_tool_policy is not None:
            raise ValueError(
                "claude_stream.full_tools cannot run a persona that limits its tools: "
                "turn full_tools off or start the session without that persona"
            )
        self._allowed_builtin_tools = list(allowed_builtin_tools or []) if full_tools else []
        # A strict runner or a persona's limits: permissions are already decided.
        bounded = self._strict_runner or claude_tool_policy is not None
        self._skip_permissions = skip_permissions and not bounded
        self._claude_permission_mode = resolve_claude_permission_mode(claude_permission_mode)
        self._agent_teams = agent_teams and not bounded
        self._system_prompt = system_prompt
        self._ask_user_question_enabled = ask_user_question_enabled and not bounded
        self._raw_mcp_servers = list(mcp_servers or [])
        self._mcp_config = build_claude_mcp_config(mcp_servers or [])
        self._process: asyncio.subprocess.Process | None = None
        self._send_lock = asyncio.Lock()
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        # Set when the current turn's ``result`` event arrives. ``None``
        # when no turn is awaiting completion.
        self._turn_done: asyncio.Event | None = None
        self._reader_error: Exception | None = None
        self._required_mcp_ready = not self._strict_runner
        # Seeding the session id makes the FIRST spawn pass ``--resume``,
        # which reattaches to an imported/external Claude session.
        self._session_id: str | None = resume_session_id or None
        self._last_result: dict | None = None
        # Slash commands + skills the CLI advertises in its system/init event
        # (bare names). Captured at startup; the discovered catalog (rich dicts
        # with descriptions) is built lazily and cached.
        self._slash_commands: list[str] = []
        self._skills: list[str] = []
        self._slash_command_catalog: list[dict] | None = None
        # Permission control protocol (stream-json) — lets us answer the CLI's
        # can_use_tool requests. We allow every tool EXCEPT AskUserQuestion,
        # which we route to a human and answer with their choice. Replaces the
        # old bypassPermissions flag (which auto-allowed everything and gave us
        # no hook to intercept questions).
        self._stdin_lock = asyncio.Lock()
        self._pending_questions: dict[str, asyncio.Future] = {}
        self._question_seq = 0
        self._pending_control: dict[str, asyncio.Future] = {}
        self._control_seq = 0
        self._reasoning_effort = (reasoning_effort or "").strip()
        self._setting_sources = setting_sources.strip()
        self._fallback_model = fallback_model.strip()
        self._replay_user_messages = replay_user_messages
        self._queued_delivery = queued_delivery
        self._control_timeout_s = control_timeout_s
        self._interrupt_result_timeout_s = interrupt_result_timeout_s
        # Interrupts Claude acknowledged without ending the turn (watchdog hits).
        self.interrupt_watchdog_hits = 0
        self._watchdogs: set[asyncio.Task[None]] = set()
        # Watchdog recovery (LEX-3002 r2): the process being replaced, detached
        # from the transport; ``_restarting`` holds sends and the writer until
        # the replacement is up; ``_stopping`` (set first in ``stop``) forbids it.
        self._detached_process: asyncio.subprocess.Process | None = None
        self._restarting = False
        self._stopping = False
        # Queued delivery (LEX-3002): accepted messages wait here until the CLI
        # is between turns; ``_in_turn`` is the one written and not yet ended by
        # a ``result``. ``_accepted_msg_ids`` makes acceptance idempotent per
        # message id for the life of this transport, so a broker retry of a
        # message it already handed over is never written twice.
        self._queue: deque[_QueuedMessage] = deque()
        self._in_turn: _QueuedMessage | None = None
        self._consumed_uuid: str | None = None
        # Full-tools runners only (LEX-3029 r1 M2, r2 C1): Claude is in a turn
        # no message started. The writer holds the queue until its ``result``,
        # which is credited to no message; ``_unprompted_ended`` is set then, so
        # an interrupt's watchdog can tell whether that turn ended.
        self._unprompted_turn = False
        self._unprompted_ended: asyncio.Event | None = None
        self._accepted_msg_ids: set[str] = set()
        self._queue_wakeup = asyncio.Event()
        self._writer_task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------
    # CLITransport interface
    # ------------------------------------------------------------------

    @property
    def capabilities(self) -> TransportCapabilities:
        return TransportCapabilities(
            session_resume=True,
            interrupt=True,
            slash_commands=True,
            skills=True,
            # ``claude -p`` emits system/init only after reading its first message.
            announces_ready=False,
            # Queued delivery returns on acceptance; the turn-end contract runs the turn.
            send_runs_turn=not self._queued_delivery,
            queued_turns=self._queued_delivery,
        )

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def last_result(self) -> dict | None:
        return self._last_result

    @property
    def is_alive(self) -> bool:
        proc = self._process
        return proc is not None and proc.returncode is None

    @property
    def is_turn_active(self) -> bool:
        """A message was written and its turn has not ended, or Claude is in a turn
        it started by itself."""
        return self._in_turn is not None or self._turn_done is not None or self._unprompted_turn

    @property
    def queued_message_count(self) -> int:
        """Accepted messages still waiting for the CLI to finish its turn."""
        return len(self._queue)

    async def start(self) -> None:
        """Spawn Claude (if not already running)."""
        if not self.is_alive:
            await self._spawn()

    async def stop(self) -> None:
        """Close stdin and wait for Claude to exit gracefully.

        A watchdog recovery in progress is cancelled first, and the process it
        was replacing is stopped too: nothing is spawned after ``stop``.
        """
        self._stopping = True
        current = asyncio.current_task()
        watchdogs = [task for task in self._watchdogs if task is not current]
        for task in watchdogs:
            task.cancel()
        for task in watchdogs:
            with suppress(asyncio.CancelledError, Exception):
                await task
        detached, self._detached_process = self._detached_process, None
        if detached is not None and detached.returncode is None:
            try:
                await _stop_process(detached)
            except Exception:
                logger.debug("Error stopping the replaced Claude subprocess", exc_info=True)
        # Nothing queued may reach a stopping process; what was accepted and
        # not finished is reported, never dropped quietly (on every path).
        await self._cancel_writer()
        await self._abandon_turns("the session stopped")
        proc = self._process
        if proc is None:
            return
        # Closing stdin signals "no more input" — Claude finishes any
        # in-flight turn (if any) and exits cleanly.
        try:
            if proc.stdin is not None and not proc.stdin.is_closing():
                proc.stdin.close()
        except Exception:
            logger.debug("Failed to close stdin during stop", exc_info=True)
        try:
            await _stop_process(proc)
        except Exception:
            logger.debug("Error stopping Claude subprocess", exc_info=True)
        if self._reader_task is not None:
            self._reader_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._reader_task
        self._process = None
        self._reader_task = None
        # Wake any waiter so it doesn't hang.
        if self._turn_done is not None:
            self._turn_done.set()
        # Cancel any in-flight question/control waiters.
        for fut in list(self._pending_questions.values()):
            if not fut.done():
                fut.cancel()
        self._pending_questions.clear()
        for fut in list(self._pending_control.values()):
            if not fut.done():
                fut.cancel()
        self._pending_control.clear()

    async def send_message(
        self, content: str, *, msg_id: str | None = None, request_id: str | None = None
    ) -> None:
        """Hand one user message to Claude.

        Queued delivery returns once the message is accepted (see
        :meth:`_accept_message`); the turn-end contract writes the message and
        blocks until the turn's ``result`` arrives. Both serialize on a
        per-instance lock and re-spawn Claude if it died (``--resume`` picks up
        history).
        """
        if self._queued_delivery:
            await self._accept_message(content, msg_id=msg_id, request_id=request_id)
            return
        async with self._send_lock:
            if not self.is_alive:
                await self._spawn()
            self._turn_done = asyncio.Event()
            try:
                await self._write_user_message(content)
                await self._turn_done.wait()
                if self._reader_error is not None:
                    raise self._reader_error
            finally:
                self._turn_done = None

    async def run_turn(self, content: str) -> dict | None:
        """Run one message as its own turn and return that turn's ``result``.

        For callers that need the answer itself (Chronicle's stop summary): with
        queued delivery ``send_message`` returns on acceptance, so ``last_result``
        may still be the previous turn's. Raises when the turn does not finish.
        """
        if not self._queued_delivery:
            await self.send_message(content)
            return self._last_result
        result: asyncio.Future = asyncio.get_running_loop().create_future()
        await self._accept_message(content, msg_id=None, request_id=None, result=result)
        return await result

    async def _accept_message(
        self,
        content: str,
        *,
        msg_id: str | None,
        request_id: str | None,
        result: asyncio.Future | None = None,
    ) -> None:
        """Queued delivery: accept a message once and return without waiting.

        Returning before the turn ends is what keeps a long turn from running
        out the broker's per-attempt delivery timeout. The broker retries an
        attempt that timed out or failed with the same ``msg_id``; a message id
        accepted before is acknowledged again and never queued twice. The id is
        recorded before anything here can be cancelled, and a message reaches
        stdin only from the queue, so no retry can make the CLI run it twice.
        """
        async with self._send_lock:
            if msg_id and msg_id in self._accepted_msg_ids:
                logger.info(
                    "PersistentSubprocessTransport: message %s already accepted; not queued again",
                    msg_id,
                )
                return
            if not self.is_alive and not self._restarting:
                # During a watchdog recovery the replacement is spawned by the
                # watchdog; the message waits in the queue for it.
                await self._spawn()
            if msg_id:
                self._accepted_msg_ids.add(msg_id)
            self._queue.append(
                _QueuedMessage(
                    content=content,
                    uuid=str(uuid.uuid4()),
                    msg_id=msg_id,
                    request_id=request_id,
                    result=result,
                )
            )
            self._queue_wakeup.set()

    async def _writer_loop(self) -> None:
        """Write queued messages to stdin, one per turn, in acceptance order."""
        while True:
            await self._queue_wakeup.wait()
            self._queue_wakeup.clear()
            while (
                self._in_turn is None
                and not self._unprompted_turn
                and self._queue
                and self.is_alive
            ):
                item = self._queue.popleft()
                self._in_turn = item
                try:
                    await self._write_user_message(
                        item.content, message_uuid=item.uuid, after_write=item
                    )
                except Exception as exc:
                    if self._in_turn is item:
                        self._in_turn = None
                    logger.error(
                        "PersistentSubprocessTransport: writing message %s failed: %s",
                        item.msg_id or item.uuid,
                        exc,
                    )
                    await self._finish_undelivered([item], f"writing it to Claude failed: {exc}")
                    continue
                logger.info(
                    "PersistentSubprocessTransport: wrote message %s (%d queued)",
                    item.msg_id or item.uuid,
                    len(self._queue),
                )

    async def _cancel_writer(self) -> None:
        task, self._writer_task = self._writer_task, None
        if task is None:
            return
        task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task

    async def _abandon_turns(self, reason: str) -> None:
        """Report the running turn and every queued message as not finished.

        Loud by design: a queued message was acknowledged to its sender, so it
        must not disappear when the process does. The running one is never
        written again (it may have run); the queued ones were never written.
        """
        if not self._queued_delivery:
            return
        running, self._in_turn = self._in_turn, None
        self._consumed_uuid = None
        queued = list(self._queue)
        self._queue.clear()
        if running is not None:
            await self._finish_undelivered([running], f"its turn did not finish: {reason}")
        if queued:
            await self._finish_undelivered(queued, f"it was never run: {reason}")

    async def _finish_undelivered(self, items: list[_QueuedMessage], why: str) -> None:
        """End these messages as not completed: report them, and fail their waiters."""
        for item in items:
            item.ended.set()
            if item.result is not None and not item.result.done():
                item.result.set_exception(RuntimeError(f"the message was not completed: {why}"))
        await self._emit_undelivered(items, why)

    async def _emit_undelivered(self, items: list[_QueuedMessage], why: str) -> None:
        messages = [
            {"msg_id": item.msg_id, "request_id": item.request_id}
            for item in items
            if item.msg_id or item.request_id
        ]
        logger.error(
            "PersistentSubprocessTransport: %d message(s) not completed, %s: %s",
            len(items),
            why,
            messages,
        )
        await self._safe_emit(
            {
                "type": "error",
                "code": "message_not_completed",
                "content": f"{len(items)} message(s) not completed: {why}",
                "messages": messages,
            }
        )

    async def _safe_emit(self, event: dict[str, Any]) -> None:
        """Emit an event the transport's own state does not depend on.

        The reader and the writer must outlive a failing event callback: a dead
        reader would leave a live process whose turns never end. The failure is
        logged at error with the event type.
        """
        try:
            await self._emit(event)
        except Exception:
            logger.error(
                "PersistentSubprocessTransport: on_event handler raised for %s %s",
                event.get("type"),
                event.get("code") or event.get("msg_id") or "",
                exc_info=True,
            )

    async def _emit_consumed(self, item: _QueuedMessage) -> None:
        """``user_consumed`` for a message: its turn started (once per message)."""
        if self._consumed_uuid == item.uuid:
            return
        self._consumed_uuid = item.uuid
        if not item.msg_id:
            return
        event: dict[str, Any] = {
            "type": "user_consumed",
            "event_type": "claude.user.replayed",
            "msg_id": item.msg_id,
        }
        if item.request_id:
            event["request_id"] = item.request_id
        await self._safe_emit(event)

    async def interrupt(self, msg_id: str | None = None, request_id: str | None = None) -> None:
        """Cancel the running turn with a stdio ``control_request`` (``interrupt``).

        The CLI ends the turn with a ``result`` (``error_during_execution``),
        which releases the next queued message. Nothing to interrupt without a
        process. Raises when the CLI refuses or does not answer in time.

        With queued delivery the interrupt names its turn: ``msg_id`` and/or
        ``request_id`` must match the message whose turn is running when the
        request is written (checked under the stdin lock, so the next message
        cannot slip in between). An interrupt whose turn already ended, or that
        arrives between turns, is not written and is reported as
        ``interrupt_ignored``: it must never cancel the next job. If Claude
        acknowledges it but sends no ``result`` within
        ``interrupt_result_timeout_s``, the turn is ended and reported.
        """
        if not self.is_alive:
            return
        if not self._queued_delivery:
            await self._send_control_request({"subtype": "interrupt"})
            return
        target: _QueuedMessage | None = None
        unprompted: asyncio.Event | None = None

        def names(item: _QueuedMessage) -> bool:
            if msg_id and item.msg_id != msg_id:
                return False
            return not (request_id and item.request_id != request_id)

        def running_target() -> bool:
            nonlocal target, unprompted
            item = self._in_turn
            if item is None and self._unprompted_turn:
                # A turn Claude started holds the queue (LEX-3029 r2 N2): an
                # interrupt with no ids, or naming the message it holds back,
                # cancels it so that message can run.
                if (msg_id or request_id) and not (self._queue and names(self._queue[0])):
                    return False
                unprompted = self._unprompted_ended
                return True
            if item is None or not item.written or not names(item):
                return False
            target = item
            return True

        response = await self._send_control_request(
            {"subtype": "interrupt"}, precondition=running_target
        )
        if response is not None and unprompted is not None:
            self._start_watchdog(self._watch_interrupted_unprompted_turn(unprompted))
            return
        if response is None or target is None:
            logger.info(
                "PersistentSubprocessTransport: interrupt for %s not sent: its turn is not running",
                msg_id or request_id or "the running turn",
            )
            event: dict[str, Any] = {
                "type": "interrupt_ignored",
                "reason": "the turn it names is not running",
            }
            if msg_id:
                event["msg_id"] = msg_id
            if request_id:
                event["request_id"] = request_id
            await self._safe_emit(event)
            return
        self._start_watchdog(self._watch_interrupted_turn(target))

    def _start_watchdog(self, watch: Any) -> None:
        task = asyncio.create_task(watch, name="claude-interrupt-watchdog")
        self._watchdogs.add(task)
        task.add_done_callback(self._watchdogs.discard)

    async def _watch_interrupted_unprompted_turn(self, ended: asyncio.Event) -> None:
        """End an interrupted turn Claude started by itself whose ``result`` never comes.

        The same recovery as a message's turn (detach, stop, ``--resume``),
        with nothing to report as not completed: the held messages were never
        written and run on the replacement.
        """
        with suppress(TimeoutError):
            await asyncio.wait_for(ended.wait(), timeout=self._interrupt_result_timeout_s)
            return
        if self._unprompted_ended is not ended or self._stopping:
            return
        self.interrupt_watchdog_hits += 1
        logger.error(
            "PersistentSubprocessTransport: Claude acknowledged the interrupt of a turn it "
            "started but sent no result within claude_stream.interrupt_result_timeout_s=%s; "
            "restarting it with --resume (raise the knob if the CLI is slow)",
            self._interrupt_result_timeout_s,
        )
        await self._replace_process()

    async def _replace_process(self) -> None:
        """Detach the current process, then stop it and spawn a ``--resume`` replacement."""
        old, self._process = self._process, None
        self._detached_process = old
        self._end_unprompted_turn()
        self._restarting = True
        try:
            async with self._send_lock:
                if old is not None and old.returncode is None:
                    await _stop_process(old)
                self._detached_process = None
                if self._process is None and not self._stopping:
                    await self._spawn()
        finally:
            self._restarting = False

    async def _watch_interrupted_turn(self, item: _QueuedMessage) -> None:
        """End an interrupted turn whose ``result`` never comes (and say so).

        Claude is then in an unknown state: a late ``result`` would be read as
        the end of the next message's turn. So, before anything else can run,
        the turn is cleared and the process detached together (the writer holds,
        the old reader stops reading). The turn is reported once; then, under
        the send lock, the old process is stopped and a replacement spawned with
        ``--resume``, unless the transport is stopping or a process is attached.
        Queued messages go only to the replacement.
        """
        with suppress(TimeoutError):
            await asyncio.wait_for(item.ended.wait(), timeout=self._interrupt_result_timeout_s)
            return
        if self._in_turn is not item or self._stopping:
            return
        self.interrupt_watchdog_hits += 1
        old, self._process = self._process, None
        self._detached_process = old
        self._in_turn = None
        self._consumed_uuid = None
        self._restarting = True
        try:
            await self._finish_undelivered(
                [item],
                "Claude acknowledged the interrupt but sent no result within "
                f"claude_stream.interrupt_result_timeout_s={self._interrupt_result_timeout_s}; "
                "the turn was ended without it and Claude restarted with --resume (raise "
                "the knob if the CLI is slow)",
            )
            async with self._send_lock:
                if old is not None and old.returncode is None:
                    await _stop_process(old)
                self._detached_process = None
                if self._process is None and not self._stopping:
                    await self._spawn()
        finally:
            self._restarting = False

    async def _send_control_request(
        self,
        request: dict[str, Any],
        *,
        precondition: Callable[[], bool] | None = None,
    ) -> dict[str, Any] | None:
        """Write one ``control_request`` and wait for its ``control_response``.

        With ``precondition``, the request is written only if it holds under the
        stdin lock; ``None`` means it did not and nothing was written.
        """
        self._control_seq += 1
        req_id = f"req_{self._control_seq}_{os.urandom(4).hex()}"
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending_control[req_id] = fut
        try:
            written = await self._write_stdin(
                {"type": "control_request", "request_id": req_id, "request": request},
                precondition=precondition,
            )
            if not written:
                return None
            try:
                return await asyncio.wait_for(fut, timeout=self._control_timeout_s)
            except TimeoutError as exc:
                raise RuntimeError(
                    f"Claude did not answer the {request.get('subtype')} control request within "
                    f"control_timeout_s={self._control_timeout_s}; raise "
                    "claude_stream.control_timeout_s if the CLI is slow"
                ) from exc
        finally:
            self._pending_control.pop(req_id, None)

    async def _safe_send_message(self, content: str) -> None:
        try:
            await self.send_message(content)
        except Exception:
            logger.warning("Background slash-command send failed", exc_info=True)

    async def discover_slash_commands(self, *, refresh: bool = False) -> list[dict]:
        """Return the rich slash-command catalog for this session.

        Combines the CLI-reported names (captured from system/init) with a
        filesystem scan for descriptions. Cached until the next init resets it
        or ``refresh`` is requested.
        """
        if refresh or self._slash_command_catalog is None:
            self._slash_command_catalog = build_slash_command_catalog(
                self._slash_commands,
                self._skills,
                self.workspace_dir,
            )
        return list(self._slash_command_catalog)

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _capture_init_commands(self, data: dict) -> None:
        """Record the slash_commands + skills the CLI advertised at startup."""
        slash = data.get("slash_commands")
        skills = data.get("skills")
        if isinstance(slash, list):
            self._slash_commands = [c for c in slash if isinstance(c, str)]
        if isinstance(skills, list):
            self._skills = [s for s in skills if isinstance(s, str)]
        # Invalidate the cached catalog so the next discover rebuilds it.
        self._slash_command_catalog = None
        logger.info(
            "PersistentSubprocessTransport: captured %d slash commands, %d skills",
            len(self._slash_commands),
            len(self._skills),
        )

    def _build_command(self) -> list[str]:
        cmd = [
            "claude",
            "-p",
            "--output-format",
            "stream-json",
            "--input-format",
            "stream-json",
            "--verbose",
        ]
        if self._model:
            cmd.extend(["--model", self._model])
        if self._reasoning_effort:
            cmd.extend(["--effort", self._reasoning_effort])
        if self._fallback_model:
            cmd.extend(["--fallback-model", self._fallback_model])
        if self._setting_sources:
            cmd.extend(["--setting-sources", self._setting_sources])
        if self._replay_user_messages:
            cmd.append("--replay-user-messages")
        if self._strict_runner:
            # --tools decides which built-ins exist (--allowedTools only decides
            # which run without a prompt): none read-only, the listed ones with
            # full tools (LEX-3029 r1 M1).
            cmd.extend(["--tools", ",".join(builtin_tool_names(self._allowed_builtin_tools))])
            cmd.extend(["--strict-mcp-config", "--permission-mode", "dontAsk"])
            allowed = [*self._allowed_builtin_tools, *self._allowed_mcp_tools]
            if allowed:
                cmd.extend(["--allowedTools", ",".join(allowed)])
        elif self._tool_policy is not None:
            cmd.extend(self._tool_policy.cli_args())
        elif self._ask_user_question_enabled:
            # Do NOT pass --permission-mode bypassPermissions in this mode —
            # bypass auto-allows every tool and gives us no way to intercept
            # AskUserQuestion. Instead route ALL permission requests over the
            # stdio control protocol and answer them ourselves (allow everything
            # except AskUserQuestion, which blocks for a human answer). The CLI
            # only routes can_use_tool over stdout when
            # --permission-prompt-tool=stdio is set; see _handle_control_request.
            cmd.extend(["--permission-prompt-tool", "stdio"])
        elif self._skip_permissions:
            cmd.extend(["--permission-mode", self._claude_permission_mode])
        # ``--resume`` applies when re-spawning after a crash or when a
        # resume id was seeded for an imported session. Otherwise the first
        # spawn has no session yet — Claude assigns one in its first
        # ``system`` event, which we capture in the stdout reader.
        if self._session_id:
            cmd.extend(["--resume", self._session_id])
        cmd.extend(
            claude_cli_args(
                self._session_tools,
                mcp_servers=self._raw_mcp_servers,
                legacy_mcp_config=self._mcp_config,
                system_prompt=self._system_prompt,
                include_system_prompt=True,
            )
        )
        return cmd

    async def _spawn(self) -> None:
        self._stopping = False
        if self._queued_delivery and self._in_turn is not None:
            # The previous process died in a turn and its reader has not cleaned
            # up yet (it may still be in a callback). That turn is over; the
            # queue is kept for the new process.
            running, self._in_turn = self._in_turn, None
            self._consumed_uuid = None
            await self._finish_undelivered([running], "its turn did not finish: Claude exited")
        self._reader_error = None
        self._end_unprompted_turn()
        self._required_mcp_ready = not self._strict_runner
        cmd = self._build_command()
        # The claude_auth setting (subscription by default); the gateway when set.
        env = claude_spawn_env(
            claude_auth=self._claude_auth,
            claude_oauth_token_file=self._claude_oauth_token_file,
            gateway_url=self._model_gateway_url,
            gateway_token=self._model_gateway_token,
        )
        if self._agent_teams:
            env["CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS"] = "1"
        if self._strict_runner:
            env[_TOOL_SEARCH_ENV] = "false"
        if self._full_tools:
            # A finished background task starts a turn nobody sent, whose result
            # the queue would credit to the next message (LEX-3029 r1 M2).
            env[_DISABLE_BACKGROUND_TASKS_ENV] = "1"
        _, shim_env = ensure_codex_tool_shims(
            self.workspace_dir,
            session_env=self._session_tools.env if self._session_tools else None,
        )
        if shim_env:
            env.update(shim_env)

        logger.info(
            "PersistentSubprocessTransport: spawning Claude (resume=%s)",
            self._session_id,
        )
        process = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=self.workspace_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.PIPE,
            env=env,
            limit=_STDOUT_LINE_LIMIT_BYTES,
        )
        self._process = process
        self._stderr_task = asyncio.create_task(
            _drain_stream(process.stderr, "claude-stderr"),
            name="claude-stderr-drain",
        )
        self._reader_task = asyncio.create_task(
            self._read_stdout_loop(process),
            name="claude-stdout-reader",
        )
        if self._queued_delivery:
            await self._cancel_writer()
            self._writer_task = asyncio.create_task(
                self._writer_loop(),
                name="claude-stdin-writer",
            )
            if self._queue:
                # Messages kept across a respawn go to the new process.
                self._queue_wakeup.set()
        # The runner modes never route permissions over stdio, so they have no
        # control-protocol peer to register (interrupt works without it).
        if self._ask_user_question_enabled:
            # Register as the control-protocol peer so the CLI routes
            # can_use_tool permission requests to us over stdout (instead of
            # auto-handling them).
            await self._send_initialize()

    async def _write_stdin(
        self,
        payload: dict[str, Any],
        *,
        precondition: Callable[[], bool] | None = None,
        after_write: _QueuedMessage | None = None,
    ) -> bool:
        """Serialize one JSON line to the CLI's stdin. Locked so concurrent
        writers (turn messages + control responses) never interleave bytes.

        ``precondition`` is checked under the lock (``False``: nothing written);
        ``after_write`` is the queued message this line carries, marked written
        before the lock is released.
        """
        async with self._stdin_lock:
            if precondition is not None and not precondition():
                return False
            proc = self._process
            if proc is None or proc.stdin is None or proc.stdin.is_closing():
                raise RuntimeError("Claude stdin not available")
            try:
                proc.stdin.write(json.dumps(payload).encode("utf-8") + b"\n")
                await proc.stdin.drain()
            except Exception as exc:
                raise RuntimeError(f"Failed to write to Claude stdin: {exc}") from exc
            if after_write is not None:
                after_write.written = True
            return True

    async def _write_user_message(
        self,
        content: str,
        *,
        message_uuid: str | None = None,
        after_write: _QueuedMessage | None = None,
    ) -> None:
        payload: dict[str, Any] = {"type": "user", "message": {"role": "user", "content": content}}
        if message_uuid:
            # The CLI keeps this uuid on the --replay-user-messages echo.
            payload["uuid"] = message_uuid
        await self._write_stdin(payload, after_write=after_write)

    # ---- Permission control protocol (stream-json) -------------------------

    async def _send_initialize(self) -> None:
        """Handshake that registers us as the control-protocol peer so the CLI
        sends can_use_tool requests to stdout. Best-effort: log and proceed on
        timeout/failure (the CLI still emits requests in default mode)."""
        self._control_seq += 1
        req_id = f"req_{self._control_seq}_{os.urandom(4).hex()}"
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        self._pending_control[req_id] = fut
        try:
            await self._write_stdin(
                {
                    "type": "control_request",
                    "request_id": req_id,
                    "request": {"subtype": "initialize", "hooks": None},
                }
            )
            await asyncio.wait_for(fut, timeout=30)
        except Exception:
            logger.warning(
                "PersistentSubprocessTransport: initialize handshake failed/timed out",
                exc_info=True,
            )
        finally:
            self._pending_control.pop(req_id, None)

    def _handle_control_response(self, data: dict[str, Any]) -> None:
        resp = data.get("response") or {}
        req_id = resp.get("request_id")
        fut = self._pending_control.get(str(req_id)) if req_id else None
        if fut is None or fut.done():
            return
        if resp.get("subtype") == "error":
            fut.set_exception(Exception(str(resp.get("error") or "control error")))
        else:
            fut.set_result(resp)

    async def _handle_control_request(self, data: dict[str, Any]) -> None:
        """Answer a CLI control request. Only can_use_tool is supported: allow
        every tool, except AskUserQuestion which is routed to a human."""
        req_id = str(data.get("request_id") or "")
        request = data.get("request") or {}
        subtype = request.get("subtype")
        try:
            if subtype == "can_use_tool":
                tool_name = request.get("tool_name")
                tool_input = request.get("input") or {}
                if tool_name == "AskUserQuestion":
                    response = await self._answer_ask_user_question(
                        tool_input, request.get("tool_use_id")
                    )
                else:
                    response = {"behavior": "allow", "updatedInput": tool_input}
                await self._write_stdin(
                    {
                        "type": "control_response",
                        "response": {
                            "subtype": "success",
                            "request_id": req_id,
                            "response": response,
                        },
                    }
                )
            else:
                await self._write_stdin(
                    {
                        "type": "control_response",
                        "response": {
                            "subtype": "error",
                            "request_id": req_id,
                            "error": f"Unsupported control subtype: {subtype}",
                        },
                    }
                )
        except Exception as exc:
            logger.warning("control_request handling failed", exc_info=True)
            try:
                await self._write_stdin(
                    {
                        "type": "control_response",
                        "response": {
                            "subtype": "error",
                            "request_id": req_id,
                            "error": str(exc),
                        },
                    }
                )
            except Exception:
                logger.debug("failed to write fallback control error response", exc_info=True)

    async def _answer_ask_user_question(
        self, tool_input: dict[str, Any], tool_use_id: object
    ) -> dict[str, Any]:
        """Surface an AskUserQuestion to clients, block until one answers, then
        return a permission DENY whose message carries the chosen option(s)."""
        questions = tool_input.get("questions") if isinstance(tool_input, dict) else None
        if not questions:
            return {"behavior": "deny", "message": "No questions were provided."}
        self._question_seq += 1
        request_id = f"askq-{self._question_seq}-{os.urandom(4).hex()}"
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        self._pending_questions[request_id] = fut
        await self._emit(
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
            return {"behavior": "deny", "message": "The question was cancelled."}
        finally:
            self._pending_questions.pop(request_id, None)
        return {"behavior": "deny", "message": _format_answer_message(questions, answers)}

    async def send_control(self, subtype: str, **kwargs: object) -> None:
        """Handle server-initiated control messages.

        ``ask_user_answer`` resolves a pending AskUserQuestion. ``slash_command``
        composes ``/cmd args`` and feeds it as an ordinary user message — a
        stream-json transport has no separate command channel, and the CLI
        interprets the leading slash. The send runs detached so the WS dispatch
        loop is never blocked on the command's turn.
        """
        if subtype == "ask_user_answer":
            request_id = str(kwargs.get("request_id") or "")
            answers = kwargs.get("answers")
            fut = self._pending_questions.get(request_id)
            if fut is None or fut.done():
                raise ValueError("Unknown or already answered Claude question")
            fut.set_result(answers if answers is not None else [])
            await self._emit(
                {
                    "type": "ask_user_resolved",
                    "request_id": request_id,
                    "decision": "answered",
                    "accepted": True,
                }
            )
            return

        if subtype == "interrupt":
            # The broker passes the target turn's ids from the client's frame.
            await self.interrupt(
                msg_id=str(kwargs.get("msg_id") or "") or None,
                request_id=str(kwargs.get("request_id") or "") or None,
            )
            return

        if subtype == "slash_command":
            command = str(kwargs.get("command") or "")
            arguments = str(kwargs.get("arguments") or kwargs.get("args") or "")
            text = compose_slash_command_text(command, arguments)
            if not text:
                return
            logger.info("PersistentSubprocessTransport: sending slash command %s", text)
            asyncio.create_task(  # noqa: RUF006 — fire-and-forget; turn streams back
                self._safe_send_message(text),
                name="claude-slash-command",
            )

    async def _read_stdout_loop(self, proc: asyncio.subprocess.Process) -> None:
        """Demultiplex one Claude process's stdout JSON stream.

        Three things happen per line:
          - ``system``/``init`` events carry ``session_id``; capture for
            future ``--resume`` if the process needs to re-spawn.
          - All non-trivial events get fanned out to the registered
            ``on_event`` callback (same shape the existing transport
            emits — broker code path is unchanged).
          - ``result`` events mark the end of a turn — wake the
            ``send_message`` caller blocked on ``self._turn_done``.

        The reader belongs to ``proc``: once Claude was respawned it stops, and
        its cleanup never touches the new process's turn or queue. A reader
        that crashes stops its process, so a send respawns Claude instead of
        writing to a process nobody reads.
        """
        if proc.stdout is None:
            return
        try:
            while self._process is proc:
                raw = await proc.stdout.readline()
                if not raw or self._process is not proc:
                    break
                text = raw.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    data = json.loads(text)
                except json.JSONDecodeError:
                    logger.warning(
                        "PersistentSubprocessTransport: skipping non-JSON line: %s",
                        text[:200],
                    )
                    continue
                mtype = data.get("type")
                # Permission control protocol: responses resolve our pending
                # host requests (initialize); requests (can_use_tool) are
                # handled in a task so awaiting a human answer doesn't stall the
                # reader. Neither is fanned out as a normal event.
                if mtype == "control_response":
                    self._handle_control_response(data)
                    continue
                if mtype == "control_request":
                    asyncio.create_task(self._handle_control_request(data))
                    continue
                if mtype == "system":
                    sid = data.get("session_id")
                    if isinstance(sid, str) and sid:
                        self._session_id = sid
                    if data.get("subtype") == "init":
                        self._capture_init_commands(data)
                        if self._strict_runner:
                            require_connected_mcp_servers(
                                data.get("mcp_servers"),
                                {
                                    str(server.get("name") or "")
                                    for server in self._raw_mcp_servers
                                    if server.get("name")
                                },
                            )
                            self._required_mcp_ready = True
                if mtype == "user" and data.get("isReplay") is True:
                    await self._handle_replay(data)
                    continue
                event = _filter_event(data)
                if mtype in _TURN_OUTPUT_TYPES:
                    self._note_unprompted_turn(mtype, data)
                if mtype != "result" and event is not None:
                    await self._consume_unechoed_turn()
                ended = await self._start_turn_end(event) if mtype == "result" else None
                if event is not None:
                    try:
                        await self._emit(event)
                    except Exception:
                        logger.warning(
                            "on_event handler raised for type=%s",
                            event.get("type"),
                            exc_info=True,
                        )
                if mtype == "result":
                    self._last_result = data
                    if self._turn_done is not None:
                        self._turn_done.set()
                    self._finish_turn_end(ended, data)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self._process is proc:
                self._reader_error = exc
            logger.error(
                "PersistentSubprocessTransport reader loop crashed; stopping Claude",
                exc_info=True,
            )
            await _stop_process(proc)
        finally:
            if self._process is proc:
                await self._reader_cleanup()

    async def _reader_cleanup(self) -> None:
        """The current process's stdout ended: unblock waiters, report its turns."""
        if not self._required_mcp_ready and self._reader_error is None:
            self._reader_error = RuntimeError(
                "Claude did not report required MCP server startup status"
            )
        # Process exited unexpectedly — unblock any send_message
        # waiter so it returns instead of hanging forever.
        if self._turn_done is not None:
            self._turn_done.set()
        if self._in_turn is not None or self._queue:
            await self._abandon_turns("Claude exited")

    def _note_unprompted_turn(self, mtype: str, data: dict[str, Any]) -> None:
        """Turn output with no message written: Claude started a turn by itself.

        Only in a full-tools runner: every other stream-json session keeps
        LEX-3002's delivery as it was. A subagent's frame (``parent_tool_use_id``
        set) is never a turn of its own; a background subagent reports while
        the session is idle (LEX-3029 r2 C1).
        """
        if (
            not self._full_tools
            or not self._queued_delivery
            or self._in_turn is not None
            or self._unprompted_turn
            or data.get("parent_tool_use_id")
        ):
            return
        self._unprompted_turn = True
        self._unprompted_ended = asyncio.Event()
        logger.warning(
            "PersistentSubprocessTransport: Claude started a turn no message started (%s); "
            "holding %d queued message(s) until its result",
            mtype,
            len(self._queue),
        )

    def _end_unprompted_turn(self) -> None:
        self._unprompted_turn = False
        ended, self._unprompted_ended = self._unprompted_ended, None
        if ended is not None:
            ended.set()

    async def _consume_unechoed_turn(self) -> None:
        """Without the CLI's echo, the turn's first output is its start.

        Emitted from the reader, in order before that output, so the broker
        sees ``user_consumed`` and the turn's frames in one sequence.
        """
        item = self._in_turn
        if (
            not self._queued_delivery
            or self._replay_user_messages
            or item is None
            or not item.written
        ):
            return
        await self._emit_consumed(item)

    async def _start_turn_end(self, event: dict | None) -> _QueuedMessage | None:
        """A ``result`` arrived: detach its message and name it on the frame.

        Detached before the frame is emitted, so neither a respawn nor Claude
        exiting while the callback runs can report a finished turn as unfinished.
        A turn whose echo never came gets its ``user_consumed`` now, before its
        ``result``.
        """
        if not self._queued_delivery:
            return None
        self._end_unprompted_turn()
        item, self._in_turn = self._in_turn, None
        if item is None:
            return None
        if self._consumed_uuid != item.uuid:
            if self._replay_user_messages:
                logger.warning(
                    "PersistentSubprocessTransport: no echo for message %s before its result",
                    item.msg_id or item.uuid,
                )
            await self._emit_consumed(item)
        self._consumed_uuid = None
        if event is not None:
            if item.msg_id:
                event["msg_id"] = item.msg_id
            if item.request_id:
                event["request_id"] = item.request_id
        return item

    def _finish_turn_end(self, item: _QueuedMessage | None, data: dict) -> None:
        """The ``result`` was handed on: resolve its waiter, release the next message."""
        if not self._queued_delivery:
            return
        if item is not None:
            item.ended.set()
            if item.result is not None and not item.result.done():
                item.result.set_result(data)
        self._queue_wakeup.set()

    async def _handle_replay(self, data: dict[str, Any]) -> None:
        """The CLI took a message (``--replay-user-messages`` echo).

        The broker already recorded the message when it accepted it, so the
        echo is not forwarded as a user event. For the running turn's message it
        becomes ``user_consumed``: the turn-start signal, carrying the message's
        ids. An echo the transport cannot match is logged, never guessed.
        """
        if not self._queued_delivery:
            return
        echoed = data.get("uuid")
        item = self._in_turn
        if item is None or echoed != item.uuid:
            logger.error(
                "PersistentSubprocessTransport: echo %s matches no message written to Claude",
                echoed,
            )
            return
        await self._emit_consumed(item)
