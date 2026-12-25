"""Guild-backed runtime instance discovery for Ting."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime
from typing import Any

import httpx

from niuu.domain.models import (
    InstanceKind,
    InstanceVisibility,
    Principal,
    RegisteredInstance,
)
from niuu.domain.project_team import TeamMemberships
from niuu.ports.credentials import CredentialStorePort
from niuu.ports.http_auth import HttpAuthPort
from ting.adapters.owner_logins import OwnerLogins, own_request_token, request_token

logger = logging.getLogger(__name__)


#: Which projects the login it is asked with is on, and whose login that is.
MEMBERSHIPS_PATH = "/api/v1/forge/projects/memberships"


class GuildInstanceRegistryClient:
    """Discover registered runtime instances from Guild's shared registry API.

    With ``owner_credentials``, the Guild is asked with a login that acts for the person
    being asked about (see :class:`OwnerLogins`); ``owner_logins`` is that rule, for the
    other places that act for them. Without it, the request's own token or else Ting's
    login is presented, whoever is asked about.
    """

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 30.0,
        auth: HttpAuthPort | None = None,
        owner_credentials: CredentialStorePort | None = None,
        owner_credential_name: str = "",
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(base_url=self._base_url, timeout=timeout)
        self._auth = auth
        self._login_user_id: str | None = None
        self.owner_logins: OwnerLogins | None = None
        if owner_credentials is not None:
            self.owner_logins = OwnerLogins(
                owner_credentials, owner_credential_name, self.login_user_id
            )

    async def close(self) -> None:
        await self._client.aclose()

    async def list_volundr_targets(self, principal: Principal) -> list[RegisteredInstance]:
        response = await self._client.get(
            "/api/v1/niuu/instances",
            params={"kind": InstanceKind.VOLUNDR.value, "enabledOnly": "true"},
            headers=await self._headers(principal),
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, list):
            # A 200 with a malformed body is a protocol violation, not "no
            # instances" — treating it as an empty list would look exactly
            # like a user with zero Volundr connections configured (see
            # .claude/rules/no-fallbacks.md).
            raise ValueError(
                f"Guild instance registry returned a non-list payload: {type(payload).__name__}"
            )
        return [_to_instance(item) for item in payload if isinstance(item, dict)]

    async def memberships(self, owner_id: str, project_ids: list[str]) -> TeamMemberships:
        """What the Guild records of the owner's projects; ``TeamRecords`` for TeamProjects.

        The Guild answers for the login it sees, so an answer about anyone else is refused:
        one person's teams are never another's.
        """
        principal = Principal(
            user_id=owner_id, email="", tenant_id="default", roles=["volundr:developer"]
        )
        response = await self._client.post(
            MEMBERSHIPS_PATH,
            json={"project_ids": project_ids},
            headers=await self._headers(principal),
        )
        response.raise_for_status()
        known = TeamMemberships.model_validate(response.json())
        if known.user_id != owner_id:
            raise PermissionError(
                f"the Guild answered for {known.user_id!r}, not {owner_id!r}: the login Ting "
                "presented (guild_registry.auth, or the owner's stored token) does not act "
                "for this owner"
            )
        return known

    async def login_user_id(self) -> str | None:
        """Who Ting's own login to the Guild acts for; ``None`` when Ting has no login."""
        if self._login_user_id is not None:
            return self._login_user_id
        headers = dict(self._auth.headers()) if self._auth else {}
        if not headers:
            return None
        response = await self._client.post(
            MEMBERSHIPS_PATH, json={"project_ids": []}, headers=headers
        )
        response.raise_for_status()
        self._login_user_id = TeamMemberships.model_validate(response.json()).user_id
        return self._login_user_id

    async def _headers(self, principal: Principal) -> dict[str, str]:
        if self.owner_logins is None:
            token = request_token()
        else:
            token = own_request_token(principal.user_id) or await self.owner_logins.token_for(
                principal.user_id
            )
        return _principal_headers(
            principal,
            auth_headers=self._auth.headers() if self._auth else None,
            token=token,
        )

    async def get_volundr_target(
        self,
        principal: Principal,
        instance_id: str,
    ) -> RegisteredInstance | None:
        for instance in await self.list_volundr_targets(principal):
            if instance.id == instance_id:
                return instance
        return None


def _principal_headers(
    principal: Principal,
    *,
    auth_headers: Mapping[str, str] | None = None,
    token: str | None = None,
) -> dict[str, str]:
    headers = dict(auth_headers or {})
    principal_headers = {
        "x-auth-user-id": principal.user_id,
        "x-auth-email": principal.email,
        "x-auth-tenant": principal.tenant_id,
        "x-auth-roles": ",".join(principal.roles),
    }
    if token:
        headers = {key: value for key, value in headers.items() if key.lower() != "authorization"}
        headers["authorization"] = f"Bearer {token}"
    headers.update(principal_headers)
    return headers


def _parse_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    raw = str(value or "").strip()
    if raw.endswith("Z"):
        raw = f"{raw[:-1]}+00:00"
    return datetime.fromisoformat(raw)


def _to_instance(data: dict[str, Any]) -> RegisteredInstance:
    return RegisteredInstance(
        id=str(data["id"]),
        kind=InstanceKind(str(data["kind"])),
        slug=str(data["slug"]),
        name=str(data["name"]),
        base_url=str(data.get("baseUrl") or data.get("base_url") or "").rstrip("/"),
        visibility=InstanceVisibility(str(data["visibility"])),
        owner_id=data.get("ownerId") or data.get("owner_id"),
        tenant_id=data.get("tenantId") or data.get("tenant_id"),
        enabled=bool(data["enabled"]),
        is_default=bool(data.get("isDefault") or data.get("is_default")),
        config=dict(data.get("config") or {}),
        created_at=_parse_datetime(data.get("createdAt") or data.get("created_at")),
        updated_at=_parse_datetime(data.get("updatedAt") or data.get("updated_at")),
        tags=list(data.get("tags") or []),
    )
