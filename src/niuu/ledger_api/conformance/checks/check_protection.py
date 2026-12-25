"""Conditional edges and protected steps: work released only by a permitting answer (promise 4)."""

from __future__ import annotations

import pytest

from niuu.ledger_api.client import Reply
from niuu.ledger_api.conformance.harness import Harness

#: Kinds whose items are work somebody takes up: they carry no ask. The core one, and the usual
#: names of others; a Ledger that lists none of those is checked on tasks alone.
WORK_KINDS = {"task", "commitment", "habit"}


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
    # The new dependent is a consequence the decider must see: the ask has a new revision.
    return decision, ledger.get_ask(ask["ask_id"]), task


def _edge_state(ledger: Harness, task_id: str, decision_id: str) -> str | None:
    item = ledger.get_item(task_id)["item"]
    for e in item["depends_on"]:
        if e["to"] == decision_id:
            return e["state"]
    return None


def _assert_waits(ledger: Harness, by: str, decision: dict, task: dict) -> None:
    """While the ask is open, ``by`` can neither lift the edge nor close either end."""
    refused = [_remove(ledger, by, task["item_id"], decision["item_id"])]
    refused += [_close(ledger, by, task["item_id"], state) for state in ("done", "dropped")]
    # Not done: a Ledger may refuse that for a decision nobody answered, before anything else.
    refused.append(_close(ledger, by, decision["item_id"], "dropped"))
    for reply in refused:
        assert reply.code == "protected", reply.describe()


def _assert_not_permitted(ledger: Harness, by: str, decision: dict, task: dict) -> None:
    """After a no or a withdrawal, ``by`` can neither lift the edge nor report the work as done."""
    for reply in (
        _remove(ledger, by, task["item_id"], decision["item_id"]),
        _close(ledger, by, task["item_id"], "done"),
    ):
        assert reply.code == "protected", reply.describe()
    assert ledger.get_item(task["item_id"], by="agent")["item"]["state"] == "open"


def test_agent_cannot_close_an_item_with_an_open_ask(ledger: Harness) -> None:
    """Closing an item that carries an open ask is protected; decider, steward or authority may."""
    for closer in ("owner", "steward", "authority"):
        for kind, states in (("decision", ("dropped",)), ("waiting", ("done", "dropped"))):
            item = ledger.create_item(kind=kind)
            ledger.open_ask(item["item_id"])
            for state in states:
                reply = _close(ledger, "agent", item["item_id"], state)
                assert reply.code == "protected", reply.describe()
            assert _close(ledger, closer, item["item_id"], states[-1]).ok


def test_hard_dependency_on_an_ask_must_be_conditional(ledger: Harness) -> None:
    """A plain edge onto an item with an ask, or an ask on an item with plain dependents, is
    refused."""
    for kind in ("decision", "waiting"):
        asked = ledger.create_item(kind=kind)
        ledger.open_ask(asked["item_id"])
        task = ledger.create_item(kind="task")
        reply = _edge(ledger, "agent", task["item_id"], asked["item_id"])
        assert reply.code == "conditional_edge_required", f"{kind}: {reply.describe()}"
    later = ledger.create_item(kind="waiting")
    dependent = ledger.create_item(kind="task")
    assert _edge(ledger, "agent", dependent["item_id"], later["item_id"]).ok
    reply = ledger.agent.client.call(
        "ask_open",
        {
            "request_id": ledger.rid("ask"),
            "item_id": later["item_id"],
            "decider": ledger.owner.principal,
            "terms": ledger.terms(),
        },
    )
    assert reply.code == "conditional_edge_required", reply.describe()


def _assert_no_plain_edge(ledger: Harness, prerequisite: dict, dependent: dict) -> None:
    """Whoever may add an edge is refused, and nothing of it is written."""
    for by in ("agent", "owner", "steward"):
        reply = _edge(ledger, by, dependent["item_id"], prerequisite["item_id"])
        what = f"{dependent['kind']} onto {prerequisite['kind']}, {by}: {reply.describe()}"
        assert reply.code == "conditional_edge_required", what
    now = ledger.get_item(dependent["item_id"])["item"]
    assert now["depends_on"] == [] and now["revision"] == dependent["revision"]


