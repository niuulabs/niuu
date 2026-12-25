"""collapse_terminal_runs: the rows a rebuild needs, without the repaints it overwrites.

A restarted broker reads the durable log to rebuild its conversation. An interactive
session's log is mostly terminal frames (52 of 56 MiB on a design session, 2026-11-28), so
reading all of them overran ``history_hydration_max_bytes`` and the broker came back with
only the human turns. These tests pin that dropping the overwritten repaints, and reading
only ``REBUILD_KINDS``, fold every recorded session to exactly the same turns.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from niuu.domain.transcript_rebuild import (
    REBUILD_KINDS,
    TERMINAL_FRAME_KINDS,
    collapse_terminal_runs,
    rebuild_turns,
)
from niuu.domain.transcript_reducer import PER_CONNECT_MARKER
from volundr.domain.models import SessionLogEntry

CORPUS = Path(__file__).parent.parent / "fixtures" / "forge-corpus"
SID = uuid.UUID("0bc95c96-3bb0-4096-beaa-536267b67e6f")


def _corpus_rows(path: Path) -> list[SessionLogEntry]:
    return [
        SessionLogEntry(
            session_id=uuid.UUID(str(row["session_id"])),
            seq=row["seq"],
            kind=row["kind"],
            payload=row["payload"],
            ts=datetime.fromisoformat(row["ts"]),
            role=row.get("role"),
            request_id=row.get("request_id"),
        )
        for row in json.loads(path.read_text())
    ]


def _entry(seq: int, kind: str, payload: dict | None = None, request_id: str | None = None):
    return SessionLogEntry(
        session_id=SID,
        seq=seq,
        kind=kind,
        payload=payload if payload is not None else {"rows": [f"pane {seq}"]},
        ts=datetime(2026, 11, 28, 20, 0, seq % 60, tzinfo=UTC),
        request_id=request_id,
    )


def _paged(rows: list[SessionLogEntry], size: int) -> list[SessionLogEntry]:
    """What a reader gets from Forge's collapsed pages: each page collapsed on its own."""
    out: list[SessionLogEntry] = []
    for start in range(0, len(rows), size):
        out.extend(collapse_terminal_runs(rows[start : start + size]))
    return out


CORPUS_FILES = sorted(CORPUS.glob("*.frames.json"))


def test_the_corpus_holds_interactive_sessions_whose_replies_come_from_the_pane():
    tmux = [path for path in CORPUS_FILES if path.name.startswith("claude-tmux-")]
    assert tmux, "the forge corpus lost its interactive Claude sessions"
    rows = _corpus_rows(tmux[0])
    assert any(row.kind in TERMINAL_FRAME_KINDS for row in rows)
    # No saved assistant turn: the rebuild still reads the pane as the reply's fallback.
    assert not any(row.kind == "conversation.turn" for row in rows)


@pytest.mark.parametrize("path", CORPUS_FILES, ids=lambda path: path.name.split(".")[0])
def test_collapsed_rows_fold_to_the_same_turns(path):
    rows = _corpus_rows(path)

    collapsed = collapse_terminal_runs(rows)

    assert rebuild_turns(collapsed).turns == rebuild_turns(rows).turns
    if sum(row.kind in TERMINAL_FRAME_KINDS for row in rows) > 1:
        assert len(collapsed) < len(rows)


@pytest.mark.parametrize("path", CORPUS_FILES, ids=lambda path: path.name.split(".")[0])
@pytest.mark.parametrize("page_size", [1, 2, 7, 500])
def test_a_restart_read_of_rebuild_kinds_in_collapsed_pages_folds_to_the_same_turns(
    path, page_size
):
    """The broker's restart read: only REBUILD_KINDS, each page collapsed by Forge."""
    rows = _corpus_rows(path)
    wanted = [row for row in rows if row.kind in REBUILD_KINDS]

    assert rebuild_turns(_paged(wanted, page_size)).turns == rebuild_turns(rows).turns


def test_only_the_last_frame_of_a_run_is_kept():
    rows = [
        _entry(1, "user", {"type": "user", "content": "build the barrel"}),
        _entry(2, "terminal_frame"),
        _entry(3, "terminal_frame"),
        _entry(4, "terminal_snapshot"),
        _entry(5, "assistant", {"message": {"content": [{"type": "text", "text": "done"}]}}),
        _entry(6, "terminal_frame"),
        _entry(7, "terminal_frame"),
    ]

    assert [row.seq for row in collapse_terminal_runs(rows)] == [1, 4, 5, 7]


def test_the_last_row_of_a_page_is_kept_so_a_cursor_advances():
    rows = [_entry(seq, "terminal_frame") for seq in range(1, 6)]

    assert [row.seq for row in collapse_terminal_runs(rows)] == [5]
    assert collapse_terminal_runs([]) == []


@pytest.mark.parametrize(
    "special",
    [
        _entry(3, "terminal_frame", request_id="req-1"),
        _entry(3, "terminal_frame", {"rows": ["x"], "metadata": {"native_import": {"v": 1}}}),
        _entry(3, "terminal_snapshot", {"rows": ["x"], PER_CONNECT_MARKER: True}),
    ],
    ids=["request-id", "native-import", "per-connect"],
)
def test_a_frame_the_reducer_treats_differently_ends_the_run(special):
    """A folded request id is skipped, an import flushes, a handshake is skipped: none of
    them may stand in for the repaint before it, and none is dropped for the one after."""
    rows = [_entry(2, "terminal_frame"), special, _entry(4, "terminal_frame")]

    assert [row.seq for row in collapse_terminal_runs(rows)] == [2, 3, 4]
