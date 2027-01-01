# OpenClaw Session Orchestrator Guide

This guide teaches an AI controller how to behave like a Tyr-style orchestrator against Volundr/Forge session runtimes.

The target use case is:

- OpenClaw owns campaign or task logic.
- Volundr/Forge owns session lifecycle.
- Skuld owns the live in-session chat stream.
- The controller must consume SSE, manage sessions, send messages, observe streamed output, read chronicles, and decide when work is complete.

This is written for machine operators and agent builders, not end users.

## 1. Mental model

Treat the platform as three separate planes:

### Control plane

Use the Forge/Volundr HTTP API to:

- create sessions
- start and stop sessions
- list and inspect sessions
- fetch conversation history
- fetch chronicles and timelines
- query event history
- inspect PR and diff state

### State plane

Use the session SSE stream to observe:

- session lifecycle changes
- activity changes
- chronicle-related events
- aggregate stats updates

SSE is the best way to drive a controller loop in near real time.

### Data plane

Use the live session WebSocket to:

- send prompts into a running session
- receive assistant streaming output
- observe tool/thought activity
- detect turn completion

The most important architectural rule is:

> SSE tells you what the session is doing at a platform level.
> The live WebSocket tells you what the agent is saying and doing inside the session.

Do not confuse them.

## 2. Route prefixes and compatibility

The core session router is mounted under both:

- `/api/v1/forge`
- `/api/v1/volundr`

For a new controller, prefer `forge` as the canonical session API namespace.

Important caveat:

- some auxiliary routes, especially local-workspace git routes such as PR status and local diff helpers, are implemented under `/api/v1/volundr/...`
- if you need maximum deployment compatibility, support both prefixes when discovering endpoints

Recommended default:

- use `/api/v1/forge/...` for session lifecycle, conversation, chronicles, transcript, and SSE
- fall back to `/api/v1/volundr/...` for compatibility
- treat `/api/v1/volundr/sessions/{id}/pr` as the safe PR-status route unless your deployment explicitly exposes the forge alias too

## 3. Authentication model

Use Bearer auth for all HTTP requests:

```http
Authorization: Bearer <token>
```

For WebSockets:

- preferred: Bearer token in headers
- supported fallback: append `?access_token=<token>` to the WebSocket URL

If your WebSocket client cannot set headers, use the query parameter fallback.

## 4. Session object fields that matter

When you fetch or receive session state, these fields are the most important:

- `id`
- `name`
- `status`
- `chat_endpoint`
- `code_endpoint`
- `message_count`
- `tokens_used`
- `error`
- `owner_id`
- `activity_state`
- `activity_metadata`
- `workload_type`
- `origin` — where the session came from: `volundr` (created through the API), `claude`, or `codex` (imported from an external CLI store)
- `external_session_id` — the native CLI session/thread id for imported sessions; `null` otherwise

You should cache the latest session object keyed by `session_id`.

## 5. Session lifecycle API

Preferred control-plane endpoints:

| Method | Path | Use |
|---|---|---|
| `GET` | `/api/v1/forge/sessions` | List sessions |
| `GET` | `/api/v1/forge/sessions/{id}` | Fetch one session |
| `POST` | `/api/v1/forge/sessions` | Create and start a session |
| `PUT` | `/api/v1/forge/sessions/{id}` | Update mutable fields |
| `POST` | `/api/v1/forge/sessions/{id}/start` | Restart a stopped or failed session |
| `POST` | `/api/v1/forge/sessions/{id}/resume` | Alias of `start`; for imported sessions this resumes the native CLI session |
| `POST` | `/api/v1/forge/sessions/{id}/stop` | Stop a running session |
| `PATCH` | `/api/v1/forge/sessions/{id}/archive` | Archive a session |
| `PATCH` | `/api/v1/forge/sessions/{id}/restore` | Restore an archived session |
| `DELETE` | `/api/v1/forge/sessions/{id}` | Delete a session |

The session status model is:

```text
CREATED -> STARTING -> PROVISIONING -> RUNNING -> STOPPING -> STOPPED -> ARCHIVED
                                          \-> FAILED
```

Recommended interpretation:

- `CREATED`, `STARTING`, `PROVISIONING`: not yet interactive
- `RUNNING`: live chat transport should exist
- `STOPPING`: do not enqueue new work
- `STOPPED`: terminal state for runtime, but artifacts are still retrievable
- `FAILED`: terminal failure unless you retry
- `ARCHIVED`: historical only

## 6. Create a session

Minimal example:

```json
{
  "name": "openclaw-task-123",
  "model": "claude-sonnet-4-6",
  "source": {
    "type": "git",
    "repo": "https://github.com/acme/repo",
    "branch": "main",
    "base_branch": "main"
  },
  "system_prompt": "You are the implementation worker.",
  "initial_prompt": "Fix issue ACME-123 and open a PR.",
  "issue_id": "ACME-123",
  "issue_url": "https://linear.app/acme/issue/ACME-123",
  "workload_type": "session",
  "profile_name": "default",
  "integration_ids": []
}
```

The response should be treated as an asynchronous launch acknowledgement, not proof that the session is ready.

`initial_prompt` is the session's first message. Forge keeps it with the session and Skuld hands
it to the agent once, as a user turn. A session that ends before its agent took the message
(it failed to come up, or was stopped first) sends it on its next start; a session that has run a
turn never gets it again. A message that could not be sent is a `failed` user turn
(`user_delivery_failed`, with the reason), and one whose delivery was never confirmed is not
repeated: the chat says so, and you decide whether to send it again.

### Runtime selection

Volundr's Forge session-create API uses `definition` to pick the runtime, for example:

- `skuldClaude`
- `skuldCodex`
- `skuldMuse` — Meta Muse Code over the Muse Session Protocol (native mid-turn
  steering, resumable host sessions); see `docs/operator/muse-code.md`.
- `skuldOpenCode`
- `skuldClaudeRemote` — Claude Code Remote Control: the broker launches
  `claude remote-control` and surfaces a pairing URL
  (`https://claude.ai/code?environment=env_...`) as an assistant turn and as a
  structured `remote_control` event. The NATIVE app drives the conversation —
  the broker cannot send turns into these sessions.
- `skuldCodexRemote` — fails fast until the standalone Codex install exists.

Example:

```json
{
  "name": "openclaw-task-123",
  "model": "gpt-5.5",
  "definition": "skuldCodex",
  "source": {
    "type": "git",
    "repo": "https://github.com/acme/repo",
    "branch": "main",
    "base_branch": "main"
  },
  "initial_prompt": "Fix ACME-123 and open a PR."
}
```

Compatibility note:

- Forge now also accepts `session_definition` as a backward-compatible alias on session create.
- Prefer `definition` in new clients.

Behavior note:

- If you omit `definition`, Forge may still resolve a runtime from the selected model catalog.
- For orchestration systems like OpenClaw, it is better to send the runtime explicitly so launch behavior is deterministic.

After creation:

1. cache the `session_id`
2. subscribe to SSE if not already subscribed
3. wait for `status=running`
4. verify `chat_endpoint` exists before attempting live interaction

### Config notes for OpenClaw-oriented deployments

If you are deploying Volundr in mini mode or a self-hosted remote setup, these config behaviors matter:

#### Running the stack locally (mini mode)

The fastest way to a working control plane on a developer host:

```bash
./start-dev     # builds web assets, starts embedded PostgreSQL, boots the platform on :8080
./stop-dev      # stops everything
```

`start-dev` wraps `uv run niuu platform up --host-profile full`. The platform
CLI defaults to `mode: mini`, which means:

- the embedded PostgreSQL starts automatically and migrations are applied
- `LOCAL_MOUNTS__ENABLED=true` and `LOCAL_MOUNTS__MINI_MODE=true` are set
- sessions run as local Skuld broker subprocesses on the host, not Kubernetes pods
- external session discovery (next section) is enabled by default

Probe capabilities before relying on host-only features:

```http
GET /api/v1/forge/feature-flags
```

```json
{
  "local_mounts_enabled": true,
  "file_manager_enabled": true,
  "mini_mode": true,
  "local_mounts_allowed_prefixes": []
}
```

`mini_mode: true` tells you the deployment runs on a host with direct access to
local workspaces and CLI session stores. An empty
`local_mounts_allowed_prefixes` means any host directory may be used as a
session workspace; a non-empty list restricts workspaces (and external session
imports) to those path prefixes.

#### Defaults worth knowing (and their switches)

- **Default model** is `claude-opus-4-8` platform-wide; Claude sessions run at
  model-aware reasoning effort (`xhigh` on Opus 4.7/4.8, `max` on 4.6), Codex
  at `high`. Pick cheaper models/efforts explicitly when cost matters.
- **Stop summarization is OFF** by default — stopping a session no longer burns
  an LLM pass to write a chronicle summary. Re-enable with
  `SKULD__CHRONICLE_ON_STOP_ENABLED=true`.
- **The chronicle watcher is OFF** by default (it tailed session JSONL and
  posted timeline events most deployments never read). Re-enable with
  `SKULD__CHRONICLE_WATCHER_ENABLED=true`.
- **Liveness reconciliation is OFF** by default. When enabled, a background
  reconciler marks `running` sessions with no activity heartbeat for
  `stale_after_seconds` as `stopped`, clears their endpoints, and stamps a
  `liveness:` error (which the next heartbeat or restart clears). Brokers
  currently report activity only on STATE CHANGES, so use a generous threshold
  or a quiet-but-alive session may be falsely reaped:

  ```yaml
  session_liveness:
    enabled: true
    stale_after_seconds: 7200
    check_interval_seconds: 120
  ```

- **Human-in-the-loop AskUserQuestion is OFF** by default. When
  `SKULD__ASK_USER_QUESTION_ENABLED=true`, Claude tool permissions route over
  the control protocol: every tool is auto-allowed EXCEPT `AskUserQuestion`,
  which is emitted to clients as an `ask_user_question` event and BLOCKS the
  turn until some client sends `ask_user_answer` over the session WebSocket.
  Only enable this when your controller (or a human UI) actually answers those
  events — otherwise a questioning agent hangs its turn forever.

#### `session_definitions` overrides are partial now

You can override only part of a built-in runtime definition. Volundr now deep-merges configured `session_definitions` over the built-ins instead of replacing the entire map.

This is valid:

```yaml
session_definitions:
  skuldClaude:
    default_model: claude-opus-4-7
```

You do not need to repeat `skuldCodex`, `skuldOpenCode`, or the full nested broker config just to override one field.

Nested `defaults` also merge recursively. For example:

```yaml
session_definitions:
  skuldCodex:
    defaults:
      broker:
        skipPermissions: true
```

That keeps the rest of the built-in Codex transport settings intact.

#### Claude permission mode is a node setting

Each Forge node decides how its unattended Claude sessions run. Skuld brokers on local-process nodes read the
node's config file (`NIUU_CONFIG`), so set it once there instead of on every session request:

```yaml
# YOLO hosts (Thor, DGX Spark) must say so explicitly:
claude_permission_mode: bypassPermissions
# Every other node runs Claude's classifier-gated auto mode, which is also the default.
claude_permission_mode: auto
```

It applies when `skipPermissions` is on, for the tmux, persistent-subprocess, subprocess and SDK transports,
and for Remote Control unless `remote_control_permission_mode` overrides it. Accepted values are `auto`,
`bypassPermissions` and `acceptEdits`, in any case. `plan`, `manual`, `dontAsk` and `default` need a human to
answer prompts. Only Claude transports check the value: a typo stops that node's Claude broker at start with the
remedy and leaves its Codex and other engines running. The broker logs the mode in effect and warns when the
node left the default.

A definition can override the node for its own sessions with `defaults.broker.claudePermissionMode`; clients
cannot set it per request. Kubernetes-backed Forge pods do not read the node config file, so there the definition
key is the way to set it. The Volundr chart's Claude definitions (`skuldClaude`, `skuldClaudeInteractive`) set
`bypassPermissions`: in auto mode Claude Code asks before some actions (reading outside the working directories,
for one), and in the interactive transport each such question stops the session until someone answers it. The
Skuld chart renders the key into the broker's config as `claude_permission_mode`. Brokers read the setting when
they start: running sessions pick up a change on their next stop/start.

Claude Code sessions should run in tmux (`TmuxInteractiveTransport`) so they stay steerable. Point
the default definition at it:

```yaml
session_definitions:
  skuldClaude:
    defaults:
      broker:
        transport: tmux-interactive
        transportAdapter: skuld.transports.tmux_interactive.TmuxInteractiveTransport
```

#### Remote-access URLs should use `server.external_host`

When the server binds to `0.0.0.0`, that is only the listen address. It is not a usable browser-facing host for remote clients.

Use:

```yaml
server:
  host: 0.0.0.0
  external_host: 100.66.123.128
  port: 8080
```

Volundr will then keep internal service-to-service URLs loopback-safe while generating browser-facing session URLs, including `chat_endpoint`, with the external host.

#### External PostgreSQL

If you are not using the embedded database, run mini mode with:

```yaml
database:
  mode: external
  dsn: postgresql://postgres:secret@db.example.internal:5432/postgres
```

With `database.mode: external`, the root server skips starting the embedded PostgreSQL instance.

As an additional safety guard, if `DATABASE__HOST` is already set in the environment, embedded PostgreSQL is also skipped.

#### Model fallback behavior

Local-process sessions no longer hardcode a Claude fallback model when the session runtime is selected explicitly and no model is given.

Practical effect:

- `definition: skuldCodex` with no `model` will not inject `claude-sonnet-4-6` into the Skuld session env.
- definition defaults can provide the runtime-specific model when desired.

## 7. Discover and import external CLI sessions