def test_work_never_waits_plainly_for_a_decision(ledger: Harness) -> None:
    """Without an ask, a decision or an approval has no options that could free the work: nobody
    hangs work on it, and an ask makes the conditional edge possible."""
    for kind in ("decision", "approval"):
        undecided = ledger.create_item(kind=kind)
        _assert_no_plain_edge(ledger, undecided, ledger.create_item(kind="approval"))
        task = ledger.create_item(kind="task")
        _assert_no_plain_edge(ledger, undecided, task)
        ask = ledger.open_ask(undecided["item_id"])
        condition = {"ask_id": ask["ask_id"], "options": ["approve"]}
        edge = _edge(ledger, "agent", task["item_id"], undecided["item_id"], condition)
        assert edge.result["edge"]["state"] == "pending", edge.describe()


def test_work_never_waits_plainly_for_a_closed_decision(ledger: Harness) -> None:
    """Closed without an ask, a decision or an approval says no more about what was decided: done
    would meet the edge at once."""
    for kind in ("decision", "approval"):
        for state in ("done", "dropped"):
            closed = ledger.create_item(kind=kind)
            reply = _close(ledger, "agent", closed["item_id"], state)
            if state == "done" and reply.code == "validation_failed":
                continue  # A Ledger may refuse done for a decision nobody has answered.
            assert reply.ok, f"{kind}, {state}: {reply.describe()}"
            _assert_no_plain_edge(ledger, closed, ledger.create_item(kind="task"))


def test_work_carries_no_ask(ledger: Harness) -> None:
    """A question is an item of its own and the work waits for it: whoever asks, on work of any kind
    this Ledger knows, is refused, and nothing is written."""
    for kind in sorted(WORK_KINDS & set(ledger.discovery["kinds"])):
        work = ledger.create_item(kind=kind)
        for by in ("agent", "owner", "steward"):
            for named in ({"decider": ledger.owner.principal}, {}):
                body = {
                    "request_id": ledger.rid("ask"),
                    "item_id": work["item_id"],
                    "terms": ledger.terms(),
                    **named,
                }
                reply = ledger.party(by).client.call("ask_open", body)
                assert reply.code == "validation_failed", f"{kind}, {by}: {reply.describe()}"
        read = ledger.get_item(work["item_id"])
        assert read.get("ask") is None and read["item"].get("ask_id") is None
        assert read["item"]["revision"] == work["revision"]


