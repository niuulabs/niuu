"""The pod managers hand a session's resize to its pod; the others say they cannot."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from tests.conftest import MockPodManager, make_spec
from volundr.adapters.outbound.direct_k8s_pod_manager import DirectK8sPodManager
from volundr.adapters.outbound.flux import FluxPodManager
from volundr.adapters.outbound.k8s_pod_resize import K8sPodResizer
from volundr.domain.models import GitSource, Session, SessionStatus
from volundr.domain.session_resize import (
    ResizeNotSupportedError,
    ResizeRefusedError,
    ResizeRequest,
    ResizeResult,
    ResizeState,
)

RESULT = ResizeResult(state=ResizeState.APPLIED, container="skuld")


def _session(**fields) -> Session:
    return Session(
        id=uuid4(),
        name="worker",
        model="m",
        source=GitSource(repo="github.com/acme/app", branch="main"),
        status=SessionStatus.RUNNING,
        **fields,
    )


def _pod(name: str = "skuld-abc-123", *, deleted: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name, deletion_timestamp="now" if deleted else None)
    )


@pytest.fixture
def resizer():
    with patch.object(K8sPodResizer, "resize", AsyncMock(return_value=RESULT)) as resize:
        yield resize


class TestDirect:
    @pytest.fixture
    def manager(self) -> DirectK8sPodManager:
        return DirectK8sPodManager(namespace="ns", kubeconfig="/k")

    async def test_the_sessions_pod_is_resized_in_its_skuld_container(
        self, manager, resizer
    ) -> None:
        session = _session()
        request = ResizeRequest(memory="8Gi")
        with (
            patch.object(manager, "_ensure_client", AsyncMock()),
            patch.object(manager, "_unit_pod", AsyncMock(return_value=_pod())) as find,
        ):
            assert await manager.resize(session, request) is RESULT
        find.assert_awaited_once_with(f"skuld-{session.id}")
        resizer.assert_awaited_once_with("skuld-abc-123", "skuld", request)

    async def test_a_session_with_no_pod_is_refused(self, manager, resizer) -> None:
        with (
            patch.object(manager, "_ensure_client", AsyncMock()),
            patch.object(manager, "_unit_pod", AsyncMock(return_value=None)),
            pytest.raises(ResizeRefusedError, match="no running pod"),
        ):
            await manager.resize(_session(), ResizeRequest(memory="8Gi"))
        resizer.assert_not_awaited()

    async def test_a_member_of_a_unit_is_not_supported(self, manager, resizer) -> None:
        member = _session(hosted_by=uuid4(), hosted_port=9001)
        with pytest.raises(ResizeNotSupportedError, match="member of a unit"):
            await manager.resize(member, ResizeRequest(memory="8Gi"))
        resizer.assert_not_awaited()

    def test_the_agent_container_says_it_is_resized_without_a_restart(self, manager) -> None:
        manifest = manager._build_deployment_manifest(_session(), make_spec())
        containers = manifest["spec"]["template"]["spec"]["containers"]
        skuld = next(c for c in containers if c["name"] == "skuld")
        assert skuld["resizePolicy"] == [
            {"resourceName": "cpu", "restartPolicy": "NotRequired"},
            {"resourceName": "memory", "restartPolicy": "NotRequired"},
        ]


class TestFlux:
    @pytest.fixture
    def manager(self) -> FluxPodManager:
        return FluxPodManager(namespace="ns", base_domain="example.test")

    async def test_the_pod_not_the_release_is_resized(self, manager, resizer) -> None:
        session = _session()
        core = MagicMock()
        core.list_namespaced_pod = AsyncMock(
            return_value=SimpleNamespace(items=[_pod("gone", deleted=True), _pod("skuld-x-1")])
        )
        request = ResizeRequest(cpu="2")
        with patch.object(FluxPodManager, "_get_core_api", AsyncMock(return_value=core)):
            assert await manager.resize(session, request) is RESULT
        selector = core.list_namespaced_pod.await_args.kwargs["label_selector"]
        assert selector == f"app.kubernetes.io/instance=skuld-{session.id}"
        resizer.assert_awaited_once_with("skuld-x-1", "skuld", request)

    async def test_a_session_with_no_pod_is_refused(self, manager, resizer) -> None:
        core = MagicMock()
        core.list_namespaced_pod = AsyncMock(return_value=SimpleNamespace(items=[]))
        with (
            patch.object(FluxPodManager, "_get_core_api", AsyncMock(return_value=core)),
            pytest.raises(ResizeRefusedError, match="no running pod"),
        ):
            await manager.resize(_session(), ResizeRequest(memory="8Gi"))

    async def test_a_member_of_a_unit_is_not_supported(self, manager, resizer) -> None:
        with pytest.raises(ResizeNotSupportedError, match="member of a unit"):
            await manager.resize(_session(hosted_by=uuid4()), ResizeRequest(memory="8Gi"))


async def test_a_runtime_with_no_pod_to_resize_names_itself() -> None:
    with pytest.raises(ResizeNotSupportedError) as raised:
        await MockPodManager().resize(_session(), ResizeRequest(memory="8Gi"))
    assert "MockPodManager cannot resize a running session" in str(raised.value)
    assert "Kubernetes pod" in str(raised.value)


async def test_a_placement_hands_the_resize_to_the_runtime_that_hosts_the_session() -> None:
    from volundr.adapters.outbound.placement_pod_manager import PlacementPodManager

    hosting = MagicMock()
    hosting.resize = AsyncMock(return_value=RESULT)
    placement = PlacementPodManager.__new__(PlacementPodManager)
    placement._for = lambda session: hosting  # type: ignore[method-assign]
    session, request = _session(), ResizeRequest(memory="8Gi")
    assert await placement.resize(session, request) is RESULT
    hosting.resize.assert_awaited_once_with(session, request)
