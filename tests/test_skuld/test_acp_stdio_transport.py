"""Tests for AcpStdioTransport, the engine-neutral ACP client.

The base is driven through a minimal test-only engine whose agent is a real child
process: a small Python script that speaks ACP over stdio and plays one scenario
(`basic`, `permission`, `stream_long`, `silent`, `die`, `steer`, `mute`). That
exercises the real spawn, reader loop, handshake, request answering and teardown,
not mocks of them. The script records every message it receives to a JSONL file so
tests can assert what the client actually put on the wire.
"""

import asyncio
import json
import sys
from pathlib import Path

import pytest

from niuu.cap_telemetry import cap_hit_counts, reset_cap_hits
from niuu.domain.transcript_reducer import TOOL_ENDED_AT
from skuld.transports.acp_stdio import (
    ACP_PROMPT_TIMEOUT_CAP,
    ACP_PROMPT_TIMEOUT_KNOB,
    AcpStdioTransport,
)

FAKE_AGENT = """
import json, os, signal, sys, time

scenario, log_path = sys.argv[1], sys.argv[2]
if scenario != "cancel":
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # a steer SIGINTs the agent; it carries on
# `cancel` plays agy: SIGINT kills it, `session/cancel` ends only the running prompt.
SESSION = "fake-session-1"
RUNNING = []


def send(obj):
    print(json.dumps(obj), flush=True)


def update(body):
    send({"jsonrpc": "2.0", "method": "session/update",
          "params": {"sessionId": SESSION, "update": body}})


def chunk(text):
    update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}})


def reply(msg_id, result):
    send({"jsonrpc": "2.0", "id": msg_id, "result": result})


def record(msg):
    with open(log_path, "a") as fh:
        fh.write(json.dumps(msg) + "\\n")


def handle_prompt(msg):
    text = msg["params"]["prompt"][0]["text"]
    if scenario == "basic":
        chunk("Hello ")
        chunk("world")
        update({"sessionUpdate": "tool_call", "toolCallId": "call-1", "title": "run_cmd",
                "rawInput": {"command": "ls"}})
        time.sleep(0.05)
        update({"sessionUpdate": "tool_call_update", "toolCallId": "call-1",
                "status": "in_progress"})
        update({"sessionUpdate": "tool_call_update", "toolCallId": "call-1",
                "status": "completed", "rawOutput": "file.txt"})
        reply(msg["id"], {"stopReason": "end_turn"})
    elif scenario == "permission":
        send({"jsonrpc": "2.0", "id": 900, "method": "session/request_permission",
              "params": {"sessionId": SESSION, "toolCall": {"toolCallId": "call-p"},
                         "options": [
                             {"optionId": "deny", "kind": "reject_once", "name": "Deny"},
                             {"optionId": "allow-once", "kind": "allow_once", "name": "Allow"},
                         ]}})
        answer = json.loads(sys.stdin.readline())
        record(answer)
        chunk("permission:" + json.dumps(answer["result"]["outcome"]))
        send({"jsonrpc": "2.0", "id": 901, "method": "fs/read_text_file",
              "params": {"sessionId": SESSION, "path": "/etc/hosts"}})
        refusal = json.loads(sys.stdin.readline())
        record(refusal)
        chunk("fs:" + str(refusal["error"]["code"]))
        reply(msg["id"], {"stopReason": "end_turn"})
    elif scenario == "stream_long":
        for i in range(12):
            chunk("part %d " % i)
            time.sleep(0.1)
        reply(msg["id"], {"stopReason": "end_turn"})
    elif scenario == "silent":
        chunk("started")  # then nothing, and no answer to the prompt
    elif scenario == "reject":
        chunk("before the rejection")
        send({"jsonrpc": "2.0", "id": msg["id"],
              "error": {"code": -32602, "message": "bad prompt"}})
    elif scenario == "die":
        chunk("partial")
        os._exit(3)
    elif scenario in ("steer", "cancel"):
        chunk("prompt:" + text)
        if text == "first task":
            RUNNING.append(msg["id"])
        else:
            reply(msg["id"], {"stopReason": "end_turn"})


for line in sys.stdin:
    msg = json.loads(line)
    record(msg)
    if scenario == "mute":
        continue
    method = msg.get("method")
    if method == "initialize":
        reply(msg["id"], {"protocolVersion": 1,
                          "agentCapabilities": {"mcpCapabilities": {"http": True, "sse": False}}})
    elif method == "session/new":
        reply(msg["id"], {"sessionId": SESSION, "configOptions": [{
            "id": "effort", "category": "thought_level", "currentValue": "low",
            "options": [{"value": "low"}, {"value": "high"}]}]})
    elif method == "session/prompt":
        handle_prompt(msg)
    elif method == "session/cancel" and scenario == "cancel":
        while RUNNING:
            reply(RUNNING.pop(), {"stopReason": "cancelled"})
"""

