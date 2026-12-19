"""Resize a session's container in place through the pod's ``resize`` subresource.

The pod and its session keep running: the kubelet takes the new requests and limits without
restarting the container when the container's ``resizePolicy`` is ``NotRequired`` (the
default, set explicitly by the skuld chart and the direct pod manager). This needs
Kubernetes 1.33 or later (``InPlacePodVerticalScaling``, beta and on by default) and
``patch`` on ``pods/resize`` for Forge's service account.

The answer is the pod's own: ``applied`` once the container's status shows the new size,
``in_progress`` when the kubelet had not finished when the wait ended, and a refusal when the
pod reports the resize ``Deferred`` (the node cannot fit it now) or ``Infeasible`` (never).
A refused resize is put back, so the pod's spec never keeps a size it does not have.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from volundr.domain.session_resize import (
    ResizeNotSupportedError,
    ResizeRefusedError,
    ResizeRequest,
    ResizeResult,
    ResizeState,
    parse_cpu,
    parse_memory,
    validate_request,
)

logger = logging.getLogger(__name__)

#: In-place pod resize reached beta, and is on by default, in this Kubernetes minor version.
MIN_MINOR = 33
_POLL_SECONDS = 0.5
_STRATEGIC_MERGE = "application/strategic-merge-patch+json"
_PENDING = "PodResizePending"
_IN_PROGRESS = "PodResizeInProgress"


class K8sPodResizer:
    """Resizes one container of one pod, with the pod manager's own API client."""

    def __init__(self, api_client: Any, namespace: str) -> None:
        self._client = api_client
        self._namespace = namespace

    async def resize(self, pod_name: str, container: str, request: ResizeRequest) -> ResizeResult:
        validate_request(request)
        version, core, metrics = self._apis()
        await self._require_version(version)
        pod = await self._read(core, pod_name)
        spec = _container(pod, container)
        previous = _sizes(spec)
        wanted = _wanted(request)
        changes = {key: value for key, value in wanted.items() if previous.get(key) != value}
        if not changes:
            # The pod's spec already holds this size: a resize made a moment ago that the
            # kubelet may not have finished. Say where it stands, never that it is done.
            pod, state = await self._settle(core, pod_name, container, wanted, request.wait_seconds)
            if state in ("deferred", "infeasible"):
                await self._put_back(core, pod_name, container, _allocated(pod, container), wanted)
                raise ResizeRefusedError(
                    _pending_message(pod, state, container)
                    + "; the pod was put back to the size it runs at",
                    state=state,
                )
            return ResizeResult(
                state=ResizeState.APPLIED if state == "applied" else ResizeState.IN_PROGRESS,
                container=container,
                previous=previous,
                requested=wanted,
                allocated=_allocated(pod, container),
                message=(
                    "The container already has this size; nothing was changed"
                    if state == "applied"
                    else "The container's spec has this size and the kubelet has not finished "
                    "taking it"
                ),
            )
        self._check_policy(spec, changes, request)
        decreasing = [key for key, value in changes.items() if _is_decrease(previous, key, value)]
        if decreasing and not request.allow_decrease:
            raise ResizeRefusedError(
                f"This lowers {' and '.join(decreasing)} below the container's current size "
                f"({_describe(previous)}): send allow_decrease to do it"
            )
        if "memory" in decreasing:
            await self._require_room(metrics, pod_name, container, changes["memory"])
        restarts_before = _restart_count(pod, container)
        await self._patch(core, pod_name, container, changes)
        pod, state = await self._settle(core, pod_name, container, changes, request.wait_seconds)
        if state in ("deferred", "infeasible"):
            await self._put_back(core, pod_name, container, previous, changes)
            raise ResizeRefusedError(
                _pending_message(pod, state, container) + "; the pod was left at its previous size",
                state=state,
            )
        return ResizeResult(
            state=ResizeState.APPLIED if state == "applied" else ResizeState.IN_PROGRESS,
            container=container,
            previous=previous,
            requested=wanted,
            allocated=_allocated(pod, container),
            restarted=_restart_count(pod, container) != restarts_before,
            message=(
                "The container runs at the new size"
                if state == "applied"
                else "The kubelet has accepted the change and has not finished it; read the "
                "session again to see the size it reaches"
            ),
        )

    def _apis(self) -> tuple[Any, Any, Any]:
        """The cluster's version, core and custom-objects (metrics) APIs, on Forge's client."""
        from kubernetes_asyncio import client

        return (
            client.VersionApi(self._client),
            client.CoreV1Api(self._client),
            client.CustomObjectsApi(self._client),
        )

    async def _require_version(self, version: Any) -> None:
        info = await version.get_code()
        minor = "".join(ch for ch in str(info.minor) if ch.isdigit())
        if str(info.major) != "1" or not minor or int(minor) < MIN_MINOR:
            raise ResizeNotSupportedError(
                f"This cluster runs Kubernetes {info.major}.{info.minor}; resizing a running "
                f"pod needs 1.{MIN_MINOR} or later (InPlacePodVerticalScaling)"
            )

    async def _read(self, core: Any, pod_name: str) -> Any:
        from kubernetes_asyncio.client.rest import ApiException

        try:
            return await core.read_namespaced_pod(pod_name, self._namespace)
        except ApiException as exc:
            raise ResizeRefusedError(
                f"Forge could not read pod {pod_name} ({exc.status}): {exc.reason}"
            ) from exc

    @staticmethod
    def _check_policy(spec: Any, changes: dict[str, str], request: ResizeRequest) -> None:
        policies = {item.resource_name: item.restart_policy for item in (spec.resize_policy or [])}
        restarting = [
            key for key in changes if policies.get(key, "NotRequired") == "RestartContainer"
        ]
        if restarting and not request.allow_restart:
            raise ResizeRefusedError(
                f"The container's resizePolicy restarts it to change {' and '.join(restarting)}: "
                "send allow_restart to accept the restart"
            )

    async def _require_room(
        self, metrics_api: Any, pod_name: str, container: str, memory: str
    ) -> None:
        """A memory decrease is refused unless the container's working set fits the new size."""
        from kubernetes_asyncio.client.rest import ApiException

        try:
            metrics = await metrics_api.get_namespaced_custom_object(
                "metrics.k8s.io", "v1beta1", self._namespace, "pods", pod_name
            )
        except ApiException as exc:
            raise ResizeRefusedError(
                "Lowering memory needs the container's current use, and the cluster's "
                f"metrics API did not answer ({exc.status}): the decrease cannot be checked, "
                "so it was not made"
            ) from exc
        used = None
        for entry in metrics.get("containers", []):
            if entry.get("name") == container:
                used = parse_memory(entry.get("usage", {}).get("memory", "0"))
        if used is None:
            raise ResizeRefusedError(
                f"The metrics API reports no use for container {container}: the decrease "
                "cannot be checked, so it was not made"
            )
        if used >= parse_memory(memory):
            raise ResizeRefusedError(
                f"The container is using {used // 2**20}Mi, which does not fit in {memory}: "
                "lowering it would run the session out of memory"
            )

    async def _patch(
        self, core: Any, pod_name: str, container: str, changes: dict[str, str]
    ) -> None:
        from kubernetes_asyncio.client.rest import ApiException

        try:
            await core.patch_namespaced_pod_resize(
                pod_name,
                self._namespace,
                _body(container, changes),
                _content_type=_STRATEGIC_MERGE,
            )
        except ApiException as exc:
            raise _api_refusal(exc) from exc

    async def _settle(
        self, core: Any, pod_name: str, container: str, changes: dict[str, str], wait: float
    ) -> tuple[Any, str]:
        deadline = time.monotonic() + wait
        while True:
            pod = await self._read(core, pod_name)
            state = _state(pod, container, changes)
            if state in ("applied", "deferred", "infeasible") or time.monotonic() >= deadline:
                return pod, state
            await asyncio.sleep(_POLL_SECONDS)

    async def _put_back(
        self,
        core: Any,
        pod_name: str,
        container: str,
        previous: dict[str, str],
        changes: dict[str, str],
    ) -> None:
        from kubernetes_asyncio.client.rest import ApiException

        old = {key: previous[key] for key in changes if key in previous}
        try:
            await core.patch_namespaced_pod_resize(
                pod_name,
                self._namespace,
                _body(container, old),
                _content_type=_STRATEGIC_MERGE,
            )
        except ApiException:
            logger.exception("Could not put pod %s back to its previous size", pod_name)


