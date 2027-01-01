"""Bounded durable-history reads and conservative local-cache reconciliation."""

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any

import httpx

from niuu.cap_telemetry import record_cap_hit
from niuu.domain.settled_history import (
    RESULT_KIND,
    SETTLED_KINDS,
    is_native_result,
    settles_agent_turn,
)
from niuu.domain.text_projection import (
    REPAIR_KEY,
    REPAIR_KIND,
    is_legacy_text_turn,
    projection_digest,
    repair_legacy_turn,
)
from niuu.domain.tool_output import lacks_tool_output
from niuu.domain.transcript_rebuild import (
    HISTORY_IMPORT_KIND,
    REBUILD_KINDS,
    TURN_ROW_KIND,
    rebuild_turns,
)
from niuu.domain.transcript_reducer import assistant_turn_id
from skuld.conversation_shallow import restore_tool_result_body, tool_result_texts
from skuld.log_tool_output import ToolOutput, names_tool, tool_blocks_of


@dataclass(frozen=True)
class _HistoryFrame:
    session_id: str
    seq: int
    kind: str
    payload: dict
    ts: datetime
    request_id: str | None = None


#: The settings that bound a durable-history read, named when a read reaches them.
MAX_BYTES_KNOB = "history_hydration_max_bytes"
MAX_FRAMES_KNOB = "history_hydration_max_frames"
TIMEOUT_KNOB = "history_hydration_timeout_seconds"

#: Sentinels Forge writes where frames were lost or a sequence was reused.
_GAP_KINDS = frozenset({"log_gap", "log_conflict"})


class HistoryBudgetExceededError(ValueError):
    """A durable-history read reached the configured byte or frame budget."""

    def __init__(self, knob: str, what: str) -> None:
        self.knob = knob
        message = f"{what} exceeds the configured {knob}; raise {knob} to read it"
        record_cap_hit(knob, message)
        super().__init__(message)


class HistoryReadTimeoutError(TimeoutError):
    """A durable-history read did not finish within the configured time."""

    def __init__(self, timeout_seconds: float, what: str) -> None:
        self.knob = TIMEOUT_KNOB
        message = (
            f"{what} could not be read within {TIMEOUT_KNOB}={timeout_seconds:g}; "
            f"raise {TIMEOUT_KNOB} to wait longer"
        )
        record_cap_hit(TIMEOUT_KNOB, message)
        super().__init__(message)


class HistoryDeadline:
    """The one time limit of a durable-history read, all its pages together.

    Every read in this module runs inside one: the reads switch off the HTTP client's
    own per-request timeout, so a slow page is bounded by
    ``history_hydration_timeout_seconds`` and by nothing else.
    """

    def __init__(self, timeout_seconds: float, what: str) -> None:
        self._timeout_seconds = timeout_seconds
        self._what = what
        self._timeout = asyncio.timeout(timeout_seconds)

    async def __aenter__(self) -> None:
        await self._timeout.__aenter__()

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        try:
            await self._timeout.__aexit__(exc_type, exc, traceback)
        except TimeoutError as expired:
            # Raised only when this deadline passed; a TimeoutError of the body propagates.
            raise HistoryReadTimeoutError(self._timeout_seconds, self._what) from expired


@dataclass
class _ReadBudget:
    """The byte and frame budget of one durable-history read, all its queries together."""

    max_bytes: int
    max_frames: int
    what: str
    bytes_read: int = 0
    frames_read: int = 0

    @property
    def remaining(self) -> int:
        return self.max_bytes - self.bytes_read

    def count_frame(self) -> None:
        self.frames_read += 1
        if self.frames_read > self.max_frames:
            raise HistoryBudgetExceededError(MAX_FRAMES_KNOB, self.what)


async def _read_json(
    client: httpx.AsyncClient, path: str, *, remaining: int, params=None, what: str
):
    chunks = []
    size = 0
    # The caller's HistoryDeadline is the only time limit, not the client's default.
    async with client.stream("GET", path, params=params, timeout=None) as response:
        response.raise_for_status()
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > remaining:
                raise HistoryBudgetExceededError(MAX_BYTES_KNOB, what)
            chunks.append(chunk)
    return json.loads(b"".join(chunks)), size


