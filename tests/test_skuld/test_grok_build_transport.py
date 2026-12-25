"""Tests for GrokBuildSDKTransport — Forge sessions on the Grok Build SDK (cursor-sdk).

The SDK client, agent and run are fakes injected through the transport's
``launch_bridge`` / ``cursor`` seams; stream messages are the SDK's real dataclasses.
No bridge process and no network.
"""

import asyncio
import os
from types import SimpleNamespace
from typing import Any

import pytest
from cursor_sdk import (
    FeatureUnavailableError,
    NotFoundError,
    SDKAssistantMessage,
    SDKModel,
    SDKRequestMessage,
    SDKStatusMessage,
    SDKSummaryMessage,
    SDKSystemMessage,
    SDKTaskMessage,
    SDKThinkingMessage,
    SDKToolUseMessage,
    SDKUsageMessage,
    SDKUser,
    SDKUserMessageEvent,
    SteerQueued,
    TokenUsage,
    UnsupportedRunOperationError,
)
from cursor_sdk.types import (
    ModelParameterDefinition,
    ModelParameterDefinitionValue,
    RunResult,
    SDKAssistantMessageContent,
    SDKUserMessageContent,
    TextBlock,
    ToolUseBlock,
)

from niuu.domain.transcript_reducer import TOOL_ENDED_AT, TOOL_STARTED_AT
from skuld.transports import grok_build as grok_build_module
from skuld.transports.grok_build import (
    GROK_BUILD_MODEL_PREFIX,
    GrokBuildSDKTransport,
    GrokBuildTurnTimeoutError,
    bare_model_id,
    catalogue_entries,
    map_grok_build_tool,
)

AGENT = "agent-1"
RUN = "run-1"
KEY = "crsr_secret_key"


def _effort_param(*values: str) -> ModelParameterDefinition:
    return ModelParameterDefinition(
        id="reasoning_effort",
        display_name="Reasoning",
        values=tuple(ModelParameterDefinitionValue(value=v) for v in values),
    )


CATALOGUE = [
    SDKModel(
        id="gemini-4-neon",
        display_name="Gemini 4 Neon",
        parameters=(
            _effort_param("low", "medium", "high"),
            ModelParameterDefinition(
                id="fast",
                values=(
                    ModelParameterDefinitionValue(value="false"),
                    ModelParameterDefinitionValue(value="true"),
                ),
            ),
        ),
    ),
    SDKModel(id="composer-2.5", display_name="Composer 2.5"),
    SDKModel(id="claude-opus-5-5", display_name="", parameters=(_effort_param("low", "max"),)),
]


def _text(text: str) -> SDKAssistantMessage:
    return SDKAssistantMessage(
        type="assistant",
        agent_id=AGENT,
        run_id=RUN,
        message=SDKAssistantMessageContent(content=(TextBlock(type="text", text=text),)),
    )


def _tool(call_id: str, name: str, status: str, args: Any = None, result: Any = None):
    return SDKToolUseMessage(
        type="tool_call",
        agent_id=AGENT,
        run_id=RUN,
        call_id=call_id,
        name=name,
        status=status,
        args=args,
        result=result,
    )


def _usage(**overrides: int) -> TokenUsage:
    values = {
        "input_tokens": 1000,
        "output_tokens": 200,
        "cache_read_tokens": 600,
        "cache_write_tokens": 100,
        "total_tokens": 1200,
        "reasoning_tokens": 50,
    }
    values.update(overrides)
    return TokenUsage(**values)


class FakeRun:
    def __init__(
        self,
        messages: list[Any] | None = None,
        *,
        status: str = "finished",
        usage: TokenUsage | None = None,
        result: str = "done",
        block: bool = False,
        steer_outcome: Any = "complete_delivered",
        error_message: str | None = None,
    ) -> None:
        self.id = RUN
        self.agent_id = AGENT
        self.status = "running"
        self._final_status = status
        self._messages = list(messages or [])
        self._usage = usage
        self._result = result
        self._release = asyncio.Event()
        if not block:
            self._release.set()
        self.steer_outcome = steer_outcome
        self.steered: list[str] = []
        self.cancelled = 0
        self.error_message = error_message

    @property
    def usage(self) -> TokenUsage | None:
        return self._usage

    async def messages(self):
        for message in self._messages:
            yield message
        await self._release.wait()

    async def wait(self) -> RunResult:
        if self.status == "running":
            self.status = self._final_status
        return RunResult(
            id=self.id,
            agent_id=self.agent_id,
            status=self.status,
            result=self._result,
            duration_ms=1234,
            usage=self._usage,
            error_message=self.error_message,
        )

    async def cancel(self) -> None:
        self.cancelled += 1
        self.status = "cancelled"
        self._release.set()

    async def steer(self, text: str):
        self.steered.append(text)
        if isinstance(self.steer_outcome, BaseException):
            raise self.steer_outcome
        return self.steer_outcome


