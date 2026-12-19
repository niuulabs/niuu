"""Message bookmarks (LEX-3516): target, service, cursor and the fleet merge."""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from niuu.adapters.inbound.forge_bookmark_feed import (
    FleetCursor,
    FleetCursorError,
    NodeBookmarks,
    NodePageError,
    decode_fleet_cursor,
    encode_fleet_cursor,
    merge_bookmarks,
    parse_node_page,
)
from niuu.domain.bookmark_cursor import (
    BIGINT_MAX,
    BookmarkCursor,
    BookmarkCursorError,
    BookmarkReaderError,
    decode_reader,
    encode_reader,
)
from niuu.domain.models import Principal
from volundr.domain.models import EventType
from volundr.domain.ports import SessionBookmarkRepository
from volundr.domain.services.session_bookmarks import SessionBookmarkService
from volundr.domain.services.session_events import (
    EVENT_AUDIENCE,
    EventAudience,
    reader_event_visible,
)
from volundr.domain.session_bookmarks import (
    BookmarkEmptyError,
    BookmarkInProgressError,
    BookmarkSnapshot,
    BookmarkTargetError,
    SessionBookmark,
    SessionBookmarkListing,
    bookmark_target,
)

T0 = datetime(2026, 12, 19, 10, tzinfo=UTC)


def reader(user: str = "reader-a", tenant: str = "tenant") -> Principal:
    return Principal(user_id=user, email=f"{user}@example.test", tenant_id=tenant, roles=[])


def turn(**overrides):
    base = {
        "id": "turn-1",
        "role": "assistant",
        "content": "  The fix is in place.  ",
        "created_at": "2026-12-19T10:00:00+00:00",
        "metadata": {
            "conversation_timeline": {
                "schema": 1,
                "seq": 42,
                "observed_at": "2026-12-19T10:00:00+00:00",
            }
        },
    }
    return {**base, **overrides}


async def everything(session_ids: set[UUID]) -> set[UUID]:
    return set(session_ids)


class InMemoryBookmarks(SessionBookmarkRepository):
    """Same contract as the Postgres adapter (its real-PG test checks that one)."""

    def __init__(self) -> None:
        self.rows: dict[tuple[UUID, str, str], SessionBookmark] = {}
        self.sources: dict[tuple[UUID, str, str], str] = {}
        self.next_id = 1
        self.sessions: dict[UUID, str] = {}
        # The durable log's conversation.turn rows: stored turn id -> seq.
        self.log_seqs: dict[str, int] = {}
        self.clock = T0

    def _with_seq(self, key, row: SessionBookmark) -> SessionBookmark:
        if row.seq is None and self.sources[key] in self.log_seqs:
            return row.model_copy(update={"seq": self.log_seqs[self.sources[key]]})
        return row

    async def add(self, session_id, user_id, target):
        key = (session_id, user_id, target.turn_id)
        if key in self.rows:
            self.rows[key] = self._with_seq(key, self.rows[key])
            return self.rows[key], False
        self.clock += timedelta(seconds=1)
        self.sources[key] = target.source_turn_id
        self.rows[key] = self._with_seq(
            key,
            SessionBookmark(
                **target.snapshot.model_dump(),
                id=self.next_id,
                session_id=session_id,
                turn_id=target.turn_id,
                created_at=self.clock,
            ),
        )
        self.next_id += 1
        return self.rows[key], True

    async def remove(self, session_id, user_id, turn_id):
        return self.rows.pop((session_id, user_id, turn_id), None) is not None

    async def list_for_session(self, session_id, user_id):
        rows = [
            self._with_seq(k, r)
            for k, r in self.rows.items()
            if k[0] == session_id and k[1] == user_id
        ]
        return sorted(rows, key=lambda r: r.cursor, reverse=True)

    async def list_for_user(self, user_id, *, before, limit):
        rows = sorted(
            (self._with_seq(k, r) for k, r in self.rows.items() if k[1] == user_id),
            key=lambda r: r.cursor,
            reverse=True,
        )
        rows = [r for r in rows if before is None or r.cursor < before]
        rows = rows if limit is None else rows[:limit]
        return [
            SessionBookmarkListing(
                **r.model_dump(), session_name=self.sessions.get(r.session_id, "s")
            )
            for r in rows
        ]


