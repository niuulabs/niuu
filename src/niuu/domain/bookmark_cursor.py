"""The position and identity contract shared by a Forge's bookmark list and the fleet merge.

Bookmark lists (LEX-3516) run newest first by ``(created_at, id)``. A position names
the last row read: the next page holds rows strictly older than it. On the wire it is
``"<created_at µs since the epoch>:<id>"``, both ASCII decimal, both within BIGINT, and
the time not before 1970. Every position this code builds parses back.

The reader a bookmark call acts for travels as ``X-Forge-Bookmark-Reader``: base64url
(no padding) of the reader id's UTF-8, so any id is ASCII on the wire. Niuu sends it
as an assertion; the Forge refuses a call whose own principal differs, before it reads
or writes anything, and names the reader in the same header on every answer.
"""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

BOOKMARK_READER_HEADER = "X-Forge-Bookmark-Reader"
#: The error code a Forge answers with when the asserted reader is not its principal.
BOOKMARK_READER_MISMATCH = "bookmark_reader_mismatch"
#: PostgreSQL BIGINT, the type of every number a bookmark query binds.
BIGINT_MAX = 2**63 - 1
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_TOKEN = re.compile(r"([0-9]{1,19}):([0-9]{1,19})")
_READER = re.compile(r"[A-Za-z0-9_-]+")


class BookmarkCursorError(ValueError):
    """A position that is not ``"<µs>:<id>"`` within range."""


class BookmarkReaderError(ValueError):
    """A reader assertion that is not base64url of a UTF-8 reader id."""


def _micros(moment: datetime) -> int:
    delta = moment - _EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


#: The latest instant Python (and so this API) can represent, in µs since the epoch.
MAX_MICROS = _micros(datetime.max.replace(tzinfo=UTC))


@dataclass(frozen=True, order=True)
class BookmarkCursor:
    """A position in a newest-first list: rows strictly older than this are next."""

    created_at_us: int
    id: int

    def __post_init__(self) -> None:
        if not 0 <= self.created_at_us <= MAX_MICROS or not 1 <= self.id <= BIGINT_MAX:
            raise BookmarkCursorError("a bookmark position is out of range")

    @classmethod
    def of(cls, created_at: datetime, ident: int) -> BookmarkCursor:
        if created_at.tzinfo is None:
            raise BookmarkCursorError("created_at must carry a time zone")
        return cls(_micros(created_at), ident)

    @classmethod
    def parse(cls, token: object) -> BookmarkCursor:
        match = _TOKEN.fullmatch(token) if isinstance(token, str) else None
        if match is None:
            raise BookmarkCursorError("before must be '<created_at µs>:<id>' from next_before")
        return cls(int(match.group(1)), int(match.group(2)))

    @property
    def created_at(self) -> datetime:
        return _EPOCH + timedelta(microseconds=self.created_at_us)

    def just_above(self) -> BookmarkCursor:
        """The smallest position whose next page starts with this row itself."""
        if self.id < BIGINT_MAX:
            return BookmarkCursor(self.created_at_us, self.id + 1)
        # Every id is at most BIGINT_MAX, so the next instant's first id follows it.
        return BookmarkCursor(self.created_at_us + 1, 1)

    def token(self) -> str:
        return f"{self.created_at_us}:{self.id}"


def encode_reader(user_id: str) -> str:
    return base64.urlsafe_b64encode(user_id.encode("utf-8")).decode("ascii").rstrip("=")


def decode_reader(value: str) -> str:
    if not _READER.fullmatch(value):
        raise BookmarkReaderError("X-Forge-Bookmark-Reader must be base64url")
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise BookmarkReaderError("X-Forge-Bookmark-Reader must be base64url UTF-8") from exc