class FakeAgent:
    def __init__(self, agent_id: str, runs: list[FakeRun]) -> None:
        self.agent_id = agent_id
        self.runs = runs
        self.sent: list[tuple[str, Any]] = []
        self.closed = 0

    async def send(self, text: str, options: Any) -> FakeRun:
        self.sent.append((text, options))
        return self.runs.pop(0)

    async def close(self) -> None:
        self.closed += 1


class FakeAgents:
    def __init__(self, runs: list[FakeRun], existing: set[str]) -> None:
        self.runs = runs
        self.existing = existing
        self.created: list[Any] = []
        self.resumed: list[tuple[str, Any]] = []
        self.agent: FakeAgent | None = None

    async def get(self, agent_id: str, *, cwd: str, api_key: str):
        assert api_key == KEY
        if agent_id not in self.existing:
            raise NotFoundError(f"no agent {agent_id}")
        return SimpleNamespace(agent_id=agent_id)

    async def create(self, options: Any) -> FakeAgent:
        self.created.append(options)
        self.agent = FakeAgent(options.agent_id or AGENT, self.runs)
        return self.agent

    async def resume(self, agent_id: str, options: Any) -> FakeAgent:
        self.resumed.append((agent_id, options))
        self.agent = FakeAgent(agent_id, self.runs)
        return self.agent


class FakeClient:
    def __init__(self, agents: FakeAgents) -> None:
        self.agents = agents
        self.closed = 0

    async def aclose(self) -> None:
        self.closed += 1


class FakeSDK:
    """The bridge launcher and the AsyncCursor namespace, recording every call."""

    def __init__(self, runs: list[FakeRun] | None = None, existing: set[str] | None = None) -> None:
        self.agents = FakeAgents(runs if runs is not None else [], existing or set())
        self.client = FakeClient(self.agents)
        self.launches: list[tuple[Any, dict]] = []
        self.models = SimpleNamespace(list=self._list_models)
        self.catalogue = list(CATALOGUE)

    async def launch_bridge(self, command: Any, **kwargs: Any) -> FakeClient:
        self.launches.append((command, kwargs))
        return self.client

    async def me(self, *, client: Any, api_key: str) -> SDKUser:
        assert api_key == KEY
        return SDKUser(api_key_name="forge-test", created_at="2026-11-01")

    async def _list_models(self, *, client: Any, api_key: str) -> list[SDKModel]:
        assert client is self.client
        return self.catalogue


def _config(tmp_path, **overrides: Any) -> dict[str, Any]:
    config = {
        "api_key": KEY,
        "api_key_file": "",
        "bridge_command": "/opt/bridge",
        "state_root": str(tmp_path / "state"),
        "turn_timeout_s": 5.0,
        "bridge_start_timeout_s": 7.0,
    }
    config.update(overrides)
    return config


def _transport(tmp_path, sdk: FakeSDK, **kwargs: Any) -> tuple[GrokBuildSDKTransport, list]:
    config = kwargs.pop("grok_build", None) or _config(tmp_path)
    kwargs.setdefault("model", "grok-build/gemini-4-neon")
    transport = GrokBuildSDKTransport(
        str(tmp_path),
        grok_build=config,
        launch_bridge=sdk.launch_bridge,
        cursor=sdk,
        unrelated_kwarg="swallowed",
        **kwargs,
    )
    events: list[dict] = []

    async def collect(event: dict) -> None:
        events.append(event)

    transport.on_event(collect)
    return transport, events


async def _finish_turn(transport: GrokBuildSDKTransport) -> None:
    assert transport._turn_task is not None
    await transport._turn_task


def _results(events: list[dict]) -> list[dict]:
    return [e for e in events if e["type"] == "result"]


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_bare_model_id_strips_only_the_namespace():
    assert bare_model_id("grok-build/gemini-4-neon") == "gemini-4-neon"
    assert bare_model_id("claude-opus-5-5") == "claude-opus-5-5"
    assert bare_model_id(" grok-build/x ") == "x"


def test_tool_names_map_to_the_claude_spelling():
    assert map_grok_build_tool("shell") == "Bash"
    assert map_grok_build_tool("StrReplace") == "Edit"
    assert map_grok_build_tool("webSearch") == "WebSearch"
    assert map_grok_build_tool("mcp__forge__notify") == "mcp__forge__notify"
    assert map_grok_build_tool("") == "tool"


