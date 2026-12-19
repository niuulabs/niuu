"""Reconnecting a session's MCP servers in place, without restarting it.

Claude Code in a terminal is asked with ``/mcp reconnect <server>`` (never the ``/mcp``
menu) and its answer under the command is read; the SDK uses Claude Code's own
``mcp_reconnect``; Codex reloads its servers for the next turn. Every server asked for gets
one row, and a server whose token is refused is reported without asking the engine.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from niuu.ports.cli import CLITransport, McpServerOutcome, TransportCapabilities
from skuld import broker_api
from skuld.mcp_reconnect import McpReconnectError, McpReconnector, credential_problem
from skuld.transports.claude_mcp_answers import answers_in, last_outcome, status_outcome
from skuld.transports.codex_ws import CodexWebSocketTransport
from skuld.transports.sdk import SDKTransport
from skuld.transports.tmux_interactive import TmuxInteractiveTransport

# ---------------------------------------------------------------------------------------------
# Claude Code's answers on screen (as 2.1.325 prints them)


@pytest.mark.parametrize(
    ("line", "status", "reason"),
    [
        ("  ⎿  Successfully reconnected to linear", "connected", ""),
        ('  ⎿  Reconnected "linear".', "connected", ""),
        ("  ⎿  Failed to reconnect to linear", "failed", "Claude Code could not connect to it"),
        ("  ⎿  Failed to reconnect to linear: HTTP 401", "failed", "HTTP 401"),
        (
            '  ⎿  Couldn\'t reconnect "linear" (needs authentication). Authenticate with `/mcp`',
            "needs_auth",
            "the server asked to sign in again",
        ),
        ('  ⎿  Couldn\'t reconnect "linear" (not connected).', "failed", "not connected"),
        ('  ⎿  MCP server "linear" not found', "not_found", "no MCP server by that name"),
        ('  ⎿  "linear" is disabled. Run `/mcp enable linear`', "disabled", "switched off"),
        ('  ⎿  "linear" is already reconnecting — retries', "pending", "already reconnecting"),
        ('  ⎿  "linear" is pending approval.', "failed", "approval"),
        (
            "  ⎿  MCP controls aren't available right now — the terminal is still starting up",
            "failed",
            "not ready",
        ),
    ],
)
def test_each_answer_is_one_status_word_and_a_short_reason(line, status, reason) -> None:
    outcome = last_outcome("linear", f"❯ /mcp reconnect linear\n{line}\n")
    assert outcome is not None
    assert outcome.status == status
    assert reason in outcome.reason


def test_an_answer_about_another_server_or_an_older_one_is_not_taken() -> None:
    # "forge" is not "forge-mcp".
    screen = "❯ /mcp reconnect forge\n  ⎿  Successfully reconnected to forge-mcp\n"
    assert answers_in("forge", screen) == []
    assert last_outcome("forge", screen) is None
    # An answer above the last command belongs to an earlier reconnect.
    older = "❯ /mcp reconnect linear\n  ⎿  Failed to reconnect to linear\n❯ /mcp reconnect linear\n"
    assert last_outcome("linear", older) is None
    # No command on screen: nothing to read.
    assert last_outcome("linear", "  ⎿  Successfully reconnected to linear\n") is None


def test_the_sdk_status_answer_becomes_outcomes() -> None:
    status = {
        "mcpServers": [
            {"name": "a", "status": "connected"},
            {"name": "b", "status": "failed", "error": "connection refused"},
            {"name": "c", "status": "needs-auth"},
            {"name": "d", "status": "failed"},
            {"name": "e", "status": "weird"},
        ]
    }
    assert status_outcome("a", status, None) == McpServerOutcome("a", "connected")
    assert status_outcome("b", status, None).reason == "connection refused"
    assert status_outcome("c", status, None).status == "needs_auth"
    assert status_outcome("d", status, "boom").reason == "boom"
    assert status_outcome("e", status, None).reason == "Claude Code reports it weird"
    assert status_outcome("z", status, None).status == "not_found"
    assert status_outcome("z", None, None).status == "not_found"


def test_an_unknown_status_word_is_refused() -> None:
    with pytest.raises(ValueError, match="unknown MCP server status"):
        McpServerOutcome("x", "fine")


# ---------------------------------------------------------------------------------------------
# The credential check before the engine is asked


def _oauth_file(tmp_path, *, expires: datetime | None) -> str:
    path = tmp_path / "token"
    document = {"access_token": "tok"}
    if expires is not None:
        document["expires_at"] = expires.isoformat()
    path.write_text(json.dumps(document))
    return str(path)


def test_a_credential_that_can_be_sent_is_no_problem(tmp_path, monkeypatch) -> None:
    later = datetime.now(UTC) + timedelta(hours=1)
    oauth = {"credential_file": _oauth_file(tmp_path, expires=later), "credential_format": "oauth"}
    assert credential_problem(oauth) is None
    assert credential_problem({"url": "https://x"}) is None
    monkeypatch.setenv("MCP_TOKEN_X", "tok")
    assert credential_problem({"credential_env": "MCP_TOKEN_X"}) is None


def test_a_credential_that_cannot_be_sent_says_why(tmp_path, monkeypatch) -> None:
    earlier = datetime.now(UTC) - timedelta(minutes=1)
    expired = {
        "credential_file": _oauth_file(tmp_path, expires=earlier),
        "credential_format": "oauth",
    }
    assert credential_problem(expired) == "credential expired"
    assert credential_problem({"credential_file": str(tmp_path / "none")}) == (
        "credential not delivered to the session"
    )
    empty = tmp_path / "empty"
    empty.write_text("")
    assert credential_problem({"credential_file": str(empty)}) == "credential missing or malformed"
    broken = tmp_path / "broken"
    broken.write_text("{}")
    assert credential_problem({"credential_file": str(broken), "credential_format": "oauth"}) == (
        "credential missing or malformed"
    )
    monkeypatch.delenv("MCP_TOKEN_Y", raising=False)
    assert credential_problem({"credential_env": "MCP_TOKEN_Y"}) == (
        "credential not delivered to the session"
    )


# ---------------------------------------------------------------------------------------------
# The broker's reconnect


class _Engine(CLITransport):
    def __init__(self, outcomes=None, *, can=True, error: Exception | None = None) -> None:
        super().__init__()
        self.asked: list[list[str]] = []
        self._outcomes = outcomes
        self._can = can
        self._error = error

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def send_message(self, content, **kwargs) -> None: ...

    async def interrupt(self) -> None: ...

    @property
    def session_id(self):
        return None

    @property
    def last_result(self):
        return None

    @property
    def is_alive(self) -> bool:
        return True

    @property
    def capabilities(self) -> TransportCapabilities:
        return TransportCapabilities(mcp_reconnect=self._can)

    async def reconnect_mcp_servers(self, names):
        self.asked.append(list(names))
        if self._error is not None:
            raise self._error
        if self._outcomes is not None:
            return self._outcomes
        return [McpServerOutcome(name, "connected") for name in names]


SERVERS = [{"name": "linear", "url": "https://l"}, {"name": "github", "url": "https://g"}]


async def test_every_server_is_reconnected_and_remembered() -> None:
    reconnector = McpReconnector()
    assert reconnector.status(SERVERS) == [
        {"name": "linear", "status": "unknown", "reason": "not checked yet"},
        {"name": "github", "status": "unknown", "reason": "not checked yet"},
    ]
    engine = _Engine()
    rows = await reconnector.reconnect(engine, SERVERS, None)
    assert engine.asked == [["linear", "github"]]
    assert [(r["name"], r["status"], r["source"]) for r in rows] == [
        ("linear", "connected", "reconnect"),
        ("github", "connected", "reconnect"),
    ]
    assert all(r["checked_at"] for r in rows)
    assert reconnector.status(SERVERS) == rows


async def test_a_refused_token_and_an_unknown_name_are_answered_without_the_engine(
    tmp_path,
) -> None:
    expired = {
        "name": "github",
        "url": "https://g",
        "credential_file": _oauth_file(tmp_path, expires=datetime.now(UTC) - timedelta(1)),
        "credential_format": "oauth",
    }
    engine = _Engine()
    reconnector = McpReconnector()
    rows = await reconnector.reconnect(
        engine, [SERVERS[0], expired], ["nope", "github", "linear", "linear"]
    )
    assert engine.asked == [["linear"]]
    assert [(r["name"], r["status"], r["reason"], r["source"]) for r in rows] == [
        ("nope", "not_found", "this session has no MCP server by that name", "request"),
        ("github", "failed", "credential expired", "token_check"),
        ("linear", "connected", "", "reconnect"),
    ]
    # Only the session's own servers are remembered.
    assert [row["name"] for row in reconnector.status([SERVERS[0], expired])] == [
        "linear",
        "github",
    ]


async def test_all_refused_means_the_engine_is_not_asked(tmp_path) -> None:
    engine = _Engine()
    server = {"name": "x", "credential_file": str(tmp_path / "missing")}
    rows = await McpReconnector().reconnect(engine, [server], None)
    assert engine.asked == []
    assert rows[0]["status"] == "failed"


@pytest.mark.parametrize(
    ("transport", "servers", "names", "status"),
    [
        (None, SERVERS, None, 503),
        (_Engine(can=False), SERVERS, None, 501),
        (_Engine(), [], None, 400),
        (_Engine(error=ValueError("Claude is working.")), SERVERS, None, 409),
        (_Engine(error=NotImplementedError("no")), SERVERS, None, 501),
    ],
)
async def test_a_reconnect_that_cannot_run_says_why(transport, servers, names, status) -> None:
    with pytest.raises(McpReconnectError) as raised:
        await McpReconnector().reconnect(transport, servers, names)
    assert raised.value.status == status


async def test_an_engine_that_answers_for_other_servers_is_an_error() -> None:
    engine = _Engine([McpServerOutcome("other", "connected")])
    with pytest.raises(RuntimeError, match="answered for"):
        await McpReconnector().reconnect(engine, SERVERS, ["linear"])


async def test_the_base_transport_refuses() -> None:
    engine = _Engine()
    with pytest.raises(NotImplementedError):
        await CLITransport.reconnect_mcp_servers(engine, ["x"])


# ---------------------------------------------------------------------------------------------
# The broker's routes


@pytest.fixture
def broker_client(monkeypatch):
    engine = _Engine()
    fake = SimpleNamespace(
        _transport=engine,
        _effective_mcp_servers=lambda: list(SERVERS),
        _settings=SimpleNamespace(ws_auth=SimpleNamespace(room_role_source="deployment")),
    )
    monkeypatch.setattr(broker_api, "_broker_getter", lambda: fake)
    monkeypatch.setattr(broker_api, "mcp_reconnector", McpReconnector())
    return TestClient(broker_api.app), engine


def test_the_broker_routes_reconnect_and_report(broker_client) -> None:
    client, engine = broker_client
    before = client.get("/api/mcp/status").json()["servers"]
    assert {row["status"] for row in before} == {"unknown"}
    answer = client.post("/api/mcp/reconnect", json={"servers": ["github"]})
    assert answer.status_code == 200, answer.text
    assert [(r["name"], r["status"]) for r in answer.json()["servers"]] == [("github", "connected")]
    after = {r["name"]: r["status"] for r in client.get("/api/mcp/status").json()["servers"]}
    assert after == {"linear": "unknown", "github": "connected"}


def test_the_broker_routes_pass_a_refusal_on(broker_client, monkeypatch) -> None:
    client, engine = broker_client
    engine._error = ValueError("Claude is working. Reconnect MCP servers after this turn finishes.")
    busy = client.post("/api/mcp/reconnect", json={})
    assert busy.status_code == 409
    assert "after this turn" in busy.json()["detail"]
    engine._error = None
    engine._outcomes = [McpServerOutcome("stranger", "connected")]
    wrong = client.post("/api/mcp/reconnect", json={"servers": ["linear"]})
    assert wrong.status_code == 502


# ---------------------------------------------------------------------------------------------
# Claude Code in tmux


@pytest.fixture
def tmux(tmp_path, monkeypatch):
    transport = TmuxInteractiveTransport(str(tmp_path), mcp_reconnect_timeout_s=0.3)
    transport._pane_poll_interval_s = 0.01
    monkeypatch.setattr(TmuxInteractiveTransport, "is_alive", property(lambda self: True))
    transport._wait_for_repl_ready = AsyncMock(return_value=True)
    screen = {"text": "❯ /mcp reconnect linear\n  ⎿  Successfully reconnected to linear\n"}
    sent: list[str] = []
    answers = {
        "linear": "Failed to reconnect to linear",
        "github": "Successfully reconnected to github",
    }

    async def capture(pane_id=None):
        return screen["text"]

    async def send(command, *, arguments="", pane_id=None):
        sent.append(f"/{command} {arguments}")
        name = arguments.split()[-1]
        screen["text"] += f"❯ /mcp {arguments}\n"
        if name in answers:
            screen["text"] += f"  ⎿  {answers[name]}\n"

    transport._capture_pane_text = capture
    transport._send_slash_command = send
    return transport, sent


async def test_tmux_types_the_inline_command_per_server_and_reads_each_answer(tmux) -> None:
    transport, sent = tmux
    assert transport.capabilities.mcp_reconnect
    outcomes = await transport.reconnect_mcp_servers(["linear", "github"])
    assert sent == ["/mcp reconnect linear", "/mcp reconnect github"]
    # The earlier "Successfully reconnected to linear" on screen is not this answer.
    assert outcomes == [
        McpServerOutcome("linear", "failed", "Claude Code could not connect to it"),
        McpServerOutcome("github", "connected"),
    ]


async def test_tmux_reports_a_server_with_no_answer_as_failed(tmux) -> None:
    transport, sent = tmux
    outcomes = await transport.reconnect_mcp_servers(["silent"])
    assert outcomes == [McpServerOutcome("silent", "failed", "no answer within 0.3s")]


async def test_tmux_refuses_during_a_turn(tmux) -> None:
    transport, sent = tmux
    transport._turn_active = True
    with pytest.raises(ValueError, match="after this turn"):
        await transport.reconnect_mcp_servers(["linear"])
    assert sent == []


async def test_tmux_refuses_when_claude_is_not_running(tmp_path) -> None:
    transport = TmuxInteractiveTransport(str(tmp_path))
    with pytest.raises(RuntimeError, match="not running"):
        await transport.reconnect_mcp_servers(["linear"])


# ---------------------------------------------------------------------------------------------
# The Claude SDK and Codex


async def test_the_sdk_uses_claude_codes_own_reconnect_then_its_status() -> None:
    transport = SDKTransport.__new__(SDKTransport)
    assert SDKTransport.capabilities.fget(transport).mcp_reconnect

    async def reconnect(name):
        if name == "github":
            raise RuntimeError("Server status: failed")

    transport._client = SimpleNamespace(
        reconnect_mcp_server=AsyncMock(side_effect=reconnect),
        get_mcp_status=AsyncMock(
            return_value={
                "mcpServers": [
                    {"name": "linear", "status": "connected"},
                    {"name": "github", "status": "failed"},
                ]
            }
        ),
    )
    outcomes = await transport.reconnect_mcp_servers(["linear", "github"])
    assert outcomes == [
        McpServerOutcome("linear", "connected"),
        McpServerOutcome("github", "failed", "Server status: failed"),
    ]
    transport._client = None
    with pytest.raises(RuntimeError, match="not running"):
        await transport.reconnect_mcp_servers(["linear"])


async def test_codex_reloads_its_servers_for_the_next_turn() -> None:
    transport = CodexWebSocketTransport.__new__(CodexWebSocketTransport)
    assert CodexWebSocketTransport.capabilities.fget(transport).mcp_reconnect
    transport._ws = object()
    transport._send_rpc = AsyncMock(return_value={})
    outcomes = await transport.reconnect_mcp_servers(["linear"])
    transport._send_rpc.assert_awaited_once_with("config/mcpServer/reload", {})
    assert outcomes == [
        McpServerOutcome("linear", "queued", "Codex reconnects it when the next turn starts")
    ]
    transport._ws = None
    with pytest.raises(RuntimeError, match="not running"):
        await transport.reconnect_mcp_servers(["linear"])
