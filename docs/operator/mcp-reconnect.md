# Reconnecting a session's MCP servers

A session's MCP tools stop working: a token expired, or a remote MCP server restarted and
dropped the session's connection. Reconnect them **while the session runs**: nothing
restarts and the conversation is kept.

```
POST /api/v1/forge/sessions/{id}/mcp/reconnect
{"servers": ["linear"]}          # or {} for every server of the session
```

The Forge MCP's `reconnect_mcp` (grant `lifecycle`) does the same for a coordinator, on any of
its owner's sessions, its own included.

## What happens

1. **Sign-ins are renewed first.** Each integration that brings one of the servers asked for
   has its sign-in renewed now, due or not, so a token that went stale but can still be
   renewed is fixed by the reconnect itself. A token the secret engine renews is read through
   the engine, which renews it when needed.
2. **A refused sign-in is reported, not retried.** If the provider refuses the renewal, that
   server's row is `failed` with *credential expired: sign in to &lt;integration&gt; again
   (Integrations settings)*, the connection shows that it needs a sign-in, and the server is
   not reconnected (it would only fail the same way).
3. **The session's Skuld checks the token it holds**, the way the server's header helper reads
   it. A token that is missing or expired there is reported (`token_check`) without asking the
   engine.
4. **The engine reconnects the rest:**

| Engine | How | Answer |
|---|---|---|
| Claude Code in a terminal (tmux) | types `/mcp reconnect <server>` for each server and reads the line Claude Code answers under it. Never the `/mcp` menu. | Claude Code's own: connected, failed, needs authentication, disabled, not found, already reconnecting. |
| Claude Code over the SDK | Claude Code's `mcp_reconnect` control request, then its live status. | The live status. |
| Codex (app-server) | `config/mcpServer/reload`. Codex applies it to the thread when its next turn starts. | `queued`, saying exactly that. |
| Any other engine | refused with 501, naming the engine. | |

Claude Code in a terminal is refused with 409 while a turn runs: reconnect after the turn.
A server Claude Code does not answer for within the Skuld setting `mcp_reconnect_timeout_s`
(default 120 s per server) is reported `failed` with that reason and counted as a cap hit.

## The answer: one row per server

```json
{"servers": [
  {"name": "linear", "status": "connected", "reason": "",
   "checked_at": "2026-12-19T13:00:00+00:00", "source": "reconnect"},
  {"name": "github", "status": "failed",
   "reason": "credential expired: sign in to GitHub again (Integrations settings)",
   "checked_at": "2026-12-19T13:00:00+00:00", "source": "credential_refresh"}
]}
```

`status` is one word: `connected`, `failed`, `needs_auth`, `disabled`, `not_found`, `pending`
(the engine is still dialling) or `queued` (reconnects at the next turn). `reason` is short.
`source` says how the row was found: `reconnect` (the engine answered), `token_check` (the
session's token was refused), `credential_refresh` (the sign-in could not be renewed) or
`request` (the session has no server by that name). Every server asked for has a row.

## Reading the state

```
GET /api/v1/forge/sessions/{id}/mcp
```

answers the last row found per server, with when and how, and `unknown` for a server not
checked since the session started. It is **never a live reading**: Claude Code in a terminal
shows its MCP state only in its `/mcp` menu, which is not read.

## Settings

| Setting | Where | Meaning |
|---|---|---|
| `mcp_reconnect_timeout_s` | Skuld | Time the engine has to answer the reconnect of one server (default 120). |
| `mcp_broker_timeout` | Forge router | Time Forge waits for the session's Skuld to answer (default 600 s); a hit answers 504 and the reconnect may still finish. |