def test_catalogue_entries():
    entries = catalogue_entries(CATALOGUE)
    assert entries[0] == {
        "id": "grok-build/gemini-4-neon",
        "name": "Gemini 4 Neon",
        "parameters": {"reasoning_effort": ["low", "medium", "high"], "fast": ["false", "true"]},
        "efforts": ["low", "medium", "high"],
    }
    assert entries[1] == {"id": "grok-build/composer-2.5", "name": "Composer 2.5", "parameters": {}}
    # No display name: the id stands in.
    assert entries[2]["name"] == "claude-opus-5-5"
    assert entries[2]["efforts"] == ["low", "max"]
    assert all(entry["id"].startswith(GROK_BUILD_MODEL_PREFIX) for entry in entries)


# ---------------------------------------------------------------------------
# Start
# ---------------------------------------------------------------------------


async def test_missing_api_key_is_fatal(tmp_path):
    sdk = FakeSDK()
    transport, _ = _transport(tmp_path, sdk, grok_build=_config(tmp_path, api_key=""))
    with pytest.raises(RuntimeError, match="add a Grok Build API key credential"):
        await transport.start()
    assert sdk.launches == []
    assert transport.is_alive is False


async def test_model_not_in_catalogue_is_fatal_and_lists_the_account(tmp_path):
    sdk = FakeSDK()
    transport, _ = _transport(tmp_path, sdk, model="grok-build/gpt-9")
    with pytest.raises(RuntimeError) as info:
        await transport.start()
    message = str(info.value)
    assert "'gpt-9'" in message
    assert "claude-opus-5-5, composer-2.5, gemini-4-neon" in message
    # The failed start tore the bridge down and can be retried.
    assert sdk.client.closed == 1
    assert transport.is_alive is False
    assert transport._starting is False


async def test_start_launches_bridge_and_creates_agent(tmp_path, monkeypatch):
    monkeypatch.setenv("CURSOR_API_KEY", "leaked-from-env")
    sdk = FakeSDK()
    transport, _ = _transport(
        tmp_path,
        sdk,
        session_id=None,
        mcp_servers=[
            {"name": "forge", "type": "stdio", "command": "forge-mcp", "args": ["--x"]},
            {"name": "docs", "url": "https://docs/mcp", "headers": {"X-Key": "v"}},
            {"name": "events", "type": "sse", "url": "https://events/sse"},
        ],
    )
    await transport.start()

    command, kwargs = sdk.launches[0]
    assert command[-1] == "/opt/bridge"
    # The SDK key variable never reaches the bridge's (and so the shell tools') env.
    assert command[0].endswith("env")
    assert "CURSOR_API_KEY" in command
    assert "leaked-from-env" not in command
    assert kwargs == {
        "workspace": str(tmp_path),
        "state_root": str(tmp_path / "state"),
        "timeout": 7.0,
        "allow_api_key_env_fallback": False,
    }
    assert (tmp_path / "state").is_dir()

    options = sdk.agents.created[0]
    assert options.api_key == KEY
    assert options.agent_id is None
    assert options.model.id == "gemini-4-neon"
    assert options.local.cwd == str(tmp_path)
    assert list(options.local.setting_sources) == ["project"]
    assert options.mcp_servers["forge"].command == "forge-mcp"
    assert options.mcp_servers["docs"].headers == {"X-Key": "v"}
    assert options.mcp_servers["events"].type == "sse"

    assert transport.session_id == AGENT
    assert transport.model == "grok-build/gemini-4-neon"
    assert transport.available_models == ["gemini-4-neon", "composer-2.5", "claude-opus-5-5"]
    assert [m.id for m in transport.sdk_models] == transport.available_models
    assert transport.is_alive is True
    caps = transport.capabilities
    assert caps.steer and caps.steering_mode == "live"
    assert caps.set_effort and caps.set_model and caps.interrupt and caps.session_resume


async def test_start_is_once(tmp_path):
    sdk = FakeSDK()
    transport, _ = _transport(tmp_path, sdk)
    await asyncio.gather(transport.start(), transport.start())
    await transport.start()
    assert len(sdk.launches) == 1