# Every test builds a transport with a generous request timeout so the handshake is never
# the thing under test, then narrows it (``_prompt_timeout``) for the turn it is probing.
HANDSHAKE_TIMEOUT_S = 30.0
FRAME_LIMIT_BYTES = 1024 * 1024


class _FakeEngine(AcpStdioTransport):
    """The smallest possible engine: a Python script standing in for an ACP CLI."""

    engine_name = "Fake"

    def __init__(self, workspace_dir: str, *, script: Path, scenario: str, log: Path, **kwargs):
        kwargs.setdefault("acp_prompt_timeout_s", HANDSHAKE_TIMEOUT_S)
        kwargs.setdefault("live_frame_max_bytes", FRAME_LIMIT_BYTES)
        super().__init__(workspace_dir, "fake-model-1", **kwargs)
        self._script = script
        self._scenario = scenario
        self.log = log
        self.before_start_binaries: list[str] = []

    def _resolve_binary(self) -> str:
        return sys.executable

    def _command(self, binary: str) -> list[str]:
        return [binary, str(self._script), self._scenario, str(self.log)]

    def _tool_name(self, name: str, label: str | None) -> str:
        if name == "run_cmd":
            return "Bash"
        return label or name

    async def _before_start(self, binary: str) -> None:
        self.before_start_binaries.append(binary)

    def received(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]


@pytest.fixture(autouse=True)
def _clean_cap_hits():
    reset_cap_hits()
    yield
    reset_cap_hits()


@pytest.fixture
async def make_engine(tmp_path):
    """Build a started-on-demand engine for a scenario; every engine is stopped at teardown."""
    script = tmp_path / "fake_acp_agent.py"
    script.write_text(FAKE_AGENT)
    engines: list[_FakeEngine] = []

    def build(
        scenario: str, *, engine_class: type[_FakeEngine] | None = None, **kwargs
    ) -> _FakeEngine:
        engine = (engine_class or _FakeEngine)(
            str(tmp_path),
            script=script,
            scenario=scenario,
            log=tmp_path / f"{scenario}-{len(engines)}.jsonl",
            **kwargs,
        )
        engines.append(engine)
        return engine

    yield build

    for engine in engines:
        await engine.stop()


def _collect(engine: _FakeEngine) -> list[dict]:
    events: list[dict] = []
    engine.on_event(lambda ev: events.append(ev))
    return events


def _text(events: list[dict]) -> str:
    return "".join(
        e["delta"]["text"]
        for e in events
        if e.get("type") == "content_block_delta" and e["delta"].get("type") == "text_delta"
    )


def _results(events: list[dict]) -> list[dict]:
    return [e for e in events if e.get("type") == "result"]


