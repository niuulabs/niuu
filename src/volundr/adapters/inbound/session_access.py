"""The caller's right to one session, checked before a route touches it."""

from __future__ import annotations

from uuid import UUID

from fastapi import HTTPException, Request, status

from volundr.adapters.inbound import auth
from volundr.domain.services.session import (
    SessionAccessDeniedError,
    SessionNotFoundError,
    SessionService,
)


async def authorize_session(
    request: Request,
    session_service: SessionService,
    session_id: UUID,
    action: str,
) -> None:
    """Refuse a caller who may not ``action`` the session.

    Raises:
        HTTPException: 404 when there is no such session, 403 when the policy
            denies ``action``.
    """
    principal = None
    if getattr(request.app.state, "identity", None) is not None:
        principal = await auth.extract_principal(request)
    try:
        await session_service.require_access(session_id, principal, action)
    except SessionNotFoundError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Session not found: {session_id}") from None
    except SessionAccessDeniedError as exc:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, f"Access denied to session {session_id}"
        ) from exc
