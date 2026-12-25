"""The thumbnail render program (LEX-3062, rich notifications S6; design §4 and §12).

Run as ``python -P -s -m volundr.thumbnail_render`` by
:class:`volundr.adapters.outbound.subprocess_thumbnails.SubprocessThumbnailRenderer`,
one process per render, in its own process group under a hard deadline: the parent
kills the whole group (this program, Chromium, pdftoppm) when the deadline passes.
Once its imports are loaded it writes :data:`READY_LINE` (the start-up deadline ends
there and the render deadline starts), then reads one JSON request on stdin and
writes one JSON answer on stdout; the thumbnail bytes go to ``<work_dir>/thumb``. It
imports only the standard library, Pillow, pillow-heif and markdown-it so it starts
fast; it is deliberately not part of the adapter package (whose imports are heavy).

Image and PDF renders run under ``RLIMIT_AS`` (``memory_limit_bytes``) and
``RLIMIT_FSIZE`` (the largest page image ``max_edge`` allows), Pillow opens only the
image formats attachments may be, and an image over ``max_image_pixels`` is refused
as a decompression bomb. Chromium is not limited this way (it reserves far more
address space than it uses); its own sandbox, the throwaway profile and the refused
network confine it.

Kinds:

* image: decoded with Pillow (EXIF orientation applied, the first frame of an
  animation), scaled down to ``max_edge`` on its long side;
* pdf: page 1 rasterised by ``pdftoppm`` at ``max_edge`` on its long side;
* html: a screenshot of the top ``viewport_width`` x ``viewport_height`` of the page
  in headless Chromium, with JavaScript off and every request but the document
  itself refused (see :func:`screenshot_html`);
* markdown: rendered to HTML (CommonMark, tables, strikethrough; raw HTML escaped)
  with the Lexi preview style, then the html path.

The result is re-encoded until it fits ``max_bytes`` (PNG when it has transparency
and fits, else JPEG from ``jpeg_quality`` down to ``min_jpeg_quality``). When it
cannot fit, the answer is ``outcome: none`` with the reason (a cap hit the parent
logs at error and counts).
"""

from __future__ import annotations

import base64
import fcntl
import io
import json
import os
import resource
import signal
import subprocess
import sys
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pillow_heif
from PIL import Image, ImageOps

from volundr.thumbnail_markdown import markdown_document

pillow_heif.register_heif_opener()

#: The URL the document is served at inside Chromium. ``.invalid`` never resolves,
#: and the request is answered from the attachment's bytes before any lookup.
DOCUMENT_URL = "https://attachment.invalid/document"

# Request and answer protocol with the parent.
OUTCOME_FAILED = "failed"
OUTCOME_NONE = "none"

#: What the program writes once it has loaded, before it reads the request.
READY_LINE = "ready\n"

#: The image formats an ``image`` attachment may be (niuu.domain.attachment_sniff).
IMAGE_FORMATS = ("PNG", "JPEG", "GIF", "WEBP", "HEIF")

#: Requests the page made that were refused, reported to the parent as ``blocked``
#: (the first ``max_reported_blocked_urls``) and ``blocked_count`` (all of them).
_BLOCKED: list[str] = []


class RenderError(Exception):
    """No thumbnail came out; ``outcome`` is the state the attachment settles in."""

    def __init__(self, message: str, *, outcome: str = OUTCOME_FAILED, code: str = "render_failed"):
        super().__init__(message)
        self.outcome = outcome
        self.code = code


