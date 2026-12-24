"""The Ed25519 key a Forge signs cross-Forge requests with, kept in its credential store.

The key is a credential of this Forge (owner ``forge``, its Guild instance id, name
``peer-signing-key``) in the store it already configures (``credential_store``), so no
person creates, copies or sees it. The first start with ``guild.peering.enabled`` makes
it; later starts read the same one, under the credential lock so two Forge processes
store one key. A store that fails, or a stored value that is not an Ed25519 key, stops
Forge with the reason. Deleting the credential rotates the key on the next start.
"""

from __future__ import annotations

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from niuu.domain.models import SecretType
from niuu.ports.credentials import CredentialRefreshLockPort, CredentialStorePort

OWNER_TYPE = "forge"
CREDENTIAL_NAME = "peer-signing-key"


class ForgePeerKeyError(RuntimeError):
    """This Forge's stored signing key cannot be used."""


def _loaded(forge_id: str, data: dict[str, str]) -> Ed25519PrivateKey:
    where = f"credential {OWNER_TYPE}/{forge_id}/{CREDENTIAL_NAME}"
    try:
        key = serialization.load_pem_private_key(data["private_key"].encode(), password=None)
    except (KeyError, ValueError, TypeError) as exc:
        raise ForgePeerKeyError(
            f"The {where} holds no private key; delete it to have a new one made"
        ) from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise ForgePeerKeyError(f"The {where} is not an Ed25519 key")
    return key


class ForgePeerKeyService:
    """Reads this Forge's signing key, making it once if the store holds none."""

    def __init__(self, store: CredentialStorePort, lock: CredentialRefreshLockPort) -> None:
        self._store = store
        self._lock = lock

    async def ensure(self, forge_id: str) -> Ed25519PrivateKey:
        async with self._lock.hold(OWNER_TYPE, forge_id, CREDENTIAL_NAME):
            data = await self._store.get_value(OWNER_TYPE, forge_id, CREDENTIAL_NAME)
            if data is not None:
                return _loaded(forge_id, data)
            made = Ed25519PrivateKey.generate().private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
            await self._store.store(
                OWNER_TYPE,
                forge_id,
                CREDENTIAL_NAME,
                SecretType.GENERIC,
                {"private_key": made.decode()},
                metadata={"purpose": "Signs this Forge's requests to other Forges"},
            )
            stored = await self._store.get_value(OWNER_TYPE, forge_id, CREDENTIAL_NAME)
            if stored is None:
                raise ForgePeerKeyError(
                    f"The credential store accepted {OWNER_TYPE}/{forge_id}/{CREDENTIAL_NAME} "
                    "but returns nothing for it; check credential_store"
                )
            return _loaded(forge_id, stored)
