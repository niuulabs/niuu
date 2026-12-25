"""Shared CLI transport contract for agent executors."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

EventCallback = Callable[[dict], Awaitable[None]]


@dataclass(frozen=True)
class TransportCapabilities:
    """Declares what a CLI transport supports."""

    send_message: bool = True
    cli_websocket: bool = False
    session_resume: bool = False
    interrupt: bool = False
    steer: bool = False
    steering_mode: str = "none"
    set_model: bool = False
    set_thinking_tokens: bool = False
    set_effort: bool = False
    runtime_options: bool = False
    set_permission_mode: bool = False
    rewind_files: bool = False
    mcp_set_servers: bool = False
    permission_requests: bool = False
    slash_commands: bool = False
    skills: bool = False
    terminal_output: bool = False
    terminal_input: bool = False
    terminal_keys: bool = False
    terminal_resize: bool = False
    terminal_panes: bool = False
    #: The CLI says it is ready (``system/init``) on its own, before any message.
    #: False for a CLI that announces itself only once it reads its first turn
    #: (``claude -p --input-format stream-json``): the broker then reports the
    #: session idle as soon as it is ready to take that turn.
    announces_ready: bool = True
    #: ``send_message`` returns when the turn is over, not when the input is accepted (the
    #: SDK and ``claude -p`` transports run the whole turn under their send lock). The broker
    #: then puts no delivery attempt timeout on the send: the turn takes as long as it takes,
    #: and what bounds it is the transport's own turn timeout, which fails loudly.
    send_runs_turn: bool = False
    # Native-control cards (a terminal permission menu or question bridged to clients)
    # that can be listed with their menu state and dismissed by an operator.
    native_controls: bool = False
    #: ``reconnect_mcp_servers`` asks the engine to reconnect named MCP servers in place.
    mcp_reconnect: bool = False
    # A message that arrives during a turn waits in the transport and runs as its
    # own turn after the current one ends; a send is acknowledged when the
    # transport accepts it, not when its turn ends (LEX-3002).
    queued_turns: bool = False


#: What an engine says about one MCP server after a reconnect: ``connected``, ``failed``,
#: ``needs_auth``, ``disabled``, ``not_found``, ``pending`` (the engine is still dialling) or
#: ``queued`` (the engine reconnects it when the session's next turn starts).
MCP_SERVER_STATES = (
    "connected",
    "failed",
    "needs_auth",
    "disabled",
    "not_found",
    "pending",
    "queued",
)


@dataclass(frozen=True)
class McpServerOutcome:
    """One MCP server's state as the engine reported it: a status word and a short reason."""

    name: str
    status: str
    reason: str = ""

    def __post_init__(self) -> None:
        if self.status not in MCP_SERVER_STATES:
            raise ValueError(f"unknown MCP server status {self.status!r}")


class CLITransport(ABC):
    """Abstract transport for communicating with coding CLIs."""

    def __init__(self) -> None:
        self._event_callback: EventCallback | None = None

    def on_event(self, callback: EventCallback | None) -> None:
        """Register a callback for CLI events."""
        self._event_callback = callback

    @property
    def event_callback(self) -> EventCallback | None:
        """Return the currently registered event callback."""
        return self._event_callback

    async def _emit(self, data: dict) -> None:
        """Fire the event callback if registered."""
        if self._event_callback is None:
            return
        await self._event_callback(data)

    @abstractmethod
    async def start(self) -> None:
        """Initialize the transport."""

    @abstractmethod
    async def stop(self) -> None:
        """Shut down the transport and clean up."""

    @abstractmethod
    async def send_message(
        self, content: str, *, msg_id: str | None = None, request_id: str | None = None
    ) -> None:
        """Send a user message to the CLI.

        ``msg_id``/``request_id`` (when supplied by the broker) let a transport correlate the
        eventual "the agent consumed this message" signal back to the originating steer, so the
        client can flip that message from pending → active. Keyword-only with defaults: transports
        that don't emit such a signal simply ignore them, and existing ``send_message(content)``
        call sites keep working unchanged.
        """

    async def interrupt(self) -> None:
        """Cancel the in-flight turn, if any. Default no-op."""
        return None

    async def send_control_response(self, request_id: str, response: dict) -> None:
        """Respond to a CLI-initiated control request."""

    async def send_control(self, subtype: str, **kwargs: object) -> None:
        """Send a server-initiated control message."""

    async def discover_slash_commands(self, *, refresh: bool = False) -> list[dict]:
        """Return slash commands available in this transport, if discoverable."""
        return []

    async def get_effort(self) -> dict:
        """Return effective effort, supported levels and when a change takes effect."""
        return {"current": "", "levels": [], "mutable": False}

    async def get_runtime_options(self, *, refresh: bool = False) -> dict:
        """Read native model/effort/tier choices and acknowledged next-turn settings.

        Adapters advertising runtime_options also implement the
        set_runtime_options control with an opaque options dictionary. Unsupported
        transports must not advertise an empty catalog as a successful discovery.
        """
        raise NotImplementedError("This transport does not expose runtime options")

    def list_native_controls(self) -> dict:
        """Open native-control cards. Adapters advertising native_controls implement it."""
        raise NotImplementedError("This transport has no native-control cards")

    async def dismiss_native_control(self, request_id: str, *, dismissed_by: str) -> dict:
        """Close one open card without answering it (operator escape hatch)."""
        raise NotImplementedError("This transport has no native-control cards")

    async def reconnect_mcp_servers(self, names: list[str]) -> list[McpServerOutcome]:
        """Reconnect the MCP servers called *names* in place, keeping the conversation.

        Adapters advertising ``mcp_reconnect`` implement it and answer one outcome per name,
        in order. Every other transport refuses: nothing is skipped silently.
        """
        raise NotImplementedError("This engine cannot reconnect MCP servers in place")

    @property
    @abstractmethod
    def session_id(self) -> str | None:
        """The CLI session ID, if the transport supports resume."""

    @property
    @abstractmethod
    def last_result(self) -> dict | None:
        """The most recent result event."""

    @property
    @abstractmethod
    def is_alive(self) -> bool:
        """Whether the transport is connected and operational."""

    @property
    def is_turn_active(self) -> bool:
        """Whether the transport is currently executing a turn."""
        return False

    @property
    def capabilities(self) -> TransportCapabilities:
        """Declare what this transport supports."""
        return TransportCapabilities()
