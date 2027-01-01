"""Transcript rebuild — fold the durable event log into renderable conversation turns.

BUG-2 fix: a tmux-interactive Forge session that crashes mid-turn (WS dies while the
agent is blocked on AskUserQuestion) reloads as an empty "dead" session even though
hundreds of frames are durably persisted in ``session_event_log``. The conversation read
path historically rebuilt turns ONLY from ``kind == "conversation.turn"`` rows (the SDK
happy path), so a tmux/crash session — whose work survives as raw ``terminal_frame`` /
``assistant`` / ``content_block_delta`` / ``result`` frames — returned nothing.

SRD FR-3 / INV-4: this module is the BATCH driver of the ONE shared reducer
(``niuu.domain.transcript_reducer``). The live broker fold and this rebuild both apply the
SAME per-frame transitions — the live path incrementally as frames stream, this path across
the whole ordered list — so a log replay folds byte-identically to what streamed live (under
one turn-id policy + one metadata schema). There is no second folding implementation: the
divergence in turn-id policy, reasoning ordering, and metadata key names is gone.

This stays a PURE domain helper — no I/O, no ``skuld`` or ``volundr`` imports. Forge calls
it from ``SessionArchiveService._load_event_log_transcript`` and the mid-cursor replay
attach; Skuld calls it to hydrate a restarted session from the same rows, so a broker
restart and a Forge read fold one log into one history.

Data-safety contract (see the Bug-2 spec §8):
  * Forge fallback-only: the archive path runs this only after live/archive sources are empty.
  * No write-back: never mutates ``message_count`` (the /usage path is the single writer).
  * No double-count: ``conversation.turn`` rows are authoritative; raw frames that share a
    saved turn's ``request_id`` (or a human turn's ``uuid``) are skipped — this neutralises
    the seed double-log (the same human turn written as BOTH a conversation.turn AND a raw
    ``user`` frame with the same uuid), AND the Epic-A ``user`` + ``user_confirmed`` pair.
  * Ordering: strictly by ``entry.seq`` (the outer log seq), never ``payload["seq"]``.
  * Idempotent: rebuilt/interrupted turn ids are ``uuid5(session_id, seq, role)`` so
    repeated reloads produce byte-identical turns (no flicker for polling clients).
  * Partial turns: assistant work with no terminating ``result`` (the incident) is flushed
    at end-of-stream as one assistant turn flagged ``metadata.status="interrupted"``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from niuu.domain.conversation_timeline import project_timeline, timeline
from niuu.domain.presented_placement import is_present_file_turn
from niuu.domain.text_projection import REPAIR_KIND, apply_repair_markers, repair_legacy_turns
from niuu.domain.transcript_reducer import (
    CONVERSATIONAL_KINDS,
    GAP_KINDS,
    QUESTION_RESOLVED_KIND,
    STEERING_FRAME_KINDS,
    TURN_INTERRUPTED_KIND,
    Frame,
    apply_question_closures,
    apply_steering_frames,
    is_per_connect_ephemeral,
    reduce_frames,
)

TURN_ROW_KIND = "conversation.turn"
"""A settled turn the broker saved; authoritative over the raw frames it covers."""

HISTORY_IMPORT_KIND = "history_import"
"""The boundary after an imported native history."""

IN_PROGRESS_TURN_ID = "in-progress"
"""The id a running turn is served under until it ends."""

TERMINAL_FRAME_KINDS = frozenset({"terminal_frame", "terminal_snapshot"})
"""Pane repaints of an interactive session: the last-resort source of a reply."""

REBUILD_KINDS = (
    CONVERSATIONAL_KINDS
    | STEERING_FRAME_KINDS
    | GAP_KINDS
    | {
        TURN_ROW_KIND,
        HISTORY_IMPORT_KIND,
        REPAIR_KIND,
        TURN_INTERRUPTED_KIND,
        QUESTION_RESOLVED_KIND,
    }
)
"""Every kind :func:`rebuild_turns` reads. All others (hooks, session chrome, telemetry)
leave its output unchanged, so a reader may ask the log for only these."""


def collapse_terminal_runs[RowT: Frame](rows: Sequence[RowT]) -> list[RowT]:
    """``rows`` without the terminal frames the next row repaints over.

    The reducer keeps only the newest pane of an open turn (``apply_tmux_rows`` overwrites
    it and ``touch`` keeps the latest ts and seq), so of two plain terminal frames in a row
    the first never reaches a rebuilt turn: ``rebuild_turns`` gives the same turns either
    way. An interactive session's log is mostly such frames (5,613 of 7,489 rows and 52 of
    56 MiB on one design session, 2026-11-28), and reading them all overran a restarting
    broker's history budget.

    A frame is plain only when the reducer treats it as one more repaint: no request id (a
    folded one is skipped), no native import (an import boundary flushes on it), and not a
    per-connect handshake (skipped). Any other row ends the run. The last row is always
    kept, so a page that ends mid-run keeps one frame more, never one fewer.
    """
    return [
        row
        for row, following in zip(rows, rows[1:], strict=False)
        if not (_plain_repaint(row) and _plain_repaint(following))
    ] + list(rows[-1:])


def _plain_repaint(row: Frame) -> bool:
    if row.kind not in TERMINAL_FRAME_KINDS or row.request_id:
        return False
    payload = row.payload if isinstance(row.payload, dict) else {}
    metadata = payload.get("metadata")
    if isinstance(metadata, dict) and "native_import" in metadata:
        return False
    return not is_per_connect_ephemeral(row.kind, payload)


@dataclass
class RebuildResult:
    """Outcome of a log replay. ``partial`` is True if any turn was interrupted/errored.

    ``open_turn`` is True when the log ends inside an assistant turn. The log cannot tell a
    turn that still runs from one that died there, so it is rebuilt as interrupted; a reader
    that knows the session is running it passes the turns to :func:`mark_running_turn`.
    """

    turns: list[dict[str, Any]]
    partial: bool = False
    open_turn: bool = False


def mark_running_turn(turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``turns`` of a log with an ``open_turn``, that turn shown as the broker shows it.

    The broker serves the turn it runs as ``in_progress``, under the id ``in-progress`` until
    it ends, unless the timeline gives its row an id of its own. The rebuilt id comes from
    the turn's newest frame, so it changes with every one. Only the turn's last row carries
    its status; ``turns`` and its rows are left as they are.
    """
    index = next(
        (
            i
            for i in range(len(turns) - 1, -1, -1)
            if turns[i].get("role") == "assistant"
            and (turns[i].get("metadata") or {}).get("status") == "interrupted"
        ),
        None,
    )
    if index is None:
        return turns
    row = turns[index]
    running = {
        **row,
        "id": row["id"] if timeline(row["metadata"]) is not None else IN_PROGRESS_TURN_ID,
        "metadata": {**row["metadata"], "status": "in_progress"},
        "in_progress": True,
    }
    return [*turns[:index], running, *turns[index + 1 :]]