Volundr can adopt coding sessions that were started outside the platform —
directly with the Claude Code CLI or the Codex CLI on the same host. Discovery
scans the harnesses' native stores (`~/.claude/projects`, `~/.codex/sessions`),
and an imported session becomes a normal Volundr session that, when started,
resumes the native conversation with full history (`claude --resume` for
Claude, the `thread/resume` RPC for Codex).

This is a host-local feature. It is enabled by default in mini mode and
disabled in cluster deployments unless `external_sessions.enabled: true` is
configured. If `GET /api/v1/forge/external-sessions` returns `503`, treat the
feature as unavailable and do not retry.

### List discoverable sessions

```http
GET /api/v1/forge/external-sessions
GET /api/v1/forge/external-sessions?provider=claude-code
GET /api/v1/forge/external-sessions?provider=codex
```

Each record:

```json
{
  "provider": "claude-code",
  "harness": "claude",
  "external_id": "5554a0e2-e8db-4c32-b18d-007591620d1e",
  "workspace_path": "/Users/dev/code/acme",
  "title": "Fix the login bug",
  "model": "claude-sonnet-4-6",
  "created_at": "2026-06-10T12:53:22Z",
  "updated_at": "2026-06-10T12:55:26Z",
  "live": false,
  "workspace_exists": true,
  "workspace_allowed": true,
  "imported_session_id": null,
  "importable": true
}
```

Field semantics for a controller:

- `live` — the session shows recent activity in its store and is probably
  running in a terminal right now. You can still import it; resuming while the
  human is mid-conversation is rude, so prefer dead sessions unless told
  otherwise.
- `importable` — derived flag: the workspace still exists on disk, passes the
  mount prefix policy, and the session has not been imported yet. Gate your
  import action on this.
- `imported_session_id` — set when a Volundr session already wraps this
  external session; use that id with the normal lifecycle API instead of
  importing again.
- `workspace_allowed` — `false` when the session's working directory falls
  outside `local_mounts.allowed_prefixes`. Imports of such sessions are
  rejected.

Results are sorted newest-first and capped per provider (default 200, see the
`max_sessions` adapter kwarg). Listing is read-only and cheap to poll.

### Import a session

```http
POST /api/v1/forge/sessions/import
```

```json
{
  "provider": "claude-code",
  "external_id": "5554a0e2-e8db-4c32-b18d-007591620d1e",
  "name": "adopted-login-fix"
}
```

`name` is optional; a `<harness>-import-<prefix>` name is derived when omitted.

The `201` response is a regular session object with `origin` set to the
harness (`claude` or `codex`), `external_session_id` recorded, and a
`local_mount` source pointing at the session's original working directory. The
session is created in a non-running state — importing never launches anything.
Before returning `201`, Forge reads a bounded snapshot of the native transcript
and commits its recoverable messages and tool activity to the durable event log.
An unreadable, invalid, or empty transcript returns an error instead of an empty
successful recovery. If storage fails after session creation, the error identifies
the created session and its history-import retry endpoint.

Error contract:

| Status | Meaning | Controller action |
|---|---|---|
| `404` | Unknown provider or external id | Re-list and reconcile |
| `409` | Already imported | Extract the existing session id from the listing's `imported_session_id` |
| `403` | Workspace outside allowed mount prefixes | Do not retry; surface to operator |
| `422` | Workspace or native transcript is unavailable/invalid | Inspect the native source before retrying |
| `503` | Discovery/storage unavailable or commit failed | Restore the dependency; use the returned history-import retry endpoint if a session was created |

### Resume an imported session

Start the imported session like any other:

```http
POST /api/v1/forge/sessions/{id}/resume
```

(`/resume` and `/start` are aliases.) For sessions with an
`external_session_id`, Volundr pins a resume-capable transport and hands the
native session id to the broker, so the CLI reattaches to the original
conversation — prior context, decisions, and file state knowledge included.
From that point the session behaves like any Volundr session: SSE updates,
live chat over `chat_endpoint`, stop/archive lifecycle, chronicles.

Native model context and Forge display history are restored together. Import
stores public user/assistant messages and available tool calls/results with native
timestamps and provenance. Resume loads the durable transcript into the broker's
conversation cache before starting the CLI, so iOS REST history and WebSocket
reconnect snapshots include the imported prefix. Verify `cli_session_id` matches
`external_session_id` to confirm native context continuity independently.

To repair an older recovery that has no conversation data, stop that Forge
session, then call:

```http
POST /api/v1/forge/sessions/{id}/history/import
```

The endpoint derives the provider and native identity from the existing session.
Its response reports `imported_frames`, `source_frames`, and `partial`. A repeat
of the same committed import returns `imported_frames: 0`. An active session or
one already containing conversation data returns `409`; Forge does not merge
different conversations or overwrite existing capture. Resume after backfill.

This is a snapshot import, not a byte-for-byte reconstruction of the old live
stream. Private reasoning and injected system context are excluded. Incomplete
final JSONL writes can be recovered up to the last complete record, with partial
provenance; corrupt interior records fail explicitly. Original tool calls are
displayed as history and are never executed by the import.

The browser exposes discovery under **Import CLI Sessions** beside the Sessions
sidebar's create button. Its import action creates the record; start it afterward.
There is currently no iOS import screen or browser paste-ID field; direct native
IDs can be imported through the API above. Imported sessions appear in the normal
iOS session list.

Codex imports use the app-server transport. Claude imports currently use the
resume-capable persistent subprocess transport, not the preferred Claude tmux
runtime. The import request does not yet expose a transport selector.

Recommended controller flow:

1. `GET /external-sessions`, filter `importable == true` (and usually `live == false`)
2. `POST /sessions/import` with provider + external id
3. `POST /sessions/{id}/resume`, then wait for `status=running` via SSE
4. Interact over the normal chat transport; the resumed agent already has the
   conversation history, so you can ask "where did you leave off?" instead of
   re-briefing from scratch

### Configuration reference

Defaults need nothing. To override:

```yaml
external_sessions:
  enabled: true            # default null = follow local_mounts.mini_mode
  providers:
    - adapter: "volundr.adapters.outbound.external_sessions.ClaudeCodeSessionProvider"
      kwargs:
        projects_dir: "~/.claude/projects"
        live_threshold_seconds: 120
        max_sessions: 200
    - adapter: "volundr.adapters.outbound.external_sessions.CodexSessionProvider"
      kwargs:
        sessions_dir: "~/.codex/sessions"

local_mounts:
  allowed_prefixes: []     # non-empty restricts workspaces and imports
```

Environment variable equivalents use nested `__` delimiters, for example
`EXTERNAL_SESSIONS__ENABLED=true`.

## 8. Real-time session SSE

Subscribe here:

- `GET /api/v1/forge/sessions/stream`
- legacy alias: `GET /api/v1/volundr/sessions/stream`

This stream is for platform-level events, not chat token streaming.

