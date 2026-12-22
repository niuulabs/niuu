"""Owner-scoped views and the ordered feed (promises 6 and 7)."""

from __future__ import annotations

from niuu.ledger_api.conformance.harness import Harness


def test_ready_waiting_and_awaiting(ledger: Harness) -> None:
    """A Ready open ask is in ready and awaiting_owner; a blocked one in waiting too."""
    ready_item, _ = ledger.item_with_ask()
    blocker = ledger.create_item(kind="task")
    blocked_item = ledger.create_item()
    ledger.agent.client.call(
        "edge_add",
        {
            "request_id": ledger.rid("edge"),
            "from": blocked_item["item_id"],
            "to": blocker["item_id"],
        },
    ).result
    ledger.open_ask(blocked_item["item_id"])
    ready, waiting, awaiting = (ledger.view_ids(n) for n in ("ready", "waiting", "awaiting_owner"))
    assert ready_item["item_id"] in ready and blocked_item["item_id"] not in ready
    assert blocked_item["item_id"] in waiting and ready_item["item_id"] not in waiting
    assert {ready_item["item_id"], blocked_item["item_id"]} <= set(awaiting)


def test_answered_ask_leaves_ready(ledger: Harness) -> None:
    """Once answered, an ask is in neither ready nor awaiting_owner."""
    item, ask = ledger.item_with_ask()
    ledger.answer(ask, ["approve"]).result
    assert item["item_id"] not in ledger.view_ids("ready")
    assert item["item_id"] not in ledger.view_ids("awaiting_owner")


def test_failed_delivery_needs_followup(ledger: Harness) -> None:
    """An answered ask whose receipt ended failed is in needs_followup."""
    item, ask = ledger.item_with_ask()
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


def test_views_are_owner_scoped(ledger: Harness) -> None:
    """Another owner's asks never appear in this owner's views; an owner cannot read another's."""
    theirs = ledger.create_item(owner=ledger.other_owner)
    ledger.open_ask(theirs["item_id"])
    for name in ("ready", "awaiting_owner"):
        assert theirs["item_id"] not in ledger.view_ids(name)
        assert theirs["item_id"] in ledger.view_ids(name, owner=ledger.other_owner, by="agent")
    reply = ledger.owner.client.call("view", {"name": "ready", "owner": ledger.other_owner})
    assert reply.code == "forbidden", reply.describe()


def test_views_page(ledger: Harness) -> None:
    """Paging with limit 1 returns the same rows as one read."""
    for _ in range(3):
        ledger.item_with_ask()
    whole = ledger.view_ids("awaiting_owner")
    paged = ledger.view_ids("awaiting_owner", limit=1)
    assert paged == whole


def _feed_from(ledger: Harness, cursor: str, limit: int | None = None) -> list[dict]:
    events: list[dict] = []
    seen = {cursor}
    body: dict = {"after": cursor}
    if limit is not None:
        body["limit"] = limit
    while True:
        result = ledger.agent.client.call("feed", body).result
        if not result["events"]:
            return events
        assert result["next"] not in seen, "the feed's cursor did not advance"
        seen.add(result["next"])
        events.extend(result["events"])
        body = {**body, "after": result["next"]}


def _head(ledger: Harness) -> str:
    seen: set[str] = set()
    body: dict = {}
    while True:
        result = ledger.agent.client.call("feed", body).result
        if not result["events"]:
            return result["next"]
        assert result["next"] not in seen, "the feed's cursor did not advance"
        seen.add(result["next"])
        body = {"after": result["next"]}


def test_feed_carries_every_change_in_order(ledger: Harness) -> None:
    """After a cursor the feed shows each change once, in commit order, and pages the same with
    limit 1."""
    cursor = _head(ledger)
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
    events = _feed_from(ledger, cursor)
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
    assert [e["seq"] for e in _feed_from(ledger, cursor, limit=1)][: len(seqs)] == seqs


def test_every_event_names_its_item(ledger: Harness) -> None:
    """Every change to items, edges, asks and receipts is an event that carries its item."""
    cursor = _head(ledger)
    item, ask = ledger.item_with_ask()
    item_id = item["item_id"]
    owner = ledger.owner.client
    owner.call(
        "item_update",
        {
            "request_id": ledger.rid("upd"),
            "item_id": item_id,
            "if_revision": ledger.get_item(item_id)["item"]["revision"],
            "title": "Renamed while asked",
        },
    ).result
    withdraw = {"request_id": ledger.rid("wd"), "ask_id": ask["ask_id"]}
    ledger.agent.client.call("ask_withdraw", withdraw).result
    close = {"request_id": ledger.rid("close"), "item_id": item_id, "state": "dropped"}
    owner.call("item_close", close).result
    types = [e["type"] for e in _feed_from(ledger, cursor) if e.get("item_id") == item_id]
    for expected in (
        "item.created",
        "ask.opened",
        "item.updated",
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
