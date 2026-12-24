"""HTTP for cross-Forge requests: a Forge's key, and a Forge's calls through its Guild."""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from niuu.adapters.forge_request_signature import ForgeRequestSigner
from niuu.adapters.outbound.guild_transport import GuildTransportError, build_guild_httpx_client
from niuu.domain.forge_peering import (
    FORGE_KEY_PATH,
    FORGE_REQUEST_PATH,
    GUILD_DIRECTORY_PATH,
    GUILD_FORGE_PATH,
    GUILD_RELAY_PATH,
    GUILD_TARGET,
    PEER_HEADER,
    ForgePeerUnavailableError,
    GuildForge,
    LaunchContext,
    PeerOperation,
    SessionClaim,
    TrustedForge,
)
from niuu.domain.models import RegisteredInstance
from niuu.ports.forge_peering import ForgeKeyDirectory, ForgeKeyReader

HttpClientFactory = Callable[[], httpx.AsyncClient]


def _detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return f"HTTP {response.status_code}"
    if isinstance(body, dict) and isinstance(body.get("detail"), str):
        return body["detail"]
    return f"HTTP {response.status_code}"


def _checked_key(value: object, *, source: str) -> str:
    try:
        raw = base64.b64decode(str(value or ""), validate=True)
    except ValueError as exc:
        raise ForgePeerUnavailableError(f"{source} gave a public key that is not base64") from exc
    if len(raw) != 32:
        raise ForgePeerUnavailableError(f"{source} gave no Ed25519 public key")
    return str(value)


class HttpForgeKeyReader(ForgeKeyReader):
    """Reads a Forge's key from the URL the Guild registry holds for it.

    That URL (and its TLS pin) is already what the Guild trusts with its users' own
    requests; no key is copied anywhere by hand.
    """

    def __init__(self, *, timeout_seconds: float) -> None:
        self._timeout_seconds = timeout_seconds

    async def read(self, instance: RegisteredInstance) -> str:
        source = f"Forge {instance.name}"
        url = f"{instance.base_url.rstrip('/')}{FORGE_KEY_PATH}"
        try:
            client = await build_guild_httpx_client(
                instance, dial_url=instance.base_url, timeout_seconds=self._timeout_seconds
            )
            async with client:
                response = await client.get(url)
        except (httpx.HTTPError, GuildTransportError) as exc:
            raise ForgePeerUnavailableError(
                f"{source} could not be reached to read its key: {type(exc).__name__}"
            ) from exc
        if response.status_code != 200 or PEER_HEADER not in response.headers:
            raise ForgePeerUnavailableError(
                f"{source} publishes no signing key (HTTP {response.status_code}): upgrade it "
                "and set guild.peering.enabled on it"
            )
        body = response.json()
        if body.get("forge_id") != instance.id:
            raise ForgePeerUnavailableError(
                f"The host at {source}'s registered URL says it is {body.get('forge_id')!r}, "
                f"not {instance.id}: check guild.instance_id on it and the Guild registry"
            )
        return _checked_key(body.get("public_key"), source=source)


@dataclass(frozen=True)
class PeerAnswer:
    """What the target Forge answered, or what the Guild said instead of asking it."""

    status_code: int
    content: bytes
    content_type: str
    #: ``False`` when the Guild answered itself (it refused, or could not reach the Forge).
    from_target: bool

    def detail(self) -> str:
        return _detail(httpx.Response(self.status_code, content=self.content))


class GuildPeerClient(ForgeKeyDirectory):
    """One Forge's side of peering: everything goes through its Guild (``guild.url``)."""

    def __init__(
        self,
        guild_url: str,
        signer: ForgeRequestSigner,
        *,
        timeout_seconds: float,
        http_client: HttpClientFactory | None = None,
    ) -> None:
        self._guild_url = guild_url.rstrip("/")
        self._signer = signer
        self._timeout_seconds = timeout_seconds
        self._http_client = http_client or (lambda: httpx.AsyncClient(timeout=timeout_seconds))

    @property
    def forge_id(self) -> str:
        return self._signer.forge_id

    async def _call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            async with self._http_client() as client:
                response = await client.request(method, f"{self._guild_url}{path}", **kwargs)
        except httpx.HTTPError as exc:
            raise ForgePeerUnavailableError(
                f"The Guild at {self._guild_url} could not be reached: {type(exc).__name__}"
            ) from exc
        if PEER_HEADER not in response.headers:
            raise ForgePeerUnavailableError(
                f"The Guild at {self._guild_url} does not serve cross-Forge requests "
                f"(HTTP {response.status_code}): upgrade it and set guild.peering.enabled on it"
            )
        return response

    async def trusted_forge(self, forge_id: str) -> TrustedForge | None:
        path = GUILD_FORGE_PATH.format(forge_id=quote(forge_id, safe=""))
        headers, body = self._signer.sign(path=path, target=GUILD_TARGET)
        response = await self._call("POST", path, headers=headers, content=body)
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise ForgePeerUnavailableError(
                f"The Guild could not say whether Forge {forge_id} may sign: {_detail(response)}"
            )
        body = response.json()
        return TrustedForge(
            forge_id=str(body["forge_id"]),
            name=str(body["name"]),
            public_key=_checked_key(body.get("public_key"), source="The Guild"),
            tenants=tuple(body["tenants"]),
            owner_id=body.get("owner_id"),
        )

    async def directory(self, session: SessionClaim) -> list[GuildForge]:
        """The Forges the session's owner can reach."""
        headers, body = self._signer.sign(
            path=GUILD_DIRECTORY_PATH, target=GUILD_TARGET, session=session
        )
        response = await self._call("POST", GUILD_DIRECTORY_PATH, headers=headers, content=body)
        if response.status_code != 200:
            raise ForgePeerUnavailableError(
                f"The Guild refused to list its Forges: {_detail(response)}"
            )
        return [
            GuildForge(
                forge_id=str(item["forge_id"]),
                name=str(item["name"]),
                slug=str(item["slug"]),
                tags=tuple(item.get("tags") or ()),
            )
            for item in response.json()["forges"]
        ]

    async def send(
        self,
        target: str,
        session: SessionClaim,
        operation: PeerOperation,
        *,
        launch: LaunchContext | None = None,
    ) -> PeerAnswer:
        """Make ``operation`` on Forge ``target`` as ``session``."""
        headers, body = self._signer.sign(
            path=FORGE_REQUEST_PATH,
            target=target,
            session=session,
            request=operation,
            launch=launch,
        )
        response = await self._call("POST", GUILD_RELAY_PATH, headers=headers, content=body)
        return PeerAnswer(
            status_code=response.status_code,
            content=response.content,
            content_type=response.headers.get("content-type", "application/json"),
            from_target=response.headers[PEER_HEADER] == target,
        )