async def test_bridge_without_env_to_scrub_runs_directly(tmp_path, monkeypatch):
    sdk = FakeSDK()
    transport, _ = _transport(
        tmp_path, sdk, grok_build=_config(tmp_path, bridge_command="", state_root="")
    )
    monkeypatch.setattr(grok_build_module, "resolve_bridge_path", lambda: "/bundled/bridge")
    monkeypatch.setattr(grok_build_module, "session_process_env", lambda: dict(os.environ))
    monkeypatch.delenv("CURSOR_API_KEY", raising=False)
    await transport.start()
    command, kwargs = sdk.launches[0]
    assert command == ["/bundled/bridge"]
    assert kwargs["state_root"] == str(tmp_path / ".grok-build")


async def test_bridge_scrub_needs_env_binary(tmp_path, monkeypatch):
    sdk = FakeSDK()
    transport, _ = _transport(tmp_path, sdk)
    monkeypatch.setenv("CURSOR_API_KEY", "x")
    monkeypatch.setattr(grok_build_module.shutil, "which", lambda _name: None)
    with pytest.raises(RuntimeError, match="`env` is not on PATH"):
        await transport.start()


async def test_mcp_credential_helper_servers_are_refused(tmp_path):
    sdk = FakeSDK()
    transport, _ = _transport(
        tmp_path,
        sdk,
        mcp_servers=[{"name": "linear", "url": "https://l/mcp", "credential_file": "/t"}],
    )
    with pytest.raises(ValueError, match="credential_file/credential_env"):
        await transport.start()


async def test_mcp_bearer_env_is_resolved_or_fatal(tmp_path, monkeypatch):
    server = {"name": "gh", "url": "https://gh/mcp", "bearer_token_env_var": "GH_TOKEN"}
    monkeypatch.setenv("GH_TOKEN", "tok")
    sdk = FakeSDK()
    transport, _ = _transport(tmp_path, sdk, mcp_servers=[server])
    await transport.start()
    assert sdk.agents.created[0].mcp_servers["gh"].headers == {"Authorization": "Bearer tok"}

    monkeypatch.delenv("GH_TOKEN")
    sdk = FakeSDK()
    transport, _ = _transport(tmp_path, sdk, mcp_servers=[server])
    with pytest.raises(ValueError, match=r"needs \$GH_TOKEN"):
        await transport.start()


# ---------------------------------------------------------------------------
# Resume
# ---------------------------------------------------------------------------


async def test_resume_session_id_resumes_the_existing_agent(tmp_path):
    sdk = FakeSDK(runs=[FakeRun([])], existing={"agent-old"})
    transport, _ = _transport(
        tmp_path, sdk, resume_session_id="agent-old", system_prompt="Be terse."
    )
    await transport.start()
    agent_id, options = sdk.agents.resumed[0]
    assert agent_id == "agent-old"
    assert options.model.id == "gemini-4-neon" and options.api_key == KEY
    assert sdk.agents.created == []
    assert transport.session_id == "agent-old"
    # A resumed agent already has the system prompt in its history.
    await transport.send_message("hi")
    assert sdk.agents.agent.sent[0][0] == "hi"


async def test_resume_of_a_missing_agent_is_fatal(tmp_path):
    sdk = FakeSDK()
    transport, _ = _transport(tmp_path, sdk, resume_session_id="agent-gone")
    with pytest.raises(RuntimeError, match="agent-gone.*cannot be resumed"):
        await transport.start()


async def test_forge_session_id_names_a_durable_agent(tmp_path):
    sdk = FakeSDK()
    transport, _ = _transport(tmp_path, sdk, session_id="1234")
    await transport.start()
    assert sdk.agents.created[0].agent_id == "agent-1234"
    assert transport.session_id == "agent-1234"

    sdk = FakeSDK(existing={"agent-1234"})
    transport, _ = _transport(tmp_path, sdk, session_id="agent-1234")
    await transport.start()
    assert sdk.agents.resumed[0][0] == "agent-1234"
    assert sdk.agents.created == []


# ---------------------------------------------------------------------------
# Turns
# ---------------------------------------------------------------------------


