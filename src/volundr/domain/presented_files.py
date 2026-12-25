"""Durable presented files (control-plane F2).

``present-file`` stages a copy of a file next to the session's broker. That copy is
served only while the broker runs, so a link to it dies with the session. Forge keeps
its own durable copy of every presented file, keyed by ``(session_id, file_id)``, and
serves it whether or not the session is still running.

Each copy may have an absolute URL (``Artifact.url``) on an origin where access is
controlled: the host's tailnet name (a ``*.ts.net`` MagicDNS name or a Tailscale
address, ``public_access: tailnet``), or the Forge's own https origin behind the
platform's OIDC (``public_access: authenticated``, a cluster Forge). Without one, the
file keeps its relative route.
"""

from __future__ import annotations

import ipaddress
import re
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from urllib.parse import quote, urlsplit
from uuid import UUID

from niuu.domain.presented_files import PRESENTED_FILE_ID_PATTERN

_PRESENTED_FILE_ID = re.compile(PRESENTED_FILE_ID_PATTERN)
#: Durable presented files are user content: their URLs name only an origin where access
#: is controlled, so a link never resolves to anything open to the public.
_TAILNET_NAME_SUFFIX = ".ts.net"
_TAILNET_NETWORKS = (
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fd7a:115c:a1e0::/48"),
)


class PresentedFilesAccess(StrEnum):
    """What controls access to ``presented_files.public_base_url``."""

    #: The tailnet: a ``*.ts.net`` name or a Tailscale address (a mini Forge such as Thor).
    TAILNET = "tailnet"
    #: The platform's OIDC: an https origin where every request passes Envoy's JWT check
    #: (a cluster Forge). Forge's own identity must authenticate, never allow-all.
    AUTHENTICATED = "authenticated"


class PresentedFileStoreUnavailableError(RuntimeError):
    """The configured store cannot hold what ``presented_files`` asks of it (fatal at start)."""


class PresentedFileConflictError(ValueError):
    """A different file was already stored under this ``(session_id, file_id)``."""


class PresentedFileQuotaError(Exception):
    """Storing this copy would take the host past ``presented_files.max_total_bytes``."""

    def __init__(self, *, size: int, used: int, limit: int) -> None:
        self.size, self.used, self.limit = size, used, limit
        super().__init__(
            f"Forge refused to keep this file: {size} bytes would take presented files to "
            f"{used + size} of {limit} bytes (presented_files.max_total_bytes). Raise "
            "presented_files.max_total_bytes, or delete sessions with presented files."
        )


class PinCopyRequiredError(Exception):
    """Pinning needs a full copy of the bytes (the filesystem has no hard links).

    A copy takes ``size`` more bytes of the host's store, so the caller admits it under
    :class:`PresentedFileQuota` first and pins again with ``allow_copy=True``
    (LEX-3057 r2).
    """

    def __init__(self, *, sha256: str, size: int) -> None:
        self.sha256, self.size = sha256, size
        super().__init__(
            f"pinning {sha256} needs a {size}-byte copy: this filesystem has no hard links"
        )


class PresentedFileQuota:
    """The host's total budget for durable copies (LEX-1514).

    ``admit`` and the store write it guards run inside the store's
    :meth:`PresentedFileStore.exclusive` section, so two uploads cannot both fit into
    the last free bytes, whichever Forge replica takes them. A refusal raises and is
    counted; nothing is ever evicted to make room: copies go only with their session's
    delete.
    """

    def __init__(self, max_total_bytes: int) -> None:
        if max_total_bytes <= 0:
            raise ValueError("presented_files.max_total_bytes must be positive")
        self.max_total_bytes = max_total_bytes
        self.refusals = 0

        self._refusal_listeners: list[Callable[[PresentedFileQuotaError], None]] = []

    def on_refusal(self, listener: Callable[[PresentedFileQuotaError], None]) -> None:
        """Call ``listener`` with every refusal (the storage watch, LEX-3065).

        Called synchronously, possibly inside ``store.exclusive()``: a listener
        must only schedule its work, never await or enter the section.
        """
        self._refusal_listeners.append(listener)

    def refuse(self, *, size: int, used: int) -> PresentedFileQuotaError:
        """Count a refusal, tell the listeners, and return the error to raise."""
        self.refusals += 1
        error = PresentedFileQuotaError(size=size, used=used, limit=self.max_total_bytes)
        for listener in self._refusal_listeners:
            listener(error)
        return error

    async def admit(
        self,
        store: PresentedFileStore,
        session_id: UUID,
        file_id: str,
        size: int,
        *,
        report: bool = True,
    ) -> None:
        """Raise :class:`PresentedFileQuotaError` when this new copy does not fit.

        Call inside ``store.exclusive()`` and keep it through the write. Re-storing an
        id that is already stored adds nothing, so it is always admitted. ``report=False``
        (Forge's own background copies, LEX-3065 r2) raises without counting the refusal
        or telling the listeners: those count refused sends and presents only.
        """
        if await store.get(session_id, file_id) is not None:
            return
        used = await store.total_bytes()
        if used + size <= self.max_total_bytes:
            return
        raise self.refusal(size=size, used=used, report=report)

    def refusal(self, *, size: int, used: int, report: bool) -> PresentedFileQuotaError:
        """The error for a copy that does not fit; counted and told only with ``report``."""
        if report:
            return self.refuse(size=size, used=used)
        return PresentedFileQuotaError(size=size, used=used, limit=self.max_total_bytes)

    async def usage(self, store: PresentedFileStore) -> dict[str, int]:
        return {
            "used_bytes": await store.total_bytes(),
            "max_total_bytes": self.max_total_bytes,
            "quota_refusals": self.refusals,
        }


