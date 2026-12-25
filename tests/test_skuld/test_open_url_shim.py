"""The ``open-url`` PATH shim (LEX-3033): its requests, its output and its exit codes.

The installed script runs as a real process against a fake broker loopback that answers
like ``/api/open-url``; it must send the token from the file, never print it, and map
the outcome to the contract's exit codes (0 opened, 3 declined, 4 expired or the wait
ran out, 2 refused, 1 other).
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from skuld.transports.session_tools import BROKER_TOKEN_FILE_ENV, OPEN_URL_URL_ENV
from skuld.transports.tool_shims import ensure_codex_tool_shims

RID = "ou_" + "a" * 32
TOKEN = "loopback-secret-value"


class FakeLoopback:
    """Answers POST /api/open-url and GET /api/open-url/{id}[?wait=N] with set replies."""

    def __init__(self) -> None:
        self.create: tuple[int, dict[str, Any]] = (
            200,
            {
                "request_id": RID,
                "status": "pending",
                "display_host": "example.com",
                "expires_at": "2026-12-07T12:10:00Z",
                "notified": True,
                "default_wait_seconds": 90,
            },
        )
        self.state: tuple[int, dict[str, Any]] = (200, {"request_id": RID, "status": "pending"})
        #: When set, GETs answer these in turn (the last repeats), instead of ``state``.
        self.states: list[tuple[int, dict[str, Any]]] = []
        #: How long a GET holds before it answers (a broker-side wait).
        self.hold_seconds = 0.0
        self.requests: list[dict[str, Any]] = []
        loopback = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return

            def _send(self, reply: tuple[int, dict[str, Any]]) -> None:
                data = json.dumps(reply[1]).encode()
                self.send_response(reply[0])
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _record(self, body: Any) -> None:
                loopback.requests.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "authorization": self.headers.get("authorization"),
                        "body": body,
                    }
                )

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("content-length") or 0)
                self._record(json.loads(self.rfile.read(length) or b"{}"))
                self._send(loopback.create)

            def do_GET(self) -> None:  # noqa: N802
                self._record(None)
                if loopback.hold_seconds:
                    time.sleep(loopback.hold_seconds)
                if len(loopback.states) > 1:
                    self._send(loopback.states.pop(0))
                    return
                if loopback.states:
                    self._send(loopback.states[0])
                    return
                self._send(loopback.state)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/api/open-url"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def loopback() -> Iterator[FakeLoopback]:
    fake = FakeLoopback()
    try:
        yield fake
    finally:
        fake.server.shutdown()
        fake.server.server_close()


@pytest.fixture
def shim(tmp_path, loopback):
    token_file = tmp_path / "token"
    token_file.write_text(TOKEN + "\n")
    token_file.chmod(0o600)
    bin_dir, env = ensure_codex_tool_shims(
        str(tmp_path / "ws"),
        session_env={OPEN_URL_URL_ENV: loopback.url, BROKER_TOKEN_FILE_ENV: str(token_file)},
    )

    def run(*args: str, environ: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(bin_dir / "open-url"), *args],
            env={"PATH": "/usr/bin:/bin", **(env if environ is None else environ)},
            capture_output=True,
            text=True,
            timeout=60,
        )

    return run


def test_the_shim_is_installed_executable(tmp_path):
    bin_dir, _ = ensure_codex_tool_shims(str(tmp_path / "ws"))
    assert bin_dir is not None
    script = bin_dir / "open-url"
    assert script.is_file() and script.stat().st_mode & 0o111
    assert script.read_text().startswith("#!/usr/bin/env python3")


def test_without_wait_it_prints_the_request_and_exits_zero(shim, loopback):
    done = shim("https://example.com/x", "--reason", "Look at this", "--ttl", "120")
    assert done.returncode == 0, done.stderr
    printed = json.loads(done.stdout)
    assert printed == {
        "request_id": RID,
        "status": "pending",
        "expires_at": "2026-12-07T12:10:00Z",
    }
    (sent,) = loopback.requests
    assert sent["method"] == "POST" and sent["path"] == "/api/open-url"
    assert sent["body"] == {"url": "https://example.com/x", "reason": "Look at this", "ttl": 120}
    assert sent["authorization"] == f"Bearer {TOKEN}"
    assert TOKEN not in done.stdout + done.stderr


@pytest.mark.parametrize(
    ("state", "code"),
    [
        ({"status": "opened", "device": "iphone", "resolved_at": "2026-12-07T12:01:00Z"}, 0),
        ({"status": "declined", "device": "mac"}, 3),
        ({"status": "expired"}, 4),
    ],
)
def test_wait_maps_the_outcome_to_the_exit_code(shim, loopback, state, code):
    loopback.state = (200, {"request_id": RID, **state})
    done = shim("https://example.com/x", "--wait", "45")
    assert done.returncode == code, done.stderr
    assert json.loads(done.stdout)["status"] == state["status"]
    get = loopback.requests[-1]
    assert get["method"] == "GET"
    assert urlsplit(get["path"]).path == f"/api/open-url/{RID}"
    assert parse_qs(urlsplit(get["path"]).query) == {"wait": ["45"]}


def test_a_wait_that_runs_out_exits_four(shim, loopback):
    loopback.state = (200, {"request_id": RID, "status": "pending"})
    done = shim("https://example.com/x", "--wait", "1")
    assert done.returncode == 4, done.stderr
    assert json.loads(done.stdout)["status"] == "pending"
    assert "ended before the user answered" in done.stderr


def test_wait_polls_again_until_an_answer(shim, loopback):
    """r1 M3: the broker answers each poll within a few seconds; the shim keeps polling."""
    loopback.states = [
        (200, {"request_id": RID, "status": "pending"}),
        (200, {"request_id": RID, "status": "pending"}),
        (200, {"request_id": RID, "status": "opened", "device": "mac"}),
    ]
    done = shim("https://example.com/x", "--wait", "60")
    assert done.returncode == 0, done.stderr
    gets = [r for r in loopback.requests if r["method"] == "GET"]
    assert len(gets) == 3
    waits = [int(parse_qs(urlsplit(g["path"]).query)["wait"][0]) for g in gets]
    assert waits[0] == 60 and all(0 < w <= 60 for w in waits)


def test_wait_prints_the_request_id_on_stderr_before_it_waits(shim, loopback):
    """r1 M4: an agent whose tool stops the wait still has the id for --status."""
    loopback.state = (200, {"request_id": RID, "status": "opened", "device": "mac"})
    done = shim("https://example.com/x", "--wait", "5")
    first = done.stderr.splitlines()[0]
    assert json.loads(first) == {"request_id": RID, "expires_at": "2026-12-07T12:10:00Z"}
    assert f"open-url --status {RID}" in done.stderr.splitlines()[1]


def test_the_early_id_line_arrives_while_the_shim_still_waits(tmp_path, loopback):
    """r1 M4: the id line is flushed at once, not when the process ends."""
    token_file = tmp_path / "token"
    token_file.write_text(TOKEN)
    bin_dir, env = ensure_codex_tool_shims(
        str(tmp_path / "ws"),
        session_env={OPEN_URL_URL_ENV: loopback.url, BROKER_TOKEN_FILE_ENV: str(token_file)},
    )
    loopback.state = (200, {"request_id": RID, "status": "pending"})
    loopback.hold_seconds = 3.0
    proc = subprocess.Popen(
        [str(bin_dir / "open-url"), "https://example.com/x", "--wait", "3"],
        env={"PATH": "/usr/bin:/bin", **env},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        line = proc.stderr.readline()
        assert proc.poll() is None  # still waiting
        assert json.loads(line)["request_id"] == RID
    finally:
        proc.kill()
        proc.communicate()


def test_wait_without_seconds_uses_the_brokers_default(shim, loopback):
    loopback.state = (200, {"request_id": RID, "status": "opened", "device": "mac"})
    done = shim("--wait", "https://example.com/x")
    assert done.returncode == 0, done.stderr
    assert parse_qs(urlsplit(loopback.requests[-1]["path"]).query) == {"wait": ["90"]}
    assert "on mac" in done.stderr


def test_a_refused_url_exits_two_with_its_code(shim, loopback):
    loopback.create = (400, {"detail": "only http and https URLs can be opened", "code": "scheme"})
    done = shim("ftp://example.com/")
    assert done.returncode == 2
    assert "refused (scheme)" in done.stderr
    assert json.loads(done.stdout) == {
        "status": "refused",
        "code": "scheme",
        "detail": "refused (scheme): only http and https URLs can be opened",
    }


def test_usage_errors_exit_two(shim):
    usage = shim()
    assert usage.returncode == 2
    assert json.loads(usage.stdout)["code"] == "usage"  # r1 L4: always one JSON line
    assert shim("--ttl", "abc", "https://example.com/").returncode == 2
    assert shim("https://a.example/", "https://b.example/").returncode == 2
    assert shim("--bogus", "https://example.com/").returncode == 2
    assert shim("--status", RID, "https://example.com/").returncode == 2


def test_status_reads_a_request(shim, loopback):
    loopback.state = (200, {"request_id": RID, "status": "declined", "device": "ipad"})
    done = shim("--status", RID)
    assert done.returncode == 3
    assert json.loads(done.stdout)["device"] == "ipad"
    assert loopback.requests[-1]["path"] == f"/api/open-url/{RID}"
    loopback.state = (404, {"detail": "unknown open-url request"})
    assert shim("--status", RID).returncode == 1


def test_other_failures_exit_one(shim, loopback, tmp_path):
    loopback.create = (500, {"detail": "boom"})
    failed = shim("https://example.com/")
    assert failed.returncode == 1
    assert json.loads(failed.stdout) == {"status": "error", "detail": "HTTP 500: boom"}
    unavailable = shim("https://example.com/", environ={})
    assert unavailable.returncode == 1 and "not available" in unavailable.stderr
    assert json.loads(unavailable.stdout)["status"] == "error"
    missing_token = shim(
        "https://example.com/",
        environ={OPEN_URL_URL_ENV: loopback.url, BROKER_TOKEN_FILE_ENV: str(tmp_path / "none")},
    )
    assert missing_token.returncode == 1 and "broker token" in missing_token.stderr


def test_the_session_env_and_prompt_offer_open_url():
    from skuld.transports.session_tools import OPEN_URL_INSTRUCTION, capability_instructions

    text = capability_instructions(forge_mcp_server=None)
    assert OPEN_URL_INSTRUCTION in text
    assert "open-url <https-url> --reason" in text
    assert "never put secrets" in text
    assert (
        Path(__file__).resolve().parents[2].joinpath(".claude/skills/open-url/SKILL.md").is_file()
    )
