"""Every build that ships niuu carries the Ledger API contract (one source: contracts/)."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
WHEEL_IMAGES = ("agent", "niuu", "openshell", "skuld")


def test_wheel_force_includes_the_contract() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    include = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    assert include["contracts/ledger-api/v1"] == "niuu/ledger_api/_contract/v1"


@pytest.mark.parametrize("image", WHEEL_IMAGES)
def test_wheel_images_copy_the_contract(image: str) -> None:
    dockerfile = (ROOT / "containers" / image / "Dockerfile").read_text()
    assert "COPY contracts/ledger-api/ /app/contracts/ledger-api/" in dockerfile


def test_docker_context_keeps_the_contract() -> None:
    ignored = (ROOT / ".dockerignore").read_text().splitlines()
    assert not any(
        line.strip().rstrip("/") in {"contracts", "contracts/ledger-api"} for line in ignored
    )


def test_binary_maps_the_contract_to_the_wheel_layout() -> None:
    from cli.build import DATA_FILE_MAPPINGS

    mapped = {str(source.relative_to(ROOT)): dest for source, dest in DATA_FILE_MAPPINGS}
    assert mapped["contracts/ledger-api/v1/*.json"] == "niuu/ledger_api/_contract/v1/"
    assert (
        mapped["contracts/ledger-api/v1/schemas/*.json"] == "niuu/ledger_api/_contract/v1/schemas/"
    )
