"""Session registry and HTTP/WebSocket proxying for Niuu-hosted Skuld sessions."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import urllib.parse
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request, WebSocket
from starlette.responses import JSONResponse, Response

from identity.adapters.http_auth import extract_principal
from niuu.adapters.inbound.session_file_stream import (
    decoded_body_headers,
    end_to_end_headers,
    open_stream,
    read_and_close,
    relay_stream,
    stream_timeout,
)
from niuu.config import NiuuSettings, SessionFileStreamConfig
from niuu.domain.models import Principal
from niuu.domain.session_endpoint import BROKER_UNAVAILABLE_HEADER
from niuu.domain.session_voice import SESSION_VOICE_PATH
from niuu.ports.session_proxy import SessionProxyTarget
from niuu.room_access import (
    ROOM_CALLER_SESSION_HEADER,
    ROOM_ROLE_HEADER,
    ROOM_ROLE_RANK,
    required_role_for_route,
)

logger = logging.getLogger(__name__)

#: The room role the voice channel needs: it is the session owner's call, so a participant
#: or viewer never reaches it, whatever the broker would admit.
_VOICE_ROOM_ROLE = "owner"

#: How long the proxy waits for a session broker's HTTP answer (the existing value; a hit
#: is logged and answered 504). A session's file routes use ``session_file_stream``.
PROXY_READ_TIMEOUT_SECONDS = 30.0

#: The broker routes that carry a session's files (LEX-3349): the configured
#: ``session_file_stream`` timeouts apply to them, a short limit to every other call.
_FILE_BODY_ROUTES = (
    ("GET", re.compile(r"files/download")),
    ("GET", re.compile(r"files/presented/[^/]+")),
    ("POST", re.compile(r"files/upload")),
    ("PUT", re.compile(r"files/upload")),
)


def _is_file_body_route(method: str, path: str) -> bool:
    """Whether *method* on the broker's ``/api/<path>`` carries a session's file."""
    return any(method == m and pattern.fullmatch(path) for m, pattern in _FILE_BODY_ROUTES)


def _log_broker_failure(session_id: str, method: str, path: str, reason: str, detail: str) -> None:
    """One line saying why a proxied read to a session broker failed (LEX-1847)."""
    logger.warning(
        "Session %s broker failed %s %s: %s (%s)",
        _sanitize_log(session_id),
        method,
        _sanitize_log(path),
        reason,
        _sanitize_log(detail),
    )


def _fired_limit(exc: Exception, timeout: httpx.Timeout) -> str:
    """Which limit of *timeout* *exc* hit, named for the log (review r2)."""
    if isinstance(exc, httpx.ConnectTimeout):
        return f"could not connect within {timeout.connect:g} s"
    if isinstance(exc, httpx.PoolTimeout):
        return f"no free connection within {timeout.pool:g} s"
    if isinstance(exc, httpx.WriteTimeout):
        return f"could not send within {timeout.write:g} s"
    return f"no answer within {timeout.read:g} s"


def _broker_timeout(
    session_id: str, method: str, path: str, exc: Exception, *, timeout: httpx.Timeout
) -> JSONResponse:
    _log_broker_failure(session_id, method, path, _fired_limit(exc, timeout), type(exc).__name__)
    return JSONResponse(
        {"detail": "Skuld broker did not answer in time"},
        status_code=504,
        headers={BROKER_UNAVAILABLE_HEADER: "timeout"},
    )


def _broker_unreachable(session_id: str, method: str, path: str, exc: Exception) -> JSONResponse:
    _log_broker_failure(session_id, method, path, "could not connect", str(exc))
    return JSONResponse(
        {"detail": "Skuld broker not ready"},
        status_code=502,
        headers={BROKER_UNAVAILABLE_HEADER: "connect"},
    )


def _broker_transport_failed(
    session_id: str, method: str, path: str, exc: Exception
) -> JSONResponse:
    # A broker that dropped mid-response (crash, protocol error): name it too.
    _log_broker_failure(session_id, method, path, "transport failed", repr(exc))
    return JSONResponse(
        {"detail": "Skuld broker connection failed"},
        status_code=502,
        headers={BROKER_UNAVAILABLE_HEADER: "transport"},
    )


def _broker_detail(response: httpx.Response) -> str:
    """The broker's own error detail, when it gave one."""
    try:
        payload = response.json()
    except ValueError:
        return response.reason_phrase or "no detail"
    if isinstance(payload, dict) and payload.get("detail"):
        return str(payload["detail"])
    return response.reason_phrase or "no detail"


def _configured_cors_origins() -> list[str]:
    """Return explicitly configured CORS origins for the unified niuu host."""

    return NiuuSettings().host.cors_origins


def _sanitize_log(value: object) -> str:
    """Sanitize a value for safe log output (prevent log injection)."""
    return str(value).replace("\n", "\\n").replace("\r", "\\r")


class SessionProxyGuardMissingError(RuntimeError):
    """A non-dev session proxy was asked to attach without an ownership guard."""


class PreviewCredentialIssuerMissingError(RuntimeError):
    """A live preview needs a router credential and nothing is wired to mint one."""


