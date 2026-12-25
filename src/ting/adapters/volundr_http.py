"""Volundr HTTP adapter — calls the Volundr REST API."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncGenerator, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse, urlunparse

import httpx

from niuu.adapters.outbound.guild_transport import (
    GuildTransportError,
    build_guild_httpx_client,
)
from niuu.domain.delivery import (
    AcceptancePolicy,
    CandidateEvidence,
    CheckReceipt,
    EvidenceValidationReport,
    IntegrationCandidateInspection,
    IntegrationReceipt,
    MergeReceipt,
    MergeRequest,
    ReviewCandidate,
    WorkspaceAllocation,
)
from niuu.domain.models import Principal
from niuu.ports.http_auth import HttpAuthPort
from personas.domain.persona_document import PortablePersonaDefinition, parse_portable_persona
from ting.domain.models import PRStatus
from ting.domain.run_members import RunMember
from ting.ports.volundr import (
    ActivityEvent,
    ActivityStreamConnected,
    ForgeProjectRef,
    HostTagSetsUnreadableError,
    MemberPlayability,
    PublicSessionLogEntry,
    PublicSessionLogPage,
    RunRoomRequest,
    SessionMembership,
    SpawnRequest,
    StepSessionRequest,
    VolundrPort,
    VolundrSession,
)

logger = logging.getLogger(__name__)

_CI_PASSED = {"passing": True, "failing": False}

FORGE_API_PREFIX = "/api/v1/forge"
FORGE_SESSIONS_PATH = f"{FORGE_API_PREFIX}/sessions"
FORGE_PROJECTS_PATH = "/api/v1/forge/projects"
FORGE_FEATURE_FLAGS_PATH = "/api/v1/forge/feature-flags"
FORGE_HOST_TAG_SETS_PATH = "/api/v1/forge/compute/hosts/tag-sets"
REPO_PULL_REQUESTS_PATH = "/api/v1/niuu/repos/prs"
INTEGRATIONS_PATH = "/api/v1/integrations"
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}


def _looks_like_local_path(value: str) -> bool:
    trimmed = value.strip()
    return trimmed.startswith(("/", "~", "./", "../"))


def _local_mount_path(value: str) -> str | None:
    """Return an absolute local workspace path when a repo field is a path."""
    if not _looks_like_local_path(value):
        return None
    return str(Path(value).expanduser().resolve())


def _coordination_fields(data: Mapping[str, Any]) -> dict[str, str]:
    """A Forge session's project, parent session and unit root, as Ting reads them."""
    coordination = data.get("coordination") or {}
    parent = coordination.get("parent") or {}
    return {
        "project_id": str(coordination.get("project_id") or ""),
        "parent_session_id": str(parent.get("session_id") or ""),
        "hosted_by": str(data.get("hosted_by") or ""),
    }


def _coordination_payload(membership: SessionMembership) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "project_id": membership.project_id,
        "role": membership.role,
        "objective": membership.objective,
        "labels": list(membership.labels),
    }
    if membership.parent_session_id:
        payload["parent"] = {
            "instance_id": membership.parent_instance_id,
            "session_id": membership.parent_session_id,
        }
    return payload


def _public_chat_endpoint(chat_endpoint: str | None, base_url: str) -> str | None:
    if not chat_endpoint:
        return chat_endpoint
    parsed = urlparse(chat_endpoint)
    if parsed.hostname not in _LOOPBACK_HOSTS:
        return chat_endpoint
    base = urlparse(base_url)
    if not base.scheme or not base.netloc:
        return chat_endpoint
    scheme = "wss" if base.scheme == "https" else "ws"
    return urlunparse(
        (scheme, base.netloc, parsed.path, parsed.params, parsed.query, parsed.fragment)
    )


TING_SENDER = {"kind": "agent", "sub_kind": "automation", "name": "ting"}


