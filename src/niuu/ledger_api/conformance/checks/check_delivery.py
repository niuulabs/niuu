"""Delivery: obligations, the dispatcher's steps, exclusive recipient claims, supersession (promise
5)."""

from __future__ import annotations

from niuu.ledger_api.client import Reply
from niuu.ledger_api.conformance.harness import Harness, race, race_calls


def _answered(ledger: Harness) -> tuple[dict, dict]:
    _, ask = ledger.item_with_ask()
    result = ledger.answer(ask, ["approve"]).result
    return ask, result["receipt"]


def _claim(ledger: Harness, receipt: dict, session: str, by: str = "agent") -> Reply:
    return ledger.party(by).client.call(
        "delivery_claim",
        {
            "request_id": ledger.rid("claim"),
            "receipt_id": receipt["receipt_id"],
            "session": session,
        },
    )


def _ack(
    ledger: Harness, receipt: dict, session: str, outcome: str = "done", by: str = "agent"
) -> Reply:
    return ledger.party(by).client.call(
        "delivery_ack",
        {
            "request_id": ledger.rid("ack"),
            "receipt_id": receipt["receipt_id"],
            "session": session,
            "outcome": outcome,
        },
    )


def _record(
    ledger: Harness, receipt: dict, event: str, by: str = "dispatcher", **extra: str
) -> Reply:
    return ledger.party(by).client.call(
        "delivery_record",
        {"request_id": ledger.rid("rec"), "receipt_id": receipt["receipt_id"], "event": event}
        | extra,
    )


def _session(ledger: Harness, tag: str) -> str:
    return ledger.rid(f"session-{tag}")


def test_dispatcher_lists_and_records(ledger: Harness) -> None:
    """The obligation is listed for the dispatcher; only the dispatcher records a send."""
    ask, receipt = _answered(ledger)
    listed = ledger.dispatcher.client.call("delivery_list", {"ask_id": ask["ask_id"]}).result[
        "receipts"
    ]
    assert [r["receipt_id"] for r in listed] == [receipt["receipt_id"]]
    pending = ledger.dispatcher.client.call(
        "delivery_list", {"states": ["pending"], "ask_id": ask["ask_id"]}
    ).result
    assert [r["receipt_id"] for r in pending["receipts"]] == [receipt["receipt_id"]]
    reply = _record(ledger, receipt, "sent", by="agent")
    assert reply.code == "forbidden", reply.describe()
    assert _record(ledger, receipt, "sent").result["receipt"]["state"] == "sent"


def test_only_the_recipient_claims(ledger: Harness) -> None:
    """A claim by anyone but the recipient is forbidden."""
    _, receipt = _answered(ledger)
    reply = _claim(ledger, receipt, _session(ledger, "x"), by="other_agent")
    assert reply.code == "forbidden", reply.describe()


def test_claim_is_exclusive_and_acknowledged_once(ledger: Harness) -> None:
    """One session holds the claim; only it acknowledges; settled is final."""
    _, receipt = _answered(ledger)
    _record(ledger, receipt, "sent").result
    s1, s2 = _session(ledger, "1"), _session(ledger, "2")
    claimed = _claim(ledger, receipt, s1).result["receipt"]
    assert claimed["state"] == "claimed" and claimed["claim"]["session"] == s1
    assert claimed["claim"]["principal"] == ledger.agent.principal
    assert _claim(ledger, receipt, s1).ok
    other = _claim(ledger, receipt, s2)
    assert other.code == "receipt_claimed", other.describe()
    wrong = _ack(ledger, receipt, s2)
    assert wrong.code == "receipt_claimed", wrong.describe()
    assert _ack(ledger, receipt, s1, "done").result["receipt"]["state"] == "done"
    again = _ack(ledger, receipt, s1, "failed")
    assert again.code == "receipt_state", again.describe()


def test_claim_returns_the_answer(ledger: Harness) -> None:
    """The claim carries the acceptance, so the recipient acts on exactly what was accepted."""
    ask, receipt = _answered(ledger)
    result = _claim(ledger, receipt, _session(ledger, "1")).result
    assert result["acceptance"]["acceptance_id"] == receipt["acceptance_id"]
    assert result["acceptance"]["answer"] == {"options": ["approve"]}
    assert result["acceptance"]["ask_id"] == ask["ask_id"]


