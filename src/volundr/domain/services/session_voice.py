"""Minting a session's realtime voice credential from its owner's own provider key.

The owner's API key for each realtime provider lives in Forge's credential store, never
in the session pod. A session's broker asks Forge (with its ``forge_session``
credential) for a short-lived provider credential; this service reads the owner's key
for the provider the call asked for and has that provider's minter mint with it.

The key is the owner's user credential named in ``voice.providers.<p>.credential_name``.
When that is not stored, the owner's own enabled ``ai_provider`` connection for the same
provider (its integration's ``model_vendor``, e.g. the xAI connection that Grok sessions
use) is read instead, from that connection's own credential. A provider that is not
configured, or whose key is in neither place, is an error that names the places checked and
says how to fix it. No other provider is ever tried in its place.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass

from niuu.domain.models import IntegrationConnection, IntegrationType, credential_owner
from niuu.ports.integrations import IntegrationRepository
from volundr.domain.ports import CredentialStorePort
from volundr.ports.realtime_voice import RealtimeCredential, RealtimeCredentialMinterPort

logger = logging.getLogger(__name__)

#: The credential owner type the owner's provider keys are stored under.
USER_OWNER_TYPE = "user"


class UnknownVoiceProviderError(LookupError):
    """The call asked for a realtime provider this Forge is not configured for."""


class VoiceProviderKeyMissingError(LookupError):
    """The owner has not stored the API key for the provider the call asked for."""


@dataclass(frozen=True)
class VoiceProviderBinding:
    """One configured provider: its minter and where the owner's key is stored."""

    minter: RealtimeCredentialMinterPort
    #: The owner's stored credential (owner type ``user``) holding the key.
    credential_name: str
    #: The field of that credential holding the key.
    credential_key: str


class SessionVoiceCredentialService:
    """Mint a realtime credential for a session's owner through the owner's own key."""

    def __init__(
        self,
        credential_store: CredentialStorePort,
        providers: Mapping[str, VoiceProviderBinding],
        *,
        integrations: IntegrationRepository | None = None,
        integration_vendors: Mapping[str, str] | None = None,
    ) -> None:
        """``integrations`` and ``integration_vendors`` (integration slug -> model vendor,
        for the ``ai_provider`` definitions) let the owner's connection stand in for the
        configured credential; without them only the configured credential is read."""
        self._store = credential_store
        self._providers = dict(providers)
        self._integrations = integrations
        self._vendors = dict(integration_vendors or {})

    @property
    def provider_names(self) -> tuple[str, ...]:
        return tuple(sorted(self._providers))

    async def mint(
        self,
        *,
        owner_id: str,
        provider: str,
        model: str,
        voice: str,
        instructions: str,
        reasoning: str,
    ) -> RealtimeCredential:
        binding = self._providers.get(provider)
        if binding is None:
            raise UnknownVoiceProviderError(
                f"This Forge mints no realtime voice credentials for provider {provider!r}; "
                f"configured providers: {', '.join(self.provider_names) or 'none'} "
                "(voice.providers)"
            )
        api_key = await self._api_key(owner_id, provider, binding)
        credential = await binding.minter.mint(
            api_key=api_key,
            model=model,
            voice=voice,
            instructions=instructions,
            reasoning=reasoning,
        )
        logger.info(
            "Minted a %s realtime voice credential for owner %s (expires_at_ms=%s)",
            provider,
            owner_id,
            credential.expires_at_ms,
        )
        return credential

    async def _api_key(self, owner_id: str, provider: str, binding: VoiceProviderBinding) -> str:
        """The owner's key: the configured credential first, then the owner's own enabled
        ``ai_provider`` connection for this provider. Errors name every place checked."""
        checked: list[str] = []
        configured = f"the user credential {binding.credential_name!r}"
        data = await self._store.get_value(USER_OWNER_TYPE, owner_id, binding.credential_name)
        if data is None:
            checked.append(f"{configured} (not stored)")
        else:
            key = (data.get(binding.credential_key) or "").strip()
            if key:
                return key
            checked.append(f"{configured} (no {binding.credential_key!r} field, or it is empty)")
        key = await self._connection_key(owner_id, provider, binding, checked)
        if key:
            return key
        remedy = (
            f"connect {provider} under Integrations (an ai_provider connection with an API "
            f"key), or store a user credential named {binding.credential_name!r} with field "
            f"{binding.credential_key!r} holding your {provider} API key"
        )
        if data is None and len(checked) == 1:
            # Only the configured credential could be checked: keep the short form.
            raise VoiceProviderKeyMissingError(
                f"No {provider} API key is stored for this session's owner: {remedy}"
            )
        raise VoiceProviderKeyMissingError(
            f"No {provider} API key was found for this session's owner. Checked: "
            f"{'; '.join(checked)}. To fix: {remedy}"
        )

    async def _connection_key(
        self, owner_id: str, provider: str, binding: VoiceProviderBinding, checked: list[str]
    ) -> str | None:
        """The key of the owner's enabled connection for ``provider``, noting each one tried.

        Only the owner's personal connections count (a team's credential is never someone's
        voice key). A connection whose credential holds no API key (a device sign-in) is
        noted and skipped."""
        if self._integrations is None:
            return None
        connections = await self._integrations.list_connections(
            owner_id, IntegrationType.AI_PROVIDER
        )
        candidates: list[IntegrationConnection] = [
            c
            for c in connections
            if c.enabled and not c.project_id and self._vendors.get(c.slug) == provider
        ]
        if not candidates:
            checked.append(f"the owner's enabled {provider} AI provider connections (none)")
            return None
        for connection in sorted(candidates, key=lambda c: (c.created_at, c.id)):
            label = (
                f"the {connection.slug!r} connection's credential {connection.credential_name!r}"
            )
            if not connection.credential_name:
                checked.append(f"{label} (the connection has no credential)")
                continue
            data = await self._store.get_value(
                *credential_owner(connection), connection.credential_name
            )
            key = ((data or {}).get(binding.credential_key) or "").strip()
            if key:
                logger.info(
                    "Voice key for owner %s: the %s connection %s, not the configured credential",
                    owner_id,
                    provider,
                    connection.id,
                )
                return key
            why = "not stored" if data is None else f"no {binding.credential_key!r} field"
            checked.append(f"{label} ({why})")
        return None
