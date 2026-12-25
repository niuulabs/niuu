"""LEX-3002: queued delivery error paths, on a stubbed process.

Every failure is loud: a message that could not be written is reported with its
ids, a control request the CLI does not answer raises naming the knob, and an
echo the transport cannot match is logged and never guessed.
"""

from __future__ import annotations

import asyncio
import json
import logging
from unittest.mock import AsyncMock, patch

import pytest

from skuld.transports.persistent_subprocess import PersistentSubprocessTransport
from tests.test_skuld.test_persistent_subprocess import _make_proc, _system_line


async def _settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


def _capture(transport: PersistentSubprocessTransport) -> list[dict]:
    events: list[dict] = []

    async def on_event(event: dict) -> None:
        events.append(event)

    transport.on_event(on_event)
    return events


def _written(proc) -> list[dict]:
    return [json.loads(line) for line in bytes(proc.stdin.buf).decode().splitlines() if line]


@pytest.mark.asyncio
async def test_a_message_that_cannot_be_written_is_reported(tmp_path) -> None:
    proc = _make_proc([_system_line("s")])
    transport = PersistentSubprocessTransport(str(tmp_path), queued_delivery=True)
    events = _capture(transport)
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=proc)):
        await transport.start()
        proc.stdin.closed = True
        await transport.send_message("lost", msg_id="m-1", request_id="r-1")
        await _settle()
        errors = [e for e in events if e.get("type") == "error"]
        assert errors and errors[0]["code"] == "message_not_completed"
        assert errors[0]["messages"] == [{"msg_id": "m-1", "request_id": "r-1"}]
        assert "writing it to Claude failed" in errors[0]["content"]
        assert not transport.is_turn_active
        proc.stdin.closed = False
        await transport.stop()


@pytest.mark.asyncio
async def test_an_unanswered_interrupt_raises_naming_the_knob(tmp_path) -> None:
    proc = _make_proc([_system_line("s")])
    transport = PersistentSubprocessTransport(
        str(tmp_path), queued_delivery=True, control_timeout_s=0.05
    )
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=proc)):
        await transport.start()
        await transport.send_message("job", msg_id="m-1", request_id="r-1")
        await _settle()
        with pytest.raises(RuntimeError, match="claude_stream.control_timeout_s"):
            await transport.send_control("interrupt")
        control = _written(proc)[1]
        assert control == {
            "type": "control_request",
            "request_id": control["request_id"],
            "request": {"subtype": "interrupt"},
        }
        await transport.stop()


@pytest.mark.asyncio
async def test_interrupt_without_a_process_does_nothing(tmp_path) -> None:
    transport = PersistentSubprocessTransport(str(tmp_path), queued_delivery=True)
    await transport.interrupt()
    assert not transport.is_alive


@pytest.mark.asyncio
async def test_an_unmatched_echo_is_logged_not_guessed(tmp_path, caplog) -> None:
    proc = _make_proc([_system_line("s")])
    transport = PersistentSubprocessTransport(
        str(tmp_path), queued_delivery=True, replay_user_messages=True
    )
    events = _capture(transport)
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=proc)):
        await transport.start()
        await transport.send_message("hello", msg_id="m-1", request_id="r-1")
        await _settle()
        written = _written(proc)[0]
        with caplog.at_level(logging.ERROR, logger="skuld.transport"):
            for echo_uuid in ("not-ours", written["uuid"], written["uuid"]):
                proc.stdout.push(
                    json.dumps({"type": "user", "isReplay": True, "uuid": echo_uuid}).encode()
                    + b"\n"
                )
            await _settle()
        assert "matches no message" in caplog.text
        consumed = [e for e in events if e.get("type") == "user_consumed"]
        assert consumed == [
            {
                "type": "user_consumed",
                "event_type": "claude.user.replayed",
                "msg_id": "m-1",
                "request_id": "r-1",
            }
        ]
        assert not [e for e in events if e.get("type") == "user"]
        await transport.stop()


@pytest.mark.asyncio
async def test_an_echo_of_a_message_without_ids_starts_the_turn_quietly(tmp_path) -> None:
    proc = _make_proc([_system_line("s")])
    transport = PersistentSubprocessTransport(
        str(tmp_path),
        queued_delivery=True,
        replay_user_messages=True,
    )
    events = _capture(transport)
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=proc)):
        await transport.start()
        await transport.send_message("warm up")
        await _settle()
        written = _written(proc)[0]
        assert written["message"]["content"] == "warm up"
        proc.stdout.push(
            json.dumps({"type": "user", "isReplay": True, "uuid": written["uuid"]}).encode() + b"\n"
        )
        await _settle()
        assert not [e for e in events if e.get("type") in ("user_consumed", "user")]
        assert transport.is_turn_active
        await transport.stop()


@pytest.mark.asyncio
async def test_turn_end_mode_drops_echoes(tmp_path) -> None:
    proc = _make_proc(
        [
            _system_line("s"),
            json.dumps({"type": "user", "isReplay": True, "uuid": "u"}).encode() + b"\n",
            json.dumps({"type": "result", "subtype": "success", "result": "ok"}).encode() + b"\n",
        ]
    )
    transport = PersistentSubprocessTransport(str(tmp_path), replay_user_messages=True)
    events = _capture(transport)
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=proc)):
        await transport.send_message("hi")
        assert [e["type"] for e in events if e.get("type") != "system"] == ["result"]
        await transport.stop()
