# Runtimes

A runtime is the agent program a session runs (Claude Code, Codex, …). The
session gateway drives it through a **transport**: one adapter class per runtime and protocol,
all implementing the same `CLITransport` port.

## In one minute

- The session definition the user picks in Forge names the transport class
  (`broker.transportAdapter`). The session gateway imports it and passes only the constructor
  arguments that class accepts.
- Every transport normalizes its runtime's events into the same Claude-shaped
  frames (`assistant`, `user`, `content_block_delta`, `result`, …), so the
  broker, UI, usage and transcript code never branch on the runtime.
- A transport declares what it can do in `TransportCapabilities` (resume,
  interrupt, steering mode, approvals, model switch, terminal). The broker and
  UI read those flags; they never test a runtime's name.
- Auth is per runtime: Claude defaults to the host's subscription login,
  Codex to the host's login or Forge-issued tokens, others to their own CLI login.

## How it fits

```mermaid
flowchart LR
  SD[Session definition<br/>broker.transportAdapter] --> TL[transport_lifecycle<br/>import + filter kwargs]
  P[Pinned persona] -- projection --> TL
  TL --> T[CLITransport]
  T -- "stdio / WS / HTTP+SSE / tmux" --> R[Runtime process]
  R -- native events --> T
  T -- "Claude-shaped frames" --> BR[Broker]
```

If the session has a pinned persona, the session gateway projects it onto the transport's
arguments first. If the transport cannot enforce something the persona states,
the session refuses to start (`PersonaProjectionError`).

## The runtimes

Forge offers these as session definitions (`src/niuu/config_models.py`).
"Cancel" is `interrupt`, which stops the current turn.

| Session definition | Transport | Protocol | Resume | Cancel | Steering mid-turn |
|---|---|---|---|---|---|
| Claude Code | `sdk.SDKTransport` | Claude Agent SDK over the CLI | yes | yes | interrupt, then resume with the new text |
| Claude Code Interactive | `tmux_interactive.TmuxInteractiveTransport` | Real `claude` REPL in tmux (TTY bytes) | no | yes | native: typed into the live pane |
| OpenAI Codex, Codex (Batch) | `codex_ws.CodexWebSocketTransport` | `codex app-server`, JSON-RPC 2.0 over WebSocket on a Unix socket | yes | yes | live: appended to the running turn |
| xAI Grok Build | `grok.GrokACPTransport` | Agent Client Protocol over stdio (`grok agent stdio`) | yes | yes | interrupt, then resume |
| Google Gemini (Antigravity) | `antigravity.AntigravityACPTransport` | Agent Client Protocol over stdio (`agy acp --stdio`) | yes | yes | interrupt, then resume |
| Meta Muse Code | `muse.MuseMSPTransport` | Muse Session Protocol (JSON-RPC) over stdio (`muse serve`) | yes | yes | native (`turn/start ifBusy: steer`) |
| PI | `pi.PiRpcTransport` | PI's JSONL RPC over stdio | yes | yes | native |
| OpenCode | `opencode.OpenCodeHttpTransport` | `opencode serve`: REST for commands, SSE for events | yes | yes | no |
| DeepSeek Harness | `dsh.DshJsonRpcTransport` | dsh SDK JSON-RPC over stdio | **no** | **no** | no |
| Claude Remote Control | `remote_control.RemoteControlTransport` | `claude remote-control`; the session gateway only supervises | — | — | — (the native app drives) |

Transports still in code but not offered as a session definition:

| Transport | What it is |
|---|---|
| `persistent_subprocess.PersistentSubprocessTransport` | One long-lived `claude -p` with stream-json stdin/stdout; no SDK dependency |
| `subprocess.SubprocessTransport` | One `claude -p` process per message (`transport: subprocess`) |
| `sdk_websocket.SdkWebSocketTransport` | Deprecated Claude `--sdk-url` bridge; the CLI connects back to `/ws/cli/{session_id}` |
| `codex.CodexSubprocessTransport` | One `codex exec` per message (`cli_type: codex`); no resume, no interrupt |

Codex keeps its memory in a thread. `CodexWebSocketTransport` records the thread a session talks
in under `.skuld/codex/` in its workspace, and a restarted session resumes it. Without a record
it resumes the id Forge launches it with (`broker.resumeSessionId` in the chart). If Codex never
stored that thread, the session starts a new one and says so in the conversation; any other
failure to resume stops the start.

The agent runtime has no transport on this branch. An agent runtime joins a session as a
room participant instead (see [Channels, rooms and Forge tools](channels-and-tools.md)).

## Model auth

| Runtime | Default credential | Alternatives |
|---|---|---|
| Claude (all Claude transports) | The host's claude.ai subscription login in `~/.claude`. The session gateway strips `ANTHROPIC_API_KEY` / `ANTHROPIC_AUTH_TOKEN` from the child env | the `claude_auth` setting (env `SKULD__CLAUDE_AUTH`) set to `api_key` keeps the platform key, and any value other than `subscription` or `api_key` is refused at startup; the `claude_oauth_token_file` setting (env `SKULD__CLAUDE_OAUTH_TOKEN_FILE`, a 0400 file) for direct subscription inference; the model gateway |
| Codex | `HostCodexAuthProvider`: the host's own Codex login (`CODEX_HOME`, default `~/.codex`) | `VolundrCodexAuthProvider`: ChatGPT access tokens fetched from Forge (`/api/v1/internal/credentials/codex/tokens`); the model gateway |
| Grok | The `grok` CLI's login (`XAI_API_KEY` or its cached `auth.json`) | — |
| Gemini | The Antigravity sign-in file `~/.gemini/antigravity-cli/antigravity-oauth-token`, mounted from the Google Connection | — |
| Muse | `META_API_KEY`, else a stored key, else a browser login | — |
| PI | PI's own provider login; none is a startup error | — |
| OpenCode | OpenCode's own provider config | — |
| DeepSeek Harness | `dsh.base_url` + `dsh.api_key` (any OpenAI-compatible endpoint) | Point `base_url` at the model gateway or a local server |
| Remote Control | claude.ai OAuth (`~/.claude/.credentials.json`) | — |

