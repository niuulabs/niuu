"""Conditional edges and protected steps: work released only by a permitting answer (promise 4)."""

from __future__ import annotations

from niuu.ledger_api.client import Reply
from niuu.ledger_api.conformance.harness import Harness


def _edge(
    ledger: Harness, by: str, dependent: str, prerequisite: str, condition: dict | None = None
) -> Reply:
    body: dict = {"request_id": ledger.rid("edge"), "from": dependent, "to": prerequisite}
    if condition is not None:
        body["condition"] = condition
    return ledger.party(by).client.call("edge_add", body)


def _remove(ledger: Harness, by: str, dependent: str, prerequisite: str) -> Reply:
    return ledger.party(by).client.call(
        "edge_remove", {"request_id": ledger.rid("unedge"), "from": dependent, "to": prerequisite}
    )


def _close(ledger: Harness, by: str, item_id: str, state: str = "done") -> Reply:
    return ledger.party(by).client.call(
        "item_close", {"request_id": ledger.rid("close"), "item_id": item_id, "state": state}
    )


def _setup(ledger: Harness) -> tuple[dict, dict, dict]:
    """A decision with an ask, and a task that depends on its approve option."""
    decision, ask = ledger.item_with_ask()
    task = ledger.create_item(kind="task")
    edge = _edge(
        ledger,
        "agent",
        task["item_id"],
        decision["item_id"],
        {"ask_id": ask["ask_id"], "options": ["approve"]},
    )
    assert edge.result["edge"]["state"] == "pending", edge.describe()
    # The new dependent is a consequence the owner must see: the ask has a new revision.
    return decision, ledger.get_ask(ask["ask_id"]), task


def _edge_state(ledger: Harness, task_id: str, decision_id: str) -> str | None:
    item = ledger.get_item(task_id)["item"]
    for e in item["depends_on"]:
        if e["to"] == decision_id:
            return e["state"]
    return None


def _assert_agent_blocked(ledger: Harness, decision: dict, task: dict) -> None:
    for reply in (
        _remove(ledger, "agent", task["item_id"], decision["item_id"]),
        _close(ledger, "agent", task["item_id"]),
        _close(ledger, "agent", decision["item_id"]),
    ):
        assert reply.code == "protected", reply.describe()


def test_agent_cannot_close_an_item_with_an_open_ask(ledger: Harness) -> None:
    """Closing an item that carries an open ask is protected; owner or authority may."""
    for closer in ("owner", "authority"):
        item, _ = ledger.item_with_ask()
        for state in ("done", "dropped"):
            reply = _close(ledger, "agent", item["item_id"], state)
            assert reply.code == "protected", reply.describe()
        assert _close(ledger, closer, item["item_id"], "dropped").ok


def test_hard_dependency_on_an_ask_must_be_conditional(ledger: Harness) -> None:
    """A plain edge onto an item with an ask, or an ask on an item with plain dependents, is
    refused."""
    decision, ask = ledger.item_with_ask()
    task = ledger.create_item(kind="task")
    reply = _edge(ledger, "agent", task["item_id"], decision["item_id"])
    assert reply.code == "conditional_edge_required", reply.describe()
    later = ledger.create_item()
    dependent = ledger.create_item(kind="task")
    assert _edge(ledger, "agent", dependent["item_id"], later["item_id"]).ok
    reply = ledger.agent.client.call(
        "ask_open",
        {"request_id": ledger.rid("ask"), "item_id": later["item_id"], "terms": ledger.terms()},
    )
    assert reply.code == "conditional_edge_required", reply.describe()


def test_condition_must_name_the_prerequisites_ask(ledger: Harness) -> None:
    """A condition names the ask on the prerequisite item and its options."""
    decision, ask = ledger.item_with_ask()
    _, other_ask = ledger.item_with_ask()
    task = ledger.create_item(kind="task")
    wrong_ask = _edge(
        ledger,
        "agent",
        task["item_id"],
        decision["item_id"],
        {"ask_id": other_ask["ask_id"], "options": ["approve"]},
    )
    assert wrong_ask.code == "validation_failed", wrong_ask.describe()
    wrong_option = _edge(
        ledger,
        "agent",
        task["item_id"],
        decision["item_id"],
        {"ask_id": ask["ask_id"], "options": ["nope"]},
    )
    assert wrong_option.code == "validation_failed", wrong_option.describe()


