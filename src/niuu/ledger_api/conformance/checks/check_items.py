"""Items: scoped producer keys, request-id replays, item revisions, tenancy (promise 1)."""

from __future__ import annotations

import json

import pytest

from niuu.ledger_api.client import Reply
from niuu.ledger_api.conformance.harness import Harness


def _create_body(ledger: Harness, key: str, title: str) -> dict:
    return {
        "request_id": ledger.rid("item"),
        "producer_key": key,
        "owner": ledger.owner.principal,
        "kind": "task",
        "title": title,
        "reason": "The conformance suite needs an item.",
    }


def test_producer_key_returns_the_same_item(ledger: Harness) -> None:
    """The same producer key with the same content returns the item it already names (created
    false)."""
    key = ledger.rid("key")
    first = ledger.agent.client.call("item_create", _create_body(ledger, key, "same")).result
    again = ledger.agent.client.call("item_create", _create_body(ledger, key, "same")).result
    assert first["created"] is True and again["created"] is False
    assert again["item"]["item_id"] == first["item"]["item_id"]
    producer = first["item"]["producer"]
    assert (producer["principal"], producer["key"]) == (ledger.agent.principal, key)


def test_producer_key_with_other_content_is_refused(ledger: Harness) -> None:
    """The same key with different content is producer_key_conflict, naming the item."""
    key = ledger.rid("key")
    first = ledger.agent.client.call("item_create", _create_body(ledger, key, "one")).result
    reply = ledger.agent.client.call("item_create", _create_body(ledger, key, "two"))
    assert reply.code == "producer_key_conflict", reply.describe()
    assert reply.body.get("item_id") == first["item"]["item_id"]


def test_every_item_says_why_it_exists(ledger: Harness) -> None:
    """A missing, blank or overlong reason is refused with a message that names it; "n/a" is one."""
    for reason in (None, "", " \t ", "x" * 501):
        body = _create_body(ledger, ledger.rid("key"), "why")
        body = {k: v for k, v in body.items() if k != "reason"}
        if reason is not None:
            body["reason"] = reason
        reply = ledger.agent.client.call("item_create", body)
        assert reply.code == "validation_failed", f"{reason!r}: {reply.describe()}"
        assert "reason" in reply.body["error"].lower(), reply.describe()
    for reason in ("n/a", "x" * 500):
        body = _create_body(ledger, ledger.rid("key"), "why") | {"reason": reason}
        assert ledger.agent.client.call("item_create", body).result["item"]["reason"] == reason


def test_the_reason_stays_as_it_was_given(ledger: Harness) -> None:
    """Every read shows it; an update or a hand-over keeps it, and no update can set it."""
    why = "The customer asked for it on Monday."
    key = ledger.rid("key")
    body = _create_body(ledger, key, "why") | {"reason": why}
    item = ledger.agent.client.call("item_create", body).result["item"]
    # Only the reason differs here: nothing else may be what makes it a conflict.
    other = {**body, "request_id": ledger.rid("item"), "reason": "Another reason"}
    reply = ledger.agent.client.call("item_create", other)
    assert reply.code == "producer_key_conflict", reply.describe()
    revision = {"item_id": item["item_id"], "if_revision": item["revision"]}
    rewrite = {"request_id": ledger.rid("upd"), **revision, "reason": "Something else"}
    reply = ledger.agent.client.call("item_update", rewrite)
    assert reply.code == "validation_failed", reply.describe()
    owner = ledger.other_agent.principal
    moved = _hand_over(ledger, "agent", item, owner, title="Renamed", body="Progress")
    assert moved.result["item"]["reason"] == why
    assert ledger.get_item(item["item_id"], by="agent")["item"]["reason"] == why
    rows = ledger.view_rows("ready", owner, by="agent")
    assert [r["reason"] for r in rows if r["item_id"] == item["item_id"]] == [why]


def test_producer_keys_are_scoped_to_the_producer(ledger: Harness) -> None:
    """Two producers using one key make two items."""
    key = ledger.rid("key")
    mine = ledger.agent.client.call("item_create", _create_body(ledger, key, "k")).result
    theirs = ledger.other_agent.client.call("item_create", _create_body(ledger, key, "k")).result
    assert theirs["created"] is True
    assert theirs["item"]["item_id"] != mine["item"]["item_id"]


def test_request_id_replays_and_reuse_is_refused(ledger: Harness) -> None:
    """The same request id and body replays (key order ignored); another body is refused."""
    body = _create_body(ledger, ledger.rid("key"), "replay")
    first = ledger.agent.client.call("item_create", body).result
    reordered = json.loads(json.dumps(dict(reversed(list(body.items())))))
    again = ledger.agent.client.call("item_create", reordered).result
    assert first["replayed"] is False and again["replayed"] is True
    assert again["item"]["item_id"] == first["item"]["item_id"]
    reply = ledger.agent.client.call("item_create", {**body, "title": "changed"})
    assert reply.code == "request_id_reused", reply.describe()


