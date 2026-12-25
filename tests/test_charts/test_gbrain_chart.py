"""Render real gbrain workloads, including failure cases for unsafe combinations."""

import subprocess
from pathlib import Path

import pytest
import yaml

CHART = Path(__file__).resolve().parents[2] / "charts" / "gbrain"


def render(*extra: str):
    return subprocess.run(
        [
            "helm",
            "template",
            "brain",
            str(CHART),
            "--set",
            "image.repository=test/gbrain",
            "--set",
            "existingSecret=brain-credentials",
            *extra,
        ],
        capture_output=True,
        text=True,
    )


def test_persistent_server_and_secret_reference():
    result = render()
    assert result.returncode == 0, result.stderr
    docs = {d["kind"]: d for d in yaml.safe_load_all(result.stdout)}
    pod = docs["Deployment"]["spec"]["template"]["spec"]
    assert docs["Deployment"]["spec"]["strategy"]["type"] == "Recreate"
    assert (
        docs["PersistentVolumeClaim"]["metadata"]["annotations"]["helm.sh/resource-policy"]
        == "keep"
    )
    env = {item["name"]: item for item in pod["containers"][0]["env"]}
    assert (
        env["GBRAIN_ADMIN_BOOTSTRAP_TOKEN"]["valueFrom"]["secretKeyRef"]["key"]
        == "GBRAIN_ADMIN_BOOTSTRAP_TOKEN"
    )
    assert env["GBRAIN_OAUTH_TOKEN_RATE_LIMIT_MAX"]["value"] == "100000"
    assert env["GBRAIN_OAUTH_TOKEN_RATE_LIMIT_WINDOW_MS"]["value"] == "900000"
    assert "CronJob" not in docs
    assert "--no-embedding" in docs["ConfigMap"]["data"]["start.sh"]


def test_restarts_keep_the_client_secret_journal_private():
    """gbrain refuses a delivery file that is not 0600; recovering a secret needs one."""
    result = render()
    assert result.returncode == 0, result.stderr
    docs = {d["kind"]: d for d in yaml.safe_load_all(result.stdout)}
    pod = docs["Deployment"]["spec"]["template"]["spec"]
    assert pod["securityContext"]["fsGroupChangePolicy"] == "OnRootMismatch"
    start = docs["ConfigMap"]["data"]["start.sh"]
    repair = "find /data/.gbrain/credential-deliveries -type f -name '*.json' -exec chmod 600 {} +"
    assert repair in start
    assert start.index(repair) < start.index("exec gbrain serve")


def test_postgres_maintenance_has_no_access_to_live_pglite_files():
    result = render("--set", "engine=postgres", "--set", "dream.enabled=true")
    assert result.returncode == 0, result.stderr
    docs = {d["kind"]: d for d in yaml.safe_load_all(result.stdout)}
    job = docs["CronJob"]["spec"]
    assert job["concurrencyPolicy"] == "Forbid"
    pod = job["jobTemplate"]["spec"]["template"]["spec"]
    assert all("persistentVolumeClaim" not in volume for volume in pod["volumes"])
    assert "--phase" in pod["containers"][0]["args"][0]
    assert "GBRAIN_DATABASE_URL" in docs["ConfigMap"]["data"]["start.sh"]


@pytest.mark.parametrize(
    "args, message",
    [
        (["--set", "dream.enabled=true"], "Scheduled dreams require engine=postgres"),
        (["--set", "postgres.enabled=true"], "postgres.enabled requires engine=postgres"),
        (["--set", "engine=invalid"], "engine must be pglite or postgres"),
        (["--set", "embedding.enabled=true"], "embedding.model is required"),
    ],
)
def test_invalid_configuration_fails(args, message):
    result = render(*args)
    assert result.returncode != 0
    assert message in result.stderr


