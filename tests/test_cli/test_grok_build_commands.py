"""``niuu grok-build models``: the account's catalogue, never a hard-coded list."""

from unittest.mock import AsyncMock, patch

import pytest
import typer
import yaml
from typer.testing import CliRunner

from cli.commands.grok_build import (
    bifrost_entries,
    create_grok_build_commands,
    read_api_key,
)

ENTRIES = [
    {
        "id": "grok-build/gemini-4-neon",
        "name": "Gemini 4 Neon",
        "context_window": 1_000_000,
        "efforts": ["low", "medium", "high"],
        "parameters": {},
    },
    {"id": "grok-build/composer-2.5", "name": "Composer 2.5", "efforts": [], "parameters": {}},
]


def test_key_file_is_read_and_stripped(tmp_path):
    key = tmp_path / "personal.key"
    key.write_text("crsr_test\n")
    assert read_api_key(str(key)) == "crsr_test"


@pytest.mark.parametrize("content", [None, "  \n"])
def test_missing_or_empty_key_file_is_fatal(tmp_path, content):
    key = tmp_path / "personal.key"
    if content is not None:
        key.write_text(content)
    with pytest.raises(typer.BadParameter):
        read_api_key(str(key))


def test_bifrost_entries_bind_the_grok_build_session_type():
    neon, composer = bifrost_entries(ENTRIES, account="work")
    assert neon["id"] == "grok-build/gemini-4-neon"
    assert neon["vendor"] == "grok-build"
    assert neon["session_definition"] == "skuldGrokBuild"
    assert neon["supports_thinking"] is True
    assert "work account" in neon["description"]
    assert "1,000,000-token context" in neon["description"]
    assert composer["supports_thinking"] is False


def test_models_command_prints_bifrost_yaml(tmp_path):
    key = tmp_path / "k"
    key.write_text("crsr_test")
    with patch(
        "cli.commands.grok_build.fetch_catalogue", new=AsyncMock(return_value=ENTRIES)
    ) as fetch:
        result = CliRunner().invoke(
            create_grok_build_commands(),
            ["models", "--key-file", str(key), "--output", "bifrost"],
        )
    assert result.exit_code == 0, result.output
    fetch.assert_awaited_once_with("crsr_test")
    doc = yaml.safe_load(result.output)
    assert [m["id"] for m in doc["additional_models"]] == [e["id"] for e in ENTRIES]
    assert "crsr_test" not in result.output


def test_models_command_table(tmp_path):
    key = tmp_path / "k"
    key.write_text("crsr_test")
    with patch("cli.commands.grok_build.fetch_catalogue", new=AsyncMock(return_value=ENTRIES)):
        result = CliRunner().invoke(
            create_grok_build_commands(), ["models", "--key-file", str(key)]
        )
    assert result.exit_code == 0, result.output
    assert "grok-build/gemini-4-neon\tGemini 4 Neon\tlow/medium/high" in result.output


def test_unknown_output_is_rejected(tmp_path):
    key = tmp_path / "k"
    key.write_text("crsr_test")
    result = CliRunner().invoke(
        create_grok_build_commands(), ["models", "--key-file", str(key), "--output", "json"]
    )
    assert result.exit_code != 0