class TestTarget:
    def test_assistant_row(self):
        target = bookmark_target(turn(), excerpt_chars=280)
        assert (target.turn_id, target.source_turn_id) == ("turn-1", "turn-1")
        assert target.snapshot == BookmarkSnapshot(
            role="assistant",
            sender=None,
            excerpt="The fix is in place.",
            excerpt_truncated=False,
            message_at=T0,
        )

    def test_a_projected_fragment_names_its_stored_turn(self):
        stamp = {**turn()["metadata"]["conversation_timeline"], "source_turn_id": "stored-7"}
        target = bookmark_target(
            turn(id="fragment-1", metadata={"conversation_timeline": stamp}), excerpt_chars=9
        )
        assert (target.turn_id, target.source_turn_id) == ("fragment-1", "stored-7")

    def test_r1_item9_present_file_fragment_names_its_stored_turn(self):
        meta = {"present_file_fragment": {"source_turn_id": "stored-9", "rest": True}}
        target = bookmark_target(turn(id="pf-1", metadata=meta), excerpt_chars=9)
        assert target.source_turn_id == "stored-9"

    def test_user_row_keeps_sender_and_marks_the_cut(self):
        snap = bookmark_target(
            turn(role="user", content="abcdef", sender={"kind": "user"}, metadata={}),
            excerpt_chars=4,
        ).snapshot
        assert (snap.excerpt, snap.excerpt_truncated) == ("abcd", True)
        assert snap.sender == {"kind": "user"}

    def test_bad_time_is_no_time(self):
        assert (
            bookmark_target(turn(created_at="yesterday"), excerpt_chars=5).snapshot.message_at
            is None
        )
        assert bookmark_target(turn(created_at=None), excerpt_chars=5).snapshot.message_at is None

    def test_refuses_non_messages(self):
        with pytest.raises(BookmarkTargetError, match="user and assistant"):
            bookmark_target(turn(role="system"), excerpt_chars=5)
        with pytest.raises(BookmarkTargetError, match="no id"):
            bookmark_target(turn(id=""), excerpt_chars=5)
        with pytest.raises(ValueError, match="bookmark_excerpt_chars"):
            bookmark_target(turn(), excerpt_chars=0)

    @pytest.mark.parametrize(
        "overrides",
        [
            {"in_progress": True},
            {"metadata": {"status": "in_progress"}},
            {"id": "in-progress"},
            {
                "id": "fragment-live",
                "metadata": {
                    "conversation_timeline": {
                        "schema": 1,
                        "seq": 3,
                        "observed_at": "2026-12-19T10:00:00+00:00",
                        "source_turn_id": "in-progress",
                    }
                },
            },
            {"metadata": {"present_file_fragment": {"source_turn_id": "in-progress"}}},
        ],
    )
    def test_r1_item8_unfinished_rows_are_refused(self, overrides):
        with pytest.raises(BookmarkInProgressError):
            bookmark_target(turn(**overrides), excerpt_chars=5)

    @pytest.mark.parametrize("content", ["", "   ", None])
    def test_r1_item14_a_row_without_text_is_refused(self, content):
        with pytest.raises(BookmarkEmptyError):
            bookmark_target(turn(content=content, parts=[{"type": "tool_use"}]), excerpt_chars=5)