async def read_durable_head(client: httpx.AsyncClient, *, path: str, max_bytes: int) -> int:
    """The highest stored seq: the frozen horizon a restart reads up to.

    Sets no time limit itself: call it inside a :class:`HistoryDeadline`.
    """
    head_data, _ = await _read_json(
        client, path + "/head", remaining=max_bytes, what="Durable history head"
    )
    head = head_data.get("latest_seq") if isinstance(head_data, dict) else None
    if type(head) is not int or head < 0:
        raise ValueError("Durable history returned an invalid head")
    return head


def _row_seq(row, *, session_id: str, previous: int) -> int:
    if not isinstance(row, dict):
        raise ValueError("Durable history frame must be an object")
    seq = row.get("seq")
    if type(seq) is not int or seq <= previous:
        raise ValueError("Durable history cursor must increase monotonically")
    if str(row.get("session_id")) != session_id:
        raise ValueError("Durable history contains a foreign session frame")
    return seq


def _history_frame(row: dict, *, session_id: str) -> _HistoryFrame:
    kind, payload = row.get("kind"), row.get("payload")
    if not isinstance(kind, str) or not isinstance(payload, dict):
        raise ValueError("Durable history frame has an invalid kind or payload")
    if kind in _GAP_KINDS:
        raise ValueError("Durable history contains a capture gap or sequence conflict")
    return _HistoryFrame(
        session_id=session_id,
        seq=row["seq"],
        kind=kind,
        payload=payload,
        ts=datetime.fromisoformat(row["ts"]),
        request_id=row.get("request_id"),
    )


async def fetch_durable_state_frames(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    path: str,
    kinds: frozenset[str],
    head: int,
    timeout_seconds: float,
    page_size: int,
    max_frames: int,
    max_bytes: int,
    payload_keys: frozenset[str] = frozenset(),
    what: str = "Durable session state",
) -> list[_HistoryFrame]:
    """Every frame of *kinds* up to *head*, read with Forge's kind filter.

    The state a broker owns (its peer inbox, controls, workflow steps, follows, seats,
    voice calls) lives in a few frame kinds, while an interactive session's log is
    mostly terminal frames. Asking for only these kinds keeps a restart's state read
    the size of that state, not of the whole conversation. Gap and conflict sentinels
    are read too: a lost frame of one of these kinds must not look like none.

    With *payload_keys*, Forge returns only the rows of *kinds* that carry one of those
    keys, each payload reduced to them: the author of a ``user`` frame without the tool
    output that makes up the rest of it. Such a read leaves out the gap and conflict
    sentinels (they carry none of the keys), so it is only ever made alongside a whole
    read of the same horizon that includes them.
    """
    async with HistoryDeadline(timeout_seconds, what):
        return await _read_frames(
            client,
            session_id=session_id,
            path=path,
            kinds=kinds if payload_keys else kinds | _GAP_KINDS,
            head=head,
            page_size=page_size,
            budget=_ReadBudget(max_bytes, max_frames, what),
            payload_keys=payload_keys,
        )


async def _read_frames(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    path: str,
    kinds: frozenset[str],
    head: int,
    page_size: int,
    budget: _ReadBudget,
    after: int = 0,
    payload_keys: frozenset[str] = frozenset(),
    options: tuple[tuple[str, str], ...] = (),
) -> list[_HistoryFrame]:
    """The frames of *kinds* after *after* up to *head*. Call inside a HistoryDeadline."""
    params = [("show_internal", "true"), *(("kind", k) for k in sorted(kinds)), *options]
    params.extend(("payload_key", key) for key in sorted(payload_keys))
    frames: list[_HistoryFrame] = []
    cursor = after
    while cursor < head:
        page, size = await _read_json(
            client,
            path,
            remaining=budget.remaining,
            params=[*params, ("after", cursor), ("limit", page_size)],
            what=budget.what,
        )
        budget.bytes_read += size
        if not isinstance(page, list):
            raise ValueError("Durable history page must be an array")
        if not page:
            return frames
        for row in page:
            cursor = _row_seq(row, session_id=session_id, previous=cursor)
            if cursor > head:
                return frames
            if row.get("kind") not in kinds:
                raise ValueError(
                    f"Forge answered a kind-filtered log read with a {row.get('kind')!r} "
                    "frame; it predates the kind filter. Upgrade Forge to this broker's "
                    "release"
                )
            if payload_keys:
                _require_projected(row, payload_keys)
            frames.append(_history_frame(row, session_id=session_id))
            budget.count_frame()
    return frames


