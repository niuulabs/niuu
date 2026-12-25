from __future__ import annotations

import os
import subprocess
from pathlib import Path

from skuld.transports.tool_shims import ensure_codex_tool_shims


def test_ensure_codex_tool_shims_creates_tracker_bridge_without_mimir(tmp_path: Path) -> None:
    bin_dir, env = ensure_codex_tool_shims(str(tmp_path))

    assert bin_dir is not None
    assert (bin_dir / "tracker_issue").exists()
    assert "RAVN_WORKSPACE_DIR" in env
    assert env["UV_CACHE_DIR"].endswith(".skuld-tools/.uv-cache")
    assert "RAVN_MIMIR_PATH" not in env
    tracker_script = (bin_dir / "tracker_issue").read_text(encoding="utf-8")
    assert "-m tracker.bridge" in tracker_script
    assert "Bearer" not in tracker_script


_MIMIR_RAVN_CONFIG = """
mimir:
  registry_refs:
    - mount_name: mimir-yggdrasil
      url: https://mimir.example.test/api/v1
"""


def test_ensure_codex_tool_shims_adds_tracker_and_mimir_bridges(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = tmp_path / "ravn.yaml"
    config_path.write_text(_MIMIR_RAVN_CONFIG, encoding="utf-8")
    monkeypatch.setenv("RAVN_CONFIG", str(config_path))

    bin_dir, env = ensure_codex_tool_shims(str(tmp_path / "workspace"))

    assert bin_dir is not None
    assert (bin_dir / "tracker_issue").exists()
    assert (bin_dir / "mimir_publish_artifact").exists()
    assert (bin_dir / "mimir_publish_files").exists()
    assert "RAVN_MIMIR_PATH" not in env
    assert "RAVN_MIMIR_NAME" not in env
    mimir_script = (bin_dir / "mimir_publish_files").read_text(encoding="utf-8")
    assert "PYTHONPATH=" in mimir_script
    assert "UV_CACHE_DIR=" in mimir_script
    assert "-m mimir.bridge publish-files" in mimir_script
    artifact_script = (bin_dir / "mimir_publish_artifact").read_text(encoding="utf-8")
    assert "-m mimir.bridge publish-artifact" in artifact_script


def test_ensure_codex_tool_shims_has_no_mimir_related_bridge(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = tmp_path / "ravn.yaml"
    config_path.write_text(_MIMIR_RAVN_CONFIG, encoding="utf-8")
    monkeypatch.setenv("RAVN_CONFIG", str(config_path))

    bin_dir, _ = ensure_codex_tool_shims(str(tmp_path / "workspace"))

    assert bin_dir is not None
    assert not (bin_dir / "mimir_related").exists()


def test_ensure_codex_tool_shims_describe_each_mimir_command(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = tmp_path / "ravn.yaml"
    config_path.write_text(_MIMIR_RAVN_CONFIG, encoding="utf-8")
    monkeypatch.setenv("RAVN_CONFIG", str(config_path))

    bin_dir, _ = ensure_codex_tool_shims(str(tmp_path / "workspace"))

    assert bin_dir is not None
    for name in (
        "mimir_ingest",
        "mimir_search",
        "mimir_read",
        "mimir_read_source",
        "mimir_write",
        "mimir_publish_artifact",
        "mimir_publish_files",
        "mimir_list",
    ):
        script = (bin_dir / name).read_text(encoding="utf-8")
        assert f"# {name}:" in script


def test_ensure_codex_tool_shims_skips_mimir_bridges_without_mimir_config(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.delenv("RAVN_CONFIG", raising=False)

    bin_dir, _ = ensure_codex_tool_shims(str(tmp_path / "workspace"))

    assert bin_dir is not None
    assert not (bin_dir / "mimir_search").exists()


def test_ensure_codex_tool_shims_bakes_ravn_config_when_available(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("RAVN_CONFIG", "/tmp/ravn-config.yaml")

    bin_dir, env = ensure_codex_tool_shims(str(tmp_path))

    assert bin_dir is not None
    assert env["RAVN_CONFIG"] == "/tmp/ravn-config.yaml"
    assert "RAVN_CONFIG=" not in (bin_dir / "tracker_issue").read_text()
    tracker_script = (bin_dir / "tracker_issue").read_text(encoding="utf-8")
    assert "-m tracker.bridge" in tracker_script


def test_ensure_codex_tool_shims_adds_mimir_bridges_for_dynamic_ravn_mount(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = tmp_path / "ravn.yaml"
    config_path.write_text(
        """
mimir:
  registry_refs:
    - mount_name: mimir-yggdrasil
      url: https://mimir.example.test/api/v1
  bindings:
    - target_id: tool-builder
      resource_node_id: capability-memory
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("RAVN_CONFIG", str(config_path))

    bin_dir, env = ensure_codex_tool_shims(str(tmp_path / "workspace"))

    assert bin_dir is not None
    assert (bin_dir / "mimir_write").exists()
    assert (bin_dir / "mimir_read").exists()
    assert env["RAVN_CONFIG"] == str(config_path)
    assert "RAVN_MIMIR_PATH" not in env


def test_shims_run_installed_modules_without_uv(tmp_path: Path, monkeypatch) -> None:
    config_path = tmp_path / "ravn.yaml"
    config_path.write_text(_MIMIR_RAVN_CONFIG, encoding="utf-8")
    monkeypatch.setenv("RAVN_CONFIG", str(config_path))
    bin_dir, env = ensure_codex_tool_shims(str(tmp_path / "workspace"))
    assert bin_dir is not None
    for name in ("tracker_issue", "mimir_search"):
        result = subprocess.run(
            [str(bin_dir / name), "--help"],
            env={**os.environ, **env, "PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        assert "usage:" in result.stdout


def test_forge_describe_shim_is_installed_and_validates_its_arguments(tmp_path: Path) -> None:
    bin_dir, _ = ensure_codex_tool_shims(str(tmp_path / "ws"))
    shim = bin_dir / "forge-describe"
    assert shim.stat().st_mode & 0o111
    base = {"PATH": "/usr/bin:/bin"}

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(shim), *args], env=base, capture_output=True, text=True, timeout=30
        )

    assert run().returncode == 2
    assert run("--help").returncode == 0
    assert run("--short").returncode == 2
    assert run("stray").returncode == 2
    both = run("--long", "a", "--long-file", str(tmp_path / "x"))
    assert both.returncode == 2 and "not both" in both.stderr
    missing = run("--long-file", str(tmp_path / "absent.md"))
    assert missing.returncode == 2 and "cannot read" in missing.stderr
    unavailable = run("--short=Fixing CI")
    assert unavailable.returncode == 3 and "not available" in unavailable.stderr


def test_forge_icon_shim_is_installed_and_validates_its_arguments(tmp_path: Path) -> None:
    bin_dir, _ = ensure_codex_tool_shims(str(tmp_path / "ws"))
    shim = bin_dir / "forge-icon"
    assert shim.stat().st_mode & 0o111

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(shim), *args],
            env={"PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            timeout=30,
        )

    assert run().returncode == 2
    assert run("a.png", "b.png").returncode == 2
    helped = run("--help")
    assert helped.returncode == 0 and "--clear" in helped.stdout
    bad = run("--bogus")
    assert bad.returncode == 2 and "unexpected option" in bad.stderr
    unavailable = run("icon.png")
    assert unavailable.returncode == 3 and "not available" in unavailable.stderr
    assert run("--clear").returncode == 3
