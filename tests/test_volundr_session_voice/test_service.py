"""SessionVoiceCredentialService: the owner's own key, the configured provider, loud errors."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from niuu.domain.models import IntegrationConnection, IntegrationType, project_owner_id
from volundr.domain.services.session_voice import (
    SessionVoiceCredentialService,
    UnknownVoiceProviderError,
    VoiceProviderBinding,
    VoiceProviderKeyMissingError,
)
from volundr.ports.realtime_voice import (
    RealtimeCredential,
    RealtimeCredentialError,
    RealtimeCredentialMinterPort,
)


class FakeStore:
    """Only ``get_value`` is read by the service."""

    def __init__(self, values: dict[tuple[str, str, str], dict[str, str]] | None = None) -> None:
        self.values = values or {}
        self.reads: list[tuple[str, str, str]] = []

    async def get_value(self, owner_type: str, owner_id: str, name: str) -> dict[str, str] | None:
        self.reads.append((owner_type, owner_id, name))
        return self.values.get((owner_type, owner_id, name))


class FakeMinter(RealtimeCredentialMinterPort):
    provider = "fake"

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def mint(self, **kwargs: Any) -> RealtimeCredential:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return RealtimeCredential(token="tok", expires_at_ms=5, model="m", session_bound=True)


def _service(
    store: FakeStore, openai: FakeMinter, xai: FakeMinter | None = None
) -> SessionVoiceCredentialService:
    providers = {"openai": VoiceProviderBinding(openai, "openai-realtime", "api_key")}
    if xai is not None:
        providers["xai"] = VoiceProviderBinding(xai, "xai-realtime", "key")
    return SessionVoiceCredentialService(store, providers)  # type: ignore[arg-type]


async def _mint(service: SessionVoiceCredentialService, provider: str = "openai") -> Any:
    return await service.mint(
        owner_id="owner-1",
        provider=provider,
        model="gpt-realtime",
        voice="marin",
        instructions="Be brief.",
        reasoning="low",
    )


async def test_mints_with_the_owners_own_key() -> None:
    store = FakeStore({("user", "owner-1", "openai-realtime"): {"api_key": "  sk-owner \n"}})
    minter = FakeMinter()
    service = _service(store, minter)
    credential = await _mint(service)
    assert credential.token == "tok"
    assert service.provider_names == ("openai",)
    assert store.reads == [("user", "owner-1", "openai-realtime")]
    assert minter.calls == [
        {
            "api_key": "sk-owner",
            "model": "gpt-realtime",
            "voice": "marin",
            "instructions": "Be brief.",
            "reasoning": "low",
        }
    ]


async def test_uses_the_providers_own_credential_and_field() -> None:
    store = FakeStore(
        {
            ("user", "owner-1", "openai-realtime"): {"api_key": "sk-openai"},
            ("user", "owner-1", "xai-realtime"): {"key": "xai-key"},
        }
    )
    openai, xai = FakeMinter(), FakeMinter()
    await _mint(_service(store, openai, xai), "xai")
    assert openai.calls == []
    assert xai.calls[0]["api_key"] == "xai-key"


async def test_an_unconfigured_provider_is_refused_and_never_substituted() -> None:
    store = FakeStore({("user", "owner-1", "openai-realtime"): {"api_key": "sk"}})
    minter = FakeMinter()
    service = _service(store, minter)
    with pytest.raises(UnknownVoiceProviderError) as raised:
        await _mint(service, "gemini")
    assert "'gemini'" in str(raised.value)
    assert "configured providers: openai" in str(raised.value)
    assert minter.calls == []
    assert store.reads == []


async def test_no_configured_provider_says_none() -> None:
    service = SessionVoiceCredentialService(FakeStore(), {})  # type: ignore[arg-type]
    with pytest.raises(UnknownVoiceProviderError, match="configured providers: none"):
        await _mint(service)


async def test_a_missing_credential_names_the_remedy_and_does_not_mint() -> None:
    minter = FakeMinter()
    with pytest.raises(VoiceProviderKeyMissingError) as raised:
        await _mint(_service(FakeStore(), minter))
    assert "store a user credential named 'openai-realtime' with field 'api_key'" in str(
        raised.value
    )
    assert minter.calls == []


@pytest.mark.parametrize("data", [{}, {"other": "x"}, {"api_key": ""}, {"api_key": "   "}])
async def test_a_credential_without_the_field_or_with_an_empty_value_is_refused(
    data: dict[str, str],
) -> None:
    store = FakeStore({("user", "owner-1", "openai-realtime"): data})
    minter = FakeMinter()
    with pytest.raises(VoiceProviderKeyMissingError, match="no 'api_key' field"):
        await _mint(_service(store, minter))
    assert minter.calls == []


async def test_a_provider_failure_propagates() -> None:
    store = FakeStore({("user", "owner-1", "openai-realtime"): {"api_key": "sk"}})
    minter = FakeMinter(RealtimeCredentialError("openai realtime mint returned HTTP 401"))
    with pytest.raises(RealtimeCredentialError, match="HTTP 401"):
        await _mint(_service(store, minter))


# ------------------------------------------- the owner's own AI provider connection


class FakeIntegrations:
    """Only ``list_connections`` is read by the service."""

    def __init__(self, connections: list[IntegrationConnection]) -> None:
        self.connections = connections
        self.asked: list[tuple[str, IntegrationType | None]] = []

    async def list_connections(
        self, owner_id: str, integration_type: IntegrationType | None = None
    ) -> list[IntegrationConnection]:
        self.asked.append((owner_id, integration_type))
        return [
            c
            for c in self.connections
            if c.owner_id == owner_id
            and (integration_type is None or c.integration_type == integration_type)
        ]


def _connection(
    slug: str = "xai",
    credential: str = "my-voice",
    *,
    enabled: bool = True,
    owner: str = "owner-1",
    project: str | None = None,
    day: int = 1,
) -> IntegrationConnection:
    return IntegrationConnection(
        id=f"{slug}-{credential}-{day}",
        owner_id=project_owner_id(project) if project else owner,
        integration_type=IntegrationType.AI_PROVIDER,
        adapter="",
        credential_name=credential,
        config={},
        enabled=enabled,
        created_at=datetime(2026, 1, day, tzinfo=UTC),
        updated_at=datetime(2026, 1, day, tzinfo=UTC),
        slug=slug,
        project_id=project,
    )


VENDORS = {"xai": "xai", "grok-build": "xai", "openai": "openai", "anthropic": "anthropic"}


def _with_connections(
    store: FakeStore, minter: FakeMinter, *connections: IntegrationConnection
) -> SessionVoiceCredentialService:
    return SessionVoiceCredentialService(
        store,  # type: ignore[arg-type]
        {"xai": VoiceProviderBinding(minter, "xai", "api_key")},
        integrations=FakeIntegrations(list(connections)),  # type: ignore[arg-type]
        integration_vendors=VENDORS,
    )


async def test_the_owners_ai_provider_connection_is_used_when_the_configured_name_is_absent() -> (
    None
):
    store = FakeStore({("user", "owner-1", "my-voice"): {"api_key": " xai-conn "}})
    minter = FakeMinter()
    await _mint(_with_connections(store, minter, _connection()), "xai")
    assert minter.calls[0]["api_key"] == "xai-conn"
    assert store.reads == [("user", "owner-1", "xai"), ("user", "owner-1", "my-voice")]


async def test_the_configured_credential_is_still_the_first_choice() -> None:
    store = FakeStore(
        {
            ("user", "owner-1", "xai"): {"api_key": "configured"},
            ("user", "owner-1", "my-voice"): {"api_key": "from-connection"},
        }
    )
    minter = FakeMinter()
    await _mint(_with_connections(store, minter, _connection()), "xai")
    assert minter.calls[0]["api_key"] == "configured"
    assert store.reads == [("user", "owner-1", "xai")]


async def test_an_empty_configured_credential_falls_through_to_the_connection() -> None:
    store = FakeStore(
        {
            ("user", "owner-1", "xai"): {"api_key": "  "},
            ("user", "owner-1", "my-voice"): {"api_key": "from-connection"},
        }
    )
    minter = FakeMinter()
    await _mint(_with_connections(store, minter, _connection()), "xai")
    assert minter.calls[0]["api_key"] == "from-connection"


async def test_only_enabled_personal_connections_of_the_same_vendor_count() -> None:
    store = FakeStore(
        {
            ("user", "owner-1", "off"): {"api_key": "disabled"},
            ("user", "owner-1", "oai"): {"api_key": "wrong-vendor"},
            ("user", "owner-2", "other"): {"api_key": "someone-else"},
            ("project", "p1", "team"): {"api_key": "team"},
            ("user", "owner-1", "mine"): {"api_key": "right"},
        }
    )
    minter = FakeMinter()
    service = _with_connections(
        store,
        minter,
        _connection(credential="off", enabled=False, day=1),
        _connection(slug="openai", credential="oai", day=2),
        _connection(credential="other", owner="owner-2", day=3),
        _connection(credential="team", project="p1", day=4),
        _connection(credential="mine", day=5),
    )
    await _mint(service, "xai")
    assert minter.calls[0]["api_key"] == "right"
    assert ("user", "owner-1", "off") not in store.reads
    assert ("project", "p1", "team") not in store.reads


async def test_the_oldest_connection_with_a_key_wins_and_a_sign_in_one_is_skipped() -> None:
    store = FakeStore(
        {
            ("user", "owner-1", "grok-credentials"): {"auth.json": "{}"},
            ("user", "owner-1", "first"): {"api_key": "first-key"},
            ("user", "owner-1", "second"): {"api_key": "second-key"},
        }
    )
    minter = FakeMinter()
    service = _with_connections(
        store,
        minter,
        _connection(credential="second", day=3),
        _connection(credential="first", day=2),
        _connection(slug="grok-build", credential="grok-credentials", day=1),
    )
    await _mint(service, "xai")
    assert minter.calls[0]["api_key"] == "first-key"


async def test_the_error_names_every_place_checked_and_the_remedy() -> None:
    store = FakeStore({("user", "owner-1", "my-voice"): {"other": "x"}})
    minter = FakeMinter()
    service = _with_connections(store, minter, _connection())
    with pytest.raises(VoiceProviderKeyMissingError) as raised:
        await _mint(service, "xai")
    message = str(raised.value)
    assert "the user credential 'xai' (not stored)" in message
    assert "the 'xai' connection's credential 'my-voice' (no 'api_key' field)" in message
    assert "connect xai under Integrations" in message
    assert "named 'xai' with field 'api_key'" in message
    assert minter.calls == []


async def test_no_connection_is_said_so() -> None:
    minter = FakeMinter()
    with pytest.raises(VoiceProviderKeyMissingError) as raised:
        await _mint(_with_connections(FakeStore(), minter), "xai")
    assert "enabled xai AI provider connections (none)" in str(raised.value)
    assert "the user credential 'xai' (not stored)" in str(raised.value)


async def test_a_connection_whose_credential_is_gone_is_named() -> None:
    minter = FakeMinter()
    with pytest.raises(VoiceProviderKeyMissingError) as raised:
        await _mint(_with_connections(FakeStore(), minter, _connection()), "xai")
    assert "'my-voice' (not stored)" in str(raised.value)


async def test_without_the_integration_lookup_only_the_configured_credential_is_read() -> None:
    store = FakeStore({("user", "owner-1", "my-voice"): {"api_key": "ignored"}})
    service = SessionVoiceCredentialService(
        store,  # type: ignore[arg-type]
        {"xai": VoiceProviderBinding(FakeMinter(), "xai", "api_key")},
    )
    with pytest.raises(VoiceProviderKeyMissingError):
        await _mint(service, "xai")
    assert store.reads == [("user", "owner-1", "xai")]
