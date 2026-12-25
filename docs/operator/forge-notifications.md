# Forge session notifications

Forge keeps one durable, cursor-ordered notification feed per node. Sessions, Forge
itself and operators all write into it. The web app, Lexi and external controllers read
it over REST and receive new entries live over the existing session SSE stream. Delivery
rules can forward selected notifications to external sinks, such as Telegram, push or a
webhook, through a durable outbox.

The binding interfaces are in
[`docs/forge/session-notifications-contract.md`](../forge/session-notifications-contract.md).
This page covers how to operate the feature.

## Where notifications come from

| Source | Kind(s) | How it is recorded | Dedupe key |
|---|---|---|---|
| `agent` | milestone, decision, attention, error, info | The model calls the Forge MCP `notify` tool. Skuld appends a notification turn to the session log, and Forge projects it when the log batch is appended. | `turn:{session}:{turn_id}:{kind}` |
| `system` | reply_ready | **Off by default** (`notifications.reply_ready.enabled`). When on: every final assistant reply (the same rule that drives the session inbox). The title is the reply's first line and the body is a bounded excerpt. | `turn:{session}:{final_turn_id}:reply_ready` |
| `system` | attention | A session starts waiting for its owner (a question, confirmation or permission request). | `attention:{session}:{state_since}[:{request_id}]` |
| `operator` | any except reply_ready | `POST /api/v1/forge/sessions/{id}/notifications` | `submit:{session}:{principal}:{idempotency_key}` |
| `agent` (direct) | milestone, decision, attention, error, info | The same direct submit made by the session itself with its own session credential, for example through the Forge-hosted MCP endpoint | `submit:{session}:agent:{owner}:{idempotency_key}` |
| `operator` | attention | A gate of a Ting step-engine run is waiting for a person. Ting submits it on a session of the run and resolves it when the gate is decided; see [workflow step sessions](workflow-step-sessions.md#gates-and-cancel). | `submit:{session}:{principal}:workflow-gate:{run}:{activation}` |

The notification id is a uuid5 of the dedupe key, so every retry maps to the same
notification. A retried log append, activity report or submit never creates a second
row, a second delivery or a second live event.

Projection from the session log runs after the idempotent insert and conflict detection,
and before the append is acknowledged. It always reads the stored rows back. A frame that
re-uses a stored seq with a different payload (a `log_conflict`) is never projected. The
insert and the delivery scheduling happen in one transaction, so a committed notification
always has its deliveries scheduled.

The attention key carries the pending `request_id` when the broker reports one. A second
question raised while a session is already waiting keeps the same `state_since`, and
without the request id it would be dropped as a duplicate of the first.

Ownership, meaning the owner, tenant, project, session name, engine and model, is copied
from the session row at projection time. Notifications have no foreign key to sessions, so
they outlive a deleted session.

## Reading the feed

All routes are under `/api/v1/forge`. The Guild facade serves the same paths.

| Method and path | Purpose |
|---|---|
| `GET /notifications` | The caller's feed. See the query parameters below. |
| `GET /notifications/read-state` | `{read_through_seq, revision, unread_count, head_seq}` |
| `PUT /notifications/read-state` | `{read_through_seq, expected_revision}`. The watermark only moves forward. A stale `expected_revision` returns `409`. A `read_through_seq` beyond the newest notification you can see returns `422`. |
| `GET /sessions/{id}/notifications?after=&limit=` | One session's notifications as a JSON list, ascending. Requires read access to the session. |
| `POST /sessions/{id}/notifications` | Direct submit: a `NotificationDraft` plus `idempotency_key`. Returns `201` for a new notification, `200` for a deduplicated one. `session_seq` is always null. Requires the session's `emit_event` permission, the same as appending to its log. The source is `agent` when the session submits for itself with its session credential, and `operator` otherwise. |
| `GET/POST /notifications/rules`, `PUT/DELETE /notifications/rules/{id}` | Your own delivery rules. |
| `GET /notifications/sinks` | Sinks a rule may name: `[{name, label, requires_integration}]` |
| `GET /notifications/{id}/deliveries` | Outbox rows for a notification you can see. |
| `GET /notifications/{id}/image[?variant=thumb]` | The notification's stored image or its thumbnail, for whoever can read the notification. `404` when none is stored. See [Images](#images). |
| `GET /notifications/{id}/attachments/{i}/thumb` | An attachment's thumbnail once rendered, for whoever can read the notification; `404` until then. See [Thumbnails](#thumbnails-posters-lex-3062). |

`GET /notifications` accepts these query parameters:

- `limit`: defaults to `notifications.default_page_size`, up to `max_page_size`.
- One cursor, never both:
  - `before=<seq>` pages newest first. The response's `next_before` is the next page's
    cursor, or null at the end.
  - `after=<seq>` pages ascending, for gap-fill after a reconnect.
- Filters: `kind` and `source` (comma-separated), `min_severity`, `session_id`,
  `project_id`, and `unread=true|false`. Unknown values return `422`.
- The response is `{items, next_before, head_seq, read_through_seq, unread_count}`. Each
  item is read through the host watermark or an individual acknowledgement. The counters cover your whole scope and
  ignore the filters.

**Scope.** A non-admin sees only notifications they own. A `volundr:admin` also sees every
notification in their own tenant, plus untenanted ones. The feed, the SSE filter and the
Guild facade all apply this one rule (`niuu.domain.notifications.notification_visible_to`).

**Ordering.** `seq` is a per-node `BIGSERIAL`. Each projection transaction takes a
transaction-scoped advisory lock before it inserts, so seqs become visible in increasing
order. A reader paging with `after=<seq>` therefore never skips a notification that
committed late. `created_at` is set from `clock_timestamp()` after the lock is taken, so it
increases with `seq`.

### Deep links into the transcript

Every notification carries `turn_id` (null when it has no turn). Resolve it with
`GET /api/v1/forge/sessions/{id}/conversation/turns/{turn_id}`: the response adds `index` and
`total_turns`, so a client opens the conversation window at that turn with
`?after=<index-1>`. The raw log read (`/sessions/{id}/log`) never returns
`conversation.turn` rows by design, so do not anchor on log sequence numbers.

## Live events

A new notification is broadcast on `GET /api/v1/forge/sessions/stream` as
`event: session_notification`. Its `data` is the notification without `read`. Forge sends
it only to the owner, or to an admin of the notification's tenant. A client without an
identity gets no notification events. Other event types are unchanged.

Every node applies the same rule. The Guild facade also re-checks each event before
forwarding it, so an older node cannot leak another owner's notification into the fleet
stream.

The stream is not durable. After a reconnect, fill the gap with
`GET /notifications?after=<last seen seq>`.

When Sleipnir is enabled, each new notification is also published as
`volundr.session.notification`. The payload is the notification, and its urgency follows
the severity: `critical` > `warning` > `info`/`success`. Consumers must honour `owner_id`.

## The Guild facade (all hosts)

Without `all_instances=true`, requests go to the host named by `instance_id`, or else to
the default (local) host. `scope=local` pins the embedded host.

`GET /notifications?all_instances=true` fans out to every visible host. It merges their
pages newest first by `(created_at, instance_id, seq)`, and each host's rows keep their
seq order.

- **Cursors** are opaque: unpadded base64url JSON of `{instance_id: seq}`.
  - `next_before` pages older. A host that is missing from it has nothing older left, and
    a `null` position means "from that host's newest".
  - `after` takes the same shape for gap-fill. Only the hosts named in an `after`
    cursor are read; send a host with seq `0` to read it from the start.
  - `next_after` is the gap-fill cursor to keep. It holds the newest seq per host.
- **Response fields.**
  - `unread_count` is summed across hosts, and the per-host counters are under
    `instances`.
  - The top-level `head_seq` and `read_through_seq` are `null`, because seqs are per
    host.
  - Each item carries `instance_id`, `instance_name` and `instance_slug`.
- **Failures.**
  - Hosts that fail or answer garbage are listed in `X-Forge-Unavailable-Instances`.
    They keep their cursor position so the next page retries them.
  - If every host fails, the response is `502`.
  - A request error that every host would repeat, such as a bad filter, is returned as
    is.

Read state works the same way:

- `GET /notifications/read-state?all_instances=true` returns
  `{unread_count, instances: {id: state}}`.
- `PUT /notifications/read-state` accepts either the single-host body or
  `{"instances": {id: {read_through_seq, expected_revision}}}`. If any host reports a
  revision conflict, the response is `409` with
  `detail: {conflicts: [...], instances: {...applied}}`.

Session routes go to the host that owns the session. Rules and sinks go to the selected
host (local by default). Deliveries are looked up on the host that holds the
notification. Image URLs on items the facade returns carry `instance_id=<host>`, and
`GET /notifications/{id}/image?instance_id=<host>` is proxied to that host (the default
host without it).

### Finding the Guild from a node

A node's own feed covers only that node: it has no `instances` and ignores
`all_instances`. A client that talks to a node directly asks it for its Guild:

```
GET /api/v1/forge/guild
{"guild_url": "https://yggdrasil.niuu.world",
 "instance_id": "ae40cfda-426a-46b4-a080-1ad668000859",
 "instance_name": "Valhalla", "instance_slug": "valhalla",
 "projects_url": "https://projects.yggdrasil.niuu.world"}
```

and reads the merged feed from `guild_url`, where this node's items and read state are
keyed by `instance_id`. The route is authenticated like every Forge route and answers
`404` when the node belongs to no Guild. The node also puts the same three
`instance_*` fields on every item of its own feed and on its live `session_notification`
events (`null` / absent when it belongs to no Guild).

The values come from the node's `guild:` config section:

- a host joined with `niuu join` gets them written by the CLI from the join response
  (`niuu guild heartbeat` fills them in for hosts joined before this);
- a cluster its Guild registers from configuration (the Guild's `niuu.instances`) sets
  the Volundr chart's `guild.url`, `guild.instanceId`, `guild.instanceName` and
  `guild.instanceSlug` from the Guild's registry (`GET /api/v1/niuu/targets/volundr`).

`projects_url` is where the owner reads their projects (a read-only page of a Ledger), from
`guild.projectsUrl` of the Volundr and Guild charts; `null` when there is none. Lexi takes the
address from here, so moving the page needs no new app.

A Forge node with `guild.url` but no instance keeps running: its items carry `null`
instance fields and only `GET /api/v1/forge/guild` reports it, with `503` and the remedy
(`niuu guild heartbeat --once` on a joined host, the chart's `guild.instance*` values on a
cluster). Through the Guild facade
the same route describes the Guild itself: `guild_url` is the Guild chart's `guild.url`
(its own public origin), and the instance is its embedded node, else its default node,
else `null`.

## Questions and runtime requests

An agent asks the user something with `notify`'s `question: true`, optionally with a
structured `ask: {items: [...]}` (questions with options, or actions the user reports as
done), and refers to an earlier question with `about_question: {id, action}`. Forge
stores these in the notification's metadata and serves them unchanged on the feed and
the live event; the user's answer is an ordinary message to the session. A system
`attention` item instead carries `input_request: {kind, request_id}`: the runtime request
(AskUserQuestion, confirmation, permission) the session is blocked on, answered in the
session's question card. Field rules: `docs/forge/session-notifications-contract.md` §12.

## Everyone who may answer is told

A notification that asks someone to decide or act (kind `attention` or `decision`, or a
producer-declared `question`: a workflow gate, a permission prompt, a question the session
is blocked on) is not only the session owner's. It also goes to every **approver of the
session**: project members with the `approver` or `owner` role, and people invited to the
session's room as `approver`. Viewers, contributors and invitees who have not accepted are
told nothing, and a session with no project and no invited approvers tells only its owner.
Other kinds (milestone, info, error, reply_ready) stay with the owner.

Each recipient gets **their own row**, with their own id, read state, feed position and
delivery rules (their push and chat rules, not the owner's). A copy names its original in
`copy_of` (null on the original, which stays the session owner's). The row exists, and is
delivered and broadcast, in the same transaction as the original, so the whole group is
recorded together or not at all. A retry of the producer's call adds no copies for someone
who became an approver since: an item already settled is never raised again.

**It settles for everyone.** Resolving any row of the group (by hand, `resolves`, a
milestone with the same `correlation_id`, or Ting settling a gate) resolves all of them,
and each is sent again on the live stream. When the session stops waiting for input, the
"needs your input" items are marked read for every recipient. Resolving a notification
does not decide the gate: the decision is still made, and checked, where it always was.

**Who sees what.** A reader sees their own rows. A tenant admin sees the original, not
one row per recipient. `GET /sessions/{id}/notifications` shows each person one row of the
item: their own copy if they hold one, else the original.

A question the agent puts to one named person (`ask_person`, see [Forge
MCP](forge-mcp.md#asking-a-person-ask_person)) is not fanned out: it is one row owned by that
person, open until the question is answered and then resolved with `Answered by <name>.`

Storage: migration `000120_forge_notification_copies` adds a partial index on
`metadata->>'copy_of'`; no column or table changes.

## Images

An agent attaches an image with `notify`'s `image` input: `{"file_id": …}` from
`present-file`, or `{"url": "https://…"}`, plus `alt`. Forge records the notification
immediately with `image_state: pending`, then copies the image once in the background
(the image worker) and stores the original plus a thumbnail in
`forge_notification_images`:

| `image_state` | Meaning | Item |
|---|---|---|
| `pending` | Forge has not copied it yet. | `image: null` |
| `ready` | Stored. | `image: {url, thumbnail_url, mime, width, height, alt}` |
| `failed` | The copy was refused or failed; the reason is in `image_error`. Not retried. | `image: null` |
| `null` | No image was attached. | `image: null` |

The live `session_notification` for a notification with an image is sent once its
image settles, so it carries the same `image` object as the feed.

A `file_id` image is read from the session's broker, so the session must still be
running when the worker copies it (normally within a second of the notify). A `url`
image must be https on every redirect hop and, by default, resolve only to public
addresses; set `notifications.images.allow_private_networks: true` to allow private
or tailnet hosts. Types: PNG, JPEG, GIF, WebP; at most 10 MiB and 40 megapixels.

| `image_error` | Likely cause |
|---|---|
| "session … is not running" / "no longer exists" | The session stopped before the copy; re-send with a `url` or present the file again. |
| "the session broker answered HTTP 404/410" | Unknown or expired present-file id. |
| "… sent text/html, not an accepted image type" | The URL is a web page, not an image. |
| "refusing …: it resolves to a non-public address" | A private or tailnet host; see `allow_private_networks`. |
| "… larger than 10485760 bytes" / "… more than 40000000 pixels" | Too large; send a smaller rendering. |
| "fetching the image timed out after …" | Slow source; see `images.fetch_timeout_seconds`. |

Pending copies left by a restart are claimed again after their lease. The worker logs
under `volundr.domain.services.notification_images`.

## Documents (attachments, LEX-3057)

An agent attaches the document it made (a digest in Markdown, a PDF, an HTML page, an
image) with `notify`'s `attachments`, up to 6 per notification, each a `file_id` from
`present-file` or an https `url`. Forge checks them when the notification is sent: an
unknown file, a file over 50 MiB, more than 100 MiB in all, or a URL it cannot copy
fails the send with a clear error, and nothing is kept. A full presented-file store is
the exception (design §10, LEX-3065): nothing is kept either, but the notification is
still sent, text-only, its body ending "Attachment not stored (storage full)". Text
only means no file at all: `attachments`, `image` and every `links[kind=file]` are
dropped, so nothing maps to an attachment later either. The submit API answers 507
`storage_full` with `detail.sent_text_only: true` and `detail.notification_id` (a
retry with the same key answers 200 with that text-only notification); the MCP
`notify` (and `forge-notify`, `present-file --notify`, also when the store is full
while they stage their files) succeeds with `attachments_error_code: "storage_full"`
and a warning. Do not send it again. The storage watch tells the owner (below).

Forge keeps attached files in the durable presented-file store, pinned so they outlive
the session (deleting the session does not delete them), forever. The app opens one
at `GET /api/v1/forge/notifications/{id}/attachments/{i}` (through the Guild facade
too, streamed, with range requests). The pinned bytes are under
`{presented_files.store.root}/_pinned/<sha256>` and count against
`presented_files.max_total_bytes`; on a filesystem without hard links a pin is a full
copy and is refused (`storage_full`) when it does not fit. Files staged for a send
that never got recorded are freed by a sweep after `unreferenced_grace_seconds`
(at least an hour); files a notification uses never are, even when that notification
is being recorded while the sweep runs. The per-session hourly budget counts only new
bytes (url copies and copied pins), not re-sends of presented files. The sweep reads
every presented file's metadata once per pass; on a store with very many files, raise
`sweep_interval_seconds`. `GET /health` shows the counters under `notification_attachments` (refusals,
rate limits, missing files, what was released and swept, failed sweeps).

`notify` also takes `details` (longer Markdown for the app), `sensitivity`, `delivery`,
`stream` (grouping, e.g. `digest`) and `supersedes` (a newer digest replaces the older
one in the same stream). `sensitivity` and `delivery` are stored and shown in the app's
feed only for now: push alerts ignore them until the push update (S3, LEX-3059), so a
`private` notification's title still shows on the lock screen. Configuration:

```yaml
notifications:
  attachments:
    enabled: true                 # off: the new fields are accepted and ignored
    fetch_timeout_seconds: 60     # deadline for all url copies of one send
    max_redirects: 3
    allow_private_networks: false # url attachments only from public https hosts
    session_staging_bytes_per_hour: 524288000  # new bytes per session; over it: 429
    unreferenced_grace_seconds: 86400          # >= 3600; then the sweep frees unused staging
    sweep_interval_seconds: 3600
guild_notification_attachment_timeout_seconds: 90  # Guild facade; > fetch_timeout_seconds when enabled
presented_files:
  enabled: true                   # required for attachments
  max_total_bytes: 5368709120
```

| Error code | Meaning |
|---|---|
| `attachment_not_found` (404) | The session never presented that file, or Forge has no durable copy of it. |
| `attachment_too_large` / `attachments_too_large` (413) | Over 50 MiB for one file / 100 MiB in all. |
| `attachment_url_refused` (422) | The URL could not be copied (reason in the message). |
| `attachment_rate_limited` (429) | The session added more than `session_staging_bytes_per_hour` of new bytes in the last hour. |
| `attachments_unavailable` (503) | `presented_files.enabled` is false on this Forge. |
| `storage_full` (507) | `presented_files.max_total_bytes` reached: raise it or free space. Nothing is evicted. A submit is still recorded text-only (`detail.sent_text_only`, `detail.notification_id`). |

Field rules and the wire shape: `docs/forge/session-notifications-contract.md` §14.

### Storage watch (LEX-3065)

Attached documents are kept forever, so the presented-file store only grows. Once a
day, at `run_hour_utc`, Forge measures it against `presented_files.max_total_bytes`
and tells the owner (`owner_id`) in the feed, from "Forge" (a `system` notice with no
session):

- At `threshold_percent` (80 %), one `info` notice, "Notification storage is 80 % full",
  with used and quota in the body. Once per crossing: it is sent again only after usage
  has dropped below the threshold and crossed it again.
- Full, measured at the daily run or met when Forge refuses a file with 507 (a present,
  an attachment, a pin) while the store is at its quota, one `error` notice,
  "Notification storage is full", at most once a UTC day until space is added.
- A file refused while the store still has room (it did not fit in what is left)
  shares that one `error` notice a day, worded for what happened: "Notification
  storage refused a file", with the file's size and the room left. It does not count
  as a crossing, so the 80 % notice still comes at the next daily run. The legacy
  image backfill's own copies never send it (only sends and presents do).
- Nothing is ever evicted or deleted. Freeing space (deleting sessions with presented
  files) or raising the quota is the owner's call.

The watch's state (armed or not, the crossings, the day of the last full notice, the
last measurement) is in `forge_storage_watch` (migration `000133_forge_storage_watch`),
and each notice's dedupe key comes from it, so a restart never sends one twice: the
full notice's key is its UTC day, the info notice's is the last run that found usage
below the threshold (`last_below_at`), so a crossing whose save failed is not sent
twice and a later crossing is never mistaken for it. A watch whose first run is
already above the threshold stores that run in `last_below_at` before it sends, so a
retry on a later day still makes the same key. A Forge
that was down at the hour measures at start instead. A run that fails is logged at
error, counted (`run_failures`) and tried again after `retry_seconds`. `GET /health`
shows `storage_watch`: `last_run_at`, `used_bytes`, `quota_bytes`, `percent`, `armed`,
`info_notices`, `error_notices`, `last_full_day`, `runs`, `run_failures`,
`refusals_seen`, `full_notice_failures`.

```yaml
notifications:
  storage_watch:
    enabled: true
    owner_id: dev-user      # whose feed the notices land in (the mini-mode owner)
    tenant_id: null
    run_hour_utc: 7
    threshold_percent: 80
    retry_seconds: 300
    adapter: volundr.adapters.outbound.postgres_storage_watch.PostgresStorageWatchStateRepository
    kwargs: {}              # extra constructor arguments; the pool is always passed
```

### Legacy images as attachments (LEX-3065)

A notification sent with `image` before attachments existed, or with `image: {url}`
(which S1 does not map; its bytes are copied after the send), has no attachment. A
background job gives each one `attachments[0]` (role `primary`, kind from the bytes),
so it reads and opens like a new image notification: the stored original from
`forge_notification_images` is kept in the presented-file store and pinned (the
session's own presented copy is used when it holds the same bytes), and its thumbnail
is queued for the attachment renderer. A failed image becomes a `missing` attachment
carrying the image's error. `forge_notification_images` is only read: old clients keep
their `image` object.

It is a job, not a migration, because the bytes must land in the store on disk. It is
idempotent (a notification with an attachment is never touched again) and runs at start
and every `interval_seconds`, which also picks up url images settled since. A full store
(used bytes at the quota) ends the pass at that image (logged at error, counted in
`storage_full`, tried again next pass; not counted as a refused send); it is never
recorded missing for lack of space. An image that alone does not fit in the room left,
while the store is not full, is skipped (logged at error, counted in `storage_full` and
`did_not_fit`) and the pass maps the rest; it is not parked, so every pass tries it
again and it is mapped once room is freed. The copy and the pin the job stored for an
image it then could not record (its pin refused, the insert failed) are removed again
(the pin only when no notification references it), so a failed image never holds room
and its retry stores it once; `copies_released` counts the images where something was
removed. Any other
error of one image is logged with its notification id and counted in `failures`, and
the pass goes on; an image that fails `max_row_failures` passes in a row is parked
(listed in `parked`, skipped until Forge restarts). `GET /health` shows
`notification_image_backfill`: `passes`, `mapped`, `missing`, `storage_full`, `failures`,
`did_not_fit`, `pass_failures`, `copies_released`, `parked`, `max_row_failures`,
`last_pass_at`.

On a filesystem without hard links each mapped image takes its size twice (the copy and
its pin); on one with hard links (ext4, APFS) once. Before the first run on a large
Forge, count the legacy images: `SELECT count(*), sum(octet_length(content)) FROM
forge_notification_images WHERE state = 'ready'`.

```yaml
notifications:
  attachments:
    image_backfill:
      enabled: true
      interval_seconds: 600
      batch_size: 20        # rows read per query (each carries its image bytes)
      max_row_failures: 3   # passes in a row one image may fail before it is parked
      adapter: volundr.adapters.outbound.postgres_notifications.PostgresLegacyImageBackfillRepository
      kwargs: {}
```

### From the shell: `present-file --notify` and `forge-notify` (LEX-3058)

Every session whose broker serves the Forge MCP has two commands in
`.skuld-tools/bin` (any engine: Claude Code, Codex, others). Both call the broker's
loopback `notify` tool route (`FORGE_NOTIFY_URL`), so they send exactly what the MCP
tool sends, with the same checks and errors; no other endpoint is involved.

- `present-file <path> --notify "title" [--summary …] [--private] [--passive]
  [--stream s] [--correlation-id id] [--supersedes id]` presents the file as before
  (its card in the conversation), then sends one `milestone` with that file as the
  primary attachment. Without `--notify` the command is unchanged. If the notify is
  refused, the card stays, the command exits 1 and says so. If Forge's store is full
  (507), no card is shown and the notification is sent text-only (exit 0, `presented:
  false`, `attachments_error_code: "storage_full"`).
- `forge-notify --kind K --title T [--body …] [--details-file x.md] [--attach a.pdf
  --attach b.png] [--attach-file-id pf_…] [--primary b.png|pf_…] [--private]
  [--passive | --delivery …] [--stream s] [--correlation-id id] [--supersedes id]
  [--idempotency-key k]`. Each `--attach` is staged like present-file (workspace or
  home, never `/tmp`, same message) but without a card (`POST /api/present-file` with
  `card: false`, whose refusals are coded: `path_outside_roots`, `file_not_found`,
  `not_a_file`, `file_too_large`, `storage_full`, `stage_failed`; a `storage_full`
  sends the notification text-only through the broker instead of failing);
  `--attach-file-id`
  carries a file already presented without a new copy. It prints
  `{notification_id, state, attachments}`; a refusal prints `{"status": "error",
  "stage": "attach"|"notify", "error": {status, code, …}, "staged": [{attach,
  file_id}]}` and exits 1 (2 usage, 3 not available). Questions (`question=true` with
  an `ask`) stay MCP-only.

Both check what the notify tool would refuse (kind, severity, delivery, lengths,
stream, key, attachment count and sizes; limits from `niuu.domain.notifications`)
before anything is presented or staged, so a bad call leaves no copy behind. With
`present-file --notify` a flag never takes the next flag as its value
(`--summary=--x` for a value that starts with `--`), and one path only.

`--idempotency-key` makes a send safe to repeat:

- Each `--attach` is staged with the key and its position (`idempotency_key`, `index`
  on `/api/present-file`), which gives it a fixed file id: a retry with the same bytes
  reuses the copy (`reused: true`). A copy Forge refused once (quota, a rotated
  token) is staged and uploaded again under the same id. Other bytes (a re-run that
  rebuilt the file) answer the stored notification (`{"duplicate": …}`, printed with
  exit 0) when Forge already has the key's notification, and are refused with 409
  `idempotency_key_conflict` only when it does not (one key is one notification).
- The notification gets a fixed turn id. A retry returns `state: duplicate` (with the
  first answer's `session_seq` and attachment receipts) only when Forge stored the
  first send. A send whose log entry Forge refused is sent again; one still
  unconfirmed answers `pending` again. After a broker restart the broker asks Forge
  (`GET /notifications?ids=…`); if it cannot, the call fails and nothing is sent.
  The attachment checksums of a duplicate rebuilt after a restart come from the
  session's staged copies (the feed does not carry them); `null` when none is left.
- If `present-file --notify` presents the file but the notification is refused, it
  prints the `forge-notify` command that sends the same notification (every option,
  quoted) with the presented copy (`--attach-file-id`).
- Different keys never wait for each other: each key has its own lock.

Both read `FORGE_NOTIFY_TIMEOUT_S` (the broker exports
`forge_mcp.broker_request_timeout_s`) as their HTTP timeout for notify and staging.

### Thumbnails (posters, LEX-3062)

After a notification is recorded, Forge renders a thumbnail of each image, PDF, HTML and
Markdown attachment in the background, so the phone can show a poster of the document.
The send never waits for it and never fails because of it. Other kinds (text, media,
office, other) get none: the app draws a type glyph.

| Kind | Thumbnail |
|---|---|
| image | Scaled down to 1024 px on its long side (EXIF orientation applied, first frame). |
| PDF | Page 1, by `pdftoppm` (poppler-utils), 1024 px on its long side. |
| HTML | The top 1024x1366 of the page in headless Chromium: JavaScript off, every request but the document itself refused (no images, styles, fonts, frames or redirects from the network or the disk). |
| Markdown | Rendered (CommonMark, tables, strikethrough; raw HTML escaped) in the Lexi preview style, then as HTML. |

Each render runs as its own process group (`python -P -s -m volundr.thumbnail_render`
with `PYTHONPATH` set to the tree the Forge itself imported, so the program is always the
server's own code; or `niuu platform thumbnail-render` in a compiled binary) with only
`HOME`, `PATH`, `LANG`, `TMPDIR` and `PYTHONPATH` in its environment. It has two hard
deadlines: `startup_timeout_seconds` (5 s) to load and say it is ready, then
`render_timeout_seconds` (1 s) for the render itself, counted from the request, so a
slow start (a compiled binary unpacking) never eats the render's second. Past either,
every process of the render (Chromium and pdftoppm included) is killed. Image and PDF
renders also run under `RLIMIT_AS` (`memory_limit_bytes`) and `RLIMIT_FSIZE`, Pillow
decodes only PNG, JPEG, GIF, WebP and HEIF, and an image over `max_image_pixels` is
refused (`too_many_pixels`). Chromium runs with its own sandbox and a throwaway profile
under `work_dir`. The result is re-encoded until it fits `max_bytes` (512 KiB): PNG when
it has transparency and fits, else JPEG from `jpeg_quality` down by `jpeg_quality_step`,
always ending at `min_jpeg_quality` (85, 75, 65, 55, 45, 40).

The worker claims a render only when one of its `max_concurrent_renders` slots is free,
so a lease covers one running render and never a wait in the queue. A timed-out render is
tried again at once while it has attempts left (`max_attempts`, 2); an unexpected error
leaves the claim to be retried after its lease; a render claimed more than `max_attempts`
times settles `failed` (`attempts_exhausted`, counted). Stopping Forge lets the renders
in flight finish and settle.

Each attachment's `thumb_state` is `pending`, `ready`, `failed` (refused, crashed or
timed out; `thumb_error` says why, and it is logged at error) or `none` (no thumbnail for
the kind, or it could not fit `max_bytes`: logged at error and counted as `too_large`).
The feed's `thumb_url` and `poster: {w, h}` are set only when it is `ready`. When the
last pending thumbnail of a notification settles and one is ready, the notification is
announced again on the live stream, once (settles of one notification take turns on
its row, so only the one that leaves none pending announces); while the notification's own image is still pending
it is not (the image worker announces it once the image settles, with the thumbnails
stored by then). A client that missed that announcement sees the thumbnail on its next
read of the feed (a settle does not move `seq`, as for images). `GET
/notifications/{id}/attachments/{i}/thumb` serves it (same read access as the
attachment, `nosniff`, `Cache-Control: private, max-age=86400, immutable`, `ETag` = its
sha256, 304) and answers 404 otherwise. Thumbnails are kept as long as the attachment.

Chromium is Playwright's `chromium-headless-shell` under `~/.cache/ms-playwright` (the
newest), else a system Chromium; `pdftoppm` is the one on `PATH`. When one is missing,
those kinds settle `failed` with the remedy (counted as `unavailable`), and `/health`
shows `renderer.chromium: null` or `renderer.pdftoppm: null`. A path set in configuration
that does not exist stops Forge at start. At start the renderer renders one Markdown page
(`warm_up_timeout_seconds`) so its font caches exist before the first real render;
`renderer.warmed_up` shows whether that worked.

In Kubernetes, run the renderer in a pod of its own
(`notificationThumbnails.renderer.enabled=true` in the Helm chart). Chromium's sandbox
cannot start under the `RuntimeDefault` seccomp profile, and without it the files
Chromium opens must not share a pod with Forge's secrets. The chart then deploys
`<release>-thumbnails` from the same image (it carries `chromium-headless-shell`,
`pdftoppm` and fonts) with no secrets, no service account token and no outbound network,
and points Forge at it with
`adapter: volundr.adapters.outbound.http_thumbnails.HttpThumbnailRenderer`. The limits
above travel with each file. While it cannot be reached the render is tried again after
its lease, and `/health` shows `renderer.reachable: false`. The CNI must enforce
NetworkPolicy.

The renderer's `work_dir` must be writable. When it cannot be created (a read-only root
filesystem), Forge still starts: thumbnails are off, one error line names
`notifications.attachments.thumbnails.kwargs.work_dir`, and `/health` shows
`notification_thumbnails: {"enabled": false, "reason": …}`. The Helm chart puts it on
the `/tmp` scratch volume (`notificationThumbnails.workDir`,
`/tmp/notification-thumbnails`). That case settles nothing: the renders stay pending
for a replica that can render them, or for this one once it is fixed. With
`enabled: false` (the operator's decision), renders left pending by an earlier run and
held by no worker (no lease, or an expired one) are settled `none` at start; a render
another replica is working on keeps its claim.

`GET /health` shows `notification_thumbnails`: `enabled`, `claimed`, `rendered`,
`failed`, `timed_out`, `retried`, `attempts_exhausted`, `none`, `too_large`,
`unavailable`, `missing_bytes`, `announced`, `loop_errors` and the `renderer` (tools
found, sandbox, deadlines, warm-up).

The renderer is a dynamic adapter: `adapter` is its class path and `kwargs` its own
settings (empty by default). It is also given `timeout_seconds` (=
`render_timeout_seconds`), `startup_timeout_seconds`, `max_edge`, `max_bytes`, the JPEG
qualities and the viewport. Only the default renderer gets the defaults shown below;
keys set in `kwargs` replace them one by one. Another adapter gets exactly its `kwargs`.

```yaml
notifications:
  attachments:
    thumbnails:
      enabled: true                 # off: new attachments get none; rendered ones stay served
      adapter: volundr.adapters.outbound.subprocess_thumbnails.SubprocessThumbnailRenderer
      kwargs:                       # the default renderer's own settings (defaults shown)
        work_dir: ~/.niuu/notification-thumbnails   # must be writable (Helm: /tmp/...)
        warm_up_timeout_seconds: 30.0
        chromium_path: ""           # empty: look for one
        chromium_sandbox: true      # off only where Chromium's sandbox cannot start
        pdftoppm_path: ""           # empty: the one on PATH
        memory_limit_bytes: 2147483648   # RLIMIT_AS of image and PDF renders
        max_image_pixels: 64000000  # more: failed (too_many_pixels)
        max_reported_blocked_urls: 10    # refused requests listed per render (all counted)
        max_reported_url_chars: 200
      render_timeout_seconds: 1.0   # hard deadline per render, from the request
      startup_timeout_seconds: 5.0  # hard deadline for the renderer to load
      max_attempts: 2               # a timeout is tried once more
      max_concurrent_renders: 2     # each HTML/Markdown render is one Chromium
      poll_interval_seconds: 30.0   # a send wakes the worker at once
      lease_seconds: 60.0           # > startup_timeout_seconds + render_timeout_seconds
      max_edge: 1024
      max_bytes: 524288             # over it even at min_jpeg_quality: none (too_large)
      jpeg_quality: 85
      min_jpeg_quality: 40          # always tried last
      jpeg_quality_step: 10
      viewport_width: 1024
      viewport_height: 1366
      max_error_chars: 1000
```

## Speak intent

An agent may ask for a notification to be spoken aloud on the owner's phone with
`notify`'s `speak` input: `{"text": "…", "priority": "now" | "next_window"}`. `text`
is what is said (trimmed, 1–600 characters); `priority` defaults to `now`. Any agent
kind may carry it, never `reply_ready`. An invalid intent is refused (MCP tool error,
HTTP 422) and nothing is recorded.

Forge only stores the intent and returns it as `speak` on every item (the feed, the
per-session list and the live `session_notification` event; `null` when absent). It
does not deliver or speak anything: the Lexi agent service reads the feed and decides
whether and when the phone speaks. The web shows a "Spoken" badge on such items.
Field rules: `docs/forge/session-notifications-contract.md` §13.

### Spoken reports (LEX-3067)

When the voice client has spoken a notification's `speak`, it tells the node that
recorded the notification. Forge stores the time once, serves it as `spoken_at` on
every item (the app draws "Spoken 14:02"), and the push gateway then sends that
notification's phone alert **passive** (no sound, no double ding).

**Request**

```
PUT /api/v1/forge/notifications/{notification_id}/spoken
Authorization: Bearer <the owner's token>      # user JWT or PAT; never a session credential
Content-Type: application/json                 # the body is optional

{"spoken_at": "2026-12-09T14:02:11Z"}          # optional; omitted = when the report arrives
```

- Send it to the node that recorded the notification. Through the Guild facade, add
  `?instance_id=<the item's instance_id>` (without it the facade's default node is used),
  as for `/resolve` and `/read`; the answer carries `instance_id`. A client talking to
  the node's own `/api/v1/forge` needs no parameter.
- `spoken_at`: ISO 8601 **with a timezone**. It must lie between the notification's
  `created_at` and now, give or take `notifications.speak.spoken_max_skew_seconds`
  (60 s by default). A time ahead of now (the allowance is for client clock drift) is
  stored as now. Prefer omitting it: Forge then stamps the time it received the
  report. No other keys are accepted.
- Only the owner may report (`owner_id` = the caller), and only for a notification that
  carries `speak`.
- Session credentials (`forge_session` tokens) are refused (403): an agent cannot claim
  its own notification was heard.

**Responses**

| Status | When | Body |
|---|---|---|
| 200 | Stored, or already stored | The notification item (the feed shape) with `spoken_at` set |
| 404 | No such notification, or it is another owner's (not told apart) | `{"detail": "Notification not found: …"}` |
| 409 | The notification carries no `speak` | `{"detail": "… carries no speak …"}` |
| 422 | `spoken_at` has no timezone, lies outside the window above, or the body has unknown keys | `{"detail": …}` naming `notifications.speak.spoken_max_skew_seconds` |
| 401 / 403 | No credential / a session credential | |

**Idempotency.** The first report wins. A repeat (with or without a different
`spoken_at`) answers 200 with the stored item unchanged and sends nothing. Retrying a
request that failed with a network error is therefore always safe. The first report
re-sends the item on the live stream (`session_notification`), so open clients replace
it; a repeat does not.

**Ordering with the push.** The gateway may decide the alert before the report arrives.
The rule is a short, bounded hold:

1. A notification whose `speak.priority` is `now` and that is not spoken yet is held
   until `push.gateway.alerts.speak_hold_seconds` (20 s by default) after its
   `created_at`. One read later than that is not held at all. A `created_at` ahead of
   the gateway's clock (a node whose clock runs fast) counts from the gateway's now, so
   no hold lasts longer than `speak_hold_seconds`. The hold must be below
   `alerts.max_age_seconds` (900 s; start is refused when both are set and it is not).
   Left unset, it is 20 s or half of `max_age_seconds`, whichever is smaller, so an
   older config with a small `max_age_seconds` still starts.
2. When the hold ends (and for any notification with `speak`, held or not), the gateway
   reads the item again from its node right before its own decision (one item at a
   time per node: read, decide, send, then the next). One already past
   `max_age_seconds` is settled stale without a read. Read by then: no alert.
   Spoken: the alert goes **passive**. Not spoken: it alerts as usual, and
   `speak_holds_timed_out` counts it (once per held alert, only one that was really
   held). If the node does not answer that read, the alert is retried with the usual
   backoff, and no sooner than the node's `node_retry_seconds`, never decided blind.
   One failed read sets the node aside (`speak_reread_failures` counts failed reads),
   so its other alerts are not read one by one. A node that no longer has a
   notifications feed cannot report: its held alerts are decided at once. Nodes run
   side by side, next to the alerts that need no read, so a slow node delays only its
   own held alerts, by at most one re-read each before each decision. The decisions
   themselves (rate limit, stream cap, send) run one at a time.
3. A report that arrives after the alert went out is stored and shown (`spoken_at`);
   nothing is pushed again.
4. A notification without `speak`, or with `priority: next_window`, is never held.

For the voice client this means: report as soon as the words have been said (socket or
CallKit). Within the hold the phone gets one quiet alert; later, the phone may already
have rung once.

`spoken_at` is one of the rich keys: while `notifications.attachments.enabled` is off
the item keeps its old shape without it, and the report is still stored but not shown.
The gateway holds an alert only when the node's feed item carries the `spoken_at` key:
a node with rich notifications off, or one running a Forge older than LEX-3067, can
never report, so its alerts go out at once, as before.

**Speak text** is only ever the `speak.text` the agent sent. Forge never adds `details`,
the body, or attachment content to it, and the push gateway never sees or stores the
words (it keeps the priority and `spoken_at` only).

## Resolving notifications (LEX-1442)

An alarm should stop alarming once its incident is over. A notification carries
`resolved` (bool), `resolved_at`, `resolved_by_notification_id` (the notification that
closed it; null when no notification did) and `resolution` (the operator's text, or
what the gate's decision was). A notification is resolved at most once: the first
resolution is kept.

Ting resolves a review gate's notification when the gate is decided; see
[workflow step sessions](workflow-step-sessions.md#gates-and-cancel). A
person or an agent can also resolve one in three ways:

- **By incident.** Give every notification about one incident the same `correlation_id`
  (a ticket or PR number: one incident = one id). A later `milestone` with that id
  resolves the owner's earlier **attention** and **error** notifications, and anything
  **critical**, for that id. Earlier info, decision and milestone items stay as they
  are.
- **Explicitly.** `notify` (and `POST /sessions/{id}/notifications`) accept
  `resolves: [...]`, up to 20 refs:
  - a notification id resolves that notification;
  - any other string is a correlation id, and resolves every earlier notification of
    that incident, of any kind.

  Only the same owner's notifications are touched. The refs are served back as
  `resolves`.
- **By hand.** `PUT /api/v1/forge/notifications/{id}/resolve` with an optional
  `{"resolution": "…"}`. It is idempotent, and on a Guild host it is forwarded to the
  node that holds the notification. Session credentials are refused (403); a session
  resolves through `resolves` instead.

**Reading:**

- `GET /notifications?unresolved=true` returns only open notifications, and
  `unresolved=false` only resolved ones. Without the parameter the feed is unchanged.
- The Forge MCP `list_notifications` defaults to `unresolved=true`: an agent checking
  what is still open does not see finished incidents. Pass `unresolved=false` or `null`
  to see them.
- When a notification is resolved, Forge sends it again as `session_notification`
  with the resolved fields, so clients replace it in place.

**Not done in Forge (other lanes):**

- collapsing resolved items under their milestone in the apps;
- the control plane's Needs-you counts and the voice summaries;

**Stale.** An unresolved attention, error or critical notification is served with
`stale: true` when both of these hold:

- it is older than `notifications.stale_after_seconds` (4 hours by default);
- its session has posted a newer milestone.

The session moved on, so the alarm is probably over even though nothing resolved it.
The flag is computed when the feed is read, with one grouped query per page, and never
stored. It resolves and hides nothing: clients grey the item out, and voice summaries
say "stale, from 05:12".

Storage: migration `000098_forge_notification_resolved`. It adds three nullable
columns, which rewrites nothing, and a partial index on `(owner_id, correlation_id)`
for unresolved rows.

## Delivery rules and the outbox

A rule selects notifications from its owner and names a sink:

```json
{"name": "Decisions to Telegram", "enabled": true,
 "match": {"kinds": ["decision", "attention"], "min_severity": "warning",
           "sources": [], "project_ids": [], "session_ids": []},
 "sink": "integration", "integration_connection_id": "conn-123",
 "config": {"rate_limit": {"max_count": 10, "window_seconds": 3600}},
 "quiet_hours": {"start": "22:00", "end": "07:00", "timezone": "Europe/London",
                 "allow_min_severity": "critical"}}
```

- In `match`, an empty list means "any".
- `sink` must be one of the configured `notifications.sinks` names. The exception is a
  rule that sets `integration_connection_id`: that must be one of the caller's enabled
  messaging integrations, and its credentials and adapter are used. Such rules use the
  sink name `integration`.
- `quiet_hours` is a daily window in an IANA timezone. A window whose start is after its
  end spans midnight.
- `config.rate_limit` caps the deliveries per rule within a window.

When a notification is recorded, every matching enabled rule gets a `pending` row in
`forge_notification_deliveries`, in the same transaction. Nothing is delivered externally
unless a sink is configured and a rule selects it.

### How the dispatcher settles a delivery

The outbox dispatcher is a background loop in every Forge host
(`notifications.dispatcher.enabled`, on by default; it is idle until a rule exists). Each
poll it claims up to `batch_size` due rows with `FOR UPDATE SKIP LOCKED` and a lease of
`lease_seconds`, then settles each one:

| Outcome | Status | When |
|---|---|---|
| Sent | `delivered` | The sink accepted it. `delivered_at` is set. |
| Held back | `suppressed` | The rule was disabled after scheduling, quiet hours applied, the rate limit was reached, or the sink declined it (see push below). `last_error` holds the reason. |
| Transient failure | `failed` | A 408/425/429/5xx response, a network error, a timeout, or a sink that is not configured on this host. Retried at `next_attempt_at`. |
| Permanent failure | `dead` | Any other 4xx, a missing or disabled integration, a missing credential, or `max_attempts` reached. Never retried. |

- **Order of checks, at claim time:** the attempt count, the rule's `enabled` flag, quiet
  hours, the rate limit, sink resolution, then the send. A suppressed row is kept for
  audit and never retried.
- **Quiet hours** are evaluated in the rule's timezone. Notifications at or above
  `allow_min_severity` (default `critical`) are still delivered.
- **Rate limit.** `config.rate_limit` = `{max_count, window_seconds}` counts the rule's
  `delivered` rows in the trailing window. Rules without one use
  `notifications.dispatcher.default_rate_limit` (60 per hour; `null` turns the default
  off). Messages over the limit are `suppressed`, not delayed. Several dispatchers
  counting at once can overshoot by at most one poll's worth of sends.
- **Backoff.** Retry *n* waits `backoff_base_seconds × 2^(n-1)`, capped at
  `backoff_max_seconds`, spread by ±`backoff_jitter_ratio`. A provider's `Retry-After`
  (Telegram's `retry_after`) is honoured when it asks for longer.
- **Leases and crashes.** A send runs for at most `send_timeout_seconds`, and only starts
  while at least that much of its lease remains, so a slow batch never overlaps a
  re-claim. If a host dies mid-send, the row stays `claimed` until its lease expires, and
  then any dispatcher re-claims it. Every settle is fenced by `(delivery id, attempts)`,
  so a worker whose lease expired cannot overwrite a newer claim.
- **At-least-once.** A send that timed out, or a crash between a send and its settle, is
  sent again. Webhook receivers should de-duplicate on `X-Niuu-Delivery`.
- **Shutdown.** Stopping Forge stops polling and gives in-flight sends
  `send_timeout_seconds` to finish. Anything left is re-claimed after its lease.

Any number of Forge hosts can share one database. Each row is sent by exactly one of
them.

## Delivery setup

### Telegram, through the owner's integration

Telegram needs no Forge config. Each user connects their own bot:

1. Create a bot with @BotFather and note its token. Add the bot to the chat, group or
   channel that should receive messages, and find the chat id (for example, send a
   message and read `getUpdates`).
2. In the web app, open **Settings → Integrations**, add **Telegram**, and enter the bot
   token and chat id. This stores the credential in the credential store and creates a
   `messaging` integration connection owned by the user. `message_thread_id` in the
   connection config posts to a forum topic.
3. In **Notifications → Rules**, create a rule whose sink is **Messaging integration**
   and pick the Telegram connection (`sink: "integration"`,
   `integration_connection_id: <connection id>`).

The dispatcher resolves the connection at send time. It checks that the connection
still exists, belongs to the rule's owner, is enabled and is a messaging integration,
loads its credential, and builds the sink named for the connection's slug in
`notifications.integration_sinks` (Telegram maps to
`niuu.adapters.notifications.telegram.TelegramNotificationSink`). The same connection keeps
working for Ting's run notifications. Connections created before this release, whose
stored adapter is empty or the old `ting.adapters.telegram_notification…` path, resolve
the same way.

Messages use Telegram HTML: a severity emoji and bold title, an italic context line
(severity, kind, session, host), the body, the notification's links, and **Open session
in Forge**. All text is escaped. Bodies are shortened to fit Telegram's 4096-character
limit. Telegram 429 and 5xx responses are retried (honouring `retry_after`). Other
errors, such as a wrong token (401), a bot removed from the chat (403) or an unknown chat
(400), make the delivery `dead` with Telegram's description.

### Webhook sink (operator-configured)

```yaml
notifications:
  sinks:
    - name: ops-webhook
      label: Ops webhook
      adapter: niuu.adapters.notifications.webhook.WebhookNotificationSink
      url: https://hooks.example.com/forge
      timeout: 10                          # seconds, optional
      headers: {X-Team: platform}          # optional extra headers
      secret_kwargs_env:
        secret: FORGE_OPS_WEBHOOK_SECRET   # env var holding the HMAC secret
```

Each delivery is a `POST` with `Content-Type: application/json`:

```json
{"type": "forge.notification", "version": 1, "delivery_id": "…", "attempt": 1,
 "notification": {"id": "…", "kind": "decision", "severity": "warning", "source": "agent",
   "title": "…", "body": "…", "owner_id": "…", "session_id": "…", "session_name": "…",
   "resident_id": null, "resident_session_id": null, "host": "…", "project_id": null, "url": "https://forge…/volundr/session/…",
   "links": [{"label": "PR", "url": "…", "kind": "pr"}], "engine": "claude",
   "model": "…", "correlation_id": null, "created_at": "ISO-8601"}}
```

Headers: `X-Niuu-Event: forge.notification`, `X-Niuu-Delivery: <delivery_id>` (stable
across retries) and, when a secret is set, `X-Niuu-Signature: sha256=<hex>`: the
HMAC-SHA256 of the exact request body. Verify it before trusting the payload. Any 2xx
is success. Redirects are not followed and count as permanent failures.

Users can also connect a webhook as a messaging integration (slug `webhook`, config
`url`, credential `secret`) and target it with an integration rule.

### Push (opt-in)

This is the per-node outbox sink. For the iPhone app (alerts for every Guild node, Live
Activity and widgets) use the push gateway instead: see
[Apple push](#apple-push-the-push-gateway).

```yaml
notifications:
  sinks:
    - name: push
      label: Forge app push
      adapter: volundr.adapters.outbound.push_notification_sink.PushNotificationSink
      max_body_chars: 280                  # optional
push:
  enabled: true                            # the needs-input push (below)
  attention_sink: push                     # default; must name a notifications.sinks entry
  adapter: volundr.adapters.outbound.push_channels.ApnsNotificationChannel
  kwargs: {team_id: ABCDE12345, key_id: KEY1234567, bundle_id: com.niuu.forge}
  secret_kwargs_env: {private_key: APNS_PRIVATE_KEY}
```

The push sink delivers through the channel configured under `push:` (APNs, the webhook
relay, or the logging default) to the devices the owner registered. A rule that
targets it is the only way a notification reaches a phone.

**Needs-input push.** With `push.enabled`, the "session needs you" push is delivered by
this outbox like any other notification, so it is retried, recorded per delivery, and
honours quiet hours and rate limits. When an owner registers a device
(`POST /api/v1/forge/devices`; on a Guild this registers the device on every visible
node, and fails if any node does not accept it, so the app registers again), Forge gives
them a **Needs-input pushes** rule:
`attention` notifications raised by Forge itself (`source: system`) → the sink named by
`push.attention_sink`. Forge adds it only when the owner has no rule for that sink yet
(enabled or not), so owners opt out by disabling it and keep any rule they made
themselves. If the rule cannot be added, the registration answers 500 and the app
registers again. `push.enabled` needs `notifications.enabled` and the named sink; Forge
refuses to start without them. Delivery runs on every host where
`notifications.dispatcher.enabled` is on.

In the Volundr Helm chart, set `push.enabled`, `push.adapter`, `push.kwargs` and
`push.secretKwargs` (`{kwarg, secretName, secretKey}`, mounted as `PUSH_SK_<KWARG>`).
The chart adds the push sink named by `push.attentionSink` to `notifications.sinks`
unless you already configured one by that name.

**Devices.** Niuu keeps integrations and their secrets in one place, and push follows
that everywhere (mini mode too):

- An app install is the owner's **messaging integration** connection (slug
  `push-device`), listed with their other integrations. Disabling it stops every push to
  that install; removing it removes its tokens.
- **Every token** of the install (alert, Live Activity, push-to-start, widget) is kept in
  the credential store, through `credential_store` (OpenBao on the clusters; any
  `CredentialStorePort`). The alert token sits under the connection's own credential name,
  the others under names derived from it and their kind (and, for a Live Activity, its
  activity).
- The `device_tokens` table keeps only what the push gateway queries and locks: the kind,
  the environment, the activity, the throttle columns, the connection and the credential
  name, and the token's SHA-256 (so a token that moves to another account is found). Never
  the token.

Push devices are never attached to sessions and are not built as Ting channels.
`push.device_registry` (chart `push.deviceRegistry`) is kept for configurations that name
it: `auto` and `integrations` mean this registry, and `postgres` is refused at start.
Migration `000101_push_device_registry` leaves the tokens that `device_tokens` held before
it in place, and Forge moves each into the credential store (creating the owner's device)
at its next start, then clears it from the row. The migration refuses to run while the
table holds a token of another kind than `alert`, which names no install: run
`DELETE FROM device_tokens WHERE kind <> 'alert'` first (the app registers those again).

The APNs signing key belongs to the app, not to a user or tenant, so it is platform
configuration like any other app-wide secret: keep it in the cluster's secret source (for
example Doppler through an ExternalSecret) and hand it to `ApnsNotificationChannel` with the
chart's `push.secretKwargs`:

```yaml
push:
  enabled: true
  adapter: volundr.adapters.outbound.push_channels.ApnsNotificationChannel
  kwargs: {team_id: TEAMID, bundle_id: com.niuu.lexi.chat}
  secretKwargs:
    - {kwarg: key_id, secretName: volundr-apns, secretKey: key-id}
    - {kwarg: private_key, secretName: volundr-apns, secretKey: private-key}
```

A device that
registers with `environment` (`sandbox` for development builds, `production` for
TestFlight/App Store) is pushed through that APNs host; otherwise the channel default
(`use_sandbox`) applies. APNs requires HTTP/2, which the `httpx[http2]` extra provides.

With the push gateway (`push.gateway.enabled`) the gateway owns Apple push for the whole
Guild: it alerts for every notification of every node, the needs-input moment included,
so no "Needs-input pushes" rule is given and `push.adapter` stays at its default, on the
gateway node and on every other node. A node that still pushes alerts itself (`push.enabled`
with a push adapter) says so in its feed, and the gateway then leaves that node's alerts to
it (each such alert is `suppressed` with the reason, and the node is listed under
`self_pushing_nodes` in `GET /push/status` and logged at error), so a phone never gets the
same alert twice. Switch push off on that node to have the gateway alert for it. Only the
gateway node takes the token kinds besides `alert` (`capabilities.push_installs` in
`GET /feature-flags`); another node answers 422 for them.

A node that stops pushing through its own sink (the gateway is switched on, or
`push.enabled` off) still holds the "Needs-input pushes" rules it gave owners while it did.
At startup it deletes them, with their delivery history, and logs how many: each would
otherwise fail every delivery against a sink the node no longer has. Only those rules go,
recognised by the id Forge derives from the owner; a rule an owner wrote for that sink stays
and fails loudly until they change it. Nothing is deleted while the sink is configured.

APNs results: delivered if at least one device accepted. It is retryable when every
device failed transiently (429/5xx, network). It is `dead` when the owner has no iOS
alert tokens or APNs rejected them all. The channel (`ApnsNotificationChannel`) reads its
key from `private_key_path` (the `.p8` file) or, as PEM text, from `private_key`
(`secret_kwargs_env`); it sends only to `alert` tokens, each on the APNs host of its
`environment`.

### Deep links

Messages link back to `notifications.public_web_url`, or else the host's public origin,
with `session_link_path` (default
`/volundr/sessions/{session_id}#notification-{notification_id}`, which opens the session
at the notification's card) or `feed_link_path` for sessionless notifications. Set
`public_web_url` whenever Forge is reached through a proxy or a public hostname. Relative
notification links (`/volundr/…`) are made absolute against the same base.

## Apple push (the push gateway)

With the push gateway, a notification recorded on **any** node of a Guild reaches the
owner's iPhone while the app is closed, in four ways:

- an **alert** that opens the notification in the app (for the kinds that need the user);
- a **Live Activity** update carrying the Guild's newest notifications (or a
  push-to-start when no activity is running, if enabled);
- a **widget** reload;
- a silent **background** push that lets iOS wake the app.

Any Forge server turns this on with configuration: its APNs key, key id, team id and the
app's bundle id, the switch, and on an authenticated Guild the gateway's delivery
credential. Nothing in it is specific to one server.

The same gateway alerts for the needs-input moment, from the `attention` notification
every node records, so the per-node needs-input push (`push.adapter`) is not used with it.

### One gateway per Guild

One node, the **gateway**, holds the APNs key and the state of every registered token. It
reads every node's feed through the Guild API on `push.gateway.guild_url` (the node list
from the registry, `GET /api/v1/niuu/instances`, and each node's notifications from
`GET /api/v1/forge/notifications?view=delivery`) and sends the pushes for all of them, for
every owner and every org. The other nodes need no key and no push configuration (push
off), and this release for the delivery view: the gateway sees their notifications already
tagged with the node (`instance_id`) the app uses in its links. A node on an older release
answers without the view; its reads fail with that reason under `unreachable_nodes` and
its notifications are pushed once it is upgraded.

The Guild registry marks the gateway: its entry has `config.push_gateway: true`, and no
other entry does. The Guild sends the token kinds only the gateway uses there, and the
gateway checks it at every discovery: `GET /push/status` shows `registry_problem` (and the
log an error) while the registry marks another node, several, or none.

A phone that uses several Forge servers (several Guilds that cannot reach each other)
registers its tokens with each of them, and each server pushes for its own Guild. The
pushes are built for that:

- a Live Activity push replaces the whole card, and a server only knows its own Guild, so
  the content names the server (`origin`) and the app merges every server the next time
  it runs;
- the background push is what lets iOS run the app for that merge;
- the widget reads every server itself when it reloads, so any server's reload is enough.

How a notification becomes a push:

1. The gateway keeps one position (`seq`) per node. It reads the feed after those
   positions and stores each new notification as a pending alert, together with the
   advanced positions, in one transaction. A restart or an unreachable node therefore
   loses nothing. It reads the feed every `poll_interval_seconds` (5 s), and at once
   when its own node records a notification, so a notification of the gateway's node
   is pushed immediately and another node's within the poll interval.
2. Each pending alert is settled once: `sent`, `suppressed` (the alert rule below),
   `skipped` (the owner has no alert token) or `failed`. An alert APNs could not take
   (unreachable, 429, 5xx) is retried with backoff up to `max_attempts`.
3. The owner's Live Activity and widget tokens are pushed, and the app is sent a
   background push, for **every** new notification, whatever its kind. Reading a
   notification pushes nothing, so the Live Activity's top row is always the newest
   event.

Nodes are read one by one, at the same time. A node that does not answer within
`request_timeout_seconds` (asleep, restarting) fails only its own read: the gateway keeps pushing for the others, leaves that node alone for
`node_retry_seconds`, then tries again and catches up from its stored position. While a
node is away the Live Activity shows the newest notifications of the nodes that answer.
`GET /push/status` lists such nodes under `unreachable_nodes`, with the reason, and counts
each failed read in `node_failures`; the log says it once when it starts and once when the
node is back.

A node running an older release without the notification feed is not an outage. The Guild
names it in the `X-Forge-Feedless-Instances` header (only a 404 for the missing route
counts; any other 404 is an ordinary failure). The gateway lists it under `feedless_nodes`,
logs it once at info, and asks it again only every `feedless_recheck_seconds` (each recheck
counts in `feedless_rechecks`). The Guild facade remembers such a node for
`guild_feedless_recheck_seconds` too, and keeps its cursor position, so its notifications
are read once it is upgraded.

With `stream_enabled`, the gateway also listens to the Guild's live event stream and
pushes another node's notification at once. That holds one streaming connection to
`guild_url`. Leave it off when the Guild facade runs in the gateway's own process (the
single-process host): an open stream to itself keeps the server from shutting down
gracefully until the service's stop timeout.

A node the gateway has not read before starts `catch_up_items` before its newest
notification; older history is never replayed, and `alerts.max_age_seconds` keeps a
stale notification from alerting after an outage.

**The delivery view and its credential.** The gateway reads the feed's delivery view:
every owner's notifications in every org, each item `read` as **its own owner** reads it,
and each owner's unread count (`delivery.owner_unread_counts`, counting the owner's own
notifications on that node). A person's feed is owner-scoped (admins see their org), so
reading it as any one person would push only that person's or that org's notifications.
Only one credential may read the view:

- `token_use: notification_delivery` with the scope `forge:notifications:deliver`, minted
  by the workload-identity exchange. It is the only scope that widens what its principal
  sees, so the exchange grants it only to a mapping that lists it in `privileged_scopes`;
  such a mapping must name one exact `subject` (no prefix, no delegation), and a request
  may not mix it with the build scopes. It is admitted on `GET /api/v1/forge/notifications`
  and `GET /api/v1/niuu/instances` (plus `/api/v1/identity/me`) and denied everywhere else,
  at the edge and by `require_scope` on those routes. It is never a personal access token
  or an admin account.
- With it, the Guild facade reads every enabled Forge node and the registry lists every
  instance, whoever registered it.

Set it with `push.gateway.reader_auth` (an `HttpAuthPort`, the workload-identity adapter
on a cluster):

```yaml
push:
  gateway:
    reader_auth:
      adapter: niuu.adapters.outbound.http_auth.WorkloadIdentityBearerTokenAuthAdapter
      kwargs:
        exchange_url: https://guild.example.com/api/v1/tokens/workload/exchange
        token_file: /var/run/secrets/niuu-workload/token
        audiences: [volundr-api]
        scopes: [forge:notifications:deliver]
workload_identity:
  mappings:
    - name: forge
      subject: system:serviceaccount:volundr:niuu-volundr
      # ...
      privileged_scopes: [forge:notifications:deliver]
```

A Guild running the AllowAll identity (one person) needs no credential: leave
`reader_auth` and `reader_token_path` empty, and the nodes serve the view to anyone.
`reader_token_path` names a file holding such a token for hosts without workload identity.
Leave `stream_enabled` off with the delivery credential: the Guild's event stream is not
one of its routes.

**Orgs.** Every alert the gateway records carries the notification's org (`tenant_id` on
`forge_push_deliveries` and in the alert payload). `GET /push/status` reports
`tenant_alerts`, the caller's own org's alerts per status, never another org's. Devices
stay per person (an owner id is an identity-provider subject), and the alert rate limit is
the person's, across orgs. A Live Activity shows the owner's own newest notifications from
every node; when they come from more than one org, each item names its org (`tenantID`).

`guild_url` must be a Guild API origin. A single Forge node without the Guild facade has
no registry and is refused with a clear error.

### Registering a device

The app registers each token with `POST /api/v1/forge/devices`, on the Guild facade or on
the gateway node directly, with the caller's normal credentials:

```json
{
  "platform": "ios",
  "token": "<hex token>",
  "kind": "alert | live_activity | live_activity_start | widget",
  "environment": "sandbox | production",
  "app_bundle_id": "com.example.app",
  "activity_id": "<Live Activity id, for live_activity only>",
  "install_id": "<the app install, stable across launches>"
}
```

- One registration per `(token, kind)`. Registering again refreshes it (and writes nothing
  new to the credential store); a token another user registered before moves to the
  caller, and the other user's device it named ends.
- `install_id` groups the install's tokens into one device. Every kind but `alert` must
  send it (422 otherwise). An alert token without it is its own device, which is how
  devices registered before install ids keep working; once the app sends `install_id` with
  its alert token, that device becomes the install's, with its switch and history.
- `kind` other than `alert` is taken only by the gateway node
  (`capabilities.push_installs`).
- `kind`: `alert` is the app's device token; `live_activity` is the update token of one
  running Live Activity (`activity_id` names it, and a newer token for the same activity
  replaces the earlier one); `live_activity_start` is the push-to-start token; `widget`
  is the widget extension's token. Omitted, it is `alert`.
- `environment` selects the APNs host for that token, per registration.
  - A development-signed install holds **sandbox** tokens; TestFlight and App Store
    installs hold **production** tokens. The app derives it from its signing (LEX-1734).
  - `development`, the entitlement's own word, also means sandbox.
  - Omitted or unknown, the registration is still stored, as `production`, with a warning
    in the log. The gateway's status counts it (`registrations_environment_missing`,
    `registrations_environment_unknown`), so a build that forgets it is visible.
  - A token sent to the wrong host is refused by APNs as `BadDeviceToken` and deleted.
- `app_bundle_id` is the APNs topic base; without it the gateway uses `push.apns.bundle_id`.
- `201` with the stored registration. `503` when the node sends no pushes
  (`push.enabled` is off), so a client can tell the token is not in use there.

`GET /api/v1/forge/devices` lists the caller's registrations and
`DELETE /api/v1/forge/devices/{token}` removes them (`?kind=` removes one kind; removing the
alert token removes the device). On the Guild facade an alert token registers on every
visible node, and every other kind on the node whose registry entry has
`config.push_gateway: true` (409 when no entry, or several, has it). Session credentials
(an agent's own token) cannot use these routes.

**Where tokens live, and the write rate.** Apple issues every token to the app; the server
mints none (it only signs its APNs provider JWT from the `.p8` key). Each token is one
credential-store entry, written when the app registers a token the store does not already
hold, and deleted when APNs reports it dead or the device is removed:

| Token | Issued by | Changes | Writes |
|---|---|---|---|
| Alert (device token) | `registerForRemoteNotifications`, per install | On reinstall or restore | ~1 per install, rarely again |
| Push-to-start | ActivityKit `pushToStartTokenUpdates`, per install | When iOS rotates it (rare) | ~1 per install, then per rotation |
| Widget | WidgetKit push token, per install | Rarely | ~1 per install |
| Live Activity update | ActivityKit `pushTokenUpdates`, per running activity | Each new activity (an activity lasts at most 8 h, 12 h on the lock screen) | 1 write per activity, 1 delete when it ends |

That is a handful of writes per install per day, mostly Live Activities. A hundred people
with two installs each come to roughly a thousand OpenBao operations a day, far below what
one OpenBao handles in a second. The gateway caches the non-alert tokens it writes, so
pushes read the store only for alert tokens (one read per device per refresh), which a
registration on another node may have changed.

A token APNs reports as dead is deleted: HTTP `410`, or the reasons `BadDeviceToken`,
`Unregistered` and `ExpiredToken`. The app registers again on its next launch.

### What is pushed

**Alert** (`apns-push-type: alert`, topic = the bundle id, `apns-collapse-id` = the
notification id, `apns-expiration` = now + `expiration_seconds`):

```json
{
  "aps": {
    "alert": {"title": "<title>", "subtitle": "<session name>", "body": "<body, shortened>"},
    "interruption-level": "time-sensitive | active",
    "sound": "default",
    "category": "FORGE_ACTIVITY",
    "thread-id": "<session id>",
    "mutable-content": 1
  },
  "deepLink": "lexichat://activity/<notification id>?inst=<instance id>&session=<session id>&turn=<turn id>",
  "notification_id": "<notification id>",
  "instance_id": "<instance id>",
  "tenant_id": "<org, when the notification has one>",
  "session_id": "<session id>",
  "kind": "<kind>",
  "image_url": "<absolute URL>",
  "image_thumbnail_url": "<absolute URL>"
}
```

`deepLink` carries only the query items that exist, and the id is percent-encoded.
`subtitle` is the session name when the title does not already contain it.
`interruption-level` is `time-sensitive` only for `attention_kinds` (attention, decision
and error by default: the kinds that need the user; a failure that stops work breaks
through like a question) and `active` otherwise. An attention
push also lets the app's notification service extension show the agent as the sender
(LEX-1186). It carries:

- `aps.mutable-content: 1` and `attention: true`;
- `agent_id`, the session id;
- `agent_name`, the session name;
- `conversation_id`, `<instance_id>:<session_id>`;
- `engine`, the session's engine family in lowercase (`claude`, `codex`, …), when the
  feed reports one; the app picks the avatar from it.

The agent keys are absent when the notification has no session; other kinds carry none
of these keys. `thread-id` and `session_id` are absent for a notification without a
session. `image_url` and `image_thumbnail_url` (with `mutable-content`) appear when the
notification has an image and `public_api_url` is set; the URLs are
the image route on that origin, routed to the node that holds the image. The alert does
not wait for the node to copy the image: while the copy is in progress the URLs are
already named, and the route answers 404 until the copy is stored (or for good, when the
copy fails), so a client fetching the image treats 404 as "no image".

**Live Activity** (`apns-push-type: liveactivity`, topic `<bundle id>.push-type.liveactivity`,
priority 10), sent to every `live_activity` token of the owner:

```json
{
  "aps": {
    "timestamp": 1790923214,
    "event": "update",
    "stale-date": 1790952014,
    "content-state": {
      "items": [
        {
          "id": "<notification id>", "kind": "decision", "title": "<at most 90 characters>",
          "sessionName": "<at most 40 characters>", "instanceID": "<instance id>",
          "sessionID": "<session id>", "turnID": "<turn id>",
          "createdAt": 812616014.0, "unread": true
        }
      ],
      "unreadCount": 1,
      "updatedAt": 812616016.0,
      "origin": "<origin_label>"
    }
  }
}
```

`content-state` matches the app's `ForgeNotificationsActivityContent`: at most three
items, newest first, the owner's own from every node; absent values are left out.
`unreadCount` is the owner's. When the items come from more than one org each carries
`"tenantID"`, which an app that does not know it ignores. Dates are
what Swift's `JSONDecoder` reads by default: a number of seconds since
2001-01-01T00:00:00Z (Unix seconds minus 978307200). `stale-date` is now +
`stale_seconds`. `origin` is `origin_label`, left out when empty. Titles and session names
are cut to the app's limits by code point.

With `live_activity.start.enabled`, an owner with a `live_activity_start` token and no
running activity (no `live_activity` token, or APNs reported them all dead) gets
`"event": "start"` instead, with `"attributes-type": "ForgeNotificationsActivityAttributes"`,
`"attributes": {}` and `"alert": {"title": <notification title>, "body": <session name>}`,
at most once per `start.min_interval_seconds` per token. It is off by default: the app
lets the user pin the activity, and a push-to-start brings it back after a dismissal.

**Widgets** (`apns-push-type: widgets`, topic `<bundle id>.push-type.widgets`, priority 10):
`{"aps": {"content-changed": true}}`, at most once per `widgets.min_interval_seconds`
(2 minutes) per token (iOS budgets these). A reload held back by the interval is sent
when the interval ends, so the last change is never dropped.

**Background** (`apns-push-type: background`, topic = the bundle id, priority 5), sent to
every `alert` token: `{"aps": {"content-available": 1}, "forge": {"reason": "notification"}}`,
at most once per `background.min_interval_seconds` (15 minutes) per token, with the same
rule for one held back. iOS decides whether and when it wakes the app.

### Which notifications alert

The gateway has one alert rule, in configuration (`push.gateway.alerts`), applied per
owner. Nobody creates a delivery rule by hand: a registered alert token is the opt-in.

- `kinds`: milestone, decision, attention and error by default. `info` and `reply_ready`
  do not alert unless listed; they still update the Live Activity and the widgets.
- `min_severity` and `sources` narrow it further.
- `quiet_hours`: `start`, `end`, `timezone` and `allow_min_severity`, with the meaning
  they have on a delivery rule: inside the window only notifications at or above
  `allow_min_severity` (critical by default) alert. A notification sent with an explicit
  `delivery` or with documents goes **passive** inside the window instead of being held
  back (counted as `alerts_quiet_passive`); an old-shape one (`delivery: auto`, no
  documents) is held back as before.
- `max_age_seconds`: a notification older than this when the gateway reads it is not
  alerted (900 s). One its owner already read is not alerted either.
- A notification of a node that pushes alerts itself is not alerted (see above).

Then, for an alert that passes (LEX-3067, design §8), in this order:

1. **Spoken → passive.** A notification a voice client already spoke goes out passive
   (`alerts_spoken_passive`). See [Spoken reports](#spoken-reports-lex-3067) for the
   bounded `speak_hold_seconds` hold.
2. **Per-stream cap** (`stream_cap`, default `{max_count: 1, window_seconds: 1800}`): at
   most one *sounding* (not passive) alert per owner and sender-named `stream` in any
   30 minutes; the extras go passive (`alerts_stream_passive`). A notification without a
   named stream (the session default) and a `critical` one are not capped. `null`
   disables.
3. **Rate limit** (`rate_limit`, default 30 per hour per owner). A passive alert weighs
   `rate_passive_weight` (½), any other 1, so 30 alerts or 60 passive ones fit in an
   hour. An alert that would take the owner over the limit is **downgraded to silent**:
   no APNs alert, but it stays in the feed and the list, and the Live Activity, widget
   and background refresh still run for it. Its delivery row says
   "Downgraded to silent by the rate limit: …" and `alerts_rate_silent` counts it.
   (Before LEX-3067 the same alert was settled "Rate limit: …" with every alert counting
   1; it was also only kept out of APNs, never out of the feed.) `null` disables.

The counters are on `GET /push/status` and, with S3's passive/silent/private ones, under
`push_delivery` on `/health`. The spoken reports are counted under `notification_speak`
(`reports`, `duplicates`, `refused`).

These alerts do not go through the delivery outbox, so owner rules
(`/notifications/rules`) and `GET /notifications/{id}/deliveries` do not apply to them.
Do not also select the `push` sink below with an APNs channel for the same owner: a
notification of the gateway's own node would then alert twice.

### Setting it up

1. In the Apple Developer portal, create an APNs auth key (`.p8`). Note its key id and
   the team id. Put the file on the gateway node, readable only by the Forge user.
2. Add the `push:` section (see [Configuration](#configuration)) with `push.enabled`,
   `push.apns` and `push.gateway`, and set `guild.instance_id` to this node's registry id.
   Migrations `000099_push_gateway` and `000101_push_device_registry` are applied at
   start.
3. In the Guild registry, give this node's entry `config.push_gateway: true`.
4. On an authenticated Guild, add `privileged_scopes: [forge:notifications:deliver]` to
   this node's workload-identity mapping and set `push.gateway.reader_auth` (above).
5. Switch push off (`push.enabled: false`) on every other node of the Guild.
6. Start is refused, with the setting to fix, when the key file is missing, unreadable
   or not an EC P-256 key, when the HTTP/2 library (`h2`) is missing, when `guild_url` is
   not an http(s) origin, when `guild.instance_id` is empty, or when `reader_auth` is not
   an `HttpAuthPort`.

To check it:

```bash
# The gateway is running, reads every node and counts what it did.
curl -s http://<host>:8080/api/v1/forge/push/status

# After the app registered: push once to your own registered tokens. Throttles do not apply.
#   kind: alert | background | live_activity | live_activity_start | widget
#   token (optional): only that registered token; omitted pushes to every token for the kind
curl -s -X POST http://<host>:8080/api/v1/forge/push/test \
  -H 'content-type: application/json' \
  -d '{"kind": "alert", "title": "Forge test push", "body": "It works"}'
curl -s -X POST http://<host>:8080/api/v1/forge/push/test \
  -H 'content-type: application/json' -d '{"kind": "widget", "token": "<hex token>"}'
```

`alert` shows the given title and body and opens the app's activity list. `background` is
the silent push, sent to the alert tokens. `live_activity` and `live_activity_start` carry
the caller's real current notifications. `widget` reloads the widgets. The answer lists
each token (its last 8 characters, its environment) with APNs' verdict: `accepted`, or
the HTTP status and reason. `404` means the caller has no registered token for that kind,
or that `token` is not one of them. Both routes exist only on the gateway node and
through the Guild facade.

| Symptom | Likely cause |
|---|---|
| `POST /devices` answers 404 through the Guild | The Guild facade is older than this release. |
| `POST /devices` answers 503 | `push.enabled` is off on that node. |
| `status` shows `last_error`: "The Guild feed is unreachable" | `guild_url` is wrong, or the Guild is not up yet (the gateway reads again every `poll_interval_seconds`). One such warning in the log right after a start is normal when the Guild runs in the same process: the gateway starts before the server accepts connections. |
| `status` shows `last_error`: "… refused the gateway's credential (HTTP 401/403)" | The Guild needs the delivery credential: set `reader_auth`, and list `forge:notifications:deliver` in the gateway's workload mapping's `privileged_scopes`. An exchange error naming `privileged_scopes` says the mapping lacks it. |
| `unreachable_nodes`: "answered without the delivery view" | That node runs an older release. Upgrade it; its notifications are caught up then. |
| `self_pushing_nodes` names a node | It pushes alerts itself (`push.enabled` with a push adapter). Its alerts are left to it; switch push off there. |
| `registry_problem` is set | The Guild registry does not mark only this node with `config.push_gateway: true`; Live Activity and widget tokens are refused (409) or sent elsewhere. |
| `POST /devices` with a non-alert kind answers 422 | No `install_id`, or the node is not the gateway. |
| `unreachable_nodes` names a node | It does not answer its feed read (the reason is given): asleep or restarting. Its notifications are caught up once it answers. |
| `feedless_nodes` names a node | It runs a release without the notification feed (Spark today). Nothing to push from it; it is asked again every `feedless_recheck_seconds`. |
| `nodes` lacks a node | It has not answered since the gateway started, or it is not an enabled Forge instance in the Guild registry. A new node is found within `discovery_interval_seconds`. |
| Test push: `HTTP 403 InvalidProviderToken` | Wrong `team_id` or `key_id`, or the key was revoked. |
| Test push: `HTTP 400 BadDeviceToken` (the token is then deleted) | The token's `environment` is wrong: a development install registered as production, or the reverse. |
| Test push: `HTTP 400 DeviceTokenNotForTopic` / `TopicDisallowed` | `bundle_id` (or the registration's `app_bundle_id`) is not the app's, or the key does not cover it. |
| Background pushes are `accepted` but the app does not wake | iOS decides: it delivers only a few per hour, and none to an app the user force-quit or with Background App Refresh off. |
| Alerts arrive but no Live Activity update | No `live_activity` token is registered (the activity is not running), and push-to-start is off. |
| An alert row is `suppressed` | The reason is in its `detail` (`forge_push_deliveries`): kind, severity, source, age, quiet hours or rate limit. |

## Troubleshooting

Check a notification's delivery rows with `GET /api/v1/forge/notifications/{id}/deliveries`.
`status`, `attempts`, `next_attempt_at` and `last_error` explain every outcome. The
dispatcher logs each delivery, retry, suppression and dead row under
`volundr.domain.services.notification_dispatcher`. Logs and `last_error` never contain
bot tokens, webhook paths or secrets.

| Symptom | Likely cause |
|---|---|
| Rows stay `pending` | The dispatcher is off (`notifications.dispatcher.enabled`), or no Forge host with access to this database is running. |
| `suppressed`: "Quiet hours …" | Expected inside the rule's window. Raise the notification's severity, or change `allow_min_severity`. |
| `suppressed`: "Rate limit …" | The rule reached `config.rate_limit`, or the default of 60/hour. Raise it on the rule. |
| `failed`: "Sink 'x' is not configured on this host" | The rule names a sink missing from `notifications.sinks`. Add it and restart. (A configured sink that fails to build stops Forge at startup with "Notification sink … could not be built".) |
| `dead`: "Integration connection … is disabled / was not found" | The user disabled or deleted the integration. Re-enable it, or point the rule at another connection. |
| `dead`: "Credential '…' … was not found" | The integration's credential was deleted. Re-enter it in Settings → Integrations. |
| `dead`: "Telegram Bot API returned HTTP 401/403/400" | Wrong bot token, bot not in the chat, or wrong chat id. |
| `dead`: "Gave up after N attempts" | The sink kept failing for about `max_attempts` backoffs. Fix the receiver; new notifications deliver normally. |
| Telegram rules are not offered in the UI | `GET /notifications/sinks` lists `integration` only for users with an enabled messaging integration. |

## Session credentials

A session's own Forge MCP calls carry a scoped, session-bound credential. With it a
session may read the feed and its owner's sessions (`forge:session:read`) and notify
as itself (`forge:notify`), but it cannot touch delivery rules, sinks or delivery rows.
Session credentials are local to their node. The operator guide covers the scopes,
the grants, the token lifecycle and the Forge-hosted MCP endpoint
(`POST /api/v1/forge/mcp`): [forge-mcp.md](forge-mcp.md).

## Configuration

```yaml
notifications:
  enabled: true              # projection, the API and the SSE event
  reply_ready:
    enabled: false           # true: a reply_ready for every final reply (noisy)
    title_chars: 120         # <= 200 (protocol limit)
    body_chars: 280          # <= 4000 (protocol limit)
  default_page_size: 50
  max_page_size: 200
  speak:
    spoken_max_skew_seconds: 60   # LEX-3067: a reported spoken_at may lie this far outside [created, now]
  public_web_url: ""         # deep-link origin; empty = the host's public origin
  host_label: ""             # host name shown in messages; empty = the URL's hostname
  session_link_path: /volundr/sessions/{session_id}#notification-{notification_id}
  feed_link_path: /volundr/notifications
  resident_link_path: /ravn?ravn={resident_id}&tab=chat
  resident_session_link_path: /ravn?ravn={resident_id}&tab=chat&session={resident_session_id}
  dispatcher:
    enabled: true            # run the outbox dispatcher on this host
    poll_interval_seconds: 2.0
    batch_size: 50
    lease_seconds: 60
    send_timeout_seconds: 20 # must be shorter than lease_seconds
    max_concurrent_sends: 8
    max_attempts: 8
    backoff_base_seconds: 5
    backoff_max_seconds: 900
    backoff_jitter_ratio: 0.2
    default_rate_limit: {max_count: 60, window_seconds: 3600}   # null = none
    max_error_chars: 2000
  images:                    # copying images attached to notifications
    poll_interval_seconds: 5.0     # recovery poll; a new image wakes the worker at once
    batch_size: 8
    lease_seconds: 60
    fetch_timeout_seconds: 20      # must be shorter than lease_seconds
    max_concurrent_fetches: 4
    max_redirects: 3               # url images; every hop is checked
    allow_private_networks: false  # url images may resolve to private/tailnet addresses
    thumbnail_max_side: 320
    thumbnail_jpeg_quality: 85
    cache_max_age_seconds: 31536000  # Cache-Control on served images (bytes never change)
    max_error_chars: 300
  integration_sinks:         # integration slug -> NotificationSink class
    telegram: niuu.adapters.notifications.telegram.TelegramNotificationSink
    webhook: niuu.adapters.notifications.webhook.WebhookNotificationSink
  sinks:                     # dynamic adapters: name, label, adapter, then kwargs
    - name: ops-webhook
      label: Ops webhook
      adapter: niuu.adapters.notifications.webhook.WebhookNotificationSink
      url: https://hooks.example.com/forge
      secret_kwargs_env: {secret: FORGE_OPS_WEBHOOK_SECRET}
```

The push gateway has its own section. The defaults are shown; `enabled`, `apns` and
`gateway.enabled` / `guild_url` are what an operator sets:

```yaml
push:
  enabled: true              # push on: the gateway below, or else the per-node adapter
  apns:
    team_id: ""              # Apple Developer team id
    key_id: ""               # id of the APNs auth key
    bundle_id: ""            # the app's bundle id (topic for a token without one)
    private_key_path: ""     # the AuthKey_<KEYID>.p8 file; never its contents
    token_ttl_seconds: 3000  # provider JWT reuse (20 to 59 minutes)
    request_timeout_seconds: 10
    production_url: https://api.push.apple.com
    sandbox_url: https://api.sandbox.push.apple.com
  gateway:
    enabled: false           # true on the one node that pushes for the Guild
    guild_url: ""            # Guild API origin, e.g. http://127.0.0.1:8080
    reader_auth: {}          # {adapter, kwargs}: the delivery credential (see above)
    reader_token_path: ""    # or a bearer token file; both empty for an AllowAll Guild
    public_api_url: ""       # origin a phone reaches, for image URLs; empty = no image
    origin_label: ""         # this server's name on a Live Activity it pushed
    request_timeout_seconds: 5     # one read of one node
    node_retry_seconds: 30         # a node that did not answer is left alone this long
    feedless_recheck_seconds: 3600 # a node without the feed is asked again this often
    poll_interval_seconds: 5 # how often the Guild feed is read
    stream_enabled: false    # also listen to the Guild's live events (see above)
    stream_retry_seconds: 5
    page_size: 50            # notifications read per node per request
    feed_page_size: 20       # newest notifications read per node for the Live Activity
    catch_up_items: 10       # read back on a newly found node
    discovery_interval_seconds: 300
    retention_seconds: 604800      # settled alert rows kept
    max_detail_chars: 500
    alerts:
      enabled: true
      kinds: [milestone, decision, attention, error]
      min_severity: info
      sources: []                  # empty = any
      attention_kinds: [attention, decision, error]   # time-sensitive + marked for the app's NSE
      low_priority_kinds: []       # apns-priority 5
      body_chars: 280
      expiration_seconds: 3600
      max_age_seconds: 900
      rate_limit: {max_count: 30, window_seconds: 3600}   # null = none; over it: silent
      rate_passive_weight: 0.5     # a passive alert counts ½ against rate_limit
      stream_cap: {max_count: 1, window_seconds: 1800}    # sounding alerts per named stream; null = none
      speak_hold_seconds: 20       # speak.priority=now waits this long for the spoken report; < max_age_seconds (unset: min(20, max_age_seconds/2))
      quiet_hours: null            # {start: "23:00", end: "07:00", timezone: Europe/Paris,
                                   #  allow_min_severity: critical}
      category: FORGE_ACTIVITY
      sound: default               # empty = silent
      deep_link_base: lexichat://activity
      session_subtitle: true       # the sender: agent first alias, else ticket, else session
      artifact_category: FORGE_ARTIFACT          # LEX-3059: alerts that carry documents
      artifact_deep_link_base: lexichat://artifact
      passive_document_kinds: [info]             # alerted only with documents, passively
      ticket_prefixes: [LEX]       # lex-3048-x names its alerts "LEX-3048" without an agent
      batch_size: 20
      lease_seconds: 60
      max_attempts: 5
      backoff_base_seconds: 15
      backoff_max_seconds: 600
    live_activity:
      enabled: true
      priority: 10
      stale_seconds: 28800
      start: {enabled: false, min_interval_seconds: 3600}
    widgets:
      enabled: true
      min_interval_seconds: 120    # a reload held back is sent when it ends
      priority: 10
    background:
      enabled: true
      min_interval_seconds: 900    # one held back is sent when it ends
      priority: 5                  # APNs refuses 10 for a background push
```

`push.gateway.enabled` needs `push.enabled`, every `push.apns` id and the key path, and
`guild_url`; it refuses a customised `push.adapter` / `push.kwargs`, which configure the
per-node needs-input push it replaces. In Helm, set `push:` in `values.yaml` (rendered
verbatim) and mount the key file from a Secret.

Sink names use lowercase letters, digits, `.`, `_` and `-`. `integration` is reserved.
Every key of a sink entry except `label`, `adapter` and `secret_kwargs_env` is passed to
the adapter. `secret_kwargs_env` maps a kwarg to the environment variable that holds its
value. A sink that cannot be built stops Forge at startup, naming the entry. In Helm, set
`notifications:` in `values.yaml` (it is rendered verbatim into the Volundr config) and
mount sink secrets with `extraEnv`. `GET /api/v1/forge/feature-flags` reports
`notifications_enabled` and `capabilities.notifications`.

The shared sink port is `niuu.ports.notifications.NotificationSink`. A custom sink
implements `name` and `async send(OutboundNotification) -> DeliveryResult`, and raises
`NotificationDeliveryError(retryable=…)` on failure. It can then be named in
`notifications.sinks`, or mapped to an integration slug in
`notifications.integration_sinks`. A messaging connection may also store it as its adapter,
but only when the integration catalog declares that class.

## Storage

Migration `000084_forge_notifications` creates four tables:

- `forge_notifications`, indexed on `(owner_id, seq)`, `(session_id, seq)`,
  `(project_id, seq)` and `(kind, seq)`;
- `forge_notification_read_states`, one watermark per reader;
- `forge_notification_rules`;
- `forge_notification_deliveries`, which cascades from both its notification and its
  rule, and is indexed on `(status, next_attempt_at)`.

Migration `000085_forge_notification_delivery_rate_index` adds a partial index on
`(rule_id, delivered_at) WHERE status = 'delivered'` for the per-rule rate limit.

Migration `000089_odin_review_relay` created the ODIN review relay's two tables;
migration `000110_drop_odin_review_and_valkyrie_history` drops them, together with the
retired review queue and Valkyrie history tables.

Migration `000093_forge_notification_images` adds `forge_notification_images`: one row
per notification with an image (cascading from it), holding the reference, the copy
state (`pending`/`ready`/`failed`, with a lease and attempt fence), and once stored the
original bytes, the thumbnail, their types and sizes. A partial index covers pending rows.
Thor applied the same SQL as `000072_forge_notification_images`, and later fork releases
as `000090_forge_notification_images`; `migrations/lineage-aliases.json` adopts both
ledger rows.

Migration `000132_forge_notification_attachment_thumbs` adds the thumbnail state to
`forge_notification_attachments` (`thumb_state`, default `none`, with `thumb_size`,
`thumb_sha256`, `thumb_error`, a lease and attempt fence, and a partial index on pending
rows); the bytes, type and poster size go in the `thumb`, `thumb_mime`, `poster_w` and
`poster_h` columns `000131` reserved. A `ready` row must carry all of them. It is
additive: rows recorded before it read as `none`.

Migration `000134_forge_push_delivery_rules` (LEX-3067) adds `spoken_at` to
`forge_notifications` (null until a voice client reports) and `level` to
`forge_push_deliveries` (`passive`, `active` or `time-sensitive` on a sent alert, with a
check; null on rows sent before it, which the rate limit reads as passive when their
detail ends in "(passive)"). Both are additive and nullable; down drops them.

Migration `000133_forge_storage_watch` adds `forge_storage_watch`, one row per watched
store (`presented_files`): whether the info notice is armed, the crossings and notices
sent, the UTC day of the last full notice, the last run below the threshold
(`last_below_at`) and the last measurement. Down drops it. The
legacy image backfill needs no migration; it writes `forge_notification_attachments`
rows and never changes `forge_notification_images`.

Migration `000097_forge_notification_speak` adds `speak_text` and `speak_priority` to
`forge_notifications` (both null, or both set with a check on length, priority and
kind). It is additive: existing rows keep both null.

Migration `000099_push_gateway` serves the push gateway. It extends `device_tokens` with
`kind`, `environment`, `activity_id`, `last_push_at` and `push_due`, and makes a token
unique per `(token, kind)` instead of per owner (existing rows become production alert
tokens; of a token two owners had registered, the newest row is kept). It adds
`forge_push_gateway_state` (the gateway's position per node) and `forge_push_deliveries`
(its alert outbox, one row per `(instance_id, notification_id)`, with partial indexes for
due, sent and settled rows). The same SQL was written as `000073_push_gateway` on the
unmerged `forge/apns-push` branch and as `000096_push_gateway` on fork releases;
`migrations/lineage-aliases.json` adopts a ledger row of either name.

The migrations live in `migrations/`; the Helm migrations configmap and the CLI bundle
read them from there. Mini mode applies them at startup.

To check them, and the dispatcher against a local webhook receiver, on a disposable
PostgreSQL database, run:
`FORGE_HISTORY_TEST_DATABASE_URL=postgresql://… pytest -m integration tests/test_adapters/test_notifications_postgres_integration.py tests/test_adapters/test_notification_dispatcher_postgres_integration.py`.
The `database` lane of `scripts/verify_forge.py` includes both, and the push gateway's
checks: `tests/integration/volundr/test_push_gateway.py` (its stores and the migration,
through the shared integration fixtures and `TEST_DATABASE_PORT=…`) and
`tests/test_adapters/test_push_gateway_postgres_integration.py` (the migration through
the startup runner and concurrent workers, with `FORGE_HISTORY_TEST_DATABASE_URL`).
Never point either at a live database.


## Individual activity reads and durable reply anchors (local follow-up)

`PUT /api/v1/forge/notifications/{id}/read?instance_id=<host>` acknowledges only that
card for the caller. No request body. The returned `id`, `instance_id`, `read: true`
and `read_state` confirm the exact write; other cards remain unread. Repeated PUTs
are idempotent. The legacy read-through API remains the explicit Mark all read action.
Missing/unauthorized items are404; unsupported hosts must not trigger a read-through
substitute. Feed/session lists, unread filters and counts all include these marks.

Migration000071 adds the reader/item table and is mirrored in the Helm migration
configmap. It is additive; no historical notifications or watermarks are rewritten.
Check the migration number against the target deployment before integrating. Rollback
to older binaries does not delete marks, but older clients/servers cannot display them;
the down migration deletes item acknowledgements and is not a routine binary rollback.

Reply anchors can name a durable source turn whose displayed row was split/re-IDed
by observation-order presentation. Updated projections record source identity, and the
turn resolver returns the unique terminal fragment plus `requested_turn_id` proof.
Both Forge and the owning Skuld gateway need the updated code. Already-running old
gateways and old projected-only archives without source provenance may still return404;
never infer an anchor from a title or timestamp. Use a separately authorized rollout
and recovery window; do not restart active sessions just to refresh this code.
