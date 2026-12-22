"""The signed answer statement of the Ledger API (docs/ledger-api/answer-authority.md).

An answer authority builds a statement, signs its canonical bytes with its Ed25519 key and
sends both to the Ledger's ``answer`` call. These helpers are what Forge (an authority),
the conformance suite and test Ledgers use, so the signing rule exists once.
"""

from __future__ import annotations

import base64
import re
from datetime import UTC, datetime
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from niuu.ledger_api.canonical import canonical_bytes

STATEMENT_VERSION = 1
#: An Ed25519 signature (64 bytes) in base64url without padding: exactly 86 characters.
SIGNATURE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{86}$")
BASES = ("explicit", "default")


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def normalized_answer(
    options: list[str] | tuple[str, ...], text: str | None = None
) -> dict[str, Any]:
    """The answer as it is signed: option ids sorted with no repeats, text only when given."""
    if len(set(options)) != len(options):
        raise ValueError("an answer names each option once")
    answer: dict[str, Any] = {"options": sorted(options)}
    if text is not None:
        answer["text"] = text
    return answer


def build_statement(
    *,
    authority: str,
    ask: dict[str, Any],
    options: list[str] | tuple[str, ...],
    text: str | None = None,
    basis: str = "explicit",
    request_id: str,
    signed_at: datetime | None = None,
) -> dict[str, Any]:
    """A statement answering ``ask`` (an Ask as the contract returns it) at its current revision."""
    if basis not in BASES:
        raise ValueError(f"basis must be one of {BASES}")
    when = (signed_at or datetime.now(UTC)).astimezone(UTC)
    return {
        "v": STATEMENT_VERSION,
        "authority": authority,
        "decider": ask["decider"],
        "tenant": ask["tenant"],
        "item_id": ask["item_id"],
        "ask_id": ask["ask_id"],
        "ask_revision": ask["revision"],
        "digest": ask["digest"],
        "answer": normalized_answer(options, text),
        "basis": basis,
        "request_id": request_id,
        "signed_at": when.isoformat().replace("+00:00", "Z"),
    }


def sign_statement(statement: dict[str, Any], key: Ed25519PrivateKey) -> str:
    """base64url (no padding) Ed25519 signature over the statement's canonical bytes."""
    return b64url(key.sign(canonical_bytes(statement)))


def verify_statement(statement: dict[str, Any], signature: str, key: Ed25519PublicKey) -> bool:
    """True when ``signature`` is ``key``'s signature over the statement's canonical bytes."""
    if not SIGNATURE_PATTERN.match(signature):
        return False
    raw = b64url_decode(signature)
    if len(raw) != 64 or b64url(raw) != signature:
        return False  # a non-canonical encoding of the same bytes
    try:
        key.verify(raw, canonical_bytes(statement))
    except InvalidSignature:
        return False
    return True


def private_key_from_seed(seed_b64url: str) -> Ed25519PrivateKey:
    """An Ed25519 private key from its 32-byte seed, base64url (how the suite's file holds it)."""
    seed = b64url_decode(seed_b64url.strip())
    if len(seed) != 32:
        raise ValueError("an Ed25519 seed is 32 bytes")
    return Ed25519PrivateKey.from_private_bytes(seed)


def public_key_b64url(key: Ed25519PrivateKey | Ed25519PublicKey) -> str:
    """The raw 32-byte public key, base64url: what a Ledger's authority list holds."""
    public = key.public_key() if isinstance(key, Ed25519PrivateKey) else key
    return b64url(public.public_bytes(Encoding.Raw, PublicFormat.Raw))


def public_key_from_b64url(text: str) -> Ed25519PublicKey:
    return Ed25519PublicKey.from_public_bytes(b64url_decode(text))
