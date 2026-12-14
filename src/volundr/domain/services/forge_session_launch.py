"""Forge MCP grants and the launch binding, persisted on the session row.

A session's grants and its current launch live in ``sessions.workload_config``
under ``forge_mcp``. That column already survives restarts (the start path reuses
it), so no migration is needed::

    {"forge_mcp": {"grants": ["message"], "launch_id": "<32 hex>",
                   "launch_grants": ["message", "notify-default"]}}

* ``grants`` accumulate from the session-create request and the launch spec in
  use (``workload_config.forge_mcp.grants`` of the spec). A restart keeps them.
* An operator can replace ``grants`` on an existing session
  (``PUT /sessions/{id}/forge-mcp``); a session credential never can. The change
  takes effect at the next start, which mints a new credential.
* ``launch_grants`` is the snapshot of the grants the current launch was issued
  (row, node default and role grants together). A credential issued again for
  the same launch (a VM broker fetching its own) carries exactly these, so an
  operator's change still applies only at the next start.
* ``launch_credential`` records whether Forge issues the current launch a
  credential at all (session tokens on, a delivering pod manager, an owner). A
  VM runtime recovering an interrupted start replays that decision instead of
  guessing it, so recovery never fetches for a launch that gets none.
* ``launch_id`` is replaced on every start. The session credential carries it,
  and Forge rejects a credential whose launch is no longer the session's current
  one, which revokes the previous launch's token on restart.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from niuu.forge_mcp.credentials import normalize_grants
from niuu.forge_mcp.models import ForgeMcpGrant
from volundr.domain.models import LaunchSpec, SessionStatus

FORGE_MCP_KEY = "forge_mcp"
GRANTS_KEY = "grants"
LAUNCH_ID_KEY = "launch_id"
LAUNCH_GRANTS_KEY = "launch_grants"
LAUNCH_CREDENTIAL_KEY = "launch_credential"

#: A session in one of these states holds no valid credential: Forge rejects its
#: tokens and issues it none.
REVOKED_STATUSES = frozenset({SessionStatus.STOPPED, SessionStatus.ARCHIVED})


class ForgeMcpGrantEscalationError(Exception):
    """A session credential tried to give another session grants it does not hold."""

    def __init__(self, session_id: UUID | None, grants: Iterable[ForgeMcpGrant]) -> None:
        self.session_id = session_id
        self.grants = tuple(sorted(grant.value for grant in grants))
        target = f" (session {session_id})" if session_id is not None else ""
        super().__init__(
            "A Forge session credential cannot grant what it does not hold: "
            f"{', '.join(self.grants)}{target}"
        )


class ForgeMcpGrantChangeRefusedError(Exception):
    """A scoped credential tried to change a session's Forge MCP grants.

    Only an operator (a person or their PAT) sets grants after creation. A session
    credential could otherwise widen its own grants or a peer's.
    """

    def __init__(self, session_id: UUID, token_use: str) -> None:
        self.session_id = session_id
        self.token_use = token_use
        super().__init__(
            f"A {token_use} credential cannot change Forge MCP grants (session "
            f"{session_id}); an operator sets them with PUT /sessions/{{id}}/forge-mcp"
        )


class ForgeSessionCredentialRefusedError(Exception):
    """A scoped credential asked Forge to issue a session credential.

    A session's broker fetches its credential with the operator credential the
    node holds (``POST /sessions/{id}/forge-session-credential``). A scoped one
    (a session's own, a build token) could otherwise mint another launch's token.
    """

    def __init__(self, session_id: UUID, token_use: str) -> None:
        self.session_id = session_id
        self.token_use = token_use
        super().__init__(
            f"A {token_use} credential cannot fetch a session credential (session {session_id})"
        )


class ForgeSessionCredentialUnavailableError(Exception):
    """Forge cannot issue this session's credential now (``reason`` says why)."""

    def __init__(self, session_id: UUID, reason: str) -> None:
        self.session_id = session_id
        self.reason = reason
        super().__init__(f"No session credential for session {session_id}: {reason}")


@dataclass(frozen=True)
class ForgeMcpGrants:
    """Where a session's Forge MCP grants come from, and what its next mint carries.

    ``stored`` is the session row's own (create request, launch specs, operator);
    ``default`` the node's ``forge_mcp.default_grants``; ``by_role`` the
    ``forge_mcp.role_grants`` entry for the session's project ``role``.
    """

    stored: frozenset[ForgeMcpGrant]
    default: frozenset[ForgeMcpGrant]
    role: str | None
    by_role: frozenset[ForgeMcpGrant]

    @property
    def effective(self) -> frozenset[ForgeMcpGrant]:
        return self.stored | self.default | self.by_role


def _block(config: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if not config:
        return {}
    block = config.get(FORGE_MCP_KEY)
    return block if isinstance(block, Mapping) else {}


def grants_in(config: Mapping[str, Any] | None, *, source: str) -> frozenset[ForgeMcpGrant]:
    """The grants a ``workload_config``-shaped mapping holds.

    Raises ``ValueError`` naming ``source`` for a malformed or unknown grant, so a
    typo in a launch spec fails the launch instead of silently granting less.
    """
    raw = _block(config).get(GRANTS_KEY)
    if raw is None:
        return frozenset()
    if isinstance(raw, str) or not isinstance(raw, Iterable):
        raise ValueError(f"{source}: forge_mcp.grants must be a list")
    try:
        return frozenset(normalize_grants(raw))
    except ValueError as exc:
        allowed = ", ".join(grant.value for grant in ForgeMcpGrant)
        raise ValueError(f"{source}: unknown forge_mcp grant ({exc}); use {allowed}") from exc


def launch_spec_grants(spec: LaunchSpec | None) -> frozenset[ForgeMcpGrant]:
    if spec is None:
        return frozenset()
    return grants_in(spec.workload_config, source=f"launch spec {spec.name!r}")


def launch_id_of(config: Mapping[str, Any] | None) -> str | None:
    value = _block(config).get(LAUNCH_ID_KEY)
    return value if isinstance(value, str) and value else None


def launch_grants_of(config: Mapping[str, Any] | None) -> frozenset[ForgeMcpGrant] | None:
    """The grants issued to the current launch, or ``None`` when none were recorded.

    ``None`` means the launch predates the snapshot (an older Forge started it).
    """
    raw = _block(config).get(LAUNCH_GRANTS_KEY)
    if raw is None:
        return None
    if isinstance(raw, str) or not isinstance(raw, Iterable):
        raise ValueError("forge_mcp.launch_grants must be a list")
    return frozenset(normalize_grants(raw))


def credential_launch_of(config: Mapping[str, Any] | None) -> str | None:
    """The current launch, when Forge issues it a credential; else ``None``.

    A launch recorded before ``launch_credential`` existed reads as ``None``.
    """
    if _block(config).get(LAUNCH_CREDENTIAL_KEY) is not True:
        return None
    return launch_id_of(config)


def with_forge_mcp(
    config: Mapping[str, Any] | None,
    *,
    grants: Iterable[ForgeMcpGrant],
    launch_id: str,
    launch_grants: Iterable[ForgeMcpGrant] | None = None,
    launch_credential: bool | None = None,
) -> dict[str, Any]:
    """``config`` with its ``forge_mcp`` block replaced by these grants and launch.

    ``launch_grants`` (when given) is recorded as the new launch's issued grants.
    """
    updated = dict(config or {})
    block: dict[str, Any] = {
        GRANTS_KEY: stored_grant_values(grants),
        LAUNCH_ID_KEY: launch_id,
    }
    if launch_grants is not None:
        block[LAUNCH_GRANTS_KEY] = stored_grant_values(launch_grants)
    if launch_credential is not None:
        block[LAUNCH_CREDENTIAL_KEY] = launch_credential
    updated[FORGE_MCP_KEY] = block
    return updated


def stored_grant_values(grants: Iterable[ForgeMcpGrant | str]) -> list[str]:
    """Grants as they are stored on the session row: validated, sorted names."""
    return [grant.value for grant in normalize_grants(grants)]


def without_forge_mcp(config: Mapping[str, Any] | None) -> dict[str, Any]:
    """``config`` minus the ``forge_mcp`` block (for consumers that do not own it)."""
    return {key: value for key, value in (config or {}).items() if key != FORGE_MCP_KEY}
