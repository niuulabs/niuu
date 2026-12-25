"""The front door's part of the message log: what never reaches this Forge's send route (P-35)."""

from __future__ import annotations

import json
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
import respx
from httpx import Response

from niuu.adapters.inbound import rest_volundr as front_door
from niuu.domain.guild_membership import GuildMembership
from tests.support.forge_session import OWNER, TENANT
from tests.support.message_log import InMemoryMessageLog, make_log
from tests.test_adapters import test_rest as rest_tests
from tests.test_niuu import test_rest_volundr_session_relay as relay
from tests.test_niuu.test_rest_volundr_session_relay import DELIVERED, GUILD, REMOTE, TARGET
from volundr.domain.models import SessionStatus
from volundr.domain.projects import SessionCoordination

TEXT = "the words of the message"
SENT = f"/api/v1/forge/sessions/{TARGET}/messages"
KNOWN = f"{REMOTE}/api/v1/forge/sessions/{TARGET}"
#: Another machine's Forge calls with its owner's login, not a session's.
MACHINE = {"x-auth-user-id": OWNER, "x-auth-tenant": TENANT}


class Door:
    """The front door of a machine called "local", with the log on or off."""

    def __init__(self, *, logging: bool = True, **guild) -> None:
        self.store = InMemoryMessageLog()
        self.log = make_log(self.store) if logging else None
        self.guild = guild

    async def open(self) -> Door:
        build = relay.build_forge_app

        def _build(**more):
            self.forge = build(message_log=self.log, **more)
            return self.forge

        with patch.object(relay, "build_forge_app", _build):
            self.client, self.sender, self.auth = await relay._guild(**self.guild)
        return self

    def send(self, path: str = SENT, *, by_session: bool = True, **body) -> httpx.Response:
        return self.client.post(
            path, json={"content": TEXT, **body}, headers=self.auth if by_session else MACHINE
        )


def remote(status: int = 200, answer: dict | None = None, **headers: str):
    respx.get(KNOWN).mock(return_value=Response(200, json={"id": TARGET, "name": "far away"}))
    return respx.post(f"{KNOWN}/messages/relayed").mock(
        return_value=Response(status, json=answer or DELIVERED, headers=headers)
    )


@respx.mock
async def test_to_another_machine_one_entry_with_both_names() -> None:
    door = await Door().open()
    relayed = remote()
    assert door.send().status_code == 200
    row = door.store.only
    assert row.entry.sender["name"] == "voice" and row.entry.sender["host"] == "Instance local"
    assert row.entry.sender_session_id == door.sender.id
    assert row.entry.sender_proof == "credential"
    assert (row.entry.session_host, row.entry.session_name) == ("Instance remote", "far away")
    assert (row.outcome.outcome, row.text) == ("delivered", TEXT)
    # Both machines speak of the message by the same number.
    assert json.loads(relayed.calls.last.request.content)["request_id"] == row.entry.request_id


@respx.mock
async def test_the_entry_is_there_before_it_leaves_and_without_its_text() -> None:
    door = await Door().open()
    seen = []

    def _look(request: httpx.Request) -> Response:
        seen.append((door.store.only.outcome.outcome, door.store.only.text))
        return Response(200, json=DELIVERED)

    remote().mock(side_effect=_look)
    door.send()
    assert seen == [("unknown", None)]


@pytest.mark.parametrize(
    ("status", "outcome", "text"),
    [
        (403, "refused", None),
        (404, "refused", None),
        (409, "refused", TEXT),
        (502, "unknown", TEXT),
        (202, "pending", TEXT),
    ],
)
@respx.mock
async def test_the_other_machines_answer_decides(status, outcome, text) -> None:
    door = await Door().open()
    remote(status, {"status": "pending", "detail": "why"})
    assert door.send(request_id="r1").status_code == status
    assert (door.store.only.outcome.outcome, door.store.only.text) == (outcome, text)


@respx.mock
async def test_a_silent_machine_leaves_unknown() -> None:
    door = await Door().open()
    remote().mock(side_effect=httpx.ReadTimeout("silent"))
    with pytest.raises(httpx.ReadTimeout):  # an error, as without the log
        door.send()
    assert (door.store.only.outcome.outcome, door.store.only.text) == ("unknown", TEXT)


