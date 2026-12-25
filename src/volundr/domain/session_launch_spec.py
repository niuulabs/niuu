"""The launch spec a session was launched with, kept on its workload config.

A start that names no spec is a restart, or a launch that wants the default. Every
launch that names one records it (``LAUNCH_SPEC_KEY``), so a restart applies the same
spec instead of the default. A later start that names another spec replaces the record.

A hosted member's launch arguments are kept as ``HostedLaunch`` instead.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

#: Where the name lives in ``Session.workload_config``.
LAUNCH_SPEC_KEY = "_launch_spec"


def launch_spec_of(workload_config: Mapping[str, Any] | None) -> str | None:
    """The session's stored spec name (``None`` for one launched without naming any)."""
    if not workload_config:
        return None
    return str(workload_config.get(LAUNCH_SPEC_KEY) or "") or None


def with_launch_spec(workload_config: Mapping[str, Any], name: str | None) -> dict[str, Any]:
    """``workload_config`` recording ``name`` (and nothing at all for none)."""
    config = without_launch_spec(workload_config)
    if name:
        config[LAUNCH_SPEC_KEY] = name
    return config


def without_launch_spec(workload_config: Mapping[str, Any]) -> dict[str, Any]:
    """The workload config without the record (what contributors and callers see)."""
    return {key: value for key, value in workload_config.items() if key != LAUNCH_SPEC_KEY}
