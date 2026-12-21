"""Asks: owner, asking agent, recipient, revision and digest; declared text (promise 2)."""

from __future__ import annotations

import pytest

from niuu.ledger_api.conformance.harness import Harness


def test_ask_fields_and_digest(ledger: Harness) -> None:
    """Revision 1, open, owner from the item, asking agent from the credential, a recomputable
    digest."""
    item, ask = ledger.item_with_ask()
    assert ask["revision"] == 1 and ask["state"] == "open"
    assert ask["item_id"] == item["item_id"]
    assert ask["owner"] == item["owner"] == ledger.owner.principal
    assert ask["asking_agent"] == ledger.agent.principal
    assert ask["recipient"] == ledger.agent.principal
    assert ask["ready"] is True and ask["acceptances"] == []
    assert ask["digest"] == ledger.digest_of(ask)
    shown = ledger.get_item(item["item_id"])
    assert shown["item"]["ask_id"] == ask["ask_id"] and shown["item"]["ask_state"] == "open"
    assert shown["ask"]["digest"] == ask["digest"]


def test_named_recipient_is_kept(ledger: Harness) -> None:
    """A recipient other than the asking agent is kept and covered by the digest."""
    _, ask = ledger.item_with_ask(recipient=ledger.other_agent.principal)
    assert ask["recipient"] == ledger.other_agent.principal
    assert ask["digest"] == ledger.digest_of(ask)


def test_one_ask_per_item(ledger: Harness) -> None:
    """A second ask on the same item is ask_exists."""
    item, _ = ledger.item_with_ask()
    reply = ledger.agent.client.call(
        "ask_open",
        {"request_id": ledger.rid("ask"), "item_id": item["item_id"], "terms": ledger.terms()},
    )
    assert reply.code == "ask_exists", reply.describe()


@pytest.mark.parametrize(
    ("case", "over"),
    [
        ("no options and no text", {"options": [], "text": "none"}),
        (
            "two recommended",
            {
                "options": [
                    {"id": "a", "label": "A", "next_step": "a", "recommended": True},
                    {"id": "b", "label": "B", "next_step": "b", "recommended": True},
                ]
            },
        ),
        (
            "repeated option id",
            {
                "options": [
                    {"id": "a", "label": "A", "next_step": "a"},
                    {"id": "a", "label": "B", "next_step": "b"},
                ]
            },
        ),
        (
            "repeated label",
            {
                "options": [
                    {"id": "a", "label": "A", "next_step": "a"},
                    {"id": "b", "label": "A", "next_step": "b"},
                ]
            },
        ),
        (
            "default on an unknown option",
            {"default": {"option": "nope", "after": "PT1H", "terms": "t"}},
        ),
        ("an unknown term", {"colour": "blue"}),
        (
            "a default where text is required",
            {"text": "required", "default": {"option": "approve", "after": "PT1H", "terms": "t"}},
        ),
    ],
)
def test_invalid_terms_are_refused(ledger: Harness, case: str, over: dict) -> None:
    """Terms that break the ask rules are validation_failed and write nothing."""
    item = ledger.create_item()
    reply = ledger.agent.client.call(
        "ask_open",
        {
            "request_id": ledger.rid("ask"),
            "item_id": item["item_id"],
            "terms": ledger.terms(**over),
        },
    )
    assert reply.code == "validation_failed", f"{case}: {reply.describe()}"
    assert "ask_id" not in ledger.get_item(item["item_id"])["item"]


def test_revision_changes_the_digest(ledger: Harness) -> None:
    """ask_revise writes revision 2 with a new, recomputable digest; a stale if_revision is
    ask_stale."""
    _, ask = ledger.item_with_ask()
    stale = ledger.agent.client.call(
        "ask_revise",
        {
            "request_id": ledger.rid("rev"),
            "ask_id": ask["ask_id"],
            "if_revision": 5,
            "terms": ledger.terms(),
        },
    )
    assert stale.code == "ask_stale", stale.describe()
    revised = ledger.agent.client.call(
        "ask_revise",
        {
            "request_id": ledger.rid("rev"),
            "ask_id": ask["ask_id"],
            "if_revision": 1,
            "terms": ledger.terms(question="Ship it this week?"),
        },
    ).result["ask"]
    assert revised["revision"] == 2 and revised["state"] == "open"
    assert revised["digest"] != ask["digest"]
    assert revised["digest"] == ledger.digest_of(revised)
    assert revised["owner"] == ask["owner"] and revised["asking_agent"] == ask["asking_agent"]


