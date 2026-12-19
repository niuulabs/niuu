# Forge message bookmarks (LEX-3516)

A reader can bookmark any finished message of a session. Bookmarks are stored by the
Forge that owns the session, so they show up on every device: the iPhone and Mac apps
read the same list. Like [read state](forge-session-read-state.md), a bookmark belongs to
the authenticated reader. No route takes a reader id, and one reader never sees another
reader's bookmarks.

## Message identity

A message is a row of `GET /sessions/{id}/conversation`. It is identified by that row's
`id`, the turn id every Lexi client already holds for each rendered message (the apps'
`historyID`). The id of the live row, `in-progress`, cannot be bookmarked until its turn
ends.

Each bookmark also records `seq`. This is the durable-log seq of the message's stored
`conversation.turn` row, the same cursor read state reports as `latest_output_seq`. A
projected fragment takes its stored turn's seq. `seq` is `null` when the log holds no such
row, for example a transcript imported from before the log existed.

## Storage

Migration `000104_session_bookmarks` adds `session_bookmarks`. Its primary key is
`(session_id, user_id, turn_id)`, and deleting a session cascades to its bookmarks.

When a message is bookmarked, the server copies a small snapshot from the conversation:

- `role`: `user` or `assistant`;
- `sender`: who sent a user message (LEX-1910), `null` for the model's own;
- `excerpt`: the first `bookmark_excerpt_chars` characters of the text (Forge setting,
  default 280), with `excerpt_truncated`;
- `message_at`: the message's own time.

`id` is the bookmark's position on that Forge. A newer bookmark has a larger `id`, and
`id` is the paging cursor.

## Routes

All paths are under `/api/v1/forge`. The Niuu host serves the same paths and forwards each
per-session route to the session's own Forge, the way it forwards `/read-state`. Rows the
host returns also carry `instance_id`, `instance_name` and `instance_slug`.

### `PUT /sessions/{id}/bookmarks/{turn_id}`: add (idempotent, no body)

```bash
curl -X PUT -H "Authorization: Bearer $TOKEN" \
  "$NIUU/api/v1/forge/sessions/$SESSION/bookmarks/$TURN_ID"
```

```json
{
  "id": 2,
  "session_id": "d8bd5bfd-fced-4112-8a73-286d02f4cd29",
  "turn_id": "934a52d2-405f-5ed2-a902-5253a800479e",
  "seq": 3,
  "role": "user",
  "sender": {"kind": "user"},
  "excerpt": "Synthetic: and the tests?",
  "excerpt_truncated": false,
  "message_at": "2026-12-19T09:02:00Z",
  "created_at": "2026-12-19T10:18:10.338429Z",
  "instance_id": "3784b66c-8cd3-455b-b646-97555b547228",
  "instance_name": "Local Forge",
  "instance_slug": "local"
}
```

Bookmarking a message that is already bookmarked returns the stored bookmark unchanged.
The route returns:

- `404` when the id is not a row of this session, or the row is not a user or assistant
  message;
- `409` when the message is still in progress;
- `401` when there is no reader identity;
- `403` when access to the session is denied.

The returned `turn_id` is the row's id. A completion id resolves to its row, and that is
the id stored.

### `DELETE /sessions/{id}/bookmarks/{turn_id}`: remove (idempotent)

```bash
curl -X DELETE -H "Authorization: Bearer $TOKEN" \
  "$NIUU/api/v1/forge/sessions/$SESSION/bookmarks/$TURN_ID"
```

```json
{"session_id": "d8bd5bfd-…", "turn_id": "42fe4d33-…", "removed": true,
 "instance_id": "3784b66c-…", "instance_name": "Local Forge", "instance_slug": "local"}
```

`removed` is `false` when there was no bookmark. The route returns `404` only when the
session does not exist.

### `GET /sessions/{id}/bookmarks`: one session's bookmarks, newest first

```bash
curl -H "Authorization: Bearer $TOKEN" "$NIUU/api/v1/forge/sessions/$SESSION/bookmarks"
```

```json
{"session_id": "d8bd5bfd-…", "items": [ /* bookmarks as returned by PUT */ ],
 "instance_id": "3784b66c-…", "instance_name": "Local Forge", "instance_slug": "local"}
```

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
      "session_id": "d8bd5bfd-fced-4112-8a73-286d02f4cd29",
      "turn_id": "934a52d2-405f-5ed2-a902-5253a800479e",
      "seq": 3,
      "role": "user",
      "sender": {"kind": "user"},
      "excerpt": "Synthetic: and the tests?",
      "excerpt_truncated": false,
      "message_at": "2026-12-19T09:02:00Z",
      "created_at": "2026-12-19T10:18:10.338429Z",
      "session_name": "lex3516-bookmark-demo",
      "agent_name": null,
      "project": null,
      "instance_id": "3784b66c-8cd3-455b-b646-97555b547228",
      "instance_name": "Local Forge",
      "instance_slug": "local"
    }
  ],
  "next_before": "eyIzNzg0YjY2Yy04Y2QzLTQ1NWItYjY0Ni05NzU1NWI1NDcyMjgiOjJ9",
  "unavailable": [],
  "unsupported": []
}
```

- `agent_name` is the persona the session was launched with, or `null`.
- `project` is `{"id", "role"}` of the session's project, or `null`.
- To get the next older page, pass `next_before` back as `before`, with the same `limit`.
  `next_before` is `null` at the end.
- Without `limit`, the route returns every bookmark.
- A Forge that does not answer is listed in `unavailable` (and in the
  `X-Forge-Unavailable-Instances` header). It stays in the cursor, so the next page asks it
  again. This is never a 5xx.
- A Forge without these routes (an older release) is listed in `unsupported`.
- Without `all_instances=true`, the route lists one Forge: the selected `instance_id`, or
  the default one. That Forge's own `GET /bookmarks` pages with `before=<id>` and returns
  `{"items", "next_before": <id or null>}`.

A bookmark is unique per `(instance_id, session_id, turn_id)`. `id` is only unique within
one Forge.

## Live updates: `session_bookmark`

Every change that adds or removes a bookmark publishes `session_bookmark` on
`GET /sessions/stream` (with `all_instances=true` on the Niuu host for every Forge). This
is the same stream that carries `session_read_state`. The event reaches only the reader
it names (`owner_id` is that reader, not the session owner). A repeated add or remove
changes nothing and publishes nothing.

```
event: session_bookmark
data: {"session_id": "d8bd5bfd-…", "owner_id": "dev-user",
       "turn_id": "934a52d2-…", "bookmarked": true,
       "bookmark": { /* the bookmark, as returned by PUT */ },
       "instance_id": "3784b66c-…", "instance_name": "Local Forge", "instance_slug": "local"}

event: session_bookmark
data: {"session_id": "d8bd5bfd-…", "owner_id": "dev-user",
       "turn_id": "42fe4d33-…", "bookmarked": false, "bookmark": null,
       "instance_id": "3784b66c-…", "instance_name": "Local Forge", "instance_slug": "local"}
```

A client applies the event directly: insert `bookmark`, or remove the
`(instance_id, session_id, turn_id)` it names. After reconnecting, a client re-reads the
list, because a missed event is not replayed.
