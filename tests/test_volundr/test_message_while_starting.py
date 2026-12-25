"""A message to a session whose broker is not there yet, or on its way out.

The real REST route sends through the real session proxy to a broker double, over real
sockets: the proxy accepts a sender before it has a broker, which is where texts were lost
while the sender was told "pending" (22 Dec 2026).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import socket
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
import uvicorn
from fastapi import FastAPI, WebSocket

from niuu.domain.models import Principal
from niuu.session_proxy import SkuldPortRegistry, register_session_proxy_routes
from tests.conftest import (
    InMemorySessionRepository,
    MockPodManager,
    make_session_participant_service,
)
from tests.support.message_deliveries import InMemoryMessageDeliveries
from volundr.adapters.inbound import rest
from volundr.domain.models import GitSource, Session, SessionStatus
from volundr.domain.services import SessionService

WAIT_SECONDS = 2.0
OWNER = Principal(user_id="owner", email="o@example.com", tenant_id="default", roles=[])


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.asynccontextmanager
async def _serve(app: FastAPI, port: int) -> AsyncIterator[None]:
    # The time limit frees a server whose broker double still holds a message.
    config = uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="error", timeout_graceful_shutdown=1
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if task.done():
                    raise RuntimeError(f"the server on port {port} did not start")
                await asyncio.sleep(0.01)
        yield
    finally:
        server.should_exit = True
        await task


class Broker:
    """A session broker: it claims a message's id in Forge's store, then runs the text once."""

    def __init__(self, deliveries: InMemoryMessageDeliveries, session_id: UUID) -> None:
        self.deliveries, self.session_id = deliveries, session_id
        self.ran: list[str] = []
        self.read = asyncio.Event()
        self.may_claim = asyncio.Event()
        self.may_claim.set()
        self.claims = True
        self.sockets: list[WebSocket] = []
        self.dies_after_claim = False
        self.port = _free_port()
        self.app = FastAPI()
        self.app.websocket("/session")(self._session)

    async def _session(self, ws: WebSocket) -> None:
        await ws.accept()
        self.sockets.append(ws)
        with contextlib.suppress(Exception):
            while True:
                await self._message(ws, await ws.receive_json())

    async def _message(self, ws: WebSocket, frame: dict) -> None:
        self.read.set()
        await self.may_claim.wait()
        request_id = frame["request_id"]
        if not self.claims:
            await ws.send_json({"type": "user_confirmed", "request_id": request_id})
            self.ran.append(frame["content"])
            return
        token = uuid4()
        digest = hashlib.sha256(frame["content"].encode()).hexdigest()
        claim = await self.deliveries.claim(self.session_id, request_id, digest, token)
        if self.dies_after_claim:
            await ws.close(code=1012)
            return
        status = claim.status
        if claim.claimed:
            self.ran.append(frame["content"])
            await self.deliveries.settle(self.session_id, request_id, token, "delivered")
            status = "delivered"
        kind = {"failed": "user_delivery_failed", "pending": "user_delivery_pending"}
        await ws.send_json(
            {
                "type": kind.get(status, "user_delivered"),
                "status": status,
                "request_id": request_id,
                "error": claim.error,
            }
        )


class Forge:
    def __init__(self, *, deliveries=None, message_log=None) -> None:
        self.port = _free_port()
        self.sessions = InMemorySessionRepository()
        self.pods = MockPodManager()
        self.deliveries = deliveries or InMemoryMessageDeliveries()
        self.registry = SkuldPortRegistry(dev_identity=True)
        service = SessionService(self.sessions, self.pods)
        self.app = FastAPI()
        self.app.include_router(
            rest.create_router(
                service,
                session_participant_service=make_session_participant_service(service),
                message_deliveries=self.deliveries,
                brokers_claim_messages=True,
                message_broker_wait_seconds=WAIT_SECONDS,
                message_log=message_log,
            )
        )
        register_session_proxy_routes(self.app, self.registry)

    async def session(self, status: SessionStatus, **extra: object) -> tuple[Session, Broker]:
        session_id = uuid4()
        session = await self.sessions.create(
            Session(
                id=session_id,
                name="target",
                model="m",
                source=GitSource(repo="https://github.com/org/repo", branch="main"),
                status=status,
                chat_endpoint=f"ws://127.0.0.1:{self.port}/s/{session_id}/session",
                **extra,
            )
        )
        broker = Broker(self.deliveries, session_id)
        self.registry.register(str(session_id), broker.port)
        return session, broker

    async def set_status(self, session: Session, status: SessionStatus) -> None:
        stored = await self.sessions.get(session.id)
        await self.sessions.update(stored.model_copy(update={"status": status}))

    async def send(self, session: Session, text: str = "hello", request_id: str = "") -> tuple:
        """The answer as ``(status code, x-forge-error-code or status, request id)``."""
        request_id = request_id or f"r-{uuid4()}"
        async with httpx.AsyncClient(timeout=30) as client:
            answer = await client.post(
                f"http://127.0.0.1:{self.port}/api/v1/forge/sessions/{session.id}/messages",
                json={"content": text, "request_id": request_id, "sender": "user"},
            )
        code = answer.headers.get("x-forge-error-code") or answer.json().get("status")
        assert request_id in answer.text  # a caller that sent none can still ask for its record
        return answer.status_code, code, request_id


@pytest_asyncio.fixture
async def forge() -> AsyncIterator[Forge]:
    made = Forge()
    with (
        patch.object(rest, "extract_principal", new=AsyncMock(return_value=OWNER)),
        patch.object(rest, "SEND_MESSAGE_ACK_GRACE_SECONDS", 0.3),
    ):
        async with _serve(made.app, made.port):
            yield made


@pytest.mark.parametrize("status", [SessionStatus.STARTING, SessionStatus.RUNNING])
async def test_without_a_broker_no_message_is_pending(forge: Forge, status) -> None:
    """The replay of 22 December: ten texts to a broker that never comes up."""
    session, _ = await forge.session(status)
    answers = await asyncio.gather(*(forge.send(session) for _ in range(10)))
    assert [a[:2] for a in answers] == [(409, "session_starting")] * 10
    for *_, request_id in answers:
        assert (await forge.deliveries.get(session.id, request_id)).status == "failed"


async def test_a_last_try_that_stalls_does_not_make_a_starting_session_unreachable(forge: Forge):
    """The broker said "starting" until then; a slow machine only cut the last try short."""
    session, _ = await forge.session(SessionStatus.RUNNING)
    asked = 0

    allowed = forge.registry.resolve_room_role

    async def slower(*who: object) -> object:
        nonlocal asked
        asked += 1
        await asyncio.sleep(0 if asked == 1 else WAIT_SECONDS * 2)
        return await allowed(*who)

    with patch.object(forge.registry, "resolve_room_role", new=slower):
        assert (await forge.send(session))[:2] == (409, "session_starting")
    assert asked > 1


async def test_a_message_waits_for_the_broker_and_arrives_once(forge: Forge) -> None:
    session, broker = await forge.session(SessionStatus.STARTING)
    # The same request twice at once, as a client that lost the first answer sends it.
    sends = asyncio.gather(*(forge.send(session, request_id="same") for _ in range(2)))
    await asyncio.sleep(0.6)
    async with _serve(broker.app, broker.port):
        answers = await sends
    assert (200, "delivered", "same") in answers
    assert {a[0] for a in answers} <= {200, 202}
    assert broker.ran == ["hello"]


async def test_a_stopping_session_takes_no_message(forge: Forge) -> None:
    """Its broker still answers "delivered", and the text would end with it."""
    session, broker = await forge.session(SessionStatus.STOPPING)
    async with _serve(broker.app, broker.port):
        assert (await forge.send(session, request_id="r"))[:2] == (409, "session_stopping")
        assert broker.ran == []
        await forge.set_status(session, SessionStatus.RUNNING)
        assert (await forge.send(session, request_id="r"))[:2] == (200, "delivered")
        await forge.set_status(session, SessionStatus.STOPPING)
        # What was delivered before stays so, whatever the session does now.
        assert (await forge.send(session, request_id="r"))[:2] == (200, "delivered")
    assert broker.ran == ["hello"]


async def test_not_delivered_stays_true_when_the_broker_reads_late(forge: Forge) -> None:
    session, broker = await forge.session(SessionStatus.RUNNING)
    broker.may_claim.clear()
    async with _serve(broker.app, broker.port):
        assert (await forge.send(session, request_id="r"))[:2] == (409, "message_not_taken")
        assert broker.read.is_set()
        broker.may_claim.set()
        await asyncio.sleep(0.2)
        assert broker.ran == []
        assert (await forge.send(session, request_id="r"))[:2] == (200, "delivered")
    assert broker.ran == ["hello"]


async def test_a_broker_that_stops_before_it_took_the_message(forge: Forge) -> None:
    session, broker = await forge.session(SessionStatus.RUNNING)
    broker.may_claim.clear()
    async with _serve(broker.app, broker.port):
        sending = asyncio.create_task(forge.send(session))
        await broker.read.wait()
        await forge.set_status(session, SessionStatus.STOPPING)
        assert (await sending)[:2] == (409, "session_stopping")
        broker.may_claim.set()


async def test_pending_has_a_record(forge: Forge) -> None:
    """The broker claimed the message and died: it may have run, so nobody may send it again."""
    session, broker = await forge.session(SessionStatus.RUNNING)
    broker.dies_after_claim = True
    async with _serve(broker.app, broker.port):
        code, status, request_id = await forge.send(session)
    assert (code, status) == (202, "pending")
    assert (await forge.deliveries.get(session.id, request_id)).status == "pending"


async def test_a_broker_without_claims_confirms_in_its_own_way(forge: Forge) -> None:
    """A room or a broker without Forge's address records the turn and claims nothing."""
    session, broker = await forge.session(SessionStatus.RUNNING)
    broker.claims = False
    async with _serve(broker.app, broker.port):
        assert (await forge.send(session))[:2] == (202, "pending")
    assert broker.ran == ["hello"]