def _body(container: str, sizes: dict[str, str]) -> dict[str, Any]:
    resources = {"requests": dict(sizes), "limits": dict(sizes)}
    return {"spec": {"containers": [{"name": container, "resources": resources}]}}


def _wanted(request: ResizeRequest) -> dict[str, str]:
    wanted: dict[str, str] = {}
    if request.memory is not None:
        wanted["memory"] = request.memory.strip()
    if request.cpu is not None:
        wanted["cpu"] = request.cpu.strip()
    return wanted


def _container(pod: Any, name: str) -> Any:
    for spec in pod.spec.containers or []:
        if spec.name == name:
            return spec
    raise ResizeRefusedError(f"Pod {pod.metadata.name} has no container {name!r} to resize")


def _sizes(spec: Any) -> dict[str, str]:
    """The container's limits as its spec holds them (requests follow them in a session)."""
    limits = (spec.resources.limits if spec.resources else None) or {}
    return {key: str(limits[key]) for key in ("memory", "cpu") if key in limits}


def _is_decrease(previous: dict[str, str], key: str, new: str) -> bool:
    if key not in previous:
        return False
    parse = parse_memory if key == "memory" else parse_cpu
    return parse(new) < parse(previous[key])


def _describe(sizes: dict[str, str]) -> str:
    return ", ".join(f"{key} {value}" for key, value in sizes.items()) or "no limits"