**Model gateway.** When Forge launches a session with the model server
provider, it sets `model_gateway.url` (and a token). The Claude SDK, persistent
subprocess and tmux transports then point the CLI at the model gateway
(`ANTHROPIC_BASE_URL` + `ANTHROPIC_AUTH_TOKEN`), and Codex app-server does the
same in its dialect. A gateway URL with a blank token is refused. Sending `""`
would make the CLI fall back to the user's real subscription token.

## Known gaps

| Runtime | Gap | Why |
|---|---|---|
| Claude Code (SDK) | A mid-turn message interrupts and restarts the turn, which drops the partial reply | SDK semantics; the interactive transport steers natively |
| DeepSeek Harness | No resume, no cancel; `interrupt()` raises | The dsh SDK protocol has no cancel method and cannot resume a session in a fresh process, so the process *is* the session |
| Claude Remote Control | The session gateway cannot send turns (`send_message=False`); it re-shows the pairing link | The claude.ai app owns the conversation |
| Codex Remote Control | Not wired; it posts a notice | Launch/pairing path not built |
| OpenCode, Muse, PI, dsh, Remote Control | No `forge` MCP tools | Their transports take no MCP configuration |
| Grok | No model switch or approval prompts over ACP | Not in the ACP surface the transport uses |

## Levers

| Knob | Default | What it changes | Where it is set |
|---|---|---|---|
| `transport_adapter` | `skuld.transports.sdk.SDKTransport` | The runtime | Session definition |
| `session.model` | per definition (e.g. `gpt-6-astra` for Codex, `grok-4.7` for Grok) | Model the runtime starts with | Session create request |
| `skip_permissions` | `true` | No interactive tool approvals | Session definition |
| `claude_permission_mode` | `auto` | Claude mode when approvals are skipped (`auto`, `bypassPermissions`, `acceptEdits`) | Forge node config |
| `ask_user_question_enabled` | `false` | Route Claude tool permissions over the control protocol so questions reach a person | Session gateway config |
| `agent_teams` | `true` | Claude tmux sessions start with agent teams | Session definition |
| `codex_auth.adapter` | `skuld.codex_auth.HostCodexAuthProvider` | Where Codex gets its ChatGPT tokens | Pod manager |
| `model_gateway.url` / `.token` | empty | Route Claude and Codex through the model gateway | Forge, per launch |
| `acp_prompt_timeout_s` | `300` | Grok and Gemini: seconds a turn may go with no message from the agent before it is cancelled (any update restarts the wait). Muse: the whole turn | Session gateway config |
| `pi.turn_timeout_s` | `1800` | PI turn timeout | Session gateway config |
| `dsh.prompt_timeout_s` | `600` | dsh turn timeout | Session gateway config |

## Tradeoffs

| Pick | When |
|---|---|
| Claude Code (SDK) | Default chat sessions and unattended runs; structured events, resume |
| Claude Code Interactive | You want the real REPL: built-in slash commands, agent-team panes, native steering. Output is terminal bytes, so the chat view is a best-effort projection |
| Codex app-server | OpenAI models; it is the one transport with live steering into a running turn |
| A protocol-native runtime (Muse, PI, Grok, Gemini) | You need that vendor's agent; check the gaps above first |

## Code map

| Concern | Where |
|---|---|
| Transport port and capabilities | [`src/niuu/ports/cli/transport.py`](https://github.com/niuulabs/niuu/blob/dev/src/niuu/ports/cli/transport.py) |
| Transports | [`src/skuld/transports/`](https://github.com/niuulabs/niuu/blob/dev/src/skuld/transports) |
| Construction, kwargs filter, persona projection | [`src/skuld/transport_lifecycle.py`](https://github.com/niuulabs/niuu/blob/dev/src/skuld/transport_lifecycle.py) |
| Legacy `cli_type` mapping | [`src/skuld/config.py`](https://github.com/niuulabs/niuu/blob/dev/src/skuld/config.py) (`_resolve_transport_adapter`) |
| Claude auth env | [`src/skuld/transports/claude_env.py`](https://github.com/niuulabs/niuu/blob/dev/src/skuld/transports/claude_env.py) |
| Codex auth adapters | [`src/skuld/codex_auth.py`](https://github.com/niuulabs/niuu/blob/dev/src/skuld/codex_auth.py) |
| Persona projection per transport | [`src/skuld/personas/`](https://github.com/niuulabs/niuu/blob/dev/src/skuld/personas) |
| Session definitions | [`src/niuu/config_models.py`](https://github.com/niuulabs/niuu/blob/dev/src/niuu/config_models.py) |

## Related

- [A message's path](message-path.md): how steering modes and `send_runs_turn` change delivery.
- [Models area](../models/index.md): the model gateway and provider connections.