def test_request_ids_are_scoped_to_the_caller(ledger: Harness) -> None:
    """Another principal's identical request id is its own request."""
    body = _create_body(ledger, ledger.rid("key"), "scoped")
    mine = ledger.agent.client.call("item_create", body).result
    theirs = ledger.other_agent.client.call("item_create", body).result
    assert theirs["replayed"] is False
    assert theirs["item"]["item_id"] != mine["item"]["item_id"]


def test_item_fields_and_revision(ledger: Harness) -> None:
    """A new item is open and Ready; an update on a stale revision is revision_conflict."""
    item = ledger.create_item(kind="task")
    assert item["state"] == "open" and item["ready"] is True
    assert item["owner"] == ledger.owner.principal and item["created_by"] == ledger.agent.principal
    assert item["tenant"] == ledger.agent.tenant
    stale = ledger.agent.client.call(
        "item_update",
        {
            "request_id": ledger.rid("upd"),
            "item_id": item["item_id"],
            "if_revision": item["revision"] + 7,
            "title": "x",
        },
    )
    assert stale.code == "revision_conflict", stale.describe()
    updated = ledger.agent.client.call(
        "item_update",
        {
            "request_id": ledger.rid("upd"),
            "item_id": item["item_id"],
            "if_revision": item["revision"],
            "title": "renamed",
        },
    ).result["item"]
    assert updated["title"] == "renamed" and updated["revision"] > item["revision"]


def test_unknown_item_is_not_found(ledger: Harness) -> None:
    """An id the tenant does not hold is not_found."""
    reply = ledger.agent.client.call("item_get", {"item_id": f"cf-missing-{ledger.run_id}"})
    assert reply.status == 404 and reply.code == "not_found", reply.describe()


def test_close_then_update_is_item_closed(ledger: Harness) -> None:
    """An unprotected item closes; a closed item refuses changes (item_closed)."""
    item = ledger.create_item(kind="task")
    closed = ledger.agent.client.call(
        "item_close",
        {"request_id": ledger.rid("close"), "item_id": item["item_id"], "state": "done"},
    ).result["item"]
    assert closed["state"] == "done" and closed["ready"] is False
    reply = ledger.agent.client.call(
        "item_update",
        {
            "request_id": ledger.rid("upd"),
            "item_id": item["item_id"],
            "if_revision": closed["revision"],
            "title": "x",
        },
    )
    assert reply.code == "item_closed", reply.describe()


def test_read_only_credential_cannot_write(ledger: Harness) -> None:
    """A read-only credential's write is forbidden (needs a [read_only] credential)."""
    if "read_only" not in ledger.parties:
        pytest.skip("no [read_only] credential in the credentials file")
    reply = ledger.party("read_only").client.call(
        "item_create", _create_body(ledger, ledger.rid("key"), "ro")
    )
    assert reply.code == "forbidden", reply.describe()


def test_unknown_call_is_not_found(ledger: Harness) -> None:
    """A call the contract does not name answers not_found (outside the read-only profile)."""
    reply = ledger.agent.client.call("conformance_no_such_call", {})
    assert reply.status == 404 and reply.code == "not_found", reply.describe()


def test_request_id_is_bound_to_its_call(ledger: Harness) -> None:
    """The same request id on another call is request_id_reused, never that call's replay."""
    a = ledger.create_item(kind="task")
    b = ledger.create_item(kind="task")
    body = {"request_id": ledger.rid("edge"), "from": a["item_id"], "to": b["item_id"]}
    assert ledger.agent.client.call("edge_add", body).ok
    reply = ledger.agent.client.call("edge_remove", body)
    assert reply.code == "request_id_reused", reply.describe()
    assert ledger.get_item(a["item_id"])["item"]["depends_on"] != []


def _hand_over(ledger: Harness, by: str, item: dict, owner: str, **more: str) -> Reply:
    revision = ledger.get_item(item["item_id"], by="agent")["item"]["revision"]
    body = {"request_id": ledger.rid("hand"), "item_id": item["item_id"], "if_revision": revision}
    return ledger.party(by).client.call("item_update", {**body, "owner": owner, **more})


def test_an_agent_files_work_for_another_agent(ledger: Harness) -> None:
    """An owner may be another agent or a session, and finds the item in ready."""
    for owner in (ledger.other_agent.principal, f"session:cf-{ledger.run_id}"):
        body = _create_body(ledger, ledger.rid("key"), "for you") | {"owner": owner}
        item = ledger.agent.client.call("item_create", body).result["item"]
        assert item["owner"] == owner and item["created_by"] == ledger.agent.principal
        assert item["item_id"] in ledger.view_ids("ready", owner, by="other_agent")


