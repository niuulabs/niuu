# ruff: noqa: F811  (pytest fixtures imported from the broker tests)
"""The broker's notify with attachments (LEX-3057): durable first, Forge checks, then the turn."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from niuu.domain.notifications import draft_from_log_payload
from niuu.forge_mcp.rest_client import RestForgeClient
from skuld.config import SkuldSettings
from skuld.forge_mcp import host as host_module
from skuld.forge_mcp.routes import NOTIFY_STORAGE_FULL_PATH
from tests.test_skuld.test_forge_mcp_broker import (  # noqa: F401  (fixtures)
    NOTIFY,
    SESSION_ID,
    FakeForge,
    _call,
    _client,
    flushing,
    forge,
)
from volundr.config import Settings

MD_ID = "pf_" + "1" * 32
PDF_ID = "pf_" + "2" * 32
URL_COPY_ID = "pf_" + "3" * 32
PRESENTED = f"/api/v1/forge/sessions/{SESSION_ID}/files/presented"
STAGE = f"/api/v1/forge/sessions/{SESSION_ID}/notifications/attachments"


@pytest.fixture(autouse=True)
def _staging_dir(flushing, tmp_path):  # noqa: F811
    """Stage presented files under the test's tmp dir (as a local Forge configures it)."""
    flushing._settings.presented_files_dir = str(tmp_path / "staging")


def _stage(broker, file_id: str, data: bytes, *, name: str, durable: bool = False) -> Path:
    root = Path(broker._settings.presented_files_path).expanduser()
    folder = root / file_id
    folder.mkdir(parents=True)
    (folder / "content").write_bytes(data)
    (folder / "presented.json").write_text(json.dumps({"name": name, "mime": "text/plain"}))
    if durable:
        (folder / "durable.json").write_text(json.dumps({"file_id": file_id}))
    return folder


def _staged_answer(request: httpx.Request) -> httpx.Response:
    refs = json.loads(request.content)["attachments"]
    out = []
    for index, ref in enumerate(refs):
        out.append(
            {
                "index": index,
                "file_id": ref.get("file_id") or URL_COPY_ID,
                "role": ref["role"],
                "kind": "pdf" if ref.get("url") else "markdown",
                "name": "n",
                "mime": "application/pdf" if ref.get("url") else "text/markdown",
                "size": 10,
                "sha256": "a" * 64,
                "label": ref.get("label"),
                "alt": ref.get("alt"),
                "state": "ready",
            }
        )
    return httpx.Response(200, json={"enabled": True, "attachments": out})


def _turns(forge: FakeForge) -> list[dict]:
    return [e for e in forge.logged if e["payload"].get("type") == "conversation.turn"]


