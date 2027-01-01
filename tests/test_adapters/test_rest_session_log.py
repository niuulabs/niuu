"""Tests for the durable session event log REST endpoints."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from volundr.adapters.inbound.rest_session_log import create_session_log_router
from volundr.domain.models import SessionLogEntry
from volundr.domain.ports import SessionEventLogRepository


class InMemoryLog(SessionEventLogRepository):
    """In-memory, idempotent log for endpoint tests."""

    def __init__(self):
        self._rows: dict[tuple, SessionLogEntry] = {}

    async def append(self, entries: list[SessionLogEntry]) -> int:
        for e in entries:
            self._rows.setdefault((e.session_id, e.seq), e)
        return len(entries)

    async def read_after(self, session_id, after_seq=0, limit=1000) -> list[SessionLogEntry]:
        rows = [e for (sid, seq), e in self._rows.items() if sid == session_id and seq > after_seq]
        rows.sort(key=lambda e: e.seq)
        return rows[:limit]

    async def latest_seq(self, session_id) -> int:
        seqs = [seq for (sid, seq) in self._rows if sid == session_id]
        return max(seqs) if seqs else 0


def allow_log_access(app):
    """Explicit permissive identity and service for log protocol tests."""
    from unittest.mock import AsyncMock

    from identity.adapters.identity import AllowAllIdentityAdapter

    app.state.identity = AllowAllIdentityAdapter(user_repository=AsyncMock())
    service = AsyncMock()
    service.get_session.return_value = object()
    return service


def _client() -> tuple[TestClient, InMemoryLog]:
    repo = InMemoryLog()
    app = FastAPI()
    app.include_router(create_session_log_router(repo, session_service=allow_log_access(app)))
    return TestClient(app), repo


def _frame(seq: int, kind: str = "assistant", **extra) -> dict:
    return {"seq": seq, "kind": kind, "payload": {"n": seq}, **extra}


class TestAppend:
    def test_append_returns_submitted_and_latest_seq(self):
        client, _ = _client()
        sid = str(uuid4())

        resp = client.post(
            f"/api/v1/forge/sessions/{sid}/log",
            json={"entries": [_frame(1), _frame(2, "result")]},
        )

        assert resp.status_code == 201
        body = resp.json()
        assert body == {"submitted": 2, "latest_seq": 2, "conflicts": []}

    def test_append_is_idempotent_on_seq(self):
        client, _ = _client()
        sid = str(uuid4())
        payload = {"entries": [_frame(1)]}

        client.post(f"/api/v1/forge/sessions/{sid}/log", json=payload)
        client.post(f"/api/v1/forge/sessions/{sid}/log", json=payload)

        resp = client.get(f"/api/v1/forge/sessions/{sid}/log")
        assert len(resp.json()) == 1

    def test_append_rejects_empty_batch(self):
        client, _ = _client()
        sid = str(uuid4())

        resp = client.post(f"/api/v1/forge/sessions/{sid}/log", json={"entries": []})

        assert resp.status_code == 422


class TestAppendConflictDetection:
    """INV-3c / B-1: the ingest endpoint must SURFACE a distinct-payload seq
    collision (warning + response field + queryable sentinel), not silently
    swallow it via ON CONFLICT DO NOTHING."""

    def test_identical_reappend_reports_no_conflict(self):
        client, _ = _client()
        sid = str(uuid4())
        payload = {"entries": [_frame(1)]}

        client.post(f"/api/v1/forge/sessions/{sid}/log", json=payload)
        resp = client.post(f"/api/v1/forge/sessions/{sid}/log", json=payload)

        assert resp.status_code == 201
        assert resp.json()["conflicts"] == []

    def test_distinct_payload_same_seq_surfaced_in_response(self):
        client, repo = _client()
        sid = str(uuid4())

        client.post(
            f"/api/v1/forge/sessions/{sid}/log",
            json={"entries": [{"seq": 1, "kind": "assistant", "payload": {"n": 1}}]},
        )
        # Same seq, DISTINCT payload — append swallows it (DO NOTHING) but the
        # endpoint must report the collision.
        resp = client.post(
            f"/api/v1/forge/sessions/{sid}/log",
            json={"entries": [{"seq": 1, "kind": "assistant", "payload": {"n": 999}}]},
        )

        assert resp.status_code == 201
        assert resp.json()["conflicts"] == [1]
        # The original frame is retained verbatim (ON CONFLICT DO NOTHING).
        assert repo._rows[(UUID(sid), 1)].payload == {"n": 1}

    def test_conflict_appends_queryable_sentinel(self):
        client, _ = _client()
        sid = str(uuid4())

        client.post(
            f"/api/v1/forge/sessions/{sid}/log",
            json={"entries": [{"seq": 1, "kind": "assistant", "payload": {"n": 1}}]},
        )
        client.post(
            f"/api/v1/forge/sessions/{sid}/log",
            json={"entries": [{"seq": 1, "kind": "assistant", "payload": {"n": 999}}]},
        )

        # A reader replaying with internals shown sees the sentinel marker frame.
        body = client.get(
            f"/api/v1/forge/sessions/{sid}/log", params={"show_internal": "true"}
        ).json()
        sentinels = [e for e in body if e["kind"] == "log_conflict"]
        assert len(sentinels) == 1
        sentinel = sentinels[0]
        assert sentinel["payload"]["reason"] == "distinct_payload_same_seq"
        assert sentinel["payload"]["conflicting_seqs"] == [1]
        # It rides at its OWN fresh tail seq, never re-using the collided seq.
        assert sentinel["seq"] == 2

    def test_conflict_logs_warning(self, caplog):
        import logging

        client, _ = _client()
        sid = str(uuid4())
        client.post(
            f"/api/v1/forge/sessions/{sid}/log",
            json={"entries": [{"seq": 1, "kind": "assistant", "payload": {"n": 1}}]},
        )
        with caplog.at_level(logging.WARNING):
            client.post(
                f"/api/v1/forge/sessions/{sid}/log",
                json={"entries": [{"seq": 1, "kind": "assistant", "payload": {"n": 2}}]},
            )
        assert any("conflict" in r.message for r in caplog.records)


class TestReplay:
    def test_replay_returns_frames_after_cursor_in_order(self):
        client, _ = _client()
        sid = str(uuid4())
        client.post(
            f"/api/v1/forge/sessions/{sid}/log",
            json={"entries": [_frame(1), _frame(2), _frame(3)]},
        )

        resp = client.get(f"/api/v1/forge/sessions/{sid}/log", params={"after": 1})

        seqs = [e["seq"] for e in resp.json()]
        assert seqs == [2, 3]

    def test_replay_full_transcript_from_zero(self):
        client, _ = _client()
        sid = str(uuid4())
        client.post(
            f"/api/v1/forge/sessions/{sid}/log",
            json={
                "entries": [
                    _frame(1, "assistant", role="assistant", request_id="r1"),
                    _frame(2, "tool_use", request_id="r1"),
                    _frame(3, "tool_result", role="user"),
                ]
            },
        )

        resp = client.get(f"/api/v1/forge/sessions/{sid}/log")

        body = resp.json()
        assert [e["kind"] for e in body] == ["assistant", "tool_use", "tool_result"]
        assert body[0]["request_id"] == "r1"
        assert body[0]["session_id"] == sid

    def test_replay_empty_session_is_empty_list(self):
        client, _ = _client()
        resp = client.get(f"/api/v1/forge/sessions/{uuid4()}/log")
        assert resp.status_code == 200
        assert resp.json() == []

    def test_page_advances_raw_cursor_across_fully_hidden_batch(self):
        client, _ = _client()
        sid = str(uuid4())
        hidden = [
            {
                "seq": seq,
                "kind": "user",
                "payload": {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": f"tool-{seq}",
                                "content": "private",
                            }
                        ],
                    },
                },
            }
            for seq in range(1, 4)
        ]
        outcome = {
            "seq": 4,
            "kind": "room_outcome",
            "payload": {
                "type": "room_outcome",
                "eventType": "review.completed",
                "fields": {"summary": "Public evidence"},
            },
        }
        client.post(
            f"/api/v1/forge/sessions/{sid}/log",
            json={"entries": [*hidden, outcome]},
        )

        first = client.get(
            f"/api/v1/forge/sessions/{sid}/log/page",
            params={"after": 0, "limit": 3, "show_internal": "false"},
        )
        second = client.get(
            f"/api/v1/forge/sessions/{sid}/log/page",
            params={"after": first.json()["scannedThrough"], "limit": 3, "show_internal": "false"},
        )

        assert first.status_code == 200
        assert first.json() == {"entries": [], "scannedThrough": 3, "hasMore": True}
        assert second.status_code == 200
        assert [entry["seq"] for entry in second.json()["entries"]] == [4]
        assert second.json()["scannedThrough"] == 4
        assert second.json()["hasMore"] is False


# Rows mirroring the streaming shape: assistant/user content lists carrying
# tool_use / tool_result blocks plus standalone content_block_* deltas.
_INTERNAL_ROWS = [
    {
        "seq": 1,
        "kind": "user",
        "payload": {"type": "user", "message": {"role": "user", "content": "go"}},
    },
    {
        "seq": 2,
        "kind": "assistant",
        "payload": {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "reading"},
                    {"type": "tool_use", "id": "tu1", "name": "Read", "input": {"p": "a.ts"}},
                ],
            },
        },
    },
    {
        "seq": 3,
        "kind": "user",
        "role": "user",
        "payload": {
            "type": "user",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "tu1", "content": "body"}],
            },
        },
    },
    {
        "seq": 4,
        "kind": "content_block_start",
        "payload": {"type": "content_block_start", "content_block": {"type": "tool_use"}},
    },
    {
        "seq": 5,
        "kind": "content_block_delta",
        "payload": {"type": "content_block_delta", "delta": {"partial_json": "{}"}},
    },
    {
        "seq": 6,
        "kind": "content_block_stop",
        "payload": {"type": "content_block_stop"},
    },
    {"seq": 7, "kind": "result", "payload": {"type": "result", "ok": True}},
]


def _seed_internal(client, sid: str) -> None:
    client.post(
        f"/api/v1/forge/sessions/{sid}/log",
        json={"entries": _INTERNAL_ROWS},
    )


def _gate_via_filter(rows: list[dict]) -> list[dict]:
    """Reference gate: the SAME shared predicate the streaming paths use."""
    from skuld.channels import filter_internal_blocks

    kept: list[dict] = []
    open_block: str | None = None
    for r in rows:
        filtered, open_block = filter_internal_blocks(r["payload"], open_block_type=open_block)
        if filtered is None:
            continue
        kept.append(r)
    return kept


class TestColdReadVisibility:
    def test_hides_internal_by_default(self):
        # SRD FR-7 / INV-10: cold-read defaults to internal HIDDEN, applying the
        # SAME filter_internal_blocks the live/replay paths use.
        client, _ = _client()
        sid = str(uuid4())
        _seed_internal(client, sid)

        body = client.get(f"/api/v1/forge/sessions/{sid}/log").json()

        kinds = [e["kind"] for e in body]
        # seq3 (tool_result-only), seq4/5/6 (internal content_block span) dropped.
        assert kinds == ["user", "assistant", "result"]
        # The assistant frame keeps text but the tool_use block is stripped.
        assistant = next(e for e in body if e["kind"] == "assistant")
        block_types = [b["type"] for b in assistant["payload"]["message"]["content"]]
        assert block_types == ["text"]

    def test_unhides_with_show_internal_true(self):
        client, _ = _client()
        sid = str(uuid4())
        _seed_internal(client, sid)

        body = client.get(
            f"/api/v1/forge/sessions/{sid}/log", params={"show_internal": "true"}
        ).json()

        # All 7 frames verbatim, tool_use/tool_result intact.
        assert [e["seq"] for e in body] == [1, 2, 3, 4, 5, 6, 7]
        assistant = next(e for e in body if e["kind"] == "assistant")
        block_types = [b["type"] for b in assistant["payload"]["message"]["content"]]
        assert "tool_use" in block_types

    def test_dropped_set_equals_shared_filter(self):
        # INV-10: the cold-read dropped set == the shared predicate's dropped set.
        client, _ = _client()
        sid = str(uuid4())
        _seed_internal(client, sid)

        gated = client.get(f"/api/v1/forge/sessions/{sid}/log").json()
        expected_seqs = [r["seq"] for r in _gate_via_filter(_INTERNAL_ROWS)]
        assert [e["seq"] for e in gated] == expected_seqs


def _entry(sid, seq: int, **overrides) -> SessionLogEntry:
    defaults = {
        "session_id": sid,
        "seq": seq,
        "kind": "assistant",
        "payload": {"n": seq},
        "ts": datetime.now(UTC),
        "role": "assistant",
        "request_id": "req-1",
    }
    defaults.update(overrides)
    return SessionLogEntry(**defaults)


class TestDetectConflictsDefaultImpl:
    """INV-3c: the concrete port default (inherited by every in-memory fake with
    ZERO edits) surfaces a distinct-payload re-append while leaving an identical
    re-append a silent no-op. Built on read_after — no extra fake methods."""

    async def test_inherited_without_any_fake_edits(self):
        # InMemoryLog never defines detect_conflicts — it must come from the port.
        assert "detect_conflicts" not in InMemoryLog.__dict__
        assert callable(InMemoryLog().detect_conflicts)

    async def test_empty_entries_returns_empty(self):
        assert await InMemoryLog().detect_conflicts([]) == []

    async def test_identical_reappend_is_no_conflict(self):
        repo = InMemoryLog()
        sid = uuid4()
        stored = _entry(sid, 5)
        await repo.append([stored])

        assert await repo.detect_conflicts([_entry(sid, 5)]) == []

    async def test_distinct_payload_same_seq_detected(self):
        repo = InMemoryLog()
        sid = uuid4()
        await repo.append([_entry(sid, 5, payload={"n": 5})])

        conflicts = await repo.detect_conflicts([_entry(sid, 5, payload={"n": 999})])

        assert conflicts == [5]

    async def test_brand_new_seq_is_not_a_conflict(self):
        repo = InMemoryLog()
        sid = uuid4()
        await repo.append([_entry(sid, 1)])

        assert await repo.detect_conflicts([_entry(sid, 2)]) == []

    async def test_per_session_grouping(self):
        repo = InMemoryLog()
        sid_a, sid_b = uuid4(), uuid4()
        await repo.append([_entry(sid_a, 1, payload={"n": 1})])
        await repo.append([_entry(sid_b, 1, payload={"n": 1})])

        conflicts = await repo.detect_conflicts(
            [
                _entry(sid_a, 1, payload={"n": 1}),  # identical -> no conflict
                _entry(sid_b, 1, payload={"n": 2}),  # distinct -> conflict
            ]
        )

        assert conflicts == [1]


def test_orphaned_log_cannot_be_read_or_modified():
    from unittest.mock import AsyncMock

    from identity.adapters.identity import EnvoyHeaderAuthenticationAdapter

    repo = AsyncMock(spec=SessionEventLogRepository)
    service = AsyncMock()
    service.get_session.return_value = None
    app = FastAPI()
    app.state.identity = EnvoyHeaderAuthenticationAdapter()
    app.include_router(create_session_log_router(repo, session_service=service))
    headers = {"x-auth-user-id": "alice", "x-auth-tenant": "acme"}
    with TestClient(app) as client:
        path = f"/api/v1/forge/sessions/{uuid4()}/log"
        assert client.get(path, headers=headers).status_code == 404
        assert client.get(path + "/page", headers=headers).status_code == 404
        assert client.get(path + "/head", headers=headers).status_code == 404
        assert client.post(path, headers=headers, json={"entries": [_frame(1)]}).status_code == 404
    repo.read_after.assert_not_called()
    repo.latest_seq.assert_not_called()
    repo.append.assert_not_called()


def test_log_authorization_unconfigured_denies_access():
    from unittest.mock import AsyncMock

    repo = AsyncMock(spec=SessionEventLogRepository)
    app = FastAPI()
    app.include_router(create_session_log_router(repo))
    with TestClient(app) as client:
        assert client.get(f"/api/v1/forge/sessions/{uuid4()}/log").status_code == 503
        assert client.get(f"/api/v1/forge/sessions/{uuid4()}/log/page").status_code == 503
    repo.read_after.assert_not_called()


def test_log_page_reuses_strict_session_read_authorization():
    from unittest.mock import AsyncMock

    from identity.adapters.identity import EnvoyHeaderAuthenticationAdapter
    from volundr.domain.services.session import SessionAccessDeniedError

    session_id = uuid4()
    repo = AsyncMock(spec=SessionEventLogRepository)
    service = AsyncMock()
    service.get_session.return_value = object()
    service._check_access.side_effect = SessionAccessDeniedError(session_id, "alice")
    app = FastAPI()
    app.state.identity = EnvoyHeaderAuthenticationAdapter()
    app.include_router(create_session_log_router(repo, session_service=service))

    response = TestClient(app).get(
        f"/api/v1/forge/sessions/{session_id}/log/page",
        headers={"x-auth-user-id": "alice", "x-auth-tenant": "acme"},
    )

    assert response.status_code == 403
    repo.read_after.assert_not_called()


class TestInboxHints:
    def test_only_public_successful_final_append_requests_reader_refresh(self):
        from unittest.mock import AsyncMock, patch

        service = AsyncMock()
        service.get_session.return_value = object()
        log = InMemoryLog()
        app = FastAPI()
        app.include_router(create_session_log_router(log, session_service=service))
        client = TestClient(app)
        sid = str(uuid4())
        path = f"/api/v1/forge/sessions/{sid}/log"
        final = {
            "type": "conversation.turn",
            "turn": {
                "id": "final",
                "role": "assistant",
                "content": "Done",
                "metadata": {"final_output": True},
            },
        }
        with patch("volundr.adapters.inbound.auth.extract_principal", new=AsyncMock()):
            assert client.post(path, json={"entries": [_frame(1)]}).status_code == 201
            service.notify_read_state_changed.assert_not_called()
            assert (
                client.post(
                    path,
                    json={"entries": [{"seq": 2, "kind": "conversation.turn", "payload": final}]},
                ).status_code
                == 201
            )
            service.notify_read_state_changed.assert_awaited_once()
            service.notify_read_state_changed.reset_mock()
            # A different payload reusing an existing raw frame seq remains a conflict, not a final.
            response = client.post(
                path, json={"entries": [{"seq": 1, "kind": "conversation.turn", "payload": final}]}
            )
            assert response.json()["conflicts"] == [1]
            service.notify_read_state_changed.assert_not_called()
        client.close()


def test_resident_runtime_can_use_its_own_event_log() -> None:
    from unittest.mock import AsyncMock

    from identity.adapters.identity import EnvoyHeaderAuthenticationAdapter

    repo = AsyncMock(spec=SessionEventLogRepository)
    repo.latest_seq.return_value = 3
    repo.append.return_value = 1
    repo.detect_conflicts.return_value = []
    sessions = AsyncMock()
    sessions.get_session.return_value = None
    residents = AsyncMock()
    app = FastAPI()
    app.state.identity = EnvoyHeaderAuthenticationAdapter()
    app.include_router(
        create_session_log_router(
            repo, session_service=sessions, resident_runtime_service=residents
        )
    )
    headers = {"x-auth-user-id": "alice", "x-auth-tenant": "acme"}

    with TestClient(app) as client:
        path = f"/api/v1/forge/sessions/{uuid4()}/log"
        assert client.get(path + "/head", headers=headers).json()["latest_seq"] == 3
        assert client.post(path, headers=headers, json={"entries": [_frame(1)]}).status_code == 201

    repo.append.assert_awaited_once()


def test_unknown_runtime_is_not_found_with_resident_lookup() -> None:
    from unittest.mock import AsyncMock

    from identity.adapters.identity import EnvoyHeaderAuthenticationAdapter
    from volundr.domain.services.resident_runtime import ResidentRuntimeNotFoundError

    repo = AsyncMock(spec=SessionEventLogRepository)
    sessions = AsyncMock()
    sessions.get_session.return_value = None
    residents = AsyncMock()
    residents.get.side_effect = ResidentRuntimeNotFoundError("gone")
    app = FastAPI()
    app.state.identity = EnvoyHeaderAuthenticationAdapter()
    app.include_router(
        create_session_log_router(
            repo, session_service=sessions, resident_runtime_service=residents
        )
    )
    headers = {"x-auth-user-id": "alice", "x-auth-tenant": "acme"}

    with TestClient(app) as client:
        path = f"/api/v1/forge/sessions/{uuid4()}/log/head"
        assert client.get(path, headers=headers).status_code == 404

    repo.latest_seq.assert_not_called()


class TestIncludeSeeds:
    """The rebuild read: seeds a restart folds, never the wire replay's default."""

    @staticmethod
    def _seeded(client) -> str:
        sid = str(uuid4())
        turn = {"id": "reply", "role": "assistant", "content": "done"}
        client.post(
            f"/api/v1/forge/sessions/{sid}/log",
            json={
                "entries": [
                    {
                        "seq": 1,
                        "kind": "conversation.turn",
                        "payload": {"type": "conversation.turn", "turn": turn},
                    },
                    {"seq": 2, "kind": "history_import", "payload": {"type": "history_import"}},
                    {"seq": 3, "kind": "capabilities", "payload": {"type": "capabilities"}},
                    {
                        "seq": 4,
                        "kind": "system",
                        "payload": {"type": "system", "_per_connect_handshake": True},
                    },
                    {"seq": 5, "kind": "slash_commands", "payload": {"type": "slash_commands"}},
                ]
            },
        )
        return sid

    def test_returns_seeds_without_per_connect_handshakes(self):
        client, _ = _client()
        sid = self._seeded(client)

        rows = client.get(
            f"/api/v1/forge/sessions/{sid}/log",
            params={"show_internal": "true", "include_seeds": "true"},
        ).json()

        assert [row["kind"] for row in rows] == [
            "conversation.turn",
            "history_import",
            "slash_commands",
        ]

    def test_default_read_keeps_seeds_off_the_wire(self):
        client, _ = _client()
        sid = self._seeded(client)

        rows = client.get(
            f"/api/v1/forge/sessions/{sid}/log", params={"show_internal": "true"}
        ).json()

        assert [row["kind"] for row in rows] == ["slash_commands"]

    def test_seeds_are_refused_without_show_internal(self):
        client, _ = _client()
        sid = self._seeded(client)

        resp = client.get(f"/api/v1/forge/sessions/{sid}/log", params={"include_seeds": "true"})

        assert resp.status_code == 422
        assert "show_internal" in resp.json()["detail"]