def test_the_way_out_for_work_with_a_question(ledger: Harness) -> None:
    """The question on an item of its own, the work waiting for the options that free it: a no
    frees nothing, a later yes does."""
    work = ledger.create_item(kind="task")
    question, ask = ledger.item_with_ask()
    condition = {"ask_id": ask["ask_id"], "options": ["approve"]}
    assert _edge(ledger, "agent", work["item_id"], question["item_id"], condition).ok
    assert ledger.answer(ledger.get_ask(ask["ask_id"]), ["reject"]).ok
    assert ledger.get_item(work["item_id"])["item"]["ready"] is False
    _reopen(ledger, ask)
    assert ledger.answer(ledger.get_ask(ask["ask_id"]), ["approve"]).ok
    assert ledger.get_item(work["item_id"])["item"]["ready"] is True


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
    _assert_waits(ledger, "agent", decision, task)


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
    report the work as done. Both ends can be dropped."""
    decision, ask, task = _setup(ledger)
    assert ledger.answer(ask, ["reject"]).ok
    assert _edge_state(ledger, task["item_id"], decision["item_id"]) == "blocked"
    assert ledger.get_item(task["item_id"])["item"]["ready"] is False
    _assert_not_permitted(ledger, "agent", decision, task)
    other = ledger.create_item(kind="task")
    condition = {"ask_id": ask["ask_id"], "options": ["approve"]}
    assert _edge(ledger, "owner", other["item_id"], decision["item_id"], condition).ok
    assert _close(ledger, "agent", other["item_id"], "dropped").ok
    assert _close(ledger, "agent", decision["item_id"], "done").ok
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
    _assert_not_permitted(ledger, "agent", decision, task)
    assert _remove(ledger, "authority", task["item_id"], decision["item_id"]).ok
    assert _close(ledger, "agent", decision["item_id"], "dropped").ok


def test_dropping_after_a_withdrawal(ledger: Harness) -> None:
    """Work whose ask was withdrawn can be dropped by whoever may update it."""
    _, ask, task = _setup(ledger)
    withdraw = {"request_id": ledger.rid("wd"), "ask_id": ask["ask_id"]}
    ledger.agent.client.call("ask_withdraw", withdraw).result
    assert _close(ledger, "agent", task["item_id"], "dropped").ok


def test_an_answer_releases_the_work_for_good(ledger: Harness) -> None:
    """After a permitting answer the agent closes both ends itself: nobody is asked twice."""
    decision, ask, task = _setup(ledger)
    assert ledger.answer(ask, ["approve"]).ok
    assert _close(ledger, "agent", task["item_id"], "done").result["item"]["state"] == "done"
    assert _close(ledger, "agent", decision["item_id"], "done").result["item"]["state"] == "done"


def _reopen(ledger: Harness, ask: dict) -> dict:
    current = ledger.get_ask(ask["ask_id"])
    revise = {
        "request_id": ledger.rid("rev"),
        "ask_id": ask["ask_id"],
        "if_revision": current["revision"],
        "terms": ledger.terms(question="Are you sure?"),
    }
    return ledger.owner.client.call("ask_revise", revise).result["ask"]


def test_a_revision_protects_again(ledger: Harness) -> None:
    """While a revised ask is open, released work can't be closed either; the next answer frees it,
    a no included: a met edge stays met."""
    for option in ("approve", "reject"):
        decision, ask, task = _setup(ledger)
        assert ledger.answer(ask, ["approve"]).ok
        again = _reopen(ledger, ask)
        assert _edge_state(ledger, task["item_id"], decision["item_id"]) == "met"
        _assert_waits(ledger, "agent", decision, task)
        assert ledger.answer(again, [option]).ok
        assert _edge_state(ledger, task["item_id"], decision["item_id"]) == "met"
        assert _close(ledger, "agent", task["item_id"], "done").ok


def test_released_work_keeps_its_title(ledger: Harness) -> None:
    """During a revision, and after the withdrawal that ends it, an agent can't put other work in
    the place of what the first answer released."""
    decision, ask, task = _setup(ledger)
    assert ledger.answer(ask, ["approve"]).ok
    _reopen(ledger, ask)
    _assert_retitle_refused(ledger, task["item_id"])
    _assert_updates(ledger, "agent", task["item_id"], body="Progress")
    withdraw = {"request_id": ledger.rid("wd"), "ask_id": ask["ask_id"]}
    ledger.agent.client.call("ask_withdraw", withdraw).result
    assert _edge_state(ledger, task["item_id"], decision["item_id"]) == "met"
    _assert_retitle_refused(ledger, task["item_id"])
    _assert_updates(ledger, "owner", task["item_id"], title="Renamed by the decider")


def test_an_earlier_yes_releases_no_later_work(ledger: Harness) -> None:
    """Work added while a revised ask is open, or after its withdrawal, waits for an answer of its
    own: the yes to the earlier revision was not about it."""
    for end in ("reject", "withdraw"):
        decision, ask, _ = _setup(ledger)
        assert ledger.answer(ask, ["approve"]).ok
        _reopen(ledger, ask)
        condition = {"ask_id": ask["ask_id"], "options": ["approve"]}
        late = ledger.create_item(kind="task")
        edge = _edge(ledger, "agent", late["item_id"], decision["item_id"], condition)
        assert edge.result["edge"]["state"] == "pending"
        if end == "reject":
            assert ledger.answer(ledger.get_ask(ask["ask_id"]), ["reject"]).ok
        else:
            withdraw = {"request_id": ledger.rid("wd"), "ask_id": ask["ask_id"]}
            ledger.agent.client.call("ask_withdraw", withdraw).result
            later = ledger.create_item(kind="task")
            edge = _edge(ledger, "agent", later["item_id"], decision["item_id"], condition)
            assert not edge.ok or edge.result["edge"]["state"] == "blocked", edge.describe()
        assert _edge_state(ledger, late["item_id"], decision["item_id"]) == "blocked"
        _assert_not_permitted(ledger, "agent", decision, late)


def test_an_asked_item_closes_after_its_ask_is_withdrawn(ledger: Harness) -> None:
    """A withdrawn ask holds back only what waits on it: the asked item itself may be done."""
    asked = ledger.create_item(kind="waiting")
    ask = ledger.open_ask(asked["item_id"])
    waits = ledger.create_item(kind="task")
    condition = {"ask_id": ask["ask_id"], "options": ["approve"]}
    assert _edge(ledger, "agent", waits["item_id"], asked["item_id"], condition).ok
    withdraw = {"request_id": ledger.rid("wd"), "ask_id": ask["ask_id"]}
    ledger.agent.client.call("ask_withdraw", withdraw).result
    assert _close(ledger, "agent", asked["item_id"], "done").ok
    assert _edge_state(ledger, waits["item_id"], asked["item_id"]) == "blocked"
    assert _close(ledger, "agent", waits["item_id"], "done").code == "protected"


def test_work_under_two_asks_needs_both(ledger: Harness) -> None:
    """One yes and one open ask: protected. One yes and one no: dropped, never done. Two: done."""
    for second in (None, "reject", "approve"):
        task = ledger.create_item(kind="task")
        asks = []
        for _ in range(2):
            decision, ask = ledger.item_with_ask()
            condition = {"ask_id": ask["ask_id"], "options": ["approve"]}
            assert _edge(ledger, "agent", task["item_id"], decision["item_id"], condition).ok
            asks.append(ledger.get_ask(ask["ask_id"]))
        assert ledger.answer(asks[0], ["approve"]).ok
        if second is None:
            allowed = set()
        else:
            assert ledger.answer(asks[1], [second]).ok
            allowed = {"dropped"} if second == "reject" else {"done"}
        for state in ("done", "dropped"):
            if state in allowed:
                assert _close(ledger, "agent", task["item_id"], state).ok, second
                break
            reply = _close(ledger, "agent", task["item_id"], state)
            assert reply.code == "protected", f"{second}, {state}: {reply.describe()}"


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
    """Plain edges between tasks without asks stay free to edit: the rule is aimed at decisions."""
    a = ledger.create_item(kind="task")
    b = ledger.create_item(kind="task")
    assert _edge(ledger, "agent", a["item_id"], b["item_id"]).ok
    assert ledger.get_item(a["item_id"])["item"]["ready"] is False
    assert _remove(ledger, "agent", a["item_id"], b["item_id"]).ok
    assert ledger.get_item(a["item_id"])["item"]["ready"] is True


def test_plain_edge_refused_after_answer_or_withdrawal(ledger: Harness) -> None:
    """A plain dependency onto an answered or withdrawn ask's item is refused as well, also once
    that item is closed."""
    for kind in ("decision", "waiting"):
        for end in ("reject", "withdraw"):
            asked = ledger.create_item(kind=kind)
            ask = ledger.open_ask(asked["item_id"])
            if end == "reject":
                assert ledger.answer(ask, ["reject"]).ok
            else:
                withdraw = {"request_id": ledger.rid("wd"), "ask_id": ask["ask_id"]}
                ledger.agent.client.call("ask_withdraw", withdraw).result
            task = ledger.create_item(kind="task")
            for state in ("open", "done" if kind == "waiting" else "dropped"):
                if state != "open":
                    assert _close(ledger, "agent", asked["item_id"], state).ok
                reply = _edge(ledger, "agent", task["item_id"], asked["item_id"])
                what = f"{kind}, {end}, {state}: {reply.describe()}"
                assert reply.code == "conditional_edge_required", what


def test_edge_added_after_the_answer(ledger: Harness) -> None:
    """Agents cannot hang work on an answered ask (protected); the decider's or an authority's edge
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
    """What an ask's revision keeps as the decider saw it (a 1.x Ledger may show more)."""
    same = ("decider", "recipient", "revision", "state", "digest", "item_title", "terms")
    kept = {k: ask[k] for k in (*same, "revised_at", "default_permitted")}
    kept["default_due_at"] = ask.get("default_due_at")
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
    """The title the decider was shown is protected after the answer, released or blocked."""
    for ask, task in _answered_dependents(ledger):
        _assert_retitle_refused(ledger, task["item_id"])
        assert _kept(ledger.get_ask(ask["ask_id"])) == _kept(ask)


