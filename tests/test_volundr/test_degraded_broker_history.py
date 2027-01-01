"""The durable log answers for a broker that could not rebuild its conversation.

A broker that restarts on a long session hits its history budget and marks its reads
``history_incomplete``; Forge then serves the durable log (16 of 48 running sessions on
2027-01-01). Those pages carried no activity, no log position and no running turn, and
the broker refused every cursor they handed out, so a client read a working session as
finished, could not repair a gap and threw its window away on each refresh.

Real router, services and event-log fold; the broker is an HTTP transport that pages its
own short turn list with the function the real one uses.
"""

from __future__ import annotations

import httpx
import pytest

from niuu.domain.session_endpoint import BROKER_UNAVAILABLE_HEADER
from niuu.domain.transcript_rebuild import mark_running_turn
from skuld.conversation_snapshot import prepare_history_page
from tests.test_volundr.test_conversation_db_fallback import _build_client, _running_session
from tests.test_volundr.test_shallow_transcript import _CountingLog, _Frames
from volundr.adapters.inbound import rest
from volundr.domain.models import Session, SessionStatus

_PAGE = {"history_protocol": 2, "limit": 5}
_ACTIVITY = {
    "activity_state": "tool_executing",
    "activity_state_since": "2027-01-01T05:30:00+00:00",
    "turn_started_at": "2027-01-01T05:29:00+00:00",
}


class _Broker:
    """A broker whose conversation holds only ``turns``."""

    def __init__(self, sid, turns, *, head_seq, incomplete=True, running=True):
        self.sid = str(sid)
        self.turns = turns
        self.head_seq = head_seq
        self.incomplete = incomplete
        self.running = running
        self.unavailable_after: int | None = None
        self.requests: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        self.requests.append(params)
        if self.unavailable_after is not None and len(self.requests) > self.unavailable_after:
            return httpx.Response(
                502, json={"detail": "gone"}, headers={BROKER_UNAVAILABLE_HEADER: "connect"}
            )
        frame = {
            "turns": self.turns,
            "head_seq": self.head_seq,
            "is_active": False,
            "last_activity": "",
            "history_has_in_progress": self.running,
            "history_settled_tail_id": self.turns[-1]["id"],
            **_ACTIVITY,
        }
        if self.incomplete:
            frame["history_incomplete"] = True
        if params.get("history_protocol") != "2":
            return httpx.Response(200, json=frame)
        try:
            page = prepare_history_page(
                {**frame, "history_source": "gateway"},
                session_id=self.sid,
                max_turns=int(params["limit"]),
                max_bytes=int(params["max_bytes"]),
                cursor=params.get("cursor"),
            )
        except ValueError:
            return httpx.Response(
                409,
                json={
                    "detail": {
                        "code": "history_cursor_invalid",
                        "recovery": "recent",
                        "history_protocol": 2,
                    }
                },
            )
        return httpx.Response(200, json=page)


def _turn(tid: str, role: str = "assistant") -> dict:
    return {"id": tid, "role": role, "content": tid, "parts": [], "metadata": {}}


async def _degraded(monkeypatch, *, open_turn=True, timed=False, **broker):
    event_log = _CountingLog()
    client, repository = _build_client(
        Session(name="x", model="m", status=SessionStatus.STOPPED), event_log
    )
    session = await _running_session(repository)
    log = _Frames(session.id)
    for n in range(8):
        log.exchange(n, timed=timed)
    if open_turn:
        log.user("U-open", timed=timed)
        log.work("call-open", timed=timed)
    await event_log.append(log.rows)
    gateway = _Broker(
        session.id,
        broker.pop("turns", [_turn("since-restart")]),
        head_seq=broker.pop("head_seq", log.seq),
        **broker,
    )
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        rest.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(gateway)),
    )
    url = f"/api/v1/forge/sessions/{session.id}/conversation"

    def read(**params):
        return client.get(url, params={**_PAGE, **params})

    return read, gateway, log, event_log


async def test_the_page_says_what_the_session_is_doing(monkeypatch):
    read, _, log, _ = await _degraded(monkeypatch)
    page = read().json()
    assert page["history_source"] == "archive"
    assert {key: page[key] for key in _ACTIVITY} == _ACTIVITY
    assert page["head_seq"] == log.seq
    assert "log_state" not in page


@pytest.mark.parametrize("timed", [False, True])
async def test_the_running_turn_is_running_and_keeps_its_id(monkeypatch, timed):
    """Its derived id follows the newest frame, so each poll showed another reply."""
    read, gateway, log, event_log = await _degraded(monkeypatch, timed=timed)
    first = read().json()["turns"]
    assert first[-1]["in_progress"] is True
    assert first[-1]["metadata"]["status"] == "in_progress"
    assert not any(turn.get("in_progress") for turn in first[:-1])

    log.work("call-next", timed=timed)
    await event_log.append(log.rows[-2:])
    gateway.head_seq = log.seq
    second = read().json()["turns"]
    assert [turn["id"] for turn in second] == [turn["id"] for turn in first]
    assert len(second[-1]["parts"]) > len(first[-1]["parts"])


