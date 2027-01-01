"""Tests for the tmux-backed interactive Claude transport."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from skuld.delivery_errors import DeliveryNotAcceptedError
from skuld.transports.tmux_interactive import (
    TmuxInteractiveTransport,
    _PaneState,
    _TmuxResult,
)


class FakeTmuxInteractiveTransport(TmuxInteractiveTransport):
    """Tmux transport with an in-memory command runner for deterministic tests."""

    def __init__(self, workspace_dir: str, **kwargs: Any) -> None:
        super().__init__(
            workspace_dir=workspace_dir,
            session_id="test-session",
            model="claude-sonnet-4-6",
            turn_idle_timeout_s=0.05,
            turn_no_output_timeout_s=0.2,
            pane_poll_interval_s=999,
            frame_interval_s=0.01,
            **kwargs,
        )
        self.commands: list[tuple[tuple[str, ...], dict[str, str] | None]] = []
        self.loaded_buffers: list[str] = []
        self.session_exists = False
        # A running REPL shows its input prompt; tests that model a booting or
        # menu-showing pane override this.
        self.capture_stdout = "❯ "
        # What the pane shows once a message is pasted (a test of the post-paste screen
        # sets this; delivery itself first checks that the prompt is showing).
        self.capture_after_paste: str | None = None
        self.pane_lines = ["%1\t0\tmain\t1\tclaude\t200\t50\t2\t47"]
        # pane_id -> the pane's `#{pane_start_command}` (what `display-message` returns). Lets a
        # test give a teammate pane a real `--agent-name`; unmapped panes report an empty command.
        self.pane_start_commands: dict[str, str] = {}
        # SAFETY: redirect the socket dir + runtime root into the per-test workspace so the
        # periodic sweep loop started by start() can NEVER touch the real /tmp/skuld-tmux-* dir
        # or a live session's runtime dir on this box.
        self._socket_dir = Path(workspace_dir) / "fake-sockets"
        self._socket_path = self._socket_dir / f"{self._session_name}.sock"

    def _tmux_binary_exists(self) -> bool:
        return True

    async def handle_claude_hook(self, payload: dict[str, Any]) -> bool:
        handled = await super().handle_claude_hook(payload)
        # A permission card goes out once its live menu has been read (LEX-1950); tests
        # read the card right after the hook, as a client sees it a moment later.
        await self.permission_cards_sent()
        return handled

    async def permission_cards_sent(self) -> None:
        await asyncio.gather(*list(self._permission_cards))

    async def _run_socket_sweep_loop(self) -> None:
        # SAFETY: the periodic sweep is exercised directly via sweep_stale_sockets() in its own
        # unit test against a TEMP dir; the auto-started loop is a no-op in tests so start() never
        # sweeps anything real.
        return None

    async def _run_tmux(
        self,
        *args: str,
        check: bool = True,
        env: dict[str, str] | None = None,
    ) -> _TmuxResult:
        self.commands.append((args, env))
        command = args[0] if args else ""
        if command == "has-session":
            return _TmuxResult(0 if self.session_exists else 1)
        if command == "new-session":
            self.session_exists = True
            return _TmuxResult(0)
        if command == "list-panes":
            return _TmuxResult(0, "\n".join(self.pane_lines) + "\n")
        if command == "display-message":
            target = args[args.index("-t") + 1] if "-t" in args else ""
            return _TmuxResult(0, self.pane_start_commands.get(target, ""))
        if command == "load-buffer":
            self.loaded_buffers.append(Path(args[-1]).read_text(encoding="utf-8"))
            return _TmuxResult(0)
        if command == "paste-buffer" and self.capture_after_paste is not None:
            self.capture_stdout = self.capture_after_paste
        if command == "capture-pane":
            return _TmuxResult(0, self.capture_stdout)
        return _TmuxResult(0)


async def _collect_events(
    transport: TmuxInteractiveTransport,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []

    async def on_event(event: dict[str, Any]) -> None:
        events.append(event)

    transport.on_event(on_event)
    return events


async def _wait_until(predicate: Callable[[], bool], timeout: float = 1.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition was not met before timeout")


def _command_names(transport: FakeTmuxInteractiveTransport) -> list[str]:
    return [command[0][0] for command in transport.commands if command[0]]


@pytest.mark.asyncio
async def test_start_creates_session_emits_init_and_pane(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)

    await transport.start()

    names = _command_names(transport)
    assert "new-session" in names
    new_session = next(args for args, _ in transport.commands if args[0] == "new-session")
    assert "-c" in new_session
    assert str(tmp_path) in new_session
    assert "--" in new_session
    argv = new_session[new_session.index("--") + 1 :]
    assert argv[:2] == ("claude", "--model")
    assert argv[2] == "claude-sonnet-4-6"
    assert "--settings" in argv
    # Read the hook settings while the session is live — stop() removes the per-session runtime
    # dir (Epic I cleanup), so this read must happen before teardown.
    settings_path = Path(argv[argv.index("--settings") + 1])
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    assert "Stop" in settings["hooks"]
    assert "PreToolUse" in settings["hooks"]
    # MessageDisplay is ON by default with hook mode — it is the live channel for the
    # agent's intermediary prose (tools-only until Stop without it).
    assert "MessageDisplay" in settings["hooks"]

    await transport.stop()

    event_types = [event["type"] for event in events]
    assert "terminal_pane_opened" in event_types
    init = next(event for event in events if event["type"] == "system")
    assert init["subtype"] == "init"
    assert init["terminal"]["transport"] == "tmux_interactive"
    assert init["terminal"]["hook_endpoint"] == "http://127.0.0.1:8081/api/claude/hooks"
    assert any(command["name"] == "/compact" for command in init["slash_commands"])


@pytest.mark.asyncio
async def test_start_answers_the_cli_first_run_dialogs_in_its_config(
    tmp_path: Path, monkeypatch
) -> None:
    """A fresh sandbox has no CLI state; the REPL would sit on the onboarding,
    login, trust and bypass-permissions dialogs with nobody at the keyboard."""
    config_dir = tmp_path / "claude-config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    transport = FakeTmuxInteractiveTransport(str(workspace), skip_permissions=True)
    transport._socket_dir = tmp_path / "fake-sockets"
    transport._socket_path = transport._socket_dir / f"{transport._session_name}.sock"

    await transport.start()
    settings = json.loads(transport._hook_settings_path.read_text(encoding="utf-8"))
    await transport.stop()

    config = json.loads((config_dir / ".claude.json").read_text(encoding="utf-8"))
    assert config["hasCompletedOnboarding"] is True
    assert config["theme"] == "dark"
    assert config["projects"][str(workspace)]["hasTrustDialogAccepted"] is True
    assert not (config_dir / "settings.json").exists()
    assert settings["skipDangerousModePermissionPrompt"] is True


def test_prepare_claude_config_trusts_the_workspace_by_its_real_path(tmp_path: Path) -> None:
    """The CLI resolves links before it looks a folder up; on a Mac /var is one."""
    real = tmp_path / "private" / "ws"
    real.mkdir(parents=True)
    link = tmp_path / "var"
    link.symlink_to(tmp_path / "private")
    transport = FakeTmuxInteractiveTransport(str(link / "ws"), skip_permissions=False)

    transport._prepare_claude_config({"HOME": str(tmp_path)})

    config = json.loads((tmp_path / ".claude.json").read_text(encoding="utf-8"))
    assert config["projects"] == {os.path.realpath(real): {"hasTrustDialogAccepted": True}}


def test_prepare_claude_config_keeps_existing_state(tmp_path: Path) -> None:
    """An existing config (a persisted home, a later restart) keeps everything
    it had; only the dialog answers are added, and an unchanged file is left alone."""
    config_path = tmp_path / ".claude.json"
    config_path.write_text(
        json.dumps({"theme": "light", "userID": "u-1", "projects": {"/other": {"x": 1}}}),
        encoding="utf-8",
    )
    transport = FakeTmuxInteractiveTransport(str(tmp_path / "ws"), skip_permissions=False)
    env = {"HOME": str(tmp_path)}

    transport._prepare_claude_config(env)
    config = json.loads(config_path.read_text(encoding="utf-8"))
    assert config["theme"] == "light"
    assert config["userID"] == "u-1"
    assert config["projects"]["/other"] == {"x": 1}
    assert config["projects"][str(tmp_path / "ws")]["hasTrustDialogAccepted"] is True
    assert config["hasCompletedOnboarding"] is True
    # permissions are not bypassed, so no notice to acknowledge
    assert not (tmp_path / ".claude" / "settings.json").exists()

    stamp = config_path.stat().st_mtime_ns
    transport._prepare_claude_config(env)
    assert config_path.stat().st_mtime_ns == stamp


def test_prepare_claude_config_never_exposes_a_partial_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another session may read the config while this one rewrites it."""
    config_path = tmp_path / ".claude.json"
    config_path.write_text(json.dumps({"theme": "light"}), encoding="utf-8")
    config_path.chmod(0o600)
    seen_at_replace: list[dict] = []
    real_replace = os.replace

    def observing_replace(source, destination):
        seen_at_replace.append(json.loads(Path(destination).read_text(encoding="utf-8")))
        real_replace(source, destination)

    monkeypatch.setattr("skuld.transports.tmux_interactive.os.replace", observing_replace)
    transport = FakeTmuxInteractiveTransport(str(tmp_path / "ws"), skip_permissions=True)

    transport._prepare_claude_config({"HOME": str(tmp_path)})

    assert seen_at_replace == [{"theme": "light"}]
    written = json.loads(config_path.read_text(encoding="utf-8"))
    assert written["hasCompletedOnboarding"] is True
    assert written["theme"] == "light"
    assert config_path.stat().st_mode & 0o777 == 0o600
    assert [entry.name for entry in tmp_path.iterdir() if entry.name.endswith(".tmp")] == []


@pytest.mark.parametrize("hook_events_enabled,sdk_port", [(False, 0), (True, 8081)])
def test_prepare_claude_config_keeps_other_user_settings(
    tmp_path: Path, hook_events_enabled: bool, sdk_port: int
) -> None:
    settings_path = tmp_path / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    projected = tmp_path / "projected-settings.json"
    original = json.dumps({"model": "opus", "hooks": {}})
    projected.write_text(original, encoding="utf-8")
    projected.chmod(0o444)
    settings_path.symlink_to(projected)
    transport = FakeTmuxInteractiveTransport(
        str(tmp_path / "ws"),
        skip_permissions=True,
        sdk_port=sdk_port,
    )

    transport._hook_events_enabled = hook_events_enabled
    transport._prepare_claude_config({"HOME": str(tmp_path)})
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    assert settings == {"model": "opus", "hooks": {}}
    assert settings_path.is_symlink()
    assert projected.read_text() == original
    transport._write_hook_settings()
    argv = transport._interactive_argv()
    overlay = Path(argv[argv.index("--settings") + 1])
    assert json.loads(overlay.read_text())["skipDangerousModePermissionPrompt"] is True