def test_decider_and_authority_retitle_dependents_of_an_answer(ledger: Harness) -> None:
    """The decider and an answer authority may; the ask keeps the title the decider saw."""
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


def test_a_revised_approval_keeps_its_title(ledger: Harness) -> None:
    """While an answered approval is revised, and after the withdrawal that ends it, its title is
    still what was answered."""
    item = ledger.create_item(kind="approval", title="Deploy to staging")
    ask = ledger.open_ask(item["item_id"])
    assert ledger.answer(ask, ["approve"]).ok
    _reopen(ledger, ask)
    _assert_retitle_refused(ledger, item["item_id"])
    withdraw = {"request_id": ledger.rid("wd"), "ask_id": ask["ask_id"]}
    ledger.agent.client.call("ask_withdraw", withdraw).result
    _assert_retitle_refused(ledger, item["item_id"])
    _assert_updates(ledger, "owner", item["item_id"], title="Renamed by the decider")


def test_other_answered_items_may_be_retitled(ledger: Harness) -> None:
    """An agent turns an answered decision into the next step; the ask keeps the title seen."""
    for kind in ("decision", "waiting"):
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


def test_only_decider_or_authority_reopens_an_answer(ledger: Harness) -> None:
    """The asking agent cannot revise an answered ask (it would supersede the decider's answer)."""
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
    decision, ask, _ = _setup(ledger)
    dependent = ledger.create_item(kind="decision")
    condition = {"ask_id": ask["ask_id"], "options": ["approve"]}
    assert _edge(ledger, "agent", dependent["item_id"], decision["item_id"], condition).ok
    dependent_ask = ledger.open_ask(dependent["item_id"])
    assert ledger.answer(ledger.get_ask(ask["ask_id"]), ["reject"]).ok
    assert dependent["item_id"] not in ledger.view_ids("ready")
    assert dependent["item_id"] in ledger.view_ids("waiting")
    reply = ledger.answer(ledger.get_ask(dependent_ask["ask_id"]), ["approve"])
    assert reply.code == "ask_not_ready", reply.describe()


