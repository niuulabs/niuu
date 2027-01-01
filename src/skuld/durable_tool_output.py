"""The tool result texts a restarted broker left in Forge's log, read when asked for.

After a restart the conversation holds a placeholder for each large tool result
(``fetch_durable_history``). Expanding one reads that result; a full conversation read
needs them all and reads them once. Both are bounded by the ``history_hydration_*``
settings, and a text that cannot be read is an error, never an empty result.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from niuu.domain.tool_output import is_tool_output_placeholder, lacks_tool_output
from skuld.conversation_shallow import restore_tool_result_body, tool_result_texts
from skuld.history_hydration import fetch_durable_history, fetch_tool_result
from skuld.log_tool_output import ToolOutput


class ToolOutputUnavailableError(RuntimeError):
    """A tool result's text is in the session log, and the log could not be read."""


@dataclass(frozen=True)
class LogReadLimits:
    """What bounds one read of the session log (the ``history_hydration_*`` settings)."""

    timeout_seconds: float
    page_size: int
    max_frames: int
    max_bytes: int


@dataclass
class DurableToolOutput:
    """Reads the texts behind the placeholders of a conversation restored up to ``head``."""

    session_id: str
    path: str
    head: int
    limits: LogReadLimits
    get_client: Callable[[], Awaitable[httpx.AsyncClient]]
    _texts: dict[tuple, Any] = field(default_factory=dict)
    _loading: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def result(self, placeholder: dict) -> dict:
        """The one result *placeholder* stands for, with its text."""
        known = restore_tool_result_body(placeholder, self._texts)
        if known is not placeholder:
            return known
        try:
            return await fetch_tool_result(
                await self.get_client(),
                session_id=self.session_id,
                path=self.path,
                placeholder=placeholder,
                timeout_seconds=self.limits.timeout_seconds,
                max_bytes=self.limits.max_bytes,
            )
        except (httpx.HTTPError, TimeoutError, ValueError) as exc:
            raise ToolOutputUnavailableError(
                f"The text of tool result {placeholder['tool_use_id']} could not be read from "
                f"the session log ({type(exc).__name__}: {exc})"
            ) from exc

    async def fill(self, turns: list[dict]) -> list[dict]:
        """*turns* with every tool result's text; reads the log only when one is missing."""
        filled = self._with_texts(turns)
        if not lacks_tool_output(filled):
            return filled
        async with self._loading:
            filled = self._with_texts(turns)
            if not lacks_tool_output(filled):
                return filled
            await self._load_all()
        filled = self._with_texts(turns)
        missing = [
            part["tool_use_id"]
            for turn in filled
            for part in turn.get("parts") or []
            if is_tool_output_placeholder(part)
        ]
        if missing:
            raise ToolOutputUnavailableError(
                f"The session log holds no text for {len(missing)} tool results "
                f"(first: {missing[0]})"
            )
        return filled

    async def _load_all(self) -> None:
        try:
            turns = await fetch_durable_history(
                await self.get_client(),
                session_id=self.session_id,
                path=self.path,
                head=self.head,
                tool_output=ToolOutput.ONCE,
                timeout_seconds=self.limits.timeout_seconds,
                page_size=self.limits.page_size,
                max_frames=self.limits.max_frames,
                max_bytes=self.limits.max_bytes,
            )
        except (httpx.HTTPError, TimeoutError, ValueError) as exc:
            raise ToolOutputUnavailableError(
                "The tool results of this conversation could not be read from the session log "
                f"({type(exc).__name__}: {exc})"
            ) from exc
        for turn in turns:
            self._texts |= tool_result_texts(turn.get("parts") or [])

    def _with_texts(self, turns: list[dict]) -> list[dict]:
        return [
            {
                **turn,
                "parts": [restore_tool_result_body(part, self._texts) for part in turn["parts"]],
            }
            if lacks_tool_output([turn])
            else turn
            for turn in turns
        ]