@pytest.mark.asyncio
async def test_send_message_pastes_text_and_streams_turn(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    events = await _collect_events(transport)
    await transport.start()

    # Delivery is non-blocking: send_message returns once the text is typed into
    # the live CLI; the response streams + completes asynchronously.
    await transport.send_message("hello Claude")
    assert transport.is_turn_active

    transport.capture_stdout = "\n".join(
        [
            "❯ hello Claude",
            "",
            "✶ Gesticulating...",
            "● Claude says hi",
            "  with clean spacing",
            "",
            "❯ ",
        ]
    )
    await transport._handle_pane_output(  # noqa: SLF001 - direct event simulation
        transport._panes["%1"],  # noqa: SLF001
        b"\x1b[32mClaude says hi\x1b[0m\r\n",
    )
    # The watchdog detects terminal idle and finishes the turn on its own.
    await _wait_until(lambda: any(event["type"] == "result" for event in events))
    await transport.stop()

    command_names = _command_names(transport)
    assert "load-buffer" in command_names
    assert "paste-buffer" in command_names
    assert ("send-keys", "-t", "%1", "Enter") in [args for args, _ in transport.commands]

    event_types = [event["type"] for event in events]
    assert "terminal_frame" in event_types
    assert "terminal_output" not in event_types
    assert "assistant" in event_types
    assert "content_block_delta" in event_types
    result = next(event for event in events if event["type"] == "result")
    assert result["stop_reason"] == "terminal_idle"
    assert result["result"] == "Claude says hi\nwith clean spacing"


@pytest.mark.asyncio
async def test_paste_represses_enter_while_composer_still_holds_text(tmp_path: Path) -> None:
    """Submit-confirm: when the pane capture still shows the pasted text after Enter (the
    busy-TUI race that left steers typed-but-unsubmitted), Enter is re-pressed with backoff."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    await _collect_events(transport)
    await transport.start()

    def enter_count() -> int:
        return sum(
            1
            for args, _ in transport.commands
            if args and args[0] == "send-keys" and args[-1] == "Enter"
        )

    transport.capture_after_paste = "╭──────╮\n│ ❯ fix the fold bug please │\n╰──────╯\n"
    await transport.send_message("fix the fold bug please")
    # initial Enter + one retry per backoff hop (the fake composer never clears); the confirm
    # loop runs in the background so send_message itself stays non-blocking.
    expected = 1 + len(TmuxInteractiveTransport._SUBMIT_RETRY_DELAYS_S)
    await _wait_until(lambda: enter_count() == expected, timeout=5.0)
    await transport.stop()


@pytest.mark.asyncio
async def test_paste_confirm_never_presses_enter_into_open_menu(tmp_path: Path) -> None:
    """An open selection menu means an extra Enter would ANSWER it — the confirm loop must
    observe 'menu' and stand down, even though the composer text never visibly cleared."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    await _collect_events(transport)
    await transport.start()

    transport.capture_after_paste = "Do you want to proceed?\n❯ 1. Allow\n  2. Deny\n"
    await transport.send_message("run the migration")
    transport.capture_stdout = "Do you want to proceed?\n❯ 1. Allow\n  2. Deny\n"
    await asyncio.sleep(1.0)  # past the first two backoff hops
    enters = [
        args
        for args, _ in transport.commands
        if args and args[0] == "send-keys" and args[-1] == "Enter"
    ]
    assert len(enters) == 1  # the submit Enter only — no blind retry into the menu
    await transport.stop()


@pytest.mark.asyncio
async def test_paste_confirm_stops_after_composer_clears(tmp_path: Path) -> None:
    """The normal path: the composer cleared by the first observation → exactly one Enter."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    await _collect_events(transport)
    await transport.start()

    transport.capture_after_paste = "⏺ Working on it…\n"
    await transport.send_message("hello there")
    await asyncio.sleep(1.0)  # past the first two backoff hops
    enters = [
        args
        for args, _ in transport.commands
        if args and args[0] == "send-keys" and args[-1] == "Enter"
    ]
    assert len(enters) == 1
    await transport.stop()


@pytest.mark.asyncio
async def test_composer_state_treats_v2_1_history_echo_as_clear(tmp_path: Path) -> None:
    """Claude Code v2.1.x echoes the just-submitted turn back into the transcript with
    the same '❯ ' prefix the live composer uses. A plain substring search over the
    whole snapshot can't tell that echo apart from the message still sitting, unsent,
    in the composer — it used to read the echo as 'still typed' and spin Enter retries
    against a message Claude had already consumed (real incident: niuulabs/niuu,
    session d8210020-fad6-4459-b55a-91a0d4a355f9, 2026-09-26 23:41 and 23:49 UTC:
    'message may not have submitted' logged even though the pane already showed
    Claude's reply). The row(s) after our text tail settle it: an assistant row here
    proves Claude moved on."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    await transport.start()
    transport.capture_stdout = "\n".join(["❯ hello there", "", "● Here's what I see next."])
    target = transport._target_pane()  # noqa: SLF001 - direct unit test of the helper
    state = await transport._composer_state("hello there", target)  # noqa: SLF001
    assert state == "clear"
    await transport.stop()


@pytest.mark.asyncio
async def test_composer_state_still_holds_under_the_v2_1_idle_footer(tmp_path: Path) -> None:
    """Guard against over-fixing the history-echo case above: the v2.1.x idle status
    footer ('bypass permissions on (shift+tab to cycle) · ← for agents', replacing the
    older '? for shortcuts') sits directly under the live composer even when nothing
    has been submitted yet, and must not itself be mistaken for new turn activity."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    await transport.start()
    transport.capture_stdout = "\n".join(
        [
            "❯ hello there",
            "────────────────────────────────────────",
            "⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents",
        ]
    )
    target = transport._target_pane()  # noqa: SLF001
    state = await transport._composer_state("hello there", target)  # noqa: SLF001
    assert state == "holds"
    await transport.stop()


NUMBERED_MESSAGE = "1. Sand the faces before any glue.\n2. Prime them."
NUMBERED_COMPOSER = [
    "────────────────────────────────────────",
    "❯ 1. Sand the faces before any glue.",
    "  2. Prime them.",
    "────────────────────────────────────────",
    "⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents",
]


async def _composer_state_of(tmp_path: Path, screen: list[str], text: str) -> str:
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    await transport.start()
    transport.capture_stdout = "\n".join(screen)
    try:
        return await transport._composer_state(text, transport._target_pane())  # noqa: SLF001
    finally:
        await transport.stop()


@pytest.mark.asyncio
async def test_composer_state_holds_a_numbered_message_that_looks_like_a_menu(
    tmp_path: Path,
) -> None:
    """A message that starts "1. " sits in the composer as "❯ 1. …". It is our own
    text, not a menu: reading it as one stopped the Enter retries, so a steer pasted
    into a busy TUI stayed typed and was never sent."""
    assert await _composer_state_of(tmp_path, NUMBERED_COMPOSER, NUMBERED_MESSAGE) == "holds"


@pytest.mark.asyncio
async def test_composer_state_sees_a_menu_opened_below_a_numbered_message(
    tmp_path: Path,
) -> None:
    """Rows below the message's tail are never its own text, however they read."""
    screen = [
        "❯ 1. Sand the faces before any glue.",
        "  2. Prime them.",
        "",
        " Do you want to proceed?",
        " ❯ 1. Yes",
        "   2. No",
    ]
    assert await _composer_state_of(tmp_path, screen, NUMBERED_MESSAGE) == "menu"


@pytest.mark.asyncio
async def test_composer_state_sees_a_numbered_row_that_is_not_the_message(
    tmp_path: Path,
) -> None:
    """A numbered row above the composer that the message does not contain is a menu."""
    screen = [" ❯ 1. Allow", "   2. Deny", *NUMBERED_COMPOSER]
    assert await _composer_state_of(tmp_path, screen, NUMBERED_MESSAGE) == "menu"


@pytest.mark.asyncio
async def test_paste_represses_enter_for_a_numbered_message_still_in_the_composer(
    tmp_path: Path,
) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    await _collect_events(transport)
    await transport.start()

    def enter_count() -> int:
        return sum(
            1
            for args, _ in transport.commands
            if args and args[0] == "send-keys" and args[-1] == "Enter"
        )

    transport.capture_after_paste = "\n".join(NUMBERED_COMPOSER)
    await transport.send_message(NUMBERED_MESSAGE)
    expected = 1 + len(TmuxInteractiveTransport._SUBMIT_RETRY_DELAYS_S)
    await _wait_until(lambda: enter_count() == expected, timeout=5.0)
    await transport.stop()


@pytest.mark.asyncio
async def test_paste_confirm_stops_when_message_is_echoed_in_v2_1_history(
    tmp_path: Path,
) -> None:
    """End-to-end regression for the composer-echo false positive above: once Claude's
    reply has rendered below our echoed text, the confirm loop must not press Enter
    again."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    await _collect_events(transport)
    await transport.start()

    transport.capture_after_paste = "\n".join(["❯ hello there", "", "● Here's what I see next."])
    await transport.send_message("hello there")
    await asyncio.sleep(1.0)  # past every backoff hop
    enters = [
        args
        for args, _ in transport.commands
        if args and args[0] == "send-keys" and args[-1] == "Enter"
    ]
    assert len(enters) == 1  # the submit Enter only — no false retries into history
    await transport.stop()


@pytest.mark.asyncio
async def test_question_page_matches_strips_v2_1_panel_border(tmp_path: Path) -> None:
    """Claude Code v2.1.282 prefixes the active tab's question text with a dim '│ '
    left-gutter in a multi-question AskUserQuestion (tabs across the top, one per
    question, plus a Submit tab) — see the sanitised capture from niuulabs/niuu session
    d8210020-fad6-4459-b55a-91a0d4a355f9 (request tty-1-03824702). Before the
    `_strip_question_border` fix this stray glyph defeated the exact-text comparison in
    `_question_page_matches`, so `_wait_question_screen` never saw the first page as
    ready and answering failed forever with 'The live Claude menu does not match the
    pending question state'."""
    screen = "\n".join(
        [
            "←  ☐ Deck  ☐ Wall details  ☐ Roof & trim  ☐ Props  ✔ Submit  →",
            "",
            "│ How far should the deck wrap? Pick the option that best matches the photo.",
            "",
            "❯ 1. Front + right side (Recommended)",
            "     Matches the photo: L-shaped deck, rails on the side runs.",
            "  2. Front + both sides",
            "  3. All four sides",
            "  4. Type something.",
            "────────────────────────────────────────────────────────────────────────",
            "  5. Chat about this",
            "",
            "Enter to select · Tab/Arrow keys to navigate · Esc to cancel",
        ]
    )
    plan = {
        "text": "How far should the deck wrap? Pick the option that best matches the photo.",
        "labels": ["Front + right side (Recommended)", "Front + both sides", "All four sides"],
        "multi": False,
    }
    assert TmuxInteractiveTransport._question_page_matches(screen, plan) is True  # noqa: SLF001
    # And the older, non-tabbed rendering (no border) still matches — the strip is a
    # a no-op when there's nothing to strip.
    old_style = "\n".join(
        [
            "☐ Deck",
            "How far should the deck wrap? Pick the option that best matches the photo.",
            "❯ 1. Front + right side (Recommended)",
            "  2. Front + both sides",
            "  3. All four sides",
        ]
    )
    assert TmuxInteractiveTransport._question_page_matches(old_style, plan) is True  # noqa: SLF001


@pytest.mark.asyncio
async def test_terminal_controls_send_keys_input_and_resize(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    events = await _collect_events(transport)
    await transport.start()

    await transport.send_control("terminal_key", key="Up")
    await transport.send_control("terminal_input", data="/help", enter=True)
    await transport.send_control("terminal_resize", cols=120, rows=40)
    await transport.stop()

    commands = [args for args, _ in transport.commands]
    assert ("send-keys", "-t", "%1", "Up") in commands
    assert ("send-keys", "-t", "%1", "Enter") in commands
    assert ("resize-pane", "-t", "%1", "-x", "120", "-y", "40") in commands

    event_types = [event["type"] for event in events]
    assert "terminal_key_sent" in event_types
    assert "terminal_input_sent" in event_types
    assert "terminal_resized" in event_types


@pytest.mark.asyncio
async def test_terminal_input_strips_carriage_returns(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    events = await _collect_events(transport)
    await transport.start()

    await transport.send_control("terminal_input", data="first\r\nsecond\r", enter=False)
    await transport.stop()

    load_buffer = next(args for args, _ in transport.commands if args[0] == "load-buffer")
    input_path = Path(load_buffer[-1])
    assert not input_path.exists()
    input_event = next(event for event in events if event["type"] == "terminal_input_sent")
    assert input_event["bytes"] == len(b"first\nsecond")


@pytest.mark.asyncio
async def test_slash_command_control_pastes_terminal_input_without_chat_turn(
    tmp_path: Path,
) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    events = await _collect_events(transport)
    await transport.start()

    await transport.send_control(
        "slash_command",
        command="workflows",
        arguments="--all",
        pane_id="%1",
    )
    await transport.stop()

    assert "/workflows --all" in transport.loaded_buffers
    assert ("send-keys", "-t", "%1", "Enter") in [args for args, _ in transport.commands]
    assert any(event["type"] == "slash_command_sent" for event in events)
    assert not any(event["type"] == "assistant" for event in events)
    assert not any(event["type"] == "result" for event in events)


@pytest.mark.asyncio
async def test_discover_slash_commands_scrapes_terminal_menu(tmp_path: Path, monkeypatch) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    events = await _collect_events(transport)
    menu = "\n".join(
        [
            "❯ /",
            "────────────────",
            "/deep-research                [dynamic workflow] Deep research harness",
            "                              with wrapped details",
            "/workflows                    Browse running and completed workflows",
            "/compact                      Free up context",
        ]
    )
    send_key = transport._send_key_raw

    async def render_menu_on_probe(key, *, pane_id=None):
        await send_key(key, pane_id=pane_id)
        if key == "/":
            transport.capture_stdout = menu

    # The autocomplete menu renders after the discovery probe, not at startup.
    monkeypatch.setattr(transport, "_send_key_raw", render_menu_on_probe)
    await transport.start()

    commands = await transport.discover_slash_commands(refresh=True)
    await transport.stop()

    assert {(command["name"], command["kind"], command["source"]) for command in commands} >= {
        ("/deep-research", "workflow", "tmux_autocomplete"),
        ("/workflows", "command", "tmux_autocomplete"),
        ("/compact", "command", "tmux_autocomplete"),
    }
    deep_research = next(command for command in commands if command["name"] == "/deep-research")
    assert "wrapped details" in deep_research["description"]
    sent_keys = [args for args, _ in transport.commands if args and args[0] == "send-keys"]
    assert ("send-keys", "-t", "%1", "/") in sent_keys
    assert ("send-keys", "-t", "%1", "Down") in sent_keys
    assert any(event["type"] == "slash_commands" for event in events)


@pytest.mark.asyncio
async def test_slash_discovery_waits_for_menu_dismissal_before_clearing_input(
    tmp_path: Path, monkeypatch
) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    composer = ""
    menu_open = False

    def dismiss_menu() -> None:
        nonlocal menu_open
        menu_open = False

    async def send_key(key: str, *, pane_id: str | None = None) -> None:
        nonlocal composer, menu_open
        if key == "/":
            composer += key
            menu_open = True
        elif key == "Escape" and menu_open:
            asyncio.get_running_loop().call_later(transport._menu_poll_step_s / 2, dismiss_menu)
        elif key == "C-u" and not menu_open:
            composer = ""

    monkeypatch.setattr(transport, "_send_key_raw", send_key)
    await transport._discover_slash_commands_from_terminal()

    assert composer == ""


@pytest.mark.asyncio
async def test_refresh_panes_emits_transport_stopped_on_session_gone(tmp_path: Path) -> None:
    # When list-panes fails (tmux session vanished) the transport dies. It must emit
    # a one-shot transport_stopped so the broker can report the 'stopped' activity
    # state — and only ONCE across repeated watcher polls (the True->False edge).
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    events = await _collect_events(transport)
    transport._alive = True  # noqa: SLF001 - simulate a live session

    async def _list_panes_fails(*args: str, check: bool = True, env=None) -> _TmuxResult:
        if args and args[0] == "list-panes":
            return _TmuxResult(1)  # tmux session gone
        return _TmuxResult(0)

    transport._run_tmux = _list_panes_fails  # type: ignore[assignment]

    await transport._refresh_panes(emit_events=True)  # noqa: SLF001
    await transport._refresh_panes(emit_events=True)  # noqa: SLF001 - second poll, already dead

    stopped = [event for event in events if event["type"] == "transport_stopped"]
    assert len(stopped) == 1, "transport_stopped must fire exactly once on the death edge"
    assert stopped[0]["reason"] == "tmux_session_gone"
    assert transport.is_alive is False


@pytest.mark.asyncio
async def test_refresh_panes_emits_new_agent_team_pane(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    events = await _collect_events(transport)
    await transport.start()

    transport.pane_lines.append("%2\t1\tagent-1\t0\tclaude\t100\t40\t0\t0")
    await transport._refresh_panes(emit_events=True)  # noqa: SLF001 - direct pane simulation
    await transport.stop()

    opened = [event for event in events if event["type"] == "terminal_pane_opened"]
    assert {event["pane_id"] for event in opened} == {"%1", "%2"}
    assert any(event["window_name"] == "agent-1" for event in opened)
    pipe_targets = [
        args[2]
        for args, _ in transport.commands
        if len(args) >= 3 and args[0] == "pipe-pane" and args[1] == "-t"
    ]
    assert "%2" in pipe_targets


@pytest.mark.asyncio
async def test_pane_opened_forwards_pane_title(tmp_path: Path) -> None:
    # #{pane_title} rides along on terminal_pane_opened so the broker can name a teammate pane by a
    # real identity instead of the shared "main" window name. (11-field list-panes format.)
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    events = await _collect_events(transport)
    await transport.start()

    transport.pane_lines.append("%2\t1\tmain\t0\tclaude\t100\t40\t0\t0\t0\t\treviewer")
    await transport._refresh_panes(emit_events=True)  # noqa: SLF001 - direct pane simulation
    await transport.stop()

    opened = [e for e in events if e["type"] == "terminal_pane_opened" and e["pane_id"] == "%2"]
    assert opened and opened[0]["pane_title"] == "reviewer"


@pytest.mark.asyncio
async def test_refresh_panes_evicts_dead_pane(tmp_path: Path) -> None:
    # `remain-on-exit on` keeps an EXITED pane listed as a DEAD pane forever, so the vanish sweep
    # never fires. A dead pane must be treated as CLOSED: one terminal_pane_closed, then untracked.
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    events = await _collect_events(transport)
    await transport.start()

    # A live teammate pane opens...
    transport.pane_lines.append("%2\t1\tmain\t0\tclaude\t100\t40\t0\t0\t0\t")
    await transport._refresh_panes(emit_events=True)  # noqa: SLF001
    assert "%2" in transport._panes  # noqa: SLF001
    assert any(e["type"] == "terminal_pane_opened" and e["pane_id"] == "%2" for e in events)

    # ...then it exits and becomes a DEAD-but-listed pane (pane_dead=1).
    transport.pane_lines[-1] = "%2\t1\tmain\t0\tclaude\t100\t40\t0\t0\t1\t"
    await transport._refresh_panes(emit_events=True)  # noqa: SLF001
    # A second poll while it is still a dead corpse must NOT re-emit (idempotent).
    await transport._refresh_panes(emit_events=True)  # noqa: SLF001
    await transport.stop()

    closed = [e for e in events if e["type"] == "terminal_pane_closed" and e["pane_id"] == "%2"]
    assert len(closed) == 1, "a dead pane closes exactly once"
    assert "%2" not in transport._panes  # noqa: SLF001


@pytest.mark.asyncio
async def test_refresh_panes_ignores_pane_already_dead_on_first_sight(tmp_path: Path) -> None:
    # A pane that is already dead the first time we see it was never opened — it must never register
    # and must not emit an opened OR a closed event.
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    events = await _collect_events(transport)
    await transport.start()

    transport.pane_lines.append("%3\t2\tmain\t0\tclaude\t100\t40\t0\t0\t1\t")
    await transport._refresh_panes(emit_events=True)  # noqa: SLF001
    await transport.stop()

    assert "%3" not in transport._panes  # noqa: SLF001
    assert not any(e.get("pane_id") == "%3" for e in events if "pane" in e.get("type", ""))


# ──────────────────────────── teammate identity + finish signal ────────────────────────────


def test_parse_agent_name_extracts_from_start_command() -> None:
    parse = FakeTmuxInteractiveTransport._parse_agent_name  # noqa: SLF001
    teammate = (
        "env CLAUDECODE=1 /home/thor/.local/share/claude/versions/2.1.200 "
        "--agent-id card-explorer@session-a27e0dba --agent-name card-explorer "
        "--team-name session-a27e0dba --agent-type Explore --model opus"
    )
    assert parse(teammate) == "card-explorer"
    # `=` form + surrounding quotes are both handled.
    assert parse("x --agent-name=wa-audio-explorer --model opus") == "wa-audio-explorer"
    # The primary REPL has no `--agent-name`, so it is never a teammate.
    assert parse("claude --model claude-fable-5 --remote-control lexi --teammate-mode tmux") == ""
    assert parse("") == ""


@pytest.mark.asyncio
async def test_pane_opened_forwards_agent_name_from_start_command(tmp_path: Path) -> None:
    # A teammate pane's `--agent-name` (its authoritative identity) rides on terminal_pane_opened so
    # the broker names the row by the real teammate name instead of "main"/the claude version.
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    events = await _collect_events(transport)
    await transport.start()

    transport.pane_start_commands["%2"] = (
        "env CLAUDECODE=1 /home/thor/.local/share/claude/versions/2.1.200 "
        "--agent-name wa-audio-explorer --team-name session-a27 --agent-type Explore"
    )
    transport.pane_lines.append("%2\t1\tmain\t0\t2.1.200\t100\t40\t0\t0\t0\t")
    await transport._refresh_panes(emit_events=True)  # noqa: SLF001 - direct pane simulation
    await transport.stop()

    opened = [e for e in events if e["type"] == "terminal_pane_opened" and e["pane_id"] == "%2"]
    assert opened and opened[0]["agent_name"] == "wa-audio-explorer"
    assert transport._panes.get("%2") is None or True  # pane may be torn down by stop()


@pytest.mark.asyncio
async def test_teammate_idle_hook_evicts_teammate_by_pane(tmp_path: Path) -> None:
    """A TeammateIdle hook emits a `stopped` agent_update keyed by the teammate's PANE id (the
    registry key), resolved from teammate_name → the pane whose `--agent-name` matches."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    events = await _collect_events(transport)
    # A teammate pane is live and known to the transport (agent_name parsed from its start command).
    transport._panes["%4"] = _PaneState(  # noqa: SLF001
        pane_id="%4",
        pane_index="3",
        window_name="main",
        active=False,
        current_command="2.1.200",
        width=100,
        height=40,
        cursor_x=0,
        cursor_y=0,
        log_path=tmp_path / "4.log",
        agent_name="wa-audio-explorer",
    )

    handled = await transport.handle_claude_hook(
        {
            "hook_event_name": "TeammateIdle",
            "session_id": "teammate-session",
            "team_name": "session-a27e0dba",
            "teammate_name": "wa-audio-explorer",
            "agent_type": "Explore",
        }
    )

    assert handled is True
    stopped = [e for e in events if e["type"] == "agent_update" and e["action"] == "stopped"]
    assert len(stopped) == 1
    assert stopped[0]["agent"]["id"] == "%4"  # keyed by the PANE id so the broker pops the row
    assert stopped[0]["agent"]["kind"] == "teammate"
    assert stopped[0]["agent"]["name"] == "wa-audio-explorer"


@pytest.mark.asyncio
async def test_teammate_idle_without_matching_pane_is_harmless(tmp_path: Path) -> None:
    """If the teammate's pane is already gone (dead-pane eviction beat us), the stopped frame is
    keyed by name — a no-op pop on the broker, never an exception."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    events = await _collect_events(transport)

    await transport.handle_claude_hook(
        {"hook_event_name": "TeammateIdle", "teammate_name": "ghost-explorer"}
    )

    stopped = [e for e in events if e["type"] == "agent_update" and e["action"] == "stopped"]
    assert len(stopped) == 1
    assert stopped[0]["agent"]["id"] == "teammate:ghost-explorer"


@pytest.mark.asyncio
async def test_teammate_idle_without_name_is_ignored(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    events = await _collect_events(transport)
    await transport.handle_claude_hook({"hook_event_name": "TeammateIdle"})
    assert not [e for e in events if e["type"] == "agent_update"]


@pytest.mark.asyncio
async def test_dead_teammate_pane_emits_agent_stopped(tmp_path: Path) -> None:
    """Belt-and-suspenders: when a teammate pane dies/vanishes, an explicit `stopped` agent_update
    is emitted (not just terminal_pane_closed) so a LIVE client evicts the teammate immediately —
    the fallback for a dropped TeammateIdle."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    events = await _collect_events(transport)
    await transport.start()

    # A teammate pane opens (its --agent-name comes from the start command).
    transport.pane_start_commands["%2"] = "x --agent-name fold-fixer --agent-type Explore"
    transport.pane_lines.append("%2\t1\tmain\t0\t2.1.200\t100\t40\t0\t0\t0\t")
    await transport._refresh_panes(emit_events=True)  # noqa: SLF001
    assert transport._panes["%2"].agent_name == "fold-fixer"  # noqa: SLF001

    # …then its pane dies (pane_dead=1) — the teammate finished and its Claude exited.
    transport.pane_lines[-1] = "%2\t1\tmain\t0\t2.1.200\t100\t40\t0\t0\t1\t"
    await transport._refresh_panes(emit_events=True)  # noqa: SLF001
    await transport.stop()

    stopped = [
        e
        for e in events
        if e["type"] == "agent_update" and e["action"] == "stopped" and e["agent"]["id"] == "%2"
    ]
    assert len(stopped) == 1
    assert stopped[0]["agent"]["kind"] == "teammate"
    assert stopped[0]["agent"]["name"] == "fold-fixer"


@pytest.mark.asyncio
async def test_dead_primary_pane_emits_no_agent_stopped(tmp_path: Path) -> None:
    """The primary REPL pane has no --agent-name, so its close must NEVER emit a teammate stop."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    events = await _collect_events(transport)
    await transport.start()

    # Default pane %1 is the primary (no --agent-name resolved). Make it vanish.
    transport.pane_lines = []
    await transport._refresh_panes(emit_events=True)  # noqa: SLF001
    await transport.stop()

    assert not [e for e in events if e["type"] == "agent_update"]


@pytest.mark.asyncio
async def test_interrupt_finishes_active_turn(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    events = await _collect_events(transport)
    await transport.start()

    send_task = asyncio.create_task(transport.send_message("long task"))
    await _wait_until(lambda: transport.is_turn_active)
    await transport.send_control("interrupt")
    _ = await send_task
    await transport.stop()

    assert ("send-keys", "-t", "%1", "C-c") in [args for args, _ in transport.commands]
    result = next(event for event in events if event["type"] == "result")
    assert result["is_error"] is True
    assert result["stop_reason"] == "interrupted"


def test_capabilities_advertise_interactive_terminal_controls(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    caps = transport.capabilities

    assert caps.interrupt is True
    assert caps.slash_commands is True
    assert caps.steer is True
    assert caps.terminal_output is True
    assert caps.terminal_input is True
    assert caps.terminal_keys is True
    assert caps.terminal_resize is True
    assert caps.terminal_panes is True


@pytest.mark.integration
@pytest.mark.tmux
@pytest.mark.asyncio
async def test_real_tmux_smoke_with_fake_claude(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise real tmux plumbing without requiring Claude credentials."""
    if shutil.which("tmux") is None:
        pytest.skip("tmux is not installed")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_claude = bin_dir / "claude"
    fake_claude.write_text(
        """#!/usr/bin/env bash
printf 'Fake Claude ready\\n❯ \\n'
while IFS= read -r line; do
  printf 'assistant: %s\\n' "$line"
done
""",
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")

    transport = TmuxInteractiveTransport(
        workspace_dir=str(tmp_path),
        session_id=f"fake-{uuid.uuid4().hex}",
        turn_idle_timeout_s=0.1,
        turn_no_output_timeout_s=1.0,
        pane_poll_interval_s=30.0,
    )
    events = await _collect_events(transport)

    await transport.start()
    await transport.send_message("ping")
    # send_message is non-blocking: wait for the fake CLI to echo and the turn to
    # close (scraping the pane) before stop() tears the tmux session down — a bare
    # send→stop races the paste→echo→frame→result pipeline and is flaky per host.
    try:
        await _wait_until(
            lambda: any(
                event["type"] == "result" and "assistant: ping" in event.get("result", "")
                for event in events
            ),
            timeout=10.0,
        )
    finally:
        await transport.stop()

    terminal_frames = [
        "\n".join(event.get("rows", [])) for event in events if event["type"] == "terminal_frame"
    ]
    results = [event for event in events if event["type"] == "result"]
    assert any("assistant: ping" in frame for frame in terminal_frames)
    assert results
    assert "assistant: ping" in results[-1]["result"]


def test_extract_assistant_response_filters_claude_terminal_chrome() -> None:
    rows = [
        " ▐▛███▜▌   Claude Code v2.1.172",
        "❯ I want to learn about you, tell me 5 words about your dream",
        "✶ Gesticulating...",
        "⎿ Tip: Use /feedback to help us improve!",
        "● Five words about my dream:",
        "",
        "  Code, clarity, curiosity, craft, connection.",
        "* Lollygagging… (4s · ↓ 167 tokens)",
        "✻ Cogitated for 4s",
        "◉ xhigh · /effort",
        "❯ ",
        "? for shortcuts · ← for agents",
    ]

    assert (
        TmuxInteractiveTransport._extract_assistant_response(rows)  # noqa: SLF001
        == "Five words about my dream:\n\nCode, clarity, curiosity, craft, connection."
    )


@pytest.mark.asyncio
async def test_claude_stop_hook_emits_semantic_result(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)

    handled = await transport.handle_claude_hook(
        {
            "hook_event_name": "Stop",
            "session_id": "claude-session",
            "transcript_path": "/tmp/transcript.jsonl",
            "last_assistant_message": "Structured final answer.",
        }
    )

    assert handled is True
    assert [event["type"] for event in events] == [
        "claude_hook",
        "assistant",
        "result",
    ]
    assert events[1]["message"]["content"] == [{"type": "text", "text": "Structured final answer."}]
    assert events[2]["result"] == "Structured final answer."
    assert events[2]["metadata"]["source"] == "claude_hook"
    # BUG-2: a completed hook turn carries a best-effort usage estimate so message_count
    # advances (the broker's /usage path early-returns on an empty modelUsage).
    usage = events[2]["modelUsage"]
    assert usage, "completed turn must report non-empty modelUsage"
    out_tokens = next(iter(usage.values()))["outputTokens"]
    assert out_tokens >= 1


@pytest.mark.asyncio
async def test_message_display_hook_streams_interleaved_prose(tmp_path: Path) -> None:
    """MessageDisplay → a whole-message assistant frame MID-TURN, interleaved with the tool
    hooks — the live channel for the agent's 'normal messages' between tool calls."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)

    await transport.handle_claude_hook(
        {
            "hook_event_name": "MessageDisplay",
            "session_id": "claude-session",
            "turn_id": "turn-1",
            "message_id": "msg-1",
            "index": 0,
            "final": True,
            "delta": "Scanning the module now.",
        }
    )
    await transport.handle_claude_hook(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "swift test"},
            "tool_use_id": "tool-1",
        }
    )
    # A message displayed across TWO flushes → accumulated, ONE frame on the final flush.
    await transport.handle_claude_hook(
        {
            "hook_event_name": "MessageDisplay",
            "turn_id": "turn-1",
            "message_id": "msg-2",
            "index": 0,
            "final": False,
            "delta": "Found it —",
        }
    )
    assert not [
        e
        for e in events
        if e["type"] == "assistant"
        and any(b.get("text") == "Found it —" for b in e["message"]["content"])
    ], "a non-final flush must not emit"
    await transport.handle_claude_hook(
        {
            "hook_event_name": "MessageDisplay",
            "turn_id": "turn-1",
            "message_id": "msg-2",
            "index": 1,
            "final": True,
            "delta": "patching.",
        }
    )
    # A TUI re-display of the SAME message must not duplicate the segment.
    await transport.handle_claude_hook(
        {
            "hook_event_name": "MessageDisplay",
            "turn_id": "turn-1",
            "message_id": "msg-2",
            "index": 0,
            "final": True,
            "delta": "Found it —\npatching.",
        }
    )

    assistants = [e for e in events if e["type"] == "assistant"]
    texts = [
        block["text"]
        for e in assistants
        for block in e["message"]["content"]
        if block.get("type") == "text"
    ]
    assert texts == ["Scanning the module now.", "Found it —\npatching."]
    # Ordering: prose frame → tool_use frame → prose frame (interleaved, not batched at Stop).
    kinds = [
        ("tool" if any(b.get("type") == "tool_use" for b in e["message"]["content"]) else "text")
        for e in assistants
    ]
    assert kinds == ["text", "tool", "text"]
    assert transport.is_turn_active  # prose alone marks the semantic turn started


@pytest.mark.asyncio
async def test_stop_hook_skips_final_message_already_streamed_via_display(
    tmp_path: Path,
) -> None:
    """The Stop twin guard: when MessageDisplay already streamed the final message, Stop
    must not emit the same prose a second time — but the result frame still carries it."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)

    await transport.handle_claude_hook(
        {
            "hook_event_name": "MessageDisplay",
            "message_id": "msg-9",
            "final": True,
            "delta": "All done — tests green.",
        }
    )
    await transport.handle_claude_hook(
        {
            "hook_event_name": "Stop",
            "last_assistant_message": "All done — tests green.",
        }
    )

    assistants = [e for e in events if e["type"] == "assistant"]
    assert len(assistants) == 1  # the MessageDisplay emission only
    result = next(e for e in events if e["type"] == "result")
    assert result["result"] == "All done — tests green."


@pytest.mark.asyncio
async def test_late_display_flush_after_stop_drops_result_echo(tmp_path: Path) -> None:
    """Fast turn cycle (verified live): the final MessageDisplay flush can land AFTER the
    Stop hook. The result already carried that text, so the late echo must be dropped —
    no twin assistant frame, and no phantom turn opened."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)

    await transport.handle_claude_hook(
        {"hook_event_name": "UserPromptSubmit", "prompt": "quick one"}
    )
    await transport.handle_claude_hook(
        {"hook_event_name": "Stop", "last_assistant_message": "quick answer"}
    )
    assert not transport.is_turn_active
    frames_after_stop = len(events)

    await transport.handle_claude_hook(
        {
            "hook_event_name": "MessageDisplay",
            "message_id": "late-1",
            "final": True,
            "delta": "quick answer",
        }
    )
    assert not transport.is_turn_active, "a late display echo must not open a phantom turn"
    late = [e for e in events[frames_after_stop:] if e["type"] == "assistant"]
    assert not late, "the result already carried this text — no twin frame"


@pytest.mark.asyncio
async def test_message_display_hook_drops_sidechain_prose(tmp_path: Path) -> None:
    """Subagent (sidechain) prose has no main-flow anchor — it must not interleave."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)

    await transport.handle_claude_hook(
        {
            "hook_event_name": "MessageDisplay",
            "is_sidechain": True,
            "message_id": "sub-1",
            "final": True,
            "delta": "subagent chatter",
        }
    )
    assert not [e for e in events if e["type"] == "assistant"]


def test_remote_control_on_by_default_adds_flag(tmp_path: Path, monkeypatch) -> None:
    # Hybrid sessions: Remote Control is ON by default so a Forge tmux session is also
    # drivable from claude.ai/code + phone (label = the friendly Forge session name).
    monkeypatch.setenv("SKULD__SESSION__NAME", "lexi-presentation")
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    argv = transport._interactive_argv()
    assert "--remote-control" in argv
    assert argv[argv.index("--remote-control") + 1] == "lexi-presentation"


def test_remote_control_disabled_by_setting(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), tmux_remote_control=False)
    assert "--remote-control" not in transport._interactive_argv()


def test_remote_control_force_off_under_api_key_auth(tmp_path: Path) -> None:
    # API-key auth can't register a session to the claude.ai account, and would block on
    # the interactive "use this API key?" chooser — so RC must auto-disable there even if
    # explicitly requested, to never wedge session startup.
    transport = FakeTmuxInteractiveTransport(
        str(tmp_path), tmux_remote_control=True, claude_auth="api_key"
    )
    assert "--remote-control" not in transport._interactive_argv()


@pytest.mark.asyncio
async def test_deliver_user_text_raises_when_send_lock_is_wedged(tmp_path: Path) -> None:
    # BUG-3: after a WS crash/reconnect a wedged prior delivery used to hold the send
    # lock forever, so every later steering message blocked SILENTLY ("I type and nothing
    # happens"). The bounded acquire must now raise a clear error the broker turns into a
    # user_delivery_failed instead of hanging.
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    transport._alive = True
    transport._deliver_timeout_s = 0.05
    await transport._send_lock.acquire()  # simulate a stuck prior delivery
    try:
        with pytest.raises(RuntimeError, match="busy"):
            await transport._deliver_user_text("please steer the session")
    finally:
        transport._send_lock.release()
    # the lock is reusable once the wedged holder releases — no permanent deadlock
    assert not transport._send_lock.locked()


@pytest.mark.asyncio
async def test_estimate_model_usage_is_nonzero_and_keyed_by_model(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    usage = transport._estimate_model_usage(in_chars=40, out_chars=80)
    bucket = usage["claude-sonnet-4-6"]
    assert bucket["inputTokens"] == 10
    assert bucket["outputTokens"] == 20
    # never zero, even for a one-character turn -> guarantees the +1 advance
    tiny = transport._estimate_model_usage(in_chars=0, out_chars=1)
    assert next(iter(tiny.values()))["outputTokens"] >= 1


@pytest.mark.asyncio
async def test_claude_stop_hook_empty_message_keeps_empty_usage(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)

    await transport.handle_claude_hook(
        {
            "hook_event_name": "Stop",
            "session_id": "claude-session",
            "transcript_path": "/tmp/transcript.jsonl",
            "last_assistant_message": "   ",
        }
    )
    results = [e for e in events if e["type"] == "result"]
    assert results, "Stop hook should still emit a result frame"
    # empty content -> {} so the broker does NOT count a phantom turn
    assert results[-1]["modelUsage"] == {}


@pytest.mark.asyncio
async def test_claude_tool_hooks_emit_sdk_shaped_tool_events(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)

    await transport.handle_claude_hook(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_use_id": "tool-1",
            "tool_input": {"command": "npm test"},
        }
    )
    await transport.handle_claude_hook(
        {
            "hook_event_name": "PostToolUse",
            "tool_use_id": "tool-1",
            "tool_response": {"stdout": "ok", "stderr": "", "interrupted": False},
        }
    )

    assistant = next(event for event in events if event["type"] == "assistant")
    result = next(event for event in events if event["type"] == "user")
    assert assistant["message"]["content"][0] == {
        "type": "tool_use",
        "id": "tool-1",
        "name": "Bash",
        "input": {"command": "npm test"},
    }
    assert result["message"]["content"][0]["type"] == "tool_result"
    assert result["message"]["content"][0]["tool_use_id"] == "tool-1"


@pytest.mark.asyncio
async def test_subagent_tool_hooks_carry_parent_attribution(tmp_path: Path) -> None:
    """Subagent inner tool hooks carry parent_tool_use_id/agent_id; main-agent tools do not.

    Whole-truth unification: this is what lets iOS nest a subagent's work under the agent. A
    Task BLOCKS its parent, so every NON-Task hook between the Task PreToolUse and its
    PostToolUse belongs to that subagent (the active-subagent stack top). Main-agent frames
    stay byte-identical (no keys).
    """
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)

    # 1) Task tool spawns a subagent (registers it + pushes the active-subagent stack).
    await transport.handle_claude_hook(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Task",
            "tool_use_id": "task-1",
            "tool_input": {"description": "Review the diff", "subagent_type": "code-reviewer"},
        }
    )
    # 2) The subagent runs its own tool — must nest under task-1.
    await transport.handle_claude_hook(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Grep",
            "tool_use_id": "child-1",
            "tool_input": {"pattern": "foo"},
        }
    )
    await transport.handle_claude_hook(
        {
            "hook_event_name": "PostToolUse",
            "tool_use_id": "child-1",
            "tool_response": {"stdout": "match", "stderr": "", "interrupted": False},
        }
    )
    # 3) The Task finishes (pops the stack).
    await transport.handle_claude_hook(
        {
            "hook_event_name": "PostToolUse",
            "tool_use_id": "task-1",
            "tool_response": {"stdout": "done", "stderr": "", "interrupted": False},
        }
    )
    # 4) A main-agent tool AFTER the subagent finished — no attribution.
    await transport.handle_claude_hook(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_use_id": "main-2",
            "tool_input": {"command": "ls"},
        }
    )

    by_id = {
        e["message"]["content"][0]["id"]: e["message"]["content"][0]
        for e in events
        if e["type"] == "assistant" and e["message"]["content"][0].get("type") == "tool_use"
    }
    # The Task's OWN tool_use is a main-agent action -> no parent.
    assert "parent_tool_use_id" not in by_id["task-1"]
    # The subagent's inner tool nests under the Task id.
    assert by_id["child-1"]["parent_tool_use_id"] == "task-1"
    assert by_id["child-1"]["agent_id"] == "task-1"
    # A main-agent tool after the subagent finished carries NO attribution (byte-identical frame).
    assert "parent_tool_use_id" not in by_id["main-2"]
    assert "agent_id" not in by_id["main-2"]
    # The child's tool_result also nests under the Task id.
    child_result = next(
        e["message"]["content"][0]
        for e in events
        if e["type"] == "user" and e["message"]["content"][0].get("tool_use_id") == "child-1"
    )
    assert child_result["parent_tool_use_id"] == "task-1"


@pytest.mark.asyncio
async def test_hook_enabled_turn_completes_on_stop_not_terminal_idle(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)
    await transport.start()

    # Non-blocking delivery — the turn is tracked but send_message returns.
    await transport.send_message("hello")
    assert transport.is_turn_active
    await transport._handle_pane_output(  # noqa: SLF001
        transport._panes["%1"],  # noqa: SLF001
        b"terminal redraw\n",
    )
    # In hook mode the terminal-idle watchdog must NOT end the turn; only the
    # Stop hook does. Wait past the idle timeout and confirm the turn is alive.
    await asyncio.sleep(0.08)
    assert transport.is_turn_active
    assert not any(event["type"] == "result" for event in events)

    await transport.handle_claude_hook(
        {
            "hook_event_name": "Stop",
            "last_assistant_message": "done from hook",
        }
    )
    await _wait_until(lambda: not transport.is_turn_active)
    await transport.stop()

    assert any(
        event["type"] == "result" and event["result"] == "done from hook" for event in events
    )


@pytest.mark.asyncio
async def test_queued_prompt_after_teammate_stop_recovers_native_idle(tmp_path: Path) -> None:
    """Recorded live: a worker's late Stop precedes a follow-up with no Stop."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)
    transport._claude_native_session_id = "main-native-session"
    fixture = Path(__file__).parents[1] / "fixtures/forge-live/claude-queued-idle.json"
    hooks = json.loads(fixture.read_text())
    try:
        for hook in hooks:
            await transport.handle_claude_hook(hook)
        results = [e for e in events if e["type"] == "result"]
        assert len(results) == 2  # Old worker notification, then the actual follow-up.
        assert results[-1]["stop_reason"] == "native_idle"
        assert "FORGE_RECOVERED" in results[-1]["result"]
        assert "FORGE_DONE:" in results[-1]["result"]
        assert not transport.is_turn_active
        # A retried notification or a delayed Stop cannot commit the answer twice.
        await transport.handle_claude_hook(hooks[-1])
        await transport.handle_claude_hook(
            {
                **hooks[-1],
                "hook_event_name": "Stop",
                "last_assistant_message": results[-1]["result"],
            }
        )
        assert len([e for e in events if e["type"] == "result"]) == 2
    finally:
        await transport.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "obstacle", ["foreign_prompt", "no_prompt", "child", "partial", "tool", "question", "queued"]
)
async def test_native_idle_requires_matching_finished_main_display(
    tmp_path: Path, obstacle: str
) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)
    transport._claude_native_session_id = "main"
    try:
        await transport.handle_claude_hook(
            {
                "hook_event_name": "MessageDisplay",
                "session_id": "main",
                "prompt_id": "p",
                "message_id": "m",
                "delta": "Public answer",
                "final": True,
            }
        )
        idle = {
            "hook_event_name": "Notification",
            "notification_type": "idle_prompt",
            "session_id": "main",
            "prompt_id": "p",
        }
        if obstacle == "foreign_prompt":
            idle["prompt_id"] = "old"
        elif obstacle == "no_prompt":
            idle.pop("prompt_id")
        elif obstacle == "child":
            idle["session_id"] = "worker"
        elif obstacle == "partial":
            await transport.handle_claude_hook(
                {
                    "hook_event_name": "MessageDisplay",
                    "message_id": "new",
                    "delta": "still writing",
                    "final": False,
                }
            )
        elif obstacle == "tool":
            await transport.handle_claude_hook(
                {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_use_id": "tool"}
            )
        elif obstacle == "question":
            transport._pending_tty_prompts["question"] = {"answer_in_flight": True}
        elif obstacle == "queued":
            transport._pending_prompt_correlations.append(("next", None, "next request"))
        await transport.handle_claude_hook(idle)
        assert not any(e["type"] == "result" for e in events)
        assert transport.is_turn_active
    finally:
        await transport.stop()


@pytest.mark.asyncio
async def test_native_work_after_stop_rearms_completion_watchdog(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)
    try:
        await transport.handle_claude_hook(
            {"hook_event_name": "UserPromptSubmit", "prompt": "first"}
        )
        previous = transport._turn_done
        await transport.handle_claude_hook(
            {"hook_event_name": "Stop", "last_assistant_message": "first done"}
        )
        transport._stop_grace_s = 0.01
        await transport.handle_claude_hook(
            {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_use_id": "next"}
        )
        assert transport._turn_done is not previous
        await _wait_until(lambda: any(e.get("stop_reason") == "stop_missing" for e in events))
        assert not transport.is_turn_active
    finally:
        await transport.stop()


@pytest.mark.asyncio
async def test_an_idle_prompt_menu_never_ends_the_turn(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)
    try:
        transport._stop_grace_s = 0.4
        await transport.handle_claude_hook(
            {"hook_event_name": "UserPromptSubmit", "prompt": "review the diff"}
        )
        await transport.handle_claude_hook(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "AskUserQuestion",
                "tool_use_id": "ask",
                "tool_input": {
                    "questions": [
                        {
                            "question": "Deliver how?",
                            "header": "Delivery",
                            "options": [{"label": "Folio"}, {"label": "Tarball"}],
                            "multiSelect": False,
                        }
                    ]
                },
            }
        )
        [rid] = list(transport._pending_tty_prompts)
        await asyncio.sleep(1.2)  # three times the grace, with the pane showing no work
        assert transport.is_turn_active
        assert rid in transport._pending_tty_prompts
        assert not any(e["type"] in {"result", "ask_user_resolved"} for e in events)

        transport._pending_tty_prompts.clear()  # answered: idle time counts again
        resumed = time.monotonic()
        await _wait_until(lambda: any(e.get("stop_reason") == "stop_missing" for e in events))
        assert time.monotonic() - resumed >= 0.2  # the wait never counted as idle time
        assert not transport.is_turn_active
    finally:
        await transport.stop()


@pytest.mark.asyncio
async def test_capabilities_advertise_native_steering(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    caps = transport.capabilities
    assert caps.steer is True
    assert caps.steering_mode == "native"


@pytest.mark.asyncio
async def test_send_message_is_non_blocking(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    await _collect_events(transport)
    await transport.start()

    # Must return promptly even though the turn is still running (hook mode:
    # only the Stop hook ends it). Old behavior blocked here for the whole turn.
    await asyncio.wait_for(transport.send_message("hello"), timeout=0.5)
    assert transport.is_turn_active
    await transport.stop()


@pytest.mark.asyncio
async def test_mid_turn_message_steers_without_stopping_turn(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)
    await transport.start()

    await transport.send_message("first")
    assert transport.is_turn_active
    pastes_before = sum(1 for args, _ in transport.commands if args[0] == "paste-buffer")

    # A second message mid-turn is real steering: it types into the live CLI and
    # must NOT emit a result / finish the running turn (no disruptive restart).
    await transport.send_control("steer", content="actually do X instead")

    assert transport.is_turn_active
    assert not any(event["type"] == "result" for event in events)
    pastes_after = sum(1 for args, _ in transport.commands if args[0] == "paste-buffer")
    assert pastes_after == pastes_before + 1
    await transport.stop()


# ──────────────────── CLI-mode questions bridge (2026-06-21) ────────────────────
#
# The tmux transport surfaces TTY permission gates + the AskUserQuestion tool as a structured
# `ask_user_question` (so a remote client reuses its existing answer card), and translates the
# structured `ask_user_answer` back into the pane keystroke that drives the live menu.


def _ask_user_questions(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [e for e in events if e.get("type") == "ask_user_question"]


def _send_keys(transport: FakeTmuxInteractiveTransport) -> list[str]:
    """The key arguments of every `tmux send-keys` issued (in order)."""
    return [args[-1] for args, _ in transport.commands if args and args[0] == "send-keys"]


_PERMISSION_MENU = "\n".join(
    [
        "Do you want to proceed?",
        "❯ 1. Yes",
        "  2. Yes, and don't ask again for Bash commands",
        "  3. No, and tell Claude what to do differently (esc)",
        "",
    ]
)


@pytest.mark.asyncio
async def test_permission_hook_surfaces_structured_ask_user_question(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    events = await _collect_events(transport)
    await transport.start()

    await transport.handle_claude_hook(
        {
            "hook_event_name": "PermissionRequest",
            "tool_name": "Bash",
            "tool_input": {"command": "npm test"},
            "permission_suggestions": [],
        }
    )

    # The advisory frame still fires AND a structured ask_user_question is surfaced.
    assert any(e.get("type") == "claude_permission_request" for e in events)
    questions = _ask_user_questions(events)
    assert len(questions) == 1
    q = questions[0]
    assert q["event_type"] == "ask_user_question"  # flips the broker to awaiting_input
    assert q["request_id"]
    opts = [o["label"] for o in q["questions"][0]["options"]]
    assert opts == ["Allow", "Allow & don't ask again", "Deny"]
    assert "npm test" in q["questions"][0]["question"]
    await transport.stop()


@pytest.mark.asyncio
async def test_answer_allow_presses_first_menu_digit(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    events = await _collect_events(transport)
    await transport.start()
    transport.capture_stdout = _PERMISSION_MENU

    await transport.handle_claude_hook(
        {
            "hook_event_name": "PermissionRequest",
            "tool_name": "Bash",
            "tool_input": {"command": "ls"},
        }
    )
    rid = _ask_user_questions(events)[0]["request_id"]

    await transport.send_control("ask_user_answer", request_id=rid, answers=[{"answer": "Allow"}])

    assert _send_keys(transport)[-1] == "1"  # affirmative row
    assert any(e.get("type") == "ask_user_resolved" and e["request_id"] == rid for e in events)
    await transport.stop()


@pytest.mark.asyncio
async def test_answer_allow_always_matches_dont_ask_row(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    events = await _collect_events(transport)
    await transport.start()
    transport.capture_stdout = _PERMISSION_MENU

    await transport.handle_claude_hook(
        {
            "hook_event_name": "PermissionRequest",
            "tool_name": "Bash",
            "tool_input": {"command": "ls"},
        }
    )
    rid = _ask_user_questions(events)[0]["request_id"]

    await transport.send_control(
        "ask_user_answer", request_id=rid, answers=[{"answer": "Allow & don't ask again"}]
    )
    assert _send_keys(transport)[-1] == "2"  # the "…don't ask again" row
    await transport.stop()


@pytest.mark.asyncio
async def test_answer_deny_presses_escape(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    events = await _collect_events(transport)
    await transport.start()
    transport.capture_stdout = _PERMISSION_MENU

    await transport.handle_claude_hook(
        {
            "hook_event_name": "PermissionRequest",
            "tool_name": "Bash",
            "tool_input": {"command": "ls"},
        }
    )
    rid = _ask_user_questions(events)[0]["request_id"]

    await transport.send_control("ask_user_answer", request_id=rid, answers=[{"answer": "Deny"}])
    assert _send_keys(transport)[-1] == "Escape"  # universal cancel
    await transport.stop()


@pytest.mark.asyncio
async def test_ask_user_question_tool_surfaces_and_answers(tmp_path: Path) -> None:
    from tests.test_skuld.test_tmux_native_question_consumption import (
        NATIVE_ID,
        TOOL_ID,
        NativeQuestionTransport,
    )

    transport = NativeQuestionTransport(str(tmp_path))
    events = await _collect_events(transport)
    await transport.start()
    transport.capture_stdout = "\n".join(
        ["☐ Database", "Which DB?", "❯ 1. Postgres", "  2. SQLite", ""]
    )

    questions = [
        {
            "header": "Database",
            "question": "Which DB?",
            "options": [{"label": "Postgres"}, {"label": "SQLite"}],
            "multiSelect": False,
        }
    ]
    await transport.handle_claude_hook(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "AskUserQuestion",
            "tool_input": {"questions": questions},
            "session_id": NATIVE_ID,
            "tool_use_id": TOOL_ID,
            "transcript_path": str(transport.native_path),
        }
    )

    surfaced = _ask_user_questions(events)
    assert len(surfaced) == 1
    assert surfaced[0]["questions"] == questions  # pass-through of the agent's options
    rid = surfaced[0]["request_id"]
    # The tool_use is still emitted for the transcript.
    assert any(
        e.get("type") == "assistant"
        and any(b.get("name") == "AskUserQuestion" for b in e["message"]["content"])
        for e in events
    )

    transport.steps.append(("2", "❯\n"))
    transport.consumed = {"answers": {"Which DB?": "SQLite"}}
    await transport.send_control("ask_user_answer", request_id=rid, answers=[{"answer": "SQLite"}])
    keys = _send_keys(transport)
    assert keys == ["2"]  # Native selection commits on its digit, then exact result proves it.
    await transport.stop()


@pytest.mark.asyncio
async def test_turn_end_flushes_uncorrelated_steer_to_active(tmp_path: Path) -> None:
    """The CLI batches queued steers into ONE UserPromptSubmit — the later message never
    fires its own hook and used to strand at steering_state=pending forever. The turn-end
    flush emits its consumed signal so the broker flips the bubble."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)
    await transport.start()

    await transport.send_message("first steer", msg_id="m-1")
    await transport.send_message("second steer", msg_id="m-2")
    # Claude consumed the FIRST via its own UserPromptSubmit hook…
    await transport.handle_claude_hook(
        {"hook_event_name": "UserPromptSubmit", "prompt": "first steer"}
    )
    # …but batched/absorbed the second (no per-message hook). Then the turn stops.
    await transport.handle_claude_hook(
        {"hook_event_name": "Stop", "last_assistant_message": "did both"}
    )

    submitted = [e for e in events if e["type"] == "terminal_prompt_submitted"]
    assert [e.get("msg_id") for e in submitted] == ["m-1", "m-2"]
    assert submitted[1]["metadata"]["source"] == "turn_boundary_flush"
    await transport.stop()


@pytest.mark.asyncio
async def test_correlated_prompt_captures_claude_native_session_id(tmp_path: Path) -> None:
    """Resume-id fix (2026-07-13): ``cli_session_id`` used to report the TMUX NAME — a
    restart passed it to ``claude --resume`` and silently lost the conversation. A
    CORRELATED UserPromptSubmit (a prompt WE pasted into the main pane) provably belongs
    to the main conversation, so its ``session_id`` is claude's native resume-capable id.
    Uncorrelated prompts (teammate/subagent claude processes share this hook endpoint and
    POST their OWN ids) must NOT capture."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    await _collect_events(transport)
    await transport.start()
    assert transport.session_id is None

    # Uncorrelated prompt (a teammate pane's own hook) — no capture.
    await transport.handle_claude_hook(
        {
            "hook_event_name": "UserPromptSubmit",
            "prompt": "not ours",
            "session_id": "11111111-2222-3333-4444-555555555555",
        }
    )
    assert transport.session_id is None

    # Correlated prompt (we pasted it) — capture claude's native id.
    await transport.send_message("do the thing", msg_id="m-1")
    await transport.handle_claude_hook(
        {
            "hook_event_name": "UserPromptSubmit",
            "prompt": "do the thing",
            "session_id": "502f0634-1dc7-4bdb-9520-68f80c008cca",
        }
    )
    assert transport.session_id == "502f0634-1dc7-4bdb-9520-68f80c008cca"
    await transport.stop()


_NATIVE_ID = "502f0634-1dc7-4bdb-9520-68f80c008cca"


async def _capture_conversation(transport: FakeTmuxInteractiveTransport, transcript: Path) -> None:
    await transport.send_message("do the thing", msg_id="m-1")
    await transport.handle_claude_hook(
        {
            "hook_event_name": "UserPromptSubmit",
            "prompt": "do the thing",
            "session_id": _NATIVE_ID,
            "transcript_path": str(transcript),
        }
    )


def _launched_argv(transport: FakeTmuxInteractiveTransport) -> tuple[str, ...]:
    new_session = next(args for args, _ in transport.commands if args[0] == "new-session")
    return new_session[new_session.index("--") + 1 :]


@pytest.mark.asyncio
async def test_claude_started_after_a_crash_resumes_the_captured_conversation(
    tmp_path: Path,
) -> None:
    """Atlas engine, 2026-11-24: the container was OOM-killed four times and each new
    Claude opened an empty conversation, because only the launch's resume id was ever
    resumed. The captured conversation is saved and the next transport resumes it."""
    transcript = tmp_path / "conversation.jsonl"
    transcript.write_text("{}\n", encoding="utf-8")
    first = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    await _collect_events(first)
    await first.start()
    await _capture_conversation(first, transcript)
    await first.stop()

    after_crash = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8082)
    assert after_crash.session_id == _NATIVE_ID
    await _collect_events(after_crash)
    await after_crash.start()
    argv = _launched_argv(after_crash)
    assert argv[argv.index("--resume") + 1] == _NATIVE_ID
    await after_crash.stop()


@pytest.mark.asyncio
async def test_restart_in_the_same_broker_resumes_the_captured_conversation(
    tmp_path: Path,
) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    await _collect_events(transport)
    await transport.start()
    await _capture_conversation(transport, tmp_path / "conversation.jsonl")

    argv = transport._interactive_argv()
    assert argv[argv.index("--resume") + 1] == _NATIVE_ID

    # The same conversation on the next prompt is not written again.
    state = transport._conversation_state_path
    state.write_text(json.dumps({"session_id": "marker"}), encoding="utf-8")
    transport._save_conversation(_NATIVE_ID, str(tmp_path / "conversation.jsonl"))
    assert json.loads(state.read_text(encoding="utf-8")) == {"session_id": "marker"}
    await transport.stop()


def test_saved_conversation_wins_over_the_launch_resume_id(tmp_path: Path) -> None:
    """A container restart repeats the launch, whose id is older than the saved one."""
    state = tmp_path / ".skuld" / "tmux-interactive" / "skuld-test-session.conversation.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"session_id": _NATIVE_ID}), encoding="utf-8")
    launched = "7f1f0c55-0000-4000-8000-000000000001"

    transport = FakeTmuxInteractiveTransport(str(tmp_path), resume_session_id=launched)

    argv = transport._interactive_argv()
    assert argv[argv.index("--resume") + 1] == _NATIVE_ID


def test_launch_resume_id_opens_an_imported_conversation(tmp_path: Path) -> None:
    imported = "7f1f0c55-0000-4000-8000-000000000001"
    transport = FakeTmuxInteractiveTransport(str(tmp_path), resume_session_id=imported)

    argv = transport._interactive_argv()
    assert argv[argv.index("--resume") + 1] == imported


@pytest.mark.asyncio
@pytest.mark.parametrize("launched", ["", _NATIVE_ID])
async def test_saved_conversation_without_its_transcript_starts_fresh_and_is_degraded(
    tmp_path: Path, launched: str
) -> None:
    """Claude deletes old transcripts itself; ``--resume`` of a missing one exits the
    pane, so the session starts a new conversation and says so loudly."""
    from niuu import cap_telemetry

    cap_telemetry.reset_cap_hits()
    first = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    await _collect_events(first)
    await first.start()
    await _capture_conversation(first, tmp_path / "gone.jsonl")
    await first.stop()

    after = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8082, resume_session_id=launched)
    await _collect_events(after)
    await after.start()

    assert "--resume" not in _launched_argv(after)
    assert after.session_id is None
    assert cap_telemetry.degraded_counts()["skuld.tmux.resume"] == 1
    assert not after._conversation_state_path.exists()
    await after.stop()


def test_unreadable_saved_conversation_raises_naming_the_file(tmp_path: Path) -> None:
    state = tmp_path / ".skuld" / "tmux-interactive" / "skuld-test-session.conversation.json"
    state.parent.mkdir(parents=True)
    state.write_text("{not json", encoding="utf-8")

    with pytest.raises(RuntimeError, match="conversation.json cannot be read"):
        FakeTmuxInteractiveTransport(str(tmp_path))


@pytest.mark.asyncio
async def test_pasted_content_wrapped_prompt_still_correlates(tmp_path: Path) -> None:
    """Regression from a live valhalla session (Smidja/Dvalin, skuld image
    dev-1ae47c7a5, Claude Code CLI v2.1.282): a multi-line/long message delivered
    via tmux paste is echoed back by ``UserPromptSubmit`` wrapped in that CLI
    version's new ``<pasted_content id="...">...</pasted_content id="...">``
    markup (visible in the session's own transcript jsonl), e.g.::

        \\n\\n<pasted_content id="e274">\\nA highly detailed 1900s blacksmith
        shop. ...\\nModel id: blacksmith-shop\\n</pasted_content id="e274">\\n

    ``_match_prompt_correlation`` only collapses whitespace (``_normalize_prompt``)
    before comparing against the exact text we pasted, so the wrapper tags make
    the strings permanently unequal. ``_claude_native_session_id`` is then NEVER
    captured for the rest of the session, so every later ``AskUserQuestion`` fails
    ``_question_native_identity`` and answering it raises
    ``ControlRecoveryError("This question has no verifiable native tool identity")``
    (reproduced live: skuld-31d63b02-ea47-44e8-9357-220f5cdebc0f, request_id
    tty-1-93075cc2). This must correlate exactly like an unwrapped echo does.
    """
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    await _collect_events(transport)
    await transport.start()
    assert transport.session_id is None

    delivered = (
        "A highly detailed 1900s blacksmith shop. It will need to be detailed to "
        "perfection with the idea of producting this as a craftman kit in the "
        "future so interior and exterior details matter, construction realism "
        "matters, so framing and such needs to be excellent.\n\n"
        "Reference images for this model: "
        "405e9b10-965d-4c24-9ecf-4b96be42d811.png (list_references / "
        "get_reference).\n\nModel id: blacksmith-shop"
    )
    await transport.send_message(delivered, msg_id="m-1")
    await transport.handle_claude_hook(
        {
            "hook_event_name": "UserPromptSubmit",
            "prompt": f'\n\n<pasted_content id="e274">\n{delivered}\n</pasted_content id="e274">\n',
            "session_id": "f0ad66c4-6fc0-45fb-bbcb-16a59c278222",
        }
    )
    assert transport.session_id == "f0ad66c4-6fc0-45fb-bbcb-16a59c278222", (
        "a prompt echoed back wrapped in Claude Code v2.1.282's <pasted_content> "
        "markup must still correlate to the message skuld delivered"
    )
    await transport.stop()


@pytest.mark.asyncio
async def test_a_message_without_ids_still_captures_the_native_session(
    tmp_path: Path,
) -> None:
    """Regression from a Work runner session (gtc-web-sdk, 30 Sep 2026): a session
    started with an initial prompt and never messaged again. A message
    pasted without a msg_id/request_id, so the matched correlation looked like "no
    match", the native id was never captured, every AskUserQuestion failed
    ``ControlRecoveryError("This question has no verifiable native tool identity")``,
    and a terminal answer could not retire the card (awaiting_input stuck)."""
    native = "5d3a6d7c-1f3b-4f7e-9d0e-2b1a4c6e8f00"
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)
    await transport.start()
    await transport.send_message("Review the GTC web SDK.")
    await transport.handle_claude_hook(
        {
            "hook_event_name": "UserPromptSubmit",
            "prompt": "Review the GTC web SDK.",
            "session_id": native,
        }
    )
    assert transport.session_id == native

    questions = [
        {
            "question": "Which SDK target first?",
            "header": "Target",
            "options": [{"label": "Web"}, {"label": "Node"}],
            "multiSelect": False,
        }
    ]
    await transport.handle_claude_hook(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "AskUserQuestion",
            "tool_use_id": "toolu_ask",
            "session_id": native,
            "tool_input": {"questions": questions},
        }
    )
    [pending] = transport._pending_tty_prompts.values()
    assert pending["native_tool_use_id"] == "toolu_ask"
    assert pending["native_session_id"] == native

    # Answered in the terminal: the native completion retires the card.
    await transport.handle_claude_hook(
        {
            "hook_event_name": "PostToolUse",
            "tool_name": "AskUserQuestion",
            "tool_use_id": "toolu_ask",
            "session_id": native,
            "tool_response": {"answers": {"Which SDK target first?": "Web"}},
        }
    )
    assert not transport._pending_tty_prompts
    assert any(e.get("type") == "ask_user_resolved" for e in events)
    await transport.stop()


_NATIVE = "5d3a6d7c-1f3b-4f7e-9d0e-2b1a4c6e8f00"
_ASKED = [
    {
        "question": "Which SDK target first?",
        "header": "Target",
        "options": [{"label": "Web"}, {"label": "Node"}],
        "multiSelect": False,
    }
]


@pytest.mark.asyncio
async def test_permission_card_binds_to_its_tool_and_closes_when_the_tool_runs(
    tmp_path: Path,
) -> None:
    """Regression (gtc-web-sdk, 30 Sep): PermissionRequest carries no tool_use_id, so an
    allowed "Read" card stayed open for 38 minutes, until the turn ended."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)
    transport._claude_native_session_id = _NATIVE
    read = {"file_path": "/work/K3-stream-b.png"}
    await transport.handle_claude_hook(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Read",
            "tool_input": read,
            "tool_use_id": "toolu_read",
            "session_id": _NATIVE,
        }
    )
    await transport.handle_claude_hook(
        {
            "hook_event_name": "PermissionRequest",
            "tool_name": "Read",
            "tool_input": read,
            "session_id": _NATIVE,
        }
    )
    [rid] = list(transport._pending_tty_prompts)
    assert transport._pending_tty_prompts[rid]["native_tool_use_id"] == "toolu_read"
    await transport.handle_claude_hook(
        {
            "hook_event_name": "PostToolUse",
            "tool_name": "Read",
            "tool_input": read,
            "tool_use_id": "toolu_read",
            "session_id": _NATIVE,
            "tool_response": {},
        }
    )
    assert not transport._pending_tty_prompts
    resolved = [e for e in events if e.get("type") == "ask_user_resolved"]
    assert [(e["request_id"], e["decision"]) for e in resolved] == [(rid, "completed_elsewhere")]


@pytest.mark.asyncio
async def test_a_subagent_tool_never_binds_a_main_pane_permission(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    await _collect_events(transport)
    transport._claude_native_session_id = _NATIVE
    read = {"file_path": "/work/a.png"}
    await transport.handle_claude_hook(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Read",
            "tool_input": read,
            "tool_use_id": "toolu_child",
            "session_id": _NATIVE,
            "agent_id": "sub-1",
        }
    )
    await transport.handle_claude_hook(
        {
            "hook_event_name": "PermissionRequest",
            "tool_name": "Read",
            "tool_input": read,
            "session_id": _NATIVE,
        }
    )
    [pending] = transport._pending_tty_prompts.values()
    assert pending["native_tool_use_id"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("same_questions", [True, False])
async def test_a_question_without_identity_closes_on_its_matching_result(
    tmp_path: Path, same_questions: bool
) -> None:
    """Regression: an identity-less question stayed open until the turn ended."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)
    # No native id captured (older broker behaviour): the card has no identity.
    await transport.handle_claude_hook(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "AskUserQuestion",
            "tool_input": {"questions": _ASKED},
            "tool_use_id": "toolu_q",
            "session_id": _NATIVE,
        }
    )
    [rid] = list(transport._pending_tty_prompts)
    card = next(e for e in events if e.get("type") == "ask_user_question")
    assert card["metadata"]["answerable"] is False
    assert card["metadata"]["recovery_required"] is True
    asked = _ASKED if same_questions else [{**_ASKED[0], "question": "Something else?"}]
    await transport.handle_claude_hook(
        {
            "hook_event_name": "PostToolUse",
            "tool_name": "AskUserQuestion",
            "tool_input": {"questions": asked},
            "tool_use_id": "toolu_q",
            "session_id": _NATIVE,
            "tool_response": {"answers": {"Which SDK target first?": "Web"}},
        }
    )
    assert (rid not in transport._pending_tty_prompts) is same_questions


@pytest.mark.asyncio
async def test_a_question_with_identity_is_offered_as_answerable(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)
    transport._claude_native_session_id = _NATIVE
    await transport.handle_claude_hook(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "AskUserQuestion",
            "tool_input": {"questions": _ASKED},
            "tool_use_id": "toolu_q",
            "session_id": _NATIVE,
        }
    )
    card = next(e for e in events if e.get("type") == "ask_user_question")
    assert "answerable" not in card["metadata"]


@pytest.mark.asyncio
async def test_turn_end_resolves_stale_prompt(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    events = await _collect_events(transport)
    await transport.start()

    await transport.handle_claude_hook(
        {
            "hook_event_name": "PermissionRequest",
            "tool_name": "Bash",
            "tool_input": {"command": "ls"},
        }
    )
    rid = _ask_user_questions(events)[0]["request_id"]

    # The turn finishes (e.g. answered in-terminal) → the pending prompt is resolved so a remote
    # client dismisses its card instead of stranding it.
    await transport._finish_hook_turn(content="done", reason="stop")  # noqa: SLF001
    resolved = [e for e in events if e.get("type") == "ask_user_resolved"]
    assert any(e["request_id"] == rid and e["decision"] == "turn_ended" for e in resolved)
    await transport.stop()


@pytest.mark.asyncio
async def test_user_message_waits_for_repl_ready_before_pasting(
    tmp_path: Path, monkeypatch
) -> None:
    """A message that arrives while the CLI is still booting used to be pasted at
    once: the text landed in the input box, the Enter was swallowed by the
    startup screen, and the message sat there unsent."""
    monkeypatch.setenv("SKULD__TMUX_REPL_READY_TIMEOUT_SECONDS", "3")
    monkeypatch.setenv("SKULD__TMUX_MENU_POLL_STEP_SECONDS", "0.02")
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    transport.capture_stdout = "Welcome to Claude Code\nstill booting"
    # start() itself now waits for the prompt, so the message races a boot in progress.
    startup = asyncio.create_task(transport.start())
    delivery = asyncio.create_task(transport.send_message("hello there"))
    await asyncio.sleep(0.15)
    assert not any("hello there" in buf for buf in transport.loaded_buffers), (
        "nothing may be pasted before the REPL prompt has rendered"
    )
    transport.capture_stdout = "Welcome to Claude Code\n❯ "
    await asyncio.wait_for(startup, timeout=3)
    await asyncio.wait_for(delivery, timeout=3)
    assert any("hello there" in buf for buf in transport.loaded_buffers)

    # Readiness stays cached; each delivery still checks for a workspace-trust dialog.
    before = len([args for args, _ in transport.commands if args[0] == "capture-pane"])
    await transport.send_message("second")
    after = len([args for args, _ in transport.commands if args[0] == "capture-pane"])
    assert after == before + 1
    assert transport._startup_ready
    await transport.stop()


@pytest.mark.asyncio
async def test_a_repl_that_never_signals_fails_the_start(tmp_path: Path, monkeypatch) -> None:
    # A bounded failure is preferable to pasting a task into an unrecognized menu.
    monkeypatch.setenv("SKULD__TMUX_REPL_READY_TIMEOUT_SECONDS", "0.2")
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    transport.capture_stdout = "still booting, no prompt yet"  # no readiness marker
    with pytest.raises(RuntimeError, match="not ready for input"):
        await transport.start()
    await transport.stop()
    assert not transport.loaded_buffers


# ───────────────────────── steering pending→active correlation ─────────────


@pytest.mark.asyncio
async def test_user_prompt_submit_correlates_steering_msg_id(tmp_path: Path) -> None:
    """A delivered steer's UserPromptSubmit echoes back its broker msg_id/request_id.

    The broker pastes the steer into the pane carrying the ids it minted; when Claude
    actually CONSUMES that prompt it fires UserPromptSubmit echoing the text. We match
    it back to the delivered message so the client can flip THAT bubble pending→active.
    """
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    events = await _collect_events(transport)
    await transport.start()

    # The native steering path: send_control("redirect", ...) carries the ids.
    await transport.send_control(
        "redirect", content="refactor the parser", msg_id="m-1", request_id="r-1"
    )
    assert len(transport._pending_prompt_correlations) == 1  # noqa: SLF001

    # Claude consumes the prompt -> UserPromptSubmit hook echoes the exact text.
    await transport.handle_claude_hook(
        {
            "hook_event_name": "UserPromptSubmit",
            "prompt": "refactor the parser",
            "session_id": "claude-abc",
        }
    )
    await transport.stop()

    submitted = [e for e in events if e["type"] == "terminal_prompt_submitted"]
    assert submitted, "UserPromptSubmit must emit terminal_prompt_submitted"
    assert submitted[-1]["msg_id"] == "m-1"
    assert submitted[-1]["request_id"] == "r-1"
    # The correlation was consumed, so a duplicate/echo hook can't re-fire it.
    assert not transport._pending_prompt_correlations  # noqa: SLF001


@pytest.mark.asyncio
async def test_user_prompt_submit_without_match_is_uncorrelated(tmp_path: Path) -> None:
    """A prompt we never delivered (typed straight into the pane) carries no msg_id,
    and must NOT consume an unrelated pending correlation."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    events = await _collect_events(transport)
    await transport.start()

    await transport.send_control("redirect", content="message A", msg_id="m-A", request_id="r-A")
    await transport.handle_claude_hook(
        {
            "hook_event_name": "UserPromptSubmit",
            "prompt": "something else entirely",
            "session_id": "claude-abc",
        }
    )
    await transport.stop()

    submitted = [e for e in events if e["type"] == "terminal_prompt_submitted"]
    assert submitted, "every UserPromptSubmit still emits terminal_prompt_submitted"
    assert "msg_id" not in submitted[-1], "an unmatched prompt must not be attributed"
    # The real message A correlation is preserved for ITS own hook.
    assert len(transport._pending_prompt_correlations) == 1  # noqa: SLF001


# ──────────────────── Epic I: complete teardown + resume-aware restart ────────────────────
#
# stop() must (1) gracefully SIGTERM the claude pane process BEFORE the hard kill-session (so the
# remote-control session deregisters from claude.ai and stops showing as "connected" on the phone),
# (2) unlink the socket file, (3) remove the per-session runtime dir. A restart is a FRESH tmux
# launching `claude --resume <id>`. A startup/periodic sweep reaps stale (dead-server) sockets.


@pytest.mark.asyncio
async def test_stop_sigterms_pane_pid_before_kill_session(tmp_path: Path, monkeypatch) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    await _collect_events(transport)
    await transport.start()

    # Pane pid discovery returns a stable fake pid; os.kill / liveness are fully mocked so NO real
    # process is signalled (a live tmux session exists on this box).
    monkeypatch.setattr(transport, "_discover_pane_pid", lambda: _async_return(4242))
    order: list[str] = []
    monkeypatch.setattr(
        transport, "_process_alive", lambda pid: False
    )  # process is gone immediately after SIGTERM

    sent_signals: list[tuple[int, int]] = []

    def _fake_kill(pid: int, sig: int) -> None:
        sent_signals.append((pid, sig))
        order.append(f"kill:{sig}")

    monkeypatch.setattr("skuld.transports.tmux_interactive.os.kill", _fake_kill)

    real_run_tmux = transport._run_tmux

    async def _tracking_run_tmux(*args: str, **kwargs: Any) -> _TmuxResult:
        if args and args[0] == "kill-session":
            order.append("kill-session")
        return await real_run_tmux(*args, **kwargs)

    monkeypatch.setattr(transport, "_run_tmux", _tracking_run_tmux)

    await transport.stop()

    import signal as _signal

    assert sent_signals == [(4242, _signal.SIGTERM)]
    # SIGTERM is sent BEFORE kill-session.
    assert order.index(f"kill:{_signal.SIGTERM}") < order.index("kill-session")


@pytest.mark.asyncio
async def test_stop_falls_through_to_kill_when_pid_lookup_fails(
    tmp_path: Path, monkeypatch
) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    await _collect_events(transport)
    await transport.start()

    monkeypatch.setattr(transport, "_discover_pane_pid", lambda: _async_return(None))
    killed: list[str] = []
    monkeypatch.setattr(
        "skuld.transports.tmux_interactive.os.kill",
        lambda pid, sig: killed.append("os.kill"),
    )

    await transport.stop()

    # No pid -> no SIGTERM, but kill-session still ran.
    assert killed == []
    assert "kill-session" in _command_names(transport)


@pytest.mark.asyncio
async def test_stop_unlinks_socket_and_removes_runtime_dir(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    await _collect_events(transport)
    await transport.start()

    socket_path = transport._socket_path  # under the per-test workspace (Fake-redirected)
    runtime_dir = transport._runtime_dir
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    socket_path.write_text("", encoding="utf-8")
    assert socket_path.exists()
    assert runtime_dir.is_dir()

    await transport.stop()

    assert not socket_path.exists()
    assert not runtime_dir.exists()


@pytest.mark.asyncio
async def test_runtime_dir_cleanup_is_guarded_to_expected_path(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    # A runtime_dir that is NOT the expected .skuld/tmux-interactive/<name> path is left alone.
    rogue = tmp_path / "important"
    rogue.mkdir()
    transport._runtime_dir = rogue
    transport._cleanup_runtime_dir()
    assert rogue.exists()


def test_resume_id_makes_interactive_argv_add_resume_flag(tmp_path: Path, monkeypatch) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), resume_session_id="claude-cli-123")
    argv = transport._interactive_argv()
    assert "--resume" in argv
    assert argv[argv.index("--resume") + 1] == "claude-cli-123"


@pytest.mark.asyncio
async def test_resume_restart_creates_fresh_session_with_current_port(
    tmp_path: Path, monkeypatch
) -> None:
    # A restart = a FRESH tmux launching `claude --resume <id>` that re-writes the CURRENT broker
    # port into the hook settings (no stale-port baking from resurrecting an old tmux).
    transport = FakeTmuxInteractiveTransport(
        str(tmp_path), sdk_port=8099, resume_session_id="claude-cli-xyz"
    )
    await _collect_events(transport)
    await transport.start()

    new_session = next(args for args, _ in transport.commands if args[0] == "new-session")
    argv = new_session[new_session.index("--") + 1 :]
    assert "--resume" in argv
    assert argv[argv.index("--resume") + 1] == "claude-cli-xyz"
    # The fresh launch wrote the CURRENT port into the hook settings.
    settings_path = Path(argv[argv.index("--settings") + 1])
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    url = settings["hooks"]["Stop"][0]["hooks"][0]["url"]
    assert "8099" in url

    await transport.stop()


@pytest.mark.asyncio
async def test_sweep_removes_only_dead_server_sockets(tmp_path: Path, monkeypatch) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    socket_dir = tmp_path / "sockets"  # TEMP dir — never the real /tmp/skuld-tmux-*
    socket_dir.mkdir()
    live_sock = socket_dir / "skuld-live.sock"
    dead_sock = socket_dir / "skuld-dead.sock"
    live_sock.write_text("", encoding="utf-8")
    dead_sock.write_text("", encoding="utf-8")

    async def _fake_liveness(self, socket_path: Path) -> bool:
        return socket_path.name == "skuld-live.sock"

    monkeypatch.setattr(TmuxInteractiveTransport, "_socket_server_is_live", _fake_liveness)
    transport._socket_sweep_min_age_s = 0  # these files are brand new

    removed = await transport.sweep_stale_sockets(socket_dir)

    assert live_sock.exists(), "a live-server socket must survive the sweep"
    assert not dead_sock.exists(), "a dead-server socket must be unlinked"
    assert dead_sock in removed
    assert live_sock not in removed


@pytest.mark.asyncio
async def test_sweep_removes_orphaned_runtime_dirs_without_live_socket(
    tmp_path: Path, monkeypatch
) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    socket_dir = tmp_path / "sockets"
    runtime_root = tmp_path / "runtime"
    socket_dir.mkdir()
    runtime_root.mkdir()
    (socket_dir / "skuld-live.sock").write_text("", encoding="utf-8")
    live_dir = runtime_root / "skuld-live"
    orphan_dir = runtime_root / "skuld-orphan"
    live_dir.mkdir()
    orphan_dir.mkdir()

    async def _fake_liveness(self, socket_path: Path) -> bool:
        return socket_path.name == "skuld-live.sock"

    monkeypatch.setattr(TmuxInteractiveTransport, "_socket_server_is_live", _fake_liveness)
    transport._socket_sweep_min_age_s = 0  # these files are brand new

    await transport.sweep_stale_sockets(socket_dir, runtime_root=runtime_root)

    assert live_dir.exists(), "a dir with a live socket must survive"
    assert not orphan_dir.exists(), "a dir with no live socket must be removed"


@pytest.mark.asyncio
async def test_sweep_spares_a_starting_server_and_our_own_socket(
    tmp_path: Path, monkeypatch
) -> None:
    """LEX-1699: a sibling's tmux server that is still starting fails has-session for a
    moment; its new socket must not be unlinked (ios-fixes lost its socket that way)."""
    import os
    import time as _time

    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    socket_dir = tmp_path / "sockets"
    socket_dir.mkdir()
    starting = socket_dir / "skuld-starting.sock"
    old_dead = socket_dir / "skuld-old.sock"
    starting.write_text("", encoding="utf-8")
    old_dead.write_text("", encoding="utf-8")
    hour_ago = _time.time() - 3600
    os.utime(old_dead, (hour_ago, hour_ago))
    transport._socket_path = socket_dir / "skuld-mine.sock"
    transport._socket_path.write_text("", encoding="utf-8")
    os.utime(transport._socket_path, (hour_ago, hour_ago))

    async def _nothing_answers(self, socket_path: Path) -> bool:
        return False

    monkeypatch.setattr(TmuxInteractiveTransport, "_socket_server_is_live", _nothing_answers)

    removed = await transport.sweep_stale_sockets(socket_dir)

    assert starting.exists(), "a socket younger than the minimum age must survive"
    assert transport._socket_path.exists(), "a broker never sweeps its own socket"
    assert removed == [old_dead]


def _async_return(value: Any):
    async def _coro(*args: Any, **kwargs: Any) -> Any:
        return value

    return _coro()


def test_spawn_env_routes_through_the_model_gateway(tmp_path):
    transport = FakeTmuxInteractiveTransport(
        str(tmp_path),
        model_gateway_url="http://niuu:8080/api/v1/bifrost",
        model_gateway_token="niuu-gateway",
    )
    with patch.dict("os.environ", {"PATH": "/usr/bin", "ANTHROPIC_API_KEY": "sk-p"}, clear=True):
        env = transport._spawn_env()
    assert env["ANTHROPIC_BASE_URL"] == "http://niuu:8080/api/v1/bifrost"
    assert env["ANTHROPIC_AUTH_TOKEN"] == "niuu-gateway"
    assert "ANTHROPIC_API_KEY" not in env


@pytest.mark.asyncio
async def test_workspace_trust_menu_is_not_a_prompt_and_cannot_receive_chat(tmp_path):
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    await transport.start()
    transport.capture_stdout = (
        "Accessing workspace:\n/test\n❯ No, exit\n  Yes, I trust this folder\nEnter to confirm"
    )
    before = list(transport.loaded_buffers)
    assert not transport._repl_looks_ready(transport.capture_stdout)
    with pytest.raises(RuntimeError, match="Workspace trust"):
        await transport.send_message("This must not select No, exit")
    assert transport.loaded_buffers == before
    assert not transport._turn_active
    assert not transport._send_lock.locked()
    await transport.stop()


@pytest.mark.parametrize(
    ("screen", "ready"),
    [
        # Claude Code 2.1.281, fresh workspace: placeholder in the empty composer and
        # no "? for shortcuts" footer.
        (
            '❯ Try "edit <filepath> to..."\n'
            "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents",
            True,
        ),
        ("❯ \n  ⏵⏵ bypass permissions on", True),
        ("❯ fix the flaky test\n", False),  # typed input is not an empty composer
        ('❯ 1. Try "again"\n  2. Cancel', False),  # a menu row, not the composer
    ],
)
def test_repl_readiness_recognises_the_empty_composer(tmp_path, screen, ready):
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    assert transport._repl_looks_ready(screen) is ready


@pytest.mark.asyncio
async def test_seed_prompt_and_command_discovery_reject_workspace_trust_menu(tmp_path):
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    transport._repl_ready_timeout_s = 0.02
    transport._menu_poll_step_s = 0.001
    transport.capture_stdout = "Accessing workspace:\n❯ No, exit\nYes, I trust this folder"
    with pytest.raises(RuntimeError, match="Workspace trust"):
        await transport._wait_for_repl_ready()
    assert not transport.loaded_buffers


def test_composer_suggestion_counts_as_an_empty_prompt(tmp_path):
    """Claude Code v2.1.x shows `❯ Try "…"` in the empty composer and its footer no
    longer says "? for shortcuts": start-up must still see the REPL as ready."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path))
    screen = (
        "Claude Code v2.1.282\n"
        "Opus 5.5 · Claude API\n"
        "\n"
        '❯ Try "how does work?"\n'
        "⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents"
    )
    assert transport._repl_looks_ready(screen)
    assert transport._is_empty_prompt_row('❯ Try "edit to..."')
    assert not transport._is_empty_prompt_row("❯ Build the freight shed")
    assert not transport._is_empty_prompt_row('❯ Try "x" and more')


def test_suggestion_row_ends_the_assistant_response():
    rows = [
        "❯ build a shed",
        "● Building the walls now.",
        "",
        '❯ Try "how does work?"',
    ]
    response = FakeTmuxInteractiveTransport._extract_assistant_response(rows)
    assert response == "Building the walls now."


@pytest.mark.asyncio
async def test_claude_pane_exit_stops_the_transport_once(tmp_path: Path) -> None:
    """LEX-1699: Claude's own pane (main.0) dying is the session dying."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)
    transport._alive = True
    transport.pane_lines = ["%1\t0\tmain\t1\tclaude\t200\t50\t2\t47\t0\t\t"]
    await transport._refresh_panes(emit_events=True)
    assert transport._primary_pane_id == "%1"

    transport.pane_lines = ["%1\t0\tmain\t1\tclaude\t200\t50\t2\t47\t1\t143\t"]
    await transport._refresh_panes(emit_events=True)
    await transport._refresh_panes(emit_events=True)  # a second poll reports nothing new

    stopped = [e for e in events if e["type"] == "transport_stopped"]
    assert stopped == [
        {"type": "transport_stopped", "reason": "claude_exited", "exit_status": "143"}
    ]
    assert transport._alive is False


@pytest.mark.asyncio
async def test_a_dead_teammate_pane_does_not_stop_the_transport(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)
    transport._alive = True
    transport.pane_lines = [
        "%1\t0\tmain\t1\tclaude\t200\t50\t2\t47\t0\t\t",
        "%2\t1\tmain\t0\tclaude\t100\t40\t0\t0\t1\t0\t",
    ]
    await transport._refresh_panes(emit_events=True)
    assert not [e for e in events if e["type"] == "transport_stopped"]
    assert transport._alive is True


# Claude Code's own onboarding dialog, as it sat on a Mac host session's pane
# (2026-11-19): it fires no hook, and two messages pasted into it were lost.
_AUTO_MODE_DIALOG = """\
⏺ Stopped watching Artifact: https://claude.ai/artifact/x (idle)
▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔
   Teach auto mode about your environment?

   Claude Code reads this project, your recent Claude sessions, and optionally your shell
   history and other repositories.

     How you use Claude here     Mixed
   ❯ Also scan shell history     false
     Also scan your other repos  false

     Continue

   ←/→ to change · Enter to continue · Esc to cancel
"""


@pytest.mark.asyncio
async def test_message_is_refused_while_claude_shows_a_dialog_instead_of_its_prompt(
    tmp_path: Path,
) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    await _collect_events(transport)
    await transport.start()
    transport.capture_stdout = _AUTO_MODE_DIALOG

    with pytest.raises(
        DeliveryNotAcceptedError,
        match="not showing its prompt.*Teach auto mode about your environment\\?",
    ):
        await transport.send_message("Use that token on the other repos, it works")

    assert not any(args[0] == "paste-buffer" for args, _ in transport.commands)
    assert not transport.is_turn_active
    await transport.stop()


@pytest.mark.asyncio
async def test_message_is_typed_once_claude_shows_its_prompt_again(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    await _collect_events(transport)
    await transport.start()
    transport.capture_stdout = _AUTO_MODE_DIALOG
    with pytest.raises(DeliveryNotAcceptedError):
        await transport.send_message("hello")

    transport.capture_stdout = "❯ "
    await transport.send_message("hello")

    assert sum(1 for args, _ in transport.commands if args[0] == "paste-buffer") == 1
    assert transport.is_turn_active
    await transport.stop()


def test_screen_headline_without_a_rule_is_the_last_row() -> None:
    assert TmuxInteractiveTransport._screen_headline("first\n\n  Press Enter  \n\n") == (
        "Press Enter"
    )
    assert TmuxInteractiveTransport._screen_headline("") == ""


# The coordinator's idle screen on thrudr after the dialog closed (2026-11-20): Claude
# Code shows its own greyed suggestion in the input box, and an auto mode footer instead
# of "? for shortcuts". A message must be typed here, not refused.
_IDLE_WITH_SUGGESTION = """\
⏺ Stopped watching Artifact: https://claude.ai/artifact/x (idle)
                            ● high · /effort · ✘ Auto-update failed: no write permission
────────────────────────────────────────────────────────────────────────────────
❯ go, token's in
────────────────────────────────────────────────────────────────────────────────
  ⏵⏵ auto mode on (shift+tab to cycle) · ⧉ sneid-plan
"""


@pytest.mark.asyncio
async def test_message_is_typed_when_the_prompt_holds_a_suggestion(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    await _collect_events(transport)
    await transport.start()
    transport.capture_stdout = _IDLE_WITH_SUGGESTION

    await transport.send_message("send revision 4 as a file")

    assert sum(1 for args, _ in transport.commands if args[0] == "paste-buffer") == 1
    assert transport.is_turn_active
    await transport.stop()


def test_composer_is_recognised_by_its_frame_not_by_being_empty() -> None:
    visible = TmuxInteractiveTransport._composer_visible
    assert visible(_IDLE_WITH_SUGGESTION)
    assert visible("─────\n❯ \n─────\n  ? for shortcuts\n")
    # A long suggestion wraps inside the box.
    assert visible("─────\n❯ a long suggestion that\n  wraps onto a second row\n─────\n")
    assert not visible(_AUTO_MODE_DIALOG)
    # Two rules with something else between them are not the box.
    assert not visible("─────\nDo you want to proceed?\n❯ 1. Allow\n─────\n")
    assert not visible("")
