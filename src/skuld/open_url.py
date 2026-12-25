"""``open-url``: a session asks the user's device to open a link (LEX-3033, master LEX-3032).

The agent runs the ``open-url`` PATH shim, which POSTs to ``/api/open-url`` on the
broker's loopback with the per-start token. The broker validates the URL
(:mod:`niuu.domain.open_url`), records a durable ``open_url`` tool_use turn — the card
the Lexi app renders — and a Forge ``attention`` notification. The app reports what the
user did through Forge (``POST /sessions/{id}/open-url/{request_id}/result``, proxied
here as ``POST /api/open-url/{request_id}/result``); the first result wins. Opening,
declining or expiring records one durable ``tool_result`` turn answering the card, so
every device shows the final state and the agent can read it.

The requests are rebuilt from the conversation after a broker restart: a card without
its result is still pending, or expires then if its time has passed.

Logs name the request id, scheme and host only — never the path, query or fragment,
which can carry tokens. The transcript holds the full URL: the user must see what
they open.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import secrets
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from niuu.domain.notifications import (
    MAX_TITLE_CHARS,
    NotificationDraft,
    NotificationKind,
    NotificationSeverity,
    build_notification_turn,
)
from niuu.domain.open_url import (
    OPEN_URL_METADATA_KEY,
    OPEN_URL_REQUEST_ID_RE,
    OPEN_URL_TOOL_NAME,
    OpenUrlRefusedError,
    OpenUrlStatus,
    RefusalCode,
    iso_z,
    normalize_open_url,
    normalize_reason,
    normalize_result,
    request_tool_input,
    resolution_part,
    resolution_payload,
)
from skuld.conversation_models import ConversationTurn, turn_record

logger = logging.getLogger("skuld.open_url")

OPEN_URL_PATH = "/api/open-url"
REQUEST_ID_PREFIX = "ou_"
NOTIFICATION_TURN_PREFIX = "nt_"
RESOLVED_TURN_SUFFIX = "_resolved"
_STATUS_TEXT = {
    OpenUrlStatus.OPENED: "Opened",
    OpenUrlStatus.DECLINED: "Declined",
    OpenUrlStatus.EXPIRED: "Expired",
}
_DEVICE_TEXT = {"iphone": "iPhone", "mac": "Mac", "ipad": "iPad"}


def new_request_id() -> str:
    return REQUEST_ID_PREFIX + secrets.token_hex(16)


def _parse_iso(text: str) -> datetime | None:
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


@dataclass
class OpenUrlRequest:
    request_id: str
    url: str
    display_host: str
    reason: str
    expires_at: datetime
    session_name: str
    status: OpenUrlStatus = OpenUrlStatus.PENDING
    device: str | None = None
    device_name: str | None = None
    resolved_at: str | None = None
    waiters: set[asyncio.Future] = field(default_factory=set)

    @property
    def scheme(self) -> str:
        return urlsplit(self.url).scheme

    @property
    def host(self) -> str:
        return urlsplit(self.url).hostname or ""

    def state(self) -> dict[str, Any]:
        out: dict[str, Any] = {"request_id": self.request_id, "status": self.status.value}
        if self.device:
            out["device"] = self.device
        if self.device_name:
            out["device_name"] = self.device_name
        if self.resolved_at:
            out["resolved_at"] = self.resolved_at
        out["expires_at"] = iso_z(self.expires_at)
        return out


def _fit(text: str, limit: int) -> str:
    """``text`` cut to ``limit`` characters with a visible ellipsis when cut."""
    return text if len(text) <= limit else text[: limit - 1] + "…"


class OpenUrlBook:
    """The broker's open-url requests: create, resolve once, expire once, rebuild."""

    def __init__(
        self,
        broker_getter: Callable[[], Any],
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._broker_getter = broker_getter
        self.clock = clock
        self.requests: dict[str, OpenUrlRequest] = {}
        self._timers: dict[str, asyncio.TimerHandle] = {}
        self._tasks: set[asyncio.Task] = set()

    # --- lifecycle -------------------------------------------------------------------

    def clear(self) -> None:
        for handle in self._timers.values():
            handle.cancel()
        self._timers.clear()
        self.requests.clear()

    async def create(self, body: Any) -> dict[str, Any]:
        broker = self._broker_getter()
        cfg = broker._settings.open_url
        body = body if isinstance(body, dict) else {}
        target = normalize_open_url(body.get("url"))
        reason = normalize_reason(body.get("reason"))
        ttl = body.get("ttl")
        if ttl is None:
            ttl = cfg.default_ttl_seconds
        if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl <= 0:
            raise OpenUrlRefusedError(RefusalCode.TTL, "ttl must be a positive number of seconds")
        if ttl > cfg.max_ttl_seconds:
            raise OpenUrlRefusedError(
                RefusalCode.TTL,
                f"ttl {ttl}s is longer than open_url.max_ttl_seconds={cfg.max_ttl_seconds}",
            )
        now = self.clock()
        request = OpenUrlRequest(
            request_id=new_request_id(),
            url=target.url,
            display_host=target.display_host,
            reason=reason,
            expires_at=(now + timedelta(seconds=ttl)).replace(microsecond=0),
            session_name=str(broker._settings.session.name or broker.session_id),
        )
        self.requests[request.request_id] = request
        await self._emit(broker, self._request_turn(request))
        notified = await self._notify(broker, request)
        self._arm_timer(request)
        logger.info(
            "open-url: %s requested %s://%s (expires %s, notified=%s)",
            request.request_id,
            target.scheme,
            target.host,
            iso_z(request.expires_at),
            notified,
        )
        return {
            "request_id": request.request_id,
            "status": request.status.value,
            "display_host": request.display_host,
            "expires_at": iso_z(request.expires_at),
            "notified": notified,
            "default_wait_seconds": cfg.default_wait_seconds,
        }

    def lookup(self, request_id: str) -> OpenUrlRequest:
        if not OPEN_URL_REQUEST_ID_RE.fullmatch(request_id):
            raise HTTPException(404, "unknown open-url request")
        request = self.requests.get(request_id)
        if request is None:
            raise HTTPException(404, "unknown open-url request")
        return request

    async def settle_expiry(self, request: OpenUrlRequest) -> None:
        """Expire ``request`` now if it is pending and its time has passed (lazy expiry)."""
        if request.status is OpenUrlStatus.PENDING and self.clock() >= request.expires_at:
            await self._resolve(request, OpenUrlStatus.EXPIRED)

    async def result(self, request: OpenUrlRequest, body: Any) -> tuple[int, dict[str, Any]]:
        """Apply the app's result: 200 first, 409 already resolved, 410 expired."""
        outcome, device, device_name = normalize_result(body)
        await self.settle_expiry(request)
        if request.status is OpenUrlStatus.EXPIRED:
            return 410, {**request.state(), "detail": "this open-url request has expired"}
        if request.status is not OpenUrlStatus.PENDING:
            where = f" on {request.device}" if request.device else ""
            return 409, {
                **request.state(),
                "detail": f"this open-url request was already {request.status.value}{where}",
            }
        await self._resolve(request, OpenUrlStatus(outcome), device=device, device_name=device_name)
        return 200, request.state()

    async def wait(self, request: OpenUrlRequest, seconds: float) -> None:
        """Block until ``request`` resolves, it expires, or ``seconds`` pass."""
        await self.settle_expiry(request)
        if request.status is not OpenUrlStatus.PENDING or seconds <= 0:
            return
        remaining = (request.expires_at - self.clock()).total_seconds()
        future = asyncio.get_running_loop().create_future()
        request.waiters.add(future)
        try:
            await asyncio.wait_for(asyncio.shield(future), timeout=min(seconds, remaining))
        except TimeoutError:
            pass
        finally:
            request.waiters.discard(future)
        await self.settle_expiry(request)

    async def rebuild(self, turns: Sequence[Any]) -> int:
        """Recover the requests from the conversation after a restart; expire the overdue.

        Returns how many are still pending."""
        self.clear()
        results: dict[str, dict] = {}
        for turn in turns:
            metadata = _field(turn, "metadata") or {}
            for part in _field(turn, "parts") or []:
                if not isinstance(part, dict):
                    continue
                if (
                    part.get("type") == "tool_use"
                    and part.get("name") == OPEN_URL_TOOL_NAME
                    and metadata.get(OPEN_URL_METADATA_KEY)
                ):
                    request = _request_from_input(part.get("input"))
                    if request is not None:
                        self.requests[request.request_id] = request
                elif part.get("type") == "tool_result" and str(
                    part.get("tool_use_id") or ""
                ).startswith(REQUEST_ID_PREFIX):
                    payload = _json_object(part.get("content"))
                    if payload is not None:
                        results[str(part["tool_use_id"])] = payload
        for request_id, payload in results.items():
            request = self.requests.get(request_id)
            if request is None:
                continue
            try:
                request.status = OpenUrlStatus(payload.get("status"))
            except ValueError:
                continue
            request.device = payload.get("device") or None
            request.device_name = payload.get("device_name") or None
            request.resolved_at = payload.get("resolved_at") or None
        pending = 0
        for request in list(self.requests.values()):
            await self.settle_expiry(request)
            if request.status is OpenUrlStatus.PENDING:
                self._arm_timer(request)
                pending += 1
        if self.requests:
            logger.info("open-url: rebuilt %d requests (%d pending)", len(self.requests), pending)
        return pending

    # --- internals -------------------------------------------------------------------

    async def _resolve(
        self,
        request: OpenUrlRequest,
        status: OpenUrlStatus,
        *,
        device: str | None = None,
        device_name: str | None = None,
    ) -> None:
        # Set synchronously before any await: the first writer wins.
        request.status = status
        request.device = device
        request.device_name = device_name
        request.resolved_at = iso_z(self.clock())
        handle = self._timers.pop(request.request_id, None)
        if handle is not None:
            handle.cancel()
        for future in list(request.waiters):
            if not future.done():
                future.set_result(None)
        payload = resolution_payload(
            status=status.value,
            resolved_at=request.resolved_at,
            device=device,
            device_name=device_name,
        )
        text = _STATUS_TEXT[status]
        if device:
            text += f" on {device_name or _DEVICE_TEXT.get(device, device)}"
        turn = ConversationTurn(
            id=str(uuid.uuid4()),
            role="assistant",
            parts=[resolution_part(request.request_id, payload)],
            content=f"{text}: {request.display_host}",
            metadata={
                "cost": None,
                "model": None,
                "usage": {},
                OPEN_URL_METADATA_KEY: True,
                "open_url_status": status.value,
            },
        )
        broker = self._broker_getter()
        await self._emit(broker, turn)
        await self._notify_resolved(broker, request, text)
        logger.info(
            "open-url: %s %s%s", request.request_id, status.value, f" on {device}" if device else ""
        )

    def _request_turn(self, request: OpenUrlRequest) -> ConversationTurn:
        tool_input = request_tool_input(
            request_id=request.request_id,
            url=request.url,
            display_host=request.display_host,
            reason=request.reason,
            expires_at=iso_z(request.expires_at),
            session_name=request.session_name,
        )
        return ConversationTurn(
            id=str(uuid.uuid4()),
            role="assistant",
            parts=[
                {
                    "id": request.request_id,
                    "name": OPEN_URL_TOOL_NAME,
                    "type": "tool_use",
                    "input": tool_input,
                }
            ],
            content=request.reason or f"Open {request.display_host}",
            metadata={"cost": None, "model": None, "usage": {}, OPEN_URL_METADATA_KEY: True},
        )

    async def _notify(self, broker: Any, request: OpenUrlRequest) -> bool:
        """Raise the Forge ``attention`` notification the notify tool would raise.

        It is the same durable notification turn ``notify`` appends; Forge projects it
        into the feed and pushes it by the user's rules. Without a durable log
        (``volundr_api_url`` unset or ``event_log_enabled=false``) it reaches this
        session's live clients only, and ``notified`` says so."""
        title = _fit(
            f"{request.session_name} wants to open {request.display_host}", MAX_TITLE_CHARS
        )
        draft = NotificationDraft(
            kind=NotificationKind.ATTENTION,
            severity=NotificationSeverity.INFO,
            title=title,
            body=request.reason,
            correlation_id=request.request_id,
            question=False,
        )
        turn_id = NOTIFICATION_TURN_PREFIX + request.request_id.removeprefix(REQUEST_ID_PREFIX)
        turn = ConversationTurn(
            **build_notification_turn(
                draft,
                turn_id=turn_id,
                session_id=str(broker.session_id),
                created_at=datetime.now(UTC).isoformat(),
            )
        )
        await self._emit(broker, turn)
        return bool(broker._settings.event_log_enabled and broker.volundr_api_url)

    async def _notify_resolved(self, broker: Any, request: OpenUrlRequest, text: str) -> None:
        """Close the request's attention notice: an ``info`` notice that ``resolves`` its
        correlation id (the request id), so the feed shows it done on every device."""
        draft = NotificationDraft(
            kind=NotificationKind.INFO,
            severity=NotificationSeverity.INFO,
            title=_fit(f"{text}: {request.display_host}", MAX_TITLE_CHARS),
            correlation_id=request.request_id,
            resolves=[request.request_id],
            question=False,
        )
        turn_id = (
            NOTIFICATION_TURN_PREFIX
            + request.request_id.removeprefix(REQUEST_ID_PREFIX)
            + RESOLVED_TURN_SUFFIX
        )
        turn = ConversationTurn(
            **build_notification_turn(
                draft,
                turn_id=turn_id,
                session_id=str(broker.session_id),
                created_at=datetime.now(UTC).isoformat(),
            )
        )
        await self._emit(broker, turn)

    async def _emit(self, broker: Any, turn: ConversationTurn) -> None:
        # Same durable path as present-file: history + durable log first, then live.
        broker._append_turn(turn)
        await broker._channels.broadcast({"type": "conversation.turn", "turn": turn_record(turn)})

    def _arm_timer(self, request: OpenUrlRequest) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no loop (a synchronous caller); lazy expiry still applies
        delay = max(0.0, (request.expires_at - self.clock()).total_seconds())
        request_id = request.request_id

        def fire() -> None:
            self._timers.pop(request_id, None)
            task = loop.create_task(self._expire_by_timer(request_id))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

        self._timers[request_id] = loop.call_later(delay, fire)

    async def _expire_by_timer(self, request_id: str) -> None:
        request = self.requests.get(request_id)
        if request is None:
            return
        try:
            await self.settle_expiry(request)
        except Exception:
            # Nothing awaits a timer: say so at error level; the next status read or
            # result for this request retries the expiry (lazy expiry).
            logger.exception("open-url: %s could not record its expiry", request_id)


def _field(turn: Any, name: str) -> Any:
    return turn.get(name) if isinstance(turn, dict) else getattr(turn, name, None)


def _json_object(content: Any) -> dict | None:
    if isinstance(content, dict):
        return content
    if not isinstance(content, str):
        return None
    try:
        value = json.loads(content)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _request_from_input(raw: Any) -> OpenUrlRequest | None:
    if not isinstance(raw, dict):
        return None
    request_id = str(raw.get("request_id") or "")
    expires_at = _parse_iso(str(raw.get("expires_at") or ""))
    if not OPEN_URL_REQUEST_ID_RE.fullmatch(request_id) or expires_at is None:
        return None
    return OpenUrlRequest(
        request_id=request_id,
        url=str(raw.get("url") or ""),
        display_host=str(raw.get("display_host") or ""),
        reason=str(raw.get("reason") or ""),
        expires_at=expires_at,
        session_name=str(raw.get("session_name") or ""),
    )


def _refusal(exc: OpenUrlRefusedError) -> JSONResponse:
    logger.info("open-url: refused (%s)", exc.code.value)
    return JSONResponse({"detail": exc.message, "code": exc.code.value}, status_code=400)


async def _json_body(request: Request) -> Any:
    raw = await request.body()
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except ValueError:
        raise HTTPException(400, "body must be a JSON object") from None


def register_open_url_routes(
    app: FastAPI,
    book: OpenUrlBook,
    *,
    dependencies: Sequence[Depends],
    server_wait_seconds: Callable[[], float],
    holds_session_token: Callable[[Request], bool],
) -> None:
    """Mount the open-url routes: create and status for the shim (loopback token), and
    the result route Forge proxies for the app (owner role, like every unlisted route).

    A status wait holds at most ``server_wait_seconds`` (the shim polls again to its own
    deadline), so a pending ``--wait`` never holds the broker's graceful shutdown past
    Forge's stop timeout. A result that presents the session's loopback token is the
    session itself, not the user's device, and is refused with 403."""

    @app.post(OPEN_URL_PATH, dependencies=list(dependencies))
    async def create_open_url(request: Request) -> Any:
        try:
            return await book.create(await _json_body(request))
        except OpenUrlRefusedError as exc:
            return _refusal(exc)

    @app.get(OPEN_URL_PATH + "/{request_id}", dependencies=list(dependencies))
    async def get_open_url(request_id: str, wait: float | None = None) -> dict[str, Any]:
        record = book.lookup(request_id)
        if wait is not None:
            if not math.isfinite(wait) or wait < 0:
                # NaN would pass a "< 0" check and min(), and never time out.
                raise HTTPException(400, "wait must be a finite number of seconds, zero or more")
            await book.wait(record, min(wait, server_wait_seconds()))
        await book.settle_expiry(record)
        return record.state()

    @app.post(OPEN_URL_PATH + "/{request_id}/result")
    async def post_open_url_result(request_id: str, request: Request) -> Any:
        if holds_session_token(request):
            logger.warning("open-url: refused a result presenting the session's own token")
            raise HTTPException(
                403, "an open-url result comes from the user's device through Forge"
            )
        record = book.lookup(request_id)
        try:
            code, payload = await book.result(record, await _json_body(request))
        except OpenUrlRefusedError as exc:
            return _refusal(exc)
        return JSONResponse(payload, status_code=code)
