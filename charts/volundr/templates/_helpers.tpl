{{/*
Expand the name of the chart.
*/}}
{{- define "volundr.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
*/}}
{{- define "volundr.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "volundr.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Niuu deployment discovery labels.
*/}}
{{- define "volundr.niuuLabels" -}}
{{- $cluster := "unknown" -}}
{{- if and .Values.global .Values.global.niuu .Values.global.niuu.cluster -}}
{{- $cluster = .Values.global.niuu.cluster -}}
{{- else if and .Values.niuu .Values.niuu.cluster -}}
{{- $cluster = .Values.niuu.cluster -}}
{{- end -}}
niuu.world/cluster: {{ $cluster | quote }}
niuu.world/namespace: {{ .Release.Namespace | quote }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "volundr.labels" -}}
helm.sh/chart: {{ include "volundr.chart" . }}
{{ include "volundr.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
{{ include "volundr.niuuLabels" . }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/component: api
app.kubernetes.io/part-of: volundr
{{- end }}

{{/*
Common labels for a resource that belongs to a component other than the API.
A second `app.kubernetes.io/component` line after "volundr.labels" is a
duplicate mapping key: Helm keeps the last value, but strict YAML parsers
(Fleet's kustomize post-render) reject the manifest.
Usage: include "volundr.componentLabels" (dict "context" . "component" "x")
*/}}
{{- define "volundr.componentLabels" -}}
{{- $labels := include "volundr.labels" .context | fromYaml -}}
{{- $_ := set $labels "app.kubernetes.io/component" .component -}}
{{- toYaml $labels -}}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "volundr.selectorLabels" -}}
app.kubernetes.io/name: {{ include "volundr.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Sessions PVC name
*/}}
{{- define "volundr.sessionsPvcName" -}}
{{- printf "%s-sessions" (include "volundr.fullname" .) }}
{{- end }}

{{/*
Presented files PVC name (presentedFiles.persistence.existingClaim, else the chart's own)
*/}}
{{- define "volundr.presentedFilesPvcName" -}}
{{- .Values.presentedFiles.persistence.existingClaim | default (printf "%s-presented-files" (include "volundr.fullname" .)) }}
{{- end }}

{{/*
Namespace of the session pods that receive their Forge credential from a Secret
*/}}
{{- define "volundr.sessionCredentialNamespace" -}}
{{- .Values.sessionCredentialProjection.namespace | default ((.Values.podManager.kwargs).namespace) | default .Release.Namespace }}
{{- end }}

{{/*
Which signing key Forge's session credentials use, empty when it has none it can keep.
The workload-identity key is the one Envoy validates; otherwise Forge needs its own key
file (forgeMcp.session_tokens.signing_key_file) on a persistent volume the operator
mounts, because the root filesystem is read-only and a key lost with the pod would
invalidate every running broker's credential and certificate.
*/}}
{{- define "volundr.sessionTokenKey" -}}
{{- $tokens := get (.Values.forgeMcp | default dict) "session_tokens" | default dict -}}
{{- if and .Values.workloadIdentity.enabled .Values.workloadIdentity.signingKey.existingSecret -}}
workload-identity
{{- else if get $tokens "signing_key_file" -}}
key-file
{{- end -}}
{{- end }}

{{/*
"true" when Forge mints a scoped credential for each session launch
(forge_mcp.session_tokens.enabled): forgeMcp.session_tokens.enabled when set,
otherwise on exactly where a signing key is configured (see volundr.sessionTokenKey).
*/}}
{{- define "volundr.sessionTokensEnabled" -}}
{{- $tokens := get (.Values.forgeMcp | default dict) "session_tokens" | default dict -}}
{{- if hasKey $tokens "enabled" -}}
{{- if $tokens.enabled -}}true{{- end -}}
{{- else if include "volundr.sessionTokenKey" . -}}
true
{{- end -}}
{{- end }}

{{/*
Pod managers whose session pods get their Forge credential from a mounted Secret
(sessionCredentialProjection); every other pod manager either hands it to the broker
itself (delivers_forge_session_token) or has no session pod to mount it into.
*/}}
{{- define "volundr.projectionPodManagers" -}}
volundr.adapters.outbound.flux.FluxPodManager
volundr.adapters.outbound.direct_k8s_pod_manager.DirectK8sPodManager
{{- end }}

{{/*
"true" when each session's Forge credential is projected into its pod as a Secret:
sessionCredentialProjection.enabled when set, otherwise on wherever session credentials
are on and the pod manager needs the projection.
*/}}
{{- define "volundr.sessionCredentialProjectionEnabled" -}}
{{- $enabled := .Values.sessionCredentialProjection.enabled -}}
{{- if kindIs "invalid" $enabled -}}
{{- if and (include "volundr.sessionTokensEnabled" .) (has (include "volundr.podManagerAdapter" .) (splitList "\n" (include "volundr.projectionPodManagers" .))) -}}
true
{{- end -}}
{{- else if $enabled -}}
true
{{- end -}}
{{- end }}

{{/*
Namespace of the ServiceAccounts VM sessions run as (Forge requests their tokens there)
*/}}
{{- define "volundr.guestMetadataNamespace" -}}
{{- .Values.guestMetadata.serviceAccountNamespace | default ((.Values.podManager.kwargs).namespace) | default .Release.Namespace }}
{{- end }}

{{/*
Home PVC name
*/}}
{{- define "volundr.homePvcName" -}}
{{- printf "%s-home" (include "volundr.fullname" .) }}
{{- end }}

{{/*
Create the name of the service account to use
*/}}
{{- define "volundr.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "volundr.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
Return the proper image name (explicit local tag overrides global)
*/}}
{{- define "volundr.image" -}}
{{- $registryName := .Values.image.registry -}}
{{- $repositoryName := .Values.image.repository -}}
{{- $tag := .Values.image.tag -}}
{{- if and .Values.global .Values.global.image -}}
  {{- if .Values.global.image.registry -}}
    {{- $registryName = .Values.global.image.registry -}}
  {{- end -}}
  {{- if .Values.global.image.repository -}}
    {{- $repositoryName = .Values.global.image.repository -}}
  {{- end -}}
  {{- if and (not $tag) .Values.global.image.tag -}}
    {{- $tag = .Values.global.image.tag -}}
  {{- end -}}
{{- end -}}
{{- if not $tag -}}
  {{- $tag = .Chart.AppVersion -}}
{{- end -}}
{{- if $registryName }}
{{- printf "%s/%s:%s" $registryName $repositoryName $tag -}}
{{- else }}
{{- printf "%s:%s" $repositoryName $tag -}}
{{- end }}
{{- end }}

{{/*
Return image pull secrets (global, converts strings to objects)
*/}}
{{- define "volundr.imagePullSecrets" -}}
{{- $secrets := list -}}
{{- if and .Values.global .Values.global.imagePullSecrets -}}
  {{- $secrets = .Values.global.imagePullSecrets -}}
{{- end -}}
{{- if $secrets -}}
imagePullSecrets:
  {{- range $secrets }}
  - name: {{ . }}
  {{- end }}
{{- end -}}
{{- end }}

{{/*
Return the database secret name
*/}}
{{- define "volundr.databaseSecretName" -}}
{{- if .Values.database.existingSecret }}
{{- .Values.database.existingSecret }}
{{- else }}
{{- printf "%s-db" (include "volundr.fullname" .) }}
{{- end }}
{{- end }}

{{/*
Return the database host
*/}}
{{- define "volundr.databaseHost" -}}
{{- if .Values.database.external.enabled }}
{{- .Values.database.external.host }}
{{- else }}
{{- printf "%s-postgresql" .Release.Name }}
{{- end }}
{{- end }}

{{/*
Return the database port
*/}}
{{- define "volundr.databasePort" -}}
{{- if .Values.database.external.enabled }}
{{- .Values.database.external.port | default 5432 }}
{{- else }}
{{- 5432 }}
{{- end }}
{{- end }}

{{/*
Annotations for checksum/config - forces restart on config changes
*/}}
{{- define "volundr.checksumAnnotations" -}}
checksum/config: {{ include (print $.Template.BasePath "/configmap.yaml") . | sha256sum }}
{{- if .Values.hostConnect.enabled }}
checksum/host-connect: {{ include (print $.Template.BasePath "/host-connect-configmap.yaml") . | sha256sum }}
{{- end }}
{{- if .Values.envoy.enabled }}
checksum/envoy: {{ include (print $.Template.BasePath "/envoy-configmap.yaml") . | sha256sum }}
{{- if .Values.envoy.authorization.enabled }}
checksum/authz: {{ include (print $.Template.BasePath "/authz-configmap.yaml") . | sha256sum }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Web component fullname
*/}}
{{- define "volundr.web.fullname" -}}
{{- printf "%s-web" (include "volundr.fullname" .) }}
{{- end }}

