"""A tmux turn ends when Claude stops working, never on a clock.

LEX-1670 (2026-10-29/30): the hook-mode watchdog ended any turn without a Stop hook
after an hour with an EMPTY error result, so the Forge conversation read "The agent
stopped with an error." while the terminal showed a complete reply. A Stop goes missing
in two real ways: the main agent waits on background agents after replying
(lexi-macos), or the Stop is not attributed to the main pane (a broker from before
#1072 after /clear, niuu-consolidation).

2026-11-28/29: the same hour still ended healthy work. A boiler design turn ran 1 h 43
min of back-to-back SolidCraft builds, renders and Stokk uploads; at 60 minutes Skuld
ended it as a timeout while the agent kept going, and the owner asked "Still going?".

So nothing ends a turn while Claude's footer says it is working. A turn whose Stop never
comes ends once the terminal has shown Claude idle for the grace period, with the text
it displayed, not as an error, and counted as a degraded completion signal.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from niuu.cap_telemetry import degraded_counts
from niuu.domain.transcript_rebuild import rebuild_turns
from skuld.transports.tmux_interactive import (
    STOP_GRACE_SECONDS_ENV,
    STOP_MISSING_PATH,
    STOP_MISSING_SUBTYPE,
    _TmuxResult,
)
from tests.test_skuld.test_tmux_interactive_transport import (
    FakeTmuxInteractiveTransport,
    _collect_events,
    _wait_until,
)
from volundr.domain.models import SessionLogEntry

REPLY = "Both packages landed; the report is in the ticket."


def _results(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [e for e in events if e["type"] == "result"]


def _missing_stop_frames(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [e for e in events if e["type"] == "system" and e.get("subtype") == STOP_MISSING_SUBTYPE]


async def _turn_waiting_on_a_background_agent(transport: FakeTmuxInteractiveTransport) -> None:
    """The lexi-macos shape: reply displayed, then background agents, and no Stop."""
    await transport.handle_claude_hook({"hook_event_name": "UserPromptSubmit", "prompt": "go"})
    await transport.handle_claude_hook(
        {"hook_event_name": "SubagentStart", "agent_id": "bg-1", "agent_type": "general-purpose"}
    )
    await transport.handle_claude_hook(
        {
            "hook_event_name": "MessageDisplay",
            "message_id": "m-1",
            "index": 0,
            "final": True,
            "delta": REPLY,
        }
    )
    await transport.handle_claude_hook(
        {
            "hook_event_name": "PreToolUse",
            "agent_id": "bg-1",
            "tool_name": "Bash",
            "tool_use_id": "bg-tool",
        }
    )


@pytest.mark.asyncio
async def test_an_unsignalled_idle_turn_keeps_its_reply_and_is_not_an_error(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)
    try:
        transport._stop_grace_s = 0.05
        await _turn_waiting_on_a_background_agent(transport)

        await _wait_until(lambda: bool(_results(events)))

        (result,) = _results(events)
        assert result["result"] == REPLY
        assert result["is_error"] is False
        assert result["stop_reason"] == "stop_missing"
        (missing,) = _missing_stop_frames(events)
        assert missing["knob"] == STOP_GRACE_SECONDS_ENV and missing["had_text"] is True
        assert not transport.is_turn_active
        # The reply was already streamed by MessageDisplay: no twin assistant frame.
        texts = [
            block.get("text")
            for e in events
            if e["type"] == "assistant"
            for block in e["message"]["content"]
            if isinstance(block, dict)
        ]
        assert texts.count(REPLY) == 1
    finally:
        await transport.stop()


@pytest.mark.asyncio
async def test_an_unsignalled_idle_turn_falls_back_to_the_terminal_text(
    tmp_path: Path, monkeypatch
) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)

    async def screen() -> str:
        return "Reply visible only on the terminal."

    monkeypatch.setattr(transport, "_capture_turn_text", screen)
    try:
        transport._stop_grace_s = 0.05
        await transport.handle_claude_hook({"hook_event_name": "UserPromptSubmit", "prompt": "go"})

        await _wait_until(lambda: bool(_results(events)))

        (result,) = _results(events)
        assert result["result"] == "Reply visible only on the terminal."
        assert result["is_error"] is False
    finally:
        await transport.stop()


@pytest.mark.asyncio
async def test_an_idle_turn_without_any_text_is_still_not_an_error(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)
    try:
        transport._stop_grace_s = 0.05
        await transport.handle_claude_hook({"hook_event_name": "UserPromptSubmit", "prompt": "go"})

        await _wait_until(lambda: bool(_results(events)))

        (result,) = _results(events)
        assert result["is_error"] is False and result["result"] == ""
        assert _missing_stop_frames(events)[0]["had_text"] is False
    finally:
        await transport.stop()


@pytest.mark.asyncio
async def test_a_late_stop_after_the_turn_ended_without_one(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)
    try:
        transport._stop_grace_s = 0.05
        await _turn_waiting_on_a_background_agent(transport)
        await _wait_until(lambda: bool(_results(events)))

        # The same reply again: already carried by the turn that ended without it.
        await transport.handle_claude_hook(
            {"hook_event_name": "Stop", "last_assistant_message": REPLY}
        )
        assert len(_results(events)) == 1

        # The agent said more afterwards: that text is kept too.
        await transport.handle_claude_hook(
            {"hook_event_name": "Stop", "last_assistant_message": "Background agent done."}
        )
        assert [r["result"] for r in _results(events)] == [REPLY, "Background agent done."]
    finally:
        await transport.stop()


@pytest.mark.asyncio
async def test_a_real_stop_failure_is_still_an_error(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)
    try:
        await transport.handle_claude_hook({"hook_event_name": "UserPromptSubmit", "prompt": "go"})
        await transport.handle_claude_hook(
            {"hook_event_name": "StopFailure", "error": "API Error: 529 overloaded"}
        )
        (result,) = _results(events)
        assert result["is_error"] is True
        assert result["result"] == "API Error: 529 overloaded"
    finally:
        await transport.stop()


WORKING = (
    "● Bash(solidcraft-cli run build/class-a-boiler.v7.json)\n"
    "  Running 1 shell command · 52m 10s…\n"
    "✶ Sautéing… (52m 44s · ↓ 915 tokens)\n"
    "──────────────\n"
    "❯ \n"
    "──────────────\n"
    "  ⏵⏵ bypass permissions on · 1 shell · esc to interrupt · ↓ to manage\n"
)
IDLE = (
    "● Master assembly v7 built (42 occurrences).\n"
    "✻ Cogitated for 6s · done 2:00 AM · 1 shell still running\n"
    "──────────────\n"
    "❯ \n"
    "──────────────\n"
    "  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"
)


@pytest.mark.asyncio
async def test_a_turn_stays_open_while_claude_shows_it_is_working(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)
    transport.capture_stdout = WORKING
    before = degraded_counts().get(STOP_MISSING_PATH, 0)
    try:
        transport._stop_grace_s = 0.05
        await transport.handle_claude_hook({"hook_event_name": "UserPromptSubmit", "prompt": "go"})

        await asyncio.sleep(0.6)  # twelve times the grace, all of it working
        assert transport.is_turn_active
        assert not _results(events)

        transport.capture_stdout = IDLE
        await _wait_until(lambda: bool(_results(events)))

        (result,) = _results(events)
        assert result["stop_reason"] == "stop_missing" and result["is_error"] is False
        assert degraded_counts().get(STOP_MISSING_PATH, 0) == before + 1
        (missing,) = _missing_stop_frames(events)
        assert missing["idle_seconds"] >= 0
    finally:
        await transport.stop()


@pytest.mark.asyncio
async def test_a_stop_while_working_ends_the_turn_normally(tmp_path: Path) -> None:
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)
    transport.capture_stdout = WORKING
    try:
        transport._stop_grace_s = 0.05
        await transport.handle_claude_hook({"hook_event_name": "UserPromptSubmit", "prompt": "go"})
        await asyncio.sleep(0.3)
        await transport.handle_claude_hook(
            {"hook_event_name": "Stop", "last_assistant_message": REPLY}
        )

        (result,) = _results(events)
        assert result["stop_reason"] == "stop" and result["result"] == REPLY
        assert not _missing_stop_frames(events)
    finally:
        await transport.stop()


@pytest.mark.asyncio
async def test_the_footer_text_only_counts_in_the_footer(tmp_path: Path) -> None:
    """A reply that quotes the footer, scrolled above an idle prompt, is not work."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)
    quoted = "● Claude shows 'esc to interrupt' while it works.\n" + "\n".join(
        f"  line {n}" for n in range(12)
    )
    transport.capture_stdout = quoted + "\n" + IDLE
    try:
        transport._stop_grace_s = 0.05
        await transport.handle_claude_hook({"hook_event_name": "UserPromptSubmit", "prompt": "go"})

        await _wait_until(lambda: bool(_results(events)))
        assert _results(events)[0]["stop_reason"] == "stop_missing"
    finally:
        await transport.stop()


