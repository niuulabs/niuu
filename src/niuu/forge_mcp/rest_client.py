"""``ForgeClient`` over Forge's REST API (``/api/v1/forge``) through an httpx client.

Two hosts use it:

* the Skuld broker, over its existing authenticated Forge client, with the
  session's scoped token (when it has one) as the bearer for MCP calls only;
* Forge's own HTTP MCP endpoint, in process (an ASGI transport to the Forge app)
  with the *caller's* credential headers, so every tool call re-enters Forge's
  normal authentication and the session-token allow-list.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import quote

import httpx

from niuu.domain.notifications import NotificationDraft, draft_payload
from niuu.forge_mcp.models import ForgeApiError
from niuu.forge_mcp.ports import ForgeClient, MachineListing, SessionListing

FORGE_API_PREFIX = "/api/v1/forge"
_ERROR_DETAIL_CHARS = 500
#: Set by a listing that could not include every Forge (the Guild facade names ids, a
#: Forge with ``guild.peering`` also sends names and reasons).
_UNAVAILABLE_HEADER = "X-Forge-Unavailable-Instances"
_UNAVAILABLE_DETAIL_HEADER = "X-Forge-Unavailable-Instance-Detail"


def _unavailable(response: httpx.Response) -> tuple[str, ...]:
    detail = response.headers.get(_UNAVAILABLE_DETAIL_HEADER)
    if detail:
        return tuple(
            f"{item['instance_name']} (instance_id {item['instance_id']}): {item['reason']}"
            for item in json.loads(detail)
        )
    ids = response.headers.get(_UNAVAILABLE_HEADER, "")
    return tuple(f"instance_id {item}" for item in ids.split(",") if item)


def _code(response: httpx.Response) -> str | None:
    """The ``code`` of a coded refusal (``{"detail": {"code", "message"}}``), else ``None``."""
    try:
        body = response.json()
    except ValueError:
        return None
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict) and isinstance(detail.get("code"), str):
        return detail["code"]
    return None


def _error(response: httpx.Response) -> ForgeApiError:
    return ForgeApiError(_detail(response), status=response.status_code, code=_code(response))


def _detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:_ERROR_DETAIL_CHARS]
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict) and detail.get("message"):
        # Coded refusals (e.g. storage_full): the message names the remedy.
        code = f"{detail['code']}: " if detail.get("code") else ""
        return f"{code}{detail['message']}"[:_ERROR_DETAIL_CHARS]
    if detail is not None:
        return str(detail)[:_ERROR_DETAIL_CHARS]
    return response.text[:_ERROR_DETAIL_CHARS]


class RestForgeClient(ForgeClient):
    """Forge REST through an httpx client supplied by the host.

    ``headers`` are sent with every call (e.g. the scoped ``Authorization``).
    ``single_node`` marks a client that talks to one Forge node directly rather
    than a Guild facade: it refuses an ``instance_id`` instead of silently acting
    on its own node.
    """

    def __init__(
        self,
        *,
        http_client: Callable[[], Awaitable[httpx.AsyncClient]],
        headers: Mapping[str, str],
        timeout_s: float,
        single_node: bool = False,
    ) -> None:
        self._http_client = http_client
        self._headers = dict(headers)
        self._timeout_s = timeout_s
        self._single_node = single_node

    def _instance_params(self, instance_id: str | None) -> dict[str, str]:
        if not instance_id:
            return {}
        if self._single_node:
            raise ForgeApiError(
                "this Forge MCP endpoint acts only on the node that serves it; omit "
                "instance_id, or connect to the owning node's endpoint",
                status=422,
            )
        return {"instance_id": instance_id}

    async def _response(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json: dict[str, Any] | None = None,
        timeout_s: float | None = None,
    ) -> httpx.Response:
        client = await self._http_client()
        try:
            response = await client.request(
                method,
                f"{FORGE_API_PREFIX}{path}",
                params=params or None,
                json=json,
                headers=self._headers or None,
                timeout=self._timeout_s if timeout_s is None else timeout_s,
            )
        except httpx.RequestError as exc:
            raise ForgeApiError(f"{type(exc).__name__}: {exc}") from exc
        if response.status_code >= 400:
            raise _error(response)
        return response

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        return self._body(path, await self._response(method, path, **kwargs))

    def _body(self, path: str, response: httpx.Response) -> Any:
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError as exc:
            raise ForgeApiError(
                f"non-JSON response from {path}", status=response.status_code
            ) from exc

    async def _raw(
        self,
        method: str,
        path: str,
        *,
        content: bytes | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        client = await self._http_client()
        try:
            response = await client.request(
                method,
                f"{FORGE_API_PREFIX}{path}",
                content=content,
                headers={**self._headers, **(headers or {})} or None,
                timeout=self._timeout_s,
            )
        except httpx.RequestError as exc:
            raise ForgeApiError(f"{type(exc).__name__}: {exc}") from exc
        if response.status_code >= 400:
            raise _error(response)
        return response

    async def _object(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        body = await self._request(method, path, **kwargs)
        if not isinstance(body, dict):
            raise ForgeApiError(f"unexpected response shape from {path}")
        return body

    async def list_notifications(self, params: dict[str, str]) -> dict[str, Any]:
        return await self._object("GET", "/notifications", params=params)

    async def list_sessions(self, params: dict[str, str]) -> list[dict[str, Any]]:
        return (await self.list_sessions_listing(params)).sessions

    async def list_sessions_listing(self, params: dict[str, str]) -> SessionListing:
        response = await self._response("GET", "/sessions", params=params)
        body = self._body("/sessions", response)
        if not isinstance(body, list):
            raise ForgeApiError("unexpected response shape from /sessions")
        return SessionListing(sessions=body, unavailable=_unavailable(response))

    async def list_machines(self) -> MachineListing:
        response = await self._response("GET", "/machines", params={"scope": "guild"})
        body = self._body("/machines", response)
        if not isinstance(body, dict):
            raise ForgeApiError("unexpected response shape from /machines")
        # A Forge without peering answers for itself alone, whatever the scope asked.
        forges = body["forges"] if "forges" in body else [body]
        return MachineListing(forges=forges, unavailable=_unavailable(response))

    async def get_session(self, session_id: str, *, instance_id: str | None) -> dict[str, Any]:
        return await self._object(
            "GET", f"/sessions/{quote(session_id)}", params=self._instance_params(instance_id)
        )

    async def list_session_people(self, session_id: str) -> list[dict[str, Any]]:
        path = f"/sessions/{quote(session_id)}/people"
        body = await self._request("GET", path)
        if not isinstance(body, list):
            raise ForgeApiError(f"unexpected response shape from {path}")
        return body

    async def create_person_question(
        self, session_id: str, *, user_id: str, question: str, request_id: str
    ) -> dict[str, Any]:
        return await self._object(
            "POST",
            f"/sessions/{quote(session_id)}/person-questions",
            json={"user_id": user_id, "question": question, "request_id": request_id},
        )

    async def answer_person_question(
        self, session_id: str, question_id: str, *, answered_by_user_id: str, answered_by_name: str
    ) -> dict[str, Any]:
        return await self._object(
            "POST",
            f"/sessions/{quote(session_id)}/person-questions/{quote(question_id)}/answer",
            json={"answered_by_user_id": answered_by_user_id, "answered_by_name": answered_by_name},
        )

    async def get_conversation(
        self, session_id: str, *, turns: int, instance_id: str | None
    ) -> dict[str, Any]:
        params = {"detail": "shallow", "limit": str(turns), **self._instance_params(instance_id)}
        return await self._object(
            "GET", f"/sessions/{quote(session_id)}/conversation", params=params
        )

    async def send_message(
        self,
        session_id: str,
        *,
        content: str,
        request_id: str,
        instance_id: str | None,
        in_reply_to: str = "",
        urgent: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"content": content, "request_id": request_id}
        if in_reply_to:
            body["in_reply_to"] = in_reply_to
        if urgent:
            body["urgent"] = True
        return await self._object(
            "POST",
            f"/sessions/{quote(session_id)}/messages",
            params=self._instance_params(instance_id),
            json=body,
        )

    async def post_room_message(
        self, host_session_id: str, *, room_id: str, content: str
    ) -> dict[str, Any]:
        return await self._object(
            "POST",
            f"/sessions/{quote(host_session_id)}/room/session-message",
            json={"room_id": room_id, "content": content},
        )

    async def get_message_delivery(
        self, session_id: str, *, request_id: str, instance_id: str | None
    ) -> dict[str, Any]:
        return await self._object(
            "GET",
            f"/sessions/{quote(session_id)}/message-deliveries/{quote(request_id)}",
            params=self._instance_params(instance_id),
        )

    async def create_session(self, body: dict[str, Any]) -> dict[str, Any]:
        return await self._object("POST", "/sessions", json=body)

    async def start_session(self, session_id: str, *, instance_id: str | None) -> dict[str, Any]:
        return await self._object(
            "POST",
            f"/sessions/{quote(session_id)}/start",
            params=self._instance_params(instance_id),
        )

    async def stop_session(self, session_id: str, *, instance_id: str | None) -> dict[str, Any]:
        return await self._object(
            "POST",
            f"/sessions/{quote(session_id)}/stop",
            params=self._instance_params(instance_id),
        )

    async def resize_session(
        self, session_id: str, body: dict[str, Any], *, instance_id: str | None
    ) -> dict[str, Any]:
        return await self._object(
            "PATCH",
            f"/sessions/{quote(session_id)}/resources",
            params=self._instance_params(instance_id),
            json=body,
            # Forge may wait that long for the kubelet; the call waits for its answer.
            timeout_s=max(self._timeout_s, float(body.get("wait_seconds", 0)) + 15.0),
        )

    async def reconnect_mcp(
        self, session_id: str, servers: list[str] | None, *, instance_id: str | None
    ) -> dict[str, Any]:
        return await self._object(
            "POST",
            f"/sessions/{quote(session_id)}/mcp/reconnect",
            params=self._instance_params(instance_id),
            json={} if servers is None else {"servers": servers},
            # The engine dials each server in turn; Forge waits up to its mcp_broker_timeout.
            timeout_s=max(self._timeout_s, 600.0),
        )

    async def submit_notification(
        self,
        session_id: str,
        draft: NotificationDraft,
        *,
        idempotency_key: str,
        instance_id: str | None,
    ) -> dict[str, Any]:
        body = {**draft_payload(draft), "idempotency_key": idempotency_key}
        return await self._object(
            "POST",
            f"/sessions/{quote(session_id)}/notifications",
            params=self._instance_params(instance_id),
            json=body,
        )

    async def stage_notification_attachments(
        self, session_id: str, attachments: list[dict[str, Any]], *, timeout_s: float
    ) -> dict[str, Any]:
        return await self._object(
            "POST",
            f"/sessions/{quote(session_id)}/notifications/attachments",
            json={"attachments": attachments},
            timeout_s=timeout_s,
        )

    async def update_description(
        self, session_id: str, changes: dict[str, str | None]
    ) -> dict[str, Any]:
        return await self._object(
            "PUT", f"/sessions/{quote(session_id)}/description", json=dict(changes)
        )

    async def create_secret_request(self, session_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return await self._object(
            "POST", f"/sessions/{quote(session_id)}/secret-requests", json=dict(body)
        )

    async def get_secret_request(self, session_id: str, request_id: str) -> dict[str, Any]:
        return await self._object(
            "GET", f"/sessions/{quote(session_id)}/secret-requests/{quote(request_id)}"
        )

    async def claim_secret_request(self, session_id: str, request_id: str) -> dict[str, Any]:
        return await self._object(
            "POST", f"/sessions/{quote(session_id)}/secret-requests/{quote(request_id)}/claim"
        )

    async def cancel_secret_request(self, session_id: str, request_id: str) -> dict[str, Any]:
        return await self._object(
            "POST", f"/sessions/{quote(session_id)}/secret-requests/{quote(request_id)}/cancel"
        )

    async def set_icon(self, session_id: str, data: bytes) -> dict[str, Any]:
        response = await self._raw(
            "PUT",
            f"/sessions/{quote(session_id)}/icon",
            content=data,
            headers={"content-type": "application/octet-stream"},
        )
        try:
            body = response.json()
        except ValueError as exc:
            raise ForgeApiError("non-JSON response from the icon route") from exc
        if not isinstance(body, dict):
            raise ForgeApiError("unexpected response shape from the icon route")
        return body

    async def clear_icon(self, session_id: str) -> None:
        await self._raw("DELETE", f"/sessions/{quote(session_id)}/icon")
