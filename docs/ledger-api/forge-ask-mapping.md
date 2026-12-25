# Today's Forge asks as Ledger asks

Forge's question notifications (`notify question=true`, `niuu.domain.notifications.NotificationAsk`) carry up to eight
items, each with labelled options, `multi_select`, `allow_text` and a default named by **label**. A Ledger ask is
**one per item**, with **stable option ids**, **declared** free text and a default named by **option id**. The
translation is written once, in `niuu.ledger_api.forge_mapping` (`map_notification_ask`), for Forge's ask loop (2A)
and its tests.

| Forge | Ledger |
|---|---|
| a notification with items `i1 … in` | `n` items, each with its own ask; producer key `forge/{notification_id}/{item_id}` |
| `kind: question` | item kind `decision` |
| `kind: action` (the user reports doing something) | item kind `decision`, because a task carries no ask; with no options, one option `done` ("Done"), mapped back through `option_ids` |
| `header`, else `text` | item `title`: its first line, at most 200 characters; longer text is cut with "…" and `title_shortened` is set (the ask's `question` always carries the whole text) |
| `text` | ask `question` |
| option `label` | option `label`; option `id` from the label: lowercase, runs of other characters as `-`, the legacy "(Recommended)" suffix dropped, at most 64 characters, `-2`, `-3` … on a collision |
| option `description` | option `description`, and its `next_step` |
| no description | `next_step`: "The asking agent receives “label”." |
| `recommended: true` or a label ending "(Recommended)" | `recommended: true` |
| `multi_select: true` | `select: many`; otherwise `select: one` |
| `allow_text: true` | `text: optional` |
| `allow_text` absent or false | `text: none` — **free text only where declared**, although today's clients default it to allowed |
| no options | `text: required` |
| `default {option: label, after}` | `default {option: id, after | at, terms}`: a duration stays `after` (counted from the ask's revision, which Forge opens when it records the notification), a timestamp becomes `at`; `terms` reads "If you do not answer, “label” is chosen." |
| `default.option: "none"` | no default |
| `deadline` | `needed_by` |
| timestamps (anything Forge's `fromisoformat` accepts, with a zone) | RFC 3339 in UTC (`…Z`); durations pass as they are (fractional seconds included) |
| the asking session | the asking agent, from the credential that opens the ask (never from the notification) |

What the mapping does not do: it opens nothing, it does not choose the item's owner or the ask's decider (Forge passes
the asking agent and the authenticated person), and it does not carry attachments; Forge cites them as evidence when
it opens the asks (2A), and an attachment it cannot keep refuses that ask (`evidence_not_kept`).

**Answers back to today's shape.** An acceptance's option ids map back to labels through `MappedAsk.option_ids`; Forge
delivers the answer to the asking session as today's message, with the receipt id as the request id.

**Coded refusals for today's app.** Until the app answers Ledger cards itself (2E), Forge shows `ask_stale`,
`ask_closed` and `ask_not_ready` as today's `409 question_closed`, and `ask_answered` as `409 question_answered` with the
first answer; a Ledger outcome that is unknown keeps the card open with `answer_not_delivered` and the same request id.
It never answers 404, 405 or 422 for these, which today's app could read as "deliver directly".
