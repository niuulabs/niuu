"""A Forge's side of cross-Forge requests (``/api/v1/forge/peer``).

``GET …/peer/key`` publishes the public half of this Forge's signing key.
``POST …/peer/requests`` takes a request another Forge signed for one of its sessions
(``niuu.domain.forge_peering``). Neither carries a bearer token, so both are exempt from
Envoy's jwt_authn filter; the second is authenticated by its signature alone.

A verified request is served only when:

1. its route is one a session may call across Forges (``PEER_ROUTES``) and the session's
   own scopes allow it, exactly as at home;
2. this Forge does not hold the signing session itself (then the signer cannot), and
   any session the route names is here and belongs to the same owner and tenant.

It is then made in process as that session's owner, with the roles and scopes a session
credential has, so ownership and project checks apply to it like to a local session.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import UUID

import httpx
from fastapi import APIRouter, Request, Response, status
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from niuu.adapters.forge_request_signature import AUTH_FAILED, ForgeRequestVerifier
from niuu.domain.forge_peering import (
    FORGE_KEY_PATH,
    FORGE_REQUEST_PATH,
    PEER_HEADER,
    VOUCHED_STATE_KEY,
    ForgePeerUnavailableError,
    ForgeRequestAuthError,
    PeerOperation,
    SessionClaim,
    VouchedSession,
)
from niuu.domain.services.forge_session_policy import (
    FORGE_PREFIX,
    Binding,
    SessionPolicyRefusedError,
    admitted_peer_route,
)
from volundr.domain.models import Session

SessionLookup = Callable[[UUID], Awaitable[Session | None]]
#: Whether this Forge holds ``user_id`` as a member of ``tenant_id``.
MemberLookup = Callable[[str, str], Awaitable[bool]]
_IN_PROCESS_URL = "http://forge.peer"


class PeerRefusedError(Exception):
    """A verified request this Forge will not serve."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


async def admit(
    operation: PeerOperation,
    claim: SessionClaim,
    get_session: SessionLookup,
    is_member: MemberLookup,
) -> None:
    """Route, scope and ownership checks for one verified request; raises when refused."""
    try:
        caller = UUID(claim.session_id)
    except ValueError:
        raise PeerRefusedError(status.HTTP_403_FORBIDDEN, "Not a session id") from None
    if await get_session(caller) is not None:
        raise PeerRefusedError(
            status.HTTP_403_FORBIDDEN,
            f"Session {caller} is on this Forge, so another Forge cannot speak for it",
        )
    try:
        policy, params = admitted_peer_route(operation.method, operation.path, claim.scopes)
    except SessionPolicyRefusedError as refusal:
        raise PeerRefusedError(status.HTTP_403_FORBIDDEN, str(refusal)) from refusal
    if policy.binding is Binding.NONE:
        # Every other route names a session that already carries its owner and tenant.
        # A launch makes something new under the claimed identity, so who that is must
        # not rest on the signer's word: it is trusted for a tenant, not for any user.
        launches = (policy.method, policy.template) == ("POST", f"{FORGE_PREFIX}/sessions")
        if launches and not await is_member(claim.owner_id, claim.tenant_id):
            raise PeerRefusedError(
                status.HTTP_403_FORBIDDEN,
                "This Forge does not know the session's owner as a member of tenant "
                f"{claim.tenant_id!r}: the owner must start a session on it themselves once",
            )
        return
    target_id = UUID(params["session_id"])
    target = await get_session(target_id)
    if target is None:
        raise PeerRefusedError(status.HTTP_404_NOT_FOUND, f"Session not found: {target_id}")
    if target.owner_id != claim.owner_id or (
        target.tenant_id and target.tenant_id != claim.tenant_id
    ):
        raise PeerRefusedError(
            status.HTTP_403_FORBIDDEN,
            "A session may only act on sessions of its own owner",
        )


async def _serve(app: ASGIApp, operation: PeerOperation, vouched: VouchedSession) -> httpx.Response:
    async def scoped(scope: Scope, receive: Receive, send: Send) -> None:
        scope.setdefault("state", {})[VOUCHED_STATE_KEY] = vouched
        await app(scope, receive, send)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=scoped), base_url=_IN_PROCESS_URL
    ) as client:
        return await client.request(
            operation.method,
            operation.path,
            params=list(operation.query) or None,
            json=operation.body,
        )


def create_forge_peer_router(
    *,
    forge_id: str,
    public_key: str,
    verifier: ForgeRequestVerifier,
    get_session: SessionLookup,
    is_member: MemberLookup,
) -> APIRouter:
    router = APIRouter(tags=["Forge peering"])
    headers = {PEER_HEADER: forge_id}

    def answer(status_code: int, detail: str) -> JSONResponse:
        return JSONResponse({"detail": detail}, status_code=status_code, headers=headers)

    @router.get(FORGE_KEY_PATH)
    async def signing_key() -> Response:
        return JSONResponse({"forge_id": forge_id, "public_key": public_key}, headers=headers)

    @router.post(FORGE_REQUEST_PATH)
    async def serve_signed_request(request: Request) -> Response:
        try:
            verified = await verifier.verify(request.headers, await request.body())
        except ForgeRequestAuthError:
            return answer(status.HTTP_401_UNAUTHORIZED, AUTH_FAILED)
        except ForgePeerUnavailableError as exc:
            return answer(status.HTTP_502_BAD_GATEWAY, str(exc))
        claim = verified.envelope.session
        operation = verified.envelope.request
        if claim is None or operation is None:
            return answer(
                status.HTTP_400_BAD_REQUEST, "A signed request names a session and an operation"
            )
        try:
            await admit(operation, claim, get_session, is_member)
        except PeerRefusedError as refused:
            return answer(refused.status_code, refused.detail)
        response = await _serve(
            request.app,
            operation,
            VouchedSession(
                claim=claim,
                forge_id=verified.signer.forge_id,
                forge_name=verified.signer.name,
                launch=verified.envelope.launch,
            ),
        )
        return Response(
            content=response.content,
            status_code=response.status_code,
            media_type=response.headers.get("content-type"),
            headers=headers,
        )

    return router
