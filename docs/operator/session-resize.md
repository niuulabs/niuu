# Resizing a running session's memory and CPU

A session runs short of memory (it is killed, or it struggles). Raise its memory **while it
runs**: the pod and the session keep going, nothing restarts, the conversation is not lost.

```
PATCH /api/v1/forge/sessions/{id}/resources
{"memory": "8Gi"}
```

The Forge MCP's `resize_session` (grant `lifecycle`) does the same for a coordinator, on any
of its owner's sessions. A session may resize itself.

## The request

| Field | Meaning |
|---|---|
| `memory` | New memory for the session's container, with its unit: `8Gi`, `512Mi`. A bare number is refused (Kubernetes would read `8` as 8 bytes). |
| `cpu` | New CPU: cores (`2`, `1.5`) or millicores (`500m`). |
| `allow_decrease` | Allow a size below the current one. Needed for any decrease. Memory is still refused unless the container's measured use fits the new size. |
| `allow_restart` | Allow a resize whose container `resizePolicy` restarts the container. Not needed with the default policy, which restarts nothing. |
| `wait_seconds` | How long Forge waits for the kubelet to take the change (default 10; 0 answers at once). |

At least one of `memory` and `cpu` is needed. The size applies to the `skuld` container, where
the agent and everything it runs live. Requests are set to the same value as limits, as a
launch's `resource_config` does.

## The answer is the pod's own

```json
{"state": "applied", "container": "skuld",
 "previous": {"memory": "4Gi", "cpu": "2"}, "requested": {"memory": "8Gi"},
 "allocated": {"memory": "8Gi", "cpu": "2"}, "restarted": false,
 "message": "The container runs at the new size. The session keeps this size when it is started again"}
```

- `applied`: the container's status shows the new size.
- `in_progress`: the kubelet accepted the change and had not finished when the wait ended.
  Read the session again (or ask again with the same size, which answers `applied` once it is
  done). This is a success, not a failure.
- `stored`: the session is not running (stopped, created or failed). Nothing was resized; its
  next start has the size.

A resize that cannot be made is an error that says why, and the pod is left at its previous
size (Forge puts back anything the pod reported it could not take):

| HTTP | When |
|---|---|
| 409 | The pod reports the resize **Deferred** (the node cannot fit it right now) or **Infeasible** (it never could); or the session is between states (starting, stopping). |
| 422 | A decrease without `allow_decrease`; a memory decrease the container's use does not fit, or that cannot be checked because the cluster has no metrics API; a policy that restarts the container without `allow_restart`; an unreadable size; the runtime has no pod (below); the Forge account may not resize pods. |
| 403 / 404 | As for every session route. |

## What it needs

- **Kubernetes 1.33 or later.** In-place pod resize (`InPlacePodVerticalScaling`) is beta and
  on by default from 1.33. An older cluster, or one with the gate off, answers 422 naming the
  requirement. Forge never falls back to a restart.
- **RBAC.** Forge's service account needs `patch` on `pods/resize`, and `get` on
  `metrics.k8s.io` `pods` (the use it reads before a memory decrease). The volundr chart's
  `rbac.yaml` grants both, in the Role and in the ClusterRole of `rbac.clusterWide`.
- **`resizePolicy` NotRequired** for cpu and memory on the `skuld` container. That is the
  Kubernetes default, and the skuld chart and the direct pod manager set it explicitly.
  Pods started before this change qualify too: nothing needs restarting to be resizable.
- Pod QoS class cannot change in place. Session pods hold other containers with smaller
  requests, so they stay Burstable whatever the agent container is given.

## What is kept, and what is not

The size is kept on the session (`workload_config.resource_config`), so a **stop and start**
runs at the size it was last given, unless the start names another. The **Deployment's pod
template is deliberately not changed**: changing it would roll the pod, which is the restart
this avoids. So a pod that the cluster re-creates by itself (a node drain, an eviction) comes
back at the size it was *launched* with, until the session is stopped and started. A container
restart inside the same pod (for example after an out-of-memory kill) keeps the resized size.

## Where it is not supported

Only a session in a Kubernetes pod can change its size in place: sessions run by the direct
and Flux pod managers. Every other runtime (a Mac-host session, Docker, a VM, OpenShell)
answers 422 naming itself: `LocalProcessPodManager cannot resize a running session: only a
session in a Kubernetes pod can change its CPU and memory in place`. A member of a workflow
unit shares its unit's pod and is not supported yet, and says so.

A memory **decrease** is the one case that can hurt: the kubelet lowers the limit and a
container using more than the new size is killed. Forge therefore asks for `allow_decrease`,
reads the container's use from the metrics API, and refuses if it does not fit with room left.
