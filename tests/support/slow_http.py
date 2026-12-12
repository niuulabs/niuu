"""A real HTTP/1.1 server that sends a body slowly, and an ASGI driver that watches
every body chunk a proxy relays (LEX-3349).

httpx enforces its connect/read timeouts in the real transport only, so the
streaming tests dial a real socket rather than a mocked transport.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any


@dataclass
class SlowBody:
    """What the server answers: *status*, *headers* and *chunks* sent *gap* seconds apart.

    ``stall_before_headers`` waits before the status line; ``stall_after`` (a chunk
    index) stops sending after that many chunks and holds the connection open.
    """

    chunks: list[bytes]
    gap: float = 0.0
    status: int = 200
    headers: dict[str, str] = field(default_factory=lambda: {"content-type": "application/pdf"})
    stall_before_headers: float = 0.0
    stall_after: int | None = None
    send_length: bool = True


@dataclass
class SlowServer:
    port: int
    requests: list[str] = field(default_factory=list)
    finished_sending: asyncio.Event = field(default_factory=asyncio.Event)
    peer_closed: asyncio.Event = field(default_factory=asyncio.Event)
    chunks_sent: int = 0


@contextlib.asynccontextmanager
async def slow_server(body: SlowBody) -> AsyncIterator[SlowServer]:
    state: SlowServer | None = None

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        assert state is not None
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            state.requests.append(head.decode("latin-1"))
            if body.stall_before_headers:
                await asyncio.sleep(body.stall_before_headers)
            total = sum(len(c) for c in body.chunks)
            lines = [f"HTTP/1.1 {body.status} X"]
            lines += [f"{k}: {v}" for k, v in body.headers.items()]
            if body.send_length:
                lines.append(f"content-length: {total}")
            else:
                lines.append("connection: close")
            writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
            await writer.drain()
            for index, chunk in enumerate(body.chunks):
                if body.stall_after is not None and index == body.stall_after:
                    await reader.read()  # hold until the proxy hangs up
                    state.peer_closed.set()
                    return
                writer.write(chunk)
                await writer.drain()
                state.chunks_sent += 1
                if body.gap:
                    await asyncio.sleep(body.gap)
            state.finished_sending.set()
            # Wait for the client to hang up (keep-alive) so a close is observable.
            await reader.read()
            state.peer_closed.set()
        except (ConnectionError, asyncio.IncompleteReadError):
            state.peer_closed.set()
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    state = SlowServer(port=server.sockets[0].getsockname()[1])
    try:
        yield state
    finally:
        server.close()
        await server.wait_closed()


def synthetic_chunks(total: int, size: int) -> list[bytes]:
    """*total* bytes of synthetic, position-dependent content in *size*-byte chunks."""
    data = bytes((i * 7 + i // 251) % 256 for i in range(total))
    return [data[i : i + size] for i in range(0, total, size)]


@dataclass
class Relayed:
    status: int | None = None
    headers: dict[str, str] = field(default_factory=dict)
    chunks: list[bytes] = field(default_factory=list)
    chunk_times: list[float] = field(default_factory=list)
    completed: bool = False
    error: BaseException | None = None

    @property
    def body(self) -> bytes:
        return b"".join(self.chunks)


async def drive_asgi(
    app: Any,
    path: str,
    *,
    query: bytes = b"",
    headers: dict[str, str] | None = None,
    disconnect_after_chunks: int | None = None,
    spec_version: str = "2.3",
    on_chunk: Any = None,
) -> Relayed:
    """GET *path* on *app* the way a server would, recording each relayed chunk.

    With *disconnect_after_chunks*, the client goes away after that many body chunks:
    ``receive`` answers ``http.disconnect`` and (spec 2.4) ``send`` raises OSError."""
    out = Relayed()
    gone = asyncio.Event()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": spec_version},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 50000),
        "root_path": "",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query,
        "headers": [(b"host", b"testserver")]
        + [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
    }
    sent_request = False

    async def receive() -> dict[str, Any]:
        nonlocal sent_request
        if not sent_request:
            sent_request = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if gone.is_set():
            raise OSError("client went away")
        if message["type"] == "http.response.start":
            out.status = message["status"]
            out.headers = {k.decode().lower(): v.decode() for k, v in message["headers"]}
            return
        if message["type"] != "http.response.body":
            return
        if message.get("body"):
            out.chunks.append(message["body"])
            out.chunk_times.append(time.monotonic())
            if on_chunk is not None:
                on_chunk(len(out.chunks))
            if disconnect_after_chunks is not None and len(out.chunks) >= disconnect_after_chunks:
                gone.set()
        if not message.get("more_body", False):
            out.completed = True

    try:
        await app(scope, receive, send)
    except Exception as exc:  # recorded for the test to assert on
        out.error = exc
    return out
