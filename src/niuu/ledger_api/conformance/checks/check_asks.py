"""Asks: decider, asking agent, recipient, revision and digest; declared text (promise 2)."""

from __future__ import annotations

import time

import pytest

from niuu.ledger_api.conformance.harness import Harness
from niuu.ledger_api.contract import parse_timestamp

#: A Ledger may write its timestamps to the second: two of them may be that far off.
TIMESTAMP_ROUNDING_S = 1.0
#: Between two revisions, so the later one shows a later time even at second precision.
REBASE_GAP_S = 1.1


def test_ask_fields_and_digest(ledger: Harness) -> None:
    """Revision 1, open, its decider, asking agent from the credential, a recomputable
    digest."""
    item, ask = ledger.item_with_ask()
    assert ask["revision"] == 1 and ask["state"] == "open"
    assert ask["item_id"] == item["item_id"]
    assert ask["decider"] == ledger.owner.principal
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


def test_the_decider_is_a_person_the_ledger_knows(ledger: Harness) -> None:
    """An ask may name another person; an agent, or somebody unknown, is validation_failed."""
    item = ledger.create_item(owner=ledger.agent.principal)
    for nobody in (
        ledger.agent.principal,
        ledger.other_agent.principal,
        f"person:cf-nobody-{ledger.run_id}",
    ):
        body = {
            "request_id": ledger.rid("ask"),
            "item_id": item["item_id"],
            "decider": nobody,
            "terms": ledger.terms(),
        }
        reply = ledger.agent.client.call("ask_open", body)
        assert reply.code == "validation_failed", f"{nobody}: {reply.describe()}"
    assert "ask_id" not in ledger.get_item(item["item_id"], by="agent")["item"]
    ask = ledger.open_ask(item["item_id"], decider=ledger.other_owner)
    assert ask["decider"] == ledger.other_owner and ask["digest"] == ledger.digest_of(ask)


def test_an_ask_naming_no_decider_goes_to_the_default(ledger: Harness) -> None:
    """whoami's default_decider answers it; a tenant without one refuses (validation_failed)."""
    item = ledger.create_item()
    body = {"request_id": ledger.rid("ask"), "item_id": item["item_id"], "terms": ledger.terms()}
    reply = ledger.agent.client.call("ask_open", body)
    if ledger.default_decider is None:
        assert reply.code == "validation_failed", reply.describe()
    else:
        assert reply.result["ask"]["decider"] == ledger.default_decider


def test_one_ask_per_item(ledger: Harness) -> None:
    """A second ask on the same item is ask_exists."""
    item, _ = ledger.item_with_ask()
    reply = ledger.agent.client.call(
        "ask_open",
        {
            "request_id": ledger.rid("ask"),
            "item_id": item["item_id"],
            "decider": ledger.owner.principal,
            "terms": ledger.terms(),
        },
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
            "decider": ledger.owner.principal,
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
    assert revised["decider"] == ask["decider"] and revised["asking_agent"] == ask["asking_agent"]


def test_other_agents_cannot_revise_or_withdraw(ledger: Harness) -> None:
    """Only the asking agent, the decider or an answer authority revises or withdraws an ask."""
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


def _default_delay_s(ask: dict) -> float:
    due, revised = parse_timestamp(ask["default_due_at"]), parse_timestamp(ask["revised_at"])
    return (due - revised).total_seconds()


def _assert_rebased(now: dict, before: dict) -> None:
    """A new revision: the decider's permission is reset and the PT1H default counts from it."""
    assert now["default_permitted"] is False
    assert parse_timestamp(now["default_due_at"]) > parse_timestamp(before["default_due_at"])
    assert abs(_default_delay_s(now) - 3600) <= TIMESTAMP_ROUNDING_S


def test_consequences_are_bound_to_the_revision(ledger: Harness) -> None:
    """Open ask: a new dependent, its title, or the item's title or body makes a new revision."""
    default = {"option": "approve", "after": "PT1H", "terms": "t"}
    item, ask = ledger.item_with_ask(default=default)
    assert ledger.permit(ask).ok
    task = ledger.create_item(kind="task", title="Ship to everyone")
    time.sleep(REBASE_GAP_S)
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
    assert bound["dependents"] == [
        {"item_id": task["item_id"], "title": "Ship to everyone", "options": ["approve"]}
    ]
    _assert_rebased(bound, ask)
    assert ledger.answer(ask, ["approve"]).code == "ask_stale"
    steps = [
        (task["item_id"], {"title": "Ship to everyone, now"}),
        (item["item_id"], {"title": "Renamed while asked"}),
        (item["item_id"], {"body": "A new reason"}),
    ]
    previous = bound
    for target, change in steps:
        assert ledger.permit(previous).ok
        time.sleep(REBASE_GAP_S)
        current = ledger.get_item(target)["item"]
        ledger.agent.client.call(
            "item_update",
            {
                "request_id": ledger.rid("upd"),
                "item_id": target,
                "if_revision": current["revision"],
                **change,
            },
        ).result
        now = ledger.get_ask(ask["ask_id"])
        assert now["revision"] == previous["revision"] + 1, change
        assert now["digest"] == ledger.digest_of(now)
        _assert_rebased(now, previous)
        assert ledger.answer(previous, ["approve"]).code == "ask_stale"
        previous = now
    # A dependent's body is not shown: the decider's card, permission and default stay as they are.
    assert ledger.permit(previous).ok
    current = ledger.get_item(task["item_id"])["item"]
    ledger.agent.client.call(
        "item_update",
        {
            "request_id": ledger.rid("upd"),
            "item_id": task["item_id"],
            "if_revision": current["revision"],
            "body": "Progress so far",
        },
    ).result
    kept = ledger.get_ask(ask["ask_id"])
    for member in ("revision", "digest", "default_due_at"):
        assert kept[member] == previous[member], member
    assert kept["default_permitted"] is True
    assert previous["item_title"] == "Renamed while asked"
    assert previous["dependents"][0]["title"] == "Ship to everyone, now"
    assert ledger.answer(previous, ["approve"]).ok


def test_fractional_default_durations(ledger: Harness) -> None:
    """A default after PT0.5S is accepted and falls due from the revision."""
    _, ask = ledger.item_with_ask(default={"option": "approve", "after": "PT0.5S", "terms": "t"})
    assert ask["terms"]["default"]["after"] == "PT0.5S"
    assert abs(_default_delay_s(ask) - 0.5) <= TIMESTAMP_ROUNDING_S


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
