"""A launch's CPU and memory on a machine that runs sessions in slots.

A Kubernetes pod takes the size a launch asks for. A slot on a machine does not: it has
the limit its Forge configures. So a launch asking for more than a slot can give is
refused, by name, and never started with less than it asked for. Raising one slot would
need the machine's memory to be shared out per session, which Forge does not track.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from volundr.domain.execution_catalog import HostPlacementError
from volundr.domain.session_resize import parse_cpu, parse_memory

_MIB = 1024**2
_GIB = 1024**3


@dataclass(frozen=True)
class SessionSize:
    """What a launch asks for; ``None`` leaves that resource to the slot."""

    cpu_millis: int | None = None
    memory_bytes: int | None = None

    def __bool__(self) -> bool:
        return self.cpu_millis is not None or self.memory_bytes is not None

    def __str__(self) -> str:
        parts = []
        if self.cpu_millis is not None:
            parts.append(f"{self.cpu_millis / 1000:g} CPU")
        if self.memory_bytes is not None:
            parts.append(f"{self.memory_bytes / _GIB:g} GiB of memory")
        return " and ".join(parts)

    @classmethod
    def requested(cls, resources: Mapping[str, Any]) -> SessionSize:
        """From a launch's ``resource_config``; raises HostPlacementError if unreadable.

        A bare memory number is GiB, as the launch's translation reads it.
        """
        cpu, memory = resources.get("cpu"), resources.get("memory")
        try:
            memory_bytes = None
            if memory:
                text = str(memory)
                try:
                    float(text)
                    text = f"{text}Gi"
                except ValueError:
                    pass
                memory_bytes = parse_memory(text)
            return cls(parse_cpu(str(cpu)) if cpu else None, memory_bytes)
        except ValueError as exc:
            raise HostPlacementError(str(exc)) from exc


@dataclass(frozen=True)
class SlotSize:
    """What one session gets on one machine."""

    machine: str
    tags: tuple[str, ...] = ()
    #: The slot's own limits; ``None``: it has none.
    cpu: float | None = None
    memory_mib: int | None = None
    #: The machine's totals; ``None`` when the Forge does not know them.
    machine_cpus: float | None = None
    machine_memory_mib: int | None = None

    @property
    def most_cpu(self) -> float | None:
        return min((v for v in (self.cpu, self.machine_cpus) if v is not None), default=None)

    @property
    def most_memory_mib(self) -> int | None:
        return min(
            (v for v in (self.memory_mib, self.machine_memory_mib) if v is not None),
            default=None,
        )

    def takes(self, size: SessionSize) -> bool:
        cpu, memory = self.most_cpu, self.most_memory_mib
        if size.cpu_millis is not None and cpu is not None and size.cpu_millis > cpu * 1000:
            return False
        return not (
            size.memory_bytes is not None
            and memory is not None
            and size.memory_bytes > memory * _MIB
        )

    def describe(self) -> str:
        parts = []
        if self.most_cpu is not None:
            parts.append(f"{self.most_cpu:g} CPU")
        if self.most_memory_mib is not None:
            parts.append(f"{self.most_memory_mib / 1024:g} GiB of memory")
        return " and ".join(parts)

    def limits(self) -> dict[str, float | int | str]:
        """The slot's limits as ``GET /machines`` reports them."""
        cpu = self.cpu
        if cpu is not None and float(cpu).is_integer():
            cpu = int(cpu)
        return {
            "cpu": "no limit" if cpu is None else cpu,
            "memory_mib": "no limit" if self.memory_mib is None else self.memory_mib,
        }


def require_size(size: SessionSize, slots: Sequence[SlotSize]) -> None:
    """Refuse a size that any machine the launch may land on cannot give.

    Raises:
        HostPlacementError: naming what each machine gives, and which could give more.
    """
    short = [slot for slot in slots if not slot.takes(size)]
    if not short:
        return
    lines = [f"A session cannot be given {size} here."]
    lines.extend(f"{slot.machine} gives a session at most {slot.describe()}." for slot in short)
    able = sorted(slot.machine for slot in slots if slot.takes(size))
    if able:
        lines.append(f"{', '.join(able)} can: name a tag that only such a machine carries.")
    else:
        lines.append("Ask for no more than that, or have the operator raise the slot limit.")
    raise HostPlacementError(" ".join(lines))
