# Lexi push gateway on Thor

Thor's Forge is the push gateway for Damien's Guild: it sends LexiChat's alerts, Live
Activity updates, widget reloads and background pushes for every node (Thor and mini-m6).
Damien approved it on 2026-10-31. How the gateway itself works is in
[forge-notifications.md](forge-notifications.md), section "Apple push".

## What is configured where

| What | Where |
|---|---|
| Gateway config | Thor, `~/.config/niuu-forge-thor/config.yaml`, section `push:` (file mode 600) |
| APNs auth key (`.p8`) | Thor, `~/.openclaw/secrets/apns/`: the only `.p8` there, mode 600 |
| Who else uses the key | lexi-agent-service (VoIP pushes): the same team-scoped "Forge Push" key |
| Devices | Each app install is the owner's `push-device` integration; every token is in Thor's credential store (`credential_store`), and `device_tokens` keeps only the gateway's state |
| Guild registry | Thor's entry has `config.push_gateway: true`; Thor's `guild.instance_id` names it |
| Push on mini-m6 | **off** (no `push:` section), so nothing is pushed twice |

The `push:` section:

```yaml
push:
  enabled: true
  apns:
    team_id: 828357L924
    key_id: <the key's id: the 10 characters in its file name, AuthKey_<id>.p8>
    bundle_id: com.xteo.lexi.chat
    private_key_path: <the .p8 above>
  gateway:
    enabled: true
    guild_url: http://127.0.0.1:8080          # Thor's own Guild facade (same process)
    public_api_url: http://thor.tail737f2a.ts.net:8080
    origin_label: Thor
    catch_up_items: 0                         # start at each node's newest notification
```

- The key's id and contents never go into a ticket, log, commit or message. Only the
  config file names them.
- TestFlight and App Store builds register `production` tokens, which go to
  `api.push.apple.com`. Debug builds register `sandbox` tokens, which go to the sandbox
  host. The token's own `environment` picks the host.
- `stream_enabled` stays off: the Guild runs in the gateway's own process. The gateway
  wakes on Thor's own notifications at once and reads mini-m6 every 5 s.

**Upgrading Thor to the merged registry (migration `000101`).** `push.device_registry:
postgres` is refused now: remove it from the `push:` section. The migration refuses to run
while `device_tokens` still holds a Live Activity, push-to-start or widget token (those name
no app install); delete them first, the app registers them again:

```bash
docker exec volundr-pg psql -U volundr -d volundr -c "DELETE FROM device_tokens WHERE kind <> 'alert'"
```

At its next start Forge moves each alert token into the credential store as the owner's
device, so alerts keep reaching every phone with no new registration. Give Thor's Guild
registry entry `config.push_gateway: true` and set `guild.instance_id` to Thor's id: the
gateway reports `registry_problem` in `/push/status` until both are set.

