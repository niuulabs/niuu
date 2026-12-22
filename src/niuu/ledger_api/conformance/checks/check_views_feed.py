"""Owner-scoped views and the ordered feed (promises 6 and 7)."""

from __future__ import annotations

from niuu.ledger_api.conformance.harness import Harness


def _block(ledger: Harness, item: dict, blocker: dict) -> None:
    body = {"request_id": ledger.rid("edge"), "from": item["item_id"], "to": blocker["item_id"]}
    ledger.agent.client.call("edge_add", body).result


def test_ready_and_waiting_split_an_owners_work(ledger: Harness) -> None:
    """ready: work that can start; waiting: blocked, asked about, or of kind waiting or approval.
    For an agent as for a person, every open item is in exactly one."""
    for owner in (ledger.owner.principal, ledger.other_agent.principal):
        free = ledger.create_item(kind="task", owner=owner)
        blocked = ledger.create_item(kind="task", owner=owner)
        _block(ledger, blocked, free)
        waits = ledger.create_item(kind="waiting", owner=owner)
        asked = ledger.create_item(owner=owner)
        ask = ledger.open_ask(asked["item_id"])
        closed = ledger.create_item(kind="task", owner=owner)
        close = {"request_id": ledger.rid("close"), "item_id": closed["item_id"], "state": "done"}
        ledger.agent.client.call("item_close", close).result
        views = {n: ledger.view_ids(n, owner, by="agent") for n in ("ready", "waiting")}
        assert closed["item_id"] not in views["ready"] + views["waiting"]
        assert free["item_id"] in views["ready"]
        assert {i["item_id"] for i in (blocked, waits, asked)} <= set(views["waiting"])
        assert not set(views["ready"]) & set(views["waiting"])
        assert ledger.answer(ask, ["approve"]).ok
        assert asked["item_id"] in ledger.view_ids("ready", owner, by="agent")
        assert asked["item_id"] not in ledger.view_ids("waiting", owner, by="agent")


def test_an_approval_is_never_ready(ledger: Harness) -> None:
    """An open approval is a question, not work: in waiting before its ask, after a yes, a no and a
    withdrawal. The work behind its conditional edge is ready on the permitting option only."""
    mine = ledger.agent.principal
    for outcome in (None, "approve", "reject", "withdrawn"):
        approval = ledger.create_item(kind="approval", owner=mine)
        work = None
        if outcome is not None:
            ask = ledger.open_ask(approval["item_id"])
            work = ledger.create_item(kind="task", owner=mine)
            edge = {
                "request_id": ledger.rid("edge"),
                "from": work["item_id"],
                "to": approval["item_id"],
                "condition": {"ask_id": ask["ask_id"], "options": ["approve"]},
            }
            ledger.agent.client.call("edge_add", edge).result
            assert work["item_id"] in ledger.view_ids("waiting", mine, by="agent")
        if outcome == "withdrawn":
            withdraw = {"request_id": ledger.rid("wd"), "ask_id": ask["ask_id"]}
            ledger.agent.client.call("ask_withdraw", withdraw).result
        elif outcome is not None:
            assert ledger.answer(ledger.get_ask(ask["ask_id"]), [outcome]).ok
        ready, waiting = (ledger.view_ids(n, mine, by="agent") for n in ("ready", "waiting"))
        assert approval["item_id"] in waiting and approval["item_id"] not in ready, outcome
        if work is not None:
            assert (work["item_id"] in ready) is (outcome == "approve"), outcome
            assert (work["item_id"] in waiting) is (outcome != "approve"), outcome


def test_awaiting_goes_by_the_decider(ledger: Harness) -> None:
    """An agent's item with an ask awaits the ask's decider, Ready or not, until answered."""
    mine = ledger.agent.principal
    asked, blocked = (ledger.create_item(owner=mine) for _ in range(2))
    _block(ledger, blocked, ledger.create_item(kind="task"))
    asks = [ledger.open_ask(i["item_id"]) for i in (asked, blocked)]
    awaiting = ledger.view_ids("awaiting_decider")
    assert {asked["item_id"], blocked["item_id"]} <= set(awaiting)
    assert asked["item_id"] not in ledger.view_ids("awaiting_decider", mine, by="agent")
    assert ledger.answer(asks[0], ["approve"]).ok
    assert asked["item_id"] not in ledger.view_ids("awaiting_decider")


def test_failed_delivery_needs_followup(ledger: Harness) -> None:
    """An answered ask whose receipt ended failed is in its decider's needs_followup."""
    item = ledger.create_item(owner=ledger.agent.principal)
    ask = ledger.open_ask(item["item_id"])
    receipt = ledger.answer(ask, ["approve"]).result["receipt"]
    session = ledger.rid("session")
    ledger.agent.client.call(
        "delivery_claim",
        {
            "request_id": ledger.rid("claim"),
            "receipt_id": receipt["receipt_id"],
            "session": session,
        },
    ).result
    ledger.agent.client.call(
        "delivery_ack",
        {
            "request_id": ledger.rid("ack"),
            "receipt_id": receipt["receipt_id"],
            "session": session,
            "outcome": "failed",
        },
    ).result
    assert item["item_id"] in ledger.view_ids("needs_followup")
    mine = ledger.view_ids("needs_followup", ledger.agent.principal, by="agent")
    assert item["item_id"] not in mine