The stream is scoped to the caller the same way `GET /sessions` is: you receive
events for your own sessions, or for your tenant's sessions if you hold
`volundr:admin` in that tenant, and never another tenant's. Authenticate the
subscription like any other session route; with identity configured, an
unauthenticated subscriber gets `401`. `heartbeat` reaches every subscriber.
`stats_updated` also reaches every subscriber, but its figures cover only the
sessions that subscriber may list, the same figures `GET /stats` returns to it.
`session_read_state` and `session_bookmark` reach only the reader they name. `pr_merged`
names no session, so it is only delivered when the deployment runs without
identity. Session-scoped payloads carry `owner_id` and `tenant_id`.

On a standalone Forge the only accepted `scope` is `local` (the default);
`scope=guild` returns `422`. Guild aggregation is served by the Niuu host.

### Event types you should handle

Documented session-stream events:

- `session_created`
- `session_updated`
- `session_deleted`
- `stats_updated`
- `heartbeat`
- `chronicle_created`
- `chronicle_updated`
- `chronicle_deleted`
- `pr_created`
- `pr_merged`
- `session_notification` (owner-scoped; see "Session notifications" below)
- `session_read_state` and `session_bookmark` (reader-scoped; see
  `docs/forge-session-bookmarks.md` for the bookmark payload)

Important real-world event:

- `session_activity`

`session_activity` is emitted when the live broker reports activity state changes back to Volundr. Tyr relies on it, and your controller should too.

### `session_updated` payload

Treat this as a partial session snapshot. It commonly includes:

- `id`
- `name`
- `model`
- `repo`
- `branch`
- `status`
- `chat_endpoint`
- `code_endpoint`
- `created_at`
- `updated_at`
- `last_active`
- `message_count`
- `tokens_used`
- `pod_name`
- `error`
- `tracker_issue_id`
- `workload_type`
- `owner_id`
- `tenant_id`

### `session_activity` payload

Expected shape:

```json
{
  "session_id": "uuid",
  "state": "active",
  "metadata": {
    "turn_count": 3,
    "duration_seconds": 41
  },
  "owner_id": "user-id"
}
```

Known activity states:

- `active`
- `idle`
- `tool_executing`

### SSE consumer rules

Build your SSE client with these behaviors:

1. Reconnect automatically.
2. Treat heartbeats as proof of liveness only.
3. Maintain a per-session cache of the latest `session_updated` payload.
4. Maintain the latest `session_activity` payload separately.
5. On reconnect, rehydrate truth from `GET /sessions/{id}` for all active sessions.
6. Never assume SSE is durable. It is an in-memory broadcast channel, not a persisted queue.

Recommended timeout strategy:

- if the stream goes silent beyond your liveness threshold, reconnect
- after reconnect, refresh all sessions you still care about

### Incremental session inventory (`changed_since`)

Because the stream is not durable, a controller that keeps the whole inventory
should poll it, but need not download it every time:

```text
GET /api/v1/forge/sessions?changed_since=0            -> {cursor, ids, sessions}
GET /api/v1/forge/sessions?changed_since=<cursor>     -> {cursor, ids, sessions}
```

- `ids` names every session the listing holds now (deleted, archived or
  restored sessions leave or join it); `sessions` carries only those written
  since the cursor, plus every room summary. Send the returned `cursor` next time.
- An id in `ids` you hold no row for became visible without a write (an access
  change): read again with `changed_since=0`.
- It combines with `status`/`include_archived` and the coordination filters,
  not with `limit` or `fields` (400). Through the Guild host, pass `instance_id`
  (or `scope=local`): a cursor belongs to one Forge's database.

### Session notifications (feed + `session_notification`)

Forge keeps a durable, cursor-ordered notification feed. Entries come from three places:

- an agent raising a milestone, decision, attention, error or info (via the Forge MCP
  `notify` tool, stored as a notification turn in the session log);
- Forge itself: a `reply_ready` for every final assistant reply, and an `attention`
  when a session starts waiting for its owner;
- a direct submit from you: `POST /api/v1/forge/sessions/{id}/notifications` with a
  `NotificationDraft` plus a required `idempotency_key`. It returns 201 for a new
  notification, or 200 with the existing one when you retry the same key.

The feed is owner-scoped. You see your own notifications, and an admin sees their
tenant's. Read it with `GET /api/v1/forge/notifications`:

- Pages come newest first. Pass `next_before` as `before` for the next page.
- For gap-fill, pass `after=<last seq you saw>` to get the entries after it, in
  ascending order.
- Filters: `kind` and `source` (comma-separated), `min_severity`, `session_id`,
  `project_id` and `unread`.
- Each item has `read`, computed against your watermark. Move the watermark forward with
  `PUT /api/v1/forge/notifications/read-state` and
  `{read_through_seq, expected_revision}`. A stale revision returns `409`.

Every new entry is also pushed on `/sessions/stream` as `session_notification`. Its
`data` is the notification without `read`, and only the owner or an admin receives it.

The stream is not durable. After a reconnect, call
`GET /notifications?after=<last seq>` to fill the gap. Through the Guild facade, add
`all_instances=true`. The cursors are then opaque per-instance tokens, so use the
response's `next_before` and `next_after`. See
[operator/forge-notifications.md](operator/forge-notifications.md) for the full API,
rules and configuration.

## 9. Live chat transport

The live agent stream does not come from the Volundr API server. It comes from the session broker reachable at `chat_endpoint`.

You will usually get `chat_endpoint` from:

- `GET /api/v1/forge/sessions/{id}`
- `session_updated` SSE events

Typical shape:

- `ws://host/s/<session_id>/session`
- `wss://host/s/<session_id>/session`

### When to use direct WebSocket

Use the direct WebSocket when you need:

- token or chunk streaming
- tool/thought visibility
- interactive control
- low latency

### When to use the HTTP proxy instead

Use the HTTP proxy endpoints when you only need:

- fire-and-forget message submission
- conversation history after the fact
- compatibility with simpler HTTP-only workers

## 10. WebSocket protocol for the live session

Connect to:

```text
<chat_endpoint>
```

If needed:

```text
<chat_endpoint>?access_token=<token>
```

### Human-in-the-loop question frames (optional)

When the deployment runs with `SKULD__ASK_USER_QUESTION_ENABLED=true`, the
broker may emit:

```json
{"type": "ask_user_question", "request_id": "q-1", "question": "...", "options": [...]}
```

The turn blocks until a client answers:

```json
{"type": "ask_user_answer", "request_id": "q-1", "answers": [{"question": "...", "answer": "beta"}]}
```

A controller that cannot meaningfully answer should surface the question to a
human rather than auto-answering.

In a Claude tmux session (LEX-2016) an answer may cover only some of the questions: name
each question it answers, and list the rest in `"skipped": ["..."]`. A user message sent
while a question is open closes the question the way Claude's own menu does ("Chat about
this") and is then delivered; only a permission prompt refuses a message. See
`docs/forge/native-control-events.md`.

### What to send

The simplest valid user frame is:

```json
{
  "type": "user",
  "content": "Implement the requested change."
}
```

A backward-compatible shorthand also works:

```json
{
  "content": "Implement the requested change."
}
```

### First frames you may receive

On connect, expect some or all of:

- `system`
- `capabilities`
- `conversation_history`
- room-state events for workflow or multi-agent sessions

Example:

```json
{"type":"system","content":"Connected to session <id>"}
```

### Output frames you should understand

The live broker can emit multiple frame styles. Your client should handle at least these:

#### `user_confirmed`

The broker accepted your message and echoed it into session history.

```json
{
  "type": "user_confirmed",
  "id": "message-id",
  "content": "Implement the requested change."
}
```

#### `assistant`

A structured assistant event with content blocks.

Typical shape:

```json
{
  "type": "assistant",
  "message": {
    "role": "assistant",
    "content": [
      {"type": "text", "text": "I inspected the repository."}
    ]
  }
}
```

Your client should concatenate all `text` blocks into the human-visible assistant turn.

#### `content_block_delta`

Streaming text or reasoning fragments.

Typical text delta:

```json
{
  "type": "content_block_delta",
  "delta": {
    "type": "text_delta",
    "text": "partial output"
  }
}
```

You should append `delta.text` to the in-flight assistant turn buffer.

#### `result`

Marks the end of a turn and often carries usage information.

Typical responsibilities on `result`:

- close the in-flight assistant turn
- persist the completed turn
- mark session activity as idle in your local model
- record usage if you care about cost or token telemetry

#### `error`

Treat as transport or turn failure unless clearly recoverable.

#### `room_message`

Visible participant messages in workflow or room sessions.

#### `room_activity`

High-level participant activity such as:

- `thinking`
- `tool_executing`
- `idle`

#### `room_agent_event`

Internal tool/thought frames for richer UIs or agent observability.

#### `room_notification`

Important workflow notifications, such as an agent needing help.

### Tool visibility

By default, some channels suppress internal tool-use and tool-result blocks.

If you want richer internal event visibility on the WebSocket, you can send:

```json
{
  "type": "set_internal_visibility",
  "visible": true
}
```

This is optional for controllers, but useful for debugging or agent analytics.

## 11. Simpler HTTP-only interaction mode

If your controller does not want to maintain a direct WebSocket, you can still drive a session through HTTP.

### Send a message to a running session

```http
POST /api/v1/forge/sessions/{session_id}/messages
Content-Type: application/json

{"content":"Implement the requested change.","sender":"automation"}
```

This is a proxy. Under the hood, the platform connects to the live session WebSocket for you and sends the user frame.

#### Who sent it (`sender`)

Every message records its sender, set by the server from the path it took and
never parsed from its text (LEX-1910, `niuu.domain.message_sender`). The turn,
its `user_confirmed` frame and the durable log carry it as a top-level `sender`
object; clients read it before anything else:

| `sender` | Set when |
|---|---|
| `{"kind": "user"}` | the owner's Lexi client sends `"sender": "user"`, or (until every client sends it) uses a client request id: iOS UPPERCASE UUID, web/Mac `<epoch ms>-<base36>`, `forge-ios-`/`forge-web-`/`forge-mac-` |
| `{"kind": "agent", "sub_kind": "session", "id", "name", "host"}` | a session calls Forge MCP `send_message` (its credential says which session; `"via": "guild"` when relayed from another node) |
| `{"kind": "agent", "sub_kind": "voice_call", "id": <call id>}` | the owner speaking in a Lexi voice call, relayed by the voice agent: the caller sends `"voice_call"` or that object, or (until the voice agent sends it) uses a `voice-call-` request id, which names no call (LEX-2013) |
| `{"kind": "agent", "sub_kind": "automation", "name": <driver>}` | a script or driver sends `"automation"` or that object |
| `{"kind": "agent", "sub_kind": "unknown"}` | no `sender`, no client request id and no `voice-call-` request id. Never the user |

A REST body cannot claim a session sender (400: only `send_message` sets it),
nor `assistant`. For every sender except the user, the text the model receives
starts with one header line, for example
`[Message from automation lexi-errturn-m6, not typed by the user]`, then a blank
line and the message. A voice call is the owner, so its header says so:
`[From the user by voice: Lexi voice call <id>, relayed by the voice agent]`. Forge sends
a voice message to the broker unheaded and the broker writes that header, so a broker
launched before LEX-2013 still accepts it and heads it in its older words until it restarts.
A slash command (`/clear`) is delivered unheaded so it still runs. The stored turn keeps the message as sent. `POST /sessions` takes
`initial_prompt_sender` the same way for the first prompt; without one, the first
prompt carries no sender.

Expected response:

```json
{
  "status": "delivered",
  "session_id": "<id>",
  "request_id": "<id>",
  "delivery": "delivered",
  "sender": {"kind": "agent", "sub_kind": "automation"}
}
```

#### What the answer says

| Answer | Meaning |
|---|---|
| 200 `delivered` | the agent's input took the message |
| 202 `pending` | the broker recorded it; read `GET /sessions/{id}/message-deliveries/{request_id}` for the outcome |
| 409 with a plain `detail` | **not delivered**, now or later. `x-forge-error-code` says why: `session_starting` (its broker was not up within `message_broker_wait_seconds`, 8 s), `session_stopping`, `session_unreachable` or `message_not_taken` |
| 409 `request_id_conflict` | this `request_id` belongs to another text |
| 404 | no such session, or it is stopped: start it first |
| 502 | the agent's input refused the message |
| 503 | unconfirmed. `message_claim_unavailable`: Forge could not record the outcome, send again with the same `request_id`. `message_unconfirmed`: the broker keeps no delivery record (a flock's room, a pod without Forge's address) and gave no sign, so check the conversation first |

Send again with the **same** `request_id` after a 409 "not delivered", a 503
`message_claim_unavailable` or a lost answer: a broker that claims its messages never delivers one
twice under one id. Forge records a refusal under that id, so a broker
that reads the message late does not run it.

### Durable event-log replay (full fidelity)

Every CLI frame a session produces — assistant text, thinking, tool_use,
tool_result, deltas — is durably captured to an append-only per-session event
log, whether or not any client socket was attached. This is the
strongest-fidelity transcript source and the right way to reconstruct history
after a reconnect:

```http
GET /api/v1/forge/sessions/{id}/log/head     -> {"latest_seq": 726}
GET /api/v1/forge/sessions/{id}/log?after=0  -> [ {seq, kind, role, payload, ts}, ... ]
```

Controller rules:

- Replay returns a JSON LIST ordered by `seq`; page with `after=<last seq>`
  until you reach `latest_seq`.
- `ts` is the EMISSION time stamped by the broker at capture, so replayed
  timelines reflect when things actually happened.
- The default read is the wire view. A room participant's reply, such as a Ravn
  coordinator's, is never a wire frame: it is stored only as a
  `conversation.turn` seed. To rebuild a room session's history, read
  `?show_internal=true&include_seeds=true` and fold the rows with `rebuild_turns`.
- Human turns are mirrored into the log too, so a pure log replay shows the
  full dialogue.
- History survives session deletion (no FK); there is currently NO retention
  policy, so operators of busy deployments should plan pruning.

### Read conversation history

