"""open-url (LEX-3033): validate, record the card, resolve once, expire once, rebuild.

Route-level tests drive the real broker app (like present-file's); the asynchronous
parts (``--wait``, the expiry timer, the rebuild after a restart) run the book against
a small fake broker on one event loop.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from niuu.domain.notifications import NOTIFICATION_TOOL_NAME
from niuu.domain.open_url import OpenUrlRefusedError, normalize_open_url
from skuld.config import OpenUrlConfig
from skuld.open_url import OpenUrlBook

T0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)


class Clock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock(monkeypatch):
    from skuld import broker_api as api_mod

    fake = Clock()
    monkeypatch.setattr(api_mod.open_url_book, "clock", fake)
    return fake


@pytest.fixture
def client(monkeypatch, module_broker_runtime, clock):
    from skuld import broker as bmod
    from skuld import broker_api as api_mod

    logged: list = []
    broadcast: list = []

    async def _fake_broadcast(frame):
        broadcast.append(frame)

    monkeypatch.setattr(bmod.broker, "_enqueue_event_log", logged.append)
    monkeypatch.setattr(bmod.broker, "_save_conversation_history", lambda: None)
    monkeypatch.setattr(bmod.broker._channels, "broadcast", _fake_broadcast)
    monkeypatch.setattr(bmod.broker, "_conversation_turns", [])
    monkeypatch.setattr(bmod.broker._settings.session, "name", "lex-3033-worker")
    api_mod.open_url_book.clear()
    c = TestClient(
        bmod.app,
        headers={
            "authorization": module_broker_runtime.authorization,
            "x-niuu-room-role": "owner",
        },
    )
    c.logged = logged  # type: ignore[attr-defined]
    c.broadcast = broadcast  # type: ignore[attr-defined]
    yield c
    api_mod.open_url_book.clear()


def _turns():
    from skuld import broker as bmod

    return bmod.broker._conversation_turns


def _results(request_id: str) -> list[dict]:
    return [
        json.loads(part["content"])
        for turn in _turns()
        for part in turn.parts
        if part.get("type") == "tool_result" and part.get("tool_use_id") == request_id
    ]


def _create(client, **body) -> dict:
    response = client.post("/api/open-url", json={"url": "https://example.com/x", **body})
    assert response.status_code == 200, response.text
    return response.json()


RESULT = {"outcome": "opened", "device": "iphone", "device_name": "Damien's iPhone"}
#: Forge's proxied call carries the user's credential, never the broker's loopback token.
FORGE_CALL = {"authorization": "Bearer user-jwt-from-forge", "x-niuu-room-role": "owner"}


def _post_result(client, request_id: str, *, json: dict, headers: dict | None = None):
    return client.post(
        f"/api/open-url/{request_id}/result", json=json, headers={**FORGE_CALL, **(headers or {})}
    )


# --------------------------------------------------------------------------- validation


@pytest.mark.parametrize(
    ("url", "code"),
    [
        ("ftp://example.com/file", "scheme"),
        ("javascript:alert(1)", "scheme"),
        ("lexi://open", "scheme"),
        ("https://user:pass@example.com/", "userinfo"),
        ("https://token@example.com/", "userinfo"),
        ("https://example.com/" + "a" * 2048, "length"),
        ("https:///no-host", "host"),
        ("https://", "host"),
        ("https://example.com:99999/", "host"),
        ("https://exa mple.com/", "chars"),
        ("https://example.com/a b", "chars"),
        ("https://example.com/\n", "chars"),
        ("https://example.com/\x00", "chars"),
        ("https://exa​mple.com/", "chars"),
        ("https://example.com/‮gnp.exe", "chars"),
    ],
)
def test_each_refusal_is_a_400_with_its_code_and_emits_nothing(client, url, code):
    response = client.post("/api/open-url", json={"url": url, "reason": "r"})
    assert response.status_code == 400, response.text
    assert response.json()["code"] == code
    assert url not in response.text  # never echo a URL that may hold a token
    assert _turns() == [] and client.logged == [] and client.broadcast == []


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"reason": "x" * 281}, "reason"),
        ({"reason": "bidi ‮ trick"}, "reason"),
        ({"ttl": 0}, "ttl"),
        ({"ttl": 3601}, "ttl"),
        ({"ttl": "600"}, "ttl"),
    ],
)
def test_reason_and_ttl_are_validated(client, body, code):
    response = client.post("/api/open-url", json={"url": "https://example.com/", **body})
    assert response.status_code == 400
    assert response.json()["code"] == code


def test_missing_url_is_refused(client):
    response = client.post("/api/open-url", json={})
    assert response.status_code == 400 and response.json()["code"] == "host"


def test_idn_hosts_are_stored_ascii_and_shown_decoded():
    target = normalize_open_url("HTTPS://Bücher.Example:8443/päth?q=ü#frä")
    assert target.url == "https://xn--bcher-kva.example:8443/p%C3%A4th?q=%C3%BC#fr%C3%A4"
    assert target.display_host == "bücher.example"
    assert target.host == "xn--bcher-kva.example"
    punycode = normalize_open_url("https://xn--bcher-kva.example/")
    assert punycode.display_host == "bücher.example"
    v6 = normalize_open_url("http://[::1]:8080/a")
    assert v6.url == "http://[::1]:8080/a" and v6.display_host == "::1"
    with pytest.raises(OpenUrlRefusedError) as excinfo:
        normalize_open_url(None)
    assert excinfo.value.code == "host"


def test_create_and_status_need_the_loopback_token(client):
    assert (
        client.post(
            "/api/open-url", json={"url": "https://example.com/"}, headers={"authorization": ""}
        ).status_code
        == 401
    )
    created = _create(client)
    assert (
        client.get(
            f"/api/open-url/{created['request_id']}", headers={"authorization": "Bearer nope"}
        ).status_code
        == 401
    )


# --------------------------------------------------------------------------- the card


def test_a_request_emits_the_contract_tool_use_turn_and_an_attention_notice(client, clock):
    created = _create(client, url="https://example.com/login?next=/home", reason="Sign in")
    request_id = created["request_id"]
    assert request_id.startswith("ou_") and len(request_id) == 35
    assert created["status"] == "pending"
    assert created["expires_at"] == "2026-12-07T12:10:00Z"
    assert created["display_host"] == "example.com"
    assert created["default_wait_seconds"] == 90

    card, notice = _turns()
    assert card.role == "assistant"
    assert card.parts == [
        {
            "id": request_id,
            "name": "open_url",
            "type": "tool_use",
            "input": {
                "request_id": request_id,
                "url": "https://example.com/login?next=/home",
                "display_host": "example.com",
                "reason": "Sign in",
                "expires_at": "2026-12-07T12:10:00Z",
                "session_name": "lex-3033-worker",
            },
        }
    ]
    assert card.metadata["open_url"] is True
    # The same turn is durable (event log) and live (broadcast).
    assert client.logged[0]["turn"]["parts"] == card.parts
    assert client.broadcast[0]["turn"]["id"] == card.id

    part = notice.parts[0]
    assert part["name"] == NOTIFICATION_TOOL_NAME
    assert part["input"]["kind"] == "attention"
    assert part["input"]["title"] == "lex-3033-worker wants to open example.com"
    assert part["input"]["body"] == "Sign in"
    assert part["input"]["correlation_id"] == request_id
    assert part["input"]["question"] is False

    state = client.get(f"/api/open-url/{request_id}").json()
    assert state == {
        "request_id": request_id,
        "status": "pending",
        "expires_at": "2026-12-07T12:10:00Z",
    }


def test_unknown_or_malformed_ids_are_404(client):
    assert client.get("/api/open-url/ou_" + "0" * 32).status_code == 404
    assert client.get("/api/open-url/not-an-id").status_code == 404
    assert _post_result(client, "ou_" + "0" * 32, json=RESULT).status_code == 404


# --------------------------------------------------------------------------- results


def test_pending_to_opened_through_the_result_route(client, clock):
    request_id = _create(client)["request_id"]
    clock.advance(30)
    response = _post_result(client, request_id, json=RESULT)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "request_id": request_id,
        "status": "opened",
        "device": "iphone",
        "device_name": "Damien's iPhone",
        "resolved_at": "2026-12-07T12:00:30Z",
        "expires_at": "2026-12-07T12:10:00Z",
    }
    assert _results(request_id) == [
        {
            "status": "opened",
            "device": "iphone",
            "device_name": "Damien's iPhone",
            "resolved_at": "2026-12-07T12:00:30Z",
        }
    ]
    result_turn, resolving = _turns()[-2:]
    assert result_turn.parts[0]["type"] == "tool_result"
    assert result_turn.metadata["open_url"] is True
    assert result_turn.content == "Opened on Damien's iPhone: example.com"
    assert [frame["turn"]["id"] for frame in client.logged[-2:]] == [result_turn.id, resolving.id]
    # r1 L2: an info notice resolving the attention one (same correlation id).
    (part,) = resolving.parts
    assert part["name"] == NOTIFICATION_TOOL_NAME
    assert part["input"]["kind"] == "info"
    assert part["input"]["title"] == "Opened on Damien's iPhone: example.com"
    assert part["input"]["correlation_id"] == request_id
    assert part["input"]["resolves"] == [request_id]
    assert client.get(f"/api/open-url/{request_id}").json()["status"] == "opened"
    # Opened requests do not expire later.
    clock.advance(3600)
    assert client.get(f"/api/open-url/{request_id}").json()["status"] == "opened"
    assert len(_results(request_id)) == 1


def test_the_second_result_is_409_with_the_first_device(client):
    request_id = _create(client)["request_id"]
    assert _post_result(client, request_id, json=RESULT).status_code == 200
    later = _post_result(client, request_id, json={"outcome": "declined", "device": "mac"})
    assert later.status_code == 409
    body = later.json()
    assert body["status"] == "opened" and body["device"] == "iphone"
    assert "already opened on iphone" in body["detail"]
    assert len(_results(request_id)) == 1


def test_declined_is_recorded(client):
    request_id = _create(client)["request_id"]
    response = _post_result(client, request_id, json={"outcome": "declined", "device": "mac"})
    assert response.status_code == 200
    assert _results(request_id)[0]["status"] == "declined"
    assert _results(request_id)[0]["device"] == "mac"
    assert "device_name" not in _results(request_id)[0]


def test_a_result_after_expiry_is_410_and_expiry_is_recorded_once(client, clock):
    request_id = _create(client, ttl=60)["request_id"]
    clock.advance(61)
    late = _post_result(client, request_id, json=RESULT)
    assert late.status_code == 410
    assert late.json()["status"] == "expired"
    assert "device" not in late.json()
    again = _post_result(client, request_id, json=RESULT)
    assert again.status_code == 410
    assert client.get(f"/api/open-url/{request_id}").json()["status"] == "expired"
    assert _results(request_id) == [{"status": "expired", "resolved_at": "2026-12-07T12:01:01Z"}]


def test_a_status_read_expires_lazily_once(client, clock):
    request_id = _create(client, ttl=60)["request_id"]
    clock.advance(60)
    assert client.get(f"/api/open-url/{request_id}").json()["status"] == "expired"
    assert client.get(f"/api/open-url/{request_id}").json()["status"] == "expired"
    assert len(_results(request_id)) == 1


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"outcome": "maybe", "device": "iphone"}, "outcome"),
        ({"outcome": "opened", "device": "watch"}, "device"),
        ({"outcome": "opened"}, "device"),
        ({"outcome": "opened", "device": "mac", "device_name": "x" * 121}, "device"),
    ],
)
def test_a_bad_result_body_is_400_and_keeps_the_request_pending(client, body, code):
    request_id = _create(client)["request_id"]
    response = _post_result(client, request_id, json=body)
    assert response.status_code == 400 and response.json()["code"] == code
    assert client.get(f"/api/open-url/{request_id}").json()["status"] == "pending"


def test_a_viewer_cannot_post_a_result(client):
    request_id = _create(client)["request_id"]
    response = _post_result(client, request_id, json=RESULT, headers={"x-niuu-room-role": "viewer"})
    assert response.status_code == 403


# --------------------------------------------------------------------------- privacy


def test_logs_name_the_id_scheme_and_host_only(client, caplog):
    caplog.set_level(logging.DEBUG)
    secret_url = "https://example.org/cb/path-secret?code=SECRETCODE&state=abc#frag-token"
    request_id = _create(client, url=secret_url)["request_id"]
    _post_result(client, request_id, json=RESULT)
    client.post("/api/open-url", json={"url": "ftp://example.org/x?code=SECRETCODE"})
    text = "\n".join(record.getMessage() for record in caplog.records)
    assert f"{request_id} requested https://example.org" in text
    assert "refused (scheme)" in text
    for leaked in ("SECRETCODE", "frag-token", "path-secret", "state=abc"):
        assert leaked not in text
    # The transcript keeps the full URL: the user must see what they open.
    assert _turns()[0].parts[0]["input"]["url"] == secret_url


# --------------------------------------------------------------------------- async book


class FakeBroker:
    def __init__(self, *, durable: bool = True) -> None:
        self.session_id = "00000000-0000-4000-8000-0000000000aa"
        self.volundr_api_url = "http://forge.test" if durable else ""
        self._settings = SimpleNamespace(
            open_url=OpenUrlConfig(),
            session=SimpleNamespace(name="fake-session"),
            event_log_enabled=durable,
        )
        self._conversation_turns: list = []
        self._channels = SimpleNamespace(broadcast=self._broadcast)
        self.broadcast: list = []

    def _append_turn(self, turn):
        self._conversation_turns.append(turn)
        return None

    async def _broadcast(self, frame):
        self.broadcast.append(frame)


def _book_results(broker: FakeBroker, request_id: str) -> list[dict]:
    return [
        json.loads(part["content"])
        for turn in broker._conversation_turns
        for part in turn.parts
        if part.get("type") == "tool_result" and part.get("tool_use_id") == request_id
    ]


async def test_wait_returns_when_the_app_answers():
    broker = FakeBroker()
    book = OpenUrlBook(lambda: broker)
    created = await book.create({"url": "https://example.com/", "reason": "login"})
    request = book.lookup(created["request_id"])
    waiter = asyncio.create_task(book.wait(request, 30))
    await asyncio.sleep(0)
    assert not waiter.done()
    code, _ = await book.result(request, {"outcome": "opened", "device": "mac"})
    assert code == 200
    await asyncio.wait_for(waiter, timeout=5)
    assert request.status == "opened"
    book.clear()


async def test_wait_ends_unresolved_when_its_time_runs_out():
    broker = FakeBroker()
    book = OpenUrlBook(lambda: broker)
    created = await book.create({"url": "https://example.com/"})
    request = book.lookup(created["request_id"])
    await book.wait(request, 0.05)
    assert request.status == "pending"
    book.clear()


async def test_the_timer_expires_a_request_once():
    broker = FakeBroker()
    book = OpenUrlBook(lambda: broker)
    created = await book.create({"url": "https://example.com/", "ttl": 1})
    request_id = created["request_id"]
    # Expire it by the timer without waiting a second: fire the armed handle's callback.
    book.clock = lambda: T0.replace(year=2100)
    handle = book._timers[request_id]
    handle._run()
    await asyncio.gather(*book._tasks)
    assert book.requests[request_id].status == "expired"
    await book.settle_expiry(book.requests[request_id])
    assert len(_book_results(broker, request_id)) == 1
    assert request_id not in book._timers


async def test_no_durable_log_means_notified_false():
    broker = FakeBroker(durable=False)
    book = OpenUrlBook(lambda: broker)
    created = await book.create({"url": "https://example.com/"})
    assert created["notified"] is False
    book.clear()


async def test_rebuild_after_a_restart_keeps_pending_pending_and_expires_the_overdue():
    broker = FakeBroker()
    clock = Clock()
    book = OpenUrlBook(lambda: broker, clock=clock)
    long_id = (await book.create({"url": "https://example.com/a", "ttl": 3600}))["request_id"]
    short_id = (await book.create({"url": "https://example.com/b", "ttl": 60}))["request_id"]
    opened_id = (await book.create({"url": "https://example.com/c"}))["request_id"]
    await book.result(book.lookup(opened_id), {"outcome": "opened", "device": "ipad"})
    book.clear()

    # A new broker process: the same conversation (as stored: plain dicts), 2 minutes on.
    restarted = OpenUrlBook(lambda: broker, clock=clock)
    clock.advance(120)
    from skuld.conversation_models import turn_record

    stored = [turn_record(turn) for turn in broker._conversation_turns]
    pending = await restarted.rebuild(stored)
    assert pending == 1
    assert restarted.requests[long_id].status == "pending"
    assert long_id in restarted._timers
    assert restarted.requests[short_id].status == "expired"
    assert _book_results(broker, short_id) == [
        {"status": "expired", "resolved_at": "2026-12-07T12:02:00Z"}
    ]
    assert restarted.requests[opened_id].status == "opened"
    assert restarted.requests[opened_id].device == "ipad"
    assert len(_book_results(broker, opened_id)) == 1

    # A second restart does not expire the already expired request again.
    again = OpenUrlBook(lambda: broker, clock=clock)
    await again.rebuild([turn_record(turn) for turn in broker._conversation_turns])
    assert len(_book_results(broker, short_id)) == 1
    assert again.requests[short_id].status == "expired"
    restarted.clear()
    again.clear()


async def test_rebuild_ignores_turns_that_are_not_open_url_cards():
    broker = FakeBroker()
    book = OpenUrlBook(lambda: broker)
    turns = [
        {"parts": [{"type": "tool_use", "name": "open_url", "input": {}}], "metadata": {}},
        {
            "parts": [{"type": "tool_use", "name": "open_url", "input": {"request_id": "x"}}],
            "metadata": {"open_url": True},
        },
        {"parts": [{"type": "tool_result", "tool_use_id": "ou_" + "1" * 32, "content": "{}"}]},
        {"parts": ["not-a-part"], "metadata": None},
    ]
    assert await book.rebuild(turns) == 0
    assert book.requests == {}


# --------------------------------------------------------------------------- review round 1


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.org\\.example.com/",  # browsers read "\" as "/": opens evil.org
        "https://accounts.example.com%2eevil.org/",  # decoded: accounts.example.com.evil.org
        "https://0x7f.1/",  # WHATWG IPv4: 127.0.0.1
        "https://127.1/",
        "https://010.0.0.1/",  # octal: 8.0.0.1
        "https://256.0.0.1/",
        "https://[fe80::1%25eth0]/",  # IPv6 zone id
        "https://a..example.com/",
        "https://-bad.example.com/",
        "https://exa$mple.com/",
    ],
)
def test_r1_h1_a_host_a_browser_reads_differently_is_refused(client, url):
    response = client.post("/api/open-url", json={"url": url})
    assert response.status_code == 400, response.text
    assert response.json()["code"] == "host"
    assert _turns() == []


def test_r1_h1_plain_hosts_still_pass():
    assert normalize_open_url("https://192.168.1.10:8443/x").display_host == "192.168.1.10"
    assert normalize_open_url("https://my_host.example.com/").host == "my_host.example.com"
    assert normalize_open_url("http://[2001:DB8::1]/").url == "http://[2001:db8::1]/"
    # A full-width dot or digit is what the browser maps too: shown as it opens.
    assert normalize_open_url("https://example.com。evil.org/").display_host == (
        "example.com.evil.org"
    )


def test_r1_m1_a_mixed_script_label_is_shown_as_its_a_label():
    lookalike = normalize_open_url("https://аpple.com/")  # Cyrillic а + Latin
    assert lookalike.url == "https://xn--pple-43d.com/"
    assert lookalike.display_host == "xn--pple-43d.com"
    assert normalize_open_url("https://xn--pple-43d.com/").display_host == "xn--pple-43d.com"
    # One script per label (or Latin with Han/Kana) is shown in Unicode.
    assert normalize_open_url("https://пример.рф/").display_host == "пример.рф"
    assert normalize_open_url("https://bücher.de/").display_host == "bücher.de"


def test_r1_m2_idn_is_non_transitional_uts46_like_browsers():
    eszett = normalize_open_url("https://faß.de/")
    assert eszett.url == "https://xn--fa-hia.de/"  # IDNA2003 would open fass.de
    assert eszett.display_host == "faß.de"
    sigma = normalize_open_url("https://αως.gr/")
    assert sigma.url == "https://xn--mxa8au.gr/"  # final sigma kept, not folded to σ
    # r2 N1(c): a Greek label under the Latin ".gr" shows its A-label; under ".ελ", Unicode.
    assert sigma.display_host == "xn--mxa8au.gr"
    assert normalize_open_url("https://αως.ελ/").display_host == "αως.ελ"


def test_r1_m3_a_status_wait_holds_no_longer_than_the_server_cap(client, monkeypatch):
    import time

    from skuld import broker as bmod

    monkeypatch.setattr(bmod.broker._settings.open_url, "server_wait_seconds", 0.2)
    request_id = _create(client, ttl=3600)["request_id"]
    started = time.monotonic()
    response = client.get(f"/api/open-url/{request_id}?wait=600")
    assert response.status_code == 200 and response.json()["status"] == "pending"
    assert time.monotonic() - started < 1.0


def test_r1_m3_the_default_server_cap_is_inside_forges_stop_timeout():
    # Forge sends SIGKILL 10 s after SIGTERM; uvicorn waits for open requests first.
    assert OpenUrlConfig().server_wait_seconds < 10
    assert OpenUrlConfig().default_wait_seconds < 120  # Claude Code's Bash timeout


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"outcome": [], "device": "iphone"}, "outcome"),
        ({"outcome": {"a": 1}, "device": "iphone"}, "outcome"),
        ({"outcome": "opened", "device": []}, "device"),
        ({"outcome": "opened", "device": {"x": 1}}, "device"),
    ],
)
def test_r1_m6_non_string_result_fields_are_400_not_500(client, body, code):
    request_id = _create(client)["request_id"]
    response = _post_result(client, request_id, json=body)
    assert response.status_code == 400, response.text
    assert response.json()["code"] == code
    assert client.get(f"/api/open-url/{request_id}").json()["status"] == "pending"


def test_r1_l1_the_session_cannot_post_its_own_result(client, module_broker_runtime):
    request_id = _create(client)["request_id"]
    response = _post_result(
        client,
        request_id,
        json=RESULT,
        headers={"authorization": module_broker_runtime.authorization},
    )
    assert response.status_code == 403
    assert client.get(f"/api/open-url/{request_id}").json()["status"] == "pending"
    assert _results(request_id) == []


def test_r1_l3_device_name_must_be_plain_text(client):
    request_id = _create(client)["request_id"]
    for name in ("Damien‮s iPhone", "a​b", "x\x07y"):
        response = _post_result(
            client,
            request_id,
            json={"outcome": "opened", "device": "iphone", "device_name": name},
        )
        assert response.status_code == 400, name
        assert response.json()["code"] == "device"
    assert client.get(f"/api/open-url/{request_id}").json()["status"] == "pending"


def test_r1_l2_expiry_also_resolves_the_attention_notice(client, clock):
    request_id = _create(client, ttl=60)["request_id"]
    clock.advance(60)
    assert client.get(f"/api/open-url/{request_id}").json()["status"] == "expired"
    notices = [
        part["input"]
        for turn in _turns()
        for part in turn.parts
        if part.get("name") == NOTIFICATION_TOOL_NAME
    ]
    assert [n["kind"] for n in notices] == ["attention", "info"]
    assert notices[1]["resolves"] == [request_id]
    assert notices[1]["title"] == "Expired: example.com"


# --------------------------------------------------------------------------- review round 2


def test_r2_c1_idna_maps_the_host_as_written_not_python_lowercased():
    # urlsplit().hostname lowercases a final "Σ" to "ς"; browsers map it to "σ".
    assert normalize_open_url("https://ΟΣ.中国/").url == "https://xn--0xai.xn--fiqs8s/"


def test_r2_c2_unicode_labels_are_encoded_one_by_one():
    target = normalize_open_url("https://bücher.my_host.example/")
    assert target.url == "https://xn--bcher-kva.my_host.example/"
    assert target.display_host == "bücher.my_host.example"
    with pytest.raises(OpenUrlRefusedError) as excinfo:
        normalize_open_url("https://bücher.bad$label.example/")
    assert excinfo.value.code == "host"


@pytest.mark.parametrize(
    ("url", "shown"),
    [
        ("https://g००gle.com/", "xn--ggle-qkja.com"),  # (a) Devanagari digits
        ("https://accounts.google.comノevil.com/", "accounts.google.xn--comevil-v04f.com"),  # (b)
        ("https://loginーgoogle.com/", "xn--logingoogle-yu5j.com"),  # (b)
        ("https://accounts一google.com/", "xn--accountsgoogle-d76v.com"),  # (b)
        ("https://аррӏе.com/", "xn--80ak6aa92e.com"),  # (c) all-Cyrillic under .com
        ("https://例え.com/", "xn--r8jz45g.com"),  # (c)
        ("https://ΟΣ.中国/", "xn--0xai.中国"),  # (c) Greek under a Han TLD
        ("https://пример.рф/", "пример.рф"),
        ("https://bücher.de/", "bücher.de"),
        ("https://例え.みんな/", "例え.みんな"),  # Han + Hiragana under a Hiragana TLD
        ("https://中国.中国/", "中国.中国"),
    ],
)
def test_r2_n1_look_alike_hosts_show_their_a_labels(url, shown):
    assert normalize_open_url(url).display_host == shown


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("server_wait_seconds", 0.5),
        ("server_wait_seconds", 9),
        ("default_wait_seconds", 111),
    ],
)
def test_r2_n2_wait_bounds_are_checked_at_load(field, value):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        OpenUrlConfig(**{field: value})
    OpenUrlConfig(server_wait_seconds=1, default_wait_seconds=110)
    OpenUrlConfig(server_wait_seconds=8)


@pytest.mark.parametrize("wait", ["nan", "NaN", "inf", "-inf", "-1"])
def test_r2_n3_a_non_finite_or_negative_wait_is_400(client, monkeypatch, wait):
    import time

    from skuld import broker as bmod

    monkeypatch.setattr(bmod.broker._settings.open_url, "server_wait_seconds", 0.2)
    request_id = _create(client, ttl=3600)["request_id"]
    started = time.monotonic()
    response = client.get(f"/api/open-url/{request_id}?wait={wait}")
    assert response.status_code == 400, response.text
    assert time.monotonic() - started < 1.0


def test_r2_n4_the_skill_says_a_session_can_still_post_its_own_result():
    from pathlib import Path

    skill = (
        Path(__file__).resolve().parents[2].joinpath(".claude/skills/open-url/SKILL.md").read_text()
    )
    assert "without any token" in skill
    assert "cannot post a result for itself" not in skill
