"""Skuld settings for Grok Build SDK sessions."""

import pytest
from pydantic import ValidationError

from skuld.config import GrokBuildRuntimeConfig, SkuldSettings


def test_cli_type_selects_the_sdk_transport():
    settings = SkuldSettings(cli_type="grok-build")
    assert settings.transport_adapter == "skuld.transports.grok_build.GrokBuildSDKTransport"


def test_key_file_fills_an_empty_key(tmp_path):
    key = tmp_path / "work.key"
    key.write_text("crsr_work\n")
    assert GrokBuildRuntimeConfig(api_key_file=str(key)).api_key == "crsr_work"


def test_explicit_key_wins_over_the_file(tmp_path):
    config = GrokBuildRuntimeConfig(api_key="crsr_env", api_key_file=str(tmp_path / "absent"))
    assert config.api_key == "crsr_env"


@pytest.mark.parametrize("content", [None, "\n"])
def test_unreadable_or_empty_key_file_is_fatal(tmp_path, content):
    key = tmp_path / "work.key"
    if content is not None:
        key.write_text(content)
    with pytest.raises(ValidationError, match="grok_build.api_key_file"):
        GrokBuildRuntimeConfig(api_key_file=str(key))


def test_no_key_configured_is_allowed_until_a_session_needs_it():
    # The transport refuses to start without a key; the setting itself is optional so
    # Skuld can run other engines on a host that has no Grok Build account.
    assert GrokBuildRuntimeConfig().api_key == ""
