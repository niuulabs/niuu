"""The position and identity contract shared by a Forge's bookmark list and the fleet merge.

Bookmark lists (LEX-3516) run newest first by ``(created_at, id)``. A position names
the last row read: the next page holds rows strictly older than it. On the wire it is
``"<created_at µs since the epoch>:<id>"``; every number fits PostgreSQL BIGINT.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

#: Every bookmark answer names the reader it was served for, so a proxy can check it
#: acted as its own caller (a downstream Forge that resolved someone else is refused).
BOOKMARK_READER_HEADER = "X-Forge-Bookmark-Reader"
#: PostgreSQL BIGINT, the type of every number a bookmark query binds.
BIGINT_MAX = 2**63 - 1
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class BookmarkCursorError(ValueError):
    """A position that is not ``"<µs>:<id>"`` within range."""


def _micros(moment: datetime) -> int:
    delta = moment - _EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


#: The latest instant Python (and so this API) can represent, in µs since the epoch.
_MAX_MICROS = _micros(datetime.max.replace(tzinfo=UTC))


@dataclass(frozen=True, order=True)
class BookmarkCursor:
    """A position in a newest-first list: rows strictly older than this are next."""

    created_at_us: int
    id: int

    @classmethod
    def of(cls, created_at: datetime, ident: int) -> BookmarkCursor:
        if created_at.tzinfo is None:
            raise BookmarkCursorError("created_at must carry a time zone")
        return cls(_micros(created_at), ident)

    @classmethod
    def parse(cls, token: object) -> BookmarkCursor:
        if not isinstance(token, str):
            raise BookmarkCursorError("a bookmark position is a '<µs>:<id>' string")
        micros, sep, ident = token.partition(":")
        if not sep or not micros.isdigit() or not ident.isdigit():
            raise BookmarkCursorError("before must be '<created_at µs>:<id>' from next_before")
        cursor = cls(int(micros), int(ident))
        if not 1 <= cursor.id <= BIGINT_MAX or cursor.created_at_us > _MAX_MICROS:
            raise BookmarkCursorError("before is out of range")
        return cursor

    @property
    def created_at(self) -> datetime:
        return _EPOCH + timedelta(microseconds=self.created_at_us)

    def just_above(self) -> BookmarkCursor:
        """The position whose next page starts with this row itself."""
        return BookmarkCursor(self.created_at_us, self.id + 1)

    def token(self) -> str:
        return f"{self.created_at_us}:{self.id}"