@pytest.mark.asyncio
async def test_a_failed_capture_keeps_the_turn_open(tmp_path: Path, monkeypatch) -> None:
    """A pane that cannot be read says nothing about Claude: it is never taken as idle."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)
    fake_run = transport._run_tmux

    async def failing_capture(*args: str, **kwargs: Any) -> _TmuxResult:
        if args and args[0] == "capture-pane":
            return _TmuxResult(1, "", "no server running")
        return await fake_run(*args, **kwargs)

    monkeypatch.setattr(transport, "_run_tmux", failing_capture)
    try:
        transport._stop_grace_s = 0.05
        await transport.handle_claude_hook({"hook_event_name": "UserPromptSubmit", "prompt": "go"})

        await asyncio.sleep(0.4)
        assert transport.is_turn_active
        assert not _results(events)
    finally:
        await transport.stop()


@pytest.mark.asyncio
async def test_frames_the_pane_already_produces_need_no_extra_capture(tmp_path: Path) -> None:
    """While the pane repaints, its frames carry the footer: the watchdog adds no tmux calls."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)
    working = transport._normalize_terminal_rows(WORKING)
    try:
        transport._stop_grace_s = 0.3
        await transport.handle_claude_hook({"hook_event_name": "UserPromptSubmit", "prompt": "go"})
        before = sum(1 for args, _ in transport.commands if args[:1] == ("capture-pane",))

        for _ in range(10):  # a second of repaints, three grace periods
            transport._observe_footer(transport._target_pane(None), working)
            await asyncio.sleep(0.1)

        after = sum(1 for args, _ in transport.commands if args[:1] == ("capture-pane",))
        assert after == before
        assert transport.is_turn_active and not _results(events)
    finally:
        await transport.stop()


