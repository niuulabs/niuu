# Forge: the message log

One entry per message sent to a session through Forge: a number of its own, sender, recipient,
when it was sent, what became of it, and the text. Off by default (`message_log.enabled`).

## What an entry says

- **Sender** and how Forge knows it (`sender_proof`): `credential` (the session's own login),
  `relay` (attested by its home node), `answer` (a question card), `named` (the caller's own
  word) or `inferred` (from the shape of the request id).
- **Text** of messages from sessions and automations only. The owner's own words, and those of
  a sender nobody named, stay in the conversation. A message for another node keeps its text
  only once its outcome is written: not if that node answered 403 or 404, but also if it never
  answered, because the message may have arrived.
- **Outcome**: `delivered` (put into the session, not read), `pending`, `refused` with a reason
  code, or `unknown`, which is also where every entry starts.
- An entry outlives its session. A repeat under the same request id is a second entry.

It is written at the two places a message passes: the send routes of the Forge that owns the
session, and the host's front door for messages that go to another node, are passed on for one,
or are turned away there. Not in it: what an app or a running voice call writes into a session's
own socket, a session's first task, room messages from chat apps, malformed requests, and
callers without the message scope.

## When an entry cannot be written

The message goes out all the same. The gap is one error line in the journal (time, sender,
recipient, request id, kind of error, never the text or the database's own words) and is counted
under `message_log` in `GET /api/v1/forge/health`:

| Field | Means |
|---|---|
| `gaps` | messages without an entry since this start |
| `outcomes_missed` | entries whose outcome could not be added and stays `unknown` |
| `last_gap_at` | the last of either |
| `paused` | a write timed out; until `pause_seconds` are over, messages go out without an entry |

Time with the log off, or with a release that has none, is not reported as a gap.

## Reading it

`GET /api/v1/forge/message-log` on the host is one plain page with a search by sender, recipient,
day and words. Only devices in `message_log.reader_devices` get it, identified anew each time by
the local Tailscale daemon; everybody else gets 404. A caller with a login, or through a proxy,
is refused.
