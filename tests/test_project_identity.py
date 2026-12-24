"""The name a Forge gives itself in project links."""

from __future__ import annotations

from niuu.config_models import GuildMembershipConfig
from volundr.composition_builders import project_identity
from volundr.config import ProjectsConfig, Settings


def _settings(*, instance_id: str = "", guild_id: str = "") -> Settings:
    guild = GuildMembershipConfig()
    if guild_id:
        guild = GuildMembershipConfig(
            url="https://guild.test",
            instance_id=guild_id,
            instance_name="Build",
            instance_slug="build",
        )
    return Settings(projects=ProjectsConfig(instance_id=instance_id), guild=guild)


def _identity(settings: Settings) -> str:
    return project_identity(settings, settings.guild.membership())


def test_a_guild_member_is_named_by_its_guild_id() -> None:
    assert _identity(_settings(guild_id="guild-id")) == "guild-id"


def test_a_configured_name_wins_over_the_guild_id() -> None:
    assert _identity(_settings(instance_id="thor", guild_id="guild-id")) == "thor"


def test_a_forge_with_neither_has_no_configured_name() -> None:
    assert _identity(_settings()) == ""
