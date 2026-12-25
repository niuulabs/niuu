"""Today's Forge asks map onto one Ledger ask per item, with option ids and declared text."""

from __future__ import annotations

from niuu.domain.notifications import NotificationAsk
from niuu.ledger_api import contract
from niuu.ledger_api.forge_mapping import map_notification_ask, option_id_for


def _ask(*items: dict) -> NotificationAsk:
    return NotificationAsk.model_validate({"items": list(items)})


def _valid(mapped) -> None:
    body = {"request_id": "r", **mapped.item}
    assert contract.schema_errors("item_create.input", body) == []
    assert contract.schema_errors("AskTerms", mapped.terms) == []


def test_multi_item_becomes_one_ask_per_item() -> None:
    ask = _ask(
        {
            "id": "ship",
            "kind": "question",
            "text": "Ship it?",
            "options": [{"label": "Yes (Recommended)"}, {"label": "No"}],
        },
        {"id": "note", "kind": "question", "text": "Anything else?"},
    )
    mapped = map_notification_ask(
        ask, notification_id="n-1", owner="agent:steve", decider="person:alex"
    )
    assert [m.forge_item_id for m in mapped] == ["ship", "note"]
    first, second = mapped
    assert first.item["producer_key"] == "forge/n-1/ship" and first.item["kind"] == "decision"
    assert [o["id"] for o in first.terms["options"]] == ["yes", "no"]
    assert first.terms["options"][0]["recommended"] is True
    assert first.terms["text"] == "none" and first.terms["select"] == "one"
    assert second.terms["options"] == [] and second.terms["text"] == "required"
    for m in mapped:
        _valid(m)
        assert m.item["owner"] == "agent:steve" and m.decider == "person:alex"


def test_declared_text_multi_select_default_and_deadline() -> None:
    ask = _ask(
        {
            "id": "pick",
            "kind": "question",
            "header": "Pick",
            "text": "Which?",
            "options": [{"label": "A", "description": "Do A"}, {"label": "B"}],
            "multi_select": True,
            "allow_text": True,
            "default": {"option": "B", "after": "PT4H"},
            "deadline": "2026-12-24T10:00:00Z",
        }
    )
    [m] = map_notification_ask(ask, notification_id="n", owner="agent:steve", decider="person:alex")
    assert m.terms["select"] == "many" and m.terms["text"] == "optional"
    assert (
        m.terms["options"][0]["next_step"] == "Do A"
        and m.terms["options"][0]["description"] == "Do A"
    )
    assert m.terms["default"] == {
        "option": "b",
        "after": "PT4H",
        "terms": "If you do not answer, “B” is chosen.",
    }
    assert m.terms["needed_by"] == "2026-12-24T10:00:00Z" and m.item["title"] == "Pick"
    assert m.option_ids == {"A": "a", "B": "b"}
    _valid(m)


def test_default_at_a_time_and_none() -> None:
    ask = _ask(
        {
            "id": "x",
            "kind": "question",
            "text": "T",
            "options": [{"label": "Go"}, {"label": "Stop"}],
            "default": {"option": "Go", "after": "2026-12-24T10:00:00+00:00"},
        },
        {
            "id": "y",
            "kind": "question",
            "text": "T",
            "options": [{"label": "Go"}, {"label": "Stop"}],
            "default": {"option": "none", "after": "PT1H"},
        },
    )
    x, y = map_notification_ask(
        ask, notification_id="n", owner="agent:steve", decider="person:alex"
    )
    assert x.terms["default"]["at"] == "2026-12-24T10:00:00Z"
    assert "default" not in y.terms


def test_action_items() -> None:
    ask = _ask({"id": "do", "kind": "action", "text": "Restart the router", "allow_text": True})
    [m] = map_notification_ask(ask, notification_id="n", owner="agent:steve", decider="person:alex")
    assert m.item["kind"] == "decision"  # A task carries no ask.
    assert [o["id"] for o in m.terms["options"]] == ["done"] and m.terms["text"] == "optional"
    assert m.option_ids == {"Done": "done"}
    _valid(m)


def test_long_and_multiline_titles_are_marked() -> None:
    long_text = "x" * 300
    ask = _ask(
        {"id": "a", "kind": "question", "text": long_text},
        {"id": "b", "kind": "question", "text": "First line\nmore"},
    )
    a, b = map_notification_ask(
        ask, notification_id="n", owner="agent:steve", decider="person:alex"
    )
    assert len(a.item["title"]) == 200 and a.item["title"].endswith("…") and a.title_shortened
    assert a.terms["question"] == long_text
    assert b.item["title"] == "First line" and b.title_shortened


def test_option_ids_are_unique_and_valid() -> None:
    taken: set[str] = set()
    ids = [
        option_id_for(label, taken)
        for label in ("Ship it!", "ship-it", "???", "Ship it?", "y" * 80)
    ]
    assert ids[:4] == ["ship-it", "ship-it-2", "option", "ship-it-3"]
    assert len(ids[4]) == 64
    for i in ids:
        assert contract.schema_errors("OptionId", i) == []


def test_forge_times_and_durations_become_contract_values() -> None:
    ask = _ask(
        {
            "id": "t",
            "kind": "question",
            "text": "When?",
            "options": [{"label": "Now"}, {"label": "Later"}],
            "default": {"option": "Now", "after": "PT1.5S"},
            "deadline": "2026-12-24 12:00+02:00",
        },
        {
            "id": "u",
            "kind": "question",
            "text": "When?",
            "options": [{"label": "Now"}, {"label": "Later"}],
            "default": {"option": "Later", "after": "2026-12-24T12:00:00.250+01:00"},
        },
    )
    t, u = map_notification_ask(
        ask, notification_id="n", owner="agent:steve", decider="person:alex"
    )
    assert t.terms["default"]["after"] == "PT1.5S"
    assert t.terms["needed_by"] == "2026-12-24T10:00:00Z"
    assert u.terms["default"]["at"] == "2026-12-24T11:00:00.250000Z"
    for m in (t, u):
        _valid(m)


def test_rfc3339_needs_a_zone() -> None:
    import pytest

    from niuu.ledger_api.forge_mapping import rfc3339

    with pytest.raises(ValueError):
        rfc3339("2026-12-24T12:00:00")
