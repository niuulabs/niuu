"""The storage watch's state and its port (LEX-3065, rich notifications S9; design §4).

Forge keeps documents attached to notifications forever (D2), so the presented-file
store only grows. The watch measures it once a day against its quota and tells the
owner, never evicting anything. Its state lives in Postgres so a restart neither
repeats a notice nor forgets one.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import date, datetime

#: The one store watched today: the durable presented-file store.
PRESENTED_FILES_WATCH = "presented_files"


@dataclass
class StorageWatchState:
    """What the watch remembers between runs and restarts (``forge_storage_watch``)."""

    name: str
    #: The next crossing of the threshold sends the info notice. Cleared when it is
    #: sent; set again once usage drops below the threshold.
    armed: bool = True
    #: Info notices sent so far.
    crossings: int = 0
    info_notices: int = 0
    error_notices: int = 0
    #: The UTC day of the last "storage is full" notice (one a day at most).
    last_full_day: date | None = None
    last_run_at: datetime | None = None
    last_used_bytes: int | None = None
    last_quota_bytes: int | None = None
    last_info_at: datetime | None = None
    last_error_at: datetime | None = None
    #: The last run that found usage below the threshold. The next crossing's dedupe
    #: key is made from it, so it is new for every crossing and the same for retries
    #: of one crossing (LEX-3065 r2). A watch whose first run is already above the
    #: threshold stores that run here before sending, as the anchor (r3).
    last_below_at: datetime | None = None


class StorageWatchStateRepository(ABC):
    """Durable state of the storage watch."""

    @abstractmethod
    async def load(self, name: str) -> StorageWatchState:
        """The state of the watch ``name``; a fresh (armed, empty) state when none is
        stored yet."""

    @abstractmethod
    async def save(self, state: StorageWatchState) -> None:
        """Store ``state`` (insert or replace)."""
