"""The step engine tells a run's owner its progress on the event bus, after each commit."""

from __future__ import annotations

import copy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest

from tests.test_ting.step_support import (
    STEP_DEADLINE_SECONDS,
    FixedDefinitions,
    Run,
    bundled,
    make_run,
)
from ting.adapters.memory_event_bus import InMemoryEventBus
from ting.domain.services.workflow_step_engine import WorkflowStepEngine
from ting.domain.step_engine import EngineSettings
from ting.domain.workflow_progress import (
    NOTIFY_GATE_RESOLVED,
    NOTIFY_GATE_WAITING,
    NOTIFY_STEP_CLOSED,
    NOTIFY_STEP_PICKED_UP,
    closed,
    gate_opened,
    picked_up,
)
from ting.domain.workflow_steps import (
    ActorKind,
    Ending,
    GateActor,
    GateDecision,
    StepFencingError,
    StepKind,
    StepState,
    WaitingOn,
    WaitingOnKind,
    WorkflowStep,
)
from ting.ports.event_bus import TingEvent

OWNER = "owner-1"
RUN_SLUG = "ticket-work-7"
RUN_NAME = "Ticket work 7"
WORKER = "ticket-worker"
GATE = "result-review-gate"


class RecordingBus(InMemoryEventBus):
    """An event bus that records each event and whether the run's ledger was locked then."""

    def __init__(self) -> None:
        super().__init__(log_size=1000)
        self.run: Run | None = None
        self.emitted: list[TingEvent] = []
        self.inside_transaction: list[bool] = []

    async def emit(self, event: TingEvent) -> None:
        assert self.run is not None
        lock = self.run.repository._locks.get(self.run.run_id)
        self.inside_transaction.append(lock is not None and lock.locked())
        self.emitted.append(event)
        await super().emit(event)

    def of(self, name: str) -> list[dict[str, Any]]:
        return [event.data for event in self.emitted if event.event == name]


def told_run(bus: RecordingBus, graph: dict[str, Any] | None = None) -> Run:
    """A Ticket Work Flow run whose engine tells ``bus``, owned by ``OWNER``."""
    run = make_run(bundled("Ticket Work Flow"), graph=graph)
    run.definition = replace(run.definition, owner_id=OWNER, run_slug=RUN_SLUG, run_name=RUN_NAME)
    ticks = [datetime(2026, 11, 8, 9, 0, tzinfo=UTC)]

    def clock() -> datetime:
        ticks[0] = ticks[0] + timedelta(seconds=1)
        return ticks[0]

    run.engine = WorkflowStepEngine(
        repository=run.repository,
        sessions=run.sessions,
        offers=run.signer,
        definitions=FixedDefinitions(run.definition),
        settings=EngineSettings(step_deadline_seconds=STEP_DEADLINE_SECONDS),
        clock=clock,
        event_bus=bus,
    )
    bus.run = run
    return run


@pytest.fixture
def bus() -> RecordingBus:
    return RecordingBus()


@pytest.fixture
def run(bus: RecordingBus) -> Run:
    return told_run(bus)


def person() -> GateActor:
    return GateActor(ActorKind.PERSON, "alice")


def identity(run: Run, step: WorkflowStep) -> dict[str, Any]:
    return {
        "owner_id": OWNER,
        "run_id": str(run.run_id),
        "run_slug": RUN_SLUG,
        "run_name": RUN_NAME,
        "node_id": step.node_id,
        "activation_id": str(step.id),
        "attempt": step.attempt,
    }


async def test_a_pickup_is_told_with_the_member_and_its_session(
    run: Run, bus: RecordingBus
) -> None:
    await run.launch()

    worker = run.current("ticket-work")
    (told,) = bus.of(NOTIFY_STEP_PICKED_UP)
    assert told == identity(run, worker) | {
        "member": WORKER,
        "session_id": "session-ticket-worker",
        "step_kind": "stage_member",
    }
    event = next(e for e in bus.emitted if e.event == NOTIFY_STEP_PICKED_UP)
    assert event.owner_id == OWNER


async def test_a_close_with_a_verdict_is_told_then_the_gate_that_waits(
    run: Run, bus: RecordingBus
) -> None:
    await run.launch()
    worker = run.current("ticket-work")

    await run.close(worker, "done", {"summary": "implemented"})

    (told,) = bus.of(NOTIFY_STEP_CLOSED)
    assert told == identity(run, worker) | {
        "member": WORKER,
        "session_id": "session-ticket-worker",
        "step_kind": "stage_member",
        "ending": "verdict",
        "verdict": "done",
        "produced_event": "ticket.work.ready_for_gate",
    }
    gate = run.current(GATE)
    (waiting,) = bus.of(NOTIFY_GATE_WAITING)
    assert waiting == identity(run, gate)
    names = [event.event for event in bus.emitted]
    assert names.index(NOTIFY_STEP_CLOSED) < names.index(NOTIFY_GATE_WAITING)


async def test_every_event_is_emitted_after_its_transaction_committed(
    run: Run, bus: RecordingBus
) -> None:
    await run.launch()
    await run.close(run.current("ticket-work"), "done")
    await run.engine.resolve_gate(run.run_id, GATE, GateDecision.APPROVE, person(), "")

    assert len(bus.emitted) == 4
    assert bus.inside_transaction == [False] * 4


async def test_a_failed_close_is_told_as_failed_without_a_verdict(
    run: Run, bus: RecordingBus
) -> None:
    await run.launch()
    worker = run.current("ticket-work")

    await run.fail(worker, "the build is broken")

    (told,) = bus.of(NOTIFY_STEP_CLOSED)
    assert (told["ending"], told["verdict"], told["produced_event"]) == ("failed", "", "")
    assert told["activation_id"] == str(worker.id)