def rebuild_turns(entries: list[Frame]) -> RebuildResult:
    """Fold ordered durable-log rows into renderable conversation turns."""
    rows = sorted(entries, key=lambda e: e.seq)
    if not rows:
        return RebuildResult(turns=[], partial=False)
    result = _rebuild_unplaced(rows)
    # Present-file cards are placed once, after every repair (LEX-2929): a repair binds a
    # stored turn's digest, which splitting the turn around a card would change.
    return RebuildResult(
        turns=project_timeline(result.turns, str(rows[0].session_id)),
        partial=result.partial,
        open_turn=result.open_turn,
    )


def _rebuild_unplaced(rows: list[Frame]) -> RebuildResult:
    """The rebuild with repairs applied and present-file cards still where stored."""
    # Native history is imported as raw replay frames, with an atomic boundary
    # marker. Later live conversation.turn rows cover only the post-import tail;
    # treating those seeds as authoritative for ALL earlier rows would erase
    # the recovered conversation as soon as the resumed agent completes a turn.
    import_marker = next((row for row in rows if row.kind == HISTORY_IMPORT_KIND), None)
    if import_marker is not None:
        imported = reduce_frames(
            [row for row in rows if row.seq < import_marker.seq], place_cards=False
        )
        live_rows = [row for row in rows if row.seq > import_marker.seq]
        live = _rebuild_unplaced(live_rows) if live_rows else RebuildResult(turns=[])
        metadata = import_marker.payload if isinstance(import_marker.payload, dict) else {}
        return RebuildResult(
            turns=apply_repair_markers([*imported.turns, *live.turns], rows),
            partial=imported.partial or live.partial or bool(metadata.get("partial")),
            open_turn=live.open_turn,
        )

    sdk_turn_rows = [r for r in rows if r.kind == TURN_ROW_KIND]
    folded_request_ids = {r.request_id for r in sdk_turn_rows if r.request_id}

    # ---- PASS 1: conversation.turn rows are AUTHORITATIVE (SDK happy path + seed user) ----
    sdk_turns: list[dict] = []
    seen_ids: set[str] = set()
    for r in sdk_turn_rows:
        payload = r.payload if isinstance(r.payload, dict) else {}
        turn = payload.get("turn")
        if not isinstance(turn, dict):
            continue
        tid = str(turn.get("id") or "").strip()
        if tid and tid in seen_ids:
            continue
        if tid:
            seen_ids.add(tid)
        # Remember a human conversation.turn's uuid so the raw `user`/`user_confirmed`
        # seed double-log dedups in PASS 2.
        uid = str(turn.get("uuid") or turn.get("id") or "").strip()
        if turn.get("role") == "user" and uid:
            seen_ids.add(uid)
        # Append VERBATIM — conversation.turn rows are already serialized turns; the SDK
        # transcript must reload byte-identical (do NOT re-normalize / add fields here).
        sdk_turns.append(turn)

    # ---- PASS 2: raw-frame / tmux reduction via the SHARED reducer (the crash tail, or a
    # pure tmux session). Same per-frame transitions the live broker drives. ----
    #
    # DOUBLE-MESSAGE FIX: when the SDK emits structured ASSISTANT conversation.turn rows they are
    # authoritative and complete up to their last seq, so PASS 2 must only reduce the UNCOVERED TAIL
    # (frames after the last conversation.turn — a crash/in-progress message never finalized).
    # Reducing the WHOLE log re-built every captured message as a raw + pane-scrape twin alongside
    # its conversation.turn: the request-id dedup is a no-op because these tmux / remote-control
    # logs carry NO request_id on conversation.turn / assistant / terminal_frame rows (verified: 88
    # conversation.turns rebuilt to 157). The pane scrape is then suppressed too — a pure-tmux
    # last resort, never an SDK session's idle trailing pane paint.
    #
    # Gate on ASSISTANT turns: a tmux session can have a USER-seed conversation.turn but scrape-only
    # assistant replies (no SDK assistant turns) — that path MUST still full-reduce + scrape (the
    # load-bearing crash-mid-tmux case), so a bare user seed does not trip the cutoff.
    # A present-file card is the broker's own turn, logged while the agent's turn is still
    # open (LEX-2929): it covers none of the agent's frames, so it neither marks the log as
    # carrying agent turns nor moves the cutoff past the open turn's earlier frames.
    agent_turn_rows = [
        r
        for r in sdk_turn_rows
        if not (isinstance(r.payload, dict) and is_present_file_turn(r.payload.get("turn")))
    ]
    has_sdk_assistant = any(
        isinstance(r.payload, dict)
        and isinstance(r.payload.get("turn"), dict)
        and r.payload["turn"].get("role") == "assistant"
        for r in agent_turn_rows
    )
    # A timed user seed inside an open turn does NOT cover the assistant prefix
    # before it. Untimed legacy seeds retain the historical cutoff unchanged.
    last_sdk_seq = max(
        (
            r.seq
            for r in agent_turn_rows
            if not (
                isinstance(r.payload, dict)
                and isinstance(r.payload.get("turn"), dict)
                and r.payload["turn"].get("role") == "user"
                and timeline(r.payload["turn"].get("metadata")) is not None
            )
        ),
        default=0,
    )
    tail = [r for r in rows if r.seq > last_sdk_seq] if has_sdk_assistant else rows
    result = reduce_frames(
        tail,
        sdk_turns=sdk_turns,
        folded_request_ids=folded_request_ids,
        seen_ids=seen_ids,
        scrape=None if has_sdk_assistant else _extract_assistant_text,
        place_cards=False,
    )
    # Explicit verified repairs take precedence over automatic reconstruction,
    # including native item IDs/phases recovered from a separately verified log.
    turns = apply_steering_frames(result.turns, rows)
    turns = apply_question_closures(turns, rows)
    turns = apply_repair_markers(turns, rows)
    turns = repair_legacy_turns(turns, rows)
    return RebuildResult(
        turns=project_timeline(turns, str(rows[0].session_id), place_cards=False),
        partial=result.partial,
        open_turn=result.open_turn,
    )


