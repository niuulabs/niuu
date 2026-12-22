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


def test_cli_reference_names_every_option() -> None:
    """docs/site is generated (scripts/generate_cli_docs.py): rerun it when an option changes."""
    import typer
    from typer.main import get_command

    from cli.commands.ledger import create_ledger_commands

    page = (ROOT / "docs/site/reference/cli-niuu.md").read_text()
    section = page.split("`niuu ledger conformance`\n", 1)[1].split("\n#", 1)[0]
    niuu = typer.Typer()
    niuu.add_typer(create_ledger_commands(), name="ledger")  # as cli.app does
    options = get_command(niuu).commands["ledger"].commands["conformance"].params
    assert len(options) > 5
    missing = [o.opts[0] for o in options if f"`{o.opts[0]}`" not in section]
    assert missing == []
