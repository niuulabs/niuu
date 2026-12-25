"""Requests one Forge signs for a session it holds, for another Forge of its Guild.

A session's credential is valid only on its own Forge. To reach a session on another
Forge, the home Forge verifies that credential and then signs a request of its own with
its Ed25519 key, saying which session it speaks for and what that session asks. The
Guild relays the signed bytes; the receiving Forge verifies the signature against the
key the Guild vouches for and acts as the session's owner, with that session's scopes.

The signature covers :func:`niuu.domain.node_auth.signing_message` (method, the logical
path below, the timestamp and a hash of the whole body), and the body names the target
Forge, the session, the operation and a nonce, so none of them can be changed or moved.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

#: The logical path a request for another Forge is signed for, and the route that receives it.
FORGE_REQUEST_PATH = "/api/v1/forge/peer/requests"
#: Where each Forge serves the public half of its signing key.
FORGE_KEY_PATH = "/api/v1/forge/peer/key"
#: The Guild relays a signed request to the Forge it names.
GUILD_RELAY_PATH = "/api/v1/niuu/guild/peer/requests"
#: The Guild lists the Forges a session's owner can reach (signed, like a request).
GUILD_DIRECTORY_PATH = "/api/v1/niuu/guild/peer/directory"
#: The Guild's answer to "may this Forge sign, and with which key".
GUILD_FORGE_PATH = "/api/v1/niuu/guild/peer/forges/{forge_id}"

#: ``ForgeRequest.target`` of a request for the Guild itself.
GUILD_TARGET = "guild"
#: Set on every answer of a peer endpoint, so an older host's 404 or 401 is never
#: mistaken for an answer about the request.
PEER_HEADER = "x-niuu-peer"
PEER_VERSION = 1
#: Request state a receiving Forge sets on the call it makes for a verified signed request.
#: Only in-process code can set ASGI state, so no client can claim it.
VOUCHED_STATE_KEY = "vouched_session"

#: ``config`` key of a Guild registry entry: the tenants this Forge may sign for. A Forge
#: without it signs for nobody.
PEER_TENANTS_KEY = "peer_tenants"


class ForgePeerError(Exception):
    """A cross-Forge request cannot be made or admitted."""


class ForgeRequestAuthError(ForgePeerError):
    """The request does not prove it comes from a trusted Forge. Answered as one uniform 401."""


class ForgePeerUnavailableError(ForgePeerError):
    """A Forge or the Guild cannot be asked: unreachable, too old, or not set up for it."""


class SessionClaim(BaseModel):
    """The session a Forge speaks for, as that Forge verified it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: str = Field(min_length=36, max_length=36)
    session_name: str = ""
    owner_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    email: str = ""
    scopes: tuple[str, ...] = ()


class PeerOperation(BaseModel):
    """One Forge API call, to be made on the target Forge."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    method: Literal["GET", "POST", "PATCH"]
    path: str = Field(pattern=r"^/api/v1/forge/[A-Za-z0-9_\-./:]*$")
    query: tuple[tuple[str, str], ...] = ()
    body: dict[str, Any] | None = None


class ProjectSnapshot(BaseModel):
    """What another Forge needs to hold a copy of a session's project.

    ``role`` is the session owner's role on it where the request comes from; the copy
    gives them that role and no more. ``owners`` are the user ids who own the project
    there, so the copy is theirs too.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1)
    #: Empty for a project registered before projects had slugs.
    slug: str = ""
    name: str = Field(min_length=1)
    description: str = ""
    brief: str = ""
    repo_url: str = ""
    home_instance_id: str = Field(min_length=1)
    role: str = Field(min_length=1)
    owners: tuple[str, ...] = Field(min_length=1)


class LaunchContext(BaseModel):
    """What a launch on another Forge takes from the calling session's own Forge.

    ``connections`` are the records that session's launch attached (ids and settings,
    never a secret), so what it launches gets the same ones; ``None`` when its Forge has
    no record of them.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    connections: tuple[dict[str, Any], ...] | None = None
    project: ProjectSnapshot | None = None


class ForgeRequest(BaseModel):
    """The signed body of one cross-Forge request."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1] = PEER_VERSION
    signer: str = Field(min_length=1)
    target: str = Field(min_length=1)
    nonce: str = Field(pattern=r"^[0-9a-f]{32}$")
    session: SessionClaim | None = None
    request: PeerOperation | None = None
    launch: LaunchContext | None = None


@dataclass(frozen=True)
class TrustedForge:
    """A Forge the Guild lets sign, and for whom."""

    forge_id: str
    name: str
    public_key: str
    tenants: tuple[str, ...]
    #: Set for a personal Forge (``user`` visibility): it signs for its owner only.
    owner_id: str | None = None

    def may_speak_for(self, claim: SessionClaim) -> bool:
        if claim.tenant_id not in self.tenants:
            return False
        return self.owner_id is None or claim.owner_id == self.owner_id


@dataclass(frozen=True)
class VerifiedForgeRequest:
    """A request whose signer, signature, age, target and nonce have been checked."""

    envelope: ForgeRequest
    signer: TrustedForge


@dataclass(frozen=True)
class GuildForge:
    """One Forge of the Guild, as a session's owner may see it."""

    forge_id: str
    name: str
    slug: str
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class VouchedSession:
    """A session on another Forge, on whose behalf this Forge is serving one request."""

    claim: SessionClaim
    forge_id: str
    forge_name: str
    launch: LaunchContext | None = None


def peer_tenants(config: dict) -> tuple[str, ...]:
    """The tenants a registry entry may sign for; empty when it may not sign.

    A value that is not a list of tenant ids raises: a typo must not read as "nobody".
    """
    raw = config.get(PEER_TENANTS_KEY)
    if raw is None:
        return ()
    if not isinstance(raw, list) or any(not isinstance(item, str) or not item for item in raw):
        raise ValueError(f"config.{PEER_TENANTS_KEY} must be a list of tenant ids, got {raw!r}")
    return tuple(raw)
