"""What a workflow run's progress puts on Ting's event bus, for subscribers outside Ting.

The step engine records a run's progress in its ledger. Four of those changes are also told
to the run's owner, after the change has committed, as events on Ting's event bus: a member
took up a step, a step closed, a gate waits for a person, and a gate was answered. The
notification service turns them into notifications (``workflow.*`` event types) that an
owner's notification subscriptions receive, for example as a signed webhook.

Every event's ``data`` names the run and the step: ``owner_id``, ``run_id``, ``run_slug``,
``run_name``, ``node_id``, ``activation_id`` and ``attempt``. The step events add ``member``,
``session_id`` and ``step_kind``; a close adds ``ending``, ``verdict`` and
``produced_event``; a gate's answer adds ``decision``. An absent value is ``""``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ting.domain.workflow_steps import (
    GateDecision,
    StepKind,
    StepState,
    WaitingOnKind,
    WorkflowStep,
)

#: A member took up a step (its pickup of an offer).
NOTIFY_STEP_PICKED_UP = "workflow.step.picked_up"
#: A step closed: with a verdict, done, or failed.
NOTIFY_STEP_CLOSED = "workflow.step.closed"
#: A gate opened and waits for a person to answer it.
NOTIFY_GATE_WAITING = "workflow.gate.waiting"
#: A gate was answered: approved, or changes requested.
NOTIFY_GATE_RESOLVED = "workflow.gate.resolved"

#: The run's (campaign's) own lifecycle, as ``WorkflowCampaignProjector`` emits it.
NOTIFY_RUN_COMPLETED = "workflow.campaign.completed"
NOTIFY_RUN_FAILED = "workflow.campaign.failed"
NOTIFY_RUN_CANCELED = "workflow.campaign.canceled"

#: The step progress events the engine emits.
STEP_PROGRESS_EVENTS = frozenset(
    {NOTIFY_STEP_PICKED_UP, NOTIFY_STEP_CLOSED, NOTIFY_GATE_WAITING, NOTIFY_GATE_RESOLVED}
)
#: Every workflow progress event a notification subscription can receive.
WORKFLOW_PROGRESS_EVENTS = STEP_PROGRESS_EVENTS | {
    NOTIFY_RUN_COMPLETED,
    NOTIFY_RUN_FAILED,
    NOTIFY_RUN_CANCELED,
}

#: How a close ended, as ``ending`` names it.
ENDING_VERDICT = "verdict"
ENDING_DONE = "done"
ENDING_FAILED = "failed"

#: How a gate was answered, as ``decision`` names it.
DECISION_APPROVED = "approved"
DECISION_CHANGES_REQUESTED = "changes_requested"

_DECISIONS = {
    GateDecision.APPROVE.value: DECISION_APPROVED,
    GateDecision.REQUEST_CHANGES.value: DECISION_CHANGES_REQUESTED,
}


@dataclass(frozen=True)
class StepProgress:
    """One change to a run's steps that its owner is told about once it has committed."""

    event: str
    step: WorkflowStep
    #: The event's own fields, beyond the run and the step.
    fields: dict[str, str] = field(default_factory=dict)

    def data(self, *, owner_id: str, run_slug: str, run_name: str) -> dict[str, Any]:
        """The event's ``data``: the run, the step, and the event's own fields."""
        step = self.step
        data: dict[str, Any] = {
            "owner_id": owner_id,
            "run_id": str(step.run_id),
            "run_slug": run_slug,
            "run_name": run_name,
            "node_id": step.node_id,
            "activation_id": str(step.id),
            "attempt": step.attempt,
        }
        if self.event in (NOTIFY_STEP_PICKED_UP, NOTIFY_STEP_CLOSED):
            data["member"] = step.member or ""
            data["session_id"] = step.session_id or ""
            data["step_kind"] = step.kind.value
        data.update(self.fields)
        return data


def picked_up(step: WorkflowStep) -> StepProgress:
    """A member's pickup, recorded as ``step``."""
    return StepProgress(NOTIFY_STEP_PICKED_UP, step)


def closed(step: WorkflowStep, *, produced_event: str | None) -> StepProgress | None:
    """A step that closed as ``step``; None when the close only parked it (a waiting ending).

    ``produced_event`` is the event the close's verdict produced, if any. A step that ended
    ``failed`` (a failed ending, or a verdict whose event no edge carries) is a failed close.
    """
    if step.state is StepState.WAITING:
        return None
    if step.kind is StepKind.GATE:
        return StepProgress(
            NOTIFY_GATE_RESOLVED,
            step,
            {"decision": _DECISIONS.get(step.verdict or "", step.verdict or "")},
        )
    verdict = step.verdict or ""
    if step.state is StepState.FAILED:
        ending = ENDING_FAILED
    elif verdict:
        ending = ENDING_VERDICT
    else:
        ending = ENDING_DONE
    return StepProgress(
        NOTIFY_STEP_CLOSED,
        step,
        {"ending": ending, "verdict": verdict, "produced_event": produced_event or ""},
    )


def gate_opened(step: WorkflowStep) -> StepProgress | None:
    """A gate that opened as ``step``; None unless it waits for a person.

    An ``automated_approval`` gate waits for an agent, so nobody is waited on.
    """
    if step.waiting_on is None or step.waiting_on.kind is not WaitingOnKind.PERSON:
        return None
    return StepProgress(NOTIFY_GATE_WAITING, step)
