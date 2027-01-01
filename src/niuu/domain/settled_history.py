"""Which event-log rows still matter once an agent turn is settled.

Once an assistant ``conversation.turn`` row exists, ``rebuild_turns`` never reduces the raw
frames before it: the turn row already holds them. A reader can therefore read only the
small ``SETTLED_KINDS`` up to the last such row, and every frame after it, and fold the
same transcript. Forge's shallow fold and a restarting broker both read a log this way.
"""

from __future__ import annotations

from typing import Any

from niuu.domain.presented_placement import is_present_file_turn
from niuu.domain.text_projection import REPAIR_KIND
from niuu.domain.transcript_rebuild import HISTORY_IMPORT_KIND, TURN_ROW_KIND
from niuu.domain.transcript_reducer import (
    GAP_KINDS,
    QUESTION_RESOLVED_KIND,
    STEERING_FRAME_KINDS,
    Frame,
)

RESULT_KIND = "result"

SETTLED_KINDS = (
    STEERING_FRAME_KINDS
    | GAP_KINDS
    | {HISTORY_IMPORT_KIND, REPAIR_KIND, QUESTION_RESOLVED_KIND, TURN_ROW_KIND, RESULT_KIND}
)
"""The rows before the last settled turn that can still change the transcript. ``result``
rows never do: they only say whether a turn's text is repaired from native frames."""


def settles_agent_turn(row: Frame) -> bool:
    """True for the row of a finished agent turn: the raw frames before it are covered."""
    if row.kind != TURN_ROW_KIND:
        return False
    turn = row.payload.get("turn")
    # A present-file card is logged inside the agent's open turn, so it settles nothing.
    return (
        isinstance(turn, dict)
        and turn.get("role") == "assistant"
        and not is_present_file_turn(turn)
    )


def is_native_result(payload: dict[str, Any]) -> bool:
    """True for a ``result`` tagged with its native thread and turn."""
    return all(
        isinstance(payload.get(key), str) and payload[key] for key in ("thread_id", "turn_id")
    )
