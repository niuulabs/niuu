"""How today's Forge asks map onto Ledger asks (docs/ledger-api/forge-ask-mapping.md).

A Forge question notification carries up to eight items, each with labelled options,
``multi_select``, ``allow_text`` and a default named by label. A Ledger ask is one per
item, with stable option ids, declared free text and a default named by option id. This
module is the one place that translation is written, for Forge's ask loop and for tests.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from niuu.domain.notifications import (
    ASK_DEFAULT_NONE,
    ISO_DURATION_PATTERN,
    RECOMMENDED_LABEL_SUFFIX,
    AskItem,
    NotificationAsk,
)

#: The contract's longest item title and option id (schemas: Title, OptionId).
TITLE_MAX_CHARS = 200
OPTION_ID_MAX_CHARS = 64
#: What an action item with no options is answered with.
#: Why such an item exists; the notification says no more about it.
REASON = "An agent asked this through a Forge notification."
ACTION_DONE_OPTION = {
    "id": "done",
    "label": "Done",
    "next_step": "The asking agent learns that you did it.",
}
_NOT_ID = re.compile(r"[^a-z0-9]+")


@dataclass(frozen=True)
class MappedAsk:
    """One Forge ask item as one Ledger item plus its ask."""

    forge_item_id: str
    item: dict[str, Any]
    terms: dict[str, Any]
    #: ``ask_open``'s decider: the person the notification is for.
    decider: str
    #: Forge label -> Ledger option id, for reading old answers and defaults.
    option_ids: dict[str, str] = field(default_factory=dict)
    #: True when the title had to be shortened (the full text is the ask's question).
    title_shortened: bool = False


def option_id_for(label: str, taken: set[str]) -> str:
    """A stable option id from a label: lowercase, dashes, the legacy suffix dropped, unique."""
    base = label.strip()
    if base.lower().endswith(RECOMMENDED_LABEL_SUFFIX):
        base = base[: -len(RECOMMENDED_LABEL_SUFFIX)]
    slug = _NOT_ID.sub("-", base.lower()).strip("-")[:OPTION_ID_MAX_CHARS].strip("-") or "option"
    candidate, n = slug, 2
    while candidate in taken:
        suffix = f"-{n}"
        candidate = slug[: OPTION_ID_MAX_CHARS - len(suffix)].rstrip("-") + suffix
        n += 1
    taken.add(candidate)
    return candidate


def rfc3339(value: str) -> str:
    """A timestamp Forge accepted (``fromisoformat``, with a zone) as RFC 3339 UTC."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"{value!r} has no timezone")
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _title(item: AskItem) -> tuple[str, bool]:
    source = (item.header or item.text).strip()
    first_line = source.splitlines()[0].strip() if source else source
    if len(first_line) <= TITLE_MAX_CHARS and first_line == source:
        return first_line, False
    if len(first_line) <= TITLE_MAX_CHARS:
        return first_line, True
    return first_line[: TITLE_MAX_CHARS - 1].rstrip() + "…", True


def _text_mode(item: AskItem, has_options: bool) -> str:
    """Free text only where declared: optional when allow_text is true, required with no options."""
    if not has_options:
        return "required"
    return "optional" if item.allow_text is True else "none"


def map_item(item: AskItem, *, notification_id: str, owner: str, decider: str) -> MappedAsk:
    """One Forge ask item as a Ledger ``item_create`` body (without request_id) and its ask.

    ``owner`` is responsible for the work the question is about (the asking agent); ``decider``
    is the person who answers.
    """
    taken: set[str] = set()
    option_ids: dict[str, str] = {}
    options: list[dict[str, Any]] = []
    for option in item.options or []:
        option_id = option_id_for(option.label, taken)
        option_ids[option.label] = option_id
        mapped: dict[str, Any] = {
            "id": option_id,
            "label": option.label,
            "next_step": option.description or f"The asking agent receives “{option.label}”.",
        }
        if option.description:
            mapped["description"] = option.description
        if option.is_recommended:
            mapped["recommended"] = True
        options.append(mapped)
    if item.kind == "action" and not options:
        options.append(dict(ACTION_DONE_OPTION))
        option_ids[ACTION_DONE_OPTION["label"]] = ACTION_DONE_OPTION["id"]
    terms: dict[str, Any] = {
        "question": item.text,
        "options": options,
        "select": "many" if item.multi_select is True else "one",
        "text": _text_mode(item, bool(options)),
    }
    if item.default is not None and item.default.option != ASK_DEFAULT_NONE:
        label = item.default.option
        default: dict[str, Any] = {
            "option": option_ids[label],
            "terms": f"If you do not answer, “{label}” is chosen.",
        }
        if ISO_DURATION_PATTERN.match(item.default.after):
            default["after"] = item.default.after
        else:
            default["at"] = rfc3339(item.default.after)
        terms["default"] = default
    if item.deadline is not None:
        terms["needed_by"] = rfc3339(item.deadline)
    title, shortened = _title(item)
    body = {
        "producer_key": f"forge/{notification_id}/{item.id}",
        "owner": owner,
        # Also for something the person does: the answer is asked of them, and a task carries
        # no ask.
        "kind": "decision",
        "title": title,
        "reason": REASON,
    }
    return MappedAsk(
        forge_item_id=item.id,
        item=body,
        terms=terms,
        decider=decider,
        option_ids=option_ids,
        title_shortened=shortened,
    )


def map_notification_ask(
    ask: NotificationAsk, *, notification_id: str, owner: str, decider: str
) -> list[MappedAsk]:
    """Every item of a Forge question as its own Ledger item and ask, in order."""
    return [
        map_item(item, notification_id=notification_id, owner=owner, decider=decider)
        for item in ask.items
    ]
