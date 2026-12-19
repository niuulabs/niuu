"""Merge every Forge's bookmark list into one newest-first page (LEX-3516).

Each node pages its own bookmarks newest first by ``(created_at, id)``, continued from a
``before`` position (``niuu.domain.bookmark_cursor``). The fleet merge uses the same
order, with the instance id as the last tie-break, so the merged page is the true
newest prefix across nodes:

* A node that has more answers a full page (exactly ``limit`` rows) ending at its
  ``next_before``. Anything it holds beyond its page is older than every row it sent,
  so the newest ``limit`` merged rows never skip one of its unsent rows.
* A node's answer is checked in full, every row to the public bookmark shape and to
  JSON that can be sent on; one that does not hold to this contract is treated as not
  answering.

The fleet cursor is base64url JSON::

    {"nodes": {instance_id: "<µs>:<id>" | null}, "last": "<µs>:<id>", "last_node": id}

``nodes`` holds each node's position (``null``: from its newest). Every node that
answered keeps a boundary, including one that gave no row to the page, so a bookmark
added after page 1 is never served on page 2. ``last``/``last_node`` is the last row
the fleet emitted: every node is asked only for rows after it, so a page never holds a
row newer than an earlier page's, even from a node that was down and has recovered.
What a recovered node holds above that point (rows the client has not seen) comes back
on a refresh, which the ``session_bookmark`` hint or a pull-to-refresh starts.

A node that did not answer keeps its position and is asked again on the next page; but
when every node left in the cursor is one that did not answer, ``next_before`` is null:
paging ends rather than looping on empty pages, and ``unavailable`` names what was
missed.
"""

from __future__ import annotations

import base64
import binascii
import heapq
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from niuu.domain.bookmark_cursor import BookmarkCursor, BookmarkCursorError

_BASE64URL = re.compile(r"[A-Za-z0-9_-]+")
#: The public bookmark row a node returns: field -> accepted JSON types.
_ROW_FIELDS: dict[str, tuple[type, ...]] = {
    "id": (int,),
    "session_id": (str,),
    "turn_id": (str,),
    "seq": (int, type(None)),
    "role": (str,),
    "sender": (dict, type(None)),
    "excerpt": (str,),
    "excerpt_truncated": (bool,),
    "message_at": (str, type(None)),
    "created_at": (str,),
    "session_name": (str,),
    "agent_name": (str, type(None)),
    "project": (dict, type(None)),
}


class FleetCursorError(ValueError):
    """A fleet ``before`` cursor that is not one this host issued."""


class NodePageError(ValueError):
    """A node's answer that breaks the bookmark list contract."""


@dataclass(frozen=True)
class FleetCursor:
    nodes: dict[str, BookmarkCursor | None]
    last: tuple[BookmarkCursor, str] | None

    def bound_for(self, node: str) -> BookmarkCursor | None:
        """The position ``node`` is asked from: its own, never above the last row sent."""
        own = self.nodes.get(node)
        if self.last is None:
            return own
        last, last_node = self.last
        # Rows after (last, last_node) in (position, instance) descending order.
        bound = last.just_above() if node < last_node else last
        return bound if own is None else min(own, bound)


@dataclass(frozen=True)
class NodeBookmarks:
    """One node's page: rows newest first (each with its position) and its continuation."""

    items: list[tuple[BookmarkCursor, dict[str, Any]]]
    next_before: BookmarkCursor | None


def encode_fleet_cursor(cursor: FleetCursor) -> str:
    body: dict[str, Any] = {
        "nodes": {
            n: (p.token() if p is not None else None) for n, p in sorted(cursor.nodes.items())
        }
    }
    if cursor.last is not None:
        body["last"], body["last_node"] = cursor.last[0].token(), cursor.last[1]
    raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_fleet_cursor(token: str) -> FleetCursor:
    bad = FleetCursorError("before must be the next_before of a previous page")
    if not _BASE64URL.fullmatch(token):
        raise bad
    try:
        raw = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
        decoded = json.loads(raw)
    except (binascii.Error, UnicodeError, ValueError, RecursionError) as exc:
        raise bad from exc
    if not isinstance(decoded, dict) or set(decoded) - {"nodes", "last", "last_node"}:
        raise bad
    nodes = decoded.get("nodes")
    if not isinstance(nodes, dict) or not nodes or not all(nodes):
        raise bad
    try:
        positions = {
            node: BookmarkCursor.parse(value) if value is not None else None
            for node, value in nodes.items()
        }
        last = None
        if "last" in decoded or "last_node" in decoded:
            last_node = decoded.get("last_node")
            if not isinstance(last_node, str) or not last_node:
                raise bad
            last = (BookmarkCursor.parse(decoded.get("last")), last_node)
    except BookmarkCursorError as exc:
        raise FleetCursorError(f"before: {exc}") from exc
    return FleetCursor(positions, last)


def _row(item: Any) -> tuple[BookmarkCursor, dict[str, Any]]:
    """A node's bookmark row, checked to the public shape and to sendable JSON."""
    if not isinstance(item, dict):
        raise NodePageError("a bookmark row is not an object")
    for field, types in _ROW_FIELDS.items():
        value = item.get(field)
        if (
            field not in item
            or not isinstance(value, types)
            or (isinstance(value, bool) and bool not in types)
        ):
            raise NodePageError(f"a bookmark row has a bad {field}")
    if item["role"] not in ("user", "assistant") or not item["turn_id"]:
        raise NodePageError("a bookmark row has a bad role or turn_id")
    for field in ("sender", "project"):
        # Both are flat string maps on a Forge (a LEX-1910 sender, a project {id, role}).
        value = item[field]
        if value is not None and not all(
            isinstance(k, str) and isinstance(v, str) for k, v in value.items()
        ):
            raise NodePageError(f"a bookmark row has a bad {field}")
    row = {field: item[field] for field in _ROW_FIELDS}
    try:
        json.dumps(row, ensure_ascii=False, allow_nan=False).encode("utf-8")
        position = BookmarkCursor.of(
            datetime.fromisoformat(row["created_at"].replace("Z", "+00:00")), row["id"]
        )
    except (ValueError, TypeError, RecursionError, BookmarkCursorError) as exc:
        raise NodePageError(f"a bookmark row cannot be sent on: {exc}") from exc
    return position, row


def parse_node_page(
    payload: Any, *, limit: int | None, before: BookmarkCursor | None
) -> NodeBookmarks:
    """One node's ``GET /bookmarks`` answer, checked against the list contract."""
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise NodePageError("the answer has no items list")
    if "next_before" not in payload:
        raise NodePageError("the answer has no next_before")
    items = [_row(item) for item in payload["items"]]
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
    asked: Mapping[str, BookmarkCursor | None],
    previous_last: tuple[BookmarkCursor, str] | None,
    retry: set[str],
    limit: int | None,
) -> tuple[list[dict[str, Any]], FleetCursor | None]:
    """The merged page and the next cursor (``None`` when paging ends).

    ``asked`` is the position each node was asked from on this request; nodes in
    ``retry`` did not answer and keep it.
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
            positions[node] = asked.get(node) or page.items[0][0].just_above()
    for node in retry:
        positions[node] = asked.get(node)
    items = [item for _, _, item in taken]
    if not positions or set(positions) <= retry:
        return items, None
    last = (taken[-1][0], taken[-1][1]) if taken else previous_last
    return items, FleetCursor(positions, last)