class VolundrHTTPAdapter(VolundrPort):
    """Calls Volundr's REST API to manage sessions."""

    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        timeout: float = 30.0,
        name: str = "",
        target_id: str | None = None,
        tags: list[str] | None = None,
        auth: HttpAuthPort | None = None,
        config: dict[str, Any] | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._timeout = timeout
        self._name = name
        self._target_id = target_id or name
        self._tags = list(tags or [])
        self._auth = auth
        # The registered instance's raw config (allow_plaintext,
        # tls_fingerprint, ...), consumed by guild_transport.py via _client()
        # below. VolundrHTTPAdapter itself satisfies GuildTransportTarget
        # (name + config), so it is passed as its own `instance` — no
        # separate fabricated object needed. Empty for a target that has none
        # (e.g. LocalVolundrAdapterFactory's same-process, always-loopback
        # target), which is fine: the loopback exemption in
        # niuu.domain.transport_security applies regardless of config.
        self._config = dict(config or {})

    @property
    def name(self) -> str:
        return self._name

    @property
    def config(self) -> dict[str, Any]:
        return self._config

    @property
    def target_id(self) -> str:
        return self._target_id

    @property
    def tags(self) -> list[str]:
        return self._tags

    @property
    def base_url(self) -> str:
        return self._base_url

    async def _client(
        self, *, timeout: float | None = None, no_read_timeout: bool = False
    ) -> httpx.AsyncClient:
        """Build the httpx client for one outbound call to this Volundr target.

        Routes through ``guild_transport.build_guild_httpx_client`` — the same
        choke point every other outbound Guild call (Niuu's own aggregate
        REST, health probe, WebSocket proxies, SSE stream) uses — so a
        registered instance's https-unless-allow_plaintext policy and
        optional TLS pin apply here too, instead of this adapter dialling
        whatever scheme/host the row has with a bare ``httpx.AsyncClient``. A
        policy or pin violation raises ``GuildTransportError`` (a
        ``GuildInsecureTransportError``/``GuildTLSPinMismatchError``/
        ``GuildTransportUnreachableError``); callers never catch it here to
        silently skip this target (see ``.claude/rules/no-fallbacks.md`` —
        the caller that dispatches to this target decides what to do with the
        raise, same as any other Volundr HTTP failure).

        *no_read_timeout* is for the one streaming call
        (``subscribe_activity``), which bounds idle reads itself via
        ``asyncio.wait_for``/``_SSE_READ_TIMEOUT`` and must not also be cut
        off by httpx's own read timeout.
        """
        client = await build_guild_httpx_client(
            self,
            dial_url=self._base_url,
            timeout_seconds=timeout if timeout is not None else self._timeout,
        )
        if no_read_timeout:
            client.timeout = httpx.Timeout(None, connect=client.timeout.connect)
        return client

    def _headers(
        self,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> dict[str, str]:
        headers: dict[str, str] = self._auth.headers() if self._auth else {}
        token = auth_token or self._api_key
        if token:
            headers = {
                key: value for key, value in headers.items() if key.lower() != "authorization"
            }
            headers["Authorization"] = f"Bearer {token}"
        if principal is not None:
            headers["x-auth-user-id"] = principal.user_id
            headers["x-auth-email"] = principal.email
            headers["x-auth-tenant"] = principal.tenant_id
            headers["x-auth-roles"] = ",".join(principal.roles)
        return headers

    async def _source_payload(
        self,
        repo: str,
        *,
        branch: str,
        base_branch: str,
        auth_token: str | None,
        principal: Principal | None,
    ) -> dict[str, str]:
        """The workspace source a new session gets: a local mount, or a git repo."""
        local_path = _local_mount_path(repo)
        # Resolve bare org/repo shorthands to full URLs so Volundr's
        # GitContributor can produce an authenticated clone URL.
        if local_path is None and repo and "://" not in repo and "@" not in repo:
            resolved = await self._resolve_repo_url(
                repo,
                auth_token=auth_token,
                principal=principal,
            )
            if resolved:
                logger.info("Resolved repo shorthand %s → %s", repo, resolved)
                repo = resolved
        if local_path is not None:
            return {"type": "local_mount", "local_path": local_path}
        return {"type": "git", "repo": repo, "branch": branch, "base_branch": base_branch}

    async def create_step_session(
        self,
        request: StepSessionRequest,
        *,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> VolundrSession:
        source_payload = await self._source_payload(
            request.repo,
            branch=request.branch,
            base_branch=request.base_branch,
            auth_token=auth_token,
            principal=principal,
        )
        client = await self._client(timeout=self._timeout)
        async with client:
            resp = await client.post(
                f"{self._base_url}{FORGE_SESSIONS_PATH}",
                headers=self._headers(auth_token, principal),
                json={
                    "name": request.name,
                    "model": request.model,
                    "source": source_payload,
                    "persona_definition": request.persona_definition,
                    "workflow_step_host": True,
                    "issue_id": request.tracker_issue_id,
                    "workflow_run_id": request.run_id,
                    "workflow_member": request.member,
                    "workflow_persona_alias": request.persona_alias,
                    "workflow_event_filters": dict(request.event_filters),
                    "workflow_topics": list(request.topics),
                    "workflow_orchestration": request.orchestration,
                    **({"hosted_by": request.hosted_by} if request.hosted_by else {}),
                    **({"system_prompt": request.system_prompt} if request.system_prompt else {}),
                    **({"mcp_servers": list(request.mcp_servers)} if request.mcp_servers else {}),
                    **(
                        {"workload_config": {"reasoningEffort": request.reasoning_effort}}
                        if request.reasoning_effort
                        else {}
                    ),
                    **({"definition": request.definition} if request.definition else {}),
                    **(
                        {"coordination": _coordination_payload(request.membership)}
                        if request.membership is not None
                        else {}
                    ),
                },
            )
            if resp.status_code >= 400:
                logger.error("create_step_session %d: %s", resp.status_code, resp.text[:500])
                raise httpx.HTTPStatusError(
                    f"Forge could not start the step session: {_error_detail(resp)}",
                    request=resp.request,
                    response=resp,
                )
            return self._session_from(resp.json())

    async def check_playability(
        self,
        members: Sequence[RunMember],
        *,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> list[MemberPlayability]:
        client = await self._client(timeout=self._timeout)
        async with client:
            resp = await client.post(
                f"{self._base_url}{FORGE_SESSIONS_PATH}/playability",
                headers=self._headers(auth_token, principal),
                json={
                    "members": [
                        {
                            "member": member.member,
                            "model": member.model,
                            "persona_definition": dict(member.persona_definition),
                        }
                        for member in members
                    ]
                },
            )
            if resp.status_code >= 400:
                raise httpx.HTTPStatusError(
                    f"Forge could not check the run's personas: {_error_detail(resp)}",
                    request=resp.request,
                    response=resp,
                )
            return [
                MemberPlayability(
                    member=str(item["member"]),
                    model=str(item["model"]),
                    transport=str(item.get("transport") or ""),
                    reasons=tuple(str(reason) for reason in item.get("reasons") or ()),
                )
                for item in resp.json()["members"]
            ]

    async def create_run_room(
        self,
        request: RunRoomRequest,
        *,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> VolundrSession:
        source_payload = await self._source_payload(
            request.repo,
            branch=request.branch,
            base_branch=request.base_branch,
            auth_token=auth_token,
            principal=principal,
        )
        client = await self._client(timeout=self._timeout)
        async with client:
            resp = await client.post(
                f"{self._base_url}{FORGE_SESSIONS_PATH}",
                headers=self._headers(auth_token, principal),
                json={
                    "name": request.name,
                    "model": request.model,
                    "source": source_payload,
                    "issue_id": request.tracker_issue_id,
                    "workflow_run_id": request.run_id,
                    "workflow_run_room": True,
                    "workflow_orchestration": request.orchestration,
                    **({"hosts_members": True} if request.hosts_members else {}),
                    **(
                        {"coordination": _coordination_payload(request.membership)}
                        if request.membership is not None
                        else {}
                    ),
                },
            )
            if resp.status_code >= 400:
                logger.error("create_run_room %d: %s", resp.status_code, resp.text[:500])
                raise httpx.HTTPStatusError(
                    f"Forge could not start the run's room: {_error_detail(resp)}",
                    request=resp.request,
                    response=resp,
                )
            return self._session_from(resp.json())

    async def submit_session_notification(
        self,
        session_id: str,
        draft: dict,
        *,
        idempotency_key: str,
    ) -> dict:
        client = await self._client(timeout=self._timeout)
        async with client:
            resp = await client.post(
                f"{self._base_url}{FORGE_SESSIONS_PATH}/{session_id}/notifications",
                headers=self._headers(),
                json={**draft, "idempotency_key": idempotency_key},
            )
            if resp.status_code >= 400:
                raise httpx.HTTPStatusError(
                    f"Forge did not record the notification for session {session_id}: "
                    f"{_error_detail(resp)}",
                    request=resp.request,
                    response=resp,
                )
            return resp.json()

    async def resolve_notification(self, notification_id: str, *, resolution: str) -> dict:
        client = await self._client(timeout=self._timeout)
        async with client:
            resp = await client.put(
                f"{self._base_url}{FORGE_API_PREFIX}/notifications/"
                f"{quote(notification_id, safe='')}/resolve",
                headers=self._headers(),
                json={"resolution": resolution},
            )
            if resp.status_code >= 400:
                raise httpx.HTTPStatusError(
                    f"Forge did not resolve notification {notification_id}: {_error_detail(resp)}",
                    request=resp.request,
                    response=resp,
                )
            return resp.json()

    def _session_from(self, data: dict[str, Any]) -> VolundrSession:
        source = data.get("source") or {}
        return VolundrSession(
            id=data["id"],
            name=data["name"],
            status=data["status"],
            tracker_issue_id=data.get("tracker_issue_id"),
            chat_endpoint=_public_chat_endpoint(data.get("chat_endpoint"), self._base_url),
            cluster_name=self._name,
            repo=source.get("repo") or source.get("local_path", ""),
            branch=source.get("branch", ""),
            base_branch=source.get("base_branch", ""),
            workload_type=data.get("workload_type", "default"),
            activity_state=data.get("activity_state"),
            activity_metadata=data.get("activity_metadata") or {},
            error=str(data.get("error") or ""),
            **_coordination_fields(data),
        )

    async def spawn_session(
        self,
        request: SpawnRequest,
        *,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> VolundrSession:
        source_payload = await self._source_payload(
            request.repo,
            branch=request.branch,
            base_branch=request.base_branch,
            auth_token=auth_token,
            principal=principal,
        )

        client = await self._client(timeout=self._timeout)
        async with client:
            resp = await client.post(
                f"{self._base_url}{FORGE_SESSIONS_PATH}",
                headers=self._headers(auth_token, principal),
                json={
                    "name": request.name,
                    "model": request.model,
                    "source": source_payload,
                    "system_prompt": request.system_prompt,
                    "initial_prompt": request.initial_prompt,
                    "issue_id": request.tracker_issue_id,
                    "issue_url": request.tracker_issue_url,
                    "definition": request.definition,
                    "workload_type": request.workload_type,
                    "workload_config": request.workload_config,
                    **({"persona_name": request.persona} if request.persona else {}),
                    "integration_ids": request.integration_ids,
                    "credential_names": request.credential_names,
                    **(
                        {"coordination": _coordination_payload(request.membership)}
                        if request.membership is not None
                        else {}
                    ),
                },
            )
            if resp.status_code >= 400:
                logger.error("spawn_session %d: %s", resp.status_code, resp.text[:500])
                raise httpx.HTTPStatusError(
                    f"Forge could not start the session: {_error_detail(resp)}",
                    request=resp.request,
                    response=resp,
                )
            data = resp.json()
            source = data.get("source") or {}
            return VolundrSession(
                id=data["id"],
                name=data["name"],
                status=data["status"],
                tracker_issue_id=data.get("tracker_issue_id"),
                chat_endpoint=_public_chat_endpoint(data.get("chat_endpoint"), self._base_url),
                cluster_name=self._name,
                repo=source.get("repo") or source.get("local_path", ""),
                branch=source.get("branch", ""),
                base_branch=source.get("base_branch", ""),
                workload_type=data.get("workload_type", "default"),
                activity_state=data.get("activity_state"),
                activity_metadata=data.get("activity_metadata") or {},
            )

    async def resolve_delivery_ref(
        self,
        repository: str,
        ref: str,
        *,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ):
        from niuu.domain.delivery import ResolvedRef  # noqa: PLC0415

        client = await self._client(timeout=self._timeout)
        async with client:
            response = await client.post(
                f"{self._base_url}/api/v1/forge/delivery/refs/resolve",
                headers=self._headers(auth_token, principal),
                json={"repository": repository, "ref": ref},
            )
        response.raise_for_status()
        return ResolvedRef.model_validate(response.json())

    async def validate_delivery_evidence(
        self,
        evidence: CandidateEvidence,
        *,
        policy_id: str,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> EvidenceValidationReport:
        client = await self._client(timeout=self._timeout)
        async with client:
            response = await client.post(
                f"{self._base_url}/api/v1/forge/delivery/evidence/validate",
                headers=self._headers(auth_token, principal),
                json={"evidence": evidence.model_dump(mode="json"), "policy_id": policy_id},
            )
        response.raise_for_status()
        return EvidenceValidationReport.model_validate(response.json())

    async def reconcile_delivery_merge(
        self,
        request: MergeRequest,
        *,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> MergeReceipt:
        client = await self._client(timeout=self._timeout)
        async with client:
            response = await client.post(
                f"{self._base_url}/api/v1/forge/delivery/forge/reconcile",
                headers=self._headers(auth_token, principal),
                json=request.model_dump(mode="json"),
            )
        response.raise_for_status()
        return MergeReceipt.model_validate(response.json())

    async def describe_delivery_policy(
        self,
        *,
        campaign_id: str,
        repository: str,
        policy_id: str,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> AcceptancePolicy:
        client = await self._client(timeout=self._timeout)
        async with client:
            response = await client.post(
                f"{self._base_url}/api/v1/forge/delivery/evidence/policy",
                headers=self._headers(auth_token, principal),
                json={
                    "campaign_id": campaign_id,
                    "repository": repository,
                    "policy_id": policy_id,
                },
            )
        response.raise_for_status()
        return AcceptancePolicy.model_validate(response.json())

    async def inspect_delivery_candidate(
        self,
        repository: str,
        review_number: int,
        *,
        campaign_id: str,
        policy_id: str,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> tuple[ReviewCandidate, CheckReceipt]:
        client = await self._client(timeout=self._timeout)
        async with client:
            response = await client.post(
                f"{self._base_url}/api/v1/forge/delivery/forge/inspect",
                headers=self._headers(auth_token, principal),
                json={
                    "campaign_id": campaign_id,
                    "repository": repository,
                    "review_number": review_number,
                    "policy_id": policy_id,
                },
            )
        response.raise_for_status()
        payload = response.json()
        return (
            ReviewCandidate.model_validate(payload["candidate"]),
            CheckReceipt.model_validate(payload["checks"]),
        )

    async def inspect_delivery_integration(
        self,
        allocation: WorkspaceAllocation,
        receipt: IntegrationReceipt,
        *,
        policy_id: str,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> IntegrationCandidateInspection:
        client = await self._client(timeout=self._timeout)
        async with client:
            response = await client.post(
                f"{self._base_url}/api/v1/forge/delivery/workspaces/integration/inspect",
                headers=self._headers(auth_token, principal),
                json={
                    "allocation": allocation.model_dump(mode="json"),
                    "integration_receipt": receipt.model_dump(mode="json"),
                    "policy_id": policy_id,
                },
            )
        response.raise_for_status()
        return IntegrationCandidateInspection.model_validate(response.json())

    async def inspect_delivery_integration_chain(
        self,
        allocation: WorkspaceAllocation,
        receipts: tuple[IntegrationReceipt, ...],
        *,
        policy_id: str,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> IntegrationCandidateInspection:
        client = await self._client(timeout=self._timeout)
        async with client:
            response = await client.post(
                f"{self._base_url}/api/v1/forge/delivery/workspaces/integration/inspect-chain",
                headers=self._headers(auth_token, principal),
                json={
                    "allocation": allocation.model_dump(mode="json"),
                    "integration_receipts": [
                        receipt.model_dump(mode="json") for receipt in receipts
                    ],
                    "policy_id": policy_id,
                },
            )
        response.raise_for_status()
        return IntegrationCandidateInspection.model_validate(response.json())

    async def get_current_portable_persona(
        self,
        persona_id: str,
        *,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> PortablePersonaDefinition | None:
        encoded_id = quote(persona_id, safe="")
        client = await self._client(timeout=self._timeout)
        async with client:
            response = await client.get(
                f"{self._base_url}/api/v1/personas/{encoded_id}/portable",
                headers=self._headers(auth_token, principal),
            )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return parse_portable_persona(response.json())

    async def get_session(
        self,
        session_id: str,
        *,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> VolundrSession | None:
        client = await self._client(timeout=self._timeout)
        async with client:
            resp = await client.get(
                f"{self._base_url}{FORGE_SESSIONS_PATH}/{session_id}",
                headers=self._headers(auth_token, principal),
            )
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            data = resp.json()
            source = data.get("source") or {}
            return VolundrSession(
                id=data["id"],
                name=data["name"],
                status=data["status"],
                tracker_issue_id=data.get("tracker_issue_id"),
                chat_endpoint=_public_chat_endpoint(data.get("chat_endpoint"), self._base_url),
                cluster_name=self._name,
                repo=source.get("repo") or source.get("local_path", ""),
                branch=source.get("branch", ""),
                base_branch=source.get("base_branch", ""),
                workload_type=data.get("workload_type", "default"),
                activity_state=data.get("activity_state"),
                activity_metadata=data.get("activity_metadata") or {},
                last_active=_parse_timestamp(data.get("last_active")),
                activity_state_since=_parse_timestamp(data.get("activity_state_since")),
                updated_at=_parse_timestamp(data.get("updated_at")),
                error=str(data.get("error") or ""),
                **_coordination_fields(data),
            )

    async def list_sessions(
        self,
        *,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> list[VolundrSession]:
        client = await self._client(timeout=self._timeout)
        async with client:
            resp = await client.get(
                f"{self._base_url}{FORGE_SESSIONS_PATH}",
                headers=self._headers(auth_token, principal),
            )
            resp.raise_for_status()
            if not resp.content:
                raise ValueError(
                    f"Volundr returned empty response (status={resp.status_code}, url={resp.url})"
                )
            return [
                VolundrSession(
                    id=s["id"],
                    name=s["name"],
                    status=s["status"],
                    tracker_issue_id=s.get("tracker_issue_id"),
                    chat_endpoint=_public_chat_endpoint(s.get("chat_endpoint"), self._base_url),
                    cluster_name=self._name,
                    workload_type=s.get("workload_type", "default"),
                    activity_state=s.get("activity_state"),
                    activity_metadata=s.get("activity_metadata") or {},
                    error=str(s.get("error") or ""),
                    **_coordination_fields(s),
                )
                for s in resp.json()
            ]

    async def get_pr_status(self, session_id: str) -> PRStatus | None:
        """Ask the git provider for the newest pull request from a session's branch.

        This reads the provider, not the session's workspace, so it answers for a
        stopped session and on every deployment. ``None`` means no pull request.
        """
        session = await self.get_session(session_id)
        if session is None or not session.repo or not session.branch:
            return None
        client = await self._client(timeout=self._timeout)
        async with client:
            resp = await client.get(
                f"{self._base_url}{REPO_PULL_REQUESTS_PATH}",
                headers=self._headers(),
                params={"repo_url": session.repo, "status": "all"},
            )
            resp.raise_for_status()
            pull_requests = resp.json()
        matching = [item for item in pull_requests if item["source_branch"] == session.branch]
        if not matching:
            return None
        newest = max(matching, key=lambda item: item["number"])
        return PRStatus(
            pr_id=str(newest["number"]),
            url=newest["url"],
            state=newest["status"],
            mergeable=False,
            ci_passed=_CI_PASSED.get(newest.get("ci_status")),
        )

    async def get_chronicle_summary(self, session_id: str) -> str:
        client = await self._client(timeout=self._timeout)
        async with client:
            resp = await client.get(
                f"{self._base_url}{FORGE_SESSIONS_PATH}/{session_id}/chronicle",
                headers=self._headers(),
            )
            resp.raise_for_status()
            return resp.json().get("summary", "")

    async def send_message(
        self,
        session_id: str,
        message: str,
        *,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> None:
        client = await self._client(timeout=self._timeout)
        async with client:
            resp = await client.post(
                f"{self._base_url}{FORGE_SESSIONS_PATH}/{session_id}/messages",
                headers=self._headers(auth_token, principal),
                # Ting is automation, never the owner typing (LEX-1910).
                json={"content": message, "sender": TING_SENDER},
            )
            resp.raise_for_status()

    async def post_room_notice(
        self,
        session_id: str,
        content: str,
        *,
        notice_id: str,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> None:
        client = await self._client(timeout=self._timeout)
        async with client:
            resp = await client.post(
                self._room_url(session_id, "notice"),
                headers=self._headers(auth_token, principal),
                json={"content": content, "notice_id": notice_id},
            )
            if resp.status_code >= 400:
                raise httpx.HTTPStatusError(
                    f"Forge could not post the notice in session {session_id}'s room: "
                    f"{_error_detail(resp)}",
                    request=resp.request,
                    response=resp,
                )

    async def post_room_offer(
        self,
        session_id: str,
        offer: dict,
        *,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> None:
        client = await self._client(timeout=self._timeout)
        async with client:
            resp = await client.post(
                self._room_url(session_id, "offer"),
                headers=self._headers(auth_token, principal),
                json=offer,
            )
            if resp.status_code >= 400:
                raise httpx.HTTPStatusError(
                    f"Forge could not hand the offer to session {session_id}'s room: "
                    f"{_error_detail(resp)}",
                    request=resp.request,
                    response=resp,
                )

    def _room_url(self, session_id: str, operation: str) -> str:
        """A room operation, through Forge: a session's own origin may be browser-only."""
        return f"{self._base_url}{FORGE_SESSIONS_PATH}/{session_id}/room/{operation}"

    async def send_directed_room_message(
        self,
        session_id: str,
        target_peer_id: str,
        message: str,
        *,
        metadata: dict[str, object] | None = None,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> None:
        client = await self._client(timeout=self._timeout)
        async with client:
            resp = await client.post(
                self._room_url(session_id, "direct"),
                headers=self._headers(auth_token, principal),
                json={
                    "target_peer_id": target_peer_id,
                    "content": message,
                    "source": "ting",
                    "metadata": metadata or {},
                },
            )
            resp.raise_for_status()

    @property
    def api_base_url(self) -> str:
        return self._base_url

    async def _project_host_id(self, client: httpx.AsyncClient, headers: dict[str, str]) -> str:
        resp = await client.get(f"{self._base_url}{FORGE_FEATURE_FLAGS_PATH}", headers=headers)
        resp.raise_for_status()
        instance_id = resp.json().get("project_instance_id")
        if not instance_id:
            raise httpx.HTTPError(
                f"Forge {self._name} serves no projects, so it cannot hold this project's "
                "sessions; give it a database, or run this project on another Forge"
            )
        return str(instance_id)

    async def registered_instance_id(self, slug: str) -> str:
        """The Guild instance id under which this Forge is registered as ``slug``.

        The id is what a Forge's sessions and their files are addressed by through the root
        facade (``instance_id``), so a connection that knows only its slug learns it here.
        Raises :class:`LookupError` when no Forge instance has that slug.
        """
        client = await self._client(timeout=self._timeout)
        async with client:
            resp = await client.get(
                f"{self._base_url}/api/v1/niuu/instances", headers=self._headers()
            )
            resp.raise_for_status()
            items = resp.json()
        rows = items.get("items", items) if isinstance(items, dict) else items
        for row in rows if isinstance(rows, list) else []:
            if (
                isinstance(row, dict)
                and row.get("slug") == slug
                and str(row.get("kind") or "volundr") == "volundr"
            ):
                return str(row["id"])
        raise LookupError(
            f"no Forge instance is registered in Guild as {slug!r} at {self._base_url}; the "
            "embedded Forge of mini mode registers itself as 'local'"
        )

    async def get_project(
        self,
        project_id: str,
        *,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> ForgeProjectRef | None:
        headers = self._headers(auth_token, principal)
        client = await self._client(timeout=self._timeout)
        async with client:
            resp = await client.get(
                f"{self._base_url}{FORGE_PROJECTS_PATH}/{project_id}", headers=headers
            )
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            data = resp.json()
            return ForgeProjectRef(
                id=str(data["id"]),
                name=str(data["name"]),
                instance_id=await self._project_host_id(client, headers),
                tenant_id=str(data.get("tenant_id") or ""),
            )

    async def list_member_project_ids(
        self,
        *,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> list[str]:
        headers = self._headers(auth_token, principal)
        client = await self._client(timeout=self._timeout)
        async with client:
            resp = await client.get(f"{self._base_url}{FORGE_PROJECTS_PATH}", headers=headers)
            resp.raise_for_status()
            return [str(project["id"]) for project in resp.json()]

    async def get_project_role(
        self,
        project_id: str,
        *,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> str | None:
        headers = self._headers(auth_token, principal)
        client = await self._client(timeout=self._timeout)
        async with client:
            resp = await client.get(
                f"{self._base_url}{FORGE_PROJECTS_PATH}/{project_id}/role", headers=headers
            )
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return str(resp.json()["role"])

    async def ensure_project(
        self,
        project_id: str,
        name: str,
        *,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> ForgeProjectRef:
        known = await self.get_project(project_id, auth_token=auth_token, principal=principal)
        if known is not None:
            return known
        headers = self._headers(auth_token, principal)
        client = await self._client(timeout=self._timeout)
        async with client:
            # The id comes from Work, so a retry finds this same project.
            resp = await client.post(
                f"{self._base_url}{FORGE_PROJECTS_PATH}",
                headers=headers,
                json={"id": project_id, "name": name},
            )
            if resp.status_code >= 400:
                logger.error("ensure_project %d: %s", resp.status_code, resp.text[:500])
                raise httpx.HTTPStatusError(
                    f"Forge could not create the project: {_error_detail(resp)}",
                    request=resp.request,
                    response=resp,
                )
            data = resp.json()
            return ForgeProjectRef(
                id=str(data["id"]),
                name=str(data["name"]),
                instance_id=await self._project_host_id(client, headers),
                tenant_id=str(data.get("tenant_id") or ""),
            )

    async def session_project(
        self,
        session_id: str,
        *,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> str | None:
        client = await self._client(timeout=self._timeout)
        async with client:
            resp = await client.get(
                f"{self._base_url}{FORGE_SESSIONS_PATH}/{session_id}/project",
                headers=self._headers(auth_token, principal),
            )
            resp.raise_for_status()
            coordination = resp.json().get("coordination")
            return str(coordination["project_id"]) if coordination else None

    async def join_project(
        self,
        session_id: str,
        project_id: str,
        *,
        role: str,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> None:
        headers = self._headers(auth_token, principal)
        url = f"{self._base_url}{FORGE_SESSIONS_PATH}/{session_id}/project"
        client = await self._client(timeout=self._timeout)
        async with client:
            current = await client.get(url, headers=headers)
            current.raise_for_status()
            membership = current.json()
            coordination = membership.get("coordination")
            if coordination and str(coordination["project_id"]) == project_id:
                return
            resp = await client.put(
                url,
                headers=headers,
                json={
                    "project_id": project_id,
                    "expected_revision": membership["revision"],
                    "role": role,
                },
            )
            resp.raise_for_status()

    async def start_session(
        self,
        session_id: str,
        *,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> None:
        client = await self._client(timeout=self._timeout)
        async with client:
            resp = await client.post(
                f"{self._base_url}{FORGE_SESSIONS_PATH}/{session_id}/start",
                headers=self._headers(auth_token, principal),
                json={},
            )
            resp.raise_for_status()

    async def stop_session(
        self,
        session_id: str,
        *,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> None:
        headers = self._headers(auth_token, principal)
        url = f"{self._base_url}{FORGE_SESSIONS_PATH}/{session_id}"
        client = await self._client(timeout=self._timeout)
        async with client:
            resp = await client.post(
                f"{url}/stop",
                headers=headers,
            )
            if resp.status_code == 404:
                return
            if resp.status_code == 409:
                current = await client.get(url, headers=headers)
                current.raise_for_status()
                status = str(current.json().get("status") or "").strip().lower()
                if status == "stopped":
                    return
            resp.raise_for_status()

    async def host_tag_sets(
        self,
        *,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> list[list[str]]:
        """The distinct tag sets of this Forge's placeable hosts; ``[]`` when it has none.

        A 404 is the Forge's answer that it has no ``compute.hosts``. Any other failure,
        or an answer that is not ``{"tag_sets": [[str, ...], ...]}``, raises
        ``HostTagSetsUnreadableError`` naming this target.
        """
        target = self._name or self._base_url
        try:
            client = await self._client(timeout=self._timeout)
            async with client:
                response = await client.get(
                    f"{self._base_url}{FORGE_HOST_TAG_SETS_PATH}",
                    headers=self._headers(auth_token, principal),
                )
        except (httpx.HTTPError, GuildTransportError) as exc:
            raise HostTagSetsUnreadableError(f"{target}: {type(exc).__name__}: {exc}") from exc
        if response.status_code == httpx.codes.NOT_FOUND:
            return []
        if response.status_code != httpx.codes.OK:
            raise HostTagSetsUnreadableError(
                f"{target}: HTTP {response.status_code}: {_error_detail(response)}"
            )
        try:
            tag_sets = response.json().get("tag_sets")
        except (ValueError, AttributeError):
            tag_sets = None
        if not isinstance(tag_sets, list) or not all(
            isinstance(tag_set, list) and all(isinstance(tag, str) for tag in tag_set)
            for tag_set in tag_sets
        ):
            raise HostTagSetsUnreadableError(
                f'{target}: the answer is not {{"tag_sets": [[str, ...], ...]}}'
            )
        return tag_sets

    async def list_integration_ids(
        self,
        *,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> list[str]:
        """Fetch the user's enabled integration IDs from this Volundr instance."""
        client = await self._client(timeout=15.0)
        async with client:
            resp = await client.get(
                f"{self._base_url}{INTEGRATIONS_PATH}",
                headers=self._headers(auth_token, principal),
            )
            resp.raise_for_status()
            return [c["id"] for c in resp.json() if c.get("enabled", True)]

    async def _resolve_repo_url(
        self,
        shorthand: str,
        *,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> str | None:
        """Resolve a bare org/repo shorthand to a full URL via the repos listing."""
        try:
            repos = await self.list_repos(auth_token=auth_token, principal=principal)
            parts = shorthand.strip("/").split("/")
            if len(parts) != 2:
                return None
            org, name = parts
            for repo in repos:
                if repo.get("org") == org and repo.get("name") == name:
                    return repo.get("url")
        except Exception:
            logger.warning("Failed to resolve repo shorthand %s", shorthand, exc_info=True)
        return None

    async def list_repos(
        self,
        *,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> list[dict]:
        """Fetch configured repos from Volundr's shared niuu endpoint."""
        client = await self._client(timeout=15.0)
        async with client:
            resp = await client.get(
                f"{self._base_url}/api/v1/niuu/repos",
                headers=self._headers(auth_token, principal),
            )
            resp.raise_for_status()
            repos = []
            for provider_repos in resp.json().values():
                repos.extend(provider_repos)
            return repos

    async def get_conversation(
        self,
        session_id: str,
        *,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> dict:
        """Fetch the full conversation history for a session."""
        client = await self._client(timeout=15.0)
        async with client:
            resp = await client.get(
                f"{self._base_url}{FORGE_SESSIONS_PATH}/{session_id}/conversation",
                headers=self._headers(auth_token, principal),
            )
            resp.raise_for_status()
            return resp.json()

    async def get_public_session_log_page(
        self,
        session_id: str,
        *,
        after: int,
        limit: int,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> PublicSessionLogPage:
        """Fetch the default, internal-content-hidden Forge event-log view."""
        client = await self._client(timeout=self._timeout)
        async with client:
            response = await client.get(
                f"{self._base_url}{FORGE_SESSIONS_PATH}/{session_id}/log/page",
                headers=self._headers(auth_token, principal),
                params={"after": after, "limit": limit, "show_internal": False},
            )
        response.raise_for_status()
        payload = response.json()
        raw_entries = payload.get("entries") if isinstance(payload, dict) else None
        if not isinstance(raw_entries, list):
            raise ValueError("Volundr session log page response must contain entries")
        entries = tuple(
            PublicSessionLogEntry(
                session_id=str(item["session_id"]),
                seq=int(item["seq"]),
                kind=str(item["kind"]),
                role=str(item["role"]) if item.get("role") is not None else None,
                request_id=(
                    str(item["request_id"]) if item.get("request_id") is not None else None
                ),
                payload=dict(item.get("payload") or {}),
                ts=datetime.fromisoformat(str(item["ts"])),
            )
            for item in raw_entries
        )
        return PublicSessionLogPage(
            entries=entries,
            scanned_through=int(payload["scannedThrough"]),
            has_more=bool(payload["hasMore"]),
        )

    async def get_last_assistant_message(
        self,
        session_id: str,
        *,
        auth_token: str | None = None,
        principal: Principal | None = None,
    ) -> str:
        """Fetch the most recent assistant message containing a JSON assessment.

        Scans the last 3 assistant messages for a JSON block with a
        ``confidence`` key (the reviewer's final output).  Falls back to
        the very last assistant message if no JSON assessment is found.
        """
        data = await self.get_conversation(
            session_id,
            auth_token=auth_token,
            principal=principal,
        )
        turns = data.get("turns", [])
        assistant_turns = [t for t in turns if t.get("role") == "assistant"]
        if not assistant_turns:
            raise ValueError(f"No assistant message found in conversation for session {session_id}")

        # Scan last 3 assistant messages for the JSON assessment
        for turn in reversed(assistant_turns[-3:]):
            content = turn.get("content", "")
            if '"confidence"' in content:
                return content

        # Fall back to the very last assistant message
        return assistant_turns[-1].get("content", "")

    # Volundr sends heartbeats every 30s; if we receive nothing for 90s the
    # connection is dead and we should break so the caller can reconnect.
    _SSE_READ_TIMEOUT: float = 90.0

    async def subscribe_activity(
        self,
    ) -> AsyncGenerator[ActivityEvent | ActivityStreamConnected, None]:
        """Subscribe to the Volundr SSE stream and yield activity + session lifecycle events."""
        url = f"{self._base_url}{FORGE_SESSIONS_PATH}/stream"
        client = await self._client(no_read_timeout=True)
        async with client:
            async with client.stream("GET", url, headers=self._headers()) as resp:
                resp.raise_for_status()
                # The request succeeded and the server accepted the stream —
                # the connection is genuinely open now, not just "we started
                # trying to connect". Yield this before anything else so a
                # caller can start its own "how long has this really been
                # connected" clock at the right moment; a connect that hangs
                # to timeout or is refused raises above and never reaches here.
                yield ActivityStreamConnected()
                event_type = ""
                line_iter = resp.aiter_lines().__aiter__()
                while True:
                    try:
                        line = await asyncio.wait_for(
                            line_iter.__anext__(), timeout=self._SSE_READ_TIMEOUT
                        )
                    except StopAsyncIteration:
                        return
                    except TimeoutError:
                        logger.warning(
                            "SSE read timeout (%.0fs with no data) — "
                            "connection to %s presumed dead, reconnecting",
                            self._SSE_READ_TIMEOUT,
                            self._base_url,
                        )
                        return

                    if line.startswith("event:"):
                        event_type = line[len("event:") :].strip()
                    elif line.startswith("data:"):
                        raw = line[len("data:") :].strip()
                        if event_type == "session_activity":
                            try:
                                data = json.loads(raw)
                            except json.JSONDecodeError:
                                continue
                            yield ActivityEvent(
                                session_id=data.get("session_id", ""),
                                state=data.get("state", ""),
                                metadata=data.get("metadata", {}),
                                owner_id=data.get("owner_id", ""),
                            )
                        elif event_type == "session_updated":
                            try:
                                data = json.loads(raw)
                            except json.JSONDecodeError:
                                continue
                            status = data.get("status", "")
                            if status in ("stopped", "failed"):
                                # Carry Völundr's reason: without it a session
                                # that could not even be scheduled failed its
                                # A2A task as a bare "Session failed".
                                error = str(data.get("error") or "").strip()
                                yield ActivityEvent(
                                    session_id=data.get("id", ""),
                                    state="",
                                    metadata={"error": error} if error else {},
                                    owner_id=data.get("owner_id", ""),
                                    session_status=status,
                                )
                        event_type = ""
                    elif line == "":
                        event_type = ""


def _error_detail(response: httpx.Response) -> str:
    """The reason Forge gave for refusing a request."""
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    return str(detail or response.text or f"HTTP {response.status_code}")


def _parse_timestamp(value: object) -> datetime | None:
    """Parse an ISO-8601 timestamp from Völundr; absent means not reported."""
    if not value:
        return None
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
