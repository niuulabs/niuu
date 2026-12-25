"""Tests for VolundrHTTPAdapter with respx-mocked httpx calls."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import httpx
import pytest
import respx

from personas.domain.persona import PersonaConfig
from personas.domain.persona_document import portable_persona_from_config
from ting.adapters.volundr_http import VolundrHTTPAdapter
from ting.domain.run_members import RunMember
from ting.ports.volundr import (
    ActivityStreamConnected,
    ForgeProjectRef,
    HostTagSetsUnreadableError,
    MemberPlayability,
    RunRoomRequest,
    SessionMembership,
    SpawnRequest,
    StepSessionRequest,
)

from . import workflow_step_contract as contract

BASE_URL = "http://volundr.test:8000"
SESSIONS_URL = f"{BASE_URL}/api/v1/forge/sessions"


@pytest.fixture
def adapter() -> VolundrHTTPAdapter:
    # These fixtures exercise adapter *behavior* (request shape, response
    # parsing, error propagation), not the guild_transport policy itself —
    # see test_volundr_http_transport_security.py for that — so a non-loopback
    # http:// fixture URL opts into plaintext explicitly, matching the
    # pattern used by other Guild-outbound test suites (e.g.
    # test_rest_volundr.py's _instance helper).
    return VolundrHTTPAdapter(
        base_url=BASE_URL, timeout=5.0, name="test-cluster", config={"allow_plaintext": True}
    )


class StaticAuth:
    def __init__(self, headers: dict[str, str]) -> None:
        self._headers = headers

    def headers(self) -> dict[str, str]:
        return dict(self._headers)


# -------------------------------------------------------------------
# _headers
# -------------------------------------------------------------------


class TestAuthHeaders:
    def test_no_token_by_default(self, adapter: VolundrHTTPAdapter):
        assert adapter._headers() == {}

    def test_auth_token_provides_header(self, adapter: VolundrHTTPAdapter):
        headers = adapter._headers(auth_token="tok-123")
        assert headers["Authorization"] == "Bearer tok-123"

    def test_api_key_provides_header(self):
        adapter = VolundrHTTPAdapter(base_url=BASE_URL, api_key="pat-abc")
        assert adapter._headers()["Authorization"] == "Bearer pat-abc"

    def test_auth_token_overrides_api_key(self):
        adapter = VolundrHTTPAdapter(base_url=BASE_URL, api_key="pat-abc")
        assert adapter._headers(auth_token="runtime-tok")["Authorization"] == "Bearer runtime-tok"

    def test_none_auth_token_falls_back_to_api_key(self):
        adapter = VolundrHTTPAdapter(base_url=BASE_URL, api_key="pat-abc")
        assert adapter._headers(auth_token=None)["Authorization"] == "Bearer pat-abc"

    def test_no_auth_token_no_api_key(self, adapter: VolundrHTTPAdapter):
        assert adapter._headers(auth_token=None) == {}

    def test_service_auth_headers_used_when_no_runtime_or_user_token(self):
        adapter = VolundrHTTPAdapter(
            base_url=BASE_URL,
            auth=StaticAuth({"Authorization": "Bearer service-token"}),
        )

        assert adapter._headers()["Authorization"] == "Bearer service-token"

    def test_auth_token_overrides_service_auth(self):
        adapter = VolundrHTTPAdapter(
            base_url=BASE_URL,
            auth=StaticAuth({"Authorization": "Bearer service-token", "x-service": "ting"}),
        )

        headers = adapter._headers(auth_token="runtime-tok")

        assert headers["Authorization"] == "Bearer runtime-tok"
        assert headers["x-service"] == "ting"

    def test_api_key_overrides_service_auth(self):
        adapter = VolundrHTTPAdapter(
            base_url=BASE_URL,
            api_key="pat-abc",
            auth=StaticAuth({"Authorization": "Bearer service-token"}),
        )

        assert adapter._headers()["Authorization"] == "Bearer pat-abc"


@pytest.mark.asyncio
@respx.mock
async def test_get_public_session_log_page_keeps_internal_visibility_hidden(
    adapter: VolundrHTTPAdapter,
) -> None:
    route = respx.get(f"{SESSIONS_URL}/ses-1/log/page").mock(
        return_value=httpx.Response(
            200,
            json={
                "entries": [
                    {
                        "session_id": "ses-1",
                        "seq": 7,
                        "kind": "room_outcome",
                        "role": None,
                        "request_id": "request-1",
                        "payload": {"eventType": "review.completed", "fields": {}},
                        "ts": "2026-09-19T22:00:00+00:00",
                    }
                ],
                "scannedThrough": 9,
                "hasMore": True,
            },
        )
    )

    page = await adapter.get_public_session_log_page(
        "ses-1",
        after=4,
        limit=25,
        auth_token="owner-token",
    )

    assert dict(route.calls[0].request.url.params) == {
        "after": "4",
        "limit": "25",
        "show_internal": "false",
    }
    assert route.calls[0].request.headers["authorization"] == "Bearer owner-token"
    assert page.scanned_through == 9
    assert page.has_more is True
    assert page.entries[0].seq == 7
    assert page.entries[0].ts == datetime.fromisoformat("2026-09-19T22:00:00+00:00")
    assert page.entries[0].payload["eventType"] == "review.completed"


class TestPortablePersonas:
    @pytest.mark.asyncio
    @respx.mock
    async def test_get_current_source_uses_owner_authorization(
        self,
        adapter: VolundrHTTPAdapter,
    ) -> None:
        document = portable_persona_from_config(
            PersonaConfig(name="custom-agent", system_prompt_template="Owner prompt")
        )
        route = respx.get(f"{BASE_URL}/api/v1/personas/custom-agent/portable").mock(
            return_value=httpx.Response(200, json=document.to_dict())
        )

        loaded = await adapter.get_current_portable_persona(
            "custom-agent",
            auth_token="owner-token",
        )

        assert loaded == document
        assert route.calls[0].request.headers["Authorization"] == "Bearer owner-token"

    @pytest.mark.asyncio
    @respx.mock
    async def test_get_current_source_returns_none_for_missing_persona(
        self,
        adapter: VolundrHTTPAdapter,
    ) -> None:
        respx.get(f"{BASE_URL}/api/v1/personas/missing/portable").mock(
            return_value=httpx.Response(404)
        )

        assert await adapter.get_current_portable_persona("missing") is None


# -------------------------------------------------------------------
# spawn_session
# -------------------------------------------------------------------


class TestSpawnSession:
    @pytest.mark.parametrize(
        ("persona", "expected"),
        [("reviewer", {"persona_name": "reviewer"}), (None, {})],
    )
    @pytest.mark.asyncio
    @respx.mock
    async def test_a_persona_is_sent_as_a_persona_never_as_a_launch_spec(
        self, adapter: VolundrHTTPAdapter, persona: str | None, expected: dict
    ):
        route = respx.post(SESSIONS_URL).mock(
            return_value=httpx.Response(
                200, json={"id": "ses-1", "name": "s", "status": "creating"}
            )
        )
        await adapter.spawn_session(
            SpawnRequest(
                name="s",
                repo="org/repo",
                branch="feat/alpha",
                model="m",
                tracker_issue_id="ALPHA-1",
                tracker_issue_url="",
                system_prompt="",
                initial_prompt="",
                base_branch="dev",
                persona=persona,
            )
        )

        body = json.loads(route.calls.last.request.content)
        assert "launch_spec" not in body
        assert {k: v for k, v in body.items() if k == "persona_name"} == expected

    @pytest.mark.asyncio
    @respx.mock
    async def test_a_refusal_keeps_the_reason_forge_gave(self, adapter: VolundrHTTPAdapter):
        respx.post(SESSIONS_URL).mock(
            return_value=httpx.Response(
                409, json={"detail": "No session slot is free: 4 of 4 sessions are running."}
            )
        )
        request = SpawnRequest(
            name="my-session",
            repo="org/repo",
            branch="feat/alpha",
            model="m",
            tracker_issue_id="ALPHA-1",
            tracker_issue_url="https://linear.app/i-1",
            system_prompt="",
            initial_prompt="",
            base_branch="dev",
        )

        with pytest.raises(httpx.HTTPStatusError, match="No session slot is free: 4 of 4"):
            await adapter.spawn_session(request)

    @pytest.mark.asyncio
    @respx.mock
    async def test_success(self, adapter: VolundrHTTPAdapter):
        respx.post(SESSIONS_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "ses-1",
                    "name": "my-session",
                    "status": "creating",
                    "tracker_issue_id": "ALPHA-1",
                },
            )
        )

        req = SpawnRequest(
            name="my-session",
            repo="org/repo",
            branch="feat/alpha",
            model="claude-sonnet-4-6",
            tracker_issue_id="ALPHA-1",
            tracker_issue_url="https://linear.app/i-1",
            system_prompt="Be helpful.",
            initial_prompt="Do the thing.",
            base_branch="dev",
        )
        session = await adapter.spawn_session(req)

        assert session.id == "ses-1"
        assert session.name == "my-session"
        assert session.status == "creating"
        assert session.tracker_issue_id == "ALPHA-1"
        assert session.cluster_name == "test-cluster"

    @pytest.mark.asyncio
    @respx.mock
    async def test_rewrites_loopback_chat_endpoint_to_adapter_origin(self):
        adapter = VolundrHTTPAdapter(
            base_url="https://volundr.valhalla.asgard.niuu.world",
            timeout=5.0,
            name="Valhalla",
        )
        respx.post("https://volundr.valhalla.asgard.niuu.world/api/v1/forge/sessions").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "ses-1",
                    "name": "my-session",
                    "status": "creating",
                    "chat_endpoint": "ws://localhost:8080/s/ses-1/session",
                },
            )
        )

        session = await adapter.spawn_session(
            SpawnRequest(
                name="my-session",
                repo="org/repo",
                branch="main",
                model="gpt-5.5",
                tracker_issue_id="",
                tracker_issue_url="",
                system_prompt="",
                initial_prompt="go",
                base_branch="main",
            )
        )

        assert session.chat_endpoint == "wss://volundr.valhalla.asgard.niuu.world/s/ses-1/session"

    @pytest.mark.asyncio
    @respx.mock
    async def test_sends_correct_payload(self, adapter: VolundrHTTPAdapter):
        route = respx.post(SESSIONS_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "ses-2",
                    "name": "n",
                    "status": "creating",
                },
            )
        )

        req = SpawnRequest(
            name="n",
            repo="org/repo",
            branch="main",
            model="claude-opus-4-6",
            tracker_issue_id="X-1",
            tracker_issue_url="https://example.com/X-1",
            system_prompt="prompt",
            initial_prompt="go",
            base_branch="dev",
            definition="skuldCodex",
        )
        await adapter.spawn_session(req)

        sent = route.calls[0].request
        body = json.loads(sent.content)
        assert body["name"] == "n"
        assert body["model"] == "claude-opus-4-6"
        assert body["source"]["type"] == "git"
        assert body["source"]["repo"] == "org/repo"
        assert body["source"]["branch"] == "main"
        assert body["system_prompt"] == "prompt"
        assert body["initial_prompt"] == "go"
        assert body["issue_id"] == "X-1"
        assert body["definition"] == "skuldCodex"
        assert body["issue_url"] == "https://example.com/X-1"

    @pytest.mark.asyncio
    @respx.mock
    async def test_local_repo_path_sends_local_mount(
        self,
        adapter: VolundrHTTPAdapter,
        tmp_path: Path,
    ):
        local_repo = tmp_path / "repo"
        local_repo.mkdir()
        route = respx.post(SESSIONS_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "ses-local",
                    "name": "n",
                    "status": "creating",
                    "source": {
                        "type": "local_mount",
                        "local_path": str(local_repo.resolve()),
                    },
                },
            )
        )

        req = SpawnRequest(
            name="n",
            repo=str(local_repo),
            branch="feature",
            model="claude-opus-4-6",
            tracker_issue_id="X-1",
            tracker_issue_url="",
            system_prompt="",
            initial_prompt="go",
            base_branch="dev",
            workload_type="default",
        )
        session = await adapter.spawn_session(req)

        body = json.loads(route.calls[0].request.content)
        assert body["source"] == {
            "type": "local_mount",
            "local_path": str(local_repo.resolve()),
        }
        assert body["workload_type"] == "default"
        assert session.repo == str(local_repo.resolve())

    @pytest.mark.asyncio
    @respx.mock
    async def test_sends_auth_token_header(self, adapter: VolundrHTTPAdapter):
        route = respx.post(SESSIONS_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "ses-3",
                    "name": "n",
                    "status": "creating",
                },
            )
        )

        req = SpawnRequest(
            name="n",
            repo="r",
            branch="b",
            model="m",
            tracker_issue_id="X",
            tracker_issue_url="",
            system_prompt="",
            initial_prompt="",
            base_branch="dev",
        )
        await adapter.spawn_session(req, auth_token="my-token")

        sent = route.calls[0].request
        assert sent.headers["Authorization"] == "Bearer my-token"

    @pytest.mark.asyncio
    @respx.mock
    async def test_raises_on_error(self, adapter: VolundrHTTPAdapter):
        respx.post(SESSIONS_URL).mock(return_value=httpx.Response(500, text="Internal error"))

        req = SpawnRequest(
            name="n",
            repo="r",
            branch="b",
            model="m",
            tracker_issue_id="X",
            tracker_issue_url="",
            system_prompt="",
            initial_prompt="",
            base_branch="dev",
        )
        with pytest.raises(httpx.HTTPStatusError):
            await adapter.spawn_session(req)


# -------------------------------------------------------------------
# get_session
# -------------------------------------------------------------------


class TestGetSession:
    @pytest.mark.asyncio
    @respx.mock
    async def test_found(self, adapter: VolundrHTTPAdapter):
        respx.get(f"{SESSIONS_URL}/ses-1").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "ses-1",
                    "name": "my-session",
                    "status": "running",
                    "tracker_issue_id": "ALPHA-1",
                },
            )
        )

        session = await adapter.get_session("ses-1")
        assert session is not None
        assert session.id == "ses-1"
        assert session.name == "my-session"
        assert session.status == "running"
        assert session.tracker_issue_id == "ALPHA-1"

    @pytest.mark.asyncio
    @respx.mock
    async def test_get_session_rewrites_loopback_chat_endpoint(self, adapter: VolundrHTTPAdapter):
        respx.get(f"{SESSIONS_URL}/ses-1").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "ses-1",
                    "name": "my-session",
                    "status": "running",
                    "chat_endpoint": "ws://127.0.0.1:8080/s/ses-1/session",
                },
            )
        )

        session = await adapter.get_session("ses-1")

        assert session is not None
        assert session.chat_endpoint == "ws://volundr.test:8000/s/ses-1/session"

    @pytest.mark.asyncio
    @respx.mock
    async def test_get_session_reads_its_project_and_parent(self, adapter: VolundrHTTPAdapter):
        respx.get(f"{SESSIONS_URL}/ses-2").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "ses-2",
                    "name": "wf-run-reviewer",
                    "status": "running",
                    "coordination": {
                        "project_id": "p-1",
                        "role": "reviewer",
                        "parent": {"instance_id": "forge-a", "session_id": "ses-1"},
                    },
                },
            )
        )

        session = await adapter.get_session("ses-2")

        assert session is not None
        assert (session.project_id, session.parent_session_id) == ("p-1", "ses-1")

    @pytest.mark.asyncio
    @respx.mock
    async def test_a_failed_session_carries_the_reason_forge_recorded(
        self, adapter: VolundrHTTPAdapter
    ):
        respx.get(f"{SESSIONS_URL}/ses-3").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "ses-3",
                    "name": "wf-run-security-auditor",
                    "status": "failed",
                    "error": "PersonaProjectionError: Persona 'security-auditor' cannot run",
                },
            )
        )

        session = await adapter.get_session("ses-3")

        assert session is not None
        assert session.error == "PersonaProjectionError: Persona 'security-auditor' cannot run"

    @pytest.mark.asyncio
    @respx.mock
    async def test_listed_sessions_carry_their_project_and_parent(
        self, adapter: VolundrHTTPAdapter
    ):
        respx.get(SESSIONS_URL).mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "id": "ses-1",
                        "name": "a",
                        "status": "running",
                        "coordination": {"project_id": "p-1", "role": "coder", "parent": None},
                    },
                    {
                        "id": "ses-2",
                        "name": "b",
                        "status": "running",
                        "coordination": {
                            "project_id": "p-1",
                            "role": "reviewer",
                            "parent": {"instance_id": "f", "session_id": "ses-1"},
                        },
                    },
                    {"id": "ses-3", "name": "c", "status": "running"},
                ],
            )
        )

        sessions = await adapter.list_sessions()

        assert [(s.project_id, s.parent_session_id) for s in sessions] == [
            ("p-1", ""),
            ("p-1", "ses-1"),
            ("", ""),
        ]

    @pytest.mark.asyncio
    @respx.mock
    async def test_not_found(self, adapter: VolundrHTTPAdapter):
        respx.get(f"{SESSIONS_URL}/nonexistent").mock(return_value=httpx.Response(404))

        session = await adapter.get_session("nonexistent")
        assert session is None

    @pytest.mark.asyncio
    @respx.mock
    async def test_raises_on_server_error(self, adapter: VolundrHTTPAdapter):
        respx.get(f"{SESSIONS_URL}/ses-1").mock(return_value=httpx.Response(500, text="error"))

        with pytest.raises(httpx.HTTPStatusError):
            await adapter.get_session("ses-1")

    @pytest.mark.asyncio
    @respx.mock
    async def test_no_tracker_issue_id(self, adapter: VolundrHTTPAdapter):
        respx.get(f"{SESSIONS_URL}/ses-2").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "ses-2",
                    "name": "plain",
                    "status": "running",
                },
            )
        )

        session = await adapter.get_session("ses-2")
        assert session is not None
        assert session.tracker_issue_id is None


# -------------------------------------------------------------------
# list_sessions
# -------------------------------------------------------------------


class TestListSessions:
    @pytest.mark.asyncio
    @respx.mock
    async def test_returns_sessions(self, adapter: VolundrHTTPAdapter):
        respx.get(SESSIONS_URL).mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "id": "ses-1",
                        "name": "first",
                        "status": "running",
                        "tracker_issue_id": "A-1",
                    },
                    {
                        "id": "ses-2",
                        "name": "second",
                        "status": "stopped",
                    },
                ],
            )
        )

        sessions = await adapter.list_sessions()
        assert len(sessions) == 2
        assert sessions[0].id == "ses-1"
        assert sessions[0].tracker_issue_id == "A-1"
        assert sessions[0].chat_endpoint is None
        assert sessions[1].id == "ses-2"
        assert sessions[1].tracker_issue_id is None

    @pytest.mark.asyncio
    @respx.mock
    async def test_empty_list(self, adapter: VolundrHTTPAdapter):
        respx.get(SESSIONS_URL).mock(return_value=httpx.Response(200, json=[]))

        sessions = await adapter.list_sessions()
        assert sessions == []

    @pytest.mark.asyncio
    @respx.mock
    async def test_raises_on_error(self, adapter: VolundrHTTPAdapter):
        respx.get(SESSIONS_URL).mock(return_value=httpx.Response(503, text="unavailable"))

        with pytest.raises(httpx.HTTPStatusError):
            await adapter.list_sessions()

    @pytest.mark.asyncio
    @respx.mock
    async def test_sends_auth_token_header(self, adapter: VolundrHTTPAdapter):
        route = respx.get(SESSIONS_URL).mock(return_value=httpx.Response(200, json=[]))

        await adapter.list_sessions(auth_token="list-tok")

        sent = route.calls[0].request
        assert sent.headers["Authorization"] == "Bearer list-tok"


# -------------------------------------------------------------------
# get_pr_status
# -------------------------------------------------------------------


class TestGetPRStatus:
    """Reads the real provider route, which works for a stopped session on any deployment."""

    @staticmethod
    def _session(branch: str = "feat/x-niu-1") -> None:
        respx.get(f"{SESSIONS_URL}/ses-1").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "ses-1",
                    "name": "run",
                    "status": "stopped",
                    "tracker_issue_id": None,
                    "source": {
                        "type": "git",
                        "repo": "https://github.com/o/r",
                        "branch": branch,
                        "base_branch": "main",
                    },
                },
            )
        )

    @staticmethod
    def _pull_request(number: int, branch: str = "feat/x-niu-1", **overrides) -> dict:
        return {
            "number": number,
            "title": "A change",
            "url": f"https://github.com/o/r/pull/{number}",
            "repo_url": "https://github.com/o/r",
            "provider": "github",
            "source_branch": branch,
            "target_branch": "main",
            "status": "open",
            "ci_status": None,
            **overrides,
        }

    @pytest.mark.asyncio
    @respx.mock
    async def test_it_reads_the_newest_pull_request_from_the_sessions_branch(
        self, adapter: VolundrHTTPAdapter
    ):
        self._session()
        route = respx.get(f"{BASE_URL}/api/v1/niuu/repos/prs").mock(
            return_value=httpx.Response(
                200,
                json=[
                    self._pull_request(9, branch="feat/x-niu-2"),
                    self._pull_request(4, status="closed"),
                    self._pull_request(7, status="merged", ci_status="passing"),
                ],
            )
        )

        pr_status = await adapter.get_pr_status("ses-1")

        assert route.calls.last.request.url.params["repo_url"] == "https://github.com/o/r"
        assert route.calls.last.request.url.params["status"] == "all"
        assert pr_status.pr_id == "7"
        assert pr_status.url == "https://github.com/o/r/pull/7"
        assert pr_status.state == "merged"
        assert pr_status.ci_passed is True

    @pytest.mark.asyncio
    @respx.mock
    async def test_failing_ci_reads_as_failed(self, adapter: VolundrHTTPAdapter):
        self._session()
        respx.get(f"{BASE_URL}/api/v1/niuu/repos/prs").mock(
            return_value=httpx.Response(200, json=[self._pull_request(1, ci_status="failing")])
        )

        assert (await adapter.get_pr_status("ses-1")).ci_passed is False

    @pytest.mark.asyncio
    @respx.mock
    async def test_a_branch_with_no_pull_request_is_none(self, adapter: VolundrHTTPAdapter):
        self._session()
        respx.get(f"{BASE_URL}/api/v1/niuu/repos/prs").mock(
            return_value=httpx.Response(200, json=[self._pull_request(1, branch="other")])
        )

        assert await adapter.get_pr_status("ses-1") is None

    @pytest.mark.asyncio
    @respx.mock
    async def test_a_session_that_no_longer_exists_is_none(self, adapter: VolundrHTTPAdapter):
        respx.get(f"{SESSIONS_URL}/ses-1").mock(return_value=httpx.Response(404))

        assert await adapter.get_pr_status("ses-1") is None

    @pytest.mark.asyncio
    @respx.mock
    async def test_raises_on_error(self, adapter: VolundrHTTPAdapter):
        self._session()
        respx.get(f"{BASE_URL}/api/v1/niuu/repos/prs").mock(
            return_value=httpx.Response(500, text="error")
        )

        with pytest.raises(httpx.HTTPStatusError):
            await adapter.get_pr_status("ses-1")


# -------------------------------------------------------------------
# get_chronicle_summary
# -------------------------------------------------------------------


class TestGetChronicleSummary:
    @pytest.mark.asyncio
    @respx.mock
    async def test_success(self, adapter: VolundrHTTPAdapter):
        respx.get(f"{SESSIONS_URL}/ses-1/chronicle").mock(
            return_value=httpx.Response(
                200,
                json={"summary": "All tests pass"},
            )
        )

        summary = await adapter.get_chronicle_summary("ses-1")
        assert summary == "All tests pass"

    @pytest.mark.asyncio
    @respx.mock
    async def test_empty_summary(self, adapter: VolundrHTTPAdapter):
        respx.get(f"{SESSIONS_URL}/ses-1/chronicle").mock(return_value=httpx.Response(200, json={}))

        summary = await adapter.get_chronicle_summary("ses-1")
        assert summary == ""

    @pytest.mark.asyncio
    @respx.mock
    async def test_raises_on_error(self, adapter: VolundrHTTPAdapter):
        respx.get(f"{SESSIONS_URL}/ses-1/chronicle").mock(
            return_value=httpx.Response(503, text="unavailable")
        )

        with pytest.raises(httpx.HTTPStatusError):
            await adapter.get_chronicle_summary("ses-1")


# -------------------------------------------------------------------
# Constructor
# -------------------------------------------------------------------


class TestConstructor:
    def test_strips_trailing_slash(self):
        adapter = VolundrHTTPAdapter(base_url="http://example.com/")
        assert adapter._base_url == "http://example.com"

    def test_default_timeout(self):
        adapter = VolundrHTTPAdapter(base_url="http://example.com")
        assert adapter._timeout == 30.0

    def test_custom_timeout(self):
        adapter = VolundrHTTPAdapter(base_url="http://example.com", timeout=10.0)
        assert adapter._timeout == 10.0

    def test_default_api_key_is_none(self):
        adapter = VolundrHTTPAdapter(base_url="http://example.com")
        assert adapter._api_key is None

    def test_custom_api_key(self):
        adapter = VolundrHTTPAdapter(base_url="http://example.com", api_key="pat-xyz")
        assert adapter._api_key == "pat-xyz"

    def test_api_key_with_timeout(self):
        adapter = VolundrHTTPAdapter(base_url="http://example.com", api_key="pat-xyz", timeout=15.0)
        assert adapter._api_key == "pat-xyz"
        assert adapter._timeout == 15.0

    def test_default_name_is_empty(self):
        adapter = VolundrHTTPAdapter(base_url="http://example.com")
        assert adapter._name == ""

    def test_custom_name(self):
        adapter = VolundrHTTPAdapter(base_url="http://example.com", name="production")
        assert adapter._name == "production"


# -------------------------------------------------------------------
# send_message
# -------------------------------------------------------------------


class TestSendMessage:
    @pytest.mark.asyncio
    @respx.mock
    async def test_success(self, adapter: VolundrHTTPAdapter):
        route = respx.post(f"{SESSIONS_URL}/ses-1/messages").mock(
            return_value=httpx.Response(200, json={"ok": True})
        )

        await adapter.send_message("ses-1", "Fix the test")

        sent = route.calls[0].request
        body = json.loads(sent.content)
        assert body["content"] == "Fix the test"
        # LEX-1910: Ting's messages are automation, never the owner typing.
        assert body["sender"] == {"kind": "agent", "sub_kind": "automation", "name": "ting"}

    @pytest.mark.asyncio
    @respx.mock
    async def test_sends_auth_token(self, adapter: VolundrHTTPAdapter):
        route = respx.post(f"{SESSIONS_URL}/ses-1/messages").mock(
            return_value=httpx.Response(200, json={"ok": True})
        )

        await adapter.send_message("ses-1", "hello", auth_token="pat-abc")

        sent = route.calls[0].request
        assert sent.headers["Authorization"] == "Bearer pat-abc"

    @pytest.mark.asyncio
    @respx.mock
    async def test_raises_on_error(self, adapter: VolundrHTTPAdapter):
        respx.post(f"{SESSIONS_URL}/ses-1/messages").mock(
            return_value=httpx.Response(500, text="error")
        )

        with pytest.raises(httpx.HTTPStatusError):
            await adapter.send_message("ses-1", "hello")

    @pytest.mark.asyncio
    @respx.mock
    async def test_send_directed_room_message(self, adapter: VolundrHTTPAdapter):
        route = respx.post(f"{SESSIONS_URL}/ses-1/room/direct").mock(
            return_value=httpx.Response(200, json={"ok": True})
        )

        await adapter.send_directed_room_message(
            "ses-1",
            "flock-council-chair",
            "Please prefer the staged rollout option.",
        )

        body = json.loads(route.calls[0].request.content)
        assert body["target_peer_id"] == "flock-council-chair"
        assert body["content"] == "Please prefer the staged rollout option."
        assert body["source"] == "ting"

    @pytest.mark.asyncio
    @respx.mock
    async def test_a_refused_room_call_stays_loud(self, adapter):
        respx.post(f"{SESSIONS_URL}/ses-1/room/direct").respond(403, json={})

        with pytest.raises(httpx.HTTPStatusError):
            await adapter.send_directed_room_message("ses-1", "flock-coordinator", "reply")


class TestStopSession:
    @pytest.mark.asyncio
    @respx.mock
    async def test_success(self, adapter: VolundrHTTPAdapter):
        route = respx.post(f"{SESSIONS_URL}/ses-1/stop").mock(
            return_value=httpx.Response(200, json={"id": "ses-1", "status": "stopped"})
        )

        await adapter.stop_session("ses-1")

        assert route.called
        assert route.calls[0].request.method == "POST"

    @pytest.mark.asyncio
    @respx.mock
    async def test_ignores_not_found(self, adapter: VolundrHTTPAdapter):
        respx.post(f"{SESSIONS_URL}/missing/stop").mock(return_value=httpx.Response(404))

        await adapter.stop_session("missing")

    @pytest.mark.asyncio
    @respx.mock
    async def test_sends_auth_token(self, adapter: VolundrHTTPAdapter):
        route = respx.post(f"{SESSIONS_URL}/ses-2/stop").mock(
            return_value=httpx.Response(200, json={"id": "ses-2", "status": "stopped"})
        )

        await adapter.stop_session("ses-2", auth_token="runtime-token")

        sent = route.calls[0].request
        assert sent.headers["Authorization"] == "Bearer runtime-token"

    @pytest.mark.asyncio
    @respx.mock
    async def test_already_stopped_conflict_is_confirmed_by_get(self, adapter: VolundrHTTPAdapter):
        stop = respx.post(f"{SESSIONS_URL}/ses-stopped/stop").mock(
            return_value=httpx.Response(409, json={"detail": "cannot stop from stopped"})
        )
        current = respx.get(f"{SESSIONS_URL}/ses-stopped").mock(
            return_value=httpx.Response(
                200,
                json={"id": "ses-stopped", "name": "done", "status": "stopped"},
            )
        )

        await adapter.stop_session("ses-stopped", auth_token="runtime-token")

        assert stop.called
        assert current.called
        assert current.calls[0].request.headers["Authorization"] == "Bearer runtime-token"

    @pytest.mark.asyncio
    @respx.mock
    async def test_conflict_is_not_success_when_session_is_not_stopped(
        self, adapter: VolundrHTTPAdapter
    ):
        respx.post(f"{SESSIONS_URL}/ses-running/stop").mock(
            return_value=httpx.Response(409, json={"detail": "stop conflict"})
        )
        respx.get(f"{SESSIONS_URL}/ses-running").mock(
            return_value=httpx.Response(
                200,
                json={"id": "ses-running", "name": "live", "status": "running"},
            )
        )

        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            await adapter.stop_session("ses-running")

        assert exc_info.value.response.status_code == 409

    @pytest.mark.asyncio
    @respx.mock
    async def test_conflict_confirmation_failure_is_propagated(self, adapter: VolundrHTTPAdapter):
        respx.post(f"{SESSIONS_URL}/ses-unknown/stop").mock(
            return_value=httpx.Response(409, json={"detail": "stop conflict"})
        )
        respx.get(f"{SESSIONS_URL}/ses-unknown").mock(return_value=httpx.Response(503))

        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            await adapter.stop_session("ses-unknown")

        assert exc_info.value.response.status_code == 503

    @pytest.mark.asyncio
    @respx.mock
    async def test_stop_failure_is_propagated(self, adapter: VolundrHTTPAdapter):
        respx.post(f"{SESSIONS_URL}/ses-failed/stop").mock(return_value=httpx.Response(500))

        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            await adapter.stop_session("ses-failed")

        assert exc_info.value.response.status_code == 500


class TestIntegrationsAndRepos:
    @pytest.mark.asyncio
    @respx.mock
    async def test_list_integration_ids_filters_disabled_connections(
        self, adapter: VolundrHTTPAdapter
    ):
        route = respx.get(f"{BASE_URL}/api/v1/integrations").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {"id": "git", "enabled": True},
                    {"id": "slack", "enabled": False},
                    {"id": "jira"},
                ],
            )
        )

        ids = await adapter.list_integration_ids(auth_token="pat-1")

        assert ids == ["git", "jira"]
        sent = route.calls[0].request
        assert sent.headers["Authorization"] == "Bearer pat-1"

    @pytest.mark.asyncio
    @respx.mock
    async def test_list_repos_flattens_provider_buckets(self, adapter: VolundrHTTPAdapter):
        respx.get(f"{BASE_URL}/api/v1/niuu/repos").mock(
            return_value=httpx.Response(
                200,
                json={
                    "github": [
                        {
                            "org": "niuulabs",
                            "name": "volundr",
                            "url": "https://github.com/niuulabs/volundr",
                        }
                    ],
                    "gitlab": [
                        {
                            "org": "niuulabs",
                            "name": "niuu",
                            "url": "https://gitlab.com/niuulabs/niuu",
                        }
                    ],
                },
            )
        )

        repos = await adapter.list_repos(auth_token="pat-2")

        assert repos == [
            {"org": "niuulabs", "name": "volundr", "url": "https://github.com/niuulabs/volundr"},
            {"org": "niuulabs", "name": "niuu", "url": "https://gitlab.com/niuulabs/niuu"},
        ]

    @pytest.mark.asyncio
    async def test_resolve_repo_url_matches_repo(self, adapter: VolundrHTTPAdapter, monkeypatch):
        async def fake_list_repos(*, auth_token=None, principal=None):
            assert auth_token == "runtime"
            assert principal is None
            return [
                {
                    "org": "niuulabs",
                    "name": "volundr",
                    "url": "https://github.com/niuulabs/volundr",
                },
            ]

        monkeypatch.setattr(adapter, "list_repos", fake_list_repos)

        resolved = await adapter._resolve_repo_url("niuulabs/volundr", auth_token="runtime")

        assert resolved == "https://github.com/niuulabs/volundr"

    @pytest.mark.asyncio
    async def test_resolve_repo_url_returns_none_for_invalid_shorthand(
        self, adapter: VolundrHTTPAdapter, monkeypatch
    ):
        async def fake_list_repos(*, auth_token=None, principal=None):
            return [
                {"org": "niuulabs", "name": "volundr", "url": "https://github.com/niuulabs/volundr"}
            ]

        monkeypatch.setattr(adapter, "list_repos", fake_list_repos)

        assert await adapter._resolve_repo_url("not-a-repo") is None

    @pytest.mark.asyncio
    async def test_resolve_repo_url_handles_repo_lookup_errors(
        self, adapter: VolundrHTTPAdapter, monkeypatch
    ):
        async def broken_list_repos(*, auth_token=None, principal=None):
            raise RuntimeError("boom")

        monkeypatch.setattr(adapter, "list_repos", broken_list_repos)

        assert await adapter._resolve_repo_url("niuulabs/volundr") is None


class TestConversation:
    @pytest.mark.asyncio
    @respx.mock
    async def test_get_conversation(self, adapter: VolundrHTTPAdapter):
        route = respx.get(f"{SESSIONS_URL}/ses-1/conversation").mock(
            return_value=httpx.Response(200, json={"turns": [{"role": "user", "content": "hi"}]})
        )

        conversation = await adapter.get_conversation("ses-1", auth_token="tok-123")

        assert conversation["turns"][0]["content"] == "hi"
        assert route.calls.last.request.headers["Authorization"] == "Bearer tok-123"

    @pytest.mark.asyncio
    async def test_get_last_assistant_message_prefers_recent_json_assessment(
        self, adapter: VolundrHTTPAdapter, monkeypatch
    ):
        async def fake_conversation(session_id: str, **kwargs):
            assert session_id == "ses-1"
            assert kwargs["auth_token"] == "tok-123"
            return {
                "turns": [
                    {"role": "assistant", "content": "plain response"},
                    {"role": "assistant", "content": '{"confidence": 0.92, "summary": "ready"}'},
                    {"role": "assistant", "content": "latest plain response"},
                ]
            }

        monkeypatch.setattr(adapter, "get_conversation", fake_conversation)

        content = await adapter.get_last_assistant_message("ses-1", auth_token="tok-123")

        assert '"confidence": 0.92' in content

    @pytest.mark.asyncio
    async def test_get_last_assistant_message_falls_back_to_latest_assistant(
        self, adapter: VolundrHTTPAdapter, monkeypatch
    ):
        async def fake_conversation(session_id: str, **kwargs):
            return {
                "turns": [
                    {"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "latest assistant reply"},
                ]
            }

        monkeypatch.setattr(adapter, "get_conversation", fake_conversation)

        content = await adapter.get_last_assistant_message("ses-2")

        assert content == "latest assistant reply"

    @pytest.mark.asyncio
    async def test_get_last_assistant_message_raises_when_missing(
        self, adapter: VolundrHTTPAdapter, monkeypatch
    ):
        async def fake_conversation(session_id: str, **kwargs):
            return {"turns": [{"role": "user", "content": "hi"}]}

        monkeypatch.setattr(adapter, "get_conversation", fake_conversation)

        with pytest.raises(ValueError):
            await adapter.get_last_assistant_message("ses-3")


class _FakeLineIterator:
    def __init__(self, lines: list[str]) -> None:
        self._iter = iter(lines)

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        try:
            return next(self._iter)
        except StopIteration as exc:
            raise StopAsyncIteration from exc


class _FakeStreamResponse:
    def __init__(self, lines: list[str], status_code: int = 200) -> None:
        self._lines = lines
        self.status_code = status_code
        self.request = httpx.Request("GET", f"{BASE_URL}/api/v1/forge/sessions/stream")

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                "stream failed",
                request=self.request,
                response=httpx.Response(self.status_code, request=self.request),
            )

    def aiter_lines(self) -> _FakeLineIterator:
        return _FakeLineIterator(self._lines)


class _FakeAsyncClient:
    def __init__(self, response: _FakeStreamResponse, expected_headers: dict[str, str]) -> None:
        self._response = response
        self._expected_headers = expected_headers
        # VolundrHTTPAdapter._client() reads .timeout.connect back off the
        # client build_guild_httpx_client() returned (to strip the read
        # timeout for this streaming call) — a real httpx.AsyncClient always
        # has one; this fake needs the same shape.
        self.timeout = httpx.Timeout(30.0, connect=5.0)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def stream(self, method: str, url: str, headers: dict[str, str]):
        assert method == "GET"
        assert url == f"{BASE_URL}/api/v1/forge/sessions/stream"
        assert headers == self._expected_headers
        return self._response


class TestSubscribeActivity:
    @pytest.mark.asyncio
    async def test_yields_activity_and_terminal_session_updates(
        self, adapter: VolundrHTTPAdapter, monkeypatch
    ):
        activity_event = {
            "session_id": "ses-1",
            "state": "running",
            "metadata": {"step": "plan"},
            "owner_id": "user-1",
        }
        session_updated_event = {
            "id": "ses-2",
            "status": "stopped",
            "owner_id": "user-2",
        }
        response = _FakeStreamResponse(
            [
                "event: session_activity",
                f"data: {json.dumps(activity_event)}",
                "",
                "event: session_updated",
                f"data: {json.dumps(session_updated_event)}",
                "",
                "event: session_updated",
                f"data: {json.dumps({'id': 'ses-3', 'status': 'running', 'owner_id': 'user-3'})}",
                "",
                "event: session_activity",
                "data: not-json",
                "",
            ]
        )

        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda *args, **kwargs: _FakeAsyncClient(response, expected_headers={}),
        )

        items = [item async for item in adapter.subscribe_activity()]

        assert isinstance(items[0], ActivityStreamConnected)
        events = items[1:]
        assert len(events) == 2
        assert events[0].session_id == "ses-1"
        assert events[0].state == "running"
        assert events[0].metadata == {"step": "plan"}
        assert events[1].session_id == "ses-2"
        assert events[1].session_status == "stopped"
        assert events[1].metadata == {}

    @pytest.mark.asyncio
    async def test_a_failed_session_carries_voelundrs_error(
        self, adapter: VolundrHTTPAdapter, monkeypatch
    ):
        """A build that could not be scheduled failed its A2A task as a bare
        "Session failed"; the reason was in the event and was dropped."""
        failed = {
            "id": "ses-9",
            "status": "failed",
            "owner_id": "user-1",
            "error": "pod skuld-ses-9-x: FailedScheduling: 1 Insufficient memory",
        }
        response = _FakeStreamResponse(
            ["event: session_updated", f"data: {json.dumps(failed)}", ""]
        )
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda *args, **kwargs: _FakeAsyncClient(response, expected_headers={}),
        )

        items = [item async for item in adapter.subscribe_activity()]

        (event,) = items[1:]
        assert event.session_status == "failed"
        assert event.metadata == {"error": failed["error"]}

    @pytest.mark.asyncio
    async def test_uses_service_auth_headers(self, monkeypatch):
        adapter = VolundrHTTPAdapter(
            base_url=BASE_URL,
            auth=StaticAuth({"Authorization": "Bearer service-token"}),
            config={"allow_plaintext": True},
        )
        response = _FakeStreamResponse(
            [
                "event: session_updated",
                f"data: {json.dumps({'id': 'ses-1', 'status': 'failed', 'owner_id': 'user-1'})}",
                "",
            ]
        )
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda *args, **kwargs: _FakeAsyncClient(
                response,
                expected_headers={"Authorization": "Bearer service-token"},
            ),
        )

        items = [item async for item in adapter.subscribe_activity()]

        assert isinstance(items[0], ActivityStreamConnected)
        events = items[1:]
        assert events[0].session_id == "ses-1"

    @pytest.mark.asyncio
    async def test_yields_connected_marker_before_an_empty_stream_ends(
        self, adapter: VolundrHTTPAdapter, monkeypatch
    ):
        """Even a stream with zero activity events yields the marker —

        it signals "the connection opened", not "an event arrived".
        """
        response = _FakeStreamResponse([])
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda *args, **kwargs: _FakeAsyncClient(response, expected_headers={}),
        )

        items = [item async for item in adapter.subscribe_activity()]

        assert len(items) == 1
        assert isinstance(items[0], ActivityStreamConnected)

    @pytest.mark.asyncio
    async def test_connect_failure_never_yields_the_connected_marker(
        self, adapter: VolundrHTTPAdapter, monkeypatch
    ):
        """A connect that fails (here, a non-2xx response) must raise

        before yielding anything — a caller must never see
        ``ActivityStreamConnected`` for a connection that didn't actually
        open.
        """
        response = _FakeStreamResponse([], status_code=503)
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda *args, **kwargs: _FakeAsyncClient(response, expected_headers={}),
        )

        items = []
        with pytest.raises(httpx.HTTPStatusError):
            async for item in adapter.subscribe_activity():
                items.append(item)

        assert items == []


PROJECTS_URL = f"{BASE_URL}/api/v1/forge/projects"
FLAGS_URL = f"{BASE_URL}/api/v1/forge/feature-flags"
PROJECT_ID = "5c3115f1-0b77-44c3-a4a6-ae4eca22239a"


def _flags(instance_id: str | None = "forge-host") -> httpx.Response:
    return httpx.Response(200, json={"project_instance_id": instance_id})


@respx.mock
async def test_get_project_returns_the_project_and_its_host_id(
    adapter: VolundrHTTPAdapter,
) -> None:
    respx.get(f"{PROJECTS_URL}/{PROJECT_ID}").mock(
        return_value=httpx.Response(200, json={"id": PROJECT_ID, "name": "Shop"})
    )
    respx.get(FLAGS_URL).mock(return_value=_flags())

    project = await adapter.get_project(PROJECT_ID)

    assert project == ForgeProjectRef(id=PROJECT_ID, name="Shop", instance_id="forge-host")


@respx.mock
async def test_list_member_project_ids_reads_the_callers_projects(
    adapter: VolundrHTTPAdapter,
) -> None:
    other = "0d3b2f6e-1111-4222-8333-444455556666"
    route = respx.get(PROJECTS_URL).mock(
        return_value=httpx.Response(
            200, json=[{"id": PROJECT_ID, "name": "Shop"}, {"id": other, "name": "Docs"}]
        )
    )

    assert await adapter.list_member_project_ids(auth_token="tok") == [PROJECT_ID, other]
    assert route.calls.last.request.headers["authorization"] == "Bearer tok"


@respx.mock
async def test_list_member_project_ids_raises_when_forge_refuses(
    adapter: VolundrHTTPAdapter,
) -> None:
    respx.get(PROJECTS_URL).mock(return_value=httpx.Response(503))

    with pytest.raises(httpx.HTTPStatusError):
        await adapter.list_member_project_ids()


@respx.mock
async def test_get_project_role_reads_the_callers_role_with_their_login(
    adapter: VolundrHTTPAdapter,
) -> None:
    route = respx.get(f"{PROJECTS_URL}/{PROJECT_ID}/role").mock(
        return_value=httpx.Response(200, json={"project_id": PROJECT_ID, "role": "owner"})
    )

    assert await adapter.get_project_role(PROJECT_ID, auth_token="tok") == "owner"
    assert route.calls.last.request.headers["authorization"] == "Bearer tok"


@respx.mock
async def test_get_project_role_is_none_when_forge_has_no_such_project_for_the_caller(
    adapter: VolundrHTTPAdapter,
) -> None:
    respx.get(f"{PROJECTS_URL}/{PROJECT_ID}/role").mock(return_value=httpx.Response(404))

    assert await adapter.get_project_role(PROJECT_ID) is None


@respx.mock
async def test_get_project_role_raises_when_forge_cannot_answer(
    adapter: VolundrHTTPAdapter,
) -> None:
    respx.get(f"{PROJECTS_URL}/{PROJECT_ID}/role").mock(return_value=httpx.Response(503))

    with pytest.raises(httpx.HTTPStatusError):
        await adapter.get_project_role(PROJECT_ID)


@respx.mock
async def test_get_project_answers_none_for_a_project_this_forge_does_not_know(
    adapter: VolundrHTTPAdapter,
) -> None:
    respx.get(f"{PROJECTS_URL}/{PROJECT_ID}").mock(return_value=httpx.Response(404))

    assert await adapter.get_project(PROJECT_ID) is None


@respx.mock
async def test_a_forge_without_projects_says_so(adapter: VolundrHTTPAdapter) -> None:
    respx.get(f"{PROJECTS_URL}/{PROJECT_ID}").mock(
        return_value=httpx.Response(200, json={"id": PROJECT_ID, "name": "Shop"})
    )
    respx.get(FLAGS_URL).mock(return_value=_flags(None))

    with pytest.raises(httpx.HTTPError, match="serves no projects"):
        await adapter.get_project(PROJECT_ID)


@respx.mock
async def test_ensure_project_leaves_a_known_project_alone(adapter: VolundrHTTPAdapter) -> None:
    respx.get(f"{PROJECTS_URL}/{PROJECT_ID}").mock(
        return_value=httpx.Response(200, json={"id": PROJECT_ID, "name": "Shop"})
    )
    respx.get(FLAGS_URL).mock(return_value=_flags())
    created = respx.post(PROJECTS_URL)

    project = await adapter.ensure_project(PROJECT_ID, "Other name")

    assert project.name == "Shop"
    assert not created.called


@respx.mock
async def test_ensure_project_creates_it_under_works_id(adapter: VolundrHTTPAdapter) -> None:
    respx.get(f"{PROJECTS_URL}/{PROJECT_ID}").mock(return_value=httpx.Response(404))
    respx.get(FLAGS_URL).mock(return_value=_flags())
    created = respx.post(PROJECTS_URL).mock(
        return_value=httpx.Response(201, json={"id": PROJECT_ID, "name": "Shop"})
    )

    project = await adapter.ensure_project(PROJECT_ID, "Shop")

    assert json.loads(created.calls.last.request.content) == {"id": PROJECT_ID, "name": "Shop"}
    assert project.instance_id == "forge-host"


@respx.mock
async def test_ensure_project_reports_why_forge_refused(adapter: VolundrHTTPAdapter) -> None:
    respx.get(f"{PROJECTS_URL}/{PROJECT_ID}").mock(return_value=httpx.Response(404))
    respx.post(PROJECTS_URL).mock(
        return_value=httpx.Response(409, json={"detail": "Project ID already taken"})
    )

    with pytest.raises(httpx.HTTPStatusError, match="Project ID already taken"):
        await adapter.ensure_project(PROJECT_ID, "Shop")


@respx.mock
async def test_session_project_reads_the_membership(adapter: VolundrHTTPAdapter) -> None:
    respx.get(f"{SESSIONS_URL}/ses-1/project").mock(
        return_value=httpx.Response(
            200, json={"revision": 1, "coordination": {"project_id": PROJECT_ID}}
        )
    )
    respx.get(f"{SESSIONS_URL}/ses-2/project").mock(
        return_value=httpx.Response(200, json={"revision": 0, "coordination": None})
    )

    assert await adapter.session_project("ses-1") == PROJECT_ID
    assert await adapter.session_project("ses-2") is None


@respx.mock
async def test_join_project_leaves_a_member_alone(adapter: VolundrHTTPAdapter) -> None:
    respx.get(f"{SESSIONS_URL}/ses-1/project").mock(
        return_value=httpx.Response(
            200, json={"revision": 3, "coordination": {"project_id": PROJECT_ID}}
        )
    )
    assigned = respx.put(f"{SESSIONS_URL}/ses-1/project")

    await adapter.join_project("ses-1", PROJECT_ID, role="coordinator")

    assert not assigned.called


@respx.mock
async def test_join_project_assigns_at_the_session_revision(adapter: VolundrHTTPAdapter) -> None:
    respx.get(f"{SESSIONS_URL}/ses-1/project").mock(
        return_value=httpx.Response(200, json={"revision": 2, "coordination": None})
    )
    assigned = respx.put(f"{SESSIONS_URL}/ses-1/project").mock(
        return_value=httpx.Response(200, json={})
    )

    await adapter.join_project("ses-1", PROJECT_ID, role="coordinator")

    assert json.loads(assigned.calls.last.request.content) == {
        "project_id": PROJECT_ID,
        "expected_revision": 2,
        "role": "coordinator",
    }


@respx.mock
async def test_a_launch_carries_its_project_and_parent(adapter: VolundrHTTPAdapter) -> None:
    created = respx.post(SESSIONS_URL).mock(
        return_value=httpx.Response(
            201, json={"id": "ses-1", "name": "work", "status": "created", "source": {}}
        )
    )

    await adapter.spawn_session(
        SpawnRequest(
            name="work",
            repo="",
            branch="",
            model="m",
            tracker_issue_id="NIU-1",
            tracker_issue_url="",
            system_prompt="",
            initial_prompt="go",
            base_branch="",
            membership=SessionMembership(
                project_id=PROJECT_ID,
                role="worker",
                parent_instance_id="forge-host",
                parent_session_id="coordinator-1",
                objective="Delivery",
                labels=("work-project:p1",),
            ),
        )
    )

    assert json.loads(created.calls.last.request.content)["coordination"] == {
        "project_id": PROJECT_ID,
        "role": "worker",
        "objective": "Delivery",
        "labels": ["work-project:p1"],
        "parent": {"instance_id": "forge-host", "session_id": "coordinator-1"},
    }


# -------------------------------------------------------------------
# host_tag_sets
# -------------------------------------------------------------------

TAG_SETS_URL = f"{BASE_URL}/api/v1/forge/compute/hosts/tag-sets"


class TestHostTagSets:
    @pytest.mark.asyncio
    @respx.mock
    async def test_returns_the_forges_tag_sets_with_the_callers_credentials(
        self, adapter: VolundrHTTPAdapter
    ):
        route = respx.get(TAG_SETS_URL).mock(
            return_value=httpx.Response(200, json={"tag_sets": [["gpu", "site:a"], ["site:a"]]})
        )

        tag_sets = await adapter.host_tag_sets(auth_token="pat-1")

        assert tag_sets == [["gpu", "site:a"], ["site:a"]]
        assert route.calls[0].request.headers["Authorization"] == "Bearer pat-1"

    @pytest.mark.asyncio
    @respx.mock
    async def test_a_404_means_the_forge_has_no_hosts(self, adapter: VolundrHTTPAdapter):
        respx.get(TAG_SETS_URL).mock(return_value=httpx.Response(404, json={"detail": "Not Found"}))

        assert await adapter.host_tag_sets() == []

    @pytest.mark.asyncio
    @respx.mock
    @pytest.mark.parametrize(
        "response",
        [
            httpx.Response(500, json={"detail": "boom"}),
            httpx.Response(403, json={"detail": "no"}),
            httpx.Response(200, content=b"not json"),
            httpx.Response(200, json=["gpu"]),
            httpx.Response(200, json={"tag_sets": "gpu"}),
            httpx.Response(200, json={"tag_sets": [["gpu", 3]]}),
        ],
    )
    async def test_any_other_answer_is_unreadable_and_names_the_target(
        self, adapter: VolundrHTTPAdapter, response: httpx.Response
    ):
        respx.get(TAG_SETS_URL).mock(return_value=response)

        with pytest.raises(HostTagSetsUnreadableError, match="test-cluster"):
            await adapter.host_tag_sets()

    @pytest.mark.asyncio
    @respx.mock
    async def test_a_transport_failure_is_unreadable_not_empty(self, adapter: VolundrHTTPAdapter):
        respx.get(TAG_SETS_URL).mock(side_effect=httpx.ConnectError("refused"))

        with pytest.raises(HostTagSetsUnreadableError, match="ConnectError"):
            await adapter.host_tag_sets()


class TestStepSessions:
    """The client side of the phase 2 contract: step-host sessions and step activations."""

    @pytest.mark.asyncio
    @respx.mock
    async def test_create_step_session_sends_the_pinned_document_and_the_step_host_marker(
        self, adapter: VolundrHTTPAdapter
    ):
        route = respx.post(SESSIONS_URL).mock(
            return_value=httpx.Response(
                201,
                json={
                    "id": "ses-9",
                    "name": "wf-run-coder",
                    "status": "creating",
                    "tracker_issue_id": "workflow:run",
                    "source": {"repo": "https://github.com/niuulabs/volundr.git"},
                },
            )
        )
        document = {"schema_version": 1, "id": "coder", "revision": "r1", "definition": {}}

        session = await adapter.create_step_session(
            StepSessionRequest(
                name="wf-run-coder",
                model="claude-sonnet-4-6",
                persona_definition=document,
                tracker_issue_id="workflow:run",
                run_id=contract.RUN_ID,
                member="coder",
                persona_alias="coder",
                orchestration="engine",
                event_filters={"area": "backend"},
                topics=("code.requested", "merge.approved"),
                repo="https://github.com/niuulabs/volundr.git",
                branch="feat/x",
                base_branch="main",
            )
        )

        body = json.loads(route.calls[0].request.content)
        assert body["persona_definition"] == document
        assert body["workflow_step_host"] is True
        assert body["issue_id"] == "workflow:run"
        assert body["workflow_run_id"] == contract.RUN_ID
        assert body["workflow_member"] == "coder"
        assert body["workflow_persona_alias"] == "coder"
        assert body["workflow_event_filters"] == {"area": "backend"}
        assert body["workflow_topics"] == ["code.requested", "merge.approved"]
        assert body["workflow_orchestration"] == "engine"
        assert "metadata" not in body
        assert body["model"] == "claude-sonnet-4-6"
        assert "persona_name" not in body
        assert body["source"]["branch"] == "feat/x"
        assert "system_prompt" not in body  # the member has no extra prompt
        assert "mcp_servers" not in body  # the member asks for no MCP servers
        assert "workload_config" not in body  # the member sets no effort
        assert "definition" not in body  # Forge picks the model's session definition
        assert "coordination" not in body  # the run is in no project
        assert session.id == "ses-9"
        assert session.tracker_issue_id == "workflow:run"

    @pytest.mark.asyncio
    @respx.mock
    async def test_a_members_extra_prompt_is_sent_as_the_sessions_system_prompt(
        self, adapter: VolundrHTTPAdapter
    ):
        route = respx.post(SESSIONS_URL).mock(
            return_value=httpx.Response(201, json={"id": "ses-9", "name": "n", "status": "created"})
        )

        await adapter.create_step_session(
            StepSessionRequest(
                name="n",
                model="m",
                persona_definition={},
                tracker_issue_id="workflow:run",
                run_id=contract.RUN_ID,
                member="coder",
                persona_alias="coder",
                orchestration="engine",
                system_prompt="Only touch probe/.",
            )
        )

        assert json.loads(route.calls[0].request.content)["system_prompt"] == "Only touch probe/."

    @pytest.mark.asyncio
    @respx.mock
    async def test_a_members_mcp_servers_are_sent_as_the_sessions_mcp_servers(
        self, adapter: VolundrHTTPAdapter
    ):
        route = respx.post(SESSIONS_URL).mock(
            return_value=httpx.Response(201, json={"id": "ses-9", "name": "n", "status": "created"})
        )

        await adapter.create_step_session(
            StepSessionRequest(
                name="n",
                model="m",
                persona_definition={},
                tracker_issue_id="workflow:run",
                run_id=contract.RUN_ID,
                member="coder",
                persona_alias="coder",
                orchestration="engine",
                mcp_servers=("example-mcp", "another-mcp"),
            )
        )

        body = json.loads(route.calls[0].request.content)
        assert body["mcp_servers"] == ["example-mcp", "another-mcp"]

    @pytest.mark.asyncio
    @respx.mock
    async def test_a_members_effort_and_definition_are_sent_to_forge(
        self, adapter: VolundrHTTPAdapter
    ):
        route = respx.post(SESSIONS_URL).mock(
            return_value=httpx.Response(201, json={"id": "ses-9", "name": "n", "status": "created"})
        )

        await adapter.create_step_session(
            StepSessionRequest(
                name="n",
                model="m",
                persona_definition={},
                tracker_issue_id="workflow:run",
                run_id=contract.RUN_ID,
                member="coder",
                persona_alias="coder",
                orchestration="engine",
                reasoning_effort="high",
                definition="skuldCodex",
            )
        )

        body = json.loads(route.calls[0].request.content)
        assert body["workload_config"] == {"reasoningEffort": "high"}
        assert body["definition"] == "skuldCodex"

    @pytest.mark.asyncio
    @respx.mock
    async def test_a_notice_goes_to_the_rooms_notice_operation(self, adapter: VolundrHTTPAdapter):
        route = respx.post(f"{SESSIONS_URL}/room-1/room/notice").mock(
            return_value=httpx.Response(200, json={"status": "posted"})
        )

        await adapter.post_room_notice(
            "room-1", "coder closed Write the code: pass.", notice_id="s-1:closed"
        )

        assert json.loads(route.calls[0].request.content) == {
            "content": "coder closed Write the code: pass.",
            "notice_id": "s-1:closed",
        }

    @pytest.mark.asyncio
    @respx.mock
    async def test_playability_asks_forge_for_every_member_and_reads_its_verdicts(
        self, adapter: VolundrHTTPAdapter
    ):
        route = respx.post(f"{SESSIONS_URL}/playability").mock(
            return_value=httpx.Response(
                200,
                json={
                    "members": [
                        {
                            "member": "security-auditor",
                            "model": "gpt-5.6-terra",
                            "definition": "skuldCodex",
                            "transport": "skuld.transports.codex_ws.CodexWebSocketTransport",
                            "playable": False,
                            "reasons": ["prompt mode needs an operator"],
                        }
                    ]
                },
            )
        )
        document = {"id": "security-auditor", "revision": "r", "definition": {}}

        [verdict] = await adapter.check_playability(
            [RunMember("security-auditor", "gpt-5.6-terra", document)]
        )

        assert json.loads(route.calls[0].request.content) == {
            "members": [
                {
                    "member": "security-auditor",
                    "model": "gpt-5.6-terra",
                    "persona_definition": document,
                }
            ]
        }
        assert verdict == MemberPlayability(
            "security-auditor",
            "gpt-5.6-terra",
            "skuld.transports.codex_ws.CodexWebSocketTransport",
            ("prompt mode needs an operator",),
        )
        assert not verdict.playable

    @pytest.mark.asyncio
    @respx.mock
    async def test_a_playability_check_forge_refuses_is_raised(self, adapter: VolundrHTTPAdapter):
        respx.post(f"{SESSIONS_URL}/playability").mock(
            return_value=httpx.Response(422, json={"detail": "no checker configured"})
        )

        with pytest.raises(httpx.HTTPStatusError, match="no checker configured"):
            await adapter.check_playability([RunMember("coder", "m", {"id": "coder"})])

    @pytest.mark.asyncio
    @respx.mock
    async def test_a_notice_forge_refuses_is_raised(self, adapter: VolundrHTTPAdapter):
        respx.post(f"{SESSIONS_URL}/room-1/room/notice").mock(
            return_value=httpx.Response(503, json={"detail": "Room mode is not enabled"})
        )

        with pytest.raises(httpx.HTTPStatusError, match="Room mode is not enabled"):
            await adapter.post_room_notice("room-1", "x", notice_id="n")

    @pytest.mark.asyncio
    @respx.mock
    async def test_a_member_is_created_hosted_by_the_runs_root(self, adapter: VolundrHTTPAdapter):
        route = respx.post(SESSIONS_URL).mock(
            return_value=httpx.Response(
                201,
                json={"id": "ses-9", "name": "n", "status": "created", "hosted_by": "room-1"},
            )
        )
        request = StepSessionRequest(
            name="n",
            model="m",
            persona_definition={},
            tracker_issue_id="workflow:run",
            run_id=contract.RUN_ID,
            member="coder",
            persona_alias="coder",
            orchestration="engine",
            hosted_by="room-1",
        )

        session = await adapter.create_step_session(request)

        assert json.loads(route.calls[0].request.content)["hosted_by"] == "room-1"
        assert session.hosted_by == "room-1"

    @pytest.mark.asyncio
    @respx.mock
    async def test_a_member_with_no_root_sends_no_hosted_by(self, adapter: VolundrHTTPAdapter):
        route = respx.post(SESSIONS_URL).mock(
            return_value=httpx.Response(201, json={"id": "ses-9", "name": "n", "status": "created"})
        )

        session = await adapter.create_step_session(
            StepSessionRequest(
                name="n",
                model="m",
                persona_definition={},
                tracker_issue_id="workflow:run",
                run_id=contract.RUN_ID,
                member="coder",
                persona_alias="coder",
                orchestration="engine",
            )
        )

        assert "hosted_by" not in json.loads(route.calls[0].request.content)
        assert session.hosted_by == ""

    @pytest.mark.asyncio
    @respx.mock
    async def test_a_refused_attach_names_forges_reason(self, adapter: VolundrHTTPAdapter):
        respx.post(SESSIONS_URL).mock(
            return_value=httpx.Response(
                409, json={"detail": "a run's members are fixed when its unit starts"}
            )
        )

        with pytest.raises(
            httpx.HTTPStatusError, match="members are fixed when its unit starts"
        ) as raised:
            await adapter.create_step_session(
                StepSessionRequest(
                    name="n",
                    model="m",
                    persona_definition={},
                    tracker_issue_id="workflow:run",
                    run_id=contract.RUN_ID,
                    member="coder",
                    persona_alias="coder",
                    orchestration="engine",
                    hosted_by="room-1",
                )
            )

        assert raised.value.response.status_code == 409

    @pytest.mark.asyncio
    @respx.mock
    async def test_the_run_root_is_created_as_a_room_that_hosts_members(
        self, adapter: VolundrHTTPAdapter
    ):
        route = respx.post(SESSIONS_URL).mock(
            return_value=httpx.Response(
                201, json={"id": "room-1", "name": "wf-run", "status": "created"}
            )
        )

        session = await adapter.create_run_room(
            RunRoomRequest(
                name="wf-run",
                model="m",
                tracker_issue_id="workflow:run",
                run_id=contract.RUN_ID,
                orchestration="engine",
                hosts_members=True,
            )
        )

        body = json.loads(route.calls[0].request.content)
        assert body["workflow_run_room"] is True
        assert body["workflow_orchestration"] == "engine"
        assert body["hosts_members"] is True
        assert "coordination" not in body  # the run is in no project
        assert session.status == "created"

    @pytest.mark.asyncio
    @respx.mock
    async def test_a_room_that_hosts_nothing_sends_no_hosts_members(
        self, adapter: VolundrHTTPAdapter
    ):
        route = respx.post(SESSIONS_URL).mock(
            return_value=httpx.Response(
                201, json={"id": "room-1", "name": "wf-run", "status": "created"}
            )
        )

        await adapter.create_run_room(
            RunRoomRequest(
                name="wf-run",
                model="m",
                tracker_issue_id="workflow:run",
                run_id=contract.RUN_ID,
                orchestration="engine",
                membership=SessionMembership(project_id="p-1", role="coordinator"),
            )
        )

        body = json.loads(route.calls[0].request.content)
        assert "hosts_members" not in body
        assert body["coordination"]["project_id"] == "p-1"

    @pytest.mark.asyncio
    @respx.mock
    async def test_an_offer_goes_to_the_rooms_offer_operation_as_given(
        self, adapter: VolundrHTTPAdapter
    ):
        route = respx.post(f"{SESSIONS_URL}/room-1/room/offer").mock(
            return_value=httpx.Response(200, json={"status": "published"})
        )
        offer = {"kind": "step.offered", "offer_id": "offer-1", "signature": {"key": "abc"}}

        await adapter.post_room_offer("room-1", offer)

        assert json.loads(route.calls[0].request.content) == offer

    @pytest.mark.asyncio
    @respx.mock
    async def test_an_offer_forge_refuses_is_raised_with_its_reason(
        self, adapter: VolundrHTTPAdapter
    ):
        respx.post(f"{SESSIONS_URL}/room-1/room/offer").mock(
            return_value=httpx.Response(403, json={"detail": "only the owner's services offer"})
        )

        with pytest.raises(httpx.HTTPStatusError, match="only the owner's services offer"):
            await adapter.post_room_offer("room-1", {"offer_id": "offer-1"})

    @pytest.mark.asyncio
    @respx.mock
    async def test_a_step_session_joins_the_runs_project_as_its_member(
        self, adapter: VolundrHTTPAdapter
    ):
        route = respx.post(SESSIONS_URL).mock(
            return_value=httpx.Response(201, json={"id": "ses-9", "name": "n", "status": "created"})
        )

        await adapter.create_step_session(
            StepSessionRequest(
                name="n",
                model="m",
                persona_definition={},
                tracker_issue_id="workflow:run",
                run_id=contract.RUN_ID,
                member="reviewer",
                persona_alias="reviewer",
                orchestration="engine",
                membership=SessionMembership(
                    project_id="11111111-1111-1111-1111-111111111111",
                    role="reviewer",
                    objective="Build: Add the export endpoint",
                    labels=("workflow-run:run",),
                ),
            )
        )

        assert json.loads(route.calls[0].request.content)["coordination"] == {
            "project_id": "11111111-1111-1111-1111-111111111111",
            "role": "reviewer",
            "objective": "Build: Add the export endpoint",
            "labels": ["workflow-run:run"],
        }

    @pytest.mark.asyncio
    @respx.mock
    async def test_a_refused_step_session_names_forges_reason(self, adapter: VolundrHTTPAdapter):
        respx.post(SESSIONS_URL).mock(
            return_value=httpx.Response(422, json={"detail": "persona digest mismatch"})
        )

        with pytest.raises(httpx.HTTPStatusError, match="persona digest mismatch"):
            await adapter.create_step_session(
                StepSessionRequest(
                    name="wf-run-coder",
                    model="m",
                    persona_definition={},
                    tracker_issue_id="workflow:run",
                    run_id=contract.RUN_ID,
                    member="coder",
                    persona_alias="coder",
                    orchestration="engine",
                )
            )

    @pytest.mark.asyncio
    @respx.mock
    async def test_a_session_notification_is_submitted_with_its_idempotency_key(
        self, adapter: VolundrHTTPAdapter
    ):
        route = respx.post(f"{SESSIONS_URL}/ses-1/notifications").mock(
            return_value=httpx.Response(201, json={"id": "n-1"})
        )

        stored = await adapter.submit_session_notification(
            "ses-1", {"kind": "attention", "title": "t"}, idempotency_key="workflow-gate:r:a"
        )

        assert stored == {"id": "n-1"}
        assert json.loads(route.calls[0].request.content) == {
            "kind": "attention",
            "title": "t",
            "idempotency_key": "workflow-gate:r:a",
        }

    @pytest.mark.asyncio
    @respx.mock
    async def test_a_notification_forge_refuses_stays_loud(self, adapter: VolundrHTTPAdapter):
        respx.post(f"{SESSIONS_URL}/ses-1/notifications").mock(
            return_value=httpx.Response(422, json={"detail": "title too long"})
        )

        with pytest.raises(httpx.HTTPStatusError, match="title too long"):
            await adapter.submit_session_notification("ses-1", {}, idempotency_key="k")

    @pytest.mark.asyncio
    @respx.mock
    async def test_resolving_a_notification_names_why(self, adapter: VolundrHTTPAdapter):
        route = respx.put(SESSIONS_URL.replace("/sessions", "/notifications/n-1/resolve")).mock(
            return_value=httpx.Response(200, json={"id": "n-1"})
        )

        assert await adapter.resolve_notification("n-1", resolution="Approved.") == {"id": "n-1"}
        assert json.loads(route.calls[0].request.content) == {"resolution": "Approved."}

    @pytest.mark.asyncio
    @respx.mock
    async def test_a_resolve_forge_refuses_stays_loud(self, adapter: VolundrHTTPAdapter):
        respx.put(SESSIONS_URL.replace("/sessions", "/notifications/n-1/resolve")).mock(
            return_value=httpx.Response(404, json={"detail": "not found"})
        )

        with pytest.raises(httpx.HTTPStatusError, match="not found"):
            await adapter.resolve_notification("n-1", resolution="x")
