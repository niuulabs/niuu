"""REST API for an owner's webhook notification subscriptions.

An owner subscribes an outside service to their notifications, for example a workflow run's
progress, as signed webhook POSTs. Every route is the owner's own, with their own login (a
person or their personal access token); a session or another scoped or delegated credential
is refused, so an agent cannot point the owner's notifications somewhere else. A caller sees,
changes and deletes only their own subscriptions: another owner's is not found.

* ``POST /api/v1/ting/notification-subscriptions`` makes sure the caller has a ``webhook``
  subscription for ``config.url``: one per owner and URL. A new one answers 201; one the
  caller already has takes the body's config and ``enabled`` and answers 200. A client can
  POST the subscription it relies on before each use.
* ``GET`` lists the caller's webhook subscriptions, the secret and header values redacted;
* ``PATCH /{id}`` changes one: the config fields given (``null`` removes ``event_types`` or
  ``headers``) and ``enabled``;
* ``DELETE /{id}`` deletes one.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from niuu.domain.models import Principal
from ting.adapters.inbound.auth import extract_principal
from ting.domain.notification_subscriptions import (
    CHANNEL_WEBHOOK,
    InvalidSubscriptionError,
    NotificationSubscription,
    SubscriptionConflictError,
    webhook_config,
)
from ting.ports.notification_subscriptions import NotificationSubscriptionRepository


class SubscriptionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel: Literal["webhook"] = Field(description="Only webhook subscriptions are added here")
    config: dict[str, Any] = Field(
        description=(
            "url (https), secret (signs every delivery), and optionally event_types (a "
            "non-empty list; an entry ending in '.' or '*' is a prefix) and headers"
        )
    )
    enabled: bool = True


class SubscriptionPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    config: dict[str, Any] | None = Field(
        default=None,
        description="The config fields to change; null removes event_types or headers",
    )
    enabled: bool | None = None


class SubscriptionResponse(BaseModel):
    id: UUID
    owner_id: str
    channel: str
    config: dict[str, Any] = Field(description="The config, its secret and header values redacted")
    enabled: bool
    created_at: datetime | None


def _response(subscription: NotificationSubscription) -> SubscriptionResponse:
    return SubscriptionResponse(
        id=subscription.id,
        owner_id=subscription.owner_id,
        channel=subscription.channel,
        config=subscription.redacted_config(),
        enabled=subscription.enabled,
        created_at=subscription.created_at,
    )


def resolve_notification_subscriptions(request: Request) -> NotificationSubscriptionRepository:
    repository = getattr(request.app.state, "notification_sub_repo", None)
    if repository is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Notification subscriptions are not available: Ting has no database",
        )
    return repository


def _allow_http(request: Request) -> bool:
    """http webhook URLs are accepted only in anonymous dev mode."""
    settings = getattr(request.app.state, "settings", None)
    return bool(settings is not None and settings.auth.allow_anonymous_dev)


def _checked(config: dict[str, Any], request: Request) -> dict[str, Any]:
    try:
        return webhook_config(config, allow_http=_allow_http(request))
    except InvalidSubscriptionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="Notification subscription not found")


async def owner_login(principal: Principal = Depends(extract_principal)) -> Principal:
    """The caller, who must be the owner with their own login."""
    if principal.token_use or principal.scopes or principal.actor:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Notification subscriptions answer only to the owner's own login, not to a "
            "session or another scoped or delegated credential",
        )
    return principal


def create_notification_subscriptions_router() -> APIRouter:
    router = APIRouter(
        prefix="/api/v1/ting/notification-subscriptions", tags=["Notification subscriptions"]
    )

    @router.post(
        "",
        response_model=SubscriptionResponse,
        status_code=status.HTTP_201_CREATED,
        responses={200: {"description": "The caller's webhook for that url, updated"}},
    )
    async def put_subscription(
        body: SubscriptionBody,
        request: Request,
        response: Response,
        principal: Principal = Depends(owner_login),
        repository: NotificationSubscriptionRepository = Depends(
            resolve_notification_subscriptions
        ),
    ) -> SubscriptionResponse:
        config = _checked(body.config, request)
        row, created = await repository.upsert_webhook(
            principal.user_id, config, enabled=body.enabled
        )
        if not created:
            response.status_code = status.HTTP_200_OK
        return _response(row)

    @router.get("", response_model=list[SubscriptionResponse])
    async def list_subscriptions(
        principal: Principal = Depends(owner_login),
        repository: NotificationSubscriptionRepository = Depends(
            resolve_notification_subscriptions
        ),
    ) -> list[SubscriptionResponse]:
        return [
            _response(row)
            for row in await repository.list_for_owner(principal.user_id, channel=CHANNEL_WEBHOOK)
        ]

    @router.patch("/{subscription_id}", response_model=SubscriptionResponse)
    async def patch_subscription(
        subscription_id: UUID,
        request: Request,
        body: SubscriptionPatch,
        principal: Principal = Depends(owner_login),
        repository: NotificationSubscriptionRepository = Depends(
            resolve_notification_subscriptions
        ),
    ) -> SubscriptionResponse:
        row = await repository.get_webhook(principal.user_id, subscription_id)
        if row is None:
            raise _not_found()
        merged = {**row.config, **(body.config or {})}
        config = _checked(
            {key: value for key, value in merged.items() if value is not None}, request
        )
        enabled = row.enabled if body.enabled is None else body.enabled
        try:
            updated = await repository.update_webhook(
                principal.user_id, subscription_id, config=config, enabled=enabled
            )
        except SubscriptionConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        if updated is None:
            raise _not_found()
        return _response(updated)

    @router.delete("/{subscription_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def delete_subscription(
        subscription_id: UUID,
        principal: Principal = Depends(owner_login),
        repository: NotificationSubscriptionRepository = Depends(
            resolve_notification_subscriptions
        ),
    ) -> Response:
        if not await repository.delete_webhook(principal.user_id, subscription_id):
            raise _not_found()
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return router