def _agents_items(
    ledger: Harness, owner: str, kind: str = "decision", **terms: object
) -> tuple[dict, dict, dict]:
    """An asked item and the task waiting on its approve option, both owned by ``owner``; the ask
    is [owner]'s person's to decide."""
    decision = ledger.create_item(kind=kind, owner=owner)
    ask = ledger.open_ask(decision["item_id"], **terms)
    task = ledger.create_item(kind="task", owner=owner)
    condition = {"ask_id": ask["ask_id"], "options": ["approve"]}
    edge = _edge(ledger, "agent", task["item_id"], decision["item_id"], condition)
    assert edge.result["edge"]["state"] == "pending", edge.describe()
    return decision, ledger.get_ask(ask["ask_id"], by="agent"), task


def _give(ledger: Harness, item_id: str, owner: str) -> None:
    now = ledger.get_item(item_id, by="agent")["item"]
    body = {"request_id": ledger.rid("hand"), "item_id": item_id, "if_revision": now["revision"]}
    ledger.agent.client.call("item_update", {**body, "owner": owner}).result


def _assert_no_way_round(ledger: Harness, by: str, decision: dict, ask: dict, task: dict) -> None:
    """After a rejection: no edge lifted or added, no new title, no reopening, by ``by``."""
    other = ledger.create_item(kind="task")
    condition = {"ask_id": ask["ask_id"], "options": ["reject"]}
    refused = [
        _remove(ledger, by, task["item_id"], decision["item_id"]),
        _edge(ledger, by, other["item_id"], decision["item_id"], condition),
        _update(ledger, by, task["item_id"], title="Something else"),
    ]
    for reply in refused:
        assert reply.code == "protected", reply.describe()
    revise = {
        "request_id": ledger.rid("rev"),
        "ask_id": ask["ask_id"],
        "if_revision": ask["revision"],
        "terms": ledger.terms(),
    }
    reply = ledger.party(by).client.call("ask_revise", revise)
    assert reply.code == "forbidden", reply.describe()
    assert _edge_state(ledger, task["item_id"], decision["item_id"]) == "blocked"


def test_an_agent_that_owns_the_items_decides_nothing(ledger: Harness) -> None:
    """Owning the asked item and the work waiting on it lifts no protection, before or after."""
    decision, ask, task = _agents_items(ledger, ledger.agent.principal)
    _assert_waits(ledger, "agent", decision, task)
    assert ledger.answer(ask, ["reject"]).ok
    _assert_not_permitted(ledger, "agent", decision, task)
    _assert_no_way_round(ledger, "agent", decision, ask, task)


