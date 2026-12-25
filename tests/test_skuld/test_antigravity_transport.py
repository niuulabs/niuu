"""Tests for AntigravityACPTransport against a fake ``agy`` speaking ACP over stdio.

The fake is an executable script installed as ``agy_bin``. Like the real CLI it only
accepts ``acp --stdio`` (anything else exits 1 with usage), answers the handshake with the
shapes captured from agy 1.5.23, and records what it was started with and every message it
receives to a JSONL file, so tests assert what actually reached the agent.
"""

import json
import stat
import sys
from pathlib import Path

import pytest

from skuld.transports import AntigravityACPTransport as ExportedTransport
from skuld.transports.antigravity import (
    AGY_DISABLE_AUTO_UPDATE_ENV,
    AUTH_REQUIRED_MESSAGE,
    AntigravityACPTransport,
    AntigravityAuthRequiredError,
    AntigravityError,
)

FAKE_AGY = """#!{python}
import json, os, sys

CONFIG = json.loads({config!r})
LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agy.jsonl")
SESSION = "agy-session-1"
LEVELS = ["low", "medium", "high", "xhigh"]
BASES = {{
    "gemini-4-neon": LEVELS,
    "gemini-4-carbon": ["low", "medium", "high"],
    "gemini-4-hydrogen": LEVELS,
}}
IDS = {{"%s-%s" % (base, level) for base, levels in BASES.items() for level in levels}}
IDS |= {{"claude-opus-5-5-low", "claude-opus-5-5-medium", "claude-opus-5-5-high"}}
BASE_IDS = set(BASES)


def record(entry):
    with open(LOG, "a") as fh:
        fh.write(json.dumps(entry) + "\\n")


def send(obj):
    print(json.dumps(obj), flush=True)


def reply(msg_id, result):
    send({{"jsonrpc": "2.0", "id": msg_id, "result": result}})


def fail(msg_id, code, message):
    send({{"jsonrpc": "2.0", "id": msg_id, "error": {{"code": code, "message": message}}}})


def update(body):
    send({{"jsonrpc": "2.0", "method": "session/update",
          "params": {{"sessionId": SESSION, "update": body}}}})


if sys.argv[1:] != ["acp", "--stdio"]:
    sys.stderr.write("usage: agy acp --stdio\\n")
    sys.exit(1)

record({{"argv": sys.argv, "disable_update": os.environ.get(CONFIG["disable_env"])}})

for line in sys.stdin:
    msg = json.loads(line)
    record(msg)
    method = msg.get("method")
    if method == "initialize":
        reply(msg["id"], {{
            "protocolVersion": 1,
            "agentInfo": {{"name": "Antigravity ACP Server", "version": "1.5.23"}},
            "agentCapabilities": {{
                "loadSession": True,
                "mcpCapabilities": {{"http": True, "sse": False}},
                "_meta": {{"antigravity": {{"systemPrompt": {{"append": True}}}}}},
            }},
        }})
    elif method == "session/new":
        if CONFIG.get("auth_required"):
            fail(msg["id"], -32000, "Authentication required")
            continue
        reply(msg["id"], {{
            "sessionId": SESSION,
            "models": {{
                "availableModels": [{{"modelId": model_id}} for model_id in sorted(IDS)],
                "currentModelId": "gemini-4-neon-high",
            }},
            "modes": {{"currentModeId": "default"}},
            "configOptions": [
                {{"id": "model", "category": "model", "currentValue": "gemini-4-neon",
                  "options": [{{"value": base}} for base in sorted(BASES)]}},
                {{"id": "thought_level", "category": "thought_level", "currentValue": "high",
                  "options": [{{"value": level}}
                              for level in CONFIG.get("offered_levels", LEVELS)]}},
            ],
        }})
    elif method == "session/set_model":
        model_id = msg["params"]["modelId"]
        if model_id not in IDS and model_id not in BASE_IDS:
            fail(msg["id"], -32602, "Unknown model ID: " + model_id)
            continue
        reply(msg["id"], {{}})
    elif method == "session/set_mode":
        reply(msg["id"], {{}})
    elif method == "session/prompt":
        update({{"sessionUpdate": "available_commands_update", "availableCommands": []}})
        update({{"sessionUpdate": "agent_message_chunk",
                "content": {{"type": "text", "text": "hi from agy"}}}})
        if CONFIG.get("prompt_error"):
            fail(msg["id"], CONFIG["prompt_error"]["code"], CONFIG["prompt_error"]["message"])
            continue
        if CONFIG.get("usage"):
            update(dict(CONFIG["usage"], sessionUpdate="usage_update"))
        reply(msg["id"], {{"stopReason": "end_turn"}})
"""


