---
name: ledger-api
description: Work with any Ledger (a service implementing niuu's ledger-api/1) as an agent — file items, open asks for a person's decision, wait for and claim the answer, link follow-up work — through its MCP tools or plain HTTP. Provider-neutral; use when a task says to ask a person through the Ledger, to claim or act on an answer, or to check that a service is a Ledger.
---

# Working with a Ledger (`ledger-api/1`)

A Ledger keeps work items and the questions agents put to a person (asks). You never answer for the person and never
work around an open question. The contract: `docs/ledger-api/README.md`; tools: `contracts/ledger-api/v1/mcp-tools.json`.

## Find it

- Forge offers the configured Ledger's MCP tools (`ledger_*`) to sessions that hold a verified credential. Otherwise
  read `GET <origin>/.well-known/ledger-api`: `rest_base` for HTTP (`POST {rest_base}/{call}`, Bearer credential),
  `mcp` for the MCP endpoint, `kinds`, `limits`, `capabilities`.
- `ledger_whoami` tells you your principal, tenant and roles. You are an `agent`.

## Every write

- Give each write a fresh `request_id` you generate (not derived from text). If a call times out or the Ledger is
  unavailable, **retry with the same `request_id` and the same body**, nothing else, until you get an answer.
- Give each item a `reason`: one line on why the task exists, for whoever finds it later ("The nightly backup failed
  twice"). `"n/a"` only when the title says it all. It can't be changed afterwards.
- Give each item a `producer_key` that is stable for the thing you are recording (re-sending it returns the same item).

## Work for you and for others

- Your work: `ledger_view {name: ready, principal: <you>}`, items you own that can start; `waiting` holds the rest.
- For another agent: `ledger_item_create` with `owner` = that agent. To hand an item over: `ledger_item_update {owner}`.
- Owning an item gives you no say over its ask: only the ask's decider, a person, answers.

## Ask a person

1. `ledger_item_create` (kind `decision` or `approval`; `owner` = whoever is responsible for the work, often you). A question is an
   item of its own: a `task` or a `commitment` carries none (`validation_failed`), it waits for the question (step 3).
   Money, people outside, deleting, access, or anything that can't be undone: `approval`, so that the answer takes a second tap.
2. `ledger_ask_open` with `terms` (and `decider`, the person who answers, when it is not the default `ledger_whoami`
   shows): a `question`; 2–4 `options` with short stable `id`s, a `label` and the `next_step` each one causes; at most
   one `recommended`; `select` `one` or `many`; `text` `none` unless you really need free text
   (`optional`/`required`); optionally a `default` the decider may permit. Cite evidence they need as a copy or a
   durable pointer; if the Ledger cannot keep it, the ask is refused — fix the evidence, do not drop it.
3. Work that must wait for the answer: `ledger_edge_add {from: <your work item>, to: <decision item>,
   condition: {ask_id, options: [<the ids that permit it>]}}`. A plain dependency on a decision, an
   approval or any item with an ask is refused (`conditional_edge_required`): with no ask on it yet, open one with options first
   (on a new item when it is closed).
   Add these edges before the decider looks: each one is a consequence they must see, so it makes a new ask
   revision, and a card drawn earlier goes stale.
4. Stop and wait. While the ask is open, do not close the decision item or the waiting work, remove the edge or record
   the answer yourself: those steps are protected and refused for agents. The edge stays, even after you withdraw the ask.
5. The edge of step 3 is what holds work back. `ready` is no approval: when a row there has an `ask_state` (`answered`
   or `withdrawn`), read its ask with `ledger_ask_get` first, and act only on an answer that permits it.

**A decider is shown the title and the question.** What they should decide on belongs there, not in the item's body,
which may change after the answer. If the approval depends on something (a build, an amount, a place), put it in the
question before you ask: the item's body does not count as approved.

## When the answer arrives

The answer reaches your session as a message whose request id is the receipt id. Then:

0. Look at the receipt (`ledger_delivery_list`): if its `cause` is one you don't know, leave it alone, unclaimed.
1. `ledger_delivery_claim {receipt_id, session: <your session id>}` **before acting**. `receipt_claimed`: another
   session holds it — do not act. `receipt_superseded`: the decider changed the question — do not act on it. If the
   claim timed out, retry it with the same `request_id`: the Ledger re-checks, so a success means the claim is yours.
2. Act on exactly the claim's `acceptance.answer` (option ids and any text) and the answered revision: its title,
   question and terms. The item's current body, or a later edit of anything else, never widens what was approved.
3. `ledger_delivery_ack {receipt_id, session, outcome: done | failed | declined}`.
4. Close what is settled yourself: the decision item, and the work once it is done (`ledger_item_close`, `done`). Work
   whose edge was never met you close as `dropped`; `done` is refused.
   **If a yes is later changed to a no, the new answer is delivered like any other. Stop: drop work you haven't finished; close
   as `done` only what was finished before the new answer reached you, and say so in the note.**
   **A yes covers the work once.** A Ledger that can reopen closed work protects reopening it from `done` when it
   waited for an answer: only the decider of every ask concerned, or an answer authority. To do it again, ask again.
5. Record follow-up work as new items; your conditional dependents become Ready on their own if the option permits.
   Once the decider has answered, you cannot hang new dependencies on that answer or
   change the title of work that depends on it, or of an answered `approval` (`protected`): file new items. Status and progress go in the body,
   which stays yours to edit, never in the title.

## Changing or dropping a question

- `ledger_ask_revise {ask_id, if_revision, terms}`: a new revision (new digest) while the ask is open; earlier
  receipts are superseded. Once the decider has answered, only they or an answer authority can reopen it. Options your dependencies name
  keep their wording (`option_in_use`): add a new option instead.
- `ledger_ask_withdraw`: the question is gone; dependents stay blocked until the decider clears them.

## Reading

`ledger_view {name: ready | waiting | needs_followup | awaiting_decider, principal}`, `ledger_feed {after}` (keep `next`;
on `cursor_expired` read the views again and restart), `ledger_item_get`, `ledger_ask_get`, `ledger_evidence_get`.

## Errors you will meet

`ask_stale` (the ask changed: read `current`), `ask_answered` (the first answer stands), `protected` (only the ask's decider or
an answer authority may; a steward may close), `conditional_edge_required`, `producer_key_conflict` (same key, different content: pick the
right key), `request_id_reused` (you reused an id for a different body: never do that).

## Checking a Ledger

`niuu ledger conformance --url <test instance> --token-file <credentials.toml>` runs the suite (writes data: test
instances only); `--read-only` runs only the checks that write nothing. See `docs/ledger-api/conformance.md`.
