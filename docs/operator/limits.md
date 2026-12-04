# Limits shared across services

The limits that the shared helpers and the services outside Forge enforce, what
actually bounds each resource, and what happens when the limit is reached.
Forge's own limits are in [forge-limits.md](forge-limits.md). These follow
`.claude/rules/no-hidden-limits.md`: a cap that remains has a named real
bound, and a hit is loud and counted.

A reasoning model spends part of any output cap thinking, so a cap guessed for
a model that answers without reasoning ends in the middle of its thinking, the
empty or half answer is read as "nothing to do", and nothing counts it. The
model calls below therefore send no cap.

## How a hit is surfaced

`niuu.cap_telemetry` (`src/niuu/cap_telemetry.py`) is the only implementation.

- A model answer cut off by a cap (`stop_reason` `max_tokens`) **raises**
  `OutputTruncatedError` from `require_complete()`, naming the knob and the
  remedy. A truncated tool call is never run.
- A character limit that cuts content which is carried forward **logs at error
  level** (`cap hit [<knob>]: ...`) through `record_truncation()` /
  `record_cap_hit()` and is still applied. Silently dropping the rest of the
  content was the actual problem.
- Every hit increments the `ravn.cap.hits` counter (attribute `ravn.cap.knob`;
  in Prometheus, `ravn_cap_hits_total`). `niuu.cap_telemetry.health_counts()`
  shapes the process counts for a component's health surface: `cap_hits_total`
  plus one `cap_hits.<knob>` per limit that was hit. Forge, Skuld, Bifröst, Ting
  and the Niuu host serve it on `GET /health` under `caps`, together with the
  degraded and retry counts below. The counts are per process and start at zero
  on restart.
- Where raising would lose more than continuing, `record_degraded()` writes an
  error log and counts `ravn.degraded` (attribute `ravn.degraded.path`); the
  health counts carry `degraded_total` / `degraded.<path>`. An installed
  learned tool that the execution backend refuses to load
  (`learned_tool.refused`, once per tool per process) is not offered to the
  model.
- A retry still inside its bound logs at warning and counts on `ravn.retries`
  (attribute `ravn.retry.path`) through `record_retry()`. Running out of the
  bound is a cap hit on its knob, not a retry.

The counter names keep their `ravn.` prefix so existing dashboards and alerts
continue to read them.

## Limits

"Real bound" is what limits the resource whether or not a cap is set.

