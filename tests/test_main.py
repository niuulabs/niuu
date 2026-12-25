"""Tests for the main application factory."""

import asyncio
import contextlib
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI

from niuu.domain.model_catalog import ManagedModel
from volundr.adapters.outbound.pricing import HardcodedPricingProvider
from volundr.config import Settings
from volundr.main import (
    _bootstrap_startup_schema,
    _ensure_preview_cache_dir_writable,
    _load_bifrost_catalog,
    _log_bifrost_catalog_task_failure,
    _reconcile_active_loop,
    _reconcile_resident_runtimes_loop,
    _refresh_bifrost_catalog,
    create_app,
)


@pytest.fixture(autouse=True)
def user_repository(monkeypatch):
    """Keep startup identity provisioning behind the mocked persistence port."""
    repository = AsyncMock()
    repository.get.return_value = None
    repository.create.side_effect = lambda user: user
    monkeypatch.setattr("volundr.main.PostgresUserRepository", lambda _pool: repository)
    return repository


@pytest.fixture(autouse=True)
def _no_notification_dispatcher(monkeypatch: pytest.MonkeyPatch) -> None:
    """These lifespans run on a mocked pool; the outbox loop has its own tests."""
    monkeypatch.setenv("NOTIFICATIONS__DISPATCHER__ENABLED", "false")


class TestCreateApp:
    """Tests for create_app factory."""

    def test_create_app_returns_fastapi(self):
        """create_app returns a FastAPI instance."""
        app = create_app()
        assert isinstance(app, FastAPI)

    def test_create_app_with_custom_settings(self):
        """create_app accepts custom settings."""
        settings = Settings()
        app = create_app(settings)
        assert app.state.settings is settings

    def test_create_app_default_settings(self):
        """create_app uses default settings when none provided."""
        app = create_app()
        assert isinstance(app.state.settings, Settings)

    def test_app_has_title(self):
        """App has correct title."""
        app = create_app()
        assert app.title == "Volundr"

    def test_app_has_version(self):
        """App has version."""
        app = create_app()
        assert app.version == "0.1.0"


class TestEnsurePreviewCacheDirWritable:
    """Startup must fail loudly, not on the first preview request, when the
    configured preview_cache_dir cannot be written to (e.g. a Kubernetes pod's
    read-only root filesystem with the mini-mode ~/.niuu default)."""

    def test_creates_and_accepts_a_writable_directory(self, tmp_path):
        target = tmp_path / "preview-cache"

        _ensure_preview_cache_dir_writable(target)

        assert target.is_dir()

    def test_raises_with_remedy_when_directory_is_not_writable(self, tmp_path):
        target = tmp_path / "readonly-preview-cache"
        target.mkdir()
        target.chmod(0o555)
        try:
            with pytest.raises(RuntimeError) as exc_info:
                _ensure_preview_cache_dir_writable(target)
        finally:
            target.chmod(0o755)

        message = str(exc_info.value)
        assert str(target) in message
        assert "is not writable" in message
        assert "previewCache.mountPath" in message
        assert "preview_cache_dir" in message


class TestHealthCheck:
    """Tests for health check endpoint."""

    def test_health_check_returns_healthy(self):
        """Health check returns healthy status."""
        from fastapi.testclient import TestClient

        app = create_app()
        client = TestClient(app)

        response = client.get("/health")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "healthy"
        assert body["caps"]["cap_hits_total"] >= 0

    def test_health_reports_cap_hits(self):
        """A cap hit anywhere in the process shows on Forge's /health."""
        from fastapi.testclient import TestClient

        from niuu.cap_telemetry import record_cap_hit

        record_cap_hit("test.forge_health_knob", "raise test.forge_health_knob")
        client = TestClient(create_app())
        caps = client.get("/health").json()["caps"]
        assert caps["cap_hits.test.forge_health_knob"] >= 1
        assert caps["cap_hits_total"] >= 1

    def test_health_reports_presented_file_usage_against_the_quota(self, tmp_path):
        """LEX-1514: usage, the quota and the refusal count sit on the health surface."""
        from fastapi.testclient import TestClient

        from volundr.adapters.outbound.local_presented_files import LocalPresentedFileStore
        from volundr.domain.presented_files import PresentedFileQuota

        app = create_app()
        quota = PresentedFileQuota(100)
        quota.refusals = 2
        app.state.presented_file_quota = quota
        app.state.presented_file_store = LocalPresentedFileStore(root=str(tmp_path))

        body = TestClient(app).get("/health").json()

        assert body["presented_files"] == {
            "used_bytes": 0,
            "max_total_bytes": 100,
            "quota_refusals": 2,
        }

    def test_health_reports_notification_attachment_counters(self):
        """LEX-3057 r1: refusals, rate limits, releases and sweeps are monitored."""
        from types import SimpleNamespace

        from fastapi.testclient import TestClient

        from volundr.domain.services.notification_attachments import AttachmentStats

        app = create_app()
        stats = AttachmentStats(rate_limited=1, swept_pins=3, sweep_failures=1)
        app.state.notification_service = SimpleNamespace(
            attachment_resolver=SimpleNamespace(stats=stats)
        )
        body = TestClient(app).get("/health").json()
        assert body["notification_attachments"]["rate_limited"] == 1
        assert body["notification_attachments"]["swept_pins"] == 3
        assert body["notification_attachments"]["sweep_failures"] == 1

    def test_health_reports_notification_thumbnail_counters(self):
        """LEX-3062: rendered, failed and timed-out thumbnails, and the tools found."""
        from types import SimpleNamespace

        from fastapi.testclient import TestClient

        from volundr.domain.services.notification_thumbnails import ThumbnailWorkerStats

        app = create_app()
        stats = ThumbnailWorkerStats(rendered=4, failed=2, timed_out=1, too_large=1)
        app.state.notification_thumbnails = SimpleNamespace(
            health=lambda: {**stats.__dict__, "renderer": {"chromium": None}}
        )
        body = TestClient(app).get("/health").json()
        thumbnails = body["notification_thumbnails"]
        assert (thumbnails["rendered"], thumbnails["failed"], thumbnails["timed_out"]) == (4, 2, 1)
        assert thumbnails["too_large"] == 1
        assert thumbnails["renderer"] == {"chromium": None}

    def test_health_reports_the_storage_watch_and_the_image_backfill(self):
        """LEX-3065: last run, used / quota / percent and the notices sent; backfill."""
        from types import SimpleNamespace

        from fastapi.testclient import TestClient

        app = create_app()
        app.state.storage_watch = SimpleNamespace(
            health=lambda: {"used_bytes": 85, "quota_bytes": 100, "percent": 85.0}
        )
        app.state.notification_image_backfill = SimpleNamespace(
            health=lambda: {"enabled": True, "mapped": 2}
        )
        body = TestClient(app).get("/health").json()
        assert body["storage_watch"] == {"used_bytes": 85, "quota_bytes": 100, "percent": 85.0}
        assert body["notification_image_backfill"] == {"enabled": True, "mapped": 2}

    def test_health_reports_speak_and_push_delivery_counters(self):
        """LEX-3067: spoken reports and the push delivery rules are monitored."""
        from types import SimpleNamespace

        from fastapi.testclient import TestClient

        from volundr.domain.services.notifications import SpeakReportStats

        app = create_app()
        app.state.notification_service = SimpleNamespace(
            attachment_resolver=None, speak_stats=SpeakReportStats(reports=2, refused=1)
        )
        app.state.push_gateway = SimpleNamespace(
            delivery_health=lambda: {"alerts_rate_silent": 3, "speak_holds_timed_out": 1}
        )
        body = TestClient(app).get("/health").json()
        assert body["notification_speak"] == {"reports": 2, "duplicates": 0, "refused": 1}
        assert body["push_delivery"] == {"alerts_rate_silent": 3, "speak_holds_timed_out": 1}

    def test_health_says_why_thumbnails_are_off(self):
        """LEX-3062 r1: a workspace that cannot be made turns rendering off, visibly."""
        from fastapi.testclient import TestClient

        from volundr.notification_composition import NotificationThumbnails

        app = create_app()
        app.state.notification_thumbnails = NotificationThumbnails(
            MagicMock(), None, "the workspace /x cannot be created"
        )
        body = TestClient(app).get("/health").json()
        assert body["notification_thumbnails"] == {
            "enabled": False,
            "reason": "the workspace /x cannot be created",
        }


