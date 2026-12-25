"""Dynamic OpenBao secret injection via the official OpenBao agent injector.

This adapter creates session-scoped Kubernetes service accounts plus
session-scoped JWT roles in OpenBao on demand. The pod itself is annotated
for the OpenBao injector, and a per-session ConfigMap provides the agent HCL
used to render credentials into the pod at startup.

The resulting flow is:
1. Volundr stores credentials in OpenBao KV v2 under
   ``<mount>/data/users/{user_id}/{credential_name}``.
2. When a session starts, Volundr creates a dedicated ServiceAccount and
   session-specific JWT role bound to that account with read-only access to
   the exact mapped credential paths.
3. Volundr creates a ConfigMap with OpenBao Agent config that renders the
   requested credential fields to env/file destinations.
4. The OpenBao injector mutates the session pod and runs the init agent.
5. On cleanup, the session role, policy, ConfigMap, and ServiceAccount are deleted.
"""

from __future__ import annotations

import json
import logging
import posixpath
import re
import shlex
import textwrap

from niuu.domain.oauth_credentials import oauth_credential_name
from volundr.adapters.outbound.openbao import (
    OpenBaoAdminClient,
    OpenBaoAdminConfig,
    OpenBaoJWTAuthRole,
)
from volundr.domain.models import CredentialMapping, PodSpecAdditions
from volundr.domain.ports import SecretInjectionPort

logger = logging.getLogger(__name__)

_SECRETS_DIR = "/run/secrets"
_ENV_FILE_PATH = f"{_SECRETS_DIR}/env.sh"
#: Integration file mounts name the session home by its container path. The agent
#: cannot render there in a pod: its root file system is read-only, the home volume is
#: not at that path, and a folder it made would belong to its own user, leaving the
#: session unable to write beside the file. Such files render under ``_HOME_FILES_DIR``
#: instead, and ``skuld.session_secrets`` copies them into the session's ``$HOME`` at boot.
_SESSION_HOME = "/home/skuld"
_HOME_FILES_DIR = f"{_SECRETS_DIR}/home"
#: Where the agent's JWT auth reads the pod's ServiceAccount token, and where the
#: injector looks for a ServiceAccount token mount to give the agent containers.
_SERVICE_ACCOUNT_TOKEN_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
#: The projected token a resident workload gets for the agent: its own ServiceAccount
#: does not automount one.
_WORKLOAD_TOKEN_VOLUME = "openbao-agent-sa-token"
#: The shortest projected ServiceAccount token Kubernetes issues.
_MIN_PROJECTED_TOKEN_SECONDS = 600

#: Names for the agent containers and volumes a VM session runs in place of the injector.
_GUEST_SECRETS_VOLUME = "openbao-secrets"
_GUEST_AGENT_HOME_VOLUME = "openbao-agent-home"
_GUEST_AGENT_HOME = "/home/vault"
_GUEST_AGENT_CONFIG_PATH = f"{_GUEST_AGENT_HOME}/config.hcl"
_GUEST_AGENT_CONFIG_ENV = "BAO_AGENT_CONFIG"
_GUEST_INIT_CONTAINER = "openbao-agent-init"
_GUEST_SIDECAR_CONTAINER = "openbao-agent"

_ANNOTATION_PREFIX = "vault.hashicorp.com"
_INJECT_ANNOTATION = f"{_ANNOTATION_PREFIX}/agent-inject"
_INIT_FIRST_ANNOTATION = f"{_ANNOTATION_PREFIX}/agent-init-first"
_PRE_POPULATE_ANNOTATION = f"{_ANNOTATION_PREFIX}/agent-pre-populate"
_PRE_POPULATE_ONLY_ANNOTATION = f"{_ANNOTATION_PREFIX}/agent-pre-populate-only"
_CONFIG_MAP_ANNOTATION = f"{_ANNOTATION_PREFIX}/agent-configmap"
_SECRET_VOLUME_PATH_ANNOTATION = f"{_ANNOTATION_PREFIX}/secret-volume-path"
_AUTH_TYPE_ANNOTATION = f"{_ANNOTATION_PREFIX}/auth-type"
_AUTH_PATH_ANNOTATION = f"{_ANNOTATION_PREFIX}/auth-path"
_ROLE_ANNOTATION = f"{_ANNOTATION_PREFIX}/role"
_COPY_VOLUME_MOUNTS_ANNOTATION = f"{_ANNOTATION_PREFIX}/agent-copy-volume-mounts"
_INJECT_CONTAINERS_ANNOTATION = f"{_ANNOTATION_PREFIX}/agent-inject-containers"
_OPENBAO_NAMESPACE_ANNOTATION = f"{_ANNOTATION_PREFIX}/namespace"
_AGENT_IMAGE_ANNOTATION = f"{_ANNOTATION_PREFIX}/agent-image"


