"""The ``present-file --notify`` and ``forge-notify`` PATH shims (LEX-3058).

The installed scripts run as real processes against a fake broker loopback that answers
like ``POST /api/present-file`` and ``POST /api/forge-mcp/tools/notify``. They must send
the token from the file and never print it, keep present-file unchanged without
``--notify`` (compared with the shim as it was at 170230f93), and map refusals to a
coded JSON error and a non-zero exit.
"""

from __future__ import annotations

import json
import shlex
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from niuu.domain.notifications import (
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENTS,
    MAX_DETAILS_BYTES,
    MAX_TITLE_CHARS,
)
from skuld.forge_mcp.routes import NOTIFY_STORAGE_FULL_PATH, NOTIFY_TOOL_PATH
from skuld.transports.session_tools import (
    BROKER_TOKEN_FILE_ENV,
    FORGE_NOTIFY_TIMEOUT_ENV,
    FORGE_NOTIFY_URL_ENV,
    PRESENT_FILE_URL_ENV,
)
from skuld.transports.tool_shims import ensure_codex_tool_shims

TOKEN = "loopback-secret-value"
PRESENT = "/api/present-file"
BASE_SHIM = Path(__file__).resolve().parents[1] / "fixtures" / "present-file-shim-170230f93.txt"
NID = "6f0c0a52-6f5e-4c55-9d1e-0c6b0a5e1d11"


def _file_id(n: int) -> str:
    return "pf_" + f"{n:x}" * 32


Reply = tuple[int, Any]


