# Forge message bookmarks (LEX-3516)

A reader can bookmark any finished message of a session. Bookmarks are stored by the
Forge that owns the session, so they show up on every device: the iPhone and Mac apps
read the same list. Like [read state](forge-session-read-state.md), a bookmark belongs to
the authenticated reader. No route takes a reader id, and one reader never sees another
reader's bookmarks.

## Message identity

A message is a row of `GET /sessions/{id}/conversation`. It is identified by that row's
`id`, the turn id every Lexi client already holds for each rendered message (the apps'
`historyID`).

Each bookmark also records `seq`. This is the durable-log seq of the message's stored
`conversation.turn` row, the same cursor read state reports as `latest_output_seq`. A
projected row (a timeline fragment, or a present-file fragment) takes the seq of the stored
turn it was cut from. `seq` is `null` while the log holds no such row: for example a
transcript imported from before the log existed, or a message whose log row is not written
yet. Once the log has the row, lists show its seq, and the next PUT stores it.

A row can be bookmarked only once its turn has ended. These are refused with **409**:

- the live placeholder `in-progress`;
- a row marked `in_progress`, or with `metadata.status: "in_progress"`;
- a fragment of the live turn.

A row with no text, such as a tool-only step, is refused with **422**.

## Storage

Migration `000104_session_bookmarks` adds `session_bookmarks`. Its primary key is
`(session_id, user_id, turn_id)`, and deleting a session cascades to its bookmarks.

When a message is bookmarked, the server copies a small snapshot from the conversation:

- `role`: `user` or `assistant`;
- `sender`: who sent a user message (LEX-1910), `null` for the model's own;
- `excerpt`: the first `bookmark_excerpt_chars` characters of the text (Forge setting,
  default 280), with `excerpt_truncated`. NUL characters are replaced with U+FFFD;
- `message_at`: the message's own time.

Lists run newest first by `(created_at, id)`. `id` is unique only within one Forge.

## Routes

All paths are under `/api/v1/forge`. The Niuu host serves the same paths and forwards each
per-session route to the session's own Forge, the way it forwards `/read-state`. Rows the
host returns also carry `instance_id`, `instance_name` and `instance_slug`. A bookmark is
unique per `(instance_id, session_id, turn_id)`.

### Identity: the reader is established before anything is read or written

Every bookmark call carries the reader it acts for in `X-Forge-Bookmark-Reader`. The value
is base64url (no padding) of the reader id's UTF-8, so any id, `陳` included, is ASCII on
the wire.

- **The Niuu host asserts its caller** on every call to a Forge, or to another Niuu host.
- **The receiver refuses a mismatch first.** If its own authenticated principal is someone
  else, a Forge (or a host in front of one) answers **409** with
  `x-forge-error-code: bookmark_reader_mismatch` *before* it reads or writes a bookmark or
  publishes a hint.
  - Example: a remote allow-all Forge maps every bearer to its `dev-user`, so it refuses
    and cannot store or delete for the wrong reader.
- **Every answer names its reader** in the same header, and the host checks it again. This
  also covers an older Forge, which does not check the assertion. A malformed assertion is
  **400**.
- **The implicit development fallback cannot own bookmarks.** An allow-all identity that
  resolved a caller who named no one (no `x-auth-user-id`, no `devUserId`) to its dev user
  is refused (**403**), unless the Forge runs `auth_mode: none`. Mini mode does: there,
  the single development reader is the operator's explicit choice.
- **A Forge in the same process** receives the identity the host resolved (including a
  `devUserId` caller), for owner discovery as well. It travels as `x-auth-*` header bytes,
  or for an id Latin-1 cannot carry, as `devUserId`/`devTenantId`/… parameters. A remote
  Forge receives only the caller's bearer.

The host forwards only `limit` and `before` to a Forge. If the owning Forge cannot be
reached after the host found it, the request fails with **502**, or **504** on a timeout.

### `PUT /sessions/{id}/bookmarks/{turn_id}`: add (idempotent, no body)

```bash
curl -X PUT -H "Authorization: Bearer $TOKEN" \
  "$NIUU/api/v1/forge/sessions/$SESSION/bookmarks/$TURN_ID"
```