def _restart_count(pod: Any, container: str) -> int:
    for status in pod.status.container_statuses or []:
        if status.name == container:
            return int(status.restart_count or 0)
    return 0


def _allocated(pod: Any, container: str) -> dict[str, str]:
    for status in pod.status.container_statuses or []:
        if status.name == container and status.resources and status.resources.limits:
            limits = status.resources.limits
            return {key: str(limits[key]) for key in ("memory", "cpu") if key in limits}
    return {}


def _condition(pod: Any, kind: str) -> Any:
    for condition in pod.status.conditions or []:
        if condition.type == kind and condition.status == "True":
            return condition
    return None


def _state(pod: Any, container: str, changes: dict[str, str]) -> str:
    pending = _condition(pod, _PENDING)
    if pending is not None:
        reason = str(pending.reason or "").lower()
        if reason in ("deferred", "infeasible"):
            return reason
    allocated = _allocated(pod, container)
    reached = all(
        key in allocated and _same(key, allocated[key], value) for key, value in changes.items()
    )
    if reached and _condition(pod, _IN_PROGRESS) is None and pending is None:
        return "applied"
    return "in_progress"


def _same(key: str, left: str, right: str) -> bool:
    parse = parse_memory if key == "memory" else parse_cpu
    return parse(left) == parse(right)


def _pending_message(pod: Any, state: str, container: str) -> str:
    condition = _condition(pod, _PENDING)
    detail = f": {condition.message}" if condition is not None and condition.message else ""
    meaning = (
        "the node cannot fit it right now" if state == "deferred" else "the node can never fit it"
    )
    return f"Kubernetes reports the resize of {container} {state.capitalize()}, {meaning}{detail}"


def _api_refusal(exc: Any) -> Exception:
    detail = _api_message(exc)
    if exc.status == 404:
        return ResizeNotSupportedError(
            "The cluster has no pod resize subresource: it needs Kubernetes 1.33 or later with "
            f"InPlacePodVerticalScaling on ({detail})"
        )
    if exc.status == 403:
        return ResizeRefusedError(
            "Forge's service account may not resize pods: grant it patch on pods/resize "
            f"(the volundr chart's rbac does) ({detail})"
        )
    return ResizeRefusedError(f"Kubernetes refused the resize ({exc.status}): {detail}")


def _api_message(exc: Any) -> str:
    import json

    try:
        return str(json.loads(exc.body or "{}").get("message") or exc.reason)
    except (ValueError, AttributeError):
        return str(exc.reason)
