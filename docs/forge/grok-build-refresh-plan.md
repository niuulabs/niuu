# Grok Build refresh: research and plan (rev 2, 30 Nov 2026)

Branch `grok-build-refresh` → `lexi/dev-api-integration`. Owner session: `niuu-grok-build`.
Scope from Damien: no separate "Grok node". Start with Thor and get the latest Grok Build working
well there; the Horde node comes next. The `grokbot-*` tailnet hosts are unrelated.

## Grok Build has two programmable surfaces

| | `grok` CLI (Terminal UI) | Grok Build SDK (ex-Cursor) |
|---|---|---|
| What | xAI's coding CLI. Cursor's old `agent` CLI was folded into it (cursor.com/docs/cli now serves the grok docs, and `agent` is just another name for `grok`) | The Agents Window agent as a library: `cursor-sdk` (PyPI), `@cursor/sdk` (npm), `cursor-sdk-bridge` for other languages |
| Latest | **1.0.96** (Thor now runs it) | **1.5.3** (PyPI and npm, 30 Nov) |
| Auth | `grok login` (X account) in `$GROK_HOME/auth.json`, or `XAI_API_KEY` | `CURSOR_API_KEY`: a user key (grok.com/dashboard/api-keys, billed to that user's plan) or a team **service account** key (billed to the team) |
| Models | xAI only. Damien's personal login on Thor: `grok-4.7`, `grok-4.7-build-fast`, `grok-4.6`, `grok-4.5` | The account's or team's full catalogue through `Cursor.models.list()`, including Composer 2.5, Claude 5.5, **Gemini 4 Neon**, Router `auto-smart`, with per-model parameters (fast, effort) |
| Integration | ACP over stdio; Forge's `skuldGrok` today | Python async client, local runtime against the workspace on disk (or cloud VMs); typed stream (assistant, thinking, tool_call, usage), **real token usage and cost**, inline MCP servers, Python custom tools, resume from a local store, steering |

A third package, `@grok/agent-sdk` 0.7.4 ("Agent SDK"), is a bots-as-code framework (Slack/GitHub
triggers, hosted deploys). It is not a session runtime, so it is out of scope for Skuld for now.

**Neon (and other third-party models) are reachable only through the SDK path.** The grok CLI's
catalogue for the personal account lists Grok models only.

## Done on Thor (30 Nov)

- `grok` 1.0.41 → 1.0.96 (the CLI auto-updated itself when probed). Thor's stale `~/.grok/bin/agent`
  alias now follows `grok` too.
- Damien signed in (device code). ACP `initialize` now offers `cached_token` as the default auth
  method and reports the catalogue above.
- One headless probe (`-p "Reply with exactly: OK"`, grok-4.7) answered `OK`.
- The live transport E2E (`FORGE_LIVE_CLI=1 tests/test_skuld/test_grok_e2e.py`) passes 5/5 on 1.0.96.

## Plan

1. **`skuldGrok` (CLI/ACP), harden for 1.0.96.** Call ACP `authenticate` with the advertised method
   (`cached_token`, or `xai.api_key` when a key is set) instead of the best-effort `grok -p` preflight.
   Validate the requested model against `modelState.availableModels` (an unknown `-m` is silently
   replaced by the default today). Use the model's own effort list. Run with `--no-auto-update` so a
   session never swaps the binary under itself. Use real `session/load` for resume.
2. **New `skuldGrokBuild` transport on `cursor-sdk`** (the supported platform path). Local runtime in
   the session workspace; the SDK stream maps to Skuld's Claude-shaped events; Forge's MCP servers
   pass through inline; per-turn token usage and cost come from the SDK; resume uses a per-session
   local store; steer maps to `run.steer`/interrupt. The SDK version is pinned in `pyproject.toml`.
3. **Accounts, never mixed.** Forge credentials of a new `grok-build-sdk` integration hold a
   `CURSOR_API_KEY`: `grok-build-personal` (Damien's user key) and `grok-build-work` (an NVIDIA team
   user key or service account key, Work Forge / Horde only). The session picks one at creation. The
   CLI path keeps one `GROK_HOME` per account.
4. **Model catalogue from the account.** Forge refreshes `Cursor.models.list()` per credential (and
   the ACP `modelState` for CLI homes) into Bifrost as Grok Build models, with their parameters. The
   session model picker shows the chosen account's list, Neon included when the plan allows it.
5. **Hosts.** Thor first (Home Forge). Then the Horde runners for Work Forge, with the work key only.
6. **Proof.** Unit tests for both transports; live E2E per account with a handful of one-line
   prompts per new model (Neon, one Claude, Composer). Estimated well under $1.

## What needs Damien

- **API keys for the SDK path**, when the transport is ready: a personal key from
  grok.com/dashboard/api-keys and, for work, an NVIDIA team key (or a service account from the team
  admin). Keys go into Forge credentials, never into files in the repo.
- **Plan check:** Neon through Grok Build needs Premium or above on the personal plan, or the team seat.
- **Go** before restarting a live Forge (Thor Home, Thor Work, Horde) to pick up the new transports.
