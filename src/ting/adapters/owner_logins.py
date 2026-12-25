"""Which login Ting presents when it acts for someone.

Ting's own login acts for one person. For anyone else it needs that person's: the token of
the request they are making, or the access token they stored for Ting. It never does one
person's work with another's login.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import jwt

from niuu.domain.services.token_scope import scoped_credential_claims
from niuu.ports.credentials import CredentialStorePort
from ting.adapters.inbound.auth import current_bearer_token

#: The key of a stored credential that holds the access token.
TOKEN_KEY = "token"


class OwnerTokenMissingError(RuntimeError):
    """Ting has no login that acts for this person."""


class OwnerLogins:
    """The token to present for one person.

    ``credential_name`` is the user credential each person stores their access token in.
    ``own_user_id`` says who Ting's own login acts for, or ``None`` when Ting has none.
    """

    def __init__(
        self,
        store: CredentialStorePort,
        credential_name: str,
        own_user_id: Callable[[], Awaitable[str | None]],
    ) -> None:
        self._store = store
        self._credential_name = credential_name
        self._own_user_id = own_user_id

    async def token_for(self, owner_id: str) -> str | None:
        """The token that acts for ``owner_id``; ``None`` means Ting's own login does.

        Raises :class:`OwnerTokenMissingError` when neither Ting's login, the request's
        token nor a stored one acts for them.
        """
        own = await self._own_user_id()
        if own is None or own == owner_id:
            return None
        request_token = own_request_token(owner_id)
        if request_token:
            return request_token
        credential = await self._store.get_value("user", owner_id, self._credential_name)
        token = str((credential or {}).get(TOKEN_KEY) or "").strip()
        if not token:
            raise OwnerTokenMissingError(
                f"Ting cannot act for user {owner_id}: they have no stored access token. "
                f"Store one as the user credential {self._credential_name!r} "
                f"with the key {TOKEN_KEY!r}."
            )
        return token


def request_token() -> str | None:
    """The current request's token, unless it is a scoped one.

    A scoped credential (a resident's build token, a developer child token) is admitted
    only on its own entry points; Guild's instance registry is not one, so forwarding it
    turned every scoped A2A launch into a 403 on the target lookup. Ting's own credential
    is used for those, as the Forge path already does (a2a._downstream_auth_token).
    """
    token = current_bearer_token()
    if token and scoped_credential_claims(token) is None:
        return token
    return None


def own_request_token(owner_id: str) -> str | None:
    """The current request's token, when it is ``owner_id``'s own."""
    token = request_token()
    if token and _subject(token) == owner_id:
        return token
    return None


def _subject(token: str) -> str:
    """Whose token this is. It only picks which of the caller's own tokens to send on;
    whoever receives it verifies it."""
    try:
        claims = jwt.decode(token, options={"verify_signature": False})
    except jwt.InvalidTokenError:
        return ""
    return str(claims.get("sub") or "")