@respx.mock
async def test_a_machine_that_is_silent_before_it_leaves_was_not_sent_to() -> None:
    door = await Door().open()
    respx.get(KNOWN).mock(side_effect=httpx.ConnectTimeout("silent"))
    with pytest.raises(httpx.ConnectTimeout):
        door.send()
    row = door.store.only
    assert (row.outcome.outcome, row.outcome.reason, row.text) == (
        "refused",
        "internal_error",
        None,
    )


@respx.mock
async def test_a_session_nobody_knows() -> None:
    door = await Door(with_remote=False).open()
    assert door.send().status_code == 404
    row = door.store.only
    assert (row.outcome.reason, row.text) == ("session_not_found", None)
    assert row.entry.sender["name"] == "voice"


async def test_naming_an_unknown_machine() -> None:
    door = await Door().open()
    assert door.send(f"{SENT}?instance_id=elsewhere").status_code == 404
    assert door.store.only.outcome.outcome == "refused"


@respx.mock
async def test_through_the_guild_of_this_machine() -> None:
    door = await Door(
        membership=GuildMembership(guild_url=GUILD, instance=None), with_remote=False
    ).open()
    respx.post(f"{GUILD}{SENT}/relayed").mock(return_value=Response(200, json=DELIVERED))
    assert door.send().status_code == 200
    assert (door.store.only.entry.session_host, door.store.only.text) == (GUILD, TEXT)


@respx.mock
async def test_a_message_that_comes_back_to_its_own_door_has_one_entry() -> None:
    """A Guild's own address leads to itself."""
    door = await Door(
        membership=GuildMembership(guild_url=GUILD, instance=None), with_remote=False
    ).open()

    def _back(request: httpx.Request) -> Response:
        inner = door.client.post(
            f"{SENT}/relayed",
            content=request.content,
            headers={"content-type": "application/json", **MACHINE},
        )
        return Response(inner.status_code, json=inner.json())

    respx.post(f"{GUILD}{SENT}/relayed").mock(side_effect=_back)
    respx.get(f"{GUILD}/api/v1/forge/sessions/{TARGET}").mock(return_value=Response(404))
    assert door.send().status_code == 404
    assert door.store.only.outcome.reason == "session_not_found"


@respx.mock
async def test_a_message_that_comes_back_and_is_delivered_here_has_one_entry() -> None:
    door = await Door(
        membership=GuildMembership(guild_url=GUILD, instance=None), with_remote=False
    ).open()
    target = await door.forge.session(
        "ios",
        status=SessionStatus.RUNNING,
        chat_endpoint="ws://localhost:8080/s/ios/session",
        coordination=SessionCoordination(project_id=relay.PROJECT, role="worker"),
    )
    path = f"/api/v1/forge/sessions/{target.id}/messages"
    returned = []

    def _back(request: httpx.Request) -> Response:
        inner = door.client.post(
            f"{path}/relayed",
            content=request.content,
            headers={"content-type": "application/json", **MACHINE},
        )
        returned.append(inner.status_code)
        return Response(inner.status_code, json=inner.json())

    respx.post(f"{GUILD}{path}/relayed").mock(side_effect=_back)
    ack = {"type": "user_delivered", "status": "delivered"}
    with patch(
        "websockets.asyncio.client.connect", new=rest_tests.TestSessionMessages._ack_connect(ack)
    ):
        # A name only the Guild knows, and the Guild is this very machine.
        assert door.send(f"{path}?instance_id=elsewhere").status_code == 200
    assert returned == [200]
    row = door.store.only
    assert row.entry.session_host is None  # it was for this machine after all
    assert (row.outcome.outcome, row.text) == ("delivered", TEXT)


@respx.mock
async def test_a_repeat_while_the_first_is_passed_on_has_an_entry_of_its_own() -> None:
    door = await Door().open()
    far = remote()
    attested = {"session_id": str(uuid4()), "session_name": "x", "instance_name": "Spark"}
    body = {"content": TEXT, "request_id": "same", "sender": attested}

    def _repeated(request: httpx.Request) -> Response:
        far.mock(return_value=Response(200, json=DELIVERED))
        assert door.client.post(f"{SENT}/relayed", json=body, headers=MACHINE).status_code == 200
        return Response(200, json=DELIVERED)

    far.mock(side_effect=_repeated)
    assert door.client.post(f"{SENT}/relayed", json=body, headers=MACHINE).status_code == 200
    assert [r.outcome.outcome for r in door.store.rows.values()] == ["delivered"] * 2