class TestService:
    @pytest.fixture
    def parts(self):
        repo = InMemoryBookmarks()
        broadcaster = SimpleNamespace(publish=AsyncMock())
        service = SessionBookmarkService(
            repo, broadcaster=broadcaster, excerpt_chars=280, scan_batch=1
        )
        return service, repo, broadcaster

    async def test_add_and_remove_publish_a_hint_once_each(self, parts):
        service, repo, broadcaster = parts
        repo.log_seqs["turn-1"] = 42
        sid = uuid4()
        first = await service.add(sid, reader(), turn())
        assert first.seq == 42
        again = await service.add(sid, reader(), turn(content="changed"))
        assert again == first  # idempotent: the stored bookmark is unchanged
        assert broadcaster.publish.await_count == 1
        assert await service.remove(sid, reader(), ["turn-1"]) == "turn-1"
        assert await service.remove(sid, reader(), ["turn-1"]) is None
        assert broadcaster.publish.await_count == 2

    async def test_r1_item10_the_event_is_a_stateless_hint(self, parts):
        service, _, broadcaster = parts
        sid = uuid4()
        await service.add(sid, reader(), turn())
        event = broadcaster.publish.await_args.args[0]
        assert event.type is EventType.SESSION_BOOKMARK
        # Nothing a client could apply out of order: it re-reads the session's list.
        assert event.data == {
            "session_id": str(sid),
            "owner_id": "reader-a",
            "tenant_id": "tenant",
            "turn_id": "turn-1",
        }

    async def test_r1_item10_overlapping_add_and_remove_converge_on_reread(self, parts):
        service, repo, broadcaster = parts
        sid = uuid4()
        stored = asyncio.Event()
        original_add = repo.add

        async def slow_add(*args):
            result = await original_add(*args)
            stored.set()
            await asyncio.sleep(0.01)  # the add's hint is published after the remove's
            return result

        repo.add = slow_add
        adding = asyncio.create_task(service.add(sid, reader(), turn()))
        await stored.wait()
        await service.remove(sid, reader(), ["turn-1"])
        await adding
        hints = [call.args[0].data for call in broadcaster.publish.await_args_list]
        assert len(hints) == 2 and all("bookmarked" not in h for h in hints)
        # The documented answer to any hint, the re-read, gives the final state.
        assert await service.list_for_session(sid, "reader-a") == []

    async def test_seq_fills_once_the_log_has_it(self, parts):
        service, repo, _ = parts
        sid = uuid4()
        assert (await service.add(sid, reader(), turn())).seq is None
        repo.log_seqs["turn-1"] = 7
        assert (await service.list_for_session(sid, "reader-a"))[0].seq == 7
        assert (await service.add(sid, reader(), turn())).seq == 7

    async def test_pages_newest_first(self, parts):
        service, _, _ = parts
        sid = uuid4()
        for i in range(5):
            await service.add(sid, reader(), turn(id=f"t{i}"))
        await service.add(sid, reader("reader-b"), turn(id="other"))
        page = await service.list_for_user("reader-a", before=None, limit=2, readable=everything)
        assert [r.turn_id for r in page.items] == ["t4", "t3"]
        assert page.next_before == page.items[-1].cursor.token()
        page = await service.list_for_user(
            "reader-a",
            before=BookmarkCursor.parse(page.next_before),
            limit=2,
            readable=everything,
        )
        assert [r.turn_id for r in page.items] == ["t2", "t1"]
        page = await service.list_for_user(
            "reader-a",
            before=BookmarkCursor.parse(page.next_before),
            limit=2,
            readable=everything,
        )
        assert [r.turn_id for r in page.items] == ["t0"] and page.next_before is None
        whole = await service.list_for_user(
            "reader-a", before=None, limit=None, readable=everything
        )
        assert len(whole.items) == 5 and whole.next_before is None

    async def test_r1_item2_unreadable_sessions_are_skipped_and_pages_stay_full(self, parts):
        service, _, _ = parts
        kept, lost = uuid4(), uuid4()
        for i in range(3):
            await service.add(kept, reader(), turn(id=f"k{i}"))
            await service.add(lost, reader(), turn(id=f"l{i}"))

        async def only_kept(session_ids):
            return session_ids & {kept}

        page = await service.list_for_user("reader-a", before=None, limit=2, readable=only_kept)
        assert [r.turn_id for r in page.items] == ["k2", "k1"] and page.next_before
        rest = await service.list_for_user(
            "reader-a",
            before=BookmarkCursor.parse(page.next_before),
            limit=2,
            readable=only_kept,
        )
        assert [r.turn_id for r in rest.items] == ["k0"] and rest.next_before is None

    async def test_r2_item12_hidden_rows_cost_one_query_per_batch(self, parts):
        _, repo, _ = parts
        service = SessionBookmarkService(repo, broadcaster=None, excerpt_chars=9, scan_batch=50)
        lost, kept = uuid4(), uuid4()
        await service.add(kept, reader(), turn(id="old"))
        for i in range(100):
            await service.add(lost, reader(), turn(id=f"h{i}"))
        await service.add(kept, reader(), turn(id="new"))
        calls = []
        original = repo.list_for_user

        async def counted(*args, **kwargs):
            calls.append(kwargs["limit"])
            return await original(*args, **kwargs)

        repo.list_for_user = counted
        decisions = []

        async def only_kept(session_ids):
            decisions.append(set(session_ids))
            return session_ids & {kept}

        page = await service.list_for_user("reader-a", before=None, limit=1, readable=only_kept)
        assert [r.turn_id for r in page.items] == ["new"] and page.next_before
        assert calls == [50, 50, 50]  # 102 rows in three batches, never one row at a time
        # One access decision per session per request, however many batches see it.
        assert decisions == [{kept, lost}]
        with pytest.raises(ValueError, match="bookmark_list_scan_batch"):
            SessionBookmarkService(repo, broadcaster=None, excerpt_chars=9, scan_batch=0)

    async def test_bad_paging_and_config_raise(self, parts):
        service, repo, _ = parts
        for bad in (0, BIGINT_MAX):
            with pytest.raises(ValueError, match="limit"):
                await service.list_for_user("r", before=None, limit=bad, readable=everything)
        with pytest.raises(ValueError, match="bookmark_excerpt_chars"):
            SessionBookmarkService(repo, broadcaster=None, excerpt_chars=0, scan_batch=1)

    async def test_without_a_broadcaster_nothing_is_published(self, parts):
        _, repo, _ = parts
        service = SessionBookmarkService(repo, broadcaster=None, excerpt_chars=10, scan_batch=1)
        sid = uuid4()
        await service.add(sid, reader(), turn())
        assert await service.remove(sid, reader(), ["turn-1"]) == "turn-1"


