"""Tests for user-scoped interactive credential enrollment."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from niuu.adapters.memory_credential_store import MemoryCredentialStore
from volundr.adapters.outbound.memory_integrations import InMemoryIntegrationRepository
from volundr.adapters.outbound.oauth_device_runner import OAuthDeviceFlowRunner
from volundr.config import _default_integration_definitions
from volundr.domain.models import (
    CredentialEnrollmentPoll,
    CredentialEnrollmentState,
    Principal,
    SecretType,
)
from volundr.domain.services.credential_enrollment import (
    CredentialEnrollmentError,
    CredentialEnrollmentService,
    reconcile_credential_enrollments_loop,
)
from volundr.domain.services.integration_registry import (
    IntegrationRegistry,
    definitions_from_config,
)
from volundr.domain.services.oauth_clients import OAuthClientRegistry


@respx.mock
async def test_oauth_enrollment_saves_the_self_hosted_repository_api_url():
    registry = IntegrationRegistry(
        definitions_from_config([d.model_dump() for d in _default_integration_definitions()])
    )
    store = MemoryCredentialStore()
    clients = OAuthClientRegistry(credential_store=store, integration_registry=registry)
    await clients.register("github", "own-client", base_url="https://git.example.com")
    repo = InMemoryIntegrationRepository()
    service = CredentialEnrollmentService(
        repository=_EnrollmentRepository(),
        runner=OAuthDeviceFlowRunner(registry=registry, clients=clients),
        integration_repository=repo,
        integration_registry=registry,
        credential_store=store,
    )
    respx.post("https://git.example.com/login/device/code").mock(
        return_value=httpx.Response(
            200, json={"device_code": "d", "user_code": "U", "verification_uri": "v"}
        )
    )
    started = await service.start(principal=_principal("user"), slug="github")
    connection = await repo.get_connection(started.connection_id)
    assert connection.config["base_url"] == "https://git.example.com/api/v3"


class _EnrollmentRepository:
    def __init__(self) -> None:
        self.items = {}

    async def save(self, enrollment):
        self.items[enrollment.id] = enrollment
        return enrollment

    async def get(self, enrollment_id):
        return self.items.get(enrollment_id)

    async def find_active(self, connection_id):
        return next(
            (
                item
                for item in self.items.values()
                if item.connection_id == connection_id
                and item.state
                in {CredentialEnrollmentState.PENDING, CredentialEnrollmentState.AWAITING_USER}
            ),
            None,
        )

    async def list_expired_active(self, now):
        return [
            item
            for item in self.items.values()
            if item.state
            in {CredentialEnrollmentState.PENDING, CredentialEnrollmentState.AWAITING_USER}
            and item.expires_at <= now
        ]


class _CredentialStore:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str, str], dict] = {}

    async def get(self, owner_type, owner_id, name):
        item = self.items.get((owner_type, owner_id, name))
        if item is None:
            return None
        return SimpleNamespace(secret_type=item["secret_type"], metadata=item["metadata"])

    async def get_value(self, owner_type, owner_id, name):
        item = self.items.get((owner_type, owner_id, name))
        return dict(item["data"]) if item is not None else None

    async def store(self, owner_type, owner_id, name, secret_type, data, metadata=None):
        self.items[(owner_type, owner_id, name)] = {
            "secret_type": secret_type,
            "data": dict(data),
            "metadata": dict(metadata or {}),
        }
        return await self.get(owner_type, owner_id, name)


class _Runner:
    def __init__(self) -> None:
        self.poll_result = CredentialEnrollmentPoll(state=CredentialEnrollmentState.AWAITING_USER)
        self.cancelled = []

    def supports_enrollment(self, method: str) -> bool:
        return method == "codex_device"

    def available_for(self, slug: str, method: str) -> bool:
        return self.supports_enrollment(method)

    async def start_enrollment(self, enrollment):
        return replace(
            enrollment,
            state=CredentialEnrollmentState.AWAITING_USER,
            runner_ref={"sandbox_name": f"enroll-{enrollment.id}"},
            verification_uri="https://auth.openai.com/codex/device",
            user_code="ABCD-EFGH",
        )

    async def poll_enrollment(self, _enrollment):
        return self.poll_result

    async def cancel_enrollment(self, enrollment):
        self.cancelled.append(enrollment.id)


def _principal(user_id: str) -> Principal:
    return Principal(
        user_id=user_id,
        email=f"{user_id}@example.test",
        tenant_id="tenant-1",
        roles=["volundr:developer"],
    )


def _service():
    enrollment_repository = _EnrollmentRepository()
    integration_repository = InMemoryIntegrationRepository()
    credential_store = _CredentialStore()
    runner = _Runner()
    registry = IntegrationRegistry(
        definitions_from_config(
            [
                {
                    "slug": "codex",
                    "name": "Codex",
                    "integration_type": "ai_provider",
                    "auth_type": "device_code",
                    "credential_enrollment": {
                        "method": "codex_device",
                        "credential_field": "auth.json",
                        "default_credential_name": "codex-credentials",
                    },
                }
            ]
        )
    )
    service = CredentialEnrollmentService(
        repository=enrollment_repository,
        runner=runner,
        integration_repository=integration_repository,
        integration_registry=registry,
        credential_store=credential_store,
    )
    return service, enrollment_repository, integration_repository, credential_store, runner


async def test_another_credential_name_is_another_account() -> None:
    service, _, integration_repository, _, _ = _service()
    principal = _principal("user-1")

    first = await service.start(principal=principal, slug="codex")
    second = await service.start(principal=principal, slug="codex", credential_name="codex-work")
    again = await service.start(principal=principal, slug="codex", credential_name="codex-work")

    assert first.credential_name == "codex-credentials"
    assert second.credential_name == "codex-work"
    assert first.connection_id != second.connection_id
    assert again.id == second.id  # the running sign-in of that account, not a third one
    connections = await integration_repository.list_connections("user-1")
    assert sorted(c.credential_name for c in connections) == ["codex-credentials", "codex-work"]


async def test_an_account_remembers_its_own_oauth_application() -> None:
    service, _, integration_repository, _, _ = _service()
    principal = _principal("user-1")

    started = await service.start(
        principal=principal, slug="codex", credential_name="codex-org", oauth_app="niuu-org"
    )

    connection = await integration_repository.get_connection(started.connection_id)
    assert connection.config == {"oauth_app": "niuu-org"}
    # codex signs in through its CLI, not an OAuth application: nothing to seed
    assert "oauth_app" not in started.runner_ref


async def test_a_retry_switches_the_account_to_the_application_chosen_now() -> None:
    service, _, integration_repository, _, _ = _service()
    principal = _principal("user-1")
    first = await service.start(
        principal=principal, slug="codex", credential_name="codex-org", oauth_app="default"
    )
    await service.cancel(first.id, principal)

    again = await service.start(
        principal=principal, slug="codex", credential_name="codex-org", oauth_app="niuulabs"
    )

    assert again.connection_id == first.connection_id
    connection = await integration_repository.get_connection(again.connection_id)
    assert connection.config["oauth_app"] == "niuulabs"


async def test_same_credential_name_is_isolated_for_each_user() -> None:
    service, _, integration_repository, credential_store, _ = _service()

    first = await service.start(principal=_principal("user-1"), slug="codex")
    second = await service.start(principal=_principal("user-2"), slug="codex")

    assert first.connection_id != second.connection_id
    assert first.credential_name == second.credential_name == "codex-credentials"
    assert len(await integration_repository.list_connections("user-1")) == 1
    assert len(await integration_repository.list_connections("user-2")) == 1
    assert ("user", "user-1", "codex-credentials") in credential_store.items
    assert ("user", "user-2", "codex-credentials") in credential_store.items


async def test_completed_login_persists_only_to_enrollment_owner() -> None:
    service, _, _, credential_store, runner = _service()
    principal = _principal("user-1")
    enrollment = await service.start(principal=principal, slug="codex")
    credential_store.items[("user", "user-1", "codex-credentials")]["data"] = {
        "config.toml": 'model = "gpt-5"'
    }
    runner.poll_result = CredentialEnrollmentPoll(
        state=CredentialEnrollmentState.COMPLETE,
        credential_data={"auth.json": '{"tokens":{"access_token":"a"}}'},
    )

    completed = await service.get(enrollment.id, principal)

    assert completed.state == CredentialEnrollmentState.COMPLETE
    assert completed.runner_ref == {}
    assert completed.verification_uri == ""
    assert completed.user_code == ""
    stored = credential_store.items[("user", "user-1", "codex-credentials")]
    assert stored["data"] == {
        "auth.json": '{"tokens":{"access_token":"a"}}',
        "config.toml": 'model = "gpt-5"',
    }
    assert stored["metadata"]["auth_state"] == "active"
    assert runner.cancelled == [enrollment.id]


async def test_a_refused_start_shows_the_providers_answer(caplog) -> None:
    service, repository, _, credential_store, runner = _service()
    principal = _principal("user-1")

    async def refused(enrollment):
        raise ValueError("gitlab refused the device authorization request: invalid_client")

    runner.start_enrollment = refused
    with caplog.at_level("ERROR"):
        with pytest.raises(CredentialEnrollmentError, match="invalid_client"):
            await service.start(principal=principal, slug="codex")
    assert "could not start: gitlab refused" in caplog.text
    stored = credential_store.items[("user", "user-1", "codex-credentials")]
    assert stored["metadata"]["auth_state"] == "auth_required"
    assert stored["metadata"]["auth_error_code"] == "enrollment_failed"
    assert all(row.state == CredentialEnrollmentState.FAILED for row in repository.items.values())


async def test_fixed_lifetime_sign_ins_record_when_the_token_runs_out() -> None:
    service, repository, _, credential_store, runner = _service()
    principal = _principal("user-1")
    enrollment = await service.start(principal=principal, slug="codex")
    await repository.save(replace(enrollment, method="grok_device"))
    runner.poll_result = CredentialEnrollmentPoll(
        state=CredentialEnrollmentState.COMPLETE,
        credential_data={"auth.json": "{}", "expires_at": "2026-09-19T10:00:00+00:00"},
    )

    completed = await service.get(enrollment.id, principal)

    assert completed.state == CredentialEnrollmentState.COMPLETE
    stored = credential_store.items[("user", "user-1", "codex-credentials")]
    assert stored["metadata"]["auth_expires_at"] == "2026-09-19T10:00:00+00:00"


async def test_refresh_token_sign_ins_record_no_invented_expiry() -> None:
    """Antigravity's token file carries a refresh token: no fixed lifetime is stored."""
    service, repository, _, credential_store, runner = _service()
    principal = _principal("user-1")
    enrollment = await service.start(principal=principal, slug="codex")
    await repository.save(replace(enrollment, method="antigravity_login"))
    runner.poll_result = CredentialEnrollmentPoll(
        state=CredentialEnrollmentState.COMPLETE,
        credential_data={"auth.json": '{"token": {"refresh_token": "test-only"}}'},
    )

    completed = await service.get(enrollment.id, principal)

    assert completed.state == CredentialEnrollmentState.COMPLETE
    stored = credential_store.items[("user", "user-1", "codex-credentials")]
    assert stored["metadata"]["enrollment_method"] == "antigravity_login"
    assert "auth_expires_at" not in stored["metadata"]


