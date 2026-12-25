# Grok Build sessions

Forge runs Grok Build two ways. Pick the session type in the launch wizard.

| Session type | Runtime | Signs in with | Models |
|---|---|---|---|
| `skuldGrok` (xAI Grok Build) | `grok` CLI over ACP | `grok login` on the host (`$GROK_HOME/auth.json`) or `XAI_API_KEY` | xAI models the login offers (`grok-4.7`, `grok-4.7-build-fast`, `grok-4.6`, `grok-4.5` on a personal plan) |
| `skuldGrokBuild` (Grok Build SDK) | `cursor-sdk` (bundled `cursor-sdk-bridge`), local runtime on the session workspace | A Grok Build API key | The key's account or team catalogue: Grok, Composer, Gemini 4 (Neon, Argon, Carbon, Hydrogen), Claude and the rest, as the plan allows |

Cursor's old `agent` CLI is now an alias of `grok`. The SDK is the former Cursor SDK; its package,
env var and bridge keep their published names (`cursor-sdk`, `CURSOR_API_KEY`, `cursor-sdk-bridge`).

## `skuldGrok`: the CLI

- Update the CLI on the host with `grok update`. Sessions launch it with `--no-auto-update`, so a
  running session never swaps the binary.
- Sign in once as the user that runs Forge: `grok login --device-auth`. A signed-out host fails at
  session start with that remedy.
- The session is switched to the picked model with ACP `session/set_config_option` and the CLI must
  confirm it. A model the login does not offer fails at start and lists the login's models.
  (`grok agent -m` alone is not honoured by grok 1.0.96.)
- Live check: `FORGE_LIVE_CLI=1 uv run --extra dev pytest tests/test_skuld/test_grok_e2e.py -m "e2e or live_cli"`.

## `skuldGrokBuild`: the SDK

**Keys.** A user key (grok.com/dashboard/api-keys) bills that user's plan; a team service-account
key bills the team. Personal and work keys are separate credentials and never share a host file:
the work key lives only on NVIDIA hosts (Work Forge, Horde runners).

**Giving a session its key.**

- Pod-based Forges: add a `grok-build-sdk` integration credential (API key). It is projected as
  `SKULD__GROK_BUILD__API_KEY`.
- Mini-mode Forges (Thor, mini-m6) do not project integration credentials into sessions. Put the
  key in a file (mode 600) and point Skuld at it from the Forge service environment, as for agy:

  ```ini
  # ~/.config/systemd/user/volundr-forge.service.d/51-grok-build.conf
  [Service]
  Environment=SKULD__GROK_BUILD__API_KEY_FILE=%h/.config/grok-build/personal.key
  ```

  then `systemctl --user daemon-reload` and restart Forge (a live change: needs the owner's go).

**Settings** (`grok_build` in Skuld config): `api_key`, `api_key_file`, `bridge_command` (empty =
bundled), `state_root` (bridge state and the local agent store used for resume; empty =
`<workspace>/.grok-build`), `turn_timeout_s` (wall-clock bound per run; a run that reaches it is
cancelled and reported as an error naming the knob), `bridge_start_timeout_s`.

**Models.** Forge names SDK models `grok-build/<id>` so they never collide with the same id in
another runtime. The list comes from the account, not from code. Refresh it per account on the host:

```bash
niuu grok-build models --key-file ~/.config/grok-build/personal.key            # table
niuu grok-build models --key-file ~/.config/grok-build/personal.key \
  --account personal --output bifrost                                          # YAML
```

Merge the YAML into the host config under `bifrost.additional_models` and restart Forge. A new
model (a Grok 4.8, a new Gemini) appears after the next refresh with no code change. The transport
also checks the picked model against the account's live list at start and fails with that list.
