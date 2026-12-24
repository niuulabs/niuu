"""What a session's own Forge sends with a launch it makes on another Forge.

The other Forge cannot read the calling session, its project or its owner's login, so the
two things a launch takes from them travel inside the signed request: the records of the
connections the calling session was launched with, and the public fields of the project.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from niuu.domain.forge_peering import LaunchContext, SessionClaim
from niuu.domain.services.forge_session_token import FORGE_SESSION_ROLES
from volundr.domain.models import Principal, Session
from volundr.domain.services.projects import ProjectService
from volundr.domain.session_connections import connection_records_of

SessionLookup = Callable[[UUID], Awaitable[Session | None]]


class PeerLaunches:
    """Builds the launch context from this Forge's own records."""

    def __init__(
        self,
        *,
        get_session: SessionLookup,
        projects: ProjectService | None,
        forge_id: str,
    ) -> None:
        self._get_session = get_session
        self._projects = projects
        self._forge_id = forge_id

    async def holds(self, session_id: UUID) -> bool:
        return await self._get_session(session_id) is not None

    def dispatched_session_id(self, claim: SessionClaim, dispatch_id: UUID) -> UUID | None:
        """The session a retried launch of ``dispatch_id`` already made, wherever it is."""
        if self._projects is None:
            return None
        return self._projects.dispatched_session_id(dispatch_id, self._principal(claim))

    @staticmethod
    def _principal(claim: SessionClaim) -> Principal:
        return Principal(
            user_id=claim.owner_id,
            email=claim.email,
            tenant_id=claim.tenant_id,
            roles=list(FORGE_SESSION_ROLES),
        )

    async def context(self, claim: SessionClaim, project_id: UUID | None) -> LaunchContext | None:
        """``None`` when there is nothing to send: an older receiver refuses the field."""
        caller = await self._get_session(UUID(claim.session_id))
        records = connection_records_of(caller.workload_config) if caller is not None else None
        snapshot = None
        if project_id is not None and self._projects is not None:
            snapshot = await self._projects.snapshot(
                project_id, self._principal(claim), own_instance_id=self._forge_id
            )
        if records is None and snapshot is None:
            return None
        return LaunchContext(
            connections=tuple(records) if records is not None else None, project=snapshot
        )

    def with_project_parent(self, coordination: dict[str, Any]) -> dict[str, Any]:
        """A parent named by this Forge's Guild id, renamed to what projects call it here.

        Project links name a session's host by its project instance id; the Forge that
        stores the new session must be able to find the parent under the same name its
        own sessions use.
        """
        parent = coordination.get("parent")
        if self._projects is None or not isinstance(parent, dict):
            return coordination
        if parent.get("instance_id") != self._forge_id:
            return coordination
        return {
            **coordination,
            "parent": {**parent, "instance_id": self._projects.instance_id},
        }
