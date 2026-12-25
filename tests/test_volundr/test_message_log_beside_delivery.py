"""The send route with the message log on: every line of "when something stops" (P-35)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio

from tests.support.message_log import InMemoryMessageLog, make_log
from tests.test_volundr.test_message_while_starting import OWNER, Forge, _serve
from volundr.adapters.inbound import rest
from volundr.domain.models import SessionStatus

TEXT = "the words of the message"


DELIVERED = (200, "delivered")


def what_became(answer: httpx.Response) -> tuple[int, str]:
    """The status and Forge's own code, so that a failing test names the reason."""
    code = answer.headers.get("x-forge-error-code")
    return answer.status_code, code or answer.json().get("status") or answer.text


class World:
    def __init__(self) -> None:
        self.store = InMemoryMessageLog()
        self.log = make_log(self.store)
        self.forge = Forge(message_log=self.log)

    async def post(self, session_id, path: str = "", **body) -> httpx.Response:
        async with httpx.AsyncClient(timeout=30) as client:
            return await client.post(
                f"http://127.0.0.1:{self.forge.port}/api/v1/forge/sessions/{session_id}"
                f"/messages{path}",
                json={"content": TEXT, **body},
            )

    async def by_program(self, session_id, **more) -> httpx.Response:
        sender = {"kind": "agent", "sub_kind": "automation", "name": "a script"}
        return await self.post(session_id, sender=sender, **more)


@pytest_asyncio.fixture
async def world():
    made = World()
    with (
        patch.object(rest, "extract_principal", new=AsyncMock(return_value=OWNER)),
        patch.object(rest, "SEND_MESSAGE_ACK_GRACE_SECONDS", 0.3),
    ):
        async with _serve(made.forge.app, made.forge.port):
            yield made


async def test_a_message_has_one_entry_with_its_text_and_outcome(world: World) -> None:
    session, broker = await world.forge.session(SessionStatus.RUNNING, owner_id="owner")
    async with _serve(broker.app, broker.port):
        answer = await world.by_program(session.id)
    assert what_became(answer) == DELIVERED
    row = world.store.only
    assert row.entry.request_id == answer.json()["request_id"]
    assert (row.entry.session_name, row.entry.session_owner) == ("target", "owner")
    assert (row.entry.sender_proof, row.text) == ("named", TEXT)
    assert (row.outcome.outcome, row.outcome.answer_status) == ("delivered", 200)


@pytest.mark.parametrize(
    ("body", "proof"),
    [
        ({"sender": "user"}, "named"),
        ({"sender": "voice_call"}, "named"),
        # Nobody named: this can be the owner.
        ({"request_id": "r"}, "inferred"),
        ({"request_id": "forge-ios-1"}, "inferred"),
    ],
)
async def test_the_owners_words_are_not_kept(world: World, body, proof) -> None:
    session, broker = await world.forge.session(SessionStatus.RUNNING)
    async with _serve(broker.app, broker.port):
        assert what_became(await world.post(session.id, **body)) == DELIVERED
    assert (world.store.only.text, world.store.only.entry.sender_proof) == (None, proof)


async def test_the_entry_stands_before_the_message_is_sent(world: World) -> None:
    session, broker = await world.forge.session(SessionStatus.RUNNING)
    broker.may_claim.clear()
    async with _serve(broker.app, broker.port):
        sending = asyncio.create_task(world.by_program(session.id))
        await broker.read.wait()
        assert world.store.only.outcome.outcome == "unknown"
        broker.may_claim.set()
        await sending


@pytest.mark.parametrize("how", ["locked", "broken"])
async def test_without_an_entry_the_message_arrives_and_the_gap_is_reported(
    world: World, how
) -> None:
    if how == "locked":
        world.store.locked = True
    else:
        world.store.fault = RuntimeError("no such table")
    session, broker = await world.forge.session(SessionStatus.RUNNING)
    with patch.object(rest, "SEND_MESSAGE_ACK_GRACE_SECONDS", 3.0):  # as it is in use
        async with _serve(broker.app, broker.port):
            answers = await asyncio.gather(*(world.by_program(session.id) for _ in range(30)))
    assert [what_became(a) for a in answers] == [DELIVERED] * 30
    assert len(broker.ran) == 30
    health = world.log.health()
    assert (health["gaps"], health["outcomes_missed"]) == (30, 0)
    assert world.store.rows == {}