async def test_a_login_that_takes_no_code_refuses_one() -> None:
    service, repository, _, _, runner = _service()
    principal = _principal("user-1")
    attempt = await service.start(principal=principal, slug="codex")
    await repository.save(
        replace(attempt, method="grok_device", state=CredentialEnrollmentState.AWAITING_USER)
    )
    runner.submit_code = AsyncMock()
    with pytest.raises(CredentialEnrollmentError, match="not waiting"):
        await service.submit_code(attempt.id, principal, "test-code")
    runner.submit_code.assert_not_called()


async def test_other_user_cannot_read_or_complete_enrollment() -> None:
    service, _, _, credential_store, runner = _service()
    enrollment = await service.start(principal=_principal("user-1"), slug="codex")
    runner.poll_result = CredentialEnrollmentPoll(
        state=CredentialEnrollmentState.COMPLETE,
        credential_data={"auth.json": "secret"},
    )

    with pytest.raises(CredentialEnrollmentError, match="not found"):
        await service.get(enrollment.id, _principal("user-2"))

    assert ("user", "user-2", "codex-credentials") not in credential_store.items


async def test_start_is_idempotent_while_login_is_active() -> None:
    service, _, _, _, _ = _service()
    principal = _principal("user-1")

    first = await service.start(principal=principal, slug="codex")
    second = await service.start(principal=principal, slug="codex")

    assert second.id == first.id


