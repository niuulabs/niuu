"""Out-of-row storage for the large base64 runs inside session event-log payloads.

Agent frames carry screenshots and image reads as base64 text: a long CAD turn held
~70 of them, so one ``conversation.turn`` row reached 16 MB of JSON, the same image
was stored again in its ``claude_hook`` and ``user`` frames, and the Postgres backend
parsing that single insert grew past 500 MB (the 2026-11-30 OOM loop).

On write, every base64 run of at least ``event_log_blobs.min_chars`` characters in the serialized
payload is replaced by ``niuu-blob:v1:<sha256>`` and stored once per session in
``session_event_blobs`` (decoded to bytes when the run is canonical base64). The row
lists the hashes it replaced in ``blob_refs``. On read, exactly those tokens are
restored, so every reader sees the payload byte-for-byte as the producer sent it.
A token whose hash is not in ``blob_refs`` is ordinary content and is left alone.

The substitution works on the JSON text. Base64 needs no JSON escaping, and a run
may not start right after a backslash, so a replacement never splits an escape
sequence; Postgres keeps string values intact when it re-serializes JSONB.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from uuid import UUID

import asyncpg

TOKEN_PREFIX = "niuu-blob:v1:"
_TOKEN = re.compile(re.escape(TOKEN_PREFIX) + r"([0-9a-f]{64})")

#: Stored ``encoding`` values: canonical base64 is kept as its decoded bytes and
#: re-encoded on read; any other run is kept as its exact ASCII text.
BASE64 = "base64"
ASCII = "ascii"

INSERT_BLOBS_SQL = """INSERT INTO session_event_blobs (session_id, sha256, encoding, data)
       VALUES ($1, $2, $3, $4)
       ON CONFLICT (session_id, sha256) DO NOTHING"""

_FETCH_BLOBS_SQL = """SELECT b.session_id, b.sha256, b.encoding, b.data
       FROM session_event_blobs b
       JOIN unnest($1::uuid[], $2::text[]) AS want(session_id, sha256)
         ON b.session_id = want.session_id AND b.sha256 = want.sha256"""


class MissingEventBlobError(RuntimeError):
    """A row references a blob that is not stored: the frame cannot be restored."""


@dataclass(frozen=True)
class EventBlob:
    sha256: str
    encoding: str
    data: bytes

    def text(self) -> str:
        if self.encoding == BASE64:
            return base64.b64encode(self.data).decode("ascii")
        if self.encoding == ASCII:
            return self.data.decode("ascii")
        raise MissingEventBlobError(
            f"event blob {self.sha256} has unknown encoding {self.encoding!r}"
        )


def run_pattern(min_chars: int) -> re.Pattern[str]:
    """The pattern for base64 runs of at least ``min_chars`` characters."""
    if min_chars <= 0:
        raise ValueError("event blob min_chars must be positive")
    return re.compile(
        r"(?<![A-Za-z0-9+/=\\])[A-Za-z0-9+/]{" + str(min_chars) + r",}={0,2}(?![A-Za-z0-9+/=])"
    )


def _blob_for(run: str) -> EventBlob:
    digest = hashlib.sha256(run.encode("ascii")).hexdigest()
    try:
        decoded = base64.b64decode(run, validate=True)
    except (binascii.Error, ValueError):
        return EventBlob(digest, ASCII, run.encode("ascii"))
    if base64.b64encode(decoded).decode("ascii") != run:
        return EventBlob(digest, ASCII, run.encode("ascii"))
    return EventBlob(digest, BASE64, decoded)


def externalize(serialized: str, runs: re.Pattern[str]) -> tuple[str, list[EventBlob]]:
    """Replace each long base64 run with a token; return the text and its blobs."""
    blobs: dict[str, EventBlob] = {}

    def swap(match: re.Match[str]) -> str:
        blob = _blob_for(match.group(0))
        blobs.setdefault(blob.sha256, blob)
        return TOKEN_PREFIX + blob.sha256

    text = runs.sub(swap, serialized)
    return text, list(blobs.values())


def present_refs(serialized: str, refs: Iterable[str] | None) -> list[str]:
    """The hashes of *refs* whose token still occurs in *serialized*.

    A projection keeps part of a payload; the blobs its other parts referenced are not
    needed to restore it, so a reader narrows the row's references to these.
    """
    wanted = set(refs or ())
    return sorted(sha for sha in set(_TOKEN.findall(serialized)) if sha in wanted)


def hydrate(serialized: str, refs: Iterable[str] | None, blobs: Mapping[str, EventBlob]) -> str:
    """Restore the runs a row replaced (``refs``); fail loudly if one is missing."""
    wanted = set(refs or ())
    if not wanted:
        return serialized
    missing = wanted - blobs.keys()
    if missing:
        raise MissingEventBlobError(
            f"session_event_blobs is missing {len(missing)} referenced blob(s): "
            f"{', '.join(sorted(missing)[:3])}"
        )

    def restore(match: re.Match[str]) -> str:
        sha = match.group(1)
        if sha not in wanted:
            return match.group(0)
        return blobs[sha].text()

    return _TOKEN.sub(restore, serialized)


async def fetch_blobs(
    conn: asyncpg.Pool | asyncpg.Connection, rows: Iterable[Mapping]
) -> dict[UUID, dict[str, EventBlob]]:
    """Load every blob the given rows reference, keyed by session then hash."""
    sessions: list[UUID] = []
    hashes: list[str] = []
    seen: set[tuple[UUID, str]] = set()
    for row in rows:
        for sha in row["blob_refs"] or ():
            key = (row["session_id"], sha)
            if key in seen:
                continue
            seen.add(key)
            sessions.append(key[0])
            hashes.append(sha)
    if not hashes:
        return {}
    found: dict[UUID, dict[str, EventBlob]] = {}
    for record in await conn.fetch(_FETCH_BLOBS_SQL, sessions, hashes):
        found.setdefault(record["session_id"], {})[record["sha256"]] = EventBlob(
            record["sha256"], record["encoding"], bytes(record["data"])
        )
    return found


def hydrate_row(row: Mapping, blobs: Mapping[UUID, Mapping[str, EventBlob]]) -> str | dict:
    """The row's payload with its referenced runs restored (``str`` in, ``str`` out)."""
    payload = row["payload"]
    refs = row["blob_refs"]
    if not refs:
        return payload
    if not isinstance(payload, str):
        raise MissingEventBlobError("a payload with blob references must be read as JSON text")
    return hydrate(payload, refs, blobs.get(row["session_id"], {}))