async def _until(predicate, *, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition never became true")
        await asyncio.sleep(0.01)


class TestEngineContract:
    def test_the_base_cannot_be_instantiated_without_an_engine(self, tmp_path):
        with pytest.raises(TypeError, match="abstract"):
            AcpStdioTransport(  # type: ignore[abstract]
                str(tmp_path),
                "m",
                acp_prompt_timeout_s=1.0,
                live_frame_max_bytes=1024,
            )

    async def test_capabilities_are_engine_neutral_and_skills_is_a_class_flag(
        self, make_engine, tmp_path
    ):
        caps = make_engine("basic").capabilities
        assert caps.send_message and caps.interrupt and caps.set_effort and caps.steer
        assert caps.steering_mode == "interrupt_resume"
        assert caps.send_runs_turn is True
        assert caps.skills is False

        class _SkillfulEngine(_FakeEngine):
            supports_skills = True

        skillful = _SkillfulEngine(
            str(tmp_path),
            script=Path("unused"),
            scenario="basic",
            log=Path("unused"),
        )
        assert skillful.capabilities.skills is True


class TestHandshake:
    async def test_initialize_then_session_new_with_mcp_servers_over_the_wire(self, make_engine):
        engine = make_engine(
            "basic",
            system_prompt="Be brief.",
            session_id="resume-me",
            mcp_servers=[{"name": "tools", "url": "http://localhost:9/mcp"}],
        )
        await engine.start()

        assert engine.before_start_binaries == [sys.executable]
        assert engine.session_id == "fake-session-1"
        assert engine.is_alive is True

        initialize, new_session = engine.received()[:2]
        assert initialize["method"] == "initialize"
        assert initialize["params"]["protocolVersion"] == 1
        # The client promises no file I/O of its own: the agent does its own.
        assert initialize["params"]["clientCapabilities"]["fs"] == {
            "readTextFile": False,
            "writeTextFile": False,
        }
        assert new_session["method"] == "session/new"
        assert new_session["params"]["cwd"] == engine.workspace_dir
        assert new_session["params"]["systemPrompt"] == "Be brief."
        assert new_session["params"]["_meta"] == {"resumeHint": "resume-me"}
        # MCP servers are built from what the agent advertised (http yes, sse no).
        [server] = new_session["params"]["mcpServers"]
        assert server["name"] == "tools"
        assert server["url"] == "http://localhost:9/mcp"
        assert server["type"] == "http"

    async def test_effort_options_are_read_from_session_new(self, make_engine):
        engine = make_engine("basic")
        await engine.start()
        assert await engine.get_effort() == {
            "current": "low",
            "levels": ["low", "high"],
            "mutable": True,
            "applies_to": "next_model_call",
        }

    async def test_an_unconfirmed_effort_change_names_the_engine(self, make_engine):
        engine = make_engine("basic")
        await engine.start()
        # The fake agent never answers set_config_option with the new value.
        engine._acp_send = _constant_reply(
            {
                "configOptions": [
                    {
                        "id": "effort",
                        "category": "thought_level",
                        "currentValue": "low",
                        "options": [{"value": "low"}, {"value": "high"}],
                    }
                ]
            }
        )
        with pytest.raises(RuntimeError, match="Fake did not confirm the requested effort"):
            await engine.send_control("set_effort", effort="high")

    async def test_a_silent_agent_fails_the_handshake_loudly_and_counts_it(self, make_engine):
        engine = make_engine("mute", acp_prompt_timeout_s=0.3)
        with pytest.raises(TimeoutError, match=ACP_PROMPT_TIMEOUT_KNOB):
            await engine.start()
        assert cap_hit_counts() == {ACP_PROMPT_TIMEOUT_CAP: 1}
        # A failed start is retryable, not wedged.
        assert engine._starting is False
        assert engine._process is None


def _constant_reply(result: dict):
    async def _send(method: str, params: dict) -> dict:
        return result

    return _send


class TestTurn:
    async def test_streamed_text_becomes_deltas_and_an_end_turn_result(self, make_engine):
        engine = make_engine("basic")
        events = _collect(engine)
        await engine.start()

        await engine.send_message("do it")

        assert _text(events) == "Hello world"
        [result] = _results(events)
        assert result["stop_reason"] == "end_turn"
        assert result["sessionId"] == "fake-session-1"
        usage = result["modelUsage"]["fake-model-1"]
        assert usage["inputTokens"] > 0 and usage["outputTokens"] > 0
        assert engine.last_result == result
        assert engine.is_turn_active is False
        prompt = [m for m in engine.received() if m.get("method") == "session/prompt"][0]
        assert prompt["params"]["prompt"] == [{"type": "text", "text": "do it"}]

    async def test_a_tool_call_opens_and_its_result_pairs_with_timing(self, make_engine):
        engine = make_engine("basic")
        events = _collect(engine)
        await engine.start()

        await engine.send_message("do it")

        [call] = [e for e in events if e.get("type") == "assistant"]
        [use] = call["message"]["content"]
        # The engine's tool-name hook decided the spelling; the id is the ACP toolCallId.
        assert (use["type"], use["name"], use["id"]) == ("tool_use", "Bash", "call-1")
        assert use["input"] == {"command": "ls"}
        # The in-progress update is dropped; exactly one paired result rides in a user frame.
        [done] = [e for e in events if e.get("type") == "user"]
        [block] = done["message"]["content"]
        assert block["type"] == "tool_result"
        assert block["tool_use_id"] == "call-1"
        assert block["content"] == "file.txt"
        assert block["started_at"] <= block[TOOL_ENDED_AT]
        assert engine._open_tool_calls == {}

    async def test_the_agents_permission_request_is_answered_and_unknown_ones_refused(
        self, make_engine
    ):
        engine = make_engine("permission")
        events = _collect(engine)
        await engine.start()

        await engine.send_message("do it")

        # The first allow-ish option was chosen, in the agent's own vocabulary.
        assert 'permission:{"outcome": "selected", "optionId": "allow-once"}' in _text(events)
        # A request this client does not implement is refused (correlated), never ignored.
        assert "fs:-32601" in _text(events)
        answers = [m for m in engine.received() if "method" not in m]
        assert [a["id"] for a in answers] == [900, 901]
        assert answers[0]["result"]["outcome"] == {"outcome": "selected", "optionId": "allow-once"}
        assert answers[1]["error"]["code"] == -32601
        assert _results(events)[-1]["stop_reason"] == "end_turn"


class TestInactivityTimeout:
    async def test_a_turn_that_keeps_streaming_past_the_timeout_is_not_cancelled(self, make_engine):
        engine = make_engine("stream_long")
        events = _collect(engine)
        await engine.start()
        # The turn lasts ~1.2 s in total; the agent is never silent for more than ~0.1 s.
        engine._prompt_timeout = 0.8

        started = asyncio.get_running_loop().time()
        await engine.send_message("go on for a while")
        elapsed = asyncio.get_running_loop().time() - started

        assert elapsed > engine._prompt_timeout, "the turn must outlast a whole-turn cap"
        [result] = _results(events)
        assert result["stop_reason"] == "end_turn"
        assert "is_error" not in result
        assert _text(events) == "".join(f"part {i} " for i in range(12))
        assert not any(m.get("method") == "session/cancel" for m in engine.received())
        assert cap_hit_counts() == {}

    async def test_a_silent_turn_is_cancelled_with_an_error_naming_the_setting(self, make_engine):
        engine = make_engine("silent")
        events = _collect(engine)
        await engine.start()
        engine._prompt_timeout = 0.3

        await engine.send_message("hang")

        [result] = _results(events)
        assert result["stop_reason"] == "timeout"
        assert result["is_error"] is True
        assert ACP_PROMPT_TIMEOUT_KNOB in result["error"]
        assert "raise acp_prompt_timeout_s" in result["error"]
        assert engine.last_result == result
        # The agent was told to abandon the turn.
        await _until(lambda: any(m.get("method") == "session/cancel" for m in engine.received()))
        [cancel] = [m for m in engine.received() if m.get("method") == "session/cancel"]
        assert cancel["params"] == {"sessionId": "fake-session-1"}
        # The hit is counted on the shared health surface, and the session is reusable.
        assert cap_hit_counts() == {ACP_PROMPT_TIMEOUT_CAP: 1}
        assert engine.is_turn_active is False
        assert engine._pending == {}


class TestSteering:
    async def test_a_mid_turn_steer_interrupts_and_resumes_with_the_queued_text(self, make_engine):
        engine = make_engine("steer")
        events = _collect(engine)
        await engine.start()

        send = asyncio.create_task(engine.send_message("first task"))
        await _until(lambda: "prompt:first task" in _text(events) and engine.is_turn_active)

        await engine.send_control("steer", content="actually do X")
        assert engine._pending_steers == ["actually do X"]
        await asyncio.wait_for(send, timeout=5)

        assert "prompt:actually do X" in _text(events)
        # The interrupted turn is not closed; only the resumed one produces a result.
        [result] = _results(events)
        assert result["stop_reason"] == "end_turn"
        assert engine._pending_steers == []
        prompts = [
            m["params"]["prompt"][0]["text"]
            for m in engine.received()
            if m.get("method") == "session/prompt"
        ]
        assert prompts == ["first task", "actually do X"]

    async def test_a_steer_while_idle_starts_a_fresh_turn(self, make_engine):
        engine = make_engine("basic")
        events = _collect(engine)
        await engine.start()

        await engine.send_control("steer", content="hello there")

        assert _results(events)[-1]["stop_reason"] == "end_turn"
        [prompt] = [m for m in engine.received() if m.get("method") == "session/prompt"]
        assert prompt["params"]["prompt"][0]["text"] == "hello there"

    async def test_interrupt_without_a_turn_is_a_no_op(self, make_engine):
        engine = make_engine("basic")
        await engine.start()
        await engine.send_control("interrupt")
        assert engine.is_alive is True
        assert engine.is_turn_active is False


class _CancellingEngine(_FakeEngine):
    interrupt_with_cancel = True


class TestCancelInterrupt:
    """An engine whose agent dies on SIGINT interrupts with ``session/cancel``."""

    async def test_a_steer_cancels_the_turn_and_the_agent_stays_alive(self, make_engine):
        engine = make_engine("cancel", engine_class=_CancellingEngine)
        events = _collect(engine)
        await engine.start()

        send = asyncio.create_task(engine.send_message("first task"))
        await _until(lambda: "prompt:first task" in _text(events) and engine.is_turn_active)

        await engine.send_control("steer", content="actually do X")
        await asyncio.wait_for(send, timeout=5)

        assert engine.is_alive is True
        assert "prompt:actually do X" in _text(events)
        # The cancelled prompt does not close the turn; the follow-up's result does.
        [result] = _results(events)
        assert result["stop_reason"] == "end_turn"
        methods = [m.get("method") for m in engine.received()]
        assert methods.count("session/cancel") == 1
        prompts = [
            m["params"]["prompt"][0]["text"]
            for m in engine.received()
            if m.get("method") == "session/prompt"
        ]
        assert prompts == ["first task", "actually do X"]

    async def test_an_interrupt_ends_the_turn_as_cancelled(self, make_engine):
        engine = make_engine("cancel", engine_class=_CancellingEngine)
        events = _collect(engine)
        await engine.start()

        send = asyncio.create_task(engine.send_message("first task"))
        await _until(lambda: "prompt:first task" in _text(events) and engine.is_turn_active)

        await engine.send_control("interrupt")
        await asyncio.wait_for(send, timeout=5)

        assert engine.is_alive is True
        [result] = _results(events)
        assert result["stop_reason"] == "cancelled"
        assert engine.is_turn_active is False

    async def test_an_interrupt_while_idle_sends_nothing(self, make_engine):
        engine = make_engine("cancel", engine_class=_CancellingEngine)
        await engine.start()

        await engine.send_control("interrupt")

        assert "session/cancel" not in [m.get("method") for m in engine.received()]
        assert engine.is_alive is True


class TestRejectedPrompt:
    async def test_a_prompt_answered_with_an_error_ends_in_one_error_result(self, make_engine):
        engine = make_engine("reject")
        events = _collect(engine)
        await engine.start()

        await asyncio.wait_for(engine.send_message("go"), timeout=5)

        # Exactly one result, and it is the error: no clean `end_turn` beside it.
        [result] = _results(events)
        assert result["stop_reason"] == "error"
        assert result["is_error"] is True
        assert result["error"] == "Fake rejected the prompt: bad prompt (JSON-RPC -32602)"
        assert engine.last_result == result
        assert engine.is_turn_active is False
        assert engine._pending == {}
        # The session is still usable: the rejection did not wedge or kill it.
        assert engine.is_alive is True

    async def test_a_queued_steer_still_runs_after_a_rejected_prompt(self, make_engine):
        engine = make_engine("reject")
        events = _collect(engine)
        await engine.start()
        engine._pending_steers.append("and then this")

        await asyncio.wait_for(engine.send_message("go"), timeout=5)

        results = _results(events)
        assert [r["stop_reason"] for r in results] == ["error", "error"]
        prompts = [m for m in engine.received() if m.get("method") == "session/prompt"]
        assert len(prompts) == 2

    async def test_a_turn_ended_on_purpose_carries_its_text_without_being_a_failure(
        self, make_engine
    ):
        engine = make_engine("basic")
        events = _collect(engine)

        await engine._finalize_stranded_turn("cancelled")

        [result] = _results(events)
        assert "stopped while this turn was running" in result["error"]
        assert "is_error" not in result


class TestProcessDeath:
    async def test_the_agent_dying_mid_turn_ends_the_turn_with_an_error(self, make_engine):
        engine = make_engine("die")
        events = _collect(engine)
        await engine.start()

        await asyncio.wait_for(engine.send_message("crash"), timeout=5)

        [result] = _results(events)
        assert result["stop_reason"] == "error"
        # The reason reaches the result, so the user is told why the turn ended.
        assert result["is_error"] is True
        assert "Fake ACP connection closed" in result["error"]
        assert _text(events) == "partial"
        assert engine.is_turn_active is False
        assert engine._pending == {}
        await _until(lambda: not engine.is_alive)

    async def test_stop_tears_down_the_process_and_reader(self, make_engine):
        engine = make_engine("basic")
        await engine.start()
        process = engine._process
        assert process is not None

        await engine.stop()

        assert engine._process is None
        assert engine._reader_task is None
        assert engine.is_alive is False
        assert process.returncode is not None