async def test_a_dead_session_is_refused_without_waiting(forge: Forge) -> None:
    session, _ = await forge.session(SessionStatus.RUNNING)
    forge.registry.set_reconcile_hook(AsyncMock(return_value=True))
    started = asyncio.get_running_loop().time()
    assert (await forge.send(session))[:2] == (409, "session_unreachable")
    assert asyncio.get_running_loop().time() - started < WAIT_SECONDS


async def test_a_request_id_keeps_its_first_text(forge: Forge) -> None:
    session, broker = await forge.session(SessionStatus.RUNNING)
    async with _serve(broker.app, broker.port):
        assert (await forge.send(session, "one", "r"))[0] == 200
    await forge.set_status(session, SessionStatus.STOPPING)
    assert (await forge.send(session, "two", "r"))[:2] == (409, "request_id_conflict")
    # A refused text keeps its id too: a late broker could still hold the first one.
    assert (await forge.send(session, "one", "s"))[:2] == (409, "session_stopping")
    assert (await forge.send(session, "two", "s"))[:2] == (409, "request_id_conflict")


async def test_an_earlier_attempts_failure_does_not_fail_this_one(forge: Forge) -> None:
    """Brokers broadcast outcomes by request id, so a late one reaches the next attempt."""
    session, broker = await forge.session(SessionStatus.RUNNING)
    stale = {"type": "user_delivery_failed", "status": "failed", "request_id": "r"}
    deliver = broker._message

    async def _claims_then_hears_the_old_failure(ws: WebSocket, frame: dict) -> None:
        token, digest = uuid4(), hashlib.sha256(frame["content"].encode()).hexdigest()
        assert (await forge.deliveries.claim(session.id, "r", digest, token)).claimed
        await ws.send_json(stale)
        broker.ran.append(frame["content"])

    broker._message = _claims_then_hears_the_old_failure
    async with _serve(broker.app, broker.port):
        assert (await forge.send(session, request_id="r"))[:2] == (202, "pending")
        # The old failure before this attempt's claim: the refusal wins, and nothing runs.
        broker.ran.clear()

        async def _hears_the_old_failure_first(ws: WebSocket, frame: dict) -> None:
            await ws.send_json({**stale, "request_id": frame["request_id"]})
            await asyncio.sleep(0.2)
            await deliver(ws, frame)

        broker._message = _hears_the_old_failure_first
        assert (await forge.send(session, request_id="q"))[0] == 502
        await asyncio.sleep(0.4)
        assert broker.ran == []


