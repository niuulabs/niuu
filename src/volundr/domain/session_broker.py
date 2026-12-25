"""How Forge reaches a live session's Skuld broker over HTTP.

Every server-side call Forge makes to a session's broker resolves it the same way:
the session's chat endpoint names the broker, path segments are quoted onto that
base, and OpenShell service hosts are routed through the in-cluster gateway. A pod
manager whose chat endpoint is Forge's own session proxy (VM sessions) names the
broker's target instead (``PodManager.broker_target``). The REST proxy routes
(including the presented-file download) and the notification image copies share
these helpers so they cannot drift apart.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from urllib.parse import quote, urlsplit, urlunsplit

from niuu.ports.session_proxy import SessionProxyTarget
from volundr.domain.models import Session

DEFAULT_OPENSHELL_INTERNAL_GATEWAY_URL = "http://openshell.openshell.svc.cluster.local:8080"
OPENSHELL_SERVICE_HOST_SUFFIX = ".openshell.localhost"
#: The broker's HTTP API root and its presented-file route (``present-file`` staging).
BROKER_API_SEGMENT = "api"
PRESENTED_FILE_ROUTE = ("files", "presented")
#: Broker answers to a presented-file download that reach the caller as they are: an
#: unknown id (404) and, for a resolved link (LEX-2110), a refusal at download time (403:
#: now outside the roots, secret-shaped, or asked for by a viewer; 413: grown past the
#: cap) and a file that changed since it was resolved (410).
PRESENTED_FILE_FORWARD_STATUSES = frozenset({403, 404, 410, 413})
#: The broker's host-path link resolver (LEX-2110) and the refusals it answers with:
#: outside the roots or secret-shaped (403), missing (404), over the size cap (413),
#: not decodable (422).
SESSION_LINK_RESOLVE_ROUTE = ("files", "resolve")
SESSION_LINK_RESOLVE_STATUSES = frozenset({403, 404, 413, 422})
#: The broker's open-url routes (LEX-3033). A result's 400 (bad body, with a ``code``),
#: 409 (already resolved) and 410 (expired) carry the request's state and reach the
#: app whole; 404 (unknown request) reaches it with the broker's detail.
OPEN_URL_ROUTE = ("open-url",)
OPEN_URL_PASSTHROUGH_STATUSES = frozenset({400, 409, 410})
OPEN_URL_FORWARD_STATUSES = frozenset({404})
OPEN_URL_UNSUPPORTED_DETAIL = (
    "this session's broker has no open-url routes; restart the session on a current Forge"
)
#: What a broker's HTTP framework answers for a route it does not have.
ROUTE_NOT_FOUND = "Not Found"
#: A broker older than LEX-2110 has no files/resolve: say so, distinct from a missing file.
RESOLVE_PATH_UNSUPPORTED_CODE = "resolve_path_unsupported"
RESOLVE_PATH_UNSUPPORTED_DETAIL = (
    "this session's broker has no files/resolve (it does not advertise "
    "capabilities.resolve_path); restart the session on a current Forge"
)
_CHAT_PATH_SUFFIX = "/session"
#: ``PodManager.broker_target``: None means the broker is at the chat endpoint.
BrokerTargetLookup = Callable[[Session], Awaitable[SessionProxyTarget | None]]


def broker_base_url(chat_endpoint: str) -> str:
    """The broker's HTTP base URL for a session's WebSocket chat endpoint."""
    base_url = chat_endpoint.replace("wss://", "https://").replace("ws://", "http://")
    if base_url.endswith(_CHAT_PATH_SUFFIX):
        base_url = base_url[: -len(_CHAT_PATH_SUFFIX)]
    return base_url


def session_proxy_url(base_url: str, *path_segments: str) -> str:
    """Build a validated session-pod URL from a trusted base and encoded path segments."""
    parsed = urlsplit(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Session proxy target must be an absolute http(s) URL")

    segments = [quote(segment, safe="") for segment in path_segments]
    base_path = parsed.path.rstrip("/")
    suffix = "/".join(segments)
    if base_path and suffix:
        path = f"{base_path}/{suffix}"
    elif base_path:
        path = base_path
    elif suffix:
        path = f"/{suffix}"
    else:
        path = "/"
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def presented_file_url(base_url: str, file_id: str) -> str:
    """The broker URL serving a presented file by its opaque id."""
    return session_proxy_url(base_url, BROKER_API_SEGMENT, *PRESENTED_FILE_ROUTE, file_id)


def server_side_http_proxy_target(
    url: str,
    *,
    gateway_url: str = DEFAULT_OPENSHELL_INTERNAL_GATEWAY_URL,
) -> tuple[str, dict[str, str]]:
    """Route an OpenShell service URL through the in-cluster gateway."""
    parsed = urlsplit(url)
    if not parsed.hostname or not parsed.hostname.endswith(OPENSHELL_SERVICE_HOST_SUFFIX):
        return url, {}

    gateway = urlsplit(gateway_url)
    if not gateway.scheme or not gateway.netloc:
        raise ValueError("OpenShell internal gateway must be an absolute URL")

    routed_url = urlunsplit(
        (gateway.scheme, gateway.netloc, parsed.path, parsed.query, parsed.fragment)
    )
    return routed_url, {"Host": parsed.netloc}


def broker_target_request(
    target: SessionProxyTarget, *path_segments: str
) -> tuple[str, dict[str, str]]:
    """The URL and routing headers that reach ``path_segments`` on a broker target.

    Forge dials the target's connect address and names its service in the Host
    header, exactly as the session proxy does for ``/s/{id}/...``.
    """
    path = urlsplit(session_proxy_url(target.service_url, *path_segments)).path
    url, host = target.http_url(path)
    return url, {"Host": host}


def broker_target_websocket(
    target: SessionProxyTarget, path: str, query: str = ""
) -> tuple[str, dict[str, object]]:
    """The WebSocket URL and connect overrides that reach ``path`` on a broker target.

    The URL names the target's service (its authority is the routing Host) and the
    socket is opened to the target's connect address, exactly as the session proxy
    dials ``/s/{id}/session``.
    """
    parsed = urlsplit(target.service_url)
    if parsed.scheme not in {"http", "https", "ws", "wss"} or not parsed.netloc:
        raise ValueError("Session broker target must be an absolute URL")
    scheme = "wss" if parsed.scheme in {"https", "wss"} else "ws"
    url = urlunsplit((scheme, parsed.netloc, path, query, ""))
    return url, {"host": target.connect_host, "port": target.connect_port, "proxy": None}
