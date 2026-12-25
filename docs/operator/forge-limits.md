# Forge limits

Every limit Forge itself enforces: what really bounds that resource, and what happens
when the limit is reached. These follow the rule in `.claude/rules/no-hidden-limits.md`:

- each limit is a config knob, not a literal in the code;
- hitting it raises an error that names the knob and the remedy;
- each hit is counted where an operator looks.

The limits of the shared helpers and the other services are in [limits.md](limits.md).

| Limit | Default | Real bound | When it is hit |
|---|---|---|---|
| `projects.team_refresh_after_seconds` | 15 | One project page makes several team reads at once | Not a cap on content: a read within it uses the copied team, and does not wait again for a Guild that just failed ([project teams](project-teams.md)) |
| `projects.team_guild_timeout_seconds` | 60 | Publishing a project's team waits for every other Forge to copy it | The change is kept and published on a later read; error log, counted as degraded (`project_team.publish` / `project_team.copy`) |
| `projects.team_usage_page_size` | 50 | How many uses of a project's team integrations one page shows | Older uses are paged with `before` (the response's `next_before`), never dropped |
| `presented_files.max_bytes` | **0: no limit** | Nothing real bounds one file: it is streamed from the session's disk to Forge's volume, never held in memory, and `presented_files.max_total_bytes` bounds the host. Set it only to cap a file on purpose (keep it equal to Skuld's `max_presented_file_bytes`) | A copy over a cap you set is refused with 413 naming `presented_files.max_bytes`, and `present-file` fails |
| `conversation_durable_fold_max_pending` | 50000 frames | Forge's memory: raw frames the FAULT-C turn-count fold and the shallow conversation fold hold while a session's log has no assistant `conversation.turn` row to settle on (a pure raw-frame session); the same bound as the full durable rebuild | The newest frames are kept and the older turns are not counted, so the desync check can miss a short live body, and a shallow durable conversation leaves out the older unsettled work; error log and counted on `ravn.cap.hits` (the knob) once per session |
| `conversation_durable_fold_sessions` | 256 | Forge's memory: running sessions whose turn-count fold is kept | Not a cap on work: an evicted session is folded again from its log on its next poll |
| `conversation_shallow_sessions` | 16 | Forge's memory: sessions whose elided durable transcript is kept between polls | Not a cap on work: an evicted session is folded again from its log on its next read |
| `conversation_turn_page_size` | 50 rows | Forge's memory: turn rows (each carries its turn's whole tool output) decoded at a time while a conversation is folded | Not a cap on work: the next page is read |
| `conversation_rebuild_concurrency` | 1 | Forge's memory: each durable conversation read holds the frames it decodes, and after a restart every session asks at once (nine sessions polled together took about 1.1 GiB before this) | Not a cap on work: the read waits its turn |
| `presented_files.max_total_bytes` | **none: required when `presented_files.enabled`** | The free space under `presented_files.store.root` (on a cluster, the presented-files volume): Forge refuses to start when free space plus what copies already use cannot hold it. Copies are kept until their session is deleted. On a cluster the quota is the sum of `forge_presented_files` rows, shared by every Forge replica. | Forge refuses the copy with HTTP 507, `detail.code: presented_files_quota`, and a message naming the knob and the remedy: raise it, or delete sessions with presented files. `present-file` exits non-zero with that message, and nothing is presented. The refusal is logged at error level and counted in `presented_files.quota_refusals`, next to `used_bytes` and `max_total_bytes`, in `GET /api/v1/forge/health`. Nothing is ever evicted to make room. (LEX-1514) |
| `tool_result_preview.min_edge` / `max_edge` | 320 / 1600 px | The Pillow work and cached bytes for one preview; beyond 1600 px, fetch the full image | The request gets 422, naming the bounds (LEX-1655) |
| `SKULD__TMUX_STOP_GRACE_SECONDS` (Skuld) | 120 s | Not a limit on a turn: a turn lasts as long as Claude's footer shows it working (`esc to interrupt`). This is how long the terminal must show Claude idle with no completion signal (a `Stop` hook, or Claude's own `idle_prompt` after about a minute) before the turn is ended without one | The turn ends with `stop_reason: stop_missing` and keeps the text it displayed; it is not marked as an error. It is counted as degraded (`skuld.tmux.stop_missing`), logged at error level and recorded as a `system` frame `turn_stop_missing`. The one-hour `SKULD__TMUX_TURN_MAX_SECONDS` it replaces ended a 1 h 43 min design turn mid-work (2026-11-29) |
| Session voice credential (`voice.providers.<name>.kwargs.ttl_seconds` / `timeout_seconds`) | 600 s lifetime / 12 s request | `ttl_seconds`: how long the provider lets a call start on its short-lived secret (the phone connects within moments; a longer-lived secret is a longer-lived leak). `timeout_seconds`: how long the provider's `client_secrets` endpoint takes to answer. Both must be positive or the minter is refused at startup; the expiry is the provider's own (an answer without one is refused, never guessed) | A minter that times out raises `RealtimeCredentialError` (HTTP 502 to the broker) naming `timeout_seconds`; error log, counted on `ravn.cap.hits` (`voice.providers.<name>.kwargs.timeout_seconds`). An expired secret is refused by the provider and the app asks for a new one |
| `claude_stream.control_timeout_s` (Skuld) | 30 s | How long the stream-json transport waits for Claude to answer a stdio control request (`interrupt`); the CLI answers in milliseconds | The control raises naming the knob, and the caller gets the error frame (LEX-3002) |
| `claude_stream.interrupt_result_timeout_s` (Skuld) | 30 s | How long after Claude acknowledges an interrupt the transport waits for the turn's `result`; the CLI sends it in milliseconds | The turn is ended, its message is reported as `message_not_completed` naming the knob, the hit is counted (`interrupt_watchdog_hits`, broker `/health` `transport_counters`), Claude is replaced with `--resume`, and the next queued message runs (LEX-3002 r1) |

## Suggested `presented_files.max_total_bytes`

| Host | Value | Why |
|---|---|---|
| mini-m6 | `5368709120` (5 GiB) | The disk is about 91 % full, with about 40 GiB free |
| Thor | `53687091200` (50 GiB) | Plenty of free disk |