def _require_projected(row: dict, payload_keys: frozenset[str]) -> None:
    """Refuse a row Forge did not reduce to *payload_keys*: it predates the projection."""
    payload = row.get("payload")
    if isinstance(payload, dict) and payload and payload.keys() <= payload_keys:
        return
    raise ValueError(
        f"Forge answered a projected log read (payload_key={sorted(payload_keys)}) with a "
        f"{row.get('kind')!r} frame it did not reduce to those keys; it predates the "
        "projection. Upgrade Forge to this broker's release"
    )


async def fetch_durable_history(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    path: str,
    head: int,
    timeout_seconds: float,
    page_size: int,
    max_frames: int,
    max_bytes: int,
    tool_output: ToolOutput = ToolOutput.ELIDED,
) -> list[dict]:
    """The conversation of the log up to a frozen *head*, folded with Forge's rebuild.

    The same turns ``rebuild_turns`` makes of the whole log, from a read that follows the
    size of the conversation instead of its tool output (117 of 128 MB on one session):

    * ``SETTLED_KINDS`` first. Up to the last settled agent turn these rows are the whole
      transcript, so its raw frames are never read.
    * Then every frame the rebuild folds (``REBUILD_KINDS``) after that turn: the open one.
      Terminal frames the next row repaints over are left out; they fold to the same turns.
    * Each large tool result arrives as a placeholder. ``fetch_tool_result`` reads one
      result's text, ``tool_output=ONCE`` reads them all.

    A conversation with a text repair is read whole, texts included: a repair is bound to
    the exact digest of the turn, and made from the raw frames of settled turns.
    """
    what = "Durable conversation history"
    read = partial(
        _read_frames,
        client,
        session_id=session_id,
        path=path,
        page_size=page_size,
        budget=_ReadBudget(max_bytes, max_frames, what),
    )

    async def read_raw(output: ToolOutput, *, after: int, upto: int) -> list[_HistoryFrame]:
        # A Forge without these options sends the rows as stored: the same turns, larger.
        options = (("collapse_terminal_runs", "true"), ("tool_output", output.value))
        return await read(kinds=REBUILD_KINDS, after=after, head=upto, options=options)

    async with HistoryDeadline(timeout_seconds, what):
        markers = await read(
            kinds=SETTLED_KINDS, head=head, options=(("tool_output", tool_output.value),)
        )
        if _is_text_repaired(markers, session_id):
            whole = await read_raw(ToolOutput.ONCE, after=0, upto=head)
            return rebuild_turns(whole).turns
        # An imported native history is raw frames only, up to its marker.
        imported = _last_seq(markers, lambda row: row.kind == HISTORY_IMPORT_KIND)
        settled = max(imported, _last_seq(markers, settles_agent_turn))
        frames = await read_raw(tool_output, after=0, upto=imported)
        frames += [
            row for row in markers if imported < row.seq <= settled and row.kind != RESULT_KIND
        ]
        frames += await read_raw(tool_output, after=settled, upto=head)
    return rebuild_turns(frames).turns


def _last_seq(rows: list[_HistoryFrame], wanted: Callable[[_HistoryFrame], bool]) -> int:
    return max((row.seq for row in rows if wanted(row)), default=0)


def _is_text_repaired(markers: list[_HistoryFrame], session_id: str) -> bool:
    """True when the rebuild repairs a settled turn's text.

    Either a repair is stored, or an aggregate-only turn has the id of a native result's
    turn, so its text blocks can be recovered from that turn's raw frames.
    """
    if any(row.kind == REPAIR_KIND for row in markers):
        return True
    native = {
        assistant_turn_id(session_id, row.seq)
        for row in markers
        if row.kind == RESULT_KIND and is_native_result(row.payload)
    }
    turns = (row.payload.get("turn") for row in markers if row.kind == TURN_ROW_KIND)
    return any(
        turn["id"] in native
        for turn in turns
        if isinstance(turn, dict) and is_legacy_text_turn(turn)
    )


