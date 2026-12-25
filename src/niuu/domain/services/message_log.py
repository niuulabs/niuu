"""Forge's log of messages: an entry before a message leaves, its outcome afterwards.

A message never fails because of its entry. That is the owner's decision (24 December 2026),
so this is the one place where a write that fails is not an error for the caller: the message
goes out and the gap is reported, with a line in the journal and a counter in ``/health``.
Neither quotes the message, nor the database, whose errors can quote it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from niuu.domain.message_log import (
    NO_OUTCOME,
    MessageEntry,
    MessageOutcome,
    new_entry_id,
    outcome_of,
)
from niuu.ports.message_log import MessageLogStore

logger = logging.getLogger(__name__)

#: The message that the front door is just passing on to the Forge in its own process.
_passed_on: ContextVar[LoggedMessage | None] = ContextVar("message_passed_on", default=None)


class MessageLog:
    """The limits keep a locked table from holding the connections that sending needs."""

    def __init__(
        self,
        store: MessageLogStore,
        *,
        write_timeout_seconds: float,
        max_parallel_writes: int,
        pause_seconds: float,
    ) -> None:
        self._store = store
        self._write_timeout = write_timeout_seconds
        self._turns = asyncio.Semaphore(max_parallel_writes)
        self._pause = pause_seconds
        self._paused_until = 0.0
        self._gaps = 0
        self._outcomes_missed = 0
        self._last_gap_at: datetime | None = None
        #: Own messages on their way to another address, oldest first.
        self._out: dict[tuple[str, UUID, UUID | None], list[LoggedMessage]] = {}
        logger.info("Message log on: every message sent through Forge from now on has an entry")

    def health(self) -> dict[str, Any]:
        """Since this start; the journal has the gaps of earlier ones."""
        return {
            "gaps": self._gaps,
            "outcomes_missed": self._outcomes_missed,
            "last_gap_at": self._last_gap_at.isoformat() if self._last_gap_at else None,
            "paused": self._is_paused(),
        }

    def message(self, entry: MessageEntry) -> LoggedMessage:
        """The one record of this message, begun by the front door if it came through there."""
        begun = _passed_on.get()
        if begun is None or not begun.continue_as(entry):
            return LoggedMessage(self, entry)
        return begun

    def relayed_message(self, entry: MessageEntry) -> LoggedMessage:
        """A message another Forge relays; when that is this one, it has its entry already.

        A Guild's own address can lead back here. Only this Forge relays for its own sessions,
        so the same sender, recipient and request id mean the same message. Each attempt
        comes back once at most; the next one is a repeat, with an entry of its own.
        """
        out = self._out.get(_relay_key(entry))
        if not out:
            return LoggedMessage(self, entry)
        began = out[0]
        self.not_out(began)
        return LoggedMessage(self, entry, began=began)

    def out(self, message: LoggedMessage) -> None:
        self._out.setdefault(_relay_key(message.entry), []).append(message)

    def not_out(self, message: LoggedMessage) -> None:
        """It came back, or its answer is in."""
        self._out = {
            key: rest
            for key, messages in self._out.items()
            if (rest := [other for other in messages if other is not message])
        }

    async def add(self, entry_id: str, entry: MessageEntry, outcome: MessageOutcome) -> bool:
        try:
            fault = await self._attempt(lambda: self._store.add(entry_id, entry, outcome))
        except asyncio.CancelledError:
            self.gap(entry, "cancelled")
            raise
        if fault is None:
            return True
        self.gap(entry, fault)
        return False

    async def settle(
        self,
        entry_id: str,
        entry: MessageEntry,
        outcome: MessageOutcome,
        body: str | None,
        here: bool,
    ) -> None:
        try:
            fault = await self._attempt(
                lambda: self._store.settle(entry_id, outcome, body=body, here=here)
            )
        except asyncio.CancelledError:
            self.outcome_missed(entry_id, entry, "cancelled")
            raise
        if fault is not None:
            self.outcome_missed(entry_id, entry, fault)

    def gap(self, entry: MessageEntry, fault: str) -> None:
        self._gaps += 1
        self._report("Message log gap: a message has no entry", entry, fault)

    def outcome_missed(self, entry_id: str, entry: MessageEntry, fault: str) -> None:
        self._outcomes_missed += 1
        self._report(f"Message log: the outcome of {entry_id} stays unknown", entry, fault)

    def _is_paused(self) -> bool:
        return asyncio.get_running_loop().time() < self._paused_until

    async def _attempt(self, write: Callable[[], Awaitable[None]]) -> str | None:
        """What went wrong, or ``None``. Ends within the time limit, its turn included."""
        if self._is_paused():
            return "paused"
        try:
            async with asyncio.timeout(self._write_timeout), self._turns:
                if self._is_paused():
                    return "paused"
                await write()
                return None
        except TimeoutError:
            self._paused_until = asyncio.get_running_loop().time() + self._pause
            return f"time-out, no entries for {self._pause:g} s"
        except Exception as exc:
            return type(exc).__name__

    def _report(self, what: str, entry: MessageEntry, fault: str) -> None:
        self._last_gap_at = datetime.now(UTC)
        logger.error(
            "%s (at %s, from %s, to %s, request %s): %s",
            what,
            self._last_gap_at.isoformat(timespec="milliseconds"),
            entry.sender_session_id or entry.sender.get("sub_kind") or entry.sender["kind"],
            entry.session_id,
            entry.request_id,
            fault,
        )


def _relay_key(entry: MessageEntry) -> tuple[str, UUID, UUID | None]:
    return entry.request_id, entry.session_id, entry.sender_session_id


class LoggedMessage:
    """One attempt to send: ``leaving`` just before it does, then ``answered``, ``failed`` or
    ``cancelled``. The first of these three counts: with a front door, both places say it."""

    def __init__(
        self, log: MessageLog, entry: MessageEntry, *, began: LoggedMessage | None = None
    ) -> None:
        """``began``: the same message when it left here; it has the entry."""
        self._log = log
        self._entry = entry
        self._id = new_entry_id()
        #: ``None`` until an entry was tried; then whether it was written.
        self._written: bool | None = None
        self._began = began
        self._came_back = False
        self._accounted_for = began is not None
        self._refusal: str | None = None

    @property
    def entry(self) -> MessageEntry:
        return self._entry

    def describe(self, **known: Any) -> None:
        """Add what is known only now, such as the recipient's name."""
        self._entry = replace(self._entry, **known)

    @contextmanager
    def passed_on(self) -> Iterator[None]:
        """The Forge in this process sends it on, under this same entry."""
        token = _passed_on.set(self)
        try:
            yield
        finally:
            _passed_on.reset(token)

    def continue_as(self, entry: MessageEntry) -> bool:
        """The send route knows more of the message than the front door did; of another
        message it says nothing here."""
        known = self._entry
        if (entry.request_id, entry.session_id) != (known.request_id, known.session_id):
            return False
        self._entry = entry
        return True

    def refuse_with_text(self, reason: str) -> None:
        """The sender may write to the recipient, which cannot take it now: keep the text."""
        self._refusal = reason

    async def leaving(self) -> None:
        """Another machine says itself who may write there, so a text that goes to one is
        kept only with its answer: what it turns away never stood here."""
        if self._began is not None and not self._elsewhere:
            self._began._came_back = True
        if self._accounted_for:
            return
        entry = self._entry
        if self._elsewhere:
            if entry.sender_proof != "relay":  # what others relay goes to the session's node
                self._log.out(self)
            entry = replace(entry, body=None)
        self._written = False  # until it is; a try that is cancelled reports itself
        self._written = await self._log.add(self._id, entry, NO_OUTCOME)

    async def answered(
        self,
        status: int,
        *,
        said: str | None = None,
        delivery: str | None = None,
        code: str | None = None,
    ) -> None:
        if self._ended():
            return
        code = self._refusal or code
        if self._written is None:
            outcome = outcome_of(status, said=said, delivery=delivery, code=code)
            entry = self._entry if self._refusal else replace(self._entry, body=None)
            await self._log.add(self._id, entry, outcome)
            return
        outcome = outcome_of(
            status, said=said, delivery=delivery, code=code, elsewhere=self._elsewhere
        )
        await self._settle(outcome, keep=status not in (403, 404))

    async def failed(self) -> None:
        """An error nobody foresaw. A message that had left may have arrived."""
        if self._written is None:
            await self.answered(500, code="internal_error")
            return
        if not self._ended() and self._elsewhere:
            await self._settle(NO_OUTCOME, keep=True)

    def cancelled(self) -> None:
        """Nobody waits for the answer any more, so nothing can be written here."""
        if self._ended():
            return
        if self._written is None:
            self._log.gap(self._entry, "cancelled")
            return
        if self._written:
            self._log.outcome_missed(self._id, self._entry, "cancelled")

    @property
    def _elsewhere(self) -> bool:
        return self._entry.session_host is not None

    def _ended(self) -> bool:
        """Whether this message was accounted for before; from now on it is."""
        before, self._accounted_for = self._accounted_for, True
        self._log.not_out(self)
        return before

    async def _settle(self, outcome: MessageOutcome, *, keep: bool) -> None:
        if not self._written:
            return  # reported when it left
        body = self._entry.body if self._elsewhere and keep else None
        await self._log.settle(self._id, self._entry, outcome, body, self._came_back)
