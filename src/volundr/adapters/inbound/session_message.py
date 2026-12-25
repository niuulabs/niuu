"""One message over a session's socket, and what the socket proves about it."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

#: The session proxy closes with these only when its broker leg never connected
#: (``niuu.session_proxy._proxy_ws``): whatever the caller sent went nowhere.
SESSION_DEAD_CLOSE_CODE = 4410
SESSION_STARTING_CLOSE_CODE = 4411
_NEVER_FORWARDED = frozenset({SESSION_DEAD_CLOSE_CODE, SESSION_STARTING_CLOSE_CODE})

_OUTCOME_FRAMES = frozenset(
    {"user_delivered", "user_delivery_failed", "user_delivery_pending", "error"}
)


@dataclass(frozen=True)
class BrokerExchange:
    """``outcome``: the broker's answer. Without one, ``taken`` (it recorded the message),
    ``not_sent`` (no broker saw it) or neither: nobody knows yet."""

    outcome: dict[str, Any] | None = None
    taken: bool = False
    not_sent: Exception | None = None
    close_code: int | None = None


def _close_code(exc: BaseException | None) -> int | None:
    return getattr(getattr(exc, "rcvd", None), "code", None)


async def exchange_message(
    connect: Callable[..., Any],
    url: str,
    connect_kwargs: dict[str, object],
    frame: dict[str, Any],
    *,
    grace_seconds: float,
    deadline: float,
) -> BrokerExchange:
    """Send ``frame`` once and wait for the broker's answer to its ``request_id``.

    The wait is ``grace_seconds``; a broker that gave no sign of the message yet gets until
    ``deadline`` (event-loop time), because a starting one reads its socket late. Connecting,
    sending, waiting and closing together end ``grace_seconds`` after ``deadline``.

    The outcome names the ``request_id`` only: brokers broadcast it, so it can be about an
    earlier attempt. The caller checks it against the delivery record.
    """
    request_id = frame["request_id"]
    loop = asyncio.get_running_loop()
    outcome: dict[str, Any] | None = None
    taken = False
    connected = False

    async def _answer(ws: Any) -> dict[str, Any]:
        nonlocal taken
        while True:
            raw = await ws.recv()
            try:
                received = json.loads(raw)
            except (ValueError, TypeError):
                continue
            if not isinstance(received, dict) or received.get("request_id") != request_id:
                continue
            if received.get("type") in _OUTCOME_FRAMES:
                return received
            if received.get("type") == "user_confirmed":
                taken = True

    try:
        async with (
            asyncio.timeout_at(deadline + grace_seconds),
            connect(url, **connect_kwargs) as ws,
        ):
            connected = True
            # Send at once: draining the start-up frames first can delay or drop the turn.
            await ws.send(json.dumps(frame))
            answer = asyncio.create_task(_answer(ws))
            try:
                await asyncio.wait({answer}, timeout=grace_seconds)
                if not answer.done() and not taken:
                    await asyncio.wait({answer}, timeout=max(0.0, deadline - loop.time()))
                if answer.done():
                    outcome = answer.result()
            finally:
                answer.cancel()
    except Exception as exc:  # noqa: BLE001 - every socket failure is an outcome here
        code = _close_code(exc)
        if outcome is None and (not connected or code in _NEVER_FORWARDED):
            return BrokerExchange(not_sent=exc, close_code=code)
    return BrokerExchange(outcome=outcome, taken=taken)
