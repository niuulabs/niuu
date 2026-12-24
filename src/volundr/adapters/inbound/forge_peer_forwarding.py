"""Answering a session's request that concerns another Forge of its owner.

``ForgeSessionAuthMiddleware`` verifies the session credential and applies the allow-list
and scope exactly as for a local request; when the target is not this Forge's it hands the
request here instead of to the local app. The request is then signed for the target
(``niuu.domain.forge_peering``) and carried by the Guild. The session's credential stays
here: it is removed from the query, and no header of the request travels.

A launch is placed here too: one that names another Forge, or needs tags or MCP servers
this Forge does not have, goes to a Forge that has them
(``volundr.domain.services.machine_placement``).

A Forge that cannot be asked is always named: in the error, or for a listing in the
``X-Forge-Unavailable-Instances`` headers.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from enum import StrEnum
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
    LaunchContext,
    PeerOperation,
    SessionClaim,
)
from niuu.domain.services.forge_session_policy import FORGE_PREFIX
from niuu.domain.tags import residual_selector
from niuu.forge_mcp.credentials import is_forge_session_token
from volundr.domain.project_ports import ProjectAccessDeniedError, ProjectConflictError
from volundr.domain.services.machine_placement import (
    ForgeMachines,
    Need,
    NoMachineError,
    Placement,
    choose,
)
from volundr.domain.services.peer_launch import PeerLaunches
from volundr.domain.services.projects import ProjectNotFoundError
from volundr.domain.session_connections import ResolvedConnectionsRecordError
from volundr.domain.session_runtimes import HOST_SELECTOR_KEY
from volundr.domain.session_size import SessionSize

logger = logging.getLogger(__name__)

UNAVAILABLE_INSTANCES_HEADER = "X-Forge-Unavailable-Instances"
UNAVAILABLE_DETAIL_HEADER = "X-Forge-Unavailable-Instance-Detail"
INSTANCE_HEADER = "X-Forge-Instance-Id"
SCOPE_HEADER = "X-Forge-Session-Scope"
#: Never sent to another Forge: the session's own credential, and the node selector the
#: forwarding already consumed.
_LOCAL_QUERY_KEYS = frozenset({"token", "access_token", "instance_id"})
_SESSIONS_PATH = f"{FORGE_PREFIX}/sessions"
_MACHINES_PATH = f"{FORGE_PREFIX}/machines"
#: Routes that relaunch a session, which takes the caller's connections with it.
_RELAUNCH_SUFFIXES = ("/start", "/resume")
_ACTIVITY_KEYS = ("last_activity_at", "last_active")


class RemoteKind(StrEnum):
    SESSIONS = "sessions"
    MACHINES = "machines"
    CREATE = "create"
    SESSION = "session"


@dataclass(frozen=True)
class RemoteRequest:
    """A verified session request that may concern more than this Forge.

    ``session_id`` and ``forge_id`` are for one session's request: the Forge the caller
    named, or ``None`` to look it up.
    """

    kind: RemoteKind
    session_id: UUID | None = None
    forge_id: str | None = None


@dataclass(frozen=True)
class _Unavailable:
    forge: GuildForge
    reason: str


class PeerForwarder:
    """Sends a session's request to the Forge that holds its target."""

    def __init__(
        self,
        client: GuildPeerClient,
        *,
        forge_name: str,
        discovery_timeout_seconds: float,
        launches: PeerLaunches,
    ) -> None:
        self._client = client
        self.forge_name = forge_name
        self._discovery_timeout_seconds = discovery_timeout_seconds
        self._launches = launches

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
            match remote.kind:
                case RemoteKind.SESSIONS:
                    response = await self._listing(claim, app, scope, receive)
                case RemoteKind.MACHINES:
                    response = await self._machines(claim, app, scope)
                case RemoteKind.CREATE:
                    response = await self._create(claim, app, scope, receive, send)
                case RemoteKind.SESSION:
                    response = await self._forward(claim, remote, scope, receive)
        except ForgePeerUnavailableError as exc:
            response = JSONResponse({"detail": str(exc)}, status_code=status.HTTP_502_BAD_GATEWAY)
        except NoMachineError as exc:
            response = JSONResponse({"detail": str(exc)}, status_code=status.HTTP_409_CONFLICT)
        # This runs ahead of the app's own handlers, so its refusals are answered here.
        except ProjectNotFoundError as exc:
            response = JSONResponse({"detail": str(exc)}, status_code=status.HTTP_404_NOT_FOUND)
        except ProjectAccessDeniedError as exc:
            response = JSONResponse({"detail": str(exc)}, status_code=status.HTTP_403_FORBIDDEN)
        except (ProjectConflictError, ResolvedConnectionsRecordError) as exc:
            response = JSONResponse({"detail": str(exc)}, status_code=status.HTTP_409_CONFLICT)
        if response is None:  # this Forge's own app already answered
            return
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
            if located is None:
                missing = f"Session not found on any Forge of this Guild: {remote.session_id}"
                return JSONResponse({"detail": missing}, status_code=status.HTTP_404_NOT_FOUND)
            forge_id = located
        launch = None
        if operation.method == "POST" and operation.path.endswith(_RELAUNCH_SUFFIXES):
            launch = await self._launches.context(claim, None)
        answer = await self._client.send(forge_id, claim, operation, launch=launch)
        return _relayed(answer, forge_id)

    async def _create(
        self, claim: SessionClaim, app: ASGIApp, scope: Scope, receive: Receive, send: Send
    ) -> Response | None:
        """Start a session here or on the Forge the launch names or needs.

        Returns ``None`` when this Forge's own app took the request.
        """
        raw = await _read_body(receive)
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        if not isinstance(body, dict):
            await app(scope, _replay(raw), send)
            return None
        launch_body = _normalized(body)
        if isinstance(launch_body, Response):
            return launch_body
        body = launch_body
        named = body.get("instance_id")
        need_or_refusal = _need(body)
        if isinstance(need_or_refusal, Response):
            return need_or_refusal
        need = need_or_refusal
        if not need and named in (None, self.forge_id):
            await app(scope, _replay(raw), send)
            return None

        held = await self._already_launched(claim, body)
        if isinstance(held, Response):
            return held
        if held is not None:
            # A retry goes back to the Forge that made the session, full or not.
            directory = {f.forge_id: f for f in await self._client.directory(claim)}
            forge = directory.get(held) or GuildForge(held, self.forge_name, "")
            body = _placed(body, need, _selector_on(forge, need))
            target = held
        else:
            # A named Forge is asked even with no need: one that cannot answer cannot take
            # a launch from here either, and says so before anything is sent to it.
            placement = await self._place(claim, app, scope, need, named)
            target = placement.forge.forge_id
            body = _placed(body, need, placement)

        coordination = body.get("coordination")
        if target == self.forge_id:
            raw = json.dumps(body).encode()
            await app(_with_length(scope, len(raw)), _replay(raw), send)
            return None
        project_id = None
        if isinstance(coordination, dict) and coordination.get("project_id"):
            try:
                project_id = UUID(str(coordination["project_id"]))
            except ValueError:
                return JSONResponse(
                    {"detail": "coordination.project_id must be a UUID"}, status_code=422
                )
            body["coordination"] = self._launches.with_project_parent(coordination)
        launch: LaunchContext = await self._launches.context(claim, project_id)
        operation = PeerOperation(method="POST", path=_SESSIONS_PATH, body=body)
        answer = await self._client.send(target, claim, operation, launch=launch)
        return _relayed(answer, target)

    async def _already_launched(
        self, claim: SessionClaim, body: dict[str, Any]
    ) -> str | Response | None:
        """The Forge that already holds the session of this launch's ``dispatch_id``."""
        if not body.get("dispatch_id"):
            return None
        try:
            dispatch_id = UUID(str(body["dispatch_id"]))
        except ValueError:
            return _invalid("dispatch_id must be a UUID")
        session_id = self._launches.dispatched_session_id(claim, dispatch_id)
        if session_id is None:
            return None
        if await self._launches.holds(session_id):
            return self.forge_id
        return await self._locate(claim, session_id)

    async def _place(
        self,
        claim: SessionClaim,
        app: ASGIApp,
        scope: Scope,
        need: Need,
        named: str | None,
    ) -> Placement:
        """This Forge when it can take the launch, without asking any other."""
        if named in (None, self.forge_id):
            # Its own machines and tools first, with no Guild involved: a launch this
            # Forge can take alone must not fail because the Guild is unreachable.
            try:
                own = await self._own_machines(app, scope, {})
                return choose([own], need, own_forge_id=self.forge_id)
            except NoMachineError:
                pass
        directory = {f.forge_id: f for f in await self._client.directory(claim)}
        if named is not None and named not in directory:
            raise NoMachineError(f"Forge {named} is not one of this session's owner's Forges")
        unavailable: list[_Unavailable] = []
        if named in (None, self.forge_id):
            # Again with this Forge's own tags, which only the Guild knows.
            own = await self._own_machines(app, scope, directory)
            try:
                return choose([own], need, own_forge_id=self.forge_id)
            except NoMachineError:
                if named is not None:
                    raise
        wanted = [f for f in directory.values() if named in (None, f.forge_id)]
        forges, unavailable = await self._ask_machines(
            claim, [f for f in wanted if f.forge_id != self.forge_id]
        )
        machines = [_as_machines(payload, forge) for forge, payload in forges]
        if any(f.forge_id == self.forge_id for f in wanted):
            machines.append(await self._own_machines(app, scope, directory))
        return choose(
            machines,
            need,
            own_forge_id=self.forge_id,
            unavailable=[f"{u.forge.name}: {u.reason}" for u in unavailable],
        )

    async def _local_machines(self, app: ASGIApp, scope: Scope) -> tuple[int, bytes]:
        local = {
            **scope,
            "method": "GET",
            "path": _MACHINES_PATH,
            "raw_path": _MACHINES_PATH.encode(),
            "query_string": b"",
        }
        code, _headers, body = await _capture(app, _with_length(local, 0), _replay(b""))
        return code, body

    async def _own_machines(
        self, app: ASGIApp, scope: Scope, directory: dict[str, GuildForge]
    ) -> ForgeMachines:
        code, body = await self._local_machines(app, scope)
        if code != status.HTTP_200_OK:
            raise NoMachineError(f"This Forge could not list its machines (HTTP {code})")
        own = directory.get(self.forge_id) or GuildForge(self.forge_id, self.forge_name, "")
        return _as_machines(json.loads(body), own)

    async def _ask_machines(
        self, claim: SessionClaim, forges: list[GuildForge]
    ) -> tuple[list[tuple[GuildForge, dict[str, Any]]], list[_Unavailable]]:
        operation = PeerOperation(method="GET", path=_MACHINES_PATH)
        answers = await asyncio.gather(*(self._ask(forge, claim, operation) for forge in forges))
        listed: list[tuple[GuildForge, dict[str, Any]]] = []
        unavailable: list[_Unavailable] = []
        for forge, answer in zip(forges, answers, strict=True):
            if isinstance(answer, _Unavailable):
                unavailable.append(answer)
                continue
            if answer.status_code != status.HTTP_200_OK:
                unavailable.append(_Unavailable(forge, answer.detail()))
                continue
            listed.append((forge, json.loads(answer.content)))
        return listed, unavailable

    async def _machines(self, claim: SessionClaim, app: ASGIApp, scope: Scope) -> Response:
        """Every Forge's machines and MCP servers, this one's first."""
        code, body = await self._local_machines(app, scope)
        if code != status.HTTP_200_OK:
            return Response(content=body, status_code=code, media_type="application/json")
        directory = {f.forge_id: f for f in await self._client.directory(claim)}
        own = directory.get(self.forge_id)
        listed, unavailable = await self._ask_machines(
            claim, [f for f in directory.values() if f.forge_id != self.forge_id]
        )
        entries = [
            {
                **json.loads(body),
                "instance_id": self.forge_id,
                "instance_name": self.forge_name,
                "tags": list(own.tags) if own else [],
            }
        ]
        entries.extend(
            {
                **payload,
                "instance_id": forge.forge_id,
                "instance_name": forge.name,
                "tags": list(forge.tags),
            }
            for forge, payload in listed
        )
        return _naming(JSONResponse({"forges": entries}), unavailable)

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

    async def _locate(self, claim: SessionClaim, session_id: UUID | None) -> str | Response | None:
        """The Forge that holds ``session_id``, asked of every other Forge of the owner.

        ``None`` when every one answered that it does not; a response when one refused or
        could not be asked.
        """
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
        return None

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
        return _naming(JSONResponse(sessions, headers={SCOPE_HEADER: "guild"}), unavailable)


