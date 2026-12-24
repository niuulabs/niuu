"""The signed-request scheme joined nodes and Forges authenticate with."""

from __future__ import annotations

import hashlib

#: Signature-carrying request headers of a node- or Forge-signed request.
NODE_ID_HEADER = "x-niuu-node-id"
TIMESTAMP_HEADER = "x-niuu-timestamp"
SIGNATURE_HEADER = "x-niuu-signature"


def signing_message(method: str, path: str, timestamp_ms: int, body: bytes) -> bytes:
    """The exact bytes a node or Forge signs, and the verifier re-derives, for one request.

    ``timestamp_ms`` is Unix time in MILLISECONDS (not seconds): a heartbeat and a leave
    issued within the same second must both be able to advance the node watermark. Shared
    so the signing and verifying sides can never silently drift apart.
    """
    body_hash = hashlib.sha256(body).hexdigest()
    return f"{method.upper()}\n{path}\n{timestamp_ms}\n{body_hash}".encode()
