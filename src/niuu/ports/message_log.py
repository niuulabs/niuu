"""Where the entries of the message log are kept."""

from __future__ import annotations

from abc import ABC, abstractmethod

from niuu.domain.message_log import LogPage, LogQuery, MessageEntry, MessageOutcome


class MessageLogStore(ABC):
    """Every call is one transaction, and may be cancelled at any point.

    A lock or a statement that takes too long raises ``TimeoutError``.
    """

    @abstractmethod
    async def add(self, entry_id: str, entry: MessageEntry, outcome: MessageOutcome) -> None: ...

    @abstractmethod
    async def settle(
        self,
        entry_id: str,
        outcome: MessageOutcome,
        *,
        body: str | None = None,
        here: bool = False,
    ) -> None:
        """Add what became of it, and a ``body`` that was not to be kept before that.

        ``here``: it left for another machine's address, which led back to this one.
        """


class MessageLogReader(ABC):
    @abstractmethod
    async def read(self, query: LogQuery) -> LogPage:
        """Newest first. A search that takes too long says how far it came."""


class OwnerDevices(ABC):
    @abstractmethod
    async def include(self, host: str, port: int) -> bool:
        """Whether this connection comes from one of the owner's listed devices.

        ``False`` also when that cannot be found out.
        """