async def test_pending_worker_publishes_challenge_after_start():
    service, repository, _, _, runner = _service()
    principal = _principal("user-1")
    enrollment = await service.start(principal=principal, slug="codex")
    await repository.save(
        replace(
            enrollment, state=CredentialEnrollmentState.PENDING, verification_uri="", user_code=""
        )
    )
    runner.poll_result = CredentialEnrollmentPoll(
        state=CredentialEnrollmentState.AWAITING_USER,
        verification_uri="https://auth.openai.com/codex/device",
        user_code="NEW-CODE",
    )
    result = await service.get(enrollment.id, principal)
    assert result.state == CredentialEnrollmentState.AWAITING_USER
    assert result.user_code == "NEW-CODE"
    assert result.verification_uri == runner.poll_result.verification_uri


@pytest.mark.parametrize("method", ["claude_setup", "antigravity_login"])
async def test_browser_code_is_owner_scoped_and_cannot_inject_terminal_controls(method):
    service, repository, _, _, runner = _service()
    principal = _principal("user-1")
    attempt = await service.start(principal=principal, slug="codex")
    await repository.save(replace(attempt, method=method))
    runner.submit_code = AsyncMock()
    with pytest.raises(CredentialEnrollmentError, match="not found"):
        await service.submit_code(attempt.id, _principal("other-user"), "test-code")
    with pytest.raises(CredentialEnrollmentError, match="Invalid authorization code"):
        await service.submit_code(attempt.id, principal, "test-code\ncommand")
    runner.submit_code.assert_not_called()
    result = await service.submit_code(attempt.id, principal, "test-code#test-state")
    runner.submit_code.assert_awaited_once_with(result, "test-code#test-state")