@dataclass(frozen=True)
class RenderRequest:
    kind: str
    input: Path
    work_dir: Path
    max_edge: int
    max_bytes: int
    jpeg_quality: int
    min_jpeg_quality: int
    jpeg_quality_step: int
    viewport_width: int
    viewport_height: int
    memory_limit_bytes: int
    max_image_pixels: int
    max_reported_blocked_urls: int
    max_reported_url_chars: int
    chromium: str
    chromium_sandbox: bool
    pdftoppm: str

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> RenderRequest:
        return cls(
            kind=str(data["kind"]),
            input=Path(data["input"]),
            work_dir=Path(data["work_dir"]),
            max_edge=int(data["max_edge"]),
            max_bytes=int(data["max_bytes"]),
            jpeg_quality=int(data["jpeg_quality"]),
            min_jpeg_quality=int(data["min_jpeg_quality"]),
            jpeg_quality_step=int(data["jpeg_quality_step"]),
            viewport_width=int(data["viewport_width"]),
            viewport_height=int(data["viewport_height"]),
            memory_limit_bytes=int(data["memory_limit_bytes"]),
            max_image_pixels=int(data["max_image_pixels"]),
            max_reported_blocked_urls=int(data["max_reported_blocked_urls"]),
            max_reported_url_chars=int(data["max_reported_url_chars"]),
            chromium=str(data.get("chromium") or ""),
            chromium_sandbox=bool(data["chromium_sandbox"]),
            pdftoppm=str(data.get("pdftoppm") or ""),
        )


@dataclass(frozen=True)
class Encoded:
    mime: str
    width: int
    height: int
    content: bytes


# -- encoding -----------------------------------------------------------------------


def _has_alpha(image: Image.Image) -> bool:
    return image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info)


def fit(image: Image.Image, request: RenderRequest) -> Encoded:
    """Scale ``image`` down to ``max_edge`` and encode it within ``max_bytes``."""
    image = ImageOps.exif_transpose(image)
    if max(image.size) > request.max_edge:
        image = image.copy()
        image.thumbnail((request.max_edge, request.max_edge), Image.Resampling.LANCZOS)
    width, height = image.size
    if _has_alpha(image):
        rgba = image.convert("RGBA")
        buffer = io.BytesIO()
        rgba.save(buffer, format="PNG", optimize=True)
        if buffer.tell() <= request.max_bytes:
            return Encoded("image/png", width, height, buffer.getvalue())
        # Too big as PNG: flatten onto white and try JPEG.
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        image = background
    rgb = image.convert("RGB")
    tried = jpeg_qualities(request)
    size = 0
    for quality in tried:
        buffer = io.BytesIO()
        rgb.save(buffer, format="JPEG", quality=quality, optimize=True, progressive=True)
        size = buffer.tell()
        if size <= request.max_bytes:
            return Encoded("image/jpeg", width, height, buffer.getvalue())
    raise RenderError(
        f"the thumbnail is {size} bytes at JPEG quality {tried[-1]} (tried "
        f"{', '.join(map(str, tried))}), over notifications.attachments.thumbnails."
        f"max_bytes={request.max_bytes}; raise max_bytes or lower min_jpeg_quality",
        outcome=OUTCOME_NONE,
        code="too_large",
    )


def jpeg_qualities(request: RenderRequest) -> list[int]:
    """The JPEG qualities tried, best first: down from ``jpeg_quality`` by the step,
    always ending at ``min_jpeg_quality`` even when the step does not land on it."""
    qualities = list(
        range(request.jpeg_quality, request.min_jpeg_quality - 1, -request.jpeg_quality_step)
    )
    if qualities[-1] != request.min_jpeg_quality:
        qualities.append(request.min_jpeg_quality)
    return qualities


# -- kinds --------------------------------------------------------------------------


def render_image(request: RenderRequest) -> Encoded:
    default_pixels = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = request.max_image_pixels
    try:
        return _decode_and_fit(request)
    finally:
        Image.MAX_IMAGE_PIXELS = default_pixels


def _decode_and_fit(request: RenderRequest) -> Encoded:
    try:
        with warnings.catch_warnings():
            # Over MAX_IMAGE_PIXELS Pillow only warns (it raises at twice that).
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(request.input, formats=IMAGE_FORMATS) as image:
                image.seek(0)
                image.load()
                return fit(image, request)
    except RenderError:
        raise
    except (Image.DecompressionBombWarning, Image.DecompressionBombError) as exc:
        raise RenderError(
            f"the image is too large to decode ({exc}); the limit is "
            f"notifications.attachments.thumbnails.max_image_pixels={request.max_image_pixels}",
            code="too_many_pixels",
        ) from exc
    except (OSError, ValueError, MemoryError) as exc:
        raise RenderError(f"the image could not be decoded: {exc}") from exc