def test_native_dream_jobs_are_separate_from_service():
    result = render(
        "--set",
        "engine=postgres",
        "--set",
        "dream.enabled=true",
    )
    assert result.returncode == 0, result.stderr
    docs = list(yaml.safe_load_all(result.stdout))
    deployment = next(d for d in docs if d["kind"] == "Deployment")
    pod = deployment["spec"]["template"]["spec"]
    assert [c["name"] for c in pod["containers"]] == ["gbrain"]
    config = next(d for d in docs if d["kind"] == "ConfigMap" and "start.sh" in d["data"])
    assert "--non-interactive" in config["data"]["start.sh"]
    dream = next(d for d in docs if d["kind"] == "CronJob")
    labels = dream["spec"]["jobTemplate"]["spec"]["template"]["metadata"]["labels"]
    assert labels["app.kubernetes.io/component"] == "dream"
    assert "app.kubernetes.io/name" not in labels  # Never selected by the HTTP service.


def test_managed_postgres_uses_operator_credentials_and_configured_storage():
    result = render(
        "--set",
        "engine=postgres",
        "--set",
        "postgres.enabled=true",
        "--set",
        "existingSecret=",
        "--set",
        "dream.enabled=true",
        "--set",
        "postgres.storageClass=harvester-data",
        "--set",
        "persistence.storageClass=harvester-data",
    )
    assert result.returncode == 0, result.stderr
    docs = {d["kind"]: d for d in yaml.safe_load_all(result.stdout)}
    db = docs["Cluster"]["spec"]
    assert db["storage"] == {"storageClass": "harvester-data", "size": "5Gi"}
    assert db["managed"]["roles"] == [{"name": "gbrain", "login": True, "bypassrls": True}]
    assert "secret" not in db["bootstrap"]["initdb"]
    assert docs["PersistentVolumeClaim"]["spec"]["storageClassName"] == "harvester-data"
    assert docs["Secret"]["metadata"]["name"] == "brain-gbrain-admin"
    containers = [
        docs["Deployment"]["spec"]["template"]["spec"]["containers"][0],
        docs["CronJob"]["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0],
    ]
    for container in containers:
        env = next(e for e in container["env"] if e["name"] == "GBRAIN_DATABASE_URL")
        assert env["valueFrom"]["secretKeyRef"] == {"name": "brain-gbrain-db-app", "key": "uri"}


# Mímir has no default store, so its chart refuses to render without one.
_BACKEND_REQUIRED = {
    "mimir": (
        "--set",
        "config.backend.mcpUrl=http://gbrain:3131/mcp",
        "--set",
        "config.backend.apiTokenSecret.name=gbrain-token",
    )
}


@pytest.mark.parametrize("backend", ["mimir", "gbrain"])
def test_discovery_identity_keeps_instances_distinct_and_selectors_stable(backend):
    def workload(instance):
        result = subprocess.run(
            [
                "helm",
                "template",
                instance,
                str(CHART.parent / backend),
                "--namespace",
                "knowledge",
                "--set",
                "niuu.cluster=ymir",
                "--set",
                f"niuu.instanceId={instance}",
                *_BACKEND_REQUIRED.get(backend, ()),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        return next(d for d in yaml.safe_load_all(result.stdout) if d["kind"] == "Deployment")

    from observatory.entity_discovery import KubernetesDiscoveryAdapter

    discovery = KubernetesDiscoveryAdapter(cluster="ymir")
    ids = []
    for name in ("brain-one", "brain-two"):
        deployment = workload(name)
        for metadata in (deployment["metadata"], deployment["spec"]["template"]["metadata"]):
            assert metadata["labels"]["niuu.world/cluster"] == "ymir"
            assert metadata["labels"]["niuu.world/entity-id"] == name
        assert not any(
            key.startswith("niuu.world/") for key in deployment["spec"]["selector"]["matchLabels"]
        )
        entity = discovery._entity_from_k8s("deployment", deployment)
        assert entity.name == name
        ids.append(entity.id)
    assert ids[0] != ids[1]


def test_managed_database_discovery_relationship():
    result = render(
        "--namespace",
        "knowledge",
        "--set",
        "engine=postgres",
        "--set",
        "postgres.enabled=true",
        "--set",
        "niuu.cluster=ymir",
    )
    assert result.returncode == 0, result.stderr
    docs = {d["kind"]: d for d in yaml.safe_load_all(result.stdout)}
    from observatory.entity_discovery import KubernetesDiscoveryAdapter

    database = KubernetesDiscoveryAdapter(cluster="ymir")._entity_from_k8s(
        "pod",
        {
            "metadata": {
                "name": "brain-db-1",
                "namespace": "knowledge",
                "labels": docs["Cluster"]["spec"]["inheritedMetadata"]["labels"],
            }
        },
    )
    assert (
        docs["Deployment"]["metadata"]["annotations"]["observatory.niuu.world/uses"] == database.id
    )


def test_database_admin_bootstrap_is_isolated_from_application_credentials():
    result = render("--set", "engine=postgres", "--set", "postgres.enabled=true")
    assert result.returncode == 0, result.stderr
    docs = {d["kind"]: d for d in yaml.safe_load_all(result.stdout)}
    assert docs["Cluster"]["spec"]["enableSuperuserAccess"] is True
    job = docs["Job"]["spec"]["template"]["spec"]
    assert job["automountServiceAccountToken"] is False
    assert job["containers"][0]["command"] == ["psql", "-X", "-v", "ON_ERROR_STOP=1", "-c"]
    assert "CREATE EVENT TRIGGER auto_rls_on_create_table" in job["containers"][0]["args"][0]
    assert (
        "ALTER FUNCTION public.auto_enable_rls() OWNER TO gbrain" in job["containers"][0]["args"][0]
    )
    assert "db-superuser" in yaml.safe_dump(job)
    assert "db-superuser" not in yaml.safe_dump(docs["Deployment"])
    assert "Job" not in {d["kind"] for d in yaml.safe_load_all(render().stdout)}


def test_connection_bootstrap_uses_native_scoped_token_and_one_secret():
    import yaml

    result = render("--set", "connection.enabled=true")
    assert result.returncode == 0, result.stderr
    manifests = list(yaml.safe_load_all(result.stdout))
    role = next(d for d in manifests if d and d.get("kind") == "Role")
    assert role["rules"] == [
        {
            "apiGroups": [""],
            "resources": ["secrets"],
            "resourceNames": ["brain-gbrain-connection"],
            "verbs": ["get", "update"],
        }
    ]
    config = next(d for d in manifests if d and d.get("kind") == "ConfigMap")["data"]
    assert '"--scopes", "read,write"' in config["connection.ts"]
    assert "tls: {ca:" in config["connection.ts"]
    assert "bun /etc/gbrain/connection.ts" in config["start.sh"]
    pod = next(d for d in manifests if d and d.get("kind") == "Deployment")["spec"]["template"][
        "spec"
    ]
    assert pod["serviceAccountName"] == "brain-gbrain-connection"
    assert pod["automountServiceAccountToken"] is False


def test_a_large_token_limit_reaches_gbrain_as_an_integer():
    """gbrain reads "1e+06" as 1, so the number must not be rendered as a float."""
    result = render("--set-json", "oauthTokenRateLimit.max=5000000")
    assert result.returncode == 0, result.stderr
    docs = {d["kind"]: d for d in yaml.safe_load_all(result.stdout)}
    env = docs["Deployment"]["spec"]["template"]["spec"]["containers"][0]["env"]
    values = {item["name"]: item.get("value") for item in env}
    assert values["GBRAIN_OAUTH_TOKEN_RATE_LIMIT_MAX"] == "5000000"


@pytest.mark.parametrize("setting", ["max", "windowMs"])
def test_a_token_limit_gbrain_would_ignore_is_refused(setting):
    """gbrain silently uses its own default for anything that is not positive."""
    result = render("--set", f"oauthTokenRateLimit.{setting}=0")
    assert result.returncode != 0
    assert setting in result.stderr