class TestNotifyWithAttachments:
    async def test_uploads_pending_files_then_stages_then_writes_file_ids(
        self, flushing, forge
    ) -> None:
        _stage(flushing, MD_ID, b"# digest", name="digest.md")
        _stage(flushing, PDF_ID, b"%PDF", name="notes.pdf", durable=True)
        forge.routes[("PUT", f"{PRESENTED}/{MD_ID}")] = lambda r: httpx.Response(
            200, json={"file_id": MD_ID, "url": None}
        )
        forge.routes[("POST", STAGE)] = _staged_answer
        attachments = [
            {"file_id": MD_ID, "label": "Digest 14:00"},
            {"file_id": PDF_ID},
            {"url": "https://example.com/chart.pdf"},
        ]
        result = await _call(
            flushing,
            "notify",
            {**NOTIFY, "attachments": attachments, "stream": "digest", "delivery": "passive"},
        )

        assert result["isError"] is False, result
        payload = result["structuredContent"]
        assert [a["file_id"] for a in payload["attachments"]] == [MD_ID, PDF_ID, URL_COPY_ID]
        assert set(payload["attachments"][0]) == {
            "index",
            "file_id",
            "kind",
            "mime",
            "size",
            "sha256",
            "state",
        }
        paths = [(r.method, r.url.path) for r in forge.requests]
        put, stage = ("PUT", f"{PRESENTED}/{MD_ID}"), ("POST", STAGE)
        assert put in paths and stage in paths and paths.index(put) < paths.index(stage)
        assert ("PUT", f"{PRESENTED}/{PDF_ID}") not in paths  # already durable
        # The turn names only file ids Forge keeps, with the rich fields.
        [entry] = _turns(forge)
        draft = draft_from_log_payload(entry["payload"])[1]
        assert [ref.file_id for ref in draft.attachments] == [MD_ID, PDF_ID, URL_COPY_ID]
        assert [ref.url for ref in draft.attachments] == [None, None, None]
        assert draft.attachments[0].label == "Digest 14:00"
        assert (draft.stream, draft.delivery.value) == ("digest", "passive")

    async def test_a_refusal_fails_the_call_and_writes_no_turn(self, flushing, forge) -> None:
        _stage(flushing, MD_ID, b"# digest", name="digest.md", durable=True)
        forge.routes[("POST", STAGE)] = lambda r: httpx.Response(
            413,
            json={
                "detail": {
                    "code": "attachment_too_large",
                    "message": "one attachment may be at most 52428800 bytes",
                }
            },
        )
        result = await _call(flushing, "notify", {**NOTIFY, "attachments": [{"file_id": MD_ID}]})
        assert result["isError"] is True
        text = result["content"][0]["text"]
        assert "413" in text and "at most 52428800 bytes" in text
        assert _turns(forge) == []

    @pytest.mark.parametrize("where", ["stage", "upload"])
    async def test_a_full_store_sends_the_notification_text_only(
        self, flushing, forge, where
    ) -> None:
        """Design §10 (LEX-3065): Forge's store is full (its staging check, or the
        durable upload before it, answers 507). The notification still goes out,
        without attachments and saying so; the caller learns storage_full."""
        _stage(flushing, MD_ID, b"# digest", name="digest.md", durable=where == "stage")
        full = httpx.Response(
            507,
            json={
                "detail": {
                    "code": "storage_full" if where == "stage" else "presented_files_quota",
                    "message": "raise presented_files.max_total_bytes",
                }
            },
        )
        if where == "stage":
            forge.routes[("POST", STAGE)] = lambda r: full
        else:
            forge.routes[("PUT", f"{PRESENTED}/{MD_ID}")] = lambda r: full
        result = await _call(
            flushing,
            "notify",
            {**NOTIFY, "body": "Digest ready", "attachments": [{"file_id": MD_ID}]},
        )
        assert result["isError"] is False, result
        payload = result["structuredContent"]
        assert payload["attachments"] == []
        assert payload["attachments_error_code"] == "storage_full"
        assert payload["attachments_warning"].startswith("storage_full:")
        assert "do not send it again" in payload["attachments_warning"]
        [entry] = _turns(forge)
        draft = draft_from_log_payload(entry["payload"])[1]
        assert draft.attachments is None
        assert draft.body == "Digest ready\n\nAttachment not stored (storage full)"

    async def test_the_shims_storage_full_route_sends_text_only_once_per_key(
        self, flushing, forge
    ) -> None:
        """LEX-3065 r2 item 1: the shell shims' route after a 507 while staging. Same
        result as the tool path; a retry with the key is the same notification."""
        arguments = {
            **NOTIFY,
            "body": "Digest ready",
            "image": {"file_id": MD_ID},
            "links": [{"label": "Q3", "kind": "file", "file_id": PDF_ID}],
            "idempotency_key": "digest-full",
        }
        async with _client(flushing) as client:
            first = await client.post(
                NOTIFY_STORAGE_FULL_PATH, json={"arguments": arguments, "detail": "507 full"}
            )
            again = await client.post(
                NOTIFY_STORAGE_FULL_PATH, json={"arguments": arguments, "detail": "507 full"}
            )
            bad = await client.post(NOTIFY_STORAGE_FULL_PATH, json={"arguments": arguments})
            invalid = await client.post(
                NOTIFY_STORAGE_FULL_PATH,
                json={"arguments": {**arguments, "kind": "reply_ready"}, "detail": "x"},
            )
        assert first.status_code == 200, first.text
        payload = first.json()["structuredContent"]
        assert payload["attachments_error_code"] == "storage_full"
        assert payload["attachments_warning"].startswith("storage_full: the attachments")
        assert "(507 full)" in payload["attachments_warning"]
        assert again.json()["structuredContent"]["notification_id"] == payload["notification_id"]
        assert bad.status_code == 400
        assert invalid.json()["isError"] is True
        [entry] = _turns(forge)
        draft = draft_from_log_payload(entry["payload"])[1]
        assert (draft.attachments, draft.image, draft.links) == (None, None, [])
        assert draft.body == "Digest ready\n\nAttachment not stored (storage full)"
        # Nothing was asked of Forge's store: no upload, no staging check.
        assert not any(r.url.path.startswith(PRESENTED) for r in forge.requests)
        assert not any(r.url.path == STAGE for r in forge.requests)

    async def test_an_unknown_file_is_refused_before_forge_is_asked(self, flushing, forge) -> None:
        result = await _call(flushing, "notify", {**NOTIFY, "attachments": [{"file_id": MD_ID}]})
        assert result["isError"] is True
        assert "no presented file" in result["content"][0]["text"]
        assert not any(r.url.path == STAGE for r in forge.requests)
        assert _turns(forge) == []

    @pytest.mark.parametrize(
        ("marker", "answer", "message"),
        [
            ("refused.json", None, "refused to keep"),
            (None, httpx.Response(503, json={"detail": "busy"}), "send the notification again"),
            ("no-record", None, "present the file again"),
        ],
    )
    async def test_a_file_forge_does_not_hold_yet(
        self, flushing, forge, marker, answer, message
    ) -> None:
        folder = _stage(flushing, MD_ID, b"# digest", name="digest.md")
        if marker == "refused.json":
            (folder / "refused.json").write_text("{}")
        if marker == "no-record":
            (folder / "presented.json").unlink()
        if answer is not None:
            forge.routes[("PUT", f"{PRESENTED}/{MD_ID}")] = lambda r: answer
        result = await _call(flushing, "notify", {**NOTIFY, "attachments": [{"file_id": MD_ID}]})
        assert result["isError"] is True
        assert message in result["content"][0]["text"]
        assert _turns(forge) == []

    async def test_attachments_off_on_forge_sends_without_them_and_says_so(
        self, flushing, forge
    ) -> None:
        _stage(flushing, MD_ID, b"# digest", name="digest.md", durable=True)
        forge.routes[("POST", STAGE)] = lambda r: httpx.Response(
            200, json={"enabled": False, "attachments": []}
        )
        result = await _call(flushing, "notify", {**NOTIFY, "attachments": [{"file_id": MD_ID}]})
        payload = result["structuredContent"]
        assert payload["attachments"] == []
        assert "turned off" in payload["attachments_warning"]
        [entry] = _turns(forge)
        assert draft_from_log_payload(entry["payload"])[1].attachments is None

    async def test_an_unexpected_answer_shape_fails(self, flushing, forge) -> None:
        _stage(flushing, MD_ID, b"# digest", name="digest.md", durable=True)
        forge.routes[("POST", STAGE)] = lambda r: httpx.Response(
            200, json={"enabled": True, "attachments": []}
        )
        result = await _call(flushing, "notify", {**NOTIFY, "attachments": [{"file_id": MD_ID}]})
        assert result["isError"] is True and "unexpected shape" in result["content"][0]["text"]

    async def test_without_attachments_nothing_extra_is_called(self, flushing, forge) -> None:
        result = await _call(flushing, "notify", NOTIFY)
        assert result["structuredContent"]["attachments"] == []
        assert not any(r.url.path == STAGE for r in forge.requests)