async def test_happy_turn_event_sequence_and_usage(tmp_path):
    run = FakeRun(
        [
            SDKRequestMessage(type="request", agent_id=AGENT, run_id=RUN, request_id="req-1"),
            SDKSystemMessage(
                type="system", agent_id=AGENT, run_id=RUN, subtype="init", tools=("read",)
            ),
            SDKUserMessageEvent(
                type="user",
                agent_id=AGENT,
                run_id=RUN,
                message=SDKUserMessageContent(content=(TextBlock(type="text", text="hi"),)),
            ),
            SDKThinkingMessage(type="thinking", agent_id=AGENT, run_id=RUN, text="hmm"),
            SDKThinkingMessage(type="thinking", agent_id=AGENT, run_id=RUN, text=""),
            _text("Hello "),
            _text("world"),
            SDKStatusMessage(type="status", agent_id=AGENT, run_id=RUN, status="RUNNING"),
            SDKTaskMessage(type="task", agent_id=AGENT, run_id=RUN, status="done", text="t"),
            SDKSummaryMessage(type="summary", agent_id=AGENT, run_id=RUN, status="completed"),
            SDKUsageMessage(type="usage", agent_id=AGENT, run_id=RUN, usage=_usage()),
            {"type": "brand-new"},
        ],
        usage=_usage(),
        result="Hello world",
    )
    sdk = FakeSDK(runs=[run])
    transport, events = _transport(tmp_path, sdk, system_prompt="Be terse.")
    await transport.start()
    await transport.send_message("hi")
    assert transport.is_turn_active is True
    await _finish_turn(transport)
    assert transport.is_turn_active is False

    sent_text, options = sdk.agents.agent.sent[0]
    assert sent_text.startswith("<system-instructions>\nBe terse.\n</system-instructions>")
    assert sent_text.endswith("\n\nhi")
    assert options.model.id == "gemini-4-neon"
    assert transport._run_request_id == "req-1"

    kinds = [(e["type"], e.get("subtype") or e.get("delta", {}).get("type")) for e in events]
    assert kinds == [
        ("system", "init"),
        ("content_block_delta", "thinking_delta"),
        ("content_block_delta", "text_delta"),
        ("content_block_delta", "text_delta"),
        ("system", "status"),
        ("system", "task"),
        ("system", "summary"),
        ("result", "success"),
    ]
    assert events[2]["delta"]["text"] == "Hello "
    result = events[-1]
    assert result["is_error"] is False
    assert result["stop_reason"] == "end_turn"
    assert result["duration_ms"] == 1234
    assert result["result"] == "Hello world"
    assert result["session_id"] == AGENT
    assert result["modelUsage"] == {
        "gemini-4-neon": {
            "inputTokens": 300,
            "outputTokens": 200,
            "cacheReadInputTokens": 600,
            "cacheCreationInputTokens": 100,
            "reasoningOutputTokens": 50,
        }
    }
    assert "costUSD" not in result["modelUsage"]["gemini-4-neon"]
    assert transport.last_result is result

    # The system prompt goes only with the first message.
    sdk.agents.runs.append(FakeRun([]))
    await transport.send_message("again")
    await _finish_turn(transport)
    assert sdk.agents.agent.sent[1][0] == "again"


async def test_tool_call_running_then_completed_pairs(tmp_path):
    run = FakeRun(
        [
            _tool("c1", "shell", "running", args={"command": "l"}),
            _tool("c1", "shell", "running", args={"command": "ls -la"}),
            _tool("c2", "read", "running"),
            _tool("c1", "shell", "completed", result={"stdout": "x"}),
            _text("ok"),
            _tool("c2", "read", "error", result="boom"),
            _tool("c3", "grep", "completed", args={"q": "z"}, result="hit"),
        ],
        usage=_usage(),
    )
    sdk = FakeSDK(runs=[run])
    transport, events = _transport(tmp_path, sdk)
    await transport.start()
    await transport.send_message("go")
    await _finish_turn(transport)

    uses = [e["content"][0] for e in events if e["type"] == "assistant"]
    results = [e["content"][0] for e in events if e["type"] == "user"]
    assert uses[0] == {
        "type": "tool_use",
        "id": "c1",
        "name": "Bash",
        "input": {"command": "ls -la"},
    }
    assert uses[1] == {"type": "tool_use", "id": "c2", "name": "Read", "input": {}}
    assert uses[2] == {"type": "tool_use", "id": "c3", "name": "Grep", "input": {"q": "z"}}
    assert results[0]["tool_use_id"] == "c1"
    assert results[0]["content"] == '{"stdout": "x"}'
    assert results[0][TOOL_STARTED_AT] <= results[0][TOOL_ENDED_AT]
    assert "is_error" not in results[0]
    assert results[1] == {**results[1], "tool_use_id": "c2", "content": "boom", "is_error": True}
    assert results[2]["content"] == "hit"
    # Every tool_use precedes its result.
    order = [
        (e["type"], e["content"][0].get("id") or e["content"][0].get("tool_use_id"))
        for e in events
        if e["type"] in ("assistant", "user")
    ]
    assert order.index(("assistant", "c2")) < order.index(("user", "c2"))
    assert transport._open_tools == {}