class FakeLoopback:
    """The broker's present-file and notify-tool routes, recording every request."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        #: Replies to present-file, in turn (the last repeats); default: a staged file.
        self.present_replies: list[Reply] = []
        self.notify_reply: Reply | None = None
        loopback = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                loopback.requests.append(
                    {
                        "path": self.path,
                        "authorization": self.headers.get("authorization"),
                        "body": body,
                    }
                )
                if self.path == PRESENT:
                    status, reply = loopback.present_reply(body)
                elif self.path == NOTIFY_TOOL_PATH:
                    status, reply = loopback.notify_reply or loopback.notified(body)
                elif self.path == NOTIFY_STORAGE_FULL_PATH:
                    status, reply = loopback.notify_reply or loopback.notified_text_only(body)
                else:
                    status, reply = 404, {"detail": "Not Found"}
                data = (reply if isinstance(reply, str) else json.dumps(reply)).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def present_reply(self, body: dict[str, Any]) -> Reply:
        if len(self.present_replies) > 1:
            return self.present_replies.pop(0)
        if self.present_replies:
            return self.present_replies[0]
        n = sum(1 for r in self.requests if r["path"] == PRESENT)  # this one is recorded
        name = Path(body["path"]).name
        return 200, {"file_id": _file_id(n), "name": name, "size": 3, "mime": "text/markdown"}

    @staticmethod
    def notified(body: dict[str, Any]) -> Reply:
        receipts = [
            {"index": i, "file_id": ref["file_id"], "kind": "markdown", "state": "ready"}
            for i, ref in enumerate(body.get("attachments") or [])
        ]
        result = {
            "notification_id": NID,
            "turn_id": "nt_" + "a" * 32,
            "session_seq": 4,
            "state": "committed",
            "attachments": receipts,
        }
        return 200, {
            "content": [{"type": "text", "text": json.dumps(result)}],
            "structuredContent": result,
            "isError": False,
        }

    @staticmethod
    def notified_text_only(body: dict[str, Any]) -> Reply:
        result = {
            "notification_id": NID,
            "turn_id": "nt_" + "b" * 32,
            "session_seq": 5,
            "state": "committed",
            "attachments": [],
            "attachments_warning": "storage_full: the attachments were not stored "
            f"({body['detail']}). The notification was sent without them; do not send it again",
            "attachments_error_code": "storage_full",
        }
        return 200, {
            "content": [{"type": "text", "text": json.dumps(result)}],
            "structuredContent": result,
            "isError": False,
        }

    def to(self, path: str) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["path"] == path]


def _tool_error(text: str, error: dict[str, Any]) -> Reply:
    return 200, {
        "content": [{"type": "text", "text": text}],
        "structuredContent": {"error": error},
        "isError": True,
    }


@pytest.fixture
def loopback() -> Iterator[FakeLoopback]:
    fake = FakeLoopback()
    try:
        yield fake
    finally:
        fake.server.shutdown()
        fake.server.server_close()


@pytest.fixture
def home(tmp_path) -> Path:
    folder = tmp_path / "home"
    folder.mkdir()
    return folder


@pytest.fixture
def session_env(tmp_path, loopback) -> dict[str, str]:
    token_file = tmp_path / "token"
    token_file.write_text(TOKEN + "\n")
    token_file.chmod(0o600)
    return {
        PRESENT_FILE_URL_ENV: loopback.base + PRESENT,
        FORGE_NOTIFY_URL_ENV: loopback.base + NOTIFY_TOOL_PATH,
        FORGE_NOTIFY_TIMEOUT_ENV: "30",
        BROKER_TOKEN_FILE_ENV: str(token_file),
    }


def _run(
    command: Path, *args: str, env: dict[str, str], cwd: Path, stdin: str | None = None
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(command), *args],
        env={"PATH": "/usr/bin:/bin", **env},
        cwd=cwd,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.fixture
def shims(tmp_path, session_env, home):
    bin_dir, env = ensure_codex_tool_shims(str(tmp_path / "ws"), session_env=session_env)
    assert bin_dir is not None

    def run(name: str, *args: str, environ: dict[str, str] | None = None, stdin=None):
        return _run(
            bin_dir / name, *args, env=env if environ is None else environ, cwd=home, stdin=stdin
        )

    run.bin_dir = bin_dir
    run.env = env
    return run


def _doc(home: Path, name: str, data: bytes = b"# a") -> Path:
    path = home / name
    path.write_bytes(data)
    return path


# --------------------------------------------------------------------------- install


def test_both_commands_are_installed_executable(tmp_path) -> None:
    bin_dir, _ = ensure_codex_tool_shims(str(tmp_path / "ws"))
    assert bin_dir is not None
    for name in ("present-file", "forge-notify"):
        script = bin_dir / name
        assert script.is_file() and script.stat().st_mode & 0o111
        assert script.read_text().startswith("#!/usr/bin/env python3")
        assert TOKEN not in script.read_text()


def test_help_names_every_option(shims) -> None:
    present = shims("present-file", "--help")
    assert present.returncode == 0
    for flag in ("--notify", "--summary", "--private", "--passive", "--stream", "--supersedes"):
        assert flag in present.stdout
    notify = shims("forge-notify", "--help")
    assert notify.returncode == 0
    for flag in (
        "--kind",
        "--title",
        "--body",
        "--details-file",
        "--attach",
        "--attach-file-id",
        "--primary",
        "--private",
        "--passive",
        "--delivery",
        "--stream",
        "--supersedes",
        "--idempotency-key",
    ):
        assert flag in notify.stdout
    assert str(MAX_DETAILS_BYTES) in notify.stdout


# --------------------------------------------------------------------------- present-file


@pytest.mark.parametrize(
    "args",
    [
        ("report.md",),
        ("report.md", "--caption", "the Q3 report", "--title", "Q3.md"),
        ("--caption=c", "--title=T.md", "report.md"),
        ("report.md", "--caption"),
        (),
        ("missing.md",),
    ],
)
def test_without_notify_present_file_is_unchanged(shims, loopback, home, args) -> None:
    """Same requests, output and exit code as the shim at 170230f93."""
    _doc(home, "report.md")
    base = home / "base-present-file"
    base.write_text(BASE_SHIM.read_text())
    base.chmod(0o755)
    if args == ("missing.md",):
        loopback.present_replies = [(404, {"detail": "no such file"})]

    before = _run(base, *args, env=shims.env, cwd=home)
    sent_before = list(loopback.requests)
    loopback.requests.clear()
    after = shims("present-file", *args)

    assert (after.returncode, after.stdout, after.stderr) == (
        before.returncode,
        before.stdout,
        before.stderr,
    )
    assert loopback.requests == sent_before
    assert all(r["path"] == PRESENT for r in loopback.requests)
    assert all("card" not in r["body"] for r in loopback.requests)


def test_notify_presents_then_notifies_with_the_file_as_primary(shims, loopback, home) -> None:
    _doc(home, "digest-1400.md")
    done = shims(
        "present-file",
        "digest-1400.md",
        "--caption",
        "14:00",
        "--notify",
        "Afternoon digest: 3 things need you",
        "--summary",
        "Pricing call moved to Thu; 2 PRs shipped.",
        "--stream",
        "digest",
        "--passive",
        "--private",
        "--correlation-id",
        "digest-2026-12-08-pm",
        "--supersedes=digest-2026-12-08-am",
    )
    assert done.returncode == 0, done.stderr
    [present] = loopback.to(PRESENT)
    assert present["body"] == {"path": str(home / "digest-1400.md"), "caption": "14:00"}
    [notify] = loopback.to(NOTIFY_TOOL_PATH)
    assert [r["path"] for r in loopback.requests] == [PRESENT, NOTIFY_TOOL_PATH]
    assert notify["body"] == {
        "kind": "milestone",
        "title": "Afternoon digest: 3 things need you",
        "body": "Pricing call moved to Thu; 2 PRs shipped.",
        "stream": "digest",
        "delivery": "passive",
        "sensitivity": "private",
        "correlation_id": "digest-2026-12-08-pm",
        "supersedes": "digest-2026-12-08-am",
        "attachments": [{"file_id": _file_id(1), "role": "primary"}],
    }
    for request in loopback.requests:
        assert request["authorization"] == f"Bearer {TOKEN}"
    printed = json.loads(done.stdout)
    assert printed["file_id"] == _file_id(1)
    assert printed["notification"]["notification_id"] == NID
    assert printed["notification"]["state"] == "committed"
    assert printed["notification"]["attachments"][0]["file_id"] == _file_id(1)
    assert TOKEN not in done.stdout + done.stderr


def test_a_bare_notify_sends_only_kind_title_and_the_file(shims, loopback, home) -> None:
    _doc(home, "q3.pdf", b"%PDF")
    done = shims("present-file", "q3.pdf", "--notify", "Q3 analysis is ready")
    assert done.returncode == 0, done.stderr
    [notify] = loopback.to(NOTIFY_TOOL_PATH)
    assert notify["body"] == {
        "kind": "milestone",
        "title": "Q3 analysis is ready",
        "attachments": [{"file_id": _file_id(1), "role": "primary"}],
    }


def test_a_refused_notify_says_the_card_stays_and_exits_one(shims, loopback, home) -> None:
    _doc(home, "big.pdf", b"%PDF")
    error = {"status": 413, "code": "attachment_too_large", "detail": "attachments[0] (big.pdf)"}
    loopback.notify_reply = _tool_error("notify failed: Forge answered 413: …", error)
    done = shims("present-file", "big.pdf", "--notify", "Report ready")
    assert done.returncode == 1
    assert len(loopback.to(PRESENT)) == 1  # presented once, not undone
    printed = json.loads(done.stdout)
    assert printed["file_id"] == _file_id(1)
    assert printed["notification"]["status"] == "error"
    assert printed["notification"]["error"]["code"] == "attachment_too_large"
    assert printed["notification"]["error"]["status"] == 413
    assert "its card stays in the conversation" in done.stderr
    assert "NOT sent" in done.stderr and "HTTP 413 attachment_too_large" in done.stderr
    assert "do not present the file again" in done.stderr
    # r1 L6/M2: the remedy reuses the presented copy and quotes what it prints.
    assert (
        "forge-notify --kind milestone --title='Report ready' --attach-file-id " + _file_id(1)
    ) in done.stderr


def test_notify_without_the_forge_mcp_presents_nothing(shims, loopback, home) -> None:
    _doc(home, "r.md")
    env = {k: v for k, v in shims.env.items() if k != FORGE_NOTIFY_URL_ENV}
    done = shims("present-file", "r.md", "--notify", "Done", environ=env)
    assert done.returncode == 3
    assert "nothing was presented" in done.stderr
    assert loopback.requests == []


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("r.md", "--summary", "x"), "go with --notify"),
        (("r.md", "--passive"), "go with --notify"),
        (("r.md", "--notify", "  "), "--notify needs a title"),
        (("r.md", "--notify"), "--notify needs a value"),
    ],
)
def test_notify_usage_errors_send_nothing(shims, loopback, home, args, message) -> None:
    _doc(home, "r.md")
    done = shims("present-file", *args)
    assert done.returncode == 2
    assert message in done.stderr
    assert loopback.requests == []


# --------------------------------------------------------------------------- forge-notify


def test_forge_notify_stages_in_order_and_prints_the_result(shims, loopback, home) -> None:
    _doc(home, "q3.pdf", b"%PDF")
    _doc(home, "chart.png", b"\x89PNG")
    details = _doc(home, "details.md", b"## What changed\n- two things\n")
    done = shims(
        "forge-notify",
        "--kind",
        "milestone",
        "--title",
        "Q3 analysis is ready",
        "--body",
        "Two charts inside.",
        "--details-file",
        str(details),
        "--attach",
        "q3.pdf",
        "--attach=chart.png",
        "--stream",
        "reports",
        "--idempotency-key",
        "q3-2026",
    )
    assert done.returncode == 0, done.stderr
    staged = loopback.to(PRESENT)
    # Keyed: each file is staged under the id its key and position get (r1 M2).
    assert [r["body"] for r in staged] == [
        {"path": str(home / "q3.pdf"), "card": False, "idempotency_key": "q3-2026", "index": 0},
        {"path": str(home / "chart.png"), "card": False, "idempotency_key": "q3-2026", "index": 1},
    ]
    [notify] = loopback.to(NOTIFY_TOOL_PATH)
    assert notify["body"] == {
        "kind": "milestone",
        "title": "Q3 analysis is ready",
        "body": "Two charts inside.",
        "details": "## What changed\n- two things\n",
        "stream": "reports",
        "idempotency_key": "q3-2026",
        "attachments": [
            {"file_id": _file_id(1), "role": "primary"},
            {"file_id": _file_id(2), "role": "supporting"},
        ],
    }
    printed = json.loads(done.stdout)
    assert {"notification_id", "state", "attachments"} <= set(printed)
    assert [a["file_id"] for a in printed["attachments"]] == [_file_id(1), _file_id(2)]
    assert all(r["authorization"] == f"Bearer {TOKEN}" for r in loopback.requests)
    assert TOKEN not in done.stdout + done.stderr


def test_primary_names_which_attachment_is_the_tap_target(shims, loopback, home) -> None:
    _doc(home, "a.pdf")
    _doc(home, "b.png")
    _doc(home, "c.md")
    done = shims(
        "forge-notify",
        "--kind=info",
        "--title=Three files",
        "--attach",
        "a.pdf",
        "--attach",
        "b.png",
        "--attach",
        "c.md",
        "--primary",
        str(home / "b.png"),
    )
    assert done.returncode == 0, done.stderr
    [notify] = loopback.to(NOTIFY_TOOL_PATH)
    assert [ref["role"] for ref in notify["body"]["attachments"]] == [
        "supporting",
        "primary",
        "supporting",
    ]
    assert [ref["file_id"] for ref in notify["body"]["attachments"]] == [
        _file_id(1),
        _file_id(2),
        _file_id(3),
    ]


def test_flags_map_to_the_notify_fields(shims, loopback) -> None:
    done = shims(
        "forge-notify",
        "--kind",
        "error",
        "--title",
        "Nightly build failed",
        "--severity",
        "critical",
        "--private",
        "--delivery",
        "alert",
        "--correlation-id",
        "build-42",
        "--supersedes",
        "build-41",
    )
    assert done.returncode == 0, done.stderr
    assert loopback.to(PRESENT) == []
    [notify] = loopback.to(NOTIFY_TOOL_PATH)
    assert notify["body"] == {
        "kind": "error",
        "title": "Nightly build failed",
        "severity": "critical",
        "sensitivity": "private",
        "delivery": "alert",
        "correlation_id": "build-42",
        "supersedes": "build-41",
    }


def test_details_from_standard_input(shims, loopback) -> None:
    done = shims(
        "forge-notify", "--kind", "info", "--title", "t", "--details-file", "-", stdin="# hi\n"
    )
    assert done.returncode == 0, done.stderr
    assert loopback.to(NOTIFY_TOOL_PATH)[0]["body"]["details"] == "# hi\n"


def test_details_over_the_limit_is_refused_before_anything_is_sent(shims, loopback, home) -> None:
    _doc(home, "a.pdf")
    big = _doc(home, "long.md", b"x" * (MAX_DETAILS_BYTES + 1))
    exact = _doc(home, "exact.md", b"x" * MAX_DETAILS_BYTES)
    done = shims(
        "forge-notify",
        *("--kind", "info", "--title", "t", "--attach", "a.pdf"),
        *("--details-file", str(big)),
    )
    assert done.returncode == 2
    assert f"is {MAX_DETAILS_BYTES + 1} bytes" in done.stderr
    assert f"at most {MAX_DETAILS_BYTES}" in done.stderr
    assert json.loads(done.stdout)["stage"] == "usage"
    assert loopback.requests == []
    fits = shims("forge-notify", "--kind", "info", "--title", "t", "--details-file", str(exact))
    assert fits.returncode == 0, fits.stderr


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("--title", "t"), "--kind is required"),
        (("--kind", "info"), "--title is required"),
        (("--kind", "info", "--title", "t", "--color", "red"), "unexpected argument"),
        (("--kind", "info", "--title", "t", "--attach"), "--attach needs a value"),
        (
            ("--kind", "info", "--title", "t", "--attach", "a.pdf", "--primary", "b.png"),
            "must be one of the --attach paths",
        ),
        (
            ("--kind", "info", "--title", "t", "--passive", "--delivery", "alert"),
            "disagree",
        ),
        (("--kind", "info", "--title", "t", "--details-file", "nope.md"), "cannot read"),
    ],
)
def test_usage_errors_exit_two_and_send_nothing(shims, loopback, home, args, message) -> None:
    _doc(home, "a.pdf")
    done = shims("forge-notify", *args)
    assert done.returncode == 2, done.stderr
    assert message in done.stderr
    assert loopback.requests == []


def test_a_missing_attachment_stages_nothing(shims, loopback, home) -> None:
    _doc(home, "a.pdf")
    done = shims(
        "forge-notify", "--kind", "info", "--title", "t", "--attach", "a.pdf", "--attach", "b.pdf"
    )
    assert done.returncode == 1
    printed = json.loads(done.stdout)
    assert printed["stage"] == "attach" and printed["attach"] == "b.pdf"
    assert printed["error"]["code"] == "file_not_found"
    assert loopback.requests == []


def test_a_tmp_attachment_reports_the_brokers_refusal(shims, loopback, tmp_path) -> None:
    """The broker refuses /tmp (here: a path outside its roots) with present-file's message."""
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"%PDF")
    message = (
        "path is outside the session roots: present-file accepts files under the session "
        "workspace (/w) or home (/h). Copy scratch files there first, e.g. mkdir -p ~/tmp && "
        "cp /tmp/report.pdf ~/tmp/ (/tmp is outside both, on macOS and Linux)."
    )
    loopback.present_replies = [
        (400, {"detail": {"code": "path_outside_roots", "message": message}})
    ]
    done = shims("forge-notify", "--kind", "info", "--title", "t", "--attach", str(outside))
    assert done.returncode == 1
    printed = json.loads(done.stdout)
    assert printed["stage"] == "attach" and printed["index"] == 0
    assert printed["error"] == {"status": 400, "code": "path_outside_roots", "detail": message}
    assert message in done.stderr
    assert loopback.to(NOTIFY_TOOL_PATH) == []