def test_pending_conditional_edge_is_protected(ledger: Harness) -> None:
    """While the ask is open, an agent can neither remove the edge nor close either end."""
    decision, _, task = _setup(ledger)
    assert ledger.get_item(task["item_id"])["item"]["ready"] is False
    _assert_agent_blocked(ledger, decision, task)


def test_permitting_answer_releases(ledger: Harness) -> None:
    """An accepted answer choosing a permitting option meets the edge; a later revision does not
    recall it."""
    decision, ask, task = _setup(ledger)
    assert ledger.answer(ask, ["approve"]).ok
    assert _edge_state(ledger, task["item_id"], decision["item_id"]) == "met"
    assert ledger.get_item(task["item_id"])["item"]["ready"] is True
    ledger.owner.client.call(
        "ask_revise",
        {
            "request_id": ledger.rid("rev"),
            "ask_id": ask["ask_id"],
            "if_revision": ask["revision"],
            "terms": ledger.terms(question="Again?"),
        },
    ).result
    assert _edge_state(ledger, task["item_id"], decision["item_id"]) == "met"


def test_rejecting_answer_blocks_and_stays_protected(ledger: Harness) -> None:
    """An answer choosing no permitting option blocks the edge; agents still cannot remove it or
    close either end."""
    decision, ask, task = _setup(ledger)
    assert ledger.answer(ask, ["reject"]).ok
    assert _edge_state(ledger, task["item_id"], decision["item_id"]) == "blocked"
    assert ledger.get_item(task["item_id"])["item"]["ready"] is False
    _assert_agent_blocked(ledger, decision, task)
    assert _close(ledger, "owner", decision["item_id"]).ok
    assert _edge_state(ledger, task["item_id"], decision["item_id"]) == "blocked"
    assert _remove(ledger, "owner", task["item_id"], decision["item_id"]).ok
    assert ledger.get_item(task["item_id"])["item"]["ready"] is True


def test_withdrawal_blocks_and_stays_protected(ledger: Harness) -> None:
    """A withdrawn ask leaves its dependents blocked and every bypass protected."""
    decision, ask, task = _setup(ledger)
    ledger.agent.client.call(
        "ask_withdraw", {"request_id": ledger.rid("wd"), "ask_id": ask["ask_id"]}
    ).result
    assert _edge_state(ledger, task["item_id"], decision["item_id"]) == "blocked"
    _assert_agent_blocked(ledger, decision, task)
    assert _remove(ledger, "authority", task["item_id"], decision["item_id"]).ok


def test_revision_after_rejection_reopens_the_edge(ledger: Harness) -> None:
    """Changing one's mind: a new revision turns a blocked edge back to pending, and a permitting
    answer releases it."""
    decision, ask, task = _setup(ledger)
    assert ledger.answer(ask, ["reject"]).ok
    revised = ledger.owner.client.call(
        "ask_revise",
        {
            "request_id": ledger.rid("rev"),
            "ask_id": ask["ask_id"],
            "if_revision": ask["revision"],
            "terms": ledger.terms(),
        },
    ).result["ask"]
    assert revised["state"] == "open"
    assert _edge_state(ledger, task["item_id"], decision["item_id"]) == "pending"
    assert ledger.answer(revised, ["approve"]).ok
    assert _edge_state(ledger, task["item_id"], decision["item_id"]) == "met"
    assert len(ledger.get_ask(ask["ask_id"])["acceptances"]) == 2


def test_cycle_is_refused(ledger: Harness) -> None:
    """An edge that would close a cycle is dependency_cycle."""
    a = ledger.create_item(kind="task")
    b = ledger.create_item(kind="task")
    assert _edge(ledger, "agent", a["item_id"], b["item_id"]).ok
    reply = _edge(ledger, "agent", b["item_id"], a["item_id"])
    assert reply.code == "dependency_cycle", reply.describe()


