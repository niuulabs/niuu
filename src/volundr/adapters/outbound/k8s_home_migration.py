"""One-time copy of a user's home into a new home claim.

A home claim's storage class and access mode are fixed when it is created, so
moving homes to other storage (a ReadWriteOnce block volume to a shared NFS
volume) means a new claim. The new claim is named apart from the old one; the
first time a user's home is provisioned under the new name, a short-lived pod
copies the old home into it. The old claim is left as it was, for the operator
to delete once the copy is checked.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import shlex
import time

from volundr.domain.models import LABEL_HOME_CLAIM, LABEL_MANAGED_BY, LABEL_OWNER

logger = logging.getLogger(__name__)

#: Set on a new home claim once its copy finished: the name of the claim it was
#: copied from, or ``-`` when the user had no old home to copy.
ANNOT_HOME_MIGRATED_FROM = "volundr/home-migrated-from"
NO_LEGACY_HOME = "-"


class HomeMigrationError(RuntimeError):
    """The copy of a user's old home into the new home claim did not finish."""


def migration_pod_name(user_id: str) -> str:
    return "volundr-home-migrate-" + hashlib.sha256(user_id.encode()).hexdigest()[:20]


def copy_script(exclude: list[str]) -> str:
    """Copy every top-level entry of /from into /to except *exclude*, keeping owners."""
    lines = ["set -eu", "cd /from", "for entry in .[!.]* ..?* *; do"]
    lines.append('  [ -e "$entry" ] || [ -L "$entry" ] || continue')
    if exclude:
        patterns = "|".join(shlex.quote(name) for name in exclude)
        lines.append(f'  case "$entry" in {patterns}) continue ;; esac')
    lines += ['  cp -a "$entry" /to/', "done", "chown 1000:1000 /to", "echo copied"]
    return "\n".join(lines)


def migration_manifest(
    *, user_id: str, source: str, target: str, image: str, exclude: list[str], deadline: int
) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": migration_pod_name(user_id),
            "labels": {
                "app.kubernetes.io/name": "skuld",
                "app.kubernetes.io/component": "home-migration",
                LABEL_MANAGED_BY: "volundr",
                LABEL_OWNER: user_id,
                # Carries the old claim's label so it lands beside the sessions
                # that still mount it (a ReadWriteOnce claim is on one node).
                LABEL_HOME_CLAIM: source,
            },
        },
        "spec": {
            "restartPolicy": "Never",
            "activeDeadlineSeconds": deadline,
            "automountServiceAccountToken": False,
            "affinity": {
                "podAffinity": {
                    "requiredDuringSchedulingIgnoredDuringExecution": [
                        {
                            "topologyKey": "kubernetes.io/hostname",
                            "labelSelector": {"matchLabels": {LABEL_HOME_CLAIM: source}},
                        }
                    ]
                }
            },
            "securityContext": {"seccompProfile": {"type": "RuntimeDefault"}},
            "volumes": [
                {
                    "name": "from",
                    "persistentVolumeClaim": {"claimName": source, "readOnly": True},
                },
                {"name": "to", "persistentVolumeClaim": {"claimName": target}},
            ],
            "containers": [
                {
                    "name": "copy",
                    "image": image,
                    "command": ["sh", "-c", copy_script(exclude)],
                    "terminationMessagePolicy": "FallbackToLogsOnError",
                    "volumeMounts": [
                        {"name": "from", "mountPath": "/from", "readOnly": True},
                        {"name": "to", "mountPath": "/to"},
                    ],
                    # Root keeps every file's owner and mode; only the
                    # capabilities a copy needs.
                    "securityContext": {
                        "runAsUser": 0,
                        "runAsNonRoot": False,
                        "readOnlyRootFilesystem": True,
                        "allowPrivilegeEscalation": False,
                        "capabilities": {
                            "drop": ["ALL"],
                            "add": ["CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID"],
                        },
                    },
                    "resources": {
                        "requests": {"cpu": "100m", "memory": "64Mi"},
                        "limits": {"cpu": "1", "memory": "256Mi"},
                    },
                }
            ],
        },
    }