class TestReaderAudience:
    def test_reader_scoped(self):
        assert EVENT_AUDIENCE[EventType.SESSION_BOOKMARK] is EventAudience.READER

    @pytest.mark.parametrize(
        ("principal", "visible"),
        [
            (reader(), True),
            (reader("reader-b"), False),
            (None, False),
            (reader(tenant="other-tenant"), False),
            (reader(tenant=""), True),
        ],
    )
    def test_r1_item3_only_the_identified_reader_in_its_tenant(self, principal, visible):
        data = {"session_id": "s", "owner_id": "reader-a", "tenant_id": "tenant"}
        assert reader_event_visible(data, principal) is visible

    def test_a_hint_without_tenant_matches_on_the_reader(self):
        assert reader_event_visible({"owner_id": "reader-a"}, reader(tenant="x"))
        assert not reader_event_visible({"owner_id": ""}, reader())


class TestCursor:
    def test_round_trip_and_order(self):
        older = BookmarkCursor.of(T0, 5)
        newer = BookmarkCursor.of(T0 + timedelta(microseconds=1), 1)
        assert older < newer and BookmarkCursor.parse(older.token()) == older
        assert older.created_at == T0 and older.just_above() > older

    @pytest.mark.parametrize(
        "token",
        [
            "",
            "12",
            "a:1",
            "1:b",
            "-1:1",
            "1:0",
            f"1:{BIGINT_MAX + 1}",
            f"{10**30}:1",
            5,
            None,
            "²:1",  # isdigit() but not ASCII
            "١٢:3",  # Arabic-Indic digits
            "1:" + "9" * 4301,  # past int()'s digit limit
            " 1:1",
            "1:1 ",
        ],
    )
    def test_r2_item8_malformed_positions_are_cursor_errors(self, token):
        with pytest.raises(BookmarkCursorError):
            BookmarkCursor.parse(token)

    def test_r2_item8_of_applies_the_parsers_bounds(self):
        with pytest.raises(BookmarkCursorError):
            BookmarkCursor.of(datetime(1969, 12, 31, tzinfo=UTC), 1)  # before 1970
        with pytest.raises(BookmarkCursorError):
            BookmarkCursor.of(T0, BIGINT_MAX + 1)
        with pytest.raises(BookmarkCursorError):
            BookmarkCursor.of(datetime(2026, 1, 1), 1)  # noqa: DTZ001 (naive)

    def test_r2_item8_just_above_has_a_checked_successor_that_parses_back(self):
        top = BookmarkCursor.of(T0, BIGINT_MAX)
        nxt = top.just_above()
        assert nxt > top and BookmarkCursor.parse(nxt.token()) == nxt
        # Computed independently: the next microsecond's first id.
        micros = int((T0 - datetime(1970, 1, 1, tzinfo=UTC)).total_seconds()) * 1_000_000
        assert nxt.token() == f"{micros + 1}:1"
        assert BookmarkCursor.of(T0, 7).just_above().token() == f"{micros}:8"


