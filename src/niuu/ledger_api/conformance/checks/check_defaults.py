"""Defaults and timers: owner permission, due time, the exact default, races (promise 3)."""

from __future__ import annotations

import time
from datetime import datetime

from niuu.ledger_api.client import Reply
from niuu.ledger_api.conformance.harness import Harness, race, race_calls

SHORT = "PT2S"


def _default(after: str = SHORT) -> dict:
    return {"option": "approve", "after": after, "terms": "If you do not answer, it ships."}


#: How long past default_due_at a check keeps retrying a default refused as not due: the
#: Ledger's clock and the suite's may differ a little.
CLOCK_SLACK_S = 10.0


def _wait_until_due(ask: dict) -> None:
    due = datetime.fromisoformat(ask["default_due_at"].replace("Z", "+00:00"))
    delay = (due - datetime.now(due.tzinfo)).total_seconds()
    if delay > 0:
        time.sleep(delay + 0.2)


def _default_when_due(ledger: Harness, ask: dict, options: list[str]) -> Reply:
    """A default answer, retried while the Ledger still says not due (clock skew)."""
    _wait_until_due(ask)
    deadline = time.monotonic() + CLOCK_SLACK_S
    while True:
        reply = ledger.answer(ask, options, basis="default")
        if reply.code != "default_not_due" or time.monotonic() > deadline:
            return reply
        time.sleep(0.25)


def test_default_needs_permission(ledger: Harness) -> None:
    """A due default the owner has not permitted is default_not_permitted; the ask waits."""
    _, ask = ledger.item_with_ask(default=_default())
    assert ask["default_permitted"] is False and "default_due_at" in ask
    reply = _default_when_due(ledger, ask, ["approve"])
    assert reply.code == "default_not_permitted", reply.describe()
    assert ledger.get_ask(ask["ask_id"])["state"] == "open"


def test_only_an_authority_permits_defaults(ledger: Harness) -> None:
    """Agents cannot permit defaults (not_answer_authority); an ask without a default cannot be
    permitted."""
    _, ask = ledger.item_with_ask(default=_default("P1D"))
    reply = ledger.permit(ask, by="agent")
    assert reply.code == "not_answer_authority", reply.describe()
    _, plain = ledger.item_with_ask()
    reply = ledger.permit(plain)
    assert reply.code == "default_not_permitted", reply.describe()


def test_default_not_due(ledger: Harness) -> None:
    """A permitted default before its due time is default_not_due."""
    _, ask = ledger.item_with_ask(default=_default("P1D"))
    assert ledger.permit(ask).result["ask"]["default_permitted"] is True
    reply = ledger.answer(ask, ["approve"], basis="default")
    assert reply.code == "default_not_due", reply.describe()


def test_default_must_be_the_default_option(ledger: Harness) -> None:
    """A default answer naming another option, or carrying text, is default_mismatch."""
    _, ask = ledger.item_with_ask(default=_default())
    ledger.permit(ask).result
    reply = _default_when_due(ledger, ask, ["reject"])
    assert reply.code == "default_mismatch", reply.describe()


def test_due_permitted_default_is_accepted(ledger: Harness) -> None:
    """Permitted and due, the exact default is accepted with basis default."""
    _, ask = ledger.item_with_ask(default=_default())
    ledger.permit(ask).result
    acceptance = _default_when_due(ledger, ask, ["approve"]).result["acceptance"]
    assert acceptance["basis"] == "default" and acceptance["answer"] == {"options": ["approve"]}


def test_timer_for_an_earlier_revision_is_stale(ledger: Harness) -> None:
    """A new revision makes an earlier timer stale and resets the permission."""
    _, ask = ledger.item_with_ask(default=_default())
    ledger.permit(ask).result
    revised = ledger.agent.client.call(
        "ask_revise",
        {
            "request_id": ledger.rid("rev"),
            "ask_id": ask["ask_id"],
            "if_revision": 1,
            "terms": ledger.terms(default=_default()),
        },
    ).result["ask"]
    assert revised["default_permitted"] is False
    _wait_until_due(ask)
    reply = ledger.answer(ask, ["approve"], basis="default")
    assert reply.code == "ask_stale", reply.describe()


def test_default_racing_an_explicit_answer(ledger: Harness) -> None:
    """A due default and an explicit answer sent together: exactly one is accepted, the other
    ask_answered."""
    _, ask = ledger.item_with_ask(default=_default())
    ledger.permit(ask).result
    _wait_until_due(ask)
    bodies = [
        ledger.answer_body(ask, ["approve"], basis="default"),
        ledger.answer_body(ask, ["reject"]),
    ]
    replies = race(ledger, bodies)
    assert sum(1 for r in replies if r.ok) == 1, [r.describe() for r in replies]
    # default_not_due only if the Ledger's clock lags the suite's: the explicit answer then won.
    allowed = {"ask_answered", "default_not_due"}
    assert all(r.ok or r.code in allowed for r in replies), [r.describe() for r in replies]


def test_default_after_withdrawal(ledger: Harness) -> None:
    """A timer firing after withdrawal is ask_closed."""
    _, ask = ledger.item_with_ask(default=_default())
    ledger.permit(ask).result
    ledger.agent.client.call(
        "ask_withdraw", {"request_id": ledger.rid("wd"), "ask_id": ask["ask_id"]}
    ).result
    _wait_until_due(ask)
    reply = ledger.answer(ask, ["approve"], basis="default")
    assert reply.code == "ask_closed", reply.describe()


def test_permission_is_bound_to_the_terms_seen(ledger: Harness) -> None:
    """A permission for an earlier revision, landing after a revise, is ask_stale."""
    _, ask = ledger.item_with_ask(default=_default("P1D"))
    revised = ledger.agent.client.call(
        "ask_revise",
        {
            "request_id": ledger.rid("rev"),
            "ask_id": ask["ask_id"],
            "if_revision": 1,
            "terms": ledger.terms(default={"option": "reject", "after": "P1D", "terms": "t"}),
        },
    ).result["ask"]
    late = ledger.permit(ask)
    assert late.code == "ask_stale", late.describe()
    assert ledger.get_ask(ask["ask_id"])["default_permitted"] is False
    assert ledger.permit(revised).result["ask"]["default_permitted"] is True


def test_default_racing_a_withdrawal(ledger: Harness) -> None:
    """A due default and a withdrawal sent together: one wins whole, the other is refused."""
    _, ask = ledger.item_with_ask(default=_default())
    ledger.permit(ask).result
    _wait_until_due(ask)
    withdraw = {"request_id": ledger.rid("wd"), "ask_id": ask["ask_id"]}
    answer, gone = race_calls(
        ledger,
        [
            ("authority", "answer", ledger.answer_body(ask, ["approve"], basis="default")),
            ("agent", "ask_withdraw", withdraw),
        ],
    )
    final = ledger.get_ask(ask["ask_id"])
    if answer.ok:
        assert gone.code == "ask_answered", gone.describe()
        assert final["state"] == "answered" and len(final["acceptances"]) == 1
    else:
        assert gone.ok and answer.code in {"ask_closed", "default_not_due"}, answer.describe()
        assert final["state"] == "withdrawn" and final["acceptances"] == []
