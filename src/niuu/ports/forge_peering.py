"""Ports for cross-Forge requests: who may sign, and which requests were already served."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime

from niuu.domain.forge_peering import TrustedForge
from niuu.domain.models import RegisteredInstance


class ForgeKeyDirectory(ABC):
    """The Forges allowed to sign cross-Forge requests, and their public keys."""

    @abstractmethod
    async def trusted_forge(self, forge_id: str) -> TrustedForge | None:
        """The Forge, or ``None`` when it is unknown, disabled or not allowed to sign.

        Raises :class:`niuu.domain.forge_peering.ForgePeerUnavailableError` when that
        cannot be found out: "could not ask" is never "not allowed", and never "allowed".
        """


class ForgeRequestNonces(ABC):
    """Nonces of signed requests already served, so none is served twice."""

    @abstractmethod
    async def claim(
        self,
        *,
        audience: str,
        signer: str,
        nonce: str,
        expires_at: datetime,
        forget_before: datetime,
    ) -> bool:
        """Record the nonce and return ``True``; ``False`` when it was already recorded.

        ``audience`` is who serves the request (a Forge id, or the Guild), so a Guild and
        a Forge sharing a database each see a relayed request once. Records that expired
        before ``forget_before`` may be dropped; it lies a margin in the past, and the
        caller checks the request's age again after claiming, so a replay arriving as
        its original expires is refused by one or the other.
        """


class ForgeKeyReader(ABC):
    """Reads a Forge's public signing key from the Forge itself."""

    @abstractmethod
    async def read(self, instance: RegisteredInstance) -> str:
        """The base64 Ed25519 public key the Forge at ``instance.base_url`` publishes.

        Raises :class:`niuu.domain.forge_peering.ForgePeerUnavailableError` when it cannot
        be read, naming why.
        """
