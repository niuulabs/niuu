"""Per-user bookmarks on session messages (LEX-3516).

A bookmarked message is one row of the session's conversation projection
(``GET /sessions/{id}/conversation``), identified by that row's ``id``: the turn id
the Lexi apps already hold for every rendered message. ``seq`` is the durable-log seq
of the message's stored ``conversation.turn`` row, the same cursor read state reports
as ``latest_output_seq``; a message the log holds no such row for (an imported or
pre-log transcript, or one whose row is not written yet) has none until it is. The
snapshot is taken from the row when it is bookmarked, so a list renders without
fetching the transcript.

Lists are newest first by ``(created_at, id)``; a page continues from an opaque
``before`` cursor (``"<created_at µs since epoch>:<id>"``) naming the last row read.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from niuu.domain.bookmark_cursor import (  # noqa: F401 (re-exported for Forge callers)
    BIGINT_MAX,
    BOOKMARK_READER_HEADER,
    BookmarkCursor,
    BookmarkCursorError,
)
from niuu.domain.conversation_timeline import timeline

BookmarkRole = Literal["user", "assistant"]

#: The id the live broker gives the turn it is still writing (skuld.broker).
IN_PROGRESS_TURN_ID = "in-progress"
#: Where present-file placement (LEX-2929) records the row a fragment was cut from.
PRESENT_FILE_FRAGMENT_KEY = "present_file_fragment"


class BookmarkTargetError(ValueError):
    """The turn cannot be bookmarked: not a user or assistant message of the session."""


class BookmarkInProgressError(BookmarkTargetError):
    """The message is still being written; it can be bookmarked once it ends."""


class BookmarkEmptyError(BookmarkTargetError):
    """The row holds no text (a tool-only step), so there is nothing to show for it."""


class BookmarkIdError(BookmarkTargetError):
    """A row or source id that cannot be stored (it contains NUL)."""


class BookmarkSessionGoneError(LookupError):
    """The session was deleted while its message was being bookmarked."""


class BookmarkChangedError(RuntimeError):
    """The bookmark was removed while it was being added; the caller retries."""


class BookmarkSnapshot(BaseModel):
    """What a list shows for one bookmarked message, copied when it was bookmarked."""

    role: BookmarkRole
    sender: dict[str, Any] | None = Field(
        default=None,
        description="Who sent a user-role message (LEX-1910); null for the model's own",
    )
    excerpt: str = Field(description="The message text, cut at bookmark_excerpt_chars")
    excerpt_truncated: bool = Field(description="True when the excerpt was cut")
    message_at: datetime | None = Field(default=None, description="The message's own time")


class BookmarkTarget(BaseModel):
    """A conversation row to bookmark: its row id, its stored turn, and the snapshot."""

    turn_id: str = Field(min_length=1, description="The conversation row's id")
    source_turn_id: str = Field(
        min_length=1,
        description="The stored turn the row comes from (a projected fragment's source)",
    )
    snapshot: BookmarkSnapshot


class SessionBookmark(BookmarkSnapshot):
    """One reader's bookmark on one message of one session."""

    id: int = Field(gt=0, description="This instance's bookmark id")
    session_id: UUID
    turn_id: str = Field(min_length=1)
    seq: int | None = Field(
        default=None,
        gt=0,
        description="Durable-log seq of the message's conversation.turn row, if the log has one",
    )
    created_at: datetime

    @property
    def cursor(self) -> BookmarkCursor:
        return BookmarkCursor.of(self.created_at, self.id)


class SessionBookmarkListing(SessionBookmark):
    """A bookmark with the session facts a cross-session list shows."""

    session_name: str
    agent_name: str | None = Field(
        default=None, description="The persona the session was launched with, if any"
    )
    project: dict[str, str] | None = Field(
        default=None, description="{id, role} of the session's project, if it has one"
    )


class SessionBookmarkPage(BaseModel):
    items: list[SessionBookmarkListing]
    next_before: str | None = Field(
        default=None, description="Pass as ?before= for the next older page; null at the end"
    )


def _message_at(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _source_turn_id(turn: dict[str, Any], metadata: dict[str, Any]) -> str:
    """The stored turn a projected row comes from: timeline, then present-file, then itself."""
    stamp = timeline(metadata) or {}
    if stamp.get("source_turn_id"):
        return str(stamp["source_turn_id"])
    fragment = metadata.get(PRESENT_FILE_FRAGMENT_KEY)
    if isinstance(fragment, dict) and fragment.get("source_turn_id"):
        return str(fragment["source_turn_id"])
    return str(turn.get("id") or "")


def is_unfinished(turn: dict[str, Any], metadata: dict[str, Any], source_turn_id: str) -> bool:
    """A row of a turn still being written, including a fragment of the live placeholder.

    The same signals the conversation reader treats as live (``in_progress`` on the row,
    ``metadata.status == "in_progress"``), plus the broker's placeholder id on the row or
    as the source of a projected fragment (projection drops ``in_progress`` from those).
    """
    return bool(
        turn.get("in_progress")
        or metadata.get("status") == "in_progress"
        or IN_PROGRESS_TURN_ID in (turn.get("id"), source_turn_id)
    )


def bookmark_target(turn: dict[str, Any], *, excerpt_chars: int) -> BookmarkTarget:
    """What to store for a conversation row; refuses rows that are not finished messages."""
    if excerpt_chars < 1:
        raise ValueError("bookmark_excerpt_chars must be at least 1")
    role = turn.get("role")
    if role not in ("user", "assistant"):
        raise BookmarkTargetError(f"Only user and assistant messages can be bookmarked ({role})")
    turn_id = str(turn.get("id") or "")
    if not turn_id:
        raise BookmarkTargetError("The conversation row has no id")
    raw_metadata = turn.get("metadata")
    metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
    source = _source_turn_id(turn, metadata)
    if "\x00" in turn_id or "\x00" in source:
        raise BookmarkIdError("The row or its source id contains NUL and cannot be stored")
    if is_unfinished(turn, metadata, source):
        raise BookmarkInProgressError("The message is still in progress; bookmark it once it ends")
    content = turn.get("content")
    text = content.strip() if isinstance(content, str) else ""
    if not text:
        raise BookmarkEmptyError("The message has no text to bookmark (a tool-only step)")
    sender = turn.get("sender")
    return BookmarkTarget(
        turn_id=turn_id,
        source_turn_id=source,
        snapshot=BookmarkSnapshot(
            role=role,
            sender=sender if isinstance(sender, dict) else None,
            excerpt=text[:excerpt_chars],
            excerpt_truncated=len(text) > excerpt_chars,
            message_at=_message_at(turn.get("created_at")),
        ),
    )
