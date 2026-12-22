"""Canonical JSON for the Ledger API (RFC 8785 over float-free values) and the terms digest.

The bytes an answer authority signs, the bytes the terms digest hashes and the bytes a
Ledger compares to tell a replay from a reused request id are all this canonical form
(docs/ledger-api/answer-authority.md). The contract carries no floating-point numbers in
these objects, so a float is refused rather than formatted.
"""

from __future__ import annotations

import hashlib
from typing import Any

_ESCAPES = {
    '"': '\\"',
    "\\": "\\\\",
    "\b": "\\b",
    "\f": "\\f",
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
}

#: The members of an ask that its terms digest covers, besides the terms themselves.
DIGEST_ASK_FIELDS = (
    "item_id",
    "item_title",
    "dependents",
    "ask_id",
    "revision",
    "decider",
    "tenant",
    "asking_agent",
    "recipient",
)


#: The integers RFC 8785 (through IEEE 754 doubles) carries exactly: |n| <= 2**53 - 1.
MAX_SAFE_INTEGER = 2**53 - 1


class CanonicalError(ValueError):
    """A value that has no canonical form in the Ledger API (a float, a non-string key)."""


def _string(value: str) -> str:
    if any(0xD800 <= ord(char) <= 0xDFFF for char in value):
        raise CanonicalError("a string holds a lone surrogate: not well-formed Unicode")
    out = ['"']
    for char in value:
        escaped = _ESCAPES.get(char)
        if escaped is not None:
            out.append(escaped)
        elif ord(char) < 0x20:
            out.append(f"\\u{ord(char):04x}")
        else:
            out.append(char)
    out.append('"')
    return "".join(out)


def _utf16_key(name: str) -> list[int]:
    encoded = name.encode("utf-16-be")
    return [int.from_bytes(encoded[i : i + 2], "big") for i in range(0, len(encoded), 2)]


def _text(value: Any) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int):
        if abs(value) > MAX_SAFE_INTEGER:
            raise CanonicalError("integers beyond 2**53 - 1 have no interoperable canonical form")
        return str(value)
    if isinstance(value, float):
        raise CanonicalError("floating-point numbers have no canonical form in the Ledger API")
    if isinstance(value, str):
        return _string(value)
    if isinstance(value, list | tuple):
        return "[" + ",".join(_text(item) for item in value) + "]"
    if isinstance(value, dict):
        for key in value:
            if not isinstance(key, str):
                raise CanonicalError("object member names must be strings")
        members = sorted(value.items(), key=lambda kv: _utf16_key(kv[0]))
        return "{" + ",".join(f"{_string(k)}:{_text(v)}" for k, v in members) + "}"
    raise CanonicalError(f"{type(value).__name__} has no canonical JSON form")


def canonical_text(value: Any) -> str:
    """The RFC 8785 text of a float-free JSON value."""
    return _text(value)


def canonical_bytes(value: Any) -> bytes:
    """The RFC 8785 bytes of a float-free JSON value (UTF-8)."""
    return _text(value).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest_input(ask: dict[str, Any]) -> dict[str, Any]:
    """The object an ask's terms digest covers, built from an ask as the contract returns it.

    Every member of the terms is in it, also one a later 1.x adds and this code does not know
    (``recipient`` comes resolved from the ask).
    """
    out: dict[str, Any] = {**ask["terms"], **{field: ask[field] for field in DIGEST_ASK_FIELDS}}
    # A 1.x Ledger may show more about a dependent; the digest covers these three members.
    out["dependents"] = [
        {k: d[k] for k in ("item_id", "title", "options")} for d in ask["dependents"]
    ]
    out["evidence"] = [ref["evidence_id"] for ref in ask.get("evidence", [])]
    return out


def terms_digest(ask: dict[str, Any]) -> str:
    """``sha256:<hex>`` over the canonical digest input of an ask (docs/ledger-api/README.md)."""
    return "sha256:" + sha256_hex(canonical_bytes(digest_input(ask)))
