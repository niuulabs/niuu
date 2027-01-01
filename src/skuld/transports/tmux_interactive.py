"""TmuxInteractiveTransport — interactive Claude Code through a real TTY.

This adapter is intentionally separate from the SDK/print transports. It runs
the interactive ``claude`` REPL in tmux so built-in slash commands, terminal
history navigation, permission prompts, and tmux-backed agent-team panes stay
available. Tmux output is UI bytes, not stream-json, so the transport emits raw
terminal events and a conservative chat-shaped synthetic turn for existing
Skuld clients.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import signal
import tempfile
import time
import unicodedata
import uuid
from collections import Counter, OrderedDict, deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from stat import S_ISREG
from typing import Any

from niuu.build_info import build_info
from niuu.cap_telemetry import record_cap_hit, record_degraded
from niuu.domain.reasoning import MODEL_EFFORTS, preferred_effort, validate_effort
from niuu.ports.cli import CLITransport, McpServerOutcome, TransportCapabilities
from skuld.agent_usage import AgentUsageTracker
from skuld.claude_auth import ClaudeAuthMode
from skuld.claude_permission import (
    DEFAULT_CLAUDE_PERMISSION_MODE,
    resolve_claude_permission_mode,
)
from skuld.control_errors import ControlRecoveryError, NativeControlDismissError
from skuld.delivery_errors import (
    DeliveryNotAcceptedError,
    NativeControlPendingError,
    QuestionCloseUnconfirmedError,
)
from skuld.secret_file_guard import secret_file_guard_hook
from skuld.session_runtime import write_private_file
from skuld.transports.claude_env import claude_spawn_env
from skuld.transports.claude_mcp_answers import answers_in, last_outcome
from skuld.transports.claude_policy import ClaudeToolPolicy
from skuld.transports.claude_text_order import preceding_tool_text
from skuld.transports.mcp_config import build_claude_mcp_config, build_claude_mcp_payload
from skuld.transports.session_tools import PRESENT_FILE_INSTRUCTION, SessionTools
from skuld.transports.tool_shims import ensure_codex_tool_shims

logger = logging.getLogger("skuld.transport")

_ANSI_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1B\\))")
# Characters a full-width rule is drawn with (Claude Code draws one above a dialog).
_RULE_CHARS = frozenset("▔▁─━═")

# Describe input capability only. Project/session instructions own objectives, planning,
# delegation and communication style; the transport must not prescribe that workflow.
# Toggle: SKULD__TMUX_STEERING_INSTRUCTIONS.
_STEERING_INPUT_INSTRUCTION = """\
This session supports additional input while work is in progress. The CLI delivers queued input \
at its next supported boundary. Follow the applicable session and repository instructions for \
objectives, planning, delegation and progress reporting; the transport does not prescribe a \
workflow."""

# Default capability text for a transport built without broker SessionTools (harnesses).
_PRESENT_FILE_INSTRUCTION = PRESENT_FILE_INSTRUCTION
_HOOK_SETTINGS_FILE = "claude-hooks.settings.json"
# The main pane's conversation (native id + transcript), saved beside the per-session
# runtime dirs so a Claude started again after a crash resumes it (see
# ``_save_conversation``).
_CONVERSATION_STATE_SUFFIX = ".conversation.json"

_BUILT_IN_SLASH_COMMANDS = [
    {"name": "/agents", "description": "Manage agent teams and subagents"},
    {"name": "/compact", "description": "Compact the current conversation"},
    {"name": "/context", "description": "Inspect context usage"},
    {"name": "/cost", "description": "Show session cost"},
    {"name": "/doctor", "description": "Check Claude Code health"},
    {"name": "/exit", "description": "Exit Claude Code"},
    {"name": "/export", "description": "Export the conversation"},
    {"name": "/help", "description": "Show help"},
    {"name": "/hooks", "description": "Configure hooks"},
    {"name": "/init", "description": "Initialize project context"},
    {"name": "/login", "description": "Authenticate Claude Code"},
    {"name": "/logout", "description": "Sign out of Claude Code"},
    {"name": "/mcp", "description": "Manage MCP servers"},
    {"name": "/memory", "description": "Manage memory"},
    {"name": "/model", "description": "Switch model"},
    {"name": "/permissions", "description": "Manage permissions"},
    {"name": "/resume", "description": "Resume a prior session"},
    {"name": "/review", "description": "Review code changes"},
    {"name": "/status", "description": "Show Claude Code status"},
    {"name": "/terminal-setup", "description": "Configure terminal integration"},
    {"name": "/vim", "description": "Toggle Vim mode"},
]

_KEY_ALIASES = {
    "ctrl-c": "C-c",
    "ctrl+d": "C-d",
    "ctrl-d": "C-d",
    "ctrl+r": "C-r",
    "ctrl-r": "C-r",
    "enter": "Enter",
    "escape": "Escape",
    "esc": "Escape",
    "tab": "Tab",
    "backspace": "BSpace",
    "delete": "Delete",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "home": "Home",
    "end": "End",
    "pageup": "PageUp",
    "pagedown": "PageDown",
}

# Claude modes that render no gate of their own for AskUserQuestion: its
# PermissionRequest hook still fires, but only the question menu is on screen.
_NO_GATE_PERMISSION_MODES = frozenset({"auto", "bypassPermissions"})
#: A permission prompt under this mode is one Claude Code shows despite bypassing
#: permissions (its built-in "only a person may approve" safety checks). It denies the
#: command by itself when nobody answers in time (LEX-1936).
_PERSON_ONLY_PERMISSION_MODE = "bypassPermissions"

#: Why a native-control card was dismissed without an answer from a client (LEX-1936).
#: Carried as ``dismiss_reason`` on ``ask_user_resolved``; see docs/forge/native-control-events.md.
DISMISS_RESOLVED_IN_TERMINAL = "resolved_in_terminal"
DISMISS_MENU_NOT_SHOWN = "menu_not_shown"
DISMISS_BY_OPERATOR = "dismissed_by_operator"
DISMISS_TURN_ENDED = "turn_ended"
DISMISS_SUPERSEDED = "superseded"
DISMISS_NEVER_SHOWN = "never_shown"
#: A message arrived while a question was live: Skuld closed the question the CLI's
#: own way ("Chat about this", else Esc) and delivered the message (LEX-2016).
DISMISS_CLOSED_FOR_MESSAGE = "closed_for_message"
#: ``dismiss_detail`` of a question the person declined in Claude's own terminal (Esc).
_DECLINED_IN_TERMINAL = "declined in the terminal"
#: How Claude's tool result for a declined call begins (Esc, or "Chat about this").
_CLI_REJECTION_PREFIX = "The user doesn't want to proceed with this tool use."
#: ``toolUseResult`` Claude records for a declined call.
_CLI_REJECTION_RESULT = "User rejected tool use"
_DISMISS_DETAILS = {
    DISMISS_RESOLVED_IN_TERMINAL: "resolved in terminal",
    DISMISS_MENU_NOT_SHOWN: "menu no longer shown",
    DISMISS_TURN_ENDED: "turn ended",
    DISMISS_SUPERSEDED: "the CLI moved on past it",
    DISMISS_CLOSED_FOR_MESSAGE: "closed so a message could be delivered",
    DISMISS_NEVER_SHOWN: "the CLI never showed it (its call is not in the session file)",
}
#: The row a Claude question menu offers to set the questions aside and talk instead.
_QUESTION_CHAT_ROW = "Chat about this"
#: The line Claude's review page shows when some questions were left unanswered.
_QUESTION_PARTIAL_WARNING = "⚠ You have not answered all questions"
#: A question page's custom-answer row before text is typed ("Type something." on a
#: single-select page, "[ ] Type something" on a checkbox page).
_QUESTION_TYPE_PLACEHOLDER = "Type something"
#: The mark Claude Code 2.1.331 appends to the chosen row of an answered question page.
_ANSWERED_MARK_RE = re.compile(r"\s+✔$")
#: Main-agent hooks that show the CLI is no longer waiting on a main-agent menu opened
#: before them (LEX-1979): Claude takes no prompt and starts no new tool while one of its
#: own menus waits. A PostToolUse is not evidence: a slow tool started in parallel with
#: the waiting one finishes while its menu is still up.
_SUPERSEDING_HOOKS = frozenset({"UserPromptSubmit", "PreToolUse"})
#: What re-reading an uncertain answer found (LEX-3081): Claude's record settled the
#: card, its menu is on screen (answerable again), the menu is gone (the absent checks
#: decide), or the screen could not be read (the card stays as it is).
_RECOVERY_SETTLED = "settled"
_RECOVERY_LIVE = "live"
_RECOVERY_GONE = "gone"
_RECOVERY_UNKNOWN = "unknown"
#: An uncertain card built from the screen whose menu Claude replaced with another one:
#: the stale card is closed and the menu on screen gets its own card.
_RECOVERY_REPLACED = "replaced"
#: The full-width rule Claude draws above and below its chat composer and above a
#: permission dialog (a run of "─"). A dashed "╌" rule inside a dialog is not one.
_COMPOSER_RULE_RE = re.compile(r"^\s*─{8,}\s*$")
#: The tab bar a multi-question menu draws on every page, its review page included:
#: "←  ☐ Colour  ☐ Size  ✔ Submit  →".
_QUESTION_TAB_BAR_RE = re.compile(r"^\s*←\s.*\s→\s*$")
#: What the pane shows for an open native control: its menu (``live``), the empty chat
#: composer and no menu (``gone``), or neither / both (``unknown``, never cleared).
MENU_LIVE = "live"
MENU_GONE = "gone"
MENU_UNKNOWN = "unknown"

#: The env knob (and constructor kwarg ``stop_grace_s``): how long the terminal must show
#: Claude idle, with no completion signal, before the turn is ended without one. It is
#: never how long a turn may work: while Claude shows it is working, the turn stays open.
STOP_GRACE_SECONDS_ENV = "SKULD__TMUX_STOP_GRACE_SECONDS"
#: ``system`` frame subtype recording that a turn ended without its completion signal.
STOP_MISSING_SUBTYPE = "turn_stop_missing"
#: ``stop_reason`` of a turn ended that way.
STOP_MISSING_REASON = "stop_missing"
#: The degraded-path name such a turn is counted under (``niuu.cap_telemetry``).
STOP_MISSING_PATH = "skuld.tmux.stop_missing"
#: Claude Code's footer while a turn is in progress (thinking, a tool, a shell, compaction).
_WORKING_FOOTER = "esc to interrupt"
#: Bottom rows that hold the spinner, the composer box and the status footer.
_FOOTER_ROWS = 8
#: tmux session option recording which broker binding (hook URL + secret) its Claude uses.
HOOK_BINDING_OPTION = "@skuld_hook_binding"
#: ``system`` frame subtype recording that a stale tmux session was replaced at start.
STALE_SESSION_REPLACED_SUBTYPE = "stale_tmux_session_replaced"
#: ``system`` frame subtype recording that a Claude task-tool hook could not update the plan.
PLAN_UNAVAILABLE_SUBTYPE = "claude_plan_unavailable"

#: Claude Code's task-list tools (they replaced TodoWrite). Their PostToolUse
#: ``tool_response`` is the tool's structured output, the only place a new task's id appears.
_CLAUDE_TASK_TOOLS = frozenset({"TaskCreate", "TaskUpdate", "TaskGet", "TaskList"})
_CLAUDE_TASK_STATUSES = ("pending", "in_progress", "completed")

_CLAUDE_HOOK_EVENTS = [
    "SessionStart",
    "UserPromptSubmit",
    "UserPromptExpansion",
    "PreToolUse",
    "PermissionRequest",
    "PermissionDenied",
    "PostToolUse",
    "PostToolUseFailure",
    "PostToolBatch",
    "Notification",
    "SubagentStart",
    "SubagentStop",
    "TaskCreated",
    "TaskCompleted",
    "TeammateIdle",
    "PreCompact",
    "PostCompact",
    "Stop",
    "StopFailure",
    "SessionEnd",
    "Elicitation",
    "ElicitationResult",
    "InstructionsLoaded",
    "CwdChanged",
]

_OPTIONAL_HIGH_VOLUME_HOOK_EVENTS = [
    "MessageDisplay",
]

_SLASH_COMMAND_ROW_RE = re.compile(r"^(/\S+)\s{2,}(.+?)\s*$")
# A numbered selection row in an interactive Claude menu, e.g. " 1. Allow" or
# "❯ 2. Yes, and don't ask again for …". Whether such a line is a row of the menu is
# decided by _menu_row_lines; the tmux test harness (tests/support/forge/tmux_page.py)
# parses through it too, so it reads menus exactly the way the shipped transport does.
_MENU_ROW_RE = re.compile(r"^\s*[❯>\s]*([1-9])[.)]\s+(.+?)\s*$")
# The highlighted row of a live Claude selection menu, e.g. "❯ 1. Yes".
_SELECTED_MENU_ROW_RE = re.compile(r"^\s*❯\s*[1-9][.)]\s+\S")
#: The key-help footer a Claude question menu draws as its last row. A multi-select
#: question with its unnumbered Submit row selected has no numbered selected row, so
#: without it that menu would read as ``unknown`` (LEX-1979 review). It counts only as
#: the screen's last row above menu rows: quoted in output, the composer follows it.
_QUESTION_MENU_FOOTER_RE = re.compile(r"^\s*Enter to select\b.*\bEsc to cancel\s*$")
# The generic permission answers Skuld accepts for any permission card (Telegram's
# buttons, cards sent before the live menu rendered). Each maps onto the live menu's
# equivalent row, in `_menu_label_key` form.
_GENERIC_PERMISSION_ANSWERS = frozenset({"allow", "allow & don't ask again", "deny"})
# Rows that grant a one-time Allow in Claude's permission menu.
_ONE_TIME_ALLOW_ROWS = frozenset({"yes", "allow", "yes, allow this time", "allow once"})
# The row that keeps allowing this one kind of request: "Yes, and don't ask again for …".
# A row with a wider scope ("always allow access to <dir> from this project", "switch to
# accept edits (…) for this session") is chosen only by its own label, never by the
# generic persistent Allow.
_PERSISTENT_ALLOW_RE = re.compile(r"don't ask")
# "Yes, and switch to auto mode" lets Claude approve every later prompt by itself: a
# change of the whole session's mode, never the persistent Allow for this request.
_AUTO_MODE_ROW_RE = re.compile(r"\bauto mode\b")
# Typographic quotes Claude Code draws in menu rows ("don’t ask again").
_MENU_QUOTES = str.maketrans(
    {"\u2018": "'", "\u2019": "'", "\u02bc": "'", "\u201c": '"', "\u201d": '"'}
)


def _menu_row_lines(lines: list[str]) -> list[tuple[int, int, str]]:
    """The last numbered menu in ``lines``, as (line index, digit, text) per row.

    Claude writes what belongs to a row (an option's description, a wrapped
    label or typed answer) on the lines directly under it, indented to the
    column where the row's text starts, past its digit; the next row starts its
    digit at the menu's left edge again. So a line under a row that reaches its
    text column is that row's, even when it reads like a row: a description
    "1. Dry-fit every joint…" is option 1's text, not option 1. The first line
    that does not reach the column (a blank, the next row, anything else) ends
    the row. A digit that does not follow the last one starts a newer menu:
    when two are on screen, the last one owns input, and an old first row is
    never combined with a newer menu's later rows.
    """
    rows: list[tuple[int, int, str]] = []
    text_column: int | None = None  # Of the row whose lines are being read.
    for index, line in enumerate(lines):
        match = _MENU_ROW_RE.match(line)
        start = match.start(1) if match else len(line) - len(line.lstrip())
        if text_column is not None and line.strip() and start >= text_column:
            continue
        text_column = None
        if match is None:
            continue
        digit = int(match.group(1))
        if rows and digit <= rows[-1][1]:
            rows.clear()
        rows.append((index, digit, match.group(2).strip()))
        text_column = match.start(2)
    return rows


def _display_columns(line: str) -> list[int]:
    """The terminal column each character of ``line`` starts at (wide glyphs take two)."""
    columns: list[int] = []
    column = 0
    for char in line:
        columns.append(column)
        column += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
    return columns


def _without_side_panel(screen: str) -> str:
    """Claude's own column of a captured pane, without a side panel drawn beside it.

    Claude Code can open a full-height panel to the right of the conversation (its
    diff view: "50 files changed", the file list), separated by a "│" in the same
    terminal column on every row. tmux captures both as one line per row, so a
    question's text and every menu label end in the panel's text and no longer
    match the question they belong to. A divider is a column past the first that
    holds "│" on every row; a screen with any row that does not (a blank row, a
    row without the border) has no panel and is returned unchanged.
    """
    lines = screen.splitlines()
    if not lines:
        return screen
    shared: set[int] | None = None
    for line in lines:
        columns = _display_columns(line)
        bars = {columns[i] for i, char in enumerate(line) if char == "│" and columns[i] > 0}
        shared = bars if shared is None else shared & bars
        if not shared:
            return screen
    divider = min(shared)
    cropped = []
    for line in lines:
        columns = _display_columns(line)
        cut = next(i for i, column in enumerate(columns) if column == divider)
        cropped.append(line[:cut].rstrip())
    return "\n".join(cropped)


# Box-drawing characters Claude draws around and beside a question's own text:
# its "│" gutter, a preview's frame, a side panel's border, separators.
_BOX_CHARS = frozenset("│┃┌┐└┘├┤┬┴┼─━╭╮╰╯")


def _own_text(line: str) -> str:
    """A question line's own text, its indentation and focus marker kept.

    A leading "│" is the question's gutter; from the next box-drawing character
    on, the line holds what Claude draws beside the question (a preview box, a
    panel), which is not part of it.
    """
    body = line.lstrip(" ")
    indent = line[: len(line) - len(body)]
    if body.startswith("│"):
        body = body[1:]
        indent += " "
    cut = next((i for i, char in enumerate(body) if char in _BOX_CHARS), len(body))
    return (indent + body[:cut]).rstrip()


def _same_words(shown: str | None, text: str) -> bool:
    """Whether a screen shows ``text``, word for word.

    Claude wraps long text at spaces, so the screen cannot tell one space from
    several. The exact text is proven afterwards by Claude's own tool result.
    """
    return shown is not None and shown.split() == text.split()


# Claude Code fills an empty composer with a dimmed suggestion, e.g.
# `❯ Try "how does work?"` (v2.1.x). It is not input: the composer is empty.
_COMPOSER_SUGGESTION_RE = re.compile(r'Try "[^"\n]*"')
_WORKSPACE_TRUST_ROW_RE = re.compile(
    r"^\s*([❯>])?\s*(?:[1-9][.)]\s+)?(No, exit|Yes, I trust this folder)\s*$"
)
# The trust menu's title, then the folder it asks about. Claude Code v2.1.357 says
# "Trust this folder?"; earlier versions said "Accessing workspace:".
_WORKSPACE_TRUST_TITLE_RE = re.compile(
    r"(?m)^\s*(?:Accessing workspace:|Trust this folder\?)\s*\n\s*(/[^\n]+)"
)
# Claude Code v2.1.282 wraps a long/multi-line pasted message in a
# `<pasted_content id="...">...</pasted_content id="...">` reference chip before
# handing it to the model — and echoes that SAME wrapped text back as the
# `prompt` field of the UserPromptSubmit hook. The wrapper is a CLI-side
# artifact around content we pasted verbatim, not part of the text itself, so
# it must be stripped before comparing against the delivered message —
# otherwise `_match_prompt_correlation` never matches on any paste that
# triggers it, `_claude_native_session_id` is never captured, and every later
# AskUserQuestion in the session fails `_question_native_identity` with
# ControlRecoveryError("This question has no verifiable native tool identity").
#: Turn closes the agent made itself (its Stop hooks); every other close is Skuld's own.
AGENT_ENDED_REASONS = frozenset({"stop", "stop_failure"})
_PASTED_CONTENT_WRAPPER_RE = re.compile(r'</?pasted_content(?:\s+id="[^"]*")?>')


def _menu_label_key(label: str) -> str:
    """A menu label as compared: straight quotes, single spaces, case-folded."""
    return " ".join(label.translate(_MENU_QUOTES).split()).casefold()


def _replace_text_atomically(path: Path, text: str) -> None:
    """Replace a file so that a concurrent reader sees the old or the new content.

    Writing in place truncates first, and another session reading the same
    file at that moment parses an empty document. The new content is written
    beside the file and renamed over it, which is atomic on one filesystem. A
    symlinked file is replaced at its target so the link survives.
    """
    target = path.resolve()
    descriptor, temporary = tempfile.mkstemp(
        dir=target.parent, prefix=f".{target.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
        if target.exists():
            shutil.copymode(target, temporary)
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


async def _reap(process: asyncio.subprocess.Process) -> None:
    """Kill ``process`` if it still runs and wait for it, shielded from the caller's
    cancellation, so its transport is closed before the event loop is."""
    if process.returncode is None:
        with suppress(ProcessLookupError):
            process.kill()
    await asyncio.shield(process.wait())


@dataclass
class _TmuxResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


# Claude Code's acknowledgement of /model ("Set model to …", or "Kept model as …").
_MODEL_ACK = re.compile(r"^.*(?:Set model to|Kept model as) .*$", re.MULTILINE)

# LEX-2022: a typed `/model X` or `/effort X` saves X as the default for every new
# Claude Code session on the host (~/.claude/settings.json). Only the pickers' "s"
# (this session only) changes the running session alone, and the /model picker lists
# just its aliases' current models. These are the ones a running session can switch to,
# keyed to the picker row that names them (Sonnet and Haiku are not offered: Damien).
SESSION_SWITCH_MODELS: dict[str, str] = {
    "claude-opus-5-5": "Opus 5.5",
    "claude-fable-5-2": "Fable 5.2",
}
_PICKER_SESSION_ONLY = "s to use this session only"
_SLIDER_SESSION_ONLY = "s for this session only"
_PICKER_ROW = re.compile(r"^\s*(❯)?\s*(\d+)\.\s+(\S.*?)\s{2,}(\S.*?)\s*$")
_SLIDER_LEVELS = ("low", "medium", "high", "xhigh", "max")
_CONFIRM_TITLES = ("Switch model?", "Change effort level?")
_DIALOG_OPTION = re.compile(r"^(?:❯ )?\d+\. ")
_FOOTER_EFFORT = re.compile(r"[◉●○◐◑◒◓]\s+(low|medium|high|xhigh|max)\s+·\s+/effort")


@dataclass
class _NativeUsageTail:
    session_id: str
    path: Path
    identity: tuple[int, int] | None = None
    offset: int = 0
    partial: bytes = b""
    discard_line: bool = False
    latest: dict | None = None
    caught_up: bool = False
    requested: int = 0


@dataclass
class _PaneState:
    pane_id: str
    pane_index: str
    window_name: str
    active: bool
    current_command: str
    width: int
    height: int
    cursor_x: int
    cursor_y: int
    log_path: Path
    # tmux #{pane_title}: a per-pane identity a teammate can set (OSC title). Empty/default for the
    # primary REPL; forwarded so the broker can name teammate panes by something other than the
    # single shared window ("main").
    pane_title: str = ""
    # The `--agent-name` from the pane's start command (agent-teams teammates only). This is the
    # STABLE, authoritative teammate identity — it matches the `teammate_name` on the TeammateIdle
    # hook, so it is both the display name AND the key that lets an idle/finished teammate be
    # correlated back to its pane_id (the agents registry is keyed by pane_id). Empty for the
    # primary REPL pane and any non-teammate split.
    agent_name: str = ""


class TmuxCommandError(RuntimeError):
    """Raised when a required tmux command fails."""


class ClaudeTaskPayloadError(ValueError):
    """A Claude task-tool hook does not carry the shape Claude Code's task tools produce."""


