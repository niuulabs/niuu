"""Storage contributor — wraps StoragePort for PVC provisioning."""

import asyncio
import logging
from typing import Any

from volundr.domain.models import LABEL_HOME_CLAIM, Session, StorageQuota
from volundr.domain.ports import (
    SessionContext,
    SessionContribution,
    SessionContributor,
    StoragePort,
)

logger = logging.getLogger(__name__)


class UnitWorkspaceMissingError(RuntimeError):
    """A unit member was built before its unit root had a workspace to share."""


#: Where a session's persistent scratch (/tmp per container and tool caches) lives.
#: ``home``: the user's home claim (caches shared by the user's sessions; the home
#: grows with every session's /tmp). ``workspace``: the session's own workspace
#: claim, beside the workspace (one session's alone; it goes with the workspace).
SCRATCH_VOLUMES = frozenset({"home", "workspace"})


class StorageContributor(SessionContributor):
    """Provisions per-user home and per-session workspace PVCs."""

    def __init__(
        self,
        *,
        storage: StoragePort | None = None,
        home_enabled: bool = True,
        persistent_tmp: bool = True,
        admin_settings: dict | None = None,
        home_excluded_workload_types: list[str] | None = None,
        home_colocate: bool = False,
        scratch_volume: str = "home",
        **_extra: object,
    ):
        """Create the contributor.

        ``home_excluded_workload_types`` lists workload types that never mount
        the user's home (workloads that run as the user but use none of their
        home). ``home_colocate`` pins the pods
        that do mount a home to the node that already holds it; set it when the
        home claim is ReadWriteOnce, where a second node cannot attach it.
        ``scratch_volume`` places the persistent scratch ``persistent_tmp``
        asks for: on the ``home`` claim or on the session's ``workspace`` claim.
        """
        if scratch_volume not in SCRATCH_VOLUMES:
            raise ValueError(
                f"scratch_volume must be one of {sorted(SCRATCH_VOLUMES)}, not {scratch_volume!r}"
            )
        self._scratch_volume = scratch_volume
        self._storage = storage
        self._default_home_enabled = home_enabled
        self._persistent_tmp = persistent_tmp
        self._admin_settings = admin_settings
        self._home_excluded_workload_types = frozenset(home_excluded_workload_types or ())
        self._home_colocate = home_colocate

    @property
    def _home_enabled(self) -> bool:
        """Read home_enabled from runtime admin settings, falling back to config."""
        if self._admin_settings is not None:
            return self._admin_settings.get("storage", {}).get(
                "home_enabled", self._default_home_enabled
            )
        return self._default_home_enabled

    def _mounts_home(self, session: Session) -> bool:
        if not self._home_enabled:
            return False
        return session.workload_type not in self._home_excluded_workload_types

    @property
    def name(self) -> str:
        return "storage"

    async def contribute(
        self,
        session: Session,
        context: SessionContext,
    ) -> SessionContribution:
        # VM runtimes own their guest-local workspace and archive lifecycle.
        # Emitting PVC-backed Helm values would make that local disk look like
        # Kubernetes storage and must not provision an unused workspace claim.
        if context.storage_backend == "vm" or context.runtime_backend == "vm":
            return SessionContribution()

        if self._storage is None:
            return SessionContribution()

        # Pre-existing OpenShell sessions keep their gateway-owned volume and
        # use native stop/start; do not provision replacement empty storage.
        if (
            context.runtime_backend == "openshell"
            and session.pod_name
            and await self._storage.get_workspace_by_session(str(session.id)) is None
        ):
            return SessionContribution()

        if session.is_hosted:
            home_pvc, workspace_pvc = await self._provision_member(session)
        else:
            home_pvc, workspace_pvc = await self._provision(session)

        values: dict[str, Any] = {}
        if home_pvc:
            values["homeVolume"] = {
                "enabled": True,
                "existingClaim": home_pvc,
                "mountPath": self._storage.home_mount_path,
                "persistentTmp": self._persistent_tmp and self._scratch_volume == "home",
            }
            if self._home_colocate:
                values.update(_home_colocation_values(home_pvc))
        else:
            # Session defaults may enable the home volume; without a claim the
            # chart renders an empty PVC and every mount of "home" fails
            # admission, as every session excluded by workload type did.
            values["homeVolume"] = {"enabled": False}
        if workspace_pvc:
            values["persistence"] = {
                "existingClaim": workspace_pvc,
                "mountPath": self._storage.workspace_mount_path,
            }
            if self._persistent_tmp and self._scratch_volume == "workspace":
                values["persistence"]["scratch"] = True
        elif self._persistent_tmp and self._scratch_volume == "workspace":
            raise RuntimeError(
                f"Session {session.id} has no workspace claim to hold its scratch "
                "(scratch_volume: workspace)"
            )

        return SessionContribution(values=values)

    async def cleanup(
        self,
        session: Session,
        context: SessionContext,
    ) -> None:
        if context.storage_backend == "vm" or context.runtime_backend == "vm":
            return
        if self._storage is None:
            return
        if session.is_hosted:
            # The workspace is the unit root's: it is archived when the root stops.
            return
        await self._storage.archive_session_workspace(str(session.id))

    async def _provision_member(self, session: Session) -> tuple[str | None, str]:
        """A unit member's claims: its unit root's workspace, and its own home.

        A member is a container of its unit's pod, and the pod has one workspace: the root's.
        A workspace of the member's own could never be mounted (the unit refuses a member
        that disagrees with its pod), so none is made.
        """
        unit_id = str(session.hosted_by)
        unit_workspace = await self._storage.get_workspace_by_session(unit_id)
        if unit_workspace is None:
            raise UnitWorkspaceMissingError(
                f"Member {session.id} works in the workspace of its unit {unit_id}, which has "
                "none: the unit root's launch provisions it before its members are built, so "
                "stop the unit and start it again"
            )
        home_pvc = None
        if self._mounts_home(session) and session.owner_id:
            home_ref = await self._storage.provision_user_storage(session.owner_id, StorageQuota())
            home_pvc = home_ref.name if home_ref else None
        return (home_pvc, unit_workspace.pvc_name)

    async def _provision(
        self,
        session: Session,
    ) -> tuple[str | None, str | None]:
        """Provision per-user home and per-session workspace PVCs."""
        # Check for existing workspace PVC (reuse if archived/active)
        existing_ws = await self._storage.get_workspace_by_session(str(session.id))
        if existing_ws is None and session.workspace_id is not None:
            # Try the explicitly requested workspace's session
            # workspace_id on Session is the session_id of the workspace to reuse
            pass

        if existing_ws:
            workspace_pvc = existing_ws.pvc_name
            logger.info(
                "Reusing workspace PVC %s for session %s",
                existing_ws.pvc_name,
                session.id,
            )
            if self._mounts_home(session) and session.owner_id:
                home_ref = await self._storage.provision_user_storage(
                    session.owner_id,
                    StorageQuota(),
                )
                return (home_ref.name if home_ref else None, workspace_pvc)
            return (None, workspace_pvc)

        async def _create_workspace() -> str | None:
            source_url = None
            source_ref = None
            if hasattr(session.source, "repo"):
                source_url = session.source.repo
            if hasattr(session.source, "branch"):
                source_ref = session.source.branch
            ws_ref = await self._storage.create_session_workspace(
                str(session.id),
                session.owner_id or "",
                session.tenant_id or "",
                name=session.name,
                source_url=source_url,
                source_ref=source_ref,
            )
            return ws_ref.name if ws_ref else None

        async def _provision_home() -> str | None:
            if not self._mounts_home(session):
                return None
            if not session.owner_id:
                return None
            home_ref = await self._storage.provision_user_storage(
                session.owner_id,
                StorageQuota(),
            )
            return home_ref.name if home_ref else None

        workspace_pvc, home_pvc = await asyncio.gather(
            _create_workspace(),
            _provision_home(),
        )
        return (home_pvc, workspace_pvc)


def _home_colocation_values(claim: str) -> dict[str, Any]:
    """Place a pod on the node holding *claim*, alongside the pods that share it.

    Matching on the claim, not the owner, keeps a user's home-less workflow
    pods free to schedule anywhere. Kubernetes admits the first pod of a term
    that matches its own labels, so the first session lands wherever it fits.
    """
    return {
        "podLabels": {LABEL_HOME_CLAIM: claim},
        "affinity": {
            "podAffinity": {
                "requiredDuringSchedulingIgnoredDuringExecution": [
                    {
                        "topologyKey": "kubernetes.io/hostname",
                        "labelSelector": {"matchLabels": {LABEL_HOME_CLAIM: claim}},
                    }
                ]
            }
        },
    }
