"""Guards for CLI runtime container tool versions."""

import json
import re
from pathlib import Path

from volundr.adapters.outbound.host_session_programs import FALLBACK_TOOLS

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_json(path: str) -> dict:
    return json.loads((REPO_ROOT / path).read_text())


def test_skuld_and_devrunner_pin_same_cli_versions() -> None:
    """Skuld broker and devrunner shell must expose the same Codex CLI."""
    package_paths = [
        "containers/skuld/npm-tools/package.json",
        "containers/devrunner/npm-tools/package.json",
    ]

    versions = [_load_json(path)["dependencies"] for path in package_paths]
    assert versions[0] == versions[1]


def test_devrunner_lockfile_resolves_codex_version() -> None:
    """The checked-in npm lockfile must match the devrunner Codex pin."""
    codex_version = _load_json("containers/devrunner/npm-tools/package.json")["dependencies"][
        "@openai/codex"
    ]
    package_lock = _load_json("containers/devrunner/npm-tools/package-lock.json")
    codex_package = package_lock["packages"]["node_modules/@openai/codex"]

    assert codex_package["version"] == codex_version
    assert f"codex-{codex_version}.tgz" in codex_package["resolved"]


def test_cli_runtime_images_install_vim() -> None:
    """Interactive session containers should include a real vim binary."""
    dockerfile_paths = [
        "containers/skuld/Dockerfile",
        "containers/devrunner/Dockerfile",
    ]

    for dockerfile_path in dockerfile_paths:
        dockerfile = (REPO_ROOT / dockerfile_path).read_text()
        assert "    vim \\\n" in dockerfile


def test_openshell_runtime_images_install_iproute2() -> None:
    """OpenShell's VM driver requires an ip binary during rootfs preparation."""
    dockerfile = (REPO_ROOT / "containers/skuld/Dockerfile").read_text()
    assert "iproute2" in dockerfile


def test_openshell_image_installs_locked_agent_clis() -> None:
    """OpenShell sandboxes must not inherit stale CLIs from the base image."""
    dockerfile = (REPO_ROOT / "containers/openshell/Dockerfile").read_text()

    assert "COPY containers/skuld/npm-tools/package.json" in dockerfile
    assert "npm ci --omit=dev" in dockerfile
    assert "mv /opt/skuld-tools/node_modules/@openai /usr/lib/node_modules/@openai" in dockerfile
    assert "/usr/lib/node_modules/@openai/codex/bin/codex.js /usr/local/bin/codex" in dockerfile
    for cli in ("claude", "opencode", "grok"):
        assert f"node_modules/.bin/{cli} /usr/local/bin/{cli}" in dockerfile


def test_openshell_image_installs_the_otel_extra() -> None:
    """A session that enables observability fails at startup without the otel extra."""
    dockerfile = (REPO_ROOT / "containers/openshell/Dockerfile").read_text()
    syncs = [line for line in dockerfile.splitlines() if line.startswith("RUN uv sync ")]

    assert syncs
    for sync in syncs:
        assert "--extra otel" in sync


def test_cli_runtime_images_install_bubblewrap() -> None:
    """Codex expects bwrap on PATH; the build must fail if it goes missing."""
    for dockerfile_path in ("containers/skuld/Dockerfile", "containers/devrunner/Dockerfile"):
        dockerfile = (REPO_ROOT / dockerfile_path).read_text()
        assert "    bubblewrap \\\n" in dockerfile
        assert "&& bwrap --version" in dockerfile


def test_session_images_install_the_mesh_k8s_discovery_extra() -> None:
    """The skuld chart's cluster mesh discovers peers by listing pods with the kubernetes
    package; a session image without it never becomes ready once its mesh is on."""
    for dockerfile_path in ("containers/skuld/Dockerfile", "containers/openshell/Dockerfile"):
        dockerfile = (REPO_ROOT / dockerfile_path).read_text()
        syncs = [line for line in dockerfile.splitlines() if line.startswith("RUN uv sync ")]
        assert syncs, dockerfile_path
        for sync in syncs:
            assert "--extra mesh-k8s" in sync, dockerfile_path


def _one(pattern: str, text: str, where: str) -> str:
    found = set(re.findall(pattern, text))
    assert len(found) == 1, f"{where}: {pattern} matched {sorted(found)}"
    return found.pop()


def test_the_mac_bundle_builds_gh_and_glab_as_the_skuld_image_does() -> None:
    """Mac and Linux sessions carry the same gh and glab, built from the same pinned source
    with the same Go: a bump of one that misses the other leaves a platform unpatched."""
    dockerfile = (REPO_ROOT / "containers/skuld/Dockerfile").read_text()
    bundle = (REPO_ROOT / "containers/skuld-darwin/build-bundle.sh").read_text()
    linux = {
        "GO_VERSION": _one(r"golang:([\d.]+)-alpine", dockerfile, "Dockerfile"),
        "GH_VERSION": _one(r"refs/tags/v([\d.]+)\.tar\.gz", dockerfile, "Dockerfile"),
        "GH_SHA256": _one(r'"([0-9a-f]{64})  /tmp/gh\.tar\.gz"', dockerfile, "Dockerfile"),
        "GH_BUILD_DATE": _one(r"internal/build\.Date=([\d-]+)", dockerfile, "Dockerfile"),
        "GLAB_VERSION": _one(r"ARG GLAB_VERSION=([\d.]+)", dockerfile, "Dockerfile"),
    }
    mac = {name: _one(rf"(?m)^{name}=(\S+)$", bundle, "build-bundle.sh") for name in linux}

    assert mac == linux
    assert "GOTOOLCHAIN=local" in bundle


def test_the_mac_bundle_checks_every_fallback_tool() -> None:
    """A host session's PATH ends with the bundle's fallback/ (FALLBACK_TOOLS); the build
    runs every entry of that list from fallback/, so a tool added to it cannot be missing
    from the Mac bundle."""
    bundle = (REPO_ROOT / "containers/skuld-darwin/build-bundle.sh").read_text()

    assert "import FALLBACK_TOOLS" in bundle
    assert 'echo "fallback/$t"' in bundle
    assert {"gh", "glab"} <= set(FALLBACK_TOOLS)
    assert 'install -m 0755 "$WORK/go-out/gh" "$WORK/go-out/glab" "$B/fallback/"' in bundle


def test_skuld_image_installs_the_pinned_antigravity_cli() -> None:
    """Gemini sessions and the Google sign-in both run `agy` from the Skuld image."""
    dockerfile = (REPO_ROOT / "containers/skuld/Dockerfile").read_text()
    install = (REPO_ROOT / "containers/skuld/install-agy.sh").read_text()

    assert 'RUN sh /tmp/install-agy.sh "$TARGETARCH"' in dockerfile
    assert "&& agy --version" in dockerfile
    # Pinned and verified, never Google's profile-editing installer or a moving manifest.
    assert "sha512sum --check" in install
    assert "install.sh" not in install.split("set -eu", 1)[1]
    assert "/manifests/" not in install.split("set -eu", 1)[1]
    for architecture in ("amd64)", "arm64)"):
        assert architecture in install