async def test_code_after_cancellation_is_rejected():
    service, repository, _, _, runner = _service()
    principal = _principal("user-1")
    attempt = await service.start(principal=principal, slug="codex")
    await repository.save(replace(attempt, method="claude_setup"))
    await service.cancel(attempt.id, principal)
    runner.submit_code = AsyncMock()
    with pytest.raises(CredentialEnrollmentError, match="not waiting"):
        await service.submit_code(attempt.id, principal, "test-code")
    runner.submit_code.assert_not_called()


async def test_expired_login_is_reaped_without_a_ui_poll() -> None:
    service, enrollment_repository, _, credential_store, runner = _service()
    principal = _principal("user-1")
    enrollment = await service.start(principal=principal, slug="codex")
    expired = replace(enrollment, expires_at=datetime.now(UTC) - timedelta(seconds=1))
    await enrollment_repository.save(expired)

    count = await service.expire_stale()

    stored = await enrollment_repository.get(enrollment.id)
    assert count == 1
    assert stored.state == CredentialEnrollmentState.EXPIRED
    assert stored.runner_ref == {}
    assert stored.user_code == ""
    assert runner.cancelled == [enrollment.id]
    assert credential_store.items[("user", "user-1", "codex-credentials")]["metadata"] == {
        "source": "credential_enrollment",
        "integration": "codex",
        "auth_type": "device_code",
        "auth_state": "auth_required",
        "auth_state_updated_at": credential_store.items[("user", "user-1", "codex-credentials")][
            "metadata"
        ]["auth_state_updated_at"],
        "auth_error_code": "enrollment_expired",
    }


async def test_cancelled_login_leaves_connection_reconnectable() -> None:
    service, _, _, credential_store, runner = _service()
    principal = _principal("user-1")
    enrollment = await service.start(principal=principal, slug="codex")

    cancelled = await service.cancel(enrollment.id, principal)

    assert cancelled.state == CredentialEnrollmentState.CANCELLED
    assert cancelled.user_code == ""
    assert runner.cancelled == [enrollment.id]
    metadata = credential_store.items[("user", "user-1", "codex-credentials")]["metadata"]
    assert metadata["auth_state"] == "auth_required"
    assert metadata["auth_error_code"] == "enrollment_cancelled"


async def test_reconcile_loop_reaps_stale_logins_and_survives_failures() -> None:
    sweeps: list[int] = []

    class _Sweeper:
        async def expire_stale(self) -> int:
            sweeps.append(len(sweeps))
            if len(sweeps) == 1:
                return 2
            if len(sweeps) == 2:
                raise RuntimeError("openbao unavailable")
            raise asyncio.CancelledError

    await reconcile_credential_enrollments_loop(_Sweeper(), interval_seconds=0)

    # A failing sweep must not end the loop: the next interval still runs.
    assert len(sweeps) == 3


async def test_enrollment_cannot_be_resumed_from_another_tenant():
    service, _, _, _, _ = _service()
    principal = _principal("user-1")
    enrollment = await service.start(principal=principal, slug="codex")
    other = replace(principal, tenant_id="tenant-2")
    with pytest.raises(CredentialEnrollmentError, match="not found"):
        await service.start(principal=other, slug="codex")
    with pytest.raises(CredentialEnrollmentError, match="not found"):
        await service.get(enrollment.id, other)
    with pytest.raises(CredentialEnrollmentError, match="not found"):
        await service.cancel(enrollment.id, other)


async def test_enrollment_cannot_replace_another_tenants_credential():
    service, _, _, store, _ = _service()
    await store.store(
        "user",
        "user-1",
        "codex-credentials",
        SecretType.OAUTH_TOKEN,
        {"token": "private"},
        {"tenant_id": "other-tenant"},
    )
    with pytest.raises(CredentialEnrollmentError, match="not found"):
        await service.start(principal=_principal("user-1"), slug="codex")