def render_pdf(request: RenderRequest) -> Encoded:
    if not request.pdftoppm:
        raise RenderError(
            "no pdftoppm for PDF thumbnails (install poppler-utils or set "
            "notifications.attachments.thumbnails.kwargs.pdftoppm_path)",
            code="unavailable",
        )
    prefix = request.work_dir / "page"
    result = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [
            request.pdftoppm,
            "-f",
            "1",
            "-l",
            "1",
            "-singlefile",
            "-png",
            "-scale-to",
            str(request.max_edge),
            str(request.input),
            str(prefix),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        check=False,
    )
    page = prefix.with_suffix(".png")
    if result.returncode != 0 or not page.exists():
        detail = result.stderr.decode("utf-8", "replace").strip().splitlines()
        raise RenderError(
            f"pdftoppm could not render page 1 (exit {result.returncode})"
            + (f": {detail[-1]}" if detail else "")
        )
    with Image.open(page) as image:
        image.load()
        return fit(image, request)


def render_markdown(request: RenderRequest) -> Encoded:
    try:
        text = request.input.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RenderError(f"the Markdown is not UTF-8: {exc}") from exc
    return screenshot_html(request, markdown_document(text).encode("utf-8"))


def render_html(request: RenderRequest) -> Encoded:
    return screenshot_html(request, request.input.read_bytes())


# -- Chromium over the DevTools pipe --------------------------------------------------


class DevToolsPipe:
    """A minimal synchronous Chrome DevTools Protocol client over
    ``--remote-debugging-pipe`` (fd 3: commands in, fd 4: answers out)."""

    def __init__(self, write_fd: int, read_fd: int) -> None:
        self._write = os.fdopen(write_fd, "wb", buffering=0)
        self._read = os.fdopen(read_fd, "rb", buffering=0)
        self._buffer = b""
        self._next_id = 0
        self.events: list[dict[str, Any]] = []

    def close(self) -> None:
        self._write.close()
        self._read.close()

    def send(self, method: str, params: dict[str, Any] | None = None, session: str = "") -> int:
        self._next_id += 1
        message: dict[str, Any] = {"id": self._next_id, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        self._write.write(json.dumps(message).encode() + b"\0")
        return self._next_id

    def receive(self) -> dict[str, Any]:
        while b"\0" not in self._buffer:
            chunk = self._read.read(1 << 16)
            if not chunk:
                raise RenderError("Chromium closed the DevTools pipe")
            self._buffer += chunk
        raw, self._buffer = self._buffer.split(b"\0", 1)
        return json.loads(raw)

    def call(self, method: str, params: dict[str, Any] | None = None, session: str = "") -> Any:
        """Send a command and return its result; events that arrive meanwhile are kept."""
        wanted = self.send(method, params, session)
        while True:
            message = self.receive()
            if message.get("id") == wanted:
                if "error" in message:
                    raise RenderError(f"Chromium refused {method}: {message['error']}")
                return message.get("result", {})
            if "id" in message:
                if "error" in message:
                    raise RenderError(f"Chromium refused a command: {message['error']}")
                continue
            self.events.append(message)

    def next_event(self) -> dict[str, Any]:
        if self.events:
            return self.events.pop(0)
        while True:
            message = self.receive()
            if "id" not in message:
                return message
            if "error" in message:
                raise RenderError(f"Chromium refused a command: {message['error']}")


def chromium_argv(request: RenderRequest, profile: Path) -> list[str]:
    """Chromium's command line: headless, a throwaway profile, no network at all.

    Every request is also intercepted over DevTools (only the document is answered);
    the resolver and proxy rules are a second wall should interception miss one.
    """
    argv = [
        request.chromium,
        "--headless",
        f"--user-data-dir={profile}",
        "--remote-debugging-pipe",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-gpu",
        "--disable-extensions",
        "--disable-sync",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-domain-reliability",
        "--disable-breakpad",
        "--disable-dev-shm-usage",
        "--deny-permission-prompts",
        "--mute-audio",
        "--hide-scrollbars",
        "--blink-settings=scriptEnabled=false",
        "--host-resolver-rules=MAP * ~NOTFOUND",
        "--proxy-server=http://127.0.0.1:9",
        "--proxy-bypass-list=<-loopback>",
        # One renderer for the page and its frames, so interception sees every request.
        "--disable-features=IsolateOrigins,site-per-process",
        f"--window-size={request.viewport_width},{request.viewport_height}",
        "about:blank",
    ]
    if not request.chromium_sandbox:
        argv.insert(2, "--no-sandbox")
    return argv


#: The only variables Chromium is started with (the parent already gives this program
#: nothing else; listed again so Chromium never sees a bus, display or proxy setting,
#: any of which can stall its network service).
CHROMIUM_ENVIRONMENT_KEYS = ("HOME", "PATH", "LANG", "TMPDIR")


def chromium_environment() -> dict[str, str]:
    return {key: os.environ[key] for key in CHROMIUM_ENVIRONMENT_KEYS if key in os.environ}


def _above_stdio(fd: int) -> int:
    """A duplicate of ``fd`` numbered 10 or higher; ``fd`` itself is closed."""
    moved = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 10)
    os.close(fd)
    return moved