async def fetch_tool_result(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    path: str,
    placeholder: dict,
    timeout_seconds: float,
    max_bytes: int,
) -> dict:
    """The tool result *placeholder* stands for, with its text, read from the log."""
    tool_use_id = placeholder["tool_use_id"]
    what = f"Tool result {tool_use_id}"
    async with HistoryDeadline(timeout_seconds, what):
        rows, _ = await _read_json(
            client,
            path,
            remaining=max_bytes,
            params=[("show_internal", "true"), ("tool_use_id", tool_use_id)],
            what=what,
        )
    if not isinstance(rows, list):
        raise ValueError("Durable history page must be an array")
    seq = 0
    texts: dict[tuple, Any] = {}
    for row in rows:
        seq = _row_seq(row, session_id=session_id, previous=seq)
        frame = _history_frame(row, session_id=session_id)
        blocks = tool_blocks_of(frame.kind, frame.payload)
        if not blocks or not all(names_tool(block, tool_use_id) for block in blocks):
            raise ValueError(
                f"Forge answered a read of tool result {tool_use_id} with other frames; it "
                "predates that lookup. Upgrade Forge to this broker's release"
            )
        texts |= tool_result_texts(blocks)
    found = restore_tool_result_body(placeholder, texts)
    if found is placeholder:
        raise ValueError(f"The session log holds no text for tool result {tool_use_id}")
    return found


def merge_history_turns(durable: list[dict], local: list[dict]) -> list[dict]:
    """Prefer the durable prefix while preserving richer matches and a local tail.

    Identity anchors must agree in order. An unmatched local turn inside the
    durable span, competing tails, or no overlap is ambiguous: preserve the
    existing cache instead of guessing which conversation a turn belongs to.
    """
    if not local:
        return durable
    if not durable:
        return local
    durable_ids = [turn["id"] for turn in durable]
    local_ids = [turn["id"] for turn in local]
    if len(set(durable_ids)) != len(durable_ids) or len(set(local_ids)) != len(local_ids):
        raise ValueError("History contains duplicate turn identities")
    durable_positions = {turn_id: index for index, turn_id in enumerate(durable_ids)}
    matches = [index for index, turn_id in enumerate(local_ids) if turn_id in durable_positions]
    if not matches:
        raise ValueError("Local and durable histories have no unambiguous identity overlap")
    last_match = matches[-1]
    if matches != list(range(last_match + 1)):
        raise ValueError("Local history contains unmatched turns within the durable span")
    shared_positions = [durable_positions[local_ids[index]] for index in matches]
    if shared_positions != sorted(shared_positions):
        raise ValueError("Local and durable history order disagrees")
    tail = local[last_match + 1 :]
    if tail and shared_positions[-1] != len(durable) - 1:
        raise ValueError("Local and durable histories contain competing tails")
    local_by_id = {turn["id"]: turn for turn in local[: last_match + 1]}
    merged = [
        _merge_matching_turn(turn, local_by_id[turn["id"]]) if turn["id"] in local_by_id else turn
        for turn in durable
    ]
    return [*merged, *tail]


def _merge_matching_turn(durable: dict, local: dict) -> dict:
    if durable.get("role") != local.get("role"):
        raise ValueError("Matching history identities have different roles")
    durable, local = _with_texts_of(durable, local), _with_texts_of(local, durable)
    replacement = repair_legacy_turn(local, durable)
    if replacement is not None:
        return replacement
    # Public raw replay has captured boundaries but may lack native IDs/phases
    # added by a verified repair. Preserve the enriched local projection only
    # when exact ordered prose and all nontext content agree with durable data.
    metadata = local.get("metadata")
    proof = metadata.get(REPAIR_KEY) if isinstance(metadata, dict) else None
    if isinstance(proof, dict) and proof.get("digest") == projection_digest(local):

        def comparable(turn):
            return [
                {"type": "text", "text": part.get("text")} if part.get("type") == "text" else part
                for part in turn.get("parts", [])
            ]

        if comparable(local) == comparable(durable):
            return local
    content = _richer_prefix(durable.get("content", ""), local.get("content", ""))
    parts = _richer_prefix(durable.get("parts", []), local.get("parts", []))
    return {
        **durable,
        **local,
        "content": content,
        "parts": parts,
        "metadata": {**local.get("metadata", {}), **durable.get("metadata", {})},
    }


def _with_texts_of(turn: dict, other: dict) -> dict:
    """``turn`` with the tool result texts it left in the log and ``other`` still has."""
    if not lacks_tool_output([turn]):
        return turn
    texts = tool_result_texts(other.get("parts") or [])
    return {**turn, "parts": [restore_tool_result_body(part, texts) for part in turn["parts"]]}


def _richer_prefix(durable, local):
    if durable == local[: len(durable)]:
        return local
    if local == durable[: len(local)]:
        return durable
    raise ValueError("Matching history identities contain conflicting content")
