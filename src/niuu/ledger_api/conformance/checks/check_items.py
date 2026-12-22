"""Items: scoped producer keys, request-id replays, item revisions, tenancy (promise 1)."""

from __future__ import annotations

import json

import pytest

from niuu.ledger_api.conformance.harness import Harness


def _create_body(ledger: Harness, key: str, title: str) -> dict:
    return {
        "request_id": ledger.rid("item"),
        "producer_key": key,
        "owner": ledger.owner.principal,
        "kind": "task",
        "title": title,
    }


def test_producer_key_returns_the_same_item(ledger: Harness) -> None:
    """The same producer key with the same content returns the item it already names (created
    false)."""
    key = ledger.rid("key")
    first = ledger.agent.client.call("item_create", _create_body(ledger, key, "same")).result
    again = ledger.agent.client.call("item_create", _create_body(ledger, key, "same")).result
    assert first["created"] is True and again["created"] is False
    assert again["item"]["item_id"] == first["item"]["item_id"]
    assert first["item"]["producer"] == {"principal": ledger.agent.principal, "key": key}


def test_producer_key_with_other_content_is_refused(ledger: Harness) -> None:
    """The same key with different content is producer_key_conflict, naming the item."""
    key = ledger.rid("key")
    first = ledger.agent.client.call("item_create", _create_body(ledger, key, "one")).result
    reply = ledger.agent.client.call("item_create", _create_body(ledger, key, "two"))
    assert reply.code == "producer_key_conflict", reply.describe()
    assert reply.body.get("item_id") == first["item"]["item_id"]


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
    """A new item is open, Ready, revision 1; an update on a stale revision is revision_conflict."""
    item = ledger.create_item(kind="task")
    assert item["state"] == "open" and item["ready"] is True and item["revision"] == 1
    assert item["owner"] == ledger.owner.principal and item["created_by"] == ledger.agent.principal
    assert item["tenant"] == ledger.agent.tenant
    stale = ledger.agent.client.call(
        "item_update",
        {
            "request_id": ledger.rid("upd"),
            "item_id": item["item_id"],
            "if_revision": 7,
            "title": "x",
        },
    )
    assert stale.code == "revision_conflict", stale.describe()
    updated = ledger.agent.client.call(
        "item_update",
        {
            "request_id": ledger.rid("upd"),
            "item_id": item["item_id"],
            "if_revision": 1,
            "title": "renamed",
        },
    ).result["item"]
    assert updated["title"] == "renamed" and updated["revision"] > 1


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


def test_an_agent_cannot_be_an_owner(ledger: Harness) -> None:
    """The owner is the person the work is for: naming an agent is refused, by anyone."""
    for by in ("agent", "other_agent", "owner"):
        body = _create_body(ledger, ledger.rid("key"), "mine") | {"owner": ledger.agent.principal}
        reply = ledger.party(by).client.call("item_create", body)
        assert reply.code == "validation_failed", f"{by}: {reply.describe()}"


def test_owners_act_on_their_own_items(ledger: Harness) -> None:
    """An owner credential cannot create, change or close another owner's items (forbidden)."""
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
            "if_revision": 1,
            "title": "x",
        },
    )
    assert update.code == "forbidden", update.describe()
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