class TestCORSMiddleware:
    """Tests for CORS middleware."""

    def test_cors_allows_all_origins(self):
        """CORS middleware allows all origins."""
        from fastapi.testclient import TestClient

        app = create_app()
        client = TestClient(app)

        response = client.options(
            "/health",
            headers={
                "Origin": "http://example.com",
                "Access-Control-Request-Method": "GET",
            },
        )
        # CORS preflight should succeed
        assert response.status_code in (200, 204, 400)


class TestLifespan:
    """Tests for app lifespan startup/shutdown (mocked infrastructure)."""

    @pytest.mark.asyncio
    async def test_empty_migration_bundle_refuses_startup_before_database_connect(
        self, tmp_path: Path
    ) -> None:
        with (
            patch("cli.resources.migration_dir", return_value=tmp_path),
            patch("asyncpg.connect", new_callable=AsyncMock) as connect,
            pytest.raises(RuntimeError, match="migration directory is empty"),
        ):
            await _bootstrap_startup_schema(Settings())
        connect.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_bootstrap_startup_schema_applies_volundr_migrations(
        self,
        tmp_path: Path,
    ) -> None:
        mig_dir = tmp_path / "volundr"
        mig_dir.mkdir()
        (mig_dir / "000001_init.up.sql").write_text("CREATE TABLE IF NOT EXISTS a (id INT);")
        (mig_dir / "000002_more.up.sql").write_text("CREATE TABLE IF NOT EXISTS b (id INT);")

        mock_conn = AsyncMock()
        mock_conn.transaction = MagicMock(return_value=AsyncMock())
        mock_conn.fetchval.return_value = None

        with (
            patch("asyncpg.connect", new_callable=AsyncMock, return_value=mock_conn),
            patch("cli.resources.migration_dir", return_value=mig_dir),
        ):
            await _bootstrap_startup_schema(Settings())

        executed_sql = [
            call.args[0]
            for call in mock_conn.execute.await_args_list
            if call.args[0].startswith("CREATE TABLE IF NOT EXISTS a")
            or call.args[0].startswith("CREATE TABLE IF NOT EXISTS b")
        ]
        assert executed_sql == [
            "CREATE TABLE IF NOT EXISTS a (id INT);",
            "CREATE TABLE IF NOT EXISTS b (id INT);",
        ]
        mock_conn.close.assert_awaited_once()

    def test_lifespan_validates_modules_before_bootstrap_and_opening_pool(self) -> None:
        """External code must be validated before provider composition can begin."""
        from fastapi.testclient import TestClient

        events: list[str] = []
        mock_pool = AsyncMock()
        mock_pool.get_max_size = MagicMock(return_value=10)

        @asynccontextmanager
        async def _mock_db_pool(_config):
            events.append("database_pool")
            yield mock_pool

        async def _bootstrap(_settings: Settings) -> None:
            events.append("bootstrap")

        def _load_external_modules(_paths: list[str]) -> list:
            events.append("external_modules")
            return []

        with (
            patch(
                "volundr.main.load_external_module_manifests",
                side_effect=_load_external_modules,
            ),
            patch("volundr.main._bootstrap_startup_schema", side_effect=_bootstrap),
            patch("volundr.main.database_pool", _mock_db_pool),
            patch(
                "volundr.adapters.outbound.bifrost_catalog_http.HttpBifrostCatalogAdapter.list_models",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "volundr.domain.services.tenant.TenantService.ensure_default_tenant",
                new=AsyncMock(),
            ),
            patch(
                "volundr.domain.services.session.SessionService.reconcile_provisioning_sessions",
                new=AsyncMock(),
            ),
            patch(
                "volundr.domain.services.session.SessionService.reconcile_active_sessions",
                new=AsyncMock(),
            ),
        ):
            app = create_app()
            with TestClient(app) as client:
                response = client.get("/health")
                assert response.status_code == 200

        assert events[:3] == ["external_modules", "bootstrap", "database_pool"]

    def test_health_answers_while_resident_reconcile_is_still_running(self) -> None:
        """A resident pass that upgrades sandboxes for minutes must not gate the listener."""
        import threading

        from fastapi.testclient import TestClient

        mock_pool = AsyncMock()
        mock_pool.get_max_size = MagicMock(return_value=10)
        started = threading.Event()

        @asynccontextmanager
        async def _mock_db_pool(_config):
            yield mock_pool

        async def _never_finishes(_self) -> None:
            started.set()
            await asyncio.Event().wait()

        with (
            patch("volundr.main._bootstrap_startup_schema", new=AsyncMock()),
            patch("volundr.main.database_pool", _mock_db_pool),
            patch(
                "volundr.adapters.outbound.bifrost_catalog_http.HttpBifrostCatalogAdapter.list_models",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "volundr.domain.services.tenant.TenantService.ensure_default_tenant",
                new=AsyncMock(),
            ),
            patch(
                "volundr.domain.services.session.SessionService.reconcile_provisioning_sessions",
                new=AsyncMock(),
            ),
            patch(
                "volundr.domain.services.session.SessionService.reconcile_active_sessions",
                new=AsyncMock(return_value=0),
            ),
            patch(
                "volundr.domain.services.resident_runtime.ResidentRuntimeService.reconcile_all",
                new=_never_finishes,
            ),
        ):
            app = create_app()
            with TestClient(app) as client:
                assert started.wait(timeout=5)
                assert client.get("/health").status_code == 200

    def test_lifespan_rejects_durable_compute_policy_before_health(self) -> None:
        """A persisted policy cannot make the app healthy with an invalid profile."""
        from fastapi.testclient import TestClient

        from tests.compute_fakes import LeaseRepository, Provider
        from volundr.domain.compute import ComputePoolPolicy
        from volundr.domain.vm_runtime import VmRuntime

        mock_pool = AsyncMock()
        repository = LeaseRepository()
        provider = Provider()
        repository.policies["test-pool"] = ComputePoolPolicy(profile="removed", max_machines=1)
        runtime = AsyncMock(spec=VmRuntime)

        pools: list = []

        @asynccontextmanager
        async def _mock_db_pool(config):
            # The Forge pool first, then the compute operation-lock pool.
            pool = mock_pool if not pools else AsyncMock()
            pools.append((config, pool))
            yield pool

        settings = Settings(
            pod_manager={
                "adapter": "volundr.adapters.outbound.vm_pod_manager.VmPodManager",
                "runtime_backend": "vm",
                "kwargs": {
                    "profile": "small",
                    "pool_id": "test-pool",
                    "max_machines": 1,
                },
            },
            compute={
                "pool_id": "test-pool",
                "max_machines": 1,
                "provider": {"adapter": "tests.Provider"},
                "runtime": {"adapter": "tests.Runtime"},
            },
        )

        with (
            patch("volundr.main._bootstrap_startup_schema", new=AsyncMock()),
            patch("volundr.main.database_pool", _mock_db_pool),
            patch(
                "volundr.adapters.outbound.bifrost_catalog_http.HttpBifrostCatalogAdapter.list_models",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "volundr.domain.services.tenant.TenantService.ensure_default_tenant",
                new=AsyncMock(),
            ),
            patch(
                "volundr.compute.main.build_provider",
                return_value=provider,
            ),
            patch(
                "volundr.adapters.outbound.postgres_compute_leases.PostgresComputeLeaseRepository",
                return_value=repository,
            ) as repository_class,
            patch("volundr.main.import_class", return_value=lambda **_kwargs: runtime),
        ):
            app = create_app(settings)
            with pytest.raises(ValueError, match="configured by the provider"):
                with TestClient(app) as client:
                    client.get("/health")

        assert provider.closed
        runtime.close.assert_awaited_once()
        # Operation locks hold their own pool (LEX-3383), sized to the allocation limit,
        # so a guest's callback into Forge never waits on a start holding `pool`.
        (operation_config, operation_pool) = pools[1]
        assert operation_pool is not mock_pool
        assert operation_config.max_pool_size == 1
        repository_class.assert_called_once_with(mock_pool, operation_pool=operation_pool)

    def test_the_composed_vm_pod_manager_reads_the_stored_sessions(self) -> None:
        """volundr.main wires the session repository VM recovery decides from (review r2)."""
        from fastapi.testclient import TestClient

        from tests.compute_fakes import LeaseRepository, Provider
        from volundr.adapters.outbound.postgres import PostgresSessionRepository
        from volundr.adapters.outbound.vm_pod_manager import VmPodManager
        from volundr.domain.vm_runtime import VmRuntime

        mock_pool = AsyncMock()
        mock_pool.get_max_size = MagicMock(return_value=10)
        runtime = AsyncMock(spec=VmRuntime)
        wired: list = []
        original = VmPodManager.set_session_repository

        def record(manager, repository):
            wired.append((manager, repository))
            original(manager, repository)

        @asynccontextmanager
        async def _mock_db_pool(config):
            yield mock_pool

        settings = Settings(
            pod_manager={
                "adapter": "volundr.adapters.outbound.vm_pod_manager.VmPodManager",
                "runtime_backend": "vm",
                "kwargs": {"profile": "small", "pool_id": "test-pool", "max_machines": 1},
            },
            compute={
                "pool_id": "test-pool",
                "max_machines": 1,
                "provider": {"adapter": "tests.Provider"},
                "runtime": {"adapter": "tests.Runtime"},
            },
        )
        with (
            patch("volundr.main._bootstrap_startup_schema", new=AsyncMock()),
            patch("volundr.main.database_pool", _mock_db_pool),
            patch(
                "volundr.adapters.outbound.bifrost_catalog_http.HttpBifrostCatalogAdapter.list_models",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "volundr.domain.services.tenant.TenantService.ensure_default_tenant",
                new=AsyncMock(),
            ),
            patch("volundr.compute.main.build_provider", return_value=Provider()),
            patch(
                "volundr.adapters.outbound.postgres_compute_leases.PostgresComputeLeaseRepository",
                return_value=LeaseRepository(),
            ),
            patch("volundr.main.import_class", return_value=lambda **_kwargs: runtime),
            patch.object(VmPodManager, "set_session_repository", record),
        ):
            app = create_app(settings)
            with contextlib.suppress(Exception), TestClient(app):
                pass

        assert len(wired) == 1
        manager, repository = wired[0]
        assert isinstance(manager, VmPodManager)
        assert isinstance(repository, PostgresSessionRepository)
        assert manager._sessions is repository

    @staticmethod
    def _guest_compute_settings(**compute):
        return Settings(
            pod_manager={
                "adapter": "volundr.adapters.outbound.vm_pod_manager.VmPodManager",
                "runtime_backend": "vm",
                "kwargs": {"profile": "small", "pool_id": "test-pool", "max_machines": 1},
            },
            compute={
                "pool_id": "test-pool",
                "max_machines": 1,
                "provider": {"adapter": "tests.Provider"},
                "runtime": {"adapter": "tests.Runtime"},
                **compute,
            },
        )

    @staticmethod
    def _run_guest_compute_app(settings, runtime, request=None, repository=None):
        from fastapi.testclient import TestClient

        from tests.compute_fakes import LeaseRepository, Provider

        repository = repository or LeaseRepository()

        mock_pool = AsyncMock()
        mock_pool.get_max_size = MagicMock(return_value=10)

        @asynccontextmanager
        async def _mock_db_pool(_config):
            yield mock_pool

        with (
            patch("volundr.main._bootstrap_startup_schema", new=AsyncMock()),
            patch("volundr.main.database_pool", _mock_db_pool),
            patch(
                "volundr.adapters.outbound.bifrost_catalog_http.HttpBifrostCatalogAdapter.list_models",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "volundr.domain.services.tenant.TenantService.ensure_default_tenant",
                new=AsyncMock(),
            ),
            patch(
                "volundr.domain.services.session.SessionService.reconcile_provisioning_sessions",
                new=AsyncMock(),
            ),
            patch(
                "volundr.domain.services.session.SessionService.reconcile_active_sessions",
                new=AsyncMock(return_value=0),
            ),
            patch(
                "volundr.domain.services.resident_runtime.ResidentRuntimeService.reconcile_all",
                new=AsyncMock(),
            ),
            patch("volundr.compute.main.build_provider", return_value=Provider()),
            patch(
                "volundr.adapters.outbound.postgres_compute_leases.PostgresComputeLeaseRepository",
                return_value=repository,
            ),
            patch("volundr.compute.main.build_runtime", return_value=runtime),
        ):
            app = create_app(settings)
            with TestClient(app) as client:
                return request(client) if request else None

    _METADATA = {
        "service_account_tokens": {"adapter": "tests.test_main.GuestTokens"},
        "guest_identity": {
            "adapter": "volundr.adapters.outbound.guest_identity_host_key.HostKeyGuestIdentity",
        },
        "credential_delivery": {
            "adapter": (
                "volundr.adapters.outbound.guest_credential_delivery.MetadataCredentialDelivery"
            ),
            "kwargs": {"metadata_url": "https://forge.example"},
        },
    }

    def test_lifespan_wires_vm_guest_credentials_and_serves_the_metadata_route(self) -> None:
        from volundr.adapters.outbound.ssh_vm_runtime import SshContainerVmRuntime
        from volundr.domain.guest_credentials import METADATA_CREDENTIALS_PATH

        runtime = AsyncMock(spec=SshContainerVmRuntime)
        runtime.configure_credential_delivery = MagicMock()
        status = self._run_guest_compute_app(
            self._guest_compute_settings(**self._METADATA),
            runtime,
            lambda client: (
                client.post(METADATA_CREDENTIALS_PATH, json={"allocation_id": "x"}).status_code
            ),
        )
        assert status == 401
        [call] = runtime.configure_credential_delivery.call_args_list
        assert type(call.args[0]).__name__ == "MetadataCredentialDelivery"

    def test_lifespan_refuses_a_delivery_its_runtime_cannot_run(self) -> None:
        from volundr.domain.vm_runtime import VmRuntime

        settings = self._guest_compute_settings(
            service_account_tokens=self._METADATA["service_account_tokens"],
            credential_delivery={
                "adapter": (
                    "volundr.adapters.outbound.guest_credential_delivery.SshPushCredentialDelivery"
                )
            },
        )
        with pytest.raises(ValueError, match="cannot deliver guest credentials"):
            self._run_guest_compute_app(settings, AsyncMock(spec=VmRuntime))

    def test_lifespan_refuses_a_metadata_endpoint_without_a_token_issuer(self) -> None:
        from volundr.adapters.outbound.ssh_vm_runtime import SshContainerVmRuntime

        settings = self._guest_compute_settings(guest_identity=self._METADATA["guest_identity"])
        with pytest.raises(ValueError, match="compute.service_account_tokens"):
            self._run_guest_compute_app(settings, AsyncMock(spec=SshContainerVmRuntime))

    def test_lifespan_starts_the_pool_with_the_configured_slot_settings(self) -> None:
        from tests.compute_fakes import LeaseRepository
        from volundr.domain.vm_runtime import VmRuntime

        runtime = AsyncMock(spec=VmRuntime)
        runtime.supports_reuse = True
        repository = LeaseRepository()
        settings = self._guest_compute_settings(
            slots_per_machine=1, max_sessions_per_machine=3, max_machine_age_seconds=3600
        )

        self._run_guest_compute_app(settings, runtime, repository=repository)

        policy = repository.policies["test-pool"]
        assert (policy.slots_per_machine, policy.max_sessions_per_machine) == (1, 3)
        assert policy.max_machine_age_seconds == 3600

    def test_lifespan_defaults_to_one_session_per_machine(self) -> None:
        from tests.compute_fakes import LeaseRepository
        from volundr.domain.vm_runtime import VmRuntime

        repository = LeaseRepository()

        self._run_guest_compute_app(
            self._guest_compute_settings(), AsyncMock(spec=VmRuntime), repository=repository
        )

        policy = repository.policies["test-pool"]
        assert (policy.slots_per_machine, policy.max_sessions_per_machine) == (1, None)

    def test_lifespan_refuses_more_slots_than_the_runtime_supports(self) -> None:
        from tests.compute_fakes import LeaseRepository
        from volundr.domain.vm_runtime import VmRuntime

        runtime = AsyncMock(spec=VmRuntime)
        runtime.supports_slots = False
        repository = LeaseRepository()
        settings = self._guest_compute_settings(slots_per_machine=2)

        with pytest.raises(ValueError, match="slots_per_machine=2") as refused:
            self._run_guest_compute_app(settings, runtime, repository=repository)

        # Startup names the remedy, and the refused default never became the stored policy.
        assert "supports slots" in str(refused.value)
        assert repository.policies == {}

    def test_lifespan_initializes_audit_subscriber(self):
        """Lifespan must run startup/shutdown without error when sleipnir is disabled.

        Covers the audit_subscriber = None initialisation and the
        ``if audit_subscriber is not None:`` guard in the finally block.
        """
        from fastapi.testclient import TestClient

        mock_pool = AsyncMock()
        mock_pool.get_max_size = MagicMock(return_value=10)

        @asynccontextmanager
        async def _mock_db_pool(_config):
            yield mock_pool

        with (
            patch("volundr.main._bootstrap_startup_schema", new=AsyncMock()),
            patch("volundr.main.database_pool", _mock_db_pool),
            patch(
                "volundr.adapters.outbound.bifrost_catalog_http.HttpBifrostCatalogAdapter.list_models",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "volundr.domain.services.tenant.TenantService.ensure_default_tenant",
                new=AsyncMock(),
            ),
            patch(
                "volundr.domain.services.session.SessionService.reconcile_provisioning_sessions",
                new=AsyncMock(),
            ),
            patch(
                "volundr.domain.services.session.SessionService.reconcile_active_sessions",
                new=AsyncMock(),
            ),
        ):
            app = create_app()
            with TestClient(app) as client:
                response = client.get("/health")
                assert response.status_code == 200

    def test_lifespan_mounts_shared_api_routes(self):
        """Volundr hosts the shared credentials, integrations, tracker, and audit APIs."""
        from fastapi.testclient import TestClient

        mock_pool = AsyncMock()
        mock_pool.get_max_size = MagicMock(return_value=10)

        @asynccontextmanager
        async def _mock_db_pool(_config):
            yield mock_pool

        with (
            patch("volundr.main._bootstrap_startup_schema", new=AsyncMock()),
            patch("volundr.main.database_pool", _mock_db_pool),
            patch(
                "volundr.adapters.outbound.bifrost_catalog_http.HttpBifrostCatalogAdapter.list_models",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "volundr.domain.services.tenant.TenantService.ensure_default_tenant",
                new=AsyncMock(),
            ),
            patch(
                "volundr.domain.services.session.SessionService.reconcile_provisioning_sessions",
                new=AsyncMock(),
            ),
            patch(
                "volundr.domain.services.session.SessionService.reconcile_active_sessions",
                new=AsyncMock(),
            ),
        ):
            app = create_app()
            with TestClient(app) as client:
                paths = client.get("/openapi.json").json()["paths"]

        assert "/api/v1/credentials/user" in paths
        assert "/api/v1/tokens" in paths
        assert "/api/v1/integrations" in paths
        assert "/api/v1/integrations/catalog" in paths
        assert "/api/v1/tracker/status" in paths
        assert "/api/v1/tracker/issues" in paths
        assert "/api/v1/audit/events" in paths
        assert hasattr(app.state, "pat_service")

    @pytest.mark.parametrize("enforce", [False, True])
    def test_lifespan_mounts_session_proxy_routes_standalone(self, enforce):
        """Standalone (no CLI root app): the /s/{id} session proxy must exist.

        The K8s deployment runs ``uvicorn volundr.main:create_app`` directly.
        The regression was FastAPI's default 404 ("Not Found") because nothing
        mounted the proxy routes; the mounted route answers with the proxy's
        own "Session not found".
        """
        from fastapi.testclient import TestClient

        mock_pool = AsyncMock()
        mock_pool.get_max_size = MagicMock(return_value=10)
        # The pod manager resolves sessions it can route to (Flux: the pod's
        # Service), so the proxy looks the id up: this one does not exist.
        mock_pool.fetchrow = AsyncMock(return_value=None)
        mock_pool.fetch = AsyncMock(return_value=[])

        @asynccontextmanager
        async def _mock_db_pool(_config):
            yield mock_pool

        with (
            patch("volundr.main._bootstrap_startup_schema", new=AsyncMock()),
            patch("volundr.main.database_pool", _mock_db_pool),
            patch(
                "volundr.adapters.outbound.bifrost_catalog_http.HttpBifrostCatalogAdapter.list_models",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "volundr.domain.services.tenant.TenantService.ensure_default_tenant",
                new=AsyncMock(),
            ),
            patch(
                "volundr.domain.services.session.SessionService.reconcile_provisioning_sessions",
                new=AsyncMock(),
            ),
            patch(
                "volundr.domain.services.session.SessionService.reconcile_active_sessions",
                new=AsyncMock(),
            ),
            # Hermetic even when another test built a mini-mode root app and
            # left the module-global registry set.
            patch("cli.server.get_skuld_registry", return_value=None),
        ):
            settings = Settings()
            if enforce:
                settings.identity.adapter = "identity.adapters.identity.EnvoyHeaderIdentityAdapter"
                settings.identity.kwargs = {"membership_authority": "local"}
                settings.authorization.adapter = "identity.adapters.cedar.CedarAuthorizationAdapter"
            app = create_app(settings)
            with TestClient(app) as client:
                resp = client.get("/s/00000000-0000-0000-0000-000000000000/health")
                assert resp.status_code == 404
                assert resp.json()["detail"] == "Session not found"

                # Lifespan re-entry must not register the routes twice; the
                # registry is pinned on app.state and reused.
                registry = app.state.session_proxy_registry
                if enforce:
                    from types import SimpleNamespace
                    from uuid import uuid4

                    from identity.models import Principal
                    from niuu.ports.identity import InvalidTokenError

                    validate = AsyncMock(
                        side_effect=[
                            Principal("alice", "", "acme", ["volundr:viewer"]),
                            Principal("alice", "", "acme", ["volundr:developer"]),
                            InvalidTokenError("Membership removed"),
                        ]
                    )
                    with (
                        patch.object(app.state.identity, "validate_headers", validate),
                        patch(
                            "volundr.main.PostgresSessionRepository.get",
                            new=AsyncMock(
                                return_value=SimpleNamespace(
                                    id=uuid4(),
                                    owner_id="alice",
                                    tenant_id="acme",
                                    coordination=None,
                                )
                            ),
                        ),
                    ):
                        for allowed in [False, True, False]:
                            assert (
                                client.portal.call(
                                    registry.may_attach,
                                    "00000000-0000-0000-0000-000000000000",
                                    "alice",
                                    "acme",
                                    ("volundr:admin",),
                                )
                                is allowed
                            )
            with TestClient(app):
                assert app.state.session_proxy_registry is registry
                proxy_routes = [
                    r for r in app.routes if getattr(r, "path", "") == "/s/{session_id}/health"
                ]
                assert len(proxy_routes) == 1

    def test_lifespan_seeds_integrations_and_starts_audit_subscriber(self):
        """Lifespan runs the shared seeders and audit subscriber when enabled."""
        from fastapi.testclient import TestClient

        mock_pool = AsyncMock()
        mock_pool.get_max_size = MagicMock(return_value=10)

        @asynccontextmanager
        async def _mock_db_pool(_config):
            yield mock_pool

        settings = Settings()
        settings.integrations.seed_connections = [MagicMock(adapter="")]
        settings.linear.enabled = True
        settings.linear.api_key = "lin-test"
        settings.telegram_ingress.enabled = False
        settings.sleipnir.enabled = True
        settings.sleipnir.adapter = "tests.test_main.DummySleipnir"

        seed_integrations = AsyncMock()
        seed_linear = AsyncMock()
        subscriber = AsyncMock()
        subscriber.start = AsyncMock()
        subscriber.stop = AsyncMock()

        class DummySleipnir:
            def __init__(self, **_kwargs):
                pass

        from niuu.utils import import_class as real_import_class

        def selective_import(path: str):
            if path == "tests.test_main.DummySleipnir":
                return DummySleipnir
            return real_import_class(path)

        with (
            patch("volundr.main._bootstrap_startup_schema", new=AsyncMock()),
            patch("volundr.main.database_pool", _mock_db_pool),
            patch("volundr.main.import_class", side_effect=selective_import),
            patch("volundr.composition_builders.import_class", side_effect=selective_import),
            patch("volundr.main._seed_configured_integrations", seed_integrations),
            patch("volundr.main._seed_linear_integration", seed_linear),
            patch("volundr.main._has_seeded_linear_integration", return_value=False),
            patch("volundr.main.AuditSubscriber", return_value=subscriber),
            patch(
                "volundr.adapters.outbound.bifrost_catalog_http.HttpBifrostCatalogAdapter.list_models",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "volundr.domain.services.tenant.TenantService.ensure_default_tenant",
                new=AsyncMock(),
            ),
            patch(
                "volundr.domain.services.session.SessionService.reconcile_provisioning_sessions",
                new=AsyncMock(),
            ),
            patch(
                "volundr.domain.services.session.SessionService.reconcile_active_sessions",
                new=AsyncMock(),
            ),
        ):
            app = create_app(settings)
            with TestClient(app) as client:
                response = client.get("/health")
                assert response.status_code == 200

        seed_integrations.assert_awaited_once()
        seed_linear.assert_awaited_once()
        subscriber.start.assert_awaited_once()
        subscriber.stop.assert_awaited_once()

    def test_lifespan_fails_when_the_audit_subscriber_cannot_start(self):
        """sleipnir.enabled with an audit subscriber that cannot start stops Forge."""
        from fastapi.testclient import TestClient

        mock_pool = AsyncMock()
        mock_pool.get_max_size = MagicMock(return_value=10)

        @asynccontextmanager
        async def _mock_db_pool(_config):
            yield mock_pool

        settings = Settings()
        settings.telegram_ingress.enabled = False
        settings.sleipnir.enabled = True
        settings.sleipnir.adapter = "tests.test_main.DummySleipnir"

        class DummySleipnir:
            def __init__(self, **_kwargs):
                pass

        from niuu.utils import import_class as real_import_class

        def selective_import(path: str):
            if path == "tests.test_main.DummySleipnir":
                return DummySleipnir
            return real_import_class(path)

        subscriber = AsyncMock()
        subscriber.start = AsyncMock(side_effect=RuntimeError("boom"))
        subscriber.stop = AsyncMock()

        with (
            patch("volundr.main._bootstrap_startup_schema", new=AsyncMock()),
            patch("volundr.main.database_pool", _mock_db_pool),
            patch("volundr.main.import_class", side_effect=selective_import),
            patch("volundr.composition_builders.import_class", side_effect=selective_import),
            patch("volundr.main.AuditSubscriber", return_value=subscriber),
            patch(
                "volundr.adapters.outbound.bifrost_catalog_http.HttpBifrostCatalogAdapter.list_models",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "volundr.domain.services.tenant.TenantService.ensure_default_tenant",
                new=AsyncMock(),
            ),
            patch(
                "volundr.domain.services.session.SessionService.reconcile_provisioning_sessions",
                new=AsyncMock(),
            ),
            patch(
                "volundr.domain.services.session.SessionService.reconcile_active_sessions",
                new=AsyncMock(),
            ),
        ):
            app = create_app(settings)
            with pytest.raises(RuntimeError, match="boom"), TestClient(app):
                pass

        subscriber.start.assert_awaited_once()

    def test_lifespan_starts_and_stops_notification_delivery(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The outbox dispatcher runs for the app's lifetime when notifications are on."""
        from fastapi.testclient import TestClient

        monkeypatch.setenv("NOTIFICATIONS__DISPATCHER__ENABLED", "true")
        mock_pool = AsyncMock()
        mock_pool.get_max_size = MagicMock(return_value=10)
        delivery = MagicMock()
        delivery.start = AsyncMock()
        delivery.stop = AsyncMock()
        captured: dict[str, object] = {}

        def _fake_delivery(settings, pool, **kwargs):
            captured.update(kwargs, settings=settings, pool=pool)
            return delivery

        @asynccontextmanager
        async def _mock_db_pool(_config):
            yield mock_pool

        with (
            patch("volundr.main._bootstrap_startup_schema", new=AsyncMock()),
            patch("volundr.main.database_pool", _mock_db_pool),
            patch("volundr.main._create_notification_delivery", side_effect=_fake_delivery),
            patch(
                "volundr.adapters.outbound.bifrost_catalog_http.HttpBifrostCatalogAdapter.list_models",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "volundr.domain.services.tenant.TenantService.ensure_default_tenant",
                new=AsyncMock(),
            ),
            patch(
                "volundr.domain.services.session.SessionService.reconcile_provisioning_sessions",
                new=AsyncMock(),
            ),
            patch(
                "volundr.domain.services.session.SessionService.reconcile_active_sessions",
                new=AsyncMock(),
            ),
        ):
            app = create_app(public_origin="https://forge.example.com")
            with TestClient(app) as client:
                assert client.get("/health").status_code == 200
                delivery.start.assert_awaited_once()
                delivery.stop.assert_not_awaited()
                assert app.state.notification_dispatcher is delivery.dispatcher

        delivery.stop.assert_awaited_once()
        assert captured["pool"] is mock_pool
        assert captured["public_origin"] == "https://forge.example.com"
        assert captured["settings"].notifications.dispatcher.enabled is True


_RETRY = {"retry_initial_seconds": 0.1, "retry_max_seconds": 0.4}


class TestBifrostCatalogLoading:
    """Tests for background Bifrost catalog refresh behavior."""

    @pytest.mark.asyncio
    async def test_load_bifrost_catalog_populates_provider(self):
        provider = HardcodedPricingProvider()
        catalog = type(
            "FakeCatalog",
            (),
            {
                "_base_url": "http://guild.test",
                "list_models": AsyncMock(
                    return_value=[ManagedModel(id="gpt-5", name="GPT-5", vendor="openai")]
                ),
            },
        )()

        await _load_bifrost_catalog(provider, catalog, **_RETRY)

        assert [model.id for model in provider.list_models()] == ["gpt-5"]

    @pytest.mark.asyncio
    async def test_load_bifrost_catalog_retries_until_catalog_is_ready(self):
        provider = HardcodedPricingProvider()
        catalog = type(
            "FakeCatalog",
            (),
            {
                "_base_url": "http://guild.test",
                "list_models": AsyncMock(
                    side_effect=[
                        httpx.ConnectError("not ready"),
                        [ManagedModel(id="gpt-5.5", name="GPT-5.5", vendor="openai")],
                    ]
                ),
            },
        )()

        sleep_calls: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleep_calls.append(delay)

        with patch("volundr.main.asyncio.sleep", side_effect=fake_sleep):
            await _load_bifrost_catalog(provider, catalog, **_RETRY)

        assert sleep_calls == [0.1]
        assert [model.id for model in provider.list_models()] == ["gpt-5.5"]

    @pytest.mark.asyncio
    async def test_load_bifrost_catalog_retries_on_connect_timeout(self):
        provider = HardcodedPricingProvider()
        catalog = type(
            "FakeCatalog",
            (),
            {
                "_base_url": "http://guild.test",
                "list_models": AsyncMock(
                    side_effect=[
                        httpx.ConnectTimeout("slow"),
                        [ManagedModel(id="gpt-5.5", name="GPT-5.5", vendor="openai")],
                    ]
                ),
            },
        )()

        with patch("volundr.main.asyncio.sleep", new=AsyncMock()) as sleep:
            await _load_bifrost_catalog(provider, catalog, **_RETRY)

        assert sleep.await_count == 1
        assert [model.id for model in provider.list_models()] == ["gpt-5.5"]

    @pytest.mark.asyncio
    async def test_load_bifrost_catalog_retries_every_error_loudly_with_capped_backoff(
        self, caplog
    ):
        """A catalog that answers badly is retried (and logged at error), never given up on."""
        provider = HardcodedPricingProvider()
        request = httpx.Request("GET", "http://guild.test/api/v1/bifrost/models")
        response = httpx.Response(401, request=request)
        error = httpx.HTTPStatusError("unauthorized", request=request, response=response)
        catalog = type(
            "FakeCatalog",
            (),
            {
                "_base_url": "http://guild.test",
                "list_models": AsyncMock(
                    side_effect=[
                        error,
                        ValueError("bad payload"),
                        error,
                        error,
                        [ManagedModel(id="gpt-5.5", name="GPT-5.5", vendor="openai")],
                    ]
                ),
            },
        )()

        sleep_calls: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleep_calls.append(delay)

        with (
            patch("volundr.main.asyncio.sleep", side_effect=fake_sleep),
            caplog.at_level("ERROR", logger="volundr.main"),
        ):
            await _load_bifrost_catalog(provider, catalog, **_RETRY)

        assert sleep_calls == [0.1, 0.2, 0.4, 0.4]
        errors = [r for r in caplog.records if r.levelname == "ERROR"]
        assert len(errors) == 4
        assert all("bifrost.url" in r.getMessage() for r in errors)
        assert [model.id for model in provider.list_models()] == ["gpt-5.5"]

    @pytest.mark.asyncio
    async def test_refresh_failure_keeps_last_good_catalog(self):
        provider = HardcodedPricingProvider()
        provider.replace_models([ManagedModel(id="gpt-5", name="GPT-5", vendor="openai")])
        seen_during_failure: list[list[str]] = []

        async def fake_sleep(_delay: float) -> None:
            seen_during_failure.append([model.id for model in provider.list_models()])

        catalog = type(
            "FakeCatalog",
            (),
            {
                "_base_url": "http://guild.test",
                "list_models": AsyncMock(
                    side_effect=[
                        RuntimeError("catalog broke"),
                        [ManagedModel(id="gpt-5.5", name="GPT-5.5", vendor="openai")],
                    ]
                ),
            },
        )()

        with patch("volundr.main.asyncio.sleep", side_effect=fake_sleep):
            await _load_bifrost_catalog(provider, catalog, **_RETRY)

        assert seen_during_failure == [["gpt-5"]]
        assert [model.id for model in provider.list_models()] == ["gpt-5.5"]

    @pytest.mark.asyncio
    async def test_refresh_task_survives_failures_after_a_good_load(self):
        provider = HardcodedPricingProvider()
        catalog = type(
            "FakeCatalog",
            (),
            {
                "_base_url": "http://guild.test",
                "list_models": AsyncMock(
                    side_effect=[
                        [ManagedModel(id="gpt-5", name="GPT-5", vendor="openai")],
                        RuntimeError("catalog broke"),
                        [ManagedModel(id="gpt-5.5", name="GPT-5.5", vendor="openai")],
                        asyncio.CancelledError(),
                    ]
                ),
            },
        )()

        with (
            patch("volundr.main.asyncio.sleep", new=AsyncMock()),
            pytest.raises(asyncio.CancelledError),
        ):
            await _refresh_bifrost_catalog(provider, catalog, interval_seconds=60.0, **_RETRY)

        assert catalog.list_models.await_count == 4
        assert [model.id for model in provider.list_models()] == ["gpt-5.5"]

    @pytest.mark.asyncio
    async def test_catalog_task_failure_is_logged_at_error_with_remedy(self, caplog):
        async def _fail() -> None:
            raise RuntimeError("boom")

        task = asyncio.create_task(_fail())
        task.add_done_callback(_log_bifrost_catalog_task_failure)
        with caplog.at_level("ERROR", logger="volundr.main"):
            await asyncio.gather(task, return_exceptions=True)
            await asyncio.sleep(0)

        [record] = [r for r in caplog.records if r.levelname == "ERROR"]
        assert "Restart Volundr" in record.getMessage()
        assert record.exc_info is not None

    @pytest.mark.asyncio
    async def test_catalog_task_cancellation_is_not_logged(self, caplog):
        task = asyncio.create_task(asyncio.sleep(10))
        task.add_done_callback(_log_bifrost_catalog_task_failure)
        task.cancel()
        with caplog.at_level("ERROR", logger="volundr.main"):
            await asyncio.gather(task, return_exceptions=True)
            await asyncio.sleep(0)

        assert not [r for r in caplog.records if r.levelname == "ERROR"]

    def test_lifespan_does_not_block_on_unavailable_bifrost_catalog_startup(self):
        """Volundr should boot and keep retrying when Bifrost is not ready yet."""
        from fastapi.testclient import TestClient

        mock_pool = AsyncMock()
        mock_pool.get_max_size = MagicMock(return_value=10)

        @asynccontextmanager
        async def _mock_db_pool(_config):
            yield mock_pool

        with (
            patch("volundr.main._bootstrap_startup_schema", new=AsyncMock()),
            patch("volundr.main.database_pool", _mock_db_pool),
            patch(
                "volundr.adapters.outbound.bifrost_catalog_http.HttpBifrostCatalogAdapter.list_models",
                new=AsyncMock(side_effect=httpx.ConnectError("not ready")),
            ),
            patch(
                "volundr.domain.services.tenant.TenantService.ensure_default_tenant",
                new=AsyncMock(),
            ),
            patch(
                "volundr.domain.services.session.SessionService.reconcile_provisioning_sessions",
                new=AsyncMock(),
            ),
            patch(
                "volundr.domain.services.session.SessionService.reconcile_active_sessions",
                new=AsyncMock(),
            ),
        ):
            app = create_app()
            with TestClient(app) as client:
                response = client.get("/health")
                assert response.status_code == 200


async def test_validation_logging_omits_credentials_and_private_input():
    from fastapi import Request
    from fastapi.exceptions import RequestValidationError

    app = create_app()
    error = RequestValidationError(
        [
            {
                "type": "string_type",
                "loc": ("body", "api_key"),
                "msg": "invalid private-test-key",
                "input": "private-test-key",
            }
        ],
        body={"api_key": "private-test-key"},
    )
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/credentials",
            "headers": [],
            "query_string": b"",
        }
    )
    with patch("volundr.main.logger.warning") as warning:
        response = await app.exception_handlers[RequestValidationError](request, error)
    assert response.status_code == 422
    warning.assert_called_once()
    assert "string_type" in str(warning.call_args)
    assert "private-test-key" not in str(warning.call_args)