```http
GET /api/v1/forge/sessions/{session_id}/conversation
```

This works for:

- a live session by proxying to the broker
- a stopped session by falling back to archived transcript data when available

Typical response shape:

```json
{
  "turns": [
    {
      "id": "1",
      "role": "user",
      "content": "Do the work"
    },
    {
      "id": "2",
      "role": "assistant",
      "content": "I changed three files."
    }
  ],
  "is_active": false,
  "last_activity": ""
}
```

The order of `turns` is the display order; do not sort it by `created_at`, role
or part type. A present-file card (an assistant turn with `metadata.present_file`
and one `present_file` tool part) sits where the agent presented it (LEX-2929).
The agent's turn is served as rows around its cards: for each tool call that
presented a card, the work up to and including that call (with its result and any
subagent work under it), then the card(s) it presented; then the rest. The row
before a card has a stable id derived from the presenting call, the same while the
turn runs and after it ends, and `metadata.present_file_fragment.call_id`. The rest
keeps the turn's id and its usage/cost/status, may have no parts, and while the turn
runs it is the `in_progress` row. A placed card carries
`metadata.present_file_placement` and never moves again. A card is placed by the call
the broker recorded when it was presented (`metadata.present_file_anchor`), even when
a human message was sent while the agent worked. Otherwise (older cards, or no single
open call) it is matched by name inside the agent turn that was open when it was
presented: the one call there that ran `present-file` with the card's exact file name
(or `--title`); several same-name cards and as many such calls pair in stored order.
A card that cannot be placed stays where it was stored, and never above a human
message it came after. `projection_revision` ends in `;presented-1` as soon as the
session holds any present-file card, and keeps it: every session with cards changes
revision once (with its first card, or on the first read after this shipped). Treat a
changed revision as a new order and drop any cached rows.

To read only the newest turns ("what is the session doing?"), pass `tail`:

```http
GET /api/v1/forge/sessions/{session_id}/conversation?tail=3&detail=shallow
```

The server reads only the end of the source. A live broker builds just its recent
page (capped at `conversation_recent_max_turns`, default 15), and a stopped
session's event-log rebuild reads only the newest frames. The response carries the
newest turns plus `tail` (the requested count). It has no paging cursors or
`window_offset`, and it has `total_turns` only when the source counted the whole
transcript. `tail` cannot be combined with `cursor`, `before`, `after`, `after_id`
or `turn_id`. It overrides `history_protocol` and `limit`, so a client can send
`?tail=3&history_protocol=2&limit=3&detail=shallow`: a server without `tail` ignores
it and answers with its protocol-2 recent page, which is also the newest turns.
Without `tail`, the response is unchanged. Check for `tail` (or
`history_protocol: 2`) in the response before trusting it as a tail.

### Bounded history pages: turns are never cut (LEX-1937)

`?history_protocol=2&detail=shallow&limit=N&max_bytes=B` returns a recent page;
its `older_cursor` / `refresh_cursor` / `continuation_cursor` continue it. The
rule for the byte budget is:

- **The budget only drops older whole turns.** Every returned turn is complete:
  `content`, `reasoning`, metadata and every part and tool call. Only the usual
  shallow elision applies (heavy `tool_result` content and `tool_use` input become
  lazy placeholders, loaded through `/tool-result/{tool_use_id}`).
- **A single turn larger than the budget is elided deeper, then returned whole**
  (LEX-2017). Without `part_paging`, every `tool_result` body and `tool_use` input
  whose placeholder is smaller than it becomes one (the same placeholder shapes,
  loaded through the same `/tool-result/{tool_use_id}`), whatever its size; every
  part and tool call stays. `AskUserQuestion` inputs stay whole. If even that does
  not fit, the shallow turn is returned whole as before (the page is then larger
  than `max_bytes`). A WebSocket replay whose frame would exceed
  `conversation_snapshot_max_bytes` is not sent; protocol 2 sends a `history_gap`
  (`snapshot_too_large`) and older clients get `conversation_history_too_large`,
  and both read the page over REST.
- **Within-turn paging, opt-in with `part_paging=1`** (REST, or the protocol-2
  WebSocket query). When one turn alone exceeds the budget, the page holds only
  that turn, restricted to the largest suffix of its complete parts that fits
  (at least one part; a part is never cut, so one part bigger than the budget is
  sent on its own). The turn carries
  `"part_window": {"offset": o, "end": e, "total": n}`, and the page keeps
  `window_offset = k`, `window_end = k + 1` (so `window_end - window_offset ==
  len(turns)` still holds). Its `older_cursor` names the same turn's parts
  `[0, o)`; following it returns the preceding parts, packed together with any
  earlier whole turns that fit, until `offset` is 0, after which `older_cursor`
  continues with earlier turns as usual. A page never starts on a `tool_result`
  whose `tool_use` is in an older page: a call and its result arrive together.
  `content` and `reasoning` ride only the fragment that holds the turn's last
  part (`end == total`); older fragments carry the identity, role, timestamps and
  metadata. A client merges fragments by turn `id`, prepending parts. A refresh
  of a fragment's `refresh_cursor` returns the same part range; a refresh of an
  interval whose last turn has grown past the budget returns its newest parts
  and a `continuation_cursor` for the rest. Cursors with a part range are the
  six-element protocol-2 cursor plus `[part_start, part_end]`; existing cursors
  are unchanged.
- **A page of the durable log carries the live session's state.** When a restarted
  broker could not rebuild its conversation, Forge serves its history from the event
  log (`history_source: "archive"`). The page still has the broker's `activity_state`,
  `activity_state_since` and `turn_started_at`, the running turn is `in_progress` as on
  a broker page, and `head_seq` is the newest position that both the page and the broker
  have reached. Its cursors page the same log. Without a broker (stopped, or not
  answering) none of the live fields are set and `head_seq` is null.
- **`history_preview` is legacy.** The server no longer sets it (or
  `history_ref`, `preview_omitted_parts`, `history_metadata_preview`): nothing is
  cut, so there is no preview. Old clients treat its absence as a complete turn.
  The full item read (`?turn_id=<id>` or `/conversation/turns/{id}`) still works;
  with `detail=shallow` it now keeps heavy tool results lazy.

Without `part_paging`, a client never receives a `part_window`, so clients that
predate it (web-next, earlier iOS/Mac builds) keep working: they get the whole turn,
deep-elided when that is what fits.

### Image tool-result previews

```http
GET /api/v1/forge/sessions/{session_id}/tool-result/{tool_use_id}/preview
GET /api/v1/forge/sessions/{session_id}/tool-result/{tool_use_id}/preview?max_edge=1200&image_index=1
```

The preview is a JPEG of an image tool result, scaled down to a longest edge of
`max_edge` pixels and never scaled up.

- `max_edge` is optional. Without it you get 400 px, as older clients always have.
- It must lie within the host's `tool_result_preview.min_edge` and `max_edge`
  (320–1600 by default). Anything outside those bounds is answered with **422**,
  never clamped.