def is_presented_file_id(value: str) -> bool:
    return bool(_PRESENTED_FILE_ID.fullmatch(value or ""))


@dataclass(frozen=True)
class PresentedFile:
    """Metadata of one durable presented file."""

    session_id: UUID
    file_id: str
    name: str
    mime: str
    size: int
    sha256: str
    stored_at: datetime
    #: Who made the copy: empty for a file the session presented, ``notification_url``
    #: for the copy Forge made of a url attachment (LEX-3057).
    origin: str = ""


#: ``PresentedFile.origin`` of the copy Forge keeps of a url attachment.
ORIGIN_NOTIFICATION_URL = "notification_url"
#: ``PresentedFile.origin`` of the copy Forge keeps of a legacy notification image it
#: mapped to an attachment (LEX-3065). Never swept: a notification references it.
ORIGIN_NOTIFICATION_BACKFILL = "notification_backfill"


@dataclass(frozen=True)
class SpooledCopy:
    """An upload received in full and held beside the store, not yet kept.

    Receiving it needs no lock and no knowledge of the quota; its size is what the quota
    admits, and :meth:`PresentedFileStore.put_spooled` then moves it into place. A large
    file therefore never sits in memory, and the write lock is held only for the move.
    """

    path: Path
    size: int
    sha256: str


class PresentedFileStore(ABC):
    """Durable storage for presented files."""

    @abstractmethod
    async def spool(self, chunks: AsyncIterator[bytes]) -> SpooledCopy:
        """Receive an upload chunk by chunk onto the store's own volume.

        Whatever ``chunks`` raises (a refused or dropped upload) leaves nothing behind."""

    @abstractmethod
    async def put_spooled(
        self,
        session_id: UUID,
        file_id: str,
        *,
        name: str,
        mime: str,
        spooled: SpooledCopy,
        origin: str = "",
    ) -> PresentedFile:
        """Keep a spooled copy once, moving it into place. Identical bytes already stored
        return the stored record; different bytes under the same id raise
        :class:`PresentedFileConflictError`. ``origin`` is recorded with a new copy. Call
        inside :meth:`exclusive`. The caller
        always follows with :meth:`discard`, which removes a copy that was not moved."""

    @abstractmethod
    async def discard(self, spooled: SpooledCopy) -> None:
        """Remove a spooled copy that was not kept (a no-op once it has been moved)."""

    async def put(
        self,
        session_id: UUID,
        file_id: str,
        *,
        name: str,
        mime: str,
        data: bytes,
        origin: str = "",
    ) -> PresentedFile:
        """Store bytes already in memory (a small file, or a test) through the same path
        as an upload: spool, then :meth:`put_spooled`."""

        async def once() -> AsyncIterator[bytes]:
            yield data

        spooled = await self.spool(once())
        try:
            return await self.put_spooled(
                session_id, file_id, name=name, mime=mime, spooled=spooled, origin=origin
            )
        finally:
            await self.discard(spooled)

    @abstractmethod
    async def delete(
        self, session_id: UUID, file_id: str, *, unused_since: datetime | None = None
    ) -> bool:
        """Remove one stored file; ``False`` when it was not stored.

        With ``unused_since``, the file is removed only when it was last stored or
        pinned before that time, checked at the moment of removal: a file a pin just
        renewed is kept (LEX-3057 r2).
        """

    @abstractmethod
    async def get(
        self, session_id: UUID, file_id: str
    ) -> tuple[PresentedFile, AsyncIterator[bytes]] | None:
        """The stored record and its bytes as a stream, or ``None`` when absent.

        The store opens the bytes itself, inside its own root, when the stream is first
        read; callers never see where they live, so a store need not be a filesystem."""

    @abstractmethod
    async def delete_session(self, session_id: UUID) -> int:
        """Remove every file stored for a session; return how many were removed."""

    @abstractmethod
    async def total_bytes(self) -> int:
        """Bytes of every copy currently stored (the quota's usage), pinned copies
        included and identical stored bytes counted once."""

    @abstractmethod
    async def pin(
        self, session_id: UUID, file_id: str, *, allow_copy: bool = False
    ) -> PresentedFile:
        """Keep this file's bytes past its session (LEX-3057): a notification holds it.

        The bytes are kept once per ``sha256``, forever (D2) while a notification
        references them, and survive :meth:`delete_session`. Raises ``LookupError``
        when the file is not stored. Pinning renews the time of the pin (see
        :meth:`pinned_before`) and of the session's copy (see
        :meth:`files_with_origin`).

        A pin is a second name for the same bytes. Where the filesystem cannot give
        one, the pin must be a full copy, which takes room in the store: that raises
        :class:`PinCopyRequiredError` unless ``allow_copy`` says the caller admitted
        the copy under the quota.
        """

    @abstractmethod
    async def get_pinned(self, sha256: str) -> Path | None:
        """The path of the pinned bytes with this digest, or ``None`` when absent."""

    @abstractmethod
    async def unpin(self, sha256: str, *, unused_since: datetime | None = None) -> bool:
        """Drop the pin with this digest (the session copies stay); ``False`` when none.

        Only for pins no notification references: a staged attachment whose send
        failed or never came. With ``unused_since``, the pin is dropped only when it
        was last pinned before that time, checked atomically with the removal, so a
        pin renewed meanwhile is kept (LEX-3057 r2).
        """

    @abstractmethod
    async def pinned_before(self, cutoff: datetime) -> list[str]:
        """Digests of the pins last pinned before ``cutoff``."""

    @abstractmethod
    async def files_with_origin(self, origin: str, unused_since: datetime) -> list[PresentedFile]:
        """Every stored file with this ``origin`` last stored or pinned before
        ``unused_since``."""

    @abstractmethod
    def exclusive(self) -> AbstractAsyncContextManager[None]:
        """The section quota admission and :meth:`put` run in, exclusive across every
        Forge process that writes this store."""

    @abstractmethod
    async def ensure_capacity(self, max_total_bytes: int) -> None:
        """Raise :class:`PresentedFileStoreUnavailableError` unless the store is writable
        and can hold ``max_total_bytes`` of copies (checked once, at start)."""