async def test_assistant_tool_use_blocks_dedupe_with_tool_calls(tmp_path):
    message = SDKAssistantMessage(
        type="assistant",
        agent_id=AGENT,
        run_id=RUN,
        message=SDKAssistantMessageContent(
            content=(ToolUseBlock(type="tool_use", id="c9", name="edit", input={"p": 1}),)
        ),
    )
    run = FakeRun([message, _tool("c9", "edit", "running"), _tool("c9", "edit", "completed")])
    sdk = FakeSDK(runs=[run])
    transport, events = _transport(tmp_path, sdk)
    await transport.start()
    await transport.send_message("go")
    await _finish_turn(transport)
    uses = [e for e in events if e["type"] == "assistant"]
    assert len(uses) == 1
    assert uses[0]["content"][0] == {
        "type": "tool_use",
        "id": "c9",
        "name": "Edit",
        "input": {"p": 1},
    }
    assert uses[0]["message"]["model"] == "gemini-4-neon"


async def test_failed_run_and_missing_usage(tmp_path):
    run = FakeRun([], status="error", usage=None, error_message="model overloaded")
    sdk = FakeSDK(runs=[run])
    transport, events = _transport(tmp_path, sdk)
    await transport.start()
    await transport.send_message("go")
    await _finish_turn(transport)
    result = _results(events)[0]
    assert result["is_error"] is True
    assert result["stop_reason"] == "error"
    assert result["error"] == "model overloaded"
    assert result["modelUsage"] == {}


async def test_finished_run_without_usage_is_logged(tmp_path, caplog):
    sdk = FakeSDK(runs=[FakeRun([], usage=None)])
    transport, events = _transport(tmp_path, sdk)
    await transport.start()
    await transport.send_message("go")
    await _finish_turn(transport)
    assert _results(events)[0]["modelUsage"] == {}
    assert "finished without token usage" in caplog.text


async def test_usage_contract_break_is_loud_but_the_turn_closes(tmp_path, caplog):
    run = FakeRun([], usage=_usage(input_tokens=10))
    sdk = FakeSDK(runs=[run])
    transport, events = _transport(tmp_path, sdk)
    await transport.start()
    await transport.send_message("go")
    await _finish_turn(transport)
    result = _results(events)[0]
    assert result["modelUsage"] == {}
    assert "input_tokens=10" in result["usage_error"]
    assert "usage contract changed" in caplog.text


async def test_stream_failure_emits_error_result_and_raises(tmp_path):
    class Broken(FakeRun):
        async def messages(self):
            raise RuntimeError("bridge went away")
            yield  # pragma: no cover

    sdk = FakeSDK(runs=[Broken([])])
    transport, events = _transport(tmp_path, sdk)
    await transport.start()
    await transport.send_message("go")
    with pytest.raises(RuntimeError, match="bridge went away"):
        await _finish_turn(transport)
    result = _results(events)[0]
    assert result["is_error"] is True and "bridge went away" in result["error"]


async def test_turn_timeout_cancels_and_raises_loudly(tmp_path, caplog):
    run = FakeRun([_tool("c1", "shell", "running", args={"command": "sleep"})], block=True)
    sdk = FakeSDK(runs=[run])
    transport, events = _transport(tmp_path, sdk, grok_build=_config(tmp_path, turn_timeout_s=0.05))
    await transport.start()
    await transport.send_message("go")
    with pytest.raises(GrokBuildTurnTimeoutError, match="grok_build.turn_timeout_s"):
        await _finish_turn(transport)
    assert run.cancelled == 1
    result = _results(events)[0]
    assert result["stop_reason"] == "timeout"
    assert result["is_error"] is True
    assert "grok_build.turn_timeout_s=0.05s" in result["error"]
    # The open tool call was surfaced before the turn closed.
    assert any(e["type"] == "assistant" for e in events)
    assert "grok_build.turn_timeout_s" in caplog.text
    assert transport.is_turn_active is False


async def test_second_message_waits_for_the_running_turn(tmp_path):
    first = FakeRun([_text("a")], block=True)
    second = FakeRun([_text("b")])
    sdk = FakeSDK(runs=[first, second])
    transport, events = _transport(tmp_path, sdk)
    await transport.start()
    await transport.send_message("one")
    pending = asyncio.create_task(transport.send_message("two"))
    await asyncio.sleep(0.01)
    assert len(sdk.agents.agent.sent) == 1
    first._release.set()
    await pending
    await _finish_turn(transport)
    assert [t for t, _ in sdk.agents.agent.sent] == ["one", "two"]
    assert len(_results(events)) == 2


async def test_send_message_starts_a_stopped_transport(tmp_path):
    sdk = FakeSDK(runs=[FakeRun([])])
    transport, _ = _transport(tmp_path, sdk)
    await transport.send_message("go")
    await _finish_turn(transport)
    assert len(sdk.launches) == 1


