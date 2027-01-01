"""The placeholder that stands for a tool result whose text was left in the event log.

A session's log is mostly tool output. A reader that only needs the conversation gets a
placeholder for each large result: everything about the call except ``content``, plus the
summary keys below. ``skuld.conversation_shallow`` makes them; the shared reducer and the
readers here only need to recognise one.
"""

from __future__ import annotations

from typing import Any

TOOL_OUTPUT_SUMMARY_KEYS = (
    "truncated",
    "byte_size",
    "preview",
    "is_image",
    "image_previews",
    "mime_type",
    "img_w",
    "img_h",
)
"""What a placeholder says about the text it stands for."""


def is_tool_output_placeholder(part: Any) -> bool:
    """True for a ``tool_result`` whose text was left out."""
    return (
        isinstance(part, dict)
        and part.get("type") == "tool_result"
        and bool(part.get("truncated"))
        and "content" not in part
    )


def tool_output_summary(part: dict[str, Any]) -> dict[str, Any]:
    """The summary keys a placeholder carries."""
    return {key: part[key] for key in TOOL_OUTPUT_SUMMARY_KEYS if key in part}


def lacks_tool_output(turns: list[Any]) -> bool:
    """True when any part of these turns is a placeholder."""
    return any(
        is_tool_output_placeholder(part)
        for turn in turns
        if isinstance(turn, dict)
        for part in turn.get("parts") or []
    )
