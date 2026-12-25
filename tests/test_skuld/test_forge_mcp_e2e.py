"""Process-level proof: agent-side stdio MCP → real broker process → durable log → Forge.

A real ``python -m skuld`` broker starts against a fake Forge (log head, log append,
session read). The real ``python -m skuld.forge_mcp`` stdio server is spawned the
way an agent CLI spawns it (the exact command the broker injects) and speaks MCP
JSON-RPC to it. ``notify`` must land in Forge's durable log as the shared-contract
notification turn and come back ``committed``.

Marked ``integration`` like the other Forge process suites (deselected by default):
``uv run pytest -m integration tests/test_skuld/test_forge_mcp_e2e.py -rs``.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from niuu.domain.notifications import STORAGE_FULL_NOTE, draft_from_log_payload

pytestmark = pytest.mark.integration

SESSION_ID = str(uuid.uuid4())
SRC = Path(__file__).resolve().parents[2] / "src"
BOOT_TIMEOUT_S = 60.0


class FakeForge:
    """Just enough of /api/v1/forge for a broker's durable log and the MCP reads."""

    def __init__(self) -> None:
        self.logged: list[dict[str, Any]] = []
        self.described: list[tuple[str | None, dict[str, Any]]] = []
        self.icons: list[tuple[str | None, bytes | None]] = []
        #: Durable presented-file copies (file_id -> bytes) and attachment checks (LEX-3058).
        self.presented: dict[str, bytes] = {}
        self.staged: list[list[dict[str, Any]]] = []
        #: When set, the attachment check answers this (status, body) instead.
        self.stage_refusal: tuple[int, dict[str, Any]] | None = None
        #: When set, a durable presented-file upload answers this (status, body) (LEX-3065).
        self.upload_refusal: tuple[int, dict[str, Any]] | None = None
        self.lock = threading.Lock()
        forge = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return

            def _send(self, status: int, body: Any) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802
                base = f"/api/v1/forge/sessions/{SESSION_ID}"
                if self.path == f"{base}/log/head":
                    self._send(200, {"latest_seq": 0})
                elif self.path.split("?")[0] == base:
                    self._send(
                        200,
                        {
                            "id": SESSION_ID,
                            "instance_id": "e2e-node",
                            "coordination": {"project_id": "proj-e2e"},
                        },
                    )
                else:
                    self._send(404, {"detail": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if self.path == f"/api/v1/forge/sessions/{SESSION_ID}/log":
                    with forge.lock:
                        forge.logged.extend(body["entries"])
                    seqs = [entry["seq"] for entry in body["entries"]]
                    self._send(201, {"submitted": len(seqs), "latest_seq": max(seqs)})
                    return
                if self.path == f"/api/v1/forge/sessions/{SESSION_ID}/notifications/attachments":
                    refs = body["attachments"]
                    with forge.lock:
                        forge.staged.append(refs)
                        refusal = forge.stage_refusal
                        missing = [
                            r["file_id"] for r in refs if r["file_id"] not in forge.presented
                        ]
                    if refusal is not None:
                        self._send(*refusal)
                        return
                    if missing:
                        self._send(
                            404,
                            {"detail": {"code": "attachment_not_found", "message": str(missing)}},
                        )
                        return
                    self._send(
                        200,
                        {
                            "enabled": True,
                            "attachments": [
                                {
                                    "index": index,
                                    "file_id": ref["file_id"],
                                    "role": ref["role"],
                                    "label": ref.get("label"),
                                    "alt": ref.get("alt"),
                                    "kind": "pdf",
                                    "mime": "application/pdf",
                                    "size": len(forge.presented[ref["file_id"]]),
                                    "sha256": "a" * 64,
                                    "state": "ready",
                                }
                                for index, ref in enumerate(refs)
                            ],
                        },
                    )
                    return
                self._send(200, {})

            def do_DELETE(self) -> None:  # noqa: N802
                if self.path != f"/api/v1/forge/sessions/{SESSION_ID}/icon":
                    self._send(404, {"detail": "not found"})
                    return
                with forge.lock:
                    forge.icons.append((self.headers.get("authorization"), None))
                self.send_response(204)
                self.end_headers()

            def do_PUT(self) -> None:  # noqa: N802
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length)
                if self.path == f"/api/v1/forge/sessions/{SESSION_ID}/icon":
                    with forge.lock:
                        forge.icons.append((self.headers.get("authorization"), raw))
                    self._send(200, {"icon_etag": "e" * 64, "size": 512})
                    return
                presented = f"/api/v1/forge/sessions/{SESSION_ID}/files/presented/"
                if self.path.startswith(presented):
                    file_id = self.path.removeprefix(presented)
                    with forge.lock:
                        refusal = forge.upload_refusal
                        if refusal is None:
                            forge.presented[file_id] = raw
                    if refusal is not None:
                        self._send(*refusal)
                        return
                    self._send(200, {"file_id": file_id, "url": f"{presented}{file_id}"})
                    return
                body = json.loads(raw or b"{}")
                if self.path != f"/api/v1/forge/sessions/{SESSION_ID}/description":
                    self._send(404, {"detail": "not found"})
                    return
                with forge.lock:
                    forge.described.append((self.headers.get("authorization"), body))
                stamp = "2026-10-16T12:00:00+00:00"
                self._send(
                    200,
                    {
                        "id": SESSION_ID,
                        "short_description": body.get("short_description"),
                        "description": body.get("description"),
                        "short_description_updated_at": stamp,
                        "description_updated_at": stamp if "description" in body else None,
                    },
                )

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def notification_turns(self) -> list[dict[str, Any]]:
        with self.lock:
            return [e for e in self.logged if draft_from_log_payload(e["payload"]) is not None]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _clean_env() -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("SKULD__", "VOLUNDR", "FORGE_", "NIUU_")) and key != "PYTHONPATH"
    }
    env["PYTHONPATH"] = str(SRC)
    return env