async def test_approving_a_gate_is_told_as_approved(run: Run, bus: RecordingBus) -> None:
    await run.launch()
    await run.close(run.current("ticket-work"), "done")
    gate = run.current(GATE)

    await run.engine.resolve_gate(run.run_id, GATE, GateDecision.APPROVE, person(), "fine")

    (resolved,) = bus.of(NOTIFY_GATE_RESOLVED)
    assert resolved == identity(run, gate) | {"decision": "approved"}


async def test_requesting_changes_is_told_and_the_rework_is_told_again(
    run: Run, bus: RecordingBus
) -> None:
    await run.launch()
    await run.close(run.current("ticket-work"), "done")

    await run.engine.resolve_gate(
        run.run_id, GATE, GateDecision.REQUEST_CHANGES, person(), "cover the empty case"
    )
    await run.pump()

    (resolved,) = bus.of(NOTIFY_GATE_RESOLVED)
    assert resolved["decision"] == "changes_requested"
    pickups = bus.of(NOTIFY_STEP_PICKED_UP)
    assert [p["attempt"] for p in pickups] == [1, 2]

    await run.close(run.current("ticket-work"), "done")
    assert [w["attempt"] for w in bus.of(NOTIFY_GATE_WAITING)] == [1, 2]


async def test_a_repeated_close_or_pickup_tells_nothing_more(run: Run, bus: RecordingBus) -> None:
    await run.launch()
    worker = run.current("ticket-work")
    await run.close(worker, "done")
    before = len(bus.emitted)

    await run.engine.record_close(
        worker.id, worker.session_id, worker.attempt, Ending.with_verdict("done")
    )
    offer = run.offers[0]
    await run.pickup(offer, WORKER)

    assert len(bus.emitted) == before


async def test_a_rejected_close_tells_nothing(run: Run, bus: RecordingBus) -> None:
    await run.launch()
    worker = run.current("ticket-work")
    before = len(bus.emitted)

    with pytest.raises(StepFencingError):
        await run.engine.record_close(
            worker.id, "another-session", worker.attempt, Ending.with_verdict("done")
        )

    assert len(bus.emitted) == before


async def test_an_automated_gate_waits_for_nobody_and_its_answer_is_told(
    bus: RecordingBus,
) -> None:
    graph = copy.deepcopy(dict(bundled("Ticket Work Flow").graph))
    next(n for n in graph["nodes"] if n["id"] == GATE)["mode"] = "automated_approval"
    run = told_run(bus, graph)
    await run.launch()
    await run.close(run.current("ticket-work"), "done")

    assert bus.of(NOTIFY_GATE_WAITING) == []
    await run.engine.resolve_gate(
        run.run_id, GATE, GateDecision.APPROVE, GateActor(ActorKind.AGENT, "reviewer")
    )
    assert [r["decision"] for r in bus.of(NOTIFY_GATE_RESOLVED)] == ["approved"]


async def test_an_engine_without_a_bus_tells_nobody() -> None:
    run = make_run(bundled("Ticket Work Flow"))
    await run.launch()
    await run.close(run.current("ticket-work"), "done")

    assert run.current(GATE).state is StepState.WAITING


# --- the events' fields, step by step ------------------------------------------------


def _step(**changes: Any) -> WorkflowStep:
    base = WorkflowStep(
        id=uuid4(),
        run_id=uuid4(),
        node_id="build",
        member="builder",
        kind=StepKind.STAGE_MEMBER,
        attempt=3,
        generation=0,
        state=StepState.DONE,
        created_at=datetime(2026, 11, 8, tzinfo=UTC),
        session_id="session-builder",
    )
    return replace(base, **changes)


def test_a_done_ending_has_no_verdict_and_no_produced_event() -> None:
    progress = closed(_step(), produced_event=None)

    assert progress is not None
    data = progress.data(owner_id=OWNER, run_slug="", run_name="")
    assert (data["ending"], data["verdict"], data["produced_event"]) == ("done", "", "")
    assert (data["run_slug"], data["run_name"], data["attempt"]) == ("", "", 3)


def test_a_close_that_only_parks_the_step_is_not_told() -> None:
    parked = _step(
        state=StepState.WAITING,
        waiting_on=WaitingOn(WaitingOnKind.EVENT, "wait:x", datetime(2026, 11, 8, tzinfo=UTC)),
    )

    assert closed(parked, produced_event=None) is None


def test_an_offer_that_failed_is_told_with_no_member() -> None:
    progress = closed(
        _step(kind=StepKind.OFFER, member=None, session_id=None, state=StepState.FAILED),
        produced_event=None,
    )

    assert progress is not None
    data = progress.data(owner_id=OWNER, run_slug=RUN_SLUG, run_name=RUN_NAME)
    assert (data["member"], data["session_id"], data["step_kind"], data["ending"]) == (
        "",
        "",
        "offer",
        "failed",
    )


def test_a_gate_is_told_waiting_only_when_a_person_is_waited_on() -> None:
    since = datetime(2026, 11, 8, tzinfo=UTC)
    person_gate = _step(
        kind=StepKind.GATE,
        member=None,
        session_id=None,
        state=StepState.WAITING,
        waiting_on=WaitingOn(WaitingOnKind.PERSON, "gate", since),
    )
    agent_gate = replace(person_gate, waiting_on=WaitingOn(WaitingOnKind.AGENT, "gate", since))

    assert gate_opened(person_gate) is not None
    assert gate_opened(agent_gate) is None
    data = picked_up(_step(state=StepState.ACTIVE)).data(owner_id=OWNER, run_slug="", run_name="")
    assert data["member"] == "builder"
