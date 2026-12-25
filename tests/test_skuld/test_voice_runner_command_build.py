"""LEX-3002: the command PersistentSubprocess builds, and every other transport unchanged.

The broker now hands every transport the ``claude_stream`` settings and
``queued_delivery``. A transport receives only the keyword arguments its
constructor declares, so the proof that tmux, SDK, Codex and the rest build
exactly as before is: every new argument a transport does receive carries that
parameter's own default value when ``claude_stream`` is left unset.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest

from niuu.utils import import_class
from skuld.broker import Broker
from skuld.config import SkuldSettings
from skuld.transports.mcp_config import mcp_servers_from_claude_config
from skuld.transports.persistent_subprocess import PersistentSubprocessTransport

NEW_KWARGS = {
    "read_only_mcp_only",
    "allowed_mcp_tools",
    "setting_sources",
    "fallback_model",
    "replay_user_messages",
    "control_timeout_s",
    "queued_delivery",
}
OTHER_TRANSPORTS = [
    "skuld.transports.tmux_interactive.TmuxInteractiveTransport",
    "skuld.transports.sdk.SDKTransport",
    "skuld.transports.subprocess.SubprocessTransport",
    "skuld.transports.codex_ws.CodexWebSocketTransport",
    "skuld.transports.codex.CodexSubprocessTransport",
    "skuld.transports.grok_build.GrokBuildSDKTransport",
    "skuld.transports.grok.GrokACPTransport",
    "skuld.transports.tmux_agy.TmuxAgyTransport",
]


def _broker(tmp_path: Path, adapter: str, **settings) -> Broker:
    session = settings.pop("session", {"id": "cmd-build", "workspace_dir": str(tmp_path)})
    return Broker(
        settings=SkuldSettings(
            session=session,
            transport_adapter=adapter,
            forge_mcp={"enabled": False},
            **settings,
        )
    )


@pytest.mark.parametrize("adapter", OTHER_TRANSPORTS)
def test_other_transports_receive_nothing_new(tmp_path: Path, adapter: str) -> None:
    cls = import_class(adapter)
    parameters = inspect.signature(cls).parameters
    kwargs = _broker(tmp_path, adapter)._build_transport_kwargs()
    received = {key: kwargs[key] for key in NEW_KWARGS if key in parameters}
    for key, value in received.items():
        default = parameters[key].default
        # allowed_mcp_tools defaults to None, which every transport reads as [].
        same = value == default or (default is None and value == [])
        assert same, f"{adapter} gets {key}={value!r}, its default is {default!r}"


def test_tmux_sessions_get_none_of_the_stream_settings(tmp_path: Path) -> None:
    adapter = "skuld.transports.tmux_interactive.TmuxInteractiveTransport"
    parameters = inspect.signature(import_class(adapter)).parameters
    assert not NEW_KWARGS & set(parameters)


def test_default_command_is_unchanged(tmp_path: Path) -> None:
    """No LEX-3002 option set: the exact command Ravn executors got before."""
    transport = PersistentSubprocessTransport(str(tmp_path), model="claude-opus-5-5")
    assert transport._build_command() == [
        "claude",
        "-p",
        "--output-format",
        "stream-json",
        "--input-format",
        "stream-json",
        "--verbose",
        "--model",
        "claude-opus-5-5",
    ]


def test_ravn_read_only_command_is_unchanged(tmp_path: Path) -> None:
    transport = PersistentSubprocessTransport(
        str(tmp_path),
        read_only_mcp_only=True,
        allowed_mcp_tools=["mcp__ravn-tools__*"],
    )
    assert transport._build_command() == [
        "claude",
        "-p",
        "--output-format",
        "stream-json",
        "--input-format",
        "stream-json",
        "--verbose",
        "--tools",
        "",
        "--strict-mcp-config",
        "--permission-mode",
        "dontAsk",
        "--allowedTools",
        "mcp__ravn-tools__*",
    ]


def test_voice_runner_command(tmp_path: Path) -> None:
    transport = PersistentSubprocessTransport(
        str(tmp_path),
        model="claude-opus-5-5",
        reasoning_effort="medium",
        setting_sources="project,local",
        fallback_model="claude-sonnet-5-5",
        replay_user_messages=True,
        read_only_mcp_only=True,
        allowed_mcp_tools=["mcp__lexi_runner__*", "mcp__forge__send_message"],
        queued_delivery=True,
    )
    assert transport._build_command() == [
        "claude",
        "-p",
        "--output-format",
        "stream-json",
        "--input-format",
        "stream-json",
        "--verbose",
        "--model",
        "claude-opus-5-5",
        "--effort",
        "medium",
        "--fallback-model",
        "claude-sonnet-5-5",
        "--setting-sources",
        "project,local",
        "--replay-user-messages",
        "--tools",
        "",
        "--strict-mcp-config",
        "--permission-mode",
        "dontAsk",
        "--allowedTools",
        "mcp__lexi_runner__*,mcp__forge__send_message",
    ]


def test_broker_builds_the_voice_runner_transport_from_its_settings(tmp_path: Path) -> None:
    broker = _broker(
        tmp_path,
        "skuld.transports.persistent_subprocess.PersistentSubprocessTransport",
        session={
            "id": "cmd-build",
            "workspace_dir": str(tmp_path),
            "model": "claude-opus-5-5",
            "reasoning_effort": "medium",
        },
        claude_stream={
            "read_only_mcp_only": True,
            "allowed_mcp_tools": ["mcp__lexi_runner__*", "mcp__forge__send_message"],
            "setting_sources": "project,local",
            "fallback_model": "claude-sonnet-5-5",
            "replay_user_messages": True,
        },
    )
    transport = broker._create_transport()
    assert isinstance(transport, PersistentSubprocessTransport)
    command = transport._build_command()
    for flag in (
        ["--effort", "medium"],
        ["--fallback-model", "claude-sonnet-5-5"],
        ["--setting-sources", "project,local"],
        ["--allowedTools", "mcp__lexi_runner__*,mcp__forge__send_message"],
    ):
        index = command.index(flag[0])
        assert command[index : index + 2] == flag
    assert "--replay-user-messages" in command
    assert transport.capabilities.queued_turns is True
    assert transport.capabilities.interrupt is True


class TestMcpConfigFile:
    def test_servers_are_read_with_their_names(self, tmp_path: Path) -> None:
        path = tmp_path / "lexi-runner.mcp.json"
        path.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "lexi_runner": {
                            "type": "stdio",
                            "command": "/usr/bin/node",
                            "args": ["mcp-main.js"],
                            "env": {"LEXI_RUNNER_CREDENTIAL_FILE": "/w/.runner-credential"},
                        }
                    }
                }
            )
        )
        assert mcp_servers_from_claude_config(path) == [
            {
                "name": "lexi_runner",
                "type": "stdio",
                "command": "/usr/bin/node",
                "args": ["mcp-main.js"],
                "env": {"LEXI_RUNNER_CREDENTIAL_FILE": "/w/.runner-credential"},
            }
        ]

    @pytest.mark.parametrize("content", [None, "not json", "{}", '{"mcpServers": {}}'])
    def test_a_configured_file_that_cannot_serve_fails(
        self, tmp_path: Path, content: str | None
    ) -> None:
        path = tmp_path / "lexi-runner.mcp.json"
        if content is not None:
            path.write_text(content)
        with pytest.raises(RuntimeError):
            mcp_servers_from_claude_config(path)

    def test_broker_adds_the_file_servers_to_forge_mcp(self, tmp_path: Path) -> None:
        (tmp_path / "lexi-runner.mcp.json").write_text(
            json.dumps({"mcpServers": {"lexi_runner": {"type": "stdio", "command": "node"}}})
        )
        broker = Broker(
            settings=SkuldSettings(
                session={"id": "cmd-build", "workspace_dir": str(tmp_path)},
                claude_stream={"mcp_config_file": "lexi-runner.mcp.json"},
            )
        )
        assert broker._effective_mcp_server_names() == ["lexi_runner", "forge"]

    def test_a_server_field_skuld_cannot_carry_is_refused(self, tmp_path: Path) -> None:
        """M6: a headersHelper would be dropped, starting the server without its auth."""
        path = tmp_path / "lexi-runner.mcp.json"
        path.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "remote": {
                            "type": "http",
                            "url": "https://mcp.example/mcp",
                            "headersHelper": "/usr/local/bin/mcp-auth",
                        }
                    }
                }
            )
        )
        with pytest.raises(RuntimeError, match="headersHelper"):
            mcp_servers_from_claude_config(path)

    def test_read_only_mode_runs_only_the_file_servers_and_forge(self, tmp_path: Path) -> None:
        """L3: node mcp_servers stay out of a read-only runner."""
        (tmp_path / "lexi-runner.mcp.json").write_text(
            json.dumps({"mcpServers": {"lexi_runner": {"type": "stdio", "command": "node"}}})
        )
        node_servers = [{"name": "mimir", "type": "http", "url": "http://127.0.0.1:9/mcp"}]
        read_only = Broker(
            settings=SkuldSettings(
                session={"id": "cmd-build", "workspace_dir": str(tmp_path)},
                mcp_servers=node_servers,
                claude_stream={
                    "read_only_mcp_only": True,
                    "mcp_config_file": "lexi-runner.mcp.json",
                },
            )
        )
        assert read_only._effective_mcp_server_names() == ["lexi_runner", "forge"]
        full = Broker(
            settings=SkuldSettings(
                session={"id": "cmd-build", "workspace_dir": str(tmp_path)},
                mcp_servers=node_servers,
                claude_stream={"mcp_config_file": "lexi-runner.mcp.json"},
            )
        )
        assert full._effective_mcp_server_names() == ["mimir", "lexi_runner", "forge"]

    def test_broker_without_the_file_setting_is_unchanged(self, tmp_path: Path) -> None:
        broker = Broker(
            settings=SkuldSettings(session={"id": "cmd-build", "workspace_dir": str(tmp_path)})
        )
        assert broker._effective_mcp_server_names() == ["forge"]


@pytest.mark.asyncio
async def test_read_only_mode_never_sends_initialize(tmp_path: Path, monkeypatch) -> None:
    """ask_user_question_enabled on a read-only session: no initialize (nothing is routed)."""
    from tests.test_skuld.test_persistent_subprocess import _make_proc, _system_line

    proc = _make_proc([_system_line("s")])
    spawned = []

    async def fake_exec(*args, **kwargs):
        spawned.append(kwargs["env"])
        return proc

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)
    transport = PersistentSubprocessTransport(
        str(tmp_path),
        read_only_mcp_only=True,
        ask_user_question_enabled=True,
    )
    await transport._spawn()
    await transport.stop()
    assert b"control_request" not in bytes(proc.stdin.buf)
    assert spawned[0]["ENABLE_TOOL_SEARCH"] == "false"