def screenshot_html(request: RenderRequest, document: bytes) -> Encoded:
    """Screenshot the top of ``document`` with scripts off and the network refused.

    The page is navigated to :data:`DOCUMENT_URL`, answered from ``document`` over
    DevTools ``Fetch``; every other request (images, styles, fonts, frames, a meta
    refresh, ``file://``) is refused and listed in the answer as ``blocked``. The
    document's origin is not ``file://``, so it cannot reach the local disk either.
    """
    if not request.chromium:
        raise RenderError(
            "no Chromium for HTML and Markdown thumbnails (install Playwright's "
            "chromium-headless-shell or set "
            "notifications.attachments.thumbnails.kwargs.chromium_path)",
            code="unavailable",
        )
    profile = request.work_dir / "chromium-profile"
    profile.mkdir()
    to_child_read, to_child_write = os.pipe()
    from_child_read, from_child_write = os.pipe()
    # Chromium reads commands on fd 3 and answers on fd 4. Its ends are first moved
    # to fds 10 and up, so placing one on 3 or 4 can never overwrite the other.
    child_read = _above_stdio(to_child_read)
    child_write = _above_stdio(from_child_write)
    pid = os.posix_spawn(
        request.chromium,
        chromium_argv(request, profile),
        chromium_environment(),
        file_actions=[
            (os.POSIX_SPAWN_OPEN, 0, os.devnull, os.O_RDONLY, 0),
            (os.POSIX_SPAWN_OPEN, 1, os.devnull, os.O_WRONLY, 0),
            (os.POSIX_SPAWN_OPEN, 2, os.devnull, os.O_WRONLY, 0),
            (os.POSIX_SPAWN_DUP2, child_read, 3),
            (os.POSIX_SPAWN_DUP2, child_write, 4),
        ],
    )
    os.close(child_read)
    os.close(child_write)
    pipe = DevToolsPipe(to_child_write, from_child_read)
    try:
        png = _capture(pipe, request, document, _BLOCKED)
    finally:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
        pipe.close()
    with Image.open(io.BytesIO(png)) as image:
        image.load()
        return fit(image, request)