def _log(session_id, events: list[dict[str, Any]]) -> list[SessionLogEntry]:
    """Durable rows as the broker writes them (one per transport frame)."""
    start = datetime(2026, 10, 29, 10, 25, tzinfo=UTC)
    user = {"type": "user", "message": {"content": "go"}}
    rows = [SessionLogEntry(session_id=session_id, seq=1, kind="user", payload=user, ts=start)]
    for n, event in enumerate(events, start=2):
        role = event["type"] if event["type"] in {"user", "assistant"} else None
        rows.append(
            SessionLogEntry(
                session_id=session_id,
                seq=n,
                kind=event["type"],
                payload=event,
                ts=start + timedelta(seconds=n),
                role=role,
            )
        )
    return rows


def _last_agent_turn(rows: list[SessionLogEntry]) -> dict[str, Any]:
    return [t for t in rebuild_turns(rows).turns if t["role"] == "assistant"][-1]


@pytest.mark.asyncio
async def test_replayed_background_agent_wait_shows_the_reply(tmp_path: Path) -> None:
    """Replay the captured shape through the durable-log rebuild Forge serves."""
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    events = await _collect_events(transport)
    try:
        transport._stop_grace_s = 0.05
        await _turn_waiting_on_a_background_agent(transport)
        await _wait_until(lambda: bool(_results(events)))
    finally:
        await transport.stop()
    session_id = uuid4()

    fixed = _last_agent_turn(_log(session_id, events))
    assert REPLY in fixed["content"]
    assert "stopped with an error" not in fixed["content"]
    assert not fixed.get("metadata", {}).get("is_error")

    # The frame the old watchdog wrote, for contrast: the reply is replaced by the error.
    old = [e for e in events if e["type"] != "result"] + [
        {"type": "result", "result": "", "is_error": True, "stop_reason": "timeout"}
    ]
    broken = _last_agent_turn(_log(session_id, old))
    assert broken.get("metadata", {}).get("is_error") is True
