"""The message log's limits: a message never fails or waits long because of its entry (P-35)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from niuu.adapters.inbound.logged_send import send_logged
from niuu.domain.message_log import MessageEntry, outcome_of
from niuu.domain.message_sender import session_sender, user_sender, voice_call_sender
from tests.support.message_log import InMemoryMessageLog, make_log

SECRET = "the words of the message"


def entry(**more) -> MessageEntry:
    sender = session_sender(session_id=str(uuid4()), name="voice", host="Thor")
    given = {"sender": sender, "sender_proof": "credential", "request_id": "r1", "body": SECRET}
    return MessageEntry(uuid4(), **(given | more))


async def send(log, **more) -> None:
    logged = log.message(entry(**more))
    await logged.leaving()
    await logged.answered(200, said="delivered")


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ({"status": 200, "said": "delivered"}, ("delivered", None)),
        ({"status": 202, "said": "pending"}, ("pending", None)),
        # Only the word itself counts.
        ({"status": 200}, ("unknown", None)),
        ({"status": 202, "said": "delivered"}, ("unknown", None)),
        ({"status": 200, "said": "delivered", "delivery": "pending"}, ("unknown", None)),
        ({"status": 200, "said": "delivered", "delivery": "blocked"}, ("delivered", None)),
        # A code Forge doesn't know could be the message, sent back.
        ({"status": 409, "code": SECRET}, ("refused", "not_accepted")),
        ({"status": 409, "code": "session_stopping"}, ("refused", "session_stopping")),
        ({"status": 404}, ("refused", "session_not_found")),
        ({"status": 403}, ("refused", "not_allowed")),
        ({"status": 502}, ("refused", "not_accepted")),
        ({"status": 502, "elsewhere": True}, ("unknown", "not_accepted")),
        ({"status": 409, "elsewhere": True}, ("refused", "not_accepted")),
        ({"status": 503, "code": "message_unconfirmed"}, ("unknown", "message_unconfirmed")),
        (
            {"status": 503, "code": "message_claim_unavailable"},
            ("unknown", "message_claim_unavailable"),
        ),
    ],
)
def test_an_answer_becomes_an_outcome(answer, expected) -> None:
    found = outcome_of(**answer)
    assert (found.outcome, found.reason) == expected


async def test_an_entry_is_there_before_the_answer() -> None:
    store = InMemoryMessageLog()
    logged = make_log(store).message(entry())
    await logged.leaving()
    assert (store.only.outcome.outcome, store.only.text) == ("unknown", SECRET)
    await logged.answered(200, said="delivered")
    assert store.only.outcome.outcome == "delivered"


async def test_a_text_for_another_machine_waits_for_its_answer() -> None:
    """Also when the log stops in between: a text that was turned away never stands there."""
    for status, kept in ((403, None), (404, None), (409, SECRET), (200, SECRET)):
        store = InMemoryMessageLog()
        logged = make_log(store).message(entry(session_host="Spark"))
        await logged.leaving()
        assert store.only.text is None
        await logged.answered(status, said="delivered")
        assert store.only.text == kept


async def test_another_machine_that_never_answers_leaves_unknown_and_the_text() -> None:
    store = InMemoryMessageLog()
    logged = make_log(store).message(entry(session_host="Spark"))
    await logged.leaving()
    await logged.failed()
    assert (store.only.outcome.outcome, store.only.text) == ("unknown", SECRET)


async def test_a_refusal_before_sending_has_no_text() -> None:
    store = InMemoryMessageLog()
    await make_log(store).message(entry()).answered(404)
    assert (store.only.outcome.reason, store.only.text) == ("session_not_found", None)


async def test_a_locked_log_costs_one_wait_and_then_none(caplog) -> None:
    store = InMemoryMessageLog()
    store.locked = True
    log = make_log(store)
    clock = asyncio.get_running_loop().time
    began = clock()
    await send(log)
    assert clock() - began > 0.15
    assert store.tries == 1
    await asyncio.gather(*(send(log) for _ in range(30)))
    assert store.tries == 1  # the table is left alone, so nobody waits for it
    health = log.health()
    assert (health["gaps"], health["paused"]) == (31, True)
    assert health["last_gap_at"]


async def test_thirty_at_once_wait_once_and_use_four_connections() -> None:
    """One after the other they would take 1.6 s."""
    store = InMemoryMessageLog()
    store.locked = True
    log = make_log(store)
    clock = asyncio.get_running_loop().time
    began = clock()
    await asyncio.gather(*(send(log) for _ in range(30)))
    assert clock() - began < 1.2
    assert store.most_at_once == 4
    assert log.health()["gaps"] == 30


async def test_a_slow_log_costs_nobody_more_than_the_limit() -> None:
    """The wait for a turn counts: 30 writes of 0.18 s, four at once, would be 1.4 s."""
    store = InMemoryMessageLog()
    store.takes = 0.18
    log = make_log(store)
    clock = asyncio.get_running_loop().time
    began = clock()
    await asyncio.gather(*(log.message(entry()).leaving() for _ in range(30)))
    assert clock() - began < 1.0
    assert log.health()["gaps"] == 30 - len(store.rows)


async def test_who_waits_for_a_turn_does_not_try_after_a_time_out() -> None:
    store = InMemoryMessageLog()
    store.locked = True
    log = make_log(store)
    first = asyncio.gather(*(log.message(entry()).leaving() for _ in range(4)))
    await asyncio.sleep(0.1)
    await log.message(entry()).leaving()
    await first
    assert store.tries == 4 and log.health()["gaps"] == 5


async def test_it_begins_again_after_the_pause() -> None:
    store = InMemoryMessageLog()
    store.locked = True
    log = make_log(store, pause_seconds=0.1)
    await send(log)
    store.locked = False
    await asyncio.sleep(0.12)
    await send(log)
    assert store.only.outcome.outcome == "delivered"
    assert log.health()["paused"] is False


async def test_a_failing_log_reports_each_message_without_its_words(caplog) -> None:
    store = InMemoryMessageLog()
    store.fault = RuntimeError(f"Failing row contains ({SECRET})")
    log = make_log(store)
    sent = entry()
    await log.message(sent).leaving()
    await send(log)
    lines = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(lines) == 2 and log.health()["gaps"] == 2
    said = lines[0].getMessage()
    for part in (str(sent.sender_session_id), str(sent.session_id), "r1", "RuntimeError"):
        assert part in said
    assert SECRET not in caplog.text


async def test_a_lost_outcome_is_counted_apart_and_stays_unknown(caplog) -> None:
    store = InMemoryMessageLog()
    log = make_log(store)
    logged = log.message(entry())
    await logged.leaving()
    store.fault = RuntimeError(SECRET)
    await logged.answered(200, said="delivered")
    assert store.only.outcome.outcome == "unknown"
    health = log.health()
    assert (health["gaps"], health["outcomes_missed"]) == (0, 1)
    assert SECRET not in caplog.text


async def test_a_cancelled_send_is_accounted_for_once() -> None:
    store = InMemoryMessageLog()
    log = make_log(store)
    log.message(entry()).cancelled()
    assert log.health()["gaps"] == 1

    logged = log.message(entry())
    await logged.leaving()
    logged.cancelled()
    health = log.health()
    assert (health["gaps"], health["outcomes_missed"]) == (1, 1)

    store.locked = True
    logged = log.message(entry())
    writing = asyncio.create_task(logged.leaving())
    await asyncio.sleep(0.05)
    writing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await writing
    logged.cancelled()
    assert log.health()["gaps"] == 2
    assert store.at_once == 0


async def test_a_send_that_is_cancelled_or_refused_ends_as_without_the_log() -> None:
    store = InMemoryMessageLog()
    log = make_log(store)

    async def _never() -> None:
        await asyncio.sleep(3600)

    sending = asyncio.create_task(send_logged(log.message(entry()), _never()))
    await asyncio.sleep(0.01)
    sending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sending
    assert log.health()["gaps"] == 1 and store.rows == {}

    async def _refused() -> None:
        raise HTTPException(409, detail={"code": "session_stopping"})

    with pytest.raises(HTTPException) as refusal:
        await send_logged(log.message(entry()), _refused())
    assert refusal.value.detail == {"code": "session_stopping"}
    assert store.only.outcome.reason == "session_stopping"


@pytest.mark.parametrize(("left", "counted"), [(False, (1, 0)), (True, (0, 1))])
async def test_a_send_cancelled_while_its_answer_is_written_is_reported(left, counted) -> None:
    """The refusal and the outcome are writes too, and can be cancelled like the entry."""
    store = InMemoryMessageLog()
    log = make_log(store, write_timeout_seconds=5.0)
    logged = log.message(entry())

    async def _refused() -> None:
        if left:
            await logged.leaving()
        store.locked = True
        raise HTTPException(409)

    sending = asyncio.create_task(send_logged(logged, _refused()))
    await asyncio.sleep(0.05)
    sending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sending
    health = log.health()
    assert (health["gaps"], health["outcomes_missed"]) == counted


async def test_front_door_and_send_route_share_one_entry() -> None:
    store = InMemoryMessageLog()
    log = make_log(store)
    seen = entry(session_name=None)
    at_the_door = log.message(seen)
    with at_the_door.passed_on():
        known = replace(seen, session_name="ios")
        assert log.message(known) is at_the_door
        # Another message on the way is none of its business.
        assert log.message(entry()) is not at_the_door
        await at_the_door.leaving()
        await at_the_door.answered(200, said="delivered")
    await at_the_door.answered(500)
    at_the_door.cancelled()
    assert store.only.entry.session_name == "ios" and store.only.outcome.outcome == "delivered"
    assert log.health()["gaps"] == log.health()["outcomes_missed"] == 0
    assert log.message(seen) is not at_the_door


async def test_only_the_very_message_that_was_relayed_comes_back() -> None:
    store = InMemoryMessageLog()
    log = make_log(store)
    sent = entry(session_host="Guild")
    first, retry = log.message(sent), log.message(sent)
    await first.leaving()
    await retry.leaving()

    async def entries_after(incoming: MessageEntry) -> int:
        await log.relayed_message(incoming).answered(404)
        return len(store.rows)

    back = replace(sent, session_host=None, sender_proof="relay")
    assert await entries_after(back) == 2
    other = session_sender(session_id=str(uuid4()), name="other", host="Spark")
    assert await entries_after(replace(back, sender=other)) == 3
    await first.answered(200, said="delivered")
    assert await entries_after(back) == 3  # the retry is still on its way
    retry.cancelled()
    assert await entries_after(back) == 4


async def test_each_attempt_comes_back_once() -> None:
    store = InMemoryMessageLog()
    log = make_log(store)
    sent = entry(session_host="Guild")
    leaves = log.message(sent)
    await leaves.leaving()
    back = replace(sent, session_host=None, sender_proof="relay")
    for entries in (1, 2):
        again = log.relayed_message(back)
        await again.leaving()
        await again.answered(202, said="pending")
        assert len(store.rows) == entries
    await leaves.answered(202, said="pending")
    assert [row.entry.session_host for row in store.rows.values()] == [None, None]


def test_the_owners_own_senders_have_no_session() -> None:
    for sender in (user_sender(), voice_call_sender()):
        assert entry(sender=sender).sender_session_id is None