def _capture(
    pipe: DevToolsPipe, request: RenderRequest, document: bytes, blocked: list[str]
) -> bytes:
    targets = pipe.call("Target.getTargets")
    page = next((t for t in targets.get("targetInfos", []) if t.get("type") == "page"), None)
    if page is None:
        raise RenderError("Chromium opened no page")
    session = pipe.call("Target.attachToTarget", {"targetId": page["targetId"], "flatten": True})[
        "sessionId"
    ]
    # Browser-wide interception: every request of every frame and worker pauses here.
    pipe.call("Fetch.enable", {"patterns": [{"urlPattern": "*"}]})
    pipe.call("Emulation.setScriptExecutionDisabled", {"value": True}, session)
    pipe.call(
        "Emulation.setDeviceMetricsOverride",
        {
            "width": request.viewport_width,
            "height": request.viewport_height,
            "deviceScaleFactor": 1,
            "mobile": False,
        },
        session,
    )
    pipe.call("Page.enable", None, session)
    pipe.send("Page.navigate", {"url": DOCUMENT_URL}, session)
    served = False
    while True:
        event = pipe.next_event()
        method = event.get("method")
        if method == "Fetch.requestPaused":
            params = event["params"]
            url = params["request"]["url"]
            if not served and url == DOCUMENT_URL and params.get("resourceType") == "Document":
                served = True
                pipe.send(
                    "Fetch.fulfillRequest",
                    {
                        "requestId": params["requestId"],
                        "responseCode": 200,
                        "responseHeaders": [
                            {"name": "Content-Type", "value": "text/html; charset=utf-8"},
                            {"name": "Content-Security-Policy", "value": "script-src 'none'"},
                        ],
                        "body": base64.b64encode(document).decode("ascii"),
                    },
                )
                continue
            blocked.append(url)
            pipe.send(
                "Fetch.failRequest",
                {"requestId": params["requestId"], "errorReason": "BlockedByClient"},
            )
            continue
        if method == "Page.loadEventFired" and event.get("sessionId") == session and served:
            break
    shot = pipe.call(
        "Page.captureScreenshot",
        {
            "format": "png",
            "clip": {
                "x": 0,
                "y": 0,
                "width": request.viewport_width,
                "height": request.viewport_height,
                "scale": 1,
            },
        },
        session,
    )
    return base64.b64decode(shot["data"])


RENDERERS = {
    "image": render_image,
    "pdf": render_pdf,
    "html": render_html,
    "markdown": render_markdown,
}


def render(request: RenderRequest) -> Encoded:
    renderer = RENDERERS.get(request.kind)
    if renderer is None:
        raise RenderError(
            f"no thumbnail for {request.kind} attachments", outcome=OUTCOME_NONE, code="unsupported"
        )
    return renderer(request)


def limit_resources(request: RenderRequest) -> None:
    """Bound what an image or PDF render (and the pdftoppm it starts) may use."""
    if request.kind not in ("image", "pdf"):
        return
    resource.setrlimit(resource.RLIMIT_AS, (request.memory_limit_bytes, request.memory_limit_bytes))
    # The largest file a render writes is pdftoppm's page: at most max_edge squared
    # pixels of 8-bit RGB(A), plus the encoded thumbnail.
    largest = 4 * request.max_edge * request.max_edge + request.max_bytes
    resource.setrlimit(resource.RLIMIT_FSIZE, (largest, largest))


def _blocked_report(request: RenderRequest) -> dict[str, Any]:
    """The refused requests, bounded: the first ``max_reported_blocked_urls``, each cut
    to ``max_reported_url_chars`` (marked), and how many there were in all."""
    limit = request.max_reported_url_chars
    return {
        "blocked": [
            url if len(url) <= limit else f"{url[:limit]}…[{len(url) - limit} more chars]"
            for url in _BLOCKED[: request.max_reported_blocked_urls]
        ],
        "blocked_count": len(_BLOCKED),
    }


def main() -> int:
    sys.stdout.write(READY_LINE)
    sys.stdout.flush()
    request = RenderRequest.from_json(json.loads(sys.stdin.read()))
    limit_resources(request)
    try:
        encoded = render(request)
    except RenderError as exc:
        answer: dict[str, Any] = {
            "ok": False,
            "outcome": exc.outcome,
            "code": exc.code,
            "reason": str(exc),
            **_blocked_report(request),
        }
    else:
        (request.work_dir / "thumb").write_bytes(encoded.content)
        answer = {
            "ok": True,
            "mime": encoded.mime,
            "width": encoded.width,
            "height": encoded.height,
            **_blocked_report(request),
        }
    sys.stdout.write(json.dumps(answer))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