class TestReader:
    @pytest.mark.parametrize("user", ["reader-a", "陳", "dev user/✓"])
    def test_r2_item11_reader_ids_travel_as_ascii(self, user):
        encoded = encode_reader(user)
        assert encoded.isascii() and decode_reader(encoded) == user

    @pytest.mark.parametrize("value", ["", "a b", "!!", "_"])
    def test_malformed_assertion(self, value):
        with pytest.raises(BookmarkReaderError):
            decode_reader(value)


def row(node: str, ident: int, minute: int, second: int = 0, **extra) -> dict:
    return {
        "instance_id": node,
        "id": ident,
        "session_id": "s",
        "turn_id": f"t{ident}",
        "seq": None,
        "role": "assistant",
        "sender": None,
        "excerpt": "x",
        "excerpt_truncated": False,
        "message_at": None,
        "created_at": f"2026-12-19T10:{minute:02d}:{second:02d}Z",
        "session_name": "s",
        "agent_name": None,
        "project": None,
        **extra,
    }


def page(*rows: dict, next_before: bool = False) -> NodeBookmarks:
    items = [(pos(r), r) for r in rows]
    return NodeBookmarks(items, items[-1][0] if next_before else None)


def pos(r: dict) -> BookmarkCursor:
    return BookmarkCursor.of(
        datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")), r["id"]
    )


def merge(pages, *, asked=None, last=None, retry=frozenset(), limit=None):
    return merge_bookmarks(
        pages, asked=asked or {}, previous_last=last, retry=set(retry), limit=limit
    )


class TestNodePage:
    def test_a_valid_page_keeps_only_public_fields(self):
        rows = [row("a", 9, 50, extra_field="dropped"), row("a", 8, 30)]
        parsed = parse_node_page(
            {"items": rows, "next_before": pos(rows[-1]).token()}, limit=2, before=None
        )
        assert parsed.next_before == pos(rows[-1]) and len(parsed.items) == 2
        assert "extra_field" not in parsed.items[0][1] and "instance_id" not in parsed.items[0][1]

    @pytest.mark.parametrize(
        ("payload", "limit", "before"),
        [
            (["not", "a", "dict"], 2, None),
            ({"next_before": None}, 2, None),
            ({"items": "x", "next_before": None}, 2, None),
            ({"items": []}, 2, None),
            ({"items": ["x"], "next_before": None}, 2, None),
            ({"items": [row("a", 1, 1, id="x")], "next_before": None}, 2, None),
            ({"items": [row("a", 1, 1, id=True)], "next_before": None}, 2, None),
            ({"items": [row("a", 1, 1, created_at="later")], "next_before": None}, 2, None),
            (
                {"items": [row("a", 1, 1, created_at="2026-12-19T10:00:00")], "next_before": None},
                2,
                None,
            ),
            (
                {"items": [row("a", 1, 1, created_at="1960-01-01T00:00:00Z")], "next_before": None},
                2,
                None,
            ),
            ({"items": [row("a", 1, 10), row("a", 2, 20)], "next_before": None}, 2, None),
            ({"items": [row("a", 1, 10)], "next_before": None}, 2, "before-older"),
            (
                {"items": [row("a", 3, 30), row("a", 2, 20), row("a", 1, 10)], "next_before": None},
                2,
                None,
            ),
            ({"items": [row("a", 1, 10)], "next_before": "bad"}, 1, None),
            ({"items": [row("a", 1, 10)], "next_before": "1:1"}, 1, None),
            ({"items": [row("a", 1, 10)], "next_before": "matched"}, 2, None),
            ({"items": [], "next_before": "1:1"}, 2, None),
            ({"items": [row("a", 1, 10)], "next_before": "matched"}, None, None),
        ],
    )
    def test_r1_item4_and_item5_contract_breaks_are_refused(self, payload, limit, before):
        if isinstance(payload, dict) and payload.get("next_before") == "matched":
            payload = {**payload, "next_before": pos(payload["items"][-1]).token()}
        position = pos(row("a", 1, 5)) if before == "before-older" else None
        with pytest.raises(NodePageError):
            parse_node_page(payload, limit=limit, before=position)

    @pytest.mark.parametrize(
        "broken",
        [
            {"excerpt": "lone " + chr(0xD800) + " surrogate"},
            {"sender": {"n": chr(0xDFFF)}},
            {"sender": {"kind": {"nested": "x"}}},
            {"project": {"id": 1}},
            {"role": "system"},
            {"turn_id": ""},
            {"excerpt_truncated": "no"},
            {"seq": "3"},
            {"seq": True},
            {"session_name": None},
        ],
    )
    def test_r2_item6_the_whole_public_row_is_checked(self, broken):
        with pytest.raises(NodePageError):
            parse_node_page(
                {"items": [row("a", 1, 1, **broken)], "next_before": None},
                limit=None,
                before=None,
            )

    def test_r2_item6_a_missing_field_or_deep_nesting_is_refused(self):
        missing = row("a", 1, 1)
        del missing["excerpt"]
        with pytest.raises(NodePageError):
            parse_node_page({"items": [missing], "next_before": None}, limit=None, before=None)
        deep: dict = {}
        node = deep
        for _ in range(5000):
            node["x"] = {}
            node = node["x"]
        with pytest.raises(NodePageError):
            parse_node_page(
                {"items": [row("a", 1, 1, sender=deep)], "next_before": None},
                limit=None,
                before=None,
            )


