"""Event-log rows that carry one tool call, as turns a tool-result scan can read.

A tool lookup (``GET .../tool-result/{id}`` and its image preview) needs the one
tool_use and its tool_result, not the session's transcript. They live in two places:

* a ``conversation.turn`` row's ``turn.parts`` (the folded turn), and
* a raw frame's ``message.content`` (the CLI's own assistant/user messages).

A row "names" a tool when one of those block lists holds a block with ``id`` (the
tool_use) or ``tool_use_id`` (the tool_result) equal to it. The SQL adapter applies
the same rule with JSONB containment, so the API reads a handful of rows instead of
rebuilding a transcript that can reach hundreds of MB.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from volundr.domain.models import SessionLogEntry

TURN_KIND = "conversation.turn"


def tool_blocks(payload: Any) -> list[Any]:
    """The block list a row's tool calls live in (empty when it has none)."""
    if not isinstance(payload, dict):
        return []
    turn = payload.get("turn")
    if payload.get("type") == TURN_KIND and isinstance(turn, dict):
        parts = turn.get("parts")
        return parts if isinstance(parts, list) else []
    message = payload.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return content if isinstance(content, list) else []


def names_tool(payload: Any, tool_use_id: str) -> bool:
    """Whether a row holds the tool_use or tool_result for ``tool_use_id``."""
    return any(
        isinstance(block, dict)
        and (block.get("id") == tool_use_id or block.get("tool_use_id") == tool_use_id)
        for block in tool_blocks(payload)
    )


def tool_turns(entries: Iterable[SessionLogEntry]) -> list[dict[str, Any]]:
    """The rows as turns (``{"parts": [...]}``), in seq order, for a tool-result scan."""
    turns: list[dict[str, Any]] = []
    for entry in sorted(entries, key=lambda e: e.seq):
        payload = entry.payload
        if isinstance(payload, dict) and payload.get("type") == TURN_KIND:
            turn = payload.get("turn")
            if isinstance(turn, dict):
                turns.append(turn)
                continue
        blocks = tool_blocks(payload)
        if blocks:
            turns.append({"parts": blocks})
    return turns