def _naming(result: Response, unavailable: list[_Unavailable]) -> Response:
    """``result`` with the Forges missing from it named in its headers."""
    if not unavailable:
        return result
    logger.warning(
        "Guild listing without %s",
        "; ".join(f"{u.forge.name}: {u.reason}" for u in unavailable),
    )
    result.headers[UNAVAILABLE_INSTANCES_HEADER] = ",".join(u.forge.forge_id for u in unavailable)
    result.headers[UNAVAILABLE_DETAIL_HEADER] = json.dumps(
        [
            {"instance_id": u.forge.forge_id, "instance_name": u.forge.name, "reason": u.reason}
            for u in unavailable
        ]
    )
    return result


def _relayed(answer: PeerAnswer, forge_id: str) -> Response:
    return Response(
        content=answer.content,
        status_code=answer.status_code,
        media_type=answer.content_type,
        headers={INSTANCE_HEADER: forge_id} if answer.from_target else None,
    )


def _invalid(detail: str) -> Response:
    return JSONResponse({"detail": detail}, status_code=422)


#: The names a launch body may also use, as the Guild's facade accepts them.
_ALIASES = {"instanceId": "instance_id", "targetTags": "target_tags", "targetMatch": "target_match"}


def _normalized(body: dict[str, Any]) -> dict[str, Any] | Response:
    """The launch body under one set of names, with the fields placement reads typed."""
    normalized = dict(body)
    for alias, name in _ALIASES.items():
        if alias in normalized:
            value = normalized.pop(alias)
            normalized.setdefault(name, value)
    if normalized.get("instance_id") is not None and not isinstance(normalized["instance_id"], str):
        return _invalid("instance_id must be a string")
    normalized["instance_id"] = normalized.get("instance_id") or None
    if normalized["instance_id"] is None:
        del normalized["instance_id"]
    workload = normalized.get("workload_config")
    if workload is not None and not isinstance(workload, dict):
        return _invalid("workload_config must be an object")
    return normalized