def test_plain_edges_are_not_protected(ledger: Harness) -> None:
    """Plain edges between items without asks stay free to edit: the rule is aimed at asks only."""
    a = ledger.create_item(kind="task")
    b = ledger.create_item(kind="task")
    assert _edge(ledger, "agent", a["item_id"], b["item_id"]).ok
    assert ledger.get_item(a["item_id"])["item"]["ready"] is False
    assert _remove(ledger, "agent", a["item_id"], b["item_id"]).ok
    assert ledger.get_item(a["item_id"])["item"]["ready"] is True


def test_plain_edge_refused_after_answer_or_withdrawal(ledger: Harness) -> None:
    """A plain dependency onto an answered or withdrawn ask's item is refused as well."""
    rejected, ask = ledger.item_with_ask()
    assert ledger.answer(ask, ["reject"]).ok
    withdrawn, other = ledger.item_with_ask()
    ledger.agent.client.call(
        "ask_withdraw", {"request_id": ledger.rid("wd"), "ask_id": other["ask_id"]}
    ).result
    for decision in (rejected, withdrawn):
        task = ledger.create_item(kind="task")
        reply = _edge(ledger, "agent", task["item_id"], decision["item_id"])
        assert reply.code == "conditional_edge_required", reply.describe()


def test_edge_added_after_the_answer(ledger: Harness) -> None:
    """Agents cannot hang work on an answered ask (protected); an owner's or an authority's edge
    follows it."""
    decision, ask = ledger.item_with_ask()
    assert ledger.answer(ask, ["approve"]).ok
    late = ledger.create_item(kind="task")
    cond = {"ask_id": ask["ask_id"]}
    reply = _edge(
        ledger, "agent", late["item_id"], decision["item_id"], {**cond, "options": ["approve"]}
    )
    assert reply.code == "protected", reply.describe()
    assert ledger.get_item(late["item_id"])["item"]["depends_on"] == []
    permitted = ledger.create_item(kind="task")
    refused = ledger.create_item(kind="task")
    for by, dependent in (("owner", permitted), ("authority", late)):
        met = _edge(
            ledger, by, dependent["item_id"], decision["item_id"], {**cond, "options": ["approve"]}
        )
        assert met.result["edge"]["state"] == "met"
    blocked = _edge(
        ledger, "owner", refused["item_id"], decision["item_id"], {**cond, "options": ["reject"]}
    )
    assert blocked.result["edge"]["state"] == "blocked"
    assert ledger.get_item(permitted["item_id"])["item"]["ready"] is True
    assert ledger.get_item(refused["item_id"])["item"]["ready"] is False


def _update(ledger: Harness, by: str, item_id: str, **change: str) -> Reply:
    revision = ledger.get_item(item_id)["item"]["revision"]
    body = {"request_id": ledger.rid("upd"), "item_id": item_id, "if_revision": revision}
    return ledger.party(by).client.call("item_update", {**body, **change})


def _kept(ask: dict) -> dict:
    """What an answered revision keeps as the owner saw it (a 1.x Ledger may show more)."""
    kept = {k: ask[k] for k in ("revision", "state", "digest", "item_title", "terms")}
    kept["dependents"] = [(d["item_id"], d["title"], d["options"]) for d in ask["dependents"]]
    return kept


def _assert_updates(ledger: Harness, by: str, item_id: str, **change: str) -> None:
    """The update goes through and is there when the item is read again."""
    reply = _update(ledger, by, item_id, **change)
    assert reply.ok, f"{by} {change}: {reply.describe()}"
    now = ledger.get_item(item_id)["item"]
    assert {k: now.get(k) for k in change} == change


def _assert_retitle_refused(ledger: Harness, item_id: str) -> None:
    """An agent's new title is protected, alone or with a body, and nothing of it is written."""
    before = ledger.get_item(item_id)["item"]
    for change in ({"title": "Something else"}, {"title": "Something else", "body": "and why"}):
        reply = _update(ledger, "agent", item_id, **change)
        assert reply.code == "protected", reply.describe()
    now = ledger.get_item(item_id)["item"]
    assert (now["title"], now.get("body")) == (before["title"], before.get("body"))


