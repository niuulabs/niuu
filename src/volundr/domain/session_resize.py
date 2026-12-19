"""Resizing a running session's CPU and memory without restarting it.

A session's agent and everything it runs live in one container. Kubernetes can change that
container's requests and limits in place (the pod's ``resize`` subresource), so the pod and
the session keep running. This module holds what the REST route, the MCP tool, the service
and the pod managers share: the request, the answer, and the errors.

Nothing here falls back. A runtime that has no pod to resize says so
(:class:`ResizeNotSupportedError`), and a resize that cannot be made, or that the node
cannot take, is a refusal (:class:`ResizeRefusedError`) that says why. The answer reports the
pod's real state, never what was asked for.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum

#: Key of a session's ``workload_config`` that keeps its CPU and memory (the launch's
#: ``resource_config``: ``{"cpu": "2", "memory": "8Gi"}``), so a later start has the size.
RESOURCE_CONFIG_KEY = "resource_config"

#: The container the agent runs in, in every session pod.
SESSION_CONTAINER = "skuld"


class ResizeState(StrEnum):
    """How far the pod has taken the new size."""

    #: The pod runs at the new size.
    APPLIED = "applied"
    #: Accepted; the kubelet had not finished when the wait ended. Poll the session again.
    IN_PROGRESS = "in_progress"
    #: The session is not running: nothing was resized, the next start uses the new size.
    STORED = "stored"


class ResizeNotSupportedError(Exception):
    """This runtime cannot resize a session in place (and the reason, by name)."""


class ResizeRefusedError(Exception):
    """The resize was not made, with why: the request, the cluster or the node refused it.

    ``state`` is the pod's own word when it has one: ``deferred`` (the node cannot fit it
    now) or ``infeasible`` (it never could). The pod is left at its previous size.
    """

    def __init__(self, message: str, *, state: str = "refused") -> None:
        super().__init__(message)
        self.state = state


@dataclass(frozen=True)
class ResizeRequest:
    """What to change. A value of ``None`` leaves that resource as it is."""

    memory: str | None = None
    cpu: str | None = None
    #: Allow a size below the current one. Memory still needs a measured working set below
    #: the new size, so it cannot be used to run the container out of memory.
    allow_decrease: bool = False
    #: Allow a resize whose container restart policy restarts the container.
    allow_restart: bool = False
    #: How long to wait for the kubelet to take the change. 0 answers at once.
    wait_seconds: float = 10.0


@dataclass(frozen=True)
class ResizeResult:
    state: ResizeState
    container: str
    #: What the container had, as the pod spec held it: ``{"memory": "4Gi", "cpu": "2"}``.
    previous: dict[str, str] = field(default_factory=dict)
    #: What was asked for, limits as Kubernetes quantities.
    requested: dict[str, str] = field(default_factory=dict)
    #: What the kubelet reports the container actually has now.
    allocated: dict[str, str] = field(default_factory=dict)
    #: Whether the container restarted while the change was made.
    restarted: bool = False
    message: str = ""

    def as_dict(self) -> dict[str, object]:
        return {
            "state": self.state.value,
            "container": self.container,
            "previous": dict(self.previous),
            "requested": dict(self.requested),
            "allocated": dict(self.allocated),
            "restarted": self.restarted,
            "message": self.message,
        }


_MEMORY_UNITS = {
    "": 1,
    "k": 10**3,
    "K": 10**3,
    "M": 10**6,
    "G": 10**9,
    "T": 10**12,
    "P": 10**15,
    "E": 10**18,
    "Ki": 1024,
    "Mi": 1024**2,
    "Gi": 1024**3,
    "Ti": 1024**4,
    "Pi": 1024**5,
    "Ei": 1024**6,
}
_QUANTITY = re.compile(r"^([0-9]+(?:\.[0-9]+)?)([A-Za-z]*)$")


def parse_memory(text: str) -> int:
    """Bytes in a memory quantity (``512Mi``, ``8Gi``, ``2G``, ``1073741824``).

    A bare number is bytes, as Kubernetes reads it: the unit is always written out."""
    found = _QUANTITY.match(str(text).strip())
    if found is None or found.group(2) not in _MEMORY_UNITS:
        raise ValueError(
            f"memory {text!r} is not a Kubernetes quantity: write it with its unit, "
            "e.g. 8Gi or 512Mi"
        )
    value = int(float(found.group(1)) * _MEMORY_UNITS[found.group(2)])
    if not found.group(2) and value < 1024**2:
        # Kubernetes reads a bare 8 as 8 bytes: almost surely not what was meant.
        raise ValueError(
            f"memory {text!r} has no unit, so it would be {value} bytes: write 8Gi or 512Mi"
        )
    return value


def parse_cpu(text: str) -> int:
    """Millicores in a CPU quantity (``2``, ``1.5``, ``500m``)."""
    raw = str(text).strip()
    try:
        if raw.endswith("m"):
            return int(float(raw[:-1]))
        return int(float(raw) * 1000)
    except ValueError:
        raise ValueError(
            f"cpu {text!r} is not a Kubernetes quantity: use cores (2, 1.5) or millicores (500m)"
        ) from None


def validate_request(request: ResizeRequest) -> None:
    """Raise :class:`ResizeRefusedError` for an empty or unreadable request."""
    if request.memory is None and request.cpu is None:
        raise ResizeRefusedError("Name a memory or cpu to change")
    try:
        if request.memory is not None and parse_memory(request.memory) <= 0:
            raise ValueError("memory must be more than zero")
        if request.cpu is not None and parse_cpu(request.cpu) <= 0:
            raise ValueError("cpu must be more than zero")
    except ValueError as exc:
        raise ResizeRefusedError(str(exc)) from exc
    if request.wait_seconds < 0:
        raise ResizeRefusedError("wait_seconds cannot be negative")