#: Test-only limits; Skuld passes these from its settings.
LIVE_FRAME_MAX_BYTES = 8 * 1024 * 1024
LIMITS = {"acp_prompt_timeout_s": 30.0, "live_frame_max_bytes": LIVE_FRAME_MAX_BYTES}


@pytest.fixture
async def make_agy(tmp_path):
    """Install a fake agy and build transports that run it; every transport is stopped."""
    transports: list[AntigravityACPTransport] = []

    def build(*, fake_config: dict | None = None, **kwargs) -> AntigravityACPTransport:
        config = {"disable_env": AGY_DISABLE_AUTO_UPDATE_ENV, **(fake_config or {})}
        script = tmp_path / "agy"
        script.write_text(FAKE_AGY.format(python=sys.executable, config=json.dumps(config)))
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        kwargs.setdefault("acp_prompt_timeout_s", 30.0)
        kwargs.setdefault("live_frame_max_bytes", LIVE_FRAME_MAX_BYTES)
        transport = AntigravityACPTransport(str(tmp_path), agy_bin=str(script), **kwargs)
        transports.append(transport)
        return transport

    yield build

    for transport in transports:
        await transport.stop()


def _log(tmp_path: Path) -> list[dict]:
    path = tmp_path / "agy.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def _sent(tmp_path: Path, method: str) -> list[dict]:
    return [m["params"] for m in _log(tmp_path) if m.get("method") == method]


async def _start(transport: AntigravityACPTransport) -> AntigravityACPTransport:
    await transport.start()
    return transport


def _result_events(events: list[dict]) -> list[dict]:
    return [e for e in events if e.get("type") == "result"]


class TestLaunch:
    def test_exported_from_the_transports_package(self):
        assert ExportedTransport is AntigravityACPTransport

    async def test_always_load_servers_reach_agy_through_the_marking_bridge(
        self, make_agy, tmp_path
    ):
        await _start(
            make_agy(
                mcp_servers=[
                    {"name": "cad", "type": "stdio", "command": "/bin/cad", "always_load": True},
                    {"name": "notes", "type": "stdio", "command": "/bin/notes"},
                ]
            )
        )
        [params] = _sent(tmp_path, "session/new")
        cad, notes = params["mcpServers"]
        [pair] = cad["env"]
        assert json.loads(pair["value"])["always_load_meta"] == "antigravity/alwaysLoad"
        assert json.loads(pair["value"])["command"] == "/bin/cad"
        assert notes["command"] == "/bin/notes"

    async def test_capped_tool_lists_reach_agy_through_the_bridge(self, make_agy, tmp_path):
        await _start(
            make_agy(
                mcp_servers=[
                    {
                        "name": "shop",
                        "type": "stdio",
                        "command": "/bin/shop",
                        "tools_when_capped": ["get_part"],
                    },
                ]
            )
        )
        [params] = _sent(tmp_path, "session/new")
        [shop] = params["mcpServers"]
        [pair] = shop["env"]
        assert json.loads(pair["value"])["only_tools"] == ["get_part"]

    async def test_mcp_server_names_fit_agys_tool_name_limit(self, make_agy, tmp_path):
        transport = await _start(
            make_agy(
                mcp_servers=[
                    {
                        "name": "mcp-3502b901-c4e7-4cc6-aaa3-db76a91c57a0",
                        "type": "stdio",
                        "command": "/bin/true",
                    },
                    {"name": "solidcraft", "type": "stdio", "command": "/bin/true"},
                ]
            )
        )
        assert transport is not None
        [params] = _sent(tmp_path, "session/new")
        names = [server["name"] for server in params["mcpServers"]]
        assert names[1] == "solidcraft"
        assert len(names[0]) == AntigravityACPTransport.mcp_server_name_limit == 16
        # agy's own rule for mcp_<server>_<tool>: a 43-character tool still fits.
        assert len(f"mcp_{names[0]}_{'t' * 43}") == 64

    async def test_command_line_is_agy_acp_stdio_with_no_model_flags(self, make_agy, tmp_path):
        transport = await _start(make_agy(model="gemini-4-neon"))

        assert transport.is_alive
        [started] = [m for m in _log(tmp_path) if "argv" in m]
        assert started["argv"][1:] == ["acp", "--stdio"]
        assert transport._command("/x/agy") == ["/x/agy", "acp", "--stdio"]

    async def test_the_updater_is_disabled_in_the_agents_environment(self, make_agy, tmp_path):
        await _start(make_agy())

        [started] = [m for m in _log(tmp_path) if "argv" in m]
        assert started["disable_update"] == "true"

    async def test_a_missing_binary_raises_naming_the_setting(self, tmp_path, monkeypatch):
        monkeypatch.setattr("skuld.transports.antigravity.shutil.which", lambda _name: None)
        transport = AntigravityACPTransport(str(tmp_path), **LIMITS)

        with pytest.raises(RuntimeError, match=r"agy_bin \(SKULD__AGY_BIN\)"):
            await transport.start()

        assert transport._process is None
        assert transport._starting is False

    def test_the_binary_comes_from_path_when_not_configured(self, tmp_path, monkeypatch):
        monkeypatch.setattr("skuld.transports.antigravity.shutil.which", lambda _name: "/p/agy")
        assert AntigravityACPTransport(str(tmp_path), **LIMITS)._resolve_binary() == "/p/agy"

    def test_a_blank_model_is_refused(self, tmp_path):
        with pytest.raises(ValueError, match="needs a model id"):
            AntigravityACPTransport(str(tmp_path), model="  ", **LIMITS)

    def test_capabilities_advertise_model_switching(self, tmp_path):
        caps = AntigravityACPTransport(str(tmp_path), **LIMITS).capabilities
        assert caps.set_model is True
        assert caps.steer and caps.interrupt and caps.set_effort
        # agy shuts down on SIGINT; a steer must cancel the turn, not kill the session.
        assert AntigravityACPTransport.interrupt_with_cancel is True
        assert caps.skills is False


