"""In-place resize of a session's container through a (fake) Kubernetes API."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("kubernetes_asyncio")
from kubernetes_asyncio.client.rest import ApiException  # noqa: E402

from volundr.adapters.outbound.k8s_pod_resize import K8sPodResizer  # noqa: E402
from volundr.domain.session_resize import (  # noqa: E402
    ResizeNotSupportedError,
    ResizeRefusedError,
    ResizeRequest,
    ResizeState,
    parse_cpu,
    parse_memory,
)

STRATEGIC = "application/strategic-merge-patch+json"


def _pod(
    *,
    limits: dict[str, str] | None = None,
    allocated: dict[str, str] | None = None,
    conditions: list[tuple[str, str, str]] | None = None,
    restarts: int = 0,
    policy: dict[str, str] | None = None,
) -> SimpleNamespace:
    limits = limits or {"memory": "4Gi", "cpu": "2"}
    container = SimpleNamespace(
        name="skuld",
        resources=SimpleNamespace(limits=limits, requests=dict(limits)),
        resize_policy=[
            SimpleNamespace(resource_name=name, restart_policy=value)
            for name, value in (policy or {}).items()
        ],
    )
    status = SimpleNamespace(
        name="skuld",
        restart_count=restarts,
        resources=SimpleNamespace(limits=allocated or limits),
    )
    return SimpleNamespace(
        metadata=SimpleNamespace(name="skuld-1", deletion_timestamp=None),
        spec=SimpleNamespace(containers=[container]),
        status=SimpleNamespace(
            container_statuses=[status],
            conditions=[
                SimpleNamespace(type=kind, status="True", reason=reason, message=message)
                for kind, reason, message in (conditions or [])
            ],
        ),
    )


class FakeCore:
    """A pod the 'kubelet' moves on each read after a patch, as the scenario scripts it."""

    def __init__(self, pod: SimpleNamespace, after_patch: list[SimpleNamespace] | None = None):
        self.pod = pod
        self.after_patch = list(after_patch or [])
        self.patches: list[tuple[Any, str]] = []
        self.patch_error: ApiException | None = None

    async def read_namespaced_pod(self, name: str, namespace: str) -> SimpleNamespace:
        return self.pod

    async def patch_namespaced_pod_resize(self, name, namespace, body, **kwargs):
        self.patches.append((body, kwargs.get("_content_type", "")))
        if self.patch_error is not None:
            raise self.patch_error
        if self.after_patch:
            self.pod = self.after_patch.pop(0)


class FakeVersion:
    def __init__(self, major: str = "1", minor: str = "33") -> None:
        self.info = SimpleNamespace(major=major, minor=minor)

    async def get_code(self) -> SimpleNamespace:
        return self.info


class FakeMetrics:
    def __init__(self, used: str | None = None, error: ApiException | None = None) -> None:
        self.used, self.error = used, error

    async def get_namespaced_custom_object(self, group, version, namespace, plural, name):
        if self.error is not None:
            raise self.error
        containers = (
            [] if self.used is None else [{"name": "skuld", "usage": {"memory": self.used}}]
        )
        return {"containers": containers}


class Resizer(K8sPodResizer):
    def __init__(self, core: FakeCore, version=None, metrics=None) -> None:
        super().__init__(object(), "sessions")
        self._fakes = (version or FakeVersion(), core, metrics or FakeMetrics())

    def _apis(self):
        return self._fakes


def _exc(status: int, message: str) -> ApiException:
    error = ApiException(status=status, reason=message)
    error.body = json.dumps({"message": message})
    return error


async def test_an_increase_is_applied_and_reported_from_the_pods_own_status() -> None:
    bigger = {"memory": "8Gi", "cpu": "2"}
    core = FakeCore(_pod(), after_patch=[_pod(limits=bigger, allocated=bigger)])
    result = await Resizer(core).resize("skuld-1", "skuld", ResizeRequest(memory="8Gi"))
    assert result.state is ResizeState.APPLIED
    assert result.previous == {"memory": "4Gi", "cpu": "2"}
    assert result.requested == {"memory": "8Gi"}
    assert result.allocated == {"memory": "8Gi", "cpu": "2"}
    assert not result.restarted
    body, content_type = core.patches[0]
    assert content_type == STRATEGIC
    assert body == {
        "spec": {
            "containers": [
                {
                    "name": "skuld",
                    "resources": {"requests": {"memory": "8Gi"}, "limits": {"memory": "8Gi"}},
                }
            ]
        }
    }


async def test_cpu_and_memory_change_together() -> None:
    bigger = {"memory": "8Gi", "cpu": "4"}
    core = FakeCore(_pod(), after_patch=[_pod(limits=bigger, allocated=bigger)])
    result = await Resizer(core).resize("skuld-1", "skuld", ResizeRequest(memory="8Gi", cpu="4"))
    assert result.state is ResizeState.APPLIED
    sent = core.patches[0][0]["spec"]["containers"][0]["resources"]["limits"]
    assert sent == {"memory": "8Gi", "cpu": "4"}


async def test_a_change_the_kubelet_has_not_finished_is_in_progress() -> None:
    bigger = {"memory": "8Gi", "cpu": "2"}
    working = _pod(
        limits=bigger,
        allocated={"memory": "4Gi", "cpu": "2"},
        conditions=[("PodResizeInProgress", "", "")],
    )
    core = FakeCore(_pod(), after_patch=[working])
    result = await Resizer(core).resize(
        "skuld-1", "skuld", ResizeRequest(memory="8Gi", wait_seconds=0)
    )
    assert result.state is ResizeState.IN_PROGRESS
    assert result.allocated == {"memory": "4Gi", "cpu": "2"}
    assert "not finished" in result.message


@pytest.mark.parametrize("reason", ["Deferred", "Infeasible"])
async def test_a_resize_the_node_cannot_take_is_refused_and_put_back(reason: str) -> None:
    bigger = {"memory": "900Gi", "cpu": "2"}
    pending = _pod(
        limits=bigger,
        allocated={"memory": "4Gi", "cpu": "2"},
        conditions=[("PodResizePending", reason, "Node didn't have enough capacity")],
    )
    core = FakeCore(_pod(), after_patch=[pending])
    with pytest.raises(ResizeRefusedError) as refused:
        await Resizer(core).resize("skuld-1", "skuld", ResizeRequest(memory="900Gi"))
    assert refused.value.state == reason.lower()
    assert reason in str(refused.value) and "enough capacity" in str(refused.value)
    assert "previous size" in str(refused.value)
    # The second patch puts the previous size back, so the pod's spec never keeps a lie.
    assert len(core.patches) == 2
    back = core.patches[1][0]["spec"]["containers"][0]["resources"]["limits"]
    assert back == {"memory": "4Gi"}


async def test_nothing_to_change_patches_nothing() -> None:
    core = FakeCore(_pod())
    result = await Resizer(core).resize("skuld-1", "skuld", ResizeRequest(memory="4Gi"))
    assert result.state is ResizeState.APPLIED and "nothing was changed" in result.message
    assert core.patches == []


async def test_asking_again_for_a_size_the_kubelet_has_not_finished_says_so() -> None:
    wanted = {"memory": "8Gi", "cpu": "2"}
    unfinished = _pod(
        limits=wanted,
        allocated={"memory": "4Gi", "cpu": "2"},
        conditions=[("PodResizeInProgress", "", "")],
    )
    core = FakeCore(unfinished)
    result = await Resizer(core).resize(
        "skuld-1", "skuld", ResizeRequest(memory="8Gi", wait_seconds=0)
    )
    assert result.state is ResizeState.IN_PROGRESS
    assert result.allocated == {"memory": "4Gi", "cpu": "2"}
    assert core.patches == []


async def test_asking_again_for_a_size_the_node_could_not_take_puts_the_pod_back() -> None:
    wanted = {"memory": "900Gi", "cpu": "2"}
    stuck = _pod(
        limits=wanted,
        allocated={"memory": "4Gi", "cpu": "2"},
        conditions=[("PodResizePending", "Infeasible", "too big")],
    )
    core = FakeCore(stuck)
    with pytest.raises(ResizeRefusedError, match="Infeasible"):
        await Resizer(core).resize("skuld-1", "skuld", ResizeRequest(memory="900Gi"))
    back = core.patches[0][0]["spec"]["containers"][0]["resources"]["limits"]
    assert back == {"memory": "4Gi"}


async def test_a_decrease_needs_the_flag() -> None:
    core = FakeCore(_pod())
    with pytest.raises(ResizeRefusedError, match="allow_decrease"):
        await Resizer(core).resize("skuld-1", "skuld", ResizeRequest(memory="2Gi"))
    assert core.patches == []


async def test_a_memory_decrease_below_the_working_set_is_refused() -> None:
    core = FakeCore(_pod())
    resizer = Resizer(core, metrics=FakeMetrics(used="3Gi"))
    with pytest.raises(ResizeRefusedError, match="out of memory"):
        await resizer.resize("skuld-1", "skuld", ResizeRequest(memory="2Gi", allow_decrease=True))
    assert core.patches == []


async def test_a_memory_decrease_that_fits_is_made() -> None:
    smaller = {"memory": "2Gi", "cpu": "2"}
    core = FakeCore(_pod(), after_patch=[_pod(limits=smaller, allocated=smaller)])
    resizer = Resizer(core, metrics=FakeMetrics(used="500Mi"))
    result = await resizer.resize(
        "skuld-1", "skuld", ResizeRequest(memory="2Gi", allow_decrease=True)
    )
    assert result.state is ResizeState.APPLIED


@pytest.mark.parametrize(
    "metrics",
    [FakeMetrics(error=_exc(404, "no metrics")), FakeMetrics(used=None)],
)
async def test_a_memory_decrease_that_cannot_be_checked_is_not_made(metrics: FakeMetrics) -> None:
    core = FakeCore(_pod())
    with pytest.raises(ResizeRefusedError, match="cannot be checked"):
        await Resizer(core, metrics=metrics).resize(
            "skuld-1", "skuld", ResizeRequest(memory="2Gi", allow_decrease=True)
        )
    assert core.patches == []


async def test_a_cpu_decrease_needs_only_the_flag() -> None:
    smaller = {"memory": "4Gi", "cpu": "1"}
    core = FakeCore(_pod(), after_patch=[_pod(limits=smaller, allocated=smaller)])
    result = await Resizer(core).resize(
        "skuld-1", "skuld", ResizeRequest(cpu="1", allow_decrease=True)
    )
    assert result.state is ResizeState.APPLIED


async def test_a_policy_that_restarts_the_container_needs_the_flag() -> None:
    core = FakeCore(_pod(policy={"memory": "RestartContainer"}))
    with pytest.raises(ResizeRefusedError, match="allow_restart"):
        await Resizer(core).resize("skuld-1", "skuld", ResizeRequest(memory="8Gi"))
    assert core.patches == []
    bigger = {"memory": "8Gi", "cpu": "2"}
    core = FakeCore(
        _pod(policy={"memory": "RestartContainer"}),
        after_patch=[_pod(limits=bigger, allocated=bigger, restarts=1)],
    )
    result = await Resizer(core).resize(
        "skuld-1", "skuld", ResizeRequest(memory="8Gi", allow_restart=True)
    )
    assert result.restarted is True


@pytest.mark.parametrize("minor", ["32", "30", "28+"])
async def test_an_older_cluster_says_what_it_needs(minor: str) -> None:
    with pytest.raises(ResizeNotSupportedError, match="1.33 or later"):
        await Resizer(FakeCore(_pod()), version=FakeVersion(minor=minor)).resize(
            "skuld-1", "skuld", ResizeRequest(memory="8Gi")
        )


async def test_a_newer_cluster_with_a_plus_minor_is_accepted() -> None:
    bigger = {"memory": "8Gi", "cpu": "2"}
    core = FakeCore(_pod(), after_patch=[_pod(limits=bigger, allocated=bigger)])
    result = await Resizer(core, version=FakeVersion(minor="34+")).resize(
        "skuld-1", "skuld", ResizeRequest(memory="8Gi")
    )
    assert result.state is ResizeState.APPLIED


async def test_no_resize_subresource_is_not_supported() -> None:
    core = FakeCore(_pod())
    core.patch_error = _exc(404, "the server could not find the requested resource")
    with pytest.raises(ResizeNotSupportedError, match="InPlacePodVerticalScaling"):
        await Resizer(core).resize("skuld-1", "skuld", ResizeRequest(memory="8Gi"))


async def test_missing_rbac_names_the_grant() -> None:
    core = FakeCore(_pod())
    core.patch_error = _exc(403, "forbidden")
    with pytest.raises(ResizeRefusedError, match="pods/resize"):
        await Resizer(core).resize("skuld-1", "skuld", ResizeRequest(memory="8Gi"))


async def test_the_apiservers_own_refusal_is_passed_on() -> None:
    core = FakeCore(_pod())
    core.patch_error = _exc(422, "Pod QOS Class may not change as a result of resizing")
    with pytest.raises(ResizeRefusedError, match="QOS Class"):
        await Resizer(core).resize("skuld-1", "skuld", ResizeRequest(memory="8Gi"))


@pytest.mark.parametrize(
    ("request_", "message"),
    [
        (ResizeRequest(), "memory or cpu"),
        (ResizeRequest(memory="8"), "no unit"),
        (ResizeRequest(memory="lots"), "Kubernetes quantity"),
        (ResizeRequest(cpu="fast"), "cores"),
        (ResizeRequest(memory="0Gi"), "more than zero"),
        (ResizeRequest(memory="1Gi", wait_seconds=-1), "negative"),
    ],
)
async def test_an_unusable_request_is_refused_before_the_cluster_is_asked(
    request_: ResizeRequest, message: str
) -> None:
    core = FakeCore(_pod())
    with pytest.raises(ResizeRefusedError, match=message):
        await Resizer(core).resize("skuld-1", "skuld", request_)
    assert core.patches == []


async def test_a_pod_without_the_session_container_is_refused() -> None:
    core = FakeCore(_pod())
    with pytest.raises(ResizeRefusedError, match="no container 'agent'"):
        await Resizer(core).resize("skuld-1", "agent", ResizeRequest(memory="8Gi"))


def test_quantities() -> None:
    assert parse_memory("8Gi") == 8 * 1024**3
    assert parse_memory("512Mi") == 512 * 1024**2
    assert parse_memory("2G") == 2 * 10**9
    assert parse_memory("1073741824") == 1073741824
    assert parse_cpu("500m") == 500 and parse_cpu("1.5") == 1500 and parse_cpu("2") == 2000
    with pytest.raises(ValueError):
        parse_memory("8Xi")