@pytest.fixture
def forge() -> Iterator[FakeForge]:
    fake = FakeForge()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture
def broker(tmp_path: Path, forge: FakeForge) -> Iterator[dict[str, Any]]:
    port = _free_port()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime = tmp_path / "runtime"
    env = _clean_env()
    env.update(
        {
            "SKULD__SESSION__ID": SESSION_ID,
            "SKULD__SESSION__NAME": "mcp-e2e",
            "SKULD__SESSION__WORKSPACE_DIR": str(workspace),
            "SKULD__HOST": "127.0.0.1",
            "SKULD__PORT": str(port),
            "SKULD__VOLUNDR_API_URL": forge.url,
            "SKULD__TRANSPORT_ADAPTER": "skuld.transports.subprocess.SubprocessTransport",
            "SKULD__EVENT_LOG_FLUSH_INTERVAL_MS": "50",
            "SKULD__FORGE_MCP__RUNTIME_DIR": str(runtime),
            "SKULD__PRESENTED_FILES_DIR": str(tmp_path / "presented"),
            "SKULD__EXTERNAL_API_TOKEN": "svc-e2e-credential",
        }
    )
    log = (tmp_path / "broker.log").open("w")
    process = subprocess.Popen(
        [sys.executable, "-m", "skuld"],
        cwd=workspace,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    token_file = runtime / "forge-mcp.token"
    deadline = time.monotonic() + BOOT_TIMEOUT_S
    import urllib.request

    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise AssertionError((tmp_path / "broker.log").read_text())
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1):
                if token_file.exists():
                    break
        except OSError:
            pass
        time.sleep(0.1)
    else:
        process.kill()
        raise AssertionError("broker did not become healthy")
    try:
        yield {"port": port, "token_file": token_file, "env": env, "log": tmp_path / "broker.log"}
    finally:
        process.terminate()
        process.wait(timeout=30)
        log.close()


def _rpc(process: subprocess.Popen[bytes], request: dict[str, Any]) -> dict[str, Any]:
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(json.dumps(request).encode() + b"\n")
    process.stdin.flush()
    line = process.stdout.readline()
    assert line, "stdio server closed stdout"
    return json.loads(line)


