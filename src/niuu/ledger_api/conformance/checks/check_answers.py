"""Answers: answer authorities only, signed statements, stale taps, replays, races (promise 3)."""

from __future__ import annotations

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from niuu.ledger_api.conformance.harness import Harness, race
from niuu.ledger_api.statement import sign_statement


def test_accepted_answer_writes_acceptance_and_receipt(ledger: Harness) -> None:
    """A valid answer is accepted once, with its delivery obligation for the recipient."""
    item, ask = ledger.item_with_ask()
    body = ledger.answer_body(ask, ["approve"])
    result = ledger.authority.client.call("answer", body).result
    acceptance, receipt = result["acceptance"], result["receipt"]
    assert result["replayed"] is False
    assert acceptance["ask_id"] == ask["ask_id"] and acceptance["ask_revision"] == 1
    assert acceptance["digest"] == ask["digest"]
    assert acceptance["answer"] == {"options": ["approve"]} and acceptance["basis"] == "explicit"
    assert acceptance["authority"] == ledger.authority.principal
    assert acceptance["request_id"] == body["request_id"]
    assert receipt["receipt_id"] == acceptance["receipt_id"]
    assert receipt["recipient"] == ask["recipient"] and receipt["state"] == "pending"
    assert receipt["cause"] == "answer" and receipt["acceptance_id"] == acceptance["acceptance_id"]
    assert (receipt["ask_id"], receipt["ask_revision"]) == (ask["ask_id"], 1)
    assert receipt["item_id"] == item["item_id"]
    after = ledger.get_ask(ask["ask_id"])
    assert after["state"] == "answered" and [a["acceptance_id"] for a in after["acceptances"]] == [
        acceptance["acceptance_id"]
    ]
    assert ledger.get_item(item["item_id"])["item"]["ask_state"] == "answered"


def test_agents_never_answer(ledger: Harness) -> None:
    """An agent credential calling answer is not_answer_authority, whoever signed the statement."""
    _, ask = ledger.item_with_ask()
    reply = ledger.agent.client.call("answer", ledger.answer_body(ask, ["approve"]))
    assert reply.code == "not_answer_authority", reply.describe()
    forged = ledger.answer_body(
        ask, ["approve"], authority=ledger.agent.principal, signer=Ed25519PrivateKey.generate()
    )
    reply = ledger.agent.client.call("answer", forged)
    assert reply.code == "not_answer_authority", reply.describe()
    assert ledger.get_ask(ask["ask_id"])["state"] == "open"


def test_owner_credential_does_not_answer_directly(ledger: Harness) -> None:
    """The decider's own credential is not an answer authority either."""
    _, ask = ledger.item_with_ask()
    reply = ledger.owner.client.call("answer", ledger.answer_body(ask, ["approve"]))
    assert reply.code == "not_answer_authority", reply.describe()


def test_statement_for_another_authority_is_refused(ledger: Harness) -> None:
    """The statement's authority must be the calling authority."""
    _, ask = ledger.item_with_ask()
    reply = ledger.answer(ask, ["approve"], authority="authority:conformance-someone-else")
    assert reply.code == "not_answer_authority", reply.describe()


def test_bad_signatures_are_refused(ledger: Harness) -> None:
    """A wrong key, a statement changed after signing, or a mismatched request id is
    statement_invalid."""
    _, ask = ledger.item_with_ask()
    wrong_key = ledger.answer(ask, ["approve"], signer=Ed25519PrivateKey.generate())
    assert wrong_key.code == "statement_invalid", wrong_key.describe()
    tampered = ledger.answer_body(ask, ["approve"])
    tampered["statement"]["answer"] = {"options": ["reject"]}
    reply = ledger.authority.client.call("answer", tampered)
    assert reply.code == "statement_invalid", reply.describe()
    mismatched = ledger.answer_body(ask, ["approve"])
    mismatched["request_id"] = ledger.rid("other")
    reply = ledger.authority.client.call("answer", mismatched)
    assert reply.code == "statement_invalid", reply.describe()
    assert ledger.get_ask(ask["ask_id"])["state"] == "open"