async def test_an_outcome_that_is_lost_does_not_change_the_answer(world: World) -> None:
    session, broker = await world.forge.session(SessionStatus.RUNNING)
    broker.may_claim.clear()
    async with _serve(broker.app, broker.port):
        sending = asyncio.create_task(world.by_program(session.id))
        await broker.read.wait()
        world.store.locked = True
        broker.may_claim.set()
        assert (await sending).json()["status"] == "delivered"
    assert world.store.only.outcome.outcome == "unknown"
    assert world.log.health()["outcomes_missed"] == 1


async def test_refusals_have_an_entry_and_the_reason(world: World) -> None:
    answer = await world.by_program(uuid4())
    assert answer.status_code == 404
    row = world.store.only
    assert (row.outcome.outcome, row.outcome.reason) == ("refused", "session_not_found")
    assert row.text is None

    world.store.rows.clear()
    session, _ = await world.forge.session(SessionStatus.RUNNING, owner_id="somebody else")
    assert (await world.by_program(session.id)).status_code == 403
    row = world.store.only
    assert (row.outcome.reason, row.text, row.entry.session_name) == ("not_allowed", None, None)

    world.store.rows.clear()
    session, _ = await world.forge.session(SessionStatus.STOPPING)
    assert (await world.by_program(session.id)).status_code == 409
    row = world.store.only
    assert (row.outcome.reason, row.text) == ("session_stopping", TEXT)


@pytest.mark.parametrize(("owner", "kept"), [("owner", TEXT), ("somebody else", None)])
async def test_a_stopped_session_keeps_only_what_its_owner_may_send(
    world: World, owner, kept
) -> None:
    session, _ = await world.forge.session(SessionStatus.STOPPED, owner_id=owner)
    stored = await world.forge.sessions.get(session.id)
    await world.forge.sessions.update(stored.model_copy(update={"chat_endpoint": None}))
    answer = await world.by_program(session.id)
    assert (answer.status_code, "no active endpoint" in answer.text) == (404, True)
    row = world.store.only
    assert (row.outcome.outcome, row.text) == ("refused", kept)
    assert (row.outcome.reason == "no_active_endpoint") is (kept is not None)


async def test_the_broker_has_its_full_wait_after_a_slow_entry(world: World) -> None:
    """2 s from when the entry is done, here after 1.5 s; the broker is up after 2.9 s."""
    world.log._write_timeout = 1.5
    world.store.locked = True
    session, broker = await world.forge.session(SessionStatus.STARTING)
    sending = asyncio.create_task(world.by_program(session.id))
    await asyncio.sleep(2.9)
    async with _serve(broker.app, broker.port):
        assert what_became(await sending) == DELIVERED


async def test_a_session_that_stops_during_the_entry_gets_no_message(world: World) -> None:
    """Its broker would still say "delivered", and take the text down with it."""
    session, broker = await world.forge.session(SessionStatus.RUNNING)
    add = world.store.add

    async def _add_while_it_stops(*args) -> None:
        await world.forge.set_status(session, SessionStatus.STOPPING)
        await add(*args)

    with patch.object(world.store, "add", _add_while_it_stops):
        async with _serve(broker.app, broker.port):
            assert what_became(await world.by_program(session.id)) == (409, "session_stopping")
    row = world.store.only
    assert (row.outcome.outcome, row.outcome.reason) == ("refused", "session_stopping")
    assert broker.ran == []


async def test_pending_stays_pending(world: World) -> None:
    session, broker = await world.forge.session(SessionStatus.RUNNING)
    broker.dies_after_claim = True
    async with _serve(broker.app, broker.port):
        assert (await world.by_program(session.id)).status_code == 202
    assert world.store.only.outcome.outcome == "pending"