async def test_send_while_another_start_is_in_flight_is_refused(tmp_path):
    sdk = FakeSDK()
    transport, _ = _transport(tmp_path, sdk)
    transport._starting = True
    with pytest.raises(RuntimeError, match="still starting"):
        await transport.send_message("go")


# ---------------------------------------------------------------------------
# Controls
# ---------------------------------------------------------------------------


async def test_interrupt_cancels_the_run(tmp_path):
    run = FakeRun([_text("partial")], block=True)
    sdk = FakeSDK(runs=[run])
    transport, events = _transport(tmp_path, sdk)
    await transport.start()
    await transport.interrupt()  # nothing running: no-op
    await transport.send_message("go")
    await asyncio.sleep(0)
    await transport.send_control("interrupt")
    await _finish_turn(transport)
    assert run.cancelled == 1
    result = _results(events)[0]
    assert result["stop_reason"] == "cancelled"
    assert result["is_error"] is False


async def test_steer_delivers_into_the_running_run(tmp_path):
    run = FakeRun([], block=True)
    sdk = FakeSDK(runs=[run])
    transport, _ = _transport(tmp_path, sdk)
    await transport.start()
    await transport.send_message("go")
    await transport.send_control("steer", content="also do X")
    assert run.steered == ["also do X"]
    run.steer_outcome = SteerQueued(run=None)
    await transport.send_control("redirect", content="and Y")
    await transport.send_control("steer", content="")
    assert run.steered == ["also do X", "and Y"]
    assert run.cancelled == 0
    run._release.set()
    await _finish_turn(transport)
    assert len(sdk.agents.agent.sent) == 1


async def test_steer_reverted_to_followup_is_sent_after_the_run(tmp_path):
    run = FakeRun([], block=True, steer_outcome="revert_to_followup")
    sdk = FakeSDK(runs=[run, FakeRun([])])
    transport, events = _transport(tmp_path, sdk)
    await transport.start()
    await transport.send_message("go")
    await transport.send_control("steer", content="later")
    assert run.cancelled == 0
    run._release.set()
    await _finish_turn(transport)
    for _ in range(50):
        if len(sdk.agents.agent.sent) == 2:
            break
        await asyncio.sleep(0)
    await _finish_turn(transport)
    assert [t for t, _ in sdk.agents.agent.sent] == ["go", "later"]


@pytest.mark.parametrize(
    "error",
    [
        FeatureUnavailableError("steering not enabled", code="feature_unavailable"),
        UnsupportedRunOperationError("steer"),
    ],
)
async def test_unsupported_steer_cancels_and_resends(tmp_path, caplog, error):
    caplog.set_level("INFO", logger="skuld.transport")
    run = FakeRun([], block=True, steer_outcome=error)
    sdk = FakeSDK(runs=[run, FakeRun([])])
    transport, _ = _transport(tmp_path, sdk)
    await transport.start()
    await transport.send_message("go")
    await transport.send_control("steer", content="instead")
    assert run.cancelled == 1
    await _finish_turn(transport)
    for _ in range(50):
        if len(sdk.agents.agent.sent) == 2:
            break
        await asyncio.sleep(0)
    await _finish_turn(transport)
    assert [t for t, _ in sdk.agents.agent.sent] == ["go", "instead"]
    assert "cannot be steered" in caplog.text


async def test_unknown_steer_outcome_raises(tmp_path):
    run = FakeRun([], block=True, steer_outcome="mystery")
    sdk = FakeSDK(runs=[run])
    transport, _ = _transport(tmp_path, sdk)
    await transport.start()
    await transport.send_message("go")
    with pytest.raises(RuntimeError, match="unknown steer outcome"):
        await transport.send_control("steer", content="x")
    await transport.stop()


async def test_steer_without_a_run_sends_a_message(tmp_path):
    sdk = FakeSDK(runs=[FakeRun([])])
    transport, _ = _transport(tmp_path, sdk)
    await transport.start()
    await transport.send_control("steer", content="hello", msg_id="m1")
    await _finish_turn(transport)
    assert sdk.agents.agent.sent[0][0] == "hello"