- The response names the size it served:
  - `X-Preview-Max-Edge` is the bound used for the preview.
  - `X-Preview-Edge` is the JPEG's real longest edge, which is smaller when the
    source image is smaller.
- Each edge is cached separately, with `Cache-Control: immutable`.
- A 404 means the result is absent or not an image, so fall back to the full
  tool-result fetch. A 501 means the host has no Pillow.

### Read persisted transcript directly

```http
GET /api/v1/forge/sessions/{session_id}/transcript
GET /api/v1/forge/sessions/{session_id}/transcript/download?format=md
GET /api/v1/forge/sessions/{session_id}/transcript/download?format=json
```

Use this when:

- the session has already stopped
- you want the durable conversation record
- you do not care about live broker state

### Read archive metadata

```http
GET /api/v1/forge/sessions/{session_id}/archive
```

Useful for post-run harvesters.

## 12. Broker-side HTTP endpoints derived from `chat_endpoint`

If you have a live `chat_endpoint`, you can derive the live broker base URL:

- replace `ws://` with `http://`
- replace `wss://` with `https://`
- strip the trailing `/session`

Example:

```text
wss://host/s/123/session -> https://host/s/123
```

Useful live-broker endpoints:

| Method | Path | Purpose |
|---|---|---|
| `GET` | `<base>/api/conversation/history` | Live conversation history |
| `GET` | `<base>/api/capabilities` | Live transport capabilities |
| `GET` | `<base>/api/logs` | Recent broker logs |
| `GET` | `<base>/api/logs/aggregate` | Interleaved participant logs |
| `GET` | `<base>/api/diff/files` | Live changed-file summary |

Use the broker endpoints only when the session is running.

## 13. Event-history API

Use the event repository when you want durable evidence instead of transient SSE.

### Query per-session events

```http
GET /api/v1/volundr/sessions/{session_id}/events
```

Supported filters:

- `event_type`
- `after`
- `before`
- `limit`
- `offset`

Example:

```text
/api/v1/volundr/sessions/<id>/events?event_type=tool_use&limit=200
```

### Get event counts

```http
GET /api/v1/volundr/sessions/{session_id}/events/counts
```

### Get token timeline

```http
GET /api/v1/volundr/sessions/{session_id}/events/tokens?bucket_seconds=300
```

### Useful event types

Common session event types include:

- `message_user`
- `message_assistant`
- `file_created`
- `file_modified`
- `file_deleted`
- `git_commit`
- `git_push`
- `git_branch`
- `git_checkout`
- `terminal_command`
- `tool_use`
- `error`
- `token_usage`
- `session_start`
- `session_stop`

Use these events to answer questions like:

- Did the agent actually write files?
- Did it run tests?
- Did it commit or push?
- Did it call a git or shell tool?
- How much token budget did it burn?

## 14. PR, diff, and git inspection

### PR status

The safe route to use is:

```http
GET /api/v1/volundr/sessions/{session_id}/pr
```

Expected response shape:

```json
{
  "number": 42,
  "url": "https://github.com/acme/repo/pull/42",
  "state": "OPEN",
  "mergeable": "MERGEABLE",
  "checks": [
    {"name":"ci","status":"SUCCESS"}
  ]
}
```

Notes:

- returns `null` if no PR exists
- depends on local workspace git tooling in mini/local mode
- do not assume it exists in every deployment mode unless your operator guarantees it

### Diff helpers

Useful endpoints:

- `GET /api/v1/volundr/sessions/{session_id}/diff`
- `GET /api/v1/volundr/sessions/{session_id}/diff/files`
- `GET /api/v1/forge/sessions/{session_id}/diff`

Use diff endpoints when you want fast post-run inspection without reading the entire transcript.

## 15. Chronicles and timeline

Chronicles are the durable narrative summary of a session.

### Core chronicle endpoints

| Method | Path |
|---|---|
| `GET` | `/api/v1/forge/chronicles` |
| `POST` | `/api/v1/forge/chronicles` |
| `GET` | `/api/v1/forge/chronicles/{id}` |
| `PATCH` | `/api/v1/forge/chronicles/{id}` |
| `DELETE` | `/api/v1/forge/chronicles/{id}` |
| `POST` | `/api/v1/forge/chronicles/{id}/reforge` |
| `GET` | `/api/v1/forge/chronicles/{id}/chain` |
| `GET` | `/api/v1/forge/sessions/{session_id}/chronicle` |

### Who can see and change a chronicle

A chronicle keeps the owner and tenant of the session that produced it, even
after that session is deleted, and is scoped like `GET /sessions`:

- A caller sees its own chronicles, or every chronicle in its tenant as a
  tenant admin (`volundr:admin`). Other tenants' chronicles are never visible,
  and neither is a chronicle with no recorded tenant.
- A chronicle outside the caller's scope returns `404`, for reads and writes
  alike. `GET /chronicles` omits it, and `GET /chronicles/{id}/chain` leaves
  out the ancestors the caller cannot read.
- Writes also need the authorization policy to allow the action on the
  chronicle: `update` for `PATCH`, `delete` for `DELETE`, `start` for
  `reforge`, and `report_chronicle` / `report_timeline` for the session-keyed
  writes. A chronicle the caller can see but may not change returns `403`.
- With authorization configured, a request without an identity returns `401`.
- A reforged session belongs to the caller, not to the original owner.

### Chronicle fields that matter to a controller

- `summary`
- `key_changes`
- `unfinished_work`
- `repo`
- `branch`
- `model`
- `token_usage`
- `cost`
- `duration_seconds`
- `parent_chronicle_id`

Recommended use:

- use the chronicle as the final human-facing summary
- use `unfinished_work` to seed retry or follow-up tasks
- use the reforge chain to trace lineage across retries

### Timeline endpoints

| Method | Path |
|---|---|
| `GET` | `/api/v1/forge/chronicles/{session_id}/timeline` |
| `POST` | `/api/v1/forge/chronicles/{session_id}/timeline` |
| `GET` | `/api/v1/forge/chronicles/{session_id}/diff?file=...` |

The timeline follows its chronicle's scope. Appending an event creates the
session's chronicle if it has none yet, only after `report_timeline` is
authorized. The diff proxy needs `read` on the session itself.

Use timeline data for:

- understanding what happened without parsing the full transcript
- building agent scorecards
- classifying sessions as coding, review, research, or failure-heavy

## 16. How to decide whether a session has finished its work

This is the most important section.

Do not rely on a single signal.

A Tyr-style controller should combine:

- session activity
- session status
- conversation evidence
- optional PR evidence
- optional CI evidence
- chronicle availability

### Signals available

#### Hard failure signals

- `session_updated` with `status=failed`
- `session_updated` with terminal error details
- live WebSocket emits `error` and the session later stops or fails

#### Hard runtime-terminal signals

- `status=stopped`
- `status=archived`

These mean the runtime is over, but they do not by themselves prove the work succeeded.

#### Strong completion signals

- `session_activity.state == "idle"`
- `activity_metadata.turn_count >= 1`
- the last turn ended with a `result`
- the session transcript contains a substantive assistant answer
- a chronicle exists