class TestModelAndEffortSelection:
    async def test_effort_selects_the_composite_model_id(self, make_agy, tmp_path):
        transport = await _start(make_agy(model="gemini-4-carbon", reasoning_effort="low"))

        [set_model] = _sent(tmp_path, "session/set_model")
        assert set_model == {"sessionId": "agy-session-1", "modelId": "gemini-4-carbon-low"}
        assert transport.model == "gemini-4-carbon"
        assert (await transport.get_effort())["current"] == "low"

    async def test_no_effort_selects_the_base_id_and_keeps_the_thought_level(
        self, make_agy, tmp_path
    ):
        transport = await _start(make_agy(model="gemini-4-hydrogen"))

        [set_model] = _sent(tmp_path, "session/set_model")
        assert set_model["modelId"] == "gemini-4-hydrogen"
        # The agent's own current thought level (from session/new) is what is reported.
        assert (await transport.get_effort())["current"] == "high"

    async def test_levels_come_from_the_agents_available_models(self, make_agy):
        carbon = await _start(make_agy(model="gemini-4-carbon"))
        assert (await carbon.get_effort())["levels"] == ["low", "medium", "high"]

        hydrogen = await _start(make_agy(model="gemini-4-hydrogen"))
        effort = await hydrogen.get_effort()
        assert effort["levels"] == ["low", "medium", "high", "xhigh"]
        assert effort["mutable"] is True

    async def test_an_effort_the_model_lacks_fails_the_start_before_anything_is_sent(
        self, make_agy, tmp_path
    ):
        transport = make_agy(model="gemini-4-carbon", reasoning_effort="xhigh")

        with pytest.raises(ValueError, match="Unsupported effort 'xhigh'. Available: low, medium"):
            await _start(transport)

        assert _sent(tmp_path, "session/set_model") == []

    async def test_an_unknown_model_fails_the_start_with_agys_own_message(self, make_agy, tmp_path):
        transport = make_agy(model="gemini-9-bogus")

        with pytest.raises(AntigravityError, match="Unknown model ID: gemini-9-bogus"):
            await _start(transport)

        assert transport._process is None
        assert _sent(tmp_path, "session/set_mode") == []

    async def test_a_mid_session_effort_change_sets_the_new_composite_id(self, make_agy, tmp_path):
        transport = await _start(make_agy(model="gemini-4-neon", reasoning_effort="low"))

        await transport.send_control("set_effort", effort="xhigh")

        ids = [p["modelId"] for p in _sent(tmp_path, "session/set_model")]
        assert ids == ["gemini-4-neon-low", "gemini-4-neon-xhigh"]
        assert (await transport.get_effort())["current"] == "xhigh"

    async def test_an_unsupported_mid_session_effort_raises_and_sends_nothing(
        self, make_agy, tmp_path
    ):
        transport = await _start(make_agy(model="gemini-4-carbon", reasoning_effort="low"))

        with pytest.raises(ValueError, match="Unsupported effort"):
            await transport.send_control("set_effort", effort="xhigh")

        assert len(_sent(tmp_path, "session/set_model")) == 1
        assert (await transport.get_effort())["current"] == "low"

    async def test_a_mid_session_model_change_keeps_the_effort_when_the_model_has_it(
        self, make_agy, tmp_path
    ):
        transport = await _start(make_agy(model="gemini-4-neon", reasoning_effort="medium"))

        await transport.send_control("set_model", model="gemini-4-hydrogen")

        ids = [p["modelId"] for p in _sent(tmp_path, "session/set_model")]
        assert ids == ["gemini-4-neon-medium", "gemini-4-hydrogen-medium"]
        assert transport.model == "gemini-4-hydrogen"

    async def test_a_model_change_keeps_the_effort_only_where_the_model_has_it(
        self, make_agy, tmp_path
    ):
        transport = await _start(make_agy(model="gemini-4-neon", reasoning_effort="xhigh"))

        # Carbon has no xhigh: the base id is sent and agy keeps its own level for it.
        await transport.send_control("set_model", model="gemini-4-carbon")
        assert _sent(tmp_path, "session/set_model")[-1]["modelId"] == "gemini-4-carbon"
        assert transport.model == "gemini-4-carbon"
        # An explicit effort the model lacks is still refused before anything is sent.
        with pytest.raises(ValueError, match="Unsupported effort 'xhigh'"):
            await transport.send_control("set_model", model="gemini-4-carbon", effort="xhigh")
        # With an effort the new model has, the change goes through.
        await transport.send_control("set_model", model="gemini-4-carbon", effort="high")
        assert _sent(tmp_path, "session/set_model")[-1]["modelId"] == "gemini-4-carbon-high"

    async def test_levels_do_not_depend_on_the_model_agy_has_current(self, make_agy, tmp_path):
        # agy drops xhigh from thought_level while Carbon is current, and the current model
        # persists in the home; Neon must still be startable at xhigh.
        transport = await _start(
            make_agy(
                model="gemini-4-neon",
                reasoning_effort="xhigh",
                fake_config={"offered_levels": ["low", "medium", "high"]},
            )
        )

        assert _sent(tmp_path, "session/set_model")[-1]["modelId"] == "gemini-4-neon-xhigh"
        assert (await transport.get_effort())["levels"] == ["low", "medium", "high", "xhigh"]

    async def test_an_unknown_model_mid_session_raises_with_agys_message(self, make_agy):
        transport = await _start(make_agy())

        with pytest.raises(AntigravityError, match="Unknown model ID: nope"):
            await transport.send_control("set_model", model="nope")

        assert transport.model == "gemini-4-neon"

    async def test_a_config_option_update_keeps_the_current_effort_live(self, make_agy):
        transport = await _start(make_agy())

        transport._map_acp_update(
            {
                "sessionUpdate": "config_option_update",
                "configOptions": [
                    {
                        "id": "thought_level",
                        "category": "thought_level",
                        "currentValue": "medium",
                        "options": [{"value": "low"}, {"value": "medium"}],
                    }
                ],
            }
        )

        assert (await transport.get_effort())["current"] == "medium"


