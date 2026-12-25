# The Ledger API (`ledger-api/1`)

A **Ledger** is a service that keeps work: items of every kind, the questions agents put to a person about them
(**asks**), that person's answers, and what happens after. niuu defines the Ledger API, the contract a service meets to
be a Ledger; niuu ships no Ledger of its own. Lexi's Ledger is the first implementation and lives outside niuu. A
service is a Ledger when it passes the conformance suite (`niuu ledger conformance`, [conformance.md](conformance.md))
on a test instance.

The machine-readable contract is in [`contracts/ledger-api/v1/`](../../contracts/ledger-api/v1/): the JSON Schemas,
the call list, the error codes, OpenAPI and the MCP tool list. This page says what they mean. Where the two disagree,
the schemas win for shapes and this page wins for behaviour.

Related pages: [versioning](versioning.md) · [discovery](discovery.md) · [capabilities](capabilities.md) ·
[answer authorities and the signed statement](answer-authority.md) · [today's Forge asks](forge-ask-mapping.md) ·
[conformance suite](conformance.md) · [decisions taken in this version](decisions.md).

## The eight core promises

1. **Items of every kind**, each under a **scoped producer key**: a producer's key is unique for that producer only;
   writing the same key with the same content again returns the same item.
2. **An ask** on an item, at most one per item: an immutable **decider** (the person who answers), options with stable
   ids, at most one recommended, each option's **next step**, the **asking agent** (from its credential, never from
   input), the **recipient**, an optional **default** with terms, an **ask revision** and a **terms digest**.
3. **Answers** only from an **answer authority**, as a **signed statement** covering decider, tenant, item, ask, ask
   revision, digest, the complete answer (options and any free text), its basis (explicit or default) and request id.
   Accepted only while the ask is open, current and **Ready**; **one acceptance per ask revision**, transactionally; the
   acceptance and its delivery obligation are written together.
4. **Dependencies on the accepted option**: a hard dependency on a decision, an approval or any item that carries an
   ask is a **conditional edge**; it is released only by an accepted answer that chose a permitting option.
5. **Delivery** obligations with receipts, an exclusive **recipient claim**, an explicit outcome and reconciliation.
6. **Neutral views of one principal**: `ready` and `waiting` for the work it owns, `awaiting_decider` and
   `needs_followup` for the asks it decides.
7. **An ordered feed** of every change.
8. **Evidence kept**: a copy, or a durable pointer pinned to the cited version; evidence that cannot be kept refuses
   the write.

Everything else is an optional capability a Ledger declares in its discovery document ([capabilities.md](capabilities.md)).

## Transport

- Discovery: `GET /.well-known/ledger-api` ([discovery.md](discovery.md)). It names `rest_base`.
- Every call: `POST {rest_base}/{call}`, a JSON object body (an absent body is `{}`), `Authorization: Bearer …`.
- Success: HTTP 200, `{"ok": true, "result": …}` where `result` follows the call's output schema.
- Refusal: the code's HTTP status ([errors.json](../../contracts/ledger-api/v1/errors.json)),
  `{"ok": false, "code": …, "error": …, …}`. Clients branch on `code`, never on `error` (a message for people).
  Besides the codes `calls.json` lists for it, every call may answer `unauthenticated`, `validation_failed`,
  `rate_limited`, `internal` and `unavailable`, and every write `forbidden` (a read-only credential). An unknown call
  is `not_found`.
- MCP: when discovery names an MCP endpoint, the calls marked `mcp` in
  [calls.json](../../contracts/ledger-api/v1/calls.json) are its tools, named `ledger_{call}`, with the same inputs and
  results ([mcp-tools.json](../../contracts/ledger-api/v1/mcp-tools.json)). `answer`, `default_permit` and
  `delivery_record` are never MCP tools: agents never answer, permit defaults or record deliveries.
- Inputs are closed: an unknown field is `validation_failed`. Outputs may gain fields in `1.x`; readers ignore fields
  they do not know (the suite checks outputs that way).