```json
{
  "id": 2,
  "session_id": "487bb828-1105-4190-8eb0-355b4a2fec69",
  "turn_id": "213e235f-5131-59d4-87f9-3adeb5977cf5",
  "seq": 3,
  "role": "user",
  "sender": {"kind": "user"},
  "excerpt": "Synthetic: and the tests?",
  "excerpt_truncated": false,
  "message_at": "2026-12-19T09:02:00Z",
  "created_at": "2026-12-19T11:08:45.361367Z",
  "instance_id": "1f15342e-d874-4cf2-9690-30ae51da7b63",
  "instance_name": "Local Forge",
  "instance_slug": "local"
}
```

Bookmarking a message that is already bookmarked returns the stored bookmark unchanged
(only a missing `seq` is filled in). The route returns:

- `404` when the id is not a row of this session, or the row is not a user or assistant
  message;
- `409` when the message is still in progress, or when the bookmark was removed at the
  same moment (retry);
- `422` when the row has no text, or the row id or the id of the stored turn it comes from
  contains NUL;
- `401` when there is no reader identity;
- `403` when access to the session is denied, or the caller is the implicit dev user;
- `409` with `bookmark_reader_mismatch` when the receiver resolved a different reader.

The returned `turn_id` is the row's id. A completion id resolves to its row, and that is
the id stored.

### `DELETE /sessions/{id}/bookmarks/{turn_id}`: remove (idempotent)

```bash
curl -X DELETE -H "Authorization: Bearer $TOKEN" \
  "$NIUU/api/v1/forge/sessions/$SESSION/bookmarks/$TURN_ID"
```

```json
{"session_id": "487bb828-…", "turn_id": "b890d268-…", "removed": true,
 "instance_id": "1f15342e-…", "instance_name": "Local Forge", "instance_slug": "local"}
```

- The stored `turn_id` always works, whatever the transcript says now.
- A completion id removes the row it resolves to, the same way PUT stored it.
  - If the transcript cannot be read at that moment, the answer is **503**. Retry: an
    outage is never reported as "nothing to remove".
  - A completion id that resolves to an id containing NUL is **422**.
- A reader who has lost access to the session can still remove their own bookmark, also
  through the Niuu host. The host asks the Forges in turn, the remembered owner first,
  because finding the owner by `GET /sessions/{id}` would need read access.
- `removed` is `false` when there was no bookmark, and `turn_id` is the id removed.
- `404` only when no Forge has the session. `502` when the Forges that could have it did
  not answer or could not act as the caller.

### `GET /sessions/{id}/bookmarks`: one session's bookmarks, newest first

```bash
curl -H "Authorization: Bearer $TOKEN" "$NIUU/api/v1/forge/sessions/$SESSION/bookmarks"
```

```json
{"session_id": "487bb828-…", "items": [ /* bookmarks as returned by PUT */ ],
 "instance_id": "1f15342e-…", "instance_name": "Local Forge", "instance_slug": "local"}
```

This route needs read access to the session (403 otherwise).

