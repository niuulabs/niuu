# Requests between Forges

A session holds a credential that only its own Forge accepts. With peering on, its Forge
signs a request on its behalf and the Guild carries it to the Forge that holds the target.
The exact security rules are in `.claude/rules/architecture.md`.

**This changes how Forges authenticate each other.** A trusted Forge can act for any user
of the tenants it is trusted for on the other Forges (limited to the routes sessions may
call across Forges). Turn it on only for Forges you would trust that far.

## What a session can do

With a session's own credential (its Forge MCP tools):

- **Find**: `list_sessions` (scope `guild`) lists the owner's sessions on every Forge. A
  Forge that cannot be asked is named in `unavailable_instances` (REST: the
  `X-Forge-Unavailable-Instances` and `-Instance-Detail` headers).
- **Read**: a session, its status, conversation, log, transcript and delivery status, by id
  alone or with `instance_id`.
- **Message**: `send_message` by id or name, with the `message` grant; replies come back
  the same way. The recipient sees the sender's name and Forge.
- **Create and run** (`lifecycle` grant): `create_session` may start the worker on another
  Forge, with the caller as its parent and in its project; `start`, `stop`, resize and
  notifications work on it as on a local worker.
- **Pick a machine**: `list_machines` shows every Forge's machines (tags, OS, CPU, memory,
  GPUs, free slots), its MCP servers and its free session slots.

Listing and finding ask every Forge of the owner on each call; nothing is cached.

### Where a new session runs

`create_session` (`POST /sessions`) takes `target_tags`, `mcp_servers` and `instance_id`.
One Forge must offer every named MCP server and have one machine that carries every tag
(the server's `host_tags` included; a Forge's own tags count towards the requested ones).
The session's own Forge is used when it can; otherwise the one with the most free slots.
When none can, the request fails and names what is missing or full and where each part
exists. Forge never drops a requirement or queues the launch.

A person's launch through the Guild that carries only
`workload_config.host_selector.tags` goes to a Forge whose machines have those tags, or
is refused. A Forge without machines refuses a host selector sent to it.

### What travels with a launch on another Forge

A Forge takes another Forge's launch only for a user it already holds as a member of that
tenant: start one session on each Forge yourself once. A Forge that keeps no tenant
memberships takes no launch from another Forge.

Inside the signed request: the ids and settings (no credentials) of the connections the
calling session was launched with, and the project's name, description, brief,
repository address, owners and the caller's role. The receiving Forge attaches only
connections of that owner or of the project the new session joins, whose adapter its own
integration catalogue has for that slug (a custom connection without a catalogue entry
does not travel). It reads their credentials from its own credential store (so it must be
able to), and keeps a copy of a project it does not hold.

### Not across Forges

Refused, with an error that says so:

- `reconnect` and MCP status: they need the owner's own login to the Connections API and
  the session's browser-facing address.
- Room messages and room membership, and listing or asking the people on a session: both
  are for the calling session itself.
- Deleting or editing a session, secrets and presented files.

## Turn it on

Upgrade the Guild and every Forge first. A host that has not been upgraded or has peering
off is refused with an error that says so. A Forge that places sessions on another Forge
must be able to read that Forge's MCP catalogue and machines: both come from
`GET /api/v1/forge/machines`.

1. **Guild** (`charts/guild`): `guild.url` and `guild.peering.enabled: true`.
2. **Each Forge** (`charts/volundr`): `guild.url`, `guild.instanceId`, `instanceName`,
   `instanceSlug` (its entry in the Guild's registry) and `guild.peering.enabled: true`.
   The Forge makes its signing key on first start and keeps it in its credential store
   under owner `forge/<instance id>`, name `peer-signing-key`. The store must allow that
   path, and nothing but that Forge should be able to read it.
3. **Trust**: set `config.peer_tenants: [<tenant id>]` on **every** Forge that takes
   part, the receiving ones too (checking a signature means asking the Guild, which only
   answers a trusted Forge). Set it in `registry.instances` of the Guild, or with an admin
   `PATCH /api/v1/niuu/instances/{id}` (a PATCH replaces `config`, so send the other keys
   too). Through the API an admin can only name their own tenant; trust for another tenant
   is set in `registry.instances`.

The Guild must be able to reach each Forge's `base_url`, and each Forge must be able to
reach `guild.url`.

## Settings

| Key (`guild.peering.`) | Meaning |
| --- | --- |
| `enabled` | Serve and send signed requests. Default off. |
| `signature_max_age_seconds` | Clock difference and age a signed request may have. |
| `request_timeout_seconds` | How long one request between hosts may take. |
| `discovery_timeout_seconds` | Forge only: how long a listing or search waits for each other Forge. |

## Revoke

Remove `config.peer_tenants` from the Forge's entry or disable the entry. The next signed
request is refused. To replace a Forge's key, delete its `peer-signing-key` credential and
restart it.

## Not covered

A host registered with `niuu join` cannot sign yet: its heartbeat replaces the entry's
`config`, which removes `peer_tenants`.