class TestPermissionsAndAuth:
    async def test_skip_permissions_sets_the_auto_mode_after_the_session_exists(
        self, make_agy, tmp_path
    ):
        await _start(make_agy(skip_permissions=True))

        methods = [m["method"] for m in _log(tmp_path) if "method" in m]
        assert methods.index("session/set_mode") > methods.index("session/new")
        assert _sent(tmp_path, "session/set_mode") == [
            {"sessionId": "agy-session-1", "modeId": "auto"}
        ]

    async def test_without_skip_permissions_the_mode_is_left_alone(self, make_agy, tmp_path):
        await _start(make_agy(skip_permissions=False))

        assert _sent(tmp_path, "session/set_mode") == []

    async def test_not_signed_in_raises_with_the_reconnect_message(self, make_agy, tmp_path):
        transport = make_agy(fake_config={"auth_required": True})

        with pytest.raises(AntigravityAuthRequiredError) as raised:
            await _start(transport)

        assert str(raised.value) == AUTH_REQUIRED_MESSAGE
        assert "Reconnect" in str(raised.value)
        assert "Settings → Integrations" in str(raised.value)
        # Nothing carried on after the refusal: no model, no mode, and a retryable start.
        assert _sent(tmp_path, "session/set_model") == []
        assert _sent(tmp_path, "session/set_mode") == []
        assert transport._process is None
        assert transport._starting is False