def _selector_on(forge: GuildForge, need: Need) -> Placement:
    """What ``forge`` must still satisfy with a machine, its own tags counted."""
    residual = residual_selector(forge.tags, need.tags, need.match)
    selector = {"tags": list(residual[0]), "match": residual[1]} if residual else None
    return Placement(ForgeMachines(forge.forge_id, forge.name, forge.tags), selector)


def _need(body: dict[str, Any]) -> Need | Response:
    """What a launch body asks of the machine it runs on, or why it cannot be read."""
    workload = body.get("workload_config")
    workload = workload if isinstance(workload, dict) else {}
    selector = workload.get(HOST_SELECTOR_KEY)
    tags = body.get("target_tags")
    if tags and selector:
        return JSONResponse(
            {"detail": f"Send either target_tags or workload_config.{HOST_SELECTOR_KEY}, not both"},
            status_code=422,
        )
    match = body.get("target_match") or "all"
    if selector:
        if not isinstance(selector, dict):
            return JSONResponse(
                {"detail": f'{HOST_SELECTOR_KEY} must be {{"tags": [...], "match": ...}}'},
                status_code=422,
            )
        tags, match = selector.get("tags"), selector.get("match") or "all"
    servers = body.get("mcp_servers") or workload.get("mcp_servers")
    for name, value in (("tags", tags), ("mcp_servers", servers)):
        if value and not (isinstance(value, list) and all(isinstance(v, str) for v in value)):
            return JSONResponse({"detail": f"{name} must be a list of names"}, status_code=422)
    if match not in ("all", "any"):
        return JSONResponse({"detail": "match must be all or any"}, status_code=422)
    resources = body.get("resource_config") or {}
    if not isinstance(resources, dict):
        return _invalid("resource_config must be an object")
    try:
        size = SessionSize.requested(resources)
    except ValueError as exc:
        return _invalid(str(exc))
    return Need(tags=tuple(tags or ()), match=match, mcp_servers=tuple(servers or ()), size=size)