class TmuxInteractiveTransport(CLITransport):
    """Drive an interactive Claude Code process through tmux."""

    def __init__(
        self,
        workspace_dir: str,
        model: str = "",
        session_id: str = "",
        skip_permissions: bool = False,
        claude_permission_mode: str = DEFAULT_CLAUDE_PERMISSION_MODE,
        agent_teams: bool = False,
        system_prompt: str = "",
        mcp_servers: list[dict] | None = None,
        sdk_port: int | None = None,
        resume_session_id: str = "",
        turn_idle_timeout_s: float | None = None,
        turn_no_output_timeout_s: float | None = None,
        stop_grace_s: float | None = None,
        pane_poll_interval_s: float | None = None,
        frame_interval_s: float | None = None,
        model_gateway_url: str = "",
        model_gateway_token: str = "",
        question_transcript_max_bytes: int = 1048576,
        question_result_history_limit: int = 128,
        native_text_wait_s: float = 0.1,
        native_text_poll_s: float = 0.005,
        native_control_sweep_interval_s: float = 30.0,
        native_control_absent_checks: int = 3,
        prompt_suggestions: bool = False,
        bash_edit_diff: bool = False,
        secret_file_guard: bool = True,
        person_only_prompt_timeout_s: float = 120.0,
        reasoning_effort: str = "",
        effort_control_timeout_s: float = 15.0,
        effort_confirm_settle_s: float = 1.0,
        mcp_reconnect_timeout_s: float = 120.0,
        session_tools: SessionTools | None = None,
        workspace_trust_stable_s: float = 0.5,
        workspace_trust_settle_s: float = 1.0,
        workspace_trust_max_attempts: int = 3,
        claude_tool_policy: ClaudeToolPolicy | None = None,
        claude_auth: ClaudeAuthMode = "subscription",
        claude_oauth_token_file: str | None = None,
        tmux_remote_control: bool = True,
    ) -> None:
        super().__init__()
        self._claude_oauth_token_file = claude_oauth_token_file
        self.workspace_dir = workspace_dir
        self._session_tools = session_tools
        self._model = model
        self._launch_model = model
        self._model_gateway_url = model_gateway_url
        self._model_gateway_token = model_gateway_token
        self._reasoning_effort = (
            validate_effort(reasoning_effort, MODEL_EFFORTS.get(model, ()))
            if reasoning_effort
            else ""
        )
        self._effort_control_timeout = effort_control_timeout_s
        self._effort_confirm_settle = effort_confirm_settle_s
        self._mcp_reconnect_timeout = mcp_reconnect_timeout_s
        self._forge_session_id = session_id or "skuld-interactive"
        self._tool_policy = claude_tool_policy
        # A policy is a boundary the node's own mode and agent teams must not widen.
        bounded = claude_tool_policy is not None
        self._skip_permissions = skip_permissions and not bounded
        self._claude_permission_mode = resolve_claude_permission_mode(claude_permission_mode)
        self._agent_teams = agent_teams and not bounded
        self._prompt_suggestions = prompt_suggestions
        self._bash_edit_diff = bash_edit_diff
        self._secret_file_guard = secret_file_guard
        self._system_prompt = system_prompt
        self._raw_mcp_servers = list(mcp_servers or [])
        self._mcp_config = build_claude_mcp_config(mcp_servers or [])
        self._sdk_port = sdk_port
        # Resume-aware restart: a restart is a FRESH tmux launching ``claude --resume <id>``
        # (start() never resurrects the old tmux), so the fresh launch re-writes the CURRENT
        # broker port into the hook settings — avoiding the stale-port fragility of reviving an
        # old tmux. Empty -> a brand-new conversation. Wired from SkuldSessionConfig by the broker.
        self._resume_session_id = (resume_session_id or "").strip() or None
        # Claude's NATIVE conversation id (the ~/.claude/projects/<ws>/<uuid>.jsonl basename),
        # captured from correlated main-pane hook payloads. This — not the tmux session name —
        # is what `claude --resume` accepts; reporting the tmux name as cli_session_id made
        # every resume-aware restart silently start a FRESH conversation (2026-07-13).
        self._claude_native_session_id: str | None = None
        if self._resume_session_id:
            try:
                self._claude_native_session_id = str(uuid.UUID(self._resume_session_id))
            except ValueError:
                # Legacy launch hints sometimes contain a tmux name. It is not
                # a native conversation identity and must never be persisted as one.
                pass

        self._session_name = self._safe_name(f"skuld-{self._forge_session_id}")[:80]
        base_socket_dir = Path(
            os.environ.get("SKULD__TMUX_SOCKET_DIR", f"/tmp/skuld-tmux-{os.getuid()}")
        )
        self._socket_path = base_socket_dir / f"{self._session_name}.sock"
        self._runtime_dir = (
            Path(self.workspace_dir) / ".skuld" / "tmux-interactive" / self._session_name
        )
        self._pane_log_dir = self._runtime_dir / "panes"
        # With broker SessionTools the hook settings carry the loopback secret, so they
        # live (0600) in the broker-owned runtime dir, never in the workspace.
        self._hook_settings_path = (
            session_tools.runtime_dir / _HOOK_SETTINGS_FILE
            if session_tools is not None
            else self._runtime_dir / _HOOK_SETTINGS_FILE
        )

        self._turn_idle_timeout_s = self._float_env(
            "SKULD__TMUX_TURN_IDLE_TIMEOUT_SECONDS", turn_idle_timeout_s, 3.0
        )
        self._turn_no_output_timeout_s = self._float_env(
            "SKULD__TMUX_TURN_NO_OUTPUT_TIMEOUT_SECONDS", turn_no_output_timeout_s, 30.0
        )
        # Claude sends its own idle_prompt notification after a minute at the prompt; the
        # grace leaves it room to end the turn first, from native evidence.
        self._stop_grace_s = self._float_env(STOP_GRACE_SECONDS_ENV, stop_grace_s, 120.0)
        self._pane_poll_interval_s = self._float_env(
            "SKULD__TMUX_PANE_POLL_INTERVAL_SECONDS", pane_poll_interval_s, 1.0
        )
        # E3 race fix: a structured answer can arrive BEFORE the on-screen menu has
        # rendered. Bound-poll the live menu for up to this many seconds (in
        # _pane_poll_interval_s steps, or a short fallback step) before pressing a
        # key, so the chosen row's digit lands instead of the default first row.
        self._menu_render_wait_s = self._float_env(
            "SKULD__TMUX_MENU_RENDER_WAIT_SECONDS", None, 1.5
        )
        # Poll cadence while waiting for the menu to render (capped by the pane poll
        # interval). Config-driven so there is no bare literal in the wait loop.
        self._menu_poll_step_s = self._float_env("SKULD__TMUX_MENU_POLL_STEP_SECONDS", None, 0.1)
        self._question_result_wait_s = self._float_env(
            "SKULD__TMUX_QUESTION_RESULT_WAIT_SECONDS", None, 5.0
        )
        if question_transcript_max_bytes < 1 or question_result_history_limit < 1:
            raise ValueError("Native question transcript and receipt bounds must be positive")
        if workspace_trust_stable_s < 0 or workspace_trust_settle_s < 0:
            raise ValueError("Workspace trust stability and settle intervals must be >= 0")
        if workspace_trust_max_attempts < 1:
            raise ValueError("Workspace trust needs at least one attempt per key")
        # Claude redraws the trust menu while it negotiates the terminal, so a key can be
        # swallowed by a transient render. Act only on a menu that has been stable, let
        # each key settle, and retry (bounded) when the menu is still there afterwards.
        self._workspace_trust_stable_s = workspace_trust_stable_s
        self._workspace_trust_settle_s = workspace_trust_settle_s
        self._workspace_trust_max_attempts = workspace_trust_max_attempts
        self._question_transcript_max_bytes = question_transcript_max_bytes
        if native_text_wait_s <= 0 or native_text_poll_s <= 0:
            raise ValueError("Native text wait and poll intervals must be positive")
        self._native_text_wait_s = native_text_wait_s
        self._native_text_poll_s = native_text_poll_s
        if native_control_sweep_interval_s <= 0 or person_only_prompt_timeout_s <= 0:
            raise ValueError(
                "tmux_native_control_sweep_interval_s and tmux_person_only_prompt_timeout_s "
                "must be positive"
            )
        # LEX-1936: re-check open native-control cards on this interval so one the CLI
        # resolved by itself (a timed-out safety prompt) stops blocking messages.
        self._native_control_sweep_interval_s = native_control_sweep_interval_s
        if native_control_absent_checks < 1:
            raise ValueError("tmux_native_control_absent_checks must be at least 1")
        # LEX-1979: a question card closes after this many checks in a row that saw no
        # menu and the empty composer (a question's menu can take longer to draw).
        self._native_control_absent_checks = native_control_absent_checks
        self._native_control_followups: set[asyncio.Task[Any]] = set()
        self._person_only_prompt_timeout_s = person_only_prompt_timeout_s
        self._native_control_sweep_task: asyncio.Task[None] | None = None
        # Dismissals by reason, transcript read failures and sweep failures; served by
        # GET /api/native-controls so a stuck or misjudged card is counted, not discovered.
        self._native_control_counts: Counter[str] = Counter()
        #: The signature of a live menu with no card, seen on the last check (LEX-3081).
        self._untracked_menu: list[str] | None = None
        #: When the last CLI hook arrived: a menu's own card follows its hook within the
        #: render window, so no card is built from the screen inside it.
        self._last_hook_monotonic: float | None = None
        # Initial-prompt fix: the REPL isn't ready to accept input the instant the
        # CLI is spawned — pasting the seed prompt into a still-booting Claude makes
        # it land mid-startup (it was being parsed as a slash command). Wait for a
        # readiness marker in the pane (bounded) before delivering the seed prompt.
        self._repl_ready_timeout_s = self._float_env(
            "SKULD__TMUX_REPL_READY_TIMEOUT_SECONDS", None, 12.0
        )
        marker_env = os.environ.get("SKULD__TMUX_REPL_READY_MARKER", "").strip()
        self._repl_ready_markers = (
            (marker_env,) if marker_env else ("? for shortcuts", "for shortcuts", "❯")
        )
        # BUG-3: hard ceiling on a single steering delivery (lock wait + paste). A prior
        # delivery that wedged the send lock, or a hung tmux subprocess, must surface as a
        # loud error the client can see — never a silent swallow of the user's message.
        self._deliver_timeout_s = self._float_env("SKULD__TMUX_DELIVER_TIMEOUT_SECONDS", None, 15.0)
        self._frame_interval_s = self._float_env(
            "SKULD__TMUX_FRAME_INTERVAL_SECONDS", frame_interval_s, 0.12
        )
        # Graceful teardown (Epic I): on stop() we SIGTERM the live ``claude`` pane process and
        # wait up to this long for it to exit BEFORE the hard ``kill-session`` fallback. The
        # graceful exit lets claude deregister its --remote-control session from claude.ai so a
        # stopped session stops showing as "connected" on the phone (kill-session SIGHUPs it
        # abruptly and it never deregisters).
        self._graceful_term_timeout_s = self._float_env(
            "SKULD__TMUX_GRACEFUL_TERM_TIMEOUT_SECONDS", None, 5.0
        )
        # Poll cadence while waiting for the SIGTERM'd pane process to exit.
        self._graceful_term_poll_s = self._float_env(
            "SKULD__TMUX_GRACEFUL_TERM_POLL_SECONDS", None, 0.1
        )
        # Stale-socket sweep (Epic I): orphaned ``{socket_dir}/*.sock`` files (and per-session
        # dirs) whose tmux server is no longer live accumulate forever. Sweep at startup and at
        # this interval. The interval gates a periodic re-sweep loop.
        self._socket_sweep_interval_s = self._float_env(
            "SKULD__TMUX_SOCKET_SWEEP_INTERVAL_SECONDS", None, 3600.0
        )
        # A socket younger than this is never swept: a sibling broker's tmux server that is
        # still starting fails has-session for a moment, and every broker sweeps the shared
        # directory. On 2026-10-30 six lanes started together on the mini and one of them
        # lost its live socket that way (LEX-1699). A server still unreachable after this
        # long is dead, and the next sweep removes it.
        self._socket_sweep_min_age_s = self._float_env(
            "SKULD__TMUX_SOCKET_SWEEP_MIN_AGE_SECONDS", None, 600.0
        )
        self._socket_dir = base_socket_dir
        self._runtime_root = Path(self.workspace_dir) / ".skuld" / "tmux-interactive"
        # Outside the runtime dir on purpose: stop() and the socket sweep remove that dir,
        # and the saved conversation must outlive both. A container killed for memory, a
        # broker restart or a session restart then resumes the conversation instead of
        # opening an empty Claude (atlas engine, 2026-11-24: four OOM kills, four lost
        # conversations). It wins over the launch's resume id: an imported session has no
        # file until it talks, and after that the file names the newer conversation.
        self._conversation_state_path = (
            self._runtime_root / f"{self._session_name}{_CONVERSATION_STATE_SUFFIX}"
        )
        self._conversation_transcript_path: str | None = None
        self._saved_conversation: tuple[str, str | None] | None = None
        self._restore_saved_conversation()
        self._sweep_task: asyncio.Task[None] | None = None
        self._emit_raw_terminal_output = self._bool_env("SKULD__TMUX_EMIT_RAW_OUTPUT", False)
        self._hook_events_enabled = self._bool_env(
            "SKULD__TMUX_HOOK_EVENTS_ENABLED",
            bool(self._sdk_port),
        )
        # Default ON with hook mode: MessageDisplay is the live channel for the agent's
        # intermediary prose (hook mode otherwise emits tools only until Stop, so everything
        # said BETWEEN tool calls never streamed). Env-off remains available if a CLI build
        # floods it.
        self._message_display_hook_enabled = self._bool_env(
            "SKULD__TMUX_MESSAGE_DISPLAY_HOOK_ENABLED",
            self._hook_events_enabled,
        )
        # Remote Control (default ON): ALSO expose the live CLI on the host's claude.ai
        # login so the same session can be driven / observed from the Anthropic apps
        # (claude.ai/code + phone) IN PARALLEL with the Volundr/Lexi API — a stable second
        # control plane while the native tmux path is hardened. Requires subscription auth:
        # the API-key path can't register a session to the account (it blocks on the
        # interactive "use this API key?" chooser), so force it off under
        # claude_auth=api_key. Toggle with the tmux_remote_control setting.
        self._claude_auth_mode = claude_auth
        self._remote_control = tmux_remote_control and claude_auth != "api_key"

        # Append the steering/task-tracking guidance to Claude's system prompt (on by default) so a
        # steerable session keeps a live task plan the client can surface + steer against.
        self._steering_instructions_enabled = self._bool_env(
            "SKULD__TMUX_STEERING_INSTRUCTIONS", True
        )

        self._alive = False
        self._startup_ready = False
        self._reset_workspace_trust_state()
        self._lifecycle_lock = asyncio.Lock()
        self._send_lock = asyncio.Lock()
        # In-flight post-Enter submit-confirm loops (fire-and-forget; cancelled on stop()).
        self._confirm_submit_tasks: set[asyncio.Task[None]] = set()
        # Re-read a permission gate's live menu once it draws (e.g. Workflow's own
        # "Yes, run it / View raw script / No") so its real rows become answerable.
        self._permission_cards: set[asyncio.Task[None]] = set()
        # Assistant texts already emitted via MessageDisplay this turn (re-display dedup +
        # the Stop-hook final-message twin guard) + per-message flush accumulators.
        self._turn_displayed_texts: list[str] = []
        # The agent's own id for the running turn (from its hooks), and the id of the turn
        # the last result closed: a display flush of that turn after it ended is dropped,
        # and both results and frames carry the id so the broker can do the same (LEX-1825).
        self._hook_turn_id = ""
        self._finished_hook_turn_id = ""
        #: The pane Claude itself runs in (``main.0``); its death ends the session.
        self._primary_pane_id: str | None = None
        self._display_msg_buffers: dict[str, str] = {}
        self._text_hook_lock = asyncio.Lock()
        self._displayed_message_ids: set[str] = set()
        self._native_pretool_text_ids: set[tuple[str, int]] = set()
        self._pending_native_display_texts: list[str] = []
        self._unmatched_display_texts: list[str] = []
        # A native idle notification can follow a completed MessageDisplay without
        # a Stop callback when queued input overlaps a teammate's final turn.
        self._idle_display: tuple[str, str] | None = None
        self._idle_completed_prompt = ""
        self._main_hook_tools: set[str] = set()
        # Correlation FIFO of (msg_id, request_id, normalized_text) for each user
        # message pasted into the pane but not yet seen consumed by Claude. A steered
        # message lands in the CLI's own input queue and is inserted "at the right
        # moment"; the UserPromptSubmit hook is the genuine "Claude took this prompt
        # into its flow" signal. We pop the matching entry there and stamp its msg_id
        # onto terminal_prompt_submitted so the client can flip THAT specific steering
        # bubble from "pending" to "active". Bounded so an unmatched entry can't leak.
        self._pending_prompt_correlations: deque[tuple[str | None, str | None, str]] = deque(
            maxlen=32
        )
        # Agents in flight, keyed by a resolved id (tool_use_id for Task-tool
        # subagents, subagent_id for SubagentStart, etc.). Lets the matching
        # PostToolUse / SubagentStop emit the "stopped" agent_update, and lets the
        # Task and Subagent* signals for the same agent merge instead of duplicate.
        self._hook_agents: dict[str, dict[str, Any]] = {}
        # The main conversation's Claude task list (TaskCreate/TaskUpdate), keyed by Claude's
        # task id in creation order. Each value is a `plan` task: {content, status, activeForm?}.
        self._claude_tasks: dict[str, dict[str, str]] = {}
        # Per-subagent token accounting. SubagentStart hands us the subagent's
        # transcript_path; the tracker tails that JSONL incrementally so GET /api/agents can
        # report a live cumulative token total per agent. Deliberately NOT stored on the agent
        # dict — that dict is emitted verbatim to clients, and the on-disk path is broker-local
        # detail, not wire contract.
        self._agent_usage = AgentUsageTracker()
        # Main-conversation metrics reuse authenticated hooks and the configured
        # native transcript byte bound. No terminal scraping or periodic poll.
        self._native_usage_tail: _NativeUsageTail | None = None
        self._native_usage_task: asyncio.Task[None] | None = None
        # Ordered stack of in-flight Task-subagent ids (the Task tool_use_id). A Task tool
        # BLOCKS its parent, so every NON-Task tool hook between a Task PreToolUse and that
        # Task's PostToolUse belongs to the subagent on top. Push in
        # _surface_agent_started_from_task, pop in _emit_tool_result_from_hook. Single-subagent
        # is exact (LIFO top); parallel Task calls are a KNOWN GAP (flat hooks can't disambiguate).
        self._active_subagent_stack: list[str] = []
        self._panes: dict[str, _PaneState] = {}
        self._tail_tasks: dict[str, asyncio.Task[None]] = {}
        self._frame_tasks: dict[str, asyncio.Task[None]] = {}
        self._last_frame_signature: dict[str, str] = {}
        self._pane_sequences: dict[str, int] = {}
        self._pane_watcher_task: asyncio.Task[None] | None = None
        # CLI-mode questions bridge (2026-06-21): the interactive Claude CLI renders permission
        # gates + AskUserQuestion menus in the TTY (not the SDK's structured ask_user_question).
        # This map mirrors the SDK's `_pending_questions` (request_id -> pending prompt) so a remote
        # client can answer structurally; we translate the choice back into pane keystrokes. Popped
        # on answer; cleared when the turn finishes.
        self._pending_tty_prompts: dict[str, dict[str, Any]] = {}
        self._answer_lock = asyncio.Lock()
        self._question_result_emit_lock = asyncio.Lock()
        self._question_result_ids: deque[str] = deque(maxlen=question_result_history_limit)
        # Claude's PermissionRequest hook carries no tool_use_id. PreToolUse (which runs
        # first) does, so remember the main pane's recent tool ids by (tool, input) and
        # bind a permission card to its tool; PostToolUse then closes it immediately.
        self._main_tool_ids: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._main_tool_id_limit = question_result_history_limit
        self._tty_question_seq = 0
        self._last_result: dict | None = None
        self._slash_commands_cache = self._normalize_slash_command_items(
            _BUILT_IN_SLASH_COMMANDS,
            source="static",
        )

        self._turn_active = False
        self._turn_started_at = 0.0
        # What the main pane's footer last said (see _observe_footer): when it first
        # showed Claude idle, and when the pane was last read at all.
        self._pane_idle_since: float | None = None
        self._pane_seen_at = 0.0
        self._turn_last_output_at: float | None = None
        self._turn_stream_started = False
        self._turn_buffer: list[str] = []
        self._turn_last_clean_text = ""
        # BUG-2: the prompt text delivered this turn, for a best-effort input-token estimate
        # in the synthesized result frame (so completed tmux turns advance message_count).
        self._turn_prompt_text = ""
        self._turn_done: asyncio.Event | None = None
        self._turn_watchdog_task: asyncio.Task[None] | None = None

    @property
    def capabilities(self) -> TransportCapabilities:
        return TransportCapabilities(
            interrupt=True,
            set_effort=True,
            slash_commands=True,
            steer=True,
            # The interactive CLI inserts queued input at the right moment, so a
            # new message is delivered by typing it into the live pane — never by
            # stopping and restarting the turn. The broker routes EVERY message
            # (mid-turn or idle) through the steer path for native transports.
            steering_mode="native",
            terminal_output=True,
            terminal_input=True,
            terminal_keys=True,
            terminal_resize=True,
            terminal_panes=True,
            native_controls=True,
            # Behind a model gateway the CLI's models are the gateway's, not this catalog.
            set_model=not self._model_gateway_url,
            runtime_options=not self._model_gateway_url,
            mcp_reconnect=True,
        )

    @property
    def session_id(self) -> str | None:
        # A resumed conversation is known before its first prompt. Fresh sessions
        # stay unknown until a correlated native hook proves the identity; the
        # tmux process name cannot be passed to Claude's resume command.
        return self._claude_native_session_id

    @property
    def last_result(self) -> dict | None:
        return self._last_result

    @property
    def is_alive(self) -> bool:
        return self._alive

    @property
    def is_turn_active(self) -> bool:
        return self._turn_active

    async def start(self) -> None:
        await self._ensure_started()
        # Monitor the first page before any message is sent.
        # Share the input lock with chat/discovery so startup keys cannot interleave.
        async with self._send_lock:
            if not self._startup_ready:
                # A pending question is not a failure: the client finishes attaching so it
                # can answer the existing hook-backed question.
                await self._wait_for_repl_ready(allow_pending_question=True)

    async def _capture_pane_text(self, pane_id: str | None = None) -> str:
        target = self._target_pane(pane_id)
        try:
            result = await self._run_tmux("capture-pane", "-t", target, "-p")
        except Exception:  # pragma: no cover - capture is best-effort
            return ""
        return _without_side_panel(result.stdout or "")

    def _repl_looks_ready(self, text: str) -> bool:
        if self._workspace_trust_pending(text):
            return False
        # A menu's selection chevron is not the chat composer, even before the
        # trust menu has fully rendered or when the workspace is already trusted.
        return any(
            marker and marker != "❯" and marker in text for marker in self._repl_ready_markers
        ) or (
            "❯" in self._repl_ready_markers
            and any(self._is_empty_prompt_row(row) for row in text.splitlines())
        )

    @staticmethod
    def _workspace_trust_pending(text: str) -> bool:
        return "Yes, I trust this folder" in text and (
            "Accessing workspace:" in text or "Trust this folder?" in text
        )

    def _reset_workspace_trust_state(self) -> None:
        """Per tmux process: key budgets, last key time and the menu stability window."""
        self._workspace_trust_navigations = 0
        self._workspace_trust_submissions = 0
        self._workspace_trust_last_key_at: float | None = None
        self._workspace_trust_screen: str | None = None
        self._workspace_trust_screen_since = 0.0

    def _workspace_trust_menu_settled(self, text: str) -> bool:
        """True once this exact menu frame has held for the stability window and the
        previous trust key (if any) has had its settle interval.

        Two identical consecutive captures are always required, so a transient frame —
        e.g. a highlight Claude is about to reset while it negotiates the terminal —
        never triggers a key.
        """
        now = time.monotonic()
        if text != self._workspace_trust_screen:
            self._workspace_trust_screen = text
            self._workspace_trust_screen_since = now
            return False
        if now - self._workspace_trust_screen_since < self._workspace_trust_stable_s:
            return False
        last_key = self._workspace_trust_last_key_at
        return last_key is None or now - last_key >= self._workspace_trust_settle_s

    async def _send_workspace_trust_key(self, key: str, *, pane_id: str) -> None:
        # Record before sending: an uncertain tmux failure counts against the budget and
        # the settle interval, so a replay only follows a fresh, stable observation.
        self._workspace_trust_last_key_at = time.monotonic()
        self._workspace_trust_screen = None
        await self._send_key(key, pane_id=pane_id)

    async def _confirm_workspace_trust(self, text: str, *, pane_id: str) -> None:
        """Answer only the launch workspace's trust menu, one observed step at a time.

        Callers hold the input lock. Enter is pressed ONLY while the highlight is
        observed on "Yes, I trust this folder" for the configured workspace. Every key
        waits for a stable menu and for the previous key to settle; a menu still shown
        after that means the key was dropped (Claude redrew the dialog), so navigation
        and confirmation are retried, each up to ``workspace_trust_max_attempts``.
        """
        rows = self._normalize_terminal_rows(text)
        workspace = _WORKSPACE_TRUST_TITLE_RE.search(text)
        if workspace is None:
            return  # The startup screen may still be rendering.
        displayed_path = Path(workspace[1].strip()).resolve()
        if displayed_path != Path(self.workspace_dir).resolve():
            raise DeliveryNotAcceptedError(
                "Workspace trust is for a different folder than the configured workspace; "
                "review it in the terminal"
            )
        choices = [match for row in rows if (match := _WORKSPACE_TRUST_ROW_RE.fullmatch(row))]
        if (
            len(choices) != 2
            or {choice[2] for choice in choices} != {"No, exit", "Yes, I trust this folder"}
            or "enter to confirm" not in text.lower()
        ):
            return
        selected = [index for index, choice in enumerate(choices) if choice[1]]
        if len(selected) != 1 or not self._workspace_trust_menu_settled(text):
            return
        yes_index = next(i for i, choice in enumerate(choices) if choice[2].startswith("Yes,"))
        limit = self._workspace_trust_max_attempts
        if selected[0] == yes_index:
            if self._workspace_trust_submissions >= limit:
                raise DeliveryNotAcceptedError(
                    f"Workspace trust was not accepted after {limit} confirmations; "
                    "confirm it in the terminal"
                )
            self._workspace_trust_submissions += 1
            await self._send_workspace_trust_key("Enter", pane_id=pane_id)
            log = logger.info if self._workspace_trust_submissions == 1 else logger.warning
            log(
                "Submitted Claude workspace trust confirmation %d/%d for %s",
                self._workspace_trust_submissions,
                limit,
                displayed_path,
            )
            return
        if self._workspace_trust_navigations >= limit:
            raise DeliveryNotAcceptedError(
                f"Workspace trust selection did not move to Yes after {limit} attempts; "
                "confirm it in the terminal"
            )
        self._workspace_trust_navigations += 1
        key = "Down" if yes_index > selected[0] else "Up"
        await self._send_workspace_trust_key(key, pane_id=pane_id)
        if self._workspace_trust_navigations > 1 or self._workspace_trust_submissions:
            logger.warning(
                "Claude workspace trust menu was redrawn on No; re-selecting Yes (%d/%d)",
                self._workspace_trust_navigations,
                limit,
            )

    async def _wait_for_repl_ready(self, *, allow_pending_question: bool = False) -> bool:
        """Monitor startup, confirm workspace trust, then wait for the input prompt.

        Called with the input lock held. A timeout leaves the terminal available
        for inspection and never pastes a seed/chat/discovery probe into a menu.

        ``allow_pending_question`` is for ``start()`` only: a CLI that has raised
        a native control (a resumed question, a permission menu) hides the
        composer. Waiting for the composer there deadlocks — the browser that
        would answer the control cannot attach until ``start()`` returns. It
        returns False without marking startup ready, so nothing is typed into
        the control. Callers that are about to type leave it False; they must
        see the composer itself.
        """
        target = self._target_pane()
        self._startup_ready = False
        deadline = time.monotonic() + max(self._repl_ready_timeout_s, 0.0)
        trust_seen = False
        while time.monotonic() < deadline:
            text = self._clean_terminal_text(await self._capture_pane_text(target))
            if allow_pending_question and self._pending_tty_prompts:
                return False
            if self._workspace_trust_pending(text):
                trust_seen = True
                await self._confirm_workspace_trust(text, pane_id=target)
            elif self._repl_looks_ready(text):
                self._startup_ready = True
                return True
            await asyncio.sleep(self._menu_poll_step_s)
        if trust_seen:
            raise DeliveryNotAcceptedError(
                "Workspace trust did not complete before startup timed out; check the terminal"
            )
        raise DeliveryNotAcceptedError(
            "Claude is not ready for input; check the terminal and retry"
        )

    async def _ensure_started(self) -> None:
        async with self._lifecycle_lock:
            if not self._tmux_binary_exists():
                raise RuntimeError("tmux is required for TmuxInteractiveTransport")
            self._runtime_dir.mkdir(parents=True, exist_ok=True)
            self._pane_log_dir.mkdir(parents=True, exist_ok=True)
            self._socket_path.parent.mkdir(parents=True, exist_ok=True)

            if await self._has_session() and not await self._adoptable_session():
                await self._replace_stale_session()
            if not await self._has_session():
                await self._create_session()
                self._startup_ready = False
                self._reset_workspace_trust_state()
                await self._apply_tmux_options()
            self._alive = True
            await self._refresh_panes(emit_events=True)
            if self._pane_watcher_task is None or self._pane_watcher_task.done():
                self._pane_watcher_task = asyncio.create_task(
                    self._watch_panes(),
                    name=f"tmux-pane-watch-{self._session_name}",
                )
            if self._sweep_task is None or self._sweep_task.done():
                self._sweep_task = asyncio.create_task(
                    self._run_socket_sweep_loop(),
                    name=f"tmux-socket-sweep-{self._session_name}",
                )
            if self._native_control_sweep_task is None or self._native_control_sweep_task.done():
                self._native_control_sweep_task = asyncio.create_task(
                    self._run_native_control_sweep_loop(),
                    name=f"tmux-native-control-sweep-{self._session_name}",
                )
            await self._emit_system_init()

    def _hook_binding(self) -> str:
        """Fingerprint of how this broker's Claude reaches it (hook URL + secret)."""
        hook = ""
        if self._hook_events_enabled and self._sdk_port:
            authorization = (
                self._session_tools.loopback_authorization if self._session_tools else ""
            )
            hook = f"http://127.0.0.1:{self._sdk_port}/api/claude/hooks\n{authorization}"
        return hashlib.sha256(hook.encode("utf-8")).hexdigest()[:32]

    async def _adoptable_session(self) -> bool:
        """An existing tmux session may be adopted only if its Claude reports to us.

        Claude reads its hook URL and secret once, at launch. A session left by an earlier
        broker (a stop that did not finish, a broker restart) keeps posting to that broker's
        port with its secret: every hook is refused or lost, a Stop never ends the turn and
        the reply never reaches Forge (LEX-1670, ios-fixes 401 on 2026-10-30).
        """
        result = await self._run_tmux(
            "show-options", "-v", "-t", self._session_name, HOOK_BINDING_OPTION, check=False
        )
        if result.returncode != 0 or result.stdout.strip() != self._hook_binding():
            return False
        # A session whose Claude has exited is a corpse (remain-on-exit), never adoptable.
        panes = await self._run_tmux(
            "list-panes", "-t", f"{self._session_name}:main.0", "-F", "#{pane_dead}", check=False
        )
        return panes.returncode == 0 and panes.stdout.strip() == "0"

    async def _replace_stale_session(self) -> None:
        logger.warning(
            "tmux session %s was started for another broker, or its Claude has exited; "
            "ending it and starting a fresh Claude that resumes the conversation",
            self._session_name,
        )
        self._primary_pane_id = None
        await self._graceful_terminate_pane()
        await self._run_tmux("kill-session", "-t", self._session_name, check=False)
        await self._emit(
            {
                "type": "system",
                "subtype": STALE_SESSION_REPLACED_SUBTYPE,
                "session_name": self._session_name,
                "metadata": {"source": "tmux_interactive"},
            }
        )

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            self._alive = False
            if self._native_usage_task is not None:
                self._native_usage_task.cancel()
                with suppress(asyncio.CancelledError):
                    await self._native_usage_task
                self._native_usage_task = None
            if self._pane_watcher_task is not None:
                self._pane_watcher_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await self._pane_watcher_task
                self._pane_watcher_task = None
            if self._turn_watchdog_task is not None:
                self._turn_watchdog_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await self._turn_watchdog_task
                self._turn_watchdog_task = None
            for task in list(self._confirm_submit_tasks):
                task.cancel()
            self._confirm_submit_tasks.clear()
            for task in list(self._permission_cards):
                task.cancel()
            self._permission_cards.clear()
            for task in list(self._tail_tasks.values()):
                task.cancel()
            for task in list(self._frame_tasks.values()):
                task.cancel()
            for task in list(self._tail_tasks.values()):
                with suppress(asyncio.CancelledError, Exception):
                    _ = await task
            for task in list(self._frame_tasks.values()):
                with suppress(asyncio.CancelledError, Exception):
                    _ = await task
            self._tail_tasks.clear()
            self._frame_tasks.clear()
            self._panes.clear()
            if self._turn_done is not None:
                self._turn_done.set()
            if self._native_control_sweep_task is not None:
                self._native_control_sweep_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await self._native_control_sweep_task
                self._native_control_sweep_task = None
            for followup in list(self._native_control_followups):
                followup.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await followup
            if self._sweep_task is not None:
                self._sweep_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await self._sweep_task
                self._sweep_task = None
            # Graceful term BEFORE the hard kill so claude can deregister its remote-control
            # session from claude.ai (otherwise a stopped session lingers as "connected" on the
            # phone). Best-effort: any failure falls straight through to kill-session.
            await self._graceful_terminate_pane()
            await self._run_tmux("kill-session", "-t", self._session_name, check=False)
            # On-disk cleanup AFTER the session is gone: unlink the socket file and remove the
            # per-session runtime dir so neither leaks (731 stale sockets / ~10 leaked dirs in the
            # field). Both are best-effort and tightly guarded to the expected paths.
            self._cleanup_socket()
            self._cleanup_runtime_dir()

    async def _graceful_terminate_pane(self) -> None:
        """SIGTERM the live ``claude`` pane process and wait (bounded) for it to exit.

        Only meaningful when remote-control was enabled (that is the session that must
        deregister from claude.ai); when it wasn't, the abrupt kill-session is already clean, so
        we skip the extra step. Fully defensive: if the pid can't be discovered or signalling
        fails, we return and let the caller fall through to kill-session.
        """
        if not self._remote_control:
            return
        pid = await self._discover_pane_pid()
        if pid is None:
            return
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            return
        deadline = time.monotonic() + max(self._graceful_term_timeout_s, 0.0)
        while time.monotonic() < deadline:
            if not self._process_alive(pid):
                return
            await asyncio.sleep(max(self._graceful_term_poll_s, 0.0))

    async def _discover_pane_pid(self) -> int | None:
        """The pid of the ``claude`` process running in the session's pane, or None."""
        try:
            result = await self._run_tmux(
                "list-panes", "-t", self._session_name, "-F", "#{pane_pid}", check=False
            )
        except Exception:
            return None
        if result.returncode != 0:
            return None
        for line in result.stdout.splitlines():
            candidate = line.strip()
            if candidate.isdigit():
                return int(candidate)
        return None

    @staticmethod
    def _process_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        return True

    def _cleanup_socket(self) -> None:
        with suppress(OSError):
            self._socket_path.unlink(missing_ok=True)

    def _cleanup_runtime_dir(self) -> None:
        """Remove the per-session runtime dir, guarded so we never rmtree something broader than
        the expected ``<workspace>/.skuld/tmux-interactive/<session_name>`` path."""
        runtime_dir = self._runtime_dir
        expected = self._runtime_root / self._session_name
        if runtime_dir != expected:
            return
        if runtime_dir.parent.name != "tmux-interactive":
            return
        shutil.rmtree(runtime_dir, ignore_errors=True)

    async def _run_socket_sweep_loop(self) -> None:
        """Sweep orphaned sockets at startup, then re-sweep every interval.

        Always runs against THIS transport's own socket dir / runtime root (never a broader
        path), so a long-lived broker reaps the slow drip of stale sockets a crashed/killed
        session leaves behind. Best-effort: a sweep failure never tears the session down.
        """
        try:
            while True:
                with suppress(Exception):
                    await self.sweep_stale_sockets(
                        self._socket_dir, runtime_root=self._runtime_root
                    )
                interval = max(self._socket_sweep_interval_s, 0.0)
                if interval <= 0:
                    return
                await asyncio.sleep(interval)
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - defensive
            logger.warning("Tmux socket sweep loop failed", exc_info=True)

    async def sweep_stale_sockets(
        self, socket_dir: Path, *, runtime_root: Path | None = None
    ) -> list[Path]:
        """Remove orphaned ``{socket_dir}/*.sock`` files whose tmux server is NOT live.

        A socket is LIVE iff ``tmux -S <sock> has-session`` (run via _run_tmux against that
        socket) succeeds; if it fails/errors the server is dead and the socket is unlinked.
        Optionally removes per-session runtime dirs under ``runtime_root`` that have no live
        socket. Pure with respect to its arguments: tests pass a TEMP dir so the real
        ``/tmp/skuld-tmux-*`` is never touched.

        Returns the list of paths removed (for assertions/observability).
        """
        removed: list[Path] = []
        socket_dir = Path(socket_dir)
        if not socket_dir.is_dir():
            return removed
        live_stems: set[str] = set()
        now = time.time()
        for sock in sorted(socket_dir.glob("*.sock")):
            if sock == self._socket_path:
                live_stems.add(sock.stem)  # our own server: never ours to sweep
                continue
            try:
                age = now - sock.stat().st_mtime
            except OSError:
                continue  # already gone
            if age < self._socket_sweep_min_age_s or await self._socket_server_is_live(sock):
                live_stems.add(sock.stem)
                continue
            with suppress(OSError):
                sock.unlink(missing_ok=True)
                removed.append(sock)
                logger.info("Swept stale tmux socket %s (age %.0f s, no server)", sock, age)
        if runtime_root is None or not Path(runtime_root).is_dir():
            return removed
        for session_dir in sorted(Path(runtime_root).iterdir()):
            if not session_dir.is_dir():
                continue
            if session_dir.name in live_stems:
                continue
            shutil.rmtree(session_dir, ignore_errors=True)
            removed.append(session_dir)
        return removed

    async def _socket_server_is_live(self, socket_path: Path) -> bool:
        """True iff a tmux server is answering on ``socket_path`` (``has-session`` succeeds)."""
        cmd = [self._tmux_bin(), "-S", str(socket_path), "has-session"]
        try:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                returncode = await process.wait()
            except asyncio.CancelledError:
                await _reap(process)
                raise
        except Exception:
            return False
        return returncode == 0

    async def send_message(
        self, content: str, *, msg_id: str | None = None, request_id: str | None = None
    ) -> None:
        """Deliver a user message by typing it into the live interactive CLI.

        This is real steering: we never stop/restart the turn. The CLI queues
        the keystrokes and inserts them at the right moment (mid-turn it steers
        the running turn; idle it starts a fresh one). We do NOT block waiting
        for the turn to finish — the response streams back asynchronously via
        the pane tail / Claude hooks, and completion is detected by the
        watchdog or the Stop hook.

        ``msg_id``/``request_id`` (when supplied by the broker) are recorded so the
        matching UserPromptSubmit hook can flip that message from pending to active.
        """
        await self._deliver_user_text(content, msg_id=msg_id, request_id=request_id)

    async def _deliver_user_text(
        self, content: str, *, msg_id: str | None = None, request_id: str | None = None
    ) -> None:
        """Paste content into the pane and ensure a turn is being tracked.

        The send lock is held only for the paste (to keep concurrent messages
        ordered), NOT for the whole turn — so a follow-up message is never
        blocked behind an in-flight turn the way a turn-scoped lock would do.

        BUG-3: the lock acquisition AND the paste are bounded by
        ``_deliver_timeout_s``. After a WS crash/reconnect a wedged prior delivery
        (or a hung tmux subprocess) used to hold the lock forever, so every later
        steering message blocked silently — the user typed and "nothing happened".
        Now a stuck channel raises a clear error the broker turns into a
        ``user_delivery_failed`` the client can render, instead of a silent drop.
        """
        preview = content.strip()[:80].replace("\n", "⏎")
        logger.info(
            "tmux deliver: %d chars (turn_active=%s, alive=%s, lock_held=%s): %r",
            len(content),
            self._turn_active,
            self._alive,
            self._send_lock.locked(),
            preview,
        )
        try:
            await asyncio.wait_for(self._send_lock.acquire(), timeout=self._deliver_timeout_s)
        except TimeoutError as exc:
            logger.error(
                "tmux deliver: send lock held >%.0fs — a prior delivery is wedged; "
                "message NOT delivered: %r",
                self._deliver_timeout_s,
                preview,
            )
            raise DeliveryNotAcceptedError(
                "steering message not delivered: the session input channel has been "
                f"busy for >{self._deliver_timeout_s:.0f}s (prior delivery stuck)"
            ) from exc
        try:
            if not self.is_alive:
                await self._ensure_started()
            if self._pending_tty_prompts:
                # A card the CLI already resolved (its tool has a result, or its menu
                # is gone) must not block this message (LEX-1936).
                await self._retire_stale_tty_prompts_locked(trigger="delivery")
            if self._pending_tty_prompts:
                # A live question never holds a message (LEX-2016): close it the CLI's
                # own way first. A permission prompt still refuses it.
                await self._close_questions_for_message_locked()
            screen = await self._capture_pane_text()
            if not self._startup_ready or self._workspace_trust_pending(screen):
                await self._wait_for_repl_ready()
                screen = await self._capture_pane_text()
            if self._native_menu_state(screen) == MENU_LIVE:
                # A menu with no card (dismissed by an operator, or one no hook
                # surfaced). Enter would confirm its highlighted row, so type nothing;
                # the menu gets a card built from the screen (LEX-3081).
                menu = self._generic_menu(screen)
                if menu is not None:
                    request_id = await self._open_generic_card(menu, trigger="delivery")
                    raise NativeControlPendingError(
                        f"A Claude menu is on screen with no card; Forge opened card "
                        f"{request_id} for it. Answer or dismiss it, then send again "
                        "(nothing was typed)",
                        control_request_id=request_id,
                        control_kind="question",
                        opened_at=self._pending_tty_prompts[request_id]["opened_at"],
                        menu_state=MENU_LIVE,
                    )
                raise NativeControlPendingError(
                    "A Claude menu is on screen; answer it in the terminal before "
                    "sending another message (nothing was typed)",
                    control_request_id="",
                    control_kind="unknown",
                    opened_at=None,
                    menu_state=MENU_LIVE,
                )
            if not self._turn_active:
                await self._require_composer()
            if self._turn_active:
                # Mid-turn steer: keep the SAME turn alive. Refresh the idle
                # clock so the completion watchdog doesn't fire in the gap
                # before the CLI echoes the steered input.
                self._turn_last_output_at = time.monotonic()
            else:
                self._begin_turn()
            # BUG-2: remember the prompt text for the result frame's input-token estimate
            # (append across a mid-turn steer; _begin_turn reset it for a fresh turn).
            self._turn_prompt_text += ("\n" if self._turn_prompt_text else "") + content
            await asyncio.wait_for(
                self._paste_text(content, enter=True), timeout=self._deliver_timeout_s
            )
        except TimeoutError as exc:
            logger.error(
                "tmux deliver: paste into pane timed out after %.0fs: %r",
                self._deliver_timeout_s,
                preview,
            )
            raise RuntimeError(
                f"steering message not delivered: tmux paste timed out after "
                f"{self._deliver_timeout_s:.0f}s"
            ) from exc
        finally:
            self._send_lock.release()
        # Record the correlation only on a successful paste — the message is now in
        # the CLI's input queue. The matching UserPromptSubmit hook pops this to stamp
        # the originating msg_id onto the "Claude consumed it" signal.
        self._pending_prompt_correlations.append(
            (msg_id, request_id, self._normalize_prompt(content))
        )
        logger.info("tmux deliver: pasted %d chars into pane OK", len(content))

    async def _require_composer(self) -> None:
        """Refuse to type a new turn unless Claude Code is showing its prompt.

        Claude Code can put up a screen of its own that fires no hook (an onboarding
        dialog such as "Teach auto mode about your environment?", a settings menu).
        Text pasted there drives the menu instead of starting a turn, so the message is
        lost while Forge shows it delivered and waits for a turn that never comes.
        """
        screen = self._clean_terminal_text(await self._capture_pane_text())
        if self._composer_visible(screen) or self._repl_looks_ready(screen):
            return
        headline = self._screen_headline(screen)
        logger.error(
            "tmux deliver: Claude Code is not showing its prompt (%r); message NOT typed",
            headline,
        )
        raise DeliveryNotAcceptedError(
            "Claude Code is not showing its prompt, so the message was not typed: its "
            f"terminal shows {headline!r}. Answer or close that screen in the session's "
            "terminal, then send the message again"
        )

    @staticmethod
    def _composer_visible(screen: str) -> bool:
        """Whether Claude Code's input box is on screen, whatever it holds.

        The box is a ``❯`` row between two full-width ``─`` rules, above the status
        footer. It may hold a greyed suggestion of Claude Code's own ("go, token's in"),
        which plain capture cannot tell from typed text, so the box is recognised by its
        frame, not by being empty. A dialog replaces the box, so it has no such frame.
        """
        rows = [row.strip() for row in screen.splitlines()]
        rules = [index for index, row in enumerate(rows) if row and set(row) == {"─"}]
        for above, below in zip(rules, rules[1:], strict=False):
            inside = [row for row in rows[above + 1 : below] if row]
            if inside and inside[0].startswith("❯"):
                return True
        return False

    @staticmethod
    def _screen_headline(screen: str) -> str:
        """The title of what the terminal shows: the first row below its last full rule
        (Claude Code draws one above a dialog), else its last non-empty row."""
        rows = [row.strip() for row in screen.splitlines()]
        rules = [index for index, row in enumerate(rows) if row and set(row) <= _RULE_CHARS]
        below = rows[rules[-1] + 1 :] if rules else []
        for row in below:
            if row:
                return row
        return next((row for row in reversed(rows) if row), "")

    @staticmethod
    def _normalize_prompt(text: str) -> str:
        """Collapse whitespace so a delivered message matches the prompt Claude echoes
        back via UserPromptSubmit (the REPL may reflow/trim it, and v2.1.282+ wraps a
        long/multi-line paste in a `<pasted_content id="...">` reference chip)."""
        text = _PASTED_CONTENT_WRAPPER_RE.sub("", text)
        return " ".join(text.split())

    def _match_prompt_correlation(self, prompt: str) -> tuple[bool, str | None, str | None]:
        """Pop the delivered-message correlation whose text matches this submitted
        prompt and return (matched, msg_id, request_id). Returns (False, None, None)
        without consuming anything when there's no match (a prompt we didn't originate,
        e.g. a slash command typed directly in the pane), so ids are never mis-attributed.

        ``matched`` is separate from the ids: the session's initial prompt is delivered
        without a msg_id/request_id, yet it still proves the main pane's native id."""
        target = self._normalize_prompt(prompt)
        if not target:
            return False, None, None
        for i, (msg_id, request_id, norm) in enumerate(self._pending_prompt_correlations):
            if norm == target:
                del self._pending_prompt_correlations[i]
                return True, msg_id, request_id
        return False, None, None

    def _begin_turn(self) -> None:
        """Start tracking a new turn so its output streams and completion fires.

        Used by both a fresh message and the first message of an idle session.
        Does NOT finish any prior turn — delivery is non-disruptive.
        """
        self._turn_done = asyncio.Event()
        self._turn_active = True
        self._turn_started_at = time.monotonic()
        self._pane_idle_since = None
        self._turn_last_output_at = None
        self._turn_stream_started = False
        self._turn_buffer = []
        self._turn_last_clean_text = ""
        self._turn_displayed_texts = []
        self._display_msg_buffers = {}
        self._reset_text_identity_tracking()
        self._idle_display = None
        self._idle_completed_prompt = ""
        self._main_hook_tools.clear()
        self._turn_prompt_text = ""
        # The watchdog captures the `_turn_done` Event it was started with. A fresh
        # turn always gets a freshly-created Event (above), so we MUST bind a live
        # watchdog to it — otherwise the new turn never closes. Cancel any prior
        # watchdog: if it already finished (or signalled the previous turn but is
        # still mid-sleep), reusing it would leave the new Event with no watcher.
        prior = self._turn_watchdog_task
        if prior is not None and not prior.done():
            prior.cancel()
        self._turn_watchdog_task = asyncio.create_task(
            self._watch_turn_completion(self._turn_done),
            name=f"tmux-turn-watch-{self._session_name}",
        )

    async def interrupt(self) -> None:
        await self.send_control("interrupt")

    async def get_effort(self) -> dict:
        return {
            "current": self._reasoning_effort,
            "levels": list(MODEL_EFFORTS.get(self._model, ())),
            "mutable": True,
            "applies_to": "next_turn",
        }

    async def _set_effort(self, effort: str) -> None:
        effort = validate_effort(effort, MODEL_EFFORTS.get(self._model, ()))
        if self._turn_active:
            raise ValueError("Claude is working. Change /effort after this turn finishes.")
        async with self._send_lock:
            await self._wait_for_repl_ready()
            # The slider's "s" applies the level to this session only; a typed
            # `/effort X` would save X as the host default (LEX-2022).
            await self._send_slash_command("effort")
            screen = await self._await_screen(_SLIDER_SESSION_ONLY, "/effort")
            current = _slider_level(screen)
            if current is None:
                note = await self._close_picker()
                raise RuntimeError(f"Could not read the /effort slider's position{note}")
            step = _SLIDER_LEVELS.index(effort) - _SLIDER_LEVELS.index(current)
            for _ in range(abs(step)):
                await self._send_key("Right" if step > 0 else "Left")
            await self._await_picker_state(
                lambda text: _slider_level(text) == effort,
                f"the /effort slider did not move to {effort}",
            )
            await self._send_key("s")
            await self._await_ack(
                f"Set effort level to {effort} (this session only)", "effort", effort
            )
            self._reasoning_effort = effort

    async def get_runtime_options(self, *, refresh: bool = False) -> dict:
        """The Claude models the effort vocabulary knows, and the model in effect.

        Claude Code publishes no model catalog, and a running session can switch only
        to its /model picker's models without changing the host default (LEX-2022), so
        the choices are ``SESSION_SWITCH_MODELS``; ``current.model`` follows the native
        transcript, so a ``/model`` typed in the terminal shows here too.
        """
        if self._model_gateway_url:
            raise RuntimeError("Runtime options are not offered behind a model gateway")
        models = []
        for model in SESSION_SWITCH_MODELS:
            levels = MODEL_EFFORTS[model]
            models.append(
                {
                    "id": model,
                    "model": model,
                    "name": model,
                    "description": "",
                    "default": model == self._launch_model,
                    "hidden": False,
                    "effort_levels": list(levels),
                    "default_effort": preferred_effort(levels, model),
                    "service_tiers": [],
                    "default_service_tier": None,
                    "input_modalities": [],
                }
            )
        return {
            "source": "catalog",
            "applies_to": "next_turn",
            "models": models,
            "current": {
                "model": self._model,
                "effort": self._reasoning_effort,
                "service_tier": None,
            },
            "active_turn": {"id": None, "model": self._model} if self._turn_active else None,
        }

    async def _set_runtime_options(self, options: object) -> None:
        """Type ``/model`` (and ``/effort``) exactly as the slash passthrough would."""
        if not isinstance(options, dict) or not options:
            raise ValueError("Provide at least one runtime option")
        if options.keys() - {"model", "effort", "service_tier"}:
            raise ValueError("Unsupported runtime option; only model, effort and service_tier")
        if options.get("service_tier") is not None:
            raise ValueError("Claude Code offers no service tiers")
        model = options.get("model") or self._model
        if "model" in options and model != self._model and model not in SESSION_SWITCH_MODELS:
            offered = ", ".join(SESSION_SWITCH_MODELS)
            raise ValueError(
                f"A running Claude Code session can switch only to {offered} for this "
                f"session alone; {model} needs the session's model set "
                "(PUT /sessions/{id}) and a relaunch"
            )
        effort = options.get("effort")
        if effort is not None:
            if not isinstance(effort, str):
                raise ValueError("Effort must be a string")
            # Effort alone is validated exactly as /effort is, for any launch model.
            validate_effort(effort, MODEL_EFFORTS.get(model, ()))
        if model != self._model:
            await self._set_model(model)
        if effort is not None:
            await self._set_effort(effort)

    async def _set_model(self, model: str) -> None:
        if self._turn_active:
            raise ValueError("Claude is working. Change /model after this turn finishes.")
        display = SESSION_SWITCH_MODELS.get(model)
        if display is None:
            raise ValueError(f"{model} is not offered by the Claude Code /model picker")
        async with self._send_lock:
            await self._wait_for_repl_ready()
            # The picker's "s" selects the model for this session only; a typed
            # `/model X` would save X as the host default (LEX-2022).
            await self._send_slash_command("model")
            screen = await self._await_screen(_PICKER_SESSION_ONLY, "/model")
            rows = _picker_rows(screen)
            target = _picker_row_for(rows, display)
            cursor = next((r for r in rows if r[0]), None)
            if target is None or cursor is None:
                note = await self._close_picker()
                raise RuntimeError(
                    f"The /model picker offers no {display} row; this Claude Code "
                    f"version cannot switch to it for this session{note}"
                )
            step = target[1] - cursor[1]
            for _ in range(abs(step)):
                await self._send_key("Down" if step > 0 else "Up")
            await self._await_picker_state(
                lambda text: any(r[0] and r[1] == target[1] for r in _picker_rows(text)),
                f"the /model picker cursor did not reach {display}",
            )
            await self._send_key("s")
            after = await self._await_ack(
                f"Set model to {display} for this session only", "model", display
            )
            self._model = model
            # The new model may bring its own effort (Fable 5.2: high); record what the
            # CLI now shows, so the applied frame never carries a stale effort.
            shown = _FOOTER_EFFORT.findall(after)
            if shown:
                self._reasoning_effort = shown[-1]

    async def _close_picker(self) -> str:
        """Leave the pane as it was: close an open picker or dialog, drop a stray "s".

        Esc goes back one level (a confirm dialog returns to its picker), so it is
        pressed while one is visible, each time only after the screen redrew: a spare
        Esc at the prompt could open Claude's rewind menu. The close is confirmed;
        returns "" at the prompt, else a note for the caller's error (LEX-2022).
        """
        try:
            async with asyncio.timeout(self._effort_control_timeout):
                text = await self._capture_pane_text()
                while _picker_open(text):
                    await self._send_key("Escape")
                    shown = text
                    while text == shown:
                        await asyncio.sleep(self._pane_poll_interval_s)
                        text = await self._capture_pane_text()
        except TimeoutError:
            return "; the picker is still open after Esc, close it in the terminal"
        if any(line.strip() == "❯ s" for line in text.splitlines()[-8:]):
            await self._send_key("BSpace")
        return ""

    async def _await_screen(self, marker: str, command: str) -> str:
        """The pane once ``marker`` shows; a timeout closes the picker and names the knob."""
        return await self._await_picker_state(
            lambda text: marker in text, f"Claude did not open the {command} picker"
        )

    async def _await_picker_state(self, ready, what: str) -> str:
        try:
            async with asyncio.timeout(self._effort_control_timeout):
                while True:
                    text = await self._capture_pane_text()
                    if ready(text):
                        return text
                    await asyncio.sleep(self._pane_poll_interval_s)
        except TimeoutError as exc:
            note = await self._close_picker()
            raise RuntimeError(
                f"{what} within effort_control_timeout_s; raise it if the CLI is slow "
                f"to answer{note}"
            ) from exc

    async def _await_ack(self, ack: str, command: str, choice: str) -> str:
        """The native acknowledgement under the latest `/command` echo; a saved default
        is a hard error. Older identical lines above an earlier echo never count.

        With history, Claude first asks "Switch model?" / "Change effort level?" (the
        cache is re-read). The request is the user's choice, so the dialog is answered
        only when its selected option is "Yes, switch to <choice>"; any other dialog (a
        hook's, or one focused on "No") is closed and reported (LEX-2022). The dialog
        is read from the live screen, not below the echo, which it may replace. Both
        the answer and the refusal wait until the dialog stayed unchanged for
        ``effort_confirm_settle_s``: a key sent as it first draws can be lost, and the
        switch then times out and is cancelled ("Kept model as …", mini 2026-11-10);
        a half-drawn dialog (its title over the picker's rows) is not yet the dialog
        and must not be refused (mini, Claude Code 2.1.322, 2026-11-15). A dialog that
        is still there, unchanged, a settle period after Enter did not take it and gets
        Enter again.
        """
        confirm = f"Yes, switch to {choice}"
        seen: str | None = None
        seen_at = 0.0
        try:
            async with asyncio.timeout(self._effort_control_timeout):
                while True:
                    text = await self._capture_pane_text()
                    tail = _after_last_echo(text, command)
                    if tail is not None and ack in tail:
                        return text
                    if tail is not None and "saved as your default" in tail:
                        raise RuntimeError(
                            f"Claude saved the /{command} change as the host default; "
                            "check ~/.claude/settings.json and restore it"
                        )
                    dialog = _confirm_dialog(text)
                    if dialog is None:
                        seen = None
                    elif dialog != seen:
                        seen, seen_at = dialog, time.monotonic()
                    elif time.monotonic() - seen_at >= self._effort_confirm_settle:
                        if not any(line.startswith("❯") and confirm in line for line in dialog):
                            note = await self._close_picker()
                            raise RuntimeError(
                                f"Claude asked to confirm the /{command} change in a way "
                                f"the broker does not answer; confirm it in the terminal{note}"
                            )
                        await self._send_key("Enter")
                        seen_at = time.monotonic()
                    await asyncio.sleep(self._pane_poll_interval_s)
        except TimeoutError as exc:
            note = await self._close_picker()
            raise RuntimeError(
                f"Claude did not acknowledge /{command} within effort_control_timeout_s; "
                f"raise it if the CLI is slow to answer{note}"
            ) from exc

    async def reconnect_mcp_servers(self, names: list[str]) -> list[McpServerOutcome]:
        """Type ``/mcp reconnect <name>`` for each server and read Claude Code's answer.

        The inline command reconnects without the ``/mcp`` menu. One server at a time, so
        each answer belongs to its server; an answer is new when the screen shows one more
        (or a different last one) than before the command. A server with no answer within
        ``mcp_reconnect_timeout_s`` is reported failed, never assumed connected.
        """
        if self._turn_active:
            raise ValueError("Claude is working. Reconnect MCP servers after this turn finishes.")
        if not self.is_alive:
            raise RuntimeError("Claude Code is not running in this session")
        outcomes: list[McpServerOutcome] = []
        async with self._send_lock:
            await self._wait_for_repl_ready()
            for name in names:
                outcomes.append(await self._reconnect_mcp_server(name))
        return outcomes

    async def _reconnect_mcp_server(self, name: str) -> McpServerOutcome:
        before = answers_in(name, await self._capture_pane_text())
        await self._send_slash_command("mcp", arguments=f"reconnect {name}")
        try:
            async with asyncio.timeout(self._mcp_reconnect_timeout):
                while True:
                    screen = await self._capture_pane_text()
                    after = answers_in(name, screen)
                    if after and after != before:
                        outcome = last_outcome(name, screen)
                        if outcome is not None:
                            return outcome
                    await asyncio.sleep(self._pane_poll_interval_s)
        except TimeoutError:
            message = (
                f"Claude Code did not answer the reconnect of {name} within "
                f"{self._mcp_reconnect_timeout:g}s; raise mcp_reconnect_timeout_s if it is slow"
            )
            record_cap_hit("mcp_reconnect_timeout_s", message)
            return McpServerOutcome(
                name, "failed", f"no answer within {self._mcp_reconnect_timeout:g}s"
            )

    async def send_control(self, subtype: str, **kwargs: object) -> None:
        if not self.is_alive:
            await self.start()

        if subtype == "set_effort":
            await self._set_effort(str(kwargs.get("effort") or ""))
            return

        if subtype == "set_model":
            await self._set_runtime_options({"model": kwargs.get("model")})
            return

        if subtype == "set_runtime_options":
            await self._set_runtime_options(kwargs.get("options"))
            return

        if subtype == "interrupt":
            await self._send_key("C-c", pane_id=self._coerce_str(kwargs.get("pane_id")))
            if self._turn_active:
                await self._finish_synthetic_turn(reason="interrupted", is_error=True)
            return

        if subtype == "ask_user_answer":
            # CLI-mode questions bridge: a remote client answered a TTY permission/question we
            # surfaced as a structured `ask_user_question`. Translate the choice back into the pane
            # (digit for the matched menu row; Escape to deny). See `_answer_tty_prompt`.
            await self._answer_tty_prompt(
                self._coerce_str(kwargs.get("request_id")),
                kwargs.get("answers"),
                pane_id=self._coerce_str(kwargs.get("pane_id")),
                skipped=kwargs.get("skipped"),
            )
            return

        if subtype in {"terminal_input", "input"}:
            text = self._coerce_str(kwargs.get("data")) or self._coerce_str(kwargs.get("text"))
            if text:
                async with self._send_lock:
                    await self._paste_text(
                        text,
                        enter=bool(kwargs.get("enter", False)),
                        pane_id=self._coerce_str(kwargs.get("pane_id")),
                    )
            return

        if subtype in {"terminal_key", "key"}:
            raw_keys = kwargs.get("keys")
            # The broker supplies keys=[] for the single-key wire form. Only a
            # nonempty sequence overrides key; otherwise Enter/Escape silently
            # disappear between the broker and this adapter.
            if isinstance(raw_keys, list) and raw_keys:
                keys = [self._normalize_key(str(key)) for key in raw_keys if str(key)]
            else:
                key = self._coerce_str(kwargs.get("key")) or self._coerce_str(raw_keys)
                keys = [self._normalize_key(key)] if key else []
            async with self._send_lock:
                for key in keys:
                    await self._send_key(key, pane_id=self._coerce_str(kwargs.get("pane_id")))
            return

        if subtype == "terminal_resize":
            cols = int(kwargs.get("cols") or kwargs.get("columns") or 0)
            rows = int(kwargs.get("rows") or 0)
            if cols > 0 and rows > 0:
                async with self._send_lock:
                    await self._resize_pane(
                        cols=cols,
                        rows=rows,
                        pane_id=self._coerce_str(kwargs.get("pane_id")),
                    )
            return

        if subtype in {"slash_command", "terminal_slash_command"}:
            command = self._coerce_str(kwargs.get("command"))
            if command:
                async with self._send_lock:
                    await self._send_slash_command(
                        command,
                        arguments=(
                            self._coerce_str(kwargs.get("arguments"))
                            or self._coerce_str(kwargs.get("args"))
                        ),
                        pane_id=self._coerce_str(kwargs.get("pane_id")),
                    )
            return

        if subtype in {"redirect", "steer"}:
            content = self._coerce_str(kwargs.get("content"))
            if content:
                # Same native delivery as a regular message: type it into the
                # live CLI and ensure the turn is tracked so the reply streams.
                await self._deliver_user_text(
                    content,
                    msg_id=self._coerce_str(kwargs.get("msg_id")) or None,
                    request_id=self._coerce_str(kwargs.get("request_id")) or None,
                )

    async def discover_slash_commands(self, *, refresh: bool = False) -> list[dict]:
        """Discover slash commands from Claude Code's live `/` autocomplete menu."""
        if not refresh and self._slash_commands_cache:
            return list(self._slash_commands_cache)
        if not self.is_alive:
            await self.start()
        if self._turn_active:
            return list(self._slash_commands_cache)

        async with self._send_lock:
            if self._turn_active:
                return list(self._slash_commands_cache)
            commands = await self._discover_slash_commands_from_terminal()
            if commands:
                self._slash_commands_cache = commands
                await self._emit(
                    {
                        "type": "slash_commands",
                        "event_type": "slash.commands",
                        "commands": commands,
                        "source": "tmux_autocomplete",
                    }
                )
            return list(self._slash_commands_cache)

    async def send_control_response(self, request_id: str, response: dict) -> None:
        await self._emit(
            {
                "type": "terminal_control_response_ignored",
                "request_id": request_id,
                "response": response,
                "reason": "interactive terminal permission prompts are handled in the TTY",
            }
        )

    async def handle_claude_hook(self, payload: dict[str, Any]) -> bool:
        """Convert Claude Code hook callbacks into Skuld events.

        The terminal pane remains the interactive display channel. Hooks provide
        the semantic channel: prompt state, tool calls/results, permissions, and
        the final assistant message for a turn.
        """
        event_name = self._hook_event_name(payload)
        self._last_hook_monotonic = time.monotonic()
        reported_turn = self._coerce_str(payload.get("turn_id"))
        if (
            reported_turn
            and self._turn_active
            and reported_turn != self._finished_hook_turn_id
            and not self._is_child_hook(payload)
        ):
            self._hook_turn_id = reported_turn  # any main-agent hook may name the turn
        await self._emit(
            {
                "type": "claude_hook",
                "event_type": "claude.hook",
                "hook_event_name": event_name,
                "payload": payload,
                "metadata": {"source": "claude_hook"},
            }
        )
        if self._is_side_query_hook(payload, event_name):
            # Logged above for audit; never a tool call, turn or question of the
            # session (LEX-2025: a side query's AskUserQuestion held ios-release 2 h).
            self._native_control_counts["side_query_hooks_ignored"] += 1
            return True
        if event_name != "UserPromptSubmit":
            self._schedule_native_usage(payload)
        self._note_superseding_hook(event_name, payload)
        self._note_main_transcript_path(payload)

        if event_name == "UserPromptSubmit":
            if not self._is_child_hook(payload):
                self._idle_display = None
                self._idle_completed_prompt = ""
            self._mark_semantic_turn_started()
            prompt = payload.get("prompt")
            prompt_str = prompt if isinstance(prompt, str) else ""
            # Claude just took a user prompt into its flow. Correlate it back to the
            # message we pasted so the client can flip THAT steering bubble to active.
            matched, msg_id, request_id = self._match_prompt_correlation(prompt_str)
            # NATIVE-ID CAPTURE: a prompt that correlates to something WE pasted is provably
            # the MAIN pane's conversation (teammate/subagent claude processes share this hook
            # endpoint and POST their OWN session ids — blind capture would wire a restart to
            # resume a subagent's conversation). Uncorrelated prompts are ignored.
            if matched:
                native = payload.get("session_id")
                if isinstance(native, str) and native.strip():
                    self._claude_native_session_id = native.strip()
                    self._save_conversation(
                        self._claude_native_session_id, payload.get("transcript_path")
                    )
            self._schedule_native_usage(payload)
            event: dict[str, Any] = {
                "type": "terminal_prompt_submitted",
                "event_type": "claude.prompt.submitted",
                "prompt": prompt_str,
                "claude_session_id": payload.get("session_id"),
                "transcript_path": payload.get("transcript_path"),
                "metadata": {"source": "claude_hook"},
            }
            if msg_id:
                event["msg_id"] = msg_id
            if request_id:
                event["request_id"] = request_id
            await self._emit(event)
            return True

        if event_name == "PreToolUse":
            async with self._text_hook_lock:
                self._mark_semantic_turn_started()
                if not self._is_child_hook(payload):
                    self._idle_display = None
                    self._idle_completed_prompt = ""
                    if tool_id := self._coerce_str(payload.get("tool_use_id")):
                        self._main_hook_tools.add(tool_id)
                await self._emit_native_text_before_tool(payload)
                await self._emit_tool_use_from_hook(payload)
            return True

        if event_name in {"PostToolUse", "PostToolUseFailure"}:
            await self._emit_tool_result_from_hook(
                payload,
                is_error=event_name == "PostToolUseFailure",
            )
            if event_name == "PostToolUse":
                await self._surface_plan_from_task_tool(payload)
            if not self._is_child_hook(payload):
                self._main_hook_tools.discard(self._coerce_str(payload.get("tool_use_id")))
            return True

        if event_name == "PermissionRequest":
            await self._emit_permission_request_from_hook(payload)
            return True

        if event_name == "PermissionDenied":
            await self._close_denied_permission(payload)
            return True

        if event_name == "MessageDisplay":
            async with self._text_hook_lock:
                await self._emit_message_display_from_hook(payload)
            return True

        if event_name == "Notification" and payload.get("notification_type") == "idle_prompt":
            async with self._text_hook_lock:
                await self._finish_native_idle_turn(payload)
            return True

        if event_name == "SubagentStart":
            await self._surface_subagent_start(payload)
            return True

        if event_name == "SubagentStop":
            await self._surface_subagent_stop(payload)
            return True

        if event_name == "TeammateIdle":
            # An agent-teams teammate finished its current work and went idle. Its split pane stays
            # ALIVE (idling for the next message), so neither #{pane_dead} eviction nor the vanished
            # sweep will ever reap it — this hook is the ONLY "teammate finished" signal, and it was
            # previously dropped. Evict the teammate so a running/reconnecting session shows only
            # CURRENTLY active teammates, never idle corpses lifted on replay.
            await self._finish_teammate_from_idle(payload)
            return True

        if event_name == "Stop":
            if self._is_child_hook(payload):
                return True
            last = self._last_result or {}
            if (
                not self._turn_active
                and last.get("stop_reason") == STOP_MISSING_REASON
                and self._normalize_prompt(self._coerce_str(payload.get("last_assistant_message")))
                == self._normalize_prompt(str(last.get("result") or ""))
            ):
                # The turn ended without its Stop already carried this exact text.
                return True
            if (
                not self._turn_active
                and self._idle_completed_prompt
                and payload.get("prompt_id") == self._idle_completed_prompt
                and self._coerce_str(payload.get("last_assistant_message")).strip()
                == (self._last_result or {}).get("result")
            ):
                return True
            await self._finish_hook_turn(
                content=self._coerce_str(payload.get("last_assistant_message")),
                reason="stop",
            )
            return True

        if event_name == "StopFailure":
            if self._is_child_hook(payload):
                return True
            await self._finish_hook_turn(
                content=(
                    self._coerce_str(payload.get("last_assistant_message"))
                    or self._coerce_str(payload.get("error"))
                ),
                reason="stop_failure",
                is_error=True,
            )
            return True

        return True

    def _schedule_native_usage(self, payload: dict[str, Any]) -> None:
        """Only a correlated main conversation may supply a transcript location."""
        native = self._coerce_str(payload.get("session_id"))
        if self._is_child_hook(payload) or not native or native != self._claude_native_session_id:
            return
        try:
            if str(uuid.UUID(native)) != native:
                return
        except ValueError:
            return
        path = Path(self._coerce_str(payload.get("transcript_path")))
        if not path.is_absolute() or path.name != f"{native}.jsonl":
            return
        state = self._native_usage_tail
        if state is None or state.session_id != native:
            if self._native_usage_task is not None:
                self._native_usage_task.cancel()
            state = _NativeUsageTail(session_id=native, path=path)
            self._native_usage_tail = state
            self._native_usage_task = None
        if state.path != path:
            return  # Do not rebind the same native identity to another path.
        state.requested += 1
        if self._native_usage_task is None or self._native_usage_task.done():
            self._native_usage_task = asyncio.create_task(self._drain_native_usage(state))

    def _read_native_usage_chunk(
        self, state: _NativeUsageTail
    ) -> tuple[bytes, tuple[int, int], bool]:
        fd = os.open(state.path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            stat = os.fstat(stream.fileno())
            if not S_ISREG(stat.st_mode):
                raise ValueError("not_regular")
            identity = (stat.st_dev, stat.st_ino)
            if state.identity is not None and (
                identity != state.identity or stat.st_size < state.offset
            ):
                return b"", identity, True
            stream.seek(state.offset)
            return stream.read(self._question_transcript_max_bytes), identity, False

    async def _native_usage_unavailable(self, state: _NativeUsageTail, reason: str) -> None:
        state.latest = None
        state.caught_up = False
        await self._emit(
            {
                "type": "system",
                "subtype": "claude_usage_unavailable",
                "session_id": state.session_id,
                "reason": reason,
                "metadata": {"source": "claude_native_transcript"},
            }
        )

    async def _drain_native_usage(self, state: _NativeUsageTail) -> None:
        """Drain complete JSONL rows cooperatively; every file read is bounded."""
        while state is self._native_usage_tail:
            requested = state.requested
            try:
                chunk, identity, replaced = await asyncio.to_thread(
                    self._read_native_usage_chunk, state
                )
            except (OSError, ValueError):
                await self._native_usage_unavailable(state, "transcript_unreadable")
                return
            if replaced:
                state.identity, state.offset, state.partial = identity, 0, b""
                state.discard_line = False
                await self._native_usage_unavailable(state, "transcript_replaced")
                continue
            state.identity = identity
            if not chunk:
                if requested != state.requested:
                    continue
                if state.partial or state.discard_line:
                    await self._native_usage_unavailable(state, "incomplete_record")
                elif state.latest is not None and not state.caught_up:
                    await self._emit({**state.latest, "caught_up": True})
                    state.caught_up = True
                if requested != state.requested:
                    continue
                return
            checkpoint = (state.partial, state.discard_line, state.latest, state.caught_up)
            try:
                await self._consume_native_usage_chunk(state, chunk)
            except BaseException:
                # A failed/cancelled broker callback must not consume unseen rows.
                # Successfully emitted native IDs may replay; the projector dedupes them.
                state.partial, state.discard_line, state.latest, state.caught_up = checkpoint
                raise
            state.offset += len(chunk)
            await asyncio.sleep(0)

    async def _consume_native_usage_chunk(self, state: _NativeUsageTail, chunk: bytes) -> None:
        state.caught_up = False
        data = state.partial + chunk
        state.partial = b""
        if state.discard_line:
            end = data.find(b"\n")
            if end < 0:
                return
            data = data[end + 1 :]
            state.discard_line = False
        lines = data.split(b"\n")
        state.partial = lines.pop()
        for line in lines:
            if len(line) > self._question_transcript_max_bytes:
                await self._native_usage_unavailable(state, "record_too_large")
                continue
            await self._emit_native_usage_row(state, line)
        if len(state.partial) > self._question_transcript_max_bytes:
            state.partial = b""
            state.discard_line = True
            await self._native_usage_unavailable(state, "record_too_large")

    async def _emit_native_usage_row(self, state: _NativeUsageTail, line: bytes) -> None:
        if not line.strip():
            return
        try:
            row = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            await self._native_usage_unavailable(state, "invalid_record")
            return
        if not isinstance(row, dict):
            return
        if (
            row.get("sessionId", row.get("session_id")) != state.session_id
            or row.get("isSidechain")
            or row.get("is_sidechain")
            or row.get("agentId")
            or row.get("agent_id")
            or row.get("parent_tool_use_id")
        ):
            return
        event: dict[str, Any] = {
            "type": "system",
            "session_id": state.session_id,
            "metadata": {"source": "claude_native_transcript"},
        }
        for key in ("uuid", "timestamp"):
            if isinstance(row.get(key), str):
                event[key] = row[key]
        if row.get("type") == "system" and row.get("subtype") == "compact_boundary":
            event["subtype"] = "compact_boundary"
            metadata = row.get("compact_metadata", row.get("compactMetadata"))
            if isinstance(metadata, dict):
                event["compact_metadata"] = {
                    key: value
                    for key, value in metadata.items()
                    if key in {"trigger", "pre_tokens", "preTokens", "post_tokens", "postTokens"}
                    and (
                        type(value) is int
                        or (
                            key == "trigger"
                            and isinstance(value, str)
                            and value in {"auto", "manual"}
                        )
                    )
                }
            state.latest = None
            await self._emit(event)
            return
        message = row.get("message")
        if row.get("type") != "assistant" or not isinstance(message, dict):
            return
        usage = message.get("usage")
        if (
            not isinstance(message.get("id"), str)
            or not message["id"]
            or not isinstance(usage, dict)
        ):
            return
        numeric = {
            key: value
            for key, value in usage.items()
            if key
            in {
                "input_tokens",
                "output_tokens",
                "cache_read_input_tokens",
                "cache_creation_input_tokens",
            }
            and type(value) is int
            and value >= 0
        }
        if not numeric:
            return
        event.update(
            subtype="claude_usage",
            caught_up=False,
            message={"id": message["id"], "usage": numeric, "content": []},
        )
        if isinstance(message.get("model"), str):
            event["message"]["model"] = message["model"]
            # The transcript is the ground truth for the model in effect: a /model
            # typed in the terminal shows up on the next response. Claude writes
            # ``<synthetic>`` on rows it produced itself, which name no model.
            if message["model"] and not message["model"].startswith("<"):
                self._model = message["model"]
        state.latest = event
        await self._emit(event)

    @staticmethod
    def _hook_event_name(payload: dict[str, Any]) -> str:
        event_name = (
            payload.get("hook_event_name")
            or payload.get("hookEventName")
            or payload.get("event")
            or payload.get("hook_event")
            or "unknown"
        )
        return str(event_name)

    def _is_side_query_hook(self, payload: dict[str, Any], event_name: str) -> bool:
        """A hook from Claude Code's own side queries (prompt suggestions, speculation).

        They report an ``agent_id`` but no ``agent_type``, never send SubagentStart and
        write no transcript; a real subagent (Task, fork) names its type and is
        registered when it starts. Measured on mini-m6 (LEX-2025): 400 such agents,
        none with a SubagentStart; main-agent hooks never carry an ``agent_id``.
        """
        agent_id = self._coerce_str(payload.get("agent_id") or payload.get("agentId"))
        if not agent_id or event_name == "SubagentStart":
            return False
        if self._coerce_str(payload.get("agent_type")):
            return False
        return agent_id not in self._hook_agents

    def _is_child_hook(self, payload: dict[str, Any]) -> bool:
        if payload.get("is_sidechain") or payload.get("isSidechain"):
            return True
        if payload.get("agent_id") or payload.get("agentId"):
            return True
        native = self._coerce_str(payload.get("session_id"))
        return bool(
            native and self._claude_native_session_id and native != self._claude_native_session_id
        )

    def _mark_semantic_turn_started(self) -> None:
        if self._turn_active:
            return
        # Native work can start without another paste (teammates, queued input,
        # terminal input). Every new turn needs its own completion event/watchdog.
        self._begin_turn()
        self._turn_last_output_at = self._turn_started_at

    async def _finish_native_idle_turn(self, payload: dict[str, Any]) -> None:
        """Recover a missing Stop only from matching native completion evidence."""
        prompt_id = self._coerce_str(payload.get("prompt_id"))
        if (
            self._is_child_hook(payload)
            or not self._turn_active
            or not prompt_id
            or not self._idle_display
            or self._idle_display[0] != prompt_id
            or self._display_msg_buffers
            or self._main_hook_tools
            or self._pending_tty_prompts
            or self._pending_prompt_correlations
        ):
            return
        await self._finish_hook_turn(content=self._idle_display[1], reason="native_idle")
        self._idle_completed_prompt = prompt_id

    def _reset_text_identity_tracking(self) -> None:
        self._displayed_message_ids.clear()
        self._native_pretool_text_ids.clear()
        self._pending_native_display_texts.clear()
        self._unmatched_display_texts.clear()

    async def _emit_native_text_before_tool(self, payload: dict[str, Any]) -> None:
        if self._is_child_hook(payload) or (
            self._active_subagent_stack and payload.get("tool_name") != "Task"
        ):
            return
        anchor = self._question_native_identity(payload)
        if not anchor.get("transcript_path"):
            return
        # Claude can POST PreToolUse before its asynchronous JSONL write is
        # visible. Wait only for the exact native tool proof, bounded by config;
        # no text (or a writer depending on hook return) falls back to captured
        # hook order without blocking the native tool indefinitely.
        try:
            async with asyncio.timeout(self._native_text_wait_s):
                while True:
                    items = await asyncio.to_thread(preceding_tool_text, anchor)
                    if items is not None:
                        break
                    await asyncio.sleep(self._native_text_poll_s)
        except TimeoutError:
            return
        for item in items:
            identity = (item["row_id"], item["index"])
            if identity in self._native_pretool_text_ids:
                continue
            text = item["text"]
            display_text = text.strip()
            if display_text in self._unmatched_display_texts:
                self._unmatched_display_texts.remove(display_text)
                self._native_pretool_text_ids.add(identity)
                continue
            await self._emit(
                {
                    "type": "assistant",
                    "message": {
                        "model": self._model or "interactive",
                        "content": [{"type": "text", "text": text}],
                    },
                    "metadata": {
                        "source": "claude_native_pretool",
                        "claude_message_id": item["message_id"],
                        "native_row_id": item["row_id"],
                        "native_block_index": item["index"],
                        "claude_session_id": anchor["native_session_id"],
                        "before_tool_use_id": anchor["native_tool_use_id"],
                    },
                }
            )
            self._native_pretool_text_ids.add(identity)
            self._pending_native_display_texts.append(display_text)
            self._turn_displayed_texts.append(display_text)

    def _closing_metadata(self, metadata: dict[str, Any], *, agent_ended: bool) -> dict[str, Any]:
        """A result's metadata; when the agent itself ended its turn, it names that turn.

        Only the agent's Stop ends its turn. A close Skuld makes on its own (the turn cap,
        idle or no-output timeouts, an interruption) leaves the agent working in the same
        turn, so its later output must keep flowing: such a result names no turn and the
        remembered finished turn stays as it was.
        """
        if not agent_ended:
            return metadata
        self._finished_hook_turn_id = self._hook_turn_id
        self._hook_turn_id = ""
        if self._finished_hook_turn_id:
            return {**metadata, "claude_turn_id": self._finished_hook_turn_id}
        return metadata

    def _is_late_flush(self, hook_turn_id: str, text: str) -> bool:
        """A display flush that landed after its turn ended.

        With both turn ids known it is exact, also while the next turn runs: the turn the
        agent's last Stop ended (LEX-1825), whatever the text; a new turn has a new id.
        Otherwise (older CLIs, a turn that reported no id) only an exact echo of the last
        result's text while idle counts, as before.
        """
        if hook_turn_id and self._finished_hook_turn_id:
            return hook_turn_id == self._finished_hook_turn_id
        if self._turn_active:
            return False
        last_result_text = str((self._last_result or {}).get("result") or "")
        return self._normalize_prompt(text) == self._normalize_prompt(last_result_text)

    async def _emit_message_display_from_hook(self, payload: dict[str, Any]) -> None:
        """MessageDisplay hook → a whole-message assistant frame per displayed message, MID-TURN.

        This is the live channel for the agent's intermediary prose. Hook mode otherwise
        emits tools only (Pre/PostToolUse) plus ONE final message at Stop, so everything the
        agent says BETWEEN tool calls never streamed — clients saw tool cards appear while
        the interleaved "normal messages" were dropped until the durable rebuild.

        Wire shape (CLI ≥2.1.x): the hook fires PER FLUSH with ``turn_id``, ``message_id``
        (stable across every flush of one message), ``index`` (0-based flush counter),
        ``final`` (true exactly once, on the last flush) and ``delta`` (the newly completed
        lines). Flushes are ACCUMULATED per message_id and ONE whole-message ``assistant``
        frame is emitted on the final flush. Whole messages (not text deltas) on purpose:
        the shared reducer folds an assistant frame's text into the durable turn's typed
        ``parts`` — interleaved with the tool parts — whereas a text delta only grows the
        flat ``content`` string and would VANISH from the durable interleaved transcript."""
        # Sidechain (subagent) prose has no top-level anchor in the main flow — skip it
        # (subagent tool frames already nest via parent attribution; prose attribution is
        # a separate feature).
        if self._is_child_hook(payload):
            return
        delta = payload.get("delta")
        if not isinstance(delta, str) or not delta:
            return
        message_id = self._coerce_str(payload.get("message_id")) or "current"
        buffer = self._display_msg_buffers.get(message_id, "")
        if buffer and not buffer.endswith("\n") and not delta.startswith("\n"):
            buffer += "\n"
        buffer += delta
        if not payload.get("final"):
            self._display_msg_buffers[message_id] = buffer
            if self._turn_active:
                # Keep the watchdog fed while a long message is still flushing.
                self._turn_last_output_at = time.monotonic()
            return
        self._display_msg_buffers.pop(message_id, None)
        text = buffer.strip()
        if not text:
            return
        # LATE-FLUSH RACE (verified live): on a fast turn cycle the final display flush can
        # land AFTER the Stop hook. The result path already carried this text into the turn
        # (apply_result_content), so re-emitting it would fabricate a twin turn — and calling
        # _mark_semantic_turn_started here would open a PHANTOM turn. Drop the echo; only a
        # genuinely novel post-turn message (never carried by the last result) still emits.
        hook_turn_id = self._coerce_str(payload.get("turn_id"))
        if self._is_late_flush(hook_turn_id, text):
            return
        if hook_turn_id:
            self._hook_turn_id = hook_turn_id
        self._mark_semantic_turn_started()
        prompt_id = self._coerce_str(payload.get("prompt_id"))
        if prompt_id:
            self._idle_display = (prompt_id, text)
            self._idle_completed_prompt = ""
        # Native and display IDs differ. Consume only ONE exact delayed display
        # occurrence per pre-tool native item; identical later messages survive.
        if message_id != "current" and message_id in self._displayed_message_ids:
            return
        self._displayed_message_ids.add(message_id)
        if text in self._pending_native_display_texts:
            self._pending_native_display_texts.remove(text)
            return
        if message_id == "current" and text in self._turn_displayed_texts:
            return  # Legacy hooks without an identity retain their redraw guard.
        self._unmatched_display_texts.append(text)
        self._turn_displayed_texts.append(text)
        if len(self._turn_displayed_texts) > 32:
            del self._turn_displayed_texts[:-32]
        await self._emit(
            {
                "type": "assistant",
                "message": {
                    "model": self._model or "interactive",
                    "content": [{"type": "text", "text": text}],
                },
                "metadata": {
                    "source": "claude_hook",
                    "hook_event_name": "MessageDisplay",
                    "claude_message_id": message_id,
                    **({"claude_turn_id": hook_turn_id} if hook_turn_id else {}),
                    "claude_session_id": payload.get("session_id"),
                    "transcript_path": payload.get("transcript_path"),
                },
            }
        )

    async def _emit_tool_use_from_hook(self, payload: dict[str, Any]) -> None:
        tool_name = self._coerce_str(payload.get("tool_name"))
        if not tool_name:
            return
        tool_input = payload.get("tool_input")
        tool_use_id = self._coerce_str(payload.get("tool_use_id")) or (f"hook-{uuid.uuid4().hex}")
        # CLI-mode questions bridge: the AskUserQuestion tool renders its menu in the TTY. Surface
        # it as a structured `ask_user_question` (its tool_input already carries the questions iOS
        # parses) so a remote client can answer; the tool_use is still emitted below for history.
        if tool_name == "AskUserQuestion" and isinstance(tool_input, dict):
            await self._surface_tty_ask_user_question(tool_input, payload=payload)
        if payload.get("tool_use_id") and not self._is_child_hook(payload):
            key = self._tool_key(tool_name, tool_input)
            self._main_tool_ids[key] = (tool_use_id, self._coerce_str(payload.get("session_id")))
            self._main_tool_ids.move_to_end(key)
            while len(self._main_tool_ids) > self._main_tool_id_limit:
                self._main_tool_ids.popitem(last=False)
        # Parent attribution: a NON-Task tool firing while a Task subagent is in flight belongs
        # to that subagent (stack top). The Task tool's OWN tool_use is a main-agent action ->
        # parent stays None. Computed BEFORE the Task push below so a Task never self-references.
        parent_id = (
            self._coerce_str(payload.get("parent_tool_use_id"))
            or self._coerce_str(payload.get("parentToolUseId"))
            or None
        )
        if parent_id is None and tool_name != "Task" and self._active_subagent_stack:
            parent_id = self._active_subagent_stack[-1]
        # Plan surfacing: TodoWrite carries Claude's full task list each call.
        if tool_name == "TodoWrite" and isinstance(tool_input, dict):
            await self._surface_plan_from_todowrite(tool_input)
        # Agents surfacing: the Task tool spawns a subagent. Register it by
        # tool_use_id so the matching PostToolUse can mark it stopped.
        if tool_name == "Task" and isinstance(tool_input, dict):
            await self._surface_agent_started_from_task(tool_use_id, tool_input)
        tool_use_block: dict[str, Any] = {
            "type": "tool_use",
            "id": tool_use_id,
            "name": tool_name,
            "input": tool_input if isinstance(tool_input, dict) else {},
        }
        # Subagent attribution — added ONLY when a Task subagent is in flight, so a main-agent
        # tool frame stays byte-identical to before (absent keys decode as nil on iOS).
        if parent_id is not None:
            tool_use_block["parent_tool_use_id"] = parent_id
            tool_use_block["agent_id"] = parent_id
        await self._emit(
            {
                "type": "assistant",
                "message": {
                    "model": self._model or "interactive",
                    "content": [tool_use_block],
                },
                "metadata": {
                    "source": "claude_hook",
                    "hook_event_name": "PreToolUse",
                    "claude_session_id": payload.get("session_id"),
                    "transcript_path": payload.get("transcript_path"),
                },
            }
        )

    async def _emit_tool_result_from_hook(
        self,
        payload: dict[str, Any],
        *,
        is_error: bool,
    ) -> None:
        tool_use_id = self._coerce_str(payload.get("tool_use_id"))
        if not tool_use_id:
            return
        matched = next(
            (
                (request_id, pending)
                for request_id, pending in self._pending_tty_prompts.items()
                if pending.get("native_tool_use_id") == tool_use_id
                and pending.get("native_session_id") == payload.get("session_id")
            ),
            None,
        )
        if (
            matched is None
            and self._coerce_str(payload.get("tool_name")) == "AskUserQuestion"
            and not self._is_child_hook(payload)
        ):
            # A question surfaced without native identity (e.g. an older broker's
            # session) still finishes with the same questions; close its card now.
            asked = (payload.get("tool_input") or {}).get("questions")
            orphan = next(
                (
                    (rid, pending)
                    for rid, pending in self._pending_tty_prompts.items()
                    if pending.get("kind") == "question"
                    and not pending.get("native_tool_use_id")
                    and asked
                    and pending.get("questions") == asked
                ),
                None,
            )
            if orphan is not None and not orphan[1].get("answer_in_flight"):
                await self._resolve_tty_answer(orphan[0], "completed_elsewhere", accepted=False)
        if matched is None and not self._is_child_hook(payload):
            matched = self._unbound_permission_for(payload)
        request_id, question = matched if matched else (None, None)
        if tool_use_id in self._question_result_ids:
            if question is not None and not question.get("answer_in_flight"):
                await self._close_completed_card(request_id, question, trigger="tool_result")
            return
        # Parent attribution: compute BEFORE popping so the Task's OWN result carries parent=None
        # (a main-agent action) while a child result nests under the stack top.
        is_task_result = tool_use_id in self._hook_agents
        parent_id = (
            self._coerce_str(payload.get("parent_tool_use_id"))
            or self._coerce_str(payload.get("parentToolUseId"))
            or None
        )
        if parent_id is None and not is_task_result and self._active_subagent_stack:
            parent_id = self._active_subagent_stack[-1]
        # Agents surfacing: a finished Task tool means its subagent stopped — pop it off the
        # active-subagent stack so subsequent main-agent tools de-attribute. list.remove (not
        # pop()) tolerates an out-of-LIFO-order Task completion.
        if is_task_result:
            await self._finish_agent(tool_use_id, is_error=is_error)
            try:
                self._active_subagent_stack.remove(tool_use_id)
            except ValueError:
                # The task may have completed before it entered the active stack.
                pass
        result = payload.get("tool_response")
        if result is None:
            result = payload.get("error", "")
        tool_result_block: dict[str, Any] = {
            "type": "tool_result",
            "tool_use_id": tool_use_id,
            "content": self._stringify_hook_value(result),
            "is_error": is_error,
        }
        # Subagent attribution — added ONLY when this result belongs to a Task subagent, so a
        # main-agent result frame stays byte-identical to before.
        if parent_id is not None:
            tool_result_block["parent_tool_use_id"] = parent_id
            tool_result_block["agent_id"] = parent_id
        frame = {
            "type": "user",
            "message": {"content": [tool_result_block]},
            "metadata": {
                "source": "claude_hook",
                "hook_event_name": ("PostToolUseFailure" if is_error else "PostToolUse"),
                "claude_session_id": payload.get("session_id"),
                "transcript_path": payload.get("transcript_path"),
            },
        }
        if question is not None and question.get("kind") == "question":
            response = payload.get("tool_response")
            question["native_result"] = {
                "is_error": is_error,
                "answers": response.get("answers") if isinstance(response, dict) else None,
                "rejected": is_error and self._is_cli_rejection(tool_result_block["content"]),
                "frame": frame,
            }
            frame["message"]["content"] = [
                self._mark_declined_result(question, question["native_result"], tool_result_block)
            ]
            await self._emit_question_result_once(tool_use_id, frame)
            # Answers entered in Claude's terminal or another client also finish
            # the native tool. Retire its card immediately, not at turn end.
            # An in-flight UI answer still needs exact answer-consumption proof.
            if question.get("answer_in_flight"):
                return
            if question.get("closing_for_message"):
                # A message's close confirmed after its delivery gave up (LEX-2016).
                await self._settle_closing_question(request_id, question, trigger="tool_result")
                return
            if await self._settle_planned_answer(request_id, question):
                return
            await self._resolve_tty_answer(
                request_id,
                "completed_elsewhere",
                accepted=False,
                dismissal=self._terminal_dismissal(
                    question, question["native_result"], trigger="tool_result"
                ),
            )
            return
        await self._emit(frame)
        if question is not None and not question.get("answer_in_flight"):
            await self._close_completed_card(request_id, question, trigger="tool_result")

    async def _close_completed_card(
        self, request_id: str | None, pending: dict[str, Any], *, trigger: str
    ) -> None:
        """The card's tool call finished without a client answer: close the card.

        A permission card is dismissed as resolved in the terminal; a question keeps
        its answer-receipt path. ``decision`` stays ``completed_elsewhere`` for both.
        """
        if pending.get("kind") == "permission" and request_id:
            await self._dismiss_tty_prompt(
                request_id,
                DISMISS_RESOLVED_IN_TERMINAL,
                trigger=trigger,
                decision="completed_elsewhere",
            )
            return
        if await self._settle_planned_answer(request_id, pending):
            return
        await self._resolve_tty_answer(request_id, "completed_elsewhere", accepted=False)

    async def _settle_planned_answer(self, request_id: str | None, pending: dict[str, Any]) -> bool:
        """Settle a card as answered when Claude's record matches the answer Skuld drove.

        Plans survive a recovery that found the menu gone (the keys most likely
        landed), so a record that arrives later is that answer, not one from the
        terminal (LEX-3081 review).
        """
        plans = pending.get("answer_plans")
        result = pending.get("native_result")
        if (
            not plans
            or not isinstance(result, dict)
            or not self._result_matches_plans(result, plans)
        ):
            return False
        self._native_control_counts["uncertain.settled_late"] += 1
        await self._resolve_tty_answer(request_id, "answered")
        return True

    def _unbound_permission_for(self, payload: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
        """A main-agent permission card with no tool id, for this exact tool call.

        PermissionRequest carries no tool_use_id; when no PreToolUse bound one, the
        same tool name and input from the main agent's result still identify it.
        """
        key = self._tool_key(self._coerce_str(payload.get("tool_name")), payload.get("tool_input"))
        native = self._coerce_str(payload.get("session_id"))
        return next(
            (
                (rid, pending)
                for rid, pending in self._pending_tty_prompts.items()
                if pending.get("kind") == "permission"
                and not pending.get("native_tool_use_id")
                and not pending.get("child")
                and pending.get("tool_key") == key
                and (
                    not native
                    or not pending.get("native_session_id")
                    or pending.get("native_session_id") == native
                )
            ),
            None,
        )

    async def _close_denied_permission(self, payload: dict[str, Any]) -> None:
        """Claude denied a tool call itself (``PermissionDenied``): its card is moot."""
        tool_use_id = self._coerce_str(payload.get("tool_use_id"))
        matched = next(
            (
                (rid, pending)
                for rid, pending in self._pending_tty_prompts.items()
                if pending.get("kind") == "permission"
                and tool_use_id
                and pending.get("native_tool_use_id") == tool_use_id
                and pending.get("native_session_id") == payload.get("session_id")
            ),
            None,
        )
        if matched is None and not self._is_child_hook(payload):
            matched = self._unbound_permission_for(payload)
        if matched is None or matched[1].get("answer_in_flight"):
            return
        await self._dismiss_tty_prompt(
            matched[0],
            DISMISS_RESOLVED_IN_TERMINAL,
            trigger="PermissionDenied",
            decision="completed_elsewhere",
        )

    async def _emit_permission_request_from_hook(self, payload: dict[str, Any]) -> None:
        tool_input = payload.get("tool_input")
        await self._emit(
            {
                "type": "claude_permission_request",
                "event_type": "claude.permission.request",
                "tool_name": payload.get("tool_name"),
                "input": tool_input if isinstance(tool_input, dict) else {},
                "permission_suggestions": payload.get("permission_suggestions", []),
                "claude_session_id": payload.get("session_id"),
                "transcript_path": payload.get("transcript_path"),
                "metadata": {"source": "claude_hook"},
            }
        )
        # CLI-mode questions bridge: ALSO surface the gate as a structured `ask_user_question` so a
        # remote client renders its answer card + the session flips to awaiting_input. The keystroke
        # translation on answer happens in `_answer_tty_prompt`.
        await self._surface_tty_permission(payload)

    # ──────────────────────────── Plan + running-agents surfacing ────────────────────────────

    @staticmethod
    def _normalize_status(status: object) -> str:
        text = str(status or "").strip().lower()
        if text in {"pending", "in_progress", "completed"}:
            return text
        if text in {"done", "complete", "finished"}:
            return "completed"
        if text in {"running", "active", "doing"}:
            return "in_progress"
        return text or "pending"

    async def _surface_plan_from_todowrite(self, tool_input: dict[str, Any]) -> None:
        """Emit Claude's full task list (the TodoWrite plan) as a structured `plan`.

        TodoWrite is what Claude Code versions before the task tools offer; newer
        versions plan with TaskCreate/TaskUpdate (`_surface_plan_from_task_tool`).
        """
        raw = tool_input.get("todos")
        if not isinstance(raw, list):
            return
        tasks: list[dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            content = self._coerce_str(item.get("content"))
            if not content:
                continue
            task = {"content": content, "status": self._normalize_status(item.get("status"))}
            active_form = self._coerce_str(item.get("activeForm"))
            if active_form:
                task["activeForm"] = active_form
            tasks.append(task)
        await self._emit_plan(tasks)

    async def _surface_plan_from_task_tool(self, payload: dict[str, Any]) -> None:
        """Fold one Claude task-tool result into the session's task list; emit it if it changed.

        Claude Code tracks work with TaskCreate/TaskUpdate (one task per call) instead of
        TodoWrite's full list, so the transport keeps the list itself. A task id appears only in
        TaskCreate's response, so this reads PostToolUse, where Claude has applied the change.
        TaskGet/TaskList responses are authoritative and resync the list. A payload without the
        shape these tools produce is reported, never skipped: the plan would silently go stale.
        """
        tool_name = self._coerce_str(payload.get("tool_name"))
        if tool_name not in _CLAUDE_TASK_TOOLS:
            return
        # A separate Claude process (an agent-teams teammate) works its own task list; its ids
        # would collide with the main list's. In-process subagents share the main list.
        native = self._coerce_str(payload.get("session_id"))
        if native and self._claude_native_session_id and native != self._claude_native_session_id:
            return
        before = [dict(task) for task in self._claude_tasks.values()]
        tool_input = payload.get("tool_input")
        response = payload.get("tool_response")
        try:
            match tool_name:
                case "TaskCreate":
                    self._apply_task_create(tool_input, response)
                case "TaskUpdate":
                    self._apply_task_update(tool_input, response)
                case "TaskGet":
                    self._apply_task_get(response)
                case "TaskList":
                    self._apply_task_list(response)
        except ClaudeTaskPayloadError as exc:
            await self._report_plan_unavailable(tool_name, payload, str(exc))
            return
        tasks = [dict(task) for task in self._claude_tasks.values()]
        if tasks != before:
            await self._emit_plan(tasks)

    def _apply_task_create(self, tool_input: object, response: object) -> None:
        created = self._task_field(self._task_mapping(response, "tool_response"), "task", dict)
        task_id = self._task_field(created, "id", str)
        subject = self._task_field(created, "subject", str)
        active_form = self._task_mapping(tool_input, "tool_input").get("activeForm")
        if active_form is not None and not isinstance(active_form, str):
            raise ClaudeTaskPayloadError("TaskCreate tool_input.activeForm is not a string")
        task = {"content": subject, "status": "pending"}
        if active_form:
            task["activeForm"] = active_form
        if task_id in self._claude_tasks:
            # Ids never repeat within one Claude task list, so a known id is a new list
            # (a cleared or new conversation): the old plan is gone.
            self._claude_tasks.clear()
        self._claude_tasks[task_id] = task

    def _apply_task_update(self, tool_input: object, response: object) -> None:
        result = self._task_mapping(response, "tool_response")
        if not self._task_field(result, "success", bool):
            return  # Claude refused the update (unknown task, blocked completion): no change.
        task_id = self._task_field(result, "taskId", str)
        fields = self._task_field(result, "updatedFields", list)
        if not all(isinstance(field, str) for field in fields):
            raise ClaudeTaskPayloadError("TaskUpdate tool_response.updatedFields is not strings")
        if not {"deleted", "subject", "activeForm", "status"} & set(fields):
            return  # Owner, description, dependencies or metadata: not part of the plan.
        task = self._claude_tasks.get(task_id)
        if task is None:
            raise ClaudeTaskPayloadError(
                f"TaskUpdate changed task #{task_id}, which this session never saw created; "
                "the plan resyncs at the agent's next TaskList"
            )
        if "deleted" in fields:
            del self._claude_tasks[task_id]
            return
        changes = self._task_mapping(tool_input, "tool_input")
        updated = dict(task)
        if "subject" in fields:
            updated["content"] = self._task_field(changes, "subject", str)
        if "activeForm" in fields:
            active_form = changes.get("activeForm")
            if not isinstance(active_form, str):
                raise ClaudeTaskPayloadError("TaskUpdate tool_input.activeForm is not a string")
            if active_form:
                updated["activeForm"] = active_form
            else:
                updated.pop("activeForm", None)
        if "status" in fields:
            change = self._task_field(result, "statusChange", dict)
            updated["status"] = self._task_status(change, "to")
        self._claude_tasks[task_id] = updated

    def _apply_task_get(self, response: object) -> None:
        found = self._task_mapping(response, "tool_response")
        if "task" not in found:
            raise ClaudeTaskPayloadError("TaskGet tool_response has no task")
        if found["task"] is None:
            return  # Claude answered "no such task".
        task_data = self._task_field(found, "task", dict)
        task_id = self._task_field(task_data, "id", str)
        subject = self._task_field(task_data, "subject", str)
        status = self._task_status(task_data, "status")
        task = self._claude_tasks.setdefault(task_id, {})
        task["content"] = subject
        task["status"] = status

    def _apply_task_list(self, response: object) -> None:
        listed = self._task_field(self._task_mapping(response, "tool_response"), "tasks", list)
        tasks: dict[str, dict[str, str]] = {}
        for item in listed:
            item_data = self._task_mapping(item, "TaskList task")
            task_id = self._task_field(item_data, "id", str)
            task = {
                "content": self._task_field(item_data, "subject", str),
                "status": self._task_status(item_data, "status"),
            }
            # TaskList omits activeForm; keep the one its create/update carried.
            active_form = self._claude_tasks.get(task_id, {}).get("activeForm")
            if active_form:
                task["activeForm"] = active_form
            tasks[task_id] = task
        self._claude_tasks = tasks

    @staticmethod
    def _task_mapping(value: object, where: str) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise ClaudeTaskPayloadError(f"{where} is {type(value).__name__}, not an object")
        return value

    @staticmethod
    def _task_field(data: dict[str, Any], key: str, kind: type) -> Any:
        value = data.get(key)
        if not isinstance(value, kind) or (kind is str and not value):
            raise ClaudeTaskPayloadError(f"task field {key!r} is {value!r}, not a {kind.__name__}")
        return value

    @classmethod
    def _task_status(cls, data: dict[str, Any], key: str) -> str:
        status = cls._task_field(data, key, str)
        if status not in _CLAUDE_TASK_STATUSES:
            raise ClaudeTaskPayloadError(f"task status {status!r} is not one of the plan statuses")
        return status

    async def _report_plan_unavailable(
        self, tool_name: str, payload: dict[str, Any], reason: str
    ) -> None:
        """Make a task-tool hook that could not update the plan loud: an error and a frame."""
        logger.error(
            "Claude %s hook could not update the session plan: %s. The Forge plan keeps its "
            "last state; check the Claude Code version's task-tool output.",
            tool_name,
            reason,
        )
        await self._emit(
            {
                "type": "system",
                "subtype": PLAN_UNAVAILABLE_SUBTYPE,
                "tool_name": tool_name,
                "tool_use_id": payload.get("tool_use_id"),
                "reason": reason,
                "metadata": {"source": "claude_hook"},
            }
        )

    async def _emit_plan(self, tasks: list[dict[str, Any]]) -> None:
        counts = {"total": len(tasks)}
        for status in _CLAUDE_TASK_STATUSES:
            counts[status] = sum(1 for t in tasks if t["status"] == status)
        await self._emit(
            {
                "type": "plan",
                "event_type": "claude.plan",
                "tasks": tasks,
                "counts": counts,
                "metadata": {"source": "claude_hook"},
            }
        )

    @staticmethod
    def _resolve_agent_id(payload: dict[str, Any]) -> str:
        """Best-available stable id for an agent across signals. Preferring
        tool_use_id lets a SubagentStart that carries the Task's tool_use_id merge
        with the Task entry instead of double-counting the same subagent."""
        for key in ("tool_use_id", "subagent_id", "agent_id", "id"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                return value
        return ""

    async def _start_agent(
        self,
        agent_id: str,
        *,
        kind: str,
        name: str,
        description: str = "",
        model: str = "",
    ) -> None:
        """Upsert an in-flight agent and emit a `started` agent_update. Re-emitting
        for a known id merges new fields (e.g. SubagentStart enriching a Task entry)
        — the broker registry is keyed by id, so this never duplicates."""
        if not agent_id:
            return
        agent = dict(self._hook_agents.get(agent_id, {}))
        agent.update({"id": agent_id, "kind": kind, "name": name, "status": "running"})
        if description:
            agent["description"] = description
        if model:
            agent["model"] = model
        agent.setdefault("started_at", datetime.now(UTC).isoformat())
        self._hook_agents[agent_id] = agent
        await self._emit_agent_update(agent, action="started")

    async def _finish_agent(self, agent_id: str, *, is_error: bool) -> None:
        agent = self._hook_agents.pop(agent_id, None)
        if agent is None:
            return
        agent = {
            **agent,
            "status": "failed" if is_error else "done",
            # Pairs with the existing started_at so a client can show a duration, and so a
            # retained finished row is distinguishable from a live one by data, not by absence.
            "ended_at": datetime.now(UTC).isoformat(),
        }
        await self._emit_agent_update(agent, action="stopped")

    async def _surface_agent_started_from_task(
        self, tool_use_id: str, tool_input: dict[str, Any]
    ) -> None:
        """A Task-tool call spawned a subagent."""
        name = (
            self._coerce_str(tool_input.get("subagent_type"))
            or self._coerce_str(tool_input.get("description"))
            or "subagent"
        )
        await self._start_agent(
            tool_use_id,
            kind="subagent",
            name=name,
            description=self._coerce_str(tool_input.get("description")),
        )
        # Push the Task tool_use_id so subsequent NON-Task hooks (which fire while this Task
        # blocks its parent) attribute to this subagent. Popped in _emit_tool_result_from_hook.
        if tool_use_id and tool_use_id not in self._active_subagent_stack:
            self._active_subagent_stack.append(tool_use_id)

    async def _surface_subagent_start(self, payload: dict[str, Any]) -> None:
        """A SubagentStart hook — Claude's purpose-built subagent-lifecycle signal.

        Real Claude (validated live) sends {agent_id, agent_type, cwd, session_id,
        transcript_path}; the id is agent_id and the name is agent_type. Other field
        spellings are accepted defensively for forward/backward compatibility.
        """
        agent_id = self._resolve_agent_id(payload)
        name = (
            self._coerce_str(payload.get("agent_type"))
            or self._coerce_str(payload.get("subagent_name"))
            or self._coerce_str(payload.get("subagent_type"))
            or self._coerce_str(payload.get("name"))
            or "subagent"
        )
        # The hook's transcript_path is the ONLY place the subagent's JSONL location is
        # handed to us — register it now so the tracker can tail tokens for this agent id.
        transcript_path = self._coerce_str(payload.get("transcript_path"))
        if agent_id and transcript_path:
            self._agent_usage.register(agent_id, transcript_path)
        await self._start_agent(
            agent_id,
            kind="subagent",
            name=name,
            description=self._coerce_str(payload.get("task")),
            model=self._coerce_str(payload.get("model")),
        )

    async def _surface_subagent_stop(self, payload: dict[str, Any]) -> None:
        reason = self._coerce_str(payload.get("reason")).lower()
        is_error = reason in {"failed", "error", "interrupted"} or bool(payload.get("error"))
        await self._finish_agent(self._resolve_agent_id(payload), is_error=is_error)

    async def _finish_teammate_from_idle(self, payload: dict[str, Any]) -> None:
        """A TeammateIdle hook → evict the teammate from the running-agents registry.

        The registry keys teammates by ``pane_id`` (from ``terminal_pane_opened``), but the hook
        identifies the teammate by ``teammate_name`` (== the pane's ``--agent-name``). We resolve
        the pane by that name and emit a ``stopped`` ``agent_update`` on the SAME pane_id key so the
        broker's existing ``_track_agent_update`` pops the corpse. If the pane is already gone the
        stopped frame is keyed by name — harmless (dead-pane eviction already handled that case)."""
        teammate_name = self._coerce_str(payload.get("teammate_name"))
        if not teammate_name:
            return
        pane_id = next(
            (pid for pid, pane in self._panes.items() if pane.agent_name == teammate_name),
            None,
        )
        await self._emit_agent_update(
            {
                "id": pane_id or f"teammate:{teammate_name}",
                "kind": "teammate",
                "name": teammate_name,
                "status": "done",
            },
            action="stopped",
        )

    async def _emit_agent_update(self, agent: dict[str, Any], *, action: str) -> None:
        await self._emit(
            {
                "type": "agent_update",
                "event_type": "claude.agent",
                "action": action,
                "agent": agent,
                "metadata": {"source": "claude_hook"},
            }
        )

    # ──────────────────────────── CLI-mode questions bridge ────────────────────────────
    #
    # The interactive Claude CLI handles permission gates + AskUserQuestion IN THE TTY (a numbered
    # selection menu — see `_is_terminal_chrome_row`: "Do you want to proceed?" + "1. ./2. ./3. .").
    # The SDK transport emits a structured, blocking `ask_user_question` (request_id + questions)
    # the broker turns into `awaiting_input` and iOS answers via `ask_user_answer`. We give the tmux
    # transport PARITY with no client change: surface the TTY prompt as the SAME structured frame,
    # then on the structured answer translate the chosen option back into pane keystrokes.

    def _next_tty_request_id(self) -> str:
        self._tty_question_seq += 1
        return f"tty-{self._tty_question_seq}-{uuid.uuid4().hex[:8]}"

    async def _surface_tty_permission(self, payload: dict[str, Any]) -> None:
        """Surface a Claude-CLI permission gate as a structured `ask_user_question`.

        Claude draws the menu only after this HTTP hook returns, so the card is registered now
        (messages to the session are refused from this moment) and sent by
        `_open_permission_card` once the live menu is on screen, with the menu's own labels
        (LEX-1950): a person-only prompt offers just Yes / No, an edit offers "accept edits for
        this session", and a card must never offer a row the menu does not have. The answer is
        still resolved against the LIVE menu (`_answer_tty_prompt`).
        """
        tool_name = self._coerce_str(payload.get("tool_name")) or "this action"
        tool_input = payload.get("tool_input")
        # In bypass and auto mode AskUserQuestion still fires PermissionRequest for
        # the question itself, but Claude renders no gate: only the question menu.
        # PreToolUse already surfaced that exact question. Keep the advisory hook
        # event, but do not invent a second authorization gate. Claude reports its
        # live mode in the hook payload (the runner may set it in user settings, and
        # a user can switch modes mid-session); Skuld's own flag is the fallback.
        if (
            self._permission_mode_has_no_gate(payload)
            and tool_name == "AskUserQuestion"
            and isinstance(tool_input, dict)
            and tool_input.get("questions")
            and any(
                pending.get("kind") == "question"
                and not pending.get("answer_uncertain")
                and pending.get("questions") == tool_input["questions"]
                for pending in self._pending_tty_prompts.values()
            )
        ):
            return
        detail = self._permission_detail(tool_name, tool_input)
        request_id = self._next_tty_request_id()
        question = {
            "header": tool_name,
            "question": detail or f"Allow {tool_name}?",
            "options": [
                {"label": "Allow"},
                {"label": "Allow & don't ask again"},
                {"label": "Deny"},
            ],
            "multiSelect": False,
        }
        self._cancel_submit_confirmations()
        native_tool_use_id = self._coerce_str(payload.get("tool_use_id"))
        native_session_id = self._coerce_str(payload.get("session_id"))
        child = self._is_child_hook(payload)
        if not native_tool_use_id and not child:
            bound = self._main_tool_ids.pop(self._tool_key(tool_name, tool_input), None)
            if bound and (not native_session_id or bound[1] == native_session_id):
                native_tool_use_id, native_session_id = bound
        person_only = (
            tool_name != "AskUserQuestion"
            and self._permission_mode(payload) == _PERSON_ONLY_PERMISSION_MODE
        )
        await self._retire_generic_cards()
        self._pending_tty_prompts[request_id] = {
            "kind": "permission",
            "tool_name": tool_name,
            "questions": [question],
            # Permissions may be settled locally (including bypass mode). Bind
            # their cleanup to the exact tool and native session, never its name.
            "native_tool_use_id": native_tool_use_id,
            "native_session_id": native_session_id,
            # An unbound card can still close on the main agent's result for this
            # exact tool call (same tool and input), never on its name alone.
            "tool_key": self._tool_key(tool_name, tool_input),
            "child": child,
            "person_only": person_only,
            **self._card_opened(),
            **(
                self._transcript_anchor(payload, native_session_id)
                if native_tool_use_id
                and native_session_id
                and not child
                and native_session_id == self._claude_native_session_id
                else {}
            ),
        }
        if person_only:
            logger.warning(
                "Claude shows a person-only permission prompt under %s (%s, card %s): "
                "it denies the command by itself after ~%.0fs unless someone answers",
                _PERSON_ONLY_PERMISSION_MODE,
                detail,
                request_id,
                self._person_only_prompt_timeout_s,
            )
        task = asyncio.create_task(
            self._open_permission_card(request_id),
            name=f"tmux-permission-menu-{self._session_name}",
        )
        self._permission_cards.add(task)
        task.add_done_callback(self._permission_cards.discard)

    async def _open_permission_card(self, request_id: str) -> None:
        """Send a permission card once, offering the live menu's own rows (LEX-1950).

        Waits up to ``_menu_render_wait_s`` for a permission menu (Claude's standard
        Yes / … / No, or a tool's own confirmation such as Workflow's "Yes, run it / View
        raw script / No") and offers exactly its rows. A menu that has not rendered by
        then leaves the generic Allow / Allow & don't ask again / Deny card, and the
        answer is mapped onto the live menu when it arrives; a choice the menu does not
        have is refused with the menu's own options (`_answer_tty_prompt_locked`).
        """
        deadline = time.monotonic() + max(self._menu_render_wait_s, 0.0)
        while True:
            rows = await self._capture_menu_rows()
            if self._permission_menu_shape(rows) or time.monotonic() >= deadline:
                break
            await asyncio.sleep(self._menu_poll_step_s)
        pending = self._pending_tty_prompts.get(request_id)
        if pending is None or pending.get("answer_in_flight") or pending.get("answer_uncertain"):
            # Closed or answered (a generic Telegram answer) before the menu rendered.
            return
        if not self._adopt_live_permission_rows(request_id, pending, rows):
            logger.info(
                "Claude's permission menu for card %s was not on screen after %.1fs; "
                "the card offers the generic choices and the answer is mapped onto the menu",
                request_id,
                self._menu_render_wait_s,
            )
        await self._emit_ask_user_question(request_id, pending["questions"])

    def _adopt_live_permission_rows(
        self, request_id: str, pending: dict[str, Any], rows: list[tuple[int, str]]
    ) -> bool:
        """Make the card offer the live menu's rows; False when they are not this menu."""
        if not self._permission_menu_shape(rows) or self._rows_show_pending_question(
            request_id, rows
        ):
            return False
        labels = [label for _, label in rows]
        question = {**pending["questions"][0], "options": [{"label": label} for label in labels]}
        pending["questions"] = [question]
        pending["live_labels"] = labels
        return True

    @classmethod
    def _permission_menu_shape(cls, rows: list[tuple[int, str]]) -> bool:
        """Whether the rows are a permission menu: Claude's standard one or a tool's own."""
        return bool(rows) and (
            cls._permission_menu_choices(rows) is not None or cls._custom_confirmation(rows)
        )

    async def _offer_live_permission_rows(
        self, request_id: str, pending: dict[str, Any], rows: list[tuple[int, str]]
    ) -> None:
        """Re-send the card with the live menu's rows after an answer it could not take."""
        if pending.get("live_labels") == [label for _, label in rows]:
            return
        if self._adopt_live_permission_rows(request_id, pending, rows):
            await self._emit_ask_user_question(request_id, pending["questions"])

    def _permission_mismatch_message(self, chosen: str, rows: list[tuple[int, str]]) -> str:
        """Why an answer was refused, naming what the live menu offers instead."""
        if not self._permission_menu_shape(rows):
            return (
                f'The live Claude menu is not a permission menu, so "{chosen}" was not sent '
                "and no keys were sent. Open the session to see what Claude is showing"
            )
        offered = ", ".join(f'"{label}"' for _, label in rows)
        return (
            f'The live Claude menu has no "{chosen}"; no keys were sent. '
            f"It offers {offered}: choose one of those"
        )

    @classmethod
    def _custom_confirmation(cls, rows: list[tuple[int, str]]) -> bool:
        """A yes/no-style menu that is not Claude's standard permission menu."""
        if cls._permission_menu_choices(rows) is not None:
            return False
        labels = [_menu_label_key(label) for _, label in rows]
        return (
            len(set(labels)) == len(labels)
            and any(re.match(r"(yes|allow)\b", label) for label in labels)
            and any(re.match(r"(no|deny)\b", label) for label in labels)
        )

    @classmethod
    def _custom_confirmation_digit(cls, chosen: str, rows: list[tuple[int, str]]) -> int | None:
        """Map only the generic Deny onto a custom menu's unique "No" row.

        A generic Allow never maps: a custom affirmative row can carry a broader scope
        ("Yes, allow for this session"), so the client must choose the live label.
        """
        if chosen != "deny" or not cls._custom_confirmation(rows):
            return None
        matches = [d for d, label in rows if re.match(r"(no|deny)\b", _menu_label_key(label))]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _tool_key(tool_name: str, tool_input: object) -> str:
        return tool_name + "\0" + json.dumps(tool_input, sort_keys=True, default=str)

    def _permission_mode_has_no_gate(self, payload: dict[str, Any]) -> bool:
        mode = self._coerce_str(payload.get("permission_mode"))
        if mode:
            return mode in _NO_GATE_PERMISSION_MODES
        return self._skip_permissions

    def _permission_mode(self, payload: dict[str, Any]) -> str:
        """Claude's live mode from the hook; Skuld's own launch flag when it is absent."""
        mode = self._coerce_str(payload.get("permission_mode"))
        if mode:
            return mode
        return _PERSON_ONLY_PERMISSION_MODE if self._skip_permissions else ""

    @staticmethod
    def _card_opened() -> dict[str, Any]:
        return {
            "opened_at": datetime.now(UTC).isoformat(),
            "opened_monotonic": time.monotonic(),
            "menu_state": MENU_UNKNOWN,
            "menu_checked_at": None,
        }

    def _rows_show_pending_question(self, request_id: str, rows: list[tuple[int, str]]) -> bool:
        """Whether the live menu is another pending question rather than this permission."""
        live = {label.strip().casefold() for _, label in rows}
        for other_id, pending in self._pending_tty_prompts.items():
            if other_id == request_id or pending.get("kind") != "question":
                continue
            for question in pending.get("questions") or []:
                labels = {
                    option["label"].strip().casefold()
                    for option in (question.get("options") or [])
                    if isinstance(option, dict) and isinstance(option.get("label"), str)
                }
                if labels and labels <= live:
                    return True
        return False

    async def _surface_tty_ask_user_question(
        self, tool_input: dict[str, Any], *, payload: dict[str, Any] | None = None
    ) -> None:
        """Surface the AskUserQuestion tool's TTY menu as a structured `ask_user_question`.

        `tool_input.questions` is already in the shape iOS parses (header/question/options), so this
        is a pass-through; the on-screen menu mirrors those options, which `_answer_tty_prompt`
        matches by label at answer time.
        """
        questions = tool_input.get("questions")
        if not isinstance(questions, list) or not questions:
            return
        request_id = self._next_tty_request_id()
        self._cancel_submit_confirmations()
        native = self._question_native_identity(payload or {})
        await self._retire_generic_cards()
        self._pending_tty_prompts[request_id] = {
            "kind": "question",
            "questions": questions,
            # A subagent's question waits while the main agent works: never superseded.
            "child": self._is_child_hook(payload or {}),
            "subagent_id": self._coerce_str(
                (payload or {}).get("agent_id") or (payload or {}).get("agentId")
            )
            or None,
            **native,
            **self._card_opened(),
        }
        await self._emit_ask_user_question(request_id, questions)

    def _question_native_identity(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Bind proof to this main native conversation and this exact tool call.

        The authenticated CLI hook supplies the transcript path. Its basename
        must identify the native session; inode/offset anchoring below prevents
        an old result or a replaced file from confirming a new answer.
        """
        tool_id = self._coerce_str(payload.get("tool_use_id"))
        native_id = self._coerce_str(payload.get("session_id"))
        if not tool_id or not native_id or native_id != self._claude_native_session_id:
            return {}
        try:
            native_id = str(uuid.UUID(native_id))
        except ValueError:
            return {}
        return {
            "native_tool_use_id": tool_id,
            "native_session_id": native_id,
            **self._transcript_anchor(payload, native_id),
        }

    def _transcript_anchor(self, payload: dict[str, Any], native_id: str) -> dict[str, Any]:
        """Anchor a later result read to this native transcript, from its current end.

        Only the main conversation's own ``<native_id>.jsonl`` qualifies; the inode and
        offset keep an old result or a replaced file from resolving a newer card.
        """
        path_text = self._coerce_str(payload.get("transcript_path"))
        if not path_text:
            return {}
        path = Path(path_text)
        if not path.is_absolute() or path.name != f"{native_id}.jsonl":
            return {}
        try:
            path = path.resolve(strict=True)
            stat = path.stat()
        except OSError:
            return {}
        if path.name != f"{native_id}.jsonl" or not S_ISREG(stat.st_mode):
            return {}
        return {
            "transcript_path": str(path),
            "transcript_offset": stat.st_size,
            "transcript_device": stat.st_dev,
            "transcript_inode": stat.st_ino,
        }

    def _read_native_question_result(self, pending: dict[str, Any]) -> dict[str, Any] | None:
        """Read only a bounded suffix added after this question was surfaced."""
        path_text = pending.get("transcript_path")
        if not path_text:
            return None
        try:
            # Non-blocking/no-follow open also closes the stat→open replacement
            # race: a FIFO cannot strand the proof worker before fstat rejects it.
            fd = os.open(path_text, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as stream:
                stat = os.fstat(stream.fileno())
                if (
                    not S_ISREG(stat.st_mode)
                    or stat.st_dev != pending["transcript_device"]
                    or stat.st_ino != pending["transcript_inode"]
                    or stat.st_size < pending["transcript_offset"]
                ):
                    raise ControlRecoveryError("The native question transcript changed identity")
                stream.seek(pending["transcript_offset"])
                data = stream.read(self._question_transcript_max_bytes + 1)
        except OSError:
            return None
        if len(data) > self._question_transcript_max_bytes:
            raise ControlRecoveryError("Native question proof exceeded its bounded transcript read")
        found = None
        descendants: set[str] = set()
        for line in data.splitlines():
            try:
                record = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue  # A concurrent writer may not have finished its last line.
            if not isinstance(record, dict) or record.get("isSidechain"):
                continue
            native_id = record.get("sessionId", record.get("session_id"))
            if native_id != pending["native_session_id"]:
                continue
            if found is not None:
                if record.get("parentUuid") not in descendants:
                    continue
                if record.get("type") == "system" and record.get("subtype") == "turn_duration":
                    found["turn_completed"] = True
                    return found
                if (
                    record.get("type") == "user"
                    and record.get("message")
                    == {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "[Request interrupted by user for tool use]"}
                        ],
                    }
                    and isinstance(record.get("uuid"), str)
                ):
                    # Claude Code 2.1.331 writes no turn_duration after a declined
                    # question: this interrupt record is where its turn ends (LEX-3081).
                    found["turn_completed"] = True
                    return found
                if record.get("type") not in {"user", "assistant"} and isinstance(
                    record.get("uuid"), str
                ):
                    # Bookkeeping between the result and its interrupt (2.1.331 writes a
                    # prompt-snapshot attachment there) continues the same chain. A user
                    # or assistant message is another turn's, and never does.
                    descendants.add(record["uuid"])
                continue
            if record.get("type") != "user":
                continue
            message = record.get("message")
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if (
                    not isinstance(block, dict)
                    or block.get("type") != "tool_result"
                    or block.get("tool_use_id") != pending["native_tool_use_id"]
                ):
                    continue
                result = record.get("toolUseResult")
                found = {
                    "is_error": bool(block.get("is_error")),
                    "answers": result.get("answers") if isinstance(result, dict) else None,
                    "rejected": bool(block.get("is_error"))
                    and (
                        result == _CLI_REJECTION_RESULT
                        or self._is_cli_rejection(block.get("content"))
                    ),
                    "block": block,
                    "uuid": record.get("uuid"),
                }
                if isinstance(record.get("uuid"), str):
                    descendants.add(record["uuid"])
                break
        return found

    async def _native_question_result(self, pending: dict[str, Any]) -> dict[str, Any] | None:
        result = pending.get("native_result")
        if result is None:
            result = await asyncio.to_thread(self._read_native_question_result, pending)
        if result is None:
            return None
        pending["native_result"] = result
        tool_id = pending["native_tool_use_id"]
        frame = result.get("frame")
        if frame is None:
            frame = {
                "type": "user",
                "message": {"content": [self._mark_declined_result(pending, result)]},
                "metadata": {
                    "source": "claude_native_transcript",
                    "claude_session_id": pending["native_session_id"],
                    "claude_message_id": result.get("uuid"),
                    "transcript_path": pending.get("transcript_path"),
                },
            }
        await self._emit_question_result_once(tool_id, frame)
        return result

    async def _emit_question_result_once(self, tool_id: str, frame: dict[str, Any]) -> None:
        async with self._question_result_emit_lock:
            if tool_id in self._question_result_ids:
                return
            await self._emit(frame)
            # A failed persistence callback must leave emission retryable. The
            # native action is already consumed; this never replays TTY keys.
            self._question_result_ids.append(tool_id)

    async def _emit_ask_user_question(self, request_id: str, questions: list) -> None:
        # `event_type` makes the broker flip to awaiting_input (its event_type=="ask_user_question"
        # branch); `type` is what the iOS client switches on (its frame arm). Carry both.
        await self._emit(
            {
                "type": "ask_user_question",
                "event_type": "ask_user_question",
                "request_id": request_id,
                "tool_use_id": self._pending_tty_prompts[request_id].get("native_tool_use_id")
                or request_id,
                "questions": questions,
                "metadata": {
                    "source": "tmux_tty_bridge",
                    "control_kind": self._pending_tty_prompts[request_id]["kind"],
                    # Claude submits a partial answer, as its own menu does (LEX-2016).
                    "requires_all_answers": False,
                    **self._card_wire_metadata(self._pending_tty_prompts[request_id]),
                    **(
                        {"generic": True, "dismiss_key": "Escape"}
                        if self._pending_tty_prompts[request_id].get("generic")
                        else {}
                    ),
                    **(
                        {"answerable": False, "recovery_required": True}
                        if self._tty_prompt_unanswerable(self._pending_tty_prompts[request_id])
                        else {}
                    ),
                },
            }
        )

    def _card_wire_metadata(self, pending: dict[str, Any]) -> dict[str, Any]:
        """Card age and urgency fields every card frame carries (LEX-1936)."""
        meta: dict[str, Any] = {}
        if pending.get("opened_at"):
            meta["opened_at"] = pending["opened_at"]
        if pending.get("person_only"):
            meta["person_only"] = True
            meta["auto_deny_after_seconds"] = self._person_only_prompt_timeout_s
        return meta

    @staticmethod
    def _tty_prompt_unanswerable(pending: dict[str, Any]) -> bool:
        """A card no client can answer: uncertain delivery, or a question without the
        native identity its answer proof needs (answer it in the terminal instead)."""
        if pending.get("answer_uncertain") or pending.get("closing_for_message"):
            return True
        return (
            pending.get("kind") == "question"
            and not pending.get("generic")
            and not (pending.get("native_tool_use_id") and pending.get("native_session_id"))
        )

    @staticmethod
    def _permission_detail(tool_name: str, tool_input: object) -> str:
        """A short human prompt for a gate, e.g. 'Run `npm test`?' / 'Allow Edit on src/app.py?'."""
        if not isinstance(tool_input, dict):
            return f"Allow {tool_name}?"
        if tool_name == "Bash":
            cmd = str(tool_input.get("command") or "").strip()
            return f"Run `{cmd}`?" if cmd else "Run this command?"
        for key in ("file_path", "path", "url", "pattern"):
            val = str(tool_input.get(key) or "").strip()
            if val:
                return f"Allow {tool_name} on {val}?"
        return f"Allow {tool_name}?"

    async def _answer_tty_prompt(
        self,
        request_id: str | None,
        answers: object,
        *,
        pane_id: str | None = None,
        skipped: object = None,
    ) -> None:
        async with self._answer_lock:
            async with self._send_lock:
                await self._answer_tty_prompt_locked(
                    request_id, answers, pane_id=pane_id, skipped=skipped
                )

    async def _answer_tty_prompt_locked(
        self,
        request_id: str | None,
        answers: object,
        *,
        pane_id: str | None = None,
        skipped: object = None,
    ) -> None:
        """Drive the native control once; acknowledge questions only after native proof."""
        pending = self._pending_tty_prompts.get(request_id) if request_id else None
        if pending is None:
            raise ValueError("Unknown or already answered Claude question")
        if pending.get("closing_for_message"):
            raise ControlRecoveryError(
                "A message is closing this Claude question; it can no longer be answered"
            )
        if pending.get("answer_uncertain"):
            if pending.get("kind") != "question":
                raise ControlRecoveryError(
                    "The previous answer may have reached Claude. Inspect the native session "
                    "before answering again."
                )
            # Never a permanent lock (LEX-3081): read Claude's record and screen again.
            outcome = await self._recover_uncertain_question(
                request_id, pending, trigger="answer", pane_id=pane_id
            )
            if outcome == _RECOVERY_SETTLED:
                raise ValueError(
                    "The native Claude question had already completed; this answer was not sent"
                )
            if outcome == _RECOVERY_REPLACED:
                raise ValueError(
                    "Claude's terminal now shows a different menu; this card was closed and "
                    "the menu on screen gets its own card. No keys were sent"
                )
            if outcome != _RECOVERY_LIVE:
                raise ControlRecoveryError(
                    "Claude's menu for this question is not on screen, so it cannot be "
                    "answered from here yet; dismiss the card, or answer in the terminal"
                )

        kind = pending.get("kind")
        if kind == "permission":
            chosen = self._first_answer_text(answers)
            low = _menu_label_key(chosen)
            live = {_menu_label_key(label) for label in pending.get("live_labels") or ()}
            generic = low in _GENERIC_PERMISSION_ANSWERS
            if not generic and low not in live:
                raise ValueError("The requested answer is not a declared Claude permission option")
            # Claimed for the rest of this branch (see the question-path comment below):
            # `_capture_menu_rows_wait` is a bounded poll with real `await`s, and a
            # concurrent turn-end signal must not clear this entry while we're waiting
            # on it — `_clear_pending_tty_prompts` skips any entry with `answer_in_flight`.
            pending["answer_in_flight"] = True
            pending.pop("superseded_by", None)
            try:
                rows = await self._capture_menu_rows_wait(pane_id=pane_id)
                if self._pending_tty_prompts.get(request_id) is not pending:
                    raise ValueError(
                        "The native Claude permission prompt ended while its menu was rendering"
                    )
                if self._rows_show_pending_question(request_id, rows):
                    raise ValueError(
                        "The live Claude menu is a pending question, not this permission; "
                        "no keys were sent. Answer the question instead"
                    )
                choices = self._permission_menu_choices(rows)
                row = next(((d, label) for d, label in rows if _menu_label_key(label) == low), None)
                if row is not None:
                    digit, decision = row
                elif generic and choices is not None:
                    digit, decision = choices.get(low), chosen
                elif generic:
                    digit, decision = self._custom_confirmation_digit(low, rows), chosen
                else:
                    digit = None
                if digit is None:
                    await self._offer_live_permission_rows(request_id, pending, rows)
                    raise ValueError(self._permission_mismatch_message(chosen, rows))
                pending["answer_uncertain"] = True
                # Claude's standard menu declines with Escape; a custom menu uses its own row.
                escape = choices is not None and choices.get("deny") == digit
                await self._send_key("Escape" if escape else str(digit), pane_id=pane_id)
                await self._resolve_tty_answer(
                    request_id, "deny" if escape or low == "deny" else decision
                )
            finally:
                pending.pop("answer_in_flight", None)
            return

        if pending.get("generic"):
            await self._answer_generic_menu(
                request_id, pending, answers, skipped=skipped, pane_id=pane_id
            )
            return

        plans = self._question_answer_plans(pending.get("questions"), answers, skipped)
        answered = [plan for plan in plans if not plan["skip"]]
        if not pending.get("native_tool_use_id") or not pending.get("native_session_id"):
            raise ControlRecoveryError("This question has no verifiable native tool identity")
        # Claimed for the REST of this call, not just while driving keys: the render wait
        # below (`_wait_question_screen`) already spans real `await`s where a concurrent
        # turn-end signal (Stop hook, synthetic-turn watchdog) can land. `_clear_pending_
        # tty_prompts` skips any entry with `answer_in_flight` set, so setting it only
        # once we start pressing keys left this validation window unprotected — a pending
        # question could be silently dropped while we were still confirming its menu was
        # live, which is the actual bug: the client's answer would be refused for a
        # question that vanished attribution-free instead of failing loudly and visibly.
        pending["answer_in_flight"] = True
        pending.pop("superseded_by", None)
        try:
            result = await self._native_question_result(pending)
            if result is not None:
                await self._reject_native_question(request_id, result, pane_id=pane_id)
                raise ValueError("The native Claude question already completed before this answer")
            # A menu left on a later page or its review (a partly driven answer, or a
            # person moving through it in the terminal) goes back to the first page.
            # ← only moves between pages, so no answer is sent by it.
            await self._rewind_question_menu(plans, pane_id=pane_id)
            # Validate the first page before claiming an attempt. Later transitions
            # can already have consumed an answer, so any failure then is uncertain.
            try:
                await self._wait_question_screen(
                    lambda screen: self._question_page_matches(screen, plans[0]), pane_id=pane_id
                )
            except ValueError as exc:
                result = await self._native_question_result(pending)
                if result is not None:
                    # The native question already resolved some other way (e.g. answered
                    # directly in the terminal) — this answer is stale, not retryable.
                    await self._reject_native_question(request_id, result, pane_id=pane_id)
                    raise
                # No keys were sent yet and the native question is still open: this
                # mismatch is purely a *read* failure (our parser didn't recognize the
                # live screen), so nothing about the pending question's state has
                # changed. Per this module's recovery philosophy, `pending` is only
                # ever escalated to `ControlRecoveryError` (answer_uncertain) once we
                # start pressing keys — before that, the safe and correct choice is to
                # leave the question pending and tell the caller plainly that the exact
                # same answer can be retried, rather than raising an opaque internal
                # message or silently dropping the question.
                raise ValueError(
                    "The live Claude menu does not match the pending question state; "
                    "no keys were sent, so the question is still pending and this "
                    "same answer can be retried"
                ) from exc
            if self._pending_tty_prompts.get(request_id) is not pending:
                raise ValueError("The native Claude question ended while its menu was rendering")
            result = await self._native_question_result(pending)
            if result is not None:
                await self._reject_native_question(request_id, result, pane_id=pane_id)
                raise ValueError("The native Claude question already completed before this answer")
            pending["answer_uncertain"] = True
            pending["answer_plans"] = answered
            decision = (
                plans[0]["values"][0]
                if len(plans) == 1 and not plans[0]["multi"] and not plans[0]["skip"]
                else "answered"
            )
            try:
                for plan in plans:
                    if plan["skip"]:
                        await self._skip_question_page(plan, pane_id=pane_id)
                        continue
                    await self._drive_question_page(plan, pane_id=pane_id)
                if len(plans) > 1 or any(plan["multi"] for plan in plans):
                    partial = len(answered) < len(plans)
                    review = await self._wait_question_screen(
                        lambda screen: self._question_review_matches(
                            screen, answered, partial=partial
                        ),
                        pane_id=pane_id,
                    )
                    digit = self._match_menu_digit("Submit answers", self._menu_rows(review))
                    await self._send_key(str(digit), pane_id=pane_id)
                result = await self._wait_native_question_result(pending)
                if not self._result_matches_plans(result, answered):
                    await self._reject_native_question(request_id, result, pane_id=pane_id)
                    raise ValueError("Claude did not consume the requested question answers")
                await self._resolve_tty_answer(request_id, decision)
            except Exception as exc:
                resolution = pending.get("resolution_pending")
                if request_id in self._pending_tty_prompts and isinstance(resolution, dict):
                    # Claude has the result; only its receipt failed. Send it again now
                    # (it raises again, keeping the card, if it still cannot be sent).
                    await self._recover_uncertain_question(
                        request_id, pending, trigger="answer", pane_id=pane_id
                    )
                    if resolution["accepted"]:
                        return
                    raise ValueError(
                        "Claude did not consume the requested question answers"
                    ) from exc
                if request_id in self._pending_tty_prompts:
                    result = await self._native_question_result(pending)
                    if result is not None and not pending.get("resolution_pending"):
                        if self._result_matches_plans(result, answered):
                            # The answer landed although a step after it failed.
                            await self._resolve_tty_answer(request_id, decision)
                            return
                        await self._reject_native_question(request_id, result, pane_id=pane_id)
                        raise ValueError(
                            "Claude question completed outside the expected answer state"
                        ) from exc
                    # Re-read at once (LEX-3081): a menu still on screen with no result
                    # means nothing reached Claude, so the card is answerable again.
                    pending.pop("answer_in_flight", None)
                    outcome = await self._recover_uncertain_question(
                        request_id, pending, trigger="answer", pane_id=pane_id
                    )
                    if outcome == _RECOVERY_LIVE:
                        raise ValueError(
                            "The answer could not be completed in Claude's menu and nothing "
                            "was submitted; the question is open again, so answer it again "
                            "or dismiss it"
                        ) from exc
                    if outcome == _RECOVERY_SETTLED:
                        raise ValueError(
                            "Claude question completed outside the expected answer state"
                        ) from exc
                    await self._emit_ask_user_question(request_id, pending["questions"])
                    raise ControlRecoveryError(
                        "Claude answer consumption is uncertain; inspect the native question "
                        "before retrying"
                    ) from exc
                raise
        finally:
            pending.pop("answer_in_flight", None)

    @classmethod
    def _result_matches_plans(cls, result: dict[str, Any], answered: list[dict[str, Any]]) -> bool:
        actual = result.get("answers")
        return (
            not result["is_error"]
            and isinstance(actual, dict)
            and set(actual) == {plan["text"] for plan in answered}
            and all(cls._question_answer_matches(actual[plan["text"]], plan) for plan in answered)
        )

    @classmethod
    def _question_menu_page(cls, screen: str, questions: object) -> int | None:
        """Which page of this question's menu is on screen: its index, ``len`` for the
        review page, or None when the screen is not this question's menu."""
        if not isinstance(questions, list) or not screen:
            return None
        review = cls._review_entries(screen)
        if review is not None:
            texts = {
                " ".join(q["question"].split())
                for q in questions
                if isinstance(q, dict) and isinstance(q.get("question"), str)
            }
            ours = all(question in texts for question, _ in review[1])
            return len(questions) if ours else None
        for index, question in enumerate(questions):
            if not isinstance(question, dict) or not isinstance(question.get("question"), str):
                return None
            if cls._question_page_matches(screen, cls._question_page_plan(question)):
                return index
        return None

    async def _rewind_question_menu(
        self, plans: list[dict[str, Any]], *, pane_id: str | None
    ) -> None:
        """Bring this question's menu back to its first page, one observed page at a time.

        A page's custom-answer editor takes ← as a cursor move, so the focus leaves it
        first (↑). Only the menu's own pages are touched; any other screen is left
        alone for the first-page check to refuse.
        """
        questions = [plan["question"] for plan in plans]
        for _ in range(len(plans) + 1):
            screen = await self._capture_question_screen(pane_id=pane_id)
            page = self._question_menu_page(screen, questions)
            if not page:
                return
            if page < len(plans):
                custom = len(plans[page]["labels"]) + 1
                focus = self._focused_line(screen)
                row = _MENU_ROW_RE.match(focus or "")
                if row is not None and int(row.group(1)) == custom:
                    await self._send_key("Up", pane_id=pane_id)
                    await self._wait_question_screen(
                        lambda s, before=focus: before not in s.splitlines(), pane_id=pane_id
                    )
            await self._send_key("Left", pane_id=pane_id)
            await self._wait_question_screen(
                lambda s, before=page: self._question_menu_page(s, questions) == before - 1,
                pane_id=pane_id,
            )
        raise ValueError("Claude's question menu did not return to its first page")

    async def _recover_uncertain_question(
        self,
        request_id: str,
        pending: dict[str, Any],
        *,
        trigger: str,
        pane_id: str | None = None,
    ) -> str:
        """Settle or reopen a card whose answer was left uncertain (LEX-3081).

        Callers hold the input locks. A resolution that could not be sent is sent again.
        Claude's record of the tool's result settles the card (answered, or declined).
        Without one, the screen decides: this question's menu on screen makes the card
        answerable again (the next answer starts from the page Claude shows); the empty
        composer hands the card to the ordinary absent checks. Anything else keeps the
        card as it is, and an operator can still dismiss it.
        """
        resolution = pending.get("resolution_pending")
        if isinstance(resolution, dict):
            await self._resolve_tty_answer(
                request_id,
                resolution["decision"],
                accepted=resolution["accepted"],
                dismissal=resolution["dismissal"],
            )
            self._native_control_counts["uncertain.settled"] += 1
            return _RECOVERY_SETTLED
        if pending.get("generic"):
            return await self._recover_uncertain_generic(
                request_id, pending, trigger=trigger, pane_id=pane_id
            )
        proof = bool(pending.get("native_tool_use_id") and pending.get("native_session_id"))
        # A key whose send failed may still land: Claude gets the render window to
        # record a result before a menu still on screen counts as unanswered.
        deadline = time.monotonic() + (max(self._menu_render_wait_s, 0.0) if proof else 0.0)
        while True:
            result = await self._native_question_result(pending) if proof else None
            if result is not None:
                if self._result_matches_plans(result, pending.get("answer_plans") or []):
                    await self._resolve_tty_answer(request_id, "answered")
                else:
                    await self._reject_native_question(request_id, result, pane_id=pane_id)
                self._native_control_counts["uncertain.settled"] += 1
                return _RECOVERY_SETTLED
            screen = await self._capture_question_screen(pane_id=pane_id)
            if self._question_menu_page(screen, pending.get("questions")) is None:
                break
            if time.monotonic() >= deadline:
                return await self._reopen_uncertain(request_id, pending, _RECOVERY_LIVE)
            await asyncio.sleep(self._menu_poll_step_s)
        text = await self._capture_pane_text(self._target_pane(pane_id))
        if self._native_menu_state(text) == MENU_GONE:
            return await self._reopen_uncertain(request_id, pending, _RECOVERY_GONE)
        return _RECOVERY_UNKNOWN

    async def _recover_uncertain_generic(
        self, request_id: str, pending: dict[str, Any], *, trigger: str, pane_id: str | None
    ) -> str:
        """The screen decides an uncertain card built from the screen: its own menu
        reopens it, the empty composer hands it to the absent checks, and another menu
        that two captures agree on replaces it (the stale card closes, and the next
        check opens the menu on screen its own card), so answers and messages are not
        refused for good."""
        text = await self._capture_pane_text(self._target_pane(pane_id))
        menu = self._generic_menu(text)
        if menu is not None and self._same_menu(menu["signature"], pending.get("menu_signature")):
            return await self._reopen_uncertain(request_id, pending, _RECOVERY_LIVE)
        if self._native_menu_state(text) == MENU_GONE:
            return await self._reopen_uncertain(request_id, pending, _RECOVERY_GONE)
        if menu is None:
            return _RECOVERY_UNKNOWN
        await asyncio.sleep(self._menu_poll_step_s)
        if self._pending_tty_prompts.get(request_id) is not pending:
            return _RECOVERY_UNKNOWN  # A hook closed the card meanwhile (LEX-3081 r2).
        again = self._generic_menu(await self._capture_pane_text(self._target_pane(pane_id)))
        if again is None or not self._same_menu(again["signature"], menu["signature"]):
            return _RECOVERY_UNKNOWN
        self._native_control_counts[f"uncertain.{_RECOVERY_REPLACED}"] += 1
        await self._dismiss_tty_prompt(
            request_id,
            DISMISS_MENU_NOT_SHOWN,
            trigger=trigger,
            detail="its answer was uncertain and a different menu replaced it",
        )
        # The menu on screen gets its card from the next check, which waits for a hook
        # card that may still be opening; two captures have already agreed on it.
        self._untracked_menu = again["signature"]
        return _RECOVERY_REPLACED

    async def _reopen_uncertain(
        self, request_id: str, pending: dict[str, Any], outcome: str
    ) -> str:
        pending.pop("answer_uncertain", None)
        if outcome == _RECOVERY_LIVE:
            # The menu is still waiting, so nothing was submitted: a new answer brings
            # its own plans. A gone menu keeps them, so Claude's record arriving later
            # still settles the card as this answer (LEX-3081 review).
            pending.pop("answer_plans", None)
        self._native_control_counts[f"uncertain.{outcome}"] += 1
        logger.warning(
            "Native control %s: its uncertain answer did not reach Claude (menu %s); the "
            "card is open again",
            request_id,
            outcome,
        )
        if outcome == _RECOVERY_LIVE:
            pending["menu_state"] = MENU_LIVE
            await self._emit_ask_user_question(request_id, pending["questions"])
        else:
            await self._emit_native_control_state(request_id, pending)
        return outcome

    @staticmethod
    def _is_cli_rejection(content: object) -> bool:
        """Whether a tool result's content is Claude's own "declined" text."""
        if isinstance(content, list):
            content = "".join(
                block.get("text", "")
                for block in content
                if isinstance(block, dict) and block.get("type", "text") == "text"
            )
        return isinstance(content, str) and content.lstrip().startswith(_CLI_REJECTION_PREFIX)

    def _question_dismiss_reason(self, pending: dict[str, Any]) -> str:
        """Why a declined question closed: Skuld's own close, else the person in the terminal."""
        if pending.get("closing_for_message"):
            return pending.get("closing_reason") or DISMISS_CLOSED_FOR_MESSAGE
        return DISMISS_RESOLVED_IN_TERMINAL

    def _mark_declined_result(
        self,
        pending: dict[str, Any],
        result: dict[str, Any],
        block: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """The question's tool_result block, marked as a dismissal when Claude declined it.

        A question declined in the terminal (Esc) has a real result: Claude's rejection
        text. History keeps it and carries ``metadata.dismissed`` and
        ``dismiss_reason`` on it, so clients read it as a dismissal (LEX-3081).
        """
        block = dict(block if block is not None else result["block"])
        if pending.get("kind") != "question" or not result.get("rejected"):
            return block
        metadata = block.get("metadata") if isinstance(block.get("metadata"), dict) else {}
        block["metadata"] = {
            **metadata,
            "dismissed": True,
            "dismiss_reason": self._question_dismiss_reason(pending),
        }
        return block

    def _terminal_dismissal(
        self, pending: dict[str, Any] | None, result: dict[str, Any], *, trigger: str
    ) -> dict[str, Any] | None:
        """The resolution's dismissal fields when Claude declined the question, else None."""
        if pending is None or pending.get("kind") != "question" or not result.get("rejected"):
            return None
        reason = self._question_dismiss_reason(pending)
        detail = (
            pending.get("closing_detail") or _DISMISS_DETAILS[reason]
            if reason != DISMISS_RESOLVED_IN_TERMINAL
            else _DECLINED_IN_TERMINAL
        )
        return self._dismissal_fields(pending, reason, detail, trigger=trigger)

    async def _resolve_tty_answer(
        self,
        request_id: str | None,
        decision: str,
        *,
        accepted: bool = True,
        dismissal: dict[str, Any] | None = None,
    ) -> None:
        pending = self._pending_tty_prompts.get(request_id)
        if pending is not None:
            pending["answer_uncertain"] = True
            pending["resolution_pending"] = {
                "decision": decision,
                "accepted": accepted,
                "dismissal": dismissal,
            }
        try:
            await self._emit_ask_user_resolved(
                request_id, decision, accepted=accepted, dismissal=dismissal
            )
        except Exception as exc:
            if pending is not None:
                await self._emit_ask_user_question(request_id, pending["questions"])
            raise ControlRecoveryError(
                "The native control completed but its acknowledgment could not be persisted"
            ) from exc
        self._pending_tty_prompts.pop(request_id, None)

    async def _reject_native_question(
        self, request_id: str | None, result: dict[str, Any], *, pane_id: str | None
    ) -> None:
        pending = self._pending_tty_prompts.get(request_id)
        await self._resolve_tty_answer(
            request_id,
            "native_answer_rejected",
            accepted=False,
            dismissal=self._terminal_dismissal(pending, result, trigger="answer"),
        )
        if not result["is_error"] or not self._turn_active:
            return
        # Cancellation skips PostToolUse/Stop in native Claude. Only an exact
        # failed tool result followed by its own descendant native turn_duration
        # record closes this turn. An idle-looking composer is not completion.
        deadline = time.monotonic() + max(self._question_result_wait_s, 0.0)
        while pending and pending.get("transcript_path") and not result.get("turn_completed"):
            refreshed = await asyncio.to_thread(self._read_native_question_result, pending)
            if refreshed is not None:
                result = refreshed
            if result.get("turn_completed") or time.monotonic() >= deadline:
                break
            await asyncio.sleep(self._menu_poll_step_s)
        if result.get("turn_completed"):
            await self._finish_hook_turn(
                content="", reason="native_question_rejected", is_error=True
            )

    @staticmethod
    def _question_answer_plans(
        questions: object, answers: object, skipped: object = None
    ) -> list[dict[str, Any]]:
        """Validate every question/answer association before the first terminal write.

        One plan per question page, in order. A question left unanswered is a ``skip``
        plan: Claude's own menu lets a person move past it and submit the rest
        (LEX-2016), and its result then names only the answered questions. A partial
        answer must name each question it answers; ``skipped``, when the client sends
        it, must list exactly the questions left out.
        """
        if (
            not isinstance(questions, list)
            or not questions
            or not all(isinstance(q, dict) for q in questions)
        ):
            raise ValueError("Claude question descriptors are invalid")
        if isinstance(answers, str) and len(questions) == 1:
            answers = [{"answer": answers}]
        if (
            not isinstance(answers, list)
            or not answers
            or len(answers) > len(questions)
            or not all(isinstance(a, dict) for a in answers)
        ):
            raise ValueError(
                "Claude needs an answer for at least one question and at most one per "
                "question; to answer none, send a message instead"
            )
        partial = len(answers) < len(questions)
        if partial and not all(a.get("question_id") or a.get("question") for a in answers):
            raise ValueError("A partial answer must name each question it answers")
        texts = [q.get("question") for q in questions]
        if any(not isinstance(t, str) or not t.strip() for t in texts) or len(set(texts)) != len(
            texts
        ):
            raise ValueError("Claude question identities are ambiguous")
        unused = list(answers)
        plans = []
        for index, question in enumerate(questions):
            text = question["question"]
            named = [
                a
                for a in unused
                if (question.get("id") and a.get("question_id") == question["id"])
                or a.get("question") == text
            ]
            if len(named) > 1:
                raise ValueError("Duplicate answers for a Claude question")
            if not named and partial:
                plans.append(TmuxInteractiveTransport._question_page_plan(question))
                continue
            answer = named[0] if named else answers[index]
            if answer not in unused or (
                not named and (answer.get("question_id") or answer.get("question"))
            ):
                raise ValueError("The answer does not identify the pending Claude question")
            unused.remove(answer)
            raw = answer.get("answer")
            values = raw if isinstance(raw, list) else [raw]
            if not values or any(not isinstance(v, str) or not v.strip() for v in values):
                raise ValueError("Claude question requires explicit non-empty answers")
            multi = bool(question.get("multiSelect"))
            if len(values) > 1 and not multi:
                raise ValueError("A single-select Claude question accepts only one option")
            options = question.get("options", [])
            if not isinstance(options, list):
                raise ValueError("Claude question options must be a list")
            labels = [
                o["label"]
                for o in options
                if isinstance(o, dict) and isinstance(o.get("label"), str)
            ]
            canonical = {label.strip().casefold(): label for label in labels}
            if len(canonical) != len(labels):
                raise ValueError("Claude option labels are ambiguous")
            free_text = answer.get("free_text")
            if free_text not in (None, "") and (
                not isinstance(free_text, str) or free_text not in values
            ):
                raise ValueError("Claude custom text disagrees with its answer")
            mapped = []
            custom = None
            for value in values:
                label = canonical.get(value.strip().casefold())
                if label is not None and free_text != value:
                    mapped.append(label)
                elif (not labels or free_text == value) and (
                    multi or not answer.get("option_indexes")
                ):
                    if custom is not None or any(ord(c) < 32 or ord(c) == 127 for c in value):
                        raise ValueError("Claude custom answer requires a single literal text row")
                    custom = value
                    mapped.append(value)
                else:
                    raise ValueError(
                        "The requested answer is not a declared Claude question option"
                    )
            if custom is not None and any(
                isinstance(option, dict) and option.get("preview") for option in options
            ):
                raise ValueError(
                    "This Claude question shows previews, and Claude offers no typed answer "
                    "beside them; choose one of its options"
                )
            if len(set(mapped)) != len(mapped):
                raise ValueError("Duplicate Claude option selections")
            if multi and custom in labels:
                raise ValueError(
                    "Claude checkbox custom text duplicates a declared label; "
                    "the native answer cannot distinguish these choices"
                )
            indexes = answer.get("option_indexes")
            if indexes is not None and not isinstance(indexes, list):
                raise ValueError("Claude option indexes must be a list")
            if indexes:
                if (
                    not isinstance(indexes, list)
                    or any(type(i) is not int or i < 0 or i >= len(labels) for i in indexes)
                    or len(set(indexes)) != len(indexes)
                    or {labels[i] for i in indexes}
                    != set(mapped) - ({custom} if custom is not None else set())
                ):
                    raise ValueError("Claude option indexes disagree with the selected labels")
            plans.append(
                {
                    "question": question,
                    "text": text,
                    "labels": labels,
                    "values": mapped,
                    "custom": custom,
                    "multi": multi,
                    "skip": False,
                }
            )
        if unused:
            raise ValueError("The answer does not identify the pending Claude question")
        left_out = [plan["text"] for plan in plans if plan["skip"]]
        if skipped is not None and (
            not isinstance(skipped, list)
            or not all(isinstance(t, str) for t in skipped)
            or sorted(skipped) != sorted(left_out)
        ):
            raise ValueError("The skipped questions disagree with the answers sent")
        return plans

    @staticmethod
    def _question_page_plan(question: dict[str, Any]) -> dict[str, Any]:
        """The page of a question left unanswered: identity enough to recognise it."""
        options = question.get("options", [])
        if not isinstance(options, list):
            raise ValueError("Claude question options must be a list")
        return {
            "question": question,
            "text": question["question"],
            "labels": [
                o["label"]
                for o in options
                if isinstance(o, dict) and isinstance(o.get("label"), str)
            ],
            "values": [],
            "custom": None,
            "multi": bool(question.get("multiSelect")),
            "skip": True,
        }

    @staticmethod
    def _question_answer_matches(actual: object, plan: dict[str, Any]) -> bool:
        values = plan["values"]
        if not plan["multi"]:
            return actual == values[0]
        if isinstance(actual, str):
            # Claude writes a checkbox page's typed answer in double quotes, both on
            # its review page and in the answer it records; a single-select one bare.
            custom = plan.get("custom")
            shown = [f'"{value}"' if value == custom else value for value in values]
            if actual == ", ".join(shown):
                return True
            actual = TmuxInteractiveTransport._split_multi_answer(actual)
        return (
            isinstance(actual, list)
            and len(actual) == len(values)
            and all(isinstance(v, str) for v in actual)
            and set(actual) == set(values)
        )

    @staticmethod
    def _split_multi_answer(actual: str) -> list[str] | None:
        """A checkbox answer's values, as Claude joins them: ``Bell, "A \\"loud\\" horn"``.

        Claude Code 2.1.331 joins the values with ", " and writes a value holding a
        comma or a quote as a JSON string. Returns None for text that is not in that
        form, which matches no answer.
        """
        items: list[str] = []
        decoder = json.JSONDecoder()
        index = 0
        while True:
            if actual.startswith('"', index):
                try:
                    value, index = decoder.raw_decode(actual, index)
                except ValueError:
                    return None
                items.append(value)
            else:
                end = actual.find(", ", index)
                end = len(actual) if end < 0 else end
                items.append(actual[index:end])
                index = end
            if index == len(actual):
                return items
            if not actual.startswith(", ", index):
                return None
            index += 2

    @staticmethod
    def _menu_rows(screen: str) -> list[tuple[int, str]]:
        return [(digit, text) for _, digit, text in _menu_row_lines(screen.splitlines())]

    @staticmethod
    def _answered_label(label: str) -> str:
        """A question row's label without the "✔" Claude appends to the page's answer.

        Claude Code 2.1.331 marks the chosen row of an answered page ("2. Large ✔"),
        which a page revisited with ← (or a partly driven menu) shows.
        """
        return _ANSWERED_MARK_RE.sub("", label)

    @classmethod
    def _question_rows(cls, screen: str) -> list[tuple[int, str]]:
        return [(digit, cls._answered_label(label)) for digit, label in cls._menu_rows(screen)]

    @staticmethod
    def _same_text(shown: str, typed: str) -> bool:
        """Whether a custom row (`_question_row_text`, one line per wrapped line) shows
        exactly ``typed``.

        Claude wraps a long row at a space, which it drops, or inside a word, so each
        line break stands for the whitespace there or for nothing. Everything else must
        match character for character: "ab c" is not "a bc".
        """
        text = typed.strip()
        position = 0
        for index, line in enumerate(shown.split("\n")):
            part = line.strip()
            if index:
                while position < len(text) and text[position].isspace():
                    position += 1
            if not text.startswith(part, position):
                return False
            position += len(part)
        return position == len(text)

    @classmethod
    def _question_row_text(cls, screen: str, digit: int) -> str | None:
        """The whole text of a question's custom-answer row, one line per wrapped line.

        Claude Code 2.1.331 wraps a long typed answer onto indented lines under its
        row. That row has no description, so every following line up to the next row,
        the Submit (or Next) row, a rule or a blank line is its text. The checkbox and the
        answered mark are removed. Lines are joined with a newline, so `_same_text` can
        tell a wrap from a space typed in the text.
        """
        lines = screen.splitlines()
        # The live menu's rows; typed text that wraps to a line reading "3. …" is none.
        rows = {row: (index, text) for index, row, text in _menu_row_lines(lines)}
        if digit not in rows:
            return None
        start, first = rows[digit]
        row_lines = {index for index, _ in rows.values()}
        parts = [cls._answered_label(first)]
        for index, line in enumerate(lines[start + 1 :], start=start + 1):
            stripped = line.strip()
            if (
                not stripped
                or index in row_lines
                or stripped in {"Submit", "Next"}
                or stripped.startswith(("─", "❯"))
            ):
                break
            # The answered mark sits at the end of the row's first line when it wraps.
            parts.append(cls._answered_label(stripped))
        return re.sub(r"^\[[ ✔xX]\]\s+", "", "\n".join(parts))

    @staticmethod
    def _focused_line(screen: str) -> str | None:
        return next((line for line in screen.splitlines() if line.lstrip().startswith("❯")), None)

    @classmethod
    def _custom_row_digit(cls, screen: str, plan: dict[str, Any]) -> int | None:
        """The digit of the page's custom-answer row: the row right after its options.

        Its label is "Type something." until text is typed; then it is that text.
        """
        if cls._page_options(screen, plan) is None:
            return None
        digit = len(plan["labels"]) + 1
        return digit if digit in dict(cls._menu_rows(screen)) else None

    @staticmethod
    def _checkbox_checked(screen: str, digit: int) -> bool | None:
        label = dict(TmuxInteractiveTransport._menu_rows(screen)).get(digit)
        match = re.match(r"^\[([ ✔xX])\]", label or "")
        return match.group(1) != " " if match else None

    async def _capture_question_screen(self, *, pane_id: str | None = None) -> str:
        capture = await self._run_tmux("capture-pane", "-t", self._target_pane(pane_id), "-p")
        return self._question_screen_of(capture.stdout)

    @staticmethod
    def _question_screen_of(text: str) -> str:
        """A captured pane cut to its question menu: from the last tab line down, without
        a side panel Claude draws beside it."""
        lines = _without_side_panel(_ANSI_RE.sub("", text)).splitlines()
        starts = [i for i, line in enumerate(lines) if "☐" in line or "☒" in line]
        return "\n".join(lines[starts[-1] :]) if starts else ""

    async def _wait_question_screen(
        self, predicate: Callable[[str], bool], *, pane_id: str | None = None
    ) -> str:
        deadline = time.monotonic() + max(self._menu_render_wait_s, 0.0)
        while True:
            screen = await self._capture_question_screen(pane_id=pane_id)
            if predicate(screen):
                return screen
            if time.monotonic() >= deadline:
                # The refusal reaches only the answering client; the screen it was
                # judged on is the one thing that explains it, so it goes to the log.
                logger.error(
                    "Claude question menu did not match within %.1fs; screen read:\n%s",
                    self._menu_render_wait_s,
                    screen or "(no question header on screen)",
                )
                raise ValueError("The live Claude menu does not match the pending question state")
            await asyncio.sleep(self._menu_poll_step_s)

    @staticmethod
    def _page_options(
        screen: str, plan: dict[str, Any]
    ) -> dict[str, tuple[int, bool | None]] | None:
        """The page's declared options by label, as (digit, ticked), or None when
        the screen is not this question's page.

        Claude numbers a question's options in the order they were declared, so
        option i is row i + 1; the position is what the digit key presses. The
        row's text only has to begin with its label's words: beside a preview,
        a label wraps in a narrow column ("Mill drive bay" / "(Recommended)").
        ``ticked`` is None on a single-select page.
        """
        own = "\n".join(_own_text(line) for line in screen.splitlines())
        rows = dict(TmuxInteractiveTransport._question_rows(own))
        found: dict[str, tuple[int, bool | None]] = {}
        for index, label in enumerate(plan["labels"]):
            text = rows.get(index + 1)
            if text is None:
                return None
            box = re.match(r"^\[([ ✔xX])\]\s+(.*)$", text)
            if plan["multi"] != (box is not None):
                return None
            shown = (box.group(2) if box else text).split()
            if not shown or label.split()[: len(shown)] != shown:
                return None
            found[label] = (index + 1, box.group(1) != " " if box else None)
        return found

    @staticmethod
    def _question_page_matches(screen: str, plan: dict[str, Any]) -> bool:
        """Whether the screen is this question's page: safe to press its keys.

        What it guards against is pressing a digit into another screen, where
        the same key means something else: another question, a permission
        prompt ("1" allows), the chat box. So the page must show this question's
        words above its options and every declared option at its position. How
        Claude lays that out (a gutter, wrapping, a preview box or panel beside
        it) does not matter; exactly what Claude recorded is proven afterwards
        from its own tool result.
        """
        if not screen or "Review your answers" in screen:
            return False
        # Only the active widget is inspected (the capture starts at its tab
        # line); words in scrollback or on an earlier page authorize nothing.
        lines = [_own_text(line) for line in screen.splitlines()]
        rows = _menu_row_lines(lines)
        first_row = rows[0][0] if rows else len(lines)
        above = " ".join(" ".join(lines[:first_row]).split())
        if " ".join(plan["text"].split()) not in above:
            return False
        return TmuxInteractiveTransport._page_options(screen, plan) is not None

    @staticmethod
    def _has_previews(plan: dict[str, Any]) -> bool:
        """Claude draws a question whose options carry previews as a list beside a
        preview box. There a digit only moves the focus; Enter chooses."""
        options = plan["question"].get("options") or []
        return any(isinstance(option, dict) and option.get("preview") for option in options)

    @staticmethod
    def _review_entries(screen: str) -> tuple[bool, list[tuple[str, str | None]]] | None:
        """Claude's review page as ``(warned, [(question, answer)])``, or None.

        ``warned``: the page shows the partial-answer warning. An entry's answer is None
        when the page lists the question with no answer. Claude Code 2.1.331 no longer
        prints "Ready to submit your answers?"; the page ends at its Submit answers and
        Cancel rows either way. The review wraps both question and answer text, and
        newer versions add a left gutter to the focused question: only this bounded
        section is reconstructed; native tool-result proof remains exact.
        """
        if "Review your answers" not in screen:
            return None
        if TmuxInteractiveTransport._menu_rows(screen) != [(1, "Submit answers"), (2, "Cancel")]:
            return None
        body = screen.split("Review your answers", 1)[1]
        entries: list[tuple[list[str], list[str]]] = []
        question: list[str] | None = None
        answer: list[str] | None = None
        warned = False
        for line in body.splitlines():
            if _MENU_ROW_RE.match(line):
                break
            value = re.sub(r"^\s*│ ?", "", line).strip()
            if not value:
                continue
            if value == "Ready to submit your answers?":
                break
            if value == _QUESTION_PARTIAL_WARNING and question is None and not warned:
                warned = True
                continue
            if value.startswith("● "):
                question, answer = [value[2:]], []
                entries.append((question, answer))
            elif value.startswith("→ ") and question is not None and answer is not None:
                if answer:
                    return None
                answer.append(value[2:])
            elif question is not None and answer is not None:
                (answer if answer else question).append(value)
            else:
                return None

        def normalize(text: str) -> str:
            return " ".join(text.split())

        return warned, [
            (normalize(" ".join(q)), normalize(" ".join(a)) if a else None) for q, a in entries
        ]

    @staticmethod
    def _question_review_matches(
        screen: str, plans: list[dict[str, Any]], *, partial: bool = False
    ) -> bool:
        """The review page lists exactly the answered questions with their answers.

        ``partial``: some questions were left unanswered, so Claude must show its
        warning above the list; without it, the warning must not be there.
        """
        review = TmuxInteractiveTransport._review_entries(screen)
        if review is None:
            return False
        warned, entries = review

        def normalize(text: str) -> str:
            return " ".join(text.split())

        observed = {q: a for q, a in entries if a}
        return (
            warned == partial
            and len(observed) == len(entries) == len(plans)
            and set(observed) == {normalize(p["text"]) for p in plans}
            and all(
                TmuxInteractiveTransport._question_answer_matches(
                    observed[normalize(p["text"])],
                    {
                        **p,
                        "values": [normalize(value) for value in p["values"]],
                        "custom": None if p.get("custom") is None else normalize(p["custom"]),
                    },
                )
                for p in plans
            )
        )

    async def _skip_question_page(self, plan: dict[str, Any], *, pane_id: str | None) -> None:
        """Move past a question left unanswered, as a person does: Right to the next tab."""
        await self._wait_question_screen(
            lambda s: self._question_page_matches(s, plan), pane_id=pane_id
        )
        await self._send_key("Right", pane_id=pane_id)

    async def _drive_question_page(self, plan: dict[str, Any], *, pane_id: str | None) -> None:
        screen = await self._wait_question_screen(
            lambda s: self._question_page_matches(s, plan), pane_id=pane_id
        )
        if plan["multi"]:
            await self._drive_checkbox_page(plan, screen, pane_id=pane_id)
            return
        digit = len(plan["labels"]) + 1
        if plan["custom"] is None:
            digit = plan["labels"].index(plan["values"][0]) + 1
            await self._send_key(str(digit), pane_id=pane_id)
            if self._has_previews(plan):
                # Beside a preview, the digit only moved the focus to the option (and
                # showed its preview). Choose it once the focus is seen on it.
                await self._wait_question_screen(
                    lambda s: (
                        self._question_page_matches(s, plan)
                        and self._row_text(s, digit, focused=True) is not None
                    ),
                    pane_id=pane_id,
                )
                await self._send_key("Enter", pane_id=pane_id)
            return
        if self._custom_row_digit(screen, plan) != digit:
            raise ValueError("The live Claude menu has no custom answer row")
        if self._question_row_text(screen, digit) == _QUESTION_TYPE_PLACEHOLDER + ".":
            # The digit of an empty custom row opens its editor.
            await self._send_key(str(digit), pane_id=pane_id)
        else:
            # Its digit would submit the text already there: reach the row by focus.
            await self._focus_question_row(plan, digit, screen, pane_id=pane_id)
        await self._enter_question_text(plan, digit, pane_id=pane_id)

    async def _enter_question_text(
        self, plan: dict[str, Any], digit: int, *, pane_id: str | None
    ) -> None:
        """Type the plan's custom answer into the focused custom row's editor.

        Text already in the editor (a partly driven or revisited page) is cleared
        first: ctrl+u clears one wrapped line at a time, and each press must change
        the row. With no custom answer in the plan the row is only cleared.
        """
        placeholder = _QUESTION_TYPE_PLACEHOLDER + ("" if plan["multi"] else ".")

        def focused(screen: str) -> bool:
            return (
                self._question_page_matches(screen, plan)
                and "ctrl+g to edit" in screen
                and self._row_text(screen, digit, focused=True) is not None
            )

        def editor(screen: str, text: str) -> bool:
            return focused(screen) and self._same_text(
                self._question_row_text(screen, digit) or "", text
            )

        screen = await self._wait_question_screen(focused, pane_id=pane_id)
        # Each press removes at least one wrapped line of the row, and the row cannot
        # have more lines than the screen: past that, the editor is not responding.
        for _ in range(len(screen.splitlines()) + 1):
            current = self._question_row_text(screen, digit)
            if current == placeholder:
                break
            await self._send_key("C-u", pane_id=pane_id)
            screen = await self._wait_question_screen(
                lambda s, before=current: (
                    focused(s) and self._question_row_text(s, digit) != before
                ),
                pane_id=pane_id,
            )
        else:
            raise ValueError("The custom answer editor could not be cleared")
        if plan["custom"] is None:
            return
        await self._paste_text(plan["custom"], enter=False, pane_id=pane_id)
        await self._wait_question_screen(lambda s: editor(s, plan["custom"]), pane_id=pane_id)
        # Single-select commits its populated editor with Enter. Checkbox text
        # is selected as it is typed; Enter there would toggle that answer OFF.
        if not plan["multi"]:
            await self._send_key("Enter", pane_id=pane_id)

    @staticmethod
    def _row_text(screen: str, digit: int, *, focused: bool = False) -> str | None:
        """Menu row ``digit``'s text, with the lines Claude wrapped it onto joined.

        A long typed answer wraps: its later lines start in the column where the
        row's text starts (after "❯ 5. " or "❯ 5. [✔] "). The row is the live
        menu's, the last one on screen. Use it only for a row without a description:
        an option's description is indented to that column too.
        """
        lines = screen.splitlines()
        # The row itself, not a line of another row's text that reads "3. …".
        index = next((i for i, row, _ in _menu_row_lines(lines) if row == digit), None)
        if index is None:
            return None
        marker = "❯" if focused else "[❯>]?"
        head = re.match(rf"^\s*{marker}\s*{digit}[.)]\s+(?:\[[ ✔xX]\]\s+)?", lines[index])
        if head is None:
            return None
        start = head.end()
        parts = [lines[index][start:].strip()]
        for line in lines[index + 1 :]:
            indent = len(line) - len(line.lstrip(" "))
            # Every row starts left of ``start``, so a line there that reads like
            # one ("2. Cut supports…") is this row's own wrapped text.
            if not line.strip() or indent != start:
                break
            parts.append(line.strip())
        return " ".join(parts)

    @staticmethod
    def _ticked_answers(screen: str, plan: dict[str, Any]) -> set[str]:
        """What a checkbox page has ticked, whitespace-normalized: its declared
        options by position, and the typed-answer row after them read whole."""
        options = TmuxInteractiveTransport._page_options(screen, plan) or {}
        ticked = {" ".join(label.split()) for label, (_, on) in options.items() if on}
        digit = len(plan["labels"]) + 1
        row = dict(TmuxInteractiveTransport._menu_rows(screen)).get(digit, "")
        text = TmuxInteractiveTransport._row_text(screen, digit)
        if row.startswith(("[✔]", "[x]", "[X]")) and text:
            ticked.add(" ".join(text.split()))
        return ticked

    def _checkbox_page_settled(self, screen: str, plan: dict[str, Any], digit: int) -> bool:
        """The declared boxes and the custom row hold exactly the plan's answer."""
        if self._ticked_answers(screen, plan) != {" ".join(v.split()) for v in plan["values"]}:
            return False
        text = self._question_row_text(screen, digit) or ""
        if plan["custom"] is None:
            return text == _QUESTION_TYPE_PLACEHOLDER and not self._checkbox_checked(screen, digit)
        return bool(self._checkbox_checked(screen, digit)) and self._same_text(text, plan["custom"])

    async def _drive_checkbox_page(
        self, plan: dict[str, Any], screen: str, *, pane_id: str | None
    ) -> None:
        expected = set(plan["values"])
        for label in plan["labels"]:
            digit, checked = (self._page_options(screen, plan) or {})[label]
            if checked != (label in expected):
                await self._send_key(str(digit), pane_id=pane_id)
                screen = await self._wait_question_screen(
                    lambda s: (
                        self._question_page_matches(s, plan)
                        and (self._page_options(s, plan) or {}).get(label)
                        == (digit, label in expected)
                    ),
                    pane_id=pane_id,
                )
        custom_digit = self._custom_row_digit(screen, plan)
        if custom_digit is None:
            raise ValueError("The native checkbox menu has no custom answer row")
        stale = self._question_row_text(screen, custom_digit) != _QUESTION_TYPE_PLACEHOLDER
        if plan["custom"] is not None or stale:
            await self._focus_question_row(plan, custom_digit, screen, pane_id=pane_id)
            await self._enter_question_text(plan, custom_digit, pane_id=pane_id)
        # Digit shortcuts toggle boxes without moving focus. Enter toggles the
        # focused box; it submits only after the unnumbered Submit gains focus.
        for _ in range(len(plan["labels"]) + 2):
            screen = await self._wait_question_screen(
                lambda s: self._question_page_matches(s, plan), pane_id=pane_id
            )
            if not self._checkbox_page_settled(screen, plan, custom_digit):
                raise ValueError("The native checkbox selections differ from the requested answers")
            # The last question's page ends in "Submit"; an earlier one's in "Next".
            # Enter on either leaves this page with its selections as they are.
            if any(re.match(r"^\s*❯\s+(?:Submit|Next)\s*$", line) for line in screen.splitlines()):
                await self._send_key("Enter", pane_id=pane_id)
                return
            focus = self._focused_line(screen)
            if focus is None:
                raise ValueError("The native checkbox focus is unknown")
            await self._send_key("Down", pane_id=pane_id)
            await self._wait_question_screen(
                lambda s: self._question_page_matches(s, plan) and focus not in s.splitlines(),
                pane_id=pane_id,
            )
        raise ValueError("The native checkbox Submit control was not reached")

    async def _focus_question_row(
        self, plan: dict[str, Any], digit: int, screen: str, *, pane_id: str | None
    ) -> None:
        """Move the focus onto row ``digit`` one observed change at a time.

        Checkbox digit shortcuts only toggle selection, and the digit of a custom row
        that already holds text submits it, so the arrows move the focus instead.
        """
        for _ in range(len(self._menu_rows(screen)) + 2):
            if any(re.match(rf"^\s*❯\s+{digit}[.)]\s+", line) for line in screen.splitlines()):
                return
            focus = self._focused_line(screen)
            if focus is None:
                raise ValueError("The native question focus is unknown")
            row = _MENU_ROW_RE.match(focus)
            key = "Down" if row is not None and int(row.group(1)) < digit else "Up"
            await self._send_key(key, pane_id=pane_id)
            screen = await self._wait_question_screen(
                lambda s: self._question_page_matches(s, plan) and focus not in s.splitlines(),
                pane_id=pane_id,
            )
        raise ValueError("The native question custom editor was not reached")

    async def _wait_native_question_result(self, pending: dict[str, Any]) -> dict[str, Any]:
        deadline = time.monotonic() + max(self._question_result_wait_s, 0.0)
        while True:
            result = await self._native_question_result(pending)
            if result is not None:
                return result
            if time.monotonic() >= deadline:
                raise ControlRecoveryError(
                    "Claude has not confirmed consumption of this question answer"
                )
            await asyncio.sleep(self._menu_poll_step_s)

    async def _capture_menu_rows_wait(self, *, pane_id: str | None = None) -> list[tuple[int, str]]:
        """Capture the numbered menu, bound-polling until it renders (E3 race fix).

        A structured answer can arrive before the on-screen menu has drawn. Poll the
        live pane for up to ``_menu_render_wait_s`` (in short steps) and return as soon
        as rows appear, so the chosen row's digit lands instead of the default first
        row. Falls back to whatever is on screen (possibly empty) if it never renders.
        """
        deadline = time.monotonic() + max(self._menu_render_wait_s, 0.0)
        step = (
            min(self._pane_poll_interval_s, self._menu_poll_step_s)
            if self._pane_poll_interval_s > 0
            else self._menu_poll_step_s
        )
        while True:
            rows = await self._capture_menu_rows(pane_id=pane_id)
            if rows:
                return rows
            if time.monotonic() >= deadline:
                return rows
            await asyncio.sleep(step)

    async def _capture_menu_rows(self, *, pane_id: str | None = None) -> list[tuple[int, str]]:
        """Numbered option rows currently on screen, e.g. [(1,'Yes'), (2,'…ask'), (3,'No')]."""
        target = self._target_pane(pane_id)
        try:
            result = await self._run_tmux("capture-pane", "-t", target, "-p")
        except Exception:  # pragma: no cover - capture is best-effort
            return []
        return self._menu_rows(_without_side_panel(result.stdout))

    @staticmethod
    def _match_menu_digit(chosen: str, rows: list[tuple[int, str]]) -> int | None:
        """Match a declared choice exactly; substrings can belong to unrelated menus."""
        target = chosen.strip().casefold()
        return next(
            (digit for digit, label in rows if label.strip().casefold() == target),
            None,
        )

    @classmethod
    def _permission_menu_digit(cls, chosen: str, rows: list[tuple[int, str]]) -> int | None:
        """Resolve only a recognizable permission menu, never an arbitrary first row."""
        choices = cls._permission_menu_choices(rows)
        return choices.get(_menu_label_key(chosen)) if choices is not None else None

    @staticmethod
    def _permission_menu_choices(rows: list[tuple[int, str]]) -> dict[str, int] | None:
        """The generic answers a standard permission menu's rows stand for, or None.

        ``allow`` is the one-time row, ``deny`` the No row and ``allow & don't ask again``
        the first row that keeps allowing this kind of request (`_PERSISTENT_ALLOW_RE`).
        Any other affirmative row (switching to auto mode, an unknown scope) stands for
        none of them: a client can still choose it by its own label.
        """
        choices: dict[str, int] = {}
        for digit, label in rows:
            low = _menu_label_key(label)
            if re.match(r"^(yes|allow)(?:$|[, &])", low):
                if low in _ONE_TIME_ALLOW_ROWS:
                    choices.setdefault("allow", digit)
                elif _PERSISTENT_ALLOW_RE.search(low) and not _AUTO_MODE_ROW_RE.search(low):
                    choices.setdefault("allow & don't ask again", digit)
            elif re.match(r"^(no|deny)(?:$|[, ])", low):
                choices["deny"] = digit
        if "allow" not in choices or "deny" not in choices:
            return None
        return choices

    @staticmethod
    def _first_answer_text(answers: object) -> str:
        if isinstance(answers, list) and answers:
            first = answers[0]
            if isinstance(first, dict):
                ans = first.get("answer")
                if isinstance(ans, list):
                    return str(ans[0]) if ans else ""
                return str(ans) if ans is not None else ""
            return str(first)
        if isinstance(answers, str):
            return answers
        return ""

    async def _emit_ask_user_resolved(
        self,
        request_id: str | None,
        decision: str,
        *,
        accepted: bool = True,
        dismissal: dict[str, Any] | None = None,
    ) -> None:
        await self._emit(
            {
                "type": "ask_user_resolved",
                "event_type": "ask_user.resolved",
                "request_id": request_id or "",
                "decision": decision,
                "accepted": accepted,
                **(dismissal or {}),
                "metadata": {"source": "tmux_tty_bridge"},
            }
        )

    def _dismissal_fields(
        self, pending: dict[str, Any], reason: str, detail: str, *, trigger: str
    ) -> dict[str, Any]:
        """The ``ask_user_resolved`` fields that say a card closed without an answer."""
        opened = pending.get("opened_monotonic")
        return {
            "dismissed": True,
            "dismiss_reason": reason,
            "dismiss_detail": detail,
            "dismiss_trigger": trigger,
            "control_kind": pending.get("kind"),
            "tool_use_id": pending.get("native_tool_use_id"),
            "opened_at": pending.get("opened_at"),
            "age_seconds": (
                round(time.monotonic() - opened, 3) if isinstance(opened, float) else None
            ),
            "menu_state": pending.get("menu_state", MENU_UNKNOWN),
        }

    async def _dismiss_tty_prompt(
        self,
        request_id: str,
        reason: str,
        *,
        trigger: str,
        detail: str | None = None,
        decision: str | None = None,
    ) -> dict[str, Any]:
        """Close a card nobody answered from a client, and tell every client why.

        The event is emitted before the entry leaves the map: a failed emission keeps
        the card (and the refusal it causes) rather than hiding it from clients.
        """
        pending = self._pending_tty_prompts.get(request_id)
        if pending is None:
            raise LookupError(f"No open native control {request_id}")
        fields = self._dismissal_fields(
            pending, reason, detail or _DISMISS_DETAILS[reason], trigger=trigger
        )
        logger.info(
            "Native control %s (%s, tool_use_id=%s, open %ss) dismissed: %s [%s]",
            request_id,
            pending.get("kind"),
            pending.get("native_tool_use_id"),
            fields["age_seconds"],
            fields["dismiss_detail"],
            trigger,
        )
        await self._emit_ask_user_resolved(
            request_id, decision or reason, accepted=False, dismissal=fields
        )
        self._pending_tty_prompts.pop(request_id, None)
        self._native_control_counts[f"dismissed.{reason}"] += 1
        pending["dismissed_fields"] = {"request_id": request_id, **fields}
        return pending["dismissed_fields"]

    async def _clear_pending_tty_prompts(self, reason: str) -> None:
        """Resolve + drop any unanswered TTY prompts (turn ended / answered in-terminal) so a remote
        client dismisses its stale card instead of stranding it."""
        if not self._pending_tty_prompts:
            return
        stale = [
            rid
            for rid, pending in self._pending_tty_prompts.items()
            if not pending.get("answer_in_flight")
        ]
        for request_id in stale:
            pending = self._pending_tty_prompts.pop(request_id, None) or {}
            await self._emit_ask_user_resolved(
                request_id,
                reason,
                accepted=False,
                dismissal=self._dismissal_fields(
                    pending, reason, _DISMISS_DETAILS.get(reason, reason), trigger=reason
                ),
            )
            self._native_control_counts[f"dismissed.{reason}"] += 1

    # -- Native-control cards the CLI resolved by itself (LEX-1936) ---------------------

    @classmethod
    def _native_menu_state(cls, text: str) -> str:
        """Whether the pane shows a live Claude menu, only the empty composer, or neither.

        A Claude permission or question menu replaces the chat composer while it waits,
        so a recognizable menu with no composer is ``live`` and the empty composer with
        no menu is ``gone``. Anything else (a failed capture, text typed in the
        composer, both at once) is ``unknown`` and never clears a card.
        """
        rows = cls._normalize_terminal_rows(text)
        if not rows:
            return MENU_UNKNOWN
        framed = cls._composer_rows(rows)
        if any(not cls._is_empty_prompt_row(rows[index]) for index in framed):
            # Text typed in the composer ("❯ 1. first thing" reads like a menu row).
            return MENU_UNKNOWN
        menu = cls._menu_rows("\n".join(rows))
        shaped = bool(menu) and (
            cls._permission_menu_digit("allow", menu) is not None
            or cls._custom_confirmation(menu)
            or any(_SELECTED_MENU_ROW_RE.match(row) for row in rows)
            or bool(_QUESTION_MENU_FOOTER_RE.match(rows[-1]))
        )
        composer = bool(framed) or any(cls._is_empty_prompt_row(row) for row in rows)
        if shaped and not composer:
            return MENU_LIVE
        if composer and not shaped:
            return MENU_GONE
        return MENU_UNKNOWN

    @staticmethod
    def _composer_rows(rows: list[str]) -> list[int]:
        """The rows that are Claude's chat composer: a "❯" row right under a full-width
        rule whose text (wrapped lines included) ends at the next such rule.

        A menu's focused "Chat about this" row also sits right under a rule, but a
        blank line and the key-help footer follow it, never a rule.
        """
        found: list[int] = []
        for index, row in enumerate(rows):
            if not row.lstrip().startswith("❯") or index == 0:
                continue
            if not _COMPOSER_RULE_RE.match(rows[index - 1]):
                continue
            for after in rows[index + 1 :]:
                if _COMPOSER_RULE_RE.match(after):
                    found.append(index)
                    break
                if not after.strip():
                    break
        return found

    @classmethod
    def _real_menu_shape(cls, rows: list[str], menu: list[tuple[int, str]]) -> bool:
        """Whether the screen is drawn like one of Claude's own menus (LEX-3081 review):
        a question page's key-help footer, a permission menu's rows, or the question tab
        bar (the review page has neither footer nor permission rows)."""
        return bool(menu) and (
            bool(_QUESTION_MENU_FOOTER_RE.match(rows[-1]))
            or cls._permission_menu_shape(menu)
            or any(_QUESTION_TAB_BAR_RE.match(row) for row in rows)
        )

    async def _observe_native_menu(self) -> str:
        """Watch the main pane for the menu render window; ``gone`` only if it stayed gone.

        A menu draws a beat after its hook, so a single empty capture is not proof.
        Callers hold the input lock, so nothing typed by Skuld changes the screen.
        """
        deadline = time.monotonic() + max(self._menu_render_wait_s, 0.0)
        while True:
            state = self._native_menu_state(await self._capture_pane_text(self._target_pane()))
            if state != MENU_GONE or time.monotonic() >= deadline:
                return state
            await asyncio.sleep(self._menu_poll_step_s)

    async def _permission_result_in_transcript(
        self, request_id: str, pending: dict[str, Any]
    ) -> bool:
        """Whether the native transcript already holds this permission's tool result.

        A timed-out prompt ("the permission prompt timed out … The command was NOT
        run") fires no PostToolUse hook; its result is only in the transcript.
        """
        if not pending.get("transcript_path") or not pending.get("native_tool_use_id"):
            return False
        try:
            result = await asyncio.to_thread(self._read_native_question_result, pending)
        except ControlRecoveryError as exc:
            self._native_control_counts["transcript_unreadable"] += 1
            logger.error(
                "Native control %s: its transcript result cannot be read (%s); raise "
                "tmux_question_transcript_max_bytes if the transcript outgrew it. The "
                "on-screen menu check still applies",
                request_id,
                exc,
            )
            return False
        if result is None:
            return False
        frame = {
            "type": "user",
            "message": {"content": [self._mark_declined_result(pending, result)]},
            "metadata": {
                "source": "claude_native_transcript",
                "claude_session_id": pending["native_session_id"],
                "claude_message_id": result.get("uuid"),
                "transcript_path": pending.get("transcript_path"),
            },
        }
        # The tool card closes too: no hook ever reported this result.
        await self._emit_question_result_once(pending["native_tool_use_id"], frame)
        pending["native_result"] = result
        return True

    def _note_main_transcript_path(self, payload: dict[str, Any]) -> None:
        """Remember where the main conversation's session file is, as the CLI reports it."""
        native_id = self._claude_native_session_id
        path = self._coerce_str(payload.get("transcript_path"))
        if (
            native_id
            and path
            and not self._is_child_hook(payload)
            and Path(path).name == f"{native_id}.jsonl"
        ):
            self._main_transcript_path = path

    def native_transcript_path(self) -> str | None:
        """The main conversation's session file, once a hook has reported it (LEX-1979)."""
        path = getattr(self, "_main_transcript_path", None)
        native_id = self._claude_native_session_id
        if path and native_id and Path(path).name == f"{native_id}.jsonl":
            return path
        return None

    def open_question_tool_use_ids(self) -> set[str]:
        """The CLI tool calls the open cards ask about; their own checks apply to them."""
        return {
            str(pending["native_tool_use_id"])
            for pending in self._pending_tty_prompts.values()
            if pending.get("native_tool_use_id")
        }

    async def observe_native_menu_state(self) -> str:
        """The main pane's menu state over the render window, under the input locks.

        Bounded by the render window plus ``SKULD__TMUX_DELIVER_TIMEOUT_SECONDS``: a
        hung capture raises :class:`TimeoutError` instead of holding both locks, which
        would stop every answer and delivery.
        """
        async with self._answer_lock:
            async with self._send_lock:
                return await asyncio.wait_for(
                    self._observe_native_menu(),
                    timeout=max(self._menu_render_wait_s, 0.0) + self._deliver_timeout_s,
                )

    def _note_superseding_hook(self, event_name: str, payload: dict[str, Any]) -> None:
        """Mark open cards a later main-agent hook shows the CLI has moved past (LEX-1979).

        Claude takes no prompt and starts no new tool while one of its own menus waits,
        so such a hook, arriving after the card's menu had time to draw, is evidence the
        card's menu is gone (an auto-compaction can drop the tool it asked about). Only
        a hook from the known main conversation counts (a teammate is another session),
        and only a main-agent card: a background subagent's menu can wait while the main
        agent works. The card still closes only when the screen shows no menu and the
        empty composer; the check runs at once instead of waiting for the next sweep.
        """
        if (
            event_name not in _SUPERSEDING_HOOKS
            or not self._alive
            or self._is_child_hook(payload)
            or not self._claude_native_session_id
            or self._coerce_str(payload.get("session_id")) != self._claude_native_session_id
        ):
            return
        tool_id = self._coerce_str(payload.get("tool_use_id"))
        settled_before = time.monotonic() - max(self._menu_render_wait_s, 0.0)
        marked = False
        for pending in self._pending_tty_prompts.values():
            opened = pending.get("opened_monotonic")
            if (
                pending.get("superseded_by")
                or pending.get("child")
                or pending.get("answer_in_flight")
                or pending.get("answer_uncertain")
                or not isinstance(opened, float)
                or opened > settled_before
                or (tool_id and tool_id == pending.get("native_tool_use_id"))
            ):
                continue
            pending["superseded_by"] = {
                "hook": event_name,
                "tool_use_id": tool_id or None,
                "at": datetime.now(UTC).isoformat(),
            }
            marked = True
        if not marked:
            return
        task = asyncio.create_task(
            self._sweep_after_superseding_hook(),
            name=f"tmux-native-control-superseded-{self._session_name}",
        )
        self._native_control_followups.add(task)
        task.add_done_callback(self._native_control_followups.discard)

    async def _sweep_after_superseding_hook(self) -> None:
        try:
            await self.sweep_native_controls(trigger="hook")
        except Exception:
            # The periodic sweep and the next delivery retry the same check; this
            # failure is logged at error and counted like a failed sweep.
            self._native_control_counts["sweep_failures"] += 1
            logger.error("Native-control check after a superseding hook failed", exc_info=True)

    async def _retire_stale_tty_prompts_locked(self, *, trigger: str) -> list[str]:
        """Dismiss cards the CLI already settled. Callers hold the input lock.

        First the precise proof (the tool's result in the transcript), then the screen,
        watched for the whole render window. A permission card closes on one check with
        no menu and the empty composer; a question card needs
        ``tmux_native_control_absent_checks`` such checks in a row (LEX-1979). A card a
        later main-agent hook superseded closes on its first such check. ``unknown``
        never closes a card: a multi-select question with its unnumbered Submit row
        selected reads as ``unknown``. A card being answered, or whose answer is
        uncertain, is left alone.
        """
        retired: list[str] = []
        for rid, pending in list(self._pending_tty_prompts.items()):
            if (
                pending.get("kind") != "question"
                or not pending.get("answer_uncertain")
                or pending.get("answer_in_flight")
            ):
                continue
            # An uncertain answer is re-read on every check, never left as a lock.
            try:
                outcome = await self._recover_uncertain_question(rid, pending, trigger=trigger)
            except ControlRecoveryError:
                self._native_control_counts["uncertain.proof_unreadable"] += 1
                logger.error("Question %s: its answer proof is unreadable", rid, exc_info=True)
                continue
            if outcome in {_RECOVERY_SETTLED, _RECOVERY_REPLACED}:
                retired.append(rid)
        candidates = [
            (rid, pending)
            for rid, pending in list(self._pending_tty_prompts.items())
            if pending.get("kind") in {"permission", "question"}
            and not pending.get("answer_in_flight")
            and not pending.get("answer_uncertain")
        ]
        for rid, pending in candidates:
            if pending.get("closing_for_message"):
                # A message pressed its closing key (LEX-2016); the proof it closed
                # may land after that delivery gave up, so any check settles it. With
                # no proof the card goes on to the screen checks below, like any other.
                try:
                    if await self._settle_closing_question(rid, pending, trigger=trigger):
                        retired.append(rid)
                        continue
                    if trigger != "delivery":
                        # A delivery checks this itself and then refuses its message.
                        await self._close_did_not_take(rid, pending)
                except ControlRecoveryError:
                    self._native_control_counts["question_close.proof_unreadable"] += 1
                    logger.error("Question %s: its close proof is unreadable", rid, exc_info=True)
                continue
            if await self._permission_result_in_transcript(rid, pending):
                still_open = self._pending_tty_prompts.get(rid) is pending
                if still_open and await self._settle_planned_answer(rid, pending):
                    retired.append(rid)
                    continue
                if still_open:
                    declined = (pending.get("native_result") or {}).get("rejected")
                    await self._dismiss_tty_prompt(
                        rid,
                        DISMISS_RESOLVED_IN_TERMINAL,
                        trigger=trigger,
                        decision="completed_elsewhere",
                        detail=_DECLINED_IN_TERMINAL if declined else None,
                    )
                retired.append(rid)
        remaining = [(r, p) for r, p in candidates if self._pending_tty_prompts.get(r) is p]
        if not remaining:
            return retired
        state = await self._observe_native_menu()
        if state == MENU_LIVE and any(p.get("generic") for _, p in remaining):
            text = await self._capture_pane_text(self._target_pane())
            for rid, pending in remaining:
                if pending.get("generic") and not self._generic_menu_matches(pending, text):
                    # Another menu replaced the one this card was built from.
                    await self._dismiss_tty_prompt(
                        rid,
                        DISMISS_MENU_NOT_SHOWN,
                        trigger=trigger,
                        detail="a different menu replaced it",
                    )
                    retired.append(rid)
            remaining = [(r, p) for r, p in remaining if self._pending_tty_prompts.get(r) is p]
            if not remaining:
                return retired
        checked_at = datetime.now(UTC).isoformat()
        for rid, pending in remaining:
            changed = pending.get("menu_state") != state
            pending["menu_state"] = state
            pending["menu_checked_at"] = checked_at
            if state != MENU_GONE:
                pending["absent_checks"] = 0
                pending.pop("absent_counted_monotonic", None)
                if state == MENU_LIVE:
                    # The menu is up after all: whatever superseded it was not proof.
                    pending.pop("superseded_by", None)
            elif self._absent_check_counts(pending):
                pending["absent_checks"] = pending.get("absent_checks", 0) + 1
                pending["absent_counted_monotonic"] = time.monotonic()
            if changed and state != MENU_GONE:
                await self._emit_native_control_state(rid, pending)
        if state != MENU_GONE:
            return retired
        for rid, pending in remaining:
            if self._pending_tty_prompts.get(rid) is not pending:
                continue
            if pending.get("superseded_by"):
                superseded = pending["superseded_by"]
                await self._dismiss_tty_prompt(
                    rid,
                    DISMISS_SUPERSEDED,
                    trigger=trigger,
                    detail=(
                        f"the CLI moved on past it ({superseded['hook']}"
                        + (
                            f" for {superseded['tool_use_id']}"
                            if superseded.get("tool_use_id")
                            else ""
                        )
                        + f" at {superseded['at']})"
                    ),
                )
                retired.append(rid)
                continue
            opened = pending.get("opened_monotonic")
            settled = isinstance(opened, float) and (
                time.monotonic() - opened >= self._native_control_sweep_interval_s
            )
            # A message is never refused for a menu that is not there (LEX-1979): at a
            # delivery, a question open for a sweep interval closes on one gone check.
            # A younger one needs the count, so a menu still drawing is not typed into.
            needed = (
                1
                if pending.get("kind") == "permission" or (trigger == "delivery" and settled)
                else self._native_control_absent_checks
            )
            if pending.get("absent_checks", 0) >= needed:
                await self._dismiss_tty_prompt(rid, DISMISS_MENU_NOT_SHOWN, trigger=trigger)
                retired.append(rid)
        return retired

    def _absent_check_counts(self, pending: dict[str, Any]) -> bool:
        """A ``gone`` check counts once per sweep interval, so the count measures time.

        Refused deliveries also check the screen; without this, a burst of messages
        while a question's menu is still drawing (slow PreToolUse hooks) would close it.
        """
        last = pending.get("absent_counted_monotonic")
        return not isinstance(last, float) or (
            time.monotonic() - last >= self._native_control_sweep_interval_s
        )

    async def _emit_native_control_state(self, request_id: str, pending: dict[str, Any]) -> None:
        await self._emit(
            {
                "type": "native_control_state",
                "event_type": "native_control.state",
                "request_id": request_id,
                **self._native_control_view(request_id, pending),
                "metadata": {"source": "tmux_tty_bridge"},
            }
        )

    async def sweep_native_controls(self, *, trigger: str = "sweep") -> list[str]:
        """One check: dismiss every card the CLI has already settled.

        With no card open, a live menu seen on two checks in a row gets a card built
        from the screen (LEX-3081): no menu waits on the terminal alone.
        """
        async with self._answer_lock:
            async with self._send_lock:
                if not self._pending_tty_prompts:
                    await self._check_untracked_menu_locked()
                    return []
                return await self._retire_stale_tty_prompts_locked(trigger=trigger)

    async def _run_native_control_sweep_loop(self) -> None:
        """Re-check open cards every ``tmux_native_control_sweep_interval_s``."""
        while True:
            await asyncio.sleep(self._native_control_sweep_interval_s)
            try:
                await self.sweep_native_controls()
            except asyncio.CancelledError:
                raise
            except Exception:
                # The loop must outlive one failed sweep, or every later stale card
                # blocks again; each failure is logged at error and counted.
                self._native_control_counts["sweep_failures"] += 1
                logger.error("Native-control sweep failed", exc_info=True)

    def _native_control_view(self, request_id: str, pending: dict[str, Any]) -> dict[str, Any]:
        opened = pending.get("opened_monotonic")
        return {
            "request_id": request_id,
            "control_kind": pending.get("kind"),
            "tool_name": pending.get("tool_name"),
            "tool_use_id": pending.get("native_tool_use_id"),
            "opened_at": pending.get("opened_at"),
            "age_seconds": (
                round(time.monotonic() - opened, 3) if isinstance(opened, float) else None
            ),
            "menu_state": pending.get("menu_state", MENU_UNKNOWN),
            "menu_checked_at": pending.get("menu_checked_at"),
            "absent_checks": pending.get("absent_checks", 0),
            "superseded_by": pending.get("superseded_by"),
            "person_only": bool(pending.get("person_only")),
            "auto_deny_after_seconds": (
                self._person_only_prompt_timeout_s if pending.get("person_only") else None
            ),
            "answer_in_flight": bool(pending.get("answer_in_flight")),
            "answerable": not self._tty_prompt_unanswerable(pending),
            "generic": bool(pending.get("generic")),
        }

    def list_native_controls(self) -> dict[str, Any]:
        """The open native-control cards with their age and menu state, plus counters."""
        return {
            "controls": [
                self._native_control_view(rid, pending)
                for rid, pending in self._pending_tty_prompts.items()
            ],
            "counts": dict(self._native_control_counts),
            "sweep_interval_seconds": self._native_control_sweep_interval_s,
            "absent_checks_to_close_question": self._native_control_absent_checks,
        }

    async def dismiss_never_shown_question(self, tool_use_id: str, *, trigger: str) -> str | None:
        """Close a question card whose call the main session file does not hold (LEX-2025).

        Claude writes a main-agent question's call to its session file before the
        PreToolUse hook fires, so a card open for a sweep interval whose call is still
        not in the file never was the session's question; "menu unknown" (a dim prompt
        suggestion in the composer) must not keep it. A subagent's question
        lives in its own file and is left alone, as is a card being answered.
        Returns the closed card's request id, or None when no such card qualifies.
        """
        async with self._answer_lock:
            async with self._send_lock:
                for request_id, pending in list(self._pending_tty_prompts.items()):
                    if pending.get("native_tool_use_id") != tool_use_id:
                        continue
                    opened = pending.get("opened_monotonic")
                    settled = isinstance(opened, float) and (
                        time.monotonic() - opened >= self._native_control_sweep_interval_s
                    )
                    if (
                        pending.get("kind") != "question"
                        or not settled
                        or pending.get("answer_in_flight")
                        or pending.get("answer_uncertain")
                        or pending.get("closing_for_message")
                        # A subagent's question is in its own file, never the main one,
                        # registered or not (a broker restart forgets its agents).
                        or pending.get("child")
                        or pending.get("subagent_id")
                    ):
                        return None
                    await self._dismiss_tty_prompt(request_id, DISMISS_NEVER_SHOWN, trigger=trigger)
                    return request_id
        return None

    async def dismiss_native_control(self, request_id: str, *, dismissed_by: str) -> dict:
        """An operator closes a card the automatic checks did not (audited).

        A question card whose menu is on screen is closed the way a person closes it in
        the terminal: Esc (on the review page Esc is its Cancel). The card closes once
        Claude's record (or, for a card built from the screen, the screen) shows the
        menu is gone, so the next message goes through. If Esc does not close it, the
        dismissal is refused with :class:`NativeControlDismissError` and the card stays.
        Any other card (a permission, or a question whose menu is not on screen) is
        closed as it is.
        """
        if not dismissed_by.strip():
            raise ValueError("A dismissal must name who dismissed the card")
        async with self._answer_lock:
            async with self._send_lock:
                pending = self._pending_tty_prompts.get(request_id)
                if pending is None:
                    raise LookupError(f"No open native control {request_id}")
                view = self._native_control_view(request_id, pending)
                logger.warning(
                    "AUDIT native control %s dismissed by operator %s at %s "
                    "(kind=%s, tool=%s, tool_use_id=%s, opened_at=%s, menu_state=%s)",
                    request_id,
                    dismissed_by,
                    datetime.now(UTC).isoformat(),
                    view["control_kind"],
                    view["tool_name"],
                    view["tool_use_id"],
                    view["opened_at"],
                    view["menu_state"],
                )
                if pending.get("kind") == "question" and not pending.get("closing_for_message"):
                    closed = await self._escape_question_menu(request_id, pending, dismissed_by)
                    if closed is not None:
                        return closed
                return await self._dismiss_tty_prompt(
                    request_id,
                    DISMISS_BY_OPERATOR,
                    trigger="operator",
                    detail=f"dismissed by operator {dismissed_by}",
                )

    @classmethod
    def _generic_menu(cls, text: str) -> dict[str, Any] | None:
        """A live Claude menu read from the screen, as one question (LEX-3081).

        Only a screen drawn like one of Claude's own menus counts (`_real_menu_shape`):
        text typed in the composer never does. A permission menu's question is its
        whole dialog (the tool, the command or target, "Do you want to proceed?"), so
        the card shows what it approves and a different command is a different menu.
        A question page's question is the text right above its rows; its custom-answer
        row (the last row above the rule, "Type something." or the text typed in it)
        needs typing and is not an option. A page of checkboxes is a multi-select
        question. None when the screen shows no such menu or no row can be read.
        """
        if cls._native_menu_state(text) != MENU_LIVE:
            return None
        lines = cls._normalize_terminal_rows(text)
        all_rows = cls._menu_rows("\n".join(lines))
        if not cls._real_menu_shape(lines, all_rows):
            return None
        # A question page's own markers win over option labels that read like a
        # permission menu's (a Yes/No question keeps its custom row out of the options).
        permission = cls._permission_menu_shape(all_rows) and not cls._question_page_shape(lines)
        starts = [i for i, line in enumerate(lines) if "☐" in line or "☒" in line]
        if starts and not permission:
            lines = lines[starts[-1] :]
        rows = cls._menu_rows("\n".join(lines))
        if not rows:
            return None
        first = next(
            index
            for index in range(len(lines) - 1, -1, -1)
            if (m := _MENU_ROW_RE.match(lines[index])) and int(m.group(1)) == rows[0][0]
        )
        above = (
            cls._permission_dialog_lines(lines[:first])
            if permission
            else cls._question_block_lines(lines[:first])
        )
        custom = None if permission else cls._generic_custom_digit(lines[first:], rows)
        boxes = [
            (digit, m.group(1))
            for digit, label in rows
            if (m := re.match(r"^\[[ ✔xX]\]\s+(.+)$", cls._answered_label(label)))
        ]
        multi = bool(boxes)
        options = boxes if multi else [(digit, cls._answered_label(label)) for digit, label in rows]
        labels = [label for digit, label in options if digit != custom]
        if not labels or len(set(labels)) != len(labels):
            return None
        shown = (
            "\n".join(" ".join(line.split()) for line in above)
            if permission
            else " ".join(" ".join(above).split())
        )
        question = shown or "Claude is waiting on a menu in the terminal"
        return {
            "question": {
                "question": question,
                "header": "Terminal menu",
                "multiSelect": multi,
                "options": [{"label": label, "description": ""} for label in labels],
            },
            # The text as wrapped on screen; `_same_menu` lets its line breaks move.
            "signature": ["\n".join(above) or question, *labels],
        }

    @classmethod
    def _question_page_shape(cls, lines: list[str]) -> bool:
        """A question page's own markers: its key-help footer or its tab bar."""
        return bool(lines) and (
            bool(_QUESTION_MENU_FOOTER_RE.match(lines[-1]))
            or any(_QUESTION_TAB_BAR_RE.match(line) for line in lines)
        )

    @classmethod
    def _same_menu(cls, first: list[str] | None, second: list[str] | None) -> bool:
        """Whether two screen-built menu signatures stand for the same menu.

        A pane resize re-wraps the dialog (LEX-3081 r2), so a line break in one may
        stand for a space or for nothing in the other. A space within a line that the
        other has no space at all for is a different text ("rm -r a" is not "rm -ra").
        """
        if not first or not second or first[1:] != second[1:]:
            return False
        first_chars, first_gaps = cls._wrap_gaps(first[0])
        second_chars, second_gaps = cls._wrap_gaps(second[0])
        return first_chars == second_chars and all(
            {one, other} != {"space", "none"} for one, other in zip(first_gaps, second_gaps)
        )

    @staticmethod
    def _wrap_gaps(text: str) -> tuple[str, list[str]]:
        """The text's visible characters and what lies between each pair: a
        ``space``, a line ``break`` (a wrap: a space or nothing), or ``none``."""
        chars: list[str] = []
        gaps: list[str] = []
        gap: str | None = None
        for index, line in enumerate(text.split("\n")):
            if index and chars and gap is None:
                gap = "break"
            for char in line.strip():
                if char.isspace():
                    gap = "space"
                    continue
                if chars:
                    gaps.append(gap or "none")
                chars.append(char)
                gap = None
        return "".join(chars), gaps

    @staticmethod
    def _question_block_lines(lines: list[str]) -> list[str]:
        """The text block right above a question page's rows: its question."""
        above: list[str] = []
        for line in reversed(lines):
            # A tabbed question's text carries its panel's "│" gutter.
            stripped = line.strip().removeprefix("│").strip()
            if not stripped or stripped.startswith("─") or "☐" in line or "☒" in line:
                if above:
                    break
                continue
            above.insert(0, stripped)
        return above

    @staticmethod
    def _permission_dialog_lines(lines: list[str]) -> list[str]:
        """A permission dialog's text above its rows, up to the rule (or the transcript
        line) above it: the tool, its command or target, and the question."""
        above: list[str] = []
        for line in reversed(lines):
            stripped = line.strip()
            if not stripped or set(stripped) <= {"╌"}:
                continue
            if _COMPOSER_RULE_RE.match(line) or stripped.startswith(("⏺", "●", "⎿", "❯")):
                break
            above.insert(0, stripped)
        return above

    @staticmethod
    def _generic_custom_digit(lines: list[str], rows: list[tuple[int, str]]) -> int | None:
        """A question page's custom-answer row, by its place: the last row above the
        rule that sets "Chat about this" apart. Its label is the placeholder or the
        text typed in it, so the label alone cannot tell it from an option."""
        last = None
        for line in lines:
            if (match := _MENU_ROW_RE.match(line)) is not None:
                last = int(match.group(1))
            elif _COMPOSER_RULE_RE.match(line) and last is not None:
                return last
        placeholder = [
            digit
            for digit, label in rows
            if re.sub(r"^\[[ ✔xX]\]\s+", "", label).rstrip(".") == _QUESTION_TYPE_PLACEHOLDER
        ]
        return placeholder[0] if placeholder else None

    @classmethod
    def _generic_menu_matches(cls, pending: dict[str, Any], text: str) -> bool:
        menu = cls._generic_menu(text)
        return menu is not None and cls._same_menu(menu["signature"], pending.get("menu_signature"))

    async def _open_generic_card(self, menu: dict[str, Any], *, trigger: str) -> str:
        request_id = self._next_tty_request_id()
        self._pending_tty_prompts[request_id] = {
            "kind": "question",
            "generic": True,
            "questions": [menu["question"]],
            "menu_signature": menu["signature"],
            **self._card_opened(),
            "menu_state": MENU_LIVE,
        }
        self._native_control_counts["generic_cards"] += 1
        logger.warning(
            "Native control %s: a live Claude menu had no card; opened one from the screen "
            "(%d options, multi=%s) [%s]",
            request_id,
            len(menu["question"]["options"]),
            menu["question"]["multiSelect"],
            trigger,
        )
        await self._emit_ask_user_question(request_id, [menu["question"]])
        return request_id

    async def _check_untracked_menu_locked(self) -> None:
        """Open a card for a live menu no card stands for, once two checks agree."""
        if not self._alive or not self._startup_ready:
            self._untracked_menu = None
            return
        menu = self._generic_menu(await self._capture_pane_text(self._target_pane()))
        if menu is None:
            self._untracked_menu = None
            return
        if not self._same_menu(self._untracked_menu, menu["signature"]):
            # A menu draws a beat before its hook card: wait one check for the hook.
            self._untracked_menu = menu["signature"]
            return
        last_hook = self._last_hook_monotonic
        if last_hook is not None and time.monotonic() - last_hook < self._menu_render_wait_s:
            return  # A hook just arrived: its own card may still be opening.
        self._untracked_menu = None
        await self._open_generic_card(menu, trigger="sweep")

    async def _retire_generic_cards(self) -> None:
        """A hook opened a real card: the menu a screen-built card stood for has moved on."""
        for request_id, pending in list(self._pending_tty_prompts.items()):
            if pending.get("generic") and not pending.get("answer_in_flight"):
                await self._dismiss_tty_prompt(
                    request_id,
                    DISMISS_SUPERSEDED,
                    trigger="hook",
                    detail="a card from Claude's own hook replaced it",
                )

    async def _answer_generic_menu(
        self,
        request_id: str,
        pending: dict[str, Any],
        answers: object,
        *,
        skipped: object,
        pane_id: str | None,
    ) -> None:
        """Answer a card built from the screen by pressing its rows (LEX-3081).

        No Claude record proves such an answer, so the screen does: the menu must be
        the one the card was built from before any key, and after it two readable
        captures in a row must show it gone or replaced (`_await_generic_menu_moved_on`).
        """
        [plan] = self._question_answer_plans(pending["questions"], answers, skipped)
        if plan["skip"] or plan["custom"] is not None:
            raise ValueError("A terminal menu card takes one of its listed options")
        # Claimed before the first await: a hook card arriving meanwhile must not
        # retire this card under a key that is about to be pressed.
        pending["answer_in_flight"] = True
        try:
            await self._drive_generic_menu(request_id, pending, plan, pane_id=pane_id)
        finally:
            pending.pop("answer_in_flight", None)

    async def _drive_generic_menu(
        self,
        request_id: str,
        pending: dict[str, Any],
        plan: dict[str, Any],
        *,
        pane_id: str | None,
    ) -> None:
        text = await self._capture_pane_text(self._target_pane(pane_id))
        menu = self._generic_menu(text)
        if menu is None or not self._same_menu(menu["signature"], pending["menu_signature"]):
            raise ValueError("The terminal no longer shows this menu; no keys were sent")
        if self._pending_tty_prompts.get(request_id) is not pending:
            raise ValueError("This card was closed while its answer started; no keys were sent")
        try:
            pending["answer_uncertain"] = True
            if plan["multi"]:
                page = {**plan, "text": menu["question"]["question"]}
                screen = await self._capture_question_screen(pane_id=pane_id)
                await self._drive_checkbox_page(page, screen, pane_id=pane_id)
            else:
                rows = [(d, self._answered_label(label)) for d, label in self._menu_rows(text)]
                digit = self._match_menu_digit(plan["values"][0], rows)
                if digit is None:
                    raise ValueError("The requested answer does not match the live menu")
                await self._send_key(str(digit), pane_id=pane_id)
            await self._await_generic_menu_moved_on(pending, plan, pane_id=pane_id)
            await self._resolve_tty_answer(
                request_id, plan["values"][0] if not plan["multi"] else "answered"
            )
        except Exception:
            if self._pending_tty_prompts.get(request_id) is pending:
                await self._recover_uncertain_question(
                    request_id, pending, trigger="answer", pane_id=pane_id
                )
            raise

    async def _await_generic_menu_moved_on(
        self, pending: dict[str, Any], plan: dict[str, Any], *, pane_id: str | None
    ) -> None:
        """Wait until the screen proves the answer landed: two readable captures in a
        row show the menu gone (the empty composer) or a different menu.

        An unreadable capture, or one that is neither, proves nothing (LEX-3081 review):
        the wait goes on, and past ``question_result_wait_s`` the answer is uncertain.
        A multi-select menu's review page is submitted on the way.
        """
        deadline = time.monotonic() + max(self._question_result_wait_s, 0.0)
        submitted = False
        moved_on = 0
        while True:
            text = await self._capture_pane_text(self._target_pane(pane_id))
            review = self._review_entries(text) if plan["multi"] else None
            if review is not None and not submitted:
                digit = self._match_menu_digit("Submit answers", self._menu_rows(text))
                await self._send_key(str(digit), pane_id=pane_id)
                submitted = True
                moved_on = 0
            elif review is None and self._generic_menu_left(pending, text):
                moved_on += 1
                if moved_on >= 2:
                    return
            else:
                moved_on = 0
            if time.monotonic() >= deadline:
                raise ControlRecoveryError(
                    "The terminal did not show the menu closing after the answer; the card "
                    "is checked again before it can be answered again"
                )
            await asyncio.sleep(self._menu_poll_step_s)

    @classmethod
    def _generic_menu_left(cls, pending: dict[str, Any], text: str) -> bool:
        """Whether a readable screen shows this card's menu gone: the empty composer,
        or another menu Claude drew in its place."""
        if cls._native_menu_state(text) == MENU_GONE:
            return True
        menu = cls._generic_menu(text)
        return menu is not None and not cls._same_menu(
            menu["signature"], pending.get("menu_signature")
        )

    async def _escape_question_menu(
        self, request_id: str, pending: dict[str, Any], dismissed_by: str
    ) -> dict | None:
        """Close a dismissed question's live menu with Esc and wait until it is gone.

        Returns the dismissal, or None when the menu is not on screen or Claude has
        already recorded the question's result (the card alone closes, no key is
        pressed). Callers hold the input locks.
        """
        if pending.get("generic"):
            live = self._generic_menu_matches(
                pending, await self._capture_pane_text(self._target_pane())
            )
        else:
            screen = await self._capture_question_screen()
            live = self._question_menu_page(screen, pending.get("questions")) is not None
        if not live:
            return None
        if pending.get("answer_in_flight"):
            raise NativeControlDismissError(
                f"Native control {request_id} is being answered right now; dismiss it again "
                "once that answer finishes"
            )
        detail = f"dismissed by operator {dismissed_by} (Esc closed its menu)"
        proof = bool(pending.get("native_tool_use_id") and pending.get("native_session_id"))
        pending["answer_in_flight"] = True
        try:
            if not await self._menu_held_for_esc(pending, proof=proof):
                return None
            await self._send_key("Escape")
            if proof:
                pending["closing_for_message"] = "Escape"
                pending["closing_monotonic"] = time.monotonic()
                pending["closing_reason"] = DISMISS_BY_OPERATOR
                pending["closing_detail"] = detail
                await self._emit_native_control_state(request_id, pending)
            deadline = time.monotonic() + max(self._question_result_wait_s, 0.0)
            while True:
                if proof:
                    if await self._settle_closing_question(request_id, pending, trigger="operator"):
                        return pending.get("dismissed_fields")
                elif await self._dismissed_menu_frame(pending) == MENU_GONE:
                    return await self._dismiss_tty_prompt(
                        request_id, DISMISS_BY_OPERATOR, trigger="operator", detail=detail
                    )
                if time.monotonic() >= deadline:
                    break
                await asyncio.sleep(self._menu_poll_step_s)
            if await self._dismissed_menu_frame(pending) == MENU_LIVE:
                for key in ("closing_for_message", "closing_monotonic"):
                    pending.pop(key, None)
                for key in ("closing_reason", "closing_detail"):
                    pending.pop(key, None)
                self._native_control_counts["operator_dismiss.not_taken"] += 1
                await self._emit_native_control_state(request_id, pending)
                raise NativeControlDismissError(
                    f"Esc did not close Claude's menu for {request_id}; the card stays open. "
                    "Answer it, or dismiss it again"
                )
            self._native_control_counts["operator_dismiss.unconfirmed"] += 1
            raise NativeControlDismissError(
                f"Esc closed Claude's menu for {request_id}, but Claude has not yet recorded "
                "it; the card closes on the next check. Dismiss it again to close it now"
            )
        finally:
            pending.pop("answer_in_flight", None)

    async def _menu_held_for_esc(self, pending: dict[str, Any], *, proof: bool) -> bool:
        """Whether the menu stayed up, unanswered, for the whole render window.

        A person who just answered in the terminal must not get an Esc into Claude's
        running turn (LEX-3081 review). Their key shows on screen, or in Claude's record,
        within the render window, so the menu must be seen unchanged for that long, and
        a card with native proof must have no recorded result, before Esc is pressed.

        Only readable evidence means they answered first: Claude's record, the empty
        composer or another menu. An unreadable capture proves nothing and the hold
        goes on; if the window ends on one, nothing is pressed and the dismissal is
        refused with the card still open (LEX-3081 r2).
        """
        deadline = time.monotonic() + max(self._menu_render_wait_s, 0.0)
        while True:
            if proof and await self._native_question_result(pending) is not None:
                self._native_control_counts["operator_dismiss.answered_first"] += 1
                return False
            frame = await self._dismissed_menu_frame(pending)
            if frame == MENU_GONE:
                self._native_control_counts["operator_dismiss.answered_first"] += 1
                return False
            if time.monotonic() >= deadline:
                if frame == MENU_LIVE:
                    return True
                self._native_control_counts["operator_dismiss.unreadable"] += 1
                raise NativeControlDismissError(
                    "Claude's screen could not be read before Esc, so no key was pressed and "
                    "the card stays open. Dismiss it again"
                )
            await asyncio.sleep(self._menu_poll_step_s)

    async def _dismissed_menu_frame(self, pending: dict[str, Any]) -> str:
        """What one capture shows of a dismissed card's menu: ``live`` (still up),
        ``gone`` (readable proof it left: the empty composer or another menu) or
        ``unknown`` (an unreadable or partial screen, which proves nothing)."""
        text = await self._capture_pane_text(self._target_pane())
        if pending.get("generic"):
            if self._generic_menu_matches(pending, text):
                return MENU_LIVE
            return MENU_GONE if self._generic_menu_left(pending, text) else MENU_UNKNOWN
        page = self._question_menu_page(self._question_screen_of(text), pending.get("questions"))
        if page is not None:
            return MENU_LIVE
        if self._native_menu_state(text) == MENU_GONE or self._generic_menu(text) is not None:
            return MENU_GONE
        return MENU_UNKNOWN

    async def _close_questions_for_message_locked(self) -> None:
        """Close the live question so a message can be typed. Callers hold the input lock.

        A person in Claude's terminal who would rather talk than answer picks "Chat about
        this" (the review page has no such row: Esc there). Skuld does the same, once,
        then waits for the native proof that the question closed (its tool result, from
        the hook or the transcript; after Esc also the end of Claude's turn) before typing
        anything. A permission card, several cards (only one Claude menu can be live), a
        card being answered, or a screen that is not this question's menu still refuses
        the message with nothing typed.
        """
        cards = list(self._pending_tty_prompts.items())
        if len(cards) != 1 or cards[0][1].get("kind") != "question":
            raise self._native_control_pending_error()
        await self._close_question_for_message(*cards[0])

    async def _close_question_for_message(self, request_id: str, pending: dict[str, Any]) -> None:
        if (
            pending.get("answer_in_flight")
            or pending.get("answer_uncertain")
            or not pending.get("native_tool_use_id")
            or not pending.get("native_session_id")
        ):
            # Being answered, or no native identity to prove a close by: never guess.
            raise self._native_control_pending_error()
        pending["answer_in_flight"] = True
        try:
            if pending.get("closing_for_message"):
                # A retry after an unconfirmed close: the key is never pressed twice.
                if await self._settle_closing_question(request_id, pending, trigger="delivery"):
                    return
                if await self._close_did_not_take(request_id, pending):
                    raise self._native_control_pending_error()
                raise self._question_close_unconfirmed(request_id)
            if await self._native_question_result(pending) is not None:
                # It had already finished in Claude by itself; nothing is pressed.
                await self._dismiss_tty_prompt(
                    request_id,
                    DISMISS_RESOLVED_IN_TERMINAL,
                    trigger="delivery",
                    decision="completed_elsewhere",
                )
                return
            key = self._question_close_key(
                await self._capture_question_screen(), pending.get("questions")
            )
            if key is None:
                raise self._native_control_pending_error()
            await self._send_key(key)
            pending["closing_for_message"] = key
            pending["closing_monotonic"] = time.monotonic()
            # The card is no longer answerable: the key may already have closed it.
            await self._emit_native_control_state(request_id, pending)
            deadline = time.monotonic() + max(self._question_result_wait_s, 0.0)
            while not await self._settle_closing_question(request_id, pending, trigger="delivery"):
                if time.monotonic() >= deadline:
                    raise self._question_close_unconfirmed(request_id)
                await asyncio.sleep(self._menu_poll_step_s)
        finally:
            pending.pop("answer_in_flight", None)

    @staticmethod
    def _question_close_unconfirmed(request_id: str) -> QuestionCloseUnconfirmedError:
        return QuestionCloseUnconfirmedError(
            f"Claude has not yet confirmed closing question {request_id}; nothing was "
            "typed, so this message can be sent again"
        )

    async def _settle_closing_question(
        self, request_id: str, pending: dict[str, Any], *, trigger: str
    ) -> bool:
        """Close the card of a question a message closed, once Claude's record proves it.

        The proof is the tool's result. After Esc, Claude also ends its turn with no Stop
        hook, so the proof includes that turn's ``turn_duration``: the turn is closed here
        and the message starts the next one, never merged into the declined turn.
        """
        key = pending["closing_for_message"]
        result = await self._native_question_result(pending)
        if result is None:
            return False
        declined = key == "Escape" and result.get("is_error") and self._turn_active
        if declined and not result.get("turn_completed"):
            refreshed = await asyncio.to_thread(self._read_native_question_result, pending)
            if refreshed is None or not refreshed.get("turn_completed"):
                return False
        if self._pending_tty_prompts.get(request_id) is pending:
            how = "Esc" if key == "Escape" else _QUESTION_CHAT_ROW
            await self._dismiss_tty_prompt(
                request_id,
                pending.get("closing_reason") or DISMISS_CLOSED_FOR_MESSAGE,
                trigger=trigger,
                detail=pending.get("closing_detail")
                or f"closed so a message could be delivered ({how})",
            )
        if declined and self._turn_active:
            await self._finish_hook_turn(
                content="", reason="native_question_declined", is_error=True
            )
        return True

    async def _close_did_not_take(self, request_id: str, pending: dict[str, Any]) -> bool:
        """The closing key had no effect: the same menu is still up long after it.

        Then the card is the person's again (answerable, and a later message closes it
        anew); this is logged at error and counted. Before the result wait has passed,
        or on any other screen, the close stays pending.
        """
        pressed = pending.get("closing_monotonic")
        if not isinstance(pressed, float) or (
            time.monotonic() - pressed < self._question_result_wait_s
        ):
            return False
        screen = await self._capture_question_screen()
        if self._question_close_key(screen, pending.get("questions")) is None:
            return False
        key = pending.pop("closing_for_message")
        pending.pop("closing_monotonic", None)
        self._native_control_counts["question_close.not_taken"] += 1
        logger.error(
            "Question %s: %s did not close Claude's menu; the card can be answered again",
            request_id,
            key,
        )
        await self._emit_native_control_state(request_id, pending)
        return True

    @classmethod
    def _question_close_key(cls, screen: str, questions: object) -> str | None:
        """The key that closes this question menu as a person would, or None to refuse.

        A question page closes with its "Chat about this" row; the review page, which
        has none, with Esc. Anything else (another menu, a different question, a page
        whose Chat row is not on screen) gets no key.
        """
        if not isinstance(questions, list) or not screen:
            return None
        texts = {
            " ".join(q["question"].split())
            for q in questions
            if isinstance(q, dict) and isinstance(q.get("question"), str)
        }
        review = cls._review_entries(screen)
        if review is not None:
            ours = all(question in texts for question, _ in review[1])
            return "Escape" if ours else None
        if "Review your answers" in screen:
            return None
        for question in questions:
            if not isinstance(question, dict) or not isinstance(question.get("question"), str):
                return None
            if cls._question_page_matches(screen, cls._question_page_plan(question)):
                digit = cls._match_menu_digit(_QUESTION_CHAT_ROW, cls._menu_rows(screen))
                return str(digit) if digit is not None else None
        return None

    def _native_control_pending_error(self) -> NativeControlPendingError:
        request_id, pending = min(
            self._pending_tty_prompts.items(),
            key=lambda item: item[1].get("opened_monotonic") or 0.0,
        )
        view = self._native_control_view(request_id, pending)
        return NativeControlPendingError(
            f"Claude is waiting on a native control ({request_id}, {view['control_kind']}, "
            f"menu {view['menu_state']}); answer it, or dismiss it if it is no longer "
            "shown, before sending another message (nothing was typed)",
            control_request_id=request_id,
            control_kind=str(view["control_kind"]),
            opened_at=view["opened_at"],
            menu_state=view["menu_state"],
        )

    async def _finish_hook_turn(
        self,
        *,
        content: str,
        reason: str,
        is_error: bool = False,
    ) -> None:
        content = content.strip()
        # Twin guard: when the MessageDisplay hook already streamed this exact final message
        # mid-turn, re-emitting it here would append the same prose twice to the pending turn
        # (the reducer appends distinct segments; only an IDENTICAL trailing segment dedups,
        # and a tool frame may have landed in between). The result frame below still carries
        # the content either way.
        displayed = {self._normalize_prompt(t) for t in self._turn_displayed_texts}
        if content and self._normalize_prompt(content) not in displayed:
            await self._emit(
                {
                    "type": "assistant",
                    "message": {
                        "model": self._model or "interactive",
                        "content": [{"type": "text", "text": content}],
                    },
                    "metadata": {"source": "claude_hook"},
                }
            )
        result = {
            "type": "result",
            "result": content,
            "is_error": is_error,
            "stop_reason": reason,
            # BUG-2: estimate usage for a completed hook turn so message_count advances;
            # empty content keeps {} (no phantom +1).
            "modelUsage": (
                self._estimate_model_usage(
                    in_chars=len(self._turn_prompt_text),
                    out_chars=len(content),
                )
                if content
                else {}
            ),
            "metadata": self._closing_metadata(
                {"source": "claude_hook"}, agent_ended=reason in AGENT_ENDED_REASONS
            ),
        }
        self._last_result = result
        await self._emit(result)
        # The turn ended — resolve any TTY prompt still pending (answered in-terminal or moot) so a
        # remote client dismisses its card rather than stranding it.
        await self._clear_pending_tty_prompts("turn_ended")
        # …and flush any pasted message still awaiting its per-message UserPromptSubmit: the CLI
        # batches queued steers into ONE submission (or absorbs them silently mid-turn), so the
        # later ones never fire their own hook and their steering_state strands at "pending"
        # (the greyed "queued" bubble that never flips) even though the reply addressed them.
        await self._flush_stale_prompt_correlations("turn_ended")
        self._turn_active = False
        if self._turn_done is not None:
            self._turn_done.set()

    async def _flush_stale_prompt_correlations(self, reason: str) -> None:
        """Turn boundary: emit the consumed signal for every delivered message that never got
        its own UserPromptSubmit correlation, so a batched/silently-absorbed steer cannot stay
        'pending' after the turn that absorbed it ended. Uses the SAME event shape as the real
        UserPromptSubmit path, so the broker's existing _activate_user_turn flips the bubble."""
        if not self._pending_prompt_correlations:
            return
        stale = list(self._pending_prompt_correlations)
        self._pending_prompt_correlations.clear()
        for msg_id, request_id, norm in stale:
            if not (msg_id or request_id):
                continue
            event: dict[str, Any] = {
                "type": "terminal_prompt_submitted",
                "event_type": "claude.prompt.submitted",
                "prompt": norm,
                "metadata": {"source": "turn_boundary_flush", "reason": reason},
            }
            if msg_id:
                event["msg_id"] = msg_id
            if request_id:
                event["request_id"] = request_id
            await self._emit(event)

    @staticmethod
    def _stringify_hook_value(value: Any) -> str:
        if isinstance(value, str):
            return value
        try:
            return json.dumps(value, ensure_ascii=False, sort_keys=True)
        except TypeError:
            return str(value)

    def _restore_saved_conversation(self) -> None:
        """Load the conversation an earlier Claude of this session was having, if any.

        No file is the steady state of a session that has not talked yet. A file that
        cannot be read as one conversation is corrupt state and raises, naming the file.
        """
        path = self._conversation_state_path
        if not path.exists():
            return
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            native = str(uuid.UUID(str(saved["session_id"])))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(
                f"saved Claude conversation {path} cannot be read ({exc}); fix or delete it "
                "to start this session's Claude in a new conversation"
            ) from exc
        transcript = saved.get("transcript_path")
        self._claude_native_session_id = native
        self._conversation_transcript_path = transcript if isinstance(transcript, str) else None
        self._saved_conversation = (native, self._conversation_transcript_path)
        logger.info("tmux: session %s resumes Claude conversation %s", self._session_name, native)

    def _save_conversation(self, native: str, transcript_path: object) -> None:
        """Remember the main pane's conversation so a later Claude can resume it."""
        transcript = transcript_path if isinstance(transcript_path, str) else None
        if (native, transcript) == self._saved_conversation:
            return
        self._conversation_state_path.parent.mkdir(parents=True, exist_ok=True)
        write_private_file(
            self._conversation_state_path,
            json.dumps({"session_id": native, "transcript_path": transcript}),
        )
        self._conversation_transcript_path = transcript
        self._saved_conversation = (native, transcript)

    def _drop_vanished_conversation(self) -> None:
        """Start a new conversation when the saved one's transcript no longer exists.

        Claude deletes old transcripts itself (``cleanupPeriodDays``), and ``--resume``
        of a missing one exits the pane, so the session could never start again. Starting
        fresh loses nothing that still exists; it is counted and logged as degraded.
        """
        transcript = self._conversation_transcript_path
        if transcript is None or Path(transcript).exists():
            return
        record_degraded(
            "skuld.tmux.resume",
            f"session {self._session_name}: Claude conversation "
            f"{self._claude_native_session_id} has no transcript at {transcript}; "
            "starting a new conversation",
        )
        self._resume_session_id = None
        self._claude_native_session_id = None
        self._conversation_transcript_path = None
        self._saved_conversation = None
        self._conversation_state_path.unlink(missing_ok=True)

    async def _create_session(self) -> None:
        self._drop_vanished_conversation()
        env = self._spawn_env()
        self._prepare_claude_config(env)
        self._write_hook_settings()
        command = self._interactive_argv()
        logger.info("TmuxInteractiveTransport: starting %s", self._session_name)
        await self._run_tmux(
            "new-session",
            "-d",
            "-s",
            self._session_name,
            "-c",
            self.workspace_dir,
            "-n",
            "main",
            "-x",
            "200",
            "-y",
            "50",
            "--",
            *command,
            env=env,
        )
        # Record which broker this Claude reports to; a later broker adopts it only on match.
        await self._run_tmux(
            "set-option", "-t", self._session_name, HOOK_BINDING_OPTION, self._hook_binding()
        )

    async def _apply_tmux_options(self) -> None:
        for args in (
            ("set-option", "-t", self._session_name, "-g", "status", "off"),
            ("set-option", "-t", self._session_name, "-g", "history-limit", "50000"),
            ("set-option", "-t", self._session_name, "-g", "mouse", "on"),
            ("set-option", "-t", self._session_name, "-g", "remain-on-exit", "on"),
        ):
            await self._run_tmux(*args, check=False)

    def _interactive_argv(self) -> list[str]:
        cmd = ["claude"]
        if self._model:
            cmd.extend(["--model", self._model])
        if self._reasoning_effort:
            cmd.extend(["--effort", self._reasoning_effort])
        resume = self._claude_native_session_id or self._resume_session_id
        if resume:
            # Resume-aware restart: a fresh tmux launching ``claude --resume <id>`` replays the
            # prior conversation while re-writing the CURRENT broker port into the hook settings
            # (start() never resurrects an old tmux, so there is no stale-port baking). The
            # captured id comes first: it is the conversation this pane is having now.
            cmd.extend(["--resume", resume])
        if self._skip_permissions:
            cmd.extend(["--permission-mode", self._claude_permission_mode])
        if self._tool_policy is not None:
            cmd.extend(self._tool_policy.cli_args())
        if self._remote_control:
            rc_name = self._remote_control_name()
            cmd.extend(["--remote-control", rc_name])
            logger.info(
                "tmux: Remote Control enabled (name=%s) — session is also drivable from "
                "claude.ai/code + phone in parallel with the Volundr API",
                rc_name,
            )
        # Always: the overlay carries the bash-edit-diff choice (LEX-3019) whatever else.
        cmd.extend(["--settings", str(self._hook_settings_path)])
        appended_system_prompt = self._composed_system_prompt()
        if appended_system_prompt:
            cmd.extend(["--append-system-prompt", appended_system_prompt])
        mcp_config = self._mcp_config_argument()
        if mcp_config:
            cmd.extend(["--mcp-config", mcp_config])
        for plugin_dir in self._session_tools.claude_plugin_dirs if self._session_tools else ():
            cmd.extend(["--plugin-dir", str(plugin_dir)])
        if self._agent_teams:
            cmd.extend(["--teammate-mode", "tmux"])
        return cmd

    def _mcp_config_argument(self) -> str | None:
        """A 0600 config file path with SessionTools; inline JSON otherwise (legacy)."""
        if self._session_tools is None:
            return self._mcp_config
        path = self._session_tools.write_claude_mcp_config(
            build_claude_mcp_payload(self._raw_mcp_servers)
        )
        return str(path) if path else None

    def _composed_system_prompt(self) -> str:
        """Append capability help and session-supplied instructions, not workflow policy."""
        parts: list[str] = []
        if self._steering_instructions_enabled:
            parts.append(_STEERING_INPUT_INSTRUCTION)
        # Always advertise the session capabilities (present-file, and the Forge notify MCP and
        # forge-describe when the broker injected it) so any Forge agent can hand the user a
        # file, ping them and say what it is doing. The fallback names present-file only:
        # without SessionTools there is no broker loopback for forge-describe to reach.
        if self._session_tools is not None:
            parts.append(self._session_tools.instructions)
        else:
            parts.append(_PRESENT_FILE_INSTRUCTION)
        if self._system_prompt:
            parts.append(self._system_prompt)
        return "\n\n".join(parts)

    def _remote_control_name(self) -> str:
        """Label shown in the claude.ai/code + phone session list. Prefer the friendly
        Forge session name the broker exports; fall back to the session id."""
        raw = os.environ.get("SKULD__SESSION__NAME", "").strip() or self._forge_session_id
        return self._safe_name(raw)[:60]

    def _write_hook_settings(self) -> None:
        # tmux_bash_edit_diff (LEX-3019): off, Claude Code keeps no diff of the files a
        # Bash command changed in its session log, so ``mv`` of a secret file leaves no
        # copy of its text there. The env var in _spawn_env makes the same choice.
        settings: dict[str, Any] = {"bashEditDiffEnabled": self._bash_edit_diff}
        if self._skip_permissions:
            # Session settings belong in the CLI overlay: user settings can be
            # symlinked to a read-only Kubernetes credential projection.
            settings["skipDangerousModePermissionPrompt"] = True
        if self._hook_events_enabled and self._sdk_port:
            events = list(_CLAUDE_HOOK_EVENTS)
            if self._message_display_hook_enabled:
                events.extend(_OPTIONAL_HIGH_VOLUME_HOOK_EVENTS)
            hook: dict[str, Any] = {
                "type": "http",
                "url": f"http://127.0.0.1:{self._sdk_port}/api/claude/hooks",
                "timeout": 5,
            }
            if self._session_tools is not None and self._session_tools.loopback_authorization:
                # Claude HTTP hooks send literal headers; the broker requires its secret.
                hook["headers"] = {"Authorization": self._session_tools.loopback_authorization}
            settings["hooks"] = {event: [{"matcher": "", "hooks": [hook]}] for event in events}
        if self._secret_file_guard:
            hooks = settings.setdefault("hooks", {})
            hooks.setdefault("PreToolUse", []).insert(0, secret_file_guard_hook())
        content = json.dumps(settings, indent=2, sort_keys=True) + "\n"
        self._hook_settings_path.parent.mkdir(parents=True, exist_ok=True)
        write_private_file(self._hook_settings_path, content)

    def _spawn_env(self) -> dict[str, str]:
        env = claude_spawn_env(
            claude_auth=self._claude_auth_mode,
            claude_oauth_token_file=self._claude_oauth_token_file,
            gateway_url=self._model_gateway_url,
            gateway_token=self._model_gateway_token,
        )
        env["TERM"] = env.get("TERM") or "xterm-256color"
        if self._agent_teams:
            env["CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS"] = "1"
        # Wins over every settings source, so an inherited value cannot turn it back on.
        env["CLAUDE_CODE_BASH_EDIT_DIFF"] = "1" if self._bash_edit_diff else "0"
        if not self._prompt_suggestions:
            # tmux_prompt_suggestions (LEX-2026): this CLI only, never the shared settings.
            env["CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION"] = "0"
        _, shim_env = ensure_codex_tool_shims(
            self.workspace_dir,
            session_env=self._session_tools.env if self._session_tools else None,
        )
        env.update(shim_env)
        return env

    @staticmethod
    def _claude_config_path(env: dict[str, str]) -> Path:
        """The CLI's user config file: ``$CLAUDE_CONFIG_DIR/.claude.json`` when the
        directory is set (the session image sets it), else ``~/.claude.json``."""
        config_dir = env.get("CLAUDE_CONFIG_DIR", "").strip()
        if config_dir:
            return Path(config_dir) / ".claude.json"
        home = env.get("HOME", "").strip()
        return (Path(home) if home else Path.home()) / ".claude.json"

    def _prepare_claude_config(self, env: dict[str, str]) -> None:
        """Answer the CLI's first-run dialogs ahead of time.

        A session sandbox starts with no CLI state, and the interactive REPL
        then walks through onboarding (theme, then a login picker that does
        not count the OAuth token in the environment as a login), the
        workspace trust question, and the bypass-permissions notice. Nobody
        is at that keyboard; the broker is. So the answers a sandboxed session
        implies are written into the config the CLI reads before it starts:
        onboarding done, this workspace trusted, and the permission mode the
        session was configured with acknowledged.
        """
        config_path = self._claude_config_path(env)
        config: dict[str, Any] = {}
        if config_path.exists():
            config = json.loads(config_path.read_text(encoding="utf-8"))
        before = json.dumps(config, sort_keys=True)
        config["hasCompletedOnboarding"] = True
        config.setdefault("theme", "dark")
        projects = config.setdefault("projects", {})
        # The CLI looks its folder up by real path. On a Mac /var is a link to
        # /private/var, so the path as configured is never found there.
        project = projects.setdefault(os.path.realpath(self.workspace_dir), {})
        project["hasTrustDialogAccepted"] = True
        if json.dumps(config, sort_keys=True) != before:
            config_path.parent.mkdir(parents=True, exist_ok=True)
            _replace_text_atomically(config_path, json.dumps(config, indent=2))
            logger.info("tmux: prepared Claude CLI config at %s (onboarding, trust)", config_path)

    async def _emit_system_init(self) -> None:
        await self._emit(
            {
                "type": "system",
                "subtype": "init",
                "session_id": self._session_name,
                "message": {"model": self._model or "interactive"},
                "build": build_info(),
                "slash_commands": list(_BUILT_IN_SLASH_COMMANDS),
                "terminal": {
                    "transport": "tmux_interactive",
                    "session_name": self._session_name,
                    "socket_path": str(self._socket_path),
                    "hook_endpoint": (
                        f"http://127.0.0.1:{self._sdk_port}/api/claude/hooks"
                        if self._sdk_port
                        else None
                    ),
                },
            }
        )

    async def _watch_panes(self) -> None:
        try:
            while self._alive:
                await self._refresh_panes(emit_events=True)
                await asyncio.sleep(self._pane_poll_interval_s)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Tmux pane watcher failed", exc_info=True)

    async def _refresh_panes(self, *, emit_events: bool) -> None:
        result = await self._run_tmux(
            "list-panes",
            "-t",
            self._session_name,
            "-F",
            (
                "#{pane_id}\t#{pane_index}\t#{window_name}\t#{pane_active}\t"
                "#{pane_current_command}\t#{pane_width}\t#{pane_height}\t"
                "#{cursor_x}\t#{cursor_y}\t#{pane_dead}\t#{pane_dead_status}\t#{pane_title}"
            ),
            check=False,
        )
        if result.returncode != 0:
            # The tmux session is gone (panes can't be listed) — the CLI is dead.
            # Emit a one-shot transport_stopped so the broker can report the
            # ``stopped`` activity_state (clients otherwise see the last live
            # state frozen forever). Guard on the True→False edge so the polling
            # watcher fires it exactly once.
            was_alive = self._alive
            self._alive = False
            if was_alive and emit_events:
                with suppress(Exception):
                    await self._emit({"type": "transport_stopped", "reason": "tmux_session_gone"})
            return

        seen: set[str] = set()
        for line in result.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) < 5:
                continue
            pane_id, pane_index, window_name, pane_active, current_command = parts[:5]
            width = self._coerce_int(parts[5] if len(parts) > 5 else None, 200)
            height = self._coerce_int(parts[6] if len(parts) > 6 else None, 50)
            cursor_x = self._coerce_int(parts[7] if len(parts) > 7 else None, 0)
            cursor_y = self._coerce_int(parts[8] if len(parts) > 8 else None, 0)
            pane_dead = (parts[9].strip() if len(parts) > 9 else "") == "1"
            dead_status = parts[10].strip() if len(parts) > 10 else ""
            # pane_title is last so an (unlikely) embedded tab is recovered intact.
            pane_title = "\t".join(parts[11:]).strip() if len(parts) > 11 else ""
            if self._primary_pane_id is None and window_name == "main" and pane_index == "0":
                self._primary_pane_id = pane_id

            # The PRIMARY pane is Claude itself: dead means the session is dead, whatever
            # its teammates do. Report it once so the broker can stop instead of serving a
            # corpse as "running" (LEX-1699: ios-speaker-bargein, 8 h on 2026-10-30).
            if pane_dead and pane_id == self._primary_pane_id:
                was_alive = self._alive
                self._alive = False
                if was_alive and emit_events:
                    logger.error(
                        "tmux session %s: Claude's pane exited (status %s); stopping",
                        self._session_name,
                        dead_status or "unknown",
                    )
                    with suppress(Exception):
                        await self._emit(
                            {
                                "type": "transport_stopped",
                                "reason": "claude_exited",
                                "exit_status": dead_status or None,
                            }
                        )
                await self._evict_pane(pane_id, window_name=window_name, emit_events=emit_events)
                continue

            # DEAD pane: a corpse left listed by `remain-on-exit on` (kept for the primary REPL's
            # crash forensics). It never vanishes from `list-panes`, so the disappearance sweep
            # below would never fire — treat a dead pane as CLOSED here: evict tracking + emit close
            # event ONCE. A pane that is already dead the first time we see it was never registered,
            # so _evict_pane simply no-ops (no phantom open, no owed close).
            if pane_dead:
                await self._evict_pane(pane_id, window_name=window_name, emit_events=emit_events)
                continue

            seen.add(pane_id)
            existing = self._panes.get(pane_id)
            is_new = existing is None
            # `--agent-name` is immutable per pane, so resolve it once (a targeted tmux query, kept
            # off the multi-line `list-panes` format) and carry it forward on later polls.
            agent_name = (
                await self._resolve_pane_agent_name(pane_id) if is_new else existing.agent_name
            )
            pane = _PaneState(
                pane_id=pane_id,
                pane_index=pane_index,
                window_name=window_name,
                active=pane_active == "1",
                current_command=current_command,
                width=width,
                height=height,
                cursor_x=cursor_x,
                cursor_y=cursor_y,
                log_path=self._pane_log_path(pane_id),
                pane_title=pane_title,
                agent_name=agent_name,
            )
            self._panes[pane_id] = pane
            if is_new:
                await self._start_pipe_for_pane(pane)
                if emit_events:
                    await self._emit_pane_opened(pane)

        for pane_id in set(self._panes) - seen:
            await self._evict_pane(pane_id, emit_events=emit_events)

    async def _resolve_pane_agent_name(self, pane_id: str) -> str:
        """Read the pane's `--agent-name` from its start command (agent-teams teammates only).

        Queried per-pane via ``display-message`` rather than folded into the ``list-panes`` format:
        the PRIMARY pane's start command carries a multi-line ``--append-system-prompt`` that would
        corrupt the line-delimited format, whereas a targeted read is single-value and safe. A pane
        with no ``--agent-name`` (the primary, or a manual shell split) returns ``""``."""
        result = await self._run_tmux(
            "display-message",
            "-p",
            "-t",
            pane_id,
            "#{pane_start_command}",
            check=False,
        )
        if result.returncode != 0:
            return ""
        return self._parse_agent_name(result.stdout)

    @staticmethod
    def _parse_agent_name(start_command: str) -> str:
        """Extract the value of ``--agent-name <name>`` from a pane start command, else ``""``."""
        match = re.search(r"--agent-name[=\s]+(\S+)", start_command or "")
        return match.group(1).strip("\"'") if match else ""

    async def _evict_pane(
        self, pane_id: str, *, window_name: str | None = None, emit_events: bool
    ) -> None:
        """Stop tracking a pane and emit a single ``terminal_pane_closed``. Shared by the two ways a
        pane leaves: it VANISHED from ``list-panes`` (normal close), or it went DEAD-but-listed
        under ``remain-on-exit``. A never-registered pane no-ops, so a dead pane we never opened
        stays unregistered and owes no close event."""
        pane = self._panes.pop(pane_id, None)
        if pane is None:
            return
        task = self._tail_tasks.pop(pane_id, None)
        if task is not None:
            task.cancel()
        frame_task = self._frame_tasks.pop(pane_id, None)
        if frame_task is not None:
            frame_task.cancel()
        self._last_frame_signature.pop(pane_id, None)
        self._pane_sequences.pop(pane_id, None)
        if emit_events:
            await self._emit(
                {
                    "type": "terminal_pane_closed",
                    "pane_id": pane_id,
                    "window_name": window_name if window_name is not None else pane.window_name,
                }
            )
            # Belt-and-suspenders teammate eviction: a teammate pane (identified by --agent-name)
            # that dies or vanishes emits an explicit `stopped` agent_update so a LIVE client drops
            # it immediately. terminal_pane_closed alone only makes the broker pop the registry row
            # SILENTLY, so a connected client would keep showing the corpse until its next reconnect
            # / REST poll. Pairs with the TeammateIdle finish signal: whichever fires first evicts.
            if pane.agent_name:
                await self._emit_agent_update(
                    {
                        "id": pane_id,
                        "kind": "teammate",
                        "name": pane.agent_name,
                        "status": "done",
                    },
                    action="stopped",
                )

    async def _start_pipe_for_pane(self, pane: _PaneState) -> None:
        pane.log_path.parent.mkdir(parents=True, exist_ok=True)
        pane.log_path.touch(exist_ok=True)
        await self._run_tmux("pipe-pane", "-t", pane.pane_id, check=False)
        await self._run_tmux(
            "pipe-pane",
            "-t",
            pane.pane_id,
            f"cat >> {shlex.quote(str(pane.log_path))}",
            check=False,
        )
        await self._emit_pane_frame(pane, event_type="terminal_snapshot", force=True)
        task = asyncio.create_task(
            self._tail_pane_log(pane),
            name=f"tmux-pane-tail-{self._session_name}-{pane.pane_id}",
        )
        self._tail_tasks[pane.pane_id] = task

    async def _tail_pane_log(self, pane: _PaneState) -> None:
        try:
            with pane.log_path.open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                while self._alive and pane.pane_id in self._panes:
                    chunk = handle.read(8192)
                    if not chunk:
                        await asyncio.sleep(0.1)
                        continue
                    await self._handle_pane_output(pane, chunk)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Pane tail failed for %s", pane.pane_id, exc_info=True)

    async def _handle_pane_output(self, pane: _PaneState, chunk: bytes | str) -> None:
        text = chunk.decode("utf-8", errors="replace") if isinstance(chunk, bytes) else chunk
        if not text:
            return
        if self._turn_active:
            self._turn_last_output_at = time.monotonic()
        if self._emit_raw_terminal_output:
            await self._emit(
                {
                    "type": "terminal_output",
                    "event_type": "terminal.output.raw",
                    "pane_id": pane.pane_id,
                    "pane_index": pane.pane_index,
                    "window_name": pane.window_name,
                    "data": text,
                    "encoding": "utf-8",
                    "stream": "stdout",
                    "raw": True,
                    "ts": time.time(),
                }
            )
        self._schedule_pane_frame(pane)

    def _schedule_pane_frame(self, pane: _PaneState) -> None:
        if pane.pane_id in self._frame_tasks and not self._frame_tasks[pane.pane_id].done():
            return

        async def _delayed_emit() -> None:
            try:
                await asyncio.sleep(self._frame_interval_s)
                latest = self._panes.get(pane.pane_id, pane)
                await self._emit_pane_frame(latest, event_type="terminal_frame")
            finally:
                self._frame_tasks.pop(pane.pane_id, None)

        self._frame_tasks[pane.pane_id] = asyncio.create_task(
            _delayed_emit(),
            name=f"tmux-pane-frame-{self._session_name}-{pane.pane_id}",
        )

    async def _emit_pane_frame(
        self,
        pane: _PaneState,
        *,
        event_type: str,
        force: bool = False,
    ) -> dict | None:
        frame = await self._capture_pane_frame(pane)
        if frame is None:
            return None
        signature = frame["text"]
        if not force and self._last_frame_signature.get(pane.pane_id) == signature:
            return frame
        self._last_frame_signature[pane.pane_id] = signature
        await self._emit(frame | {"type": event_type})
        if self._turn_active and pane.active and not self._hook_events_enabled:
            await self._maybe_emit_clean_turn_delta(frame["rows"])
        return frame

    async def _capture_pane_frame(self, pane: _PaneState) -> dict | None:
        start = f"-{max(pane.height - 1, 0)}"
        snapshot = await self._run_tmux(
            "capture-pane",
            "-p",
            "-S",
            start,
            "-t",
            pane.pane_id,
            check=False,
        )
        if snapshot.returncode != 0:
            return None
        rows = self._normalize_terminal_rows(snapshot.stdout)
        self._observe_footer(
            pane.pane_id, self._normalize_terminal_rows(_without_side_panel(snapshot.stdout))
        )
        seq = self._pane_sequences.get(pane.pane_id, 0) + 1
        self._pane_sequences[pane.pane_id] = seq
        return {
            "event_type": "terminal.frame",
            "pane_id": pane.pane_id,
            "pane_index": pane.pane_index,
            "window_name": pane.window_name,
            "active": pane.active,
            "current_command": pane.current_command,
            "cols": pane.width,
            "rows_count": pane.height,
            "cursor": {"x": pane.cursor_x, "y": pane.cursor_y},
            "rows": rows,
            "text": "\n".join(rows).rstrip(),
            "seq": seq,
            "encoding": "utf-8",
            "raw": False,
            "ts": time.time(),
        }

    async def _emit_synthetic_delta(self, text: str) -> None:
        self._turn_last_output_at = time.monotonic()
        if not self._turn_stream_started:
            self._turn_stream_started = True
            await self._emit(
                {
                    "type": "assistant",
                    "message": {
                        "model": self._model or "interactive",
                        "content": [],
                    },
                    "metadata": {"source": "tmux_interactive"},
                }
            )
            await self._emit(
                {
                    "type": "content_block_start",
                    "content_block": {"type": "text"},
                    "metadata": {"source": "tmux_interactive"},
                }
            )
        self._turn_buffer.append(text)
        await self._emit(
            {
                "type": "content_block_delta",
                "delta": {"type": "text_delta", "text": text},
                "metadata": {"source": "tmux_interactive"},
            }
        )

    async def _maybe_emit_clean_turn_delta(self, rows: list[str]) -> None:
        clean = self._extract_assistant_response(rows)
        if not clean:
            return
        previous = self._turn_last_clean_text
        self._turn_last_clean_text = clean
        if clean == previous:
            return
        if not previous:
            delta = clean
        elif clean.startswith(previous):
            delta = clean[len(previous) :]
        else:
            prefix_len = self._common_prefix_len(previous, clean)
            # Terminal reflow can rewrite visible rows. Only stream the suffix
            # when the new frame mostly preserves what the browser already saw;
            # the final result event still replaces the message with clean text.
            if prefix_len < max(12, int(len(previous) * 0.8)):
                return
            delta = clean[prefix_len:]
        if delta:
            await self._emit_synthetic_delta(delta)

    async def _watch_turn_completion(self, done: asyncio.Event) -> None:
        # A turn lasts as long as Claude works on it: there is no clock on it. What this
        # watches for is a completion signal that never comes (a Stop the transport could
        # not attribute, a main agent idle while background agents run): the terminal
        # shows Claude idle, yet the turn is still open. Time a human spends on a pending
        # question or permission is not idle time: the native CLI is blocked on its menu,
        # and ending the turn would drop the only answerable record of that menu.
        #
        # The footer is read from the frames the pane already produces as it repaints;
        # only a pane that has stayed quiet for a whole grace period is captured again.
        try:
            while not done.is_set():
                now = time.monotonic()
                if self._pending_tty_prompts:
                    self._pane_idle_since = None
                    await asyncio.sleep(0.2)
                    continue
                if not self._hook_events_enabled:
                    if self._turn_last_output_at is not None:
                        if now - self._turn_last_output_at >= self._turn_idle_timeout_s:
                            await self._finish_synthetic_turn(reason="terminal_idle")
                            return
                    elif now - self._turn_started_at >= self._turn_no_output_timeout_s:
                        await self._finish_synthetic_turn(reason="no_terminal_output")
                        return
                idle_since = self._pane_idle_since
                if idle_since is not None and now - idle_since >= self._stop_grace_s:
                    await self._finish_unsignalled_turn(idle_for=now - idle_since)
                    return
                if now - max(self._turn_started_at, self._pane_seen_at) >= self._stop_grace_s:
                    await self._read_footer()
                await asyncio.sleep(0.2)
        except asyncio.CancelledError:
            raise

    def _observe_footer(self, pane_id: str, rows: list[str]) -> None:
        """Record whether the main pane's footer says a turn is in progress."""
        if pane_id != self._target_pane(None):
            return
        now = time.monotonic()
        self._pane_seen_at = now
        footer = [row for row in rows if row.strip()][-_FOOTER_ROWS:]
        if any(_WORKING_FOOTER in row.lower() for row in footer):
            self._pane_idle_since = None
            return
        if self._pane_idle_since is None:
            self._pane_idle_since = now

    async def _read_footer(self) -> None:
        """Read the main pane once, when it has produced no frame for a grace period.

        A capture that fails says nothing about Claude, so it is not taken as idle: the
        turn stays open, and a session whose tmux is gone ends through the process-exit
        path.
        """
        target = self._target_pane(None)
        self._pane_seen_at = time.monotonic()
        result = await self._run_tmux("capture-pane", "-p", "-t", target, check=False)
        if result.returncode != 0:
            logger.error(
                "tmux capture-pane failed (rc=%s) while checking whether Claude is still "
                "working; keeping the turn open: %s",
                result.returncode,
                (result.stderr or "").strip(),
            )
            return
        rows = self._normalize_terminal_rows(_without_side_panel(result.stdout or ""))
        self._observe_footer(target, rows)

    def _estimate_model_usage(self, *, in_chars: int, out_chars: int) -> dict:
        """BUG-2: best-effort token estimate so a COMPLETED tmux turn advances
        ``message_count`` via the broker's ``/usage`` path (which early-returns on an empty
        ``modelUsage``). ``outputTokens`` is the load-bearing ``> 0`` value; ``inputTokens``
        is best-effort and never gates the ``+1``. Mirrors the Grok transport's estimate."""
        chars_per_token = 4
        model_id = self._model or "interactive"
        return {
            model_id: {
                "inputTokens": max(1, in_chars // chars_per_token),
                "outputTokens": max(1, out_chars // chars_per_token),
                "cacheReadInputTokens": 0,
                "cacheCreationInputTokens": 0,
            }
        }

    async def _report_missing_stop(self, *, idle_for: float, had_text: bool) -> None:
        """Make a turn ended without its completion signal loud: counted, logged at error
        level and recorded as a durable system frame.

        Claude is idle, so the agent did not fail and the turn is not marked as an error;
        what failed is the signal, which is why it is counted.
        """
        record_degraded(
            STOP_MISSING_PATH,
            f"Claude has shown idle for {idle_for:.1f} s with no Stop for this turn; ending "
            f"it from the terminal. {STOP_GRACE_SECONDS_ENV} sets how long to wait first.",
        )
        await self._emit(
            {
                "type": "system",
                "subtype": STOP_MISSING_SUBTYPE,
                "knob": STOP_GRACE_SECONDS_ENV,
                "stop_grace_seconds": self._stop_grace_s,
                "idle_seconds": round(idle_for, 1),
                "had_text": had_text,
                "metadata": {"source": "tmux_interactive"},
            }
        )

    def _displayed_turn_text(self) -> str:
        """The last message this turn displayed (or is still flushing), if any."""
        pending = [text.strip() for text in self._display_msg_buffers.values() if text.strip()]
        if pending:
            return pending[-1]
        displayed = [text.strip() for text in self._turn_displayed_texts if text.strip()]
        return displayed[-1] if displayed else ""

    async def _finish_unsignalled_turn(self, *, idle_for: float) -> None:
        """End a turn Claude is idle on but never signalled, keeping its text.

        The turn ends with the last message it displayed, or else what the terminal shows,
        never with an empty error that replaces the agent's reply.
        """
        if not self._turn_active:
            return
        if not self._hook_events_enabled:
            content = (await self._capture_turn_text()) or self._turn_last_clean_text
            await self._report_missing_stop(idle_for=idle_for, had_text=bool(content))
            await self._finish_synthetic_turn(reason=STOP_MISSING_REASON)
            return
        content = (
            self._displayed_turn_text()
            or await self._capture_turn_text()
            or self._turn_last_clean_text
        )
        await self._report_missing_stop(idle_for=idle_for, had_text=bool(content))
        await self._finish_hook_turn(content=content, reason=STOP_MISSING_REASON)

    async def _finish_synthetic_turn(self, *, reason: str, is_error: bool = False) -> None:
        if not self._turn_active:
            return
        content = (await self._capture_turn_text()) or self._turn_last_clean_text
        if not content:
            content = "".join(self._turn_buffer).strip()
        if self._turn_stream_started:
            await self._emit(
                {
                    "type": "content_block_stop",
                    "metadata": {"source": "tmux_interactive"},
                }
            )
        result = {
            "type": "result",
            "result": content,
            "is_error": is_error,
            "stop_reason": reason,
            # BUG-2: empty content -> {} keeps _report_usage's early-return (no phantom +1);
            # real content -> estimated usage so a completed tmux turn advances message_count.
            "modelUsage": (
                self._estimate_model_usage(
                    in_chars=len(self._turn_prompt_text),
                    out_chars=len(content),
                )
                if content
                else {}
            ),
            "metadata": self._closing_metadata({"source": "tmux_interactive"}, agent_ended=False),
        }
        self._last_result = result
        await self._emit(result)
        # The turn ended — resolve any TTY prompt still pending (answered in-terminal or moot) so a
        # remote client dismisses its card rather than stranding it.
        await self._clear_pending_tty_prompts("turn_ended")
        # …and flush any pasted message still awaiting its per-message UserPromptSubmit: the CLI
        # batches queued steers into ONE submission (or absorbs them silently mid-turn), so the
        # later ones never fire their own hook and their steering_state strands at "pending"
        # (the greyed "queued" bubble that never flips) even though the reply addressed them.
        await self._flush_stale_prompt_correlations("turn_ended")
        self._turn_active = False
        if self._turn_done is not None:
            self._turn_done.set()

    async def _capture_turn_text(self) -> str:
        pane = None
        for candidate in self._panes.values():
            if candidate.active:
                pane = candidate
                break
        if pane is None and self._panes:
            pane = next(iter(self._panes.values()))
        if pane is None:
            return ""
        frame = await self._emit_pane_frame(pane, event_type="terminal_frame", force=True)
        if not frame:
            return ""
        return self._extract_assistant_response(frame["rows"])

    async def _paste_text(
        self,
        text: str,
        *,
        enter: bool,
        pane_id: str | None = None,
    ) -> None:
        text = text.replace("\r", "")
        target = self._target_pane(pane_id)
        buffer_name = f"skuld-{uuid.uuid4().hex}"
        input_path = self._runtime_dir / f"input-{uuid.uuid4().hex}.txt"
        input_path.write_text(text, encoding="utf-8")
        try:
            await self._run_tmux("load-buffer", "-b", buffer_name, str(input_path))
            await self._run_tmux("paste-buffer", "-p", "-t", target, "-b", buffer_name)
        finally:
            await self._run_tmux("delete-buffer", "-b", buffer_name, check=False)
            with suppress(OSError):
                input_path.unlink()
        await self._emit(
            {
                "type": "terminal_input_sent",
                "event_type": "terminal.input",
                "pane_id": target,
                "bytes": len(text.encode("utf-8")),
                "enter": enter,
            }
        )
        if enter:
            await self._send_key("Enter", pane_id=target)
            # Fire-and-forget: the confirm loop must not delay send_message's return (the
            # send is non-blocking by contract) nor hold the send lock through its backoff.
            task = asyncio.create_task(
                self._confirm_submit(text, target),
                name=f"tmux-confirm-submit-{self._session_name}",
            )
            self._confirm_submit_tasks.add(task)
            task.add_done_callback(self._confirm_submit_tasks.discard)

    # Backoff schedule for re-pressing Enter while the composer still holds the pasted text.
    # The first check settles 0.25s after Enter (immediate captures still show the pre-submit
    # composer); the total budget stays well inside _deliver_timeout_s AND the 0.5s
    # send-is-non-blocking contract only pays the first hop (a cleared composer exits the loop).
    _SUBMIT_RETRY_DELAYS_S = (0.25, 0.6, 1.2)

    def _cancel_submit_confirmations(self) -> None:
        # The hook precedes the rendered menu. An Enter retry during that window
        # is buffered by the TTY and answers the upcoming question with its default.
        for task in list(self._confirm_submit_tasks):
            task.cancel()

    async def _confirm_submit(self, text: str, target: str) -> None:
        """Re-press Enter (bounded) while the pasted text still sits in the composer.

        A paste into a BUSY TUI (mid-turn steering) can race the Enter keystroke: the CLI
        is still processing the bracketed paste when Enter lands, so the message stays
        TYPED in the input box but never submits — the "first message goes through, later
        steers hang as sent-but-pending" wedge (the paste returned OK, the broker acked
        user_delivered, but UserPromptSubmit never fires and steering_state sticks at
        pending). Submission is confirmed by the composer CLEARING (our text tail leaves
        the bottom rows); while it hasn't, Enter is re-pressed with backoff. Guards:
        an extra Enter on an empty/cleared composer is a no-op, we only retry while OUR
        text is still visibly sitting in the input region, and we never press Enter when
        an interactive selection menu is open (it would answer the menu).
        """
        if not self._normalize_prompt(text):
            return
        for delay in self._SUBMIT_RETRY_DELAYS_S:
            await asyncio.sleep(delay)
            if self._pending_tty_prompts:
                return
            state = await self._composer_state(text, target)
            if state != "holds":
                return
            logger.warning(
                "tmux deliver: composer still holds the message %.1fs after Enter — re-pressing",
                delay,
            )
            await self._send_key("Enter", pane_id=target)
        if await self._composer_state(text, target) == "holds":
            logger.error(
                "tmux deliver: message may not have submitted — composer still shows it "
                "after %d Enter retries",
                len(self._SUBMIT_RETRY_DELAYS_S),
            )

    async def _composer_state(self, text: str, target: str) -> str:
        """One bottom-of-pane observation: 'holds' when the tail of ``text`` (the message
        we pasted) is still visible in the input region and no selection menu is open;
        'menu' when a menu row is visible (never press Enter into it); 'clear' otherwise
        (submitted / can't tell).

        A message can itself look like a menu ("1. Sand the faces" sits in the composer
        as "❯ 1. Sand the faces"). A numbered row is our own text only when it is part
        of the message and does not render below the message's tail; a menu opened
        after the message renders below it, and any other numbered row is a menu.

        Claude Code v2.1.x echoes the just-submitted turn back into the transcript with
        the same "❯ " prefix the live composer uses (see `_is_prompt_row`), so our own
        text tail can stay *visible* a few rows up long after the composer itself is
        empty. A plain substring search over the whole snapshot can't tell "still typed"
        from "already submitted and echoed back" apart — that used to spin Enter retries
        against a message Claude had already consumed (composer-still-holds false
        positive). The two are told apart by what renders *after* the row(s) our text
        tail lives in: nothing but blank lines / dividers / the status footer means it's
        still the live composer; anything that looks like new turn activity (an
        assistant row, a tool-call summary, the thinking spinner) means Claude has moved
        on and this occurrence is history, not the input box.
        """
        snapshot = await self._run_tmux(
            "capture-pane", "-p", "-S", "-12", "-t", target, check=False
        )
        if snapshot.returncode != 0:
            return "clear"
        rows = self._normalize_terminal_rows(snapshot.stdout)
        numbered = [i for i, row in enumerate(rows) if _MENU_ROW_RE.match(row)]
        message = self._normalize_prompt(text)
        needle = message[-60:]
        non_blank = [
            (i, n) for i, n in ((i, self._normalize_prompt(r)) for i, r in enumerate(rows)) if n
        ]
        joined = " ".join(n for _, n in non_blank)
        pos = joined.rfind(needle) if needle else -1  # most recent (bottom-most) wins
        if pos == -1:
            return "menu" if numbered else "clear"
        end_offset = pos + len(needle)
        cumulative = 0
        end_row = len(non_blank) - 1
        for idx, (_, row) in enumerate(non_blank):
            cumulative += len(row)
            if cumulative + idx >= end_offset:
                end_row = idx
                break
        tail_line = non_blank[end_row][0]
        for i in numbered:
            own = self._normalize_prompt(rows[i]).lstrip("❯>").strip()
            if i > tail_line or own not in message:
                return "menu"
        trailing = [row for _, row in non_blank[end_row + 1 :]]
        if any(not self._is_terminal_chrome_row(row) for row in trailing):
            return "clear"
        return "holds"

    async def _send_key(self, key: str, *, pane_id: str | None = None) -> None:
        target = self._target_pane(pane_id)
        await self._run_tmux("send-keys", "-t", target, key)
        await self._emit(
            {
                "type": "terminal_key_sent",
                "event_type": "terminal.key",
                "pane_id": target,
                "key": key,
            }
        )

    async def _send_slash_command(
        self,
        command: str,
        *,
        arguments: str = "",
        pane_id: str | None = None,
    ) -> None:
        text = command.strip()
        if not text:
            return
        if not text.startswith("/"):
            text = f"/{text}"
        arguments = arguments.strip()
        if arguments:
            text = f"{text} {arguments}"
        await self._paste_text(text, enter=True, pane_id=pane_id)
        await self._emit(
            {
                "type": "slash_command_sent",
                "event_type": "slash.command.sent",
                "command": text.split(maxsplit=1)[0],
                "input": text,
                "pane_id": self._target_pane(pane_id),
            }
        )

    async def _discover_slash_commands_from_terminal(self) -> list[dict]:
        # Never type the discovery probe (Escape / C-u / "/" / many Down keys) into a
        # still-booting Claude REPL — that corrupts the fresh session (garbled startup,
        # swallowed initial messages). Wait (bounded) for the input prompt
        # to render first, exactly like the seed-prompt delivery does.
        await self._wait_for_repl_ready()
        target = self._target_pane(None)
        captures: list[str] = []
        try:
            await self._send_key_raw("Escape", pane_id=target)
            await asyncio.sleep(0.05)
            await self._send_key_raw("C-u", pane_id=target)
            await asyncio.sleep(0.05)
            await self._send_key_raw("/", pane_id=target)
            await asyncio.sleep(0.25)
            for _ in range(12):
                result = await self._run_tmux(
                    "capture-pane",
                    "-t",
                    target,
                    "-p",
                    "-S",
                    "-200",
                )
                captures.append(result.stdout)
                for _ in range(10):
                    await self._send_key_raw("Down", pane_id=target)
                await asyncio.sleep(0.05)
        finally:
            with suppress(Exception):
                await self._send_key_raw("Escape", pane_id=target)
                # Claude handles menu dismissal asynchronously. Without a render
                # tick, the menu consumes C-u and leaves '/' in the next prompt.
                await asyncio.sleep(self._menu_poll_step_s)
                await self._send_key_raw("C-u", pane_id=target)

        commands: list[dict] = []
        seen: set[str] = set()
        for capture in captures:
            for item in self._parse_slash_command_menu(capture):
                if item["name"] in seen:
                    continue
                seen.add(item["name"])
                commands.append(item)
        return commands

    async def _send_key_raw(self, key: str, *, pane_id: str | None = None) -> None:
        await self._run_tmux("send-keys", "-t", self._target_pane(pane_id), key)

    async def _resize_pane(self, *, cols: int, rows: int, pane_id: str | None = None) -> None:
        target = self._target_pane(pane_id)
        await self._run_tmux("resize-pane", "-t", target, "-x", str(cols), "-y", str(rows))
        await self._emit(
            {
                "type": "terminal_resized",
                "event_type": "terminal.resize",
                "pane_id": target,
                "cols": cols,
                "rows": rows,
            }
        )

    async def _emit_pane_opened(self, pane: _PaneState) -> None:
        await self._emit(
            {
                "type": "terminal_pane_opened",
                "event_type": "terminal.pane.opened",
                "pane_id": pane.pane_id,
                "pane_index": pane.pane_index,
                "window_name": pane.window_name,
                "pane_title": pane.pane_title,
                "agent_name": pane.agent_name,
                "active": pane.active,
                "current_command": pane.current_command,
                "log_path": str(pane.log_path),
            }
        )

    @property
    def agent_usage(self) -> AgentUsageTracker:
        """Per-subagent token tracker. Duck-typed by the broker (``getattr(transport,
        "agent_usage", None)``) so non-tmux transports simply report no token totals."""
        return self._agent_usage

    @property
    def live_pane_ids(self) -> set[str]:
        """Pane ids currently tracked (registered, not evicted/dead). Lets the broker reap teammate
        rows whose pane no longer exists as a belt-and-suspenders over event-driven eviction."""
        return set(self._panes)

    async def _has_session(self) -> bool:
        result = await self._run_tmux("has-session", "-t", self._session_name, check=False)
        return result.returncode == 0

    async def _run_tmux(
        self,
        *args: str,
        check: bool = True,
        env: dict[str, str] | None = None,
    ) -> _TmuxResult:
        cmd = [self._tmux_bin(), "-S", str(self._socket_path), *args]
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            stdout_b, stderr_b = await process.communicate()
        except asyncio.CancelledError:
            # A caller cancelled mid-command (the transport stopping): reap the child
            # before re-raising, or its transport outlives the event loop unclosed.
            await _reap(process)
            raise
        result = _TmuxResult(
            returncode=process.returncode or 0,
            stdout=stdout_b.decode("utf-8", errors="replace"),
            stderr=stderr_b.decode("utf-8", errors="replace"),
        )
        if check and result.returncode != 0:
            raise TmuxCommandError(
                f"tmux {' '.join(args)} failed ({result.returncode}): {result.stderr.strip()}"
            )
        return result

    def _target_pane(self, pane_id: str | None = None) -> str:
        if pane_id:
            return pane_id
        for pane in self._panes.values():
            if pane.active:
                return pane.pane_id
        if self._panes:
            return next(iter(self._panes.values())).pane_id
        return f"{self._session_name}:main"

    def _pane_log_path(self, pane_id: str) -> Path:
        safe = self._safe_name(pane_id.lstrip("%") or "pane")
        return self._pane_log_dir / f"{safe}.log"

    def _tmux_binary_exists(self) -> bool:
        return shutil.which(self._tmux_bin()) is not None

    @staticmethod
    def _tmux_bin() -> str:
        return os.environ.get("SKULD__TMUX_BIN") or "tmux"

    @staticmethod
    def _normalize_key(key: str) -> str:
        stripped = key.strip()
        return _KEY_ALIASES.get(stripped.lower(), stripped)

    @staticmethod
    def _safe_name(value: str) -> str:
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", value.strip())
        return safe.strip("-") or "skuld-interactive"

    @staticmethod
    def _coerce_str(value: object) -> str:
        return value if isinstance(value, str) else ""

    @staticmethod
    def _coerce_int(value: object, default: int) -> int:
        try:
            return int(str(value or "").strip())
        except ValueError:
            return default

    @staticmethod
    def _bool_env(name: str, default: bool) -> bool:
        raw = os.environ.get(name, "")
        if not raw:
            return default
        return raw.strip().lower() in {"1", "true", "yes", "on"}

    @staticmethod
    def _clean_terminal_text(text: str) -> str:
        cleaned = _ANSI_RE.sub("", text)
        cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
        return cleaned

    @classmethod
    def _parse_slash_command_menu(cls, text: str) -> list[dict]:
        rows = cls._normalize_terminal_rows(text)
        commands: list[dict] = []
        current: dict | None = None
        for row in rows:
            match = _SLASH_COMMAND_ROW_RE.match(row.strip())
            if match:
                name = match.group(1)
                description = match.group(2).strip()
                current = cls._normalize_slash_command_item(
                    {
                        "name": name,
                        "description": description,
                        "kind": cls._infer_slash_command_kind(description),
                    },
                    source="tmux_autocomplete",
                )
                commands.append(current)
                continue
            if current is None:
                continue
            continuation = row.strip()
            if (
                not continuation
                or continuation.startswith("/")
                or cls._is_terminal_chrome_row(continuation)
            ):
                continue
            current["description"] = f"{current['description']} {continuation}".strip()
        return commands

    @classmethod
    def _normalize_slash_command_items(
        cls,
        items: list[dict] | list[str],
        *,
        source: str,
    ) -> list[dict]:
        normalized: list[dict] = []
        seen: set[str] = set()
        for item in items:
            command = cls._normalize_slash_command_item(item, source=source)
            if not command or command["name"] in seen:
                continue
            seen.add(command["name"])
            normalized.append(command)
        return normalized

    @classmethod
    def _normalize_slash_command_item(cls, item: dict | str, *, source: str) -> dict:
        if isinstance(item, str):
            raw_name = item
            description = ""
            kind = "command"
        else:
            raw_name = cls._coerce_str(item.get("name")) or cls._coerce_str(item.get("command"))
            description = cls._coerce_str(item.get("description"))
            kind = cls._coerce_str(item.get("kind")) or cls._infer_slash_command_kind(description)
        raw_name = raw_name.strip()
        if not raw_name:
            return {}
        name = raw_name if raw_name.startswith("/") else f"/{raw_name}"
        return {
            "name": name,
            "command": name[1:],
            "description": description.strip(),
            "kind": kind or "command",
            "source": source,
        }

    @staticmethod
    def _infer_slash_command_kind(description: str) -> str:
        lowered = description.lower()
        if "dynamic workflow" in lowered:
            return "workflow"
        if "[skill]" in lowered:
            return "skill"
        return "command"

    @classmethod
    def _normalize_terminal_rows(cls, text: str) -> list[str]:
        cleaned = cls._clean_terminal_text(text)
        rows = [row.rstrip() for row in cleaned.splitlines()]
        while rows and not rows[-1].strip():
            rows.pop()
        return rows

    @classmethod
    def _extract_assistant_response(cls, rows: list[str]) -> str:
        normalized = [row.rstrip() for row in rows]
        prompt_indices = [idx for idx, row in enumerate(normalized) if cls._is_prompt_row(row)]
        if prompt_indices:
            prompt_idx = prompt_indices[-1]
            if cls._is_empty_prompt_row(normalized[prompt_idx]) and len(prompt_indices) >= 2:
                prompt_idx = prompt_indices[-2]
            end_idx = next(
                (
                    idx
                    for idx in prompt_indices
                    if idx > prompt_idx and cls._is_empty_prompt_row(normalized[idx])
                ),
                len(normalized),
            )
            candidate_rows = normalized[prompt_idx + 1 : end_idx]
        else:
            candidate_rows = normalized

        cleaned_rows: list[str] = []
        for row in candidate_rows:
            row = cls._clean_response_row(row)
            if row is None:
                continue
            cleaned_rows.append(row)

        while cleaned_rows and not cleaned_rows[0].strip():
            cleaned_rows.pop(0)
        while cleaned_rows and not cleaned_rows[-1].strip():
            cleaned_rows.pop()
        return cls._collapse_response_rows(cleaned_rows)

    @staticmethod
    def _is_prompt_row(row: str) -> bool:
        return row.lstrip().startswith("❯")

    @staticmethod
    def _is_empty_prompt_row(row: str) -> bool:
        stripped = row.strip().replace("\u00a0", " ")
        if not stripped.startswith("❯"):
            return False
        rest = stripped[1:].strip()
        return not rest or _COMPOSER_SUGGESTION_RE.fullmatch(rest) is not None

    @classmethod
    def _clean_response_row(cls, row: str) -> str | None:
        stripped = row.strip()
        if not stripped:
            return ""
        if cls._is_terminal_chrome_row(stripped):
            return None
        for prefix in ("●", "⏺"):
            if stripped.startswith(prefix):
                return stripped[len(prefix) :].lstrip()
        # Claude Code renders continuation lines with two leading spaces. Keep
        # meaningful indentation from code blocks, but drop one UI continuation
        # level for prose rows.
        if row.startswith("  ") and not row.startswith("    "):
            return row[2:].rstrip()
        return row.rstrip()

    @staticmethod
    def _is_terminal_chrome_row(stripped: str) -> bool:
        if stripped in {"?", "│", "╭", "╰"}:
            return True
        # A row made up solely of box-drawing / rule characters (dividers, and the
        # borders a boxed prompt or panel draws around itself) can never carry content
        # on its own — see `_composer_state`, which relies on this to tell "nothing new
        # rendered below our text" from "Claude answered", and would otherwise trip over
        # a plain decorative border.
        if stripped and set(stripped) <= set("─│╭╮╰╯"):
            return True
        if "for shortcuts" in stripped:
            return True
        # v2.1.x's idle status footer, e.g. "bypass permissions on (shift+tab to
        # cycle) . for agents" — replaces "? for shortcuts" in some permission modes.
        if "shift+tab to cycle" in stripped:
            return True
        if "esc to interrupt" in stripped:
            return True
        if "Esc to cancel" in stripped:
            return True
        if stripped == "Bash command":
            return True
        if stripped == "Do you want to proceed?":
            return True
        if re.fullmatch(r"[1-9]\.\s+.*", stripped):
            return True
        if stripped.startswith("⎿ Tip:"):
            return True
        if stripped.startswith("⚠ ") and "/doctor" in stripped:
            return True
        if stripped.startswith("◉ ") and "/effort" in stripped:
            return True
        if re.fullmatch(r"[✻✽✶✢*·⠂⠐⠠⠄\s]+", stripped):
            return True
        spinner_prefixes = ("✻", "✽", "✶", "✢", "*", "·")
        spinner_words = (
            "Cogitated",
            "Combobulating",
            "Gesticulating",
            "Incubating",
            "Lollygagging",
            "Synthesizing",
            "Thinking",
        )
        if stripped.startswith(spinner_prefixes) and any(
            word in stripped for word in spinner_words
        ):
            return True
        if "thinking with" in stripped and "effort" in stripped:
            return True
        if re.search(r"(?:[↑↓]\s*)?\d+(?:\.\d+)?k?\s+tokens\b", stripped):
            return True
        if re.search(r"\b(?:Thought|Cogitated) for \d+s\b", stripped, re.IGNORECASE):
            return True
        if stripped.startswith("You're now using usage credits"):
            return True
        if stripped.startswith("Your session limit resets"):
            return True
        return False

    @staticmethod
    def _collapse_response_rows(rows: list[str]) -> str:
        text = "\n".join(rows)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()

    @staticmethod
    def _common_prefix_len(left: str, right: str) -> int:
        limit = min(len(left), len(right))
        for idx in range(limit):
            if left[idx] != right[idx]:
                return idx
        return limit

    @staticmethod
    def _float_env(name: str, explicit: float | None, default: float) -> float:
        if explicit is not None:
            return explicit
        raw = os.environ.get(name, "")
        if not raw:
            return default
        try:
            return float(raw)
        except ValueError:
            return default


def _picker_open(screen: str) -> bool:
    """A /model picker, /effort slider or their confirm dialog is on screen."""
    if _PICKER_SESSION_ONLY in screen or _SLIDER_SESSION_ONLY in screen:
        return True
    return _confirm_dialog(screen) is not None


def _unboxed(line: str) -> str:
    """A screen line without the box border Claude may draw around a dialog, one-spaced."""
    return " ".join(line.strip().strip("│┃║").split())


def _confirm_dialog(screen: str) -> list[str] | None:
    """The open "Switch model?" / "Change effort level?" dialog's lines, else None.

    The title must stand alone on its line (border aside), so prose that quotes it is
    never taken for the dialog.
    """
    lines = [_unboxed(line) for line in screen.splitlines()]
    starts = [i for i, line in enumerate(lines) if line in _CONFIRM_TITLES]
    if not starts:
        return None
    dialog = lines[starts[-1] :]
    # Up to its last numbered option: anything drawn below may change on its own.
    options = [i for i, line in enumerate(dialog) if _DIALOG_OPTION.match(line)]
    return dialog[: options[-1] + 1] if options else dialog


def _region(screen: str, header: str) -> list[str]:
    """The lines from the last ``header`` down: the open picker, never older text."""
    lines = screen.splitlines()
    starts = [i for i, line in enumerate(lines) if line.strip() == header]
    return lines[starts[-1] :] if starts else []


def _after_last_echo(screen: str, command: str) -> str | None:
    """Text below the latest echoed `/command` prompt line, or None if none shows."""
    lines = screen.splitlines()
    echoes = [i for i, line in enumerate(lines) if line.strip() == f"❯ /{command}"]
    return "\n".join(lines[echoes[-1] + 1 :]) if echoes else None


def _picker_rows(screen: str) -> list[tuple[bool, int, str, str]]:
    """(cursor, number, label, description) for each numbered row of the open picker."""
    rows = []
    for line in _region(screen, "Select model"):
        match = _PICKER_ROW.match(line)
        if match:
            label = match.group(3).replace("✔", "").strip()
            rows.append((bool(match.group(1)), int(match.group(2)), label, match.group(4)))
    return rows


def _picker_row_for(rows: list[tuple[bool, int, str, str]], display: str):
    """The row that selects ``display`` itself, never the Default row that follows it.

    API-key logins label rows by alias ("Fable", description "Fable 5.2 · ..."); a
    claude.ai login labels them by model ("Fable 5.2", a prose description). The
    Default row describes the default model in either layout, so it never matches.
    """
    for row in rows:
        _, _, label, description = row
        if label.startswith("Default"):
            continue
        if label == display or description.startswith(f"{display} ·"):
            return row
    return None


def _slider_level(screen: str) -> str | None:
    """The open /effort slider's level under its ▲ marker, or None when not shown."""
    lines = _region(screen, "Effort")
    for index, line in enumerate(lines):
        labels = [(m.start(), m.group(0)) for m in re.finditer(r"[a-z]+", line)]
        names = [name for _, name in labels]
        if names[: len(_SLIDER_LEVELS)] != list(_SLIDER_LEVELS) or index == 0:
            continue
        marker = lines[index - 1].find("▲")
        if marker < 0:
            return None
        centres = [(abs(start + len(name) / 2 - marker), name) for start, name in labels[:5]]
        return min(centres)[1]
    return None