@pytest.mark.parametrize(
    ("status", "code"),
    [(413, "file_too_large"), (507, "path_outside_roots")],
)
def test_a_staging_refusal_is_coded(shims, loopback, home, status, code) -> None:
    _doc(home, "a.pdf")
    loopback.present_replies = [(status, {"detail": {"code": code, "message": "why"}})]
    done = shims("forge-notify", "--kind", "info", "--title", "t", "--attach", "a.pdf")
    assert done.returncode == 1
    assert json.loads(done.stdout)["error"] == {"status": status, "code": code, "detail": "why"}
    assert f"HTTP {status} {code}: why" in done.stderr


def test_a_full_store_while_staging_sends_the_notification_text_only(shims, loopback, home) -> None:
    """LEX-3065 r2 item 1: forge-notify --attach on a full store sends the notification
    text-only through the broker (no file, the note, attachments_error_code)."""
    _doc(home, "a.pdf")
    _doc(home, "b.png")
    loopback.present_replies = [
        (200, {"file_id": _file_id(1), "name": "a.pdf", "size": 3, "mime": "application/pdf"}),
        (507, {"detail": {"code": "storage_full", "message": "raise max_total_bytes"}}),
    ]
    done = shims(
        "forge-notify",
        *("--kind", "milestone", "--title", "Q3", "--body", "Read me"),
        *("--attach", "a.pdf", "--attach", "b.png", "--idempotency-key", "q3-full"),
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["attachments_error_code"] == "storage_full"
    assert "do not send it again" in done.stderr
    assert loopback.to(NOTIFY_TOOL_PATH) == []
    [sent] = loopback.to(NOTIFY_STORAGE_FULL_PATH)
    assert sent["authorization"] == f"Bearer {TOKEN}"
    assert sent["body"]["detail"] == "raise max_total_bytes"
    assert sent["body"]["arguments"] == {
        "kind": "milestone",
        "title": "Q3",
        "body": "Read me",
        "idempotency_key": "q3-full",
    }


def test_present_file_notify_on_a_full_store_sends_text_only(shims, loopback, home) -> None:
    _doc(home, "digest.md")
    loopback.present_replies = [(507, {"detail": "raise presented_files.max_total_bytes"})]
    done = shims("present-file", "digest.md", "--notify", "Digest ready", "--summary", "3 items")
    assert done.returncode == 0, done.stderr
    printed = json.loads(done.stdout)
    assert printed["presented"] is False
    assert printed["notification"]["attachments_error_code"] == "storage_full"
    assert "was NOT presented" in done.stderr
    [sent] = loopback.to(NOTIFY_STORAGE_FULL_PATH)
    assert sent["body"] == {
        "arguments": {"title": "Digest ready", "body": "3 items", "kind": "milestone"},
        "detail": "raise presented_files.max_total_bytes",
    }


def test_present_file_notify_reports_a_failed_text_only_send(shims, loopback, home) -> None:
    _doc(home, "digest.md")
    loopback.present_replies = [(507, {"detail": "full"})]
    loopback.notify_reply = _tool_error("no log", {"status": 503, "code": None})
    done = shims("present-file", "digest.md", "--notify", "Digest ready")
    assert done.returncode == 1
    assert json.loads(done.stdout)["notification"]["status"] == "error"
    assert "the notification was NOT sent" in done.stderr


def test_present_file_without_notify_on_a_full_store_fails_as_before(shims, loopback, home) -> None:
    _doc(home, "digest.md")
    loopback.present_replies = [(507, {"detail": "raise presented_files.max_total_bytes"})]
    done = shims("present-file", "digest.md")
    assert done.returncode == 1
    assert "max_total_bytes" in done.stderr
    assert loopback.to(NOTIFY_STORAGE_FULL_PATH) == []


@pytest.mark.parametrize(
    "error",
    [
        {"status": 413, "code": "attachment_too_large", "detail": "attachments[1] (b.png) is …"},
        {"status": 507, "code": "storage_full", "detail": "storage_full: raise …"},
        {
            "status": 422,
            "code": "validation",
            "fields": [{"field": "stream", "message": "String should match pattern"}],
        },
    ],
)
def test_a_forge_refusal_exits_one_with_its_code(shims, loopback, error) -> None:
    loopback.notify_reply = _tool_error("notify failed: …", error)
    done = shims("forge-notify", "--kind", "info", "--title", "t", "--stream", "reports")
    assert done.returncode == 1
    printed = json.loads(done.stdout)
    assert printed["status"] == "error" and printed["stage"] == "notify"
    assert printed["error"]["status"] == error["status"]
    assert printed["error"]["code"] == error["code"]
    assert f"HTTP {error['status']} {error['code']}" in done.stderr
    if "fields" in error:
        assert "stream: String should match pattern" in done.stderr


def test_a_broker_http_error_on_notify_is_reported(shims, loopback) -> None:
    loopback.notify_reply = (404, {"detail": "the forge MCP is disabled for this session"})
    done = shims("forge-notify", "--kind", "info", "--title", "t")
    assert done.returncode == 1
    assert json.loads(done.stdout)["error"]["status"] == 404
    assert "the forge MCP is disabled" in done.stderr


def test_lint_warnings_go_to_standard_error(shims, loopback) -> None:
    result = {"notification_id": NID, "state": "committed", "attachments": []}
    result["warnings"] = ["decision without an ask was recorded as info"]
    loopback.notify_reply = (
        200,
        {
            "content": [{"type": "text", "text": "{}"}],
            "structuredContent": result,
            "isError": False,
        },
    )
    done = shims("forge-notify", "--kind", "decision", "--title", "Pick one?")
    assert done.returncode == 0
    assert "warning: decision without an ask" in done.stderr
    assert json.loads(done.stdout)["notification_id"] == NID


def test_not_available_without_the_broker(shims, loopback) -> None:
    done = shims("forge-notify", "--kind", "info", "--title", "t", environ={})
    assert done.returncode == 3 and "not available" in done.stderr
    env = {k: v for k, v in shims.env.items() if k != FORGE_NOTIFY_TIMEOUT_ENV}
    done = shims("forge-notify", "--kind", "info", "--title", "t", environ=env)
    assert done.returncode == 3 and FORGE_NOTIFY_TIMEOUT_ENV in done.stderr
    assert loopback.requests == []


# --------------------------------------------------------------------------- r1 fixes


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("r.md", "--notify", "--summary", "x"), "--notify needs a value"),
        (("r.md", "--notify", "Done", "--summary", "--stream", "digest"), "--summary needs a"),
        (("r.md", "--notify", "Done", "--private=yes"), "unexpected option '--private=yes'"),
        (("r.md", "--notify", "Done", "--sumary", "x"), "unexpected option '--sumary'"),
        (("r.md", "other.md", "--notify", "Done"), "one file at a time"),
        (("r.md", "--notify", "Done", "--stream", "Digest"), "--stream must be [a-z0-9-]"),
        (("r.md", "--notify", "x" * (MAX_TITLE_CHARS + 1)), f"at most {MAX_TITLE_CHARS}"),
    ],
)
def test_with_notify_a_bad_call_presents_nothing(shims, loopback, home, args, message) -> None:
    """r1 L1 + M2: a flag never swallows the next one, and the notify is checked first."""
    _doc(home, "r.md")
    _doc(home, "other.md")
    done = shims("present-file", *args)
    assert done.returncode == 2, done.stderr
    assert message in done.stderr
    assert loopback.requests == []