async def test_a_broker_that_keeps_no_record_is_never_said_not_to_have_it(forge: Forge) -> None:
    """A room claims nothing, so a refusal would not hold it back."""
    session, broker = await forge.session(SessionStatus.RUNNING, workload_type="ravn_flock")
    broker.claims = False
    broker.may_claim.clear()
    async with _serve(broker.app, broker.port):
        assert (await forge.send(session, request_id="r"))[:2] == (503, "message_unconfirmed")
        await forge.set_status(session, SessionStatus.STOPPING)
        assert (await forge.send(session, request_id="r"))[:2] == (409, "session_stopping")
        assert forge.deliveries.rows == {}  # a refusal would hold nobody back
        broker.may_claim.set()


async def test_a_confirmation_of_other_content_is_no_confirmation(forge: Forge) -> None:
    """Two texts at once under one id: the broker's word about the first reaches both."""
    session, broker = await forge.session(SessionStatus.RUNNING)

    async def _confirms_the_other(ws: WebSocket, _: dict) -> None:
        await forge.deliveries.claim(session.id, "r", "f" * 64, uuid4())
        await ws.send_json({"type": "user_confirmed", "request_id": "r"})

    broker._message = _confirms_the_other
    async with _serve(broker.app, broker.port):
        assert (await forge.send(session, request_id="r"))[:2] == (409, "request_id_conflict")


@pytest.mark.parametrize("stalls", ["connecting", "closing"])
async def test_the_whole_answer_has_a_time_limit(forge: Forge, stalls: str) -> None:
    session, _ = await forge.session(SessionStatus.STARTING)

    class _Stalls:
        def __init__(self, *_: object, **__: object) -> None: ...

        async def __aenter__(self) -> _Stalls:
            if stalls == "connecting":
                await asyncio.sleep(60)
            return self

        async def send(self, _: str) -> None: ...

        async def recv(self) -> str:
            raise ConnectionError("gone")

        async def __aexit__(self, *_: object) -> None:
            await asyncio.sleep(60)

    expected = {"connecting": "session_starting", "closing": "message_not_taken"}[stalls]
    started = asyncio.get_running_loop().time()
    with patch("websockets.asyncio.client.connect", _Stalls):
        assert (await forge.send(session))[:2] == (409, expected)
    # Far below the 60 s stall, and wide enough for a busy CI machine.
    assert asyncio.get_running_loop().time() - started < WAIT_SECONDS + 20