## Who calls: credentials and roles

How credentials are issued is the implementation's business (discovery's `sign_in.docs` says where). Each credential
resolves to one **principal** (`namespace:name`, e.g. `person:alex`, `agent:steve`, `authority:forge`), one **tenant**
and one or more **roles**; `whoami` shows them. A credential may be read-only: any write is then `forbidden`.

| Role | May |
|---|---|
| `agent` | create items for any owner, update them and hand them over, close them, add edges, open asks, revise and withdraw its own asks while open, claim and acknowledge receipts addressed to it, read |
| `owner` | a person: what an agent may, **on items they own only** (anything else is `forbidden`) |
| `steward` | a person who steers **every item of the tenant**: create, retitle, hand over, block and unblock, close, also an item under somebody else's ask. A steward is no decider |
| `answer_authority` | `answer`, `default_permit`, and every protected step, for any decider of its tenant |
| `dispatcher` | `delivery_record`, `delivery_list` for every recipient |

A person's credential (`owner` or `steward`) may also take the **protected steps** of an ask **its principal decides**,
whoever owns the items: close them, remove a conditional edge, add one onto the answered ask, change a protected title,
withdraw the ask while it is open, revise it also once answered. It does **not** call `answer`: a decider's answers reach the Ledger
through an answer authority.

The role `answer_authority` alone allows no ordinary edit, not even of an item handed to it: creating an item,
changing a body or a title that no ask protects, handing an item over, adding or removing a plain edge and closing an
item no ask concerns are `forbidden`.

A credential with the `agent` role never also holds `owner`, `steward`, `answer_authority` or `dispatcher`: an agent
never decides, whatever an item's fields say. A credential whose principal is an `agent:` or a `session:` never holds
`owner`, `steward` or `answer_authority` either, whatever its other roles.