class SkuldPortRegistry:
    """Maps session IDs to their Skuld subprocess ports.

    ``dev_identity`` is set only by a local-dev composition root that runs
    without an identity provider. There the browser's asserted dev identity
    (``devUserId``/``devTenantId``/``devRoles`` query params and ``x-auth-*``
    headers) IS the identity contract, and the proxy may attach without an
    ownership guard. Everywhere else it stays ``False``: the proxy forwards
    only identity it verified itself and refuses to attach without a guard.
    """

    def __init__(
        self,
        state_file: Path | None = None,
        *,
        dev_identity: bool = False,
        revalidate_interval_seconds: float | None = None,
    ) -> None:
        self._ports: dict[str, int] = {}
        self._state_file = state_file or Path(NiuuSettings().host.forge_state_file).expanduser()
        self._dev_identity = dev_identity
        # Read once here (composition time), not per connection: _proxy_ws
        # passes this straight to bridge_websocket's _revalidate_loop
        # instead of constructing NiuuSettings() itself on every WebSocket
        # connect.
        self._revalidate_interval_seconds = (
            revalidate_interval_seconds
            if revalidate_interval_seconds is not None
            else NiuuSettings().host.session_proxy_role_check_interval_seconds
        )
        # Optional async hook invoked when the WS proxy cannot reach a live pod,
        # so the persisted Session row self-heals (status corrected, endpoint
        # cleared) instead of leaving a stale RUNNING tombstone. Set by the host
        # composition root via set_reconcile_hook(). The hook is pod-authoritative
        # and reports back whether the session is CONFIRMED dead (True) or still
        # genuinely RUNNING (False) — a transient broker-leg blip on a live pod
        # must NOT drop the port (M-8).
        self._reconcile_hook: Callable[[str], Awaitable[bool]] | None = None
        # Optional async guard invoked before proxying a browser WebSocket, so
        # the proxy (where the browser terminates) enforces session ownership.
        # The broker's own ws_auth check cannot cover the proxied path: the
        # proxy dials the broker from loopback, so identity resolution there
        # only works when Envoy x-auth-* headers are forwarded. The guard
        # receives the resolved caller identity and the session id and returns
        # True when the caller may attach. Set by the composition root.
        self._ownership_guard: (
            Callable[[str, str | None, str | None, tuple[str, ...]], Awaitable[bool]] | None
        ) = None
        self._target_resolver: Callable[[str], Awaitable[SessionProxyTarget | None]] | None = None
        # Optional async resolver returning the caller's verified room role
        # ("owner"/"approver"/"viewer") for the stamped x-niuu-room-role
        # header (see ROOM_ROLE_HEADER). Set by the composition root
        # alongside the ownership guard. Without it, a dev-identity registry
        # stamps "owner" (unchanged legacy behavior); everywhere else the
        # header is simply omitted, and the downstream broker treats its
        # absence as no elevated room privilege.
        self._room_role_resolver: (
            Callable[[str, str | None, str | None, tuple[str, ...]], Awaitable[str | None]] | None
        ) = None
        # Optional async lookup of a user's provisioned display name, for the
        # stamped x-auth-display-name header (see DISPLAY_NAME_HEADER). Set by
        # the composition root from its user store. Without it the proxy stamps
        # the caller's email.
        self._display_name_resolver: Callable[[str], Awaitable[str | None]] | None = None
        # Live proxied browser sockets, keyed by (session_id, user_id), so a
        # revoke/demotion can close an ALREADY-OPEN connection immediately
        # (see close_connections) instead of relying solely on
        # _revalidate_loop's interval poll.
        self._live_connections: dict[tuple[str, str], set[WebSocket]] = {}
        # Mints the credential the live-preview router presents to a session's
        # Skuld (niuu.preview_proxy). Set by the composition root from its
        # workload identity service; see preview_credential().
        self._preview_credential_issuer: Callable[[str, Principal], Awaitable[str]] | None = None

    @property
    def dev_identity(self) -> bool:
        """Whether client-asserted dev identity is honoured (local dev only)."""
        return self._dev_identity

    @property
    def revalidate_interval_seconds(self) -> float:
        """Seconds between _revalidate_loop's attach/room-role re-checks."""
        return self._revalidate_interval_seconds

    def set_reconcile_hook(self, hook: Callable[[str], Awaitable[bool]]) -> None:
        """Inject the session-row reconcile callback used on a dead-pod proxy.

        The hook returns ``True`` when the pod-authoritative reconcile CONFIRMS the
        session is dead (STOPPED/FAILED) and ``False`` when it is still RUNNING.
        """
        self._reconcile_hook = hook

    def set_ownership_guard(
        self,
        guard: Callable[[str, str | None, str | None, tuple[str, ...]], Awaitable[bool]],
    ) -> None:
        """Inject the per-connection session-ownership check for the WS proxy.

        ``guard(session_id, user_id, tenant_id, roles) -> bool`` returns True
        when the caller owns (or may administer) the session.
        """
        self._ownership_guard = guard

    def set_target_resolver(
        self,
        resolver: Callable[[str], Awaitable[SessionProxyTarget | None]],
    ) -> None:
        """Inject resolution for non-local session service targets."""
        self._target_resolver = resolver

    def set_room_role_resolver(
        self,
        resolver: Callable[[str, str | None, str | None, tuple[str, ...]], Awaitable[str | None]],
    ) -> None:
        """Inject the per-connection room-role resolver for the stamped header.

        ``resolver(session_id, user_id, tenant_id, roles) -> "owner" |
        "approver" | "viewer" | None``. Called only after
        ``may_attach`` already allowed the connection; this resolves the
        FINER-grained role the downstream broker uses to gate tool-permission
        responses and gate resolution, distinct from the attach decision.
        """
        self._room_role_resolver = resolver

    def set_display_name_resolver(self, resolver: Callable[[str], Awaitable[str | None]]) -> None:
        """Inject the lookup of a user's provisioned display name.

        ``resolver(user_id) -> display_name | None``. ``None`` or an empty name
        means the user has no display name on record.
        """
        self._display_name_resolver = resolver

    def set_preview_credential_issuer(
        self, issuer: Callable[[str, Principal], Awaitable[str]]
    ) -> None:
        """Inject the router-credential minting used by live preview.

        ``issuer(session_id, owner) -> token``: a short-lived credential bound to
        that one session, which its Skuld verifies before dialing a port.
        """
        self._preview_credential_issuer = issuer

    async def preview_credential(self, session_id: str, principal: Principal) -> str:
        """Mint the router credential for one preview request.

        A dev-identity registry (no identity provider anywhere, its Skulds run
        without router authentication) needs none and returns ``""``.

        Raises:
            PreviewCredentialIssuerMissingError: No issuer is wired and dev identity is off.
        """
        if self._preview_credential_issuer is not None:
            return await self._preview_credential_issuer(session_id, principal)
        if self._dev_identity:
            return ""
        raise PreviewCredentialIssuerMissingError(
            "Live preview has no router credential issuer: enable workload_identity "
            "(the router mints a forge:session:preview workload credential for each "
            "request), or disable session_preview"
        )

    def track_connection(self, session_id: str, user_id: str, websocket: WebSocket) -> None:
        """Register a live proxied socket so a later revoke can close it immediately."""
        self._live_connections.setdefault((session_id, user_id), set()).add(websocket)

    def untrack_connection(self, session_id: str, user_id: str, websocket: WebSocket) -> None:
        key = (session_id, user_id)
        sockets = self._live_connections.get(key)
        if sockets is None:
            return
        sockets.discard(websocket)
        if not sockets:
            self._live_connections.pop(key, None)

    async def close_connections(
        self, session_id: str, user_id: str, *, reason: str = "Access revoked"
    ) -> int:
        """Immediately close every currently tracked socket for (session_id, user_id).

        Best-effort: a socket that fails to close (already gone) is skipped,
        never raised — ``_revalidate_loop``'s interval poll is the fallback
        of record for anything this misses. Returns the number closed.
        """
        sockets = list(self._live_connections.get((session_id, user_id), ()))
        closed = 0
        for websocket in sockets:
            try:
                await websocket.close(code=1008, reason=reason)
                closed += 1
            except Exception:
                logger.debug(
                    "close_connections: socket already gone for session=%s user=%s",
                    _sanitize_log(session_id),
                    _sanitize_log(user_id),
                )
        return closed

    async def resolve_room_role(
        self,
        session_id: str,
        user_id: str | None,
        tenant_id: str | None,
        roles: tuple[str, ...],
    ) -> str | None:
        """Resolve the caller's verified room role, or None if it cannot be determined.

        Dev-identity registries (no verified identity boundary) treat the
        caller as owner, same as ``may_attach``. Without a resolver and
        without dev identity, returns None: the header is omitted rather than
        guessed, and the broker treats its absence as no elevated privilege.
        """
        if self._room_role_resolver is not None:
            return await self._room_role_resolver(session_id, user_id, tenant_id, roles)
        if self._dev_identity:
            return "owner"
        return None

    async def resolve_display_name(self, principal: Principal | None) -> str:
        """The name the broker records as the author of this caller's messages.

        The provisioned user's display name when the registry can look one up;
        otherwise the caller's verified email. Empty only when the caller has
        neither: the proxy never invents a name.
        """
        if principal is None or not principal.user_id:
            return ""
        if self._display_name_resolver is not None:
            name = await self._display_name_resolver(principal.user_id)
            if name and name.strip():
                return name.strip()
        return principal.email.strip()

    async def resolve_target(self, session_id: str) -> SessionProxyTarget | None:
        """Resolve an externally hosted session service, when configured."""
        if self._target_resolver is None:
            return None
        return await self._target_resolver(session_id)

    async def may_attach(
        self,
        session_id: str,
        user_id: str | None,
        tenant_id: str | None,
        roles: tuple[str, ...],
    ) -> bool:
        """Return True when the caller may attach to *session_id*'s chat.

        Without a guard only a dev-identity registry (local dev without a
        session store) attaches freely; any other registry refuses, loudly.

        Raises:
            SessionProxyGuardMissingError: No guard is wired and dev identity is off.
        """
        if self._ownership_guard is not None:
            return await self._ownership_guard(session_id, user_id, tenant_id, roles)
        if self._dev_identity:
            return True
        raise SessionProxyGuardMissingError(
            "Session proxy has no ownership guard: the composition root must call "
            "SkuldPortRegistry.set_ownership_guard(), or construct the registry with "
            "dev_identity=True for a local-dev host without an identity provider"
        )

    async def reconcile_dead(self, session_id: str) -> bool:
        """Reconcile a session whose pod the proxy could not reach (best effort).

        Pod-status authoritative on the Volundr side: if the pod is in fact still
        alive the row is left untouched. Failures must never block the proxy's
        close path, so they are swallowed.

        Returns ``True`` only when the reconcile CONFIRMS the session is dead
        (STOPPED/FAILED). On a still-RUNNING pod (transient blip), a missing hook,
        or a hook error it returns ``False`` so the caller RETAINS the live port
        rather than dropping a port it could not confirm dead (M-8).
        """
        if self._reconcile_hook is None:
            return False
        try:
            return await self._reconcile_hook(session_id)
        except Exception:
            logger.warning(
                "Reconcile hook failed for dead-pod session %s",
                _sanitize_log(session_id),
                exc_info=True,
            )
            return False

    def register(self, session_id: str, port: int) -> None:
        self._ports[session_id] = port

    def unregister(self, session_id: str) -> None:
        self._ports.pop(session_id, None)

    def get_port(self, session_id: str) -> int | None:
        port = self._ports.get(session_id)
        if port is not None:
            return port
        recovered_port = self._recover_port(session_id)
        if recovered_port is not None:
            self._ports[session_id] = recovered_port
        return recovered_port

    def _recover_port(self, session_id: str) -> int | None:
        if not self._state_file.exists():
            return None
        try:
            payload = json.loads(self._state_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None
        if not isinstance(payload, dict):
            return None
        info = payload.get(session_id)
        if not isinstance(info, dict):
            return None
        if info.get("state") not in {"running", "starting"}:
            return None
        port = info.get("port")
        return port if isinstance(port, int) else None


_skuld_registry: SkuldPortRegistry | None = None

# The broker replays the FULL conversation history as one frame on connect;
# long sessions exceed the websockets client's 1 MiB default (which killed the
# broker leg with 1009 "message too big" and trapped clients in a reconnect
# loop). 64 MiB headroom, used by the /session proxy leg.
_WS_PROXY_MAX_FRAME_BYTES = 2**26


def _bearer_token_from_ws(websocket: WebSocket) -> str:
    """Extract a bearer token from a WS: Authorization, subprotocol, or query."""
    headers = {k.lower(): v for k, v in websocket.headers.items()}
    auth = headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    for proto in headers.get("sec-websocket-protocol", "").split(","):
        proto = proto.strip()
        if proto.startswith("volundr.bearer."):
            return urllib.parse.unquote(proto.removeprefix("volundr.bearer.").strip())
    return str(
        websocket.query_params.get("access_token") or websocket.query_params.get("token") or ""
    ).strip()


async def _proxy_principal(websocket: WebSocket | Request) -> Principal | None:
    """Resolve the caller through the configured identity adapter, or None."""
    try:
        return await extract_principal(websocket)
    except HTTPException:
        return None


async def _proxy_ws_identity(
    websocket: WebSocket,
) -> tuple[str | None, str | None, tuple[str, ...]]:
    """Use the configured identity adapter, including explicit no-auth mode."""
    principal = await _proxy_principal(websocket)
    if principal is None:
        return (None, None, ())
    return (principal.user_id, principal.tenant_id, tuple(principal.roles))


# The display name of the verified caller, percent-encoded UTF-8 (an HTTP header
# value is not UTF-8 safe), recorded by the broker with the user id as the author of
# the caller's messages. Stamped from the proxy's own resolution, like the room role:
# outside local dev it is dropped from the browser's request and never forwarded from
# it. Must match skuld.config.WsAuthConfig.display_name_header.
DISPLAY_NAME_HEADER = "x-auth-display-name"

# Identity headers the downstream session trusts as proxy-verified.
_IDENTITY_HEADERS = frozenset(
    {
        "x-auth-user-id",
        "x-auth-email",
        "x-auth-tenant",
        "x-auth-roles",
        DISPLAY_NAME_HEADER,
    }
)
# The room role ("owner"/"approver"/"viewer") the proxy resolved for this
# connection, stamped so Skuld's broker can gate tool-permission responses
# and gate resolution to approver/owner. Never in the WS forward allowlist
# and always dropped from the HTTP forward set, so a client-supplied copy on
# a request that goes THROUGH THIS PROXY can never reach the broker — see
# resolve_room_role(). This guarantee is scoped to the proxy path: a request
# that reaches the broker some other way (an enforced-Kubernetes deployment
# routes the browser straight to the pod, bypassing this module entirely) is
# not covered here — the sidecar Envoy's header-stripping Lua filter
# (charts/volundr and charts/skuld envoy.headerNames) and the broker's own
# ext_authz/ws_auth checks are that path's defense, not this constant.
# Dev-identity query params mapped onto x-auth-* headers for the broker leg.
_DEV_QUERY_TO_HEADER = (
    ("devUserId", "x-auth-user-id"),
    ("devEmail", "x-auth-email"),
    ("devTenantId", "x-auth-tenant"),
    ("devRoles", "x-auth-roles"),
)
_DEV_QUERY_PARAMS = frozenset(query_key for query_key, _ in _DEV_QUERY_TO_HEADER)


def _dev_asserted(conn: WebSocket | Request) -> dict[str, str]:
    """The ``x-auth-*`` identity a local-dev browser asserts, by header or query param."""
    asserted = {k.lower(): v for k, v in conn.headers.items() if k.lower() in _IDENTITY_HEADERS}
    for query_key, header in _DEV_QUERY_TO_HEADER:
        if value := conn.query_params.get(query_key):
            asserted[header] = value
    return asserted


def _forwarded_principal(
    conn: WebSocket | Request, principal: Principal | None, *, dev_identity: bool
) -> Principal | None:
    """The person the broker leg will carry as the caller, for naming their messages.

    Outside local dev that is always the proxy's own *principal*. In local dev a browser
    may assert another person (``devUserId``); the broker then records that person, so
    their name has to be looked up for them and not for the proxy's own principal.
    """
    if not dev_identity:
        return principal
    asserted = _dev_asserted(conn)
    user_id = asserted.get("x-auth-user-id", "").strip()
    if not user_id:
        return principal
    roles = [r for r in asserted.get("x-auth-roles", "").split(",") if r.strip()]
    return Principal(
        user_id=user_id,
        email=asserted.get("x-auth-email", "").strip(),
        tenant_id=asserted.get("x-auth-tenant", "").strip(),
        roles=roles,
    )


def _verified_identity_headers(
    principal: Principal | None, display_name: str = ""
) -> dict[str, str]:
    """Project a principal the proxy resolved itself onto ``x-auth-*`` headers.

    ``display_name`` is the proxy's own resolution of the caller's name
    (``SkuldPortRegistry.resolve_display_name``); it is sent only when there is one.
    """
    if principal is None or not principal.user_id:
        return {}
    headers = {
        "x-auth-user-id": principal.user_id,
        "x-auth-tenant": principal.tenant_id,
        "x-auth-roles": ",".join(principal.roles),
    }
    if principal.email:
        headers["x-auth-email"] = principal.email
    if display_name:
        headers[DISPLAY_NAME_HEADER] = urllib.parse.quote(display_name, safe="")
    return headers


def _proxy_forward_headers(
    websocket: WebSocket,
    *,
    include_cookie: bool,
    dev_identity: bool,
    principal: Principal | None,
    room_role: str | None = None,
    display_name: str = "",
) -> dict[str, str]:
    """Build the header set forwarded from the browser leg to the broker leg.

    The downstream session treats ``x-auth-*`` as identity verified by a
    trusted proxy, so outside local dev the client's own ``x-auth-*`` headers
    and dev query params are dropped and *principal* (resolved by the
    configured identity adapter) is projected instead. With ``dev_identity``
    the browser-asserted dev identity is forwarded as-is.

    ``room_role``, when resolved, is stamped as ``ROOM_ROLE_HEADER``. It is
    never in ``allow``, so a client-supplied copy on the incoming WebSocket is
    never part of ``headers`` before this stamps the proxy's own value. The
    same holds for ``display_name`` outside local dev: it is projected with the
    other ``x-auth-*`` values from the proxy's own resolution, never from the
    client's copy. With ``dev_identity`` a browser-asserted display name is
    forwarded like the rest of the dev identity.
    """
    allow = {"authorization"}
    if include_cookie:
        allow.add("cookie")
    if dev_identity:
        allow |= _IDENTITY_HEADERS
    headers = {k: v for k, v in websocket.headers.items() if k.lower() in allow}
    if not dev_identity or not _dev_asserted(websocket).get("x-auth-user-id", "").strip():
        # The proxy's own principal: always outside local dev, and in local dev when the
        # browser asserts nobody else (the dev user's own tab).
        headers = {k: v for k, v in headers.items() if k.lower() not in _IDENTITY_HEADERS}
        headers.update(_verified_identity_headers(principal, display_name))
    else:
        for query_key, header in _DEV_QUERY_TO_HEADER:
            if value := websocket.query_params.get(query_key):
                headers[header] = value
        # ``display_name`` was resolved for the asserted person (_forwarded_principal): their
        # stored name wins over one the browser asserted, which stands only when there is none.
        if display_name:
            headers[DISPLAY_NAME_HEADER] = urllib.parse.quote(display_name, safe="")
    if room_role is not None:
        headers[ROOM_ROLE_HEADER] = room_role
    return headers


def _without_dev_params(
    params: list[tuple[str, str]], *, dev_identity: bool
) -> list[tuple[str, str]]:
    """Drop dev-identity query params unless dev identity is honoured."""
    if dev_identity:
        return params
    return [(key, value) for key, value in params if key not in _DEV_QUERY_PARAMS]


async def _revalidate_loop(
    websocket: WebSocket,
    revalidate: Callable[[], Awaitable[bool]],
    interval: float,
) -> None:
    """Periodically re-check attach/room-role and close on revoke or demotion.

    A session_participants grant revoked (or demoted) after connect must not
    leave the live socket usable at its original privilege until the browser
    happens to reconnect — this closes it within one interval. *revalidate*
    itself is responsible for treating its own transient failures (a network
    blip to the identity/authorization backend) as "still allowed" rather
    than raising — only an explicit "no longer allowed" result closes the
    socket in the ordinary path below.

    A raise reaching this function is therefore an UNEXPECTED failure of the
    loop itself, not a routine revalidation outcome, and must not be
    swallowed: a silently-dead revalidation loop leaves an already-open
    socket at its original privilege forever, which is exactly the gap this
    loop exists to close. Fail closed and loud instead — log it and close
    the socket, rather than leave it running unrevalidated with no signal.
    """
    try:
        while True:
            await asyncio.sleep(interval)
            if not await revalidate():
                await websocket.close(code=1008, reason="Access revoked or downgraded")
                return
    except Exception:
        logger.error(
            "_revalidate_loop: revalidation loop failed unexpectedly; closing the "
            "socket rather than leaving it un-revalidated for the rest of its life",
            exc_info=True,
        )
        with suppress(Exception):
            # The connection may already be gone (the reason this raised in
            # the first place); closing it is a best-effort cleanup, not the
            # signal — the log line above is.
            await websocket.close(code=1011, reason="Revalidation failed")


async def bridge_websocket(
    websocket: WebSocket,
    connect_url: str,
    *,
    headers: Mapping[str, str],
    connect_kwargs: dict[str, object] | None = None,
    on_connected: Callable[[], None] | None = None,
    revalidate: Callable[[], Awaitable[bool]] | None = None,
    revalidate_interval: float = 5.0,
) -> None:
    """Bridge one accepted browser socket to a resolved session endpoint.

    *headers* is the complete upstream header set; build it with
    ``_proxy_forward_headers`` so identity policy is applied in one place.

    *revalidate*, when given, is polled every *revalidate_interval* seconds
    for as long as the connection stays open; a ``False`` result closes it
    (see ``_revalidate_loop``) — this is how a revoked or demoted
    session_participants grant reaches an ALREADY-OPEN socket, not just new
    connection attempts.
    """
    import websockets.asyncio.client as ws_client

    forwarded_headers = dict(headers)
    await websocket.accept()
    async with ws_client.connect(
        connect_url,
        max_size=_WS_PROXY_MAX_FRAME_BYTES,
        additional_headers=forwarded_headers,
        **(connect_kwargs or {}),
    ) as broker_ws:
        if on_connected is not None:
            on_connected()

        async def browser_to_broker() -> None:
            with suppress(Exception):
                async for msg in websocket.iter_text():
                    await broker_ws.send(msg)

        async def broker_to_browser() -> None:
            with suppress(Exception):
                async for msg in broker_ws:
                    await websocket.send_text(str(msg))

        pumps = [
            asyncio.create_task(browser_to_broker()),
            asyncio.create_task(broker_to_browser()),
        ]
        if revalidate is not None:
            pumps.append(
                asyncio.create_task(_revalidate_loop(websocket, revalidate, revalidate_interval))
            )
        try:
            done, _ = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        finally:
            # Also drain both pumps when the outer request is cancelled. A
            # reconnect must not leave an old view forwarding in the background.
            for task in pumps:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)
        for task in done:
            task.result()