def test_ack_needs_a_claim(ledger: Harness) -> None:
    """An acknowledgement without a claim is receipt_state."""
    _, receipt = _answered(ledger)
    reply = _ack(ledger, receipt, _session(ledger, "1"))
    assert reply.code == "receipt_state", reply.describe()


def test_concurrent_claims(ledger: Harness) -> None:
    """Of many sessions claiming at once, exactly one holds the claim."""
    _, receipt = _answered(ledger)
    bodies = [
        {
            "request_id": ledger.rid("claim"),
            "receipt_id": receipt["receipt_id"],
            "session": _session(ledger, str(i)),
        }
        for i in range(max(2, ledger.concurrency))
    ]
    replies = race(ledger, bodies, party="agent", call="delivery_claim")
    assert sum(1 for r in replies if r.ok) == 1, [r.describe() for r in replies]
    assert all(r.ok or r.code == "receipt_claimed" for r in replies), [
        r.describe() for r in replies
    ]


def test_unknown_then_reconciled_release(ledger: Harness) -> None:
    """unknown is recorded, never resent blind; a reconciled release lets another session claim."""
    _, receipt = _answered(ledger)
    assert _record(ledger, receipt, "unknown").result["receipt"]["state"] == "unknown"
    s1, s2 = _session(ledger, "1"), _session(ledger, "2")
    assert _claim(ledger, receipt, s1).ok
    wrong = _record(ledger, receipt, "released", claim_session=s2)
    assert wrong.code == "receipt_state", wrong.describe()
    released = _record(ledger, receipt, "released", claim_session=s1).result["receipt"]
    assert released["state"] == "sent" and "claim" not in released
    assert _claim(ledger, receipt, s2).result["receipt"]["claim"]["session"] == s2
    late = _ack(ledger, receipt, s1)
    assert late.code == "receipt_claimed", late.describe()


def test_new_revision_supersedes_receipts(ledger: Harness) -> None:
    """A new ask revision supersedes outstanding receipts in the same commit; claims and acks on
    them are refused."""
    ask, receipt = _answered(ledger)
    s1 = _session(ledger, "1")
    _claim(ledger, receipt, s1).result
    revised = ledger.owner.client.call(
        "ask_revise",
        {
            "request_id": ledger.rid("rev"),
            "ask_id": ask["ask_id"],
            "if_revision": 1,
            "terms": ledger.terms(question="Changed my mind?"),
        },
    ).result
    assert receipt["receipt_id"] in revised["superseded_receipts"]
    for reply in (_ack(ledger, receipt, s1), _claim(ledger, receipt, _session(ledger, "2"))):
        assert reply.code == "receipt_superseded", reply.describe()
    listed = ledger.dispatcher.client.call("delivery_list", {"ask_id": ask["ask_id"]}).result[
        "receipts"
    ]
    assert {r["receipt_id"]: r["state"] for r in listed}[receipt["receipt_id"]] == "superseded"
    fresh = ledger.answer(revised["ask"], ["reject"]).result["receipt"]
    assert fresh["receipt_id"] != receipt["receipt_id"] and fresh["ask_revision"] == 2


def test_a_changed_answer_is_delivered_too(ledger: Harness) -> None:
    """A yes the recipient has settled, then a no: the no has its own receipt, to list and claim."""
    ask, receipt = _answered(ledger)
    s1 = _session(ledger, "1")
    _claim(ledger, receipt, s1).result
    _ack(ledger, receipt, s1, "done").result
    revised = _revise(ledger, ask)["ask"]
    assert ledger.answer(revised, ["reject"]).ok
    mine, page = [], {}
    while page is not None:
        listed = ledger.agent.client.call("delivery_list", {"ask_id": ask["ask_id"], **page}).result
        mine += listed["receipts"]
        page = {"after": listed["next"]} if "next" in listed else None
    answers = [r for r in mine if r["cause"] == "answer"]  # a 1.x Ledger may list others
    [second] = [r for r in answers if r["ask_revision"] == revised["revision"]]
    assert second["state"] == "pending"
    claimed = _claim(ledger, second, s1).result
    assert claimed["acceptance"]["answer"] == {"options": ["reject"]}


