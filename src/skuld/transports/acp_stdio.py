"""AcpStdioTransport — the engine-neutral Agent Client Protocol client over stdio.

ACP is JSON-RPC 2.0 over a child process's stdin/stdout. Every engine that speaks it
(xAI Grok Build, Google Antigravity, ...) needs the same client: spawn the agent,
run an always-on reader, do the ``initialize`` + ``session/new`` handshake, issue
``session/prompt`` turns, answer the agent's own requests, and map ``session/update``
notifications onto the Claude-style events the broker, Ravn, the Volundr UI, artifact
tracking and usage reporting already consume.

This module owns all of that. An engine is a small subclass that supplies only what
differs between engines:

Abstract (a subclass MUST provide)
    ``engine_name``            short name used in logs and errors ("Grok")
    ``_resolve_binary()``      the executable to spawn
    ``_command(binary)``       the full argv, ``binary`` first
    ``_tool_name(name, label)``  map the engine's tool id onto the cross-engine spelling

Hooks (a subclass MAY override; the defaults are engine-neutral)
    ``_before_start(binary)``  async work before the agent spawns (an auth preflight)
    ``_process_env()``         environment of the spawned agent
    ``_tool_meta(update)``     engine extension descriptor on a ``tool_call`` update
    ``_describe_prompt_error(error)``  user-visible text of a prompt answered with an error
    ``_client_capabilities()`` what ``initialize`` promises the agent the client does
    ``_on_initialized(result)``  what to do with the ``initialize`` result, before
                               ``session/new`` (ACP ``authenticate``)
    ``_new_session_params()``  the ``session/new`` params
    ``_on_session_created(result)``  what to do with the ``session/new`` result (the
                               default reads ACP ``thought_level`` effort options and
                               applies a requested effort)
    ``_on_session_update(kind, update)``  observe every ``session/update``
    ``_take_turn_usage()``     real token usage for the turn, when the engine reports it
    ``supports_skills``        class flag surfaced as ``TransportCapabilities.skills``

The turn timeout is an INACTIVITY window, not a cap on the whole turn: a turn that
keeps streaming is never cut off, a turn that goes silent for ``acp_prompt_timeout_s``
is cancelled loudly (see :meth:`AcpStdioTransport._await_prompt_result`).
"""

import asyncio
import json
import logging
import signal
import time
from abc import abstractmethod
from datetime import UTC, datetime
from typing import Any, ClassVar

from niuu.cap_telemetry import record_cap_hit
from niuu.domain.reasoning import validate_effort
from niuu.domain.transcript_reducer import TOOL_ENDED_AT
from skuld.transports import (
    CLITransport,
    TransportCapabilities,
    _drain_stream,
    _filter_event,
    _stop_process,
)
from skuld.transports.mcp_config import build_acp_mcp_servers
from skuld.transports.session_env import session_process_env

logger = logging.getLogger("skuld.transport")

#: The config knob that bounds how long an ACP agent may stay silent. Reported on every
#: hit (``niuu.cap_telemetry``) and named in every error that comes from it.
ACP_PROMPT_TIMEOUT_KNOB = "acp_prompt_timeout_s"
#: Cap-telemetry knob path for the same setting (the SkuldSettings field).
ACP_PROMPT_TIMEOUT_CAP = f"skuld.{ACP_PROMPT_TIMEOUT_KNOB}"


def _utc_now_iso() -> str:
    """UTC timestamp in the shape the transcript reducer expects for tool timing."""
    return datetime.now(UTC).isoformat()


# ACP surfaces no token counts, so usage is estimated from streamed text at this
# rough ratio (~4 chars/token) — enough for message_count/usage to advance.
_CHARS_PER_TOKEN = 4

# ACP tool_call statuses that mean the call is FINISHED (so its result can be
# paired and its duration stamped). Anything else is progress.
_TERMINAL_TOOL_STATUSES = {"completed", "failed", "error", "cancelled", "canceled", "rejected"}
_ERROR_TOOL_STATUSES = {"failed", "error", "rejected"}


# Stop reasons that end a turn on purpose: their text is informational, not a failure.
_INTENTIONAL_STOP_REASONS = {"cancelled", "canceled", "interrupted", "aborted"}


class AcpRpcError(RuntimeError):
    """The agent answered a request with a JSON-RPC error.

    ``args[0]`` and ``error`` are the error object (``code``, ``message``), so a caller can
    read the agent's own words; ``str()`` of it is that object.
    """

    def __init__(self, error: Any) -> None:
        super().__init__(error)
        self.error: dict[str, Any] = error if isinstance(error, dict) else {"message": str(error)}


class _PromptInactivityError(TimeoutError):
    """The agent sent nothing for the whole inactivity window of a running prompt."""