async def _proxy_ws(
    websocket: WebSocket,
    session_id: str,
    skuld_reg: SkuldPortRegistry,
    broker_path: str,
    *,
    log_label: str,
    include_cookie: bool = False,
    required_room_role: str | None = None,
) -> None:
    """Proxy a WebSocket to a session's Skuld broker (ownership-guarded).

    Identity guard → port lookup → bidirectional pump → M-8 self-heal on a
    never-connected broker leg. The per-route differences are the broker
    path, whether the browser cookie is forwarded and the log label. Identity
    forwarding follows the registry's ``dev_identity`` policy.
    """
    principal = await _proxy_principal(websocket)
    user_id, tenant_id, roles = (
        (principal.user_id, principal.tenant_id, tuple(principal.roles))
        if principal is not None
        else (None, None, ())
    )
    if not await skuld_reg.may_attach(session_id, user_id, tenant_id, roles):
        await websocket.close(code=1008, reason="Not authorized for this session")
        return
    room_role = await skuld_reg.resolve_room_role(session_id, user_id, tenant_id, roles)
    if room_role is None:
        # may_attach already allowed this connection, but no role resolver
        # could name a specific role for it. Stamp the least-privilege
        # value explicitly rather than omitting the header: the broker
        # (ws_auth.room_role_source="proxy" on this, the process backend)
        # treats a genuinely MISSING header from a loopback dial as owner,
        # and this proxy always dials the broker over loopback — an
        # omitted header here would silently hand out owner to a
        # connection this proxy could not actually place a role on.
        room_role = "viewer"
    if (
        required_room_role is not None
        and ROOM_ROLE_RANK[room_role] < ROOM_ROLE_RANK[required_room_role]
    ):
        await websocket.close(
            code=1008, reason=f"This channel requires the {required_room_role} room role"
        )
        return

    port = skuld_reg.get_port(session_id)
    target = None if port is not None else await skuld_reg.resolve_target(session_id)
    if port is None and target is None:
        # A newly advertised session may not have a listening broker yet.
        # Only the runtime's confirmed death makes this connection terminal.
        confirmed_dead = await skuld_reg.reconcile_dead(session_id)
        await websocket.accept()
        await websocket.close(
            code=4410 if confirmed_dead else 4411,
            reason="Session is no longer running"
            if confirmed_dead
            else "Session is starting; retry",
        )
        return

    connected = False

    def _mark_connected() -> None:
        nonlocal connected
        connected = True

    async def _revalidate() -> bool:
        """Re-check attach and room role; False closes the live socket.

        A single resolve_room_role call covers both: it is None exactly when
        may_attach would now also refuse (read_room and attach are granted to
        the identical principal set — see SessionService.attributed_resource),
        and a lower-ranked result than the connection's original room_role is
        a demotion, which must close it just as a full revoke does.
        """
        current_role = await skuld_reg.resolve_room_role(session_id, user_id, tenant_id, roles)
        if current_role is None:
            return False
        original_rank = ROOM_ROLE_RANK.get(room_role or "", -1)
        return ROOM_ROLE_RANK[current_role] >= original_rank

    # Resolved before the bridge's catch-all below: a failed lookup must surface as an
    # error, not as a silently refused socket.
    display_name = await skuld_reg.resolve_display_name(
        _forwarded_principal(websocket, principal, dev_identity=skuld_reg.dev_identity)
    )
    tracking_key = (session_id, user_id or "")
    skuld_reg.track_connection(*tracking_key, websocket)
    try:
        connect_url = f"ws://127.0.0.1:{port}{broker_path}"
        connect_kwargs: dict[str, object] = {}
        if target is not None:
            connect_url = _session_target_url(target.service_url, broker_path, websocket=True)
            connect_kwargs = {
                "host": target.connect_host,
                "port": target.connect_port,
                "proxy": None,
            }
        # Carry the browser's supported replay negotiation across the proxy.
        # Auth query parameters are handled as headers, never copied into this URL.
        if broker_path == "/session":
            negotiation = {}
            for key, allowed in (
                ("history", {"recent"}),
                ("history_protocol", {"2"}),
                ("history_delivery", {"none"}),
                ("part_paging", {"1"}),
            ):
                value = websocket.query_params.get(key)
                if value in allowed:
                    negotiation[key] = value
            if negotiation:
                connect_url += "?" + urllib.parse.urlencode(negotiation)
        await bridge_websocket(
            websocket,
            connect_url,
            headers=_proxy_forward_headers(
                websocket,
                include_cookie=include_cookie,
                dev_identity=skuld_reg.dev_identity,
                principal=principal,
                room_role=room_role,
                display_name=display_name,
            ),
            connect_kwargs=connect_kwargs,
            on_connected=_mark_connected,
            revalidate=_revalidate,
            revalidate_interval=skuld_reg.revalidate_interval_seconds,
        )
    except Exception:
        logger.debug("%s ended for session %s", log_label, _sanitize_log(session_id))
    finally:
        skuld_reg.untrack_connection(*tracking_key, websocket)
        # M-8 self-heal: if the broker leg never connected, only drop a stale
        # RUNNING port when the pod-authoritative reconcile CONFIRMS the
        # session is dead — never on a transient blip against a live pod.
        if not connected:
            confirmed_dead = await skuld_reg.reconcile_dead(session_id)
            if confirmed_dead:
                skuld_reg.unregister(session_id)
            with suppress(Exception):
                await websocket.close(
                    code=4410 if confirmed_dead else 4411,
                    reason="Session is no longer running"
                    if confirmed_dead
                    else "Session is starting; retry",
                )
        else:
            with suppress(Exception):
                await websocket.close()


