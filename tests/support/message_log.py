"""The message log's store in memory, which can be made to fail or to hang."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace

from niuu.domain.message_log import MessageEntry, MessageOutcome
from niuu.domain.services.message_log import MessageLog
from niuu.ports.message_log import MessageLogStore


@dataclass
class Row:
    entry: MessageEntry
    outcome: MessageOutcome
    text: str | None


class InMemoryMessageLog(MessageLogStore):
    def __init__(self) -> None:
        self.rows: dict[str, Row] = {}
        self.fault: Exception | None = None
        self.locked = False
        self.takes = 0.0
        self.tries = 0
        self.at_once = self.most_at_once = 0

    async def _use(self) -> None:
        self.tries += 1
        self.at_once += 1
        self.most_at_once = max(self.most_at_once, self.at_once)
        try:
            await asyncio.sleep(3600 if self.locked else self.takes)
        finally:
            self.at_once -= 1
        if self.fault is not None:
            raise self.fault

    async def add(self, entry_id, entry, outcome) -> None:
        await self._use()
        self.rows[entry_id] = Row(entry, outcome, entry.body)

    async def settle(self, entry_id, outcome, *, body=None, here=False) -> None:
        await self._use()
        row = self.rows[entry_id]
        row.outcome = outcome
        row.text = body if body is not None else row.text
        if here:
            row.entry = replace(row.entry, session_host=None)

    @property
    def only(self) -> Row:
        (row,) = self.rows.values()
        return row


def make_log(store: MessageLogStore, **limits: float) -> MessageLog:
    defaults = {"write_timeout_seconds": 0.2, "max_parallel_writes": 4, "pause_seconds": 60.0}
    return MessageLog(store, **(defaults | limits))