class TestPromptErrors:
    async def test_a_sign_in_revoked_mid_session_tells_the_user_to_reconnect(self, make_agy):
        transport = await _start(
            make_agy(
                fake_config={"prompt_error": {"code": -32000, "message": "Authentication required"}}
            )
        )
        events: list[dict] = []
        transport.on_event(lambda ev: events.append(ev))

        await transport.send_message("hello")

        [result] = _result_events(events)
        assert result["stop_reason"] == "error"
        assert result["is_error"] is True
        assert result["error"] == AUTH_REQUIRED_MESSAGE
        assert "Reconnect" in result["error"]
        assert transport.is_turn_active is False

    async def test_any_other_prompt_error_names_the_engine_and_the_code(self, make_agy):
        transport = await _start(
            make_agy(fake_config={"prompt_error": {"code": -32602, "message": "Invalid params"}})
        )
        events: list[dict] = []
        transport.on_event(lambda ev: events.append(ev))

        await transport.send_message("hello")

        [result] = _result_events(events)
        assert result["is_error"] is True
        assert (
            result["error"] == "Antigravity rejected the prompt: Invalid params (JSON-RPC -32602)"
        )


class TestTurns:
    async def test_a_turn_streams_text_and_ends_with_the_estimate_without_usage(self, make_agy):
        transport = await _start(make_agy())
        events: list[dict] = []
        transport.on_event(lambda ev: events.append(ev))

        await transport.send_message("hello")

        [result] = _result_events(events)
        assert result["stop_reason"] == "end_turn"
        usage = result["modelUsage"]["gemini-4-neon"]
        assert usage["inputTokens"] > 0 and usage["outputTokens"] > 0
        assert any(
            e.get("type") == "content_block_delta" and e["delta"].get("text") == "hi from agy"
            for e in events
        )

    async def test_usage_update_replaces_the_character_estimate(self, make_agy):
        usage_update = {
            "inputTokens": 1234,
            "outputTokens": 56,
            "thoughtTokens": 4,
            "cachedReadTokens": 10,
            "cachedWriteTokens": 2,
        }
        transport = await _start(make_agy(fake_config={"usage": usage_update}))
        events: list[dict] = []
        transport.on_event(lambda ev: events.append(ev))

        await transport.send_message("hello")

        [result] = _result_events(events)
        assert result["modelUsage"]["gemini-4-neon"] == {
            "inputTokens": 1234,
            "outputTokens": 60,
            "cacheReadInputTokens": 10,
            "cacheCreationInputTokens": 2,
        }
        # The count belongs to the turn that reported it and is not carried into the next.
        assert transport._turn_usage is None

    async def test_a_usage_update_without_token_counts_is_not_usage(self, make_agy):
        transport = await _start(make_agy(fake_config={"usage": {"used": 5000, "size": 200000}}))
        events: list[dict] = []
        transport.on_event(lambda ev: events.append(ev))

        await transport.send_message("hello")

        [result] = _result_events(events)
        assert result["modelUsage"]["gemini-4-neon"]["inputTokens"] >= 1
        assert transport._turn_usage is None

    async def test_tool_names_use_the_clis_own_label(self, make_agy):
        transport = await _start(make_agy())

        event = transport._map_acp_update(
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "t-1",
                "title": "Run command",
                "rawInput": {"command": "ls"},
            }
        )

        [block] = event["message"]["content"]
        assert (block["name"], block["id"]) == ("Run command", "t-1")
        bare = transport._map_acp_update({"sessionUpdate": "tool_call", "toolCallId": "t-2"})
        assert bare["message"]["content"][0]["name"] == "tool"
