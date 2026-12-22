"""One setting bounds the time of a restart's history reads: no second, hidden limit.

The Forge client's own 10 s request timeout used to apply to these reads too, so one slow
page ended a long session's restore with ``httpx.ReadTimeout`` although
``history_hydration_timeout_seconds`` allowed 30 s, and the session refused every peer
message until someone restarted it.
"""

import asyncio
import functools

import httpx
import pytest

from niuu import cap_telemetry
from skuld.broker import Broker
from skuld.config import SkuldSettings
from skuld.history_hydration import (
    HistoryDeadline,
    HistoryReadTimeoutError,
    fetch_durable_state_frames,
)

_SID = "long-session"
_KNOB = "history_hydration_timeout_seconds"
_SLOW_PAGE_SECONDS = 12.0


def _broker(tmp_path, *, token="", **settings) -> Broker:
    return Broker(
        SkuldSettings(
            session={"id": _SID, "workspace_dir": str(tmp_path)},
            volundr_api_url="http://forge.test",
            transport="subprocess",
            peer_inbox={"enabled": True},
            forge_mcp={"token": token},
            **settings,
        )
    )


def _forge(monkeypatch, handle) -> None:
    """Serve the broker's own Forge clients, built with their real settings, from *handle*."""
    monkeypatch.setattr(
        "skuld.event_log.httpx.AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )


def _answer(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/head"):
        return httpx.Response(200, json={"latest_seq": 10})
    return httpx.Response(200, json=[])


def _slow_forge(request: httpx.Request) -> httpx.Response:
    """Every answer takes 12 s, in the request's own terms: no test waits for it.

    MockTransport does not enforce httpx's timeouts, so this does what the network
    transport does when the answer takes longer than the request's read timeout.
    """
    read_timeout = request.extensions["timeout"]["read"]
    if read_timeout is not None and read_timeout < _SLOW_PAGE_SECONDS:
        raise httpx.ReadTimeout("", request=request)
    return _answer(request)


@pytest.mark.parametrize("token", ["", "session-token"], ids=["broker-client", "session-client"])
async def test_a_page_slower_than_the_clients_timeout_is_read_within_the_setting(
    tmp_path, monkeypatch, token
):
    _forge(monkeypatch, _slow_forge)
    broker = _broker(tmp_path, token=token)
    assert broker._settings.history_hydration_timeout_seconds > _SLOW_PAGE_SECONDS

    await broker._hydrate_conversation_history()

    assert broker._history_incomplete is False


async def test_the_clients_other_calls_keep_their_own_timeout(tmp_path, monkeypatch):
    _forge(monkeypatch, _slow_forge)
    client = await _broker(tmp_path, token="session-token")._get_session_http_client()

    with pytest.raises(httpx.ReadTimeout):
        await client.get("/api/v1/forge/sessions")


@pytest.mark.parametrize("slow", ["head", "page"])
async def test_a_restore_past_the_setting_fails_naming_it(tmp_path, monkeypatch, caplog, slow):
    async def handle(request):
        if request.url.path.endswith("/head") == (slow == "head"):
            await asyncio.Event().wait()
        return _answer(request)

    _forge(monkeypatch, handle)
    broker = _broker(tmp_path, token="session-token", history_hydration_timeout_seconds=0.05)
    hits = cap_telemetry.health_counts().get(f"cap_hits.{_KNOB}", 0)

    await broker._hydrate_conversation_history()

    assert broker._history_incomplete is True
    assert "HistoryReadTimeoutError: " in caplog.text
    assert f"within {_KNOB}=0.05; raise {_KNOB} to wait longer" in caplog.text
    assert "degraded [skuld.history.state]" in caplog.text
    assert cap_telemetry.health_counts()[f"cap_hits.{_KNOB}"] == hits + 1


async def test_the_setting_bounds_all_pages_of_a_read_together():
    async def handle(request):
        await asyncio.sleep(0.03)
        seq = int(request.url.params["after"]) + 1
        row = {
            "session_id": _SID,
            "seq": seq,
            "kind": "result",
            "payload": {"type": "result"},
            "ts": "2026-12-22T00:00:00+00:00",
        }
        return httpx.Response(200, json=[row])

    async with httpx.AsyncClient(
        base_url="http://forge.test", transport=httpx.MockTransport(handle)
    ) as client:
        with pytest.raises(HistoryReadTimeoutError, match=f"raise {_KNOB}"):
            await fetch_durable_state_frames(
                client,
                session_id=_SID,
                path="/log",
                kinds=frozenset({"result"}),
                head=1000,
                timeout_seconds=0.1,
                page_size=1,
                max_frames=1000,
                max_bytes=1 << 20,
            )


async def test_a_timeout_of_something_else_is_not_blamed_on_the_setting():
    with pytest.raises(TimeoutError, match="another limit") as raised:
        async with HistoryDeadline(5, "Durable session state"):
            raise TimeoutError("another limit")

    assert not isinstance(raised.value, HistoryReadTimeoutError)
