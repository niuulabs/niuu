"""The message log's page: who may open it, and what it says (P-35)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI

from niuu.adapters.inbound.message_log_page import (
    PATH,
    MessageLogPage,
    create_message_log_page_router,
)
from niuu.adapters.outbound.tailscale_devices import TailscaleOwnerDevices
from niuu.domain.message_log import KeptEntry, LogPage, LogQuery, MessageEntry, MessageOutcome
from niuu.ports.message_log import MessageLogReader, OwnerDevices
from tests.support.message_log import InMemoryMessageLog, make_log

HOST = "thor.example.ts.net"
PHONE = ("100.64.0.7", 50123)
AT = datetime(2026, 7, 1, 23, 30, tzinfo=UTC)
TARGET = UUID(int=7)


class Reader(MessageLogReader):
    def __init__(self) -> None:
        self.page = LogPage(())
        self.asked: list[LogQuery] = []

    async def read(self, query: LogQuery) -> LogPage:
        self.asked.append(query)
        return self.page


class Phone(OwnerDevices):
    async def include(self, host: str, port: int) -> bool:
        return (host, port) == PHONE


def kept(sender: dict | None = None, **more) -> KeptEntry:
    made = {"sender_proof": "credential", "request_id": "r1", "body": "hello"} | more
    sender = sender or {
        "kind": "agent",
        "sub_kind": "session",
        "id": str(UUID(int=1)),
        "name": "voice",
        "host": "Thor",
    }
    outcome = made.pop("outcome", MessageOutcome("delivered", 200))
    later = made.pop("later", None)
    entry = MessageEntry(TARGET, sender, **({"session_name": "ios"} | made))
    return KeptEntry("msg_1", AT, entry, outcome, AT + timedelta(seconds=2), later)


class World:
    def __init__(self, *, page: bool = True, log=None) -> None:
        self.reader = Reader()
        state = SimpleNamespace()
        if page:
            state.message_log_page = MessageLogPage(
                self.reader,
                Phone(),
                log=log,
                host_name=HOST,
                time_zone=ZoneInfo("Europe/London"),
            )
        self.app = FastAPI()
        self.app.include_router(create_message_log_page_router(SimpleNamespace(state=state)))

    async def ask(self, method: str = "GET", *, client=PHONE, host=f"{HOST}:8080", **more):
        transport = httpx.ASGITransport(app=self.app, client=client)
        async with httpx.AsyncClient(transport=transport, base_url="http://100.64.0.1") as asking:
            headers = {"host": host, **more.pop("headers", {})}
            return await asking.request(method, PATH, headers=headers, **more)


async def test_the_owners_device_reads_an_entry() -> None:
    world = World()
    world.reader.page = LogPage((kept(),), first_at=AT)
    answer = await world.ask()
    assert answer.status_code == 200
    for said in ("voice on Thor → ios", "delivered", "known by its login", "hello", "msg_1"):
        assert said in answer.text
    assert "Thu 02 Jul 2026, 00:30:00" in answer.text  # the owner's own clock
    assert answer.headers["cache-control"] == "no-store"
    assert "default-src 'none'" in answer.headers["content-security-policy"]
    assert "<script" not in answer.text


@pytest.mark.parametrize(
    "asking",
    [
        {"client": ("127.0.0.1", 50123)},
        {"client": ("100.64.0.8", 50123)},
        {"headers": {"x-forwarded-for": PHONE[0]}},
        {"headers": {"forwarded": f"for={PHONE[0]}"}},
        {"headers": {"x-forwarded-host": HOST}},
        {"headers": {"via": "1.1 elsewhere"}},
        {"headers": {"authorization": "Bearer x"}},
        {"headers": {"x-auth-user-id": "owner"}},
        {"headers": {"x-forge-session": "s"}},
        {"headers": {"tailscale-user-login": "owner"}},
        {"headers": {"origin": "http://elsewhere.example"}},
        {"headers": {"origin": "null"}},
        # Another name for this address makes the page part of that name's site.
        {"host": "elsewhere.example:8080"},
        {"host": "thor.example.ts.net.elsewhere.example"},
        {"host": f"elsewhere@{HOST}"},
        {"host": f"{HOST}:"},
        {"host": f"{HOST}/elsewhere"},
    ],
)
async def test_everybody_else_finds_no_such_page(asking) -> None:
    world = World()
    world.reader.page = LogPage((kept(),))
    for method in ("GET", "POST"):
        answer = await world.ask(method, **asking)
        assert (answer.status_code, answer.json()) == (404, {"detail": "Not Found"})
    assert world.reader.asked == []


async def test_a_second_origin_is_refused() -> None:
    world = World()
    transport = httpx.ASGITransport(app=world.app, client=PHONE)
    async with httpx.AsyncClient(transport=transport, base_url="http://100.64.0.1") as asking:
        host, own = ("host", f"{HOST}:8080"), ("origin", f"http://{HOST}:8080")
        assert (await asking.post(PATH, headers=[host, own])).status_code == 200
        answer = await asking.post(PATH, headers=[host, own, ("origin", "http://elsewhere")])
    assert answer.status_code == 404


async def test_without_listed_devices_there_is_no_page() -> None:
    assert (await World(page=False).ask()).status_code == 404


async def test_a_text_full_of_html_is_text() -> None:
    evil = "<script>alert(1)</script>\"'&"
    world = World()
    sender = {"kind": "agent", "sub_kind": "automation", "name": evil, "host": evil, "id": evil}
    world.reader.page = LogPage(
        (kept(sender, body=evil, session_name=evil, session_host=evil, request_id=evil),)
    )
    fields = dict.fromkeys(("sender", "recipient", "words"), evil)
    answer = await world.ask("POST", data=fields, headers={"origin": f"http://{HOST}:8080"})
    assert answer.status_code == 200
    assert "<script" not in answer.text
    assert answer.text.count("&lt;script&gt;alert(1)&lt;/script&gt;&quot;&#x27;&amp;") >= 8


async def test_how_forge_knows_the_sender_is_shown() -> None:
    world = World()
    sender = {"kind": "agent", "sub_kind": "automation", "name": "lexi", "host": "Spark", "id": "s"}
    world.reader.page = LogPage((kept(sender, sender_proof="named"),))
    text = (await world.ask()).text
    assert "lexi on Spark (s) → ios" in text and "by its own word" in text
    world.reader.page = LogPage(
        (kept({"kind": "agent", "sub_kind": "unknown"}, sender_proof="inferred", body=None),)
    )
    text = (await world.ask()).text
    assert "guessed from the request number" in text and "The text isn&#x27;t kept" not in text
    assert "The text isn't kept here." in text


@pytest.mark.parametrize(
    ("sender", "proof", "shown"),
    [
        ({"kind": "user"}, "named", "you, as stated → ios"),
        ({"kind": "user"}, "answer", "you, as stated → ios"),
        (
            {"kind": "agent", "sub_kind": "voice_call"},
            "inferred",
            "you, as stated, by voice → ios",
        ),
        (
            {"kind": "agent", "sub_kind": "voice_call", "name": "Lexi", "id": "c1"},
            "named",
            "you, as stated, by voice, named Lexi (c1) → ios",
        ),
    ],
)
async def test_you_are_shown_as_stated(sender, proof, shown) -> None:
    world = World()
    world.reader.page = LogPage((kept(sender, sender_proof=proof, body=None),))
    text = (await world.ask()).text
    assert f"<h2>{shown}</h2>" in text


async def test_what_became_of_it() -> None:
    world = World()
    world.reader.page = LogPage(
        (
            kept(outcome=MessageOutcome("refused", 409, "session_stopping")),
            kept(outcome=MessageOutcome("pending", 202), later="delivered"),
        )
    )
    text = (await world.ask()).text
    assert "refused: session_stopping" in text
    assert "pending, 00:30:02; later delivered" in text


async def test_the_fields_become_a_search() -> None:
    world = World()
    fields = {"sender": " voice ", "recipient": "ios", "since": "2026-07-01", "words": "two words"}
    await world.ask("POST", data=fields)
    (query,) = world.reader.asked
    assert (query.sender, query.recipient, query.words) == ("voice", "ios", ("two", "words"))
    # One day by the owner's clock.
    assert query.since == datetime(2026, 6, 30, 23, tzinfo=UTC)
    assert query.until == datetime(2026, 7, 1, 23, tzinfo=UTC)
    answer = await world.ask("POST", data={"since": "yesterday"})
    assert "Nothing was searched" in answer.text and len(world.reader.asked) == 1


async def test_older_goes_on_after_the_last_one() -> None:
    world = World()
    world.reader.page = LogPage((kept(),), more=True)
    text = (await world.ask("POST", data={"sender": "voice"})).text
    assert "There are more." in text
    assert f'name="after_at" value="{AT.isoformat()}"' in text
    fields = {"sender": "voice", "after_at": AT.isoformat(), "after_id": "msg_1"}
    await world.ask("POST", data=fields)
    assert world.reader.asked[-1].after == (AT, "msg_1")


async def test_a_search_that_ran_out_of_time_never_says_nothing_found() -> None:
    world = World()
    world.reader.page = LogPage((), searched_back_to=AT)
    text = (await world.ask("POST", data={"words": "rare"})).text
    assert "Not finished" in text and "back to Thu 02 Jul 2026, 00:30" in text
    assert "Nothing found" not in text
    world.reader.page = LogPage(())
    assert "Nothing found." in (await world.ask()).text


async def test_the_gaps_are_at_the_top() -> None:
    store = InMemoryMessageLog()
    log = make_log(store)
    store.fault = RuntimeError("gone")
    await log.message(kept().entry).leaving()
    text = (await World(log=log).ask()).text
    assert "Complete except for reported gaps" in text and "1 messages without an entry" in text
    assert "switched off" in (await World().ask()).text


async def test_a_form_has_an_end() -> None:
    answer = await World().ask("POST", content=b"words=" + b"x" * 20_000)
    assert answer.status_code == 413


class Daemon:
    """Tailscale's local socket."""

    def __init__(self, path) -> None:
        self.path = str(path)
        self.node: dict | None = {"User": 42, "StableID": "nPhone1CNTRL"}
        self.asked: list[str] = []
        self.silent = False

    async def __aenter__(self) -> Daemon:
        self.server = await asyncio.start_unix_server(self._answer, self.path)
        return self

    async def __aexit__(self, *exc) -> None:
        self.server.close()

    async def _answer(self, reader, writer) -> None:
        self.asked.append((await reader.readuntil(b"\r\n\r\n")).decode().split()[1])
        if self.silent:
            await asyncio.sleep(0.5)
        body = json.dumps({"Node": self.node}).encode()
        status = b"200 OK" if self.node is not None else b"404 Not Found"
        head = b"HTTP/1.1 %s\r\nContent-Length: %d\r\nConnection: close\r\n\r\n"
        writer.write(head % (status, len(body)) + body)
        await writer.drain()
        writer.close()