async def migrate_home(
    api,
    *,
    namespace: str,
    user_id: str,
    source: str,
    target: str,
    image: str,
    exclude: list[str],
    timeout: float,
    poll_interval: float = 2.0,
) -> None:
    """Copy claim *source* into claim *target* and mark *target* as migrated.

    Returns once *target* carries :data:`ANNOT_HOME_MIGRATED_FROM`. Raises
    :class:`HomeMigrationError` when the copy fails or does not finish in time;
    the session that asked for the home does not start on a half-copied one.
    """
    claim = await api.read_namespaced_persistent_volume_claim(target, namespace)
    if ANNOT_HOME_MIGRATED_FROM in (claim.metadata.annotations or {}):
        return

    try:
        old = await api.read_namespaced_persistent_volume_claim(source, namespace)
    except Exception as exc:
        if getattr(exc, "status", None) != 404:
            raise
        await _mark_migrated(api, namespace, target, NO_LEGACY_HOME)
        return
    if (old.metadata.labels or {}).get(LABEL_OWNER) != user_id:
        raise HomeMigrationError(f"Old home claim {source} is not owned by user {user_id}")

    name = migration_pod_name(user_id)
    manifest = migration_manifest(
        user_id=user_id,
        source=source,
        target=target,
        image=image,
        exclude=exclude,
        deadline=max(int(timeout), 1),
    )
    try:
        await api.create_namespaced_pod(namespace, manifest)
        logger.info("Copying home %s into %s (pod %s)", source, target, name)
    except Exception as exc:
        if getattr(exc, "status", None) != 409:
            raise
        # A concurrent launch for the same user already started the copy.
        logger.info("Home copy %s already running; waiting for it", name)

    deadline = time.monotonic() + timeout
    while True:
        try:
            pod = await api.read_namespaced_pod(name, namespace)
        except Exception as exc:
            if getattr(exc, "status", None) != 404:
                raise
            # The launch that ran the copy removed its pod: done if it marked the claim.
            claim = await api.read_namespaced_persistent_volume_claim(target, namespace)
            if ANNOT_HOME_MIGRATED_FROM in (claim.metadata.annotations or {}):
                return
            raise HomeMigrationError(
                f"Copy pod {name} for home {target} vanished before the copy was marked done"
            ) from exc
        phase = pod.status.phase if pod.status else None
        if phase == "Succeeded":
            break
        if phase == "Failed":
            detail = _termination_message(pod)
            await _delete_pod(api, namespace, name, pod.metadata.uid)
            raise HomeMigrationError(f"Copying home {source} into {target} failed: {detail}")
        if time.monotonic() > deadline:
            await _delete_pod(api, namespace, name, pod.metadata.uid)
            raise HomeMigrationError(
                f"Copying home {source} into {target} did not finish in {timeout:.0f}s "
                f"(pod phase {phase})"
            )
        await asyncio.sleep(poll_interval)

    await _mark_migrated(api, namespace, target, source)
    await _delete_pod(api, namespace, name, pod.metadata.uid)
    logger.info("Copied home %s into %s", source, target)


async def _mark_migrated(api, namespace: str, target: str, source: str) -> None:
    await api.patch_namespaced_persistent_volume_claim(
        target,
        namespace,
        {"metadata": {"annotations": {ANNOT_HOME_MIGRATED_FROM: source}}},
    )


async def _delete_pod(api, namespace: str, name: str, uid: str | None) -> None:
    try:
        await api.delete_namespaced_pod(
            name, namespace, body={"preconditions": {"uid": uid}} if uid else None
        )
    except Exception as exc:
        if getattr(exc, "status", None) not in (404, 409):
            raise


def _termination_message(pod) -> str:
    for status in (pod.status.container_statuses or []) if pod.status else []:
        terminated = status.state.terminated if status.state else None
        if terminated is not None:
            return (terminated.message or terminated.reason or "no output").strip()[-2000:]
    if pod.status and pod.status.reason:
        return pod.status.reason
    return "pod failed"