### `GET /bookmarks?all_instances=true`: every Forge, merged newest first

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "$NIUU/api/v1/forge/bookmarks?all_instances=true&limit=50"
```

```json
{
  "items": [
    {
      "id": 2,
      "session_id": "487bb828-1105-4190-8eb0-355b4a2fec69",
      "turn_id": "213e235f-5131-59d4-87f9-3adeb5977cf5",
      "seq": 3,
      "role": "user",
      "sender": {"kind": "user"},
      "excerpt": "Synthetic: and the tests?",
      "excerpt_truncated": false,
      "message_at": "2026-12-19T09:02:00Z",
      "created_at": "2026-12-19T11:08:45.361367Z",
      "session_name": "lex3516-bookmark-demo",
      "agent_name": null,
      "project": null,
      "instance_id": "1f15342e-d874-4cf2-9690-30ae51da7b63",
      "instance_name": "Local Forge",
      "instance_slug": "local"
    }
  ],
  "next_before": "eyIxZjE1MzQyZS1kODc0LTRjZjItOTY5MC0zMGFlNTFkYTdiNjMiOiIxNzk3Njc4NTI1MzYxMzY3OjIifQ",
  "unavailable": [],
  "unsupported": []
}
```

- Only sessions the reader may read now are listed. A page is full unless the list is
  exhausted.
  - A run of bookmarks on sessions the reader lost costs one query per
    `bookmark_list_scan_batch` rows (default 200; a Forge setting), with one access decision
    per session per request.
  - It never shortens a page.
- `agent_name` is the persona the session was launched with, or `null`.
- `project` is `{"id", "role"}` of the session's project, or `null`.
- To get the next older page, pass `next_before` back as `before`, with the same `limit`.
  `next_before` is opaque. Without `limit`, the route returns every bookmark.
- A Forge is listed in `unavailable` (and in the `X-Forge-Unavailable-Instances` header)
  when it:
  - fails in any way;
  - does not answer;
  - answers malformed: any row off the public shape, or text that cannot be sent on as
    JSON;
  - names no reader (for example a login page).

  Such a Forge is asked again on the next page.
- A Forge that **acted as someone else** is listed there too, but is not asked again.
- This is never a 5xx.
- A Forge without these routes (an older release) is listed in `unsupported`.
- Without `all_instances=true`, the route lists one Forge: the selected `instance_id`, or
  the default one. A Forge's own `GET /bookmarks` pages with
  `before=<created_at µs since epoch>:<id>`, and returns `{"items", "next_before"}`.
- `limit` must be at least 1 and below 2^63−1. A malformed or out-of-range `before` is
  rejected with 422.

#### Paging rules

- The merged page is the true newest prefix across all Forges. Every layer orders by
  `(created_at, id)`, and the host breaks remaining ties by instance id.
- The cursor remembers the **last row the fleet sent**. Every Forge, including one
  recovering from an outage, is asked only for rows after it. So a later page never holds a
  row newer than an earlier page's.
  - Rows a recovered Forge holds above that point were missed by this paging run. A
    refresh (no `before`) brings them back, and the `session_bookmark` hint or a
    pull-to-refresh starts one.
- Every Forge that answered keeps a boundary in the cursor, even one that contributed no
  row to this page. A bookmark added after page 1 therefore never appears on page 2; it
  shows on the next refresh.
- A Forge that did not answer keeps its position, and the next page asks it again.
- **Paging ends** (`next_before` is null) once the only Forges left in the cursor are ones
  that did not answer this request. This means a Forge that stays down cannot make paging
  loop forever. `unavailable` names what was missed, and a refresh asks every Forge again.
- A malformed cursor (non-ASCII digits, an id past BIGINT, bad base64url) is **422**.

## Live updates: `session_bookmark`

Every change that adds or removes a bookmark publishes `session_bookmark` on
`GET /sessions/stream` (with `all_instances=true` on the Niuu host for every Forge). This
is the same stream that carries `session_read_state`.

```
event: session_bookmark
data: {"session_id": "487bb828-…", "owner_id": "dev-user", "tenant_id": "default",
       "turn_id": "b890d268-…",
       "instance_id": "1f15342e-…", "instance_name": "Local Forge", "instance_slug": "local"}
```

- **The event is a hint, not state.** Like `session_read_state`, it names the session and
  the turn that changed. A client answers it by re-reading that session's list
  (`GET /sessions/{id}/bookmarks`).
- Hints for an add and a remove that overlap may arrive in either order. The re-read after
  the last hint is always current.
- A repeated add or remove changes nothing and publishes nothing.
- After reconnecting, a client re-reads the lists, because a missed hint is not replayed.
- The event reaches only the identified reader it names (`owner_id`). When the subscriber
  has a tenant, the event must name that same tenant: a tenantless bookmark hint (from an
  older Forge) is withheld. It never reaches an anonymous subscriber.
- The Forge and the Niuu host both filter it.
- The host relays only `session_id`, `owner_id`, `tenant_id` and `turn_id`. An older
  Forge's snapshot fields are dropped.

### Read-state hints changed with this release

`session_read_state` hints follow the same reader rule, with one difference: they carry no
tenant, so they are matched on the reader alone.

- A Forge no longer sends them to an anonymous subscriber. Read state itself needs a reader
  identity, so no identified client loses anything.
- The Niuu host drops a read-state hint that names someone other than its subscriber.
- A node whose identity collapses every caller into one user (an allow-all remote Forge)
  therefore no longer reaches identified subscribers with its read-state hints. Reader
  hints need a node that identifies its callers.
