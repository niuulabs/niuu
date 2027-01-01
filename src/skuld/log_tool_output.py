"""How Forge's log read hands out tool output (``?tool_output=`` and ``?tool_use_id=``).

A tool result is stored up to four times: in the CLI's own message, in a copy of that
message's block list, in a ``content_block_start`` frame and in the settled turn. The
rebuild reads the message and the turn. A restarting broker asks for each text ``once``, or
``elided``: a placeholder in place of each large one, whose text it reads later by
``tool_use_id``. Pure functions over stored payloads; the log itself never changes.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from niuu.domain.transcript_rebuild import TURN_ROW_KIND
from skuld.conversation_shallow import strip_tool_result_bodies, strip_tool_result_body


class ToolOutput(StrEnum):
    STORED = "stored"
    """Rows exactly as stored."""
    ONCE = "once"
    """Without the copies the conversation rebuild never reads."""
    ELIDED = "elided"
    """``once``, with a placeholder in place of each large result's text."""


_MESSAGE_KINDS = frozenset({"user", "assistant"})
_BLOCK_START_KIND = "content_block_start"
_UNREAD_MESSAGE_KEY = "tool_use_result"
_UNREAD_BLOCK_KEYS = frozenset({"content", "input"})


def project_tool_output(kind: str, payload: Any, mode: ToolOutput) -> Any:
    """``payload`` with its tool output reduced to ``mode``; it folds to the same turns."""
    if mode is ToolOutput.STORED or not isinstance(payload, dict):
        return payload
    if kind == _BLOCK_START_KIND:
        return _without_block_body(payload)
    if kind in _MESSAGE_KINDS:
        payload = _without_message_copies(payload)
    if mode is ToolOutput.ONCE:
        return payload
    if kind in _MESSAGE_KINDS:
        return _strip_message(payload)
    if kind == TURN_ROW_KIND and isinstance(payload.get("turn"), dict):
        return {**payload, "turn": strip_tool_result_bodies([payload["turn"]])[0]}
    return payload


def _without_block_body(payload: dict[str, Any]) -> dict[str, Any]:
    """The rebuild reads only text blocks here; a tool's arrive whole in their message."""
    block = payload.get("content_block")
    if not isinstance(block, dict) or block.get("type") == "text":
        return payload
    kept = {key: value for key, value in block.items() if key not in _UNREAD_BLOCK_KEYS}
    return {**payload, "content_block": kept}


def _without_message_copies(payload: dict[str, Any]) -> dict[str, Any]:
    """With a ``message``, the rebuild reads its content and never the top-level list."""
    if not isinstance(payload.get("message"), dict):
        return payload
    return {
        key: value
        for key, value in payload.items()
        if key != _UNREAD_MESSAGE_KEY and not (key == "content" and isinstance(value, list))
    }


def _strip_message(payload: dict[str, Any]) -> dict[str, Any]:
    message = payload.get("message")
    if isinstance(message, dict):
        return {**payload, "message": _strip_content(message)}
    return _strip_content(payload)


def _strip_content(holder: dict[str, Any]) -> dict[str, Any]:
    content = holder.get("content")
    if not isinstance(content, list):
        return holder
    return {**holder, "content": [strip_tool_result_body(block) for block in content]}


def only_tool(kind: str, payload: dict[str, Any], tool_use_id: str) -> dict[str, Any]:
    """A row that names ``tool_use_id``, reduced to the blocks of that one call."""
    if kind == TURN_ROW_KIND:
        return {"turn": {"parts": _named(payload["turn"]["parts"], tool_use_id)}}
    return {"message": {"content": _named(payload["message"]["content"], tool_use_id)}}


def tool_blocks_of(kind: str, payload: Any) -> list[Any]:
    """The blocks of a row :func:`only_tool` made; empty for any other row."""
    holder = payload.get("turn" if kind == TURN_ROW_KIND else "message")
    if not isinstance(holder, dict):
        return []
    blocks = holder.get("parts" if kind == TURN_ROW_KIND else "content")
    return blocks if isinstance(blocks, list) else []


def names_tool(block: Any, tool_use_id: str) -> bool:
    return isinstance(block, dict) and tool_use_id in (block.get("id"), block.get("tool_use_id"))


def _named(blocks: list[Any], tool_use_id: str) -> list[Any]:
    return [block for block in blocks if names_tool(block, tool_use_id)]