def test_with_notify_a_value_may_start_with_dashes_when_inline(shims, loopback, home) -> None:
    _doc(home, "r.md")
    done = shims("present-file", "r.md", "--notify", "Done", "--summary=--all green--")
    assert done.returncode == 0, done.stderr
    assert loopback.to(NOTIFY_TOOL_PATH)[0]["body"]["body"] == "--all green--"


def test_with_notify_a_file_over_the_attachment_limit_is_not_presented(
    shims, loopback, home
) -> None:
    big = home / "big.bin"
    with big.open("wb") as handle:
        handle.truncate(MAX_ATTACHMENT_BYTES + 1)
    done = shims("present-file", "big.bin", "--notify", "Done")
    assert done.returncode == 2
    assert f"at most {MAX_ATTACHMENT_BYTES} bytes" in done.stderr
    assert loopback.requests == []


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (("--stream", "Digest"), "--stream must be [a-z0-9-]"),
        (("--kind", "reply_ready"), "--kind must be one of"),
        (("--severity", "loud"), "--severity must be one of"),
        (("--delivery", "shout"), "--delivery must be one of"),
        (("--title", "x" * (MAX_TITLE_CHARS + 1)), f"at most {MAX_TITLE_CHARS}"),
        (("--body", "x" * 5000), "at most 4000"),
        (("--idempotency-key", "has space"), "--idempotency-key must be"),
        (("--attach-file-id", "pf_nope"), "not a presented file id"),
        (("--supersedes=",), "--supersedes needs a correlation id"),
    ],
)
def test_forge_notify_checks_everything_before_staging(
    shims, loopback, home, extra, message
) -> None:
    """r1 M2: what the notify tool would refuse is refused before any upload."""
    _doc(home, "a.pdf")
    base = ["--kind", "info", "--title", "t", "--attach", "a.pdf"]
    if extra[0] in ("--kind", "--title"):  # replaces the base value
        base[base.index(extra[0]) + 1] = extra[1]
        extra = ()
    done = shims("forge-notify", *base, *extra)
    assert done.returncode == 2, done.stderr
    assert message in done.stderr and "nothing was staged or sent" in done.stderr
    assert loopback.requests == []