# --------------------------------------------------------------------------- tmux pane scrape


# Box-drawing / TUI chrome that must never appear in a scraped assistant turn.
_CHROME_PREFIXES = ("╭", "╰", "│", "┌", "└", "├", "┤", "─", ">", "?")
_CHROME_SUBSTRINGS = (
    "? for shortcuts",
    "esc to interrupt",
    "auto-accept edits",
    "bypassing permissions",
)


def _extract_assistant_text(rows: list[str]) -> str:
    """LAST-RESORT pane scrape — vendored from the tmux transport's heuristic (kept
    skuld-free to respect the hexagonal boundary; covered by a fixture-parity test).

    Strips the input box, box-drawing chrome, and status lines, returning the agent's
    visible prose. Used ONLY when a tmux turn produced no delta/assistant frames.
    """
    out: list[str] = []
    for raw in rows:
        line = (raw or "").rstrip()
        stripped = line.strip()
        if not stripped:
            if out and out[-1] != "":
                out.append("")  # collapse runs of blanks, keep paragraph breaks
            continue
        if stripped[0] in _CHROME_PREFIXES:
            continue
        low = stripped.lower()
        if any(s in low for s in _CHROME_SUBSTRINGS):
            continue
        out.append(line)
    return "\n".join(out).strip()
