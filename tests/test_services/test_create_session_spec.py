"""A ``create_session`` spec from the Forge MCP is a ``POST /sessions`` body.

The MCP tool forwards ``spec`` to the REST route, so Forge's own model validates it and its
own service applies the rules. These tests send the bodies the tool builds through that model
and ``ForgeService.create_and_start_session``: the shapes agents use (mcp_servers,
workload_config, resource_config, source, forge_mcp grants), the grant cap for a session
credential, and who owns the new session.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pydantic
import pytest

from niuu.domain.services.token_scope import (
    FORGE_NOTIFY_SCOPE,
    FORGE_SESSION_LIFECYCLE_SCOPE,
    FORGE_SESSION_READ_SCOPE,
)
from tests.conftest import make_session_participant_service
from tests.support.forge_session import OWNER, TENANT, build_forge_app
from volundr.adapters.inbound.rest import SessionCreate
from volundr.domain.models import Principal, SessionStatus
from volundr.domain.services.forge import ForgeService
from volundr.domain.services.forge_session_launch import ForgeMcpGrantEscalationError

SOURCE = {"type": "git", "repo": "github.com/acme/app", "branch": "main"}


def _caller(*scopes: str) -> Principal:
    """A running session's own credential, holding ``scopes``."""
    return Principal(
        user_id=OWNER,
        email="",
        tenant_id=TENANT,
        roles=["volundr:developer"],
        token_use="forge_session",
        scopes=(FORGE_NOTIFY_SCOPE, FORGE_SESSION_READ_SCOPE, *scopes),
        bound_session_id="caller",
    )


def _world() -> tuple[Any, ForgeService]:
    forge = build_forge_app()
    service = ForgeService(
        forge.session_service,
        session_participant_service=make_session_participant_service(forge.sessions),
    )
    return forge, service


def _body(**fields: Any) -> SessionCreate:
    """What the MCP tool sends: ``name`` plus the spec's fields."""
    return SessionCreate.model_validate({"name": "worker", "model": "test", **fields})


async def _launch(forge: Any, service: ForgeService, data: SessionCreate, principal: Principal):
    started = await service.create_and_start_session(data, principal=principal)
    await asyncio.gather(*forge.session_service._provisioning_tasks.values())
    return started


async def test_spec_fields_are_kept_by_the_rest_model() -> None:
    data = _body(
        workload_config={"reasoningEffort": "high", "host_selector": {"tags": ["gpu"]}},
        resource_config={"cpu": "2"},
        source=SOURCE,
        mcp_servers=["solidcraft"],
        forge_mcp={"grants": ["lifecycle"]},
    )
    assert data.workload_config == {"reasoningEffort": "high", "host_selector": {"tags": ["gpu"]}}
    assert data.resource_config == {"cpu": "2"}
    assert data.source.repo == "github.com/acme/app" and data.source.branch == "main"
    assert data.mcp_servers == ["solidcraft"]
    assert [grant.value for grant in data.forge_mcp.grants] == ["lifecycle"]


def test_the_rest_model_refuses_what_it_refuses_for_rest() -> None:
    # The same validators as POST /sessions: forge_mcp and mcp_servers have their own fields.
    with pytest.raises(pydantic.ValidationError, match="top-level forge_mcp"):
        _body(workload_config={"forge_mcp": {"grants": ["message"]}})
    with pytest.raises(pydantic.ValidationError, match="top-level mcp_servers"):
        _body(workload_config={"mcp_servers": ["x"]})
    with pytest.raises(pydantic.ValidationError):
        _body(forge_mcp={"grants": ["root"]})
    with pytest.raises(pydantic.ValidationError, match="RFC 1123|lowercase"):
        SessionCreate.model_validate({"name": "Not Valid"})


async def test_a_session_may_pass_on_grants_it_holds() -> None:
    forge, service = _world()
    caller = _caller(FORGE_SESSION_LIFECYCLE_SCOPE)
    started = await _launch(
        forge,
        service,
        _body(forge_mcp={"grants": ["lifecycle"]}, workload_config={"reasoningEffort": "high"}),
        caller,
    )
    assert forge.pod_manager.start_calls[-1][1].forge_session.grants
    assert started.workload_config["reasoningEffort"] == "high"


async def test_a_session_cannot_grant_more_than_it_holds() -> None:
    forge, service = _world()
    caller = _caller(FORGE_SESSION_LIFECYCLE_SCOPE)  # lifecycle, but not message
    with pytest.raises(ForgeMcpGrantEscalationError, match="message"):
        await service.create_and_start_session(
            _body(forge_mcp={"grants": ["lifecycle", "message"]}), principal=caller
        )
    # Refused before any session row exists.
    assert await forge.sessions.list() == []


async def test_a_person_may_grant_anything() -> None:
    forge, service = _world()
    person = Principal(user_id=OWNER, email="", tenant_id=TENANT, roles=["volundr:developer"])
    await _launch(forge, service, _body(forge_mcp={"grants": ["message", "lifecycle"]}), person)


async def test_the_new_session_belongs_to_the_callers_owner_whatever_the_spec_says() -> None:
    forge, service = _world()
    caller = _caller(FORGE_SESSION_LIFECYCLE_SCOPE)
    started = await _launch(
        forge,
        service,
        _body(
            owner_id="someone-else",
            user_id="someone-else",
            tenant_id="other-tenant",
            source=SOURCE,
        ),
        caller,
    )
    stored = await forge.sessions.get(started.id)
    assert stored.owner_id == OWNER
    assert stored.tenant_id == TENANT
    assert stored.status is not SessionStatus.FAILED
    assert stored.source.repo == "github.com/acme/app"


async def test_an_unknown_mcp_server_is_refused_as_rest_refuses_it() -> None:
    forge, service = _world()
    with pytest.raises(Exception, match="nope"):
        await service.create_and_start_session(
            _body(mcp_servers=["nope"]), principal=_caller(FORGE_SESSION_LIFECYCLE_SCOPE)
        )
    assert await forge.sessions.list() == []
