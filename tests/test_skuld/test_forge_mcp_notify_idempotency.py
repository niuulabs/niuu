# ruff: noqa: F811  (pytest fixtures imported from the broker tests)
"""The broker's notify with an idempotency_key (LEX-3058, forge-notify --idempotency-key).

A keyed notify gets a turn id derived from the session and the key, so a retry finds the
turn it recorded and returns it (state=duplicate) instead of recording a second one, and
Forge's projection (which derives the notification id from the turn id) dedupes too.

Only Forge's word makes a send a duplicate (r1): a send whose log entry Forge refused is
sent again, one still unconfirmed answers pending, and after a broker restart Forge is
asked. Each key has its own lock, so unrelated keys never wait for each other.
"""

from __future__ import annotations

import asyncio

import httpx

from niuu.domain.notifications import (
    NotificationDraft,
    build_notification_turn,
    draft_from_log_payload,
)
from skuld.conversation_models import ConversationTurn
from skuld.forge_mcp.host import BrokerForgeMcpHost, keyed_notification_turn_id
from tests.test_skuld.test_forge_mcp_broker import (  # noqa: F401  (fixtures)
    NOTIFY,
    SESSION_ID,
    FakeForge,
    _call,
    flushing,
    forge,
)
from tests.test_skuld.test_forge_mcp_notify_attachments import (  # noqa: F401
    MD_ID,
    STAGE,
    _stage,
    _staged_answer,
    _staging_dir,
)


def _turns(forge: FakeForge) -> list[dict]:
    return [e for e in forge.logged if e["payload"].get("type") == "conversation.turn"]


async def test_a_retry_with_the_same_key_returns_the_recorded_notification(flushing, forge) -> None:
    first = await _call(flushing, "notify", {**NOTIFY, "idempotency_key": "digest-1400"})
    again = await _call(flushing, "notify", {**NOTIFY, "idempotency_key": "digest-1400"})

    assert first["isError"] is False and again["isError"] is False, (first, again)
    recorded, repeated = first["structuredContent"], again["structuredContent"]
    assert recorded["state"] in ("committed", "pending")
    assert repeated["state"] == "duplicate"
    assert repeated["notification_id"] == recorded["notification_id"]
    assert (
        repeated["turn_id"]
        == recorded["turn_id"]
        == keyed_notification_turn_id(SESSION_ID, "digest-1400")
    )
    [entry] = _turns(forge)
    turn_id, draft = draft_from_log_payload(entry["payload"])
    assert turn_id == recorded["turn_id"] and draft.title == NOTIFY["title"]


async def test_different_keys_and_no_key_each_record(flushing, forge) -> None:
    a = await _call(flushing, "notify", {**NOTIFY, "idempotency_key": "a"})
    b = await _call(flushing, "notify", {**NOTIFY, "idempotency_key": "b"})
    plain = await _call(flushing, "notify", NOTIFY)
    plain_again = await _call(flushing, "notify", NOTIFY)
    ids = {r["structuredContent"]["notification_id"] for r in (a, b, plain, plain_again)}
    assert len(ids) == 4
    assert len(_turns(forge)) == 4


async def test_concurrent_retries_record_once(flushing, forge) -> None:
    results = await asyncio.gather(
        *(_call(flushing, "notify", {**NOTIFY, "idempotency_key": "cron-0600"}) for _ in range(3))
    )
    states = sorted(r["structuredContent"]["state"] for r in results)
    assert states.count("duplicate") == 2
    assert len({r["structuredContent"]["notification_id"] for r in results}) == 1
    assert len(_turns(forge)) == 1


async def test_a_duplicate_lists_the_attachments_it_recorded(flushing, forge) -> None:
    _stage(flushing, MD_ID, b"# digest", name="digest.md", durable=True)
    forge.routes[("POST", STAGE)] = _staged_answer
    args = {**NOTIFY, "attachments": [{"file_id": MD_ID}], "idempotency_key": "k1"}
    first = await _call(flushing, "notify", args)
    stages = sum(1 for r in forge.requests if r.url.path == STAGE)
    again = await _call(flushing, "notify", args)

    assert first["isError"] is False, first
    # The duplicate has the shape the first answer had (r1 L4): every receipt key.
    repeated = again["structuredContent"]
    assert repeated["state"] == "duplicate"
    assert repeated["attachments"] == first["structuredContent"]["attachments"]
    assert set(repeated["attachments"][0]) == {
        "index",
        "file_id",
        "kind",
        "mime",
        "size",
        "sha256",
        "state",
    }
    assert repeated["session_seq"] == first["structuredContent"]["session_seq"]
    # The retry stages nothing new with Forge.
    assert sum(1 for r in forge.requests if r.url.path == STAGE) == stages


async def test_the_key_is_validated(flushing, forge) -> None:
    result = await _call(flushing, "notify", {**NOTIFY, "idempotency_key": "has space"})
    assert result["isError"] is True
    error = result["structuredContent"]["error"]
    assert error["status"] == 422 and error["code"] == "validation"
    assert error["fields"][0]["field"] == "idempotency_key"
    assert _turns(forge) == []