def test_other_agents_cannot_revise_or_withdraw(ledger: Harness) -> None:
    """Only the asking agent, the owner or an answer authority revises or withdraws an ask."""
    _, ask = ledger.item_with_ask()
    revise = ledger.other_agent.client.call(
        "ask_revise",
        {
            "request_id": ledger.rid("rev"),
            "ask_id": ask["ask_id"],
            "if_revision": 1,
            "terms": ledger.terms(),
        },
    )
    assert revise.code == "forbidden", revise.describe()
    withdraw = ledger.other_agent.client.call(
        "ask_withdraw", {"request_id": ledger.rid("wd"), "ask_id": ask["ask_id"]}
    )
    assert withdraw.code == "forbidden", withdraw.describe()


def test_withdrawn_ask_is_final(ledger: Harness) -> None:
    """A withdrawn ask cannot be revised or withdrawn again (ask_closed)."""
    _, ask = ledger.item_with_ask()
    withdrawn = ledger.agent.client.call(
        "ask_withdraw",
        {"request_id": ledger.rid("wd"), "ask_id": ask["ask_id"], "reason": "not needed"},
    ).result["ask"]
    assert withdrawn["state"] == "withdrawn"
    revise = ledger.agent.client.call(
        "ask_revise",
        {
            "request_id": ledger.rid("rev"),
            "ask_id": ask["ask_id"],
            "if_revision": 1,
            "terms": ledger.terms(),
        },
    )
    assert revise.code == "ask_closed", revise.describe()
    again = ledger.agent.client.call(
        "ask_withdraw", {"request_id": ledger.rid("wd"), "ask_id": ask["ask_id"]}
    )
    assert again.code == "ask_closed", again.describe()


def test_consequences_are_bound_to_the_revision(ledger: Harness) -> None:
    """While an ask is open, a new conditional dependent or a new title is a new revision."""
    item, ask = ledger.item_with_ask()
    task = ledger.create_item(kind="task")
    ledger.agent.client.call(
        "edge_add",
        {
            "request_id": ledger.rid("edge"),
            "from": task["item_id"],
            "to": item["item_id"],
            "condition": {"ask_id": ask["ask_id"], "options": ["approve"]},
        },
    ).result
    bound = ledger.get_ask(ask["ask_id"])
    assert bound["revision"] == 2 and bound["digest"] == ledger.digest_of(bound)
    assert bound["dependents"] == [{"item_id": task["item_id"], "options": ["approve"]}]
    stale = ledger.answer(ask, ["approve"])
    assert stale.code == "ask_stale", stale.describe()
    current = ledger.get_item(item["item_id"])["item"]
    ledger.agent.client.call(
        "item_update",
        {
            "request_id": ledger.rid("upd"),
            "item_id": item["item_id"],
            "if_revision": current["revision"],
            "title": "Renamed while asked",
        },
    ).result
    renamed = ledger.get_ask(ask["ask_id"])
    assert renamed["revision"] == 3 and renamed["item_title"] == "Renamed while asked"
    assert ledger.answer(bound, ["approve"]).code == "ask_stale"
    assert ledger.answer(renamed, ["approve"]).ok


def test_options_named_by_dependents_keep_their_meaning(ledger: Harness) -> None:
    """A revision cannot remove or reword an option a pending edge names (option_in_use)."""
    item, ask = ledger.item_with_ask()
    task = ledger.create_item(kind="task")
    ledger.agent.client.call(
        "edge_add",
        {
            "request_id": ledger.rid("edge"),
            "from": task["item_id"],
            "to": item["item_id"],
            "condition": {"ask_id": ask["ask_id"], "options": ["approve"]},
        },
    ).result
    current = ledger.get_ask(ask["ask_id"])
    reworded = ledger.terms()
    reworded["options"][0] = {**reworded["options"][0], "label": "Reject everything"}
    reply = ledger.agent.client.call(
        "ask_revise",
        {
            "request_id": ledger.rid("rev"),
            "ask_id": ask["ask_id"],
            "if_revision": current["revision"],
            "terms": reworded,
        },
    )
    assert reply.code == "option_in_use", reply.describe()
    reasked = ledger.terms(question="Ship it on Monday?")
    assert ledger.agent.client.call(
        "ask_revise",
        {
            "request_id": ledger.rid("rev"),
            "ask_id": ask["ask_id"],
            "if_revision": current["revision"],
            "terms": reasked,
        },
    ).ok