def test_a_person_who_owns_the_items_decides_nothing(ledger: Harness) -> None:
    """[owner]'s own items under another person's ask: protected from [owner] too."""
    decision = ledger.create_item()
    ask = ledger.open_ask(decision["item_id"], decider=ledger.other_owner)
    task = ledger.create_item(kind="task")
    condition = {"ask_id": ask["ask_id"], "options": ["approve"]}
    assert _edge(ledger, "agent", task["item_id"], decision["item_id"], condition).ok
    _assert_waits(ledger, "owner", decision, task)
    asked = ledger.get_ask(ask["ask_id"])
    assert ledger.answer(asked, ["reject"]).ok
    _assert_not_permitted(ledger, "owner", decision, task)
    _assert_no_way_round(ledger, "owner", decision, asked, task)


def test_a_step_on_several_asks_needs_the_decider_of_each(ledger: Harness) -> None:
    """One task under two people's asks: the decider of one can neither close nor retitle it, nor
    report it as done when only their own ask was refused."""
    for theirs in ("approve", "reject"):
        task = ledger.create_item(kind="task")
        asks = []
        for decider in (ledger.owner.principal, ledger.other_owner):
            decision = ledger.create_item()
            ask = ledger.open_ask(decision["item_id"], decider=decider)
            condition = {"ask_id": ask["ask_id"], "options": ["approve"]}
            assert _edge(ledger, "agent", task["item_id"], decision["item_id"], condition).ok
            asks.append(ledger.get_ask(ask["ask_id"]))
        assert _close(ledger, "owner", task["item_id"]).code == "protected"
        for ask, option in zip(asks, (theirs, "approve"), strict=True):
            assert ledger.answer(ask, [option]).ok
        reply = _update(ledger, "owner", task["item_id"], title="Something else")
        assert reply.code == "protected", reply.describe()
        if theirs == "reject":
            assert _close(ledger, "owner", task["item_id"], "done").code == "protected"
        assert _update(ledger, "authority", task["item_id"], title="Agreed by both").ok


def test_handing_items_over_moves_no_say(ledger: Harness) -> None:
    """Whoever the items go to, before the ask, while it is open or after the answer: the ask, its
    revision and its decider stay, and the new owner gets past nothing."""
    mine, steward = ledger.agent.principal, ledger.steward.principal
    first = ledger.create_item()
    _give(ledger, first["item_id"], mine)
    assert ledger.open_ask(first["item_id"])["decider"] == ledger.owner.principal
    default = {"option": "reject", "after": "PT1H", "terms": "t"}
    decision, ask, task = _agents_items(ledger, ledger.owner.principal, default=default)
    ask = ledger.permit(ask).result["ask"]
    assert ask["default_permitted"] is True
    for new_owner in (mine, steward):
        for item in (decision, task):
            _give(ledger, item["item_id"], new_owner)
        now = ledger.get_ask(ask["ask_id"], by="agent")
        assert _kept(now) == _kept(ask) and now["digest"] == ledger.digest_of(now)
        _assert_waits(ledger, "agent", decision, task)
    assert ledger.answer(ask, ["reject"]).ok
    answered = ledger.get_ask(ask["ask_id"], by="agent")
    for new_owner, party in ((mine, "agent"), (steward, "steward")):
        for item in (decision, task):
            _give(ledger, item["item_id"], new_owner)
        assert _kept(ledger.get_ask(ask["ask_id"], by="agent")) == _kept(answered)
        _assert_not_permitted(ledger, "agent", decision, task)
        _assert_no_way_round(ledger, party, decision, answered, task)