def test_too_many_attachments_stage_nothing(shims, loopback, home) -> None:
    attach = []
    for n in range(MAX_ATTACHMENTS + 1):
        _doc(home, f"f{n}.md")
        attach += ["--attach", f"f{n}.md"]
    done = shims("forge-notify", "--kind", "info", "--title", "t", *attach)
    assert done.returncode == 2
    assert f"at most {MAX_ATTACHMENTS} attachments" in done.stderr
    assert loopback.requests == []


def test_files_over_the_limits_stage_nothing(shims, loopback, home) -> None:
    big = home / "big.bin"
    with big.open("wb") as handle:
        handle.truncate(MAX_ATTACHMENT_BYTES + 1)
    done = shims("forge-notify", "--kind", "info", "--title", "t", "--attach", "big.bin")
    assert done.returncode == 2 and "one attachment may be at most" in done.stderr
    halves = []
    for n in range(3):
        part = home / f"part{n}.bin"
        with part.open("wb") as handle:
            handle.truncate(MAX_ATTACHMENT_BYTES)
        halves += ["--attach", part.name]
    done = shims("forge-notify", "--kind", "info", "--title", "t", *halves)
    assert done.returncode == 2 and "add up to" in done.stderr
    assert loopback.requests == []


def test_a_refused_notify_lists_the_staged_copies(shims, loopback, home) -> None:
    """r1 M2: a refusal after staging names every copy it left, to reuse."""
    _doc(home, "a.pdf")
    _doc(home, "b.png")
    error = {"status": 507, "code": "storage_full", "detail": "full"}
    loopback.notify_reply = _tool_error("notify failed: …", error)
    done = shims(
        "forge-notify", "--kind", "info", "--title", "t", "--attach", "a.pdf", "--attach", "b.png"
    )
    assert done.returncode == 1
    printed = json.loads(done.stdout)
    assert printed["staged"] == [
        {"attach": "a.pdf", "file_id": _file_id(1)},
        {"attach": "b.png", "file_id": _file_id(2)},
    ]
    assert f"{_file_id(1)} (a.pdf), {_file_id(2)} (b.png)" in done.stderr
    assert "--attach-file-id" in done.stderr