def get_skuld_registry() -> SkuldPortRegistry | None:
    """Return the active SkuldPortRegistry, if any."""
    return _skuld_registry


def _install_skuld_registry(registry: SkuldPortRegistry) -> None:
    """Expose the active registry to mini-mode composition without hidden wiring."""
    global _skuld_registry  # noqa: PLW0603
    _skuld_registry = registry


def _session_target_url(
    service_url: str,
    path: str,
    *,
    websocket: bool = False,
) -> str:
    """Build a session-service URL while preserving its routing authority."""
    parsed = urllib.parse.urlsplit(service_url)
    if parsed.scheme not in {"http", "https", "ws", "wss"} or not parsed.netloc:
        raise ValueError("Session proxy target must be an absolute URL")
    scheme = parsed.scheme
    if websocket:
        scheme = "wss" if parsed.scheme in {"https", "wss"} else "ws"
    return urllib.parse.urlunsplit((scheme, parsed.netloc, path, "", ""))


def _session_http_connect_url(target: SessionProxyTarget, path: str) -> tuple[str, str]:
    """Return the gateway URL and Host header for an HTTP session request."""
    return target.http_url(path)


async def _proxy_http(
    request: Request,
    session_id: str,
    path: str,
    skuld_reg: SkuldPortRegistry,
    *,
    broker_prefix: str,
    file_timeout: httpx.Timeout,
    required_room_role: str | None = None,
) -> Response:
    """Proxy an HTTP request to ``{broker_prefix}/{path}`` of a session's Skuld broker.

    Same attach guard and identity resolution as the WebSocket legs
    (``_proxy_ws``): without it, any authenticated caller who can reach the host could
    call a session's broker API (workflow gates, room join, voice, ...) regardless of who
    owns the session. ``required_room_role`` is the room role the route needs; ``None``
    asks ``required_role_for_route`` (the broker's ``/api`` routes differ in what they
    need), a channel that is the owner's alone names ``"owner"``. ``file_timeout`` times
    the routes that carry a session's files.
    """
    principal = await _proxy_principal(request)
    user_id, tenant_id, roles = (
        (principal.user_id, principal.tenant_id, tuple(principal.roles))
        if principal is not None
        else (None, None, ())
    )
    if not await skuld_reg.may_attach(session_id, user_id, tenant_id, roles):
        return JSONResponse({"detail": "Not authorized for this session"}, status_code=403)
    room_role = await skuld_reg.resolve_room_role(session_id, user_id, tenant_id, roles)
    if room_role is None:
        # See the matching comment in _proxy_ws: stamp least privilege
        # explicitly rather than omit the header, which a loopback-dialed
        # proxy connection could otherwise have read as owner.
        room_role = "viewer"

    port = skuld_reg.get_port(session_id)
    target = None if port is not None else await skuld_reg.resolve_target(session_id)
    if port is None and target is None:
        return JSONResponse({"detail": "Session not found"}, status_code=404)

    from urllib.parse import quote

    # Skuld workflow gate ids use ":" as an internal delimiter, so the
    # session proxy needs to accept it in path segments while still
    # rejecting slashes and traversal tokens.
    allowed_segment = re.compile(r"^[A-Za-z0-9._~:-]+$")
    raw_segments = path.split("/")
    normalized_segments: list[str] = []
    for seg in raw_segments:
        if seg in ("", ".", ".."):
            return JSONResponse({"detail": "Invalid path"}, status_code=400)
        if "\\" in seg or not allowed_segment.fullmatch(seg):
            return JSONResponse({"detail": "Invalid path"}, status_code=400)
        normalized_segments.append(seg)

    unquoted_path = "/".join(normalized_segments)
    required_role = (
        required_room_role
        if required_room_role is not None
        else required_role_for_route(request.method, unquoted_path)
    )
    # An unresolvable role (may_attach passed, but resolve_room_role could
    # not name one) is least privilege, "viewer" — never "no access at
    # all", which would 403 even the routes every attached caller may use.
    effective_role = room_role or "viewer"
    if ROOM_ROLE_RANK[effective_role] < ROOM_ROLE_RANK[required_role]:
        return JSONResponse(
            {"detail": f"This route requires the {required_role} room role"},
            status_code=403,
        )

    sanitized_path = "/".join(quote(seg, safe="") for seg in normalized_segments)
    proxy_path = f"{broker_prefix}/{sanitized_path}"
    url = f"http://127.0.0.1:{port}{proxy_path}"
    params = dict(
        _without_dev_params(request.query_params.multi_items(), dev_identity=skuld_reg.dev_identity)
    )
    # Same identity policy as the WebSocket legs: outside local dev the
    # session only ever sees x-auth-* the proxy resolved itself. The room
    # role header is always dropped from the client's own request and
    # replaced with the proxy's own resolution, never conditionally.
    dropped = {
        "host",
        "content-length",
        "transfer-encoding",
        ROOM_ROLE_HEADER,
        ROOM_CALLER_SESSION_HEADER,
    }
    dev_asserted = skuld_reg.dev_identity and bool(
        _dev_asserted(request).get("x-auth-user-id", "").strip()
    )
    if not dev_asserted:
        dropped |= _IDENTITY_HEADERS
    headers = {k: v for k, v in request.headers.items() if k.lower() not in dropped}
    verified = await _proxy_principal(request)
    caller = _forwarded_principal(request, verified, dev_identity=skuld_reg.dev_identity)
    display_name = await skuld_reg.resolve_display_name(caller)
    if not dev_asserted:
        headers.update(_verified_identity_headers(verified, display_name))
    else:
        for query_key, header in _DEV_QUERY_TO_HEADER:
            if value := request.query_params.get(query_key):
                headers[header] = value
        if display_name:
            headers[DISPLAY_NAME_HEADER] = urllib.parse.quote(display_name, safe="")
    if room_role is not None:
        headers[ROOM_ROLE_HEADER] = room_role
    if target is not None:
        url, service_host = _session_http_connect_url(target, proxy_path)
        headers["Host"] = service_host
    body = await request.body()

    # A session's files are timed by ``session_file_stream`` (a gap between chunks,
    # no total); every other call keeps the short limit.
    file_route = broker_prefix == "/api" and _is_file_body_route(request.method, unquoted_path)
    timeout = file_timeout if file_route else httpx.Timeout(PROXY_READ_TIMEOUT_SECONDS)
    request_kwargs = {"params": params, "headers": headers, "content": body or None}

    # A GET's answer streams (LEX-3349): a session on a slow link sends a large file
    # for minutes, and buffering it here made the caller's wait for headers a
    # whole-file time limit.
    if request.method == "GET":
        client = httpx.AsyncClient(timeout=timeout)
        try:
            streamed = await open_stream(client, "GET", url, **request_kwargs)
        except httpx.TimeoutException as exc:
            return _broker_timeout(session_id, request.method, proxy_path, exc, timeout=timeout)
        except httpx.ConnectError as exc:
            return _broker_unreachable(session_id, request.method, proxy_path, exc)
        except httpx.TransportError as exc:
            return _broker_transport_failed(session_id, request.method, proxy_path, exc)
        if streamed.status_code < 500:
            return await relay_stream(
                streamed,
                client,
                label=f"session {session_id} broker GET {proxy_path}",
                headers=end_to_end_headers(streamed),
            )
        try:
            await read_and_close(streamed, client)
        except httpx.TimeoutException as exc:
            return _broker_timeout(session_id, request.method, proxy_path, exc, timeout=timeout)
        except httpx.TransportError as exc:
            return _broker_transport_failed(session_id, request.method, proxy_path, exc)
        _log_broker_failure(
            session_id,
            request.method,
            proxy_path,
            f"broker answered {streamed.status_code}",
            _broker_detail(streamed),
        )
        return Response(
            content=streamed.content,
            status_code=streamed.status_code,
            headers=decoded_body_headers(streamed),
        )

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.request(method=request.method, url=url, **request_kwargs)
        if resp.status_code >= 500:
            _log_broker_failure(
                session_id,
                request.method,
                proxy_path,
                f"broker answered {resp.status_code}",
                _broker_detail(resp),
            )
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=decoded_body_headers(resp),
        )
    except httpx.TimeoutException as exc:
        return _broker_timeout(session_id, request.method, proxy_path, exc, timeout=timeout)
    except httpx.ConnectError as exc:
        return _broker_unreachable(session_id, request.method, proxy_path, exc)
    except httpx.TransportError as exc:
        return _broker_transport_failed(session_id, request.method, proxy_path, exc)