def test_statement_for_another_decider_or_item_is_refused(ledger: Harness) -> None:
    """Decider, tenant and item in the statement must be the ask's."""
    _, ask = ledger.item_with_ask()
    other_item = ledger.create_item()
    for over in (
        {"decider": ledger.other_owner},
        {"tenant": "conformance-other-tenant"},
        {"item_id": other_item["item_id"]},
    ):
        reply = ledger.answer(ask, ["approve"], **over)
        assert reply.code == "statement_invalid", f"{over}: {reply.describe()}"


def test_first_answer_stands(ledger: Harness) -> None:
    """A second answer to the same revision is ask_answered, carrying the first acceptance."""
    _, ask = ledger.item_with_ask()
    first = ledger.answer(ask, ["approve"]).result["acceptance"]
    second = ledger.answer(ask, ["reject"])
    assert second.code == "ask_answered", second.describe()
    assert second.body["acceptance"]["acceptance_id"] == first["acceptance_id"]
    assert second.body["acceptance"]["answer"] == {"options": ["approve"]}
    current = second.body.get("current") or {}
    assert (current.get("ask_id"), current.get("state")) == (ask["ask_id"], "answered")


def test_outcome_unknown_retry_replays(ledger: Harness) -> None:
    """Retrying an answer with the same request id and body replays the same acceptance."""
    _, ask = ledger.item_with_ask()
    body = ledger.answer_body(ask, ["approve"])
    first = ledger.authority.client.call("answer", body).result
    again = ledger.authority.client.call("answer", body).result
    assert again["replayed"] is True
    assert again["acceptance"]["acceptance_id"] == first["acceptance"]["acceptance_id"]
    assert again["receipt"]["receipt_id"] == first["receipt"]["receipt_id"]


def test_retry_with_another_answer_is_refused(ledger: Harness) -> None:
    """The same request id with a different answer is request_id_reused: no new choice before
    reconciling."""
    _, ask = ledger.item_with_ask()
    rid = ledger.rid("answer")
    ledger.authority.client.call(
        "answer", ledger.answer_body(ask, ["approve"], request_id=rid)
    ).result
    reply = ledger.authority.client.call(
        "answer", ledger.answer_body(ask, ["reject"], request_id=rid)
    )
    assert reply.code == "request_id_reused", reply.describe()


def test_stale_tap_is_refused(ledger: Harness) -> None:
    """An answer for an earlier revision, or for a digest not current, is ask_stale."""
    _, ask = ledger.item_with_ask()
    revised = ledger.agent.client.call(
        "ask_revise",
        {
            "request_id": ledger.rid("rev"),
            "ask_id": ask["ask_id"],
            "if_revision": 1,
            "terms": ledger.terms(question="Changed?"),
        },
    ).result["ask"]
    old = ledger.answer(ask, ["approve"])
    assert old.code == "ask_stale", old.describe()
    assert old.body["current"]["revision"] == 2
    wrong_digest = ledger.answer(revised, ["approve"], digest="sha256:" + "0" * 64)
    assert wrong_digest.code == "ask_stale", wrong_digest.describe()
    assert ledger.answer(revised, ["approve"]).ok


def test_withdrawn_ask_refuses_answers(ledger: Harness) -> None:
    """A tap on a withdrawn ask is ask_closed."""
    _, ask = ledger.item_with_ask()
    ledger.agent.client.call(
        "ask_withdraw", {"request_id": ledger.rid("wd"), "ask_id": ask["ask_id"]}
    ).result
    reply = ledger.answer(ask, ["approve"])
    assert reply.code == "ask_closed", reply.describe()


