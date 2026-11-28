"""Moving a user's home into a new claim: the copy and the adapter around it."""

from __future__ import annotations

import os
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from volundr.adapters.outbound.k8s_home_migration import (
    ANNOT_HOME_MIGRATED_FROM,
    NO_LEGACY_HOME,
    HomeMigrationError,
    copy_script,
    migrate_home,
    migration_manifest,
    migration_pod_name,
)
from volundr.adapters.outbound.k8s_storage_adapter import K8sStorageAdapter
from volundr.domain.models import LABEL_HOME_CLAIM, LABEL_OWNER

NS = "skuld"
USER = "user-1"
OLD = f"volundr-user-{USER}-home"
NEW = f"volundr-user-{USER}-home-nfs"


class ApiError(Exception):
    def __init__(self, status: int):
        super().__init__(f"({status})")
        self.status = status


def claim(name, *, owner=USER, annotations=None):
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name=name, labels={LABEL_OWNER: owner}, annotations=annotations or {}
        ),
    )


def pod(phase, *, message=None):
    terminated = SimpleNamespace(message=message, reason="Error") if message else None
    return SimpleNamespace(
        metadata=SimpleNamespace(uid="pod-uid"),
        status=SimpleNamespace(
            phase=phase,
            reason=None,
            container_statuses=[SimpleNamespace(state=SimpleNamespace(terminated=terminated))],
        ),
    )


def api_with(claims: dict, pods: list):
    api = AsyncMock()

    async def read_claim(name, namespace):
        if name not in claims:
            raise ApiError(404)
        return claims[name]

    api.read_namespaced_persistent_volume_claim.side_effect = read_claim
    api.read_namespaced_pod.side_effect = pods
    return api


async def run(api, **kwargs):
    await migrate_home(
        api,
        namespace=NS,
        user_id=USER,
        source=OLD,
        target=NEW,
        image="skuld:dev",
        exclude=["tmp"],
        timeout=kwargs.pop("timeout", 30),
        poll_interval=0,
    )


def test_copy_keeps_everything_but_the_excluded_entries(tmp_path):
    src, dst = tmp_path / "from", tmp_path / "to"
    (src / ".claude/projects").mkdir(parents=True)
    (src / ".claude/projects/t.jsonl").write_text("transcript")
    (src / ".zshrc").write_text("zsh")
    (src / "tmp/sessions/old").mkdir(parents=True)
    (src / "tmp/sessions/old/big").write_text("x")
    (src / "..odd").write_text("odd")
    os.symlink(".zshrc", src / ".profile")
    dst.mkdir()
    script = copy_script(["tmp"]).replace("/from", str(src)).replace("/to", str(dst))
    script = script.replace("chown 1000:1000", f"chown {os.getuid()}:{os.getgid()}")
    out = subprocess.run(["sh", "-c", script], check=True, capture_output=True, text=True)
    assert out.stdout.strip() == "copied"
    assert (dst / ".claude/projects/t.jsonl").read_text() == "transcript"
    assert (dst / ".zshrc").read_text() == "zsh"
    assert (dst / "..odd").read_text() == "odd"
    assert os.readlink(dst / ".profile") == ".zshrc"
    assert not (dst / "tmp").exists()


def test_copy_pod_sits_beside_the_old_home_and_reads_it_only():
    manifest = migration_manifest(
        user_id=USER, source=OLD, target=NEW, image="skuld:dev", exclude=["tmp"], deadline=60
    )
    assert manifest["metadata"]["name"] == migration_pod_name(USER)
    assert manifest["metadata"]["labels"][LABEL_HOME_CLAIM] == OLD
    term = manifest["spec"]["affinity"]["podAffinity"][
        "requiredDuringSchedulingIgnoredDuringExecution"
    ]
    assert term[0]["labelSelector"]["matchLabels"] == {LABEL_HOME_CLAIM: OLD}
    volumes = {v["name"]: v["persistentVolumeClaim"] for v in manifest["spec"]["volumes"]}
    assert volumes["from"] == {"claimName": OLD, "readOnly": True}
    assert volumes["to"] == {"claimName": NEW}
    assert manifest["spec"]["activeDeadlineSeconds"] == 60


