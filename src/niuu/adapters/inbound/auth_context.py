"""Request-scoped bearer forwarding for authenticated service calls."""

from contextvars import ContextVar
from urllib.parse import parse_qsl

from fastapi import Request
from starlette.types import Scope

from niuu.domain.services.token_scope import scoped_credential_claims

#: Query parameters that carry a bearer (``extract_bearer_token``, Envoy, WebSockets).
QUERY_CREDENTIAL_PARAMS = ("token", "access_token")
_BEARER_PREFIX = "bearer "

_current_bearer_token: ContextVar[str | None] = ContextVar(
    "niuu_current_bearer_token",
    default=None,
)


def current_bearer_token() -> str | None:
    """Return the bearer token for the current request context, if available."""
    return _current_bearer_token.get()


def extract_bearer_token(request: Request) -> str | None:
    """Extract Bearer token from the Authorization header, or None."""
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        query_token = request.query_params.get("token") or request.query_params.get("access_token")
        if query_token:
            _current_bearer_token.set(query_token)
            return query_token
        _current_bearer_token.set(None)
        return None
    token = auth[7:]
    _current_bearer_token.set(token)
    return token


def presented_credentials(scope: Scope) -> list[str]:
    """Every bearer a request presents, in every carrier this platform accepts.

    The ``Authorization: Bearer`` header (each one) and the ``token`` and
    ``access_token`` query parameters (each value).
    """
    tokens: list[str] = []
    for name, value in scope.get("headers") or ():
        if name.lower() == b"authorization":
            text = value.decode("latin-1").strip()
            if text.lower().startswith(_BEARER_PREFIX):
                tokens.append(text[len(_BEARER_PREFIX) :].strip())
    query = scope.get("query_string") or b""
    for key, value in parse_qsl(query.decode("latin-1"), keep_blank_values=False):
        if key in QUERY_CREDENTIAL_PARAMS:
            tokens.append(value)
    return tokens


def presents_scoped_credential(scope: Scope) -> bool:
    """Whether the request presents any scoped credential, in any carrier.

    Read from the presented bearers themselves, so it holds in every identity
    mode, including allow-all, where the identity adapter discards bearer claims.
    Only ever used to refuse: an unverified claim can deny, never admit.
    """
    return any(
        scoped_credential_claims(token) is not None for token in presented_credentials(scope)
    )