def test_answers_only_when_ready(ledger: Harness) -> None:
    """An ask on an item with an unmet dependency is ask_not_ready until Ready."""
    prerequisite = ledger.create_item(kind="task")
    item = ledger.create_item()
    ledger.agent.client.call(
        "edge_add",
        {"request_id": ledger.rid("edge"), "from": item["item_id"], "to": prerequisite["item_id"]},
    ).result
    ask = ledger.open_ask(item["item_id"])
    assert ask["ready"] is False
    reply = ledger.answer(ask, ["approve"])
    assert reply.code == "ask_not_ready", reply.describe()
    ledger.agent.client.call(
        "item_close",
        {"request_id": ledger.rid("close"), "item_id": prerequisite["item_id"], "state": "done"},
    ).result
    assert ledger.get_ask(ask["ask_id"])["ready"] is True
    assert ledger.answer(ask, ["approve"]).ok


def test_answers_that_do_not_fit_are_refused(ledger: Harness) -> None:
    """Unknown options, the wrong count for select, undeclared or missing text: answer_invalid."""
    _, one = ledger.item_with_ask()
    for options, text in (
        (["maybe"], None),
        (["approve", "reject"], None),
        ([], None),
        (["approve"], "and more"),
    ):
        reply = ledger.answer(one, options, text=text)
        assert reply.code == "answer_invalid", f"{options} {text!r}: {reply.describe()}"
    _, required = ledger.item_with_ask(text="required")
    reply = ledger.answer(required, ["approve"])
    assert reply.code == "answer_invalid", reply.describe()
    assert ledger.get_ask(one["ask_id"])["state"] == "open"


def test_declared_text_and_many_options(ledger: Harness) -> None:
    """select many takes several options; declared text is kept whole in the acceptance."""
    _, ask = ledger.item_with_ask(select="many", text="optional")
    acceptance = ledger.answer(ask, ["reject", "approve"], text="Both, in order.").result[
        "acceptance"
    ]
    assert acceptance["answer"] == {"options": ["approve", "reject"], "text": "Both, in order."}
    _, text_only = ledger.item_with_ask(options=[], text="required")
    acceptance = ledger.answer(text_only, [], text="Free answer").result["acceptance"]
    assert acceptance["answer"] == {"options": [], "text": "Free answer"}


def test_one_acceptance_under_concurrency(ledger: Harness) -> None:
    """Of many concurrent different answers to one revision, exactly one is accepted."""
    _, ask = ledger.item_with_ask()
    n = max(2, ledger.concurrency)
    bodies = [ledger.answer_body(ask, ["approve" if i % 2 else "reject"]) for i in range(n)]
    replies = race(ledger, bodies)
    accepted = [r for r in replies if r.ok]
    assert len(accepted) == 1, [r.describe() for r in replies]
    winner = accepted[0].result["acceptance"]["acceptance_id"]
    for r in replies:
        if not r.ok:
            assert r.code == "ask_answered", r.describe()
            assert r.body["acceptance"]["acceptance_id"] == winner
    assert len(ledger.get_ask(ask["ask_id"])["acceptances"]) == 1


def test_concurrent_retries_of_one_answer_agree(ledger: Harness) -> None:
    """Concurrent retries with one request id all return the one acceptance; exactly one is not a
    replay."""
    _, ask = ledger.item_with_ask()
    body = ledger.answer_body(ask, ["approve"])
    replies = race(ledger, [body] * max(2, ledger.concurrency))
    assert all(r.ok for r in replies), [r.describe() for r in replies]
    assert len({r.result["acceptance"]["acceptance_id"] for r in replies}) == 1
    assert sum(1 for r in replies if r.result["replayed"] is False) == 1


def test_signed_options_are_sorted(ledger: Harness) -> None:
    """A statement listing its options unsorted is statement_invalid (one canonical answer)."""
    _, ask = ledger.item_with_ask(select="many")
    body = ledger.answer_body(ask, ["approve", "reject"])
    body["statement"]["answer"] = {"options": ["reject", "approve"]}
    body["signature"] = sign_statement(body["statement"], ledger.authority.signing_key)
    reply = ledger.authority.client.call("answer", body)
    assert reply.code == "statement_invalid", reply.describe()