class TestFleetCursor:
    def test_round_trip(self):
        cursor = FleetCursor({"a": BookmarkCursor(5, 2), "b": None}, (BookmarkCursor(9, 9), "a"))
        assert decode_fleet_cursor(encode_fleet_cursor(cursor)) == cursor
        bare = FleetCursor({"a": None}, None)
        assert decode_fleet_cursor(encode_fleet_cursor(bare)) == bare

    @pytest.mark.parametrize(
        "raw",
        [
            "!!",
            "e30",
            base64.urlsafe_b64encode(b"[1]").decode(),
            base64.urlsafe_b64encode(b'{"nodes":{}}').decode(),
            base64.urlsafe_b64encode(b'{"nodes":{"":null}}').decode(),
            base64.urlsafe_b64encode(b'{"nodes":{"a":null},"x":1}').decode(),
            base64.urlsafe_b64encode(b'{"nodes":{"a":null},"last":"1:1"}').decode(),
            base64.urlsafe_b64encode('{"nodes":{"a":"²:1"}}'.encode()).decode(),
            base64.urlsafe_b64encode(b'{"nodes":{"a":"1:1"}}').decode() + "!!!!",
            "a",  # not a whole base64 quantum
            base64.urlsafe_b64encode(b"not json").decode(),
        ],
    )
    def test_r2_item8_malformed_fleet_cursors(self, raw):
        with pytest.raises(FleetCursorError):
            decode_fleet_cursor(raw.rstrip("="))

    def test_r1_item11_out_of_range_positions_are_refused(self):
        token = base64.urlsafe_b64encode(
            json.dumps({"nodes": {"a": f"1:{BIGINT_MAX + 1}"}}).encode()
        ).decode()
        with pytest.raises(FleetCursorError):
            decode_fleet_cursor(token)

    def test_r2_item7_bound_for_keeps_every_node_below_the_last_row_sent(self):
        last = BookmarkCursor(100, 5)
        cursor = FleetCursor(
            {"a": None, "m": BookmarkCursor(50, 1), "z": BookmarkCursor(200, 1)}, (last, "m")
        )
        assert cursor.bound_for("a") == last.just_above()  # sorts after m at equal positions
        assert cursor.bound_for("z") == last  # sorts before m: equal positions already sent
        assert cursor.bound_for("m") == BookmarkCursor(50, 1)  # its own is lower
        assert FleetCursor({"a": None}, None).bound_for("a") is None


