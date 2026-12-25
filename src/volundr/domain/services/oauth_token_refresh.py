"""Keep OAuth sign-in tokens alive by refreshing them before they expire.

GitLab user tokens live two hours and GitHub App tokens eight (when the app
issues expiring tokens); both come with a refresh token. This service walks
every connection whose definition signs in through the OAuth device grant,
refreshes the ones that are about to expire, and flips a connection to
"sign-in needed" the moment a refresh is rejected, so a session never has to
discover a dead token on its own.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from niuu.domain.models import credential_owner
from volundr.domain.models import (
    IntegrationConnection,
    OAuthSpec,
    SecretType,
    TeamInstallMethod,
    TeamInstallSpec,
)
from volundr.domain.ports import CredentialStorePort, IntegrationRepository
from volundr.domain.services.client_credentials import ClientCredentialsMinter
from volundr.domain.services.integration_registry import IntegrationRegistry
from volundr.domain.services.oauth_clients import DEFAULT_APP, OAuthClientRegistry

logger = logging.getLogger(__name__)

DEFAULT_REFRESH_SKEW_SECONDS = 600
DEFAULT_REQUEST_TIMEOUT_SECONDS = 15.0
REFRESH_LOOP_INTERVAL_SECONDS = 300.0
REFRESH_FAILED_ERROR_CODE = "refresh_failed"


@dataclass(frozen=True)
class RefreshReport:
    refreshed: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


class OAuthTokenRefreshService:
    """Refresh expiring OAuth tokens through each provider's token endpoint."""

    def __init__(
        self,
        *,
        integration_repository: IntegrationRepository,
        integration_registry: IntegrationRegistry,
        credential_store: CredentialStorePort,
        clients: OAuthClientRegistry,
        client_credentials_minter: ClientCredentialsMinter,
        refresh_skew_seconds: int = DEFAULT_REFRESH_SKEW_SECONDS,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        self._repository = integration_repository
        self._registry = integration_registry
        self._store = credential_store
        self._clients = clients
        self._minter = client_credentials_minter
        self._skew = timedelta(seconds=int(refresh_skew_seconds))
        self._timeout = float(request_timeout)

    async def refresh_due(self, now: datetime | None = None) -> RefreshReport:
        """Refresh every device-flow token that expires within the skew window."""
        now = now or datetime.now(UTC)
        report = RefreshReport()
        # Applications registered from the wizard land in the store; another
        # process (the integrations API) may have written them since last time.
        await self._clients.load()
        for connection in await self._repository.list_connections_global(enabled_only=True):
            definition = self._registry.get_definition(connection.slug)
            if definition is None:
                continue
            team_spec = _client_credentials_spec(definition.team_install)
            if team_spec is None and definition.oauth is None:
                continue
            stored = await self._store.get(
                *credential_owner(connection), connection.credential_name
            )
            if stored and stored.metadata.get("renewal_owner"):
                continue
            values = await self._store.get_value(
                *credential_owner(connection), connection.credential_name
            )
            if not values:
                continue
            mints = team_spec is not None and bool(values.get("client_id"))
            if mints and not self._mint_due(values, now):
                continue
            if not mints and not self._refresh_due(definition.oauth, values, now):
                continue
            label = f"{connection.slug}/{connection.owner_id}/{connection.credential_name}"
            try:
                if mints:
                    await self._mint(connection, team_spec, values, now)
                else:
                    await self._refresh(connection, definition.oauth, values, now)
            except Exception as exc:
                logger.error("Token refresh for %s failed: %s", label, exc)
                await self._mark(
                    connection, state="auth_required", error_code=REFRESH_FAILED_ERROR_CODE
                )
                report.failed.append(label)
                continue
            report.refreshed.append(label)
        return report

    async def refresh_connection(
        self, connection: IntegrationConnection, now: datetime | None = None
    ) -> str | None:
        """Refresh *connection*'s token now, whether or not it is due; None when it worked.

        A session's MCP reconnect asks this first, so a token that went stale is renewed by
        the reconnect itself. The answer is the reason the provider refused (and the
        connection is flipped to sign-in needed, as the loop does), or None. A token the
        secret engine renews (``renewal_owner``) is read through the engine, which renews it
        when needed; a connection with nothing to refresh (no OAuth, no refresh token) is
        left as it is (None).
        """
        now = now or datetime.now(UTC)
        definition = self._registry.get_definition(connection.slug)
        if definition is None:
            return None
        stored = await self._store.get(*credential_owner(connection), connection.credential_name)
        if stored and stored.metadata.get("renewal_owner"):
            try:
                values = await self._store.get_value(
                    *credential_owner(connection), connection.credential_name
                )
            except Exception as exc:
                return f"the sign-in could not be renewed ({type(exc).__name__})"
            return None if values else "the sign-in has no token"
        team_spec = _client_credentials_spec(definition.team_install)
        if team_spec is None and definition.oauth is None:
            return None
        await self._clients.load()
        values = await self._store.get_value(
            *credential_owner(connection), connection.credential_name
        )
        if not values:
            return "the sign-in has no token"
        mints = team_spec is not None and bool(values.get("client_id"))
        if not mints and (definition.oauth is None or not values.get("refresh_token")):
            return None
        try:
            if mints:
                await self._mint(connection, team_spec, values, now)
            else:
                await self._refresh(connection, definition.oauth, values, now)
        except Exception as exc:
            label = f"{connection.slug}/{connection.owner_id}/{connection.credential_name}"
            logger.error("Token refresh for %s failed: %s", label, exc)
            await self._mark(
                connection, state="auth_required", error_code=REFRESH_FAILED_ERROR_CODE
            )
            return "the provider refused the refresh"
        return None

    def _mint_due(self, values: dict[str, str], now: datetime) -> bool:
        """A service account's token is due when absent or inside the skew window."""
        expires_at = _parse(values.get("expires_at"))
        if not values.get("access_token") or expires_at is None:
            return True
        return expires_at - now <= self._skew

    def _refresh_due(self, oauth: OAuthSpec | None, values: dict[str, str], now: datetime) -> bool:
        if oauth is None or not values.get("refresh_token"):
            return False
        expires_at = _parse(values.get("expires_at"))
        if expires_at is None:
            return False
        return expires_at - now <= self._skew

    async def _mint(
        self,
        connection: IntegrationConnection,
        spec: TeamInstallSpec,
        values: dict[str, str],
        now: datetime,
    ) -> None:
        minted = await self._minter.mint(spec, values)
        await self._save(
            connection,
            minted,
            {
                "auth_state": "active",
                "auth_expires_at": minted["expires_at"],
                "auth_refreshed_at": now.isoformat(),
            },
            clear_error=True,
        )

    async def _refresh(
        self,
        connection: IntegrationConnection,
        oauth: OAuthSpec,
        values: dict[str, str],
        now: datetime,
    ) -> None:
        app = str(connection.config.get("oauth_app") or DEFAULT_APP)
        client = self._clients.get(connection.slug, app)
        if client is None:
            raise ValueError(
                f"no OAuth application {app!r} is registered for {connection.slug}; register "
                "one from the setup wizard or set oauth.clients"
            )
        token_url = client.endpoint(oauth.token_url)
        form = {
            "grant_type": "refresh_token",
            "refresh_token": values["refresh_token"],
            "client_id": client.client_id,
        }
        form.update(oauth.extra_token_params)
        if client.client_secret:
            form["client_secret"] = client.client_secret
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            request_body = (
                {"json": form} if oauth.token_request_format == "json" else {"data": form}
            )
            response = await client.post(
                token_url,
                **request_body,
                headers={"Accept": "application/json"},
            )
        data: dict[str, Any] = {}
        if "json" in response.headers.get("content-type", ""):
            parsed = response.json()
            data = parsed if isinstance(parsed, dict) else {}
        if response.status_code != 200 or "access_token" not in data:
            reason = data.get("error_description") or data.get("error") or response.text[:200]
            raise ValueError(f"provider answered HTTP {response.status_code}: {reason}")
        updated = dict(values)
        credential_field = next(
            (
                field
                for field, token_field in oauth.token_field_mapping.items()
                if token_field == "access_token"
            ),
            "token" if "token" in values else "access_token",
        )
        updated[credential_field] = str(data["access_token"])
        if data.get("refresh_token"):
            updated["refresh_token"] = str(data["refresh_token"])
        if data.get("expires_in"):
            updated["expires_at"] = (now + timedelta(seconds=float(data["expires_in"]))).isoformat()
        else:
            updated.pop("expires_at", None)
        await self._save(
            connection,
            updated,
            {
                "auth_state": "active",
                "auth_expires_at": updated.get("expires_at", ""),
                "auth_refreshed_at": now.isoformat(),
            },
            clear_error=True,
        )

    async def _mark(
        self, connection: IntegrationConnection, *, state: str, error_code: str
    ) -> None:
        values = await self._store.get_value(
            *credential_owner(connection), connection.credential_name
        )
        await self._save(
            connection,
            dict(values or {}),
            {"auth_state": state, "auth_error_code": error_code},
            clear_error=False,
        )

    async def _save(
        self,
        connection: IntegrationConnection,
        values: dict[str, str],
        metadata_update: dict[str, str],
        *,
        clear_error: bool,
    ) -> None:
        stored = await self._store.get(*credential_owner(connection), connection.credential_name)
        metadata = dict(stored.metadata) if stored is not None else {}
        metadata.update(
            {k: v for k, v in metadata_update.items() if v != ""}
            | {"auth_state_updated_at": datetime.now(UTC).isoformat()}
        )
        if clear_error:
            metadata.pop("auth_error_code", None)
        await self._store.store(
            *credential_owner(connection),
            connection.credential_name,
            stored.secret_type if stored is not None else SecretType.OAUTH_TOKEN,
            values,
            metadata,
        )


def _client_credentials_spec(spec: TeamInstallSpec | None) -> TeamInstallSpec | None:
    if spec is None or spec.method is not TeamInstallMethod.CLIENT_CREDENTIALS:
        return None
    return spec


def _parse(raw: object) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


async def refresh_oauth_tokens_loop(
    service: OAuthTokenRefreshService,
    *,
    interval_seconds: float = REFRESH_LOOP_INTERVAL_SECONDS,
) -> None:
    """Refresh device-flow tokens on a timer, independently of any session."""
    logger.info("OAuth refresh loop started, interval=%.0fs", interval_seconds)
    while True:
        try:
            report = await service.refresh_due()
            if report.refreshed or report.failed:
                logger.info(
                    "OAuth token refresh: %d refreshed, %d failed",
                    len(report.refreshed),
                    len(report.failed),
                )
            await asyncio.sleep(interval_seconds)
        except asyncio.CancelledError:
            logger.info("OAuth token refresh task cancelled")
            break
        except Exception:
            logger.exception("OAuth token refresh iteration failed")
            await asyncio.sleep(interval_seconds)
