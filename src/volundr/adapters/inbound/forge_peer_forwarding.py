"""Answering a session's request that concerns another Forge of its owner.

``ForgeSessionAuthMiddleware`` verifies the session credential and applies the allow-list
and scope exactly as for a local request; when the target is not this Forge's it hands the
request here instead of to the local app. The request is then signed for the target
(``niuu.domain.forge_peering``) and carried by the Guild. The session's credential stays
here: it is removed from the query, and no header of the request travels.

A Forge that cannot be asked is always named: in the error, or for a listing in the
``X-Forge-Unavailable-Instances`` headers.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl
from uuid import UUID

from fastapi import status
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from niuu.adapters.outbound.forge_peering_http import GuildPeerClient, PeerAnswer
from niuu.domain.forge_peering import (
    ForgePeerUnavailableError,
    GuildForge,
    PeerOperation,
    SessionClaim,
)
from niuu.domain.services.forge_session_policy import FORGE_PREFIX
from niuu.forge_mcp.credentials import is_forge_session_token

logger = logging.getLogger(__name__)

UNAVAILABLE_INSTANCES_HEADER = "X-Forge-Unavailable-Instances"
UNAVAILABLE_DETAIL_HEADER = "X-Forge-Unavailable-Instance-Detail"
INSTANCE_HEADER = "X-Forge-Instance-Id"
SCOPE_HEADER = "X-Forge-Session-Scope"
#: Never sent to another Forge: the session's own credential, and the node selector the
#: forwarding already consumed.
_LOCAL_QUERY_KEYS = frozenset({"token", "access_token", "instance_id"})
_SESSIONS_PATH = f"{FORGE_PREFIX}/sessions"
_ACTIVITY_KEYS = ("last_activity_at", "last_active")


@dataclass(frozen=True)
class RemoteRequest:
    """A verified session request that this Forge cannot answer alone.

    ``session_id`` is ``None`` for the Guild-wide listing. ``forge_id`` is the Forge the
    caller named; ``None`` means it is looked up.
    """

    session_id: UUID | None = None
    forge_id: str | None = None


@dataclass(frozen=True)
class _Unavailable:
    forge: GuildForge
    reason: str


class PeerForwarder:
    """Sends a session's request to the Forge that holds its target."""

    def __init__(
        self, client: GuildPeerClient, *, forge_name: str, discovery_timeout_seconds: float
    ) -> None:
        self._client = client
        self.forge_name = forge_name
        self._discovery_timeout_seconds = discovery_timeout_seconds

    @property
    def forge_id(self) -> str:
        return self._client.forge_id

    async def handle(
        self,
        claim: SessionClaim,
        remote: RemoteRequest,
        *,
        app: ASGIApp,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        try:
            if remote.session_id is None:
                response = await self._listing(claim, app, scope, receive)
            else:
                response = await self._forward(claim, remote, scope, receive)
        except ForgePeerUnavailableError as exc:
            response = JSONResponse({"detail": str(exc)}, status_code=status.HTTP_502_BAD_GATEWAY)
        await response(scope, receive, send)

    async def _others(self, claim: SessionClaim) -> list[GuildForge]:
        return [f for f in await self._client.directory(claim) if f.forge_id != self.forge_id]

    async def _forward(
        self, claim: SessionClaim, remote: RemoteRequest, scope: Scope, receive: Receive
    ) -> Response:
        body = await _read_body(receive)
        parsed: dict[str, Any] | None = None
        if body:
            try:
                parsed = json.loads(body)
            except ValueError:
                parsed = None
            if not isinstance(parsed, dict):
                return JSONResponse(
                    {"detail": "The request body must be a JSON object"}, status_code=400
                )
        operation = PeerOperation(
            method=str(scope.get("method", "")),
            path=str(scope.get("path", "")),
            query=_forwardable_query(scope),
            body=parsed,
        )
        forge_id = remote.forge_id
        if forge_id is None:
            located = await self._locate(claim, remote.session_id)
            if isinstance(located, Response):
                return located
            forge_id = located
        answer = await self._client.send(forge_id, claim, operation)
        return Response(
            content=answer.content,
            status_code=answer.status_code,
            media_type=answer.content_type,
            headers={INSTANCE_HEADER: forge_id} if answer.from_target else None,
        )

    async def _ask(
        self, forge: GuildForge, claim: SessionClaim, operation: PeerOperation
    ) -> PeerAnswer | _Unavailable:
        try:
            async with asyncio.timeout(self._discovery_timeout_seconds):
                answer = await self._client.send(forge.forge_id, claim, operation)
        except TimeoutError:
            return _Unavailable(
                forge,
                f"did not answer within {self._discovery_timeout_seconds:g}s "
                "(guild.peering.discovery_timeout_seconds)",
            )
        except ForgePeerUnavailableError as exc:
            return _Unavailable(forge, str(exc))
        if not answer.from_target:
            return _Unavailable(forge, answer.detail())
        return answer

    async def _locate(self, claim: SessionClaim, session_id: UUID | None) -> str | Response:
        """The Forge that holds ``session_id``, asked of every other Forge of the owner."""
        forges = await self._others(claim)
        operation = PeerOperation(method="GET", path=f"{_SESSIONS_PATH}/{session_id}")
        answers = await asyncio.gather(*(self._ask(forge, claim, operation) for forge in forges))
        unavailable: list[_Unavailable] = []
        for forge, answer in zip(forges, answers, strict=True):
            if isinstance(answer, _Unavailable):
                unavailable.append(answer)
                continue
            if answer.status_code == status.HTTP_200_OK:
                return forge.forge_id
            if answer.status_code == status.HTTP_403_FORBIDDEN:
                return JSONResponse({"detail": answer.detail()}, status_code=403)
            if answer.status_code != status.HTTP_404_NOT_FOUND:
                unavailable.append(_Unavailable(forge, answer.detail()))
        if unavailable:
            named = "; ".join(f"{u.forge.name}: {u.reason}" for u in unavailable)
            return JSONResponse(
                {
                    "detail": f"Session {session_id} was not found, and not every Forge "
                    f"could be asked: {named}"
                },
                status_code=status.HTTP_502_BAD_GATEWAY,
            )
        return JSONResponse(
            {"detail": f"Session not found on any Forge of this Guild: {session_id}"},
            status_code=status.HTTP_404_NOT_FOUND,
        )

    async def _listing(
        self, claim: SessionClaim, app: ASGIApp, scope: Scope, receive: Receive
    ) -> Response:
        """This Forge's own listing plus the same listing from every other Forge."""
        query = dict(_forwardable_query(scope))
        if "changed_since" in query:
            return JSONResponse(
                {"detail": "changed_since lists one Forge's inventory: use scope=local"},
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        code, headers, body = await _capture(app, scope, receive)
        if code != status.HTTP_200_OK:
            return Response(content=body, status_code=code, headers=headers)
        sessions = [
            {
                **item,
                "instance_id": item.get("instance_id") or self.forge_id,
                "instance_name": item.get("instance_name") or self.forge_name,
            }
            for item in json.loads(body)
        ]
        query["scope"] = "local"
        operation = PeerOperation(method="GET", path=_SESSIONS_PATH, query=tuple(query.items()))
        forges = await self._others(claim)
        answers = await asyncio.gather(*(self._ask(forge, claim, operation) for forge in forges))
        unavailable: list[_Unavailable] = []
        for forge, answer in zip(forges, answers, strict=True):
            if isinstance(answer, _Unavailable):
                unavailable.append(answer)
                continue
            if answer.status_code != status.HTTP_200_OK:
                unavailable.append(_Unavailable(forge, answer.detail()))
                continue
            sessions.extend(
                {**item, "instance_id": forge.forge_id, "instance_name": forge.name}
                for item in json.loads(answer.content)
            )
        if "limit" in query:
            sessions.sort(key=_activity, reverse=True)
            sessions = sessions[: int(query["limit"])]
        result = JSONResponse(sessions, headers={SCOPE_HEADER: "guild"})
        if unavailable:
            logger.warning(
                "Guild listing without %s",
                "; ".join(f"{u.forge.name}: {u.reason}" for u in unavailable),
            )
            result.headers[UNAVAILABLE_INSTANCES_HEADER] = ",".join(
                u.forge.forge_id for u in unavailable
            )
            result.headers[UNAVAILABLE_DETAIL_HEADER] = json.dumps(
                [
                    {
                        "instance_id": u.forge.forge_id,
                        "instance_name": u.forge.name,
                        "reason": u.reason,
                    }
                    for u in unavailable
                ]
            )
        return result


def _activity(item: dict[str, Any]) -> str:
    return next((str(item[key]) for key in _ACTIVITY_KEYS if item.get(key)), "")


def _forwardable_query(scope: Scope) -> tuple[tuple[str, str], ...]:
    pairs = parse_qsl((scope.get("query_string") or b"").decode("latin-1"), keep_blank_values=True)
    return tuple(
        (key, value)
        for key, value in pairs
        if key not in _LOCAL_QUERY_KEYS and not is_forge_session_token(value)
    )


async def _read_body(receive: Receive) -> bytes:
    body = bytearray()
    while True:
        message = await receive()
        if message["type"] != "http.request":
            break
        body.extend(message.get("body", b""))
        if not message.get("more_body"):
            break
    return bytes(body)


async def _capture(app: ASGIApp, scope: Scope, receive: Receive) -> tuple[int, dict, bytes]:
    """Run the local app for this request and take its answer instead of sending it."""
    code = status.HTTP_500_INTERNAL_SERVER_ERROR
    headers: dict[str, str] = {}
    body = bytearray()

    async def collect(message: Message) -> None:
        nonlocal code
        if message["type"] == "http.response.start":
            code = message["status"]
            headers.update(
                {k.decode("latin-1"): v.decode("latin-1") for k, v in message.get("headers", [])}
            )
        elif message["type"] == "http.response.body":
            body.extend(message.get("body", b""))

    await app(scope, receive, collect)
    return code, headers, bytes(body)