async def test_copies_then_marks_the_new_claim():
    api = api_with({OLD: claim(OLD), NEW: claim(NEW)}, [pod("Pending"), pod("Succeeded")])
    await run(api)
    api.create_namespaced_pod.assert_awaited_once()
    api.patch_namespaced_persistent_volume_claim.assert_awaited_once_with(
        NEW, NS, {"metadata": {"annotations": {ANNOT_HOME_MIGRATED_FROM: OLD}}}
    )
    api.delete_namespaced_pod.assert_awaited_once()


async def test_an_already_migrated_home_is_not_copied_again():
    api = api_with({NEW: claim(NEW, annotations={ANNOT_HOME_MIGRATED_FROM: OLD})}, [])
    await run(api)
    api.create_namespaced_pod.assert_not_awaited()
    api.patch_namespaced_persistent_volume_claim.assert_not_awaited()


async def test_a_user_without_an_old_home_is_marked_done():
    api = api_with({NEW: claim(NEW)}, [])
    await run(api)
    api.create_namespaced_pod.assert_not_awaited()
    api.patch_namespaced_persistent_volume_claim.assert_awaited_once_with(
        NEW, NS, {"metadata": {"annotations": {ANNOT_HOME_MIGRATED_FROM: NO_LEGACY_HOME}}}
    )


async def test_a_failed_copy_fails_the_launch_with_its_output():
    api = api_with(
        {OLD: claim(OLD), NEW: claim(NEW)},
        [pod("Failed", message="cp: cannot create '/to/x': Permission denied")],
    )
    with pytest.raises(HomeMigrationError, match="Permission denied"):
        await run(api)
    api.patch_namespaced_persistent_volume_claim.assert_not_awaited()
    api.delete_namespaced_pod.assert_awaited_once()


async def test_a_copy_that_does_not_finish_in_time_fails():
    api = api_with({OLD: claim(OLD), NEW: claim(NEW)}, lambda *_: pod("Pending"))
    api.read_namespaced_pod.side_effect = lambda *_: pod("Pending")
    with pytest.raises(HomeMigrationError, match="did not finish"):
        await run(api, timeout=0)
    api.patch_namespaced_persistent_volume_claim.assert_not_awaited()


async def test_another_users_old_claim_is_refused():
    api = api_with({OLD: claim(OLD, owner="someone-else"), NEW: claim(NEW)}, [])
    with pytest.raises(HomeMigrationError, match="not owned"):
        await run(api)
    api.create_namespaced_pod.assert_not_awaited()


async def test_a_concurrent_launch_waits_for_the_running_copy():
    claims = {OLD: claim(OLD), NEW: claim(NEW)}
    api = api_with(claims, None)
    api.create_namespaced_pod.side_effect = ApiError(409)
    reads = iter([pod("Running")])

    async def read_pod(name, namespace):
        try:
            return next(reads)
        except StopIteration:
            # The other launch finished: marked the claim and removed its pod.
            claims[NEW] = claim(NEW, annotations={ANNOT_HOME_MIGRATED_FROM: OLD})
            raise ApiError(404) from None

    api.read_namespaced_pod.side_effect = read_pod
    await run(api)
    api.patch_namespaced_persistent_volume_claim.assert_not_awaited()


class TestAdapterHomeClaims:
    def test_home_claim_suffix_names_the_claim(self):
        adapter = K8sStorageAdapter(home_claim_suffix="home-nfs")
        assert adapter._home_pvc_name(USER) == NEW

    @pytest.mark.parametrize(
        "kwargs, error",
        [
            ({"home_claim_suffix": "Home"}, "not a valid name part"),
            ({"home_claim_suffix": ""}, "must not be empty"),
            ({"home_migrate_from_suffix": "home"}, "must differ"),
            (
                {"home_claim_suffix": "home-nfs", "home_migrate_from_suffix": "home"},
                "needs file_browser_image",
            ),
            (
                {
                    "home_claim_suffix": "home-nfs",
                    "home_migrate_from_suffix": "home",
                    "file_browser_image": "skuld:dev",
                    "home_migration_exclude": ["../etc"],
                },
                "not a plain name",
            ),
        ],
    )
    def test_bad_migration_settings_are_refused(self, kwargs, error):
        with pytest.raises(ValueError, match=error):
            K8sStorageAdapter(**kwargs)
