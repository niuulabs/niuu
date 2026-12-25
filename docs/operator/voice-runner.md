# The `voiceRunner` launch spec (LEX-3002)

A Forge session created with `workload_config.launch_spec: voiceRunner` runs Claude
on the PersistentSubprocess (stream-json) transport, read-only and limited to MCP
tools. It is the harness of Lexi's fast voice runner (design LEX-3000 §1.3).
Every other session launches as before.

## Create request

```json
{
  "name": "lexi-voice-runner-g1",
  "model": "claude-opus-5-5",
  "definition": "skuldClaude",
  "source": {"type": "local_mount", "local_path": "/home/thor/lexi-voice-runner/g1"},
  "system_prompt": "<runner prompt>",
  "initial_prompt": "<warm-up>",
  "workload_config": {"reasoningEffort": "medium", "launch_spec": "voiceRunner"}
}
```

`launch_spec` may also be an object, `{"name": "voiceRunner", "allowed_mcp_tools":
[...], "mcp_config_file": "..."}`. The key lives in `workload_config`, so every
restart launches the session the same way.

Refused with 422 before a session exists:

- any other name or key, an empty tool rule, or an `mcp_config_file` outside the
  workspace (absolute, `~`, or with `..`);
- `voiceRunner` as the top-level `launch_spec` (that field names a launch-spec
  registry entry; it would start an ordinary full-tool session);
- `voiceRunner` on a Forge whose pod manager cannot hand the broker its
  `claudeStream` values (only the local process manager can; Kubernetes, Helm,
  Flux and OpenShell would start an unrestricted agent). A stored voiceRunner
  session fails to start there for the same reason: `/start` and `/resume` answer
  422 with the same message;
- a caller holding a session credential without the `message` grant (403).

The reforge path and imported (external) sessions skip these create-time checks;
the same checks run at start, so such a session still cannot launch a voiceRunner
Forge cannot give.

## What the session gets