async def test_a_message_the_forge_in_this_process_never_took_has_an_entry() -> None:
    door = await Door(with_remote=False).open()
    target = await door.forge.session("ios", status=SessionStatus.RUNNING)
    inside = front_door._request_embedded

    async def _broken(app, *, method: str, **more):
        if method == "POST":
            raise ConnectionError("gone")
        return await inside(app, method=method, **more)

    with patch.object(front_door, "_request_embedded", _broken), pytest.raises(ConnectionError):
        door.send(f"/api/v1/forge/sessions/{target.id}/messages")
    row = door.store.only
    assert (row.outcome.reason, row.text) == ("internal_error", None)


@respx.mock
async def test_a_message_passed_on_for_another_machine_has_an_entry_here() -> None:
    """The sender's machine and the recipient's may both be older and keep none."""
    door = await Door().open()
    respx.get(KNOWN).mock(return_value=Response(200, json={"id": TARGET, "name": "far away"}))
    respx.post(f"{KNOWN}/messages/relayed").mock(return_value=Response(200, json=DELIVERED))
    sender = {"session_id": str(uuid4()), "session_name": "mini", "instance_name": "mini-m6"}
    answer = door.send(f"{SENT}/relayed", by_session=False, sender=sender)
    assert answer.status_code == 200, answer.text
    row = door.store.only
    assert (row.entry.sender_proof, row.entry.sender["host"]) == ("relay", "mini-m6")
    assert (row.outcome.outcome, row.text) == ("delivered", TEXT)


async def test_a_message_for_this_machine_has_one_entry_though_both_doors_see_it() -> None:
    door = await Door(with_remote=False).open()
    target = await door.forge.session(
        "ios", status=SessionStatus.RUNNING, chat_endpoint="ws://localhost:8080/s/ios/session"
    )
    ack = {"type": "user_delivered", "status": "delivered"}
    path = f"/api/v1/forge/sessions/{target.id}/messages"
    with patch(
        "websockets.asyncio.client.connect", new=rest_tests.TestSessionMessages._ack_connect(ack)
    ):
        assert door.send(path).status_code == 200
    row = door.store.only
    assert (row.entry.session_host, row.text) == (None, TEXT)
    assert row.entry.sender_proof == "credential"
    assert (row.outcome.outcome, row.entry.sender["host"]) == ("delivered", "Instance local")

    door.store.rows.clear()
    await door.forge.set_status(target.id, SessionStatus.STOPPING)
    assert door.send(path).status_code == 409  # a refusal of the send route, once as well
    assert door.store.only.outcome.reason == "session_stopping"


@respx.mock
async def test_a_log_that_fails_changes_no_answer_at_the_front_door() -> None:
    door = await Door().open()
    door.store.fault = RuntimeError("no such table")
    remote()
    assert door.send().status_code == 200
    assert door.log.health()["gaps"] == 1


@respx.mock
async def test_with_the_log_off_nothing_that_leaves_or_returns_is_different() -> None:
    """Byte for byte: the same answers, and the same request to the other machine."""
    seen = []
    for logging in (False, True):
        door = await Door(logging=logging).open()
        for status, answer in (
            (200, DELIVERED),
            (202, {"status": "pending"}),
            (403, {"detail": "not yours"}),
            (404, {"detail": "gone"}),
            (409, {"detail": "stopping"}),
        ):
            sent = remote(status, answer, **{"x-forge-error-code": "a_code"})
            got = door.send(request_id="r1")
            body = json.loads(sent.calls.last.request.content)
            body["sender"].pop("session_id")  # each door has a session of its own
            seen.append((logging, status, got.status_code, got.content, dict(got.headers), body))
    off = [row[1:] for row in seen if not row[0]]
    assert off == [row[1:] for row in seen if row[0]]

    door = await Door(logging=False).open()
    sent = remote()
    door.send()
    assert "request_id" not in json.loads(sent.calls.last.request.content)
    assert door.store.rows == {}