def test_who_reads_whose_view(ledger: Harness) -> None:
    """A person who is no steward reads their own views only; stewards and agents read any."""
    theirs = ledger.create_item(kind="task", owner=ledger.other_owner)
    asked = ledger.create_item(owner=ledger.other_owner)
    ledger.open_ask(asked["item_id"], decider=ledger.other_owner)
    for name, item in (("ready", theirs), ("awaiting_decider", asked)):
        assert item["item_id"] not in ledger.view_ids(name)
        for by in ("agent", "steward"):
            assert item["item_id"] in ledger.view_ids(name, ledger.other_owner, by=by)
        reply = ledger.owner.client.call("view", {"name": name, "principal": ledger.other_owner})
        assert reply.code == "forbidden", reply.describe()


def test_views_page(ledger: Harness) -> None:
    """Paging with limit 1 returns the same rows as one read."""
    for _ in range(3):
        ledger.item_with_ask()
    whole = ledger.view_ids("awaiting_decider")
    paged = ledger.view_ids("awaiting_decider", limit=1)
    assert paged == whole


def test_feed_carries_every_change_in_order(ledger: Harness) -> None:
    """After a cursor the feed shows each change once, in commit order, and pages the same with
    limit 1."""
    cursor = ledger.feed_head()
    item, ask = ledger.item_with_ask()
    acceptance = ledger.answer(ask, ["approve"]).result["acceptance"]
    receipt_id = acceptance["receipt_id"]
    ledger.agent.client.call(
        "delivery_claim",
        {"request_id": ledger.rid("claim"), "receipt_id": receipt_id, "session": ledger.rid("s")},
    ).result
    dependent = ledger.create_item(kind="task")
    ledger.owner.client.call(
        "edge_add",
        {
            "request_id": ledger.rid("edge"),
            "from": dependent["item_id"],
            "to": item["item_id"],
            "condition": {"ask_id": ask["ask_id"], "options": ["approve"]},
        },
    ).result
    events = ledger.feed_from(cursor)
    seqs = [e["seq"] for e in events]
    assert seqs == sorted(set(seqs))
    mine = [e for e in events if e.get("item_id") == item["item_id"]]
    types = [e["type"] for e in mine]
    for expected in ("item.created", "ask.opened", "ask.answered"):
        assert types.count(expected) == 1, types
    assert types.index("item.created") < types.index("ask.opened") < types.index("ask.answered")
    claimed = [e for e in mine if e["type"] == "delivery.changed"]
    assert [e.get("receipt_id") for e in claimed] == [receipt_id], claimed
    edges = [
        e for e in events if e["type"] == "edge.added" and e.get("item_id") == dependent["item_id"]
    ]
    assert len(edges) == 1, edges
    answered = next(e for e in mine if e["type"] == "ask.answered")
    assert (
        answered["ask_id"] == ask["ask_id"]
        and answered["ask_revision"] == acceptance["ask_revision"]
        and answered.get("receipt_id") == receipt_id
    )
    assert [e["seq"] for e in ledger.feed_from(cursor, limit=1)][: len(seqs)] == seqs


def test_every_event_names_its_item(ledger: Harness) -> None:
    """Every change to items, edges, asks and receipts is an event that carries its item."""
    cursor = ledger.feed_head()
    item, ask = ledger.item_with_ask()
    item_id = item["item_id"]
    steward = ledger.steward.client
    steward.call(
        "item_update",
        {
            "request_id": ledger.rid("upd"),
            "item_id": item_id,
            "if_revision": ledger.get_item(item_id)["item"]["revision"],
            "title": "Renamed while asked",
            "owner": ledger.agent.principal,
        },
    ).result
    withdraw = {"request_id": ledger.rid("wd"), "ask_id": ask["ask_id"]}
    ledger.agent.client.call("ask_withdraw", withdraw).result
    close = {"request_id": ledger.rid("close"), "item_id": item_id, "state": "dropped"}
    steward.call("item_close", close).result
    types = [e["type"] for e in ledger.feed_from(cursor) if e.get("item_id") == item_id]
    for expected in (
        "item.created",
        "ask.opened",
        "item.updated",
        "item.reassigned",
        "ask.revised",
        "ask.withdrawn",
        "item.closed",
    ):
        assert expected in types, (expected, types)


def test_foreign_cursor_is_refused(ledger: Harness) -> None:
    """A cursor the Ledger never issued is validation_failed or cursor_expired, never an unfiltered
    read."""
    reply = ledger.agent.client.call("feed", {"after": "conformance-not-a-cursor"})
    assert reply.code in {"validation_failed", "cursor_expired"}, reply.describe()