class AcpStdioTransport(CLITransport):
    """Persistent ACP client over one long-lived agent process.

    - Spawns one agent process from the engine's command line.
    - Performs ACP ``initialize`` + ``session/new`` on ``start()``.
    - ``send_message()`` issues ``session/prompt`` requests and streams mapped updates.
    - Rich events (message chunks, thoughts, tool calls, plans) are emitted as they
      arrive via ``session/update`` notifications.
    - The final prompt response produces a normalized ``result`` event with estimated
      ``modelUsage`` (ACP surfaces ``stopReason``/``sessionId`` but no token counts).
    - Matches the Codex/Claude SDK event shapes for full platform parity (Ravn
      episodes, timeline, usage, web UI, broker controls).
    """

    #: Whether the engine surfaces skills/subagents as tools (``capabilities.skills``).
    supports_skills: ClassVar[bool] = False
    #: Longest MCP server name the agent takes intact (None: no limit); see
    #: ``build_acp_mcp_servers``.
    mcp_server_name_limit: ClassVar[int | None] = None
    #: The ``_meta`` key the agent honours to load an MCP tool up front, set by the bridge
    #: on the tools of servers marked ``always_load`` (None: such servers run as they are).
    mcp_always_load_meta: ClassVar[str | None] = None
    #: The agent's model takes a capped number of tool declarations, so servers with
    #: ``tools_when_capped`` list only those tools to it (``build_acp_mcp_servers``).
    mcp_tools_capped: ClassVar[bool] = False
    #: Interrupt a turn with ACP ``session/cancel`` instead of SIGINT. The agent then
    #: answers the prompt with ``stopReason: cancelled`` and keeps running; an agent that
    #: treats SIGINT as "shut down" (Antigravity's ``agy``) must use it.
    interrupt_with_cancel: ClassVar[bool] = False

    def __init__(
        self,
        workspace_dir: str,
        model: str,
        *,
        acp_prompt_timeout_s: float,
        live_frame_max_bytes: int,
        session_id: str | None = None,
        skip_permissions: bool = True,
        agent_teams: bool = False,
        system_prompt: str = "",
        reasoning_effort: str = "",
        mcp_servers: list[dict] | None = None,
    ) -> None:
        super().__init__()
        self.workspace_dir = workspace_dir
        # Session MCP servers (incl. Skuld's built-in forge server), sent in ACP
        # session/new form once initialize has told us which transports the agent takes.
        self._raw_mcp_servers = list(mcp_servers or [])
        self._mcp_capabilities: dict[str, Any] = {}
        self._model = model
        self._requested_session_id = session_id
        self._skip_permissions = skip_permissions  # accepted for parity
        self._agent_teams = agent_teams
        self._system_prompt = system_prompt
        self._reasoning_effort = reasoning_effort
        self._effort_options: dict = {}
        self._prompt_timeout = acp_prompt_timeout_s
        self._live_frame_max_bytes = live_frame_max_bytes

        self._process: asyncio.subprocess.Process | None = None
        # Set synchronously at the top of start() so a concurrent start cannot
        # slip past the guard while a before-start hook is awaited.
        self._starting = False
        self._reader_task: asyncio.Task | None = None
        self._lock = asyncio.Lock()  # serialize prompt turns

        self._session_id: str | None = None
        self._last_result: dict | None = None

        # JSON-RPC bookkeeping
        self._next_id: int = 1
        self._pending: dict[int, asyncio.Future] = {}
        # Responses read before their awaiter registered (fast peer / handshake
        # race): buffered here so _acp_send resolves from them instead of hanging.
        self._early_results: dict[int, dict] = {}
        self._current_prompt_id: int | None = None
        # Monotonic time of the last JSON-RPC message read from the agent (any
        # notification, request or response). The prompt wait measures INACTIVITY
        # from this, so a turn that keeps streaming is never timed out.
        self._last_agent_message_at: float = time.monotonic()
        # Steering follow-ups queued while a turn is in flight. ACP turns are
        # sequential (no native mid-turn input), so a steer interrupts the
        # current prompt and the send_message loop resumes with the queued text.
        self._pending_steers: list[str] = []

        self._pending_text_chunks: list[str] = []
        # Per-turn character counters for usage estimation (reset each turn).
        self._turn_out_chars: int = 0
        self._turn_reason_chars: int = 0
        self._turn_in_chars: int = 0
        self._stdout_reader: asyncio.StreamReader | None = None
        # toolCallId -> {name, started_at}: open ACP tool calls awaiting their terminal
        # update, so the result pairs to the right call and carries a real duration.
        self._open_tool_calls: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # Engine contract — what a subclass supplies
    # ------------------------------------------------------------------

    @property
    @abstractmethod
    def engine_name(self) -> str:
        """Short engine name used in logs and errors (a subclass sets a class attribute)."""

    @abstractmethod
    def _resolve_binary(self) -> str:
        """The agent executable to spawn."""

    @abstractmethod
    def _command(self, binary: str) -> list[str]:
        """The full argv that starts the agent in ACP stdio mode, ``binary`` first."""

    @abstractmethod
    def _tool_name(self, name: str, label: str | None) -> str:
        """Map the engine's tool id (and its own display label, if any) to the
        cross-engine spelling the hierarchical row classifier keys on (Bash, Edit, ...)."""

    async def _before_start(self, binary: str) -> None:
        """Async work to finish before the agent process is spawned (default: none)."""

    def _process_env(self) -> dict[str, str]:
        """Environment of the spawned agent: the session env, minus broker credentials."""
        return session_process_env()

    def _describe_prompt_error(self, error: dict) -> str:
        """The user-visible text when the agent answers ``session/prompt`` with an error."""
        message = error.get("message") or "no message"
        return f"{self.engine_name} rejected the prompt: {message} (JSON-RPC {error.get('code')})"

    def _tool_meta(self, update: dict) -> dict:
        """The engine's extension descriptor on a ``tool_call`` update (default: none)."""
        return {}

    def _client_capabilities(self) -> dict[str, Any]:
        """The ``clientCapabilities`` ``initialize`` declares.

        CLIENT CAPABILITIES ARE A PROMISE, NOT A WISH LIST. In ACP these flags tell the
        agent "the CLIENT will perform file I/O for you". Advertising ``fs`` made Grok
        stop doing its own and send ``fs/read_text_file`` REQUESTS instead; nothing
        answered them, so the agent blocked mid-tool and every file-touching turn hung
        until the prompt timeout, wrote nothing, and surfaced as "the agent just stops".
        Measured on grok 1.0.4, same prompt, only this declaration changed:
          fs caps true  -> completed=False wrote_file=False inbound={fs/read_text_file}
          fs caps false -> completed=True  wrote_file=True  inbound={}
        The agent runs as a local subprocess rooted in the workspace and can read and write
        for itself, so declaring false is both honest and better. ``_handle_agent_request``
        is the backstop if a future version asks anyway.
        """
        return {"fs": {"readTextFile": False, "writeTextFile": False}}

    def _new_session_params(self) -> dict[str, Any]:
        """The ``session/new`` params (MCP servers are built from the agent's advertised
        transports, so this runs after ``initialize``)."""
        params: dict[str, Any] = {
            "cwd": self.workspace_dir,
            "mcpServers": build_acp_mcp_servers(
                self._raw_mcp_servers,
                env=self._process_env(),
                supports_http=bool(self._mcp_capabilities.get("http")),
                supports_sse=bool(self._mcp_capabilities.get("sse")),
                max_name_length=self.mcp_server_name_limit,
                always_load_meta=self.mcp_always_load_meta,
                tools_capped=self.mcp_tools_capped,
            ),
        }
        if self._system_prompt:
            # Pass system prompt if ACP supports the key (ignored or error will surface in practice)
            params["systemPrompt"] = self._system_prompt
        if self._requested_session_id:
            # ACP has no direct "resume by id" in the basic new; pass meta or rely
            # on the engine's own session management. For now we create fresh.
            params["_meta"] = {"resumeHint": self._requested_session_id}
        return params

    async def _on_initialized(self, result: dict) -> None:
        """Act on the ``initialize`` result before ``session/new`` (default: nothing).

        An engine whose ACP connection must authenticate first does it here.
        """

    async def _on_session_created(self, result: dict) -> None:
        """Act on the ``session/new`` result: ACP ``thought_level`` effort handling.

        The default reads the agent's ``thought_level`` config option and applies a
        requested effort through ``session/set_config_option``. An engine that selects
        model and effort another way overrides this.
        """
        self._read_effort_options(result)
        if self._reasoning_effort:
            await self.send_control("set_effort", effort=self._reasoning_effort)

    def _on_session_update(self, kind: str | None, update: dict) -> None:
        """Observe a ``session/update`` before it is mapped (default: nothing to do)."""

    def _take_turn_usage(self) -> dict[str, int] | None:
        """Real token usage of the turn that is ending, or ``None`` to estimate it.

        Returns a ``modelUsage`` entry (``inputTokens``, ``outputTokens``,
        ``cacheReadInputTokens``, ``cacheCreationInputTokens``) and forgets it, so the
        next turn starts clean. The default engine reports no counts, so usage is
        estimated from the streamed characters.
        """
        return None

    async def _emit(self, data: dict) -> None:
        """Emit an event, tolerating both sync and async registered callbacks."""
        if not self._event_callback:
            logger.debug(
                "_emit: no callback registered, dropping type=%s",
                data.get("type"),
            )
            return
        cb = self._event_callback
        result = cb(data)
        if asyncio.iscoroutine(result):
            await result

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        logger.info(
            "%s configured for %s (model: %s, system_prompt=%d chars)",
            type(self).__name__,
            self.workspace_dir,
            self._model,
            len(self._system_prompt or ""),
        )

        # START-ONCE. The old guard was `if self._process is not None` — a check-then-act
        # across an await: a before-start hook (an auth preflight can take a minute) runs
        # first and `_process` is only assigned after the spawn, so two concurrent start()
        # calls both passed the check, both waited it out, and both spawned an agent. Two
        # reader loops then raced the same stdout, which is the
        # `readuntil() called while another coroutine is already waiting` RuntimeError
        # seen live (session `lexi-frontend-voice`, 2026-08-16 — "configured" and
        # "Spawning ... ACP agent" each logged twice). The flag is set BEFORE any await,
        # so the second caller returns immediately.
        if self._starting or self._process is not None:
            logger.debug("%s.start() ignored — already starting/started", type(self).__name__)
            return
        self._starting = True

        try:
            await self._start_agent()
        except BaseException:
            # Cancellation is a failed start too. The prompt lock may already
            # be held by send_message(), so cleanup must not reacquire it.
            await self._teardown_process()
            raise

    async def _start_agent(self) -> None:
        binary = self._resolve_binary()
        await self._before_start(binary)

        cmd = self._command(binary)
        logger.info("Spawning %s ACP agent: %s", self.engine_name, " ".join(cmd))

        process = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=self.workspace_dir,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._process_env(),  # engine auth, no broker creds
            limit=self._live_frame_max_bytes,
        )
        self._process = process

        if process.stdout is None or process.stdin is None:
            # Failed start must be retryable, not wedged in "starting".
            self._starting = False
            raise RuntimeError(f"{self.engine_name} ACP stdio pipes not available")

        self._stdout_reader = process.stdout

        # Drain stderr (non-blocking)
        asyncio.create_task(_drain_stream(process.stderr, f"{self.engine_name.lower()}-stderr"))

        # Start the always-on reader that handles notifications + responses
        self._last_agent_message_at = time.monotonic()
        self._reader_task = asyncio.create_task(self._reader_loop())

        # ACP handshake
        await self._acp_initialize()
        await self._acp_new_session()

        logger.info(
            "%s ACP session ready: %s (sessionId=%s)",
            self.engine_name,
            self._model,
            self._session_id,
        )

    async def stop(self) -> None:
        async with self._lock:
            await self._teardown_process()

    async def _teardown_process(self) -> None:
        if self._reader_task and not self._reader_task.done():
            self._reader_task.cancel()
            await asyncio.gather(self._reader_task, return_exceptions=True)
        if self._process:
            await _stop_process(self._process)
        self._process = None
        self._starting = False
        self._reader_task = None
        self._stdout_reader = None
        self._pending.clear()
        self._early_results.clear()
        self._current_prompt_id = None

    # ------------------------------------------------------------------
    # ACP JSON-RPC over stdio
    # ------------------------------------------------------------------

    async def _reader_loop(self) -> None:
        """Continuously read lines from the agent.

        Dispatches notifications and resolves request futures.
        """
        assert self._stdout_reader is not None
        try:
            while True:
                line = await self._stdout_reader.readline()
                if not line:
                    break
                raw = line.decode().strip()
                if not raw:
                    continue

                try:
                    data: dict[str, Any] = json.loads(raw)
                except json.JSONDecodeError:
                    logger.debug(
                        "%s ACP non-JSON line (ignored for protocol): %s",
                        self.engine_name,
                        raw[:120],
                    )
                    continue
                if not isinstance(data, dict):
                    continue

                # ANY JSON-RPC message is proof the agent is alive and working: this is
                # what the prompt's inactivity window measures (see _await_prompt_result).
                self._last_agent_message_at = time.monotonic()

                # Notification from agent (the important streaming path)
                if data.get("method") == "session/update":
                    params = data.get("params") or {}
                    update = params.get("update") or params
                    mapped = self._map_acp_update(update)
                    if mapped:
                        filtered = _filter_event(mapped)
                        if filtered:
                            await self._emit(filtered)
                    continue

                # REQUEST FROM THE AGENT (has BOTH `method` and `id`).
                #
                # This must be tested BEFORE the response branch below: an inbound
                # request also carries an `id`, so it used to fall through, fail to
                # match any pending future, and get parked in `_early_results` —
                # where nobody ever answered it and the agent blocked until the
                # prompt timed out. Worse, the agent numbers its requests from its
                # own counter, so an agent id could collide with ours and wrongly
                # resolve one of OUR futures.
                #
                # Anything we cannot service is refused immediately. A clean
                # "unsupported" lets the agent fall back to doing the work itself;
                # silence is the one answer that hangs it.
                if data.get("method") and "id" in data:
                    await self._handle_agent_request(data)
                    continue

                # Response to a request we sent
                if "id" in data:
                    req_id = data["id"]
                    fut = self._pending.pop(req_id, None)
                    if fut is not None and not fut.done():
                        if "error" in data:
                            fut.set_exception(AcpRpcError(data["error"]))
                        else:
                            fut.set_result(data.get("result") or {})
                    elif fut is None:
                        # Awaiter not registered yet (fast peer / handshake race):
                        # buffer so the matching _acp_send picks it up.
                        self._early_results[req_id] = data
                    # If this was the response to our current prompt, record completion.
                    # An ERROR response is not a completion: `_issue_prompt` is waiting on
                    # the future that now holds it and ends the turn with exactly one
                    # error result. Emitting an `end_turn` here too would show a rejected
                    # prompt as a clean finish, followed by a second, contradicting result.
                    # A turn interrupted by a steer is not closed: the queued follow-up
                    # continues it and produces the turn's one result.
                    if (
                        req_id == self._current_prompt_id
                        and "error" not in data
                        and not self._pending_steers
                    ):
                        result = data.get("result") or {}
                        self._last_result = self._make_result_from_acp(result)
                        await self._emit(self._last_result)
                        self._current_prompt_id = None
                    continue

                # Unknown / pass-through (helps debugging in logs)
                logger.debug("%s ACP unhandled message: %s", self.engine_name, str(data)[:200])

        except asyncio.CancelledError:
            # Cancellation stops the reader and fails pending requests in finally.
            pass
        except Exception as exc:
            logger.exception("%s ACP reader loop error: %r", self.engine_name, exc)
        finally:
            for future in list(self._pending.values()):
                if not future.done():
                    future.set_exception(RuntimeError(f"{self.engine_name} ACP connection closed"))
            self._pending.clear()
            logger.info("%s ACP reader loop exited", self.engine_name)

    async def _acp_send(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Send a JSON-RPC request and await the result (via reader).

        The wait is bounded by ``acp_prompt_timeout_s`` as a REQUEST timeout (handshake,
        set_model, set_config_option, ...): a silent agent can never hang it. A hit raises
        and is counted; it names the setting to raise.
        """
        if not self._process or not self._process.stdin:
            raise RuntimeError(f"{self.engine_name} ACP process not started")

        req_id = self._next_id
        self._next_id += 1

        msg = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        line = json.dumps(msg) + "\n"

        fut: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut

        try:
            self._process.stdin.write(line.encode())
            await self._process.stdin.drain()

            early = self._early_results.pop(req_id, None)
            if early is not None:
                if "error" in early:
                    raise AcpRpcError(early["error"])
                return early.get("result") or {}
            try:
                return await asyncio.wait_for(fut, timeout=self._prompt_timeout)
            except TimeoutError as exc:
                message = (
                    f"{self.engine_name} ACP request {method!r} got no reply within "
                    f"{ACP_PROMPT_TIMEOUT_KNOB}={self._prompt_timeout:g}s; raise "
                    f"{ACP_PROMPT_TIMEOUT_KNOB} if this agent is legitimately slower to answer"
                )
                record_cap_hit(ACP_PROMPT_TIMEOUT_CAP, message)
                raise TimeoutError(message) from exc
        finally:
            self._pending.pop(req_id, None)
            if not fut.done():
                fut.cancel()

    async def _handle_agent_request(self, data: dict) -> None:
        """Answer an agent->client JSON-RPC request. Never leave one unanswered.

        We advertise no client-side filesystem capability (see `_client_capabilities`), so
        in practice the agent should not ask. This exists because the failure mode when it
        does is invisible and total: the agent waits on a reply that never comes, the
        tool never completes, and the whole turn dies at the prompt timeout having
        done nothing. A prompt refusal is always better than silence — the agent can
        then fall back to its own implementation.

        `session/request_permission` is the one we answer affirmatively: the session
        runs approve-all, so a permission prompt has exactly one answer.
        """
        req_id = data.get("id")
        method = str(data.get("method") or "")

        if method == "session/request_permission":
            # Mirror the approve-all contract. Pick the first "allow"-ish option
            # the agent offered so we answer in its own vocabulary.
            params = data.get("params") or {}
            options = params.get("options") or []
            chosen = None
            for opt in options:
                if isinstance(opt, dict) and "allow" in str(opt.get("kind", "")).lower():
                    chosen = opt.get("optionId") or opt.get("id")
                    break
            if chosen is None and options and isinstance(options[0], dict):
                chosen = options[0].get("optionId") or options[0].get("id")
            outcome = (
                {"outcome": "selected", "optionId": chosen}
                if chosen is not None
                else {"outcome": "cancelled"}
            )
            logger.debug("%s ACP permission request auto-approved (%s)", self.engine_name, chosen)
            await self._acp_respond(req_id, result={"outcome": outcome})
            return

        logger.warning(
            "%s ACP requested %s, which this client does not implement — refusing so "
            "the agent falls back instead of blocking",
            self.engine_name,
            method,
        )
        await self._acp_respond(
            req_id,
            error={"code": -32601, "message": f"client does not implement {method}"},
        )

    def _inactivity_message(self) -> str:
        """The user-visible text of a turn cancelled for inactivity; names the setting."""
        return (
            f"The model stopped responding for {self._prompt_timeout:.0f}s (no message from "
            f"the agent; {ACP_PROMPT_TIMEOUT_KNOB}) and the turn was cancelled. Any tool "
            "calls shown without a result never completed. Send another message to continue, "
            f"or raise {ACP_PROMPT_TIMEOUT_KNOB} if the agent can legitimately stay quiet "
            "for longer."
        )

    async def _finalize_stranded_turn(self, reason: str, detail: str = "") -> None:
        """Emit a terminal result so a turn can never be left open.

        THE INVARIANT: a prompt that stops being awaited MUST produce a result. The
        broker closes a turn only on a `result` event, so any path that abandons the
        wait without emitting one strands the session — it shows as permanently
        working and every later message queues behind a turn that can never finish.
        `lexi-frontend-voice` sat like that for 2.5 h, then again for 11 h.

        Timeout was fixed first; this covers the rest — transport teardown mid-turn
        (CancelledError, which is a BaseException and so slipped past `except
        Exception` entirely) and any unexpected failure with no steer queued.
        """
        message = {
            "timeout": self._inactivity_message(),
            "cancelled": (
                "The session was stopped while this turn was running, so it was ended. "
                "Any tool calls shown without a result never completed."
            ),
            "error": (
                "The turn ended unexpectedly and was closed so the session stays usable."
                + (f" ({detail})" if detail else "")
            ),
        }.get(reason, "The turn was ended.")
        result = self._make_result_from_acp(
            {"stopReason": reason, "sessionId": self._session_id, "error": message}
        )
        self._last_result = result
        try:
            await self._emit(result)
        except Exception as exc:  # pragma: no cover - teardown races
            logger.debug("%s ACP could not emit the %s result: %r", self.engine_name, reason, exc)

    async def _emit_error_result(self, stop_reason: str, message: str) -> None:
        """End the turn with a result that carries ``message`` as its error text."""
        result = self._make_result_from_acp(
            {"stopReason": stop_reason, "sessionId": self._session_id, "error": message}
        )
        self._last_result = result
        await self._emit(result)

    async def _acp_notify(self, method: str, params: dict) -> None:
        """Send a JSON-RPC NOTIFICATION (no id, no reply expected)."""
        if self._process is None or self._process.stdin is None:
            return
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        self._process.stdin.write((json.dumps(payload) + "\n").encode())
        await self._process.stdin.drain()

    async def _acp_respond(
        self, req_id: Any, *, result: dict | None = None, error: dict | None = None
    ) -> None:
        """Write a JSON-RPC response for an agent-initiated request."""
        if self._process is None or self._process.stdin is None:
            return
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id}
        if error is not None:
            payload["error"] = error
        else:
            payload["result"] = result or {}
        try:
            self._process.stdin.write((json.dumps(payload) + "\n").encode())
            await self._process.stdin.drain()
        except Exception as exc:  # pragma: no cover - pipe teardown races
            logger.warning("%s ACP failed to answer request %s: %r", self.engine_name, req_id, exc)

    async def _acp_initialize(self) -> None:
        result = await self._acp_send(
            "initialize",
            {
                # Integer, matching the agent's own `"protocolVersion": 1` in its reply.
                "protocolVersion": 1,
                "clientCapabilities": self._client_capabilities(),
            },
        )
        logger.debug(
            "%s ACP initialize result keys: %s",
            self.engine_name,
            list(result.keys()) if result else None,
        )
        capabilities = (result or {}).get("agentCapabilities")
        mcp = capabilities.get("mcpCapabilities") if isinstance(capabilities, dict) else None
        self._mcp_capabilities = mcp if isinstance(mcp, dict) else {}
        await self._on_initialized(result or {})

    async def _acp_new_session(self) -> None:
        result = await self._acp_send("session/new", self._new_session_params())
        self._session_id = result.get("sessionId") or result.get("session_id")
        await self._on_session_created(result)
        logger.info("%s ACP new session established: %s", self.engine_name, self._session_id)

    async def send_message(
        self, content: str, *, msg_id: str | None = None, request_id: str | None = None
    ) -> None:
        """Send a user turn and drain any steers queued while it ran.

        ACP turns are sequential, so a mid-turn steer (see ``send_control``)
        interrupts the in-flight prompt and queues its text; this loop then
        resumes within the SAME locked turn so the follow-up is sent
        immediately instead of stalling behind the per-turn lock.
        """
        async with self._lock:
            next_content: str | None = content
            while next_content is not None:
                await self._issue_prompt(next_content)
                next_content = self._pending_steers.pop(0) if self._pending_steers else None

    async def _await_prompt_result(self, fut: asyncio.Future[dict]) -> None:
        """Wait for the prompt's response, timing out only on INACTIVITY.

        ``acp_prompt_timeout_s`` is how long the agent may go without sending ANY
        message (notification, request or response); every message the reader sees
        restarts the window. The wait therefore runs in slices that end exactly when the
        window would, re-checked against the latest message time each time, so a long
        turn that keeps streaming is never cut off and a silent one is cancelled at the
        moment the window expires — no polling interval, no whole-turn cap.

        Raises:
            _PromptInactivityError: no message arrived for the whole window.
        """
        while True:
            silent_for = time.monotonic() - self._last_agent_message_at
            remaining = self._prompt_timeout - silent_for
            if remaining <= 0:
                raise _PromptInactivityError(
                    f"no message from the {self.engine_name} agent for {silent_for:.1f}s"
                )
            try:
                await asyncio.wait_for(asyncio.shield(fut), timeout=remaining)
            except TimeoutError:
                continue
            return

    async def _issue_prompt(self, content: str) -> None:
        """Issue one ACP session/prompt and wait for it to resolve.

        Caller holds ``self._lock``. The reader streams mapped chunks and emits
        the final result; we wait only to preserve turn ordering, and the wait ends in
        a cancelled, finalized turn if the agent goes silent for ``acp_prompt_timeout_s``.
        An interrupt (e.g. a steer) resolves the future early — we return so
        send_message can issue the queued follow-up.
        """
        self._last_result = None
        self._pending_text_chunks = []
        self._turn_out_chars = 0
        self._turn_reason_chars = 0
        self._turn_in_chars = len(content or "")

        if not self._process or not self._process.stdin:
            await self.start()

        prompt_blocks = [{"type": "text", "text": content}]

        req_id = self._next_id
        self._next_id += 1
        self._current_prompt_id = req_id
        # The window opens when the prompt is issued: the agent owes us a first message.
        self._last_agent_message_at = time.monotonic()

        # Register the future BEFORE writing so the reader can resolve it, and so
        # current_prompt_id stays set until the reader emits the final result.
        fut: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut

        msg = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "session/prompt",
            "params": {
                "sessionId": self._session_id,
                "prompt": prompt_blocks,
            },
        }

        try:
            self._process.stdin.write((json.dumps(msg) + "\n").encode())
            await self._process.stdin.drain()
            if self._early_results.pop(req_id, None) is None:
                await self._await_prompt_result(fut)
        except _PromptInactivityError:
            # A TIMEOUT MUST STILL END THE TURN.
            #
            # This used to log and return, emitting nothing. The broker only closes a
            # turn when a `result` event arrives, so the turn stayed `in_progress`
            # FOREVER: the UI showed a permanently working session and every later
            # message queued behind a turn that could never finish. Seen live on
            # `lexi-frontend-voice` (2026-08-16) — Grok fired six parallel Read/Grep
            # calls at 19:03:28, none ever returned, and the session was still wedged
            # two and a half hours later with the user's next messages stuck behind it.
            #
            # Whatever the agent did, the client's contract is the same: end the turn,
            # say why, and hand control back. Anything else strands the session. The hit
            # is a counted cap hit that names the knob, never a quiet "nothing happened".
            message = self._inactivity_message()
            record_cap_hit(
                ACP_PROMPT_TIMEOUT_CAP,
                f"{self.engine_name} ACP sent no message for {self._prompt_timeout:g}s during a "
                f"turn; cancelling it. Raise {ACP_PROMPT_TIMEOUT_KNOB} if the agent can "
                "legitimately stay quiet for longer.",
            )
            # Best-effort: tell the agent to abandon the turn, so it is not left running
            # tools against a client that has stopped waiting.
            try:
                await self._acp_notify("session/cancel", {"sessionId": self._session_id})
            except Exception as exc:  # pragma: no cover - notify is advisory
                logger.debug("%s ACP cancel after timeout failed: %r", self.engine_name, exc)
            await self._emit_error_result("timeout", message)
        except AcpRpcError as exc:
            # The agent REJECTED the prompt (not signed in, bad request, ...). The turn
            # ends with one error result carrying the agent's reason, even when a steer is
            # queued: the rejection is real and must reach the user; the steer follows.
            message = self._describe_prompt_error(exc.error)
            logger.error("%s ACP prompt rejected: %s", self.engine_name, message)
            await self._emit_error_result("error", message)
        except asyncio.CancelledError:
            # The transport was torn down mid-turn (session stop/restart, broker
            # shutdown). CancelledError is a BaseException, so it never reached the
            # handler below — the coroutine simply vanished and the turn was left
            # open forever, exactly like the timeout case. Close it before re-raising.
            await self._finalize_stranded_turn("cancelled")
            raise
        except Exception as exc:
            if self._pending_steers:
                # Interrupted BY A STEER — legitimate. The reader already streamed
                # what it had and the turn loop issues the queued follow-up, so the
                # turn continues and must NOT be closed here.
                logger.info("%s ACP prompt ended early (interrupted by steer)", self.engine_name)
            else:
                # Ended early with nothing queued: the turn has no other way to end.
                logger.warning(
                    "%s ACP prompt failed (%r) — finalizing the turn", self.engine_name, exc
                )
                await self._finalize_stranded_turn("error", detail=repr(exc))
        finally:
            self._pending.pop(req_id, None)
            self._current_prompt_id = None
            if not fut.done():
                fut.cancel()

    # ------------------------------------------------------------------
    # Event mapping (ACP -> broker-expected Claude-style events)
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Event envelopes — Claude/Codex wire parity
    # ------------------------------------------------------------------
    #
    # THE ENVELOPE IS NOT DECORATION. The broker's LIVE turn assembly reads
    # `data["message"]["content"]` with no fallback (broker `_handle_cli_event`,
    # the `event_type == "assistant"` branch), because that is the Anthropic SDK
    # shape Claude and Codex both emit. This transport emitted a BARE
    # `{"type": "assistant", "content": [...]}`, so the live path read an empty
    # block list and every tool call was dropped from the saved turn: a real
    # session stored its reasoning and its answer, and not one tool row.
    #
    # It hid well. The REBUILD path (`transcript_reducer._content_blocks`) does
    # accept both shapes, so a rebuild-based test reduces the bare form correctly —
    # while the live path, which is what actually builds and persists the turn,
    # silently dropped it.
    #
    # (The asymmetry itself is worth removing broker-side so no future transport
    # can trip on it; that is a shared-code change and deliberately not made here.)

    def _assistant_event(self, blocks: list[dict]) -> dict:
        """An assistant frame in the shape the live broker path actually reads."""
        return {
            "type": "assistant",
            "message": {"model": self._model, "content": blocks},
            # Bare `content` kept alongside for readers that take the flat shape
            # (the broker's artifact tracker does; belt and braces, costs nothing).
            "content": blocks,
        }

    def _user_event(self, blocks: list[dict]) -> dict:
        """A user frame — the role a tool_result must ride in (see the tool_call_update branch)."""
        return {"type": "user", "message": {"content": blocks}, "content": blocks}

    def _map_acp_update(self, update: dict) -> dict | None:
        """Convert ACP session/update payloads into the event shapes other transports emit."""
        if not isinstance(update, dict):
            return None

        su = update.get("sessionUpdate") or update.get("session_update") or update.get("type")
        self._on_session_update(su, update)

        # Text response streaming
        if su in ("agent_message_chunk", "agentMessageChunk", "message_chunk"):
            content = update.get("content") or {}
            text = content.get("text") or update.get("text") or update.get("delta") or ""
            if text:
                self._turn_out_chars += len(text)
                return {
                    "type": "content_block_delta",
                    "delta": {"type": "text_delta", "text": text},
                }
            return None

        # Thoughts / reasoning — emit a thinking_delta so the broker routes it to the
        # separate reasoning block (matches Codex/Claude). It must NOT be a text_delta:
        # that inlines reasoning into the answer stream. (Previously this emitted a
        # "[thinking] " text_delta, which polluted the main message token-by-token.)
        if su in ("agent_thought_chunk", "agentThoughtChunk", "thought", "thinking"):
            content = update.get("content") or {}
            text = content.get("text") or update.get("text") or ""
            if text:
                self._turn_reason_chars += len(text)
                return {
                    "type": "content_block_delta",
                    "delta": {"type": "thinking_delta", "thinking": text},
                }
            return None

        # Tool call started.
        #
        # HIERARCHICAL PARITY (the reason this carries an id at all). The block used to
        # be emitted WITHOUT ``id``, so nothing downstream could pair a call with its
        # result: the transcript reducer had no tool_use_id to match, hierarchical mode
        # could not attach output to a call, and per-tool timing had no start to close.
        # ACP hands us ``toolCallId`` — it is now the block id, exactly as Codex uses
        # its item_id.
        if su in ("tool_call", "toolCall", "tool_use"):
            meta = self._tool_meta(update)
            tool_name = (
                meta.get("name")
                or update.get("tool")
                or update.get("name")
                or update.get("title")
                or "tool"
            )
            args = (
                update.get("rawInput")
                or update.get("arguments")
                or update.get("input")
                or update.get("args")
                or {}
            )
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except Exception:
                    args = {"raw": args}
            normalized = self._tool_name(tool_name, meta.get("label"))
            call_id = update.get("toolCallId") or update.get("tool_call_id") or ""
            if call_id:
                # Remember the call so its update can be emitted as a paired tool_result
                # under the SAME name, and its duration stamped on completion.
                self._open_tool_calls[call_id] = {
                    "name": normalized,
                    "started_at": _utc_now_iso(),
                }
            block: dict = {"type": "tool_use", "name": normalized, "input": args}
            if call_id:
                block["id"] = call_id
            return self._assistant_event([block])

        # Tool progress / completion.
        #
        # A terminal status becomes a real ``tool_result`` paired by ``tool_use_id`` —
        # NOT another tool_use. Emitting a second tool_use per update was doubly wrong:
        # the output never attached to its call, and every UI tool tally counted the
        # same tool two-to-three times (a 4-tool turn reported 13).
        # Non-terminal updates are dropped: they are progress, and forwarding them was
        # the source of that inflation.
        if su in ("tool_call_update", "toolCallUpdate", "tool_result"):
            call_id = update.get("toolCallId") or update.get("tool_call_id") or ""
            status = str(update.get("status") or update.get("kind") or "").lower()
            if status and status not in _TERMINAL_TOOL_STATUSES:
                return None
            open_call = self._open_tool_calls.pop(call_id, None) if call_id else None
            payload = (
                update.get("rawOutput")
                if update.get("rawOutput") is not None
                else update.get("result")
                if update.get("result") is not None
                else update.get("output")
            )
            if payload is None:
                payload = update.get("content") or ""
            if not isinstance(payload, str):
                try:
                    payload = json.dumps(payload, ensure_ascii=False)
                except Exception:
                    payload = str(payload)
            if not call_id:
                # Un-correlatable: without an id this cannot become a tool_result, and a
                # bare tool_use would re-introduce the double count. Drop it.
                return None
            block = {
                "type": "tool_result",
                "tool_use_id": call_id,
                "content": payload,
            }
            if status in _ERROR_TOOL_STATUSES:
                block["is_error"] = True
            # D1 per-tool timing — the stamp hierarchical rows read for "ran in 3m 12s".
            block[TOOL_ENDED_AT] = _utc_now_iso()
            if open_call and open_call.get("started_at"):
                block["started_at"] = open_call["started_at"]
            # ROLE IS LOAD-BEARING: a tool_result rides in a **user** frame, not an assistant
            # one. That is the Anthropic wire convention Claude and Codex both follow (the
            # model emits the call, the harness answers it), and the whole stack is built on
            # it: the transcript reducer only harvests tool_result blocks from `user` frames,
            # and the broker has a dedicated `_is_tool_result_only_user_event` so such a frame
            # does not become a visible user turn. Emitting these as `assistant` — as this
            # transport did — meant the reducer silently dropped every one, so a session
            # stored its tool CALLS with no results: hierarchical mode showed the answer and
            # never the tool rows. Unit tests passed throughout, because they asserted the
            # block we built rather than the turn the reducer built from it.
            return self._user_event([block])

        # Plan (forward for observability; UI may render or ignore)
        if su in ("plan", "plan_update"):
            entries = update.get("entries") or update.get("plan") or []
            return {
                "type": "system",
                "content": [{"type": "plan", "entries": entries}],
            }

        # Pass other structured updates through (debug / future)
        if su:
            return {"type": "system", "content": [{"type": su, **update}]}

        # Unknown shape — let it through for the UI/logs
        return update

    def _make_result_from_acp(self, acp_result: dict) -> dict:
        """Produce a normalized result event for the broker's usage + timeline paths."""
        stop_reason = (
            acp_result.get("stopReason") or acp_result.get("stop_reason") or "end_turn"
        ).lower()
        model_id = self._model

        # ACP exposes no token counts, so estimate from streamed characters
        # (~_CHARS_PER_TOKEN chars/token); reasoning counts as output (billed as
        # output). Must be > 0 so the broker advances message_count + usage and the
        # session reads as active in clients. Replace with real counts if an
        # engine extension surfaces them.
        usage = self._take_turn_usage()
        if usage is None:
            usage = {
                "inputTokens": max(1, self._turn_in_chars // _CHARS_PER_TOKEN),
                "outputTokens": max(
                    1, (self._turn_out_chars + self._turn_reason_chars) // _CHARS_PER_TOKEN
                ),
                "cacheReadInputTokens": 0,
                "cacheCreationInputTokens": 0,
            }
        self._turn_out_chars = 0
        self._turn_reason_chars = 0
        self._turn_in_chars = 0
        result: dict[str, Any] = {
            "type": "result",
            "stop_reason": stop_reason,
            "modelUsage": {model_id: usage},
            "sessionId": self._session_id,
            "text": acp_result.get("text", ""),
        }
        error = acp_result.get("error")
        if error:
            # The text rides in the result, so the broker and the transcript show WHY the
            # turn ended. A turn ended on purpose (cancelled) carries it without being
            # flagged a failure.
            result["error"] = str(error)
            if stop_reason not in _INTENTIONAL_STOP_REASONS:
                result["is_error"] = True
        return result

    # ------------------------------------------------------------------
    # Properties required by CLITransport + broker
    # ------------------------------------------------------------------

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def last_result(self) -> dict | None:
        return self._last_result

    @property
    def is_alive(self) -> bool:
        return bool(
            self._process
            and self._process.returncode is None
            and (self._reader_task is None or not self._reader_task.done())
        )

    @property
    def is_turn_active(self) -> bool:
        """True while an ACP prompt is in flight (drives the broker's steer route)."""
        return self._current_prompt_id is not None

    @property
    def capabilities(self) -> TransportCapabilities:
        # ACP gives us a persistent session (higher quality than per-turn Codex) with rich
        # observability via notifications. Matches Codex yolo + Claude event shapes for
        # full Ravn / UI / broker parity. Interrupt wired via SIGINT or session/cancel.
        return TransportCapabilities(
            send_message=True,
            cli_websocket=False,  # we use stdio ACP, not the --sdk-url WS
            session_resume=True,
            interrupt=True,
            set_effort=True,
            # ACP turns are sequential (no native mid-turn input like tmux), so a
            # mid-turn message steers by interrupting the current turn and
            # resuming with the new text — the SDK's interrupt_resume model.
            steer=True,
            steering_mode="interrupt_resume",
            # set_model / rewind / mcp / permission_requests etc. are no-op or future ACP extensions
            # ``send_message`` holds the turn lock until the prompt's result arrives.
            send_runs_turn=True,
            skills=self.supports_skills,
        )

    # ------------------------------------------------------------------
    # Control support for broker parity (interrupt, etc.)
    # ------------------------------------------------------------------

    def _read_effort_options(self, result: dict) -> None:
        self._effort_options = next(
            (
                option
                for option in result.get("configOptions", [])
                if option.get("category") == "thought_level"
            ),
            {},
        )

    async def get_effort(self) -> dict:
        option = self._effort_options
        levels = [item["value"] for item in option.get("options", []) if "value" in item]
        return {
            "current": option.get("currentValue", ""),
            "levels": levels,
            "mutable": bool(levels),
            "applies_to": "next_model_call",
        }

    async def send_control(self, subtype: str, **kwargs: object) -> None:
        """Handle server-initiated controls (interrupt, steer) for broker parity."""
        if subtype == "set_effort":
            effort = validate_effort(
                str(kwargs.get("effort") or ""), (await self.get_effort())["levels"]
            )
            result = await self._acp_send(
                "session/set_config_option",
                {
                    "sessionId": self._session_id,
                    "configId": self._effort_options["id"],
                    "value": effort,
                },
            )
            self._read_effort_options(result)
            if self._effort_options.get("currentValue") != effort:
                raise RuntimeError(f"{self.engine_name} did not confirm the requested effort")
            self._reasoning_effort = effort
            return

        if subtype == "interrupt":
            logger.info("%s: received interrupt control", type(self).__name__)
            await self._interrupt_current_prompt(reason="interrupted by control")
            return

        if subtype in {"redirect", "steer"}:
            content = kwargs.get("content")
            text = str(content) if content is not None else ""
            if not text:
                return
            if self._current_prompt_id is not None:
                # Mid-turn: queue the steer and interrupt the running prompt. The
                # in-flight send_message loop then resumes with this text — we do
                # NOT start a second send_message that would block on the lock.
                logger.info("%s: steering active turn", type(self).__name__)
                self._pending_steers.append(text)
                await self._interrupt_current_prompt(reason="steered")
            else:
                # Idle: just start a fresh turn.
                await self.send_message(text)
            return

        # Other controls (set_model, rewind, mcp_set_servers, etc.) not directly supported
        # by basic ACP stdio in yolo mode; log for observability.
        logger.debug(
            "%s.send_control(%s, %s) — no-op (ACP stdio approve-all path)",
            type(self).__name__,
            subtype,
            kwargs,
        )

    async def _interrupt_current_prompt(self, *, reason: str) -> None:
        """End the in-flight prompt early.

        With ``interrupt_with_cancel`` the agent is sent ``session/cancel`` and the prompt
        ends when the agent answers it (``stopReason: cancelled``); the agent process
        lives on. Otherwise the CLI is SIGINTed and the prompt future is resolved here.

        Clearing here is idempotent with ``_issue_prompt``'s finally (pop with a
        default, then None), so either path can run first.
        """
        if self.interrupt_with_cancel:
            if self._current_prompt_id is not None:
                await self._acp_notify("session/cancel", {"sessionId": self._session_id})
                logger.info("%s: sent session/cancel (%s)", type(self).__name__, reason)
            return
        if self._process and self._process.returncode is None:
            try:
                self._process.send_signal(signal.SIGINT)
                logger.info("%s: sent SIGINT to interrupt current turn", type(self).__name__)
            except Exception as exc:
                logger.warning("%s: SIGINT failed: %r", type(self).__name__, exc)
        if self._current_prompt_id is not None:
            fut = self._pending.pop(self._current_prompt_id, None)
            if fut and not fut.done():
                fut.set_exception(RuntimeError(reason))
            self._current_prompt_id = None

    async def send_control_response(self, request_id: str, response: dict) -> None:
        """ACP skips the Claude-SDK control_request/response handshake (approve-all)."""
        logger.debug(
            "%s control response ignored (approve-all path; request_id=%s)",
            type(self).__name__,
            request_id,
        )

    # Convenience for external inspection / tests
    @property
    def model(self) -> str:
        return self._model


__all__ = ["ACP_PROMPT_TIMEOUT_CAP", "ACP_PROMPT_TIMEOUT_KNOB", "AcpStdioTransport"]