class TestFleetMerge:
    def test_newest_first_with_per_node_cursors(self):
        pages = {
            "a": page(row("a", 9, 50), row("a", 8, 30), next_before=True),
            "b": page(row("b", 4, 40), row("b", 3, 10)),
        }
        items, cursor = merge(pages, limit=2)
        assert [(i["instance_id"], i["id"]) for i in items] == [("a", 9), ("b", 4)]
        assert cursor.nodes == {"a": pos(row("a", 9, 50)), "b": pos(row("b", 4, 40))}
        assert cursor.last == (pos(row("b", 4, 40)), "b")

    def test_r1_item5_same_order_as_the_nodes_not_the_id(self):
        pages = {
            "a": page(row("a", 1, 50), row("a", 7, 40)),
            "b": page(row("b", 2, 45)),
        }
        items, _ = merge(pages)
        assert [i["id"] for i in items] == [1, 2, 7]

    def test_r2_item13_equal_times_break_on_id_then_instance(self):
        pages = {
            "a": page(row("a", 5, 30), row("a", 4, 30)),
            "b": page(row("b", 5, 30), row("b", 3, 30)),
        }
        items, _ = merge(pages)
        assert [(i["instance_id"], i["id"]) for i in items] == [
            ("b", 5),
            ("a", 5),
            ("a", 4),
            ("b", 3),
        ]

    def test_r1_item5_an_untouched_node_keeps_a_boundary(self):
        pages = {
            "a": page(row("a", 9, 50), next_before=True),
            "b": page(row("b", 4, 30)),
        }
        items, cursor = merge(pages, limit=1)
        assert [i["id"] for i in items] == [9]
        # Computed independently of just_above(): b's newest row (10:30:00, id 4) is kept.
        micros = (
            int(
                (
                    datetime(2026, 12, 19, 10, 30, tzinfo=UTC) - datetime(1970, 1, 1, tzinfo=UTC)
                ).total_seconds()
            )
            * 1_000_000
        )
        assert cursor.nodes["b"].token() == f"{micros}:5"

    def test_r1_item12_a_node_whose_page_is_all_taken_but_has_more_stays(self):
        pages = {"a": page(row("a", 9, 50), row("a", 8, 40), next_before=True)}
        _, cursor = merge(pages, limit=2)
        assert cursor.nodes == {"a": pos(row("a", 8, 40))}

    def test_an_exhausted_or_empty_node_leaves_the_cursor(self):
        pages = {"a": page(row("a", 9, 50)), "b": NodeBookmarks([], None)}
        items, cursor = merge(pages, limit=5)
        assert [i["id"] for i in items] == [9] and cursor is None

    def test_a_node_with_nothing_taken_keeps_its_asked_position(self):
        pages = {
            "a": page(row("a", 9, 50), next_before=True),
            "b": page(row("b", 4, 10)),
        }
        held = BookmarkCursor(1, 1)
        _, cursor = merge(pages, asked={"b": held}, limit=1)
        assert cursor.nodes["b"] == held

    def test_unanswered_nodes_are_retried_from_where_they_were(self):
        pages = {"a": page(row("a", 9, 50), row("a", 8, 40), next_before=True)}
        held = BookmarkCursor(7, 7)
        items, cursor = merge(pages, asked={"down": held}, retry={"down"}, limit=2)
        assert len(items) == 2 and cursor.nodes == {"a": pos(row("a", 8, 40)), "down": held}

    def test_r1_item5_paging_ends_when_only_unanswering_nodes_are_left(self):
        pages = {"a": page(row("a", 9, 50))}
        items, cursor = merge(pages, asked={"down": None}, retry={"down"}, limit=5)
        assert [i["id"] for i in items] == [9] and cursor is None
        items, cursor = merge({}, asked={"down": None}, retry={"down"}, limit=5)
        assert items == [] and cursor is None

    def test_an_empty_page_keeps_the_previous_last_row(self):
        held = (BookmarkCursor(9, 9), "a")
        pages = {"b": page(row("b", 1, 1), next_before=True)}
        _, cursor = merge(
            pages, asked={"b": None, "down": None}, last=held, retry={"down"}, limit=0
        )
        assert cursor.last == held