def _answered_dependents(ledger: Harness) -> list[tuple[dict, dict]]:
    """Two answered asks, each with its dependent: one released, one blocked by the answer."""
    found = []
    for option, state in (("approve", "met"), ("reject", "blocked")):
        decision, ask, task = _setup(ledger)
        assert ledger.answer(ask, [option]).ok
        assert _edge_state(ledger, task["item_id"], decision["item_id"]) == state
        found.append((ledger.get_ask(ask["ask_id"]), task))
    return found


def test_agents_cannot_retitle_dependents_of_an_answer(ledger: Harness) -> None:
    """The title the owner was shown is protected after the answer, released or blocked."""
    for ask, task in _answered_dependents(ledger):
        _assert_retitle_refused(ledger, task["item_id"])
        assert _kept(ledger.get_ask(ask["ask_id"])) == _kept(ask)


def test_owner_and_authority_retitle_dependents_of_an_answer(ledger: Harness) -> None:
    """The owner and an answer authority may; the ask keeps the title the owner saw."""
    for ask, task in _answered_dependents(ledger):
        for by in ("owner", "authority"):
            _assert_updates(ledger, by, task["item_id"], title=f"Renamed by the {by}")
        assert _kept(ledger.get_ask(ask["ask_id"])) == _kept(ask)


def test_answered_approvals_keep_their_title(ledger: Harness) -> None:
    """The title of an approval is protected once answered, whatever the answer; its body is not."""
    for option in ("approve", "reject"):
        item = ledger.create_item(kind="approval", title="Deploy to staging")
        ask = ledger.open_ask(item["item_id"])
        assert ledger.answer(ask, [option]).ok
        answered = ledger.get_ask(ask["ask_id"])
        _assert_retitle_refused(ledger, item["item_id"])
        _assert_updates(ledger, "agent", item["item_id"], body="Progress")
        for by in ("owner", "authority"):
            _assert_updates(ledger, by, item["item_id"], title=f"Renamed by the {by}")
        assert _kept(ledger.get_ask(ask["ask_id"])) == _kept(answered)


def test_other_answered_items_may_be_retitled(ledger: Harness) -> None:
    """An agent turns an answered decision into the next step; the ask keeps the title seen."""
    for kind in ("decision", "waiting", "task"):
        item = ledger.create_item(kind=kind, title="Decide how to get there")
        ask = ledger.open_ask(item["item_id"])
        assert ledger.answer(ask, ["approve"]).ok
        _assert_updates(ledger, "agent", item["item_id"], title="Book the car")
        assert ledger.get_ask(ask["ask_id"])["item_title"] == "Decide how to get there"


def test_only_titles_of_dependents_are_protected(ledger: Harness) -> None:
    """An agent still edits a dependent's body, and any other item's title."""
    for _, task in _answered_dependents(ledger):
        _assert_updates(ledger, "agent", task["item_id"], title=task["title"], body="Progress")
    other = ledger.create_item(kind="task")
    _assert_updates(ledger, "agent", other["item_id"], title="Unrelated")


def test_only_owner_or_authority_reopens_an_answer(ledger: Harness) -> None:
    """The asking agent cannot revise an answered ask (it would supersede the owner's answer)."""
    _, ask = ledger.item_with_ask()
    assert ledger.answer(ask, ["reject"]).ok
    reply = ledger.agent.client.call(
        "ask_revise",
        {
            "request_id": ledger.rid("rev"),
            "ask_id": ask["ask_id"],
            "if_revision": 1,
            "terms": ledger.terms(),
        },
    )
    assert reply.code == "forbidden", reply.describe()


def test_blocked_dependent_is_waiting_and_unanswerable(ledger: Harness) -> None:
    """A dependent blocked by a rejection: its own ask waits and refuses answers."""
    decision, ask, task = _setup(ledger)
    dependent_ask = ledger.open_ask(task["item_id"])
    assert ledger.answer(ask, ["reject"]).ok
    assert task["item_id"] not in ledger.view_ids("ready")
    assert task["item_id"] in ledger.view_ids("waiting")
    reply = ledger.answer(ledger.get_ask(dependent_ask["ask_id"]), ["approve"])
    assert reply.code == "ask_not_ready", reply.describe()
