"""The Guild's side of cross-Forge requests (``/api/v1/niuu/guild/peer``).

Forges call these with no bearer token: a request carries the signature of the Forge that
made it (``niuu.domain.forge_peering``), so the three POST routes are exempt from the
JWT-identity middleware and from Envoy's jwt_authn filter. The Guild only relays a signed
request, byte for byte, to the Forge it names, which verifies the signature itself; the
Guild holds no key of its own and adds no identity.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Request, Response, status
from starlette.responses import JSONResponse

from niuu.adapters.forge_request_signature import AUTH_FAILED, ForgeRequestVerifier
from niuu.adapters.outbound.guild_transport import GuildTransportError, build_guild_httpx_client
from niuu.domain.forge_peering import (
    FORGE_REQUEST_PATH,
    GUILD_DIRECTORY_PATH,
    GUILD_FORGE_PATH,
    GUILD_RELAY_PATH,
    GUILD_TARGET,
    PEER_HEADER,
    ForgePeerUnavailableError,
    ForgeRequestAuthError,
    VerifiedForgeRequest,
)
from niuu.domain.models import RegisteredInstance
from niuu.domain.node_auth import NODE_ID_HEADER, SIGNATURE_HEADER, TIMESTAMP_HEADER
from niuu.domain.services.guild_peering import GuildForgeTrust
from niuu.ports.forge_peering import ForgeRequestNonces

logger = logging.getLogger(__name__)

_GUILD_HEADERS = {PEER_HEADER: GUILD_TARGET}
_RELAYED_HEADERS = ("content-type", NODE_ID_HEADER, TIMESTAMP_HEADER, SIGNATURE_HEADER)
ClientFactory = Callable[[RegisteredInstance], object]


def _answer(status_code: int, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status_code, headers=_GUILD_HEADERS)


def create_guild_peering_router(
    trust: GuildForgeTrust,
    *,
    nonces: ForgeRequestNonces,
    max_age_seconds: float,
    timeout_seconds: float,
    transport: httpx.AsyncBaseTransport | None = None,
) -> APIRouter:
    """Routes for signed requests. ``transport`` replaces the network in tests."""
    router = APIRouter(tags=["Guild peering"])

    def verifier(path: str, target: str | None) -> ForgeRequestVerifier:
        return ForgeRequestVerifier(
            directory=trust,
            nonces=nonces,
            path=path,
            audience=GUILD_TARGET,
            target=target,
            max_age_seconds=max_age_seconds,
        )

    directory_verifier = verifier(GUILD_DIRECTORY_PATH, GUILD_TARGET)
    # Relayed requests are signed for the receiving Forge's route, whichever Forge it is.
    relay_verifier = verifier(FORGE_REQUEST_PATH, None)

    async def verified(
        check: ForgeRequestVerifier, request: Request, body: bytes
    ) -> VerifiedForgeRequest | JSONResponse:
        try:
            return await check.verify(request.headers, body)
        except ForgeRequestAuthError:
            return _answer(status.HTTP_401_UNAUTHORIZED, AUTH_FAILED)
        except ForgePeerUnavailableError as exc:
            return _answer(status.HTTP_502_BAD_GATEWAY, str(exc))

    @router.post(GUILD_FORGE_PATH)
    async def trusted_forge(forge_id: str, request: Request) -> Response:
        """Whether a Forge may sign, with its public key; asked by a Forge that may.

        The asker signs the path, so what it asks about is bound to its signature.
        """
        path = GUILD_FORGE_PATH.format(forge_id=quote(forge_id, safe=""))
        checked = await verified(verifier(path, GUILD_TARGET), request, await request.body())
        if isinstance(checked, JSONResponse):
            return checked
        try:
            forge = await trust.trusted_forge(forge_id)
        except ForgePeerUnavailableError as exc:
            return _answer(status.HTTP_502_BAD_GATEWAY, str(exc))
        if forge is None:
            return _answer(status.HTTP_404_NOT_FOUND, "Not a Forge the Guild lets sign")
        return JSONResponse(
            {
                "forge_id": forge.forge_id,
                "name": forge.name,
                "public_key": forge.public_key,
                "tenants": list(forge.tenants),
                "owner_id": forge.owner_id,
            },
            headers=_GUILD_HEADERS,
        )

    @router.post(GUILD_DIRECTORY_PATH)
    async def directory(request: Request) -> Response:
        checked = await verified(directory_verifier, request, await request.body())
        if isinstance(checked, JSONResponse):
            return checked
        claim = checked.envelope.session
        if claim is None:
            return _answer(status.HTTP_400_BAD_REQUEST, "A directory request names its session")
        forges = await trust.directory(claim)
        return JSONResponse(
            {
                "forges": [
                    {
                        "forge_id": forge.forge_id,
                        "name": forge.name,
                        "slug": forge.slug,
                        "tags": list(forge.tags),
                    }
                    for forge in forges
                ]
            },
            headers=_GUILD_HEADERS,
        )

    @router.post(GUILD_RELAY_PATH)
    async def relay(request: Request) -> Response:
        body = await request.body()
        checked = await verified(relay_verifier, request, body)
        if isinstance(checked, JSONResponse):
            return checked
        envelope = checked.envelope
        if envelope.session is None or envelope.request is None:
            return _answer(
                status.HTTP_400_BAD_REQUEST, "A relayed request names a session and an operation"
            )
        target = next(
            (
                instance
                for instance in await trust.reachable(envelope.session)
                if instance.id == envelope.target
            ),
            None,
        )
        if target is None:
            return _answer(
                status.HTTP_404_NOT_FOUND,
                f"Forge {envelope.target} is not one this session's owner can reach",
            )
        return await _forward(target, request, body)

    async def _forward(instance: RegisteredInstance, request: Request, body: bytes) -> Response:
        if str(instance.config.get("transport", "")).strip().lower() == "embedded":
            return _answer(
                status.HTTP_502_BAD_GATEWAY,
                f"Forge {instance.name} runs inside the Guild process and takes no signed "
                "requests from other Forges",
            )
        headers = {
            name: request.headers[name] for name in _RELAYED_HEADERS if name in request.headers
        }
        url = f"{instance.base_url.rstrip('/')}{FORGE_REQUEST_PATH}"
        try:
            client = await build_guild_httpx_client(
                instance,
                dial_url=instance.base_url,
                timeout_seconds=timeout_seconds,
                transport=transport,
            )
            async with client:
                response = await client.post(url, headers=headers, content=body)
        except (httpx.HTTPError, GuildTransportError) as exc:
            logger.warning("Could not relay to Forge %s: %s", instance.name, type(exc).__name__)
            return _answer(
                status.HTTP_502_BAD_GATEWAY,
                f"Forge {instance.name} could not be reached: {type(exc).__name__}",
            )
        if response.headers.get(PEER_HEADER) != instance.id:
            return _answer(
                status.HTTP_502_BAD_GATEWAY,
                f"Forge {instance.name} does not accept signed requests from other Forges "
                f"(HTTP {response.status_code}): upgrade it and set guild.peering.enabled on it",
            )
        return Response(
            content=response.content,
            status_code=response.status_code,
            media_type=response.headers.get("content-type"),
            headers={PEER_HEADER: instance.id},
        )

    return router