class TestKindFilter:
    """The state read a restarting broker makes: named kinds only, as stored."""

    @staticmethod
    def _logged(client) -> str:
        sid = str(uuid4())
        entries = [
            {"seq": 1, "kind": "peer_message", "payload": {"type": "peer_message", "n": 1}},
            *(
                {"seq": seq, "kind": "terminal_frame", "payload": {"type": "terminal_frame"}}
                for seq in range(2, 6)
            ),
            {
                "seq": 6,
                "kind": "system",
                "payload": {"type": "system", "_per_connect_handshake": True},
            },
            {"seq": 7, "kind": "peer_message", "payload": {"type": "peer_message", "n": 2}},
            {"seq": 8, "kind": "voice_call", "payload": {"type": "voice_call"}},
        ]
        client.post(f"/api/v1/forge/sessions/{sid}/log", json={"entries": entries})
        return sid

    def test_returns_only_the_named_kinds_across_other_rows(self):
        client, _ = _client()
        sid = self._logged(client)

        rows = client.get(
            f"/api/v1/forge/sessions/{sid}/log",
            params=[
                ("show_internal", "true"),
                ("kind", "peer_message"),
                ("kind", "voice_call"),
                ("kind", "system"),
                ("limit", "2"),
            ],
        ).json()
        rest = client.get(
            f"/api/v1/forge/sessions/{sid}/log",
            params=[
                ("show_internal", "true"),
                ("kind", "peer_message"),
                ("kind", "voice_call"),
                ("kind", "system"),
                ("after", str(rows[-1]["seq"])),
            ],
        ).json()

        # A per-connect handshake and a non-broadcast kind come back too when named:
        # the read is of stored state, so a short page is only ever the end.
        assert [row["seq"] for row in rows] == [1, 6]
        assert [row["seq"] for row in rest] == [7, 8]

    def test_an_empty_page_is_the_end_of_those_kinds(self):
        client, _ = _client()
        sid = self._logged(client)

        rows = client.get(
            f"/api/v1/forge/sessions/{sid}/log",
            params=[("show_internal", "true"), ("kind", "peer_message"), ("after", "7")],
        ).json()

        assert rows == []

    def test_requires_show_internal(self):
        client, _ = _client()
        sid = self._logged(client)

        resp = client.get(f"/api/v1/forge/sessions/{sid}/log", params={"kind": "peer_message"})

        assert resp.status_code == 422
        assert "show_internal" in resp.json()["detail"]

    def test_collapsed_pages_keep_the_last_repaint_of_each_run_and_the_page_end(self):
        """The broker's conversation read: the repaints a rebuild overwrites stay home."""
        client, _ = _client()
        sid = self._logged(client)
        params = [
            ("show_internal", "true"),
            ("kind", "peer_message"),
            ("kind", "terminal_frame"),
            ("collapse_terminal_runs", "true"),
        ]

        rows = client.get(f"/api/v1/forge/sessions/{sid}/log", params=params).json()
        page = client.get(
            f"/api/v1/forge/sessions/{sid}/log", params=[*params, ("limit", "3")]
        ).json()

        assert [row["seq"] for row in rows] == [1, 5, 7]
        # A page cut mid-run keeps its last row, so the reader's cursor still advances.
        assert [row["seq"] for row in page] == [1, 3]

    def test_collapsing_requires_a_kind_read(self):
        client, _ = _client()
        sid = self._logged(client)

        resp = client.get(
            f"/api/v1/forge/sessions/{sid}/log",
            params={"show_internal": "true", "collapse_terminal_runs": "true"},
        )

        assert resp.status_code == 422
        assert "collapse_terminal_runs requires kind" in resp.json()["detail"]

    def test_payload_keys_reduce_rows_and_leave_out_those_without_them(self):
        """The author read of a restarting broker: one field of a bulky kind."""
        client, _ = _client()
        sid = str(uuid4())
        author = {"user_id": "u-ada", "display_name": "Ada"}
        output = [{"type": "tool_result", "content": "x" * 1000}]
        entries = [
            {
                "seq": 1,
                "kind": "user",
                "payload": {"type": "user", "author": author, "content": "hi"},
            },
            {"seq": 2, "kind": "user", "payload": {"type": "user", "content": output}},
            {"seq": 3, "kind": "user", "payload": {"type": "user", "author": None, "content": "x"}},
            {"seq": 4, "kind": "assistant", "payload": {"type": "assistant", "author": author}},
            {"seq": 5, "kind": "user_confirmed", "payload": {"type": "user", "author": author}},
        ]
        client.post(f"/api/v1/forge/sessions/{sid}/log", json={"entries": entries})

        rows = client.get(
            f"/api/v1/forge/sessions/{sid}/log",
            params=[
                ("show_internal", "true"),
                ("kind", "user"),
                ("kind", "user_confirmed"),
                ("payload_key", "author"),
            ],
        ).json()

        assert [(row["seq"], row["payload"]) for row in rows] == [
            (1, {"author": author}),
            (5, {"author": author}),
        ]

    def test_payload_keys_require_a_kind_read_without_collapsing(self):
        client, _ = _client()
        sid = self._logged(client)

        unnamed = client.get(
            f"/api/v1/forge/sessions/{sid}/log",
            params={"show_internal": "true", "payload_key": "author"},
        )
        collapsed = client.get(
            f"/api/v1/forge/sessions/{sid}/log",
            params=[
                ("show_internal", "true"),
                ("kind", "terminal_frame"),
                ("collapse_terminal_runs", "true"),
                ("payload_key", "type"),
            ],
        )

        for resp in (unnamed, collapsed):
            assert resp.status_code == 422
            assert "payload_key requires kind" in resp.json()["detail"]

    def _with_tool_output(self, client) -> tuple[str, dict, dict]:
        """One call as a Codex session stores it, settled."""
        sid = str(uuid4())
        use = {"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": "make"}}
        result = {"type": "tool_result", "tool_use_id": "t", "content": "x" * 5000}
        other = {"type": "tool_use", "id": "other", "name": "Read", "input": {}}
        payloads = [
            ("assistant", {"message": {"content": [use, other]}, "content": [use, other]}),
            (
                "user",
                {
                    "message": {"content": [result]},
                    "content": [result],
                    "tool_use_result": {"stdout": "x" * 5000},
                },
            ),
            ("content_block_start", {"index": 1, "content_block": result}),
            (
                "conversation.turn",
                {"turn": {"id": "a", "role": "assistant", "parts": [use, other, result]}},
            ),
        ]
        entries = [
            {"seq": seq, "kind": kind, "payload": {"type": kind, **payload}}
            for seq, (kind, payload) in enumerate(payloads, 1)
        ]
        client.post(f"/api/v1/forge/sessions/{sid}/log", json={"entries": entries})
        return sid, use, result

    def _rebuild_read(self, client, sid, **params):
        kinds = ["assistant", "user", "content_block_start", "conversation.turn"]
        return client.get(
            f"/api/v1/forge/sessions/{sid}/log",
            params={"show_internal": "true", "kind": kinds, **params},
        )

    def test_tool_output_once_leaves_out_the_copies_no_rebuild_reads(self):
        client, _ = _client()
        sid, _, result = self._with_tool_output(client)

        stored = self._rebuild_read(client, sid).json()
        call, answer, start, turn = self._rebuild_read(client, sid, tool_output="once").json()

        assert call["payload"]["message"] == stored[0]["payload"]["message"]
        assert "content" not in call["payload"]
        assert answer["payload"] == {"type": "user", "message": {"content": [result]}}
        assert start["payload"]["content_block"] == {"type": "tool_result", "tool_use_id": "t"}
        assert turn == stored[3]

    def test_tool_output_elided_leaves_a_placeholder_for_each_text(self):
        client, _ = _client()
        sid, use, _ = self._with_tool_output(client)

        resp = self._rebuild_read(client, sid, tool_output="elided")

        placeholder = {
            "type": "tool_result",
            "tool_use_id": "t",
            "truncated": True,
            "byte_size": 5000,
            "preview": "x" * 200,
        }
        call, answer, _, turn = resp.json()
        assert call["payload"]["message"]["content"][0] == use  # inputs are not output
        assert answer["payload"]["message"]["content"] == [placeholder]
        assert turn["payload"]["turn"]["parts"][2] == placeholder
        assert len(resp.content) < 5000

    def test_a_message_without_an_envelope_keeps_its_only_copy(self):
        client, _ = _client()
        sid = str(uuid4())
        blocks = [{"type": "tool_result", "tool_use_id": "t", "content": "ok"}]
        entry = {"seq": 1, "kind": "user", "payload": {"type": "user", "content": blocks}}
        client.post(f"/api/v1/forge/sessions/{sid}/log", json={"entries": [entry]})

        for mode in ("once", "elided"):
            [row] = self._rebuild_read(client, sid, tool_output=mode).json()
            assert row["payload"]["content"] == blocks

    def test_one_tool_call_is_read_by_its_id(self):
        client, _ = _client()
        sid, use, result = self._with_tool_output(client)

        rows = client.get(
            f"/api/v1/forge/sessions/{sid}/log",
            params={"show_internal": "true", "tool_use_id": "t"},
        ).json()

        assert [(row["seq"], row["payload"]) for row in rows] == [
            (1, {"message": {"content": [use]}}),
            (2, {"message": {"content": [result]}}),
            (4, {"turn": {"parts": [use, result]}}),
        ]

    def test_tool_reads_refuse_options_they_cannot_honour(self):
        client, _ = _client()
        sid = self._logged(client)
        shown = {"show_internal": "true"}
        refused = [
            ({**shown, "tool_output": "once"}, "tool_output requires kind"),
            (
                {**shown, "tool_output": "elided", "kind": "user", "payload_key": "author"},
                "tool_output requires kind",
            ),
            ({"tool_use_id": "t"}, "tool_use_id requires show_internal"),
            ({**shown, "tool_use_id": "t", "kind": "user"}, "tool_use_id requires"),
            ({**shown, "tool_use_id": "t", "include_seeds": "true"}, "tool_use_id requires"),
        ]
        for params, reason in refused:
            resp = client.get(f"/api/v1/forge/sessions/{sid}/log", params=params)
            assert resp.status_code == 422
            assert reason in resp.json()["detail"]

    def test_cannot_be_combined_with_seeds(self):
        client, _ = _client()
        sid = self._logged(client)

        resp = client.get(
            f"/api/v1/forge/sessions/{sid}/log",
            params={"kind": "peer_message", "show_internal": "true", "include_seeds": "true"},
        )

        assert resp.status_code == 422
        assert "include_seeds" in resp.json()["detail"]