async def test_effort_is_validated_and_applied_to_the_next_run(tmp_path):
    sdk = FakeSDK(runs=[FakeRun([])])
    transport, _ = _transport(tmp_path, sdk, reasoning_effort="medium")
    assert (await transport.get_effort())["levels"] == []  # catalogue not read yet
    await transport.start()
    effort = await transport.get_effort()
    assert effort == {
        "current": "medium",
        "levels": ["low", "medium", "high"],
        "mutable": True,
        "applies_to": "next_turn",
    }
    await transport.send_control("set_effort", effort="high")
    with pytest.raises(ValueError, match="Unsupported effort"):
        await transport.send_control("set_effort", effort="ludicrous")
    await transport.send_message("go")
    await _finish_turn(transport)
    selection = sdk.agents.agent.sent[0][1].model
    assert selection.id == "gemini-4-neon"
    assert [(p.id, p.value) for p in selection.params] == [("reasoning_effort", "high")]


async def test_invalid_initial_effort_is_fatal(tmp_path):
    sdk = FakeSDK()
    transport, _ = _transport(tmp_path, sdk, model="composer-2.5", reasoning_effort="high")
    with pytest.raises(ValueError, match="no configurable levels"):
        await transport.start()


async def test_set_model_validates_and_applies_to_the_next_run(tmp_path):
    sdk = FakeSDK(runs=[FakeRun([], usage=_usage())])
    transport, events = _transport(tmp_path, sdk, reasoning_effort="low")
    await transport.start()
    with pytest.raises(RuntimeError, match="'gpt-9' is not in this account's catalogue"):
        await transport.send_control("set_model", model="grok-build/gpt-9")
    # "low" exists on the new model too, so it is kept.
    await transport.send_control("set_model", model="grok-build/claude-opus-5-5")
    assert transport.model == "grok-build/claude-opus-5-5"
    assert (await transport.get_effort())["current"] == "low"
    # A bare id works as well; composer has no effort, so the effort is cleared.
    await transport.send_control("set_model", model="composer-2.5")
    assert (await transport.get_effort()) == {
        "current": "",
        "levels": [],
        "mutable": False,
        "applies_to": "next_turn",
    }
    await transport.send_message("go")
    await _finish_turn(transport)
    selection = sdk.agents.agent.sent[0][1].model
    assert selection.id == "composer-2.5" and list(selection.params) == []
    assert list(_results(events)[0]["modelUsage"]) == ["composer-2.5"]


async def test_unknown_control_is_refused(tmp_path):
    transport, _ = _transport(tmp_path, FakeSDK())
    with pytest.raises(ValueError, match="does not support control 'rewind'"):
        await transport.send_control("rewind")


# ---------------------------------------------------------------------------
# Stop
# ---------------------------------------------------------------------------


async def test_stop_is_idempotent_and_ends_a_running_turn(tmp_path):
    run = FakeRun([], block=True)
    sdk = FakeSDK(runs=[run])
    transport, events = _transport(tmp_path, sdk)
    await transport.stop()  # never started: nothing to do
    await transport.start()
    agent = sdk.agents.agent
    await transport.send_message("go")
    await asyncio.sleep(0)
    await transport.stop()
    await transport.stop()
    assert run.cancelled == 1
    assert agent.closed == 1
    assert sdk.client.closed == 1
    assert transport.is_alive is False
    assert transport.is_turn_active is False
    assert len(_results(events)) == 1


async def test_stop_reports_close_failures_after_cleaning_up(tmp_path):
    sdk = FakeSDK()
    transport, _ = _transport(tmp_path, sdk)
    await transport.start()

    async def broken_close() -> None:
        raise RuntimeError("agent close failed")

    async def broken_aclose() -> None:
        raise RuntimeError("bridge close failed")

    sdk.agents.agent.close = broken_close
    sdk.client.aclose = broken_aclose
    with pytest.raises(RuntimeError, match="agent close failed"):
        await transport.stop()
    assert transport.is_alive is False
    await transport.stop()


async def test_stop_reports_a_failed_run_cancel(tmp_path):
    run = FakeRun([], block=True)

    async def broken_cancel() -> None:
        raise RuntimeError("cancel failed")

    run.cancel = broken_cancel
    sdk = FakeSDK(runs=[run])
    transport, _ = _transport(tmp_path, sdk)
    await transport.start()
    await transport.send_message("go")
    with pytest.raises(RuntimeError, match="cancel failed"):
        await transport.stop()
    assert transport.is_alive is False


async def test_background_failure_is_logged(tmp_path, caplog):
    sdk = FakeSDK(runs=[])  # no run to hand out: the message fails
    transport, _ = _transport(tmp_path, sdk)
    await transport.start()
    transport._spawn(transport.send_message("go"), "follow-up")
    for _ in range(50):
        if not transport._background:
            break
        await asyncio.sleep(0)
    assert "Grok Build follow-up failed" in caplog.text
    await transport.stop()