def test_a_steward_closes_but_does_not_decide(ledger: Harness) -> None:
    """A steward may close an item under somebody else's ask. That answers nothing: what waits on
    the ask stays blocked, and lifting that is not the steward's."""
    # An item closed done as well: done meets a plain edge, and must not meet this one.
    for kind, state in (("decision", "dropped"), ("waiting", "done")):
        asked, ask, task = _agents_items(ledger, ledger.agent.principal, kind)
        withdraw = {"request_id": ledger.rid("wd"), "ask_id": ask["ask_id"]}
        reply = ledger.steward.client.call("ask_withdraw", withdraw)
        assert reply.code == "forbidden", reply.describe()
        assert _close(ledger, "steward", asked["item_id"], state).ok
        now = ledger.get_ask(ask["ask_id"], by="agent")
        assert now["state"] == "open" and now["acceptances"] == []
        waiting = ledger.get_item(task["item_id"], by="agent")["item"]
        assert waiting["ready"] is False
        assert _edge_state(ledger, task["item_id"], asked["item_id"]) == "pending"
        reply = _remove(ledger, "steward", task["item_id"], asked["item_id"])
        assert reply.code == "protected", reply.describe()


def test_the_decider_acts_on_items_others_own(ledger: Harness) -> None:
    """The decider, no steward, takes the protected steps of the ask on an agent's items."""
    decision, ask, task = _agents_items(ledger, ledger.agent.principal)
    assert ledger.answer(ask, ["reject"]).ok
    for more in ({"owner": ledger.owner.principal}, {"body": "mine now"}):
        reply = _update(ledger, "owner", task["item_id"], title="As I want it", **more)
        assert reply.code == "forbidden", reply.describe()
    assert _update(ledger, "owner", task["item_id"], title="As I want it").ok
    assert _remove(ledger, "owner", task["item_id"], decision["item_id"]).ok
    for option, state in (("approve", "done"), ("reject", "dropped"), ("reject", "done")):
        _, ask, task = _agents_items(ledger, ledger.agent.principal)
        assert ledger.answer(ask, [option]).ok
        reply = _close(ledger, "owner", task["item_id"], state)
        assert reply.ok, f"{option}, {state}: {reply.describe()}"
    free = ledger.create_item(kind="task", owner=ledger.agent.principal)
    reply = _close(ledger, "owner", free["item_id"])
    assert reply.code == "forbidden", reply.describe()


def test_an_answer_authority_makes_no_ordinary_edits(ledger: Harness) -> None:
    """The role alone gives the protected steps of an ask: no new item, no edit of one no ask
    concerns, and nothing else along with a protected title."""
    others = {"owner", "steward"} & set(ledger.authority.roles)
    if others:
        pytest.skip(f"[authority] also holds {sorted(others)}, which allow ordinary edits")
    call = ledger.authority.client.call
    items = [ledger.create_item(kind="task") for _ in range(3)]
    plain, before, other = (i["item_id"] for i in items)
    assert _edge(ledger, "agent", plain, before).ok
    decision, ask, task = _setup(ledger)
    assert ledger.answer(ask, ["approve"]).ok
    new = {"kind": "task", "title": "New", "reason": "Because", "owner": ledger.owner.principal}
    key = ledger.rid("authority-item")
    tried = {
        "create": call("item_create", {"request_id": key, "producer_key": key, **new}),
        "title": _update(ledger, "authority", plain, title="Something else"),
        "body": _update(ledger, "authority", plain, body="Something else"),
        "hand over": _update(ledger, "authority", plain, owner=ledger.agent.principal),
        "add edge": _edge(ledger, "authority", plain, other),
        "remove edge": _remove(ledger, "authority", plain, before),
        "close": _close(ledger, "authority", plain),
        "protected title and more": _update(
            ledger, "authority", task["item_id"], title="Agreed", owner=ledger.agent.principal
        ),
    }
    handed = ledger.create_item(kind="task")["item_id"]
    # A Ledger may refuse an authority as an owner; one that takes it still allows it no edit.
    reply = _update(ledger, "agent", handed, owner=ledger.authority.principal)
    assert reply.ok or reply.code == "validation_failed", reply.describe()
    kept = ledger.authority.principal if reply.ok else ledger.owner.principal
    assert ledger.get_item(handed)["item"]["owner"] == kept
    tried["title of the item handed to it"] = _update(ledger, "authority", handed, title="Mine")
    tried["close the item handed to it"] = _close(ledger, "authority", handed)
    allowed = {what: r.describe() for what, r in tried.items() if r.code != "forbidden"}
    assert not allowed, allowed
    now = ledger.get_item(plain)["item"]
    assert (now["title"], now["owner"], now["state"]) == (
        items[0]["title"],
        items[0]["owner"],
        "open",
    )
    assert [e["to"] for e in now["depends_on"]] == [before]