| | From | Default (`voice_runner` in Forge's config) |
|---|---|---|
| Transport | `voice_runner.transport_adapter` | `skuld.transports.persistent_subprocess.PersistentSubprocessTransport` |
| Built-in tools | always | none: `--tools "" --strict-mcp-config --permission-mode dontAsk`, and `ENABLE_TOOL_SEARCH=false` (ToolSearch is gone, so deferred MCP tools would be unreachable) |
| Tool allowlist | request, else `voice_runner.allowed_mcp_tools` | `mcp__lexi_runner__*`, `mcp__forge__send_message` |
| MCP servers | the file `voice_runner.mcp_config_file` in the workspace, plus Forge's own MCP, and nothing else (node `mcp_servers` are left out) | `lexi-runner.mcp.json`. Skuld resolves it itself: it must be relative and, symlinks resolved, a regular file inside the workspace. A missing or empty file, or a server field Skuld does not carry over (`headersHelper`, `oauth`, or a `name` field: a server's name is its key), fails the start |
| Setting sources | `voice_runner.setting_sources` | `project,local` (no user CLAUDE.md, hooks or MCP; the workspace's own project and local settings, hooks included, still apply) |
| Fallback model | `voice_runner.fallback_model` | `claude-sonnet-5-5` |
| Effort | request `reasoningEffort`, else `voice_runner.reasoning_effort` | `medium` (`--effort`) |
| Message echo | `voice_runner.replay_user_messages` | on (`--replay-user-messages`) |
| Forge MCP grants | `voice_runner.forge_mcp_grants` | `message`, so the runner's `send_message` is recorded with the runner as sender |

### Full tools (LEX-3029)

`voice_runner.full_tools: true` in Forge's config gives every voiceRunner a chosen set
of Claude's built-in tools, so it can do real work: shell, reading and editing files,
and the web. The set is `voice_runner.builtin_tools`. The default is `Bash`, `Read`,
`Edit`, `Write`, `Glob`, `Grep`, `NotebookEdit`, `WebFetch`, `WebSearch`, `Task`,
`Agent`, `TodoWrite` and `Skill`.

The runner starts with:

- `--tools` set to those tool names (a rule's `(...)` suffix removed), so no other
  built-in exists. CronCreate, AskUserQuestion and the worktree tools are absent, and a
  name the CLI lacks is ignored.
- `--allowedTools` set to the `builtin_tools` rules followed by the MCP allowlist.

Everything else in the table stays: `--strict-mcp-config`, `--permission-mode dontAsk`
(a tool outside the allowlist is denied, never prompted, so a headless runner cannot
stall), no stdio permission peer, tool search off, the same MCP servers (each must
connect at init), setting sources, fallback model, echo, effort and grants. Background
tasks are off (`CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`): a finished one would start a
turn nobody sent. If a full-tools runner's Claude does start a turn by itself (output
with no message in flight, other than a subagent's frames), the transport holds queued
messages until that turn's `result` and credits that result to no message. An
`interrupt` with no target, or one naming the held head-of-queue message, cancels that
turn, under the same watchdog: with no `result` within `interrupt_result_timeout_s`,
Claude restarts with `--resume` and the held messages run there. Other sessions do not
have this hold.

Only Forge config can widen the tools:

- a request's `launch_spec.allowed_mcp_tools` takes only `mcp__` rules (422 otherwise,
  on create, start and resume);
- an MCP rule is `mcp__` followed by letters, digits, `_`, `.`, `*` or `-`;
- `builtin_tools` takes no `mcp__` rules and not `default` (any case), which Claude's
  `--tools` reads as every built-in;
- no rule may contain `,`, or whitespace outside its `(...)`: Claude splits
  `--allowedTools` at both, so `mcp__lexi_runner__* Bash` would allow `Bash`.

The broker gets `claude_stream.full_tools` and `claude_stream.allowed_builtin_tools`.
Skuld refuses `full_tools` together with `read_only_mcp_only`, without built-in tools,
with a non-`mcp__` MCP rule, or on a transport other than PersistentSubprocess. It also
refuses `allowed_mcp_tools` with neither mode set, which is a runner mode this broker
does not know.

Off (the default), the broker values and the command are exactly the read-only ones.

Roll the code out to Forge and brokers first, then turn the flag on. A broker older than
LEX-3029 drops the keys it does not know, sees `read_only_mcp_only: false`, and starts
an ordinary, unrestricted session. It does not start a read-only one.

The broker receives these as `SKULD__TRANSPORT_ADAPTER` and `SKULD__CLAUDE_STREAM`
(`claude_stream.*` in Skuld's config). Only the local process pod manager passes
`claude_stream` today, which is where the runner lives; Forge refuses voiceRunner
on any other.

## Delivery contract

Every broker-driven PersistentSubprocess session uses queued delivery:

- A send is acknowledged when the transport accepts the message, not when its turn
  ends, so a long job never runs out the broker's per-attempt delivery timeout.
- A message id is accepted once. A broker retry of an accepted message is
  acknowledged again and never written twice.
- The transport writes one message per turn, after the previous turn's `result`.
  Claude folds a line written during a running turn into that turn, so a message
  that arrives mid-turn (another session messaging the runner) waits and runs as
  its own turn.
- Each turn starts with `user_consumed` carrying the message's `msg_id` and
  `request_id`, before any output of that turn: from the echo when it is on, else
  from the reader just before the turn's first frame. If an echo never comes,
  `user_consumed` is sent just before the turn's `result`. The
  broker marks a message active from that frame only, never from an earlier
  turn's output.
- Every `result` carries the `msg_id` and `request_id` of the message whose turn it
  ended.
- A message accepted but never finished (Claude exited, the session stopped, an
  interrupt without a result) is reported as an `error` frame,
  `code: message_not_completed`, with the ids.
- If Claude exits and a send respawns it, messages accepted for the new process
  run there; only the turn that was running when Claude died is reported.
- Chronicle's stop summary (`chronicle_on_stop_enabled`) waits for the summary
  turn's own `result`.

## Interrupt

Send `{"type": "interrupt", "target_request_id": "<the job's request_id>"}` (or
`target_msg_id`) on the session's WebSocket (`chat_endpoint`) as the session owner.
The transport writes a stdio `control_request` (subtype `interrupt`) only if that
message's turn is running at that moment (checked under the stdin lock, so the
next queued message can never be the one cancelled). Otherwise nothing is written
and an `interrupt_ignored` frame names the target. Without a target the running
turn is interrupted, and an interrupt between turns is ignored the same way.

Claude needs no `initialize` for it and ends the turn with a `result` of subtype
`error_during_execution`, which releases the next queued message. If Claude
acknowledges the interrupt but sends no `result` within
`claude_stream.interrupt_result_timeout_s` (30 s), the turn is ended, its message
is reported as `message_not_completed` naming the knob, the hit is counted
(`interrupt_watchdog_hits`, in the broker's `/health` under `transport_counters`),
and Claude is replaced: the old process is detached at once (nothing more is
written to it or read from it, so a late `result` cannot end anything), stopped,
and a new one started with `--resume`. Queued messages run only on the new one. A
`stop()` during this recovery cancels it: no Claude is started after the stop, and
every accepted message is reported.
Capabilities (the first `capabilities` frame, or `GET /api/capabilities` on the
broker) say `interrupt: true` and `queued_turns: true`.