def register_session_proxy_routes(
    app: FastAPI,
    skuld_reg: SkuldPortRegistry,
    *,
    session_file_stream: SessionFileStreamConfig | None = None,
) -> None:
    """Register the ``/s/{session_id}`` session-proxy routes on *app*.

    Shared by the mini-mode root app and the standalone Volundr deployment
    (K8s), where no CLI root app exists to terminate the browser's session
    traffic. Sessions resolve first by local broker port, then through the
    registry's target resolver (e.g. the OpenShell gateway).

    *session_file_stream* (the platform config's ``session_file_stream``) times a
    session's file routes; this hop dials the session's broker, which can be the
    lossy link a large file crosses slowly (LEX-3349).
    """
    file_stream = session_file_stream or SessionFileStreamConfig()
    file_timeout = stream_timeout(
        connect_seconds=file_stream.connect_timeout_seconds,
        read_seconds=file_stream.read_timeout_seconds,
    )

    @app.websocket("/s/{session_id}/session")
    async def skuld_ws_proxy(
        websocket: WebSocket,
        session_id: str,
    ) -> None:
        """Proxy the browser chat WebSocket to the session's Skuld broker."""
        await _proxy_ws(
            websocket,
            session_id,
            skuld_reg,
            "/session",
            log_label="Skuld WS proxy",
            include_cookie=True,
        )

    @app.api_route(
        "/s/{session_id}/api/{path:path}",
        methods=["GET", "POST", "PUT", "DELETE"],
        include_in_schema=False,
    )
    async def skuld_http_proxy(request: Request, session_id: str, path: str) -> Response:
        """Proxy HTTP requests to the Skuld subprocess (ownership-guarded)."""
        return await _proxy_http(
            request, session_id, path, skuld_reg, broker_prefix="/api", file_timeout=file_timeout
        )

    @app.websocket("/s/{session_id}/voice")
    @app.websocket("/s/{session_id}/voice/")
    async def skuld_voice_ws_proxy(
        websocket: WebSocket,
        session_id: str,
    ) -> None:
        """Proxy the voice channel's WebSocket to the session's Skuld broker (owner only)."""
        await _proxy_ws(
            websocket,
            session_id,
            skuld_reg,
            SESSION_VOICE_PATH,
            log_label="Skuld voice WS proxy",
            include_cookie=False,
            required_room_role=_VOICE_ROOM_ROLE,
        )

    @app.api_route(
        "/s/{session_id}/voice/api/{path:path}",
        methods=["GET", "POST", "PATCH", "DELETE"],
        include_in_schema=False,
    )
    async def skuld_voice_http_proxy(request: Request, session_id: str, path: str) -> Response:
        """Proxy the voice channel's REST routes to the session's Skuld broker (owner only)."""
        return await _proxy_http(
            request,
            session_id,
            path,
            skuld_reg,
            broker_prefix=f"{SESSION_VOICE_PATH}/api",
            file_timeout=file_timeout,
            required_room_role=_VOICE_ROOM_ROLE,
        )

    @app.get("/s/{session_id}/voice/health", include_in_schema=False)
    async def skuld_voice_health_proxy(request: Request, session_id: str) -> Response:
        """Proxy the voice channel's health check to the session's Skuld broker (owner only)."""
        return await _proxy_http(
            request,
            session_id,
            "health",
            skuld_reg,
            broker_prefix=SESSION_VOICE_PATH,
            file_timeout=file_timeout,
            required_room_role=_VOICE_ROOM_ROLE,
        )

    @app.get("/s/{session_id}/health", include_in_schema=False)
    async def skuld_health_proxy(request: Request, session_id: str) -> Response:
        """Proxy health check to the Skuld subprocess."""
        del request
        port = skuld_reg.get_port(session_id)
        target = None if port is not None else await skuld_reg.resolve_target(session_id)
        if port is None and target is None:
            return JSONResponse({"detail": "Session not found"}, status_code=404)

        try:
            url = f"http://127.0.0.1:{port}/health"
            headers: dict[str, str] = {}
            if target is not None:
                url, service_host = _session_http_connect_url(target, "/health")
                headers["Host"] = service_host
            async with httpx.AsyncClient(timeout=5) as client:
                resp = await client.get(url, headers=headers)
            return Response(
                content=resp.content,
                status_code=resp.status_code,
                headers=dict(resp.headers),
            )
        except httpx.ConnectError:
            return JSONResponse(
                {"detail": "Skuld broker not ready"},
                status_code=502,
            )