def test_settled_receipts_are_not_superseded(ledger: Harness) -> None:
    """A receipt the recipient already settled keeps its outcome when the ask is revised."""
    ask, receipt = _answered(ledger)
    s1 = _session(ledger, "1")
    _claim(ledger, receipt, s1).result
    _ack(ledger, receipt, s1, "done").result
    revised = ledger.owner.client.call(
        "ask_revise",
        {
            "request_id": ledger.rid("rev"),
            "ask_id": ask["ask_id"],
            "if_revision": 1,
            "terms": ledger.terms(),
        },
    ).result
    assert receipt["receipt_id"] not in revised["superseded_receipts"]


def test_agents_see_only_their_receipts(ledger: Harness) -> None:
    """delivery_list by an agent lists only receipts addressed to it."""
    ask, receipt = _answered(ledger)
    theirs = ledger.other_agent.client.call("delivery_list", {"ask_id": ask["ask_id"]}).result[
        "receipts"
    ]
    assert theirs == []
    mine = ledger.agent.client.call("delivery_list", {"ask_id": ask["ask_id"]}).result["receipts"]
    assert [r["receipt_id"] for r in mine] == [receipt["receipt_id"]]


def _revise(ledger: Harness, ask: dict, question: str = "Changed my mind?") -> dict:
    current = ledger.get_ask(ask["ask_id"])
    return ledger.owner.client.call(
        "ask_revise",
        {
            "request_id": ledger.rid("rev"),
            "ask_id": ask["ask_id"],
            "if_revision": current["revision"],
            "terms": ledger.terms(question=question),
        },
    ).result


def test_replayed_claim_is_rechecked(ledger: Harness) -> None:
    """A retried claim never authorises acting on a superseded or lost claim."""
    ask, receipt = _answered(ledger)
    body = {
        "request_id": ledger.rid("claim"),
        "receipt_id": receipt["receipt_id"],
        "session": _session(ledger, "1"),
    }
    assert ledger.agent.client.call("delivery_claim", body).ok
    _revise(ledger, ask)
    again = ledger.agent.client.call("delivery_claim", body)
    assert again.code == "receipt_superseded", again.describe()
    ask2, receipt2 = _answered(ledger)
    s1, s2 = _session(ledger, "1"), _session(ledger, "2")
    body2 = {"request_id": ledger.rid("claim"), "receipt_id": receipt2["receipt_id"], "session": s1}
    assert ledger.agent.client.call("delivery_claim", body2).ok
    _record(ledger, receipt2, "released", claim_session=s1).result
    released = ledger.agent.client.call("delivery_claim", body2)
    assert released.code == "receipt_state", released.describe()
    assert _claim(ledger, receipt2, s2).ok
    lost = ledger.agent.client.call("delivery_claim", body2)
    assert lost.code == "receipt_claimed", lost.describe()


def test_every_outstanding_state_is_superseded(ledger: Harness) -> None:
    """pending, sent, unknown and claimed receipts are all superseded by a new revision."""
    states = {}
    for state in ("pending", "sent", "unknown", "claimed"):
        ask, receipt = _answered(ledger)
        if state in ("sent", "unknown"):
            _record(ledger, receipt, state).result
        if state == "claimed":
            _claim(ledger, receipt, _session(ledger, "1")).result
        revised = _revise(ledger, ask)
        states[state] = receipt["receipt_id"] in revised["superseded_receipts"]
        listed = ledger.dispatcher.client.call("delivery_list", {"ask_id": ask["ask_id"]}).result
        assert {r["receipt_id"]: r["state"] for r in listed["receipts"]}[
            receipt["receipt_id"]
        ] == "superseded"
    assert all(states.values()), states


def test_claim_racing_a_revision(ledger: Harness) -> None:
    """A claim and a revision sent together end with the receipt superseded either way."""
    ask, receipt = _answered(ledger)
    claim = {
        "request_id": ledger.rid("claim"),
        "receipt_id": receipt["receipt_id"],
        "session": _session(ledger, "1"),
    }
    revise = {
        "request_id": ledger.rid("rev"),
        "ask_id": ask["ask_id"],
        "if_revision": 1,
        "terms": ledger.terms(question="Raced?"),
    }
    claimed, revised = race_calls(
        ledger, [("agent", "delivery_claim", claim), ("owner", "ask_revise", revise)]
    )
    assert revised.ok, revised.describe()
    assert claimed.ok or claimed.code == "receipt_superseded", claimed.describe()
    listed = ledger.dispatcher.client.call("delivery_list", {"ask_id": ask["ask_id"]}).result[
        "receipts"
    ]
    assert {r["receipt_id"]: r["state"] for r in listed}[receipt["receipt_id"]] == "superseded"