def test_a_refused_second_stage_lists_the_first(shims, loopback, home) -> None:
    _doc(home, "a.pdf")
    _doc(home, "b.png")
    loopback.present_replies = [
        (200, {"file_id": _file_id(1), "name": "a.pdf", "size": 3, "mime": "application/pdf"}),
        (413, {"detail": {"code": "file_too_large", "message": "big"}}),
    ]
    done = shims(
        "forge-notify", "--kind", "info", "--title", "t", "--attach", "a.pdf", "--attach", "b.png"
    )
    assert done.returncode == 1
    printed = json.loads(done.stdout)
    assert printed["stage"] == "attach" and printed["attach"] == "b.png"
    assert printed["staged"] == [{"attach": "a.pdf", "file_id": _file_id(1)}]
    assert loopback.to(NOTIFY_TOOL_PATH) == []


def test_attach_file_id_carries_a_staged_file_without_a_copy(shims, loopback, home) -> None:
    _doc(home, "chart.png")
    presented = _file_id(9)
    done = shims(
        "forge-notify",
        *("--kind", "milestone", "--title", "Q3"),
        *("--attach", "chart.png", "--attach-file-id", presented, "--primary", presented),
    )
    assert done.returncode == 0, done.stderr
    assert len(loopback.to(PRESENT)) == 1  # only chart.png is staged
    [notify] = loopback.to(NOTIFY_TOOL_PATH)
    assert notify["body"]["attachments"] == [
        {"file_id": _file_id(1), "role": "supporting"},
        {"file_id": presented, "role": "primary"},
    ]


