"""The notify attachments contract (LEX-3057): fields, limits, one primary, sniffing."""

from __future__ import annotations

import io
import zipfile

import pytest
from pydantic import ValidationError

from niuu.domain.attachment_sniff import sniff_attachment
from niuu.domain.notifications import (
    MAX_ATTACHMENTS,
    MAX_DETAILS_BYTES,
    AttachmentKind,
    AttachmentRole,
    NotificationAttachmentRef,
    NotificationDraft,
    build_notification_turn,
    draft_from_log_payload,
    draft_payload,
    notification_attachment_url,
)

FILE_A = "pf_" + "a" * 32
FILE_B = "pf_" + "b" * 32


def _draft(**fields) -> NotificationDraft:
    return NotificationDraft.model_validate({"kind": "milestone", "title": "Done", **fields})


def _error_locs(exc: ValidationError) -> list[str]:
    return [".".join(str(part) for part in error["loc"]) for error in exc.errors()]


class TestFields:
    def test_every_new_field_is_optional_and_absent_from_old_shape_payloads(self) -> None:
        payload = draft_payload(_draft())
        for key in ("attachments", "details", "sensitivity", "delivery", "stream", "supersedes"):
            assert key not in payload

    def test_payload_carries_every_field_that_is_set(self) -> None:
        draft = _draft(
            details="## Hi",
            attachments=[{"file_id": FILE_A, "label": "Digest 14:00"}, {"url": "https://x.io/a"}],
            sensitivity="private",
            delivery="passive",
            stream="digest",
            supersedes="digest-am",
        )
        payload = draft_payload(draft)
        assert payload["attachments"] == [
            {"file_id": FILE_A, "role": "primary", "label": "Digest 14:00"},
            {"url": "https://x.io/a", "role": "supporting"},
        ]
        assert {k: payload[k] for k in ("details", "sensitivity", "delivery", "stream")} == {
            "details": "## Hi",
            "sensitivity": "private",
            "delivery": "passive",
            "stream": "digest",
        }
        assert payload["supersedes"] == "digest-am"

    def test_a_turn_round_trips_through_the_projector(self) -> None:
        draft = _draft(
            attachments=[{"file_id": FILE_A}], stream="digest", delivery="passive", details="x"
        )
        turn = build_notification_turn(draft, turn_id="nt_1", session_id="s", created_at="t")
        parsed = draft_from_log_payload({"type": "conversation.turn", "turn": turn})
        assert parsed is not None
        assert parsed[1] == draft

    @pytest.mark.parametrize(
        ("field", "value", "loc"),
        [
            ("sensitivity", "secret", "sensitivity"),
            ("delivery", "loud", "delivery"),
            ("stream", "Digest", "stream"),
            ("stream", "x" * 41, "stream"),
            ("supersedes", "   ", "supersedes"),
            ("supersedes", "x" * 201, "supersedes"),
            ("details", "x" * (MAX_DETAILS_BYTES + 1), "details"),
            ("details", "a\x00b", "details"),
        ],
    )
    def test_invalid_values_name_their_field(self, field, value, loc) -> None:
        with pytest.raises(ValidationError) as caught:
            _draft(**{field: value})
        assert loc in _error_locs(caught.value)

    def test_details_limit_counts_utf8_bytes_and_says_what_to_do(self) -> None:
        _draft(details="é" * (MAX_DETAILS_BYTES // 2))
        with pytest.raises(ValidationError, match="Attach a longer text as a Markdown file"):
            _draft(details="é" * (MAX_DETAILS_BYTES // 2 + 1))

    def test_stream_accepts_a_session_id(self) -> None:
        assert _draft(stream="7b2e4c1a-0d3f-4e5a-9b6c-1f2a3b4c5d6e").stream


class TestAttachments:
    def test_first_attachment_is_primary_when_none_is_marked(self) -> None:
        draft = _draft(attachments=[{"file_id": FILE_A}, {"file_id": FILE_B}])
        assert [ref.role for ref in draft.attachments] == [
            AttachmentRole.PRIMARY,
            AttachmentRole.SUPPORTING,
        ]

    def test_the_marked_attachment_stays_primary(self) -> None:
        draft = _draft(attachments=[{"file_id": FILE_A}, {"file_id": FILE_B, "role": "primary"}])
        assert [ref.role.value for ref in draft.attachments] == ["supporting", "primary"]

    def test_two_primaries_are_refused(self) -> None:
        with pytest.raises(ValidationError, match="at most one attachment may have role=primary"):
            _draft(
                attachments=[
                    {"file_id": FILE_A, "role": "primary"},
                    {"file_id": FILE_B, "role": "primary"},
                ]
            )

    def test_at_most_six(self) -> None:
        _draft(attachments=[{"file_id": FILE_A}] * MAX_ATTACHMENTS)
        with pytest.raises(ValidationError) as caught:
            _draft(attachments=[{"file_id": FILE_A}] * (MAX_ATTACHMENTS + 1))
        assert "attachments" in _error_locs(caught.value)

    def test_an_empty_list_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            _draft(attachments=[])

    @pytest.mark.parametrize(
        ("ref", "message"),
        [
            ({}, "exactly one of file_id"),
            ({"file_id": FILE_A, "url": "https://x.io/a"}, "exactly one of file_id"),
            ({"file_id": "pf_nothex"}, "pattern"),
            ({"url": "http://x.io/a"}, "https://"),
            ({"url": "https://user:pw@x.io/a"}, "credentials"),
            ({"url": "/etc/passwd"}, "https://"),
            ({"file_id": FILE_A, "path": "/etc/passwd"}, "Extra inputs"),
            ({"file_id": FILE_A, "role": "hero"}, "role"),
            ({"file_id": FILE_A, "label": "x" * 201}, "label"),
        ],
    )
    def test_invalid_references_are_refused_clearly(self, ref, message) -> None:
        with pytest.raises(ValidationError, match=message) as caught:
            _draft(attachments=[ref])
        assert any(loc.startswith("attachments.0") for loc in _error_locs(caught.value))

    def test_label_and_alt_fold_to_one_line(self) -> None:
        ref = NotificationAttachmentRef(file_id=FILE_A, label=" A \n b ", alt="\t")
        assert (ref.label, ref.alt) == ("A b", None)

    def test_attachment_url(self) -> None:
        assert notification_attachment_url("n", 2) == "/api/v1/forge/notifications/n/attachments/2"
        assert notification_attachment_url("n", 0, thumbnail=True).endswith("/0/thumb")
        assert notification_attachment_url("n", 0, instance_id="i").endswith("?instance_id=i")

    def test_without_rich_fields_drops_only_the_new_fields(self) -> None:
        draft = _draft(body="b", attachments=[{"file_id": FILE_A}], stream="s", details="d")
        stripped = draft.without_rich_fields()
        assert draft_payload(stripped) == draft_payload(_draft(body="b"))


def _zip(names: list[str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name in names:
            archive.writestr(name, "x")
    return buffer.getvalue()


class TestSniffing:
    @pytest.mark.parametrize(
        ("data", "name", "kind", "mime"),
        [
            (b"%PDF-1.7\n...", "r.pdf", AttachmentKind.PDF, "application/pdf"),
            (b"\x89PNG\r\n\x1a\n....", "a.png", AttachmentKind.IMAGE, "image/png"),
            (b"\xff\xd8\xff\xe0....", "a.jpg", AttachmentKind.IMAGE, "image/jpeg"),
            (b"GIF89a....", "a.gif", AttachmentKind.IMAGE, "image/gif"),
            (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "a.webp", AttachmentKind.IMAGE, "image/webp"),
            (b"\x00\x00\x00\x18ftypheic", "a.heic", AttachmentKind.IMAGE, "image/heic"),
            (b"\x00\x00\x00\x18ftypisom", "a.mp4", AttachmentKind.MEDIA, "video/mp4"),
            (b"\x00\x00\x00\x18ftypM4A ", "a.m4a", AttachmentKind.MEDIA, "audio/mp4"),
            (b"\x00\x00\x00\x18ftypqt  ", "a.mov", AttachmentKind.MEDIA, "video/quicktime"),
            (b"ID3\x03....", "a.mp3", AttachmentKind.MEDIA, "audio/mpeg"),
            (b"# Digest\n\n- one", "digest.md", AttachmentKind.MARKDOWN, "text/markdown"),
            (b"# Digest\n\n- one", "digest.txt", AttachmentKind.TEXT, "text/plain"),
            (b"a,b\n1,2\n", "n.csv", AttachmentKind.TEXT, "text/plain"),
            (b"\xef\xbb\xbf  <!DOCTYPE html><p>", "p.html", AttachmentKind.HTML, "text/html"),
            (b"\x00\x01\x02binary", "blob.bin", AttachmentKind.OTHER, "application/octet-stream"),
            (b"", "empty.txt", AttachmentKind.TEXT, "text/plain"),
        ],
    )
    def test_kind_comes_from_the_bytes(self, data, name, kind, mime) -> None:
        sniffed = sniff_attachment(data, name)
        assert (sniffed.kind, sniffed.mime) == (kind, mime)

    def test_a_pdf_named_file_that_is_html_is_html(self) -> None:
        sniffed = sniff_attachment(b"<html><script>alert(1)</script></html>", "report.pdf")
        assert (sniffed.kind, sniffed.mime) == (AttachmentKind.HTML, "text/html")

    def test_a_markdown_named_file_that_is_a_pdf_is_a_pdf(self) -> None:
        assert sniff_attachment(b"%PDF-1.4", "notes.md").kind is AttachmentKind.PDF

    def test_office_documents_by_their_zip_contents(self) -> None:
        docx = sniff_attachment(_zip(["word/document.xml"]), "x.bin")
        assert docx.kind is AttachmentKind.OFFICE and docx.mime.endswith("document")
        assert sniff_attachment(_zip(["xl/workbook.xml"]), "").mime.endswith("sheet")
        assert sniff_attachment(_zip(["ppt/p.xml"]), "").mime.endswith("presentation")
        key = sniff_attachment(_zip(["Index/Document.iwa"]), "talk.key")
        assert (key.kind, key.mime) == (AttachmentKind.OFFICE, "application/vnd.apple.keynote")
        plain = sniff_attachment(_zip(["a.txt"]), "a.zip")
        assert (plain.kind, plain.mime) == (AttachmentKind.OTHER, "application/zip")
        broken = sniff_attachment(b"PK\x03\x04garbage", "a.docx")
        assert broken.kind is AttachmentKind.OTHER

    def test_utf8_cut_at_the_head_boundary_is_still_text(self) -> None:
        data = b"a" * 8191 + "é".encode()
        assert sniff_attachment(data, "a.txt").kind is AttachmentKind.TEXT
        assert sniff_attachment(b"\xff\xfe\xfd text", "a.txt").kind is AttachmentKind.OTHER
