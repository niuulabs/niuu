# Session tools

A session tool is an MCP server a session asks for by name, or gets because the operator
made it a default. The operator keeps the
catalogue (`mcp_servers` in the Forge config, `mcpServers` in the volundr chart); any
session, on any harness that takes MCP servers (Claude Code, Codex, Grok) and any
placement, can ask for any of its entries. Nothing is built into the session images.

## The catalogue

An entry runs a `command`, reaches a `url`, or runs a pinned `program`:

```yaml
mcpServers:
  - name: solidcraft
    description: "Parametric CAD."
    args: ["mcp", "--headless"]
    default_tools_approval_mode: approve   # Codex asks before every MCP call otherwise
    program:
      version: "0.46.0"
      platforms:
        linux-x86_64:
          url: https://github.com/tangency-labs/solidcraft/releases/download/v0.46.0/solidcraft-0.46.0-linux-x86_64.tar.gz
          sha256: 27b3b8334fbf99ab376d0bea176afaf55ef83b7aff822eb731eddb8d632b9112
          command: solidcraft-0.46.0-linux-x86_64/bin/solidcraft-cli
        darwin-arm64:   # one universal build: list it as darwin-x86_64 too for Intel Macs
          url: https://github.com/tangency-labs/solidcraft/releases/download/v0.46.0/solidcraft-cli-0.46.0-macos-universal.zip
          sha256: ca187eadc1da31ba0729c500e8fa4984ddcc7373571b55b47d6b3adf21e034ab
          command: solidcraft-cli-0.46.0-macos-universal/solidcraft-cli
```

- `platforms` keys are `linux-x86_64`, `linux-arm64`, `darwin-x86_64` and `darwin-arm64`.
- Archives are `tar`, `tar.gz`, `tar.xz`, `tar.bz2` or `zip`, over `https`. A `.dmg` is
  not: repackage its program as a tar and pin that.
- `command` is the executable's path inside the archive.
- `credential` (with `url`) names the credential each user stores for the server under
  Settings → Credentials; its field `token` (or `credential_key`) is sent to `url` as a bearer
  token. The token stays in the credential store: the config only names it. A launch spec
  cannot attach such a server, and a session on OpenShell cannot have one.
- `workload_audience` (with `url`, instead of `credential`) signs the session in to the server
  as itself, for a server that knows the cluster's identities. Its workload identity is
  exchanged for a token of that audience alone, so the server cannot use it anywhere else; it is
  renewed while the session runs. List the audience in `workloadIdentity.audiences` of the
  Forge that answers the exchange. A session without a workload identity does not start with
  such a server. A launch spec may attach it, by name.
- `default: true` gives the server to every session of this Forge, whatever launches it and
  also when nobody asks for it. A session starts without it when it cannot be reached; one that
  asks for it by name does not start. Not with `credential`, `host_tags` or `program`, which
  would keep other sessions from starting. Running sessions get it at their next start.
- `instructions` tells a session when and how to use the server; it joins the system prompt of
  every session that has it.
- A `url` server is sent the session's id and name with every request, in the headers
  `X-Niuu-Session-Id` and `X-Niuu-Session-Name` (both percent-encoded UTF-8), so that it can
  attribute work to the niuu session. They are the session's as it starts; a rename reaches
  the server at the next start. Only catalogue servers get them: a server a launch spec gives
  with its own `url` does not.
- To upgrade, change the version, URLs and digests. Sessions that start afterwards get it.

### A tool only some hosts have

A tool may need what only some of a Forge's hosts have installed, such as Blender on one
GPU host. `host_tags` names the tags such a host carries:

```yaml
mcpServers:
  - name: blender
    description: "Blender, headless, on the Blender host"
    command: uv
    args: ["tool", "run", "--from", "git+https://projects.blender.org/lab/blender_mcp.git@<commit>#subdirectory=mcp", "blender-mcp"]
    env:
      BLENDER_PATH: /opt/blender/blender
    host_tags: [blender]
```

A session that asks for it is placed only on a host with all of those tags: they join the
session's `host_selector` (`match: all`, with any tags the launch brought). Session create
is refused when no host of the pool carries them, when the launch's selector matches `any`
of several tags, and on a Forge without a compute pool. A launch spec cannot attach such a
server; ask for it with `mcp_servers` on create.

`GET /api/v1/forge/mcp-servers` lists the catalogue, with each program's version and
`host_tags`.

Only this list may name a program. A user's launch spec that brings its own is refused, so
which tools a Forge installs is its operator's decision. What an agent itself downloads
inside a session is governed by the session's network policy, not by this list.

## Asking for a tool

- The New session page (**Tools**) and the launch wizard (**Access → Integrations**) list
  the chosen host's catalogue, each entry on or off for that session. A team takes none yet.
- `POST /api/v1/forge/sessions` with `"mcp_servers": ["solidcraft"]`.
- The Forge MCP's `create_session` with `mcp_servers`, so a coordinator gives its workers
  the tools it has itself.
- A launch spec with `mcpServers: [{name: solidcraft}]`, for a session that always has it.

A name that is not in the catalogue is refused (422 on create), with the names there are.
A restart gives the session the same tools.

## What happens at start

Before the engine starts, Skuld picks this platform's archive, downloads it, checks its
SHA-256, unpacks it and runs its `command` as the MCP server. That is the same in a pod, on
a VM, on a registered Linux host or Mac, and in mini mode. Programs are kept in
`.cache/niuu/programs/<sha256>` in the session's home (`programs.cache_dir`), so the next
session with that home starts without a download. On VMs and registered hosts each session
has its own home, and its archive leaves the programs out, so every start downloads them.

The session does not start, and says why, when:

- the platform it runs on has no archive;
- the archive cannot be fetched, or its digest is not the pinned one;
- the archive has no such `command`;
- the session's owner has not stored the server's `credential`;
- the harness takes no MCP servers (OpenCode, Muse, Pi, dsh, Claude remote control).

A session whose network policy limits egress (OpenShell) must be allowed to reach the
archive's host and what it redirects to; GitHub releases redirect to
`release-assets.githubusercontent.com`.
