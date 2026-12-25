"""LEX-3029: the voiceRunner as a full-tools runner (``claude_stream.full_tools``).

Full tools is the read-only runner without ``--tools ''``: strict MCP config,
dontAsk, every MCP server required at init, tool search off and no stdio
permission peer all stay, and ``--allowedTools`` names the built-ins first and
the MCP allowlist after them. With it off, nothing changes.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from skuld.broker import Broker
from skuld.config import SkuldSettings
from skuld.transports.persistent_subprocess import PersistentSubprocessTransport
from tests.test_skuld.test_voice_runner_delivery import Harness, fake_claude  # noqa: F401

PERSISTENT = "skuld.transports.persistent_subprocess.PersistentSubprocessTransport"
BUILTINS = ["Bash", "Read", "Edit", "Write", "Glob", "Grep", "WebFetch", "WebSearch", "Task"]
MCP_ALLOWLIST = ["mcp__lexi_runner__*", "mcp__forge__send_message"]
RUNNER_BASE = [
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
]


def _runner(tmp_path: Path, **kwargs) -> PersistentSubprocessTransport:
    return PersistentSubprocessTransport(
        str(tmp_path),
        model="claude-opus-5-5",
        reasoning_effort="medium",
        setting_sources="project,local",
        fallback_model="claude-sonnet-5-5",
        replay_user_messages=True,
        allowed_mcp_tools=MCP_ALLOWLIST,
        queued_delivery=True,
        **kwargs,
    )


class TestCommand:
    def test_full_tools_command(self, tmp_path: Path) -> None:
        command = _runner(
            tmp_path, full_tools=True, allowed_builtin_tools=BUILTINS
        )._build_command()
        assert command == [
            *RUNNER_BASE,
            "--tools",
            ",".join(BUILTINS),
            "--strict-mcp-config",
            "--permission-mode",
            "dontAsk",
            "--allowedTools",
            ",".join([*BUILTINS, *MCP_ALLOWLIST]),
        ]

    def test_off_is_the_read_only_command(self, tmp_path: Path) -> None:
        """Flag off: the exact LEX-3002 command, with or without builtins configured."""
        expected = [
            *RUNNER_BASE,
            "--tools",
            "",
            "--strict-mcp-config",
            "--permission-mode",
            "dontAsk",
            "--allowedTools",
            ",".join(MCP_ALLOWLIST),
        ]
        assert _runner(tmp_path, read_only_mcp_only=True)._build_command() == expected
        assert (
            _runner(
                tmp_path, read_only_mcp_only=True, allowed_builtin_tools=BUILTINS
            )._build_command()
            == expected
        )

    def test_full_tools_ignores_the_node_permission_settings(self, tmp_path: Path) -> None:
        """skip_permissions / ask_user_question / agent teams never reach a runner."""
        transport = _runner(
            tmp_path,
            full_tools=True,
            allowed_builtin_tools=BUILTINS,
            skip_permissions=True,
            claude_permission_mode="bypassPermissions",
            ask_user_question_enabled=True,
            agent_teams=True,
        )
        command = transport._build_command()
        assert command[command.index("--permission-mode") + 1] == "dontAsk"
        assert command.count("--permission-mode") == 1
        assert "--permission-prompt-tool" not in command
        assert transport._agent_teams is False

    def test_both_modes_are_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="exclusive"):
            _runner(
                tmp_path, read_only_mcp_only=True, full_tools=True, allowed_builtin_tools=BUILTINS
            )

    def test_full_tools_without_builtins_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="allowed_builtin_tools"):
            _runner(tmp_path, full_tools=True)


class TestSettings:
    def test_both_modes_are_refused(self) -> None:
        with pytest.raises(ValueError, match="exclusive"):
            SkuldSettings(
                claude_stream={
                    "read_only_mcp_only": True,
                    "full_tools": True,
                    "allowed_builtin_tools": ["Bash"],
                }
            )

    def test_full_tools_needs_builtins(self) -> None:
        with pytest.raises(ValueError, match="allowed_builtin_tools"):
            SkuldSettings(claude_stream={"full_tools": True})

    def test_a_transport_that_cannot_run_it_is_refused(self, tmp_path: Path) -> None:
        broker = Broker(
            settings=SkuldSettings(
                session={"id": "full-tools", "workspace_dir": str(tmp_path)},
                transport_adapter="skuld.transports.sdk.SDKTransport",
                forge_mcp={"enabled": False},
                claude_stream={"full_tools": True, "allowed_builtin_tools": ["Bash"]},
            )
        )
        with pytest.raises(ValueError, match="cannot run it"):
            broker._create_transport()

    def test_full_tools_runs_only_the_file_servers_and_forge(self, tmp_path: Path) -> None:
        (tmp_path / "lexi-runner.mcp.json").write_text(
            json.dumps({"mcpServers": {"lexi_runner": {"type": "stdio", "command": "node"}}})
        )
        broker = Broker(
            settings=SkuldSettings(
                session={"id": "full-tools", "workspace_dir": str(tmp_path)},
                mcp_servers=[{"name": "mimir", "type": "http", "url": "http://127.0.0.1:9/mcp"}],
                claude_stream={
                    "full_tools": True,
                    "allowed_builtin_tools": ["Bash"],
                    "mcp_config_file": "lexi-runner.mcp.json",
                },
            )
        )
        assert broker._effective_mcp_server_names() == ["lexi_runner", "forge"]


@pytest.mark.asyncio
async def test_full_tools_turn_completes_on_the_fake_cli(tmp_path, fake_claude):  # noqa: F811
    """Broker settings → transport → fake CLI: a turn runs, with the full-tools flags."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "lexi-runner.mcp.json").write_text(
        json.dumps({"mcpServers": {"lexi_runner": {"type": "stdio", "command": "/usr/bin/node"}}})
    )
    harness = Harness(
        tmp_path,
        fake_claude,
        session={
            "id": "voice-runner-full-tools",
            "workspace_dir": str(workspace),
            "model": "claude-opus-5-5",
            "reasoning_effort": "medium",
        },
        ask_user_question_enabled=True,
        claude_stream={
            "full_tools": True,
            "allowed_builtin_tools": BUILTINS,
            "allowed_mcp_tools": MCP_ALLOWLIST,
            "mcp_config_file": "lexi-runner.mcp.json",
            "setting_sources": "project,local",
            "fallback_model": "claude-sonnet-5-5",
            "replay_user_messages": True,
        },
    )
    try:
        await harness.start()
        await harness.send("TOOL 0.2 run uptime", "r-uptime")
        await harness.wait_for(lambda: harness.of_type("result"), 10, "the turn")
        assert harness.of_type("result")[0][1]["result"] == "done: TOOL 0.2 run uptime"
        assert harness.frames_of("user_delivered")
        assert not harness.frames_of("user_delivery_failed")
        recorded = json.loads((fake_claude / "argv.json").read_text())
        argv = recorded["argv"]
        assert argv[argv.index("--tools") + 1] == ",".join(BUILTINS)
        assert "--strict-mcp-config" in argv
        assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
        assert argv[argv.index("--allowedTools") + 1] == ",".join([*BUILTINS, *MCP_ALLOWLIST])
        assert recorded["env"]["ENABLE_TOOL_SEARCH"] == "false"
        assert recorded["env"]["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"
        mcp = json.loads(Path(argv[argv.index("--mcp-config") + 1]).read_text())["mcpServers"]
        assert set(mcp) == {"lexi_runner"}
        # No stdio permission peer: nothing can wait on a human answer.
        assert not [
            row for row in harness.stdin_lines() if row["line"].get("type") == "control_request"
        ]
    finally:
        await harness.stop()


# ---- LEX-3029 review round 1 ------------------------------------------------


class TestReviewRound1:
    """H1, M1, M2 and L1/L3: each test here fails at c55bf229c."""

    @pytest.mark.parametrize(
        "stream",
        [
            # H1: a built-in in the MCP list would widen --allowedTools.
            {"allowed_mcp_tools": ["mcp__lexi_runner__*", "Bash"]},
            {"allowed_mcp_tools": ["CronCreate"]},
            # L3: an mcp__ rule or a comma in the built-in list.
            {"allowed_builtin_tools": ["Bash", "mcp__forge__*"]},
            {"allowed_builtin_tools": ["Bash(git:*,rm:*)"]},
        ],
    )
    def test_settings_refuse_lists_that_widen_the_builtins(self, stream: dict) -> None:
        with pytest.raises(ValueError):
            SkuldSettings(
                claude_stream={
                    "full_tools": True,
                    "allowed_builtin_tools": ["Read"],
                    "allowed_mcp_tools": ["mcp__lexi_runner__*"],
                    **stream,
                }
            )

    def test_transport_refuses_a_builtin_in_the_mcp_list(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="only mcp__ rules"):
            PersistentSubprocessTransport(
                str(tmp_path),
                full_tools=True,
                allowed_builtin_tools=["Read"],
                allowed_mcp_tools=["mcp__lexi_runner__*", "Bash"],
            )

    def test_tools_names_exactly_the_listed_builtins(self, tmp_path: Path) -> None:
        """M1: --tools decides which built-ins exist; rule suffixes are stripped."""
        command = _runner(
            tmp_path,
            full_tools=True,
            allowed_builtin_tools=["Bash(git:*)", "Bash(ls:*)", "Read", "WebFetch(domain:x.y)"],
        )._build_command()
        assert command[command.index("--tools") + 1] == "Bash,Read,WebFetch"
        assert command[command.index("--allowedTools") + 1] == ",".join(
            ["Bash(git:*)", "Bash(ls:*)", "Read", "WebFetch(domain:x.y)", *MCP_ALLOWLIST]
        )

    @pytest.mark.asyncio
    async def test_spawn_env_disables_background_tasks(self, tmp_path: Path, monkeypatch) -> None:
        """M2 (a): no background task can start a turn nobody sent."""
        from tests.test_skuld.test_persistent_subprocess import _make_proc, _system_line

        envs = []

        async def fake_exec(*args, **kwargs):
            envs.append(kwargs["env"])
            return _make_proc([_system_line("s")])

        monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)
        full = _runner(tmp_path, full_tools=True, allowed_builtin_tools=BUILTINS)
        await full._spawn()
        await full.stop()
        read_only = _runner(tmp_path, read_only_mcp_only=True)
        await read_only._spawn()
        await read_only.stop()
        assert envs[0]["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"
        assert "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS" not in envs[1]

    def test_runner_shaped_spec_without_a_known_mode_is_refused(self) -> None:
        """L1: a newer Forge's mode this broker does not know never starts unrestricted."""
        with pytest.raises(ValueError, match="does not know the runner mode"):
            SkuldSettings(claude_stream={"allowed_mcp_tools": ["mcp__lexi_runner__*"]})


@pytest.mark.asyncio
async def test_an_unprompted_turn_is_credited_to_no_message(tmp_path, fake_claude):  # noqa: F811
    """M2 (b): a turn Claude starts by itself holds the queue; each result is its own."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    harness = Harness(
        tmp_path,
        fake_claude,
        session={"id": "voice-runner-unprompted", "workspace_dir": str(workspace)},
        claude_stream={
            "full_tools": True,
            "allowed_builtin_tools": BUILTINS,
            "replay_user_messages": True,
        },
    )

    def results() -> list[dict]:
        return [event for _, event in harness.of_type("result")]

    def background_started() -> bool:
        return any(
            block.get("text") == "background task finished"
            for _, event in harness.of_type("assistant")
            for block in (event.get("message") or {}).get("content") or []
        )

    try:
        await harness.start()
        await harness.send("BG 0.1 0.6 start the job", "r-a")
        await harness.wait_for(lambda: len(results()) == 1, 5, "A's result")
        await harness.wait_for(background_started, 5, "the unprompted turn")
        await harness.send("what is the time", "r-b")
        await harness.wait_for(lambda: len(results()) == 3, 10, "three results")
        first, unprompted, second = results()
        assert first["result"] == "done: BG 0.1 0.6 start the job"
        assert first["request_id"] == "r-a"
        assert unprompted["result"] == "background finished"
        assert "msg_id" not in unprompted and "request_id" not in unprompted
        assert second["result"] == "done: what is the time"
        assert second["request_id"] == "r-b"
        consumed = [event.get("request_id") for _, event in harness.of_type("user_consumed")]
        assert consumed == ["r-a", "r-b"]
    finally:
        await harness.stop()


# ---- LEX-3029 review round 2 ------------------------------------------------


def _assistant_texts(harness: Harness) -> list[str]:
    return [
        block.get("text")
        for _, event in harness.of_type("assistant")
        for block in (event.get("message") or {}).get("content") or []
        if block.get("type") == "text"
    ]


def _results(harness: Harness) -> list[dict]:
    return [event for _, event in harness.of_type("result")]


FULL_STREAM = {"full_tools": True, "allowed_builtin_tools": BUILTINS, "replay_user_messages": True}


class TestUnpromptedGuardScope:
    """C1: only full-tools runners hold the queue, and never for a subagent's frames."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stream", [{}, {"replay_user_messages": True}])
    async def test_normal_session_sends_during_a_background_subagent(
        self,
        tmp_path,
        fake_claude,  # noqa: F811
        stream,
    ) -> None:
        harness = Harness(tmp_path, fake_claude, claude_stream=stream)
        try:
            await harness.start()
            await harness.send("SUB 0.05 5 start a subagent", "r-a")
            await harness.wait_for(
                lambda: "subagent working" in _assistant_texts(harness), 5, "subagent frames"
            )
            await harness.send("second", "r-b")
            await harness.wait_for(lambda: len(_results(harness)) == 2, 2, "B's result")
            assert _results(harness)[1]["result"] == "done: second"
            assert _results(harness)[1]["request_id"] == "r-b"
        finally:
            await harness.stop()

    @pytest.mark.asyncio
    async def test_normal_session_writes_during_an_unprompted_turn_as_at_base(
        self,
        tmp_path,
        fake_claude,  # noqa: F811
    ) -> None:
        """No guard outside full tools: B is written at once, as LEX-3002 did."""
        harness = Harness(tmp_path, fake_claude, claude_stream={"replay_user_messages": True})
        try:
            await harness.start()
            await harness.send("BG 0.05 1.5 start the job", "r-a")
            await harness.wait_for(
                lambda: "background task finished" in _assistant_texts(harness), 5, "the turn"
            )
            await harness.send("second", "r-b")
            await harness.wait_for(lambda: len(harness.stdin_user_lines()) == 2, 1, "B written")
            assert harness.transport._unprompted_turn is False
        finally:
            await harness.stop()

    @pytest.mark.asyncio
    async def test_full_tools_subagent_frames_do_not_hold_the_queue(
        self,
        tmp_path,
        fake_claude,  # noqa: F811
    ) -> None:
        harness = Harness(tmp_path, fake_claude, claude_stream=FULL_STREAM)
        try:
            await harness.start()
            await harness.send("SUB 0.05 5 start a subagent", "r-a")
            await harness.wait_for(
                lambda: "subagent working" in _assistant_texts(harness), 5, "subagent frames"
            )
            assert harness.transport._unprompted_turn is False
            await harness.send("second", "r-b")
            await harness.wait_for(lambda: len(_results(harness)) == 2, 2, "B's result")
            assert _results(harness)[1]["request_id"] == "r-b"
        finally:
            await harness.stop()


class TestInterruptReachesAnUnpromptedTurn:
    """N2: an interrupt cancels a turn Claude started, and B then runs."""

    async def _held(self, harness: Harness) -> None:
        await harness.start()
        await harness.send("BG 0.1 600 x", "r-a")
        await harness.wait_for(
            lambda: "background task finished" in _assistant_texts(harness), 5, "the turn"
        )
        await harness.send("second", "r-b")
        await harness.settle_deliveries()
        assert harness.transport.is_turn_active is True
        assert len(harness.stdin_user_lines()) == 1, "B is held"

    def _interrupts(self, harness: Harness) -> list[dict]:
        return [
            row["line"]["request"]
            for row in harness.stdin_lines()
            if row["line"]["type"] == "control_request"
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("target", [{}, {"request_id": "r-b"}])
    async def test_interrupt_ends_it_and_b_runs(
        self,
        tmp_path,
        fake_claude,  # noqa: F811
        target,
    ) -> None:
        harness = Harness(tmp_path, fake_claude, claude_stream=FULL_STREAM)
        try:
            await self._held(harness)
            await harness.transport.interrupt(**target)
            await harness.wait_for(lambda: len(_results(harness)) == 3, 5, "B's result")
            assert self._interrupts(harness) == [{"subtype": "interrupt"}]
            _, cancelled, second = _results(harness)
            assert cancelled["subtype"] == "error_during_execution"
            assert "request_id" not in cancelled
            assert second["result"] == "done: second"
            assert second["request_id"] == "r-b"
        finally:
            await harness.stop()

    @pytest.mark.asyncio
    async def test_interrupt_naming_another_message_is_ignored(
        self,
        tmp_path,
        fake_claude,  # noqa: F811
    ) -> None:
        harness = Harness(tmp_path, fake_claude, claude_stream=FULL_STREAM)
        try:
            await self._held(harness)
            await harness.transport.interrupt(request_id="r-other")
            assert self._interrupts(harness) == []
            assert harness.of_type("interrupt_ignored")
        finally:
            await harness.stop()

    @pytest.mark.asyncio
    async def test_a_missed_result_restarts_claude_and_b_runs(
        self,
        tmp_path,
        fake_claude,  # noqa: F811
        monkeypatch,
    ) -> None:
        monkeypatch.setenv("FAKE_CLAUDE_SILENT_INTERRUPT", "1")
        harness = Harness(
            tmp_path,
            fake_claude,
            claude_stream={**FULL_STREAM, "interrupt_result_timeout_s": 0.3},
        )
        try:
            await self._held(harness)
            await harness.transport.interrupt()
            await harness.wait_for(lambda: len(_results(harness)) == 2, 10, "B's result")
            assert _results(harness)[1]["result"] == "done: second"
            assert _results(harness)[1]["request_id"] == "r-b"
            assert harness.transport.interrupt_watchdog_hits == 1
            pids = {row["pid"] for row in harness.stdin_user_lines()}
            assert len(pids) == 2, "B ran on the --resume replacement"
        finally:
            await harness.stop()


class TestRuleShapes:
    """N1 (a rule the CLI would split) and N3 ('default' is every built-in)."""

    @pytest.mark.parametrize(
        "stream",
        [
            {"allowed_mcp_tools": ["mcp__lexi_runner__* Bash"]},
            {"allowed_mcp_tools": ["mcp__lexi_runner__*\tBash"]},
            {"allowed_builtin_tools": ["Bash(git:*) Write"]},
            {"allowed_builtin_tools": ["default"]},
            {"allowed_builtin_tools": ["Read", "DEFAULT"]},
        ],
    )
    def test_settings_refuse_it(self, stream: dict) -> None:
        with pytest.raises(ValueError):
            SkuldSettings(
                claude_stream={
                    "full_tools": True,
                    "allowed_builtin_tools": ["Read"],
                    "allowed_mcp_tools": ["mcp__lexi_runner__*"],
                    **stream,
                }
            )

    def test_spaces_inside_parentheses_are_one_rule(self) -> None:
        settings = SkuldSettings(
            claude_stream={
                "full_tools": True,
                "allowed_builtin_tools": ["Bash(git status:*)", "Read"],
                "allowed_mcp_tools": ["mcp__ravn-tools__*", "mcp__forge__send_message"],
            }
        )
        assert settings.claude_stream.allowed_builtin_tools[0] == "Bash(git status:*)"

    def test_transport_refuses_it(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError):
            PersistentSubprocessTransport(
                str(tmp_path),
                full_tools=True,
                allowed_builtin_tools=["Read"],
                allowed_mcp_tools=["mcp__lexi_runner__* Bash"],
            )
