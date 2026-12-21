"""Transport construction and broker process lifecycle."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import uuid
from pathlib import Path

from niuu.domain.message_sender import SENDER_KEY, text_for_model
from niuu.ports.cli import CLITransport
from niuu.utils import import_class, resolve_secret_kwargs
from skuld.broker_api import (
    _rebuild_presented_registry,
    _resume_presented_uploads,
    open_url_book,
)
from skuld.chronicle_watcher import ChronicleWatcher
from skuld.codex_auth import CodexAuthProviderPort
from skuld.conversation_models import ConversationTurn
from skuld.service_manager import ServiceManager
from skuld.session_artifacts import _capture_git_workspace_checkpoint

logger = logging.getLogger("skuld.broker")


class TransportLifecycleMixin:
    """Own transport construction and broker startup/shutdown sequencing."""

    def startup_status(self) -> dict[str, object]:
        """Return machine-readable broker startup and readiness state."""
        ready = bool(
            self._startup_ready and not self._startup_failure and self._transport is not None
        )
        return {
            "ready": ready,
            "startup_state": self._startup_state,
            **({"error": self._startup_failure} if self._startup_failure else {}),
        }

    def _fail_startup(self, exc: BaseException) -> None:
        """Record a terminal startup failure without taking down diagnostics."""
        message = str(exc).strip() or type(exc).__name__
        self._startup_ready = False
        self._startup_state = "failed"
        self._startup_failure = f"{type(exc).__name__}: {message}"[:2000]
        self._set_activity_state("error")

    async def _run_supervised_workflow_trigger(self) -> None:
        """Dispatch kickoff after ASGI startup and retain its readiness result."""
        try:
            await self._run_workflow_trigger_task()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._fail_startup(exc)
            logger.critical(
                "Workflow kickoff failed; broker remains unready: %s",
                self._startup_failure,
                exc_info=True,
            )
            await self._report_activity_state(
                "error",
                extra_metadata={
                    "startup_state": self._startup_state,
                    "startup_error": self._startup_failure,
                },
            )
            return

        self._startup_ready = True
        self._startup_state = "ready"
        self._startup_failure = ""
        logger.info("Workflow kickoff acknowledged; broker is ready")
        # The flock accepted the work and is executing it now. A room-routed
        # session has no CLI transport, so no ``system/init`` frame will ever
        # move it out of ``provisioning`` — the kickoff ack is its turn start.
        # Only from provisioning: a peer that already asked for help (or a
        # flock that already finished) owns the state by now.
        if self._activity_state == "provisioning":
            await self._report_activity_state("active")

    def _build_transport_kwargs(self) -> dict:
        """Return superset of kwargs that any transport constructor might need."""
        return {
            "workspace_dir": self.workspace_dir,
            "model": self.model,
            "reasoning_effort": self._restored_effort(),
            "service_tier": getattr(self, "_runtime_service_tier", None),
            "effort_control_timeout_s": self._settings.effort_control_timeout_s,
            "effort_confirm_settle_s": self._settings.effort_confirm_settle_s,
            "sdk_port": self._settings.port,
            "session_id": self.session_id,
            "skip_permissions": self._settings.skip_permissions,
            "approval_policy": self._settings.approval_policy,
            "sandbox": self._settings.sandbox,
            "cli_binary": self._settings.cli_binary,
            "session_name": self._settings.session.name,
            "remote_control_permission_mode": self._settings.remote_control_permission_mode,
            "claude_permission_mode": self._settings.claude_permission_mode,
            "agent_teams": self._settings.agent_teams,
            "system_prompt": self._settings.session.system_prompt,
            "initial_prompt": (
                "" if self._has_workflow_trigger() else self._initial_prompt_for_model()
            ),
            # Configured servers plus the built-in forge MCP (merged by name).
            "mcp_servers": self._effective_mcp_servers(),
            "session_tools": self._session_tools(),
            "resume_session_id": self._settings.session.resume_session_id,
            "ask_user_question_enabled": self._settings.ask_user_question_enabled,
            "acp_prompt_timeout_s": self._settings.acp_prompt_timeout_s,
            "muse_bin": self._settings.muse_bin,
            "pi_bin": self._settings.pi.binary,
            "pi_agent_dir": self._settings.pi.agent_dir,
            "pi_session_dir": self._settings.pi.session_dir,
            "pi_command_timeout_s": self._settings.pi.command_timeout_s,
            "pi_turn_timeout_s": self._settings.pi.turn_timeout_s,
            "pi_shutdown_timeout_s": self._settings.pi.shutdown_timeout_s,
            "agy": self._settings.agy.model_dump(),
            "grok_build": self._settings.grok_build.model_dump(),
            "initial_prompt_sender": self._settings.session.initial_prompt_sender,
            "question_transcript_max_bytes": self._settings.tmux_question_transcript_max_bytes,
            "workspace_trust_stable_s": self._settings.tmux_workspace_trust_stable_s,
            "workspace_trust_settle_s": self._settings.tmux_workspace_trust_settle_s,
            "workspace_trust_max_attempts": self._settings.tmux_workspace_trust_max_attempts,
            "question_result_history_limit": self._settings.tmux_question_result_history_limit,
            "native_text_wait_s": self._settings.tmux_native_text_wait_s,
            "native_text_poll_s": self._settings.tmux_native_text_poll_s,
            "native_control_sweep_interval_s": (
                self._settings.tmux_native_control_sweep_interval_s
            ),
            "native_control_absent_checks": self._settings.tmux_native_control_absent_checks,
            "prompt_suggestions": self._settings.tmux_prompt_suggestions,
            "bash_edit_diff": self._settings.tmux_bash_edit_diff,
            "secret_file_guard": self._settings.tmux_secret_file_guard,
            "person_only_prompt_timeout_s": self._settings.tmux_person_only_prompt_timeout_s,
            "codex_receive_max_bytes": self._settings.codex_receive_max_bytes,
            "live_frame_max_bytes": self._settings.live_frame_max_bytes,
            "dsh_runtime_bin": self._settings.dsh.runtime_bin,
            "dsh_cordis_config": self._settings.dsh.cordis_config,
            "dsh_base_url": self._settings.dsh.base_url,
            "dsh_api_key": self._settings.dsh.api_key,
            "dsh_provider": self._settings.dsh.provider,
            "dsh_prompt_timeout_s": self._settings.dsh.prompt_timeout_s,
            "model_gateway_url": self._settings.model_gateway.url,
            "model_gateway_token": self._settings.model_gateway.token,
            # Stream-json Claude (PersistentSubprocess). The read-only MCP boundary is
            # also understood by the SDK, subprocess and Codex transports; its default
            # (off) leaves them as they were.
            "read_only_mcp_only": self._settings.claude_stream.read_only_mcp_only,
            "allowed_mcp_tools": list(self._settings.claude_stream.allowed_mcp_tools),
            "full_tools": self._settings.claude_stream.full_tools,
            "allowed_builtin_tools": list(self._settings.claude_stream.allowed_builtin_tools),
            "setting_sources": self._settings.claude_stream.setting_sources,
            "fallback_model": self._settings.claude_stream.fallback_model,
            "replay_user_messages": self._settings.claude_stream.replay_user_messages,
            "control_timeout_s": self._settings.claude_stream.control_timeout_s,
            "interrupt_result_timeout_s": self._settings.claude_stream.interrupt_result_timeout_s,
            # The broker bounds every delivery attempt (delivery.attempt_timeout_seconds)
            # and retries it: a send must return once the message is accepted, never
            # at the end of its turn (LEX-3002).
            "queued_delivery": True,
        }

    def _create_codex_auth_provider(self) -> CodexAuthProviderPort:
        """Build the configured auth adapter against Skuld's platform HTTP client."""
        config = self._settings.codex_auth
        cls = import_class(config.adapter)
        kwargs = resolve_secret_kwargs(config.kwargs, config.secret_kwargs_env)
        provider = cls(http_client_provider=self._get_http_client, **kwargs)
        if not isinstance(provider, CodexAuthProviderPort):
            raise TypeError(
                f"Codex auth adapter {config.adapter} must implement CodexAuthProviderPort"
            )
        return provider

    def _create_transport(self) -> CLITransport:
        """Create the configured CLI transport via dynamic import.

        Uses ``transport_adapter`` from settings (a fully-qualified class path).
        Legacy ``cli_type`` / ``transport`` fields are resolved to the correct
        adapter path by the config validator before this method is called.
        """
        self._restore_runtime_options()
        adapter_path = self._settings.transport_adapter
        if "." not in adapter_path:
            raise ValueError(
                f"Invalid transport_adapter '{adapter_path}': "
                "must be a fully-qualified class path "
                "(e.g. 'skuld.transports.sdk_websocket.SdkWebSocketTransport')"
            )

        try:
            cls = import_class(adapter_path)
        except (ImportError, AttributeError) as exc:
            raise ValueError(f"Cannot load transport adapter '{adapter_path}': {exc}") from exc

        sig = inspect.signature(cls)
        kwargs = self._build_transport_kwargs()
        if "codex_auth_provider" in sig.parameters:
            kwargs["codex_auth_provider"] = self._create_codex_auth_provider()
        if kwargs["full_tools"] and "full_tools" not in sig.parameters:
            # A transport that cannot run Claude as a full-tools runner would start
            # an ordinary session with the node's MCP servers and permission mode.
            raise ValueError(
                f"claude_stream.full_tools is set but transport adapter {adapter_path!r} "
                "cannot run it; use skuld.transports.persistent_subprocess."
                "PersistentSubprocessTransport or turn full_tools off"
            )
        filtered = {k: v for k, v in kwargs.items() if k in sig.parameters}
        logger.info("Using %s (adapter: %s)", cls.__name__, adapter_path)
        if "claude_permission_mode" in sig.parameters:
            self._log_claude_permission_mode()
        return cls(**filtered)

    def _log_claude_permission_mode(self) -> None:
        """Say which permission mode Claude gets and whether the node chose it."""
        mode = self._settings.claude_permission_mode
        if "claude_permission_mode" in self._settings.model_fields_set:
            logger.info("Claude permission mode: %s (set by this node)", mode)
            return
        logger.warning(
            "Claude permission mode: %s (default; set claude_permission_mode in the node config)",
            mode,
        )

    def _initial_prompt_for_model(self) -> str:
        """The initial prompt as the model receives it: headed when not the user's."""
        prompt = self._settings.session.initial_prompt
        sender = self._settings.session.initial_prompt_sender
        if not prompt or sender is None:
            return prompt
        return text_for_model(sender, prompt)

    async def _ensure_transport_started(self) -> None:
        """Join any in-flight startup before accepting messages on any channel."""
        async with self._transport_start_lock:
            if self._transport is None:
                raise RuntimeError("Transport not initialized")
            if not self._transport.is_alive:
                await self._transport.start()

    async def _auto_start_transport(self) -> None:
        """Background-task wrapper around ``self._transport.start()``.

        Claude subprocess transports do not echo the user's own prompt back as
        an event. Without an explicit synthesis the chat UI sees the
        assistant's reply with no user turn before it. We append a user turn
        to conversation history (so late-joining browsers see it via replay)
        and broadcast ``user_confirmed`` so any already-connected channel
        renders it immediately.
        """
        prompt = self._settings.session.initial_prompt
        if prompt and not any(
            t.role == "user" and t.content == prompt for t in self._conversation_turns
        ):
            turn_id = str(uuid.uuid4())
            sender = self._settings.session.initial_prompt_sender
            self._append_turn(
                ConversationTurn(id=turn_id, role="user", content=prompt, sender=sender)
            )
            # The initial prompt is a human turn too — persist it to the durable
            # log so log-only replay opens with the operator's first message.
            self._enqueue_human_turn_event(prompt, turn_id, sender=sender)
            try:
                await self._emit_broker_frame(
                    {
                        "type": "user_confirmed",
                        "id": turn_id,
                        "content": prompt,
                        **({SENDER_KEY: sender} if sender else {}),
                    }
                )
            except Exception:
                logger.debug("Initial-prompt user_confirmed broadcast failed", exc_info=True)

        try:
            await self._ensure_transport_started()
            logger.info("Transport auto-started successfully")
        except Exception:
            logger.error("Transport auto-start failed", exc_info=True)

    async def startup(self) -> None:
        """Initialize the broker on startup."""
        self._startup_ready = False
        self._startup_state = "starting"
        self._startup_failure = ""
        logger.info("Broker starting for session %s", self.session_id)
        logger.info("Transport adapter: %s", self._settings.transport_adapter)
        _rebuild_presented_registry()  # recover present-file cards across broker restarts
        _resume_presented_uploads()  # F2: finish durable uploads cut off by the restart
        await self._ensure_session_trace_started()

        if self.volundr_api_url:
            logger.info("Token usage reporting enabled: %s", self.volundr_api_url)
        else:
            logger.warning("SKULD__VOLUNDR_API_URL not set — token usage will not be reported")

        # The session is booting — the CLI REPL is not ready yet. Surface
        # ``provisioning`` so clients show "starting up" instead of a misleading
        # ``idle``. The first ``system/init`` event (REPL ready) flips it to
        # ``idle`` (see _handle_cli_event). Fire-and-forget so a slow/absent
        # Volundr never blocks the lifespan from binding the HTTP listener.
        self._set_activity_state("provisioning")
        self._activity_report_pending = True
        if self.volundr_api_url:
            asyncio.create_task(self._report_activity_state("provisioning"))

        # Ensure workspace directory exists
        os.makedirs(self.workspace_dir, exist_ok=True)

        # Load conversation history from disk
        self._load_control_state()
        self._load_conversation_history()
        await self._hydrate_conversation_history()
        # open-url (LEX-3033): pending cards stay pending, overdue ones expire once.
        await open_url_book.rebuild(self._conversation_turns)

        # Evict participants whose heartbeats lapse (room mode only)
        if self._room_bridge is not None:
            self._room_bridge.start_presence_sweep()

        # Initialize transport
        self._transport = self._create_transport()
        self._transport.on_event(self._handle_cli_event)
        if self._transport.capabilities.native_controls:
            # LEX-1979: close the questions the CLI is not asking, now and every sweep.
            self._question_reconcile_task = asyncio.create_task(
                self._run_question_reconcile_loop(), name=f"question-reconcile-{self.session_id}"
            )

        # Initialize service manager
        self.service_manager = ServiceManager(self.workspace_dir)
        await self.service_manager.init()
        logger.info("Service manager initialized")
        self._git_workspace_checkpoint = _capture_git_workspace_checkpoint(self.workspace_dir)

        # Initialize Telegram channel if configured
        await self._init_telegram_channel()

        # Start chronicle watcher (tails JSONL session files for terminal mode)
        if self._settings.chronicle_watcher_enabled and self.volundr_api_url:
            await self._refresh_workload_token()
            workspace_slug = self.workspace_dir.replace("/", "-")
            watch_dir = Path.home() / ".claude" / "projects" / workspace_slug
            self._chronicle_watcher = ChronicleWatcher(
                session_id=self.session_id,
                watch_dir=watch_dir,
                api_base_url=self.volundr_api_url,
                http_headers=self._build_auth_headers(),
                debounce_ms=self._settings.chronicle_watcher_debounce_ms,
            )
            asyncio.create_task(self._chronicle_watcher.start())
            logger.info("Chronicle watcher started for %s", watch_dir)

        # Start the durable event-log worker (full-fidelity transcript capture)
        await self._init_event_log()

        # Auto-start transport when an initial prompt is configured
        # (dispatched sessions should begin work immediately, not wait
        # for a browser to connect). Run as a background task so the
        # lifespan returns promptly and uvicorn binds — otherwise the
        # transport's first turn (which can take seconds to minutes)
        # blocks the HTTP listener and the chat UI gets 502s.
        if self._has_workflow_trigger() and self._restored_workflow_terminal_completion is None:
            await self._ensure_workflow_prompt_turn()
        elif self._restored_workflow_terminal_completion is not None:
            logger.info(
                "Recovered durable workflow terminal outcome; skipping workflow trigger replay"
            )

        if self._is_room_routed_session():
            # Room-routed sessions (flock workflows and residents) have no CLI
            # transport of their own — chat flows to mesh peers / the resident.
            # Warming a transport here would spawn an orphan Claude subprocess
            # alongside the resident, burning tokens and emitting competing
            # frames. A restarted resident always has prior history, so this
            # guard must precede the resume branch below.
            logger.info("Room-routed session — skipping transport auto-start")
        elif self._settings.session.initial_prompt:
            if self._has_workflow_trigger() and self._restored_workflow_terminal_completion is None:
                logger.info(
                    "Workflow trigger configured — holding initial prompt for mesh dispatch"
                )
            else:
                logger.info("Initial prompt configured — auto-starting transport in background")
                asyncio.create_task(self._auto_start_transport())
        elif self._conversation_turns:
            # Resumed/restarted session (no new initial prompt, but prior history
            # was loaded). Warm the transport eagerly so it is already alive when
            # the next user message arrives. The message-delivery path connects a
            # WebSocket and closes immediately after sending; a cold transport's
            # ~280ms lazy-start outlasts that connection and the first message is
            # dropped (no reply). Warming here makes a restarted session behave
            # like a never-stopped one, where steering works.
            logger.info("Resumed session with prior history — warming transport in background")
            asyncio.create_task(self._auto_start_transport())
        elif "RemoteControl" in (self._settings.transport_adapter or ""):
            # Remote-control sessions take no initial prompt (the native app
            # drives them), so neither branch above fires — but we still want the
            # RC server launched immediately so the pairing URL is ready without
            # waiting for a browser to connect.
            logger.info("Remote-control session — launching the RC server in background")
            asyncio.create_task(self._auto_start_transport())

        # Start mesh adapter if enabled (after transport is ready)
        if self._settings.mesh.enabled:
            try:
                await self._start_mesh_adapter()
            except Exception as exc:
                self._fail_startup(exc)
                logger.critical(
                    "Configured mesh startup failed; broker remains unready: %s",
                    self._startup_failure,
                    exc_info=True,
                )
                # Keep the HTTP diagnostics surface alive so the pod manager can
                # observe the exact terminal failure through /ready, persist it,
                # and tear down the runtime.  Nothing below this point should
                # start for a broker whose configured mesh never came up.
                return
            if self._has_workflow_trigger() and self._restored_workflow_terminal_completion is None:
                if self._mesh_adapter is None:
                    self._fail_startup(RuntimeError("configured mesh adapter did not start"))
                else:
                    # The acknowledgement arrives through Skuld's Ravn
                    # WebSocket. Retain the task and return from lifespan so
                    # that listener can serve the peer handshake.
                    self._startup_state = "workflow_kickoff_pending"
                    self._workflow_trigger_task = asyncio.create_task(
                        self._run_supervised_workflow_trigger(),
                        name=f"skuld-workflow-kickoff-{self.session_id}",
                    )
        elif self._has_workflow_trigger() and self._restored_workflow_terminal_completion is None:
            error = RuntimeError("workflow trigger is configured but mesh is disabled")
            self._fail_startup(error)
            logger.error("%s", error)

        if (
            self._room_bridge is not None
            and self._settings.mesh.enabled
            and self._settings.peer_watchdog.enabled
        ):
            self._peer_watchdog_task = asyncio.create_task(self._peer_watchdog_loop())

        if self._settings.activity_heartbeat.enabled and self.volundr_api_url:
            self._activity_heartbeat_task = asyncio.create_task(self._activity_heartbeat_loop())

        if self._workflow_trigger_task is None and not self._startup_failure:
            self._startup_ready = True
            self._startup_state = "ready"
            if self._is_room_routed_session() and self._activity_state == "provisioning":
                # Room-routed sessions never start a CLI transport, so the
                # ``system/init`` frame that normally leaves provisioning never
                # arrives. Startup is complete; the room is ready for chat.
                asyncio.create_task(self._report_activity_state("idle"))

    async def shutdown(self) -> None:
        """Clean up on shutdown.

        Reports chronicle summary to Volundr API before stopping the
        transport, so the CLI process is still alive for summary generation.
        """
        logger.info("Broker shutting down")
        self._startup_ready = False
        self._startup_state = "stopping"

        if self._room_bridge is not None:
            await self._room_bridge.stop_presence_sweep()

        # Stop chronicle watcher first (flush pending events)
        if self._chronicle_watcher:
            await self._chronicle_watcher.stop()

        # An open turn is saved as interrupted, then logged by the drain (LEX-1982).
        await self._interrupt_open_turn("broker_shutdown")
        # Drain and stop the durable event-log worker so the last turn persists
        await self._stop_event_log()

        if self._activity_heartbeat_task is not None:
            self._activity_heartbeat_task.cancel()
            await asyncio.gather(self._activity_heartbeat_task, return_exceptions=True)
        if self._question_reconcile_task is not None:
            self._question_reconcile_task.cancel()
            await asyncio.gather(self._question_reconcile_task, return_exceptions=True)
            self._activity_heartbeat_task = None

        if self._peer_watchdog_task is not None:
            self._peer_watchdog_task.cancel()
            await asyncio.gather(self._peer_watchdog_task, return_exceptions=True)
            self._peer_watchdog_task = None

        if self._workflow_trigger_task is not None:
            self._workflow_trigger_task.cancel()
            await asyncio.gather(self._workflow_trigger_task, return_exceptions=True)
            self._workflow_trigger_task = None

        if self._permission_auto_approval_tasks:
            for task in list(self._permission_auto_approval_tasks.values()):
                task.cancel()
            await asyncio.gather(
                *self._permission_auto_approval_tasks.values(),
                return_exceptions=True,
            )
            self._permission_auto_approval_tasks.clear()
        await self._finish_pending_assistant_tool_trace_spans(
            status="cancelled",
            attributes={"reason": "shutdown"},
        )
        await self._finish_trace_span(
            self._trace_assistant_span_id,
            status="cancelled",
            attributes={"reason": "shutdown"},
        )
        self._trace_assistant_span_id = None
        for gate_span_id in list(self._trace_workflow_gate_spans.values()):
            await self._finish_trace_span(
                gate_span_id,
                status="cancelled",
                attributes={"reason": "shutdown"},
            )
        self._trace_workflow_gate_spans.clear()
        for peer_id, tool_span_ids in list(self._trace_peer_tool_spans.items()):
            for tool_span_id in tool_span_ids:
                await self._finish_trace_span(
                    tool_span_id,
                    status="cancelled",
                    attributes={"reason": "shutdown", "peer_id": peer_id},
                )
        self._trace_peer_tool_spans.clear()
        for peer_id, peer_span_id in list(self._trace_peer_turn_spans.items()):
            await self._finish_trace_span(
                peer_span_id,
                status="cancelled",
                attributes={"reason": "shutdown", "peer_id": peer_id},
            )
        self._trace_peer_turn_spans.clear()
        await self._finish_trace_span(
            self._trace_workflow_span_id,
            status="completed",
            attributes={
                "duration_seconds": self._artifacts.duration_seconds,
                "turn_count": self._artifacts.turn_count,
            },
        )
        self._trace_workflow_span_id = None

        # Report chronicle BEFORE stopping the transport (CLI must be alive)
        await self._report_chronicle()
        await self._write_workspace_archive()

        # Stop resident relay and room mesh bridge before mesh adapter
        if self._observation_relay is not None:
            await self._observation_relay.stop()
            self._observation_relay = None

        if self._collaboration_mesh_bridge is not None:
            await self._collaboration_mesh_bridge.stop()
            self._collaboration_mesh_bridge = None

        # Stop mesh adapter before transport (deregister from discovery)
        if self._mesh_adapter is not None:
            await self._mesh_adapter.stop()
            self._mesh_adapter = None

        # Close all message channels (browser WebSockets, Telegram, etc.)
        await self._channels.close_all()

        # Stop transport
        if self._transport:
            await self._transport.stop()

        # The loopback secret dies with this broker start.
        self._revoke_session_runtime()

        await self._finish_trace_span(
            self._trace_session_span_id,
            status="completed",
            attributes={
                "duration_seconds": self._artifacts.duration_seconds,
                "turn_count": self._artifacts.turn_count,
                "files_changed": len(self._artifacts.files_changed),
            },
        )
        self._trace_session_span_id = None

        # Close HTTP client
        if self._http_client:
            await self._http_client.aclose()
            self._http_client = None
