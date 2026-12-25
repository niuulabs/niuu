"""Which event-log rows hold a tool call, and how they read as turns."""

from datetime import UTC, datetime
from uuid import uuid4

from volundr.domain.models import SessionLogEntry
from volundr.domain.tool_frames import names_tool, tool_blocks, tool_turns

USE = {"type": "tool_use", "id": "tu-1", "name": "Read", "input": {"path": "a"}}
RESULT = {"type": "tool_result", "tool_use_id": "tu-1", "content": "ok"}


def _turn(*parts):
    return {
        "type": "conversation.turn",
        "turn": {"id": "t", "role": "assistant", "parts": list(parts)},
    }


def _frame(kind, *content):
    return {"type": kind, "message": {"role": kind, "content": list(content)}}


def _entry(seq, payload):
    return SessionLogEntry(
        session_id=uuid4(), seq=seq, kind=payload["type"], payload=payload, ts=datetime.now(UTC)
    )


def test_turn_parts_and_raw_message_content_both_name_the_tool():
    assert names_tool(_turn(USE), "tu-1")
    assert names_tool(_turn(RESULT), "tu-1")
    assert names_tool(_frame("assistant", USE), "tu-1")
    assert names_tool(_frame("user", RESULT), "tu-1")


def test_other_tools_and_shapes_do_not():
    assert not names_tool(_turn(USE), "tu-2")
    assert not names_tool({"type": "claude_hook", "payload": {"tool_use_id": "tu-1"}}, "tu-1")
    assert not names_tool({"type": "user", "message": {"content": "tu-1"}}, "tu-1")
    assert not names_tool("tu-1", "tu-1")
    assert tool_blocks({"type": "conversation.turn", "turn": {"parts": "x"}}) == []


def test_rows_read_as_turns_in_seq_order():
    turns = tool_turns([_entry(5, _frame("user", RESULT)), _entry(2, _turn(USE))])
    assert turns == [_turn(USE)["turn"], {"parts": [RESULT]}]


def test_rows_without_tool_blocks_are_dropped():
    assert tool_turns([_entry(1, {"type": "system"})]) == []
