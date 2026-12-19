"""Merge every Forge's bookmark list into one newest-first page (LEX-3516).

Each node pages its own bookmarks by a local integer ``id`` (``before=<id>``). The
fleet cursor is the same base64url JSON ``{instance_id: id | null}`` the notification
feed uses: ``null`` means "from the node's newest"; a node missing from a cursor has
no older bookmarks left. Rows taken from one node are always a prefix of its page, so
its cursor never skips a row, even when clocks disagree.
"""

from __future__ import annotations

import heapq
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class NodeBookmarks:
    """One node's page: rows newest first, and whether it has older ones."""

    items: list[dict[str, Any]]
    has_more: bool


def _created(item: dict[str, Any]) -> float:
    value = item.get("created_at")
    if not isinstance(value, str):
        return 0.0
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _key(item: dict[str, Any]) -> tuple[float, str, int]:
    return (_created(item), str(item.get("instance_id") or ""), int(item.get("id") or 0))


def merge_bookmarks(
    pages: Mapping[str, NodeBookmarks],
    *,
    previous: Mapping[str, int | None],
    retry: set[str],
    limit: int | None,
) -> tuple[list[dict[str, Any]], dict[str, int | None] | None]:
    """The merged page and the next ``before`` positions (``None`` at the end).

    ``previous`` is each node's position for this request; nodes in ``retry`` (they
    did not answer) keep it, so the next page asks them again.
    """
    merged = list(heapq.merge(*(page.items for page in pages.values()), key=_key, reverse=True))
    taken = merged if limit is None else merged[:limit]
    positions: dict[str, int | None] = {}
    for instance_id, page in pages.items():
        mine = [item for item in taken if item.get("instance_id") == instance_id]
        if not mine:
            if page.items:
                positions[instance_id] = previous.get(instance_id)
            continue
        if len(mine) < len(page.items) or page.has_more:
            positions[instance_id] = int(mine[-1]["id"])
    for instance_id in retry:
        positions[instance_id] = previous.get(instance_id)
    return taken, positions or None
