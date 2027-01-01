"""A restarted Codex session goes on in the thread it was talking in.

The thread comes from the session's own record in its workspace, else from the id Forge
launches it with. Only a thread Codex never stored, because nothing was ever said in it,
is replaced by a new one.
"""

import json
from unittest.mock import AsyncMock, patch

import pytest

from skuld.transports.codex_ws import CodexWebSocketTransport

NO_ROLLOUT = "RPC error -32600: no rollout found for thread id {}"


class FakeCodex:
    """An app-server that holds ``stored`` threads and starts ``new`` ones."""

    def __init__(self, *stored: str, new: str = "thread-new") -> None:
        self.stored = set(stored)
        self.new = new
        self.calls: list[tuple[str, dict]] = []

    async def __call__(self, method: str, params: dict | None = None) -> dict:
        self.calls.append((method, params or {}))
        if method == "thread/start":
            return {"thread": {"id": self.new}}
        if method == "thread/resume":
            thread_id = params["threadId"]
            if thread_id not in self.stored:
                raise RuntimeError(NO_ROLLOUT.format(thread_id))
            return {"thread": {"id": thread_id, "turns": []}}
        return {}

    def params(self, method: str) -> list[dict]:
        return [params for name, params in self.calls if name == method]


def _transport(tmp_path, codex, *, session_id="session-1", resume_session_id=""):
    transport = CodexWebSocketTransport(
        str(tmp_path),
        model="gpt-6.3-astra",
        codex_port=19999,
        session_id=session_id,
        resume_session_id=resume_session_id,
    )
    transport._process_owner = None
    transport._spawn_app_server = AsyncMock()
    transport._connect_ws = AsyncMock()
    transport._send_notification = AsyncMock()
    transport._send_rpc = codex
    transport.on_event(AsyncMock())
    return transport


async def _talk(transport) -> None:
    await transport.send_message("hello")


async def test_a_container_restart_resumes_the_thread_that_was_talking(tmp_path):
    first = _transport(tmp_path, FakeCodex(new="thread-a"))
    await first.start()
    await _talk(first)

    codex = FakeCodex("thread-a")
    second = _transport(tmp_path, codex)  # the same pod: its launch named no thread
    await second.start()

    assert second.session_id == "thread-a"
    assert codex.params("thread/start") == []


async def test_the_sessions_own_record_wins_over_an_older_launch_id(tmp_path):
    first = _transport(tmp_path, FakeCodex(new="thread-b"), resume_session_id="thread-empty")
    await first.start()
    await _talk(first)

    second = _transport(
        tmp_path, FakeCodex("thread-b", "thread-empty"), resume_session_id="thread-empty"
    )
    await second.start()

    assert second.session_id == "thread-b"


async def test_a_thread_nobody_talked_in_is_not_recorded_and_does_not_block_a_start(tmp_path):
    first = _transport(tmp_path, FakeCodex(new="thread-empty"))
    await first.start()
    assert not list(tmp_path.rglob("*.thread.json"))

    with patch("skuld.transports.codex_ws.record_degraded") as degraded:
        second = _transport(tmp_path, FakeCodex(), resume_session_id="thread-empty")
        await second.start()

    assert second.session_id == "thread-new"
    notices = [call.args[0] for call in second._event_callback.await_args_list]
    assert notices[-1]["code"] == "codex_thread_missing"
    assert "thread-empty" in degraded.call_args.args[1]


async def test_a_recorded_thread_that_vanished_refuses_instead_of_forgetting(tmp_path):
    first = _transport(tmp_path, FakeCodex(new="thread-a"))
    await first.start()
    await _talk(first)

    codex = FakeCodex()
    second = _transport(tmp_path, codex)
    with pytest.raises(RuntimeError, match="resume the existing Codex conversation"):
        await second.start()

    assert codex.params("thread/start") == []


async def test_any_other_resume_failure_never_starts_a_new_thread(tmp_path):
    codex = FakeCodex()
    resume = AsyncMock(side_effect=RuntimeError("RPC error -32603: failed to load rollout"))

    async def rpc(method, params=None):
        if method == "thread/resume":
            return await resume()
        return await codex(method, params)

    transport = _transport(tmp_path, rpc, resume_session_id="thread-a")
    with pytest.raises(RuntimeError, match="resume the existing Codex conversation"):
        await transport.start()

    assert codex.params("thread/start") == []


async def test_a_resume_asks_codex_to_leave_the_turns_out(tmp_path):
    """The turns of a long thread came back in one 21.9 MB frame, over the receive limit, so
    the session could never reconnect (2027-01-01)."""
    codex = FakeCodex("thread-a")
    transport = _transport(tmp_path, codex, resume_session_id="thread-a")
    await transport.start()
    await transport.resume("thread-a")

    assert [params["excludeTurns"] for params in codex.params("thread/resume")] == [True, True]


async def test_sessions_sharing_a_workspace_keep_their_own_threads(tmp_path):
    for name in ("one", "two"):
        transport = _transport(tmp_path, FakeCodex(new=f"thread-{name}"), session_id=name)
        await transport.start()
        await _talk(transport)

    again = _transport(tmp_path, FakeCodex("thread-one", "thread-two"), session_id="one")
    await again.start()

    assert again.session_id == "thread-one"


@pytest.mark.parametrize("content", ["not json", json.dumps({"thread_id": ""}), "[]"])
async def test_an_unreadable_record_refuses_and_names_the_file(tmp_path, content):
    first = _transport(tmp_path, FakeCodex(new="thread-a"))
    await first.start()
    await _talk(first)
    record = next(tmp_path.rglob("*.thread.json"))
    record.write_text(content)

    with pytest.raises(RuntimeError, match=record.name):
        _transport(tmp_path, FakeCodex("thread-a"))