class TestDeadlineAndLegacy:
    async def test_past_the_deadline_nothing_is_sent(self, flushing, forge, monkeypatch) -> None:
        """r1 item 5: one deadline, inside the tool call's own timeout; no turn after it."""
        _stage(flushing, MD_ID, b"# digest", name="digest.md", durable=True)

        async def slow(self, session_id, attachments, *, timeout_s):
            await asyncio.sleep(5)

        monkeypatch.setattr(RestForgeClient, "stage_notification_attachments", slow)
        flushing._settings.forge_mcp.attachments_timeout_s = 0.05
        result = await _call(flushing, "notify", {**NOTIFY, "attachments": [{"file_id": MD_ID}]})
        assert result["isError"] is True
        text = result["content"][0]["text"]
        assert "504" in text and "forge_mcp.attachments_timeout_s" in text
        assert "nothing was sent" in text
        assert _turns(forge) == []

    async def test_a_legacy_image_is_made_durable_before_the_turn(self, flushing, forge) -> None:
        """r1 item 4: an old-shape call right after present-file has a ready primary."""
        _stage(flushing, MD_ID, b"\x89PNG", name="chart.png")
        _stage(flushing, PDF_ID, b"%PDF", name="notes.pdf")
        forge.routes[("PUT", f"{PRESENTED}/{MD_ID}")] = lambda r: httpx.Response(
            200, json={"file_id": MD_ID, "url": None}
        )
        forge.routes[("PUT", f"{PRESENTED}/{PDF_ID}")] = lambda r: httpx.Response(
            200, json={"file_id": PDF_ID, "url": None}
        )
        forge.routes[("POST", STAGE)] = _staged_answer  # attachments on
        result = await _call(
            flushing,
            "notify",
            {
                **NOTIFY,
                "image": {"file_id": MD_ID},
                "links": [{"label": "Notes", "kind": "file", "file_id": PDF_ID}],
            },
        )
        assert result["isError"] is False, result
        payload = result["structuredContent"]
        assert "attachments_warning" not in payload
        paths = [(r.method, r.url.path) for r in forge.requests]
        log = next(i for i, p in enumerate(paths) if p[1].endswith("/log"))
        assert paths.index(("PUT", f"{PRESENTED}/{MD_ID}")) < log
        assert paths.index(("PUT", f"{PRESENTED}/{PDF_ID}")) < log
        # Only the question "are attachments on?" was staged; Forge maps the files.
        probes = [json.loads(r.content) for r in forge.requests if r.url.path == STAGE]
        assert probes == [{"attachments": []}]
        [entry] = _turns(forge)
        draft = draft_from_log_payload(entry["payload"])[1]
        assert draft.image.file_id == MD_ID and draft.attachments is None

    async def test_a_legacy_file_forge_cannot_keep_is_a_warning_not_a_failure(
        self, flushing, forge
    ) -> None:
        folder = _stage(flushing, MD_ID, b"\x89PNG", name="chart.png")
        (folder / "refused.json").write_text("{}")
        forge.routes[("POST", STAGE)] = _staged_answer
        result = await _call(flushing, "notify", {**NOTIFY, "image": {"file_id": MD_ID}})
        assert result["isError"] is False, result
        warning = result["structuredContent"]["attachments_warning"]
        assert MD_ID in warning and "recorded missing" in warning
        assert len(_turns(forge)) == 1

    async def test_a_slow_legacy_upload_waits_only_the_inline_time(
        self, flushing, forge, monkeypatch
    ) -> None:
        _stage(flushing, MD_ID, b"\x89PNG", name="chart.png")

        async def hang(*args, **kwargs):
            await asyncio.sleep(5)

        monkeypatch.setattr(host_module, "upload_presented_file", hang)
        flushing._settings.presented_durable.inline_upload_timeout_seconds = 0.05
        forge.routes[("POST", STAGE)] = _staged_answer
        result = await _call(flushing, "notify", {**NOTIFY, "image": {"file_id": MD_ID}})
        assert result["isError"] is False
        warning = result["structuredContent"]["attachments_warning"]
        assert "presented_durable.inline_upload_timeout_seconds" in warning
        assert len(_turns(forge)) == 1

    @pytest.mark.parametrize(
        "answer",
        [
            lambda r: httpx.Response(200, json={"enabled": False, "attachments": []}),
            lambda r: httpx.Response(404, json={"detail": "Not Found"}),  # an older Forge
        ],
        ids=["flag-off", "older-forge"],
    )
    async def test_with_attachments_off_an_old_call_is_exactly_as_before(
        self, flushing, forge, monkeypatch, answer
    ) -> None:
        """r2 item 6 (Opus L2): no durability wait and no "recorded missing" warning."""
        folder = _stage(flushing, MD_ID, b"\x89PNG", name="chart.png")
        (folder / "refused.json").write_text("{}")  # Forge could never keep it
        uploads: list[str] = []

        async def upload(*args, **kwargs):
            uploads.append("upload")
            await asyncio.sleep(5)

        monkeypatch.setattr(host_module, "upload_presented_file", upload)
        forge.routes[("POST", STAGE)] = answer
        result = await _call(flushing, "notify", {**NOTIFY, "image": {"file_id": MD_ID}})
        assert result["isError"] is False, result
        assert "attachments_warning" not in result["structuredContent"]
        assert uploads == []
        assert len(_turns(forge)) == 1

    async def test_a_notify_without_files_asks_nothing(self, flushing, forge) -> None:
        result = await _call(flushing, "notify", NOTIFY)
        assert result["isError"] is False
        assert not any(r.url.path == STAGE for r in forge.requests)