def _placed(body: dict[str, Any], need: Need, placement: Placement) -> dict[str, Any]:
    """The body as the chosen Forge takes it: no Forge selector, only the machine's."""
    placed = {
        key: value
        for key, value in body.items()
        if key not in ("instance_id", "target_tags", "target_match")
    }
    if not need.tags:
        return placed
    workload = dict(placed.get("workload_config") or {})
    workload.pop(HOST_SELECTOR_KEY, None)
    if placement.host_selector is not None:
        workload[HOST_SELECTOR_KEY] = placement.host_selector
    placed["workload_config"] = workload
    return placed


def _as_machines(payload: dict[str, Any], forge: GuildForge) -> ForgeMachines:
    try:
        return ForgeMachines.from_payload(
            payload, forge_id=forge.forge_id, name=forge.name, tags=forge.tags
        )
    except ValueError as exc:
        raise ForgePeerUnavailableError(f"Forge {forge.name} answered with {exc}") from exc


def _replay(body: bytes) -> Receive:
    """A ``receive`` that hands the app a body already read off the connection."""
    sent = False

    async def receive() -> Message:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return receive


def _with_length(scope: Scope, length: int) -> Scope:
    headers = [(k, v) for k, v in scope.get("headers", []) if k.lower() != b"content-length"]
    return {**scope, "headers": [*headers, (b"content-length", str(length).encode())]}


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
