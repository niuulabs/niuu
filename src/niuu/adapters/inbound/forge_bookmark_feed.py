"""Merge every Forge's bookmark list into one newest-first page (LEX-3516).

Each node pages its own bookmarks newest first by ``(created_at, id)``, continued from a
``before`` position (``niuu.domain.bookmark_cursor``). The fleet merge uses the same
order, with the instance id as the last tie-break, so the merged page is the true
newest prefix across nodes:

* A node that has more answers a full page (exactly ``limit`` rows) ending at its
  ``next_before``. Anything it holds beyond its page is older than every row it sent,
  so the newest ``limit`` merged rows never skip one of its unsent rows.
* A node's answer is checked in full; one that does not hold to this contract (bad
  JSON, a malformed row, rows out of order or not older than the position asked for,
  a continuation that does not match its last row or a short page that claims more)
  is treated as not answering.

The fleet cursor is base64url JSON ``{instance_id: "<µs>:<id>" | null}`` (``null``:
from that node's newest). Every node that answered keeps a boundary, including one
that gave no row to this page, so a bookmark added after page 1 is never served on
page 2 (it shows on a refresh). A node that did not answer keeps its position and is
asked again on the next page; but when every node left in the cursor is one that did
not answer, ``next_before`` is null: paging ends rather than looping on empty pages,
and ``unavailable`` names what was missed (a refresh asks every node again).
"""

from __future__ import annotations

import base64
import binascii
import heapq
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from niuu.domain.bookmark_cursor import BookmarkCursor, BookmarkCursorError


class FleetCursorError(ValueError):
    """A fleet ``before`` cursor that is not base64url JSON of node positions."""


class NodePageError(ValueError):
    """A node's answer that breaks the bookmark list contract."""


@dataclass(frozen=True)
class NodeBookmarks:
    """One node's page: rows newest first (each with its position) and its continuation."""

    items: list[tuple[BookmarkCursor, dict[str, Any]]]
    next_before: BookmarkCursor | None


def encode_fleet_cursor(positions: Mapping[str, BookmarkCursor | None]) -> str:
    raw = json.dumps(
        {node: (p.token() if p is not None else None) for node, p in sorted(positions.items())},
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_fleet_cursor(token: str) -> dict[str, BookmarkCursor | None]:
    padded = token + "=" * (-len(token) % 4)
    try:
        decoded = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    except (binascii.Error, UnicodeError, ValueError) as exc:
        raise FleetCursorError("before must be the next_before of a previous page") from exc
    if not isinstance(decoded, dict) or not decoded:
        raise FleetCursorError("before must be the next_before of a previous page")
    positions: dict[str, BookmarkCursor | None] = {}
    for node, value in decoded.items():
        if not node:
            raise FleetCursorError("before names an empty instance id")
        try:
            positions[node] = BookmarkCursor.parse(value) if value is not None else None
        except BookmarkCursorError as exc:
            raise FleetCursorError(f"before: {exc}") from exc
    return positions


def _row_position(item: Any) -> BookmarkCursor:
    if not isinstance(item, dict):
        raise NodePageError("a bookmark row is not an object")
    ident = item.get("id")
    if type(ident) is not int or ident < 1:
        raise NodePageError("a bookmark row has no positive integer id")
    created = item.get("created_at")
    if not isinstance(created, str):
        raise NodePageError("a bookmark row has no created_at")
    try:
        return BookmarkCursor.of(datetime.fromisoformat(created.replace("Z", "+00:00")), ident)
    except (ValueError, BookmarkCursorError) as exc:
        raise NodePageError(f"a bookmark row has a bad created_at: {exc}") from exc


def parse_node_page(
    payload: Any, *, limit: int | None, before: BookmarkCursor | None
) -> NodeBookmarks:
    """One node's ``GET /bookmarks`` answer, checked against the list contract."""
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise NodePageError("the answer has no items list")
    if "next_before" not in payload:
        raise NodePageError("the answer has no next_before")
    items = [(_row_position(item), item) for item in payload["items"]]
    positions = [position for position, _ in items]
    if any(newer <= older for newer, older in zip(positions, positions[1:], strict=False)):
        raise NodePageError("rows are not strictly newest first")
    if before is not None and positions and positions[0] >= before:
        raise NodePageError("rows are not older than the position asked for")
    if limit is not None and len(items) > limit:
        raise NodePageError("more rows than the limit")
    raw_next = payload["next_before"]
    if raw_next is None:
        return NodeBookmarks(items, None)
    try:
        next_before = BookmarkCursor.parse(raw_next)
    except BookmarkCursorError as exc:
        raise NodePageError(f"next_before: {exc}") from exc
    if limit is None or len(items) != limit or next_before != positions[-1]:
        raise NodePageError("next_before does not continue from a full page's last row")
    return NodeBookmarks(items, next_before)


def merge_bookmarks(
    pages: Mapping[str, NodeBookmarks],
    *,
    previous: Mapping[str, BookmarkCursor | None],
    retry: set[str],
    limit: int | None,
) -> tuple[list[dict[str, Any]], dict[str, BookmarkCursor | None] | None]:
    """The merged page and the next positions (``None`` when paging ends).

    ``previous`` is each node's position for this request; nodes in ``retry`` did not
    answer and keep it.
    """
    streams = [
        [(position, node, item) for position, item in page.items] for node, page in pages.items()
    ]
    merged = list(heapq.merge(*streams, key=lambda row: (row[0], row[1]), reverse=True))
    taken = merged if limit is None else merged[:limit]
    positions: dict[str, BookmarkCursor | None] = {}
    for node, page in pages.items():
        mine = [position for position, owner, _ in taken if owner == node]
        if mine:
            if len(mine) < len(page.items) or page.next_before is not None:
                positions[node] = mine[-1]
            continue
        if page.items:
            # Nothing of it on this page: hold its boundary where this page saw it.
            positions[node] = previous.get(node) or page.items[0][0].just_above()
    for node in retry:
        positions[node] = previous.get(node)
    if not positions or set(positions) <= retry:
        return [item for _, _, item in taken], None
    return [item for _, _, item in taken], positions