async def test_an_idle_session_has_no_running_turn(monkeypatch):
    """The log ends inside a turn its broker no longer runs: interrupted, as before."""
    read, _, _, _ = await _degraded(monkeypatch, running=False)
    last = read().json()["turns"][-1]
    assert "in_progress" not in last
    assert last["metadata"]["status"] == "interrupted"


async def test_a_turn_the_log_does_not_hold_yet_marks_no_other_turn(monkeypatch):
    """The broker logs in batches: its new turn may not have reached the log."""
    read, _, _, _ = await _degraded(monkeypatch, open_turn=False, running=True)
    assert not any(turn.get("in_progress") for turn in read().json()["turns"])


@pytest.mark.parametrize("ahead", [-1, 3])
async def test_the_position_is_one_both_the_page_and_the_broker_reached(monkeypatch, ahead):
    """Claiming frames the page lacks would close a gap it does not fill; claiming more
    than the broker's own head would make its next page look old."""
    read, gateway, log, _ = await _degraded(monkeypatch)
    gateway.head_seq = log.seq + ahead
    assert read().json()["head_seq"] == min(log.seq, log.seq + ahead)


async def test_its_cursors_page_the_same_log(monkeypatch):
    read, _, _, _ = await _degraded(monkeypatch)
    first = read().json()
    refreshed = read(cursor=first["refresh_cursor"])
    assert refreshed.status_code == 200
    assert refreshed.json()["turns"] == first["turns"]
    older = read(cursor=first["older_cursor"])
    assert older.status_code == 200
    assert older.json()["window_end"] == first["window_offset"]
    assert older.json()["activity_state"] == "tool_executing"


async def test_a_cursor_neither_history_knows_is_still_refused(monkeypatch):
    read, _, _, _ = await _degraded(monkeypatch)
    cursor = read().json()["refresh_cursor"]
    monkeypatch.undo()
    other, _, _, _ = await _degraded(monkeypatch)
    refused = other(cursor=cursor)
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "history_cursor_invalid"


async def test_a_whole_broker_still_refuses_its_own_stale_cursor(monkeypatch):
    """No other history answers for a broker that has one."""
    read, gateway, _, event_log = await _degraded(
        monkeypatch, incomplete=False, turns=[_turn("a"), _turn("b")]
    )
    cursor = read().json()["refresh_cursor"]
    gateway.turns = [_turn("rewritten"), _turn("b")]
    event_log.read.clear()
    refused = read(cursor=cursor)
    assert refused.status_code == 409
    assert refused.json()["detail"]["recovery"] == "recent"
    assert event_log.read == []


async def test_a_broker_that_goes_away_after_refusing_leaves_the_refusal(monkeypatch):
    read, gateway, _, _ = await _degraded(monkeypatch)
    cursor = read().json()["refresh_cursor"]
    gateway.unavailable_after = 2
    assert read(cursor=cursor).status_code == 409


async def test_an_unpaged_read_carries_the_live_state_too(monkeypatch):
    read, _, log, _ = await _degraded(monkeypatch)
    body = read(history_protocol=0, limit=0, detail="shallow").json()
    assert body["activity_state"] == "tool_executing"
    assert body["head_seq"] == log.seq
    assert body["turns"][-1]["in_progress"] is True
    assert "log_state" not in body


async def test_without_a_broker_the_page_claims_nothing_live(monkeypatch):
    read, gateway, _, _ = await _degraded(monkeypatch)
    gateway.unavailable_after = 0
    page = read().json()
    assert page["head_seq"] is None
    assert "activity_state" not in page and "log_state" not in page
    assert page["turns"][-1]["metadata"]["status"] == "interrupted"


def test_only_the_open_turns_last_row_runs():
    """A message sent while the turn runs follows it; an older interruption stays one."""
    stopped = {**_turn("stopped"), "metadata": {"status": "interrupted"}}
    running = {**_turn("running"), "metadata": {"status": "interrupted"}}
    turns = [stopped, _turn("ask", "user"), running, _turn("steer", "user")]
    marked = mark_running_turn(turns)
    assert [turn["id"] for turn in marked] == ["stopped", "ask", "in-progress", "steer"]
    assert [turn.get("in_progress") for turn in marked] == [None, None, True, None]
    assert running["id"] == "running" and "in_progress" not in running
    settled = [_turn("ask", "user"), _turn("done")]
    assert mark_running_turn(settled) == settled
