"""Whose device is calling, asked anew each time of the local Tailscale daemon."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from ipaddress import IPv4Network, IPv6Network, ip_address
from typing import Any

import httpx

from niuu.ports.message_log import OwnerDevices

_TAILNET = (IPv4Network("100.64.0.0/10"), IPv6Network("fd7a:115c:a1e0::/48"))
#: Go's zero time: some daemon versions write it for a key that never expires.
_NEVER = "0001-01-01T00:00:00Z"


class TailscaleOwnerDevices(OwnerDevices):
    """``devices`` are ``<user id>:<stable node id>``. Any doubt is a no."""

    def __init__(self, devices: Iterable[str], *, socket_path: str, timeout_seconds: float) -> None:
        self._devices = frozenset(devices)
        self._socket_path = socket_path
        self._timeout = timeout_seconds

    async def include(self, host: str, port: int) -> bool:
        try:
            address = ip_address(host)
        except ValueError:
            return False
        mapped = getattr(address, "ipv4_mapped", None)
        address = mapped or address
        if port <= 0 or not any(address in net for net in _TAILNET):
            return False
        node = await self._node(
            f"[{address}]:{port}" if address.version == 6 else f"{address}:{port}"
        )
        return node is not None and self._listed(node)

    async def _node(self, caller: str) -> dict[str, Any] | None:
        transport = httpx.AsyncHTTPTransport(uds=self._socket_path)
        try:
            async with httpx.AsyncClient(transport=transport, timeout=self._timeout) as client:
                answer = await client.get(
                    "http://local-tailscaled.sock/localapi/v0/whois", params={"addr": caller}
                )
                node = answer.json().get("Node") if answer.status_code == 200 else None
        except (httpx.HTTPError, ValueError, AttributeError):
            return None
        return node if isinstance(node, dict) else None

    def _listed(self, node: dict[str, Any]) -> bool:
        """Tagged, shared in from another tailnet, jailed or expired: nobody."""
        if node.get("Tags") or node.get("Sharer") or node.get("IsJailed") or node.get("Expired"):
            return False
        host = node.get("Hostinfo") or {}
        if not isinstance(host, dict) or host.get("ShareeNode"):
            return False
        expiry = node.get("KeyExpiry")
        if expiry not in (None, _NEVER) and not _is_ahead(expiry):
            return False
        return f"{node.get('User')}:{node.get('StableID')}" in self._devices


def _is_ahead(moment: object) -> bool:
    try:
        return datetime.fromisoformat(str(moment)) > datetime.now(UTC)
    except (TypeError, ValueError):
        return False