@pytest.mark.parametrize("structured", [False, True], ids=["legacy", "structured-question"])
def test_notify_round_trips_through_the_real_broker(broker, forge, structured) -> None:
    from skuld.forge_mcp.integration import forge_mcp_command

    command = [
        *forge_mcp_command(),
        "--broker-url",
        f"http://127.0.0.1:{broker['port']}",
        "--token-file",
        str(broker["token_file"]),
        "--timeout",
        "30",
        "--max-concurrency",
        "2",
    ]
    ask = {
        "items": [
            {"id": "choice", "kind": "question", "text": "Proceed?", "options": [{"label": "Yes"}]},
            {"id": "access", "kind": "action", "text": "Grant the test account access."},
        ]
    }
    stdio = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_clean_env(),
    )
    try:
        init = _rpc(
            stdio,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {}},
            },
        )
        assert init["result"]["serverInfo"]["name"] == "forge"
        tools = _rpc(stdio, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = [tool["name"] for tool in tools["result"]["tools"]]
        assert {"notify", "environment", "list_sessions", "send_message"} <= set(names)

        env = _rpc(
            stdio,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "environment", "arguments": {}},
            },
        )["result"]
        assert env["isError"] is False
        assert env["structuredContent"]["session"]["id"] == SESSION_ID
        assert env["structuredContent"]["project_id"] == "proj-e2e"
        assert "svc-e2e-credential" not in json.dumps(env)

        notify = _rpc(
            stdio,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "notify",
                    "arguments": {
                        "kind": "attention" if structured else "milestone",
                        "title": "E2E milestone reached",
                        **({"question": True, "ask": ask} if structured else {}),
                    },
                },
            },
        )["result"]
        assert notify["isError"] is False, notify
        receipt = notify["structuredContent"]
        assert receipt["state"] == "committed"

        denied = _rpc(
            stdio,
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "send_message",
                    "arguments": {"session_id": str(uuid.uuid4()), "content": "hi"},
                },
            },
        )["result"]
        assert denied["isError"] is True and "'message' grant" in denied["content"][0]["text"]
    finally:
        stdio.stdin.close()
        stdio.wait(timeout=30)

    [entry] = forge.notification_turns()
    assert entry["seq"] == receipt["session_seq"]
    turn_id, draft = draft_from_log_payload(entry["payload"])
    assert turn_id == receipt["turn_id"] and draft.title == "E2E milestone reached"
    assert (draft.ask.wire() if draft.ask else None) == (ask if structured else None)

    # The loopback routes refuse callers without this start's secret.
    import urllib.error
    import urllib.request

    request = urllib.request.Request(
        f"http://127.0.0.1:{broker['port']}/api/forge-mcp/tools", method="GET"
    )
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        urllib.request.urlopen(request, timeout=5)
    assert excinfo.value.code == 401


