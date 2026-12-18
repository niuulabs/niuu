"""Filesystem store for durable presented files (F2).

Layout: ``{root}/{session_id}/{file_id}/content`` plus ``meta.json`` beside it. The
content is written to a temporary file and renamed into place, so a reader never sees
a partial file. Directories are private to the Forge user.

The store serves **one Forge process**: its :meth:`exclusive` section is an in-process
lock, so a second process writing the same directory could overrun the quota. A mini
Forge is one process; a cluster Forge (several replicas, or two pods during a rolling
update) uses ``postgres_presented_files.PostgresPresentedFileStore``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

from niuu.domain.presented_files import PRESENTED_FILE_DEFAULT_READ_CHUNK_BYTES
from volundr.domain.presented_files import (
    PresentedFile,
    PresentedFileConflictError,
    PresentedFileStore,
    PresentedFileStoreUnavailableError,
    SpooledCopy,
    is_presented_file_id,
)

_DIR_MODE = 0o700
_CONTENT = "content"
_META = "meta.json"
#: Uploads wait here, on the store's own volume, until quota admission moves them into place
#: (one rename, so a reader never sees a partial copy).
_SPOOL = ".spool"


class LocalPresentedFileStore(PresentedFileStore):
    """Store presented files under a local directory."""

    def __init__(
        self,
        root: str = "~/.niuu/presented-files",
        pool: object = None,
        read_chunk_bytes: int = PRESENTED_FILE_DEFAULT_READ_CHUNK_BYTES,
    ) -> None:
        # ``pool``: the composition root hands every store Forge's database pool; a
        # local directory needs none. ``read_chunk_bytes``: presented_files.read_chunk_bytes.
        if read_chunk_bytes <= 0:
            raise ValueError("presented_files.read_chunk_bytes must be positive")
        self._root = Path(root).expanduser()
        self._lock = asyncio.Lock()
        self._read_chunk_bytes = read_chunk_bytes

    @asynccontextmanager
    async def exclusive(self) -> AsyncIterator[None]:
        async with self._lock:
            yield

    async def ensure_capacity(self, max_total_bytes: int) -> None:
        await asyncio.to_thread(self._ensure_capacity, max_total_bytes, None)

    def _ensure_capacity(self, max_total_bytes: int, used: int | None) -> None:
        """The root must be a writable directory whose free space, plus what copies
        already use (``used``; ``None`` sums the directory), holds ``max_total_bytes``."""
        try:
            self._root.mkdir(mode=_DIR_MODE, parents=True, exist_ok=True)
            fd, probe = tempfile.mkstemp(dir=self._root, prefix=".probe-")
            os.close(fd)
            os.unlink(probe)
            free = shutil.disk_usage(self._root).free
        except OSError as exc:
            raise PresentedFileStoreUnavailableError(
                f"presented_files.store.root {str(self._root)!r} is not a writable "
                f"directory ({exc}); point it at a persistent volume Forge can write"
            ) from exc
        if used is None:
            used = self._total_bytes()
        if free + used < max_total_bytes:
            raise PresentedFileStoreUnavailableError(
                f"presented_files.max_total_bytes={max_total_bytes} does not fit "
                f"presented_files.store.root {str(self._root)!r}: {free} bytes free plus "
                f"{used} already stored. Lower max_total_bytes or give the store a "
                "larger volume."
            )

    def _dir(self, session_id: UUID, file_id: str) -> Path:
        if not is_presented_file_id(file_id):
            raise ValueError("invalid presented file id")
        root = os.path.realpath(self._root)
        path = os.path.realpath(os.path.join(root, str(UUID(str(session_id))), file_id))
        if not path.startswith(root + os.sep):
            raise ValueError("presented file path escapes the store root")
        return Path(path)

    async def spool(self, chunks: AsyncIterator[bytes]) -> SpooledCopy:
        handle, path = await asyncio.to_thread(self._new_spool_file)
        digest = hashlib.sha256()
        size = 0
        try:
            async for chunk in chunks:
                digest.update(chunk)
                size += len(chunk)
                await asyncio.to_thread(handle.write, chunk)
            await asyncio.to_thread(self._finish_spool_file, handle)
        except BaseException:
            handle.close()
            path.unlink(missing_ok=True)
            raise
        return SpooledCopy(path=path, size=size, sha256=digest.hexdigest())

    def _new_spool_file(self) -> tuple[BinaryIO, Path]:
        spool = self._root / _SPOOL
        spool.mkdir(mode=_DIR_MODE, parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=spool, prefix=".tmp-")
        return os.fdopen(fd, "wb"), Path(tmp)

    @staticmethod
    def _finish_spool_file(handle: BinaryIO) -> None:
        with handle:
            handle.flush()
            os.fsync(handle.fileno())

    async def discard(self, spooled: SpooledCopy) -> None:
        await asyncio.to_thread(spooled.path.unlink, missing_ok=True)

    async def put_spooled(
        self, session_id: UUID, file_id: str, *, name: str, mime: str, spooled: SpooledCopy
    ) -> PresentedFile:
        return await asyncio.to_thread(self._put, session_id, file_id, name, mime, spooled)

    async def get(
        self, session_id: UUID, file_id: str
    ) -> tuple[PresentedFile, AsyncIterator[bytes]] | None:
        record = await asyncio.to_thread(self._get, session_id, file_id)
        if record is None:
            return None
        return record, self._stream(session_id, file_id)

    async def _stream(self, session_id: UUID, file_id: str) -> AsyncIterator[bytes]:
        """The copy's bytes, opened on first read, inside the root, never via a link."""
        handle = await asyncio.to_thread(self._open_content, session_id, file_id)
        try:
            while chunk := await asyncio.to_thread(handle.read, self._read_chunk_bytes):
                yield chunk
        finally:
            await asyncio.to_thread(handle.close)

    def _open_content(self, session_id: UUID, file_id: str) -> BinaryIO:
        # The directory is resolved and kept inside the root (``_dir``); the content
        # itself is opened with O_NOFOLLOW, so a link there is refused, never followed.
        path = os.path.join(self._dir(session_id, file_id), _CONTENT)
        return os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb")

    async def delete_session(self, session_id: UUID) -> int:
        return await asyncio.to_thread(self._delete_session, session_id)

    async def total_bytes(self) -> int:
        return await asyncio.to_thread(self._total_bytes)

    def _total_bytes(self) -> int:
        """Sum of stored content files (``{root}/{session}/{file}/content``)."""
        if not self._root.is_dir():
            return 0
        total = 0
        for content in self._root.glob(f"*/*/{_CONTENT}"):
            if content.is_symlink() or not is_presented_file_id(content.parent.name):
                continue
            try:
                total += content.stat().st_size
            except OSError:
                continue  # removed by a concurrent session delete
        return total

    def _delete_session(self, session_id: UUID) -> int:
        target = self._root / str(UUID(str(session_id)))
        if target.is_symlink():
            target.unlink()
            return 0
        if not target.is_dir():
            return 0
        removed = sum(1 for entry in target.iterdir() if is_presented_file_id(entry.name))
        try:
            shutil.rmtree(target)
        except OSError:
            # A write landing mid-delete (ENOTEMPTY); its PUT re-checks the session
            # and deletes again, so one more pass is enough here.
            shutil.rmtree(target, ignore_errors=True)
        return removed

    def _put(
        self, session_id: UUID, file_id: str, name: str, mime: str, spooled: SpooledCopy
    ) -> PresentedFile:
        existing = self._get(session_id, file_id)
        if existing is not None:
            if existing.sha256 != spooled.sha256:
                raise PresentedFileConflictError(f"{file_id} is already stored with other bytes")
            return existing
        target = self._dir(session_id, file_id)
        target.mkdir(mode=_DIR_MODE, parents=True, exist_ok=True)
        record = PresentedFile(
            session_id=session_id,
            file_id=file_id,
            name=name,
            mime=mime,
            size=spooled.size,
            sha256=spooled.sha256,
            stored_at=datetime.now(UTC),
        )
        self._place_content(target, spooled)
        meta = {
            "name": name,
            "mime": mime,
            "size": record.size,
            "sha256": spooled.sha256,
            "stored_at": record.stored_at.isoformat(),
        }
        self._write_atomic(target / _META, json.dumps(meta).encode())
        return record

    def _get(self, session_id: UUID, file_id: str) -> PresentedFile | None:
        try:
            target = self._dir(session_id, file_id)
        except ValueError:
            return None
        content, meta_path = target / _CONTENT, target / _META
        if content.is_symlink() or meta_path.is_symlink():
            return None
        if not content.is_file() or not meta_path.is_file():
            return None
        try:
            meta = json.loads(meta_path.read_text())
            record = PresentedFile(
                session_id=session_id,
                file_id=file_id,
                name=str(meta["name"]),
                mime=str(meta["mime"]),
                size=int(meta["size"]),
                sha256=str(meta["sha256"]),
                stored_at=datetime.fromisoformat(meta["stored_at"]),
            )
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return record

    @staticmethod
    def _place_content(target: Path, spooled: SpooledCopy) -> None:
        """Move the spooled copy to ``target/content``: one rename on the store's volume."""
        os.replace(spooled.path, target / _CONTENT)

    @staticmethod
    def _write_atomic(path: Path, data: bytes) -> None:
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
