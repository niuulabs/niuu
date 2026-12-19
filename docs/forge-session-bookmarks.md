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

### Identity across the host

Every Forge answer to a bookmark route names, in `X-Forge-Bookmark-Reader`, the reader it
acted for. The Niuu host checks this name against its own caller:

- A Forge in the same process receives the identity the host resolved, including a
  `devUserId` caller in dev mode.
- A remote Forge receives only the caller's bearer, and must resolve it to the same user.
- An answer served for anyone else (for example an allow-all node that maps every bearer
  to its dev user) is refused with **502**, or, in the fleet list, the node is listed in
  `unavailable`.

Read state has no such check. Bookmarks are never looser than read state.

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
- `422` when the row has no text, or the id contains NUL;
- `401` when there is no reader identity, and `403` when access to the session is denied.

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
- A reader who has lost access to the session can still remove their own bookmark.
- `removed` is `false` when there was no bookmark, and `turn_id` is the id removed.
- The route returns `404` only when the session does not exist.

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
- `agent_name` is the persona the session was launched with, or `null`.
- `project` is `{"id", "role"}` of the session's project, or `null`.
- To get the next older page, pass `next_before` back as `before`, with the same `limit`.
  `next_before` is opaque. Without `limit`, the route returns every bookmark.
- A Forge that does not answer, answers malformed, or did not act as the caller is listed
  in `unavailable` (and in the `X-Forge-Unavailable-Instances` header). This is never a
  5xx.
- A Forge without these routes (an older release) is listed in `unsupported`.
- Without `all_instances=true`, the route lists one Forge: the selected `instance_id`, or
  the default one. A Forge's own `GET /bookmarks` pages with
  `before=<created_at µs since epoch>:<id>`, and returns `{"items", "next_before"}`.
- `limit` must be at least 1 and below 2^63−1. A malformed or out-of-range `before` is
  rejected with 422.

#### Paging rules

- The merged page is the true newest prefix across all Forges.
- Every Forge that answered keeps a boundary in the cursor, even one that contributed no
  row to this page. A bookmark added after page 1 therefore never appears on page 2; it
  shows on the next refresh.
- A Forge that did not answer keeps its position, and the next page asks it again.
- **Paging ends** (`next_before` is null) once the only Forges left in the cursor are ones
  that did not answer this request. This means a Forge that stays down cannot make paging
  loop forever. `unavailable` names what was missed, and a refresh (no `before`) asks every
  Forge again.
- A Forge that served someone else's bookmarks is not asked again on later pages.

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
- The event reaches only the identified reader it names (`owner_id`), within that reader's
  tenant. It never reaches an anonymous subscriber.
- The Forge and the Niuu host both filter it. The host also drops `session_read_state`
  hints that are not the subscriber's own.