def listed(daemon: Daemon) -> TailscaleOwnerDevices:
    return TailscaleOwnerDevices(["42:nPhone1CNTRL"], socket_path=daemon.path, timeout_seconds=0.2)


async def test_the_daemon_says_whose_device_it_is(tmp_path) -> None:
    async with Daemon(tmp_path / "s") as daemon:
        devices = listed(daemon)
        assert await devices.include(*PHONE)
        assert await devices.include("::ffff:100.64.0.7", 50123)
        assert daemon.asked == ["/localapi/v0/whois?addr=100.64.0.7%3A50123"] * 2
        ahead = (datetime.now(UTC) + timedelta(days=1)).isoformat()
        daemon.node["KeyExpiry"] = ahead.replace("+00:00", "Z")
        assert await devices.include(*PHONE)
        daemon.node["KeyExpiry"] = "0001-01-01T00:00:00Z"
        assert await devices.include("fd7a:115c:a1e0::7", 50123)


@pytest.mark.parametrize(
    "node",
    [
        None,
        {"User": 42, "StableID": "nOther1CNTRL"},
        {"User": 43, "StableID": "nPhone1CNTRL"},
        {"User": 42, "StableID": "nPhone1CNTRL", "Tags": ["tag:server"]},
        {"User": 42, "StableID": "nPhone1CNTRL", "Sharer": 9},
        {"User": 42, "StableID": "nPhone1CNTRL", "Hostinfo": {"ShareeNode": True}},
        {"User": 42, "StableID": "nPhone1CNTRL", "Hostinfo": "odd"},
        {"User": 42, "StableID": "nPhone1CNTRL", "Expired": True},
        {"User": 42, "StableID": "nPhone1CNTRL", "KeyExpiry": "2020-01-01T00:00:00Z"},
        {"User": 42, "StableID": "nPhone1CNTRL", "KeyExpiry": "soon"},
    ],
)
async def test_any_doubt_is_a_no(tmp_path, node) -> None:
    async with Daemon(tmp_path / "s") as daemon:
        daemon.node = node
        assert not await listed(daemon).include(*PHONE)


async def test_who_does_not_come_from_the_tailnet_is_not_asked_about(tmp_path) -> None:
    async with Daemon(tmp_path / "s") as daemon:
        for host, port in (("127.0.0.1", 5), ("192.168.1.4", 5), ("a name", 5), (PHONE[0], 0)):
            assert not await listed(daemon).include(host, port)
        assert daemon.asked == []
        daemon.silent = True
        assert not await listed(daemon).include(*PHONE)
    gone = TailscaleOwnerDevices(["42:x"], socket_path=str(tmp_path / "n"), timeout_seconds=0.2)
    assert not await gone.include(*PHONE)