def test_an_agent_hands_an_item_over(ledger: Harness) -> None:
    """item_update's owner moves the item to the other's view and leaves one item.reassigned."""
    mine, theirs = ledger.agent.principal, ledger.other_agent.principal
    item = ledger.create_item(kind="task", owner=mine)
    head = ledger.feed_head()
    # Naming the title it already has changes nothing else.
    moved = _hand_over(ledger, "agent", item, theirs, title=item["title"]).result["item"]
    assert moved["owner"] == theirs and moved["revision"] > item["revision"]
    assert ledger.get_item(item["item_id"], by="agent")["item"]["owner"] == theirs
    assert item["item_id"] not in ledger.view_ids("ready", mine, by="agent")
    assert item["item_id"] in ledger.view_ids("ready", theirs, by="agent")
    events = [e for e in ledger.feed_from(head) if e.get("item_id") == item["item_id"]]
    assert "item.updated" not in {e["type"] for e in events}, events
    [event] = [e for e in events if e["type"] == "item.reassigned"]
    assert (event["by"], event["from_owner"], event["owner"]) == (mine, mine, theirs)


def test_a_steward_steers_every_item(ledger: Harness) -> None:
    """A steward creates for, retitles, hands over, unblocks and closes anybody's item."""
    other = ledger.other_agent.principal
    body = _create_body(ledger, ledger.rid("key"), "for you") | {"owner": other}
    item = ledger.steward.client.call("item_create", body).result["item"]
    blocker = ledger.create_item(kind="task", owner=other)
    ends = {"from": item["item_id"], "to": blocker["item_id"]}
    for call in ("edge_add", "edge_remove"):
        assert ledger.steward.client.call(call, {"request_id": ledger.rid(call), **ends}).ok
    change = {
        "request_id": ledger.rid("upd"),
        "item_id": item["item_id"],
        "if_revision": ledger.get_item(item["item_id"], by="agent")["item"]["revision"],
        "title": "steered",
    }
    assert ledger.steward.client.call("item_update", change).result["item"]["title"] == "steered"
    assert _hand_over(ledger, "steward", item, ledger.agent.principal).ok
    close = {"request_id": ledger.rid("close"), "item_id": item["item_id"], "state": "dropped"}
    assert ledger.steward.client.call("item_close", close).result["item"]["state"] == "dropped"


def test_owners_act_on_their_own_items(ledger: Harness) -> None:
    """A person who is no steward cannot create, change, hand over or close another's items
    (forbidden), and may hand over their own."""
    theirs = ledger.create_item(kind="task", owner=ledger.other_owner)
    create = ledger.owner.client.call(
        "item_create", _create_body(ledger, ledger.rid("key"), "x") | {"owner": ledger.other_owner}
    )
    assert create.code == "forbidden", create.describe()
    update = ledger.owner.client.call(
        "item_update",
        {
            "request_id": ledger.rid("upd"),
            "item_id": theirs["item_id"],
            "if_revision": theirs["revision"],
            "title": "x",
        },
    )
    assert update.code == "forbidden", update.describe()
    taken = _hand_over(ledger, "owner", theirs, ledger.owner.principal)
    assert taken.code == "forbidden", taken.describe()
    own = ledger.create_item(by="owner", kind="task")
    given = _hand_over(ledger, "owner", own, ledger.agent.principal).result["item"]
    assert given["owner"] == ledger.agent.principal
    close = ledger.owner.client.call(
        "item_close",
        {"request_id": ledger.rid("close"), "item_id": theirs["item_id"], "state": "dropped"},
    )
    assert close.code == "forbidden", close.describe()
    blocker = ledger.create_item(kind="task", owner=ledger.other_owner)
    ledger.agent.client.call(
        "edge_add",
        {"request_id": ledger.rid("edge"), "from": theirs["item_id"], "to": blocker["item_id"]},
    ).result
    unblock = ledger.owner.client.call(
        "edge_remove",
        {"request_id": ledger.rid("unedge"), "from": theirs["item_id"], "to": blocker["item_id"]},
    )
    assert unblock.code == "forbidden", unblock.describe()
    theirs_now = ledger.get_item(theirs["item_id"], by="agent")["item"]
    assert theirs_now["state"] == "open" and theirs_now["ready"] is False


def test_an_approval_never_takes_one_tap(ledger: Harness) -> None:
    """needs_confirmation may be left out, which means two taps; on an approval it is never false,
    before its ask and with it, on the item and in the list its decider answers from."""
    approval = ledger.create_item(kind="approval")
    assert approval.get("needs_confirmation") is not False
    ledger.open_ask(approval["item_id"])
    shown = ledger.get_item(approval["item_id"])["item"]
    assert shown.get("needs_confirmation") is not False
    listed = [
        r for r in ledger.view_rows("awaiting_decider") if r["item_id"] == approval["item_id"]
    ]
    assert len(listed) == 1, "an approval with an open ask is in its decider's list"
    assert listed[0].get("needs_confirmation") is not False