#### Optional product-delivery signals

- PR exists
- CI checks passed
- commit history changed
- diff is non-empty

### The current Tyr heuristic

The existing Tyr activity subscriber effectively does this:

1. wait for `session_activity.state == idle`
2. debounce briefly
3. require that the session processed at least one turn
4. optionally require a PR
5. optionally require CI
6. increase confidence if the session has been idle beyond a threshold
7. fetch chronicle summary on completion

That is a good baseline for OpenClaw too.

### Recommended completion algorithm

Use this algorithm:

1. If session status becomes `failed`, mark the run failed.
2. If session status becomes `stopped` before any useful work appears, mark it failed or abandoned.
3. On `session_activity=idle`, wait 5 to 10 seconds before deciding.
4. Re-fetch the session object.
5. Re-fetch conversation history.
6. Check whether at least one user turn and one assistant turn exist.
7. Inspect `activity_metadata.turn_count` if present.
8. Optionally inspect PR status.
9. Optionally inspect event history for `tool_use`, `file_modified`, `git_commit`, or `message_assistant`.
10. If the run is a normal single-agent coding session and the evidence is sufficient, mark it complete.
11. Fetch the session chronicle and store it as the durable outcome.

### Recommended confidence model

Use a weighted confidence score rather than a boolean-only decision.

Example:

- base completion after idle plus at least one turn: `0.5`
- PR exists: `+0.2`
- CI passed: `+0.2`
- extended idle: `+0.1`

Cap at `1.0`.

Then choose your orchestration action:

- `>= 0.8`: completed
- `0.5 - 0.79`: likely completed, but review transcript or chronicle
- `< 0.5`: not enough evidence

### Example completion pseudocode

```python
async def evaluate_completion(api, session_id, latest_activity):
    session = await api.get_session(session_id)

    if session["status"] == "failed":
        return {"state": "failed", "confidence": 1.0}

    if latest_activity and latest_activity.get("state") == "idle":
        turns = latest_activity.get("metadata", {}).get("turn_count", 0)
        idle_seconds = latest_activity.get("metadata", {}).get("duration_seconds", 0)

        has_turns = turns >= 1
        confidence = 0.5 if has_turns else 0.0

        pr = await api.try_get_pr_status(session_id)
        if pr and pr.get("number"):
            confidence += 0.2
            checks = pr.get("checks", [])
            if checks and all(c.get("status") in {"SUCCESS", "PASSED"} for c in checks):
                confidence += 0.2

        if idle_seconds > 30:
            confidence += 0.1

        confidence = min(confidence, 1.0)

        if confidence >= 0.8:
            chronicle = await api.try_get_session_chronicle(session_id)
            return {
                "state": "completed",
                "confidence": confidence,
                "chronicle": chronicle,
                "pr": pr,
            }

        return {"state": "idle_but_unconfirmed", "confidence": confidence}

    if session["status"] == "stopped":
        chronicle = await api.try_get_session_chronicle(session_id)
        if chronicle:
            return {"state": "stopped_with_chronicle", "confidence": 0.6}
        return {"state": "stopped_without_clear_outcome", "confidence": 0.2}

    return {"state": "running", "confidence": 0.0}
```

## 17. Recommended controller state machine

Use this state machine in your orchestrator:

```text
NEW
  -> CREATED
  -> WAITING_FOR_RUNNING
  -> LIVE
  -> IDLE_PENDING_EVAL
  -> COMPLETED
  -> FAILED
  -> ABANDONED
```

Meaning:

- `NEW`: task exists but no session yet
- `CREATED`: session POST succeeded
- `WAITING_FOR_RUNNING`: session not interactive yet
- `LIVE`: session running and chat transport available
- `IDLE_PENDING_EVAL`: saw idle, waiting to confirm completion
- `COMPLETED`: finished with sufficient evidence
- `FAILED`: terminal runtime or outcome failure
- `ABANDONED`: operator stopped it or evidence is too weak

## 18. Recommended runtime loop

A robust loop looks like this:

1. Create session.
2. Subscribe to the global session SSE stream.
3. Wait for `session_updated` with `status=running`.
4. Open the live WebSocket at `chat_endpoint`.
5. Send the initial instruction.
6. Accumulate assistant streaming output from `assistant` and `content_block_delta`.
7. On `result`, persist the completed turn.
8. Watch for `session_activity`.
9. When `session_activity=idle`, debounce, then evaluate completion.
10. If incomplete, send another message or escalate.
11. If complete, fetch chronicle, transcript, events, diff, and PR status.
12. Stop or archive the session if your operating policy requires it.

## 19. Recovery rules

### SSE disconnect

- reconnect
- refresh all tracked sessions with `GET /sessions/{id}`
- do not assume missed events can be replayed from SSE

### WebSocket disconnect while session still running

- reconnect to `chat_endpoint`
- fetch `/sessions/{id}/conversation`
- rebuild in-memory turn state from history

### Session stops unexpectedly

- fetch transcript
- fetch chronicle
- fetch event history
- classify as completed, failed, or abandoned based on evidence

### Missing `chat_endpoint`

Interpret this as:

- session is not yet running
- session already stopped
- or provisioning failed

Do not try to chat until `chat_endpoint` is present.

## 20. What to persist in OpenClaw

For each tracked session, persist:

- `session_id`
- current `status`
- latest `session_updated` payload
- latest `session_activity` payload
- current assistant turn buffer
- final transcript summary
- chronicle ID and summary
- PR URL and status
- completion confidence
- orchestration state

This allows crash recovery without depending on SSE durability.

## 21. Minimum viable implementation

If you want the smallest useful controller:

1. `POST /api/v1/forge/sessions`
2. `GET /api/v1/forge/sessions/stream`
3. wait for `status=running`
4. connect to `chat_endpoint`
5. send `{"type":"user","content":"..."}`
6. read until `result`
7. watch for `session_activity=idle`
8. fetch `/api/v1/forge/sessions/{id}/conversation`
9. fetch `/api/v1/forge/sessions/{id}/chronicle`
10. optionally fetch `/api/v1/volundr/sessions/{id}/pr`

That is enough to implement a basic Tyr-like controller loop.

## 22. Recommended full implementation

For production behavior, support all of:

- session lifecycle APIs
- global SSE subscription
- direct live WebSocket consumption
- HTTP message proxy fallback
- conversation fallback
- transcript and archive retrieval
- event history queries
- chronicle and timeline retrieval
- PR and diff inspection
- reconnection and rehydration logic
- confidence-based completion

## 23. Final guidance for an AI orchestrator

If you are the controller:

- treat SSE as your trigger bus
- treat the session API as your source of durable state
- treat the chat WebSocket as your live execution stream
- treat chronicles as your final summary surface
- treat completion as an evidence problem, not a single-event problem

The most reliable pattern is:

> use SSE to know when to look,
> use HTTP to confirm facts,
> use WebSocket to observe the live turn,
> use chronicles and transcript to close the loop.