def is_tailnet_host(host: str) -> bool:
    """A ``*.ts.net`` MagicDNS name, or an address in Tailscale's ranges."""
    host = host.lower().rstrip(".")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host.endswith(_TAILNET_NAME_SUFFIX) and len(host) > len(_TAILNET_NAME_SUFFIX)
    return any(address in network for network in _TAILNET_NETWORKS)


def validate_public_base_url(
    value: str, access: PresentedFilesAccess = PresentedFilesAccess.TAILNET
) -> str:
    """Normalize the configured base URL; empty means "no absolute URL".

    ``tailnet`` accepts only a Tailscale host. ``authenticated`` accepts only https: the
    origin is reachable from anywhere, so its bytes and bearer must never travel in
    clear. Whether that origin really authenticates is the operator's declaration,
    checked against Forge's identity adapter at start (``Settings``).
    """
    value = (value or "").strip().rstrip("/")
    if not value:
        return ""
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("presented_files.public_base_url must be an http(s) URL with a host")
    if parts.query or parts.fragment:
        raise ValueError("presented_files.public_base_url must not carry a query or fragment")
    if access is PresentedFilesAccess.AUTHENTICATED:
        if parts.scheme != "https":
            raise ValueError(
                "presented_files.public_access: authenticated needs an https "
                f"presented_files.public_base_url; got {parts.scheme!r}"
            )
        return value
    if not is_tailnet_host(parts.hostname):
        raise ValueError(
            "presented_files.public_base_url must name this host on the tailnet (a *.ts.net "
            "MagicDNS name or a 100.64.0.0/10 / fd7a:115c:a1e0::/48 address); got "
            f"{parts.hostname!r}. For a Forge behind the platform's OIDC (a cluster), set "
            "presented_files.public_access: authenticated and its own https origin."
        )
    return value


def presented_file_path(session_id: UUID, file_id: str, *, prefix: str = "/api/v1/forge") -> str:
    """The Forge route that serves a presented file (relative)."""
    return f"{prefix}/sessions/{session_id}/files/presented/{quote(file_id, safe='')}"


def durable_file_url(
    public_base_url: str, session_id: UUID, file_id: str, *, prefix: str = "/api/v1/forge"
) -> str | None:
    """The absolute URL of a presented file, or ``None`` when no base URL is configured
    (callers then keep the relative route). ``public_base_url`` is the validated
    ``presented_files.public_base_url``."""
    base = (public_base_url or "").strip().rstrip("/")
    if not base:
        return None
    return base + presented_file_path(session_id, file_id, prefix=prefix)


def recorded_durable_url(
    recorded: str | None, public_base_url: str, session_id: UUID, file_id: str
) -> str | None:
    """The absolute URL a ``present_file`` turn recorded, only when it is exactly this
    Forge's own URL for that very file.

    The turn is written by the session, so its ``url`` is never trusted as a link: one
    that names any other host, session or file, or an origin this Forge is no longer
    configured with, is dropped and the relative route is kept.
    """
    expected = durable_file_url(public_base_url, session_id, file_id)
    if expected is None or not recorded:
        return None
    return expected if recorded.strip() == expected else None
