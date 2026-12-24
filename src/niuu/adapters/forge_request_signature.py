"""Ed25519 signing and verification of cross-Forge requests (LEX-1710, option B)."""

from __future__ import annotations

import base64
import logging
import secrets
import time
from collections.abc import Mapping
from datetime import UTC, datetime

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from pydantic import ValidationError

from niuu.domain.forge_peering import (
    ForgeRequest,
    ForgeRequestAuthError,
    LaunchContext,
    PeerOperation,
    SessionClaim,
    VerifiedForgeRequest,
)
from niuu.domain.node_auth import (
    NODE_ID_HEADER,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    signing_message,
)
from niuu.ports.forge_peering import ForgeKeyDirectory, ForgeRequestNonces

logger = logging.getLogger(__name__)

#: One message for every authentication failure: telling them apart would let a caller
#: probe which Forges exist. The reason is logged by the verifier.
AUTH_FAILED = "Forge request authentication failed"
_NONCE_BYTES = 16


def public_key_text(key: Ed25519PrivateKey) -> str:
    """The base64 of a signing key's raw public half, as Forges publish it."""
    return base64.b64encode(key.public_key().public_bytes_raw()).decode()


class ForgeRequestSigner:
    """Signs requests with one Forge's key, as that Forge."""

    def __init__(self, forge_id: str, private_key: Ed25519PrivateKey) -> None:
        if not forge_id:
            raise ValueError("A Forge signs requests under its Guild instance id")
        self.forge_id = forge_id
        self._key = private_key

    @property
    def public_key(self) -> str:
        return public_key_text(self._key)

    def sign(
        self,
        *,
        path: str,
        target: str,
        session: SessionClaim | None = None,
        request: PeerOperation | None = None,
        launch: LaunchContext | None = None,
    ) -> tuple[dict[str, str], bytes]:
        """The headers and body of one signed request for ``target``."""
        body = (
            ForgeRequest(
                signer=self.forge_id,
                target=target,
                nonce=secrets.token_hex(_NONCE_BYTES),
                session=session,
                request=request,
                launch=launch,
            )
            # Left out when empty, so a Forge that does not know a field is not sent it.
            .model_dump_json(exclude_none=True)
            .encode()
        )
        timestamp = int(time.time() * 1000)
        signature = self._key.sign(signing_message("POST", path, timestamp, body))
        headers = {
            "content-type": "application/json",
            NODE_ID_HEADER: self.forge_id,
            TIMESTAMP_HEADER: str(timestamp),
            SIGNATURE_HEADER: base64.b64encode(signature).decode(),
        }
        return headers, body


class ForgeRequestVerifier:
    """Admits a signed request once: trusted signer, intact, recent, meant for here.

    ``path`` is the logical path requests are signed for, ``audience`` who this verifier
    serves, and ``target`` the ``ForgeRequest.target`` it accepts; ``None`` accepts any,
    for a Guild that relays. Nothing is accepted on a doubt: a directory or nonce store
    that cannot answer raises.
    """

    def __init__(
        self,
        *,
        directory: ForgeKeyDirectory,
        nonces: ForgeRequestNonces,
        path: str,
        audience: str,
        target: str | None,
        max_age_seconds: float,
    ) -> None:
        if max_age_seconds <= 0:
            raise ValueError("guild.peering.signature_max_age_seconds must be positive")
        self._directory = directory
        self._nonces = nonces
        self._path = path
        self._audience = audience
        self._target = target
        self._max_age_ms = max_age_seconds * 1000

    async def verify(self, headers: Mapping[str, str], body: bytes) -> VerifiedForgeRequest:
        signer_id = headers.get(NODE_ID_HEADER, "")
        signature = headers.get(SIGNATURE_HEADER, "")
        stamp = headers.get(TIMESTAMP_HEADER, "")
        if not signer_id or not signature or not (stamp.isascii() and stamp.isdigit()):
            raise self._refused(signer_id, "missing or malformed signature headers")
        try:
            timestamp = int(stamp)
        except ValueError:
            raise self._refused(signer_id, "malformed timestamp") from None
        self._require_recent(signer_id, timestamp)
        try:
            envelope = ForgeRequest.model_validate_json(body)
        except ValidationError as exc:
            raise self._refused(signer_id, f"malformed body ({exc.error_count()} errors)") from exc
        if envelope.signer != signer_id:
            raise self._refused(signer_id, "the body names another signer")
        if self._target is not None and envelope.target != self._target:
            raise self._refused(signer_id, "signed for another host")

        forge = await self._directory.trusted_forge(signer_id)
        if forge is None:
            raise self._refused(signer_id, "not a Forge the Guild lets sign")
        try:
            key = Ed25519PublicKey.from_public_bytes(
                base64.b64decode(forge.public_key, validate=True)
            )
            key.verify(
                base64.b64decode(signature, validate=True),
                signing_message("POST", self._path, timestamp, body),
            )
        except (InvalidSignature, ValueError) as exc:
            raise self._refused(signer_id, "the signature does not match") from exc
        if envelope.session is not None and not forge.may_speak_for(envelope.session):
            raise self._refused(signer_id, "may not sign for this session's tenant or owner")

        expires_at = datetime.fromtimestamp((timestamp + self._max_age_ms) / 1000, tz=UTC)
        # Records outlive the signature by one more age window, for clocks that differ
        # between replicas sharing the table.
        forget_before = datetime.fromtimestamp(time.time() - self._max_age_ms / 1000, tz=UTC)
        if not await self._nonces.claim(
            audience=self._audience,
            signer=signer_id,
            nonce=envelope.nonce,
            expires_at=expires_at,
            forget_before=forget_before,
        ):
            raise self._refused(signer_id, "already served (replay)")
        # Looking up the signer takes time: a copy that was recent on arrival may have
        # expired since, with the original's record already dropped.
        self._require_recent(signer_id, timestamp)
        return VerifiedForgeRequest(envelope=envelope, signer=forge)

    def _require_recent(self, signer_id: str, timestamp: int) -> None:
        if abs(int(time.time() * 1000) - timestamp) > self._max_age_ms:
            raise self._refused(
                signer_id,
                "older or newer than guild.peering.signature_max_age_seconds allows "
                "(check both hosts' clocks)",
            )

    def _refused(self, signer_id: str, reason: str) -> ForgeRequestAuthError:
        logger.warning(
            "Refused a signed Forge request from %r: %s",
            signer_id.replace("\r", "").replace("\n", ""),
            reason,
        )
        return ForgeRequestAuthError(AUTH_FAILED)