def test_forge_describe_shim_and_tool_reach_forge_through_the_real_broker(
    broker, forge, tmp_path
) -> None:
    from skuld.forge_mcp.integration import forge_mcp_command
    from skuld.forge_mcp.routes import DESCRIBE_TOOL_PATH
    from skuld.transports.session_tools import BROKER_TOKEN_FILE_ENV, FORGE_DESCRIBE_URL_ENV
    from skuld.transports.tool_shims import ensure_codex_tool_shims

    bin_dir, env = ensure_codex_tool_shims(
        str(tmp_path / "agent-ws"),
        session_env={
            FORGE_DESCRIBE_URL_ENV: f"http://127.0.0.1:{broker['port']}{DESCRIBE_TOOL_PATH}",
            BROKER_TOKEN_FILE_ENV: str(broker["token_file"]),
        },
    )
    status = tmp_path / "status.md"
    status.write_text("## Status\n- shim works\n")
    shim = subprocess.run(
        [str(bin_dir / "forge-describe"), "--short", "Phase 2: tests", "--long-file", str(status)],
        env={"PATH": "/usr/bin:/bin", **env},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert shim.returncode == 0, shim.stderr
    printed = json.loads(shim.stdout)
    assert printed["session_id"] == SESSION_ID
    assert printed["short_description"] == "Phase 2: tests"
    authorization, body = forge.described[0]
    assert body == {
        "short_description": "Phase 2: tests",
        "description": "## Status\n- shim works\n",
    }
    # The broker's own credential authorizes the write, never the loopback secret.
    loopback_secret = broker["token_file"].read_text().strip()
    assert authorization and loopback_secret not in authorization

    stdio = subprocess.Popen(
        [
            *forge_mcp_command(),
            "--broker-url",
            f"http://127.0.0.1:{broker['port']}",
            "--token-file",
            str(broker["token_file"]),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_clean_env(),
    )
    try:
        _rpc(
            stdio,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {}},
            },
        )
        cleared = _rpc(
            stdio,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "describe_session",
                    "arguments": {"short_description": "Done: shipped", "description": None},
                },
            },
        )["result"]
    finally:
        stdio.terminate()
        stdio.wait(timeout=30)
    assert cleared["isError"] is False, cleared
    assert forge.described[1][1] == {"short_description": "Done: shipped", "description": None}

    unavailable = subprocess.run(
        [str(bin_dir / "forge-describe"), "--short", "x"],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert unavailable.returncode == 3 and "not available" in unavailable.stderr


def test_forge_icon_shim_reaches_forge_through_the_real_broker(broker, forge, tmp_path) -> None:
    from skuld.forge_mcp.routes import ICON_TOOL_PATH
    from skuld.transports.session_tools import BROKER_TOKEN_FILE_ENV, FORGE_ICON_URL_ENV
    from skuld.transports.tool_shims import ensure_codex_tool_shims

    bin_dir, env = ensure_codex_tool_shims(
        str(tmp_path / "agent-ws"),
        session_env={
            FORGE_ICON_URL_ENV: f"http://127.0.0.1:{broker['port']}{ICON_TOOL_PATH}",
            BROKER_TOKEN_FILE_ENV: str(broker["token_file"]),
        },
    )
    icon = tmp_path / "workspace" / "icon.png"
    icon.write_bytes(b"\x89PNG-icon-bytes")

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(bin_dir / "forge-icon"), *args],
            env={"PATH": "/usr/bin:/bin", **env},
            capture_output=True,
            text=True,
            timeout=60,
            cwd=tmp_path / "workspace",
        )

    stored = run("icon.png")
    assert stored.returncode == 0, stored.stderr
    assert json.loads(stored.stdout) == {
        "session_id": SESSION_ID,
        "icon_etag": "e" * 64,
        "size": 512,
    }
    authorization, body = forge.icons[0]
    assert body == b"\x89PNG-icon-bytes"
    # The broker's own credential authorizes the write, never the loopback secret.
    assert authorization and broker["token_file"].read_text().strip() not in authorization

    cleared = run("--clear")
    assert cleared.returncode == 0, cleared.stderr
    assert json.loads(cleared.stdout)["cleared"] is True
    assert forge.icons[1][1] is None

    # A file shown with present-file is read from the broker's staging copy by file_id.
    import urllib.request

    secret = broker["token_file"].read_text().strip()

    def post(path: str, body: dict[str, Any]) -> dict[str, Any]:
        request = urllib.request.Request(
            f"http://127.0.0.1:{broker['port']}{path}",
            data=json.dumps(body).encode(),
            headers={"content-type": "application/json", "authorization": f"Bearer {secret}"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read())

    presented = post("/api/present-file", {"path": str(icon)})
    via_file_id = post(ICON_TOOL_PATH, {"file_id": presented["file_id"]})
    assert via_file_id["isError"] is False, via_file_id
    assert forge.icons[2][1] == b"\x89PNG-icon-bytes"
    unknown = post(ICON_TOOL_PATH, {"file_id": "pf_" + "0" * 32})
    assert unknown["isError"] is True and "no presented file" in unknown["content"][0]["text"]

    outside = run("/etc/hostname")
    assert outside.returncode == 1
    assert "outside the session roots" in outside.stderr
    missing = run(str(tmp_path / "workspace" / "absent.png"))
    assert missing.returncode == 1 and "no such file" in missing.stderr
    assert len(forge.icons) == 3


def test_open_url_round_trips_through_the_real_broker(broker, forge, tmp_path) -> None:
    """LEX-3033: the shim's --wait returns 0 once the app's result reaches the broker, and
    the card, its attention notice and its result all land in Forge's durable log."""
    import urllib.request

    from skuld.transports.session_tools import BROKER_TOKEN_FILE_ENV, OPEN_URL_URL_ENV
    from skuld.transports.tool_shims import ensure_codex_tool_shims

    base = f"http://127.0.0.1:{broker['port']}/api/open-url"
    bin_dir, env = ensure_codex_tool_shims(
        str(tmp_path / "agent-ws"),
        session_env={OPEN_URL_URL_ENV: base, BROKER_TOKEN_FILE_ENV: str(broker["token_file"])},
    )
    shim = subprocess.Popen(
        [
            str(bin_dir / "open-url"),
            "https://example.com/cb?code=E2ESECRET#frag",
            "--reason",
            "LEX-3033 e2e",
            "--wait",
            "60",
        ],
        env={"PATH": "/usr/bin:/bin", **env},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    def logged_turns() -> list[dict[str, Any]]:
        with forge.lock:
            return [e["payload"]["turn"] for e in forge.logged if "turn" in e.get("payload", {})]

    deadline = time.monotonic() + 30
    card = None
    while time.monotonic() < deadline and card is None:
        card = next(
            (
                part
                for turn in logged_turns()
                for part in turn.get("parts", [])
                if part.get("name") == "open_url"
            ),
            None,
        )
        time.sleep(0.1)
    assert card is not None, "the open_url card never reached Forge's durable log"
    request_id = card["id"]
    assert card["input"]["url"] == "https://example.com/cb?code=E2ESECRET#frag"
    assert card["input"]["session_name"] == "mcp-e2e"
    notices = [found[1] for found in map(draft_from_log_payload, forge_payloads(forge)) if found]
    assert any(
        n.kind == "attention" and n.title == "mcp-e2e wants to open example.com" for n in notices
    )

    # Forge's proxy POSTs the app's result to the broker (owner role stamped).
    result = urllib.request.Request(
        f"{base}/{request_id}/result",
        data=json.dumps({"outcome": "opened", "device": "mac", "device_name": "Mac mini"}).encode(),
        headers={"content-type": "application/json", "x-niuu-room-role": "owner"},
        method="POST",
    )
    with urllib.request.urlopen(result, timeout=10) as answer:
        assert json.loads(answer.read())["status"] == "opened"

    out, err = shim.communicate(timeout=60)
    assert shim.returncode == 0, err
    assert json.loads(out)["device"] == "mac"

    deadline = time.monotonic() + 30
    resolved: list[dict[str, Any]] = []
    while time.monotonic() < deadline and not resolved:
        resolved = [
            json.loads(part["content"])
            for turn in logged_turns()
            for part in turn.get("parts", [])
            if part.get("type") == "tool_result" and part.get("tool_use_id") == request_id
        ]
        time.sleep(0.1)
    assert [r["status"] for r in resolved] == ["opened"]
    # r1 L2: the info notice that resolves the attention one reaches Forge's log as a
    # notification draft Forge applies (``resolves`` = the request id).
    deadline = time.monotonic() + 30
    closing: list[Any] = []
    while time.monotonic() < deadline and not closing:
        closing = [
            found[1]
            for found in map(draft_from_log_payload, forge_payloads(forge))
            if found and found[1].resolves == [request_id]
        ]
        time.sleep(0.1)
    assert [(n.kind, n.title) for n in closing] == [("info", "Opened on Mac mini: example.com")]
    broker_log = broker["log"].read_text()
    assert request_id in broker_log
    assert "E2ESECRET" not in broker_log and "frag" not in broker_log


def forge_payloads(forge: FakeForge) -> list[dict[str, Any]]:
    with forge.lock:
        return [entry["payload"] for entry in forge.logged]


def test_notify_commands_round_trip_through_the_real_broker(broker, forge, tmp_path) -> None:
    """LEX-3058: present-file --notify and forge-notify, real shims → real broker → Forge."""
    from skuld.forge_mcp.routes import NOTIFY_TOOL_PATH
    from skuld.transports.session_tools import (
        BROKER_TOKEN_FILE_ENV,
        FORGE_NOTIFY_TIMEOUT_ENV,
        FORGE_NOTIFY_URL_ENV,
        PRESENT_FILE_URL_ENV,
    )
    from skuld.transports.tool_shims import ensure_codex_tool_shims

    base = f"http://127.0.0.1:{broker['port']}"
    bin_dir, env = ensure_codex_tool_shims(
        str(tmp_path / "agent-ws"),
        session_env={
            PRESENT_FILE_URL_ENV: f"{base}/api/present-file",
            FORGE_NOTIFY_URL_ENV: f"{base}{NOTIFY_TOOL_PATH}",
            FORGE_NOTIFY_TIMEOUT_ENV: "60",
            BROKER_TOKEN_FILE_ENV: str(broker["token_file"]),
        },
    )
    workspace = tmp_path / "workspace"
    (workspace / "out").mkdir()
    (workspace / "out" / "digest-1400.md").write_text("# Afternoon digest\n- pricing call Thu\n")
    (workspace / "q3.pdf").write_bytes(b"%PDF-1.4 q3")
    (workspace / "chart.png").write_bytes(b"\x89PNG chart")
    (tmp_path / "outside.pdf").write_bytes(b"%PDF")

    def run(name: str, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(bin_dir / name), *args],
            env={"PATH": "/usr/bin:/bin", **env},
            capture_output=True,
            text=True,
            timeout=120,
            cwd=workspace,
        )

    def turns() -> list[dict[str, Any]]:
        deadline = time.monotonic() + 10
        while True:
            with forge.lock:
                logged = [e["payload"]["turn"] for e in forge.logged if "turn" in e["payload"]]
            if logged or time.monotonic() > deadline:
                return logged
            time.sleep(0.05)

    # The design's one-liner: one present card, then one milestone with that file as primary.
    digest = run(
        "present-file",
        "out/digest-1400.md",
        "--notify",
        "Afternoon digest: 3 things need you",
        "--summary",
        "Pricing call moved to Thu; 2 PRs shipped.",
        "--stream",
        "digest",
        "--passive",
    )
    assert digest.returncode == 0, digest.stderr
    shown = json.loads(digest.stdout)
    assert shown["notification"]["state"] == "committed"
    assert shown["notification"]["attachments"][0]["file_id"] == shown["file_id"]
    [entry] = forge.notification_turns()
    _, draft = draft_from_log_payload(entry["payload"])
    assert draft.title == "Afternoon digest: 3 things need you"
    assert (draft.stream, draft.delivery.value, draft.kind.value) == (
        "digest",
        "passive",
        "milestone",
    )
    assert [(a.file_id, a.role.value) for a in draft.attachments] == [(shown["file_id"], "primary")]
    cards = [t for t in turns() if t.get("metadata", {}).get("present_file")]
    assert [c["parts"][0]["input"]["file_id"] for c in cards] == [shown["file_id"]]

    # forge-notify: two attachments staged without cards, the second one primary.
    sent = run(
        "forge-notify",
        *("--kind", "milestone", "--title", "Q3 analysis is ready"),
        *("--attach", "q3.pdf", "--attach", "chart.png", "--primary", "chart.png"),
        *("--idempotency-key", "q3-2026"),
    )
    assert sent.returncode == 0, sent.stderr
    result = json.loads(sent.stdout)
    assert result["state"] == "committed"
    assert len(result["attachments"]) == 2
    entries = forge.notification_turns()
    assert len(entries) == 2
    _, q3 = draft_from_log_payload(entries[1]["payload"])
    assert [a.role.value for a in q3.attachments] == ["supporting", "primary"]
    assert {forge.presented[a.file_id] for a in q3.attachments} == {
        b"%PDF-1.4 q3",
        b"\x89PNG chart",
    }
    cards = [t for t in turns() if t.get("metadata", {}).get("present_file")]
    assert len(cards) == 1  # no card for --attach

    # Retries with the same key record nothing new and stage no new copy (r1 M2): three
    # identical invocations, one notification, one stored copy per attachment.
    stored = len(forge.presented)
    for _ in range(2):
        again = run(
            "forge-notify",
            *("--kind", "milestone", "--title", "Q3 analysis is ready"),
            *("--attach", "q3.pdf", "--attach", "chart.png", "--primary", "chart.png"),
            *("--idempotency-key", "q3-2026"),
        )
        assert again.returncode == 0, again.stderr
        repeated = json.loads(again.stdout)
        assert repeated["state"] == "duplicate"
        assert repeated["notification_id"] == result["notification_id"]
        assert repeated["attachments"] == result["attachments"]
    assert len(forge.notification_turns()) == 2
    assert len(forge.presented) == stored

    # A re-run that rebuilt its file (new bytes) under the stored key is the same
    # notification, not a 409 "use a new key" (r2 B).
    (workspace / "q3.pdf").write_bytes(b"%PDF-1.4 q3 rebuilt")
    rebuilt = run(
        "forge-notify",
        *("--kind", "milestone", "--title", "Q3 analysis is ready"),
        *("--attach", "q3.pdf", "--attach", "chart.png", "--primary", "chart.png"),
        *("--idempotency-key", "q3-2026"),
    )
    assert rebuilt.returncode == 0, rebuilt.stderr
    assert json.loads(rebuilt.stdout)["state"] == "duplicate"
    assert json.loads(rebuilt.stdout)["notification_id"] == result["notification_id"]
    assert len(forge.notification_turns()) == 2
    assert len(forge.presented) == stored

    # /tmp (outside the workspace and home) is refused with present-file's message.
    outside = run(
        "forge-notify", "--kind", "info", "--title", "t", "--attach", str(tmp_path / "outside.pdf")
    )
    assert outside.returncode == 1
    refused = json.loads(outside.stdout)
    assert (refused["stage"], refused["error"]["code"]) == ("attach", "path_outside_roots")
    assert "/tmp is outside both" in outside.stderr

    # A coded refusal other than a full store comes back with its status and code, and
    # nothing is recorded.
    forge.stage_refusal = (
        413,
        {"detail": {"code": "attachment_too_large", "message": "too large"}},
    )
    big = run("forge-notify", "--kind", "info", "--title", "t", "--attach", "q3.pdf")
    assert big.returncode == 1
    error = json.loads(big.stdout)["error"]
    assert (error["status"], error["code"]) == (413, "attachment_too_large")
    assert len(forge.notification_turns()) == 2

    def text_only(entry: dict[str, Any], title: str) -> None:
        _, draft = draft_from_log_payload(entry["payload"])
        assert draft.title == title
        assert draft.body.endswith(STORAGE_FULL_NOTE)
        assert draft.attachments is None and draft.image is None
        assert [link for link in draft.links if link.kind.value == "file"] == []

    # LEX-3065: a full store at Forge's attachment check sends the notification text-only.
    forge.stage_refusal = (
        507,
        {"detail": {"code": "storage_full", "message": "raise presented_files.max_total_bytes"}},
    )
    full = run("forge-notify", "--kind", "info", "--title", "check full", "--attach", "q3.pdf")
    assert full.returncode == 0, full.stderr
    assert json.loads(full.stdout)["attachments_error_code"] == "storage_full"
    text_only(forge.notification_turns()[-1], "check full")
    forge.stage_refusal = None

    # LEX-3065 r2: a full store refusing the durable copy while the shim stages the file
    # (before notify runs) sends the notification text-only too, for both commands.
    forge.upload_refusal = (
        507,
        {
            "detail": {
                "code": "presented_files_quota",
                "message": "raise presented_files.max_total_bytes",
            }
        },
    )
    before = len(forge.notification_turns())
    staged = run(
        "forge-notify",
        *("--kind", "milestone", "--title", "Staged on a full store", "--body", "Report."),
        *("--attach", "q3.pdf", "--idempotency-key", "full-2026"),
    )
    assert staged.returncode == 0, staged.stderr
    result = json.loads(staged.stdout)
    assert result["state"] == "committed"
    assert result["attachments_error_code"] == "storage_full"
    assert result["attachments"] == []
    assert "do not send it again" in staged.stderr
    assert len(forge.notification_turns()) == before + 1
    text_only(forge.notification_turns()[-1], "Staged on a full store")
    # A retry with the key is that notification, not a second one.
    again = run(
        "forge-notify",
        *("--kind", "milestone", "--title", "Staged on a full store", "--body", "Report."),
        *("--attach", "q3.pdf", "--idempotency-key", "full-2026"),
    )
    assert again.returncode == 0, again.stderr
    assert json.loads(again.stdout)["notification_id"] == result["notification_id"]
    assert len(forge.notification_turns()) == before + 1

    shown = run("present-file", "q3.pdf", "--notify", "Report ready")
    assert shown.returncode == 0, shown.stderr
    out = json.loads(shown.stdout)
    assert out["presented"] is False
    assert out["notification"]["attachments_error_code"] == "storage_full"
    assert "was NOT presented" in shown.stderr
    assert len(forge.notification_turns()) == before + 2
    text_only(forge.notification_turns()[-1], "Report ready")
    # Without --notify, present-file fails on a full store exactly as it always did.
    plain = run("present-file", "q3.pdf")
    assert plain.returncode == 1
    assert "max_total_bytes" in plain.stderr
    assert len(forge.notification_turns()) == before + 2