async def test_periodic_broadcast_sends_a_figure_less_stats_tick_then_a_heartbeat(monkeypatch):
    """Figures are per subscriber, so the periodic task never computes global stats."""
    import asyncio

    from volundr.adapters.outbound.broadcaster import InMemoryEventBroadcaster
    from volundr.domain.models import EventType
    from volundr.main import _broadcast_periodic_updates

    monkeypatch.setattr("volundr.main.BROADCAST_INTERVAL", 0)
    broadcaster = InMemoryEventBroadcaster()
    events = broadcaster.subscribe()
    first = asyncio.ensure_future(anext(events))
    await asyncio.sleep(0)  # the subscriber is registered before the first tick

    task = asyncio.create_task(_broadcast_periodic_updates(broadcaster))
    tick = await asyncio.wait_for(first, timeout=1.0)
    heartbeat = await asyncio.wait_for(anext(events), timeout=1.0)
    task.cancel()
    # The loop handles its own cancellation and returns, so shutdown is clean.
    assert await asyncio.wait_for(task, timeout=1.0) is None
    assert not task.cancelled()
    await events.aclose()

    assert (tick.type, tick.data) == (EventType.STATS_UPDATED, {})
    assert heartbeat.type is EventType.HEARTBEAT


class TestStartupReconcilePasses:
    """The startup passes run first in their background loops, never before bind."""

    @staticmethod
    def _stop_at_first_sleep(order: list[str]):
        async def _sleep(_seconds: float) -> None:
            order.append("sleep")
            raise asyncio.CancelledError

        return _sleep

    async def test_session_loop_reconciles_before_its_first_sleep(self, monkeypatch) -> None:
        order: list[str] = []
        service = MagicMock()
        service.reconcile_active_sessions = AsyncMock(
            side_effect=lambda: order.append("reconcile") or 0
        )
        monkeypatch.setattr("volundr.main.asyncio.sleep", self._stop_at_first_sleep(order))

        await _reconcile_active_loop(service, interval_seconds=60)

        assert order == ["reconcile", "sleep"]

    async def test_session_loop_runs_one_pass_when_periodic_reconcile_is_off(
        self, monkeypatch
    ) -> None:
        order: list[str] = []
        service = MagicMock()
        service.reconcile_active_sessions = AsyncMock(
            side_effect=lambda: order.append("reconcile") or 0
        )
        monkeypatch.setattr("volundr.main.asyncio.sleep", self._stop_at_first_sleep(order))

        await _reconcile_active_loop(service, interval_seconds=60, periodic=False)

        assert order == ["reconcile"]

    async def test_resident_loop_converges_before_its_first_sleep(self, monkeypatch) -> None:
        order: list[str] = []
        service = MagicMock()
        service.reconcile_all = AsyncMock(side_effect=lambda: order.append("reconcile"))
        flock = MagicMock(sync=AsyncMock(side_effect=lambda: order.append("flock")))
        monkeypatch.setattr("volundr.main.asyncio.sleep", self._stop_at_first_sleep(order))

        await _reconcile_resident_runtimes_loop(service, interval_seconds=10.0, flock_adapter=flock)

        assert order == ["reconcile", "flock", "sleep"]

    async def test_resident_loop_failure_is_logged_and_retried_next_interval(
        self, monkeypatch, caplog
    ) -> None:
        order: list[str] = []
        service = MagicMock()
        service.reconcile_all = AsyncMock(side_effect=RuntimeError("openshell unavailable"))
        monkeypatch.setattr("volundr.main.asyncio.sleep", self._stop_at_first_sleep(order))

        await _reconcile_resident_runtimes_loop(service, interval_seconds=10.0)

        assert order == ["sleep"]
        assert "Resident runtime reconcile iteration failed" in caplog.text


class GuestTokens:
    """A ServiceAccount token issuer for lifespan wiring tests; never called."""

    def __new__(cls, **_ports):
        from volundr.domain.service_account_tokens import ServiceAccountTokenPort

        class _Tokens(ServiceAccountTokenPort):
            async def issue(self, service_account, *, audience, expiration_seconds):
                raise AssertionError("not issued in wiring tests")

        return _Tokens()