async def test_a_forge_refusal_carries_its_status_and_code(flushing, forge) -> None:
    _stage(flushing, MD_ID, b"# digest", name="digest.md", durable=True)
    forge.routes[("POST", STAGE)] = lambda r: httpx.Response(
        413,
        json={"detail": {"code": "attachment_too_large", "message": "attachments[0] is big"}},
    )
    result = await _call(flushing, "notify", {**NOTIFY, "attachments": [{"file_id": MD_ID}]})
    assert result["isError"] is True
    error = result["structuredContent"]["error"]
    assert {key: error[key] for key in ("status", "code", "detail")} == {
        "status": 413,
        "code": "attachment_too_large",
        "detail": "attachment_too_large: attachments[0] is big",
    }
    assert error["message"] == result["content"][0]["text"]


# --------------------------------------------------------------------------- r1 fixes

FEED = "/api/v1/forge/notifications"


async def test_a_key_whose_entry_forge_refused_is_sent_again(flushing, forge) -> None:
    """r1 M1: a refused log entry is not a duplicate; the retry sends and is stored."""
    forge.log_conflicts = [1]
    first = await _call(flushing, "notify", {**NOTIFY, "idempotency_key": "digest-1400"})
    assert first["isError"] is True and "not stored" in first["content"][0]["text"]

    forge.log_conflicts = []
    again = await _call(flushing, "notify", {**NOTIFY, "idempotency_key": "digest-1400"})
    assert again["isError"] is False, again
    result = again["structuredContent"]
    assert result["state"] == "committed"
    assert result["turn_id"] == keyed_notification_turn_id(SESSION_ID, "digest-1400")
    # Two log entries reached Forge (the refused one and the stored one), one turn here.
    assert len(_turns(forge)) == 2
    local = [t for t in flushing._conversation_turns if t.id == result["turn_id"]]
    assert len(local) == 1

    third = await _call(flushing, "notify", {**NOTIFY, "idempotency_key": "digest-1400"})
    assert third["structuredContent"]["state"] == "duplicate"
    assert len(_turns(forge)) == 2


async def test_an_unconfirmed_send_answers_pending_until_forge_stores_it(flushing, forge) -> None:
    forge.log_status = 503
    first = await _call(flushing, "notify", {**NOTIFY, "idempotency_key": "k"})
    assert first["structuredContent"]["state"] == "pending"
    again = await _call(flushing, "notify", {**NOTIFY, "idempotency_key": "k"})
    assert again["structuredContent"]["state"] == "pending"
    assert (
        again["structuredContent"]["notification_id"]
        == first["structuredContent"]["notification_id"]
    )

    forge.log_status = 201
    for _ in range(100):
        if _turns(forge):
            break
        await asyncio.sleep(0.02)
    third = await _call(flushing, "notify", {**NOTIFY, "idempotency_key": "k"})
    assert third["structuredContent"]["state"] == "duplicate"
    assert len(_turns(forge)) == 1


def _restarted_with_local_turn(broker, key: str) -> dict:
    """A broker that restarted: the keyed turn is in its history, its outcome unknown."""
    turn_id = keyed_notification_turn_id(SESSION_ID, key)
    draft = NotificationDraft(kind="milestone", title="Tests green")
    turn = ConversationTurn(
        **build_notification_turn(
            draft, turn_id=turn_id, session_id=SESSION_ID, created_at="2026-12-08T10:00:00+00:00"
        )
    )
    broker._conversation_turns.append(turn)
    return turn.parts[0]["input"]


async def test_after_a_restart_forge_says_whether_the_key_was_sent(flushing, forge) -> None:
    notification = _restarted_with_local_turn(flushing, "nightly")
    asked: list[dict] = []

    def feed(request: httpx.Request) -> httpx.Response:
        asked.append(dict(request.url.params))
        item = {
            "id": notification["notification_id"],
            "session_seq": 7,
            "attachments": [
                {
                    "index": 0,
                    "role": "primary",
                    "kind": "pdf",
                    "mime": "application/pdf",
                    "size": 9,
                    "state": "ready",
                }
            ],
        }
        return httpx.Response(200, json={"items": [item]})

    forge.routes[("GET", FEED)] = feed
    result = await _call(flushing, "notify", {**NOTIFY, "idempotency_key": "nightly"})
    assert result["isError"] is False, result
    duplicate = result["structuredContent"]
    assert duplicate["state"] == "duplicate"
    assert duplicate["notification_id"] == notification["notification_id"]
    assert duplicate["session_seq"] == 7
    assert set(duplicate["attachments"][0]) == {
        "index",
        "file_id",
        "kind",
        "mime",
        "size",
        "sha256",
        "state",
    }
    assert asked == [{"ids": notification["notification_id"], "session_id": SESSION_ID}]
    assert _turns(forge) == []