When a credential is bound to one session (an agent's Forge session credential; `whoami` shows `session`), every
`session` it sends in a claim or acknowledgement must be that one (`forbidden` otherwise). A credential not bound to a
session names its session itself, and the Ledger can only hold it to that name: implementations should bind agent
credentials to sessions (in Lexi, through Forge's launch binding).

Reads (`item_get`, `ask_get`, `evidence_get`, `feed`) are tenant-wide by default, and a credential may have a narrower
scope: what lies outside it answers `not_found` and is left out of lists, views and the feed, so a reader never takes
a gap for an error (1.x adds how `whoami` describes a scope). A scope names principals: an item is in it when the
scope holds the item's owner or the decider of its ask, and so are its events and receipts. An id from another tenant
is `not_found`. Private evidence is the implementation's to protect (for example by keeping only a pointer).

## Every path, not just these calls

The safeguards are invariants of the Ledger, not of these calls. An implementation that serves other calls besides
`ledger-api/1` (its own native contract, an admin tool, a UI) must enforce them on every write and read path, whatever
its feature switches say: no other path may record an answer to an ask, move an ask to another decider, accept an
explicit answer from anything but an answer authority, close a protected item, reopen `done` work that waited for an
answer, remove a conditional edge, add one onto an answered ask, change the title of a dependent of an answered ask,
of released work or of an answered approval, add a plain dependency onto a decision, an approval or an item with an
ask, turn an item with plain dependents into a decision or an approval, or release a dependent otherwise. The suite
tests `ledger-api/1` only; an implementation proves its other paths with its own adversarial tests.

## Writes, request ids and unknown outcomes

Every write carries a `request_id`, scoped to the calling principal (and so to its tenant) and bound to its call. The Ledger stores each
write's result with its request id, its call and its body, in the same transaction as the write:

- the same request id on the same call with the same body returns the stored result with `replayed: true`, whatever
  has happened since — except a claim (see Delivery), whose replay is re-checked;
- the same request id with a different body, or on another call, is `request_id_reused`;
- a refused write stores nothing: the same request id may be sent again once the cause is gone;
- when a write's outcome is unknown (a timeout, a lost response, `internal`, `unavailable`), the caller retries with
  the **same** request id and the same body, and nothing else, until it gets an answer. It never makes a different
  choice for the same thing before the first is reconciled.

Inputs are compared by their canonical form ([answer-authority.md](answer-authority.md#canonical-json)), so key order
and whitespace do not matter.

## Items

An item has a tenant, an owner, a kind, a title, a reason, an optional body, a state (`open`, `done`, `dropped`), an **item
revision** (bumped by any change to it) and its producer (`principal` and `key`). The core kinds are `task`,
`decision`, `approval` and `waiting`; discovery lists any others. An implementation may keep more on an item (its own
layer); nothing here requires it.

An item's **reason** says in one line why it exists: 1 to 500 characters, not only spaces. `item_create` requires it; a
missing or blank one is `validation_failed`, with a message that says what to send. `"n/a"` is valid where the title says
it all. It is the reason given at creation and never changes, neither by `item_update` nor by a hand-over. It is part of
the content a producer key names: the same key with another reason is `producer_key_conflict`. An item from before reasons
were asked for shows none, and a Ledger never makes one up. One from before 1.0 may be longer, up to 2,000 characters: it
is shown whole, never cut. One line is the advice; a line break is not refused.

An item's **owner** is whoever is responsible for it: a **person, an agent or a session**. `item_create` names the
owner, and an agent may file work for another agent, which finds it in its `ready` view. `item_update {owner}` hands
an open item over. Anyone who may update the item may do that (a decider who only takes a protected step on somebody
else's item changes the title and nothing with it). The Ledger takes the principal as given and does not check that it
exists: owning gives no rights. A Ledger may refuse an answer authority as an owner (`validation_failed`): it passes
answers on and is responsible for no work. The feed carries one `item.reassigned` with `by`, `from_owner` and `owner`
(and an `item.updated` only when the title or body changed too). **Owning an item gives no say over its ask**: who
answers is the ask's **decider**, who stays the same whoever the item goes to. Handing an item over while its ask is
open makes no new ask revision: the owner is not part of what is approved, the `recipient` is, and it stays.

**Ready**: an item is Ready when it is open and every one of its dependencies is met.

**How many taps an answer takes.** An item may say it in `needs_confirmation`: `false` one tap, `true` two, the second
after the client has named the consequence. A Ledger that doesn't say leaves it out, and a client then asks for two; it
never works it out from the kind. On an `approval` it is never `false`: that kind is for a question about money, people
outside, deleting, access, or anything that can't be undone. It is the Ledger's word on the item as it stands and no
part of the terms, so it can change without a new ask revision: whoever signs answers reads it again when one arrives.

`item_close` closes an item `done` or `dropped`. It is **protected** while the decision is still out, and free once it is
taken. The asks concerned are the item's own ask and every ask it has a conditional edge onto:

| The asks concerned | `dropped` | `done` |
|---|---|---|
| any of them open | protected | protected |
| all answered or withdrawn | free | free when every conditional edge of the item is `met`, else protected |

Protected: only the decider of the asks concerned (of each), a steward or an answer authority; anyone else gets
`protected`. Free: whoever may update the item. The decider of every ask concerned, or an answer authority, may close
in either case, whoever owns the item. So an answer releases the work for good and nobody ticks it off a second time,
while work whose condition was refused, or whose condition's ask was withdrawn first, can be dropped but not reported
as done. A **revised** ask is open again, and so is the protection, also for work it had released; a `met` edge stays
`met` whatever the next answer is, because the work may be done by then. **If a yes is later changed to a no, the new
answer is delivered like any other. Stop: drop work you haven't finished; close as `done` only what was finished
before the new answer reached you, and say so in the note.**

**A yes covers the work once.** A Ledger that can reopen closed work protects reopening it from `done` when it waited
for an answer: only the decider of every ask concerned, or an answer authority. 1.0 itself has no call that reopens an
item.

**Closing never counts as an answer**: conditional edges follow their ask, never an item's state, whoever closes it. A
Ledger may refuse `done` for a decision nobody has answered (`validation_failed`); `dropped` always works for whoever
may close the item.

## Edges

`edge_add {from, to}`: `from` depends on `to`. A plain edge is met when `to` is `done`.

No plain edge leads to a `decision` or an `approval` (below). A Ledger may still hold some from before this rule: such
an edge is `pending`, also when its item is `done` already (work that was Ready through it waits again), and adding it
again is refused like a new one. The way out leaves no moment in which the work could start: hang the work on the ask of
a new decision first, then remove the old edge. The suite can't make such an edge, so an implementation proves this with
its own tests.

A **conditional edge** carries `condition {ask_id, options}`, where `ask_id` is the ask on `to` and `options` are
option ids of that ask (`validation_failed` otherwise). Adding an edge that exists with the same condition returns it;
with another condition it is `validation_failed`. Its state:

- `pending` until the ask has an acceptance;
- `met` when an acceptance given while the edge was there, or the current one when it was added, chose at least one of
  `options`. An edge added while a revised ask is open waits for the next answer, whatever an earlier one said. A met
  edge stays met: a later revision of the ask does not recall released work;
- otherwise `blocked` when the ask was withdrawn, or the current revision's acceptance chose none of `options`. Closing `to`
  never releases it.

While not met, a conditional edge follows the ask: a **withdrawn** ask's edges stay blocked for good (only the decider
or an answer authority can clear them, by removing the edge); a **rejected** ask's edges stay blocked until the decider
or an answer authority revises the ask (an agent cannot reopen an answered ask), which turns them back to `pending`.
Adding a conditional edge onto an **answered** ask is protected: only the decider or an answer authority may hang new
work on an answer the decider already gave (an agent files follow-up work as new items instead). Such an edge takes
its state from that acceptance at once: `met` if it permits, `blocked` if not. The answered revision's `dependents`
and digest stay as the decider saw them.

Rules that keep agents from answering for the decider by other means:

- a dependency on an item that carries an ask (open, answered or withdrawn) **must** be conditional: a plain
  `edge_add` onto it is `conditional_edge_required`, whatever the ask's state;
- so **must** a dependency on a `decision` or an `approval`, open or closed, whoever may add it: the work names the
  options that free it. Without an ask there are none to name, so `edge_add` onto it is `conditional_edge_required`: put
  an ask with options on it first, or on a new item when it is closed. Otherwise closing the item would start the work,
  whatever was decided. The same goes for a kind an implementation adds whose items are decided by a person;
- **work carries no ask**: `ask_open` on a `task` or a `commitment`, whoever asks, is `validation_failed`, and nothing is
  written. The question is an item of its own (`decision` or `approval`), and the work waits for it with a conditional
  edge that names the options that free it; on the task itself no answer could say whether it may start. The same goes for
  a kind an implementation adds whose items are work somebody takes up, and an implementation that can change an item's
  kind doesn't turn an asked item into one of these. An ask a Ledger holds on such an item from before the rule stays
  readable, and may be withdrawn; an answer to it is `answer_invalid`, also while the item waits, and `ask_revise`
  `validation_failed`. Editing the item goes on as before;
- `ask_open` on an item that already has plain dependents (from open items) is `conditional_edge_required`, unless the
  item is work: then the rule before this one counts;
- removing a conditional edge is protected, whatever the ask's state;
- closing the asked item, or the work that waits on it, is protected while the ask is open; closing the waiting work as
  `done` stays protected until its condition is `met` (see "Items");
- changing the **title** of an item with a conditional edge onto an **answered** ask is protected, whether the answer
  released the item or blocked it: the title is what the decider was shown. Once the edge is `met` the title stays
  protected, also while the ask is revised and after a withdrawal, so other work never takes the place of what was
  released. Its body stays free to edit: the body is not in the digest and was not shown to the decider. While the ask
  is open and the edge not met, a new title is a new revision instead (see "Consequences before the tap"). Status and
  progress belong in the body, never in the title.
  An item of kind `approval` keeps its own title the same way once its ask has been answered, whatever the answer, also
  while the ask is revised and after a withdrawal: what was approved or refused must not turn into something else. Its
  body stays free after the answer, although the decider could read it. On purpose, the title of an asked item of any
  other kind stays free after the answer ("Decide how to get there" becomes "Book the car"): the answered revision
  keeps the title the decider saw. An implementation may protect the titles of kinds it adds; unless it says so,
  those are as free as a `decision`'s.
  **Whoever acts on an answer acts on the answered revision: its title, question, terms and chosen option. The item's
  current body, or a later edit of anything else, never widens what was approved.** If the body names something the
  approval depends on, the asker puts it in the question before asking.
  **A decider is shown the title and the question.** What they should decide on belongs there, not in the item's body,
  which may change after the answer.
  **Known limit:** an agent cannot take private words out of a protected title; the ask's decider or an answer authority
  does, and the answered ask still shows the title the decider saw. 1.0 has no redaction. Planned for 1.x, as an
  addition: a call that replaces a title with one fixed neutral text, never free text, while the answered revision and
  its digest keep the original;
- a protected step belongs to the **decider of the ask concerned** or an answer authority, never to the item's owner as
  such, agent or person. When a step concerns several asks (closing work that waits on two), a person must be the
  decider of each. A steward may close, and nothing else of this list;
- a Ledger may refuse an agent more writes as `protected` than 1.0 lists, if its discovery declares the capability
  `protects.{call}` for each such call ([capabilities.md](capabilities.md));
- an edge that would close a cycle is `dependency_cycle`.

Closing an item that carries an open ask leaves the ask as it is; it can no longer be answered because the item is not
Ready, and its conditional edges stay pending.

## Asks

`ask_open {item_id, decider?, terms, evidence?}` opens the item's one ask at revision 1. The terms
([`AskTerms`](../../contracts/ledger-api/v1/schemas/ledger-api.schema.json)):

- `question`; `options` (0–16, stable ids unique in the ask, labels unique, at most one `recommended`, each with its
  `next_step`); `select` `one` or `many`; `text` `none`, `optional` or `required` — **free text only where declared**;
  an ask with no options must have `text: required`;
- `recipient` (absent: the asking agent);
- `default {option, after | at, terms}` (optional): the option an unanswered ask resolves to and when. `after` counts
  from the revision's `revised_at`; the ask shows `default_due_at`;
- `needed_by` (optional).

A `default` on an ask whose text is `required` is `validation_failed` (it could never apply).

The **decider** is the person who answers, fixed for the ask's life, revisions included. `ask_open` may name one;
without `decider` it is the tenant's default, which the Ledger's configuration sets and `whoami` shows as
`default_decider`. An agent, or anybody the Ledger does not know as a person of this tenant, is `validation_failed`,
and so is an ask that names nobody where no default is configured. The decider is in the digest and in the signed
statement, and a client shows it on the card. The **asking agent** is the principal of the credential that opened it.
Evidence cited is kept before the ask exists; if any cannot be kept, nothing is written (`evidence_not_kept`). The ask
returns its terms exactly as written (equal in canonical form), so the digest a client recomputes is the digest the
Ledger signed off.

`ask_revise {ask_id, if_revision, terms}` writes revision `n+1` with a new digest: by the asking agent while the ask is
open, by the decider or an answer authority also once it is answered (`forbidden` otherwise). `if_revision` must be the current
revision (`ask_stale` otherwise). Evidence cited on a revision replaces the earlier revision's (which stays kept). An
option that a conditional edge not yet met names keeps its id, label, description and next step: changing or removing
it is `option_in_use` (add a new option instead), so a dependent is never released by an option whose meaning
changed. An `answered` ask goes back to `open` (this is how the decider changes their mind); its acceptances stay in history; work already released is not recalled; every
outstanding receipt of earlier revisions (`pending`, `sent`, `unknown`, `claimed`) becomes `superseded` **in the same
commit**, and later claims or acknowledgements on them are refused (`receipt_superseded`). The default permission is
reset: the decider permits defaults per revision.

`ask_withdraw` (asking agent, decider or answer authority) ends an open ask: later answers are `ask_closed`, and its
conditional edges not yet met become `blocked`. A withdrawn ask cannot be revised or reopened. An answered ask cannot
be withdrawn (`ask_answered`); revise it instead.

**What an ask holds back.** An ask gates the items with a **conditional edge of their own** onto it, and nothing else:
not the asked item itself, nor work that waits on a gated item only through a plain edge. So work that needs an
answer is an item of its own with a conditional edge onto the ask, and it carries no ask itself. An open item of kind
`approval` is never in `ready`, but an asked item of another kind, a `decision` for example, comes back there once its
ask is answered (whatever the answer) or withdrawn: whoever takes it from `ready` looks at its `ask_state` and reads the
ask first. A refusal or a withdrawal permits nothing.

The **asker** (the principal that opened the ask) keeps the right to revise and withdraw it while it is open, also when
the item has gone to somebody else.

**Consequences before the tap.** While an ask is open, anything that changes what the decider is shown — a conditional
edge added onto it or removed from it, the asked item's title or body, or a dependent item's title (not its body,
which the ask does not show) — writes a new ask revision with the same terms and evidence (an `ask.revised` event; the
default permission resets and a relative default counts again from the new `revised_at`). A tap on the earlier card is
then `ask_stale`. The ask shows `item_title` and `dependents` (every conditional edge on it: which item, by id and
title, each option releases). After the acceptance the ask keeps the titles the decider saw, and protects the titles of
its dependents and of an approval.

### The terms digest

`digest = "sha256:" + hex(sha256(canonical(T)))` where `T` is the object

```
{ "item_id", "item_title", "dependents", "ask_id", "revision", "decider", "tenant", "asking_agent", "recipient",
  …every member of the ask's "terms" except "recipient"…, "evidence": [evidence_id, …] }
```

(in 1.0 the terms' members are `question`, `options`, `select`, `text`, `default`? and `needed_by`?), with `options`
in the ask's order, each option exactly as stored (absent fields absent), `recipient` resolved, `dependents`
(`{item_id, title, options}`) sorted by item id, and `evidence` the kept evidence ids in citation order. Known-answer
vectors are in [`vectors.json`](../../contracts/ledger-api/v1/vectors.json). Canonical JSON is defined in
[answer-authority.md](answer-authority.md#canonical-json). Anyone holding the ask can recompute its digest, so a
client can prove which terms the decider saw.

The digest is computed over the terms **as received**, members the reader does not know included: a term 1.x adds is under
the decider's signature too (1.x never names one like another member of `T`). A client that meets a member it does not
know in the terms, in an option or in the default shows the ask but **offers no answer**: the decider would sign something
they were not shown.

## Answers

`answer {request_id, statement, signature}` is the only way an ask is answered. The statement and its signature are
defined in [answer-authority.md](answer-authority.md). The Ledger checks, in this order, and refuses with the first
failing code:

1. the caller is an answer authority whose principal is `statement.authority` — `not_answer_authority`;
2. `request_id == statement.request_id`, the signature verifies with that authority's key (strict encoding), and
   `answer.options` is sorted with no repeats — `statement_invalid`;
3. the ask `statement.ask_id` exists in the tenant — `not_found`; the statement's `tenant`, `decider` and `item_id` are
   the ask's — `statement_invalid`;
4. the request id: a stored result for it replays; another body is `request_id_reused`; the ask is not withdrawn —
   `ask_closed`;
5. `ask_revision` and `digest` are the current ones — `ask_stale` (with `current`);
6. the current revision has no acceptance — `ask_answered`, whose body must carry the first acceptance (it stands)
   and the current ask;
7. the item is Ready — `ask_not_ready`;
8. the answer fits the terms — `answer_invalid`: every option id is one of the ask's; `select: one` takes exactly one
   option, or none when the ask has no options; `select: many` takes one or more, or none only when the ask has no
   options; `text` is absent when `none`, present when `required`;
9. for `basis: default`: the revision's default is permitted (`default_not_permitted`), due (`default_not_due`) and the
   answer is exactly `{options: [default.option]}` (`default_mismatch`).

Steps 4 to 9 and the write happen in **one transaction, serialised per ask** with every other answer, revision,
withdrawal and `default_permit` of that ask: of any number of concurrent answers to one revision, exactly one is accepted. The write records
the **acceptance** (with the statement and signature, kept as evidence of the decider's act), the **delivery obligation**
(a receipt in state `pending` for the recipient), the ask's state `answered`, the conditional edges' new states, and
feed events, together.

A signed answer lists its options **sorted** (by code point), so one choice has one canonical statement.

### Defaults and timers

A default is applied only by an answer authority (in niuu, Forge's timer) through `answer` with `basis: default`, and
only when the decider has permitted it with `default_permit {ask_id, ask_revision, digest, permitted}`, sent by an
answer authority from the decider's act and bound to the exact revision and digest the decider saw (`ask_stale` otherwise,
so a permission landing after a revise permits nothing). It needs an open ask: on an answered or withdrawn one it is
`ask_closed`, a revocation included. The Ledger re-checks permission, due time, the current revision's default option
and the ask's state in the same serialised transaction, so a timer racing an explicit answer, a revision or a
withdrawal either wins whole or is refused. A timer for an earlier revision is `ask_stale`. Without permission the ask
simply waits.

## Delivery

Each acceptance writes one receipt for the recipient. A receipt's `cause` says what it delivers; in 1.0 it is always
`answer`, and the receipt then names its `item_id`, `ask_id`, `ask_revision` and `acceptance_id`. 1.x may add causes: a reader
ignores a receipt whose cause it does not know, and a dispatcher leaves it alone. Such a receipt may be about something
else than an item (a document, a project). Its states:

```
pending ─sent→ sent ─claim→ claimed ─ack→ done | failed | declined
   │             │ unknown ↗ (reconcile) ─released→ sent
   └─────────────┴──── a new ask revision ───→ superseded
```

- The **dispatcher** (in niuu, Forge) records `sent` when it has handed the answer to the recipient's session, with the
  receipt id as the message's request id; `unknown` when it cannot tell; `released` to free a claim it has reconciled
  as abandoned (claimed or unknown back to `sent`; releasing a claim names it with `claim_session`, `receipt_state`
  when that is not the current claim). It never resends blind: an `unknown` receipt is reconciled first. `sent` or
  `unknown` on a claimed or settled receipt is `receipt_state`.
- The **recipient** claims a receipt for one session (`delivery_claim {receipt_id, session}`) before acting. Only the
  recipient principal may claim (`forbidden`); a second session is `receipt_claimed` until the dispatcher releases;
  the same session claiming again succeeds and changes nothing. **A retried claim is re-checked**: replaying a claim's
  request id answers `receipt_superseded` (superseded since), `receipt_claimed` (another session holds it) or
  `receipt_state` (released, held by no one: claim again with a new request id), never the stored success, so a
  recovering recipient never acts on a lost claim. The session is what holds a claim: when the same session has
  claimed again since, its retried claim succeeds. The claim of an `answer` receipt carries the acceptance, so the
  recipient acts on exactly what was accepted. A claim may be taken from `pending`, `sent` or `unknown` (the answer may
  arrive before the dispatcher records it).
- The claiming session acknowledges its explicit outcome (`delivery_ack`): `done`, `failed` or `declined`. Another
  session is `receipt_claimed`; no claim is `receipt_state`; a settled receipt takes no second outcome
  (`receipt_state`) and is not superseded by a later revision.
- `delivery_list`: the dispatcher, answer authorities and stewards see every receipt of the tenant; a person who is
  only an `owner` those of items they own, asks they decide and receipts addressed to them; an agent sees only
  receipts addressed to it.

The promise is "one answer, delivery tracked and reconciled", not "acted on exactly once".

## Views

`view {name, principal}` returns open items. `ready` and `waiting` go by the items' **owner**, a person, an agent or a
session, so an agent finds its own work; together they hold every open item of that owner, each in exactly one.
`awaiting_decider` and `needs_followup` go by the asks' **decider**. A person who is only an `owner` reads their own views
(`forbidden` otherwise); everybody else reads any principal's.

| View | Items |
|---|---|
| `ready` | work that nothing holds: Ready, no open ask, not of kind `waiting` or `approval`. **Not a sign of approval** (see Asks) |
| `waiting` | everything else that is open: a dependency not met, an open ask, kind `waiting`, or kind `approval` whether its ask is open, answered or withdrawn: an approval is a question, never work |
| `awaiting_decider` | carrying an open ask, Ready or not (what a voice client reads out). A client shows answer buttons only on rows whose item is Ready (`ready: true`) |
| `needs_followup` | carrying an answered ask whose current receipt ended `failed` or `declined`, or is `unknown` |

Order: `needed_by` (absent last), then creation, then id. Pages: `limit` (at most discovery's `max_page`) and `after`
(an opaque cursor from `next`). A cursor the Ledger did not issue is `validation_failed` (or `cursor_expired`),
never an unfiltered read.

## Feed

`feed {after?, limit?}` returns the tenant's changes in commit order: each event has a `seq` strictly increasing within
one `generation`, a type, the item and, where it applies, the ask, revision and receipt. Every committed change appears
exactly once after any cursor that precedes it. `next` is returned on every page, empty or not. When the Ledger is
restored its generation changes and an older cursor is `cursor_expired`: the reader reads its views again and follows
the feed from a fresh start. Edge states that an answer, withdrawal or revision changes are derived, not separate
events, in 1.0 (`edge.changed` is reserved); readers re-read the dependent items. `edge.added` and `edge.removed`
carry the dependent (`from`) item; `delivery.changed` carries the receipt and means a dispatcher's or recipient's step.
The receipt an acceptance writes is announced by its `ask.answered` (which carries `receipt_id`), and the receipts a
revision supersedes by its `ask.revised`; neither gets a `delivery.changed` of its own.

A credential with a scope sees the events of the items in it at the time it reads; an item that comes or goes in between
makes no other item's event skipped or repeated.

Every event type of 1.0 carries an `item_id`. A type or a receipt cause added by 1.x may name another subject instead (a
document, a project), so a reader checks the type or cause, and skips one it does not know, before it reads `item_id`.

## Evidence

Evidence is cited on `item_create`, `ask_open` and `ask_revise`:

- `copy {media_type, content_base64, name?}`: the Ledger keeps the bytes; `evidence_get` returns them;
- `pointer {uri, version, sha256, name?}`: a durable private pointer pinned to one version; kept only if its URI scheme
  is in discovery's `evidence.pointer_schemes` **and** the Ledger verifies that the target exists at that version with
  that hash.

A copy larger than `max_evidence_bytes`, a copy for an item the Ledger holds as private, a pointer with another
scheme, or one that does not verify, is `evidence_not_kept` and nothing is written. Kept evidence is never changed or
deleted while an item or acceptance cites it, except when its content is removed for privacy: the citation and its
hash stay, and `evidence_get` says that it was removed (`evidence_not_kept`).

## What is not in the contract

The personal layer of an implementation (objectives, projects, habits, privacy areas, briefs) and every native call it
offers besides these. Forge never needs them. How an implementation stores, backs up or restores its data, except that
a restore changes the feed's generation.
