"""A broker that restarted without its durable history says so on every history read.

On 2026-11-28 a design session's broker came back from an OOM kill holding only the two
human turns: rebuilding its conversation from the event log had failed. It still replayed
those two turns over the WebSocket and served them over REST, so one app showed the whole
run and another showed it gone. Its reads now mark the history incomplete: the WebSocket
sends the REST repair control every client already handles, and Forge serves the durable
log in place of the REST answer.
"""

from skuld import broker_api
from skuld.conversation_models import ConversationTurn
from tests.test_skuld.test_history_bootstrap import connect, make_broker


def _partial(tmp_path):
    broker = make_broker(tmp_path)
    broker._conversation_turns = [
        ConversationTurn(id="brief", role="user", content="Design the boiler"),
        ConversationTurn(id="ask", role="user", content="Scale it to 8 meters"),
    ]
    broker._history_incomplete = True
    return broker


async def test_a_protocol2_client_gets_a_history_gap_instead_of_the_partial_turns(tmp_path):
    sent = await connect(_partial(tmp_path))

    assert not [frame for frame in sent if frame["type"] == "conversation_history"]
    gaps = [frame for frame in sent if frame["type"] == "history_gap"]
    assert [gap["reason"] for gap in gaps] == ["history_incomplete"]
    assert gaps[0]["recovery"] == "recent"


async def test_an_older_client_gets_the_rest_repair_error(tmp_path):
    sent = await connect(_partial(tmp_path), query=b"")

    assert not [frame for frame in sent if frame["type"] == "conversation_history"]
    errors = [frame for frame in sent if frame["type"] == "error"]
    assert [error["code"] for error in errors] == ["conversation_history_too_large"]


async def test_a_complete_history_is_still_replayed(tmp_path):
    broker = _partial(tmp_path)
    broker._history_incomplete = False

    sent = await connect(broker)

    history = [frame for frame in sent if frame["type"] == "conversation_history"]
    assert [turn["id"] for turn in history[0]["turns"]] == ["brief", "ask"]
    assert not [frame for frame in sent if frame["type"] == "history_gap"]


async def test_rest_reads_carry_the_mark_for_forge(tmp_path, monkeypatch):
    broker = _partial(tmp_path)
    monkeypatch.setattr(broker_api, "broker", broker)

    legacy = await broker_api.get_conversation_history()
    page = await broker_api.get_conversation_history(history_protocol=2, limit=15)

    assert legacy["history_incomplete"] is True
    assert page["history_incomplete"] is True


async def test_a_complete_history_carries_no_mark(tmp_path, monkeypatch):
    broker = _partial(tmp_path)
    broker._history_incomplete = False
    monkeypatch.setattr(broker_api, "broker", broker)

    assert "history_incomplete" not in await broker_api.get_conversation_history()
