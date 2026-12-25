"""The volundr chart's thumbnail renderer: a pod with nothing worth taking."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

CHART_DIR = Path(__file__).parent.parent.parent / "charts" / "volundr"
ON = "notificationThumbnails.renderer.enabled=true"
NAME = "test-volundr-thumbnails"

pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="Helm is required")


def _documents(*sets: str) -> dict[tuple[str, str], dict]:
    args = [arg for value in ("bifrost.url=http://bifrost.test", *sets) for arg in ("--set", value)]
    output = subprocess.check_output(["helm", "template", "test", str(CHART_DIR), *args])
    return {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(output) if d}


def _thumbnails(docs: dict[tuple[str, str], dict]) -> dict:
    config = yaml.safe_load(docs["ConfigMap", "test-volundr"]["data"]["config.yaml"])
    return config["notifications"]["attachments"]["thumbnails"]


def test_off_renders_inside_volundr():
    docs = _documents()
    assert not [name for _, name in docs if name == NAME]
    assert _thumbnails(docs) == {"kwargs": {"work_dir": "/tmp/notification-thumbnails"}}


def test_the_renderer_holds_no_secret_no_token_and_no_way_out():
    docs = _documents(ON)
    pod = docs["Deployment", NAME]["spec"]["template"]["spec"]
    (container,) = pod["containers"]
    assert pod["automountServiceAccountToken"] is False
    assert "serviceAccountName" not in pod
    assert "envFrom" not in container
    assert all("valueFrom" not in env for env in container["env"])
    assert [list(volume) for volume in pod["volumes"]] == [["name", "emptyDir"]]
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    policy = docs["NetworkPolicy", NAME]["spec"]
    assert policy["policyTypes"] == ["Ingress", "Egress"]
    assert policy["egress"] == []


def test_volundr_reaches_it_and_nothing_mistakes_it_for_the_api():
    docs = _documents(ON, "networkPolicy.enabled=true")
    labels = docs["Deployment", NAME]["spec"]["template"]["metadata"]["labels"]
    api_labels = docs["Deployment", "test-volundr"]["spec"]["template"]["metadata"]["labels"]
    policy = docs["NetworkPolicy", NAME]["spec"]
    assert policy["podSelector"]["matchLabels"].items() <= labels.items()
    allowed = policy["ingress"][0]["from"][0]["podSelector"]["matchLabels"]
    assert allowed.items() <= api_labels.items()
    assert not docs["Service", "test-volundr"]["spec"]["selector"].items() <= labels.items()
    port = docs["Service", NAME]["spec"]["ports"][0]["port"]
    assert _thumbnails(docs) == {
        "adapter": "volundr.adapters.outbound.http_thumbnails.HttpThumbnailRenderer",
        "kwargs": {"url": f"http://{NAME}:{port}"},
    }
    egress = docs["NetworkPolicy", "test-volundr"]["spec"]["egress"]
    assert any(
        rule["ports"][0]["port"] == port
        and rule["to"][0]["podSelector"]["matchLabels"].items() <= labels.items()
        for rule in egress
    )