{{/*
Web component labels
*/}}
{{- define "volundr.web.labels" -}}
helm.sh/chart: {{ include "volundr.chart" . }}
{{ include "volundr.web.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
{{ include "volundr.niuuLabels" . }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/component: web
app.kubernetes.io/part-of: volundr
{{- end }}

{{/*
Web component selector labels
*/}}
{{- define "volundr.web.selectorLabels" -}}
app.kubernetes.io/name: {{ include "volundr.name" . }}-web
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Web component image (explicit local tag overrides global)
*/}}
{{- define "volundr.web.image" -}}
{{- $registryName := .Values.web.image.registry -}}
{{- $repositoryName := .Values.web.image.repository -}}
{{- $tag := .Values.web.image.tag -}}
{{- if and .Values.global .Values.global.image -}}
  {{- if .Values.global.image.registry -}}
    {{- $registryName = .Values.global.image.registry -}}
  {{- end -}}
  {{- if and (not $tag) .Values.global.image.tag -}}
    {{- $tag = .Values.global.image.tag -}}
  {{- end -}}
{{- end -}}
{{- if not $tag -}}
  {{- $tag = .Chart.AppVersion -}}
{{- end -}}
{{- if $registryName }}
{{- printf "%s/%s:%s" $registryName $repositoryName $tag -}}
{{- else }}
{{- printf "%s:%s" $repositoryName $tag -}}
{{- end }}
{{- end }}

{{/*
Thumbnail renderer: name and labels. Its own app name, so the API's Service and
PodDisruptionBudget never select it.
*/}}
{{- define "volundr.thumbnails.fullname" -}}
{{- printf "%s-thumbnails" (include "volundr.fullname" . | trunc 52 | trimSuffix "-") }}
{{- end }}

{{- define "volundr.thumbnails.selectorLabels" -}}
app.kubernetes.io/name: {{ include "volundr.name" . }}-thumbnails
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "volundr.thumbnails.labels" -}}
helm.sh/chart: {{ include "volundr.chart" . }}
{{ include "volundr.thumbnails.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
{{ include "volundr.niuuLabels" . }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/component: thumbnails
app.kubernetes.io/part-of: volundr
{{- end }}

{{/*
Web Next component fullname
*/}}
{{- define "volundr.webNext.fullname" -}}
{{- printf "%s-web-next" (include "volundr.fullname" .) }}
{{- end }}

{{/*
Web Next component labels
*/}}
{{- define "volundr.webNext.labels" -}}
helm.sh/chart: {{ include "volundr.chart" . }}
{{ include "volundr.webNext.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
{{ include "volundr.niuuLabels" . }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/component: web-next
app.kubernetes.io/part-of: volundr
{{- end }}

{{/*
Web Next component selector labels
*/}}
{{- define "volundr.webNext.selectorLabels" -}}
app.kubernetes.io/name: {{ include "volundr.name" . }}-web-next
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Web Next component image (explicit local tag overrides global)
*/}}
{{- define "volundr.webNext.image" -}}
{{- $registryName := .Values.webNext.image.registry -}}
{{- $repositoryName := .Values.webNext.image.repository -}}
{{- $tag := .Values.webNext.image.tag -}}
{{- if and .Values.global .Values.global.image -}}
  {{- if .Values.global.image.registry -}}
    {{- $registryName = .Values.global.image.registry -}}
  {{- end -}}
  {{- if and (not $tag) .Values.global.image.tag -}}
    {{- $tag = .Values.global.image.tag -}}
  {{- end -}}
{{- end -}}
{{- if not $tag -}}
  {{- $tag = .Chart.AppVersion -}}
{{- end -}}
{{- if $registryName }}
{{- printf "%s/%s:%s" $registryName $repositoryName $tag -}}
{{- else }}
{{- printf "%s:%s" $repositoryName $tag -}}
{{- end }}
{{- end }}

{{/*
Return the domain (global overrides local)
*/}}
{{- define "volundr.domain" -}}
{{- if and .Values.global .Values.global.domain -}}
  {{- .Values.global.domain -}}
{{- else -}}
  {{- .Values.domain | default "example.com" -}}
{{- end -}}
{{- end }}

{{/*
Return the session gateway name (defaults to fullname-gateway)
*/}}
{{- define "volundr.sessionGateway.name" -}}
{{- .Values.sessionGateway.name | default (printf "%s-gateway" (include "volundr.fullname" .)) -}}
{{- end }}

{{/*
Return the session gateway hostname (defaults to sessions.{domain})
*/}}
{{- define "volundr.sessionGateway.hostname" -}}
{{- if .Values.sessionGateway.hostname -}}
  {{- .Values.sessionGateway.hostname -}}
{{- else -}}
  {{- printf "sessions.%s" (include "volundr.domain" .) -}}
{{- end -}}
{{- end }}

{{/*
OpenShell residents' workspace claims: the kwargs one OpenShellGatewayPodManager
gets, with resident_workspace_namespace defaulted to the storage adapter's
namespace (where OpenShell sessions' claims already live, i.e. where the gateway
runs sandboxes). Setting resident_workspace_namespace, even to "", wins.
Call with (dict "kwargs" <kwargs> "adapter" <adapter> "root" $).
*/}}
{{- define "volundr.openshellResidentKwargs" -}}
{{- $kwargs := deepCopy (.kwargs | default dict) -}}
{{- if and (contains "OpenShellGatewayPodManager" .adapter) (not (hasKey $kwargs "resident_workspace_namespace")) -}}
{{- $_ := set $kwargs "resident_workspace_namespace" ((.root.Values.storageAdapter.kwargs).namespace | default "") -}}
{{- end -}}
{{- $kwargs | toJson -}}
{{- end }}

{{/*
The namespaces where OpenShell residents' workspace claims are created, one per
line (empty when no OpenShell controller manages claims).
*/}}
{{- define "volundr.openshellResidentWorkspaceNamespaces" -}}
{{- $namespaces := list -}}
{{- $controllers := list (dict "adapter" .Values.podManager.adapter "kwargs" .Values.podManager.kwargs) -}}
{{- range .Values.residentRuntimeControllers -}}
{{- $controllers = append $controllers (dict "adapter" .adapter "kwargs" .kwargs) -}}
{{- end -}}
{{- range $controllers -}}
{{- if contains "OpenShellGatewayPodManager" .adapter -}}
{{- $kwargs := include "volundr.openshellResidentKwargs" (dict "kwargs" .kwargs "adapter" .adapter "root" $) | fromJson -}}
{{- $namespace := $kwargs.resident_workspace_namespace | default "" -}}
{{- if and $namespace (not (has $namespace $namespaces)) -}}
{{- $namespaces = append $namespaces $namespace -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- join "\n" $namespaces -}}
{{- end }}

{{/*
preStop drain shared by every serving container: keep answering while the
endpoint controller and Envoy stop routing to this pod, instead of exiting on
SIGTERM with requests still in flight.
*/}}
{{- define "volundr.drainLifecycle" -}}
{{- if gt (int .Values.rollout.drainSeconds) 0 -}}
lifecycle:
  preStop:
    sleep:
      seconds: {{ int .Values.rollout.drainSeconds }}
{{- end -}}
{{- end -}}


{{/*
Live preview domain (defaults to preview.{domain}).
*/}}
{{- define "volundr.sessionPreview.domain" -}}
{{- if .Values.sessionPreview.domain -}}
  {{- .Values.sessionPreview.domain -}}
{{- else -}}
  {{- printf "preview.%s" (required "sessionPreview.domain or global.domain is required for live preview" (include "volundr.domain" .)) -}}
{{- end -}}
{{- end }}

{{/*
The PodManager adapter this release runs: VmPodManager on the registered-hosts pool when
computeHosts is on, podManager.adapter otherwise.
*/}}
{{- define "volundr.podManagerAdapter" -}}
{{- if .Values.computeHosts.enabled -}}
volundr.adapters.outbound.vm_pod_manager.VmPodManager
{{- else -}}
{{- .Values.podManager.adapter -}}
{{- end -}}
{{- end }}

{{/*
The release's own session images for registered hosts: computeHosts.sessionImages, else
the session image and macOS bundle published with this release's image tag (image.tag,
without its digest), which Forge pins to digests at startup; and the images a Mac runs
natively (computeHosts.nativeImages, else secretInjection's OpenBao agent image).
*/}}
{{- define "volundr.computeHostsSessionImages" -}}
{{- $c := .Values.computeHosts -}}
{{- /* This release's own image, without its digest: <prefix>/<repository>:<tag>. */ -}}
{{- $own := (splitList "@" (include "volundr.image" .)) | first -}}
{{- $tag := regexFind ":[^:/]+$" $own | trimPrefix ":" -}}
{{- $registry := regexReplaceAll "/[^/]+$" (regexReplaceAll ":[^:/]+$" $own "") "" -}}
{{- if not (.Values.image.tag | default (((.Values.global).image).tag)) -}}
{{- /* Chart.AppVersion is a chart version, not an image tag of the session images. */ -}}
{{- $tag = "" -}}
{{- end -}}
{{- $linux := $c.sessionImages.linux -}}
{{- $darwin := $c.sessionImages.darwin -}}
{{- if and (not $linux) (has "linux" $c.platforms) -}}
{{- if not $tag -}}{{- fail "computeHosts: set image.tag (the release's image tag) or computeHosts.sessionImages.linux" -}}{{- end -}}
{{- $linux = printf "%s/openshell:%s" $registry $tag -}}
{{- end -}}
{{- if and (not $darwin) (has "darwin" $c.platforms) -}}
{{- if not $tag -}}{{- fail "computeHosts: set image.tag (the release's image tag) or computeHosts.sessionImages.darwin" -}}{{- end -}}
{{- $darwin = printf "%s/skuld-darwin:%s" $registry $tag -}}
{{- end -}}
{{- $native := $c.nativeImages | default (compact (list ((.Values.secretInjection).kwargs).guest_agent_image)) -}}
{{- dict "linux" $linux "darwin" $darwin "native" $native | toJson -}}
{{- end }}

{{/*
Forge's compute section for a pool of registered hosts (computeHosts): the registered-host
provider, Niuu's built-in host execution (Linux and macOS), the release's session images,
the join and connector settings, and with guestMetadata the guest credential delivery.
*/}}
{{- define "volundr.computeHosts" -}}
{{- $c := .Values.computeHosts -}}
{{- if not $c.joinUrl -}}
{{- fail "computeHosts.enabled needs computeHosts.joinUrl: this Forge's https URL as hosts reach it" -}}
{{- end -}}
{{- if not .Values.storage.sessions.enabled -}}
{{- fail "computeHosts keeps SSH pins, its host key and archives under computeHosts.dataDir on the sessions volume; enable storage.sessions" -}}
{{- end -}}
{{- $platformPort := ternary .Values.envoy.port (.Values.service.targetPort | default 8080) .Values.envoy.enabled -}}
{{- $catalog := dict
  "pool_id" $c.poolId
  "provider_binding" $c.poolId
  "profile" $c.profile
  "data_dir" $c.dataDir
  "platform_port" $platformPort
  "platforms" $c.platforms
  "slot_cpu" $c.slot.cpu
  "slot_memory_mib" $c.slot.memoryMib
  "slot_pids" $c.slot.pids
  "darwin_shared_slots" (($c.darwin).sharedSlots | default false)
-}}
{{- if $c.defaultServiceAccount -}}
{{- $_ := set $catalog "default_service_account" $c.defaultServiceAccount -}}
{{- end -}}
{{- if $c.previewRouterAuth -}}
{{- $_ := set $catalog "preview_router_auth" $c.previewRouterAuth -}}
{{- end -}}
{{- $compute := dict
  "pool_id" $c.poolId
  "reuse_policy" "reuse"
  "provider_binding" $c.poolId
  "provider" (dict "adapter" "volundr.adapters.outbound.registered_hosts.RegisteredHostMachineProvider" "kwargs" (dict "profiles" (dict $c.profile (dict "label" "Registered host"))))
  "execution_catalog" (dict "adapter" "volundr.adapters.outbound.builtin_host_catalog.BuiltinHostCatalog" "kwargs" $catalog)
  "session_images" (include "volundr.computeHostsSessionImages" . | fromJson)
  "hosts" (dict
    "join_url" $c.joinUrl
    "connectors" (list (dict "binding_id" "direct-ssh" "adapter" "volundr.adapters.outbound.host_connectors.DirectSshConnector" "kwargs" (dict "allowed_sources" $c.allowedSources)))
    "reserved_cpu" $c.reservedCpu
    "reserved_memory_mib" $c.reservedMemoryMib
    "min_free_disk_mib" $c.minFreeDiskMib)
-}}
{{- if .Values.guestMetadata.enabled -}}
{{- $_ := set $compute "service_account_tokens" (dict "adapter" "volundr.adapters.outbound.k8s_service_account_tokens.KubernetesServiceAccountTokenIssuer" "kwargs" (dict "namespace" (include "volundr.guestMetadataNamespace" .))) -}}
{{- $_ := set $compute "credential_delivery" (dict "adapter" "volundr.adapters.outbound.guest_credential_delivery.MetadataCredentialDelivery" "kwargs" (dict "metadata_url" $c.joinUrl)) -}}
{{- $_ := set $compute "guest_identity" (dict "adapter" "volundr.adapters.outbound.guest_identity_host_key.HostKeyGuestIdentity" "kwargs" (dict "key_source" "registered")) -}}
{{- end -}}
{{- $compute | toJson -}}
{{- end }}