def test_a_flag_never_takes_the_next_flag_as_its_value(shims, loopback) -> None:
    done = shims("forge-notify", "--kind", "info", "--title", "--body", "x")
    assert done.returncode == 2 and "--title needs a value" in done.stderr
    assert loopback.requests == []


# --------------------------------------------------------------------------- r2 fixes


def test_the_remedy_line_sends_the_same_notification(shims, loopback, home) -> None:
    """r2 C/D: every field survives the suggested forge-notify, a "--" title included."""
    _doc(home, "letter.pdf", b"%PDF")
    error = {"status": 503, "code": None, "detail": "Forge is unreachable"}
    loopback.notify_reply = _tool_error("notify failed: …", error)
    done = shims(
        "present-file",
        "letter.pdf",
        "--notify=--salary letter's ready",
        "--summary",
        'Signed; "final" $HOME copy',
        "--private",
        "--passive",
        "--stream",
        "hr",
        "--correlation-id",
        "letter-2026",
        "--supersedes",
        "letter-draft",
    )
    assert done.returncode == 1
    [original] = loopback.to(NOTIFY_TOOL_PATH)
    line = done.stderr.split("run: ", 1)[1].split(" (do not present", 1)[0]
    words = shlex.split(line)
    assert words[0] == "forge-notify"

    loopback.notify_reply = None
    loopback.requests.clear()
    again = shims(*words)
    assert again.returncode == 0, again.stderr
    [resent] = loopback.to(NOTIFY_TOOL_PATH)
    assert loopback.to(PRESENT) == []  # the presented copy is reused, not staged again
    assert resent["body"] == original["body"]
    assert resent["body"]["title"] == "--salary letter's ready"
    assert resent["body"]["sensitivity"] == "private"
    assert resent["body"]["supersedes"] == "letter-draft"


def test_a_stored_key_with_rebuilt_files_prints_the_duplicate(shims, loopback, home) -> None:
    """r2 B: the broker says the key's notification is already on Forge: exit 0, no send."""
    _doc(home, "a.pdf")
    _doc(home, "b.png")
    duplicate = {"notification_id": NID, "state": "duplicate", "attachments": []}
    loopback.present_replies = [(200, {"duplicate": duplicate})]
    done = shims(
        "forge-notify",
        *("--kind", "info", "--title", "t", "--idempotency-key", "daily"),
        *("--attach", "a.pdf", "--attach", "b.png"),
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == duplicate
    assert len(loopback.to(PRESENT)) == 1
    assert loopback.to(NOTIFY_TOOL_PATH) == []
