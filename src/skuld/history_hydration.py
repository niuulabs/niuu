"""Bounded durable-history reads and conservative local-cache reconciliation."""

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

import httpx

from niuu.cap_telemetry import record_cap_hit
from niuu.domain.text_projection import REPAIR_KEY, projection_digest, repair_legacy_turn
from niuu.domain.transcript_rebuild import REBUILD_KINDS, rebuild_turns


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
    collapse_terminal_runs: bool = False,
    payload_keys: frozenset[str] = frozenset(),
    what: str = "Durable session state",
    latest_by: Callable[[_HistoryFrame], str | None] | None = None,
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

    With *latest_by*, a state that is logged again at every change (a peer message is
    written whole each time it is accepted, handed over or taken) is folded as it
    streams: the function names the identity of a frame (``None`` for a frame that is
    kept as it is), and a later frame replaces the earlier one of the same identity.
    The budget then counts what is *kept*, the state itself, not every rewrite of it,
    so a long-lived session's restart is bounded by its state and not by how often that
    state changed. The frames come back in the order of their latest write.
    """
    wanted = kinds if payload_keys else kinds | _GAP_KINDS
    params = [("show_internal", "true"), *(("kind", k) for k in sorted(wanted))]
    params.extend(("payload_key", key) for key in sorted(payload_keys))
    if collapse_terminal_runs:
        # A Forge without the option returns every terminal frame: the same turns, larger.
        params.append(("collapse_terminal_runs", "true"))
    async with HistoryDeadline(timeout_seconds, what):
        frames: list[_HistoryFrame] = []
        latest: dict[str, tuple[_HistoryFrame, int]] = {}
        consumed = 0
        cursor = 0
        while cursor < head:
            # With latest_by, a page may be as large as what is left of the budget on its
            # own; what counts against it is what is kept (below).
            page, size = await _read_json(
                client,
                path,
                remaining=max_bytes if latest_by else max_bytes - consumed,
                params=[*params, ("after", cursor), ("limit", page_size)],
                what=what,
            )
            if not latest_by:
                consumed += size
            if not isinstance(page, list):
                raise ValueError("Durable history page must be an array")
            if not page:
                return _in_log_order(frames, latest)
            for row in page:
                cursor = _row_seq(row, session_id=session_id, previous=cursor)
                if cursor > head:
                    return _in_log_order(frames, latest)
                if row.get("kind") not in wanted:
                    raise ValueError(
                        f"Forge answered a kind-filtered log read with a {row.get('kind')!r} "
                        "frame; it predates the kind filter. Upgrade Forge to this broker's "
                        "release"
                    )
                if payload_keys:
                    _require_projected(row, payload_keys)
                frame = _history_frame(row, session_id=session_id)
                identity = latest_by(frame) if latest_by else None
                if identity is not None:
                    row_bytes = len(json.dumps(row))
                    previous = latest.pop(identity, None)
                    if previous is not None:
                        consumed -= previous[1]
                    # Re-inserted last: the dict keeps the order of the latest writes.
                    latest[identity] = (frame, row_bytes)
                    consumed += row_bytes
                    if consumed > max_bytes:
                        raise HistoryBudgetExceededError(MAX_BYTES_KNOB, what)
                else:
                    frames.append(frame)
                if len(frames) + len(latest) > max_frames:
                    raise HistoryBudgetExceededError(MAX_FRAMES_KNOB, what)
        return _in_log_order(frames, latest)


def _in_log_order(
    frames: list[_HistoryFrame], latest: dict[str, tuple[_HistoryFrame, int]]
) -> list[_HistoryFrame]:
    """The kept frames and the latest frame of each folded identity, by seq."""
    if not latest:
        return frames
    return sorted([*frames, *(frame for frame, _ in latest.values())], key=lambda f: f.seq)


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
) -> list[dict]:
    """The conversation of the log up to a frozen *head*, folded with Forge's rebuild.

    Reads only the kinds ``rebuild_turns`` folds (``REBUILD_KINDS``, the reducer seeds
    included: a room participant's reply is stored only as a ``conversation.turn`` seed)
    and asks Forge to drop the terminal frames the next row repaints over, which fold to
    the same turns. An interactive session's log is mostly pane repaints, and reading
    them all is what overran ``history_hydration_max_bytes`` on a restart. These are the
    rows Forge folds for its own conversation reads, so a restarted broker and Forge
    hold one history.
    """
    frames = await fetch_durable_state_frames(
        client,
        session_id=session_id,
        path=path,
        kinds=REBUILD_KINDS,
        head=head,
        timeout_seconds=timeout_seconds,
        page_size=page_size,
        max_frames=max_frames,
        max_bytes=max_bytes,
        collapse_terminal_runs=True,
        what="Durable conversation history",
    )
    return rebuild_turns(frames).turns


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


def _richer_prefix(durable, local):
    if durable == local[: len(durable)]:
        return local
    if local == durable[: len(local)]:
        return durable
    raise ValueError("Matching history identities contain conflicting content")