| Cap | Default | Real bound | Decision | How a hit is surfaced |
|---|---|---|---|---|
| ACP turn silence for Grok Build and Gemini (`acp_prompt_timeout_s`, Skuld) | 300 s | An agent that stops sending anything mid-turn (a hung tool, a dropped stream) never ends the turn on its own | Kept, as a silence window: any streamed update restarts it, so a long turn that keeps working is never cut off (it was a whole-turn cap before) | The turn ends with an error naming `acp_prompt_timeout_s` and the remedy, and is counted on `ravn.cap.hits` (`skuld.acp_prompt_timeout_s`) |
| Forge's sessions volume (chart `storage.sessions.size`), which holds every session's workspace archive on a VM or host Forge (`computeHosts.dataDir`) | 10Gi | The volume's size: a stop streams the workspace archive onto it | Kept: a volume needs a size; size it for the archives (a Mac home with iOS Simulators runs to several GiB) | A Mac archive is measured first and refused when it does not fit; any archive that fills the volume is refused. Either way the stop fails with `Forge's sessions volume has N free …, raise the chart's storage.sessions.size`, counted on `ravn.cap.hits` (`storage.sessions.size`). Forge's maintenance and sweeps do not retry it; the session's next start finishes the stop |
| Tool-build gate review / question answer (`tool_build.gate_review` / `tool_build.question_answer`) | none, was hard-coded 400 / 700 | Model max output / remaining context window | Removed: no `max_tokens` is sent | Raises `OutputTruncatedError`; counted |
| Tool-build gate review attempts | 2 | An unparseable verdict is worth one retry | Kept: one retry on an unparseable answer, never on truncation | Raises `ToolBuildError` after the last attempt |
| A2A task result (`result_max_chars` of the A2A gateway kwargs) | 12000 | The consumer's prompt budget | Kept; bounds `a2a_task` results including `find`, whose handles leave out the case mandate. The character budget is the bound, not an item count | Marker in the result + error log + counted |
| A2A outbound message (`message_max_chars` of the A2A gateway kwargs) | 12000 | The peer's request limit | Kept | The call is refused with an error naming the limit |
| Bifröst classifier judge answer (`bifrost.selection.routes.<name>.max_tokens`) | none; required on every route with a `judge` | The judge model's answer, reasoning included, as sized by the operator for that model | Kept: the judge call needs a bound the operator knows, so there is no default and a route without it is refused at load | Raises `OutputTruncatedError`, so the request fails and no target is chosen; error log and counted on `ravn.cap.hits` (`bifrost.selection.routes.<name>.max_tokens`) |
| Bifröst inbound defaults (chat completions 1024, Responses 4096, Ollama 1024) | none | Model max output / remaining window | **Removed**: an uncapped request stays uncapped. Bifröst's Anthropic upstream derives the cap from the Models API; a `max_tokens` routing rule treats uncapped as unbounded | `ProviderError` if the limit cannot be read |
| Skuld Telegram `TELEGRAM_MAX_MESSAGE_LENGTH` | 4096 | Telegram: 4096 UTF-16 units after entity parsing | Measured in UTF-16 units; HTML chunks never split inside a tag or entity, and open tags are closed and reopened across a split | A failed chunk logs at error, and the event is not marked delivered, so a redelivery resends it |
| Learned-tool Kubernetes Job (`job_pod_start_timeout_seconds` of the `k8s_job` backend) | 120 s | How long a node takes to start a pod | Kept: a wall-clock deadline on one run | The run fails as an infrastructure error (`LearnedToolInfrastructureError`) rather than as a failing tool |
| Skuld delivery attempt (`delivery.attempt_timeout_seconds`) | 10 s | How long a transport takes to accept input; a wedged send lock never does | Kept for transports whose send returns on acceptance. **Not applied** to a transport that declares `capabilities.send_runs_turn` (SDK, `claude -p`): its send returns when the turn is over, so the transport's own turn timeout bounds it | Retried up to `delivery.max_attempts`, then the user turn is marked failed and `user_delivery_failed` is sent |
| Skuld peer inbox (messages from other agents) | none | Nothing bounds a conversation between agents; a cap would drop or refuse work | Loops are made visible, not capped: the `skuld.peer.messages` counter (sender, recipient, channel, outcome) and per-pair counts in the session's activity metadata (`peer_messages`) | A message Forge does not confirm in `forge_mcp.notify_confirm_timeout_s` is reported to the sender as not confirmed and possibly delivered (Forge `pending`, mesh `unconfirmed`), naming that knob and telling it to retry with the same `request_id`; a turn the harness never accepts counts on `ravn.degraded` (`skuld.peer_inbox.delivery`) and its messages wait for the next turn boundary; an inbox the session could not restore from its log refuses peers with the reason and counts on `ravn.degraded` (`skuld.peer_inbox.restore`) |
| Skuld ask wait (`ask.wait_max_s`, also the ceiling for the `deadline_s` a caller passes) | 50 s | How long the engine lets one MCP tool call run: Codex `tool_timeout_sec` (default 60 s, set by Skuld from `forge_mcp.tool_timeout_s` = 120 s), Skuld's stdio server wait on the broker (`forge_mcp.broker_request_timeout_s` = 60 s), and Claude Code's `MCP_TOOL_TIMEOUT` (about 28 h) / 30 min idle for stdio; Skuld sets the Forge server's Claude Code per-server `timeout` from `forge_mcp.tool_timeout_s` too, so both engines are bounded by config. Startup fails unless it is shorter than the broker and tool timeouts. The same ceiling bounds an ask over the mesh | Kept: a wall-clock deadline on one call. A slow recipient is waited for by calling `ask` again with the same `request_id`, never by a longer call | A larger `deadline_s` is refused naming the knob. A wait that ends at the deadline returns `deadline`, `not_started` or `delivery_unknown` (`isError`, never an empty answer); each counts on `skuld.ask.outcomes`, and on `ravn.cap.hits` (`ask.wait_max_s`) when the wait ran to the ceiling. The message stays sent and a later answer is delivered at the turn boundary |
| Mesh certificate lifetime (`forge_mcp.mesh_identity.ttl_seconds`, Forge) | 900 s | How long a leaked or stale certificate may be believed: peers renew in the background at half of it, and a stopped session is also revoked at once by a signed event | Kept: a security bound, not a throughput one | A certificate that expired before renewal succeeded makes signing raise and peers refuse the sender (`niuu.mesh.attestation.refusals{reason="cert_expired"}`); a failed renewal counts on `ravn.retries` / `ravn.degraded` (`mesh.attestation.renew`) |
| Slack section and message text (`slack.api.section_text_max_chars` / `slack.api.message_text_max_chars`, the team Slack sink) | 3000 / 40000 characters | Slack API: a section block's text is at most 3000 characters, a message's `text` at most 40000 | Kept: limits Slack enforces | The text ends with a visible "…", the hit logs at error and counts on `ravn.cap.hits`; the message still goes out |
| Members per OpenShell unit (`MAX_PEER_WORKLOADS` of the OpenShell fork) | 16 | The fork admits at most 16 peer workloads per sandbox, and a workflow run's members are its peer workloads | Kept: a bound of the runtime, not a throughput one | A run with more members is refused at launch, before anything is created, with an error naming the bound and the way out (fewer members, or a runtime without it); the refusal counts on `ravn.cap.hits` (`openshell.max_peer_workloads`) |
| Restart of one member of a unit (`pod_manager.kwargs.hosted_member_restart_wait_seconds`, Flux, direct Kubernetes and OpenShell) | 180 s | How long a changed credential Secret takes to reach a running container (the kubelet's sync period plus its cache), and the member's Skuld to come back ready | Kept: asked again every `hosted_member_poll_seconds` until then | Forge's restart of the member raises, naming the knob and saying the member is not restarted; the hit counts on `ravn.cap.hits`; the member's row is put back as it was |
| Workflow step deadline (`workflow_steps.step_deadline_seconds`, Ting) | 14400 s | The longest single agent step an operator tolerates without a close; a node may override it with `deadlineSeconds` | Kept: stamped on every offer and pickup | An active step past it is flagged overdue for an operator; an offer past it with no pickup fails the step naming the knob |
| Workflow offer pickup grace (`workflow_steps.pickup_grace_seconds`, Ting) | 300 s | How long a member's Skuld takes to receive an offer on the mesh and report its pickup, which is seconds | Not a cap: it is when to look again, and the offer is published again for as long as nobody takes it, until the step deadline fails it | Flagged `unclaimed` and a person is told once; each republish is counted |
| Workflow catch-up page (`workflow_steps.catch_up_page_size`, Ting) | 200 | Nothing: it is the page size of the read of a session's durable log | Not a cap: the read continues until the log has no more | A log that reports more and does not advance is an error |
| Mini mode's gbrain (`local_memory.gbrain.command_timeout_seconds` / `startup_timeout_seconds` / `stop_timeout_seconds`, CLI) | 300 s / 120 s / 15 s | How long gbrain takes to create its database, to answer `/health`, and to exit after SIGTERM: seconds on a laptop | Kept: wall-clock deadlines on one start or stop, nothing is retried | A start past its deadline stops gbrain and fails `niuu platform up`, naming the knob and quoting gbrain's log; a stop past it kills gbrain and logs at error that its database may need recovery |
| Mesh request freshness (`mesh.attestation.clock_skew_s`) | 300 s | Bounds replay of a captured request or reply, and tolerated clock drift | Kept | The request is refused as `stale` and counted |
| Mesh event age (`mesh.attestation.event_max_age_s`) | 3600 s | Bounds replay of a captured event; must exceed the transport's redelivery window | Kept | The event is not handled, logged at error and counted as `stale` |
| Skuld durable-history read on restart (`history_hydration_max_bytes` / `history_hydration_max_frames` / `history_hydration_timeout_seconds`) | 64 MiB / 100000 frames / 30 s | The broker's memory and how long a restart may wait before the harness starts | Kept, applied to each of the two reads separately. The broker's own state (peer inbox, controls, workflow steps, follows, room seats, voice calls, human authors) is read with Forge's kind filter (`GET …/log?kind=…`), so it is the size of that state. The conversation fold reads only the kinds the rebuild folds, with `collapse_terminal_runs=true` so Forge leaves out the terminal frames the next row repaints over (the same turns); an interactive session's pane repaints, most of its log, no longer count against it | A hit raises `HistoryBudgetExceededError`, error log and counted on `ravn.cap.hits` (the knob). A state read that fails refuses peers (`skuld.peer_inbox.restore`) and counts on `ravn.degraded` (`skuld.history.state`); either failure counts (`skuld.history.state` / `skuld.history.conversation`) and marks the broker's history incomplete: its REST read carries `history_incomplete`, so Forge serves the durable log, and its WebSocket sends `history_gap` (or the legacy `conversation_history_too_large` error) instead of the partial turns, so clients reload through Forge. A workflow step host refuses to start on either |
| Skuld event-log buffer (`event_log_max_buffer`) | 50000 frames | The broker's memory while Forge does not accept a flush | Kept: past it the broker would run out of memory instead | The oldest unflushed frames are dropped and replaced by one `log_gap` row with the count and `seq` range; error log and counted (`event_log_max_buffer`) |
| Sleipnir subscriber queue (`ring_buffer_depth` of the in-process, nng, webhook, CLI-command, RabbitMQ and Redis transports, knob `sleipnir.ring_buffer_depth`) | 1000 events | A broker-less transport has nothing to push back on, and a publisher must not block on a slow subscriber | Kept for broker-less transports; NATS JetStream withholds acks instead and drops nothing | The oldest queued event is dropped; error log naming the event and the remedy, counted (`sleipnir.ring_buffer_depth`) |
| Sleipnir webhook delivery attempts (`max_attempts` of `WebhookPublisher`, knob `sleipnir.webhook.max_attempts`) | 3 | Whether a retry can change the outcome: only a connection error, a timeout, HTTP 429 or 5xx is retried; any other 4xx is not | Kept | `publish` raises `WebhookDeliveryError` naming every receiver that did not take the event; each retry counts on `ravn.retries` (`sleipnir.webhook.publish`), running out counts on `ravn.cap.hits` (`sleipnir.webhook.max_attempts`) |
| Mímir fact recall (`recall_limit` of the gbrain fact adapter, knob `mimir.facts.gbrain.recall_limit`) | 100 | gbrain caps `recall` at 100 rows per call and cannot page | Kept: it is gbrain's own cap, so the adapter sends exactly that and does not guess a lower one | Reported as a `backend_limit` omission in the result, error log, counted; `get` raises instead of answering "not found" when the cap may have hidden the fact |
| Memory gateway recall per layer (`memory.systems[].recall_limit` of the gbrain backend) | 100 | gbrain caps `recall` at 100 rows per call and cannot page; each layer's facts are recalled separately | Kept: gbrain's own cap | A layer that returns that many is reported as an omission in the result, logged at error and counted on `ravn.cap.hits` |
| Memory gateway timeline read (`memory.systems[].timeline_limit`) | 1000 | `get_timeline` takes a limit and no offset | Kept: the size of the read, since gbrain cannot page it | A page whose timeline returns that many rows is reported as cut and counted |
| Memory gateway page slug (`memory.systems[].max_slug_chars`) | 255 | gbrain's limit on a page slug, which includes the layer prefix | Kept: gbrain's limit | The write is refused naming the knob and the slug; counted |
| Memory retention (`memory.retention_days`, swept every `memory.retention_sweep_seconds`) | 14 days, hourly | Design decision of 2026-11-12 | Kept: a decision, not a guess | Layers past it are deleted and logged; a sweep that cannot ask Forge or list a system deletes nothing there, logs at error, counts on `ravn.degraded` (`memory.retention_sweep`) and is tried again next interval |
| Mímir fact provenance (`provenance_max_chars`, knob `mimir.facts.gbrain.provenance_max_chars`) | 500 | gbrain stores at most 500 characters of `provenance` | Kept: the structured envelope (author, trust, evidence, chain) has to fit | `remember` raises naming the limit and the remedy (cite fewer or shorter evidence references); error log, counted |
| Session voice card turn (`voice.card_turn_max_chars`, Skuld) | 1500 characters | The realtime model's instruction budget: the card is spoken context, not the transcript | Kept: a voice model buried in a long turn answers slower and worse; the full read reads the rest | The turn is cut with a marker naming how much is left and `read_this_session_in_full`; error log, counted (`voice.card_turn_max_chars`) |
| Session voice card turns (`voice.card_recent_turns`, Skuld) | 6 | Which turns the call opens with; every other turn stays one tool call away | Kept: a view, not a cap: the card says how many earlier turns it leaves out | Nothing is cut: the card names the number of earlier turns and the tool that reads them |
| Session voice tool result (`voice.full_read_max_chars`, Skuld) | 65536 characters | The Lexi realtime client clamps a tool result at 64 KiB | Kept: the client's own limit | A full read keeps the newest turns that fit, says how many it leaves out (a newest turn larger than the limit is cut, marked); error log, counted (`voice.full_read_max_chars`) |
| Session voice send wait (`voice.send_confirm_seconds`, Skuld) | 15 s | How long a caller can wait on the line for the agent to take a message; must stay below `voice.tool_timeout_seconds` (60 s), the time limit the phone applies to a tool | Kept: a busy agent takes the message later anyway | `send_to_this_session` answers "queued" (accepted and recorded, delivered when the agent is free) and the voice says so; never "sent" |
| Session voice mint (`voice.mint_timeout_seconds`, Skuld) | 20 s | Forge's own call to the provider (`voice.providers.<name>.kwargs.timeout_seconds`, 12 s) plus the hop to Forge | Kept | The phone gets a `PROVIDER_ERROR` frame with the reason; error log. No other provider is tried |

## Remaining fallbacks

These broad `except` handlers log at warning or below and continue around
stateful work. They are tracked as follow-up:

- Skuld: `ChannelRegistry.broadcast` removes a channel for good on one send
  error; the directed-message WebSocket send to a resident returns `False`
  with only a warning (`collaboration_adapter.py`); room-event and
  `ravn.help.needed` publishes log at warning.