**Devices.** The app registers its tokens through the Guild with
`POST /api/v1/forge/devices`: alert, push-to-start, widget, and one Live Activity token per
running activity, each naming its `install_id`. Alert tokens reach every node; the other
kinds go to the node the registry marks as the push gateway, which advertises
`capabilities.push_installs`.
A `widget_fallback` token (one the app read with `WidgetCenter.currentPushInfo` instead of
getting it from the widget extension's handler) is stored and counted per environment in
`/push/status`, and never pushed to: it tells the two sources apart (LEX-1186). Registration
and prune log lines name each token by a 12-hex SHA-256 fingerprint, never by value, so two
registrations can be compared.
Check them on Thor:

```bash
docker exec volundr-pg psql -U volundr -d volundr -c \
  "SELECT kind, environment, count(*), max(updated_at) FROM device_tokens GROUP BY 1, 2"
```

The rows hold no token, only its SHA-256 and the credential that holds it.

## Checking it

```bash
curl -s http://127.0.0.1:8080/api/v1/forge/push/status | python3 -m json.tool
```

- `running: true`, with Thor's and mini-m6's ids in `nodes`, is the healthy state.
- **Spark** (`582bf8d0`) is in `feedless_nodes`: it runs an older Forge without the
  notifications feed. That only skips Spark; the gateway keeps pushing for the other nodes
  and asks Spark again every `feedless_recheck_seconds` (an hour). Before LEX-1738 it showed
  in `unreachable_nodes` ("feed answered HTTP 502") and was asked every 30 s.
- The first tick after a restart can count one `loop_errors` ("Guild registry is
  unreachable: ConnectError"), because it runs before the API is listening; the next tick
  reads the Guild.
- `nodes` holds the gateway's position per node. The counters cover alerts sent,
  suppressed and failed, and Live Activity, widget and background pushes.
- Per APNs environment (each token goes to the host of its own environment):
  - `tokens_by_environment`: registered tokens, e.g.
    `{"production": {"alert": 1, "live_activity": 3}, "sandbox": {"alert": 1}}`;
  - `apns_by_environment`: APNs answers since start, e.g.
    `{"production": {"accepted": 12}, "sandbox": {"accepted": 1, "rejected": 1}}`;
  - `registrations_environment_missing` and `registrations_environment_unknown`:
    registrations stored as production because they did not say which environment.
  All of these are counts only; no token is ever shown.
- `POST /api/v1/forge/push/test {"kind": "alert", "title": "…", "body": "…"}` pushes once
  to the caller's own tokens.

## Documents, senders and delivery (LEX-3059)

Alerts carry what `notify` stores (contract §14, "Push"): a notification with attachments
is a `FORGE_ARTIFACT` alert whose tap opens the primary document
(`lexichat://artifact/<id>/<index>`), `delivery` sets the level (`passive`: quiet, no
sound; `silent`: no alert), a named `stream` threads the alerts as `stream:<name>`,
`supersedes` reuses the replaced alert's collapse id, and `private` shows only
"New document from <agent>". The subtitle names the agent: give the gateway the registry
once, for alerts and StandBy alike:

```yaml
push:
  gateway:
    agent_directory:
      adapter: volundr.adapters.outbound.json_agent_directory.JsonAgentDirectory
      path: "~/.lexi/config/agents.json"
```

Without it (a node with no registry) an alert names the ticket in the session name
(`alerts.ticket_prefixes`, default `[LEX]`), else the session. `live_activity.standby.
agent_directory` still works and serves alerts too while the show is on; naming two
different registries is refused at start. The status counts `alerts_passive`,
`alerts_silent`, `alerts_private`, `supersedes_unmatched`, `alerts_superseded` (an older
alert of a chain left unsent because a newer one arrived) and `alerts_quiet_passive`
(new-shape alerts sent quietly inside `alerts.quiet_hours`; old-shape ones are still held
back there). Questions and the attention kinds keep `FORGE_ACTIVITY` (their actions) even
with a document, and only attachments Forge holds (`ready`) make a document alert.

## StandBy slide show (LEX-3052, off by default)

`push.gateway.live_activity.standby` makes the full-screen Live Activity in StandBy a
slide show of session messages (the app side is LEX-3051). Each slide is one
notification of an allowed session, shown as the session wrote it (its own Markdown,
never transcript or tool output), under the agent's name for registered agents.

```yaml
push:
  gateway:
    public_api_url: "http://thor.tail737f2a.ts.net:8080"   # the phone fetches thumbnails here
    live_activity:
      standby:
        enabled: true
        projects: ["ec956870-f116-4730-85be-ae5c97c0e89c"]  # ids, not names; empty: nothing shows
        agent_directory:                                   # empty: titles are session names
          adapter: volundr.adapters.outbound.json_agent_directory.JsonAgentDirectory
          path: "~/.lexi/config/agents.json"
        # exclude_agents: ["mail"]  discreet: false  images: true  (see config.py for all keys)
notifications:
  images:
    standby_links: true   # on every node whose images should show on StandBy (default false)
```

Guard rails, refused at start: `dwell_seconds` at least 10, `priority` 5 or 1, and
`heartbeat_seconds` shorter than `stale_seconds`.

- **Order and timing.** The newest message not yet shown goes first; with nothing new
  the show cycles the last `cycle_slides` (12) once, starting after the newest and ending
  on it, then holds (no pushes). Each slide is one `apns-priority: 5` update and dwells
  `dwell_seconds` (30); a message arriving mid-dwell waits. About 120 pushes an hour while
  there is something to show, none while holding. Attention, decision and error items
  still go out at once at `live_activity.priority` (10) and become the next slide; a
  notification that is not a slide (filtered) still updates the Lock Screen card at once.
- **Heartbeat.** Every owner with a show gets one: with no Live Activity push for
  `heartbeat_seconds` (600) the gateway sends the same content again, slide or not (an empty
  allowlist sends heartbeats only). An owner with a show gets `stale-date` = now +
  `stale_seconds` (1200), so an outage shows as "not updated" on the phone; other owners
  keep `live_activity.stale_seconds`.
- **When a push cannot go out.** With no Live Activity token, or no Guild node answering, the
  show waits a poll interval and tries again (it never spins the loop). A slide APNs asks to
  retry (429, 5xx, no answer) is sent again after the alerts' backoff
  (`alerts.backoff_base_seconds`, doubling), at most `alerts.max_attempts` times in a row;
  then it is logged at error, counted in `standby_push_failures`, and left to the next
  heartbeat. An immediate update (attention, decision, error) APNs refused is retried the
  same way, once, by the show: the Lock Screen refresh does not send it again. A tick that
  fails (the Guild, the database) backs the loop off by the alerts' backoff, up to the poll
  interval, whatever slide is due.
- **After a restart.** Each node's messages rebuild the shows the first time that node
  answers (a node down at the restart is restored when it comes back): the messages already
  alerted become the last slides (nothing is alerted again), the newest goes back up at
  once, then the show holds and heartbeats. Messages new in that tick are new slides as
  usual. When iOS ends the activity (8 hours), a new slide (or that restored one) starts it
  again through a `live_activity_start` token: a quiet push-to-start titled `resume_title`,
  at most once per `live_activity.start.min_interval_seconds` (needs
  `live_activity.start.enabled`). A heartbeat never starts an activity, and nothing starts
  one when there is no slide to show.
- **Privacy, before anything leaves the server.** Only sessions of projects in
  `projects`; never sessions whose name matches `exclude_session_patterns`
  (`*voice-runner*`, `*voice-call*`) or carries an `exclude_words` word (`private`,
  `personal`, `health`, `family`, `voice`, `call`; words are runs of letters and digits, so
  `call-notes` is hidden and `recall` is not), nor agents in `exclude_agents` or whose
  registry id, names or role carry one of those words (Lexi, Health and Travel today).
  A registry entry with a `host` titles a session only on the node whose Guild slug or name
  is that host; an agent's exclusion hides its session name on every node. Only `agent`
  sources by default (`sources`; add `system` for reply_ready replies). Every string is
  redacted: secrets (any value assigned to a key naming a password, secret, token, API key
  or credential, quoted or not, in JSON, YAML or env form, in code blocks too, however
  short), e-mail addresses, URLs (host kept), long hex/base64 runs, home directories. Then the Markdown is cut at a block boundary to 1500 bytes and the whole
  `aps` payload is kept within 3800 bytes (further blocks, then the caption); every trim is
  logged and counted. `discreet: true` sends who and when only; `images: false` sends text
  only.
- **Images.** The phone's notification service fetches a thumbnail with no Forge
  credential, so the node that stores the image signs a link to its StandBy rendition
  (`notifications.images.standby_links`): `/notifications/{id}/standby-image?expires=…
  &signature=…`, an HMAC-SHA256 over the notification id, `standby` and the expiry with the
  node's key (`standby_link_key_file`, created once with mode 0600), valid
  `standby_link_ttl_seconds` (300 to 900) from the feed read. The gateway attaches a link
  to an alert only with `standby.thumbnail_link_margin_seconds` (120) of life left, else
  the slide stays text (`standby_links_too_old`). The node keeps its newest
  `standby_cache_entries` (32) renditions in memory, so a link fetched again is not
  rendered again. A link to another node's image carries `instance_id`; Thor's facade
  relays it to that node without it, and the node's own facade serves it from its Forge. The link opens that one PNG
  and nothing else (at most `standby_max_side` 600 px and `standby_max_bytes` 100 KB,
  rendered from the stored original); a forged, moved or expired link gets 403. The Guild
  facade passes it to the node with no identity; the auth middleware and the Guild and
  Forge Envoy `jwt_authn` rules exempt exactly GET of that path. (A Kubernetes deployment
  with the Cedar authorization gateway also needs that route allowed; Thor and the Macs run
  mini mode without it.)
  A message with a stored image and a valid link carries `standby_thumbnail: {key, url}` on
  its alert (`key` = `<notification id>.png`); the slide names `media.key` only after that
  alert was accepted. A text slide instead (counted in `standby_text_fallbacks`): an alert
  the policy holds back, a node without signed links, a link that expired before the alert
  went out (a retried alert), or an image still being copied when the alert left (the
  thumbnail rides only the alert, so that slide stays text). PDFs and decks are not
  rendered: a notification can only carry a raster image.
- **Checking it.** `GET /push/status` has `standby` (enabled, shows, holding, pending) and
  the counters `standby_slides`, `standby_heartbeats`, `standby_cycles`, `standby_holds`,
  `standby_media_slides`, `standby_text_fallbacks`, `standby_trims`, `standby_hidden`,
  `standby_superseded`, `standby_thumbnails_attached`, `standby_retries` and
  `standby_push_failures`; `standby.agents` reports the registry (`reload_failures`,
  `last_error`). A registry that cannot be read at start stops the gateway. A change that
  turns it bad later, even one bad entry, is refused whole: the last good registry stays
  in use (so an excluded agent can never drop out of the privacy rules), and it is logged
  once per change. Slides already queued or on screen are checked against the current
  registry every tick: a session whose agent becomes excluded leaves the show at once.

## Rotating the key

1. In the Apple Developer portal (team 828357L924), create a new APNs auth key and
   download its `.p8`. The download can be made only once.
2. Put it in `~/.openclaw/secrets/apns/` with mode 600, and move the old `.p8` out of the
   folder: the folder holds exactly one key.
3. Update `push.apns.key_id` and `push.apns.private_key_path` in Thor's config. Tell the
   agent-service lane, which uses the same key for VoIP.
4. Restart Thor's Forge between turns, under the Thor gate (an API restart only; lanes
   keep running). Check `GET /push/status`, then send a test push.
5. Revoke the old key in the portal only after both Forge and the agent-service push with
   the new one.

A key that cannot be read, or is not an EC P-256 key, stops Forge's start with the setting
to fix. There is no silent fallback to running without push.

## Turning it off

- **Everything:** set `push.enabled: false`, or remove the `push:` section, and restart
  Thor's Forge. Registered devices stay in `device_tokens`, unused.
- **One surface:** keep the gateway and set `push.gateway.alerts.enabled`,
  `push.gateway.live_activity.enabled`, `push.gateway.widgets.enabled` or
  `push.gateway.background.enabled` to `false`.
- **Moving the gateway to another node:** turn it off on Thor first, then on the other
  node, so two gateways never push the same notification.

The backup taken before the first enable is
`~/.config/niuu-forge-thor/config.yaml.bak-20261031-push`.

## History

- **2026-10-31 12:26 UTC: enabled** (Thor, `forge-names-39ab05da`), as a config change
  and an API restart; every session was preserved. The first attempt at 12:22 was rolled
  back by its own check, which treated Spark's missing feed as a failure.
- **Test push, 12:27 UTC:** "Forge push is live" to Damien's iPhone. APNs accepted it
  (production, one alert token).