async def test_no_sign_of_a_message_is_unknown(world: World) -> None:
    session, broker = await world.forge.session(SessionStatus.RUNNING, workload_type="ravn_flock")
    broker.claims = False
    broker.may_claim.clear()
    async with _serve(broker.app, broker.port):
        assert (await world.by_program(session.id)).status_code == 503
        broker.may_claim.set()
    row = world.store.only
    assert (row.outcome.outcome, row.outcome.reason) == ("unknown", "message_unconfirmed")


async def test_a_repeat_is_a_second_entry_and_runs_once(world: World) -> None:
    session, broker = await world.forge.session(SessionStatus.RUNNING)
    async with _serve(broker.app, broker.port):
        for _ in range(2):
            answer = await world.by_program(session.id, request_id="same")
            assert what_became(answer) == DELIVERED
    assert [r.outcome.outcome for r in world.store.rows.values()] == ["delivered"] * 2
    assert broker.ran == [broker.ran[0]]


async def test_an_error_before_sending_is_an_entry_and_after_it_unknown(world: World) -> None:
    session, broker = await world.forge.session(SessionStatus.RUNNING)
    with patch.object(world.forge.sessions, "get", side_effect=ConnectionError("database gone")):
        assert (await world.by_program(session.id)).status_code == 500
    row = world.store.only
    assert (row.outcome.outcome, row.outcome.reason) == ("refused", "internal_error")

    world.store.rows.clear()
    with patch.object(world.forge.deliveries, "reopen", side_effect=ConnectionError("gone")):
        assert (await world.by_program(session.id)).status_code == 500
    assert world.store.only.outcome.outcome == "unknown"
    assert broker.ran == []


async def test_a_relay_that_may_not_write_here_leaves_no_text(world: World) -> None:
    sender = {"session_id": str(uuid4()), "session_name": "voice", "instance_name": "Spark"}
    session, _ = await world.forge.session(SessionStatus.RUNNING)
    itself = {**sender, "session_id": str(session.id)}
    for target, source, status, reason in (
        (session.id, itself, 403, "not_allowed"),
        (uuid4(), sender, 404, "session_not_found"),
    ):
        world.store.rows.clear()
        answer = await world.post(target, "/relayed", sender=source, request_id="r1")
        assert answer.status_code == status
        row = world.store.only
        assert (row.entry.sender_proof, row.outcome.reason, row.text) == ("relay", reason, None)
        assert row.entry.sender["host"] == "Spark"


@pytest.mark.parametrize("proof", ["relay", "credential"])
async def test_a_first_lookup_that_breaks_has_an_entry_or_a_gap(world: World, proof) -> None:
    """Without a front door the send route is the first to see a message."""
    sender = str(uuid4())
    bound = replace(OWNER, token_use=rest.FORGE_SESSION_TOKEN_USE, bound_session_id=sender)
    path, body, caller = "", {}, bound
    if proof == "relay":
        attested = {"session_id": sender, "session_name": "voice", "instance_name": "Spark"}
        path, body, caller = "/relayed", {"sender": attested}, OWNER
    gone = patch.object(world.forge.sessions, "get", side_effect=ConnectionError("gone"))
    with gone, patch.object(rest, "extract_principal", new=AsyncMock(return_value=caller)):
        assert (await world.post(uuid4(), path, **body)).status_code == 500
        row = world.store.only
        assert (row.entry.sender_proof, str(row.entry.sender_session_id)) == (proof, sender)
        assert (row.outcome.reason, row.text) == ("internal_error", None)
        world.store.fault = ConnectionError("gone")
        assert (await world.post(uuid4(), path, **body)).status_code == 500
    assert world.log.health()["gaps"] == 1


async def test_a_malformed_message_has_no_entry(world: World) -> None:
    session, _ = await world.forge.session(SessionStatus.RUNNING)
    for body in ({"content": " "}, {"request_id": "a b"}, {"sender": "session"}):
        assert (await world.post(session.id, **body)).status_code == 400
    assert world.store.rows == {}
