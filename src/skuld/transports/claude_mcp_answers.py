"""Claude Code's answer to ``/mcp reconnect <server>``, read from its terminal.

The bare ``/mcp`` opens a full-screen menu driven by arrow keys, which a remote client cannot
see. ``/mcp reconnect <server>`` instead answers with one line under the command, and that
line is what the tmux transport reads. Each answer becomes one :class:`McpServerOutcome`
(a status word and a short reason). The answers are Claude Code's own (2.1.x); an answer
not listed here is never guessed at, so the reconnect waits for a known one or times out.
"""

from __future__ import annotations

import re

from niuu.ports.cli import McpServerOutcome

#: Claude Code's state labels in ``Couldn't reconnect "x" (<label>)``.
_STATE_WORDS = {
    "needs authentication": "needs_auth",
    "connecting": "pending",
    "disabled": "disabled",
}


def mcp_reconnect_answer(name: str) -> re.Pattern[str]:
    """The lines Claude Code answers ``/mcp reconnect <name>`` with (one alternative each)."""
    n = re.escape(name)
    # A name ends where no name character follows: "forge" is not "forge-mcp".
    end = r"(?![\w-])"
    return re.compile(
        "|".join(
            (
                rf"(?P<ok>Successfully reconnected to {n}{end}|Reconnected \"{n}\"\.)",
                rf"(?P<failed>Failed to reconnect to {n}{end}(?::[^\n]*)?)",
                rf"(?P<state>Couldn't reconnect \"{n}\" \((?P<label>[^)\n]*)\))",
                rf"(?P<missing>MCP server \"{n}\" not found|There's no MCP server named \"{n}\")",
                rf"(?P<disabled>\"{n}\" is disabled{end})",
                rf"(?P<pending>\"{n}\" is already reconnecting)",
                rf"(?P<approval>\"{n}\" is pending approval)",
                r"(?P<unavailable>Reconnect, enable, and disable aren't available in this session"
                r"|MCP controls aren't available right now)",
            )
        )
    )


def mcp_reconnect_outcome(name: str, match: re.Match[str]) -> McpServerOutcome:
    """The outcome one answer line (a match of :func:`mcp_reconnect_answer`) reports."""
    if match.group("ok"):
        return McpServerOutcome(name, "connected")
    if match.group("failed"):
        detail = match.group("failed").partition(":")[2].strip()
        return McpServerOutcome(name, "failed", detail or "Claude Code could not connect to it")
    if match.group("state"):
        label = match.group("label").strip()
        status = _STATE_WORDS.get(label, "failed")
        reason = "the server asked to sign in again" if status == "needs_auth" else label
        return McpServerOutcome(name, status, reason)
    if match.group("missing"):
        return McpServerOutcome(name, "not_found", "this session has no MCP server by that name")
    if match.group("disabled"):
        return McpServerOutcome(name, "disabled", "it is switched off in this session")
    if match.group("pending"):
        return McpServerOutcome(name, "pending", "Claude Code is already reconnecting it")
    if match.group("approval"):
        return McpServerOutcome(name, "failed", "it waits for approval in the terminal")
    return McpServerOutcome(name, "failed", "Claude Code is not ready for MCP controls yet")


def answers_in(name: str, screen: str) -> list[str]:
    """Every answer about *name* on *screen*, oldest first (to tell a new one apart)."""
    return [match.group(0) for match in mcp_reconnect_answer(name).finditer(screen)]


def last_outcome(name: str, screen: str) -> McpServerOutcome | None:
    """The outcome of the answer under the last ``/mcp reconnect <name>`` on *screen*.

    Only text below the last echo of the command counts, so an older answer still on the
    screen is never taken for the new one.
    """
    echo = screen.rfind(f"/mcp reconnect {name}")
    if echo < 0:
        return None
    matches = list(mcp_reconnect_answer(name).finditer(screen, echo))
    return mcp_reconnect_outcome(name, matches[-1]) if matches else None


#: Claude Code's control-protocol status words (``get_mcp_status``) as outcome statuses.
_CONTROL_STATES = {
    "connected": "connected",
    "pending": "pending",
    "failed": "failed",
    "needs-auth": "needs_auth",
    "disabled": "disabled",
}


def status_outcome(name: str, status: object, error: str | None) -> McpServerOutcome:
    """The outcome of *name* from Claude Code's ``get_mcp_status`` answer.

    *error* is what ``mcp_reconnect`` raised for it, if it did; it is the reason when the
    status gives none.
    """
    servers = status.get("mcpServers") if isinstance(status, dict) else None
    item = next((s for s in servers or [] if isinstance(s, dict) and s.get("name") == name), None)
    if item is None:
        return McpServerOutcome(name, "not_found", "this session has no MCP server by that name")
    word = _CONTROL_STATES.get(str(item.get("status") or ""), "failed")
    reason = str(item.get("error") or error or "")
    if word == "needs_auth" and not reason:
        reason = "the server asked to sign in again"
    if word == "failed" and not reason:
        reason = f"Claude Code reports it {item.get('status') or 'not connected'}"
    return McpServerOutcome(name, word, "" if word == "connected" else reason)
