"""What a notification attachment is, decided from its bytes (LEX-3057).

The file name never decides the family: a ``report.pdf`` whose bytes are HTML is
HTML, and is served as ``text/html`` under ``Content-Security-Policy: sandbox``.
The name only refines text that is already text: ``.md``/``.markdown`` text is
Markdown, any other text is plain text.

Families (design §2): ``image`` (png/jpeg/gif/webp/heic), ``pdf``, ``markdown``,
``html``, ``text``, ``media`` (mp4/m4a/mov/mp3), ``office`` (docx/xlsx/pptx and
Apple Keynote/Pages/Numbers, opened with Quick Look) and ``other``.
"""

from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass

from niuu.domain.notifications import AttachmentKind

#: How much of the head of a file the text and HTML checks read.
SNIFF_HEAD_BYTES = 8192

_MARKDOWN_SUFFIXES = (".md", ".markdown", ".mdown", ".mkd")
_HTML_PREFIXES = (
    b"<!doctype html",
    b"<html",
    b"<head",
    b"<body",
    b"<script",
    b"<iframe",
    b"<style",
    b"<title",
    b"<table",
    b"<div",
    b"<p>",
    b"<a ",
    b"<br",
    b"<h1",
    b"<!--",
    b"<svg",
)
_OFFICE_MIMES = {
    "word/": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xl/": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "ppt/": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}
_IWORK_MIMES = {
    ".key": "application/vnd.apple.keynote",
    ".pages": "application/vnd.apple.pages",
    ".numbers": "application/vnd.apple.numbers",
}
_HEIF_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1", b"heim", b"heis"}
_AUDIO_BRANDS = {b"M4A ", b"M4B ", b"M4P "}
_QUICKTIME_BRANDS = {b"qt  "}


@dataclass(frozen=True)
class SniffedType:
    kind: AttachmentKind
    mime: str


def sniff_attachment(data: bytes, name: str = "") -> SniffedType:
    """The family and media type of ``data``; ``name`` only refines text to Markdown."""
    head = data[:SNIFF_HEAD_BYTES]
    binary = _sniff_binary(data, head, name.lower())
    if binary is not None:
        return binary
    if not _is_text(head):
        return SniffedType(AttachmentKind.OTHER, "application/octet-stream")
    if _looks_like_html(head):
        return SniffedType(AttachmentKind.HTML, "text/html")
    if name.lower().endswith(_MARKDOWN_SUFFIXES):
        return SniffedType(AttachmentKind.MARKDOWN, "text/markdown")
    return SniffedType(AttachmentKind.TEXT, "text/plain")


def _sniff_binary(data: bytes, head: bytes, name: str) -> SniffedType | None:
    if head.startswith(b"%PDF-"):
        return SniffedType(AttachmentKind.PDF, "application/pdf")
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return SniffedType(AttachmentKind.IMAGE, "image/png")
    if head.startswith(b"\xff\xd8\xff"):
        return SniffedType(AttachmentKind.IMAGE, "image/jpeg")
    if head.startswith((b"GIF87a", b"GIF89a")):
        return SniffedType(AttachmentKind.IMAGE, "image/gif")
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return SniffedType(AttachmentKind.IMAGE, "image/webp")
    if head[4:8] == b"ftyp":
        return _sniff_iso_media(head[8:12])
    if head.startswith(b"ID3") or head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return SniffedType(AttachmentKind.MEDIA, "audio/mpeg")
    if head.startswith(b"PK\x03\x04"):
        return _sniff_zip(data, name)
    return None


def _sniff_iso_media(brand: bytes) -> SniffedType:
    if brand in _HEIF_BRANDS:
        return SniffedType(AttachmentKind.IMAGE, "image/heic")
    if brand in _AUDIO_BRANDS:
        return SniffedType(AttachmentKind.MEDIA, "audio/mp4")
    if brand in _QUICKTIME_BRANDS:
        return SniffedType(AttachmentKind.MEDIA, "video/quicktime")
    return SniffedType(AttachmentKind.MEDIA, "video/mp4")


def _sniff_zip(data: bytes, name: str) -> SniffedType:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = archive.namelist()
    except (zipfile.BadZipFile, ValueError, OSError):
        return SniffedType(AttachmentKind.OTHER, "application/zip")
    for prefix, mime in _OFFICE_MIMES.items():
        if any(entry.startswith(prefix) for entry in names):
            return SniffedType(AttachmentKind.OFFICE, mime)
    # Keynote/Pages/Numbers files carry an Index/ tree; their name says which one.
    if any(entry.startswith("Index/") or entry == "Index.zip" for entry in names):
        for suffix, mime in _IWORK_MIMES.items():
            if name.endswith(suffix):
                return SniffedType(AttachmentKind.OFFICE, mime)
    return SniffedType(AttachmentKind.OTHER, "application/zip")


def _is_text(head: bytes) -> bool:
    if b"\x00" in head:
        return False
    try:
        head.decode("utf-8")
    except UnicodeDecodeError as exc:
        # A multi-byte character cut by the head boundary is still text.
        if exc.start < len(head) - 3:
            return False
    return True


def _looks_like_html(head: bytes) -> bool:
    text = head.lstrip(b"\xef\xbb\xbf").lstrip().lower()
    return text.startswith(_HTML_PREFIXES)