class TestTimeoutOrder:
    """r1 item 5: each layer outwaits the one inside it, or the config is refused."""

    def test_defaults_line_up(self) -> None:
        mcp = SkuldSettings().forge_mcp
        assert mcp.attachments_timeout_s + mcp.notify_confirm_timeout_s < (
            mcp.broker_request_timeout_s
        )
        assert mcp.broker_request_timeout_s < mcp.tool_timeout_s
        forge = Settings()
        assert (
            forge.notifications.attachments.fetch_timeout_seconds
            < forge.guild_notification_attachment_timeout_seconds
            < mcp.attachments_timeout_s
        )

    @pytest.mark.parametrize(
        ("forge_mcp", "message"),
        [
            ({"broker_request_timeout_s": 100}, "broker_request_timeout_s"),
            ({"tool_timeout_s": 150}, "tool_timeout_s"),
        ],
    )
    def test_an_inverted_order_is_refused(self, forge_mcp, message) -> None:
        with pytest.raises(ValueError, match=message):
            SkuldSettings(forge_mcp=forge_mcp)
        SkuldSettings(forge_mcp={**forge_mcp, "enabled": False})

    def test_the_facade_must_outwait_the_node(self) -> None:
        with pytest.raises(ValueError, match="guild_notification_attachment_timeout_seconds"):
            Settings(guild_notification_attachment_timeout_seconds=60)

    def test_a_forge_with_attachments_off_starts_whatever_its_timeouts(self) -> None:
        """r2 item 10 (Opus L9): the order is checked only when attachments are on."""
        off = {"attachments": {"enabled": False, "fetch_timeout_seconds": 300}}
        Settings(notifications=off, guild_notification_attachment_timeout_seconds=60)
        with pytest.raises(ValueError, match="guild_notification_attachment_timeout_seconds"):
            Settings(notifications={"attachments": {"fetch_timeout_seconds": 300}})


class TestGraceFloor:
    def test_the_grace_period_is_at_least_an_hour(self) -> None:
        """r2 item 9 (Opus L8): a copied test value cannot free staged pins at once."""
        with pytest.raises(ValueError, match="unreferenced_grace_seconds"):
            Settings(notifications={"attachments": {"unreferenced_grace_seconds": 60}})
        grace = Settings(notifications={"attachments": {"unreferenced_grace_seconds": 3600}})
        assert grace.notifications.attachments.unreferenced_grace_seconds == 3600