def _rendered_destination(target: str) -> str:
    """Where the agent renders ``target``: files for the session home go to ``_HOME_FILES_DIR``."""
    normalized = posixpath.normpath(target)
    if normalized.startswith(f"{_SESSION_HOME}/"):
        return _HOME_FILES_DIR + normalized[len(_SESSION_HOME) :]
    return target


class OpenBaoAgentInjectionAdapter(SecretInjectionPort):
    """Session-scoped OpenBao injection adapter using the upstream injector."""

    def __init__(
        self,
        *,
        openbao_url: str = "https://openbao.example.com",
        namespace: str = "skuld",
        openbao_namespace: str = "",
        mount_path: str = "volundr",
        auth_path: str = "jwt",
        audience: str = "https://kubernetes.default.svc.cluster.local",
        auth_method: str = "token",
        token: str = "",
        approle_mount_path: str = "auth/approle",
        role_id: str = "",
        secret_id: str = "",
        jwt_mount_path: str = "",
        jwt_role: str = "",
        jwt_token_file: str = "/var/run/secrets/kubernetes.io/serviceaccount/token",
        agent_image: str = "",
        service_account_prefix: str = "openbao-session",
        configmap_prefix: str = "openbao-agent",
        copy_volume_mounts_from: str = "skuld",
        inject_containers: str = "skuld,devrunner",
        role_ttl: str = "1h",
        oauth_mount_path: str = "",
        refresh_interval_seconds: int = 30,
        workload_token_expiration_seconds: int = 3600,
        guest_agent_image: str = "",
        guest_agent_binary: str = "bao",
        guest_agent_user: int = 100,
        guest_agent_group: int = 1000,
        **_extra: object,
    ) -> None:
        self._openbao_url = openbao_url.rstrip("/")
        self._namespace = namespace
        self._openbao_namespace = openbao_namespace.strip("/")
        self._mount_path = mount_path.strip("/")
        self._auth_path = auth_path.strip("/")
        self._audience = audience
        self._agent_image = agent_image
        self._service_account_prefix = service_account_prefix
        self._configmap_prefix = configmap_prefix
        self._copy_volume_mounts_from = copy_volume_mounts_from
        self._inject_containers = inject_containers
        self._role_ttl = role_ttl
        if oauth_mount_path and not re.fullmatch(
            r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*", oauth_mount_path
        ):
            raise ValueError("oauth_mount_path must be a literal OpenBao mount path")
        if refresh_interval_seconds <= 0:
            raise ValueError("refresh_interval_seconds must be positive")
        if workload_token_expiration_seconds < _MIN_PROJECTED_TOKEN_SECONDS:
            raise ValueError(
                "workload_token_expiration_seconds must be at least "
                f"{_MIN_PROJECTED_TOKEN_SECONDS}, the shortest token Kubernetes projects"
            )
        if not guest_agent_binary:
            raise ValueError("guest_agent_binary must name the OpenBao agent executable")
        if guest_agent_user < 0 or guest_agent_group < 0:
            raise ValueError("guest_agent_user and guest_agent_group must not be negative")
        self._workload_token_expiration = workload_token_expiration_seconds
        # VM sessions run the agent as plain containers; the injector's own defaults
        # (uid 100, gid 1000) match the official image's vault user.
        self._guest_agent_image = guest_agent_image
        self._guest_agent_binary = guest_agent_binary
        self._guest_agent_user = guest_agent_user
        self._guest_agent_group = guest_agent_group
        self._oauth_mount = oauth_mount_path
        self._refresh_interval = refresh_interval_seconds
        self._admin = OpenBaoAdminClient(
            OpenBaoAdminConfig(
                url=self._openbao_url,
                token=token,
                namespace=self._openbao_namespace,
                auth_method=auth_method,
                approle_mount_path=approle_mount_path,
                role_id=role_id,
                secret_id=secret_id,
                # Default to the backend the session roles live on, so the pod
                # can prove its own identity with its projected SA token.
                jwt_mount_path=jwt_mount_path or f"auth/{self._auth_path}",
                jwt_role=jwt_role,
                jwt_token_file=jwt_token_file,
            )
        )

    @property
    def supports_managed_oauth(self) -> bool:
        return bool(self._oauth_mount)

    @property
    def injects_per_pod(self) -> bool:
        # The injector mutates the pod from its annotations and the pod runs as the
        # session's ServiceAccount: one injection per pod, the unit root's for a unit.
        return True

    @property
    def supports_guest_agents(self) -> bool:
        return True

    async def guest_agent_pod_spec_additions(
        self,
        user_id: str,
        session_id: str,
        credential_mappings: list[CredentialMapping],
    ) -> PodSpecAdditions:
        """Describe the OpenBao agent as containers a VM runtime runs on the guest.

        A VM has no injector. The init container renders every secret into the shared
        ``/run/secrets`` volume before the session starts; with managed OAuth a sidecar
        keeps the agent running so tokens are re-rendered. The OpenBao token sink lives
        in the agent's own home volume, so the session never sees the OpenBao token.
        """
        if not self._guest_agent_image:
            raise ValueError(
                "guest_agent_image is required for VM sessions: set it on the OpenBao "
                "secret injection adapter to an image that ships the OpenBao agent"
            )
        for mapping in credential_mappings:
            for destination in mapping.file_mappings:
                self._require_guest_destination(_rendered_destination(destination))

        role_name = self._role_name(session_id)
        configs = self._build_configmap_data(
            user_id=user_id,
            credential_mappings=credential_mappings,
            role_name=role_name,
        )
        init_container = self._guest_agent_container(
            _GUEST_INIT_CONTAINER, configs["config-init.hcl"]
        )
        extra_containers = (
            (self._guest_agent_container(_GUEST_SIDECAR_CONTAINER, configs["config.hcl"]),)
            if self._oauth_mount
            else ()
        )
        return PodSpecAdditions(
            service_account=self._service_account_name(session_id),
            volumes=(
                {"name": _GUEST_SECRETS_VOLUME, "emptyDir": {}},
                {"name": _GUEST_AGENT_HOME_VOLUME, "emptyDir": {}},
                {
                    "name": _WORKLOAD_TOKEN_VOLUME,
                    "projected": {
                        "sources": [
                            {
                                "serviceAccountToken": {
                                    "path": "token",
                                    "audience": self._audience,
                                    "expirationSeconds": self._workload_token_expiration,
                                }
                            }
                        ]
                    },
                },
            ),
            volume_mounts=(
                {"name": _GUEST_SECRETS_VOLUME, "mountPath": _SECRETS_DIR, "readOnly": True},
            ),
            init_containers=(init_container,),
            extra_containers=extra_containers,
        )

    @staticmethod
    def _require_guest_destination(destination: str) -> None:
        normalized = posixpath.normpath(destination)
        if posixpath.isabs(destination) and normalized.startswith(f"{_SECRETS_DIR}/"):
            return
        raise ValueError(
            f"Secret destination {destination!r} is outside {_SECRETS_DIR}: "
            f"the OpenBao agent of VM sessions writes only under {_SECRETS_DIR}"
        )

    def _guest_agent_container(self, name: str, config_hcl: str) -> dict:
        binary = shlex.quote(self._guest_agent_binary)
        return {
            "name": name,
            "image": self._guest_agent_image,
            "command": [
                "/bin/sh",
                "-ec",
                f'printf "%s" "${_GUEST_AGENT_CONFIG_ENV}" > {_GUEST_AGENT_CONFIG_PATH}'
                f" && exec {binary} agent -config={_GUEST_AGENT_CONFIG_PATH}",
            ],
            "env": [{"name": _GUEST_AGENT_CONFIG_ENV, "value": config_hcl}],
            "volumeMounts": [
                {"name": _GUEST_SECRETS_VOLUME, "mountPath": _SECRETS_DIR},
                {"name": _GUEST_AGENT_HOME_VOLUME, "mountPath": _GUEST_AGENT_HOME},
                {
                    "name": _WORKLOAD_TOKEN_VOLUME,
                    "mountPath": _SERVICE_ACCOUNT_TOKEN_DIR,
                    "readOnly": True,
                },
            ],
            "securityContext": {
                "runAsUser": self._guest_agent_user,
                "runAsGroup": self._guest_agent_group,
            },
        }

    async def pod_spec_additions(
        self,
        user_id: str,
        session_id: str,
    ) -> PodSpecAdditions:
        return PodSpecAdditions(
            annotations=self._injection_annotations(
                role_name=self._role_name(session_id),
                configmap_name=self._configmap_name(session_id),
                inject_containers=self._inject_containers,
                pre_populate_only=not self._oauth_mount,
            ),
            service_account=self._service_account_name(session_id),
        )

    def _injection_annotations(
        self,
        *,
        role_name: str,
        configmap_name: str,
        inject_containers: str,
        pre_populate_only: bool,
    ) -> dict[str, str]:
        annotations = {
            _INJECT_ANNOTATION: "true",
            _INIT_FIRST_ANNOTATION: "true",
            _PRE_POPULATE_ANNOTATION: "true",
            _PRE_POPULATE_ONLY_ANNOTATION: "true" if pre_populate_only else "false",
            _CONFIG_MAP_ANNOTATION: configmap_name,
            _SECRET_VOLUME_PATH_ANNOTATION: "/run/secrets",
            _AUTH_TYPE_ANNOTATION: "jwt",
            _AUTH_PATH_ANNOTATION: self._auth_mount_path(),
            _ROLE_ANNOTATION: role_name,
        }
        if self._copy_volume_mounts_from:
            annotations[_COPY_VOLUME_MOUNTS_ANNOTATION] = self._copy_volume_mounts_from
        if inject_containers:
            annotations[_INJECT_CONTAINERS_ANNOTATION] = inject_containers
        if self._openbao_namespace:
            annotations[_OPENBAO_NAMESPACE_ANNOTATION] = self._openbao_namespace
        if self._agent_image:
            annotations[_AGENT_IMAGE_ANNOTATION] = self._agent_image
        return annotations

    @property
    def supports_workloads(self) -> bool:
        return True

    async def workload_pod_spec_additions(
        self,
        user_id: str,
        credential_mappings: list[CredentialMapping],
        *,
        workload_id: str,
        service_account_name: str,
        inject_containers: str,
        tenant_id: str | None = None,
    ) -> PodSpecAdditions:
        if not credential_mappings:
            raise ValueError("A workload credential injection needs at least one credential")
        if not service_account_name:
            raise ValueError("A workload credential injection needs the workload's service account")
        if any(mapping.oauth_tenant_id for mapping in credential_mappings):
            raise ValueError("Resident workloads take static credentials only, not managed OAuth")
        role_name = self._workload_role_name(workload_id)
        configmap_name = self._workload_configmap_name(workload_id)
        await self._admin.ensure_policy(
            role_name, self._session_policy(user_id, credential_mappings)
        )
        await self._admin.ensure_jwt_role(
            OpenBaoJWTAuthRole(
                name=role_name,
                auth_path=self._auth_path,
                bound_audiences=(self._audience,),
                bound_subject=self._admin.service_account_subject(
                    self._namespace, service_account_name
                ),
                policies=(role_name,),
                ttl=self._role_ttl,
            )
        )
        config_hcl = self._build_agent_config_hcl(
            user_id=user_id, credential_mappings=credential_mappings, role_name=role_name
        )
        await self._create_or_update_configmap(
            name=configmap_name,
            data={"config.hcl": config_hcl, "config-init.hcl": config_hcl},
            labels={
                "app.kubernetes.io/managed-by": "volundr",
                "volundr.niuu.io/workload-id": workload_id,
            },
            annotations={
                "volundr.niuu.io/openbao-role": role_name,
                "volundr.niuu.io/service-account": service_account_name,
                "volundr.niuu.io/user-id": user_id,
            },
        )
        return PodSpecAdditions(
            annotations=self._injection_annotations(
                role_name=role_name,
                configmap_name=configmap_name,
                inject_containers=inject_containers,
                pre_populate_only=True,
            ),
            # The agent proves the workload's identity with its ServiceAccount token,
            # bound to the audience the JWT role accepts. A workload's own SA mounts
            # none, and without one the injector refuses the pod.
            volumes=(
                {
                    "name": _WORKLOAD_TOKEN_VOLUME,
                    "projected": {
                        "sources": [
                            {
                                "serviceAccountToken": {
                                    "path": "token",
                                    "audience": self._audience,
                                    "expirationSeconds": self._workload_token_expiration,
                                }
                            }
                        ]
                    },
                },
            ),
            volume_mounts=(
                {
                    "name": _WORKLOAD_TOKEN_VOLUME,
                    "mountPath": _SERVICE_ACCOUNT_TOKEN_DIR,
                    "readOnly": True,
                },
            ),
        )

    async def cleanup_workload(self, workload_id: str) -> None:
        role_name = self._workload_role_name(workload_id)
        await self._admin.delete_jwt_role(role_name, auth_path=self._auth_path)
        await self._admin.delete_policy(role_name)
        await self._delete_configmap(self._workload_configmap_name(workload_id))

    def _workload_role_name(self, workload_id: str) -> str:
        return f"{self._mount_path}-workload-{self._sanitize_name(workload_id)[:32]}"

    def _workload_configmap_name(self, workload_id: str) -> str:
        return self._k8s_name(self._configmap_prefix, f"workload-{workload_id}")

    async def ensure_secret_provider_class(
        self,
        user_id: str,
        credential_mappings: list[CredentialMapping],
        session_id: str | None = None,
        tenant_id: str | None = None,
    ) -> None:
        if not credential_mappings or not session_id:
            return

        for mapping in credential_mappings:
            if mapping.oauth_tenant_id and mapping.oauth_tenant_id != tenant_id:
                raise ValueError("OAuth credential tenant differs from session tenant")
        service_account_name = self._service_account_name(session_id)
        role_name = self._role_name(session_id)
        policy_name = role_name
        policy = self._session_policy(user_id, credential_mappings)

        await self._ensure_service_account(service_account_name, session_id, user_id)
        await self._admin.ensure_policy(policy_name, policy)
        await self._admin.ensure_jwt_role(
            OpenBaoJWTAuthRole(
                name=role_name,
                auth_path=self._auth_path,
                bound_audiences=(self._audience,),
                bound_subject=self._admin.service_account_subject(
                    self._namespace, service_account_name
                ),
                policies=(policy_name,),
                ttl=self._role_ttl,
            )
        )
        await self._create_or_update_configmap(
            name=self._configmap_name(session_id),
            data=self._build_configmap_data(
                user_id=user_id,
                credential_mappings=credential_mappings,
                role_name=role_name,
            ),
            labels={
                "app.kubernetes.io/managed-by": "volundr",
                "volundr.niuu.io/session-id": session_id,
            },
            annotations={
                "volundr.niuu.io/openbao-role": role_name,
                "volundr.niuu.io/service-account": service_account_name,
                "volundr.niuu.io/user-id": user_id,
            },
        )

    async def provision_user(self, user_id: str) -> None:
        logger.debug("provision_user called for %s (no-op)", user_id)

    async def deprovision_user(self, user_id: str) -> None:
        logger.debug("deprovision_user called for %s (no-op)", user_id)

    async def cleanup_session(self, session_id: str) -> None:
        role_name = self._role_name(session_id)
        service_account_name = self._service_account_name(session_id)
        configmap_name = self._configmap_name(session_id)

        try:
            await self._admin.delete_jwt_role(role_name, auth_path=self._auth_path)
        except Exception:
            logger.warning("Failed to delete OpenBao role %s", role_name, exc_info=True)

        await self._admin.delete_policy(role_name)
        await self._delete_configmap(configmap_name)
        await self._delete_service_account(service_account_name)

    def _session_policy(self, user_id: str, mappings: list[CredentialMapping]) -> str:
        paths = sorted(
            {
                self._mapping_path(user_id, mapping)
                for mapping in mappings
                if mapping.env_mappings or mapping.file_mappings
            }
        )
        if any(any(char in path for char in ("*", "+", "${", "%{")) for path in paths):
            raise ValueError("Session credential paths must be literal OpenBao paths")
        return "\n".join(
            f'path {json.dumps(path)} {{\n  capabilities = ["read"]\n}}' for path in paths
        )

    def _configmap_name(self, session_id: str) -> str:
        return self._k8s_name(self._configmap_prefix, session_id)

    def _service_account_name(self, session_id: str) -> str:
        return self._k8s_name(self._service_account_prefix, session_id)

    def _role_name(self, session_id: str) -> str:
        suffix = self._sanitize_name(session_id)[:32]
        return f"{self._mount_path}-session-{suffix}"

    def _auth_mount_path(self) -> str:
        if self._auth_path.startswith("auth/"):
            return self._auth_path
        return f"auth/{self._auth_path}"

    def _credential_path(self, user_id: str, credential_name: str) -> str:
        return f"{self._mount_path}/data/users/{user_id}/{credential_name}"

    def _mapping_path(self, user_id: str, mapping: CredentialMapping) -> str:
        if not mapping.oauth_tenant_id:
            return self._credential_path(user_id, mapping.credential_name)
        if not self._oauth_mount:
            raise ValueError("Managed OAuth credentials require oauth_mount_path on injection")
        key = oauth_credential_name(mapping.oauth_tenant_id, user_id, mapping.credential_name)
        return f"{self._oauth_mount}/creds/{key}"

    def _build_configmap_data(
        self,
        *,
        user_id: str,
        credential_mappings: list[CredentialMapping],
        role_name: str,
    ) -> dict[str, str]:
        config_hcl = self._build_agent_config_hcl(
            user_id=user_id,
            credential_mappings=credential_mappings,
            role_name=role_name,
        )
        return {
            "config.hcl": config_hcl.replace("exit_after_auth = true", "exit_after_auth = false")
            if self._oauth_mount
            else config_hcl,
            "config-init.hcl": config_hcl,
        }

    def _build_agent_config_hcl(
        self,
        *,
        user_id: str,
        credential_mappings: list[CredentialMapping],
        role_name: str,
    ) -> str:
        lines = [
            "exit_after_auth = true",
            "",
            "vault {",
            f'  address = "{self._openbao_url}"',
            "}",
            "",
            "auto_auth {",
            '  method "jwt" {',
            f'    mount_path = "{self._auth_mount_path()}"',
            "    config = {",
            f'      path = "{_SERVICE_ACCOUNT_TOKEN_DIR}/token"',
            f'      role = "{role_name}"',
            "      remove_jwt_after_reading = false",
            "    }",
            "  }",
            "",
            '  sink "file" {',
            "    config = {",
            '      path = "/home/vault/.vault-token"',
            "    }",
            "  }",
            "}",
        ]
        if self._openbao_namespace:
            lines[4:4] = [
                f'  namespace = "{self._openbao_namespace}"',
            ]

        if self._oauth_mount:
            lines.extend(
                [
                    "",
                    "template_config {",
                    f'  static_secret_render_interval = "{self._refresh_interval}s"',
                    "  exit_on_retry_failure = true",
                    "}",
                ]
            )
        templates = self._build_template_blocks(user_id, credential_mappings)
        if templates:
            lines.append("")
            lines.extend(templates)

        return "\n".join(lines) + "\n"

    def _build_template_blocks(
        self,
        user_id: str,
        credential_mappings: list[CredentialMapping],
    ) -> list[str]:
        blocks: list[str] = []
        env_lines: list[str] = []

        for mapping in credential_mappings:
            secret_path = self._mapping_path(user_id, mapping)
            data_path = ".Data" if mapping.oauth_tenant_id else ".Data.data"
            fields = (
                {mapping.oauth_token_field: "access_token", "expires_at": "expire_time"}
                if mapping.oauth_tenant_id
                else {}
            )
            if mapping.oauth_tenant_id:
                requested = set(mapping.env_mappings.values()) | set(mapping.file_mappings.values())
                if requested - fields.keys():
                    raise ValueError("OAuth injection may expose only access token and expiry")

            for env_var, field_name in mapping.env_mappings.items():
                field_name = fields.get(field_name, field_name)
                env_lines.extend(
                    [
                        f'{{{{ with secret "{secret_path}" }}}}',
                        f"export {env_var}='{{{{ index {data_path} \"{field_name}\" }}}}'",
                        "{{ end }}",
                    ]
                )

            for target_path, field_name in mapping.file_mappings.items():
                field_name = fields.get(field_name, field_name)
                value = f'{{{{ index {data_path} "{field_name}" }}}}'
                if target_path in mapping.oauth_token_documents:
                    # One atomic template write keeps the token and its expiry together.
                    value = (
                        '{"access_token":{{ index .Data "access_token" | toJSON }},'
                        '"expires_at":{{ with index .Data "expire_time" }}'
                        "{{ . | toJSON }}{{ else }}null{{ end }}}"
                    )
                blocks.append(
                    self._template_block(
                        destination=_rendered_destination(target_path),
                        content="\n".join(
                            [
                                f'{{{{- with secret "{secret_path}" -}}}}',
                                value,
                                "{{- end -}}",
                            ]
                        ),
                    )
                )

        if env_lines:
            blocks.insert(
                0,
                self._template_block(
                    destination=_ENV_FILE_PATH,
                    content="\n".join(env_lines) + "\n",
                ),
            )

        return blocks

    @staticmethod
    def _template_block(destination: str, content: str) -> str:
        return textwrap.dedent(
            f"""\
            template {{
              destination = "{destination}"
              perms = "0640"
              error_on_missing_key = true
              contents = <<EOT
            {content}
            EOT
            }}
            """
        ).rstrip()

    async def _ensure_service_account(
        self,
        name: str,
        session_id: str,
        user_id: str,
    ) -> None:
        from kubernetes_asyncio import client

        api_client, core_api = await self._core_api()
        body = client.V1ServiceAccount(
            metadata=client.V1ObjectMeta(
                name=name,
                namespace=self._namespace,
                labels={
                    "app.kubernetes.io/managed-by": "volundr",
                    "volundr.niuu.io/session-id": session_id,
                },
                annotations={
                    "volundr.niuu.io/user-id": user_id,
                },
            )
        )
        try:
            await core_api.create_namespaced_service_account(self._namespace, body)
        except Exception as exc:
            if "409" in str(exc) or "AlreadyExists" in str(exc):
                await core_api.replace_namespaced_service_account(name, self._namespace, body)
            else:
                raise
        finally:
            await api_client.close()

    async def _create_or_update_configmap(
        self,
        *,
        name: str,
        data: dict[str, str],
        labels: dict[str, str],
        annotations: dict[str, str] | None = None,
    ) -> None:
        from kubernetes_asyncio import client

        api_client, core_api = await self._core_api()
        body = client.V1ConfigMap(
            metadata=client.V1ObjectMeta(
                name=name,
                namespace=self._namespace,
                labels=labels,
                annotations=annotations,
            ),
            data=data,
        )
        try:
            await core_api.create_namespaced_config_map(self._namespace, body)
        except Exception as exc:
            if "409" in str(exc) or "AlreadyExists" in str(exc):
                await core_api.replace_namespaced_config_map(name, self._namespace, body)
            else:
                raise
        finally:
            await api_client.close()

    async def _delete_configmap(self, name: str) -> None:
        api_client, core_api = await self._core_api()
        try:
            await core_api.delete_namespaced_config_map(name=name, namespace=self._namespace)
        except Exception as exc:
            if "404" not in str(exc) and "NotFound" not in str(exc):
                logger.warning("Failed to delete ConfigMap %s", name, exc_info=True)
        finally:
            await api_client.close()

    async def _delete_service_account(self, name: str) -> None:
        api_client, core_api = await self._core_api()
        try:
            await core_api.delete_namespaced_service_account(name=name, namespace=self._namespace)
        except Exception as exc:
            if "404" not in str(exc) and "NotFound" not in str(exc):
                logger.warning("Failed to delete ServiceAccount %s", name, exc_info=True)
        finally:
            await api_client.close()

    async def _core_api(self):
        from kubernetes_asyncio import client, config

        try:
            config.load_incluster_config()
        except config.ConfigException:
            await config.load_kube_config()

        api_client = client.ApiClient()
        return api_client, client.CoreV1Api(api_client)

    @staticmethod
    def _sanitize_name(value: str) -> str:
        value = value.lower()
        value = re.sub(r"[^a-z0-9-]+", "-", value)
        value = re.sub(r"-{2,}", "-", value)
        return value.strip("-") or "session"

    def _k8s_name(self, prefix: str, raw_suffix: str) -> str:
        prefix_part = self._sanitize_name(prefix)[:20].rstrip("-")
        suffix_part = self._sanitize_name(raw_suffix)
        max_suffix = max(1, 63 - len(prefix_part) - 1)
        return f"{prefix_part}-{suffix_part[:max_suffix]}".strip("-")