async def test_after_a_restart_a_key_forge_lacks_is_sent_again(flushing, forge) -> None:
    _restarted_with_local_turn(flushing, "nightly")
    forge.routes[("GET", FEED)] = lambda r: httpx.Response(200, json={"items": []})
    result = await _call(flushing, "notify", {**NOTIFY, "idempotency_key": "nightly"})
    assert result["structuredContent"]["state"] == "committed"
    assert len(_turns(forge)) == 1
    turn_id = keyed_notification_turn_id(SESSION_ID, "nightly")
    assert [t.id for t in flushing._conversation_turns].count(turn_id) == 1


async def test_after_a_restart_an_unreachable_forge_sends_nothing(flushing, forge) -> None:
    _restarted_with_local_turn(flushing, "nightly")
    forge.routes[("GET", FEED)] = lambda r: httpx.Response(503, json={"detail": "down"})
    result = await _call(flushing, "notify", {**NOTIFY, "idempotency_key": "nightly"})
    assert result["isError"] is True
    assert "could not ask Forge" in result["content"][0]["text"]
    assert result["structuredContent"]["error"]["status"] == 503
    assert _turns(forge) == []


async def test_unrelated_keys_do_not_wait_for_each_other(flushing, forge, monkeypatch) -> None:
    """r1 M3: a slow send of one key never holds back another key's send."""
    release = asyncio.Event()
    original = BrokerForgeMcpHost._stage_attachments

    async def staging(self, draft):
        if draft.title == "slow":
            await release.wait()
        return await original(self, draft)

    monkeypatch.setattr(BrokerForgeMcpHost, "_stage_attachments", staging)
    slow = asyncio.create_task(
        _call(flushing, "notify", {**NOTIFY, "title": "slow", "idempotency_key": "a"})
    )
    await asyncio.sleep(0.05)
    quick = await asyncio.wait_for(
        _call(flushing, "notify", {**NOTIFY, "idempotency_key": "b"}), timeout=5
    )
    assert quick["isError"] is False and quick["structuredContent"]["state"] == "committed"
    assert not slow.done()
    release.set()
    assert (await slow)["isError"] is False


async def test_the_same_key_still_waits_for_its_first_send(flushing, forge, monkeypatch) -> None:
    release = asyncio.Event()
    original = BrokerForgeMcpHost._stage_attachments
    calls: list[str] = []

    async def staging(self, draft):
        calls.append(draft.title)
        await release.wait()
        return await original(self, draft)

    monkeypatch.setattr(BrokerForgeMcpHost, "_stage_attachments", staging)
    first = asyncio.create_task(_call(flushing, "notify", {**NOTIFY, "idempotency_key": "a"}))
    second = asyncio.create_task(_call(flushing, "notify", {**NOTIFY, "idempotency_key": "a"}))
    await asyncio.sleep(0.05)
    assert calls == [NOTIFY["title"]]
    release.set()
    states = sorted(r["structuredContent"]["state"] for r in await asyncio.gather(first, second))
    assert states == ["committed", "duplicate"]


# --------------------------------------------------------------------------- r2 fixes


async def test_keyed_send_answers_what_forge_has_for_a_key(flushing, forge) -> None:
    """r2 B: the staging route asks the host before refusing rebuilt bytes."""
    host = flushing._forge_mcp_toolbox().host
    assert await host.keyed_send("daily") is None
    sent = await _call(flushing, "notify", {**NOTIFY, "idempotency_key": "daily"})
    known = await host.keyed_send("daily")
    assert known is not None and known["state"] == "duplicate"
    assert known["notification_id"] == sent["structuredContent"]["notification_id"]


async def test_after_a_restart_a_duplicate_keeps_the_checksum(flushing, forge) -> None:
    """r2 (Codex P2 3): the feed has no sha256; the staged copy gives it back."""
    import hashlib

    _stage(flushing, MD_ID, b"# digest", name="digest.md", durable=True)
    turn_id = keyed_notification_turn_id(SESSION_ID, "nightly")
    draft = NotificationDraft(
        kind="milestone", title="Tests green", attachments=[{"file_id": MD_ID}]
    )
    turn = ConversationTurn(
        **build_notification_turn(
            draft, turn_id=turn_id, session_id=SESSION_ID, created_at="2026-12-08T10:00:00+00:00"
        )
    )
    flushing._conversation_turns.append(turn)
    notification = turn.parts[0]["input"]
    item = {
        "id": notification["notification_id"],
        "session_seq": 3,
        "attachments": [
            {
                "index": 0,
                "role": "primary",
                "kind": "markdown",
                "mime": "text/markdown",
                "size": 8,
                "state": "ready",
            }
        ],
    }
    forge.routes[("GET", FEED)] = lambda r: httpx.Response(200, json={"items": [item]})
    result = await _call(flushing, "notify", {**NOTIFY, "idempotency_key": "nightly"})
    [receipt] = result["structuredContent"]["attachments"]
    assert receipt["file_id"] == MD_ID
    assert receipt["sha256"] == hashlib.sha256(b"# digest").hexdigest()
